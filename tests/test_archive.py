"""WP08 end-to-end checks. All inputs and injected failures are TEST DOUBLE."""
from contextlib import closing, redirect_stdout
from datetime import datetime
import fcntl
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from unittest.mock import patch

from data_provider.market_calendar import DEFAULT_DIRECTORY, ZONE
from data_provider.storage import Store
from data_provider.tests.runtime_fixture import create_runtime_schema, write_runtime
from scripts import archive, archive_schedule
from scripts.archive_collect import save
from scripts.archive_format import digest, encode, json_file
from scripts.archive_sources import backup
from scripts.observation_session import install, seal
from stock_collector.store import SCHEMA

DAY = '20261230'
NEXT_DAY = '20261231'
RUN = 'a' * 32
GENERATION = 'b' * 32
REVISION = 'c' * 40
CODES = ['IF2612', 'IH2612', 'IC2612', 'IM2612', 'IO2612-C-4000', 'HO2612-C-3000', 'MO2612-C-6000']
OPEN = datetime(2026, 12, 30, 9, 30, tzinfo=ZONE)
INITIAL = datetime(2026, 12, 30, 16, 5, tzinfo=ZONE)
REVIEW = datetime(2026, 12, 31, 8, 45, tzinfo=ZONE)
START = int(OPEN.timestamp()) * 1_000_000
INITIAL_US = int(INITIAL.timestamp()) * 1_000_000


def build_market(path, day=DAY):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(f"""
            PRAGMA journal_mode=WAL;
            PRAGMA application_id=1145914161;
            PRAGMA user_version=2;
            CREATE TABLE dataset(singleton INTEGER PRIMARY KEY,trading_day TEXT,schema_version INTEGER,
                                 bar_interval_us INTEGER,close_grace_us INTEGER);
            INSERT INTO dataset VALUES(1,'{day}',2,15000000,1000000);
            CREATE TABLE runs(run_id TEXT PRIMARY KEY,started_us INTEGER,stopped_us INTEGER,
                              last_commit_us INTEGER,instruments TEXT,source TEXT);
            CREATE TABLE market_bars(id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT REFERENCES runs,
                                     TradingDay TEXT,InstrumentID TEXT,bucket_start_us INTEGER,
                                     first_event_us INTEGER,last_event_us INTEGER,last_received_us INTEGER,committed_us INTEGER,first_received_us INTEGER);
            CREATE INDEX bars_code ON market_bars(InstrumentID,bucket_start_us,id);
        """)
        db.execute('INSERT INTO runs VALUES(?,?,NULL,?,?,?)', (RUN, START, START, ','.join(CODES), 'TEST DOUBLE'))
        db.executemany('INSERT INTO market_bars VALUES(NULL,?,?,?,?,?,?,?,?,?)',
                       [(RUN, day, code, START, START, START, START, START, START) for code in CODES])


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory(prefix='dm-archive-test-double-')
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.source = self.root / 'producer'
        self.server = self.root / 'server'
        self.local = self.root / 'local'
        self.restored = self.root / 'restored'
        self.observer = self.root / 'observer'
        data = self.source / 'data'
        stocks = self.source / 'stock-data'
        data.mkdir(parents=True)
        stocks.mkdir()
        (data / '.collector.lock').touch()
        self.market = data / (DAY + '.sqlite')
        self.stock = stocks / (DAY + '.sqlite')
        build_market(self.market)
        with closing(sqlite3.connect(self.stock)) as db, db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO batches(id,run_id,symbols,requested_ms,committed_ms,outcome)'
                       ' VALUES(1,?,?,?,?,?)', ('TEST DOUBLE', '["000001.SZ"]', START // 1000, START // 1000, 'ok'))
            db.execute('INSERT INTO quotes(id,symbol,exchange,trading_day,source_ms,signature)'
                       ' VALUES(1,?,?,?,?,?)', ('000001.SZ', 'SZSE', DAY, START // 1000, 'TEST DOUBLE'))
            db.execute("INSERT INTO observations VALUES(1,'000001.SZ',1,'new','[]')")
        with closing(sqlite3.connect(data / 'collector-runtime.sqlite')) as db, db:
            create_runtime_schema(db)
            db.execute('INSERT INTO runs VALUES(?,?,NULL,NULL,?,?)', (RUN, START, json.dumps(CODES), 'TEST DOUBLE'))
            db.execute("INSERT INTO runtime_snapshots VALUES(?,?,?,?, 'running',1,1,7,7,0,7,7,0,?,?)",
                       (RUN, START, START + 15_000_000, START + 15_000_000, START, START))
        write_runtime(data, dict(updated_us=START, accepted=7, written=7),
                      [dict(id=code, received=1, subscription='subscribed') for code in CODES])
        with closing(sqlite3.connect(data / 'collector-runtime.sqlite')) as db, db:
            db.execute('UPDATE current_status SET trading_day=?', (DAY,))
        (data / '.collector-coverage.tsv').write_text(f'v2\t{RUN}\t{START}\t{GENERATION}\n')
        generation = data / 'universe/generations' / GENERATION
        save(generation, 'manifest.json', dict(generation=GENERATION, schema_version=1, api_key='TEST DOUBLE SECRET'))
        (generation / 'instruments.txt').write_text('\n'.join(sorted(CODES)) + '\n')
        (self.source / '.env').write_text('TEST DOUBLE SECRET')
        (self.source / 'flow').mkdir()

    def publication(self, quality, stage='close'):
        directory = self.observer / 'reports' / DAY / 'v2'
        cutoff = int((INITIAL if stage == 'close' else REVIEW).timestamp() * 1_000_000)
        report = dict(schema=2, date=DAY, cutoff_us=cutoff, observer_revision=REVISION, quality=quality,
                      scope=dict(kind='daily', collection_revision=REVISION),
                      publication=dict(stage=stage), complete_observation_day=False,
                      reliability_accepted=False, full_trading_session_elapsed=True, api_key='TEST DOUBLE SECRET')
        revision = digest(encode(report))
        save(directory, f'revisions/{revision}.json', report)
        entry = dict(revision=revision, stage=stage, cutoff_us=cutoff, attempted_us=cutoff, readable=True)
        publication = save(directory, f'history/{digest(encode(entry))}.json', entry)
        save(directory, f'{stage}.json', entry)
        return publication

    def settings(self, action, *options):
        return archive.parser().parse_args([
            action, '--store', str(self.server), '--source-root', str(self.source), '--observer-dir',
            str(self.observer), '--collection-revision', REVISION, '--calendar-bound', '--date', DAY, *options])

    def create(self, now=INITIAL):
        return archive.create(self.settings('create'), DAY, now)

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = archive.main([*map(str, args), '--json'])
        return code, json.loads(output.getvalue())['results']

    def test_dual_source_and_idempotent_restore(self):
        first = self.create()
        revision = first['revision']
        self.assertEqual(first['sources']['market'], 'available')
        self.assertEqual(first['sources']['stock'], 'available')
        self.assertEqual(first['sources']['observer'], 'missing')
        self.assertEqual(self.create()['status'], 'unchanged')
        self.assertEqual(self.run_cli('pull', '--source', self.server, '--dest', self.local, '--date', DAY)[0], 0)
        self.assertEqual(self.run_cli('pull', '--source', self.server, '--dest', self.local, '--date', DAY)[1][0]['status'], 'skipped')
        self.assertEqual(self.run_cli('restore', '--store', self.local, '--output', self.restored, '--date', DAY)[0], 0)
        root = self.restored / DAY / revision
        for instrument in CODES:
            self.assertEqual(Store(root / 'market').market_bars(DAY, instrument, 1)['rows'][0]['run_id'], RUN)
        with closing(sqlite3.connect(root / 'stock' / (DAY + '.sqlite'))) as db:
            self.assertEqual(db.execute('SELECT symbol FROM quotes').fetchone()[0], '000001.SZ')
        self.assertFalse(any(path.is_symlink() or path.name == '.env' for path in root.rglob('*')))
        universe = json_file(root / 'universe' / GENERATION / 'manifest.json')
        self.assertNotIn('api_key', universe)

    def test_automatic_schedule_review_keeps_verified_market(self):
        after_close = INITIAL.replace(minute=10)
        self.publication("UNKNOWN")
        with patch.object(archive_schedule, "read_only_mount", return_value=True), redirect_stdout(io.StringIO()):
            result, = archive_schedule.run_schedule(self.source, self.observer, self.server, after_close)
            self.assertEqual(result["status"], "created")
            self.assertEqual(result["sources"]["market"], "available")
            self.assertEqual(archive_schedule.run_schedule(self.source, self.observer, self.server, after_close), [])
            self.publication("FAIL", "review")
            from scripts.archive_collect import daily_source
            with patch("scripts.archive_collect.daily_source", side_effect=lambda *args, **kwargs: (
                    {"state": "unreadable", "reason": "TEST DOUBLE backup timeout"} if args[3] == "market"
                    else daily_source(*args, **kwargs))):
                reviewed, = archive_schedule.run_schedule(self.source, self.observer, self.server, REVIEW)
            self.assertEqual(reviewed["status"], "created")
            self.assertEqual(reviewed["stage"], "reviewed")
            self.assertEqual(reviewed["retained_inputs"], ["market"])
            self.assertNotEqual(result["revision"], reviewed["revision"])
            self.assertTrue((self.server / DAY / result["revision"] / "manifest.json").is_file())
            self.assertEqual(archive_schedule.run_schedule(self.source, self.observer, self.server, REVIEW), [])
        for value in ("20270101", "20270102", "20270103"):
            self.assertFalse(archive_schedule.eligible(value, datetime(2027, 1, 5, tzinfo=ZONE)))
        self.assertTrue(archive_schedule.eligible("20270104", datetime(2027, 1, 5, tzinfo=ZONE)))

    def test_registered_cross_deployment_archive_preserves_raw_and_blocks_cleanup(self):
        first = "1" * 32
        second = "2" * 32
        symbols = [f"00000{n}.SZ" for n in range(1, 6)]
        state = install(self.observer, first, "TEST DOUBLE old", self.source, "test-double", "sha256:" + "a" * 64,
                        REVISION, REVISION, "TEST DOUBLE", "2026-12-29T12:00:00+08:00", symbols, 60_000)
        seal(state, int(INITIAL.timestamp() * 1_000_000))
        install(self.observer, second, "TEST DOUBLE new", self.source, "test-double", "sha256:" + "b" * 64,
                REVISION, REVISION, "TEST DOUBLE new", "2026-12-30T16:06:00+08:00", symbols, 60_000)
        args = self.settings('create', '--observer-session', 'auto')
        result = archive.create(args, DAY, REVIEW)
        self.assertEqual((result['sources']['market'], result['sources']['stock']), ('available', 'available'))
        self.assertEqual(result['limitations']['observer']['reason'], 'multiple_observation_sessions_for_date')
        manifest = json_file(self.server / DAY / result['revision'] / 'manifest.json')
        self.assertIsNone(manifest['deployment']['collection_revision'])
        self.assertIsNone(manifest['deployment']['image'])
        code, downloaded = self.run_cli('pull', '--source', self.server, '--dest', self.local, '--date', DAY)
        self.assertEqual((code, downloaded[0]['status']), (3, 'downloaded'))
        code, recovered = self.run_cli('restore', '--store', self.local, '--output', self.restored, '--date', DAY)
        self.assertEqual((code, recovered[0]['status']), (3, 'restored'))
        self.assertEqual(archive.cleanup(self.settings('cleanup', '--observer-session', 'auto', '--dry-run',
                                                        '--receipts', str(self.local)),
                                         DAY, result['revision'], REVIEW)['candidate_paths'], [])
        root = self.restored / DAY / result['revision']
        self.assertEqual(Store(root / 'market').market_bars(DAY, CODES[0], 1)['rows'][0]['run_id'], RUN)

    def test_missing_stock_and_observer_outcomes(self):
        self.stock.unlink()
        self.publication('FAIL')
        first = self.create()
        self.assertEqual(first['sources']['stock'], 'missing')
        self.assertEqual(first['quality'], 'FAIL')
        self.publication('UNKNOWN', 'review')
        second = self.create(REVIEW)
        self.assertEqual(second['quality'], 'UNKNOWN')
        projection = self.server / DAY / second['revision'] / 'observer/review-report.json'
        self.assertNotIn('api_key', json_file(projection))

    def test_explicit_stock_disable_is_distinct_from_missing(self):
        args = self.settings('create', '--stock-disabled')
        result = archive.create(args, DAY, INITIAL)
        self.assertEqual(result['sources']['stock'], 'disabled')
        self.assertFalse(result['partial'])
        self.assertFalse((self.server / DAY / result['revision'] / 'stock.sqlite.gz').exists())

    def test_unverified_newer_observer_publication(self):
        self.publication('PASS')
        with_review = self.publication('FAIL', 'review')
        with_review.unlink()
        self.assertEqual(self.create(REVIEW)['quality'], 'UNKNOWN')

    def test_live_wal_refuses_writable_mount_and_copies_published_wal(self):
        target = self.root / 'backup.sqlite'
        lock = self.market.parent / '.collector.lock'
        with closing(sqlite3.connect(self.market)) as writer, lock.open('rb') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            writer.execute('UPDATE market_bars SET committed_us=? WHERE id=1', (INITIAL_US,))
            writer.commit()
            with self.assertRaisesRegex(ValueError, 'read-only mount'):
                backup(self.market, lock, target)
            with patch('scripts.archive_sources.read_only_mount', return_value=True):
                backup(self.market, lock, target)
            with closing(sqlite3.connect(target)) as copy:
                self.assertEqual(copy.execute('SELECT committed_us FROM market_bars WHERE id=1').fetchone()[0], INITIAL_US)
            self.assertTrue(Path(str(self.market) + '-wal').exists())

    def test_backup_while_writer_appends_and_times_out_on_lock(self):
        target = self.root / 'backup.sqlite'
        lock = self.market.parent / '.collector.lock'
        stop = threading.Event()
        started = threading.Event()

        def append():
            with closing(sqlite3.connect(self.market)) as writer:
                while not stop.is_set():
                    with writer:
                        writer.execute('INSERT INTO market_bars SELECT NULL,run_id,TradingDay,InstrumentID,'
                                       'bucket_start_us,first_event_us,last_event_us,last_received_us,committed_us,first_received_us '
                                       'FROM market_bars WHERE id=1')
                    started.set()
                    stop.wait(.005)

        with lock.open('rb') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            thread = threading.Thread(target=append)
            thread.start()
            try:
                self.assertTrue(started.wait(2))
                with patch('scripts.archive_sources.read_only_mount', return_value=True):
                    backup(self.market, lock, target)
            finally:
                stop.set()
                thread.join()
        with closing(sqlite3.connect(target)) as copy:
            self.assertEqual(copy.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertGreater(copy.execute('SELECT max(id) FROM market_bars').fetchone()[0], len(CODES))
        with patch('scripts.archive_collect.subprocess.run', side_effect=archive.subprocess.TimeoutExpired('worker', 3)):
            result = self.create()
        self.assertEqual(result['status'], 'missing')

    def test_post_close_revision_and_next_day_review(self):
        first = self.create()
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute('UPDATE market_bars SET committed_us=? WHERE id=1', (INITIAL_US,))
        late = self.create()
        self.assertNotEqual(first['revision'], late['revision'])
        self.assertEqual(late['stage'], 'provisional')
        reviewed = self.create(REVIEW)
        self.assertNotEqual(reviewed['revision'], late['revision'])
        self.assertEqual(reviewed['stage'], 'reviewed')
        self.assertTrue((self.server / DAY / first['revision'] / 'manifest.json').exists())

    def test_interrupted_publication_and_pull_resume(self):
        with patch('scripts.archive.publish', side_effect=OSError('TEST DOUBLE interrupted publish')):
            with self.assertRaises(OSError):
                self.create()
        self.assertEqual(archive.ArchiveSource(self.server).revisions(DAY), [])
        revision = self.create()['revision']
        partial = self.local / DAY / ('.pull-' + revision)
        partial.mkdir(parents=True)
        source = self.server / DAY / revision / 'market.sqlite.gz'
        (partial / source.name).write_bytes(source.read_bytes()[:100])
        self.assertFalse((self.local / DAY / revision).exists())
        self.assertEqual(self.run_cli('pull', '--source', self.server, '--dest', self.local, '--date', DAY)[0], 0)

    def test_corrupt_download_redoes_and_invalid_manifest_fails(self):
        revision = self.create()['revision']
        pull = ('pull', '--source', self.server, '--dest', self.local, '--date', DAY)
        self.assertEqual(self.run_cli(*pull)[0], 0)
        (self.local / DAY / revision / 'market.sqlite.gz').write_bytes(b'broken')
        self.assertEqual(self.run_cli(*pull)[1][0]['status'], 'downloaded')
        (self.server / DAY / revision / 'manifest.json').write_text('{')
        self.assertEqual(self.run_cli('list', '--store', self.server, '--date', DAY)[0], 1)

    def test_missing_day_and_archive_path_escape(self):
        self.create()
        code, rows = self.run_cli('list', '--store', self.server, '--from', DAY, '--to', NEXT_DAY)
        self.assertEqual(code, 3)
        self.assertEqual(rows[-1]['status'], 'missing')
        revision = archive.latest(archive.ArchiveSource(self.server), DAY)
        path = self.server / DAY / revision / 'stock.sqlite.gz'
        path.unlink()
        path.symlink_to(self.stock)
        self.assertEqual(self.run_cli('pull', '--source', self.server, '--dest', self.local, '--date', DAY)[0], 1)

    def test_cleanup_rejects_server_store_as_receipts(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = archive.main(['cleanup', '--dry-run', '--store', str(self.server), '--source-root',
                                 str(self.source), '--receipts', str(self.server), '--date', DAY, '--json'])
        self.assertEqual(code, 2)
        self.assertIn('independent', json.loads(output.getvalue())['error'])

    def test_cleanup_receipt_current_revision_and_writer_guards(self):
        first = self.create(REVIEW)
        revision = first['revision']
        args = self.settings('cleanup', '--dry-run', '--receipts', str(self.local))
        self.assertEqual(archive.cleanup(args, DAY, revision, REVIEW)['reason'], 'missing_or_invalid_latest_receipt')
        self.assertEqual(self.run_cli('pull', '--source', self.server, '--dest', self.local, '--date', DAY)[0], 0)
        later = datetime(2027, 1, 1, tzinfo=ZONE)
        real_time = datetime.now(ZONE)
        later = max(later, real_time)
        with (self.market.parent / '.collector.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(archive.cleanup(args, DAY, revision, later)['reason'], 'writer_active_or_safety_unproven')
        self.assertEqual(archive.cleanup(args, DAY, revision, later)['status'], 'cleanup_candidate')
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute('UPDATE market_bars SET committed_us=? WHERE id=1', (INITIAL_US,))
        second = self.create(REVIEW)
        self.assertEqual(archive.cleanup(args, DAY, second['revision'], later)['reason'], 'missing_or_invalid_latest_receipt')
        self.assertTrue(self.market.exists())


if __name__ == '__main__':
    unittest.main()
