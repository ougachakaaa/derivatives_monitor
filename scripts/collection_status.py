"""Read-only status and live evidence for the two deployment data owners."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from data_provider.contract_coverage import coverage, match_id
from data_provider.errors import DataProviderError, DataNotFoundError
from data_provider.market_calendar import INDEX_PRODUCTS, parse_day
from data_provider.runtime_status import read_runtime_status, diagnostic
from data_provider.storage import Store
from stock_collector.store import read_only, usable_quote

SHANGHAI = ZoneInfo("Asia/Shanghai")
CTP_FIELDS = ("run_id", "process_state", "connected", "logged_in", "target_count", "subscribed_count",
              "subscription_failed", "last_tick_received_us", "last_market_commit_us",
              "ticks_received", "bars_written", "partial_bars", "connections", "disconnections", "late_callbacks",
              "invalid_trading_day", "invalid_event_time", "event_time_regressions")


def ctp_runtime(directory):
    try:
        return read_runtime_status(directory)
    except DataProviderError:
        return None


def ctp_coverage(store):
    try:
        return coverage(store)
    except (DataProviderError, ValueError, KeyError, TypeError, OSError):
        return None


def known_sum(rows, field):
    return sum(row[field] for row in rows) if rows and all(row[field] is not None for row in rows) else None


def ctp_status(store, day, runtime, listing):
    state = diagnostic(runtime)
    current = runtime[0] if runtime else {}
    summary = {key: current.get(key) if state["process_alive"] else None for key in CTP_FIELDS}
    summary.update(runtime_state=state["status"], heartbeat_current=state["process_alive"],
                   publication_us=current.get("heartbeat_us"), requested_day=day)
    matched = listing and listing["window_end_us"] == summary["publication_us"] and listing["run_id"] == summary["run_id"]
    if matched:
        summary["received_contracts_in_window"] = known_sum(listing["groups"], "received")
        summary["reception_unknown"] = known_sum(listing["groups"], "reception_unknown")
    else:
        summary.update(received_contracts_in_window=None, reception_unknown=None)
    summary["last_market_commit_us"] = current.get("last_market_commit_us")
    try:
        rows = store.days()
        summary["day_db_present"] = any(row["day"] == day for row in rows)
        inspect_days = [day] if summary["day_db_present"] else []
        if rows and rows[0]["day"] not in inspect_days:
            inspect_days.append(rows[0]["day"])
        for filename_day in inspect_days:
            with store._validated_snapshot(filename_day, schema_version=2) as db:
                count, commit = db.execute("SELECT count(*),max(committed_us) FROM market_bars").fetchone()
                if filename_day == day:
                    summary["day_bars"] = count
                    summary["day_last_commit_us"] = commit
                summary["last_market_commit_us"] = max(
                    (stamp for stamp in (summary["last_market_commit_us"], commit) if stamp), default=None
                )
        if not summary["day_db_present"]:
            summary["day_bars"] = 0
    except DataProviderError:
        summary.update(day_bars=None, day_read_status="unavailable")
    return summary


def stock_status(directory):
    try:
        with (directory / "status.json").open("rb") as stream:
            content = stream.read(65_537)
        if len(content) > 65_536:
            raise ValueError("stock diagnostic exceeds size limit")
        state = json.loads(content)
        if not isinstance(state, dict) or state.get("schema_version", 1) not in (1, 2):
            raise ValueError("unsupported stock diagnostic schema")
        age = time.time_ns() // 1_000_000 - state["heartbeat_ms"]
        state["heartbeat_current"] = 0 <= age <= 30_000
        if not state["heartbeat_current"]:
            state.update(status="stale")
        if not state["heartbeat_current"] or state.get("schema_version") != 2:
            state.update(source_available=None, source_fresh=None, quote_state="unknown",
                         run=None, latest_batch=None)
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unknown", "heartbeat_current": False, "source_available": None,
                "source_fresh": None, "quote_state": "unknown", "run": None, "latest_batch": None}


def size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def percentile(sorted_values, percentage):
    return sorted_values[(len(sorted_values) - 1) * percentage // 100] if sorted_values else None


def market_evidence(store, day, since):
    products = {product: {} for product in INDEX_PRODUCTS}
    db_file = store.directory / (day + ".sqlite")
    storage = {"db_bytes": size(db_file), "wal_bytes": size(db_file.with_name(db_file.name + "-wal"))}
    try:
        with store._validated_snapshot(day, schema_version=2) as db:
            instruments = {product: set() for product in products}
            reasons = {product: Counter() for product in products}
            delays = {product: [] for product in products}
            for fields in db.execute(
                """SELECT InstrumentID,callback_count,first_received_us,last_received_us,committed_us,
                          is_partial,partial_reasons,close_received_us-last_event_us
                   FROM market_bars WHERE committed_us>=?""", (since,)
            ):
                code, callbacks, first, last, commit, partial, why, delay = fields
                parsed = match_id(code)
                if not parsed or parsed[1] not in products:
                    continue
                product = parsed[1]
                row = products[product]
                row["bar_count"] = row.get("bar_count", 0) + 1
                row["bar_callbacks"] = row.get("bar_callbacks", 0) + callbacks
                row["partial_count"] = row.get("partial_count", 0) + partial
                row["first_bar_receive_us"] = min(row.get("first_bar_receive_us", first), first)
                row["last_bar_receive_us"] = max(row.get("last_bar_receive_us", last), last)
                row["last_commit_us"] = max(row.get("last_commit_us", commit), commit)
                reasons[product].update(json.loads(why))
                instruments[product].add(code)
                delays[product].append(delay)
            for product, row in products.items():
                values = sorted(delays[product])
                for key in ("bar_count", "bar_callbacks", "partial_count"):
                    row.setdefault(key, 0)
                row.update(bar_contracts=len(instruments[product]), partial_reasons=reasons[product],
                           close_event_delay_us={f"p{p}": percentile(values, p) for p in (0, 50, 95, 99, 100)},
                           close_event_delay_samples=len(values))
    except DataNotFoundError:
        products = {product: dict(bar_count=0, bar_contracts=0) for product in products}
        storage["status"] = "no_market_day"
    except (DataProviderError, ValueError, TypeError):
        storage["status"] = "unavailable"
        products = {product: {} for product in products}
    else:
        storage["status"] = "read"
    return storage, products


def ctp_evidence(store, day, since, runtime, listing):
    storage, products = market_evidence(store, day, since)
    snapshot, instruments = runtime or ({}, [])
    current = diagnostic(runtime)["process_alive"]
    matched = (current and listing and listing["window_end_us"] == snapshot.get("heartbeat_us")
               and listing["run_id"] == snapshot.get("run_id"))
    for product, item in products.items():
        rows = [row for row in listing["groups"] if row["product"] == product] if listing else []
        item.update({key: known_sum(rows, key) for key in ("discovered", "listed")})
        if matched:
            item.update({key: known_sum(rows, key) for key in ("target", "subscribed", "failed",
                                                             "received", "reception_unknown")})
        else:
            item.update({key: None for key in ("target", "subscribed", "failed", "received", "reception_unknown")})
        if current:
            per_run = [row for row in instruments if (match := match_id(row["instrument_id"]))
                       and match[1] == product]
            item["run_callbacks"] = sum(row["ticks_received"] for row in per_run)
            item["run_received_contracts"] = sum(row["ticks_received"] > 0 for row in per_run)
            item["subscription_error_ids"] = Counter(row["error_id"] for row in per_run
                                                      if row["subscription"] == "failed")
            item["run_late"] = sum(row["late_callbacks"] for row in per_run)
            item["run_late_ratio"] = item["run_late"] / item["run_callbacks"] if item["run_callbacks"] else None
            item["last_runtime_receive_us"] = max(
                (row["last_tick_received_us"] for row in per_run if row["last_tick_received_us"]), default=None
            )
    return {"storage": storage, "products": products, "window_commit_since_us": since,
            "listing_complete": listing["listing_complete"] if listing else None,
            "targets_match": listing["targets_match"] if matched else None}


def stock_evidence(directory, day, since):
    path = directory / (day + ".sqlite")
    result = {"db_bytes": size(path), "wal_bytes": size(path.with_name(path.name + "-wal")), "symbols": {}}
    if not path.is_file():
        return dict(result, status="no_stock_day")
    delays = {}
    try:
        with read_only(path) as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT * FROM batches WHERE requested_ms>=? ORDER BY id", ((since + 999) // 1000,))
            for batch in rows:
                by_symbol = {row["symbol"]: row for row in db.execute(
                    """SELECT o.symbol,o.disposition,o.quality,q.source_ms,q.last_price,q.volume,q.amount,
                              q.price_unit,q.volume_unit,q.amount_unit
                       FROM observations o LEFT JOIN quotes q ON o.quote_id=q.id WHERE o.batch_id=?""", (batch["id"],)
                )}
                for symbol in json.loads(batch["symbols"]):
                    report = result["symbols"].setdefault(symbol, {"reserved": 0, "responses_ok": 0,
                        "http_succeeded": 0, "known_attempts": 0, "valid_observations": 0,
                        "first_source_ms": None, "last_source_ms": None, "last_receive_ms": None,
                        "last_commit_ms": None, "latest_quote": None, "latest_quality": None,
                        "units": None, "observations": Counter(), "quality_counts": Counter(),
                        "new_rows": 0, "invalid_observations": 0, "first_valid_price": None,
                        "last_valid_price": None, "valid_price_changes": 0})
                    report["reserved"] += 1
                    report["responses_ok"] += batch["outcome"] == "ok"
                    code = batch["http_status"]
                    report["http_succeeded"] += code is not None and 200 <= code < 300
                    report["known_attempts"] += batch["outcome"] not in ("reserved", "interrupted")
                    if batch["received_ms"] is not None:
                        report["last_receive_ms"] = batch["received_ms"]
                    row = by_symbol.get(symbol)
                    if row is not None:
                        quality = json.loads(row["quality"])
                        valid = usable_quote(row["last_price"], quality)
                        report["observations"][row["disposition"]] += 1
                        report["quality_counts"].update(quality)
                        report["latest_quality"] = quality
                        report["last_commit_ms"] = batch["committed_ms"]
                        report["new_rows"] += row["disposition"] in ("new", "revision")
                        report["valid_observations"] += valid
                        if valid:
                            price = row["last_price"]
                            previous = report["last_valid_price"]
                            if previous is None:
                                report["first_valid_price"] = price
                            elif previous != price:
                                report["valid_price_changes"] += 1
                            report["last_valid_price"] = price
                        report["invalid_observations"] += not valid and row["disposition"] != "missing_symbol"
                        source_ms = row["source_ms"]
                        if source_ms is not None:
                            delays.setdefault(symbol, []).append(batch["received_ms"] - source_ms)
                            report["first_source_ms"] = min(report["first_source_ms"] or source_ms, source_ms)
                            if source_ms >= (report["last_source_ms"] or 0):
                                report["last_source_ms"] = source_ms
                                report["units"] = [row[key] for key in ("price_unit", "volume_unit", "amount_unit")]
                                report["latest_quote"] = {key: row[key] for key in ("last_price", "volume", "amount")}
                                report["latest_quote"].update(received_ms=batch["received_ms"],
                                                              committed_ms=batch["committed_ms"], quality=quality)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return dict(result, symbols={}, status="unavailable")
    for symbol, report in result["symbols"].items():
        values = sorted(delays.get(symbol, []))
        report["receive_delay_ms"] = {f"p{p}": percentile(values, p) for p in (0, 50, 95, 99, 100)}
        report["receive_delay_samples"] = len(values)
    return dict(result, status="read")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("day", nargs="?")
    parser.add_argument("since_us", nargs="?", type=int, default=0)
    args = parser.parse_args()
    now = datetime.now(SHANGHAI)
    day = args.day or now.strftime("%Y%m%d")
    try:
        parse_day(day)
    except ValueError as error:
        parser.error(str(error))
    store = Store(args.directory / "data")
    listing = ctp_coverage(store)
    runtime = ctp_runtime(store.directory)
    if listing and runtime and listing["window_end_us"] != runtime[0]["heartbeat_us"]:
        listing = ctp_coverage(store)
    stock_directory = args.directory / "stock-data"
    result = dict(observed_at=now.isoformat(), ctp=ctp_status(store, day, runtime, listing),
                  stock=stock_status(stock_directory))
    if args.day:
        result["ctp_evidence"] = ctp_evidence(store, day, args.since_us, runtime, listing)
        result["stock_evidence"] = stock_evidence(stock_directory, day, args.since_us)
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    main()
