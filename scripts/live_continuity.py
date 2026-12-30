"""Evaluate persisted market and stock timelines for the host live sampler."""
from collections import Counter, defaultdict

from data_provider.market_calendar import INDEX_PRODUCTS
from scripts.collection_status import match_id
from stock_collector.store import stale_after_ms


SECOND = 1_000_000
BAR = 15 * SECOND
GRACE = SECOND
CTP_GAP = 3 * BAR
STOCK_TIMEOUT = 8 * SECOND
FUTURES = ("IF", "IH", "IC", "IM")


def ratio(count, total):
    return count / total if total else None


def maximum_gap(points, start, end):
    times = [start, *sorted(set(point for point in points if start <= point <= end)), end]
    return max(b - a for a, b in zip(times, times[1:]))


def ctp_timeline(rows, samples, event_window, increments):
    start, end = samples[0]["observed_us"], samples[-1]["observed_us"]
    first = (start + BAR - 1) // BAR * BAR
    expected = set(range(first, end - BAR - GRACE + 1, BAR)) if event_window else set()
    if event_window:
        expected = {bucket for bucket in expected
                    if event_window[0] <= bucket and bucket + BAR <= event_window[1]}
    targets = samples[0]["ctp"].get("instruments", {})
    by_product = defaultdict(set)
    by_instrument = defaultdict(set)
    commits, first_events, last_events, availability = [], [], [], []
    seen = set()
    callbacks = Counter()
    invalid = 0
    partial = 0
    for code, count, first_receive, last_receive, commit, part, bucket, close, first_event, last_event in rows:
        valid = (code in targets and (code, bucket) not in seen
                 and all(type(value) is int for value in
                         (count, first_receive, last_receive, commit, part, bucket, close, first_event, last_event))
                 and count > 0 and part in (0, 1) and bucket % BAR == 0
                 and close == bucket + BAR and bucket <= first_event <= last_event < close
                 and first_receive <= last_receive <= commit and close + GRACE <= commit)
        if not valid:
            invalid += 1
            continue
        seen.add((code, bucket))
        first_events.append(first_event)
        last_events.append(last_event)
        commits.append(commit)
        callbacks[code] += count
        partial += part
        left, right = max(commit, last_event), min(commit, last_event) + CTP_GAP
        if left < right:
            availability.append((left, right))
        if bucket in expected:
            by_instrument[code].add(bucket)
            by_product[match_id(code)[1]].add(bucket)

    def coverage(buckets):
        return {"covered_buckets": len(buckets), "coverage": ratio(len(buckets), len(expected))}

    products = {product: coverage(by_product[product]) for product in INDEX_PRODUCTS}
    segments = []
    for a, b in zip(samples, samples[1:]):
        left, right = a["observed_us"], b["observed_us"]
        # Attribute event buckets by start, and commit gaps by actual commit times.
        eligible = {bucket for bucket in expected if left <= bucket < right}
        segments.append({"start_us": left, "end_us": right, "expected_buckets": len(eligible),
                         "product_covered_buckets": {product: len(eligible & by_product[product])
                                                     for product in INDEX_PRODUCTS},
                         "maximum_commit_gap_us": maximum_gap(commits, left, right)})
    instruments = {}
    for code in sorted(targets):
        product = match_id(code)
        if not product or product[1] not in products:
            continue
        before, after = targets[code], samples[-1]["ctp"].get("instruments", {}).get(code, {})
        accepted = after["callbacks_accepted"] - before["callbacks_accepted"] if increments else None
        instruments[code] = dict(coverage(by_instrument[code]), product=product[1],
                                 accepted_callbacks=accepted, bar_callbacks=callbacks[code])

    gap = maximum_gap(commits, start, end)
    late = increments.get("late_callbacks", 0)
    clock_errors = sum(increments.get(key, 0) for key in
                       ("invalid_event_time", "invalid_trading_day", "event_time_regressions"))
    failures = []
    if not expected or any(10 * products[product]["covered_buckets"] < 9 * len(expected)
                           for product in FUTURES):
        failures.append("futures_bucket_coverage")
    if gap > CTP_GAP:
        failures.append("market_commit_gap")
    if invalid:
        failures.append("invalid_bar")
    return {
        "expected_buckets": len(expected),
        "covered_buckets": len(set().union(*by_product.values())),
        "products": products, "instruments": instruments, "segments": segments, "maximum_commit_gap_us": gap,
        "first_event_us": min(first_events, default=None), "last_event_us": max(last_events, default=None),
        "first_commit_us": min(commits, default=None), "last_commit_us": max(commits, default=None),
        "bar_callbacks": sum(callbacks.values()), "runtime_accepted_callbacks": increments.get("callbacks_accepted"),
        "late_callbacks": late, "late_ratio": ratio(late, increments.get("ticks_received", 0)),
        "partial_bars": partial, "partial_ratio": ratio(partial, len(commits)),
        "clock_anomalies": clock_errors,
        "clock_anomaly_ratio": ratio(clock_errors, increments.get("ticks_received", 0)
                                     + increments.get("invalid_event_time", 0)
                                     + increments.get("invalid_trading_day", 0)),
        "invalid_bars": invalid, "invalid_bar_ratio": ratio(invalid, len(rows)),
        "failure_reasons": failures,
    }, availability


def stock_timeline(batches, samples, closing_stock):
    start, end = samples[0]["observed_us"], samples[-1]["observed_us"]
    interval_seconds = samples[0]["stock"].get("interval_seconds")
    interval = interval_seconds * SECOND if type(interval_seconds) is int and interval_seconds > 0 else SECOND
    expected = (end - start) // interval if interval >= 7 * SECOND else 0
    max_age = stale_after_ms(interval // 1000) * 1000
    symbols = samples[0]["stock"].get("symbols") or []
    reserved = [batch for batch in batches if batch["reserved"]]
    confirmed = [batch for batch in reserved if batch["outcome"] not in ("reserved", "interrupted")]
    http_ok = [batch for batch in confirmed if 200 <= (batch["http_status"] or 0) < 300]
    valid = [batch for batch in confirmed if batch["valid_quotes"]]
    observations = Counter()
    source_times = {}
    advancement, available = [], []
    progressive_ids = set()
    for batch in batches:
        for symbol, (source_ms, new) in batch["valid_quotes"].items():
            source = source_ms * 1000
            previous = source_times.get(symbol, 0)
            source_times[symbol] = max(previous, source)
            observations[symbol] += batch["reserved"]
            if not (batch["reserved"] and new and source >= start and source > previous):
                continue
            progressive_ids.add(batch["id"])
            commit = batch["committed_ms"] * 1000
            advancement.append((commit, source))
            left, right = max(commit, source), min(commit + interval + STOCK_TIMEOUT, source + max_age)
            if left < right:
                available.append((left, right))
    request_gap = maximum_gap((batch["requested_ms"] * 1000 for batch in reserved), start, end)
    commit_gap = maximum_gap((commit for commit, _ in advancement), start, end)
    latest = max((commit for commit, _ in advancement if commit <= end), default=None)
    freshest_source = max((source for commit, source in advancement if commit <= end), default=None)
    trailing_commit = end - latest if latest is not None else None
    trailing_source = end - freshest_source if freshest_source is not None else None

    # A missed reservation and a reservation without valid quotes both interrupt the cadence.
    streak = longest = 0
    previous = start
    for batch in reserved:
        requested = batch["requested_ms"] * 1000
        streak += max(0, (requested - previous - STOCK_TIMEOUT) // interval - (previous != start))
        longest = max(longest, streak)
        streak = 0 if batch["valid_quotes"] else streak + 1
        longest = max(longest, streak)
        previous = requested
    longest = max(longest, streak + max(0, (end - previous - STOCK_TIMEOUT) // interval))

    blocked = {"permission_denied", "invalid_credentials"}
    terminal = closing_stock.get("status")
    terminal_batch = (closing_stock.get("latest_batch") or {}).get("http_status")
    denied = [batch["id"] for batch in batches if batch["http_status"] in (401, 403)
              or batch["outcome"] in blocked]
    failures = []
    if not expected or 10 * len(valid) < 9 * expected:
        failures.append("valid_batch_ratio")
    if not expected or 10 * len(progressive_ids) < 9 * expected:
        failures.append("source_progression_ratio")
    if denied or terminal in blocked or terminal_batch in (401, 403):
        failures.append("authorization_denied")
    if request_gap > 2 * interval + STOCK_TIMEOUT or longest > 1:
        failures.append("request_cadence")
    if commit_gap > 2 * interval + STOCK_TIMEOUT:
        failures.append("valid_commit_gap")
    if (trailing_commit is None or trailing_commit > interval + STOCK_TIMEOUT
            or trailing_source is None or trailing_source > max_age):
        failures.append("stale_end_of_window")
    if (closing_stock.get("source_fresh") is not True
            or closing_stock.get("source_available") is not True):
        failures.append("terminal_source_unavailable")

    return {
        "expected_requests": expected, "reserved_requests": len(reserved), "confirmed_requests": len(confirmed),
        "http_successes": len(http_ok), "http_success_rate": ratio(len(http_ok), len(confirmed)),
        "valid_batches": len(valid), "valid_batch_ratio": ratio(len(valid), expected),
        "source_progressing_batches": len(progressive_ids),
        "source_progression_ratio": ratio(len(progressive_ids), expected),
        "symbols": {symbol: {"valid_observations": observations[symbol],
                             "valid_observation_rate": ratio(observations[symbol], expected),
                             "latest_valid_source_ms": source_times[symbol] // 1000 if symbol in source_times else None}
                    for symbol in symbols},
        "maximum_request_gap_us": request_gap, "maximum_effective_commit_gap_us": commit_gap,
        "maximum_consecutive_failures": longest, "last_effective_commit_age_us": trailing_commit,
        "last_effective_source_age_us": trailing_source, "terminal_status": terminal,
        "terminal_quote_state": closing_stock.get("quote_state"),
        "terminal_http_status": terminal_batch, "authorization_failure_batch_ids": denied,
        "post_window_commit_count": sum((batch["committed_ms"] or 0) * 1000 > end for batch in confirmed),
        "batches": [{**batch, "source_progressed": batch["id"] in progressive_ids} for batch in batches],
        "failure_reasons": failures,
    }, available


def merged(intervals, start, end):
    result = []
    for left, right in sorted(intervals):
        left, right = max(start, left), min(end, right)
        if left >= right:
            continue
        if result and left <= result[-1][1]:
            result[-1] = result[-1][0], max(right, result[-1][1])
        else:
            result.append((left, right))
    return result


def overlap(ctp, stock, samples):
    start, end = samples[0]["observed_us"], samples[-1]["observed_us"]
    ctp, stock = merged(ctp, start, end), merged(stock, start, end)
    intervals = merged([(max(a, c), min(b, d)) for a, b in ctp for c, d in stock], start, end)
    points = list(zip(samples, samples[1:]))
    segments = []
    for a, b in points:
        left, right = a["observed_us"], b["observed_us"]
        segments.append({"start_us": left, "end_us": right,
                         **{key: sum(y - x for x, y in merged(values, left, right))
                            for key, values in (("ctp_available_us", ctp), ("stock_available_us", stock),
                                                ("overlap_us", intervals))}})
    duration = sum(right - left for left, right in intervals)
    edges = [start, *(edge for item in intervals for edge in item), end]
    gap = max(b - a for a, b in zip(edges[::2], edges[1::2]))
    cadence = samples[0]["stock"].get("interval_seconds")
    failures = []
    if not intervals or 5 * duration < 4 * (end - start):
        failures.append("overlap_ratio")
    if any(not segment["overlap_us"] for segment in segments):
        failures.append("segment_without_overlap")
    if type(cadence) is not int or gap > 2 * cadence * SECOND + STOCK_TIMEOUT:
        failures.append("overlap_gap")
    return {"overlap_us": duration, "overlap_ratio": ratio(duration, end - start),
            "maximum_overlap_gap_us": gap, "intervals_us": intervals,
            "segments": segments, "failure_reasons": failures}
