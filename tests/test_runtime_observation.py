"""TEST DOUBLE regression for the host observer and daily quality reports."""
from contextlib import closing
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from data_provider.market_calendar import ZONE
from data_provider.tests.runtime_fixture import create_runtime_schema
from scripts.observation_audit import BAR, SECOND, at, calendar_day, ctp_report, expected_buckets, runtime_report
from scripts.observation_host import gap_event, observe, read_records, schedule, target_container
from scripts.runtime_observation import auto, make_report, partial_projection, publish_day, summaries
from stock_collector.store import DayStore

DAY = date(2026, 12, 31)
DAY_ID = "20261231"
START = at(DAY, 9, 30)
RUN = "a" * 32
SECOND_RUN = "b" * 32
SYMBOLS = ["300100.SZ", "300302.SZ", "300676.SZ", "301150.SZ", "603618.SH"]


class ObservationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dm-observation-test-double-")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "TEST-DOUBLE"
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.stock = self.root / "stock-data"
        self.stock.mkdir()
        self.config = {"deployment_root": self.root, "state": base / "observer", "revision": "TEST DOUBLE",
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
        revision = publish_day(self.config["state"], closing, "close")
        self.assertEqual(revision, publish_day(self.config["state"], closing, "close"))
        auto(self.config, datetime(2027, 1, 1, 8, 41, tzinfo=ZONE))
        auto(self.config, datetime(2027, 1, 1, 8, 42, tzinfo=ZONE))
        folder = self.config["state"] / "reports" / DAY_ID
        self.assertEqual(len(list((folder / "revisions").glob("*.json"))), 2)
        review = json.loads((folder / "review.json").read_text())
        self.assertEqual(review["changes"]["before"], revision)
        cross = summaries(self.config, DAY, date(2027, 1, 1), at(date(2027, 1, 1), 9))
        self.assertEqual(cross["longest_consecutive_complete_days"], 0)
        self.assertEqual(cross["days"][1]["calendar"]["ctp"], "CLOSED")


if __name__ == "__main__":
    unittest.main()
