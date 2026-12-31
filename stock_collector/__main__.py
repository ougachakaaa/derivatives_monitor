"""Run TickFlow collection or read one stock trading day as CSV."""
import argparse
from contextlib import nullcontext
from datetime import datetime
from email.utils import parsedate_to_datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import stat
import sys
from threading import Event
import time
from uuid import uuid4

from .calendar import session_state, shanghai_time
from .client import QuotesError, TickFlow
from .store import (DayStore, FUTURE_TOLERANCE_MS, UNUSABLE_QUALITY, export,
                    stale_after_ms, status_for)

SYMBOL = re.compile(r"(?:60[0135][0-9]{3}|68[89][0-9]{3})\.SH|(?:00[0-3][0-9]{3}|30[01][0-9]{3})\.SZ")
day_pattern = re.compile(r"20[0-9]{6}")
HISTORY_TIMES = ("last_request_ms", "last_success_ms", "latest_source_ms", "last_write_ms")
DAY_COUNTS = ("attempted", "succeeded", "http_succeeded", "failed", "uncertain", "snapshots_written")


def wall_ms():
    return time.time_ns() // 1_000_000


def config(path):
    with path.open("rb") as stream:
        settings = json.loads(stream.read(4097))
    if not isinstance(settings, dict) or set(settings) != {"enabled", "symbols", "interval_seconds"}:
        raise ValueError("invalid config keys")
    enabled, symbols, interval = (settings[k] for k in ("enabled", "symbols", "interval_seconds"))
    if type(enabled) is not bool or not isinstance(symbols, list) or not 1 <= len(symbols) <= 5:
        raise ValueError("invalid enabled flag or symbol count")
    if not all(isinstance(symbol, str) and SYMBOL.fullmatch(symbol) for symbol in symbols):
        raise ValueError("invalid Shanghai or Shenzhen A-share code")
    if len(set(symbols)) != len(symbols) or type(interval) is not int or not 7 <= interval <= 7200:
        raise ValueError("duplicate symbol or invalid interval")
    return enabled, symbols, interval * 1000


def credential(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("key must be a regular 0600 file")
        key = stream.read(4097).decode("ascii").strip()
    if not key or len(key) > 4096 or not all("!" <= character <= "~" for character in key):
        raise ValueError("invalid key file format")
    return key


def retry_deadline(header, now):
    if not header:
        return now + 60_000
    if header.isascii() and header.isdecimal() and len(header) <= 9:
        return now + max(1000, int(header) * 1000)
    try:
        parsed = parsedate_to_datetime(header)
        if parsed.tzinfo is not None:
            return max(now + 1000, int(parsed.timestamp() * 1000))
    except (ValueError, TypeError, OverflowError):
        pass
    return now + 60_000


def collect_one(store, client, run_id, symbols, now, interval, clock):
    batch = store.reserve(run_id, symbols, now, interval)
    if batch is None:
        return None
    try:
        http_status, rows = client.quotes(symbols)
    except QuotesError as error:
        received = clock()
        deadline = retry_deadline(error.retry_after, received) if error.status == 429 else None
        return store.finish(batch, received, clock, symbols, [], interval,
                            error.args[0], error.status, deadline)
    return store.finish(batch, clock(), clock, symbols, rows, interval, http_status=http_status)


def publish(directory, state):
    pending = directory / ".status.tmp"
    with pending.open("w", encoding="utf-8") as stream:
        json.dump(state, stream, allow_nan=False)
        stream.write("\n")
    pending.replace(directory / "status.json")


def latest_before(directory, day):
    history = sorted(path for path in directory.glob("20*.sqlite")
                     if day_pattern.fullmatch(path.stem) and path.stem < day)
    fields = (*HISTORY_TIMES, "last_error")
    summary = {}
    for path in reversed(history):
        try:
            previous = status_for(path)
        except (OSError, sqlite3.Error):
            summary.setdefault("last_error", "historical_stock_db_unavailable")
            continue
        if "last_request_ms" not in summary and previous["last_request_ms"] is not None:
            summary["retry_until_ms"] = previous["retry_until_ms"]
        for field in fields:
            if previous.get(field) is not None:
                summary.setdefault(field, previous[field])
        if all(field in summary for field in HISTORY_TIMES):
            break
    return summary


def http_succeeded(batch):
    code = batch["http_status"]
    return code is not None and 200 <= code < 300


def remember_batch(totals, batch):
    totals["attempted"] += 1
    totals["http_succeeded"] += http_succeeded(batch)
    valid_sources = [row["source_ms"] for row in batch["observations"].values() if row["valid"]]
    if valid_sources:
        totals["valid_batches"] += 1
        totals["latest_valid_source_ms"] = max(totals["latest_valid_source_ms"] or 0, *valid_sources)
        totals["last_valid_commit_ms"] = batch["committed_ms"]


def live_status(totals, batch, blocked, now_ms, interval_ms):
    if batch is None:
        return {"run": totals, "latest_batch": None,
                "quote_state": "unavailable" if blocked else "waiting",
                "source_available": False if blocked else None,
                "source_fresh": False if blocked else None}
    observations = {
        symbol: {**row, "fresh": row["valid"] and
                 -FUTURE_TOLERANCE_MS <= now_ms - row["source_ms"] <= stale_after_ms(interval_ms)}
        for symbol, row in batch["observations"].items()
    }
    valid = sum(row["valid"] for row in observations.values())
    fresh = sum(row["fresh"] for row in observations.values())
    missing = sum(row["disposition"] == "missing_symbol" for row in observations.values())
    stale_quote = any(UNUSABLE_QUALITY.intersection(row["quality"]) == {"stale"}
                      for row in observations.values())
    if blocked or batch["outcome"] != "ok":
        quote_state = "unavailable"
    elif batch["empty"]:
        quote_state = "empty_data"
    elif missing == len(observations):
        quote_state = "all_missing"
    elif not fresh:
        quote_state = "stale" if valid or stale_quote else "all_invalid"
    else:
        quote_state = "complete" if fresh == len(observations) else "partial"
    return {
        "run": totals, "quote_state": quote_state,
        "source_available": not blocked and valid > 0, "source_fresh": not blocked and fresh > 0,
        "latest_batch": {**batch, "observations": observations, "http_succeeded": http_succeeded(batch),
                         "valid_symbols": valid, "fresh_symbols": fresh, "missing_symbols": missing,
                         "duplicate_symbols": sum(row["disposition"] == "duplicate" for row in observations.values()),
                         "stale_symbols": sum("stale" in row["quality"] or (row["valid"] and not row["fresh"])
                                              for row in observations.values())},
    }


class BatchLog:
    def __init__(self):
        self.failure = None
        self.first = self.last = self.count = self.logged = 0

    def record(self, outcome, now):
        failure = None if outcome == "ok" else outcome
        if failure != self.failure:
            if self.failure is not None:
                self.summary()
            self.failure = failure
            self.first = self.last = now
            self.count = 0
        if failure is not None:
            self.count += 1
            self.last = now
            if self.count == 1 or now - self.logged >= 1_800_000:
                self.logged = now
                self.summary()

    def summary(self):
        print(f"tickflow outcome={self.failure} first_ms={self.first} last_ms={self.last} "
              f"count={self.count} duration_ms={self.last - self.first}", flush=True)


def watchdog_ping(channel):
    if channel is not None:
        try:
            channel.send(b"progress", socket.MSG_DONTWAIT)
        except (BlockingIOError, BrokenPipeError, ConnectionResetError):
            pass


def run(config_dir, data_dir, stop, clock=wall_ms):
    os.umask(0o077)
    with (data_dir / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd = os.getenv("DM_STOCK_WATCHDOG_FD")
        with (socket.socket(fileno=int(fd)) if fd else nullcontext()) as channel:
            run_locked(config_dir, data_dir, stop, clock, channel)


def run_locked(config_dir, data_dir, stop, clock, channel=None):
    run_id = uuid4().hex
    settings_error = None
    enabled, symbols, interval = False, [], 60_000
    try:
        enabled, symbols, interval = config(config_dir / "config.json")
    except (OSError, ValueError):
        settings_error = "invalid_config"
    key = None
    try:
        key = credential(config_dir / "tickflow.key")
    except (OSError, ValueError):
        settings_error = settings_error or "invalid_key_file"
    client = TickFlow(key) if key and enabled and settings_error is None else None
    auth_error = None
    store = None
    active_day = None
    last = {}
    metrics = {}
    last_publication = 0
    previous_state = None
    previous_quote = None
    batch_log = BatchLog()
    try:
        while not stop.is_set():
            watchdog_ping(channel)
            now = clock()
            market_time = shanghai_time(now)
            day = market_time.strftime("%Y%m%d")
            new_day = day != active_day
            if new_day:
                if store is not None:
                    store.close()
                    store = None
                active_day = day
                last = latest_before(data_dir, day)
                current = data_dir / (day + ".sqlite")
                metrics = status_for(current) if current.is_file() else {}
                batch = None
                totals = {"attempted": 0, "http_succeeded": 0, "valid_batches": 0,
                          "latest_valid_source_ms": None, "last_valid_commit_ms": None}
            phase = session_state(market_time)
            retry_until = max(last.get("retry_until_ms") or 0, metrics.get("retry_until_ms") or 0)
            result = None
            if not new_day and client and not auth_error and phase == "continuous":
                if store is None and now >= retry_until:
                    store = DayStore(current)
                    store.recover()
                result = (collect_one(store, client, run_id, symbols, now, interval, clock)
                          if store is not None and now >= retry_until else None)
                if result:
                    batch = result
                    remember_batch(totals, batch)
                    outcome = batch["outcome"]
                    batch_log.record(outcome, now)
                    metrics = status_for(current)
                    retry_until = max(retry_until, metrics.get("retry_until_ms") or 0)
                    if outcome in ("invalid_credentials", "permission_denied"):
                        auth_error = outcome
            elif store is not None:
                store.close()
                store = None
            now = clock()
            limited = retry_until > now
            state = settings_error or (
                "disabled" if not enabled else "unconfigured" if not key else
                auth_error or ("rate_limited" if limited else phase)
            )
            phase_changed = (phase, state) != previous_state
            if phase_changed:
                print(f"tickflow event=session phase={phase} status={state}", flush=True)
            quote = live_status(totals, batch, client is None or auth_error is not None, now, interval)
            if (new_day or phase_changed or result or quote != previous_quote
                    or phase in ("continuous", "calendar_unknown")
                    or now < last_publication or now - last_publication >= 20_000):
                previous_state = phase, state
                previous_quote = quote
                last_publication = now
                observed = {item: metrics.get(item) if metrics.get(item) is not None else last.get(item)
                            for item in (*HISTORY_TIMES, "last_error")}
                publish(data_dir, {
                    "schema_version": 2, "run_id": run_id, "heartbeat_ms": now, "request_day": day,
                    "enabled": enabled, "credentials_configured": bool(key), "symbols": symbols,
                    "interval_seconds": interval // 1000, "status": state, "session_state": phase,
                    **quote,
                    **metrics, **observed, "rate_limited": limited,
                    "retry_until_ms": retry_until or None,
                    "last_error": settings_error or auth_error or observed["last_error"],
                    **{k: metrics.get(k, 0) for k in DAY_COUNTS},
                })
            # Replace the previous Run heartbeat before the first network call.
            if not new_day:
                stop.wait(2)
    finally:
        if batch_log.failure is not None:
            batch_log.summary()
        if store is not None:
            store.close()
        if client is not None:
            client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-dir", type=Path, default=Path("/stock-config"))
    parser.add_argument("--data-dir", type=Path, default=Path("/stock-data"))
    parser.add_argument("action", choices=("run", "export"))
    parser.add_argument("day", nargs="?")
    args = parser.parse_args()
    try:
        if args.action == "export":
            if not args.day or not day_pattern.fullmatch(args.day):
                parser.error("export requires YYYYMMDD")
            datetime.strptime(args.day, "%Y%m%d")
            export(args.data_dir / (args.day + ".sqlite"), sys.stdout)
        else:
            if args.day:
                parser.error("run accepts no trading day")
            stop = Event()
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, lambda *_: stop.set())
            run(args.config_dir, args.data_dir, stop)
    except (OSError, sqlite3.Error, ValueError):
        print("stock collector: local storage, configuration or writer lock unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
