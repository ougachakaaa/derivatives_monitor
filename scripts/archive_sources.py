"""Bounded access to the producer-owned stores. All destinations are private."""
from contextlib import closing, contextmanager
from datetime import datetime, time as wall_time, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from data_provider.contract_coverage import reception_snapshot
from data_provider.market_calendar import ZONE, parse_day
from data_provider.runtime_status import RUNTIME_SCHEMA_FINGERPRINT, _schema_fingerprint


@contextmanager
def shared_lock(path, required=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if required:
            raise
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            if required:
                raise
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def sidecars(path):
    result = tuple(path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal'))
    if any(item.is_symlink() for item in result):
        raise ValueError('SQLite sidecar is a symlink')
    return result


def read_only_mount(path):
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def open_ro(path, immutable=False, timeout=0.1):
    if not path.is_file() or path.is_symlink():
        raise ValueError('SQLite source must be a regular file')
    uri = path.absolute().as_uri() + '?mode=ro' + ('&immutable=1' if immutable else '')
    db = sqlite3.connect(uri, uri=True, timeout=timeout)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA trusted_schema=OFF')
    return db


def backup(path, lock, output, online_seconds=2.8):
    with shared_lock(lock) as closed:
        wal, shm, journal = sidecars(path)
        if journal.exists() and journal.stat().st_size:
            raise ValueError('rollback journal requires producer recovery')
        immutable = closed and (not wal.exists() or wal.stat().st_size == 0)
        if not immutable and not (read_only_mount(path.parent) and wal.is_file() and shm.is_file()):
            raise ValueError('online WAL requires a read-only mount and existing WAL/SHM')
        start = datetime.now(ZONE).isoformat()
        with closing(open_ro(path, immutable)) as source, closing(sqlite3.connect(output)) as destination:
            deadline = time.monotonic() + (55 if closed else online_seconds)

            def progress(status, remaining, total):
                if time.monotonic() >= deadline:
                    raise TimeoutError('SQLite backup deadline exceeded')

            if not immutable:
                source.execute('BEGIN')
            source.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
            source.backup(destination, pages=256, sleep=0.01, progress=progress)
            finish = datetime.now(ZONE).isoformat()
            destination.execute('PRAGMA journal_mode=DELETE')
        return dict(started_at=start, cutoff_at=finish, method='closed_backup' if immutable else 'online_backup')


def runtime_slice(path, day, run_ids, market_bounds, reviewed):
    if not read_only_mount(path.parent):
        # A confirmed offline writer lock also excludes rollback-journal recovery.
        with shared_lock(path.parent / '.collector.lock', required=True):
            return read_runtime(path, day, run_ids, market_bounds, reviewed)
    return read_runtime(path, day, run_ids, market_bounds, reviewed)


def read_runtime(path, day, run_ids, market_bounds, reviewed):
    sidecars(path)
    date = parse_day(day)
    start, end = (int(datetime.combine(value, wall_time(), ZONE).timestamp() * 1e6)
                  for value in (date, date + timedelta(days=1)))
    first, last = market_bounds
    start = min(start, first) if first is not None else start
    if not reviewed:
        end = int(datetime.combine(date, wall_time(16), ZONE).timestamp() * 1e6)
    end = max(end, last + 15_000_000) if last is not None else end
    cutoff = datetime.now(ZONE)
    deadline = time.monotonic() + 0.05
    with open_ro(path, timeout=0.01) as db:
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        db.execute('BEGIN')
        if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
            raise ValueError('unexpected Runtime journal mode')
        if _schema_fingerprint(db) != RUNTIME_SCHEMA_FINGERPRINT:
            raise ValueError('unsupported Runtime schema')
        runs = [dict(row) for row in db.execute('SELECT * FROM runs ORDER BY run_id')
                if row['run_id'] in run_ids or (row['started_us'] < end
                   and (row['ended_us'] is None or row['ended_us'] >= start))]
        snapshots = [dict(row) for row in db.execute(
            'SELECT * FROM runtime_snapshots WHERE interval_start_us >= ? AND interval_start_us < ? '
            'AND interval_end_us > ? ORDER BY run_id, interval_start_us LIMIT 20001',
            (start - 15_000_000, end, start))]
        if len(snapshots) > 20000 or time.monotonic() > deadline:
            raise TimeoutError('Runtime slice exceeded read budget')
        observed = db.execute('SELECT * FROM current_status WHERE trading_day=?', (day,)).fetchone()
        observed = dict(observed) if observed else None
        observed_instruments = [dict(row) for row in db.execute(
            'SELECT * FROM instrument_status ORDER BY instrument_id')] if observed else []
        current = observed if observed and observed['heartbeat_us'] < end else None
        instruments = observed_instruments if current else []
    generations = {}
    if observed and time.monotonic() <= deadline and not (path.parent / '.collector-coverage.tsv').is_symlink():
        generation, _, _ = reception_snapshot(path.parent, observed, {row['instrument_id'] for row in observed_instruments})
        if generation and re.fullmatch(r'[a-f0-9]{32}', generation):
            generations[observed['run_id']] = generation
    return dict(
        cutoff_at=cutoff.isoformat(),
        document=dict(schema_version=1, source_schema=RUNTIME_SCHEMA_FINGERPRINT, trading_day=day,
                      start_us=start, end_us=end, runs=runs, snapshots=snapshots, generations=generations,
                      current=current, instruments=instruments))


def main():
    spec = json.load(sys.stdin)
    try:
        if spec['kind'] == 'runtime':
            result = runtime_slice(Path(spec['path']), spec['day'], spec['runs'], spec['bounds'], spec['reviewed'])
        else:
            result = backup(Path(spec['path']), Path(spec['lock']), Path(spec['output']), spec.get('online_seconds', 2.8))
    except (OSError, sqlite3.Error, ValueError) as error:
        result = {'error': str(error)}
    print(json.dumps(result))


if __name__ == '__main__':
    main()
