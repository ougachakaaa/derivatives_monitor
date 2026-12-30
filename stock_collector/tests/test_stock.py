"""TEST DOUBLE quotes and disposable databases only."""
import csv
from datetime import datetime
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx

from scripts.collection_status import stock_evidence, stock_status
from stock_collector import __main__ as app
from stock_collector.__main__ import collect_one, config, credential, retry_deadline
from stock_collector.calendar import session_state
from stock_collector.client import ENDPOINT, QuotesError, TickFlow
from stock_collector.store import DayStore, export, status_for

SHANGHAI = ZoneInfo("Asia/Shanghai")
SYMBOLS = ["600000.SH", "000001.SZ"]
NOW = int(datetime(2026, 12, 30, 10, tzinfo=SHANGHAI).timestamp() * 1000)
SAMPLES = ["300302.SZ", "300676.SZ", "301150.SZ", "300100.SZ", "603618.SH"]


class TestClock:
    def __init__(self, timestamps):
        self.timestamps = iter(timestamps)
        self.now = next(self.timestamps, None)

    def __call__(self):
        return self.now

    def is_set(self):
        return self.now is None

    def wait(self, _):
        self.now = next(self.timestamps, None)


class TransportDouble(httpx.MockTransport):
    def __init__(self, response):
        self.response = response
        self.calls = 0
        super().__init__(self.respond)

    def respond(self, request):
        self.request = request
        self.calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        if isinstance(self.response, httpx.Response):
            return self.response
        return httpx.Response(200, content=self.response)


class StockTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="TEST-DOUBLE-stock-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.day = self.directory / "20261230.sqlite"

    def record(self, *, stamp=NOW, price=10.0, **fields):
        return {"symbol": SYMBOLS[0], "region": "CN", "timestamp": stamp,
                "last_price": price, "volume": 100, "amount": 1000.0, **fields}

    def run_batch(self, store, now, rows):
        transport = TransportDouble(json.dumps({"data": rows}).encode())
        batch = collect_one(store, TickFlow("TEST-DOUBLE", transport=transport), "test-double", SYMBOLS,
                            now, 60_000, lambda: now + 10)
        return batch["outcome"] if batch else None

    def run_process(self, timestamps, response=None, *, symbols=SAMPLES, enabled=True, key_mode=0o600,
                    invalid_config=False, interval=60):
        settings = self.directory / "config.json"
        settings.write_text("{}" if invalid_config else json.dumps(
            {"enabled": enabled, "symbols": symbols, "interval_seconds": interval}))
        key = self.directory / "tickflow.key"
        key.unlink(missing_ok=True)
        if key_mode is not None:
            key.write_text("TEST-DOUBLE")
            key.chmod(key_mode)
        if isinstance(response, list):
            response = json.dumps({"data": response}).encode()
        transport = TransportDouble(response)
        clock = TestClock(timestamps)
        with patch.object(app, "TickFlow", return_value=TickFlow("TEST-DOUBLE", transport=transport)):
            app.run_locked(self.directory, self.directory, clock, clock)
        state = json.loads((self.directory / "status.json").read_text())
        return state, hasattr(transport, "request")

    def test_current_run_and_configuration_are_isolated_from_55_same_day_quotes(self):
        store = DayStore(self.day)
        try:
            for index in range(11):
                timestamp = NOW + index * 60_000
                batch = store.reserve("TEST-DOUBLE-old", SAMPLES, timestamp, 60_000)
                rows = [self.record(stamp=timestamp, symbol=symbol) for symbol in SAMPLES]
                store.finish(batch, timestamp, lambda: timestamp, SAMPLES, rows, 60_000)
        finally:
            store.close()
        last_sample = NOW + 600_000
        historical = status_for(self.day)
        self.assertEqual((historical["attempted"], historical["succeeded"], historical["snapshots_written"]),
                         (11, 11, 55))
        for kwargs, expected_status in (
            ({"key_mode": None}, "unconfigured"), ({"enabled": False}, "disabled"),
            ({"invalid_config": True}, "invalid_config"), ({"key_mode": 0o644}, "invalid_key_file"),
            ({"symbols": SYMBOLS}, "continuous"),
        ):
            with self.subTest(status=expected_status):
                state, called = self.run_process([last_sample + 1000], **kwargs)
                self.assertFalse(called)
                self.assertEqual(state["status"], expected_status)
                self.assertEqual(state["run"]["attempted"], 0)
                self.assertIsNone(state["latest_batch"])
                self.assertIsNone(state["run"]["latest_valid_source_ms"])
                expected = None if expected_status == "continuous" else False
                self.assertIs(state["source_available"], expected)
                self.assertIs(state["source_fresh"], expected)
                self.assertEqual(status_for(self.day), historical)

        cases = (
            ([], "empty_data", 0, 0, 2),
            ([self.record(symbol=SAMPLES[0])], "all_missing", 0, 1, 2),
            ([self.record(stamp=NOW + 780_000, price=0)], "all_invalid", 0, 0, 1),
            ([self.record(stamp=NOW + 840_000)], "partial", 1, 0, 1),
        )
        for index, (payload, expected, valid, unknown, missing) in enumerate(cases, 1):
            stamp = last_sample + index * 60_000
            with self.subTest(quote_state=expected):
                state, called = self.run_process([stamp], payload, symbols=SYMBOLS)
                self.assertTrue(called)
                self.assertEqual(state["quote_state"], expected)
                self.assertEqual(state["run"]["attempted"], 1)
                self.assertEqual(state["run"]["http_succeeded"], 1)
                self.assertEqual(state["run"]["valid_batches"], bool(valid))
                self.assertEqual(state["latest_batch"]["valid_symbols"], valid)
                self.assertEqual(state["latest_batch"]["unknown_rows"], unknown)
                self.assertEqual(state["latest_batch"]["missing_symbols"], missing)
                self.assertIs(state["source_available"], bool(valid))
                self.assertIs(state["source_fresh"], bool(valid))
                self.assertEqual((state["attempted"], state["succeeded"]), (11 + index, 11 + index))
        self.assertEqual(state["run"]["latest_valid_source_ms"], stamp)
        self.assertEqual(state["run"]["last_valid_commit_ms"], stamp)
        self.assertEqual(state["snapshots_written"], 57)

    def test_duplicate_is_valid_without_new_row_and_ages_on_heartbeat(self):
        stamp = int(datetime(2026, 12, 30, 14, 55, tzinfo=SHANGHAI).timestamp() * 1000)
        payload = [self.record(stamp=stamp, symbol=symbol) for symbol in SYMBOLS]
        self.run_process([stamp], payload, symbols=SYMBOLS)
        state, _ = self.run_process([stamp + 60_000], payload, symbols=SYMBOLS)
        self.assertEqual(state["quote_state"], "complete")
        self.assertEqual(state["latest_batch"]["duplicate_symbols"], 2)
        self.assertTrue(state["source_fresh"])
        self.assertEqual(state["snapshots_written"], 2)
        self.assertEqual(state["run"]["last_valid_commit_ms"], stamp + 60_000)
        state, _ = self.run_process([stamp + 119_000, stamp + 120_000, stamp + 120_001],
                                    payload, symbols=SYMBOLS, interval=59)
        self.assertEqual(state["quote_state"], "stale")
        self.assertTrue(state["source_available"])
        self.assertFalse(state["source_fresh"])
        self.assertEqual(state["latest_batch"]["stale_symbols"], 2)
        evidence = stock_evidence(self.directory, self.day.stem, stamp * 1000)
        self.assertTrue(evidence["cross_run"])
        self.assertEqual(evidence["symbols"], {})
        segments = [segment["symbols"][SYMBOLS[0]] for segment in evidence["segments"]]
        self.assertEqual([(row["reserved"], row["valid_observations"], row["new_rows"])
                          for row in segments], [(1, 1, 1), (1, 1, 0), (1, 1, 0)])
        self.assertEqual(sum(row["observations"]["duplicate"] for row in segments), 2)
        output = io.StringIO()
        export(self.day, output)
        records = [row for row in csv.DictReader(io.StringIO(output.getvalue())) if row["symbol"] == SYMBOLS[0]]
        self.assertEqual(len(records), sum(row["valid_observations"] for row in segments))
        self.assertEqual(sum(row["disposition"] in ("new", "revision") for row in records),
                         sum(row["new_rows"] for row in segments))
        self.assertEqual(int(records[-1]["source_ms"]), segments[-1]["last_source_ms"])

    def test_source_time_quality_distinguishes_stale_from_invalid(self):
        cases = ((NOW - 120_001, "stale", "stale"),
                 (NOW + 61_001, "all_invalid", "future_source_time"),
                 (None, "all_invalid", "source_time_missing_or_invalid"))
        for index, (stamp, expected, quality) in enumerate(cases):
            with self.subTest(expected=expected, quality=quality):
                row = self.record()
                row["timestamp"] = stamp
                state, called = self.run_process([NOW + 60_000 * index], [row], symbols=SYMBOLS)
                self.assertTrue(called)
                self.assertEqual(state["quote_state"], expected)
                self.assertFalse(state["source_available"])
                self.assertFalse(state["source_fresh"])
                self.assertEqual(state["run"]["http_succeeded"], 1)
                self.assertEqual(state["run"]["valid_batches"], 0)
                self.assertIn(quality, state["latest_batch"]["observations"][SYMBOLS[0]]["quality"])

    def test_http_date_retry_after_survives_restart(self):
        response = httpx.Response(429, headers={"Retry-After": "Wed, 30 Dec 2026 02:05:00 GMT"})
        state, _ = self.run_process([NOW], response)
        self.assertEqual(state["retry_until_ms"], NOW + 300_000)
        state, called = self.run_process([NOW + 299_999], [], symbols=SYMBOLS)
        self.assertFalse(called)
        self.assertEqual(state["status"], "rate_limited")
        state, called = self.run_process([NOW + 300_000], [], symbols=SYMBOLS)
        self.assertTrue(called)
        self.assertEqual(state["quote_state"], "empty_data")

    def test_transport_http_success_is_independent_from_quote_quality(self):
        state, _ = self.run_process([NOW], b'{"data":{}}')
        self.assertEqual(state["http_succeeded"], 1)
        self.assertEqual(state["succeeded"], 0)
        self.assertEqual(state["run"]["http_succeeded"], 1)
        self.assertEqual(state["latest_batch"]["outcome"], "invalid_response")
        self.assertFalse(state["source_available"])
        self.assertFalse(state["source_fresh"])
        response = httpx.Response(401)
        state, _ = self.run_process([NOW + 60_000, NOW + 120_000], response)
        self.assertEqual((state["status"], state["run"]["attempted"]), ("invalid_credentials", 1))
        self.assertIs(state["source_available"], False)
        self.assertIs(state["source_fresh"], False)
        state, _ = self.run_process([NOW + 120_000], [self.record(stamp=NOW + 120_000, symbol=SAMPLES[0])])
        self.assertTrue(state["source_fresh"])

    def test_day_rollover_resets_current_counts_and_preserves_history(self):
        next_day = NOW + 86_400_000
        state, _ = self.run_process([NOW, next_day], [self.record(symbol=SAMPLES[0])])
        self.assertEqual(state["request_day"], "20261231")
        self.assertEqual((state["attempted"], state["run"]["attempted"]), (1, 1))
        self.assertEqual(state["quote_state"], "stale")
        self.assertEqual(state["run"]["valid_batches"], 0)
        self.assertEqual(status_for(self.day)["snapshots_written"], 1)

    def test_cooldown_survives_restarts_and_next_open(self):
        response = httpx.Response(429, headers={"Retry-After": "90000"})
        state, _ = self.run_process([NOW], response)
        self.assertEqual(state["status"], "rate_limited")
        state, called = self.run_process([NOW + 1000], [], symbols=SYMBOLS)
        self.assertFalse(called)
        self.assertEqual(state["attempted"], 1)
        self.assertEqual(state["run"]["attempted"], 0)
        state, called = self.run_process([NOW + 86_400_000], [])
        self.assertFalse(called)
        self.assertEqual(state["request_day"], "20261231")
        self.assertEqual((state["attempted"], state["run"]["attempted"]), (0, 0))
        self.assertEqual(state["retry_until_ms"], NOW + 90_000_000)
        self.assertEqual(state["last_request_ms"], NOW)
        self.assertFalse((self.directory / "20261231.sqlite").exists())
        state, called = self.run_process([NOW + 90_000_000], [])
        self.assertTrue(called)
        self.assertEqual(state["attempted"], 1)
        self.assertEqual(state["quote_state"], "empty_data")

    def test_status_reader_degrades_legacy_and_stale_heartbeats(self):
        state, _ = self.run_process([NOW], [self.record(symbol=SAMPLES[0])])
        for version, delay, expected in ((2, 0, True), (1, 0, None), (2, 30_001, None)):
            app.publish(self.directory, {**state, "schema_version": version})
            with patch("scripts.collection_status.time.time_ns", return_value=(NOW + delay) * 1_000_000):
                status = stock_status(self.directory)
            self.assertIs(status["source_available"], expected)
            self.assertIs(status["source_fresh"], expected)
            self.assertEqual(status["snapshots_written"], 1)

    def test_documented_rest_request_and_errors(self):
        transport = TransportDouble(b'{"data":[]}')
        self.assertEqual(TickFlow("TEST-DOUBLE", transport=transport).quotes(SYMBOLS), (200, []))
        self.assertEqual(str(transport.request.url.copy_with(query=None)), ENDPOINT)
        self.assertEqual(transport.request.method, "GET")
        self.assertEqual(transport.request.headers["x-api-key"], "TEST-DOUBLE")
        self.assertEqual(transport.request.url.params["symbols"], ",".join(SYMBOLS))
        self.assertTrue(transport.request.headers["user-agent"].startswith("tickflow-python-sdk/"))
        self.assertEqual(transport.request.extensions["timeout"]["read"], 8)
        for response, kind in (
            (httpx.Response(429, headers={"Retry-After": "120"}), "rate_limited"),
            (httpx.Response(401), "invalid_credentials"),
            (httpx.Response(403, json={"error_code": 1010, "detail": "TEST DOUBLE secret"}), "permission_denied"),
            (httpx.Response(302, headers={"Location": "https://example.invalid/"}), "http_error"),
            (httpx.Response(500), "http_error"),
            (httpx.ReadTimeout("TEST DOUBLE secret"), "timeout"),
            (httpx.ConnectError("TEST DOUBLE secret"), "network_error"),
            (b'{"error":"secret"}', "invalid_response"),
            (b" " * (256 * 1024 + 1), "invalid_response"),
        ):
            failure = TransportDouble(response)
            with self.subTest(kind=kind), self.assertRaisesRegex(QuotesError, f"^{kind}$"):
                TickFlow("TEST-DOUBLE", transport=failure).quotes(SYMBOLS)
            self.assertEqual(failure.calls, 1)

    def test_dedup_revision_and_missing_symbols_across_restart(self):
        store = DayStore(self.day)
        self.assertEqual(self.run_batch(store, NOW, [self.record()]), "ok")
        store.close()
        store = DayStore(self.day)
        self.addCleanup(store.close)
        self.assertIsNone(self.run_batch(store, NOW + 59_999, [self.record()]))
        self.assertEqual(self.run_batch(store, NOW + 60_000, [self.record()]), "ok")
        self.assertEqual(self.run_batch(store, NOW + 120_000, [self.record(price=11)]), "ok")
        self.assertEqual(self.run_batch(store, NOW + 180_000, [self.record(stamp=NOW-86_400_000)]), "ok")
        status = status_for(self.day)
        self.assertEqual((status["succeeded"], status["snapshots_written"]), (4, 3))
        rows = store.db.execute("SELECT symbol,disposition,quality FROM observations ORDER BY batch_id,symbol").fetchall()
        self.assertEqual([row[1] for row in rows if row[0] == SYMBOLS[0]], ["new", "duplicate", "revision", "new"])
        self.assertTrue(all(row[1] == "missing_symbol" for row in rows if row[0] == SYMBOLS[1]))
        self.assertIn("stale", json.loads(rows[-1][2]))
        output = io.StringIO()
        export(self.day, output)
        self.assertIn("missing_symbol", output.getvalue())
        self.assertIn("CNY,unknown,unknown", output.getvalue())
        self.assertNotIn("TEST-DOUBLE", output.getvalue())

    def test_legacy_batch_rows_keep_unknown_response_counts(self):
        store = DayStore(self.day)
        old = store.reserve("test-double", SYMBOLS, NOW, 60_000)
        store.finish(old, NOW, lambda: NOW, SYMBOLS, [], 60_000)
        store.close()
        with sqlite3.connect(self.day) as db:
            db.execute("ALTER TABLE batches DROP COLUMN response_row_count")
        db.close()
        store = DayStore(self.day)
        self.addCleanup(store.close)
        newer = store.reserve("test-double", SYMBOLS, NOW + 60_000, 60_000)
        store.finish(newer, NOW + 60_000, lambda: NOW + 60_000, SYMBOLS,
                     [self.record(stamp=NOW + 60_000), {"symbol": "UNKNOWN"}], 60_000)
        self.assertEqual([row[0] for row in store.db.execute(
            "SELECT response_row_count FROM batches ORDER BY id")], [None, 2])
        evidence = stock_evidence(self.directory, self.day.stem, NOW * 1000, timeline=True)
        self.assertEqual([batch["response_row_count"] for batch in evidence["timeline"]], [None, 2])

    def test_interrupted_recovery_and_atomic_idempotent_finish(self):
        store = DayStore(self.day)
        abandoned = store.reserve("test-double", SYMBOLS, NOW, 7000)
        store.close()
        store = DayStore(self.day)
        self.addCleanup(store.close)
        store.recover()
        self.assertEqual(store.db.execute("SELECT outcome FROM batches WHERE id=?", (abandoned,)).fetchone()[0],
                         "interrupted")
        batch = store.reserve("test-double", SYMBOLS, NOW + 7000, 7000)
        for _ in range(2):
            store.finish(batch, NOW + 7100, lambda: NOW + 7200, SYMBOLS, [self.record()], 7000)
        self.assertEqual(status_for(self.day)["snapshots_written"], 1)
        self.assertEqual(status_for(self.day)["uncertain"], 1)

    def test_quota_and_cooldown_persist_with_failures(self):
        store = DayStore(self.day)
        client = TickFlow("TEST-DOUBLE", transport=TransportDouble(
            httpx.Response(429, headers={"Retry-After": "90"})
        ))
        self.assertEqual(collect_one(store, client, "test-double", SYMBOLS, NOW, 7000, lambda: NOW)["outcome"],
                         "rate_limited")
        store.close()
        store = DayStore(self.day)
        self.addCleanup(store.close)
        self.assertIsNone(store.reserve("test-double", SYMBOLS, NOW + 89_999, 7000))
        self.assertIsNotNone(store.reserve("test-double", SYMBOLS, NOW + 90_000, 7000))
        self.assertEqual(retry_deadline(None, NOW), NOW + 60_000)
        self.assertEqual(retry_deadline("Wed, 30 Dec 2026 02:05:00 GMT", NOW), NOW + 300_000)
        self.assertEqual(status_for(self.day)["failed"], 1)

    def test_rolling_budget_counts_reserved_requests(self):
        store = DayStore(self.day)
        try:
            for offset in range(10):
                self.assertIsNotNone(store.reserve("test-double", SYMBOLS, NOW + offset, 1))
        finally:
            store.close()
        store = DayStore(self.day)
        self.addCleanup(store.close)
        store.recover()
        self.assertIsNone(store.reserve("new-test-double", SAMPLES, NOW + 60_000, 1))
        self.assertIsNotNone(store.reserve("new-test-double", SAMPLES, NOW + 60_001, 1))

    def test_calendar_and_local_configuration(self):
        for value, expected in (
            ("2026-12-30T09:29:59", "closed"), ("2026-12-30T09:30:00", "continuous"),
            ("2026-12-30T11:30:00", "lunch_break"), ("2026-12-30T13:00:00", "continuous"),
            ("2026-12-30T14:57:00", "closed"), ("2027-01-01T10:00:00", "closed"),
            ("2027-02-05T10:00:00", "closed"), ("2027-09-16T10:00:00", "continuous"),
            ("2028-01-03T10:00:00", "calendar_unknown"),
        ):
            self.assertEqual(session_state(datetime.fromisoformat(value).replace(tzinfo=SHANGHAI)), expected)
        settings = self.directory / "config.json"
        settings.write_text(json.dumps({"enabled": True, "symbols": SYMBOLS, "interval_seconds": 60}))
        self.assertEqual(config(settings), (True, SYMBOLS, 60_000))
        key = self.directory / "tickflow.key"
        self.assertIsNone(credential(key))
        key.write_text("TEST-DOUBLE\n")
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            credential(key)
        key.chmod(0o600)
        self.assertEqual(credential(key), "TEST-DOUBLE")


if __name__ == "__main__":
    unittest.main()
