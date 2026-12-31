"""WP08 archive v1 format and independent payload verification."""
from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3

from data_provider.contract_coverage import match_id
from data_provider.market_calendar import Calendar, INDEX_PRODUCTS, parse_day
from data_provider.runtime_status import RUNTIME_SCHEMA_FINGERPRINT, _validate
from scripts.archive_sources import open_ro

DIGEST = r'[a-f0-9]{64}'
REVISION = r'r[0-9]{8}-' + DIGEST
SAFE_FILE = re.compile(
    r'(market|stock)\.sqlite\.gz|runtime\.json|provenance\.json|calendar/[0-9]{4}\.json|'
    r'calendar/stock\.json|universe/[a-f0-9]{32}/(manifest\.json|instruments\.txt)|'
    r'observer/(close|review)-(publication|report)\.json')
STATES = {'available', 'missing', 'disabled', 'unreadable', 'partial'}


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':')) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(block)
    return hasher.hexdigest()


def regular(root, relative):
    relative = PurePosixPath(relative)
    if relative.is_absolute() or not relative.parts or '..' in relative.parts:
        raise ValueError('path outside archive')
    if root.is_symlink():
        raise ValueError('symlink archive root')
    path = root
    for part in relative.parts:
        path /= part
        if path.is_symlink():
            raise ValueError('symlink payload')
    if not path.is_file():
        raise FileNotFoundError(relative.name)
    return path


def metadata(path, relative):
    return dict(path=relative, bytes=path.stat().st_size, sha256=file_digest(path))


def json_file(path, limit=16 * 1024**2):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError('duplicate JSON keys')
        return value

    with path.open('rb') as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError('JSON exceeds size limit')
    value = json.loads(content, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError('expected JSON object')
    return value


def sqlite_metadata(path, kind, day):
    if any(path.with_name(path.name + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('independent copy has SQLite sidecars')
    with closing(open_ro(path, immutable=True)) as db:
        if [row[0] for row in db.execute('PRAGMA integrity_check')] != ['ok']:
            raise ValueError('SQLite integrity_check failed')
        if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ValueError('SQLite foreign_key_check failed')
        version = db.execute('PRAGMA user_version').fetchone()[0]
        structure = [tuple(row) for row in db.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]
        schema_hash = digest(encode(structure))
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if kind == 'market':
            identity = [tuple(row) for row in db.execute('SELECT singleton,trading_day,schema_version,'
                                                        'bar_interval_us,close_grace_us FROM dataset')]
            if (version != 2 or db.execute('PRAGMA application_id').fetchone()[0] != 1145914161
                    or identity != [(1, day, 2, 15_000_000, 1_000_000)]
                    or tables != {'dataset', 'runs', 'market_bars', 'sqlite_sequence'}
                    or not any(tuple(row)[2:5] in (('runs', 'run_id', 'run_id'), ('runs', 'run_id', None))
                               for row in db.execute('PRAGMA foreign_key_list(market_bars)'))
                    or db.execute('SELECT 1 FROM market_bars WHERE TradingDay IS NOT ? LIMIT 1', (day,)).fetchone()):
                raise ValueError('invalid Market dataset or schema')
            columns = dict(zip(('rows', 'min_event_us', 'max_event_us', 'max_id', 'max_commit_us',
                                'min_receive_us'), db.execute(
                'SELECT count(*),min(first_event_us),max(last_event_us),max(id),max(committed_us),'
                'min(first_received_us) FROM market_bars').fetchone()))
            samples = {}
            for row in db.execute('SELECT InstrumentID,count(*) FROM market_bars GROUP BY InstrumentID ORDER BY InstrumentID'):
                match = match_id(row[0])
                if match and match[1] in INDEX_PRODUCTS and match[1] not in samples:
                    bar = db.execute('SELECT id,bucket_start_us,run_id,committed_us FROM market_bars '
                                     'WHERE InstrumentID=? ORDER BY bucket_start_us DESC,id DESC LIMIT 1', (row[0],)).fetchone()
                    samples[match[1]] = dict(instrument=row[0], rows=row[1], bar=dict(bar))
            runs = [dict(row) for row in db.execute('SELECT * FROM runs ORDER BY run_id')]
            for run in runs:
                run['instruments'] = sorted(filter(None, run['instruments'].split(',')))
            return dict(schema=version, schema_sha256=schema_hash, tables={'market_bars': columns, 'runs': {'rows': len(runs)},
                                                'dataset': {'rows': 1}}, runs=runs, samples=samples)

        stock_fk = {tuple(row)[2:5] for row in db.execute('PRAGMA foreign_key_list(observations)')}
        if (version != 1 or tables != {'batches', 'quotes', 'observations'}
                or not {('batches', 'batch_id', 'id'), ('quotes', 'quote_id', 'id')} <= stock_fk
                or db.execute('SELECT 1 FROM quotes WHERE trading_day IS NOT ? OR source IS NOT ? LIMIT 1',
                              (day, 'TickFlow')).fetchone()):
            raise ValueError('invalid TickFlow dataset or schema')
        from stock_collector.calendar import shanghai_time
        batches = list(db.execute('SELECT id,run_id,requested_ms,committed_ms,symbols FROM batches'))
        if any(shanghai_time(row['requested_ms']).strftime('%Y%m%d') != day for row in batches):
            raise ValueError('TickFlow batch date mismatch')
        samples = {row['symbol']: dict(row) for row in db.execute(
            'SELECT symbol,count(*) AS rows,min(source_ms) AS first_ms,max(source_ms) AS last_ms,max(id) AS max_id '
            'FROM quotes GROUP BY symbol ORDER BY symbol')}
        return dict(schema=version, schema_sha256=schema_hash, tables={
            'batches': dict(db.execute('SELECT count(*) AS rows,max(id) AS max_id,min(requested_ms) AS first_ms,'
                                      'max(requested_ms) AS last_ms,max(committed_ms) AS max_commit_ms,'
                                      'max(CASE WHEN committed_ms IS NOT NULL THEN id END) AS max_commit_id FROM batches').fetchone()),
            'quotes': dict(db.execute('SELECT count(*) AS rows,max(id) AS max_id,min(source_ms) AS first_ms,'
                                     'max(source_ms) AS last_ms FROM quotes').fetchone()),
            'observations': dict(db.execute('SELECT count(*) AS rows,max(batch_id) AS last_batch FROM observations').fetchone()),
        }, runs=sorted({row['run_id'] for row in batches}),
            requested_symbols=sorted({code for row in batches for code in json.loads(row['symbols'])}), samples=samples)


def compress(source, output):
    with source.open('rb') as stream, output.open('xb') as target, gzip.GzipFile(
            filename='', fileobj=target, mode='wb', compresslevel=3, mtime=0) as archive:
        shutil.copyfileobj(stream, archive, 1024**2)


def extract(source, target, expected_bytes):
    remaining = expected_bytes
    with gzip.open(source, 'rb') as stream, target.open('xb') as output:
        for block in iter(lambda: stream.read(min(1024**2, remaining + 1)), b''):
            remaining -= len(block)
            if remaining < 0:
                raise ValueError('expanded payload exceeds manifest')
            output.write(block)
    if remaining:
        raise ValueError('expanded payload size mismatch')


def identity(manifest):
    sources = {key: {name: value for name, value in row.items() if name not in ('capture',)}
               for key, row in manifest['sources'].items()}
    return digest(encode({key: value for key, value in manifest.items()
                          if key in ('schema_version', 'trading_day', 'stage', 'files', 'deployment')}
                         | {'sources': sources}))


def read_manifest(root, day, revision):
    path = regular(root, 'manifest.json')
    checksum = regular(root, 'manifest.sha256')
    if (path.stat().st_size > 4 * 1024**2 or checksum.stat().st_size != 65
            or checksum.read_text('ascii').strip() != file_digest(path)):
        raise ValueError('manifest SHA-256 mismatch')
    manifest = json_file(path, 4 * 1024**2)
    if (manifest['schema_version'] != 1 or manifest['trading_day'] != day or manifest['revision'] != revision
            or not re.fullmatch(REVISION, revision) or revision.split('-', 1)[1] != identity(manifest)
            or manifest['stage'] not in ('provisional', 'reviewed')):
        raise ValueError('invalid manifest identity')
    files = manifest['files']
    names = [item['path'] for item in files]
    if len(names) > 100 or len(set(names)) != len(names) or 'provenance.json' not in names:
        raise ValueError('invalid manifest file list')
    for item in files:
        if (not SAFE_FILE.fullmatch(item['path']) or type(item['bytes']) is not int or item['bytes'] <= 0
                or not re.fullmatch(DIGEST, item['sha256'])):
            raise ValueError('invalid file entry')
    sources = manifest['sources']
    roles = {'market', 'stock', 'runtime', 'calendar', 'universe', 'observer'}
    if set(sources) != roles or any(row['state'] not in STATES for row in sources.values()):
        raise ValueError('invalid source states')
    for kind, payload in [('market', 'market.sqlite.gz'), ('stock', 'stock.sqlite.gz'), ('runtime', 'runtime.json')]:
        has_payload = payload in names
        if (has_payload != ('facts' in sources[kind])
                or (sources[kind]['state'] == 'available' and not has_payload)
                or (has_payload and sources[kind]['state'] not in ('available', 'partial'))):
            raise ValueError('source and payload mismatch')
    return manifest


def runtime_facts(document, day):
    if (document['schema_version'] != 1 or document['source_schema'] != RUNTIME_SCHEMA_FINGERPRINT
            or document['trading_day'] != day or document['start_us'] >= document['end_us']):
        raise ValueError('invalid Runtime slice identity')
    runs = {row['run_id']: row for row in document['runs']}
    snapshots = document['snapshots']
    keys = {(row['run_id'], row['interval_start_us']) for row in snapshots}
    if (len(runs) != len(document['runs']) or len(keys) != len(snapshots)
            or any(not re.fullmatch(r'[a-f0-9]{32}', key) for key in runs)
            or any(row['run_id'] not in runs or row['interval_start_us'] % 15_000_000
                   or row['interval_end_us'] != row['interval_start_us'] + 15_000_000
                   or row['observed_us'] < row['interval_end_us']
                   or row['interval_start_us'] >= document['end_us']
                   or row['interval_end_us'] <= document['start_us'] for row in snapshots)):
        raise ValueError('invalid Runtime Run or window association')
    current = document['current']
    if current:
        if current['run_id'] not in runs or current['trading_day'] != day:
            raise ValueError('invalid Runtime current Run')
        _validate(current, document['instruments'])
    return dict(schema=RUNTIME_SCHEMA_FINGERPRINT, runs=sorted(runs), rows=len(snapshots),
                min_interval_us=min((row['interval_start_us'] for row in snapshots), default=None),
                max_interval_us=max((row['interval_end_us'] for row in snapshots), default=None),
                max_observed_us=max((row['observed_us'] for row in snapshots), default=None),
                heartbeat_us=current['heartbeat_us'] if current else None)


def verify(root, day, revision, target):
    manifest = read_manifest(root, day, revision)
    files = {entry['path']: entry for entry in manifest['files']}
    actual = set()
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError('unexpected symlink')
            if name in names:
                actual.add(path.relative_to(root).as_posix())
    if actual != {*files, 'manifest.json', 'manifest.sha256'}:
        raise ValueError('missing or unexpected archive files')
    for name, entry in files.items():
        path = regular(root, name)
        if metadata(path, name) != entry:
            raise ValueError(f'file integrity check failed: {name}')
        if name.endswith('.sqlite.gz'):
            kind = name.split('.')[0]
            source = manifest['sources'][kind]
            destination = target / ('market' if kind == 'market' else 'stock') / (day + '.sqlite')
            destination.parent.mkdir(parents=True, exist_ok=True)
            extract(path, destination, source['sqlite_bytes'])
            if sqlite_metadata(destination, kind, day) != source['facts']:
                raise ValueError(f'{kind} facts disagree with manifest')
        else:
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
    if 'runtime.json' in files:
        document = json_file(target / 'runtime.json')
        if runtime_facts(document, day) != manifest['sources']['runtime']['facts']:
            raise ValueError('Runtime facts disagree with manifest')
        runtime_runs = {row['run_id']: row for row in document['runs']}
        market_runs = manifest['sources']['market'].get('facts', {}).get('runs', [])
        missing = sorted({run['run_id'] for run in market_runs} - runtime_runs.keys())
        if missing != manifest['sources']['runtime'].get('missing_market_runs', []):
            raise ValueError('unrecorded Runtime Run gaps')
        for row in market_runs:
            match = runtime_runs.get(row['run_id'])
            if match and (any(match[key] != row[key] for key in ('started_us', 'source'))
                          or sorted(json.loads(match['instruments'])) != row['instruments']):
                raise ValueError('Market and Runtime Run identity conflict')
    verify_references(target, files, manifest)
    if (target / 'market').is_dir():
        (target / 'market' / '.collector.lock').touch()
    return manifest


def verify_references(target, files, manifest):
    sources = manifest['sources']
    capture = json_file(target / 'provenance.json')
    if (capture['deployment'] != manifest['deployment'] or capture['trading_day'] != manifest['trading_day']
            or any(capture[key + '_runs'] != sources[key].get('facts', {}).get('runs', [])
                   for key in ('market', 'stock'))):
        raise ValueError('provenance identity mismatch')
    calendar = f'calendar/{manifest["trading_day"][:4]}.json'
    if calendar in files:
        if Calendar(target / calendar).data['version'] != sources['calendar']['ctp_version']:
            raise ValueError('Calendar version mismatch')
    if 'calendar/stock.json' in files:
        stock = json_file(target / 'calendar/stock.json')
        if (stock['version'] != sources['calendar']['stock_version']
                or stock['version'] != digest(encode(stock['rules']))):
            raise ValueError('stock Calendar version mismatch')
    market_runs = {row['run_id']: row for row in sources['market'].get('facts', {}).get('runs', [])}
    for run, generation in sources['universe'].get('run_generations', {}).items():
        directory = target / 'universe' / generation
        manifest_path = regular(directory, 'manifest.json')
        instruments_path = regular(directory, 'instruments.txt')
        if (json_file(manifest_path)['generation'] != generation or run not in market_runs
                or sorted(instruments_path.read_text().splitlines()) != market_runs[run]['instruments']):
            raise ValueError('Universe generation does not bind to Market Run')
    for stage, revision in sources['observer'].get('reports', {}).items():
        publication = regular(target, f'observer/{stage}-publication.json')
        report_path = regular(target, f'observer/{stage}-report.json')
        entry = json_file(publication)
        report = json_file(report_path)
        if (report['publication_revision'] != revision or entry['revision'] != revision or entry['stage'] != stage
                or report['date'] != manifest['trading_day'] or report['cutoff_us'] != entry['cutoff_us']
                or report.get('observation_session_id') != manifest['deployment'].get('observation_session_id')):
            raise ValueError('observer publication does not bind to report')
