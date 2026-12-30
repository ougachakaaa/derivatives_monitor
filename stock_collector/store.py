"""SQLite facts for one Shanghai request trading day."""
import csv
import fcntl
import json
import math
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .calendar import shanghai_time

FIELDS = ("last_price", "prev_close", "open", "high", "low", "volume", "amount")
FUTURE_TOLERANCE_MS = 1000
UNUSABLE_QUALITY = {
    "source_time_missing_or_invalid", "future_source_time", "stale", "source_suspended",
    "unexpected_region", "missing_symbol", "ambiguous_response", "invalid_last_price",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, symbols TEXT NOT NULL,
    requested_ms INTEGER NOT NULL, received_ms INTEGER, committed_ms INTEGER,
    outcome TEXT NOT NULL, http_status INTEGER, retry_until_ms INTEGER,
    response_row_count INTEGER CHECK(response_row_count >= 0)
);
CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL DEFAULT 'TickFlow',
    symbol TEXT NOT NULL, exchange TEXT NOT NULL, trading_day TEXT NOT NULL,
    source_ms INTEGER, source_day TEXT, source_session TEXT,
    last_price REAL, prev_close REAL, open REAL, high REAL, low REAL, volume INTEGER, amount REAL,
    price_unit TEXT NOT NULL DEFAULT 'CNY',
    volume_unit TEXT NOT NULL DEFAULT 'unknown', amount_unit TEXT NOT NULL DEFAULT 'unknown',
    signature TEXT NOT NULL, UNIQUE(symbol, signature)
);
CREATE INDEX IF NOT EXISTS quote_time ON quotes(symbol, source_ms);
CREATE TABLE IF NOT EXISTS observations (
    batch_id INTEGER NOT NULL REFERENCES batches(id), symbol TEXT NOT NULL,
    quote_id INTEGER REFERENCES quotes(id), disposition TEXT NOT NULL, quality TEXT NOT NULL,
    PRIMARY KEY(batch_id, symbol)
);
PRAGMA user_version = 1;
"""


def clock_value(value):
    if type(value) is int and 946684800000 <= value < 4102444800000:
        return value
    return None


def number(value, field):
    if type(value) not in (int, float) or not 0 <= value < 2**63:
        return None
    if field == "volume":
        return value if type(value) is int else None
    return float(value) if math.isfinite(value) else None


def stale_after_ms(interval_ms):
    return max(120_000, 2 * interval_ms)


def usable_quote(last_price, quality):
    return last_price is not None and last_price > 0 and UNUSABLE_QUALITY.isdisjoint(quality)


def observation_quality(row, day, interval_seconds=None):
    """Check persisted quote quality using its original receive time."""
    quality = json.loads(row["quality"])
    if not isinstance(quality, list) or any(not isinstance(item, str) for item in quality):
        raise ValueError("invalid observation quality")
    if row["quote_id"] is None:
        return quality
    source = clock_value(row["source_ms"])
    received = clock_value(row["received_ms"])
    if source is None or received is None:
        quality.append("source_time_missing_or_invalid")
    elif source > received + FUTURE_TOLERANCE_MS:
        quality.append("future_source_time")
    elif (shanghai_time(source).strftime("%Y%m%d") != day or row["source_day"] != day
          or (interval_seconds is not None and received - source > stale_after_ms(interval_seconds * 1000))):
        quality.append("stale")
    if number(row["last_price"], "last_price") in (None, 0):
        quality.append("invalid_last_price")
    return sorted(set(quality))


def prepare_quote(row, received_ms, day, stale_ms):
    stamp = clock_value(row.get("timestamp"))
    source_day = shanghai_time(stamp).strftime("%Y%m%d") if stamp is not None else None
    session = row.get("session")
    session = session if isinstance(session, str) and session.isascii() and len(session) <= 32 else None
    values = [number(row.get(field), field) for field in FIELDS]
    quality = []
    if stamp is None:
        quality.append("source_time_missing_or_invalid")
    elif stamp > received_ms + FUTURE_TOLERANCE_MS:
        quality.append("future_source_time")
    elif source_day != day or received_ms - stamp > stale_ms:
        quality.append("stale")
    if session and session.upper() in {"SUSPENDED", "HALTED"}:
        quality.append("source_suspended")
    if any(value is None for value in values):
        quality.append("missing_or_invalid_fields")
    if values[0] is None or values[0] <= 0:
        quality.append("invalid_last_price")
    if row.get("region") != "CN":
        quality.append("unexpected_region")
    signature = json.dumps([stamp, session, row.get("region") == "CN", *values], separators=(",", ":"))
    return (stamp, source_day, session, *values, signature), quality


class DayStore:
    def __init__(self, path):
        self.path = path
        self.day = path.stem
        self.lock = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.db = None
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if any(path.with_name(path.name + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal")):
                raise sqlite3.DatabaseError("stock sidecar is a symlink")
            self.db = sqlite3.connect(path, timeout=5)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self.db.executescript("BEGIN;\n" + SCHEMA + "\nCOMMIT;")
            elif version != 1:
                raise sqlite3.DatabaseError("unsupported stock version")
            elif not any(column["name"] == "response_row_count"
                         for column in self.db.execute("PRAGMA table_info(batches)")):
                # An additive field preserves both old rows and the v1 rollback reader.
                self.db.execute("ALTER TABLE batches ADD COLUMN response_row_count INTEGER "
                                "CHECK(response_row_count >= 0)")
        except Exception:
            self.close()
            raise

    def reserve(self, run_id, symbols, now_ms, interval_ms):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            recent = self.db.execute(
                "SELECT requested_ms,retry_until_ms FROM batches ORDER BY id DESC LIMIT 10"
            ).fetchall()
            if recent:
                next_ms = max(recent[0]["requested_ms"] + interval_ms, recent[0]["retry_until_ms"] or 0)
                if len(recent) == 10:
                    next_ms = max(next_ms, recent[-1]["requested_ms"] + 60_001)
                if now_ms < next_ms:
                    return None
            return self.db.execute(
                "INSERT INTO batches(run_id,symbols,requested_ms,outcome) VALUES(?,?,?,'reserved')",
                (run_id, json.dumps(symbols), now_ms),
            ).lastrowid

    def finish(self, batch_id, received_ms, committed_clock, symbols, rows, interval_ms,
               outcome="ok", http_status=200, retry_until_ms=None):
        by_symbol = {}
        multiple = set()
        unknown_rows = 0
        observations = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol") not in symbols:
                unknown_rows += 1
                continue
            symbol = row["symbol"]
            if symbol in by_symbol:
                multiple.add(symbol)
            else:
                by_symbol[symbol] = row
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            batch = self.db.execute("SELECT requested_ms,outcome FROM batches WHERE id=?", (batch_id,)).fetchone()
            if batch["outcome"] != "reserved":
                return
            if outcome == "ok":
                for symbol in symbols:
                    observations[symbol] = self.record(batch_id, symbol, by_symbol.get(symbol),
                                                       symbol in multiple, received_ms,
                                                       stale_after_ms(interval_ms))
            committed_ms = committed_clock()
            self.db.execute(
                """UPDATE batches SET received_ms=?,committed_ms=?,outcome=?,http_status=?,retry_until_ms=?,
                                      response_row_count=?
                   WHERE id=?""",
                (received_ms, committed_ms, outcome, http_status, retry_until_ms,
                 len(rows) if outcome == "ok" else None, batch_id),
            )
        return {"id": batch_id, "outcome": outcome, "http_status": http_status,
                "requested_ms": batch["requested_ms"], "received_ms": received_ms,
                "committed_ms": committed_ms, "empty": outcome == "ok" and not rows,
                "response_row_count": len(rows) if outcome == "ok" else None,
                "unknown_rows": unknown_rows, "observations": observations}

    def record(self, batch_id, symbol, row, multiple, received_ms, stale_ms):
        quote_id = None
        source_ms = last_price = None
        if row is None or multiple:
            disposition = "ambiguous_response" if multiple else "missing_symbol"
            quality = [disposition]
        else:
            facts, quality = prepare_quote(row, received_ms, self.day, stale_ms)
            source_ms, _, _, last_price, *_ = facts
            existing = self.db.execute(
                "SELECT id FROM quotes WHERE symbol=? AND signature=?", (symbol, facts[-1])
            ).fetchone()
            if existing is not None:
                quote_id = existing[0]
                disposition = "duplicate"
            else:
                same_time = self.db.execute(
                    "SELECT 1 FROM quotes WHERE symbol=? AND source_ms=? LIMIT 1", (symbol, facts[0])
                ).fetchone()
                disposition = "revision" if same_time is not None else "new"
                quote_id = self.db.execute(
                    """INSERT INTO quotes(symbol,exchange,trading_day,source_ms,source_day,source_session,
                                          last_price,prev_close,open,high,low,volume,amount,signature)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (symbol, symbol.rsplit(".", 1)[1], self.day, *facts),
                ).lastrowid
        self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?)",
                        (batch_id, symbol, quote_id, disposition, json.dumps(quality)))
        return {"disposition": disposition, "quality": quality, "source_ms": source_ms,
                "valid": usable_quote(last_price, quality)}

    def recover(self):
        with self.db:
            self.db.execute("UPDATE batches SET outcome='interrupted' WHERE outcome='reserved'")

    def close(self):
        try:
            if self.db is not None:
                self.db.close()
        finally:
            os.close(self.lock)


@contextmanager
def read_only(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        wal, shm = (path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
        if wal.is_symlink() or shm.is_symlink():
            raise sqlite3.DatabaseError("stock sidecar is a symlink")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            immutable = not wal.exists() or not wal.stat().st_size
        except BlockingIOError:
            immutable = False
        if not immutable and not (wal.is_file() and shm.is_file()):
            raise sqlite3.DatabaseError("stock WAL sidecar unavailable")
        uri = path.absolute().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
        db = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise sqlite3.DatabaseError("unsupported stock version")
            yield db
        finally:
            db.close()
    finally:
        os.close(fd)


def status_for(path):
    with read_only(path) as db:
        result = dict(db.execute(
            """SELECT COUNT(*) AS attempted, COUNT(CASE WHEN outcome='ok' THEN 1 END) AS succeeded,
                      COUNT(CASE WHEN http_status BETWEEN 200 AND 299 THEN 1 END) AS http_succeeded,
                      COUNT(CASE WHEN outcome NOT IN ('ok','reserved','interrupted') THEN 1 END) AS failed,
                      COUNT(CASE WHEN outcome IN ('reserved','interrupted') THEN 1 END) AS uncertain,
                      MAX(requested_ms) AS last_request_ms,
                      MAX(CASE WHEN outcome='ok' THEN received_ms END) AS last_success_ms,
                      MAX(retry_until_ms) AS retry_until_ms FROM batches"""
        ).fetchone())
        result.update(dict(db.execute(
            """SELECT COUNT(*) AS snapshots_written, MAX(source_ms) AS latest_source_ms,
                      MAX(CASE WHEN source_day=trading_day AND source_ms<=received_ms+1000
                               AND last_price>0 THEN source_ms END) AS latest_valid_source_ms,
                      MAX(committed_ms) AS last_write_ms FROM quotes
               LEFT JOIN observations ON quote_id=quotes.id AND disposition IN ('new','revision')
               LEFT JOIN batches ON batches.id=batch_id"""
        ).fetchone()))
        error = db.execute(
            "SELECT outcome FROM batches WHERE outcome NOT IN ('ok','reserved') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        result["last_error"] = error[0] if error else None
        return result


EXPORT = """
SELECT b.id AS batch_id, b.run_id, b.requested_ms, b.received_ms, b.committed_ms,
       b.outcome, b.http_status, o.symbol, o.disposition, o.quality, q.source, q.exchange,
       q.trading_day, q.source_day, q.source_ms, q.source_session,
       q.last_price, q.prev_close, q.open, q.high, q.low, q.volume, q.amount,
       q.price_unit, q.volume_unit, q.amount_unit
FROM batches b LEFT JOIN observations o ON o.batch_id=b.id LEFT JOIN quotes q ON q.id=o.quote_id
ORDER BY b.id, o.symbol
"""


def export(path: Path, output, *, lower_batch=0, upper_batch=2**63 - 1):
    with read_only(path) as db:
        export_rows(db, output, lower_batch=lower_batch, upper_batch=upper_batch)


def export_rows(db, output, *, lower_batch, upper_batch):
    projection, order = EXPORT.rsplit("ORDER BY", 1)
    rows = db.execute(projection + "WHERE b.id>? AND b.id<=? ORDER BY" + order,
                      (lower_batch, upper_batch))
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow([column[0] for column in rows.description])
    writer.writerows(rows)
