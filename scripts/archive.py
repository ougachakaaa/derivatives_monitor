"""Trading-day archive CLI. Archive and restore roots must be independent of producers."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid

from data_provider.market_calendar import Calendar, DEFAULT_DIRECTORY, ZONE, parse_day
from scripts.archive_collect import collect, save
from scripts.archive_format import (DIGEST, REVISION, encode, file_digest, identity, json_file,
                                    read_manifest, regular, verify)
from scripts.archive_sources import shared_lock


ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error, subprocess.SubprocessError)
RECEIPT_CHECKS = ('file_hashes', 'sqlite_integrity', 'foreign_keys', 'dataset', 'watermarks', 'provenance', 'samples')
SSH = 'ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8'
REMOTE = re.compile(r'([A-Za-z0-9][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*:/[^\r\n]+')


def dates(args):
    if args.date and (args.first or args.last):
        raise ValueError('use --date or --from and --to')
    if args.date:
        return [parse_day(args.date).strftime('%Y%m%d')]
    if not args.first or not args.last:
        raise ValueError('specify --date or both --from and --to')
    first, last = map(parse_day, (args.first, args.last))
    distance = (last - first).days
    if not 0 <= distance <= 366:
        raise ValueError('expected ordered date range of at most 367 days')
    return [(first + timedelta(days=index)).strftime('%Y%m%d') for index in range(distance + 1)]


def trading_day(directory, day):
    try:
        filename = f'{day[:4]}.json'
        calendar = Calendar(regular(directory, filename))
        date = parse_day(day)
        if not calendar.start <= date <= calendar.end:
            return 'calendar_unknown'
        records = calendar.data['exchanges']['CFFEX']['days']
        return 'expected' if any(row['trading_day'] == day for row in records) else 'closed'
    except (OSError, ValueError, KeyError):
        return 'calendar_unknown'


def independent(first, second):
    left, right = first.resolve(), second.resolve()
    if left == right or left in right.parents or right in left.parents:
        raise ValueError('source and destination trees must be independent')


def ensure_directory(path):
    if path.is_symlink():
        raise ValueError('symlink directory')
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def day_lock(directory):
    fd = os.open(directory / '.archive.lock', os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def flush_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(staged, destination):
    if destination.exists() or destination.is_symlink():
        raise ValueError('published location already exists')
    for directory, _, files in os.walk(staged, topdown=False):
        for name in files:
            with (Path(directory) / name).open('rb') as stream:
                os.fsync(stream.fileno())
        flush_directory(directory)
    staged.rename(destination)
    flush_directory(destination.parent)


class ArchiveSource:
    def __init__(self, source):
        self.remote = str(source) if REMOTE.fullmatch(str(source)) else None
        self.local = None if self.remote else Path(source)

    def revisions(self, day):
        if self.remote:
            # Enumerate a verified day directory. rsync's secluded arguments keep paths out of shell syntax.
            result = subprocess.run(['rsync', '--list-only', '--protect-args', '--timeout=15', '-e', SSH,
                                     '--', f'{self.remote.rstrip("/")}/{day}/'],
                                    capture_output=True, text=True, timeout=25)
            if result.returncode == 23 and 'No such file or directory' in result.stderr:
                return []
            result.check_returncode()
            names = [line.split()[-1] for line in result.stdout.splitlines() if line.startswith('d')]
        else:
            path = self.local / day
            if path.is_symlink():
                raise ValueError('symlink trading day')
            names = [item.name for item in path.iterdir()] if path.is_dir() else []
        revisions = sorted(name for name in names if re.fullmatch(REVISION, name))
        if len({name[:9] for name in revisions}) != len(revisions):
            raise ValueError('conflicting archive revision numbers')
        return revisions

    def transfer(self, day, revision, relative, target, resume=False):
        if target.is_symlink() or any(parent.is_symlink() for parent in target.parents):
            raise ValueError('symlink transfer destination')
        target.parent.mkdir(parents=True, exist_ok=True)
        if self.remote:
            source = f'{self.remote.rstrip("/")}/{day}/{revision}/{relative}'
            command = ['rsync', '--protect-args', '--no-links', '--timeout=30', '--partial', '-e', SSH]
            if resume:
                command.append('--append-verify')
            subprocess.run([*command, '--', source, str(target)], check=True, timeout=1800)
            return
        source = regular(self.local, f'{day}/{revision}/{relative}')
        with source.open('rb') as stream:
            offset = target.stat().st_size if resume and target.is_file() else 0
            if 0 < offset < source.stat().st_size:
                stream.seek(offset)
                with target.open('ab') as output:
                    shutil.copyfileobj(stream, output, 1024**2)
            else:
                with target.open('wb') as output:
                    shutil.copyfileobj(stream, output, 1024**2)


def latest(source, day):
    return next(iter(reversed(source.revisions(day))), None)


def valid_local(root, day, revision):
    with tempfile.TemporaryDirectory(prefix='.verify-', dir=root.parent) as temporary:
        return verify(root, day, revision, Path(temporary))


def receipt(directory, archive, manifest):
    day = manifest['trading_day']
    revision = manifest['revision']
    parent = ensure_directory(directory / '.receipts' / day)
    temporary = parent / f'.{uuid.uuid4().hex}.tmp'
    temporary.write_bytes(encode(dict(schema_version=1, trading_day=day, revision=revision,
                                      verified_at=datetime.now(ZONE).isoformat(), result='PASS',
                                      checks=RECEIPT_CHECKS,
                                      manifest_sha256=file_digest(archive / 'manifest.json'))))
    with temporary.open('rb') as stream:
        os.fsync(stream.fileno())
    os.replace(temporary, parent / (revision + '.json'))
    flush_directory(parent)


def create(args, day, now):
    directory = ensure_directory(args.store / day)
    with day_lock(directory), tempfile.TemporaryDirectory(prefix='.create-', dir=directory) as temporary:
        staged = Path(temporary) / 'payload'
        staged.mkdir()
        previous = latest(ArchiveSource(args.store), day)
        automatic = getattr(args, 'automatic', False)
        previous_path = directory / previous if previous else None
        old = None
        if automatic and previous:
            try:
                old = valid_local(previous_path, day, previous)
            except ERRORS:
                pass
        retained = []

        def recover_inputs(folder, sources):
            if old is None or parse_day(day) >= now.date():
                return
            for kind in ('market', 'stock'):
                prior = old['sources'][kind]
                if sources[kind]['state'] in ('missing', 'unreadable') and prior['state'] == 'available':
                    filename = f'{kind}.sqlite.gz'
                    shutil.copyfile(regular(previous_path, filename), folder / filename)
                    sources[kind] = prior
                    retained.append(kind)

        manifest = collect(staged, args, day, now, recover_inputs=recover_inputs if automatic else None)
        if old and any(source['state'] == 'available' and manifest['sources'][kind]['state'] != 'available'
                       for kind, source in old['sources'].items() if kind != 'observer'):
            return dict(summary(old, 'retained', previous), reason='available_input_could_not_be_replaced',
                        candidate_states={kind: source['state'] for kind, source in manifest['sources'].items()})
        known = [manifest['sources'][source]['state'] for source in ('market', 'stock', 'runtime')]
        if all(state not in ('available', 'partial') for state in known):
            return dict(day=day, status='missing', sources=manifest['sources'])
        fingerprint = identity(manifest)
        if previous and previous.split('-', 1)[1] == fingerprint:
            published = directory / previous
            try:
                valid_local(published, day, previous)
            except ERRORS:
                pass
            else:
                return dict(summary(manifest, 'unchanged', previous), retained_inputs=retained)
        sequence = int(previous[1:9]) + 1 if previous else 1
        revision = f'r{sequence:08d}-{fingerprint}'
        manifest.update(revision=revision, previous_revision=previous, created_at=now.isoformat())
        manifest_path = save(staged, 'manifest.json', manifest)
        (staged / 'manifest.sha256').write_text(file_digest(manifest_path) + '\n')
        verify(staged, day, revision, Path(temporary) / 'check')
        publish(staged, directory / revision)
        return dict(summary(manifest, 'created', revision), retained_inputs=retained)


def summary(manifest, status, revision=None):
    states = {key: source['state'] for key, source in manifest['sources'].items()}
    limits = {key: {name: source[name] for name in ('reason', 'issues', 'missing_samples',
                                                    'missing_market_runs', 'unbound_runs') if source.get(name)}
              for key, source in manifest['sources'].items() if source['state'] != 'available'}
    return dict(day=manifest['trading_day'], revision=revision or manifest['revision'], status=status,
                stage=manifest['stage'], archive_integrity='verified' if status != 'listed' else 'unchecked',
                sources=states, limitations=limits, quality=manifest['sources']['observer'].get('quality', 'UNKNOWN'),
                partial=any(states[source] not in allowed for source, allowed in
                            [('market', ('available',)), ('stock', ('available', 'disabled')),
                             ('runtime', ('available',)), ('calendar', ('available',)),
                             ('universe', ('available',))]))


def pull(args, source, day, revision):
    directory = ensure_directory(args.store / day)
    with day_lock(directory):
        destination = directory / revision
        if destination.is_dir():
            try:
                manifest = valid_local(destination, day, revision)
            except ERRORS:
                pass
            else:
                receipt(args.store, destination, manifest)
                return summary(manifest, 'skipped')
        partial = ensure_directory(directory / ('.pull-' + revision))
        for name in ('manifest.json', 'manifest.sha256'):
            source.transfer(day, revision, name, partial / name)
        manifest = read_manifest(partial, day, revision)
        for entry in manifest['files']:
            relative = entry['path']
            target = partial / relative
            if target.is_file() and not target.is_symlink() and file_digest(target) == entry['sha256']:
                continue
            if target.is_file() and not target.is_symlink() and target.stat().st_size >= entry['bytes']:
                target.unlink()
            source.transfer(day, revision, relative, target, resume=True)
            if file_digest(regular(partial, relative)) != entry['sha256']:
                target.unlink()
                raise ValueError(f'download integrity check failed: {relative}')
        valid_local(partial, day, revision)
        if destination.exists() or destination.is_symlink():
            destination.rename(directory / ('.damaged-' + revision + '-' + uuid.uuid4().hex))
        publish(partial, destination)
        receipt(args.store, destination, manifest)
        return summary(manifest, 'downloaded')


def check_receipt(root, day, revision, archive, now):
    record = json_file(regular(root, f'.receipts/{day}/{revision}.json'))
    verified = datetime.fromisoformat(record['verified_at'])
    if (record['schema_version'] != 1 or record['trading_day'] != day or record['revision'] != revision
            or record['result'] != 'PASS' or record['manifest_sha256'] != file_digest(archive / 'manifest.json')
            or tuple(record['checks']) != RECEIPT_CHECKS or verified.tzinfo is None or verified > now):
        raise ValueError('verification receipt mismatch')


def cleanup(args, day, revision, now):
    directory = args.store / day
    archive = directory / revision
    with day_lock(directory):
        manifest = read_manifest(archive, day, revision)
        outcome = summary(manifest, 'blocked')
        if latest(ArchiveSource(args.store), day) != revision:
            return dict(outcome, reason='newer_revision_present', candidate_paths=[])
        outcome['candidate_paths'] = []
        if (manifest['stage'] != 'reviewed' or outcome['partial']
                or manifest['deployment'].get('observation_session_state') in ('ambiguous', 'unbound')):
            return dict(outcome, reason='provisional_or_necessary_source_unresolved')
        try:
            check_receipt(args.receipts, day, revision, archive, now)
        except ERRORS:
            return dict(outcome, reason='missing_or_invalid_latest_receipt')
        paths = [args.source_root / 'data' / (day + '.sqlite')]
        locks = [args.source_root / 'data' / '.collector.lock']
        if manifest['sources']['stock']['state'] == 'available':
            paths.append(args.source_root / 'stock-data' / (day + '.sqlite'))
            locks.append(paths[-1])
        try:
            with ExitStack() as stack:
                for lock in locks:
                    stack.enter_context(shared_lock(lock, required=True))
                tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix='.cleanup-', dir=directory))
                current = collect(Path(tmp), args, day, now)
                if identity(current) != identity(manifest):
                    return dict(outcome, reason='source_revision_changed_or_unreadable')
                valid_local(archive, day, revision)
        except ERRORS:
            return dict(outcome, reason='writer_active_or_safety_unproven')
        return dict(outcome, status='cleanup_candidate', candidate_paths=[str(path) for path in paths])


def list_archive(archive, day, revision):
    manifest = read_manifest(archive, day, revision)
    result = summary(manifest, 'listed')
    for entry in manifest['files']:
        path = regular(archive, entry['path'])
        if path.stat().st_size != entry['bytes']:
            raise ValueError(f'archive file size mismatch: {entry["path"]}')
    return result


def operate(args, day, now, source):
    session = trading_day(args.calendar_dir, day)
    if args.action == 'create':
        if session == 'closed' and not args.date:
            return dict(day=day, status='closed')
        if parse_day(day) > now.date():
            return dict(day=day, status='missing', reason='future_day')
        return create(args, day, now)
    revision = latest(source, day)
    if not revision:
        result = dict(day=day, status='closed' if session == 'closed' else 'missing', calendar=session)
        if args.action == 'list' and args.source_root:
            result['collected'] = {kind: (args.source_root / directory / (day + '.sqlite')).is_file()
                                   for kind, directory in (('market', 'data'), ('stock', 'stock-data'))}
        return result
    if args.action == 'pull':
        return pull(args, source, day, revision)
    archive = args.store / day / revision
    if args.action == 'list':
        return list_archive(archive, day, revision)
    if args.action == 'cleanup':
        return cleanup(args, day, revision, now)
    with day_lock(archive.parent):
        if args.action == 'verify':
            manifest = valid_local(archive, day, revision)
        else:
            parent = ensure_directory(args.output / day)
            destination = parent / revision
            with tempfile.TemporaryDirectory(prefix='.restore-', dir=parent) as temporary:
                staged = Path(temporary)
                manifest = verify(archive, day, revision, staged)
                for name in ('manifest.json', 'manifest.sha256'):
                    shutil.copyfile(archive / name, staged / name)
                publish(staged, destination)
        receipt(args.store, archive, manifest)
        return summary(manifest, 'verified' if args.action == 'verify' else 'restored')


def capacity(args):
    numerical = (args.runtime_per_day, args.observer_per_day, args.image_bytes, args.log_bytes,
                 args.os_reserve, args.safety_margin, args.disk_bytes)
    if any(value is not None and value < 0 for value in numerical) or args.disk_bytes == 0:
        raise ValueError('capacity inputs must be non-negative and disk budget must be positive')
    source = ArchiveSource(args.store)
    daily = []
    for directory in sorted(args.store.glob('[0-9]' * 8)):
        day = directory.name
        if trading_day(args.calendar_dir, day) == 'closed':
            continue
        revisions = source.revisions(day)
        if not revisions:
            continue
        manifests = [read_manifest(directory / revision, day, revision) for revision in revisions]
        current = manifests[-1]
        def source_size(kind):
            record = current['sources'][kind]
            sizes = record.get('capture', {}).get('source_file_bytes')
            return sum(sizes.values()) if sizes else record.get('sqlite_bytes')

        sizes = [sum(entry['bytes'] for entry in manifest['files'])
                 + (directory / manifest['revision'] / 'manifest.json').stat().st_size + 65
                 for manifest in manifests]
        daily.append(dict(day=day, market=source_size('market'), stock=source_size('stock'),
                          archives=sum(sizes), latest=sizes[-1],
                          comparable=current['sources']['market']['state'] == 'available'
                          and current['sources']['stock']['state'] in ('available', 'disabled')))
    series = {key: [row[key] for row in daily if row['comparable'] and row[key] is not None]
              for key in ('market', 'stock', 'archives', 'latest')}
    components = dict(runtime=args.runtime_per_day, observer=args.observer_per_day,
                      docker_image=args.image_bytes, docker_logs=args.log_bytes,
                      os_reserve=args.os_reserve, safety_margin=args.safety_margin)
    temp = max(series['latest'], default=0) + 2 * (max(series['market'], default=0) + max(series['stock'], default=0))
    estimates = {}
    for days in (1, 5, 10, 20):
        estimates[days] = {key: [min(value) * days, int(max(value) * 1.25) * days] if value else None
                           for key, value in series.items() if key != 'latest'}
        estimates[days].update({key: (value * days if key in ('runtime', 'observer') and value is not None else value)
                                for key, value in components.items()})
        estimates[days]['temporary_peak'] = temp if daily else None
        values = estimates[days].values()
        estimates[days]['high_bytes'] = (sum(item[1] if isinstance(item, list) else item for item in values)
                                         if all(item is not None for item in values) else None)
    high = estimates[10]['high_bytes']
    return dict(status='estimated' if high is not None else 'partial', unit='bytes', sample=daily,
                inputs=components, estimates=estimates, disk_budget_bytes=args.disk_bytes,
                ten_days='UNKNOWN' if high is None else ('FITS_ESTIMATE' if high <= args.disk_bytes else 'EXCEEDS_ESTIMATE'))


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='action', required=True)
    for name in ('list', 'create', 'pull', 'verify', 'restore', 'cleanup', 'capacity'):
        command = commands.add_parser(name)
        command.add_argument('--json', action='store_true')
        command.add_argument('--dest' if name == 'pull' else '--store', dest='store', type=Path, required=True)
        command.add_argument('--calendar-dir', type=Path, default=DEFAULT_DIRECTORY)
        if name != 'capacity':
            command.add_argument('--date')
            command.add_argument('--from', dest='first')
            command.add_argument('--to', dest='last')
        if name in ('create', 'cleanup', 'list'):
            command.add_argument('--source-root', type=Path, required=name != 'list')
        if name in ('create', 'cleanup'):
            command.add_argument('--observer-dir', type=Path)
            command.add_argument('--observer-session', help='session ID, m1-pilot, or auto')
            command.add_argument('--collection-revision')
            command.add_argument('--image')
            command.add_argument('--calendar-bound', action='store_true')
            command.add_argument('--stock-disabled', action='store_true')
        if name == 'pull':
            command.add_argument('--source', required=True)
        if name == 'restore':
            command.add_argument('--output', type=Path, required=True)
        if name == 'cleanup':
            command.add_argument('--dry-run', action='store_true', required=True)
            command.add_argument('--receipts', type=Path, required=True)
        if name == 'capacity':
            for flag in ('runtime-per-day', 'observer-per-day', 'image-bytes', 'log-bytes'):
                command.add_argument('--' + flag, type=int)
            command.add_argument('--os-reserve', type=int, default=8_000_000_000)
            command.add_argument('--safety-margin', type=int, default=8_000_000_000)
            command.add_argument('--disk-bytes', type=int, default=40_000_000_000)
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    now = datetime.now(ZONE)
    try:
        if args.action == 'capacity':
            estimate = capacity(args)
            print(json.dumps(estimate, ensure_ascii=False, indent=None if args.json else 2))
            return 0 if estimate['status'] == 'estimated' else 3
        days = dates(args)
        if args.action in ('create', 'cleanup'):
            if args.observer_session and not args.observer_dir:
                from scripts.observation_session import ROOT
                args.observer_dir = ROOT
            independent(args.source_root, args.store)
            if args.observer_dir:
                independent(args.observer_dir, args.store)
            if args.collection_revision and not re.fullmatch(r'[a-f0-9]{40}', args.collection_revision):
                raise ValueError('invalid collection revision')
            if args.image and not re.fullmatch('sha256:' + DIGEST, args.image):
                raise ValueError('invalid image digest')
        if args.action == 'cleanup':
            independent(args.store, args.receipts)
            independent(args.source_root, args.receipts)
        if args.action == 'restore':
            independent(args.store, args.output)
            for directory in (args.output.resolve(), *args.output.resolve().parents):
                if any((directory / marker).exists() for marker in ('.collector.lock', 'stock-config', 'config.ini')):
                    raise ValueError('restore destination overlaps an operational data tree')
        source = ArchiveSource(args.source if args.action == 'pull' else args.store)
        if args.action == 'pull' and source.local:
            independent(source.local, args.store)
    except ERRORS as error:
        if args.json:
            print(json.dumps(dict(error=str(error)), ensure_ascii=False))
            return 2
        cli.error(str(error))
    results = []
    for day in days:
        try:
            results.append(operate(args, day, now, source))
        except ERRORS as error:
            results.append(dict(day=day, status='failed', reason=str(error)))
    code = 0
    if any(row['status'] == 'failed' for row in results):
        code = 1
    elif any(row['status'] == 'missing' or row.get('partial') for row in results):
        code = 3
    if args.json:
        print(json.dumps(dict(schema_version=1, results=results), ensure_ascii=False))
    else:
        for row in results:
            extra = ' '.join(f'{key}={row[key]}' for key in ('revision', 'stage', 'quality', 'reason') if key in row)
            states = ', '.join(f'{key}={value}' for key, value in row.get('sources', {}).items())
            print(f"{row['day']} {row['status']} {extra} {states}".strip())
            for path in row.get('candidate_paths', []):
                print(f'  {path}')
    return code


if __name__ == '__main__':
    sys.exit(main())
