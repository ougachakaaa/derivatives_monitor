"""TEST DOUBLE quotes and disposable databases only."""
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
from zoneinfo import ZoneInfo

from stock_collector.__main__ import collect_one, config, credential, retry_deadline
from stock_collector.calendar import session_state
from stock_collector.client import ENDPOINT, QuotesError, TickFlow
from stock_collector.store import DayStore, export, status_for

SHANGHAI = ZoneInfo("Asia/Shanghai")
SYMBOLS = ["600000.SH", "000001.SZ"]
NOW = int(datetime(2026, 12, 30, 10, tzinfo=SHANGHAI).timestamp() * 1000)


class TransportDouble:
    def __init__(self, response):
        self.response = response

    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        if isinstance(self.response, Exception):
            raise self.response
        return io.BytesIO(self.response)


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
        return collect_one(store, TickFlow("TEST-DOUBLE", transport), "test-double", SYMBOLS,
                           now, 60_000, lambda: now + 10)

    def test_documented_rest_request_and_errors(self):
        transport = TransportDouble(b'{"data":[]}')
        self.assertEqual(TickFlow("TEST-DOUBLE", transport).quotes(SYMBOLS), [])
        self.assertEqual(transport.request.full_url, ENDPOINT)
        self.assertEqual(transport.request.method, "POST")
        self.assertEqual(transport.request.get_header("X-api-key"), "TEST-DOUBLE")
        self.assertEqual(json.loads(transport.request.data), {"symbols": SYMBOLS})
        self.assertEqual(transport.timeout, 8)
        for response, kind in (
            (urllib.error.HTTPError(ENDPOINT, 429, "secret body", {"Retry-After": "120"}, None), "rate_limited"),
            (urllib.error.HTTPError(ENDPOINT, 401, "secret body", {}, None), "invalid_credentials"),
            (urllib.error.HTTPError(ENDPOINT, 403, "secret body", {}, None), "permission_denied"),
            (TimeoutError(), "timeout"), (urllib.error.URLError(TimeoutError()), "timeout"),
            (b'{"error":"secret"}', "invalid_response"),
        ):
            with self.subTest(kind=kind), self.assertRaisesRegex(QuotesError, f"^{kind}$"):
                TickFlow("TEST-DOUBLE", TransportDouble(response)).quotes(SYMBOLS)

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
        client = TickFlow("TEST-DOUBLE", TransportDouble(
            urllib.error.HTTPError(ENDPOINT, 429, "test", {"Retry-After": "90"}, None)
        ))
        self.assertEqual(collect_one(store, client, "test-double", SYMBOLS, NOW, 7000, lambda: NOW),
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
        self.addCleanup(store.close)
        for offset in range(10):
            self.assertIsNotNone(store.reserve("test-double", SYMBOLS, NOW + offset, 1))
        self.assertIsNone(store.reserve("test-double", SYMBOLS, NOW + 60_000, 1))
        self.assertIsNotNone(store.reserve("test-double", SYMBOLS, NOW + 60_001, 1))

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
