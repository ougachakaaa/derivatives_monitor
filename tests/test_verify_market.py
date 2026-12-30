"""Large Raw v2 TEST DOUBLE checks for the host verifier."""
from contextlib import closing
import fcntl
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.verify_market import verify


DAY = "20261230"


class VerifyMarketTest(unittest.TestCase):
    def test_large_closed_day_and_live_wal(self):
        with tempfile.TemporaryDirectory(prefix="dm-verify-fixture-") as temporary:
            directory = Path(temporary)
            path = directory / f"{DAY}.sqlite"
            with closing(sqlite3.connect(path)) as db, (directory / ".collector.lock").open("wb") as lock:
                db.executescript(f"""
                    PRAGMA journal_mode=WAL;
                    PRAGMA user_version=2;
                    PRAGMA application_id=1145914161;
                    PRAGMA wal_autocheckpoint=0;
                    CREATE TABLE dataset(singleton INTEGER PRIMARY KEY, trading_day TEXT,
                                         schema_version INTEGER, bar_interval_us INTEGER, close_grace_us INTEGER);
                    INSERT INTO dataset VALUES(1,'{DAY}',2,15000000,1000000);
                    CREATE TABLE runs(run_id TEXT PRIMARY KEY, source TEXT, started_us INTEGER, stopped_us INTEGER);
                    INSERT INTO runs VALUES('fixture','TEST DOUBLE',1,NULL);
                    CREATE TABLE market_bars(id INTEGER PRIMARY KEY, run_id TEXT REFERENCES runs(run_id),
                        TradingDay TEXT, InstrumentID TEXT, bucket_start_us INTEGER, bucket_end_us INTEGER,
                        callback_count INTEGER, valid_last_price_count INTEGER, first_event_us INTEGER,
                        last_event_us INTEGER, committed_us INTEGER, is_partial INTEGER, partial_reasons TEXT,
                        payload TEXT);
                    WITH RECURSIVE numbers(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM numbers WHERE n<150000)
                    INSERT INTO market_bars SELECT n,'fixture','{DAY}',printf('IF%04d',n%100),
                        (n/100)*15000000,(n/100+1)*15000000,1,1,(n/100)*15000000,
                        (n/100)*15000000,2,0,'[]',hex(zeroblob(192)) FROM numbers;
                """)
                fcntl.flock(lock, fcntl.LOCK_EX)
                files = [path, path.with_suffix(".sqlite-wal")]
                before = [digest(file) for file in files]
                report = verify(directory, DAY)
                self.assertEqual(sum(row["bars"] for row in report["instruments"]), 150_000)
                self.assertEqual([digest(file) for file in files], before)
            self.assertFalse(path.with_suffix(".sqlite-wal").exists())
            before = digest(path)
            self.assertEqual(verify(directory, DAY)["integrity"], "ok")
            self.assertEqual(digest(path), before)
            self.assertFalse(path.with_suffix(".sqlite-shm").exists())


def digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
