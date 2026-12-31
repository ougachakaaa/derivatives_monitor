"""TEST DOUBLE regression for the host observer and daily quality reports."""
from contextlib import closing
from types import SimpleNamespace
from datetime import date, datetime, timedelta
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from data_provider.market_calendar import ZONE
from data_provider.tests.runtime_fixture import create_runtime_schema
from scripts.archive_collect import configured_observer, observer_source
from scripts.observation_session import install, read_time, seal
from scripts.observation_identity import session_container
from scripts.observation_audit import (BAR, SECOND, at, calendar_day, ctp_report, expected_buckets,
                                       runtime_report, subscription_issues)
from scripts.observation_host import append, gap_event, observe, read_records, schedule, target_container
from scripts.runtime_observation import (auto, main, make_report, partial_projection, publish_day, reconcile,
                                         read_config, render_day, stamp, summaries)
from stock_collector.store import DayStore

DAY = date(2026, 12, 31)
DAY_ID = "20261231"
START = at(DAY, 9, 30)
RUN = "a" * 32
SECOND_RUN = "b" * 32
SOURCE_RUN = "c" * 32
CODES = ["IF2701", "IH2701", "IC2701", "IM2701", "IO2701-C-4000", "HO2701-C-3000", "MO2701-C-7000"]
SYMBOLS = ["300100.SZ", "300302.SZ", "300676.SZ", "301150.SZ", "603618.SH"]


def market_values(run, code, bucket, *, commit=None):
    received = bucket + BAR - 1
    return (run, code, bucket, bucket + BAR, received - 1, received - 1,
            received, received, received, commit if commit is not None else bucket + BAR + SECOND)


class ObservationTest(unittest.TestCase):
    def test_docker_rfc3339nano_and_recovered_session(self):
        original = "2026-12-30T08:52:21.745950543Z"
        microseconds = read_time("2026-12-30T16:52:21.745950+08:00")
        self.assertEqual(read_time(original), microseconds)
        for digits in range(10):
            seconds = "." + "123456789"[:digits] if digits else ""
            self.assertEqual(read_time("2026-12-30T08:52:21" + seconds + "Z") % SECOND,
                             int("123456789"[:digits].ljust(6, "0")[:6]))
        for invalid in ("2026-12-30T08:52:21", "2026-12-30T08:52:21+01:99",
                        "2026-12-30T08:52:21.1234567890Z", "2026-12-30T08:52:21+24:00"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                read_time(invalid)
        config = dict(session_id="TEST DOUBLE", session=dict(container_id="TEST DOUBLE", container_started=original,
                                   started_us=microseconds), image_sha="TEST DOUBLE IMAGE",
                      collection_revision="TEST DOUBLE REVISION")
        identity = dict(id="TEST DOUBLE", started=original, image_sha=config["image_sha"],
                        revision=config["collection_revision"], running_count=1)
        self.assertEqual(session_container(config, identity), "initial")
        identity["started"] = "2026-12-31T12:00:00.000000001Z"
        self.assertEqual(session_container(config, identity), "recovered")
        self.assertEqual(session_container(config, dict(identity, id="TEST DOUBLE replacement")), "recovered")
        self.assertEqual(session_container(config, dict(identity, revision="other")), "foreign")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dm-observation-test-double-")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "TEST-DOUBLE"
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.stock = self.root / "stock-data"
        self.stock.mkdir()
        self.config = {"deployment_root": self.root, "state": base / "observer", "revision": "d" * 40, "collection_revision": "5" * 40,
                       "project": "test-double", "service": "monitor", "image_sha": "TEST DOUBLE",
                       "interval_seconds": 60, "symbols": SYMBOLS}

    def market(self):
        path = self.data / (DAY_ID + ".sqlite")
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(f"""
                PRAGMA user_version=2;
                PRAGMA application_id=1145914161;
                CREATE TABLE dataset(singleton INTEGER PRIMARY KEY, trading_day TEXT, schema_version INTEGER);
                INSERT INTO dataset VALUES(1,'{DAY_ID}',2);
                CREATE TABLE runs(run_id TEXT PRIMARY KEY,started_us INTEGER,instruments TEXT,source TEXT);
                CREATE TABLE market_bars(id INTEGER PRIMARY KEY,run_id TEXT,
                    InstrumentID TEXT,bucket_start_us INTEGER,bucket_end_us INTEGER,
                    first_event_us INTEGER,last_event_us INTEGER,first_received_us INTEGER,
                    last_received_us INTEGER,close_received_us INTEGER,committed_us INTEGER,
                    callback_count INTEGER,valid_last_price_count INTEGER,bar_close REAL,
                    is_partial INTEGER,partial_reasons TEXT,
                    UNIQUE(InstrumentID,bucket_start_us));
                """)
            db.executemany("INSERT INTO runs VALUES(?,?,?,'TEST DOUBLE')",
                           [(RUN, START - SECOND, "IF2701,MO2701-C-7000,MO2701-P-7000"),
                            (SECOND_RUN, START + BAR, "IF2701")])
            for row_id, code, bucket, run in (
                    (1, "IF2701", START, RUN), (2, "IF2701", START + 2 * BAR, SECOND_RUN),
                    (3, "MO2701-C-7000", START, RUN),
                    (4, "MO2701-P-7000", at(DAY, 14, 57), RUN),
                    (5, "IF2701", at(DAY, 15, 40), SECOND_RUN)):
                db.execute("INSERT INTO market_bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (row_id, run, code, bucket, bucket + BAR, bucket + 1, bucket + 1,
                            bucket + 2, bucket + 2, bucket + 2, bucket + BAR + SECOND,
                            1, 1, 10.0, 0, "[]"))
        (self.data / ".collector.lock").touch()
        return path

    def stock_part(self):
        path = self.stock / (DAY_ID + ".sqlite")
        store = DayStore(path)
        for minute in range(6):
            when = START // 1000 + minute * 60_000
            batch = store.reserve(RUN, SYMBOLS, when, 60_000)
            source = when - 300_000 if minute == 0 else when
            row = {"symbol": SYMBOLS[0], "region": "CN", "timestamp": source, "last_price": 10.0}
            store.finish(batch, when + 500, lambda: when + 1000, SYMBOLS, [row], 60_000)
        store.close()
        return path

    def runtime(self):
        path = self.data / "collector-runtime.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            create_runtime_schema(db)
            db.executemany("INSERT INTO runs VALUES(?,?,NULL,NULL,'[]','TEST DOUBLE')",
                           [(RUN, START - SECOND), (SECOND_RUN, START + 2 * BAR)])
            for run, bucket, connected in ((RUN, START, 1), (SECOND_RUN, START + 2 * BAR, 0)):
                db.execute("INSERT INTO runtime_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (run, bucket, bucket + BAR, bucket + BAR, "running", connected,
                            connected, 1, connected, 0, 1, 1, 0, None, None))
        return path

    def test_calendar_and_sealing(self):
        calendar = calendar_day(DAY)
        self.assertEqual(calendar["products"]["MO"][-1], (at(DAY, 14, 57), at(DAY, 15), "AUCTION"))
        self.assertEqual(calendar["products"]["IF"][-1], (at(DAY, 13), at(DAY, 15), "CONTINUOUS"))
        for holiday in (date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3)):
            self.assertEqual(calendar_day(holiday)["ctp"], "CLOSED")
        self.assertEqual(calendar_day(date(2027, 1, 4))["ctp"], "OPEN")
        self.assertEqual(calendar_day(date(2028, 1, 4))["ctp"], "UNKNOWN")
        self.assertEqual(schedule(datetime(2026, 12, 31, 11, 45, tzinfo=ZONE), calendar)[:2],
                         ("lunch_break", 15))
        self.assertFalse(schedule(datetime(2026, 12, 31, 11, 46, tzinfo=ZONE), calendar)[3])
        self.assertTrue(schedule(datetime(2026, 12, 31, 15, 38, tzinfo=ZONE), calendar)[3])
        periods = [(START, START + 2 * BAR)]
        self.assertEqual(expected_buckets(periods, START + BAR), set())
        self.assertEqual(expected_buckets(periods, START + 2 * BAR + SECOND), {START, START + BAR})

    def test_market_runtime_gaps_runs_and_inputs_immutable(self):
        paths = [self.market(), self.runtime(), self.stock_part()]
        before = {path: hashlib.sha256(path.read_bytes()).digest() for path in paths}
        report = make_report(self.config, DAY, START + 6 * 60 * SECOND,
                             start=START, end=START + 6 * 60 * SECOND)
        self.assertEqual(report["ctp"]["products"]["IF"]["buckets"]["numerator"], 2)
        self.assertEqual(len(report["ctp"]["runs"]), 2)
        self.assertIn("history_gap", [event["type"] for event in report["runtime"]["events"]])
        self.assertIn("runtime_state_change", [event["type"] for event in report["runtime"]["events"]])
        self.assertFalse(report["complete_observation_day"])
        full, _ = ctp_report(self.data, DAY, calendar_day(DAY), at(DAY, 0), at(DAY, 16),
                             at(DAY, 16), None, [], False)
        self.assertEqual(full["phases"]["closing_auction"], 1)
        self.assertEqual(full["phases"]["post_close"], 1)
        self.assertEqual(full["post_close_by_run"][SECOND_RUN]["IF"]["last_event_us_1527_1541"], 1)
        self.assertEqual(before, {path: hashlib.sha256(path.read_bytes()).digest() for path in paths})
        self.assertFalse(any(path.with_suffix(".sqlite-wal").exists() for path in paths))
        self.assertFalse(any(path.with_suffix(".sqlite-shm").exists() for path in paths))

    def test_one_stock_source_can_progress_without_cross_section(self):
        self.stock_part()
        result = make_report(self.config, DAY, START + 6 * 60 * SECOND, start=START + 60 * SECOND,
                             as_of=(START + 60 * SECOND + 500_000, START + 60 * SECOND + 2 * SECOND))
        stock = result["stock"]
        self.assertEqual(stock["http_success"]["numerator"], 5)
        self.assertEqual(stock["both_source_continuity_inputs"][0]["failure_reasons"], [])
        self.assertEqual(stock["five_valid_batches"]["numerator"], 0)
        self.assertEqual(stock["five_source_minutes"]["numerator"], 0)
        self.assertEqual(len(stock["strict_as_of_points"][0]["missing"]), 5)
        self.assertEqual(len(stock["strict_as_of_points"][1]["missing"]), 4)
        self.assertEqual(stock["csv"]["status"], "matched")
        self.assertEqual(stock["csv"]["csv_rows"], 25)
        full = make_report(self.config, DAY, START + 6 * 60 * SECOND, start=START)["stock"]
        self.assertEqual(full["qualities"]["stale"], 1)

    def test_unknown_and_interrupted_observation(self):
        when = datetime(2026, 12, 31, 9, 30, tzinfo=ZONE)
        docker_error = subprocess.CalledProcessError(1, "TEST DOUBLE")
        with patch("scripts.observation_host.docker", side_effect=docker_error), patch(
                "scripts.observation_host.subprocess.run",
                return_value=subprocess.CompletedProcess("TEST DOUBLE", 3, "inactive\n")):
            self.assertEqual(target_container("test-double", "monitor")[0]["state"], "docker_stopped")
        with patch("scripts.observation_host.target_container", return_value=(
                {"state": "UNKNOWN"}, "docker_unavailable")):
            self.assertEqual(observe(self.config, when)["outcome"], "failed")
            self.assertIsNone(observe(self.config, when))
            observe(self.config, when + timedelta(minutes=3))
        base = self.config["state"] / "observations" / DAY_ID
        events = list(read_records(base / "events.jsonl"))
        rows = list(read_records(base / "samples.jsonl"))
        self.assertEqual(rows[-1]["active_errors"]["docker_unavailable"]["count"], 2)
        self.assertEqual(sum(row["kind"] == "error_started" for row in events), 1)
        self.assertEqual(sum(row["kind"] == "sampling_gap" for row in events), 1)
        current = dict(rows[-1], boot_id="TEST DOUBLE different boot")
        self.assertEqual(gap_event(rows[0], current)["cause"], "host_restarted")
        self.data.joinpath("collector-runtime.sqlite").write_bytes(b"TEST DOUBLE corrupt SQLite")
        self.assertEqual(runtime_report(self.data, START, START + BAR, START + BAR, [], None)["status"],
                         "unavailable")

    def test_source_alert_is_a_successful_observation(self):
        when = datetime(2026, 12, 31, 13, 0, tzinfo=ZONE)
        stock = {"run_id": RUN, "status": "ok", "quote_state": "stale"}
        ctp = {"run_id": RUN, "logged_in": True, "heartbeat_us": START, "trading_day": DAY_ID}
        container = {"state": "running", "id": "TEST DOUBLE", "image_sha": "TEST DOUBLE"}
        processes = json.dumps({role: {"state": "running", "pid": 2}
                                for role in ("collector", "stock")})
        with patch("scripts.observation_host.target_container", return_value=(container, None)), patch(
                "scripts.observation_host.docker", return_value=processes), patch(
                "scripts.observation_host.resources", return_value=({}, None)), patch(
                "scripts.observation_host.read_runtime_status", return_value=(ctp, [])), patch(
                "scripts.observation_host.diagnostic", return_value={"process_alive": True, "status": "running"}), patch(
                "scripts.observation_host.stock_status", return_value=stock):
            result = observe(self.config, when)
        self.assertEqual(result["outcome"], "success")
        self.assertEqual(result["alerts"], ["stock_quote_stale"])

    def test_busy_runtime_is_unknown(self):
        path = self.runtime()
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            result = runtime_report(self.data, START, START + BAR, START + BAR, [], None)
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(result["events"], [])

    def test_partial_forecast_scales_measured_day_files(self):
        report = {"date": DAY_ID, "calendar": calendar_day(DAY),
                  "resources": {"last_us": at(DAY, 10, 30),
                                "file_latest_bytes": {"market": 1000, "stock": 100}}}
        result = partial_projection(report)
        self.assertEqual(result["files"]["market"]["projected_day_file_bytes"], 4000)
        self.assertEqual(result["files"]["stock"]["projected_day_file_bytes"], 395)
        report["resources"]["last_us"] = at(DAY, 9, 40)
        self.assertIsNone(partial_projection(report))

    def test_daily_revisions_idempotent_and_no_half_day_qualification(self):
        self.market()
        self.stock_part()
        self.runtime()
        closing = make_report(self.config, DAY, at(DAY, 16))
        revision = publish_day(self.config, closing, "close", at(DAY, 16))
        self.assertEqual(revision, publish_day(self.config, closing, "close", at(DAY, 16)))
        auto(self.config, datetime(2027, 1, 1, 8, 41, tzinfo=ZONE))
        auto(self.config, datetime(2027, 1, 1, 8, 42, tzinfo=ZONE))
        folder = self.config["state"] / "reports" / DAY_ID / "v2"
        self.assertEqual(len(list((folder / "revisions").glob("*.json"))), 2)
        review = json.loads((folder / "review.json").read_text())
        self.assertEqual(review["previous_revision"], revision)
        cross = summaries(self.config, DAY, date(2027, 1, 1), at(date(2027, 1, 1), 9))
        self.assertEqual(cross["longest_consecutive_complete_days"], 0)
        self.assertEqual(cross["days"][1]["calendar"]["ctp"], "CLOSED")


    def full_market(self, day, *, run=RUN):
        path = self.data / f"{day:%Y%m%d}.sqlite"
        db = sqlite3.connect(path)
        db.executescript(f"""
            PRAGMA journal_mode=WAL;
            PRAGMA user_version=2;
            PRAGMA application_id=1145914161;
            CREATE TABLE dataset(singleton INTEGER PRIMARY KEY, trading_day TEXT, schema_version INTEGER);
            INSERT INTO dataset VALUES(1,'{day:%Y%m%d}',2);
            CREATE TABLE runs(run_id TEXT PRIMARY KEY,started_us INTEGER,instruments TEXT,source TEXT);
            CREATE TABLE market_bars(id INTEGER PRIMARY KEY,run_id TEXT,
                InstrumentID TEXT,bucket_start_us INTEGER,bucket_end_us INTEGER,
                first_event_us INTEGER,last_event_us INTEGER,first_received_us INTEGER,last_received_us INTEGER,
                close_received_us INTEGER,committed_us INTEGER,callback_count INTEGER,valid_last_price_count INTEGER,
                bar_close REAL,is_partial INTEGER,partial_reasons TEXT,UNIQUE(InstrumentID,bucket_start_us));
            """)
        with db:
            db.execute("INSERT INTO runs VALUES(?,?,?,'TEST DOUBLE')", (run, self.process_started, ",".join(CODES)))
            for code in CODES:
                product = code[:2]
                periods = [(a, b) for a, b, phase in calendar_day(day)["products"][product] if phase == "CONTINUOUS"]
                db.executemany("INSERT INTO market_bars VALUES(NULL,?,?,?,?,?,?,?,?,?,?,1,1,10,0,'[]')",
                               (market_values(run, code, bucket) for a, b in periods for bucket in range(a, b, BAR)))
        return db

    def full_runtime(self, day, *, run=RUN):
        path = self.data / "collector-runtime.sqlite"
        create = not path.exists()
        with closing(sqlite3.connect(path)) as db, db:
            if create:
                create_runtime_schema(db)
            db.execute("INSERT OR IGNORE INTO runs VALUES(?,?,NULL,NULL,'[]','TEST DOUBLE')",
                       (run, self.process_started))
            db.executemany("INSERT INTO runtime_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ((run, b, b + BAR, b + BAR, "running", 1, 1, len(CODES), len(CODES), 0,
                             1, 1, 0, None, None) for b in range(at(day, 9), at(day, 16), BAR)))

    def full_stock(self, day, *, run=SOURCE_RUN):
        store = DayStore(self.stock / f"{day:%Y%m%d}.sqlite")
        try:
            for first, last in ((at(day, 9, 30), at(day, 11, 30)), (at(day, 13), at(day, 14, 57))):
                for request in range(first // 1000, last // 1000, 60_000):
                    self.stock_batch(store, request, SYMBOLS, run=run)
        finally:
            store.close()

    def stock_batch(self, store, request, returned, *, run=SOURCE_RUN, source=None, commit_delay=500):
        batch = store.reserve(run, SYMBOLS, request, 60_000)
        self.assertIsNotNone(batch)
        rows = [{"symbol": symbol, "region": "CN", "timestamp": source if source is not None else request,
                 "last_price": 10.0} for symbol in returned]
        store.finish(batch, request + 100, lambda: request + commit_delay, SYMBOLS, rows, 60_000)

    def full_host(self, day, *, bad_container=False, subscription=None, missing_slot=None, updated=False,
                  ctp_run=RUN, stock_run=SOURCE_RUN, pre_open_recovery=False):
        day_id = f"{day:%Y%m%d}"
        generation = "TEST-DOUBLE"
        path = self.data / "universe/generations" / (generation + day_id) / "manifest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"scope": "cffex-index", "requested_day": day_id,
                                   "updated_us": at(day, 8),
                                   "products": {code[:2]: {"discovered_ids": [code], "verified": True,
                                                          "requested_day": day_id, "data_date": day_id,
                                                          "stale": False,
                                                          "completeness": "unknown" if "-" in code else "complete"}
                                                for code in CODES}}))
        records = []
        calendar = calendar_day(day)
        for slot in range(at(day, 9, 15), at(day, 15, 40) + 60 * SECOND, 60 * SECOND):
            phase, _, boundary, due = schedule(datetime.fromisoformat(stamp(slot)), calendar)
            if not due or slot == missing_slot:
                continue
            revision = "a" * 40 if updated and slot < at(day, 13) else self.config["revision"]
            live = not pre_open_recovery or slot >= at(day, 9, 30)
            container = {"id": "TEST DOUBLE", "image_sha": self.config["image_sha"],
                         "revision": self.config["collection_revision"], "started": stamp(self.process_started),
                         "restart_count": 0, "state": "running", "health": "healthy", "running_count": 1}
            if bad_container and slot == at(day, 13):
                container = {"state": "multiple_running", "running_count": 2}
            records.append({"schema": 1, "observer_revision": revision, "observed_us": slot, "slot_us": slot,
                            "phase": phase, "outcome": "success", "container": container,
                            "processes": {"collector": {"pid": 9, "started_us": self.process_started, "state": "running"},
                                          "stock": {"pid": 11, "started_us": self.process_started, "state": "running"}},
                            "ctp": {"run_id": ctp_run, "heartbeat_current": True, "heartbeat_us": slot,
                                    "connected": live, "logged_in": live, "trading_day": day_id, "connections": 1},
                            "stock": {"run_id": stock_run, "heartbeat_current": True, "heartbeat_ms": slot // 1000},
                            "watermarks": {}})
            if "session_id" in self.config:
                records[-1]["session_id"] = self.config["session_id"]
            if boundary or subscription and slot in (at(day, 10), at(day, 10, 1)):
                instruments = {code: ["subscribed", 0, 0, None] for code in CODES}
                if subscription and slot >= at(day, 10):
                    value = subscription(slot)
                    if value:
                        instruments["MO2701-C-7000"][0] = value
                records[-1]["instruments"] = instruments
        base = self.config["state"] / "observations" / day_id
        base.mkdir(parents=True, exist_ok=True)
        samples = base / "samples.jsonl"
        if samples.exists():
            samples.unlink()
        append(samples, records)

    def full_day(self, day, *, market_run=RUN, runtime_run=RUN, stock_run=SOURCE_RUN, **host):
        self.full_runtime(day, run=runtime_run)
        self.full_stock(day, run=stock_run)
        self.full_host(day, **host)
        return self.full_market(day, run=market_run)

    def formal_lock(self):
        self.process_started = at(date(2026, 12, 29), 8)
        lock = (self.data / ".collector.lock").open("a+b")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock

    def test_real_wal_rollover_retains_three_reviewed_trading_days(self):
        self.formal_lock()
        days = [date(2026, 12, 30), DAY, date(2027, 1, 4)]
        for day in days:
            end = at(day, 16)
            review_day = day + timedelta(days=1)
            with closing(self.full_day(day, updated=True, pre_open_recovery=True)):
                result = make_report(self.config, day, end)
                self.assertEqual((result["quality"], result["manual_review"]), ("PASS", []))
                self.assertTrue(result["complete_observation_day"])
                publish_day(self.config, result, "close", end)
                auto(self.config, datetime.combine(review_day, datetime.min.time(), ZONE).replace(hour=8, minute=40))
            path = self.data / f"{day:%Y%m%d}.sqlite"
            self.assertTrue(path.is_file())
            self.assertFalse(Path(str(path) + "-wal").exists())
            self.assertFalse(Path(str(path) + "-shm").exists())

        # A later SQLite day is actively written while the same writer still owns the directory.
        next_day = date(2027, 1, 5)
        with closing(self.full_market(next_day)):
            self.assertTrue((self.data / "20270105.sqlite-wal").stat().st_size > 0)
            self.assertTrue((self.data / "20270105.sqlite-shm").is_file())
            cutoff = at(next_day, 16)
            self.assertEqual(make_report(self.config, days[-1], cutoff)["ctp"]["status"], "unavailable")
            output = self.config["state"] / "reports/20270104/v2"
            previous = (output / "review.json").read_bytes()
            auto(self.config, datetime(2027, 1, 5, 16, tzinfo=ZONE))
            self.assertEqual((output / "review.json").read_bytes(), previous)
            report = summaries(self.config, days[0], days[-1], cutoff)
            self.assertEqual(report["longest_consecutive_complete_days"], 3)
            self.assertEqual(report["longest_consecutive_reliability_days"], 3)
            self.assertEqual(report["open_day_quality"], {"PASS": 3})
            self.assertEqual(report["days"][-1]["publication"]["stage"], "review")

    def start_session(self, registry, session_id, start, *, image="sha256:" + "2" * 64,
                      revision="e" * 40, label="Trial Run 01"):
        state = install(registry, session_id, label, self.root, "test-double", image, revision,
                        revision, "TEST DOUBLE", stamp(start), SYMBOLS, 60_000)
        return read_config(state / "config.json")

    def session_archive(self, registry, day, cutoff, *, session="auto", market_runs=(RUN,)):
        settings = SimpleNamespace(observer_dir=registry, observer_session=session, source_root=self.root,
                                   collection_revision=None, image=None)
        state, config, issue = configured_observer(settings, day.strftime("%Y%m%d"))
        if issue:
            return "partial", "UNKNOWN", issue
        folder = Path(tempfile.mkdtemp(dir=registry.parent))
        deployment = dict(collection_revision=config["collection_revision"], image=config["image_sha"],
                          observation_session_id=config["session"]["id"])
        sources = {"stock": {"facts": {"runs": [SOURCE_RUN]}},
                   "market": {"facts": {"runs": [{"run_id": run} for run in market_runs]}}}
        result = observer_source(folder, state, day.strftime("%Y%m%d"), deployment,
                                 config=config, cutoff=cutoff, sources=sources)
        return result["state"], result["quality"], result.get("issues", [])

    def test_release_sessions_preserve_pass_fail_and_archive_ownership(self):
        self.formal_lock()
        old = self.config
        registry = old["state"]
        registry.mkdir()
        old_path = registry / "config.json"
        old_path.write_text(json.dumps(old, default=str))
        pass_day = date(2026, 12, 30)
        for day in (pass_day, DAY):
            with closing(self.full_day(day, bad_container=(day == DAY))):
                result = make_report(old, day, at(day, 16))
                self.assertEqual(result["quality"], "PASS" if day == pass_day else "FAIL")
                publish_day(old, result, "close", at(day, 16))
        original = {p: p.read_bytes() for p in registry.rglob("*") if p.is_file() and not p.name.startswith(".")}

        maintenance = date(2027, 1, 1)
        start = at(maintenance, 10)
        seal(registry, at(maintenance, 9), self.process_started)
        old = read_config(old_path)
        self.assertEqual(self.session_archive(registry, pass_day, start)[:2], ("available", "PASS"))
        self.assertEqual(self.session_archive(registry, DAY, start)[:2], ("partial", "FAIL"))
        self.assertEqual(self.session_archive(registry, DAY, start, session="f" * 32)[2],
                         "observation_session_date_mismatch")
        with self.assertRaisesRegex(ValueError, "outside the active"):
            auto(old, datetime.fromisoformat(stamp(start)))

        new = self.start_session(registry, "f" * 32, start)
        self.assertEqual(new, self.start_session(registry, "f" * 32, start))
        with self.assertRaisesRegex(ValueError, "already belongs"):
            self.start_session(registry, "f" * 32, start + SECOND)
        with self.assertRaisesRegex(ValueError, "seal the previous"):
            self.start_session(registry, "7" * 32, start + SECOND)
        self.assertEqual(new["deployment_root"], old["deployment_root"])
        self.config = new
        self.process_started = start
        auto(new, datetime.fromisoformat(stamp(at(maintenance, 16))))
        self.assertFalse((new["state"] / "reports" / DAY_ID).exists())
        self.assertEqual(self.session_archive(registry, maintenance, at(maintenance, 17))[2],
                         "multiple_observation_sessions_for_date")
        first = summaries(new, pass_day, maintenance, at(maintenance, 17))
        self.assertEqual(first["current_consecutive_reliability_days"], 0)
        self.assertEqual(first["days"][0]["session_coverage"], "maintenance")
        self.assertFalse(first["days"][0]["complete_observation_day"])

        next_day = date(2027, 1, 4)
        next_close = at(next_day, 16)
        review_time = at(date(2027, 1, 5), 8, 40)
        with closing(self.full_day(next_day)):
            close = make_report(new, next_day, next_close)
            self.assertEqual(close["scope"]["session_id"], "f" * 32)
            self.assertTrue(close["reliability_accepted"])
            publish_day(new, close, "close", next_close)
            publish_day(new, make_report(new, next_day, review_time), "review", review_time)
        self.assertEqual(self.session_archive(registry, next_day, next_close)[:2], ("available", "PASS"))
        self.assertEqual(self.session_archive(registry, next_day, next_close, market_runs=(RUN, SECOND_RUN)),
                         ("partial", "UNKNOWN", ["archive_source_run_unverified"]))
        new_reports = new["state"] / "reports/20270104/v2"
        review = json.loads((new_reports / "review.json").read_text())
        for journal in (new_reports / "history").glob("*.json"):
            if json.loads(journal.read_text()) == review:
                journal.unlink()
                break
        self.assertEqual(self.session_archive(registry, next_day, review_time)[:2], ("partial", "UNKNOWN"))
        self.assertEqual(summaries(new, pass_day, next_day, review_time)["reliability_accepted_days"], 0)

        seal(new["state"], review_time)
        rolled_back = self.start_session(registry, "7" * 32, review_time + SECOND,
                                         image=old["image_sha"], revision=old["collection_revision"],
                                         label="Release 01 rollback")
        self.assertEqual(rolled_back["deployment_root"], old["deployment_root"])
        self.assertEqual(self.session_archive(registry, pass_day, review_time)[:2], ("available", "PASS"))
        self.assertEqual(summaries(old, pass_day, DAY, review_time)["open_day_quality"], {"PASS": 1, "FAIL": 1})
        self.assertEqual({p: p.read_bytes() for p in original}, original)
        self.assertTrue((new["state"] / "observations/20270104/samples.jsonl").is_file())

    def test_release_same_image_recreate_invalidates_session_identity(self):
        self.formal_lock()
        registry = self.config["state"]
        self.config = self.start_session(registry, "f" * 32, self.process_started)
        with closing(self.full_day(DAY)):
            sample_path = self.config["state"] / "observations" / DAY_ID / "samples.jsonl"
            samples = list(read_records(sample_path))
            for sample in samples:
                sample["container"]["id"] = "TEST DOUBLE replacement"
            sample_path.unlink()
            append(sample_path, samples)
            result = make_report(self.config, DAY, at(DAY, 16))
        self.assertFalse(result["reliability_accepted"])
        self.assertEqual(result["quality"], "FAIL")
        self.assertIn("formal_container_outside_session", result["identity"]["conflicts"])

    def test_revision_failed_read_corruption_legacy_and_real_late_data(self):
        self.formal_lock()
        day = DAY
        review_day = day + timedelta(days=1)
        close_at, review_at = at(day, 16), at(review_day, 8, 40)
        output = self.config["state"] / "reports/20261231"
        output.mkdir(parents=True)
        legacy = output / "review.json"
        legacy.write_text('{"revision":"legacy","complete_observation_day":true}')
        with closing(self.full_day(day)) as db:
            report = make_report(self.config, day, close_at)
            initial = publish_day(self.config, report, "close", close_at)
            # A successful later query reads a real late insertion.
            with db:
                bucket = at(day, 15, 37)
                db.execute("INSERT INTO market_bars VALUES(NULL,?,?,?,?,?,?,?,?,?,?,1,1,10,0,'[]')",
                           market_values(RUN, CODES[0], bucket, commit=close_at + SECOND))
            revised = publish_day(self.config, make_report(self.config, day, review_at), "review", review_at)
            self.assertNotEqual(initial, revised)
        self.assertTrue(json.loads(legacy.read_text())["complete_observation_day"])
        failed_cutoff = review_at + SECOND
        failure = make_report(self.config, day, failed_cutoff)
        self.assertEqual(failure["ctp"]["status"], "unavailable")
        publish_day(self.config, failure, "review", failed_cutoff)
        result = summaries(self.config, day, day, failed_cutoff)["days"][0]
        evidence = result["historical_evidence"]
        self.assertEqual(evidence["selected"]["revision"], revised)
        self.assertEqual(evidence["current_read"]["last_attempt"]["sources"]["ctp"]["status"], "unavailable")
        self.assertTrue(evidence["legacy_reports_require_revalidation"])
        self.assertGreater(result["ctp"]["watermark"]["id"], report["ctp"]["watermark"]["id"])
        self.assertTrue(result["complete_observation_day"])
        self.assertEqual(summaries(self.config, day, day, close_at)["days"][0]["historical_evidence"]
                         ["selected"]["revision"], initial)
        v2 = output / "v2"
        (v2 / "review.json").write_text('{"revision":"../../arbitrary"}')
        result = summaries(self.config, day, day, failed_cutoff)["days"][0]
        self.assertEqual(result["historical_evidence"]["selected"]["revision"], revised)
        self.assertTrue(result["historical_evidence"]["validation_errors"])
        for digest in (revised, initial):
            revision = v2 / "revisions" / (digest + ".json")
            revision.write_bytes(revision.read_bytes() + b" ")
        result = summaries(self.config, day, day, failed_cutoff)["days"][0]
        self.assertFalse(result["complete_observation_day"])
        self.assertIsNone(result["historical_evidence"]["selected"])
        self.assertTrue(any("fingerprint mismatch" in error["reason"]
                            for error in result["historical_evidence"]["validation_errors"]))

    def test_reopened_market_revision_can_replace_pass_with_fail(self):
        self.formal_lock()
        close_at = at(DAY, 16)
        with closing(self.full_day(DAY)):
            initial = publish_day(self.config, make_report(self.config, DAY, close_at), "close", close_at)
        with closing(sqlite3.connect(self.data / "20261231.sqlite")) as db:
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us+1 WHERE id=1")
            revise_at = close_at + SECOND
            updated = make_report(self.config, DAY, revise_at)
            self.assertEqual(updated["quality"], "FAIL")
            self.assertIn("IF_invalid_bar_time", updated["manual_review"])
            final = publish_day(self.config, updated, "close", revise_at)
        result = summaries(self.config, DAY, DAY, revise_at)["days"][0]
        self.assertEqual(result["quality"], "FAIL")
        self.assertEqual(result["historical_evidence"]["selected"]["revision"], final)
        self.assertEqual(result["historical_evidence"]["selected"]["previous_revision"], initial)
        self.assertFalse(result["reliability_accepted"])

    def test_stale_listing_target_omission_and_persistent_pending(self):
        self.formal_lock()
        with closing(self.full_day(DAY, subscription=lambda _: "pending")):
            path = self.data / "universe/generations/TEST-DOUBLE20261231/manifest.json"
            manifest = json.loads(path.read_text())
            manifest["products"]["IF"]["discovered_ids"].append("IF2702")
            manifest["products"]["IO"].update(stale=True, source_error="TEST DOUBLE", data_date="20261230")
            del manifest["products"]["HO"]
            path.write_text(json.dumps(manifest))
            result = make_report(self.config, DAY, at(DAY, 16))
            self.assertEqual(result["quality"], "FAIL")
            self.assertTrue({"IF_published_target_omission", "IO_listing_stale", "IO_listing_source_failure",
                             "HO_listing_missing", "MO_subscription_pending"} <= set(result["manual_review"]))
            issue = next(item for item in result["ctp"]["subscription_issues"] if item["product"] == "MO")
            self.assertEqual((issue["severity"], issue["recovered_us"], issue["pending_confirmed"]),
                             ("FAIL", None, True))

    def test_missing_daily_tasks_retry_and_never_backfill_missing_observation(self):
        self.formal_lock()
        review_day = DAY + timedelta(days=1)
        self.full_day(DAY, missing_slot=at(DAY, 13)).close()
        path = self.config["state"] / "reports/20261231/v2"
        auto(self.config, datetime(2027, 1, 1, 8, 40, tzinfo=ZONE))
        self.assertFalse((path / "review.json").exists())
        with closing(sqlite3.connect(self.data / "20261231.sqlite")) as db:
            with db:
                db.execute("UPDATE market_bars SET bar_close=11 WHERE id=1")
            auto(self.config, datetime(2027, 1, 1, 16, tzinfo=ZONE))
        self.assertTrue((path / "close.json").is_file())
        self.assertTrue((path / "review.json").is_file())
        result = summaries(self.config, DAY, DAY, at(review_day, 16))["days"][0]
        self.assertFalse(result["complete_observation_day"])
        self.assertIn(at(DAY, 13), result["missing_elapsed_observation_slots_us"])

    def test_identity_conflicts_are_failed_even_with_complete_sampling(self):
        for label, opts in (("market_run_conflict", {"market_run": SECOND_RUN}),
                            ("runtime_run_conflict", {"runtime_run": SECOND_RUN}),
                            ("stock_storage_run_conflict", {"stock_run": SECOND_RUN}),
                            ("formal_container_not_unique_and_running", {"bad_container": True})):
            with self.subTest(label=label):
                self.setUp()
                self.formal_lock()
                with closing(self.full_day(DAY, **opts)):
                    report = make_report(self.config, DAY, at(DAY, 16))
                self.assertEqual(report["observation_slots"]["ratio"], 1)
                self.assertFalse(report["complete_observation_day"])
                self.assertEqual(report["quality"], "FAIL")
                self.assertIn(label, report["identity"]["conflicts"])

    def test_subscription_issues_affect_daily_and_summary_quality(self):
        self.formal_lock()
        with closing(self.full_day(DAY, subscription=lambda slot: "failed")):
            report = make_report(self.config, DAY, at(DAY, 16))
            self.assertEqual(report["ctp"]["products"]["MO"]["buckets"]["ratio"], 1)
            self.assertIn("MO_subscription_failed", report["manual_review"])
            self.assertEqual(report["quality"], "FAIL")
            self.assertTrue(report["complete_observation_day"])
            self.assertIn("MO subscription_failed FAIL", render_day(report))
            self.assertEqual(report["ctp"]["products"]["MO"]["listing"]["independent_full_listing"], "UNKNOWN")
            self.full_host(DAY, subscription=lambda slot: {at(DAY, 10): "failed",
                                                           at(DAY, 10, 1): "pending"}.get(slot))
            recovered = make_report(self.config, DAY, at(DAY, 16))
            self.assertEqual(recovered["quality"], "WARN")
            self.assertIn("MO_subscription_pending", recovered["manual_review"])
            self.assertIn("MO_subscription_failed", recovered["manual_review"])
            self.assertEqual(len(recovered["ctp"]["subscription_issues"]), 2)
            self.assertTrue(all(item["recovered_us"] for item in recovered["ctp"]["subscription_issues"]))
            self.assertIn("MO subscription_failed WARN", render_day(recovered))
            self.assertIn("MO subscription_pending WARN", render_day(recovered))
            with closing(sqlite3.connect(self.data / "collector-runtime.sqlite")) as runtime, runtime:
                runtime.execute("UPDATE runtime_snapshots SET subscribed_count=6,subscription_failed=1 "
                                "WHERE interval_start_us=?", (at(DAY, 10),))
            recovered = make_report(self.config, DAY, at(DAY, 16))
            self.assertIn("runtime_confirmed_subscription_failures", recovered["manual_review"])
            self.assertEqual(recovered["runtime"]["active_subscription_failures"][RUN]["peak_contracts"], 1)
            publish_day(self.config, recovered, "close", at(DAY, 16))
            with closing(sqlite3.connect(self.data / "collector-runtime.sqlite")) as runtime, runtime:
                runtime.execute("UPDATE runtime_snapshots SET subscribed_count=6 WHERE interval_start_us>?", (at(DAY, 10),))
            aggregate_unresolved = make_report(self.config, DAY, at(DAY, 16))
            self.assertEqual(aggregate_unresolved["quality"], "FAIL")
            self.assertIsNone(aggregate_unresolved["runtime"]["active_subscription_failures"][RUN]["recovered_us"])
            self.assertIn("恢复 未证实", render_day(aggregate_unresolved))
        cross = summaries(self.config, DAY, DAY, at(DAY, 16))
        self.assertEqual(cross["open_day_quality"], {"WARN": 1})
        self.assertEqual(cross["complete_days"], 1)
        self.assertEqual(cross["reliability_accepted_days"], 0)

    def test_cross_day_rejects_new_failure_or_unverified_review_and_recovers(self):
        self.formal_lock()
        days = [date(2026, 12, 30), DAY, date(2027, 1, 4)]
        cutoff = at(days[-1], 16)
        for day in days:
            with closing(self.full_day(day)):
                publish_day(self.config, make_report(self.config, day, at(day, 16)), "close", at(day, 16))
        folder = self.config["state"] / "reports/20261231/v2"
        oldest = json.loads((folder / "close.json").read_text())["revision"]
        review = at(date(2027, 1, 1), 8, 40)

        def check(quality, accepted, longest):
            result = summaries(self.config, days[0], days[-1], cutoff)
            day = next(report for report in result["days"] if report["date"] == DAY_ID)
            self.assertEqual(day["quality"], quality)
            self.assertEqual(day["reliability_accepted"], accepted)
            self.assertEqual(result["longest_consecutive_reliability_days"], longest)
            self.assertEqual(result["reliability_accepted_days"], 3 if accepted else 2)
            self.assertIn(f"## {DAY_ID} · {quality}", render_day(day))
            self.assertIn(f"可靠性通过 {accepted}", render_day(day))
            return day

        check("PASS", True, 3)
        unavailable = make_report(self.config, DAY, review)
        self.assertEqual(unavailable["ctp"]["status"], "unavailable")
        publish_day(self.config, unavailable, "review", review)
        fallback = check("PASS", True, 3)
        self.assertEqual(fallback["historical_evidence"]["current_read"]["last_attempt"]["quality"], "UNKNOWN")

        with closing(sqlite3.connect(self.data / "collector-runtime.sqlite")) as db, db:
            db.execute("UPDATE runtime_snapshots SET connected=0,logged_in=0 WHERE interval_start_us=?",
                       (at(DAY, 10),))
        known_failure = make_report(self.config, DAY, review + SECOND)
        self.assertEqual(known_failure["ctp"]["status"], "unavailable")
        self.assertIn("ctp_session_unavailable_in_trading", known_failure["manual_review"])
        unreadable = publish_day(self.config, known_failure, "review", review + SECOND)
        fallback = check("FAIL", False, 1)
        self.assertEqual(fallback["historical_evidence"]["selected"]["revision"], oldest)
        self.assertEqual(fallback["historical_evidence"]["current_read"]["confirmed_failure"]["revision"], unreadable)

        with closing(sqlite3.connect(self.data / "collector-runtime.sqlite")) as db, db:
            db.execute("UPDATE runtime_snapshots SET connected=1,logged_in=1 WHERE interval_start_us=?",
                       (at(DAY, 10),))
        with closing(sqlite3.connect(self.data / "20261231.sqlite")) as db:
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us+1 WHERE id=1")
            failure = make_report(self.config, DAY, review + 2 * SECOND)
            self.assertIn("IF_invalid_bar_time", failure["manual_review"])
            digest = publish_day(self.config, failure, "review", review + 2 * SECOND)
            check("FAIL", False, 1)
            revision = folder / "revisions" / (digest + ".json")
            exact_bytes = revision.read_bytes()
            revision.write_bytes(exact_bytes + b" ")
            # The independently verified unavailable-market failure still applies.
            check("FAIL", False, 1)
            # Corrupt only the newer report in a query where the close was the last otherwise usable evidence.
            older_failure = folder / "revisions" / (unreadable + ".json")
            older_failure_bytes = older_failure.read_bytes()
            older_failure.unlink()
            corrupt = check("UNKNOWN", False, 1)
            self.assertEqual(corrupt["historical_evidence"]["selected"]["revision"], oldest)
            self.assertIn("newer_report_revision_unverified", corrupt["manual_review"])
            revision.unlink()
            check("UNKNOWN", False, 1)
            (folder / "review.json").write_text('{"revision":"invalid pointer"}')
            older_failure.write_bytes(older_failure_bytes)
            revision.write_bytes(exact_bytes)
            self.assertTrue(check("FAIL", False, 1)["historical_evidence"]["validation_errors"])
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us WHERE id=1")
            recovered = publish_day(self.config, make_report(self.config, DAY, review + 3 * SECOND),
                                    "review", review + 3 * SECOND)
        self.assertEqual(check("PASS", True, 3)["historical_evidence"]["selected"]["revision"], recovered)
        # Breaking the stage pointer alone leaves the verified repair eligible.
        (folder / "review.json").write_text('{"revision":"invalid pointer"}')
        self.assertTrue(check("PASS", True, 3)["historical_evidence"]["validation_errors"])

    def test_damaged_newest_review_does_not_promote_old_close_in_cli_summary(self):
        self.formal_lock()
        now = at(DAY + timedelta(days=1), 8, 40)
        close_at = at(DAY, 16)
        state = self.config["state"]
        with closing(self.full_day(DAY)) as market:
            old = publish_day(self.config, make_report(self.config, DAY, close_at), "close", close_at)
            with market:
                market.execute("UPDATE market_bars SET first_received_us=last_received_us+1 WHERE id=1")
            digest = publish_day(self.config, make_report(self.config, DAY, now), "review", now)
            path = state / f"reports/20261231/v2/revisions/{digest}.json"
            path.write_bytes(path.read_bytes() + b" ")
            config_path = state / "config.json"
            config_path.write_text(json.dumps(self.config, default=str))
            output = state / "manual" / "regression"
            args = ["observation", "--config", str(config_path), "summary", "--from", DAY_ID,
                    "--to", DAY_ID, "--cutoff", stamp(now), "--output", str(output)]
            with (patch.object(sys, "argv", args),
                  patch("scripts.runtime_observation.datetime", wraps=datetime) as clock):
                clock.now.return_value = datetime.fromisoformat(stamp(now))
                self.assertEqual(main(), 0)
            report = json.loads(output.with_suffix(".json").read_text())
            self.assertEqual(report["reliability_accepted_days"], 0)
            self.assertEqual(report["current_consecutive_reliability_days"], 0)
            self.assertEqual(report["open_day_quality"], {"UNKNOWN": 1})
            evidence = report["days"][0]["historical_evidence"]
            self.assertEqual(evidence["selected"]["revision"], old)
            self.assertIn("fingerprint mismatch", str(evidence["validation_errors"]))
            markdown = output.with_suffix(".md").read_text()
            self.assertIn("## 20261231 · UNKNOWN", markdown)
            self.assertIn("可靠性通过 0，当前连续 0，最长连续 0", markdown)
            path.unlink()
            missing = summaries(self.config, DAY, DAY, now)
            self.assertEqual(missing["open_day_quality"], {"UNKNOWN": 1})
            with market:
                market.execute("UPDATE market_bars SET first_received_us=last_received_us WHERE id=1")
            cutoff = now + SECOND
            digest = publish_day(self.config, make_report(self.config, DAY, cutoff), "review", cutoff)
            restored = summaries(self.config, DAY, DAY, cutoff)
            self.assertEqual(restored["reliability_accepted_days"], 1)
            self.assertEqual(restored["days"][0]["historical_evidence"]["selected"]["revision"], digest)
            self.assertFalse(path.exists())

    def repeated_publication(self, db, stage="review"):
        close_at = at(DAY, 16)
        first = at(DAY + timedelta(days=1), 8, 40) if stage == "review" else close_at
        latest = first + SECOND
        publish_day(self.config, make_report(self.config, DAY, close_at), "close", close_at)
        previous = publish_day(self.config, make_report(self.config, DAY, first), stage, first)
        with db:
            db.execute("UPDATE market_bars SET first_received_us=last_received_us+1 WHERE id=1")
        report = make_report(self.config, DAY, latest)
        self.assertIn("IF_invalid_bar_time", report["manual_review"])
        publish_day(self.config, report, stage, latest)
        folder = self.config["state"] / "reports" / DAY_ID / "v2"
        pointer = folder / f"{stage}.json"
        journal = folder / "history" / (hashlib.sha256(pointer.read_bytes()).hexdigest() + ".json")
        self.assertTrue(journal.is_file())
        self.assertTrue((self.data / f"{DAY_ID}.sqlite-wal").is_file())
        self.assert_day_selection(latest, "FAIL", False, json.loads(pointer.read_bytes())["revision"])
        return first, latest, previous, pointer, journal

    def assert_day_selection(self, cutoff, quality, accepted, revision):
        result = summaries(self.config, DAY, DAY, cutoff)
        day = result["days"][0]
        self.assertEqual((day["quality"], day["reliability_accepted"]), (quality, accepted))
        self.assertEqual(result["open_day_quality"], {quality: 1})
        self.assertEqual(result["reliability_accepted_days"], int(accepted))
        self.assertEqual(day["historical_evidence"]["selected"]["revision"], revision)
        self.assertIn(f"## {DAY_ID} · {quality}", render_day(day))
        if quality == "UNKNOWN":
            self.assertIn("newer_report_revision_unverified", render_day(day))
            current = day["historical_evidence"]["current_read"]
            self.assertEqual(current["selected_quality"], "PASS")
            self.assertTrue(current["unverified_newer_revisions"])
        return day

    def test_missing_latest_review_publication_keeps_old_pass_historical(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            _, latest, previous, pointer, journal = self.repeated_publication(db)
            original = pointer.read_bytes()
            revision = pointer.parent / "revisions" / (json.loads(original)["revision"] + ".json")
            revision_bytes = revision.read_bytes()
            journal.unlink()
            day = self.assert_day_selection(latest, "UNKNOWN", False, previous)
            self.assertIn("stage pointer has no verified publication", render_day(day))
            self.assertEqual(pointer.read_bytes(), original)
            self.assertEqual(revision.read_bytes(), revision_bytes)

    def test_missing_latest_close_publication_keeps_old_pass_historical(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            _, latest, previous, _, journal = self.repeated_publication(db, "close")
            journal.unlink()
            self.assert_day_selection(latest, "UNKNOWN", False, previous)

    def test_corrupt_latest_journal_is_scoped_by_bound_pointer(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            first, latest, previous, _, journal = self.repeated_publication(db)
            damaged = journal.read_bytes() + b" "
            journal.write_bytes(damaged)
            self.assert_day_selection(latest, "UNKNOWN", False, previous)
            self.assert_day_selection(first, "PASS", True, previous)
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us WHERE id=1")
            recovered_at = latest + SECOND
            recovered = publish_day(self.config, make_report(self.config, DAY, recovered_at), "review", recovered_at)
            self.assert_day_selection(recovered_at, "PASS", True, recovered)
            self.assert_day_selection(latest, "UNKNOWN", False, previous)
            self.assert_day_selection(first, "PASS", True, previous)
            self.assertEqual(journal.read_bytes(), damaged)

    def test_pointer_damage_alone_preserves_verified_review(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            _, latest, _, pointer, _ = self.repeated_publication(db)
            now = latest + SECOND
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us WHERE id=1")
            digest = publish_day(self.config, make_report(self.config, DAY, now), "review", now)
            valid = json.loads(pointer.read_bytes())
            for changes in ({"revision": "../invalid"}, {"revision": "f" * 64},
                            {"cutoff_us": now + SECOND, "attempted_us": now + SECOND},
                            {"attempted_us": now + SECOND}):
                with self.subTest(changes=changes):
                    pointer.write_text(json.dumps({**valid, **changes}))
                    day = self.assert_day_selection(now + SECOND, "PASS", True, digest)
                    self.assertTrue(day["historical_evidence"]["validation_errors"])

    def test_missing_old_journal_preserves_latest_verified_review(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            _, latest, previous, pointer, _ = self.repeated_publication(db)
            digest = json.loads(pointer.read_bytes())["revision"]
            old, = (p for p in (pointer.parent / "history").glob("*.json")
                    if json.loads(p.read_bytes())["revision"] == previous)
            old.unlink()
            self.assert_day_selection(latest, "FAIL", False, digest)

    def test_auto_republishes_at_missing_publication_cutoff(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            first, latest, previous, pointer, journal = self.repeated_publication(db)
            journal.unlink()
            self.assert_day_selection(latest, "UNKNOWN", False, previous)
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us WHERE id=1")
            older = publish_day(self.config, make_report(self.config, DAY, first), "review", latest + SECOND)
            self.assert_day_selection(latest, "UNKNOWN", False, older)
            reconcile(self.config, DAY, "review", first, latest + 2 * SECOND, skip_completed=True)
            repaired = json.loads(pointer.read_bytes())
            self.assertEqual(repaired["cutoff_us"], latest)
            self.assert_day_selection(latest, "PASS", True, repaired["revision"])
            self.assert_day_selection(first, "PASS", True, older)

    def test_missing_middle_day_publication_breaks_pass_streak_in_cli(self):
        self.formal_lock()
        dates = [date(2026, 12, 30), DAY, date(2027, 1, 4)]
        with closing(self.full_day(DAY)) as db:
            _, _, _, _, journal = self.repeated_publication(db)
        for day in (dates[0], dates[-1]):
            with closing(self.full_day(day)):
                end = at(day, 16)
                publish_day(self.config, make_report(self.config, day, end), "close", end)
        cutoff = at(dates[-1], 16)
        state = self.config["state"]
        config_path = state / "config.json"
        config_path.write_text(json.dumps(self.config, default=str))
        output = state / "manual" / "regression"
        args = ["observation", "--config", str(config_path), "summary", "--from", "20261230",
                "--to", "20270104", "--cutoff", stamp(cutoff), "--output", str(output)]
        for quality in ("FAIL", "UNKNOWN"):
            with (patch.object(sys, "argv", args),
                  patch("scripts.runtime_observation.datetime", wraps=datetime) as clock):
                clock.now.return_value = datetime.fromisoformat(stamp(cutoff))
                self.assertEqual(main(), 0)
            report = json.loads(output.with_suffix(".json").read_bytes())
            counts = tuple(report[key] for key in ("reliability_accepted_days", "current_consecutive_reliability_days",
                                                   "longest_consecutive_reliability_days"))
            self.assertEqual(counts, (2, 1, 1))
            self.assertEqual(report["open_day_quality"], {"PASS": 2, quality: 1})
            markdown = output.with_suffix(".md").read_text()
            self.assertIn("可靠性通过 2，当前连续 1，最长连续 1", markdown)
            self.assertIn(f"## {DAY_ID} · {quality}", markdown)
            if quality == "FAIL":
                journal.unlink()

    def test_historical_cutoff_excludes_missing_later_review_and_keeps_its_gap(self):
        self.formal_lock()
        with closing(self.full_day(DAY)) as db:
            first, latest, previous, _, journal = self.repeated_publication(db)
            journal.unlink()
            historical = self.assert_day_selection(first, "PASS", True, previous)
            self.assertEqual(historical["historical_evidence"]["current_read"]["last_attempt"]["cutoff_us"], first)
            self.assert_day_selection(latest, "UNKNOWN", False, previous)
            with db:
                db.execute("UPDATE market_bars SET first_received_us=last_received_us WHERE id=1")
            recovered_at = latest + SECOND
            recovered = publish_day(self.config, make_report(self.config, DAY, recovered_at), "review", recovered_at)
            self.assert_day_selection(recovered_at, "PASS", True, recovered)
            self.assert_day_selection(latest, "UNKNOWN", False, previous)
            self.assert_day_selection(first, "PASS", True, previous)

    def test_failed_days_are_rendered_published_and_scheduled_with_empty_sources(self):
        cases = [
            ("permission_denied", 403, "stock_authorization_denied"),
            ("invalid_credentials", 401, "stock_authorization_denied"),
            ("timeout", None, "stock_valid_batch_ratio"),
            ("all_invalid", 200, "stock_valid_batch_ratio"),
            ("empty_stock", None, "stock_request_cadence"),
            ("no_market_bars", None, "IF_product_bucket_coverage"),
            ("market_unavailable", None, "insufficient_source_or_elapsed_session_evidence"),
            ("stock_unavailable", None, "insufficient_source_or_elapsed_session_evidence"),
            ("runtime_failed", None, "runtime_confirmed_subscription_failures"),
        ]
        at_close = at(DAY, 16)
        for outcome, http, reason in cases:
            with self.subTest(outcome=outcome):
                self.setUp()
                self.formal_lock()
                self.full_runtime(DAY)
                self.full_host(DAY)
                with closing(self.full_market(DAY)) as market:
                    if outcome == "no_market_bars":
                        with market:
                            market.execute("DELETE FROM market_bars")
                    if outcome in ("no_market_bars", "market_unavailable", "stock_unavailable", "runtime_failed"):
                        self.full_stock(DAY)
                    else:
                        with closing(DayStore(self.stock / "20261231.sqlite")) as store:
                            for minute in range(227 if outcome in ("timeout", "all_invalid") else
                                                0 if outcome == "empty_stock" else 1):
                                request = (at(DAY, 9, 30) + minute * 60 * SECOND if minute < 120 else
                                           at(DAY, 13) + (minute - 120) * 60 * SECOND) // 1000
                                batch = store.reserve(SOURCE_RUN, SYMBOLS, request, 60_000)
                                if outcome == "all_invalid":
                                    quotes = [{"symbol": code, "region": "CN", "timestamp": request,
                                               "last_price": -1.0} for code in SYMBOLS]
                                    store.finish(batch, request + 100, lambda: request + 500, SYMBOLS, quotes, 60_000)
                                else:
                                    store.finish(batch, request + 100, lambda: request + 500, SYMBOLS, [], 60_000,
                                                 outcome=outcome, http_status=http)
                    if outcome == "runtime_failed":
                        with closing(sqlite3.connect(self.data / "collector-runtime.sqlite")) as runtime, runtime:
                            runtime.execute("UPDATE runtime_snapshots SET subscription_failed=1,subscribed_count=6")
                    if outcome == "market_unavailable":
                        market.close()  # The independent writer lock still prevents unsafe fallback.
                    if outcome == "stock_unavailable":
                        (self.stock / "20261231.sqlite").write_text("TEST DOUBLE unavailable SQLite")
                    report = make_report(self.config, DAY, at_close)
                    expected = "UNKNOWN" if outcome.endswith("_unavailable") else "FAIL"
                    self.assertEqual(report["quality"], expected)
                    self.assertIn(reason, report["manual_review"])
                    if http in (401, 403):
                        self.assertTrue(report["complete_observation_day"])
                        self.assertIsNone(report["stock"]["watermark"]["quote_id"])
                    if outcome == "no_market_bars":
                        self.assertEqual(report["ctp"]["watermark"]["id"], 0)
                        self.assertIsNone(report["ctp"]["watermark"]["committed_us"])
                    markdown = render_day(report)
                    self.assertIn(reason, markdown)
                    if outcome == "runtime_failed":
                        self.assertIn("恢复 未证实", markdown)
                    digest = publish_day(self.config, report, "close", at_close)
                    output = self.config["state"] / "reports/20261231/v2"
                    revision = output / "revisions" / digest
                    self.assertEqual(json.loads(revision.with_suffix(".json").read_text())["quality"], expected)
                    self.assertEqual(revision.with_suffix(".md").read_text(), markdown)
                    next_review = at(DAY + timedelta(days=1), 8, 40)
                    self.assertEqual(auto(self.config, datetime.fromisoformat(stamp(next_review))), 0)
                    result = summaries(self.config, DAY, DAY, next_review)
                    self.assertEqual(result["days"][0]["quality"], expected)
                    self.assertEqual(result["reliability_accepted_days"], 0)
                    reviewed = result["days"][0]["historical_evidence"]["current_read"]["last_attempt"]
                    self.assertEqual((reviewed["stage"], reviewed["quality"]), ("review", expected))

    def test_auto_isolates_and_persists_job_exception_and_retries_past_next_day(self):
        self.formal_lock()
        today = date(2027, 1, 4)
        now = datetime.fromisoformat(stamp(at(today, 16)))
        with closing(self.full_day(today)):
            def fail_review(config, report, stage, attempted_us):
                if stage == "review" and report["date"] == "20270103":
                    raise ValueError("TEST DOUBLE publish error")
                return publish_day(config, report, stage, attempted_us)

            state = self.config["state"]
            config_path = state / "config.json"
            config_path.write_text(json.dumps(self.config, default=str))
            with (patch.object(sys, "argv", ["observation", "--config", str(config_path), "auto"]),
                  patch("scripts.runtime_observation.datetime", wraps=datetime) as clock,
                  patch("scripts.runtime_observation.publish_day", side_effect=fail_review)):
                clock.now.return_value = now
                self.assertEqual(main(), 1)
            pending = state / "report-jobs/pending/20270103-review.json"
            self.assertEqual(json.loads(pending.read_text())["error_type"], "ValueError")
            self.assertEqual(len(list((state / "report-jobs/errors").glob("*.json"))), 1)
            self.assertTrue((state / "reports/20270103/v2/close.json").exists())
            self.assertEqual(summaries(self.config, today, today, at(today, 16))["open_day_quality"], {"PASS": 1})
            self.assertEqual(auto(self.config, now + timedelta(days=1)), 0)
            self.assertFalse(pending.exists())
            self.assertTrue((state / "reports/20270103/v2/review.json").exists())
            self.assertEqual(len(list((state / "report-jobs/errors").glob("*.json"))), 1)

    def test_subscription_retry_states_and_connection_boundaries(self):
        calendar = calendar_day(DAY)
        code = CODES[-1]
        other = "MO2701-P-7000"

        def sample(minute, state, *, contract=code, run=RUN, connection=1, logged_in=True, hour=10):
            return {"ctp": {"run_id": run, "connections": connection, "heartbeat_us": at(DAY, hour, minute),
                            "connected": logged_in, "logged_in": logged_in},
                    "instruments": {contract: [state]} if state is not None else {}}

        for states in (["failed"], ["failed", "pending"], ["pending", "failed", "pending"],
                       ["failed", "pending", "failed", "not_sent"]):
            with self.subTest(states=states):
                records = [sample(minute, state) for minute, state in enumerate([*states, "subscribed"])]
                issues = subscription_issues(records, {}, calendar)
                self.assertEqual([item["kind"] for item in issues], ["subscription_" + state for state in states])
                self.assertTrue(all(item["recovered_us"] == at(DAY, 10, len(states))
                                    and item["severity"] == "WARN" for item in issues))

        for next_sample in (sample(1, "subscribed", run=SECOND_RUN),
                            sample(1, "subscribed", contract=other),
                            sample(1, "subscribed", connection=2),
                            sample(1, "pending")):
            with self.subTest(next_sample=next_sample):
                issues = subscription_issues([sample(0, "failed"), next_sample], {}, calendar)
                self.assertEqual((issues[0]["severity"], issues[0]["recovered_us"]), ("FAIL", None))
        reconnect = [sample(0, "failed"), sample(1, None, logged_in=False),
                     sample(2, "pending", connection=2), sample(3, "subscribed", connection=2)]
        issues = subscription_issues(reconnect, {}, calendar)
        self.assertEqual([(item["connection"], item["recovered_us"]) for item in issues],
                         [(1, None), (2, at(DAY, 10, 3))])
        historical = [sample(0, "failed", connection=None), sample(1, "subscribed", connection=None)]
        self.assertIsNone(subscription_issues(historical, {}, calendar)[0]["recovered_us"])
        closed = [sample(0, "failed", hour=12), sample(1, None, hour=12, logged_in=False)]
        self.assertEqual([item["severity"] for item in subscription_issues(closed, {}, calendar)], ["WARN"])
        omitted = subscription_issues([sample(0, None)], {RUN: {"MO": {code}}}, calendar)
        self.assertEqual((omitted[0]["kind"], omitted[0]["severity"]), ("target_omitted", "FAIL"))
        waiting = subscription_issues([sample(0, "not_sent"), sample(1, "pending")], {}, calendar)
        self.assertEqual(waiting[-1]["severity"], "FAIL")
        # A confirmed subscription has no implied quote callback.
        self.assertEqual(subscription_issues([sample(0, "subscribed")], {}, calendar), [])

    def test_strict_as_of_context_and_window_local_statistics(self):
        store = DayStore(self.stock / "20261231.sqlite")
        try:
            for h, m, symbols in ((9, 57, SYMBOLS), (9, 59, SYMBOLS), (10, 0, SYMBOLS[:1]),
                                  (11, 29, SYMBOLS), (13, 0, SYMBOLS[:2])):
                self.stock_batch(store, at(DAY, h, m) // 1000, symbols)
        finally:
            store.close()
        points = (at(DAY, 10), at(DAY, 10) + SECOND, at(DAY, 10, 2) + SECOND,
                  at(DAY, 11, 45), at(DAY, 13), at(DAY, 13) + SECOND)
        cutoff = at(DAY, 13, 2)
        whole = make_report(self.config, DAY, cutoff, as_of=points)["stock"]
        window = make_report(self.config, DAY, cutoff, start=at(DAY, 10), as_of=points)["stock"]
        later = make_report(self.config, DAY, cutoff, start=at(DAY, 10) + SECOND, as_of=points[1:])["stock"]
        self.assertEqual(whole["strict_as_of_points"], window["strict_as_of_points"])
        self.assertEqual(window["strict_as_of_points"][1:], later["strict_as_of_points"])
        research = window["strict_as_of_points"]
        self.assertEqual([len(row["missing"]) for row in research], [0, 0, 5, 5, 3])
        self.assertTrue(all(item["source_us"] == at(DAY, 9, 59) for item in research[0]["selected"].values()))
        self.assertEqual(research[1]["selected"][SYMBOLS[0]]["source_us"], at(DAY, 10))
        self.assertEqual(window["strict_as_of_outside_continuous"], [stamp(at(DAY, 11, 45))])
        self.assertEqual(window["reservation"]["numerator"], 3)
        self.assertEqual(window["http_success"]["numerator"], 3)
        self.assertEqual(window["valid_new_observations"], 8)
        self.assertEqual(window["five_valid_batches"]["numerator"], 1)


if __name__ == "__main__":
    unittest.main()
