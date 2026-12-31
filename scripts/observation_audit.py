"""Read-only daily audits over the formal Market, Runtime and stock evidence."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from itertools import groupby
from math import isfinite
from pathlib import Path
import json
import sqlite3
import time as clock

from data_provider.contract_coverage import match_id, read_json
from data_provider.errors import DataProviderError, DataNotFoundError
from data_provider.market_calendar import Calendar, CalendarError, DEFAULT_DIRECTORY, INDEX_PRODUCTS, ZONE
from data_provider.storage import Store
from scripts.collection_status import stock_evidence
from scripts.live_continuity import BAR, GRACE, SECOND, CTP_GAP, maximum_gap, merged, stock_timeline
from scripts.sample_live import reconcile_stock
from stock_collector.calendar import session_state
from stock_collector.store import stale_after_ms

MINUTE = 60 * SECOND
INTERVAL = 60
FUTURES = INDEX_PRODUCTS[:4]
OPTIONS = INDEX_PRODUCTS[4:]
READ_ERRORS = (OSError, sqlite3.Error, DataProviderError, ValueError, KeyError, TypeError)


def us(dt):
    return (dt - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


def at(day, hour, minute=0):
    return us(datetime.combine(day, time(hour, minute), ZONE))


def stamp(value):
    seconds, micros = divmod(value, SECOND)
    return datetime.fromtimestamp(seconds, ZONE).replace(microsecond=micros).isoformat()


def fraction(count, total, basis):
    return {"numerator": count, "denominator": total,
            "ratio": count / total if count is not None and total else None, "basis": basis}


def calendar_day(day, directory=DEFAULT_DIRECTORY):
    stock = session_state(datetime.combine(day, time(10), ZONE))
    try:
        calendar = Calendar(Path(directory) / f"{day.year}.json")
        exchange = calendar.data["exchanges"]["CFFEX"]
        if not calendar.start <= day <= calendar.end:
            raise CalendarError("outside calendar coverage")
    except (CalendarError, KeyError):
        return {"ctp": "UNKNOWN", "stock": stock, "products": {}}
    product_periods = {
        product: [(us(p["start"]), us(p["end"]), p["phase"])
                  for p in calendar.periods("CFFEX", product)
                  if p["trading_day"] == day.strftime("%Y%m%d")]
        for product in INDEX_PRODUCTS
    }
    return {"ctp": "OPEN" if product_periods["IF"] else "CLOSED",
            "stock": stock, "products": product_periods, "version": calendar.data["version"],
            "sources": exchange["sources"]}


def clip(periods, start, end):
    return [(max(a, start), min(b, end)) for a, b in periods if max(a, start) < min(b, end)]


def continuous(calendar, product):
    return [(a, b) for a, b, phase in calendar["products"].get(product, ()) if phase == "CONTINUOUS"]


def stock_periods(day, calendar):
    if calendar["stock"] != "continuous":
        return []
    return [(at(day, 9, 30), at(day, 11, 30)), (at(day, 13), at(day, 14, 57))]


def expected_buckets(periods, cutoff):
    return {bucket for a, b in periods
            for bucket in range((a + BAR - 1) // BAR * BAR, min(b, cutoff - GRACE) - BAR + 1, BAR)}


def phase_for(periods, event, boundaries):
    midnight, open_at, lunch, noon, resume, tomorrow = boundaries
    if not periods or not midnight <= event < tomorrow:
        return "unknown"
    for start, end, phase in periods:
        if start <= event < end:
            if phase == "CONTINUOUS":
                return "continuous"
            return "pre_open" if start < noon else "closing_auction"
    if lunch <= event < resume:
        return "lunch_break"
    return "pre_open" if event < open_at else "post_close"


def separate_bucket_runs(values):
    """Break missing runs at session boundaries as well as at observed buckets."""
    current = longest = 0
    previous = None
    for value in sorted(values):
        current = current + BAR if previous is not None and value - previous == BAR else BAR
        longest = max(longest, current)
        previous = value
    return longest


def record_run_span(spans, run_id, first, last):
    span = spans.setdefault(run_id, {"first_us": first, "last_us": last, "count": 0})
    span["first_us"] = min(span["first_us"], first)
    span["last_us"] = max(span["last_us"], last)
    span["count"] += 1


def subscription_issues(samples, targets_by_run, calendar):
    incidents = []
    opened, waiting_since = {}, {}
    known_targets = defaultdict(lambda: defaultdict(set))
    previous_connection = None
    for sample in sorted(samples, key=lambda row: row["ctp"]["heartbeat_us"]):
        ctp = sample["ctp"]
        now = ctp["heartbeat_us"]
        run = ctp["run_id"]
        connection = (run, ctp.get("connections"))
        logged_in = ctp.get("logged_in") and ctp.get("connected")
        if not logged_in or previous_connection != connection:
            opened.clear()
            waiting_since.clear()
        previous_connection = connection if logged_in else None
        instruments = sample.get("instruments")
        if not logged_in or instruments is None:
            continue
        for code in instruments:
            if (match := match_id(code)) and match[1] in calendar["products"]:
                known_targets[run][match[1]].add(code)
        for product, periods in calendar["products"].items():
            session = next(((a, phase) for a, b, phase in periods if a <= now < b), None)
            phase = session[1] if session else sample.get("phase", "closed")
            targets = known_targets[run][product] | targets_by_run.get(run, {}).get(product, set())
            for code in sorted(targets):
                state = instruments.get(code, [None])[0]
                kind = {None: "target_omitted", "failed": "subscription_failed",
                        "pending": "subscription_pending", "not_sent": "subscription_not_sent"}.get(state)
                key = (product, code)
                waiting = kind in ("subscription_pending", "subscription_not_sent")
                if not waiting or session is None:
                    waiting_since.pop(key, None)
                if state == "subscribed":
                    episode = opened.pop(key, [])
                    if connection[1] is not None:
                        for incident in episode:
                            incident["recovered_us"] = now
                    continue
                if kind is None:
                    continue
                episode = opened.setdefault(key, [])
                old = episode[-1] if episode else None
                if old is None or old["kind"] != kind:
                    old = {"kind": kind, "product": product, "contract": code, "run_id": run,
                           "connection": connection[1], "first_us": now, "last_us": now, "phases": [],
                           "recovered_us": None, "first_trading_us": None, "last_trading_us": None,
                           "pending_confirmed": False}
                    episode.append(old)
                    incidents.append(old)
                old["last_us"] = now
                if phase not in old["phases"]:
                    old["phases"].append(phase)
                if session:
                    old["first_trading_us"] = old["first_trading_us"] or now
                    old["last_trading_us"] = now
                    if waiting:
                        window_start, first = waiting_since.setdefault(key, (session[0], now))
                        if window_start != session[0]:
                            waiting_since[key] = (session[0], now)
                            first = now
                        if now - first >= MINUTE:
                            old["pending_confirmed"] = True
    for item in incidents:
        waiting = item["kind"] in ("subscription_pending", "subscription_not_sent")
        confirmed = item["first_trading_us"] is not None and (not waiting or item["pending_confirmed"])
        item["severity"] = "FAIL" if confirmed and item["recovered_us"] is None else "WARN"
    return incidents


def listing(directory, day, cutoff):
    candidates = []
    for path in (directory / "universe/generations").glob("*/manifest.json"):
        try:
            manifest = read_json(path)
            if (manifest.get("scope") == "cffex-index" and manifest["requested_day"] == day
                    and manifest["updated_us"] <= cutoff and isinstance(manifest.get("products"), dict)
                    and all(isinstance(entry, dict) for entry in manifest["products"].values())):
                candidates.append((manifest["updated_us"], path.parent.name, manifest))
        except READ_ERRORS:
            continue
    if not candidates:
        return {}, None
    updated, generation, manifest = max(candidates, key=lambda item: item[:2])
    return manifest["products"], {"generation": generation, "updated_us": updated}


def read_market(directory, day, cutoff, consume):
    store = Store(directory)
    try:
        with store._validated_snapshot(day, schema_version=2) as db:
            upper = db.execute("SELECT max(id) FROM market_bars").fetchone()[0] or 0
            runs = [dict(row) for row in db.execute(
                "SELECT run_id,started_us,instruments FROM runs WHERE started_us<=?", (cutoff,))]
        lower = 0
        while lower < upper:
            with store._validated_snapshot(day, schema_version=2) as db:
                rows = db.execute("""
                    SELECT id,run_id,InstrumentID,bucket_start_us,bucket_end_us,
                           first_event_us,last_event_us,first_received_us,last_received_us,
                           close_received_us,committed_us,callback_count,valid_last_price_count,
                           bar_close,is_partial,partial_reasons
                    FROM market_bars WHERE id>? AND id<=? ORDER BY id LIMIT 8192
                    """, (lower, upper)).fetchall()
            if not rows:
                break
            lower = rows[-1]["id"]
            for row in rows:
                if row["committed_us"] <= cutoff:
                    consume(row)
        return "read", runs, None
    except DataNotFoundError:
        return "missing", [], "market_day_missing"
    except READ_ERRORS as error:
        return "unavailable", [], ("market_wal_sidecars_unavailable" if "WAL sidecars unavailable" in str(error)
                                    else str(error))


def ctp_report(directory, day, calendar, start, end, cutoff, selected_run, observations, windowed):
    by_code, by_product = defaultdict(set), defaultdict(set)
    products = {p: Counter() for p in INDEX_PRODUCTS}
    phase_counts, run_counts = Counter(), Counter()
    commits, availability, received = defaultdict(set), {}, defaultdict(set)
    watermark = {"id": 0, "committed_us": None}
    active_runs = {}
    old_after_close = defaultdict(lambda: defaultdict(Counter))
    days = day.strftime("%Y%m%d")
    official, authority = listing(directory, days, cutoff)
    windows = {p: clip(continuous(calendar, p), start, end) for p in INDEX_PRODUCTS}
    expected = {p: expected_buckets(windows[p], cutoff) for p in INDEX_PRODUCTS}

    boundaries = (at(day, 0), at(day, 9, 30), at(day, 11, 30), at(day, 12),
                  at(day, 13), at(day + timedelta(days=1), 0))
    post_start, post_end = at(day, 15, 27), at(day, 15, 41)

    def consume(row):
        watermark["id"] = max(watermark["id"], row["id"])
        watermark["committed_us"] = max(watermark["committed_us"] or 0, row["committed_us"])
        code = row["InstrumentID"]
        match = match_id(code)
        if (not match or match[1] not in products
                or selected_run and row["run_id"] != selected_run):
            return
        product = match[1]
        event, commit, bucket, close = (row[key] for key in
                                       ("last_event_us", "committed_us", "bucket_start_us", "bucket_end_us"))
        if windowed and not start <= bucket < end:
            return
        counts = products[product]
        phase = phase_for(calendar["products"].get(product, ()), event, boundaries)
        phase_counts[phase] += 1
        run_counts[row["run_id"]] += 1
        if phase in ("continuous", "closing_auction") or any(
                a <= event < b for a, b, _ in calendar["products"][product]):
            record_run_span(active_runs, row["run_id"], row["first_received_us"], row["last_received_us"])

        if phase == "post_close":
            out = old_after_close[row["run_id"]][product]
            out["all_post_close"] += 1
            for field, value in (("last_event_us", event), ("bucket_start_us", bucket), ("committed_us", commit)):
                out[field + "_1527_1541"] += post_start <= value < post_end
            out["partial"] += row["is_partial"]
            out["first_id"] = min(out.get("first_id", row["id"]), row["id"])
            out["last_id"] = max(out["last_id"], row["id"])
            out["first_event_us"] = min(out.get("first_event_us", row["first_event_us"]), row["first_event_us"])
            out["last_event_us"] = max(out["last_event_us"], event)
            out["last_commit_us"] = max(out["last_commit_us"], commit)
        counts["bars"] += 1
        counts["callbacks_in_bars"] += row["callback_count"]
        counts["invalid_last_price_callbacks"] += row["callback_count"] - row["valid_last_price_count"]
        counts["partial_bars"] += row["is_partial"]
        counts["event_over_receive_by_1s"] += event - row["close_received_us"] > SECOND
        valid_time = (bucket % BAR == 0 and close == bucket + BAR
                      and bucket <= row["first_event_us"] <= event < close
                      and row["first_received_us"] <= row["last_received_us"] <= commit
                      and close + GRACE <= commit)
        counts["invalid_bar_time"] += not valid_time
        if row["callback_count"]:
            received[product].add(code)
        price = row["bar_close"]
        if (not valid_time or not row["valid_last_price_count"] or price is None
                or not isfinite(price) or price <= 0):
            return
        counts["valid_bars"] += 1
        if bucket in expected[product]:
            counts["continuous_valid_bars"] += 1
            by_code[code].add(bucket)
            by_product[product].add(bucket)
            commits[product].add(commit)
        if phase == "continuous" and (not windowed or start <= commit <= end):
            left, right = max(commit, event), min(commit, event) + CTP_GAP
            if left < right:
                availability[left] = max(availability.get(left, 0), right)

    status, runs, read_error = read_market(directory, days, cutoff, consume)
    run_targets = defaultdict(set)
    targets_by_run = defaultdict(lambda: defaultdict(set))
    for run in runs:
        for code in run["instruments"].split(","):
            match = match_id(code)
            if match and match[1] in products:
                targets_by_run[run["run_id"]][match[1]].add(code)
                if (not active_runs or run["run_id"] in active_runs) and (
                        not selected_run or run["run_id"] == selected_run):
                    run_targets[match[1]].add(code)
    session_samples = [r for r in observations if (r.get("ctp") or {}).get("trading_day") == days
                       and r["ctp"].get("heartbeat_current", True) and r["ctp"].get("run_id")
                       and type(r["ctp"].get("heartbeat_us")) is int
                       and start <= r["ctp"]["heartbeat_us"] <= min(end, cutoff)
                       and (not selected_run or r["ctp"]["run_id"] == selected_run)]
    detail_samples = [r for r in session_samples if r.get("instruments") is not None
                      and (not active_runs or r["ctp"]["run_id"] in active_runs)]
    detail_sample = detail_samples[-1] if detail_samples else None
    details = detail_sample["instruments"] if detail_sample else None
    late_by_product, late_spans = Counter(), []
    for before, after in zip(detail_samples, detail_samples[1:]):
        first, last = before["instruments"], after["instruments"]
        if (before["ctp"]["run_id"] != after["ctp"]["run_id"] or first.keys() != last.keys()
                or any(first[code][2] > last[code][2] for code in first)):
            continue
        late_spans.append([before["ctp"]["heartbeat_us"], after["ctp"]["heartbeat_us"], after["ctp"]["run_id"]])
        for code in first:
            if match := match_id(code):
                late_by_product[match[1]] += last[code][2] - first[code][2]
    all_commits = set().union(*commits.values())
    result = {}
    for product in INDEX_PRODUCTS:
        reference = official.get(product, {})
        published = set(reference.get("discovered_ids", ()))
        # Coverage is relative to the same-day published chain when available.
        codes = published | run_targets[product] | received[product]
        observed = received[product]
        subscribed = {code for code in (details or {}) if code in codes and details[code][0] == "subscribed"}
        callback_receipt = {code for code in (details or {}) if code in codes and
                            len(details[code]) > 3 and details[code][3] == days}
        valid = {code for code in codes if by_code[code]}
        buckets = expected[product]
        contract_stats = {}
        for code in sorted(codes):
            good = by_code[code]
            contract_stats[code] = dict(
                coverage=fraction(len(good), len(buckets), "sealed continuous natural 15s buckets"),
                maximum_missing_us=separate_bucket_runs(buckets - good),
                missing_buckets_us=sorted(buckets - good) if product in FUTURES else None)
        months = {}
        if product in OPTIONS:
            for month in sorted({match_id(code)[2] for code in codes}):
                month_codes = {code for code in codes if match_id(code)[2] == month}
                strikes = defaultdict(set)
                observed_strikes = defaultdict(set)
                for code in month_codes:
                    _, side, strike = code.split("-")
                    strikes[strike].add(side)
                    if code in valid:
                        observed_strikes[strike].add(side)
                months[month] = {
                    "observed_contracts": fraction(len(month_codes & valid), len(month_codes), "published/target/observed union"),
                    "published_or_target_cp_pairs": sum(len(sides) == 2 for sides in strikes.values()),
                    "observed_cp_pairs": sum(len(sides) == 2 for sides in observed_strikes.values()),
                    "unobserved_contracts": sorted(month_codes - valid),
                    "coverage_distribution_by_bucket_count": dict(sorted(Counter(
                        len(by_code[code]) for code in month_codes).items()))}
        result[product] = {
            "counts": {key: products[product][key] for key in (
                "bars", "valid_bars", "continuous_valid_bars", "callbacks_in_bars", "partial_bars",
                "invalid_last_price_callbacks", "invalid_bar_time", "event_over_receive_by_1s")},
            "listing": {"published": len(published) if reference else None,
                        "source_day": reference.get("data_date"),
                        "requested_day": reference.get("requested_day"), "source": reference.get("source"),
                        "source_error": reference.get("source_error"), "verified": reference.get("verified"),
                        "completeness": reference.get("completeness"), "stale": reference.get("stale"),
                        "independent_full_listing": "UNKNOWN" if product in OPTIONS or not reference else
                        ("PASS" if reference.get("completeness") == "complete" else "UNKNOWN")},
            "target_contracts": len(run_targets[product]) if runs else None,
            "subscribed_contracts": len(subscribed) if details is not None else None,
            "runtime_callback_contracts_as_of_sample": len(callback_receipt) if callback_receipt else None,
            "late_callbacks_in_sampled_spans": late_by_product[product] if late_spans else None,
            "persisted_callback_contracts": len(observed) if status == "read" else None,
            "continuous_valid_bar_contracts": len(valid) if status == "read" else None,
            "published_missing_from_targets": sorted(published - run_targets[product]) if runs and reference else None,
            "targets_absent_from_publication": sorted(run_targets[product] - published) if runs and reference else None,
            "targets_without_subscription_confirmation": sorted(run_targets[product] - subscribed) if details is not None else None,
            "runtime_targets_outside_market_run": sorted(code for code in (details or {})
                                                          if (match := match_id(code)) and match[1] == product
                                                          and code not in run_targets[product]) if active_runs else [],
            "targets_without_persisted_callbacks": sorted(run_targets[product] - observed) if status == "read" else None,
            "targets_without_continuous_valid_bar": sorted(run_targets[product] - valid) if status == "read" else None,
            "buckets": fraction(len(by_product[product]) if status == "read" else None, len(buckets),
                                "sealed product-specific continuous natural 15s buckets"),
            "maximum_commit_gap_us": max((maximum_gap(commits[product], a, b)
                                           for a, b in windows[product]), default=None),
            "futures_contracts": contract_stats if product in FUTURES else {},
            "option_months": months,
        }
    report = {"status": status, "watermark": watermark if status == "read" else None,
              "published_listing": authority, "runs": dict(run_counts), "phases": dict(phase_counts),
              "read_error": read_error, "active_run_spans": active_runs if status == "read" else {},
              "subscription_issues": subscription_issues(session_samples, targets_by_run, calendar),
              "instrument_status_sample_us": detail_sample["ctp"]["heartbeat_us"] if detail_sample else None,
              "instrument_late_counter_spans": late_spans,
              "market_run_provenance": [r["run_id"] for r in runs], "products": result,
              "continuous_bar_count": sum(c["continuous_valid_bars"] for c in products.values()),
              "maximum_commit_gap_us": max((maximum_gap(all_commits, a, b)
                                             for a, b in windows["IF"]), default=None),
              "canonical_duplicate_identity": "prevented by Raw v2 unique constraint",
              "identical_callback_duplicates": "UNKNOWN from aggregated Raw v2",
              "post_close_by_run": old_after_close}
    return report, list(availability.items())


def interval_intersection(left, right):
    """Intersect two sorted, nonoverlapping half-open interval lists."""
    i = j = 0
    while i < len(left) and j < len(right):
        a, b = left[i]
        c, d = right[j]
        if max(a, c) < min(b, d):
            yield max(a, c), min(b, d)
        i += b <= d
        j += d <= b


def stock_cross_section(batches, symbols, tick, interval):
    quotes = defaultdict(list)
    minutes = defaultdict(set)
    all_batches = 0
    for batch in batches:
        valid = batch["valid_quotes"]
        if len(symbols) == 5:
            all_batches += set(symbols) <= valid.keys()
        for symbol, (source, _) in valid.items():
            source *= 1000
            commit = batch["committed_ms"] * 1000
            quotes[symbol].append((source, commit))
            minutes[source // MINUTE * MINUTE].add(symbol)
    maximum_age = stale_after_ms(interval * 1000) * 1000
    intersection = None
    for symbol in symbols:
        intervals = [(max(source, commit), min(source + maximum_age, commit + (interval + 8) * SECOND))
                     for source, commit in quotes[symbol]]
        available = merged(intervals, 0, 2**63 - 1)
        intersection = available if intersection is None else list(interval_intersection(intersection, available))
    return {
        "five_valid_batch_count": all_batches if len(symbols) == 5 else None,
        "five_complete_minutes": sum(set(symbols) <= minutes[bucket] for bucket in tick)
        if len(symbols) == 5 else None,
    }, quotes, intersection if len(symbols) == 5 else []


def strict_as_of(quotes, points, symbols, interval, available):
    maximum_age = stale_after_ms(interval * 1000) * 1000
    section = []
    if available:
        for when in points:
            selected = {}
            for symbol in symbols:
                candidates = ((source, commit) for source, commit, a, b in quotes[symbol]
                              if a <= when < b and commit <= when and 0 <= when - source <= maximum_age)
                quote = max(candidates, default=None)
                if quote:
                    selected[symbol] = dict(zip(("source_us", "committed_us"), quote))
            missing = [symbol for symbol in symbols if symbol not in selected]
            section.append({"as_of": stamp(when), "missing": missing, "eligible_symbols": len(symbols),
                            "selected": selected, "complete": len(symbols) == 5 and not missing})
    return {
        "strict_as_of_points": section,
        "strict_as_of": fraction(sum(row["complete"] for row in section) if available and len(symbols) == 5 else None,
                                 len(points), "all five source and commit times <= research time and fresh"),
        "strict_as_of_symbol_cells": fraction(sum(len(row["selected"]) for row in section) if available else None,
                                              len(points) * len(symbols), "eligible symbol/time cells"),
    }


def stock_as_of_context(directory, day, periods, points, cutoff, selected_run, interval):
    quotes = defaultdict(list)
    outside = [point for point in points if not any(a <= point < b for a, b in periods)]
    statuses = set()
    maximum_age = stale_after_ms(interval * 1000) * 1000
    for a, b in periods:
        relevant = [point for point in points if a <= point < b]
        if not relevant:
            continue
        # A usable source timestamp can be up to one second ahead of reception.
        prior = max(a, min(relevant) - maximum_age - SECOND)
        cap = min(cutoff, max(relevant))
        context = stock_evidence(directory, day, prior, until=cap, run_id=selected_run,
                                 timeline=True, request_before=cap + 1, interval_seconds=interval)
        statuses.add(context["status"])
        for batch in context.get("timeline", ()):
            if batch["requested_ms"] * 1000 < a:
                continue
            for symbol, (source, _) in batch["valid_quotes"].items():
                quotes[symbol].append((source * 1000, batch["committed_ms"] * 1000, a, b))
    return quotes, sorted(statuses - {"read"}), outside


def stock_report(directory, day, periods, start, end, cutoff, selected_run, as_of, expected_symbols, interval):
    day_id = day.strftime("%Y%m%d")
    data = stock_evidence(directory, day_id, start, until=cutoff, run_id=selected_run, timeline=True,
                          request_before=end, interval_seconds=interval)
    windows = clip(periods, start, end)
    interval_us = interval * SECOND
    expected = sum((b - a) // interval_us for a, b in windows)
    ticks = {minute for a, b in windows
             for minute in range((a + MINUTE - 1) // MINUTE * MINUTE, b - MINUTE + 1, MINUTE)}
    if data["status"] != "read":
        return {"status": data["status"], "read_error": data.get("read_error"),
                "expected_requests": expected, "runs": [],
                "watermark": None, "csv": {"status": "unavailable"}}, [], []
    batches = [batch for batch in data["timeline"]
               if any(a <= batch["requested_ms"] * 1000 < b for a, b in windows)]
    window_runs = {batch["run_id"] for batch in batches}
    # Segment scope comes from reservations in the report window.
    scopes = {tuple(batch["symbols"]) for batch in batches}
    symbols = list(next(iter(scopes))) if len(scopes) == 1 else list(expected_symbols)
    for batch in batches:
        batch["reserved"] = True
    confirmed = [batch for batch in batches if batch["outcome"] not in ("reserved", "interrupted")]
    successful = [b for b in confirmed if 200 <= (b["http_status"] or 0) < 300]
    points = sorted(set(as_of or ticks))
    context, context_errors, outside = stock_as_of_context(
        directory, day_id, periods, points, cutoff, selected_run, interval)
    crossed, quotes, five_availability = stock_cross_section(batches, symbols, ticks, interval)
    # Research points have a fixed symbol scope regardless of the report window.
    research_symbols = list(expected_symbols) or symbols
    research = strict_as_of(context, [point for point in points if point not in outside],
                            research_symbols, interval, not context_errors)
    run_spans = {}
    for batch in batches:
        last = batch["committed_ms"] if batch["outcome"] not in ("reserved", "interrupted") else None
        record_run_span(run_spans, batch["run_id"], batch["requested_ms"] * 1000,
                        (last or batch["requested_ms"]) * 1000)
    outcome_counts = Counter(b["outcome"] for b in batches)
    status_counts = Counter(str(b["http_status"]) for b in confirmed if b["http_status"] is not None)
    availability, continuity = [], []
    for a, b in windows:
        subset = [batch for batch in batches if a <= batch["requested_ms"] * 1000 < b]
        eligible_terminal = [(source * 1000, item["committed_ms"] * 1000)
                             for item in subset for source, _ in item["valid_quotes"].values()
                             if item["committed_ms"] * 1000 <= b]
        fresh = any(max(source, commit) <= b <= min(source + stale_after_ms(interval * 1000) * 1000,
                                                   commit + (interval + 8) * SECOND)
                    for source, commit in eligible_terminal)
        gate, intervals = stock_timeline(
            subset, [{"observed_us": point, "stock": {"interval_seconds": interval, "symbols": symbols}}
                     for point in (a, b)], {"source_fresh": fresh, "source_available": fresh})
        del gate["batches"]
        availability.extend(merged(intervals, a, b))
        continuity.append(dict(gate, start_us=a, end_us=b))
    valid_observations = sum(len(batch["valid_quotes"]) for batch in batches)
    raw_known = all(b["response_row_count"] is not None for b in confirmed if b["outcome"] == "ok")
    valid_new = sum(new for batch in batches for _, new in batch["valid_quotes"].values())
    quality = Counter()
    for segment in data["segments"]:
        for symbol in segment["symbols"].values():
            quality.update(symbol["quality_counts"])
    by_symbol = {}
    for symbol in symbols:
        facts = quotes[symbol]
        high = steps = 0
        for source, _ in facts:
            steps += 0 < high < source
            high = max(source, high)
        by_symbol[symbol] = {
            "valid": fraction(len(facts), expected, "expected requests in elapsed continuous sessions"),
            "source_advances_after_initial": steps,
            "last_source_us": high or None,
            "maximum_commit_gap_us": max((maximum_gap((commit for _, commit in facts), a, b)
                                          for a, b in windows), default=None),
        }
    completed = [batch["id"] for batch in confirmed]
    match_ids = {batch["id"] for batch in batches}
    matches = [
        reconcile_stock(directory.parent, day_id, lower_batch=ids[0] - 1, upper_batch=ids[-1])
        for _, group in groupby(enumerate(completed), key=lambda item: item[1] - item[0])
        if (ids := [batch_id for _, batch_id in group])
    ]
    csv_totals = Counter()
    for check in matches:
        csv_totals.update({key: check.get(key, 0) for key in
                           ("csv_rows", "sqlite_rows", "missing_rows", "extra_rows")})
    csv = {"status": ("matched" if all(check["status"] == "matched" for check in matches)
                      else "mismatch" if any(check["status"] == "mismatch" for check in matches)
                      else "unavailable") if matches else "no_completed_batch",
           **csv_totals, "completed_batch_ranges": len(matches)}
    return {
        "status": "read", "runs": sorted(window_runs), "active_run_spans": run_spans, "symbols": by_symbol,
        "stable_symbol_scope": len(scopes) == 1 and (not expected_symbols or set(symbols) == set(expected_symbols)),
        "watermark": {"batch_id": max(match_ids, default=None), "completed_batch_id": max(completed, default=None),
                      "committed_ms": max((b["committed_ms"] for b in confirmed), default=None),
                      "quote_id": max((b["max_quote_id"] for b in confirmed
                                       if b["max_quote_id"] is not None), default=None)},
        "csv": csv, "expected_requests": expected,
        "reservation": fraction(len(batches), expected, "expected requests in elapsed continuous sessions"),
        "confirmation": fraction(len(confirmed), len(batches), "reserved requests"),
        "http_success": fraction(len(successful), len(confirmed), "confirmed requests"),
        "outcomes": dict(outcome_counts), "http_statuses": dict(status_counts), "qualities": dict(quality),
        "raw_response_rows": sum(b["response_row_count"] or 0 for b in confirmed) if raw_known else None,
        "valid_observations": valid_observations, "valid_new_observations": valid_new,
        "both_source_continuity_inputs": continuity,
        "five_valid_batches": fraction(crossed["five_valid_batch_count"], len(batches), "reserved batches"),
        "five_valid_batches_expected": fraction(crossed["five_valid_batch_count"], expected, "expected requests"),
        "five_source_minutes": fraction(crossed["five_complete_minutes"], len(ticks), "elapsed natural source minutes"),
        **research,
        "strict_as_of_context_status": "unavailable" if context_errors else "read" if points else "not_needed",
        "strict_as_of_context_errors": context_errors,
        "strict_as_of_outside_continuous": [stamp(point) for point in outside],
    }, availability, five_availability


def runtime_subscription_failures(rows, eligible, observations, instrument_incidents):
    breaks, generations = defaultdict(list), {}
    for sample in observations:
        ctp = sample.get("ctp") or {}
        run, when = ctp.get("run_id"), ctp.get("heartbeat_us")
        if not run or not ctp.get("heartbeat_current") or when is None:
            continue
        generation = ctp.get("connections")
        if not (ctp.get("connected") and ctp.get("logged_in")) or (
                generation is not None and generation != generations.get(run, generation)):
            breaks[run].append(when)
        if generation is not None:
            generations[run] = generation

    failures, previous = defaultdict(list), {}
    opened = {}
    for row in rows:
        run, when = row["run_id"], row["observed_us"]
        interval = row["interval_start_us"]
        earlier, last_interval = previous.get(run, (when, interval))
        previous[run] = when, interval
        if (not (row["connected"] and row["logged_in"]) or interval > last_interval + BAR
                or any(earlier < boundary <= when for boundary in breaks[run])):
            opened.pop(run, None)
        if not (row["connected"] and row["logged_in"]):
            continue
        failed, targets = row["subscription_failed"], row["target_count"]
        if interval in eligible and failed:
            if run not in opened:
                opened[run] = {"first_us": when, "peak_contracts": 0, "recovered_us": None,
                               "target_count": targets}
                failures[run].append(opened[run])
            incident = opened[run]
            incident["last_us"] = when
            incident["peak_contracts"] = max(incident["peak_contracts"], failed)
        elif run in opened and not failed and targets > 0 and row["subscribed_count"] == targets:
            incident = opened[run]
            if targets != incident["target_count"]:
                del opened[run]
                continue
            linked = [item for item in instrument_incidents
                      if item["run_id"] == run and item["kind"] != "target_omitted"
                      and item["first_us"] <= when
                      and (item["recovered_us"] is None or item["recovered_us"] > when)
                      and item["last_us"] >= incident["first_us"] - MINUTE]
            if not linked:
                incident["recovered_us"] = when
                del opened[run]
    return {run: {"first_us": incidents[0]["first_us"], "last_us": incidents[-1]["last_us"],
                  "peak_contracts": max(item["peak_contracts"] for item in incidents),
                  "recovered_us": (None if any(item["recovered_us"] is None for item in incidents)
                                   else max(item["recovered_us"] for item in incidents)),
                  "incidents": incidents}
            for run, incidents in failures.items()}


def runtime_report(directory, start, end, cutoff, observations, selected_run, active_windows=(),
                   instrument_incidents=()):
    path = directory / "collector-runtime.sqlite"
    if path.is_symlink() or not path.is_file():
        return {"status": "unavailable", "events": [], "read_error": "runtime_database_missing_or_unsafe"}
    try:
        from data_provider.runtime_status import RUNTIME_SCHEMA_FINGERPRINT, _schema_fingerprint

        runs, rows = [], []
        for left in range(start // BAR * BAR, end, 3600 * SECOND):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                deadline = clock.monotonic() + .3
                db.set_progress_handler(lambda: int(clock.monotonic() > deadline), 1000)
                db.execute("BEGIN")
                if left == start // BAR * BAR:
                    if _schema_fingerprint(db) != RUNTIME_SCHEMA_FINGERPRINT:
                        raise ValueError("runtime schema")
                    runs = [dict(row) for row in db.execute("""
                        SELECT run_id,started_us,CASE WHEN ended_us<=? THEN ended_us END AS ended_us,
                               CASE WHEN ended_us<=? THEN terminal_state END AS terminal_state
                        FROM runs WHERE started_us<? AND (ended_us IS NULL OR ended_us>=?)
                        AND (? IS NULL OR run_id=?) ORDER BY started_us
                        """, (cutoff, cutoff, end, start, selected_run, selected_run))]
                rows.extend(dict(row) for row in db.execute("""
                    SELECT run_id,interval_start_us,interval_end_us,observed_us,connected,logged_in,
                           target_count,subscribed_count,subscription_failed,tick_count,market_bar_count
                    FROM runtime_snapshots WHERE interval_start_us>=? AND interval_start_us<?
                    AND observed_us<=? AND (? IS NULL OR run_id=?) ORDER BY interval_start_us,observed_us
                    """, (left, min(end, left + 3600 * SECOND), cutoff, selected_run, selected_run)))
    except READ_ERRORS as error:
        return {"status": "unavailable", "events": [], "read_error": str(error)}
    events = []
    previous = None
    for row in rows:
        state = (row["run_id"], row["connected"], row["logged_in"],
                 row["target_count"], row["subscribed_count"])
        interval = row["interval_start_us"]
        if previous:
            earlier, old_state = previous
            if interval > earlier + BAR:
                events.append({"type": "history_gap", "start_us": earlier + BAR, "end_us": interval,
                               "cause": "UNKNOWN"})
            if old_state != state:
                events.append({"type": "runtime_state_change", "observed_us": row["observed_us"],
                               "previous": old_state, "current": state})
        previous = interval, state
    fields = ("late_callbacks", "invalid_trading_day", "invalid_event_time", "event_time_regressions")
    last, counters = {}, Counter()
    counter_windows = []
    for sample in observations:
        ctp = sample.get("ctp") or {}
        run = ctp.get("run_id")
        if not run or not ctp.get("heartbeat_current") or selected_run and run != selected_run:
            continue
        if run in last:
            old = last[run]
            if all(type(ctp.get(key)) is int and type(old.get(key)) is int and ctp[key] >= old[key] for key in fields):
                counters.update({key: ctp[key] - old[key] for key in fields})
                counter_windows.append((old["heartbeat_us"], ctp["heartbeat_us"], run))
        last[run] = ctp
    eligible = {bucket for a, b in active_windows
                for bucket in range((a + BAR - 1) // BAR * BAR, b - BAR + 1, BAR)}
    active_runs, unavailable = {}, []
    for row in rows:
        if row["interval_start_us"] not in eligible:
            continue
        record_run_span(active_runs, row["run_id"], row["interval_start_us"], row["interval_end_us"])
        if not (row["connected"] and row["logged_in"]):
            unavailable.append(row["interval_start_us"])
    failures = runtime_subscription_failures(rows, eligible, observations, instrument_incidents)
    observed = {row["interval_start_us"] for row in rows}
    return {"status": "read", "runs": runs, "events": events, "active_run_spans": active_runs,
            "active_subscription_failures": failures, "active_session_unavailable_us": unavailable,
            "continuous_history_coverage": fraction(len(eligible & observed), len(eligible),
                                                      "complete elapsed Runtime receive-time windows"),
            "snapshots": len(rows), "ticks": sum(row["tick_count"] for row in rows),
            "bars_committed": sum(row["market_bar_count"] for row in rows),
            "first_interval_us": rows[0]["interval_start_us"] if rows else None,
            "last_interval_us": rows[-1]["interval_end_us"] if rows else None,
            "snapshot_watermark_us": max((r["observed_us"] for r in rows), default=None),
            "counter_delta_in_observed_spans": dict(counters) if counter_windows else None,
            "counter_spans_by_run": [{"run": run, "start_us": min(a for a, _, _ in group),
                                      "end_us": max(b for _, b, _ in group)}
                                     for run in last
                                     if (group := [row for row in counter_windows if row[2] == run])]}
