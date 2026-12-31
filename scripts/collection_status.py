"""Read-only status and live evidence for the two deployment data owners."""
import argparse
from collections import Counter
from datetime import datetime
from itertools import groupby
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
from stock_collector.store import observation_quality, read_only, usable_quote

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


def ctp_subscription(runtime, listing, day=None):
    if not diagnostic(runtime)["process_alive"]:
        return "runtime_unknown"
    current, instruments = runtime
    if not current["connected"] or not current["logged_in"]:
        return "waiting_login"
    if not instruments or current["target_count"] != len(instruments):
        return "zero_or_invalid_targets"
    if not listing or (listing["run_id"], listing["window_end_us"]) != (
            current["run_id"], current["heartbeat_us"]):
        return "universe_unknown"
    groups = listing["groups"]
    listed = [group for group in groups if group["listed"]]
    if (listing["scope"] != "cffex-index" or not listing["generation"] or not listed
            or {group["product"] for group in listed} != set(INDEX_PRODUCTS)
            or not all(group["verified"] and (day is None or group["requested_day"] == day)
                       for group in listed)):
        return "universe_unknown"
    if not listing["targets_match"]:
        return "target_mismatch"
    if current["subscription_failed"] or any(row["subscription"] == "failed" for row in instruments):
        return "failed"
    if current["subscribed_count"] == len(instruments) and all(
            row["subscription"] == "subscribed" for row in instruments):
        return "complete"
    return "pending"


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


def market_evidence(store, day, since, *, until=None, lower_id=0, upper_id=None,
                    event_window=None, timeline=False):
    products = {product: {} for product in INDEX_PRODUCTS}
    db_file = store.directory / (day + ".sqlite")
    storage = {"db_bytes": size(db_file), "wal_bytes": size(db_file.with_name(db_file.name + "-wal"))}
    try:
        with store._validated_snapshot(day, schema_version=2) as db:
            watermark = db.execute("SELECT COUNT(*),MAX(id),MAX(committed_us) FROM market_bars").fetchone()
            storage["watermark"] = tuple(watermark)
            storage["runs"] = Counter()
            storage["window_rows"] = 0
            storage["unexpected_rows"] = 0
            storage["outside_session_rows"] = 0
            storage["last_commit_us"] = None
            storage["future_event_rows"] = 0
            instruments = {product: set() for product in products}
            reasons = {product: Counter() for product in products}
            delays = {product: [] for product in products}
            if timeline:
                storage["timeline"] = []
            event_fields = ",first_event_us,last_event_us" if timeline else ""
            for fields in db.execute(
                f"""SELECT InstrumentID,callback_count,first_received_us,last_received_us,committed_us,
                          is_partial,partial_reasons,close_received_us-last_event_us,
                          run_id,bucket_start_us,bucket_end_us{event_fields}
                   FROM market_bars WHERE id>? AND id<=? AND committed_us>=? AND committed_us<=?""",
                (lower_id, upper_id if upper_id is not None else watermark[1] or 0,
                 since, until if until is not None else 2**63 - 1)
            ):
                code, callbacks, first, last, commit, partial, why, delay, run, start, end, *events = fields
                storage["runs"][run] += 1
                storage["window_rows"] += 1
                storage["last_commit_us"] = max(storage["last_commit_us"] or 0, commit)
                storage["future_event_rows"] += delay < -1_000_000
                if event_window and (start < event_window[0] or end > event_window[1]):
                    storage["outside_session_rows"] += 1
                    continue
                parsed = match_id(code)
                if not parsed or parsed[1] not in products:
                    storage["unexpected_rows"] += 1
                    continue
                if timeline:
                    storage["timeline"].append(
                        (code, callbacks, first, last, commit, partial, start, end, *events))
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
                row.update(bar_contracts=len(instruments[product]), instruments=sorted(instruments[product]),
                           partial_reasons=reasons[product],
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


def ctp_evidence(store, day, since, runtime, listing, **window):
    storage, products = market_evidence(store, day, since, **window)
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
            item["instrument_counters"] = {
                row["instrument_id"]: {key: row[key] for key in (
                    "ticks_received", "callbacks_accepted", "bars_written", "late_callbacks")}
                for row in per_run}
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


def stock_evidence(directory, day, since, *, until=None, lower_batch=0, upper_batch=None,
                   lower_request_batch=0, upper_completed_batch=None, lower_quote=0, upper_quote=None,
                   current=None, timeline=False, run_id=None, request_before=None, interval_seconds=None):
    path = directory / (day + ".sqlite")
    result = {"db_bytes": size(path), "wal_bytes": size(path.with_name(path.name + "-wal")),
              "symbols": {}, "segments": []}
    if not path.is_file():
        return dict(result, status="no_stock_day")
    segments = {}
    batches = []
    current_scope = (current.get("run_id"), tuple(sorted(current.get("symbols") or ()))) if current else None
    try:
        with read_only(path) as db:
            db.execute("BEGIN")
            rows = db.execute("""
                SELECT b.*, o.symbol, o.disposition, o.quality, o.quote_id, q.source_ms,
                       q.source_day,q.last_price,q.volume,q.amount,q.price_unit,q.volume_unit,q.amount_unit
                FROM batches b LEFT JOIN observations o ON o.batch_id=b.id
                LEFT JOIN quotes q ON q.id=o.quote_id
                WHERE b.id>? AND b.id<=? AND b.requested_ms<=?
                  AND (b.requested_ms>=? OR b.committed_ms>=?)
                  AND (? IS NULL OR b.run_id=?)
                  AND (? IS NULL OR b.requested_ms<?)
                ORDER BY b.id,o.symbol
                """, (lower_batch, upper_batch if upper_batch is not None else 2**63 - 1,
                      until // 1000 if until is not None else 2**63 - 1,
                      (since + 999) // 1000, (since + 999) // 1000, run_id, run_id,
                      request_before, (request_before + 999) // 1000 if request_before is not None else None))
            for batch_id, items in groupby(rows, key=lambda row: row["id"]):
                items = list(items)
                batch = items[0]
                symbols = tuple(sorted(json.loads(batch["symbols"])))
                key = batch["run_id"], symbols
                segment = segments.setdefault(key, {
                    "run_id": key[0], "configured_symbols": symbols, "first_batch_id": batch_id,
                    "last_batch_id": batch_id, "reserved": 0, "known_attempts": 0,
                    "http_succeeded": 0, "valid_batches": 0, "batch_outcomes": Counter(), "symbols": {}})
                segment["last_batch_id"] = batch_id
                reserved = batch_id > lower_request_batch and batch["requested_ms"] * 1000 >= since
                outcome = batch["outcome"]
                if ((upper_completed_batch is not None and batch_id > upper_completed_batch)
                        or (until is not None and (batch["committed_ms"] or 0) * 1000 > until)):
                    if outcome != "interrupted":
                        outcome = "reserved"
                segment["reserved"] += reserved
                segment["known_attempts"] += reserved and outcome not in ("reserved", "interrupted")
                http_ok = (outcome not in ("reserved", "interrupted")
                           and batch["http_status"] is not None and 200 <= batch["http_status"] < 300)
                segment["http_succeeded"] += http_ok
                segment["batch_outcomes"][outcome] += 1
                by_symbol = {row["symbol"]: row for row in items}
                if any(symbol is not None and symbol not in symbols for symbol in by_symbol):
                    raise ValueError("observation outside batch list")
                valid_batch = False
                valid_quotes = {}
                returned = 0
                for symbol in symbols:
                    report = segment["symbols"].setdefault(symbol, {
                        "reserved": 0, "known_attempts": 0, "http_succeeded": 0, "responses_ok": 0,
                        "raw_observations": 0, "valid_observations": 0, "new_rows": 0, "valid_new_rows": 0,
                        "valid_volume_observations": 0, "valid_amount_observations": 0,
                        "invalid_observations": 0, "observations": Counter(), "quality_counts": Counter(),
                        "first_valid_price": None, "last_valid_price": None, "valid_price_changes": 0,
                        "first_source_ms": None, "last_source_ms": None,
                        "first_valid_source_ms": None, "last_valid_source_ms": None,
                        "last_receive_ms": None, "last_commit_ms": None, "last_valid_commit_ms": None,
                        "last_new_valid_source_ms": None, "last_new_valid_commit_ms": None,
                        "latest_quote": None, "latest_quality": None, "units": None,
                        "raw_delays": [], "valid_delays": []})
                    report["reserved"] += reserved
                    report["known_attempts"] += reserved and outcome not in ("reserved", "interrupted")
                    report["http_succeeded"] += http_ok
                    report["responses_ok"] += outcome == "ok"
                    if outcome in ("reserved", "interrupted"):
                        continue
                    row = by_symbol.get(symbol)
                    if row is None:
                        if outcome == "ok":
                            report["observations"]["missing_observation"] += 1
                        continue
                    receive, commit, source = row["received_ms"], row["committed_ms"], row["source_ms"]
                    interval = current.get("interval_seconds") if key == current_scope else interval_seconds
                    quality = observation_quality(row, day, interval)
                    disposition = row["disposition"]
                    valid = (http_ok and outcome == "ok" and usable_quote(row["last_price"], quality)
                             and type(commit) is int and type(receive) is int
                             and batch["requested_ms"] <= receive <= commit
                             and (until is None or commit <= until // 1000))
                    new = (disposition in ("new", "revision") and type(row["quote_id"]) is int
                           and lower_quote < row["quote_id"]
                           and (upper_quote is None or row["quote_id"] <= upper_quote))
                    valid_batch |= valid
                    report["raw_observations"] += 1
                    report["observations"][disposition] += 1
                    report["quality_counts"].update(quality)
                    report["latest_quality"] = quality
                    report["last_receive_ms"], report["last_commit_ms"] = receive, commit
                    report["new_rows"] += new
                    report["invalid_observations"] += not valid and disposition != "missing_symbol"
                    if type(source) is int and type(receive) is int:
                        report["raw_delays"].append(receive - source)
                        report["first_source_ms"] = min(report["first_source_ms"] or source, source)
                        report["last_source_ms"] = max(report["last_source_ms"] or source, source)
                    if not valid:
                        returned += disposition != "missing_symbol"
                        continue
                    returned += 1
                    if timeline:
                        valid_quotes[symbol] = (source, new and disposition == "new")
                    price = row["last_price"]
                    report["valid_observations"] += 1
                    report["valid_volume_observations"] += row["volume"] is not None
                    report["valid_amount_observations"] += row["amount"] is not None
                    report["valid_new_rows"] += new
                    if new:
                        report["last_new_valid_source_ms"] = max(report["last_new_valid_source_ms"] or 0, source)
                        report["last_new_valid_commit_ms"] = max(report["last_new_valid_commit_ms"] or 0, commit)
                    report["valid_delays"].append(receive - source)
                    if report["first_valid_price"] is None:
                        report["first_valid_price"] = price
                    else:
                        report["valid_price_changes"] += report["last_valid_price"] != price
                    report["last_valid_price"] = price
                    report["last_valid_commit_ms"] = max(report["last_valid_commit_ms"] or 0, commit)
                    report["first_valid_source_ms"] = min(report["first_valid_source_ms"] or source, source)
                    if source >= (report["last_valid_source_ms"] or 0):
                        report["last_valid_source_ms"] = source
                        report["units"] = [row[key] for key in ("price_unit", "volume_unit", "amount_unit")]
                        report["latest_quote"] = {
                            "source_ms": source, "last_price": price, "volume": row["volume"], "amount": row["amount"],
                            "received_ms": receive, "committed_ms": commit, "quality": quality}
                segment["valid_batches"] += valid_batch
                if timeline:
                    batches.append({"id": batch_id, "run_id": batch["run_id"],
                                    "symbols": symbols, "reserved": reserved, "outcome": outcome,
                                    "http_status": batch["http_status"] if outcome not in
                                    ("reserved", "interrupted") else None,
                                    "requested_ms": batch["requested_ms"], "received_ms": batch["received_ms"],
                                    "committed_ms": batch["committed_ms"], "returned_symbols": returned,
                                    "response_row_count": batch["response_row_count"]
                                    if outcome == "ok" and "response_row_count" in batch.keys() else None,
                                    "valid_quotes": valid_quotes,
                                    "max_quote_id": max((row["quote_id"] for row in items
                                                         if row["quote_id"] is not None and outcome not in
                                                         ("reserved", "interrupted")), default=None)})
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError) as error:
        return dict(result, status="unavailable", read_error=str(error))
    for segment in segments.values():
        for report in segment["symbols"].values():
            for field, key in (("raw_delays", "receive_delay"), ("valid_delays", "valid_receive_delay")):
                values = sorted(report.pop(field))
                report[key + "_ms"] = {f"p{p}": percentile(values, p) for p in (0, 50, 95, 99, 100)}
                report[key + "_samples"] = len(values)
    result.update(status="read", segments=list(segments.values()),
                  cross_run=len({run for run, _ in segments}) > 1,
                  cross_symbols=len({symbols for _, symbols in segments}) > 1)
    if timeline:
        result["timeline"] = batches
    if len(segments) == 1:
        scope, single = next(iter(segments.items()))
        if current is None or (current.get("heartbeat_current") is not False and scope == current_scope):
            result["symbols"] = single["symbols"]
    return result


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
    result["ctp"]["subscription_state"] = ctp_subscription(runtime, listing, day)
    if args.day:
        result["ctp_evidence"] = ctp_evidence(store, day, args.since_us, runtime, listing)
        result["stock_evidence"] = stock_evidence(stock_directory, day, args.since_us, current=result["stock"])
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    main()
