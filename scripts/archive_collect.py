"""Collect allowlisted archive inputs through bounded, isolated source readers."""
from datetime import datetime, time as wall_time, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

from data_provider.market_calendar import Calendar, INDEX_PRODUCTS, ZONE, parse_day
from scripts.archive_format import (DIGEST, compress, digest, encode, file_digest, json_file, metadata,
                                    regular, runtime_facts, sqlite_metadata)
from scripts.archive_sources import shared_lock
from stock_collector.calendar import CLOSURES

from scripts.observation_session import full_date, owns_date, session_metadata, session_path
from scripts.runtime_observation import (encode as encode_publication, evidence_after, evidence_for,
                                         history, latest_readable, publication_name, rank, read_config)


def save(folder, name, value):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode(value))
    return path


def read_worker(kind, path, *, budget=3, **kwargs):
    command = [sys.executable, '-m', 'scripts.archive_sources']
    # The child receives concrete allowlisted paths and can be killed at the wall deadline.
    try:
        result = subprocess.run(command, input=encode(dict(kind=kind, path=str(path), **kwargs)),
                                capture_output=True, timeout=0.35 if kind == 'runtime' else budget,
                                check=True)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f'{kind} snapshot worker timed out') from None
    except subprocess.CalledProcessError:
        raise ValueError(f'{kind} snapshot worker failed') from None
    record = json.loads(result.stdout)
    if 'error' in record:
        raise ValueError(record['error'])
    return record


def daily_source(folder, root, day, kind, *, automatic=False):
    path = root / (day + '.sqlite')
    if not path.exists() and not path.is_symlink():
        return dict(state='missing', reason='day_database_absent')
    lock = root / '.collector.lock' if kind == 'market' else path
    try:
        with tempfile.TemporaryDirectory(dir=folder) as temporary:
            output = Path(temporary) / path.name
            online_seconds = 18 if automatic else 2.8
            online_budget = online_seconds + 1
            with shared_lock(lock) as closed:
                try:
                    details = read_worker(kind, path, lock=str(lock), output=str(output), budget=60 if closed else online_budget,
                                          online_seconds=online_seconds)
                except (TimeoutError, ValueError) as error:
                    if automatic or closed or 'timed out' not in str(error) and 'deadline exceeded' not in str(error):
                        raise
                    retry = Path(temporary) / 'retry.sqlite'
                    details = read_worker(kind, path, lock=str(lock), output=str(retry))
                    output = retry
            sizes = {}
            for suffix in ('', '-wal', '-shm', '-journal'):
                member = path.with_name(path.name + suffix)
                try:
                    if not member.is_symlink():
                        sizes[suffix or 'main'] = member.stat().st_size
                except FileNotFoundError:
                    continue
            details['source_file_bytes'] = sizes
            facts = sqlite_metadata(output, kind, day)
            compress(output, folder / f'{kind}.sqlite.gz')
            expected = INDEX_PRODUCTS if kind == 'market' else facts['requested_symbols']
            missing_samples = sorted(set(expected) - set(facts['samples']))
            state = 'available' if facts['samples'] and not missing_samples else 'partial'
            return dict(state=state, capture=details, sqlite_bytes=output.stat().st_size, facts=facts,
                        missing_samples=missing_samples)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        return dict(state='unreadable', reason=str(error))


def runtime_source(folder, root, day, market, reviewed):
    path = root / 'collector-runtime.sqlite'
    if not path.exists() and not path.is_symlink():
        return dict(state='missing', reason='Runtime_database_absent'), {}
    market_facts = market.get('facts', {})
    runs = [row['run_id'] for row in market_facts.get('runs', [])]
    columns = market_facts.get('tables', {}).get('market_bars', {})
    try:
        snapshot = read_worker('runtime', path, day=day, runs=runs, reviewed=reviewed,
                               bounds=[columns.get('min_receive_us'), columns.get('max_commit_us')])
        document = snapshot['document']
        facts = runtime_facts(document, day)
        missing = sorted(set(runs) - set(facts['runs']))
        save(folder, 'runtime.json', document)
        partial = bool(missing or not facts['rows'])
        return dict(state='partial' if partial else 'available', missing_market_runs=missing,
                    facts=facts, capture=dict(cutoff_at=snapshot['cutoff_at'], method='read_transaction')), document['generations']
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        return dict(state='unreadable', reason=str(error)), {}


def calendars(folder, directory, day, deployment):
    result = {}
    try:
        filename = f'{day[:4]}.json'
        path = regular(directory, filename)
        content = path.read_bytes()
        calendar = Calendar(path, content=content)
        if not calendar.data['exchanges'].get('CFFEX') or not calendar.start <= parse_day(day) <= calendar.end:
            raise ValueError('CFFEX Calendar coverage unknown')
        result['ctp_version'] = calendar.data['version']
        (folder / 'calendar').mkdir(exist_ok=True)
        (folder / 'calendar' / filename).write_bytes(content)
    except (OSError, ValueError) as error:
        result['ctp_reason'] = str(error)
    year = int(day[:4])
    if year in CLOSURES:
        rules = dict(year=year, closures=CLOSURES[year], timezone='Asia/Shanghai',
                     continuous=[['09:30', '11:30'], ['13:00', '14:57']])
        result['stock_version'] = digest(encode(rules))
        save(folder, 'calendar/stock.json', dict(version=result['stock_version'], rules=rules))
    result['state'] = ('available' if deployment['calendar_version_bound'] and
                       'ctp_version' in result and 'stock_version' in result else 'partial')
    return result


def universe_projection(manifest, original_hash):
    top = ('schema_version', 'generation', 'scope', 'updated_us', 'requested_day', 'requested_days', 'complete')
    fields = ('exchange', 'requested_day', 'data_date', 'verified', 'stale', 'completeness',
              'discovered_count', 'discovered_ids', 'missing_months', 'added', 'removed', 'retained')
    item_fields = ('id', 'month', 'expiry', 'effective_expiry', 'expiry_source', 'strike', 'side')
    result = {key: manifest[key] for key in top if key in manifest}
    result['source_sha256'] = original_hash
    result['products'] = {}
    for product, entry in manifest.get('products', {}).items():
        if product not in INDEX_PRODUCTS:
            continue
        result['products'][product] = {key: entry[key] for key in fields if key in entry}
        result['products'][product]['instruments'] = [
            {key: row[key] for key in item_fields if key in row}
            for row in entry.get('instruments', [])]
    return result


def universe_source(folder, root, market, generations):
    runs = market.get('facts', {}).get('runs', [])
    bound = {}
    for run in runs:
        generation = generations.get(run['run_id'])
        if not generation:
            continue
        prefix = f'universe/generations/{generation}'
        try:
            manifest_path = regular(root, f'{prefix}/manifest.json')
            manifest = json_file(manifest_path)
            instruments = regular(root, f'{prefix}/instruments.txt').read_text()
            if (manifest['generation'] != generation or len(instruments) > 256_000
                    or sorted(instruments.splitlines()) != run['instruments']):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        save(folder, f'universe/{generation}/manifest.json',
             universe_projection(manifest, file_digest(manifest_path)))
        (folder / f'universe/{generation}/instruments.txt').write_text(instruments)
        bound[run['run_id']] = generation
    return dict(state='available' if runs and len(bound) == len(runs) else 'partial', run_generations=bound,
                unbound_runs=sorted(row['run_id'] for row in runs if row['run_id'] not in bound))


def validate_publication(day, entry):
    stage = entry['stage']
    earliest = datetime.combine(parse_day(day), wall_time(16), ZONE)
    if stage == 'review':
        earliest = datetime.combine(parse_day(day) + timedelta(days=1), wall_time(8, 40), ZONE)
    if (stage not in ('close', 'review') or not re.fullmatch(DIGEST, entry['revision'])
            or type(entry['readable']) is not bool or type(entry['cutoff_us']) is not int
            or type(entry['attempted_us']) is not int
            or not int(earliest.timestamp() * 1e6) <= entry['cutoff_us'] <= entry['attempted_us']):
        raise ValueError('invalid observer publication')


def observer_source(folder, state, day, deployment, *, config=None, cutoff=None, sources=None):
    if state is None:
        return dict(state='disabled', quality='UNKNOWN', reason='observer_directory_not_configured')
    relative = f'reports/{day}/v2'
    directory = state / relative
    if not directory.exists():
        return dict(state='missing', quality='UNKNOWN', reason='no_published_daily_report')
    journal = directory / 'history'
    issues, entries = [], []
    if config is not None:
        verified, errors = history(config, parse_day(day), cutoff)
        selected, _ = latest_readable(verified)
        unverified, failures = evidence_after(selected, verified, errors)
        confirmed_failure = bool(failures)
        known_runs = {'ctp': set(), 'stock': set()}
        if verified:
            last_cutoff = max(entry['cutoff_us'] for entry, _ in verified)
            samples, _, _ = evidence_for(config, parse_day(day), last_cutoff)
            session = config.get('session')
            for sample in samples:
                container = sample.get('container', {})
                if (container.get('image_sha') != config['image_sha']
                        or container.get('revision') != config['collection_revision']
                        or session and 'session_id' in config
                        and (container.get('id'), container.get('started')) != (
                            session['container_id'], session['container_started'])):
                    continue
                for role in known_runs:
                    if run := (sample.get(role) or {}).get('run_id'):
                        known_runs[role].add(run)
        raw_runs = {'ctp': {row['run_id'] for row in sources['market'].get('facts', {}).get('runs', [])},
                    'stock': set(sources['stock'].get('facts', {}).get('runs', []))}
        if any(raw_runs[role] - known_runs[role] for role in known_runs):
            issues.append('archive_source_run_unverified')
        if unverified:
            issues.append('observer_publication_unverified')
        if errors and not verified:
            issues.append('observer_publication_unverified')
        entries = [(publication_name(encode_publication(entry))[:-5], entry, report) for entry, report in verified]
        return project_observer(folder, state, relative, day, deployment, issues, entries,
                                confirmed_failure=confirmed_failure)
    for path in sorted(journal.glob('*.json')):
        try:
            record = regular(state, f'{relative}/history/{path.name}')
            if not re.fullmatch(DIGEST, path.stem) or file_digest(record) != path.stem:
                raise ValueError('publication hash mismatch')
            entry = json_file(record)
            validate_publication(day, entry)
            entries.append((path.stem, entry, None))
        except (OSError, ValueError, KeyError, TypeError):
            issues.append('unverified_publication_record')
    for stage in ('close', 'review'):
        choices = [row for row in entries if row[1]['stage'] == stage]
        try:
            pointer = json_file(regular(state, f'{relative}/{stage}.json'))
            validate_publication(day, pointer)
            if pointer['stage'] != stage or not any(pointer == entry for _, entry, _ in choices):
                issues.append(f'{stage}_unverified_pointer')
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            issues.append(f'{stage}_invalid_pointer')
    return project_observer(folder, state, relative, day, deployment, issues, entries)


def project_observer(folder, state, relative, day, deployment, issues, entries, *, confirmed_failure=False):
    reports, qualities = {}, {}
    for stage in ('close', 'review'):
        choices = [row for row in entries if row[1]['stage'] == stage]
        if not choices:
            continue
        name, entry, report = max(choices, key=lambda row: rank(row[1]))
        revision = entry['revision']
        try:
            path = regular(state, f'{relative}/revisions/{revision}.json')
            if report is None:
                report = json_file(path)
            if (file_digest(path) != revision or report['schema'] != 2 or report['date'] != day
                    or report['scope']['kind'] != 'daily' or report['publication']['stage'] != stage
                    or report['cutoff_us'] != entry['cutoff_us']
                    or report['scope']['collection_revision'] != deployment['collection_revision']
                    or (deployment['image'] and report['scope']['image_sha'] != deployment['image'])
                    or not re.fullmatch(r'[a-f0-9]{40}', report['observer_revision'])
                    or report['quality'] not in ('PASS', 'WARN', 'FAIL', 'UNKNOWN')):
                raise ValueError('report identity mismatch')
            # The publisher's report stays linked by its original digest. Carry only approved
            # fields because diagnostic free text can contain paths or upstream responses.
            projection = {key: report[key] for key in (
                'schema', 'date', 'cutoff_us', 'observer_revision', 'quality',
                'complete_observation_day', 'reliability_accepted', 'full_trading_session_elapsed')}
            projection['watermarks'] = {}
            for source, names in (
                    ('ctp', ('id', 'committed_us')), ('stock', ('batch_id', 'completed_batch_id', 'quote_id'))):
                watermark = report.get(source, {}).get('watermark')
                if isinstance(watermark, dict):
                    projection['watermarks'][source] = {
                        key: watermark[key] for key in names if type(watermark.get(key)) is int}
            projection['publication_revision'] = revision
            projection['collection_revision'] = deployment['collection_revision']
            projection['publication_sha256'] = name
            if 'observation_session_id' in deployment:
                projection['observation_session_id'] = deployment['observation_session_id']
            if any(type(projection[key]) is not bool for key in (
                    'complete_observation_day', 'reliability_accepted', 'full_trading_session_elapsed')):
                raise ValueError('invalid observer summary flags')
            save(folder, f'observer/{stage}-publication.json',
                 {key: entry[key] for key in ('revision', 'stage', 'cutoff_us', 'attempted_us', 'readable')})
            save(folder, f'observer/{stage}-report.json', projection)
            reports[stage] = revision
            qualities[stage] = projection['quality']
            if not entry['readable'] or not projection['complete_observation_day']:
                issues.append(f'{stage}_partial_observation')
        except (OSError, ValueError, KeyError, TypeError):
            issues.append(f'{stage}_unverified_report')
    quality = 'FAIL' if confirmed_failure else qualities.get('review', qualities.get('close', 'UNKNOWN'))
    if any('unverified' in issue or 'invalid' in issue for issue in issues) and quality != 'FAIL':
        quality = 'UNKNOWN'
    return dict(state='available' if reports and not issues else 'partial', reports=reports,
                quality=quality, issues=sorted(set(issues)))


def configured_observer(settings, day):
    """Resolve a trading date to a registered session, retaining the legacy explicit-root interface."""
    state = settings.observer_dir
    selector = getattr(settings, 'observer_session', None)
    if state is None:
        return None, None, None
    if not (selector or (state / 'session.json').exists() or (state / 'sessions').exists()
            or (state / 'config.json').exists()):
        return state, None, None
    try:
        if selector and selector != 'auto':
            session_path(state, selector)  # Validate even when the registry is empty.
        states = [state, *sorted((state / 'sessions').glob('*'))]
        day = parse_day(day)
        matches = []
        for path in states:
            if (meta := session_metadata(path)) and owns_date(meta, day):
                matches.append((path, meta))
        if len(matches) > 1:
            return None, None, 'multiple_observation_sessions_for_date'
        if matches:
            path, meta = matches[0]
            if not full_date(meta, day):
                return None, None, 'observation_session_boundary'
            if selector not in (None, 'auto', meta['id']):
                return None, None, 'observation_session_date_mismatch'
        elif selector in (None, 'auto') and not (state / 'session.json').exists() and (state / 'config.json').exists():
            path = state
        else:
            return None, None, 'no_observation_session_for_date'
        config = read_config(path / 'config.json')
        if (config['deployment_root'] != settings.source_root.resolve()
                or settings.collection_revision not in (None, config['collection_revision'])
                or settings.image not in (None, config['image_sha'])):
            return None, None, 'observation_deployment_scope_mismatch'
        return path, config, None
    except (OSError, ValueError, TypeError, KeyError):
        return None, None, 'observation_session_metadata_unverified'


def collect(folder, settings, day, now, *, recover_inputs=None):
    root = settings.source_root
    reviewed = now >= datetime.combine(parse_day(day) + timedelta(days=1), wall_time(8, 40), ZONE)
    observer_dir, observer_config, association_issue = configured_observer(settings, day)
    revision, image = settings.collection_revision, settings.image
    if observer_config:
        revision, image = observer_config['collection_revision'], observer_config['image_sha']
    elif association_issue:
        revision = image = None
    deployment = dict(collection_revision=revision, image=image,
                      calendar_version_bound=bool(settings.calendar_bound and revision))
    if observer_config and (meta := observer_config.get('session')):
        deployment.update(observation_session_id=meta['id'], observation_session_state='date_matched')
    elif association_issue:
        deployment['observation_session_state'] = 'ambiguous'
    automatic = getattr(settings, 'automatic', False)
    sources = {'market': daily_source(folder, root / 'data', day, 'market', automatic=automatic)}
    sources['stock'] = (dict(state='disabled', reason='explicitly_disabled') if settings.stock_disabled
                        else daily_source(folder, root / 'stock-data', day, 'stock', automatic=automatic))
    if recover_inputs:
        recover_inputs(folder, sources)
    sources['runtime'], generations = runtime_source(folder, root / 'data', day, sources['market'], reviewed)
    sources['universe'] = universe_source(folder, root / 'data', sources['market'], generations)
    sources['calendar'] = calendars(folder, settings.calendar_dir, day, deployment)
    if association_issue:
        sources['observer'] = dict(state='partial', quality='UNKNOWN', reason=association_issue)
    else:
        sources['observer'] = observer_source(folder, observer_dir, day, deployment, config=observer_config,
                                              cutoff=int(now.timestamp() * 1_000_000), sources=sources)
        if observer_config and 'archive_source_run_unverified' in sources['observer'].get('issues', []):
            deployment['observation_session_state'] = 'unbound'
        if observer_config and (sources['observer']['state'] == 'missing' or
                                any('unverified' in issue for issue in sources['observer'].get('issues', []))):
            deployment['observation_session_state'] = 'unbound'
    save(folder, 'provenance.json', dict(trading_day=day, deployment=deployment,
                                        market_runs=sources['market'].get('facts', {}).get('runs', []),
                                        stock_runs=sources['stock'].get('facts', {}).get('runs', [])))
    files = [metadata(path, path.relative_to(folder).as_posix()) for path in sorted(folder.rglob('*')) if path.is_file()]
    return dict(schema_version=1, trading_day=day, stage='reviewed' if reviewed else 'provisional',
                deployment=deployment, sources=sources, files=files)
