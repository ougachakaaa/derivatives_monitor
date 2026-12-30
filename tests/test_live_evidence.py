"""Isolated TEST DOUBLE evidence, session gates and cutover convergence."""
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from data_provider.market_calendar import INDEX_PRODUCTS
from data_provider.runtime_status import CURRENT_COUNTERS
from scripts import collection_status as status, cutover, live_continuity, sample_live as live
from stock_collector.store import DayStore


DAY = "20261230"
START = int(datetime(2026, 12, 30, 10, tzinfo=status.SHANGHAI).timestamp() * 1_000_000)
CTP_RUN = "a" * 32
STOCK_RUN = "b" * 32
SYMBOLS = ["600000.SH", "000001.SZ"]
CODES = dict(zip(INDEX_PRODUCTS, ("IF2701", "IH2701", "IC2701", "IM2701",
                                  "IO2701-C-4000", "HO2701-C-4000", "MO2701-C-6000")))


def snapshot(step):
    stamp = START + step * 300_000_000
    started = datetime.utcfromtimestamp(START / 1_000_000 - 1).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
    return {
        "observed_us": stamp, "container": f'{"1"*64} sha256:{"2"*64} monitor:{"3"*40} {started} 0 {"3"*40} test monitor',
        "processes": {"collector": {"pid": 9, "state": "running", "started_us": START - 500_000,
                                    "watchdog": f"1 active run_id={CTP_RUN}"},
                      "stock": {"pid": 11, "state": "running", "started_us": START - 500_000}},
        "ctp": {"run_id": CTP_RUN, "heartbeat_current": True, "publication_us": stamp - 100,
                "connected": True, "logged_in": True, "subscription_state": "complete",
                "counters": {k: 0 if k in ("connections", "disconnections") else step for k in CURRENT_COUNTERS},
                "instruments": {code: dict(ticks_received=step, callbacks_accepted=step,
                                           bars_written=step, late_callbacks=0) for code in CODES.values()}},
        "stock": {"run_id": STOCK_RUN, "heartbeat_current": True, "heartbeat_ms": stamp // 1000 - 20,
                  "credentials_configured": True, "interval_seconds": 60, "symbols": list(SYMBOLS),
                  "status": "continuous", "source_available": True, "source_fresh": True},
        "stock_config": {"enabled": True, "interval_seconds": 60, "symbols": list(SYMBOLS)},
        "watermarks": {"ctp": (step * 7, step * 7, stamp - 100)},
    }


class IdentityTest(unittest.TestCase):
    def test_missing_or_invalid_ctp_identity(self):
        fields = {
            "missing runtime": ("ctp", dict(run_id=None, heartbeat_current=False)),
            "invalid heartbeat": ("ctp", dict(heartbeat_current=False)),
            "stale heartbeat": ("ctp", dict(publication_us=START - 12_000_000)),
            "future heartbeat": ("ctp", dict(publication_us=START + 1_000_000_000)),
            "run change": ("ctp", dict(run_id="c" * 32)),
        }
        self.assertTrue(live.stable([snapshot(i) for i in range(3)], "collector"))
        for name, (section, change) in fields.items():
            with self.subTest(name=name):
                samples = [snapshot(i) for i in range(3)]
                samples[1][section].update(change)
                self.assertFalse(live.stable(samples, "collector"))
        samples = [snapshot(i) for i in range(3)]
        for row in samples:
            row["ctp"].update(run_id=None, heartbeat_current=False)
        self.assertFalse(live.stable(samples, "collector"))

    def test_restart_and_counter_regression(self):
        samples = [snapshot(i) for i in range(3)]
        samples[1]["processes"]["collector"]["pid"] = 13
        self.assertFalse(live.stable(samples, "collector"))
        samples = [snapshot(i) for i in range(3)]
        samples[2]["container"] = samples[2]["container"].replace(" 0 ", " 1 ")
        self.assertFalse(live.stable(samples, "collector"))
        samples = [snapshot(i) for i in range(3)]
        samples[2]["ctp"]["counters"]["bars_written"] = 0
        self.assertIsNone(live.ctp_delta(*samples[1:]))
        samples[2]["ctp"]["counters"]["bars_written"] = None
        self.assertIsNone(live.ctp_delta(*samples[1:]))
        samples = [snapshot(i) for i in range(3)]
        samples[2]["ctp"]["instruments"][CODES["IF"]]["ticks_received"] = 0
        self.assertIsNone(live.ctp_delta(*samples[1:]))

    def test_stock_restart_configuration_and_interval(self):
        self.assertTrue(live.stable([snapshot(i) for i in range(3)], "stock"))
        for field, value in (("run_id", "c" * 32), ("symbols", [SYMBOLS[0]]), ("interval_seconds", 120)):
            with self.subTest(field=field):
                samples = [snapshot(i) for i in range(3)]
                samples[1]["stock"][field] = value
                self.assertFalse(live.stable(samples, "stock"))
        samples = [snapshot(i) for i in range(3)]
        samples[1]["processes"]["stock"]["pid"] = 15
        self.assertFalse(live.stable(samples, "stock"))

    def test_healthy_identity_does_not_pass_absent_writes(self):
        samples = [snapshot(i) for i in range(3)]
        empty = {"storage": {"status": "read", "window_rows": 0}, "products": {}}
        interval = {"ctp_delta": live.ctp_delta(*samples[:2]), "ctp_bars": empty,
                    "stock": {"status": "no_stock_day", "symbols": {}},
                    "stock_csv": {"status": "no_stock_day"}}
        with patch.object(live, "interval_evidence", return_value=interval):
            result = live.summarize(Path("/unused"), DAY, samples, (START - 1, START + 900_000_000), [])
        self.assertTrue(result["stable_ctp_identity"])
        self.assertTrue(result["ctp_callbacks_continuous"])
        self.assertFalse(result["ctp_bar_commits_continuous"])
        self.assertFalse(result["dual_source_continuity_verified"])

    def test_session_guard_covers_day_break_and_close(self):
        now = datetime.fromtimestamp(START / 1_000_000, status.SHANGHAI)
        self.assertIsNotNone(live.session_window(DAY, now, now + timedelta(minutes=15)))
        for start, end in (("11:25", "13:05"), ("14:45", "15:00"), ("09:29", "09:45")):
            with self.subTest(start=start):
                points = [datetime.fromisoformat(f"2026-12-30T{stamp}+08:00") for stamp in (start, end)]
                self.assertIsNone(live.session_window(DAY, *points))


class StockWindowTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="TEST-DOUBLE-live-evidence-")
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.stock_dir = self.directory / "stock-data"
        self.stock_dir.mkdir()
        self.store = DayStore(self.stock_dir / f"{DAY}.sqlite")
        self.addCleanup(self.store.close)
        self.base = START // 1000

    def batch(self, minute, offsets, *, run=STOCK_RUN, symbols=SYMBOLS, prices=None):
        stamp = self.base + minute * 60_000
        if prices is None:
            prices = [10.0] * len(offsets)
        rows = [{"symbol": symbol, "region": "CN", "timestamp": self.base + offset,
                 "last_price": price, "volume": 0, "amount": 0.0}
                for symbol, offset, price in zip(symbols, offsets, prices)]
        batch = self.store.reserve(run, symbols, stamp, 60_000)
        self.store.finish(batch, stamp + 1, lambda: stamp + 2, symbols, rows, 60_000)
        return batch

    def test_future_stale_duplicate_revision_and_missing(self):
        self.batch(0, [1, 0])
        self.batch(1, [1, 60_000 + 10_000])
        self.batch(2, [1], prices=[11.0])
        self.batch(3, [1, 180_000])
        result = status.stock_evidence(self.stock_dir, DAY, START)
        x, y = [result["symbols"][symbol] for symbol in SYMBOLS]
        self.assertEqual(x["new_rows"], 2)
        self.assertEqual(x["valid_new_rows"], 2)
        self.assertEqual(x["valid_observations"], 3)
        self.assertEqual(x["observations"]["duplicate"], 2)
        self.assertEqual(x["observations"]["revision"], 1)
        self.assertEqual(x["quality_counts"]["stale"], 1)
        self.assertEqual(y["quality_counts"]["future_source_time"], 1)
        self.assertEqual(y["observations"]["missing_symbol"], 1)
        self.assertEqual(y["valid_receive_delay_samples"], 2)
        self.assertEqual(y["receive_delay_samples"], 3)
        self.assertEqual(y["last_valid_source_ms"], self.base + 180_000)
        future_window = status.stock_evidence(self.stock_dir, DAY, START, upper_batch=2)["symbols"][SYMBOLS[1]]
        self.assertEqual(future_window["latest_quote"]["source_ms"], self.base)
        self.assertEqual(future_window["new_rows"], 2)
        self.assertEqual(future_window["valid_new_rows"], 1)

    def test_run_and_symbol_segments_do_not_merge(self):
        self.batch(0, [0, 0])
        self.batch(1, [60_000, 60_000], run="c" * 32)
        self.batch(2, [120_000], run="c" * 32, symbols=SYMBOLS[:1])
        result = status.stock_evidence(self.stock_dir, DAY, START)
        self.assertTrue(result["cross_run"])
        self.assertTrue(result["cross_symbols"])
        self.assertEqual(result["symbols"], {})
        self.assertEqual(len(result["segments"]), 3)
        current = dict(run_id="c" * 32, symbols=SYMBOLS[:1], interval_seconds=60)
        scoped = status.stock_evidence(self.stock_dir, DAY, START, lower_batch=2, current=current)
        self.assertEqual(list(scoped["symbols"]), SYMBOLS[:1])

    def test_inflight_request_and_commit_use_separate_watermarks(self):
        self.batch(0, [0, 0])
        result = status.stock_evidence(self.stock_dir, DAY, START + 1000, lower_request_batch=1,
                                       upper_completed_batch=1, upper_quote=2)
        self.assertEqual(result["symbols"][SYMBOLS[0]]["reserved"], 0)
        self.assertEqual(result["symbols"][SYMBOLS[0]]["valid_new_rows"], 1)
        after_sample = status.stock_evidence(self.stock_dir, DAY, START, upper_completed_batch=0, upper_quote=0)
        self.assertEqual(after_sample["symbols"][SYMBOLS[0]]["reserved"], 1)
        self.assertEqual(after_sample["symbols"][SYMBOLS[0]]["http_succeeded"], 0)

    def test_csv_window_and_field_mismatch(self):
        self.batch(0, [0, 0])
        self.batch(1, [60_000, 60_000])
        result = live.reconcile_stock(self.directory, DAY, lower_batch=1, upper_batch=2)
        self.assertEqual((result["status"], result["csv_rows"]), ("matched", 2))

        original = live.export_rows

        def altered(db, out, **window):
            from io import StringIO
            buffer = StringIO()
            original(db, buffer, **window)
            out.write(buffer.getvalue().replace(STOCK_RUN, "c" * 32, 1))

        with patch.object(live, "export_rows", altered):
            self.assertEqual(live.reconcile_stock(self.directory, DAY)["status"], "mismatch")

    def test_unchanged_price_progresses_but_only_duplicates_do_not(self):
        self.batch(0, [0, 0])
        self.batch(1, [60_000, 60_000])
        self.batch(2, [120_000, 120_000])
        self.batch(3, [180_000, 180_000])
        for minute in range(4, 10):
            self.batch(minute, [180_000, 180_000])
        result = status.stock_evidence(self.stock_dir, DAY, START, timeline=True)
        report, _ = live_continuity.stock_timeline(result["timeline"], [snapshot(0), snapshot(2)],
                                                   snapshot(2)["stock"])
        self.assertEqual(report["source_progressing_batches"], 4)
        self.assertIn("source_progression_ratio", report["failure_reasons"])


class DualSourceSQLiteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="TEST-DOUBLE-dual-live-")
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        market = self.directory / "data"
        market.mkdir()
        stocks = self.directory / "stock-data"
        stocks.mkdir()
        self.db = sqlite3.connect(market / f"{DAY}.sqlite")
        self.addCleanup(self.db.close)
        self.db.executescript(f"""
            PRAGMA journal_mode=WAL;
            PRAGMA user_version=2;
            PRAGMA application_id=1145914161;
            CREATE TABLE dataset(singleton INTEGER PRIMARY KEY, trading_day TEXT,
                                 schema_version INTEGER, bar_interval_us INTEGER, close_grace_us INTEGER);
            INSERT INTO dataset VALUES(1,'{DAY}',2,15000000,1000000);
            CREATE TABLE runs(run_id TEXT PRIMARY KEY, source TEXT, started_us INTEGER, stopped_us INTEGER);
            INSERT INTO runs VALUES('{CTP_RUN}','TEST DOUBLE',1,NULL);
            CREATE TABLE market_bars(id INTEGER PRIMARY KEY, run_id TEXT, InstrumentID TEXT,
                bucket_start_us INTEGER, bucket_end_us INTEGER, callback_count INTEGER,
                first_event_us INTEGER, last_event_us INTEGER, first_received_us INTEGER, last_received_us INTEGER,
                close_received_us INTEGER, committed_us INTEGER, is_partial INTEGER, partial_reasons TEXT);
        """)
        self.store = DayStore(stocks / f"{DAY}.sqlite")
        self.addCleanup(self.store.close)
        self.samples = [snapshot(i) for i in range(3)]
        self.stock_ms = START // 1000
        for row in self.samples:
            row["ctp"]["instruments"]["HO2702-P-2450"] = dict(ticks_received=0, callbacks_accepted=0,
                                                               bars_written=0, late_callbacks=0)

    def build(self, *, buckets=range(39), outcomes=None, stock_offset_ms=1_000, other_run=False):
        for index in buckets:
            bucket = START + index * 15_000_000
            close = bucket + 15_000_000
            for code in CODES.values():
                self.db.execute("""INSERT INTO market_bars VALUES(NULL, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, 0, '[]')""",
                                ("e" * 32 if other_run and index == 0 else CTP_RUN, code, bucket, close,
                                 close - 2_000_000, close - 2_000_000, close - 1_500_000,
                                 close - 1_500_000, close - 1_500_000, close + 1_000_000))
        self.db.commit()
        if outcomes is None:
            outcomes = ["ok"] * 10
        for minute, outcome in enumerate(outcomes):
            if outcome is None:
                continue
            request = self.stock_ms + minute * 60_000 + stock_offset_ms
            batch = self.store.reserve(STOCK_RUN, SYMBOLS, request, 60_000)
            rows = [{"symbol": symbol, "region": "CN", "timestamp": request - 1,
                     "last_price": 10.0, "volume": minute, "amount": minute * 10.0}
                    for symbol in SYMBOLS] if outcome == "ok" else []
            http = {"ok": 200, "empty": 200, "timeout": None, "permission_denied": 403}[outcome]
            self.store.finish(batch, request + 1500, lambda: request + 2000, SYMBOLS, rows, 60_000,
                              outcome="ok" if outcome == "empty" else outcome, http_status=http)
        for row in self.samples:
            now = row["observed_us"]
            count, bar_id, commit = self.db.execute(
                "SELECT COUNT(*),MAX(id),MAX(committed_us) FROM market_bars WHERE committed_us<=?", (now,)
            ).fetchone()
            stock_now = now // 1000
            reserved, reserved_id = self.store.db.execute(
                "SELECT COUNT(*),MAX(id) FROM batches WHERE requested_ms<=?", (stock_now,)).fetchone()
            completed, last_commit = self.store.db.execute(
                "SELECT MAX(id),MAX(committed_ms) FROM batches WHERE committed_ms<=?", (stock_now,)).fetchone()
            quotes, quote_id = self.store.db.execute("""
                SELECT COUNT(DISTINCT o.quote_id), MAX(o.quote_id) FROM observations o
                JOIN batches b ON b.id=o.batch_id WHERE b.committed_ms<=?
                """, (stock_now,)).fetchone()
            row["watermarks"] = {"ctp": (count, bar_id, commit), "batches": (reserved, reserved_id, last_commit),
                                 "stock_completed_batch_id": completed or 0, "stock": (quotes, quote_id)}
            row["ctp"]["counters"].update(callbacks_accepted=count, bars_written=count, ticks_received=count)
            for code in CODES.values():
                row["ctp"]["instruments"][code].update(ticks_received=count // 7,
                                                        callbacks_accepted=count // 7, bars_written=count // 7)
        if outcomes[-1] == "permission_denied":
            self.samples[-1]["stock"].update(status="permission_denied", source_fresh=False,
                                              source_available=False, latest_batch={"http_status": 403})

    def summarize(self):
        return live.summarize(self.directory, DAY, self.samples, (START - 1, START + 900_000_000), [])

    def test_continuous_same_price_and_inactive_option(self):
        self.build()
        result = self.summarize()
        self.assertTrue(result["dual_source_continuity_verified"], result["stock_continuity"]["failure_reasons"])
        self.assertEqual(result["ctp_continuity"]["expected_buckets"], 39)
        self.assertEqual(result["ctp_continuity"]["instruments"]["HO2702-P-2450"]["covered_buckets"], 0)
        self.assertEqual(result["stock_continuity"]["source_progressing_batches"], 10)
        self.assertEqual(result["windows"][0]["stock"]["symbols"][SYMBOLS[0]]["valid_price_changes"], 0)
        self.assertEqual(result["stock_continuity"]["expected_requests"], 10)

    def test_original_four_success_five_timeout_final_403_with_two_ctp_bars_per_product(self):
        self.build(buckets=[1, 21], outcomes=["ok", "ok", "timeout", "timeout", "timeout",
                                              "ok", "ok", "timeout", "timeout", "permission_denied"])
        result = self.summarize()
        self.assertFalse(result["ctp_evidence_sufficient"])
        self.assertFalse(result["stock_evidence_sufficient"])
        self.assertFalse(result["dual_source_continuity_verified"])
        self.assertEqual(sum(part["ctp_bars"]["storage"]["window_rows"] for part in result["windows"]), 14)
        self.assertEqual(result["stock_continuity"]["http_successes"], 4)
        self.assertEqual(result["stock_continuity"]["confirmed_requests"], 10)
        self.assertEqual(result["stock_continuity"]["authorization_failure_batch_ids"], [10])

    def test_midwindow_stall(self):
        self.build(buckets=[*range(15), *range(22, 39)])
        result = self.summarize()
        self.assertIn("market_commit_gap", result["ctp_continuity"]["failure_reasons"])
        self.assertTrue(result["stock_evidence_sufficient"])

    def test_late_403_overrides_ninety_percent(self):
        self.build(outcomes=["ok"] * 9 + ["permission_denied"])
        result = self.summarize()
        self.assertTrue(result["ctp_evidence_sufficient"])
        self.assertEqual(result["stock_continuity"]["valid_batch_ratio"], .9)
        self.assertFalse(result["stock_evidence_sufficient"])

    def test_missing_tail(self):
        self.build(outcomes=["ok"] * 8 + [None, None])
        result = self.summarize()
        self.assertIn("stale_end_of_window", result["stock_continuity"]["failure_reasons"])

    def test_http_success_without_quotes(self):
        self.build(outcomes=["empty"] * 10)
        result = self.summarize()
        self.assertEqual(result["stock_continuity"]["http_success_rate"], 1)
        self.assertEqual(result["stock_continuity"]["valid_batch_ratio"], 0)
        self.assertFalse(result["stock_evidence_sufficient"])

    def test_request_and_commit_straddle_midpoint(self):
        # The fifth request is reserved before the midpoint and its commit is after it.
        self.build(stock_offset_ms=59_000)
        result = self.summarize()
        self.assertEqual(result["stock_continuity"]["reserved_requests"], 10)
        self.assertEqual(result["stock_continuity"]["confirmed_requests"], 9)
        self.assertEqual(result["stock_continuity"]["batches"][4]["outcome"], "ok")
        self.assertEqual(result["stock_continuity"]["batches"][4]["id"], 5)

    def test_end_grace_confirms_only_existing_reservations(self):
        self.build(stock_offset_ms=59_000)
        terminal = deepcopy(self.samples[-1])
        terminal["observed_us"] += 8_000_000
        terminal["stock"]["heartbeat_ms"] += 8_000
        terminal["watermarks"].update(stock=(20, 20), stock_completed_batch_id=10)
        result = live.summarize(self.directory, DAY, self.samples,
                                (START - 1, START + 900_000_000), [], stock_tail=terminal)
        self.assertEqual(result["stock_tail"]["csv"]["status"], "matched")
        self.assertEqual(result["stock_continuity"]["confirmed_requests"], 10)
        self.assertEqual(result["stock_continuity"]["post_window_commit_count"], 1)
        self.assertLessEqual(max(end for _, end in result["dual_source_overlap"]["intervals_us"]),
                             self.samples[-1]["observed_us"])

    def test_cross_run_market_rows_are_rejected(self):
        self.build(other_run=True)
        self.assertFalse(self.summarize()["ctp_evidence_sufficient"])

    def test_disjoint_persisted_intervals(self):
        self.build(buckets=range(12), outcomes=[None] * 5 + ["ok"] * 5)
        result = self.summarize()["dual_source_overlap"]
        self.assertEqual(result["overlap_us"], 0)
        self.assertIn("segment_without_overlap", result["failure_reasons"])


class MarketWindowTest(unittest.TestCase):
    def test_scope_tracks_actual_runs_and_excludes_out_of_session_bars(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE market_bars(id INTEGER PRIMARY KEY, InstrumentID TEXT, callback_count INTEGER,
                  first_received_us INTEGER, last_received_us INTEGER, committed_us INTEGER,
                  is_partial INTEGER, partial_reasons TEXT, close_received_us INTEGER, last_event_us INTEGER,
                  run_id TEXT, bucket_start_us INTEGER, bucket_end_us INTEGER);
            """)
            db.executemany("INSERT INTO market_bars VALUES(?, 'IF2701', 3, 100, 101, ?, 0, '[]', 101, 100, ?, ?, ?)",
                           [(1, 110, "old", 0, 10), (2, 120, CTP_RUN, 10, 20),
                            (3, 130, "other", 20, 30), (4, 140, CTP_RUN, 30, 40)])

            class StoreDouble:
                directory = Path("/TEST DOUBLE")

                @contextmanager
                def _validated_snapshot(self, day, schema_version):
                    yield db

            evidence, products = status.market_evidence(StoreDouble(), DAY, 111, until=140,
                                                        lower_id=1, upper_id=4, event_window=(10, 30))
            self.assertEqual(evidence["runs"], {CTP_RUN: 2, "other": 1})
            self.assertEqual(evidence["outside_session_rows"], 1)
            self.assertEqual(products["IF"]["bar_count"], 2)


class CutoverTest(unittest.TestCase):
    def setUp(self):
        self.runtime = (dict(run_id=CTP_RUN, heartbeat_us=START, process_state="running", connected=True, logged_in=True,
                             target_count=7, subscribed_count=7, subscription_failed=0),
                        [dict(subscription="subscribed") for _ in INDEX_PRODUCTS])
        self.listing = dict(run_id=CTP_RUN, window_end_us=START, scope="cffex-index",
                            generation="current", collector_generation="old", targets_match=True,
                            groups=[dict(listed=1, product=p, requested_day=DAY, verified=True)
                                    for p in INDEX_PRODUCTS])

    def test_subscription_states(self):
        for case, expected in (
                ({"subscribed_count": 1}, "pending"), ({"target_count": 0}, "zero_or_invalid_targets"),
                ({"logged_in": False}, "waiting_login"), ({"subscription_failed": 1}, "failed"),
                ({}, "complete")):
            with self.subTest(expected=expected), patch.object(status, "diagnostic", return_value={"process_alive": True}):
                runtime = deepcopy(self.runtime)
                runtime[0].update(case)
                self.assertEqual(status.ctp_subscription(runtime, self.listing, DAY), expected)
        with patch.object(status, "diagnostic", return_value={"process_alive": True}):
            self.assertEqual(status.ctp_subscription(self.runtime, dict(self.listing, targets_match=False), DAY),
                             "target_mismatch")
            self.assertEqual(status.ctp_subscription(self.runtime, dict(self.listing, window_end_us=START - 1), DAY),
                             "universe_unknown")
        with patch.object(status, "diagnostic", return_value={"process_alive": False}):
            self.assertEqual(status.ctp_subscription(self.runtime, self.listing, DAY), "runtime_unknown")

    def test_old_runtime_partial_timeout_and_new_universe(self):
        old = dict(run_id=CTP_RUN, subscription_state="complete", universe_generation="old")
        new = dict(run_id="c" * 32, subscription_state="complete", universe_generation="new", heartbeat_us=START)
        pending = dict(new, subscription_state="pending")
        with self.assertRaisesRegex(ValueError, "legacy"):
            cutover.confirm_ctp_session(Path("/TEST DOUBLE"), None)
        with patch.object(cutover, "ctp_session", side_effect=[old, pending, new]), patch.object(cutover.time, "sleep"):
            self.assertEqual(cutover.confirm_ctp_session(Path("/TEST DOUBLE"), old), new)
        with (patch.object(cutover, "ctp_session", return_value=pending),
              patch.object(cutover.time, "monotonic", side_effect=[0, 0, 91]), patch.object(cutover.time, "sleep")):
            with self.assertRaisesRegex(ValueError, "pending"):
                cutover.confirm_ctp_session(Path("/TEST DOUBLE"), old)
        with patch.object(cutover, "ctp_session", return_value=dict(new, subscription_state="failed")):
            with self.assertRaisesRegex(ValueError, "failed"):
                cutover.confirm_ctp_session(Path("/TEST DOUBLE"), old)


if __name__ == "__main__":
    unittest.main()
