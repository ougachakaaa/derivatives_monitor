"""Read-only production samples with separate continuity and evidence gates."""
import argparse
from collections import Counter
from contextlib import contextmanager
import csv
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3
import statistics
from math import ceil
import subprocess
import tempfile
import time

from data_provider.errors import DataProviderError
from data_provider.market_calendar import INDEX_PRODUCTS, sessions
from data_provider.runtime_status import CURRENT_COUNTERS
from data_provider.storage import Store
from scripts import collection_status as status
from scripts.live_continuity import STOCK_TIMEOUT, ctp_timeline, overlap, stock_timeline
from stock_collector.__main__ import config as read_stock_config
from stock_collector.calendar import session_state
from stock_collector.store import export_rows, read_only


IDENTITY_FORMAT = ('{{.Id}} {{.Image}} {{.Config.Image}} {{.State.StartedAt}} {{.RestartCount}} '
                   '{{index .Config.Labels "org.opencontainers.image.revision"}} '
                   '{{index .Config.Labels "com.docker.compose.project"}} '
                   '{{index .Config.Labels "com.docker.compose.service"}}')
EMPTY_WATERMARK = (0, 0, None)
STOCK_CSV_FIELDS = (
    "batch_id run_id requested_ms received_ms committed_ms outcome http_status symbol disposition quality "
    "source exchange trading_day source_day source_ms source_session last_price prev_close open high low "
    "volume amount price_unit volume_unit amount_unit"
).split()


def docker(*args):
    return subprocess.check_output(("docker", *args), text=True, timeout=20).strip()


def watermarks(directory, day):
    result = {}
    try:
        with Store(directory / "data")._validated_snapshot(day, schema_version=2) as db:
            result["ctp"] = tuple(db.execute(
                "SELECT COUNT(*), MAX(id), MAX(committed_us) FROM market_bars").fetchone())
    except DataProviderError:
        result["ctp"] = None
    path = directory / "stock-data" / (day + ".sqlite")
    if path.is_file():
        try:
            with read_only(path) as db:
                db.execute("BEGIN")
                quotes = tuple(db.execute("SELECT COUNT(*),MAX(id) FROM quotes").fetchone())
                count, last_id, commit, completed = db.execute("""
                    SELECT COUNT(*),MAX(id),MAX(committed_ms),
                           MAX(CASE WHEN committed_ms IS NOT NULL THEN id END) FROM batches
                    """).fetchone()
                result.update(stock=quotes, batches=(count, last_id, commit),
                              stock_completed_batch_id=completed or 0)
        except (OSError, sqlite3.Error, ValueError):
            result["stock_watermark_unavailable"] = True
    return result


def reconcile_stock(directory, day, *, lower_batch=0, upper_batch=2**63 - 1):
    path = directory / "stock-data" / (day + ".sqlite")
    if not path.is_file():
        return {"status": "no_stock_day"}
    try:
        with read_only(path) as db:
            db.execute("BEGIN")
            buffer = StringIO()
            export_rows(db, buffer, lower_batch=lower_batch, upper_batch=upper_batch)
            expected = Counter(tuple("" if value is None else str(value) for value in row)
                               for row in db.execute("""
                SELECT b.id,b.run_id,b.requested_ms,b.received_ms,b.committed_ms,b.outcome,b.http_status,
                       o.symbol,o.disposition,o.quality,q.source,q.exchange,q.trading_day,q.source_day,
                       q.source_ms,q.source_session,q.last_price,q.prev_close,q.open,q.high,q.low,q.volume,
                       q.amount,q.price_unit,q.volume_unit,q.amount_unit
                FROM batches b LEFT JOIN observations o ON o.batch_id=b.id
                LEFT JOIN quotes q ON q.id=o.quote_id WHERE b.id>? AND b.id<=?
                """, (lower_batch, upper_batch)))
            buffer.seek(0)
            reader = csv.reader(buffer)
            fields = next(reader, [])
            actual = Counter(map(tuple, reader))
    except (OSError, sqlite3.Error, ValueError, csv.Error):
        return {"status": "unavailable"}
    return {"status": "matched" if fields == STOCK_CSV_FIELDS and actual == expected else "mismatch",
            "lower_batch_exclusive": lower_batch, "upper_batch_inclusive": upper_batch,
            "csv_rows": sum(actual.values()), "sqlite_rows": sum(expected.values()),
            "missing_rows": sum((expected - actual).values()), "extra_rows": sum((actual - expected).values())}


def ctp_observation(store, day):
    for _ in range(4):
        runtime = status.ctp_runtime(store.directory)
        listing = status.ctp_coverage(store) if runtime else None
        subscription = status.ctp_subscription(runtime, listing, day)
        if subscription not in ("runtime_unknown", "universe_unknown"):
            break
        time.sleep(.12)
    row = status.ctp_status(store, day, runtime, listing)
    row["subscription_state"] = subscription
    row["universe_generation"] = listing["generation"] if listing else None
    row["listing_complete"] = listing["listing_complete"] if listing else None
    row["listing_groups"] = listing["groups"] if listing else None
    row["counters"] = {key: runtime[0][key] for key in CURRENT_COUNTERS} if row["heartbeat_current"] else {}
    row["instruments"] = {item["instrument_id"]: {
        key: item[key] for key in ("ticks_received", "callbacks_accepted", "bars_written", "late_callbacks")}
        for item in runtime[1]} if row["heartbeat_current"] else {}
    return row


def sample(directory, day, cid):
    store = Store(directory / "data")
    container = docker("inspect", "--format", IDENTITY_FORMAT, cid)
    processes = json.loads(docker("exec", cid, "/usr/bin/python3", "/opt/deployment/container_runtime.py", "status"))
    ctp = ctp_observation(store, day)
    stock = status.stock_status(directory / "stock-data")
    try:
        enabled, symbols, interval = read_stock_config(directory / "stock-config/config.json")
        config = {"enabled": enabled, "symbols": symbols, "interval_seconds": interval // 1000}
    except (OSError, ValueError):
        config = None
    mark_started_us = time.time_ns() // 1000
    marks = watermarks(directory, day)
    # A missing requested-day file is a known zero only while the file still does not exist.
    if marks["ctp"] is None and not (store.directory / f"{day}.sqlite").exists():
        marks["ctp"] = EMPTY_WATERMARK
    return {"observed_us": time.time_ns() // 1000, "watermark_started_us": mark_started_us,
            "container": container,
            "processes": processes, "watermarks": marks, "ctp": ctp, "stock": stock, "stock_config": config}


def valid_counter(value):
    return type(value) is int and value >= 0


def run_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def identity(row, role):
    fields = row["container"].split()
    process = row["processes"].get(role, {})
    if (len(fields) != 8 or not re.fullmatch(r"[0-9a-f]{64}", fields[0])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", fields[1])
            or not re.fullmatch(r"[0-9a-f]{40}", fields[5])
            or not fields[2].endswith(":" + fields[5])
            or not fields[4].isdigit() or fields[7] != "monitor"):
        return None
    try:
        docker_started = re.sub(r"(\.\d{6})\d+(?=Z$)", r"\1", fields[3])
        if docker_started.endswith("Z"):
            docker_started = docker_started[:-1] + "+00:00"
        started = status.datetime.fromisoformat(docker_started)
    except ValueError:
        return None
    pid, started_us = process.get("pid"), process.get("started_us")
    if (started.tzinfo is None or not valid_counter(pid) or not pid
            or not valid_counter(started_us) or not started_us or process.get("state") != "running"):
        return None
    # Docker can publish StartedAt just after the already running init spawns its children.
    if not int(started.timestamp() * 1_000_000) - 5_000_000 <= started_us <= row["observed_us"]:
        return None
    source = row["ctp" if role == "collector" else "stock"]
    as_of = source.get("publication_us") if role == "collector" else source.get("heartbeat_ms")
    if role == "stock" and valid_counter(as_of):
        as_of *= 1000
    if (not run_id(source.get("run_id")) or source.get("heartbeat_current") is not True
            or not valid_counter(as_of)
            or not started_us - (999 if role == "stock" else 0) <= as_of <= row["observed_us"]
            or row["observed_us"] - as_of > (10_000_000 if role == "collector" else 30_000_000)):
        return None
    if role == "collector":
        watchdog = process.get("watchdog", "").split()
        if f'run_id={source["run_id"]}' not in watchdog:
            return None
        return (*fields, pid, started_us, source["run_id"])
    symbols, interval = source.get("symbols"), source.get("interval_seconds")
    if (not isinstance(symbols, list) or not symbols
            or not all(isinstance(symbol, str) and symbol for symbol in symbols)
            or len(set(symbols)) != len(symbols) or not valid_counter(interval) or not interval):
        return None
    config = row.get("stock_config")
    if (not config or not config["enabled"] or sorted(config["symbols"]) != sorted(symbols)
            or config["interval_seconds"] != interval):
        return None
    return (*fields, pid, started_us, source["run_id"], tuple(sorted(symbols)), interval)


def monotone(before, after, keys):
    return all(valid_counter(before.get(key)) and valid_counter(after.get(key))
               and before[key] <= after[key] for key in keys)


def ctp_delta(first, last):
    a, b = first["ctp"], last["ctp"]
    if not monotone(a["counters"], b["counters"], CURRENT_COUNTERS):
        return None
    left, right = a["instruments"], b["instruments"]
    if not left or left.keys() != right.keys() or any(
            not monotone(left[code], right[code], ("ticks_received", "callbacks_accepted",
                                                 "bars_written", "late_callbacks")) for code in left):
        return None
    products = {product: {"callbacks": 0, "accepted": 0, "active": [], "no_push": []}
                for product in INDEX_PRODUCTS}
    for code, current in right.items():
        match = status.match_id(code)
        if not match or match[1] not in products:
            return None
        previous = left[code]
        tick_delta = current["ticks_received"] - previous["ticks_received"]
        item = products[match[1]]
        item["callbacks"] += tick_delta
        item["accepted"] += current["callbacks_accepted"] - previous["callbacks_accepted"]
        item["active" if tick_delta else "no_push"].append(code)
    return {"counters": {key: b["counters"][key] - a["counters"][key] for key in sorted(CURRENT_COUNTERS)},
            "products": products}


def stable(samples, role):
    if len(samples) < 3:
        return False
    identities = [identity(row, role) for row in samples]
    if not identities[0] or any(current != identities[0] for current in identities):
        return False
    key, field = ("ctp", "publication_us") if role == "collector" else ("stock", "heartbeat_ms")
    return all(a[key][field] < b[key][field] for a, b in zip(samples, samples[1:]))


def interval_evidence(directory, day, a, b, event_window, ctp_stable):
    left, right = a["watermarks"], b["watermarks"]
    result = {"start_us": a["observed_us"], "end_us": b["observed_us"],
              "ctp_delta": ctp_delta(a, b) if ctp_stable else None}
    ctp_lower, ctp_upper = left.get("ctp"), right.get("ctp")
    if ctp_lower is not None and ctp_upper is not None:
        storage, products = status.market_evidence(
            Store(directory / "data"), day, a.get("watermark_started_us", a["observed_us"]),
            until=b["observed_us"], lower_id=ctp_lower[1] or 0, upper_id=ctp_upper[1] or 0,
            event_window=event_window, timeline=True)
        result["ctp_bars"] = {"storage": storage, "products": products,
                              "before": ctp_lower, "after": ctp_upper}
    stock_request_lower = left.get("batches", EMPTY_WATERMARK)[1] or 0
    stock_lower = left.get("stock_completed_batch_id", 0)
    stock_upper = right.get("batches", EMPTY_WATERMARK)[1] or 0
    result["stock"] = status.stock_evidence(
        directory / "stock-data", day, a.get("watermark_started_us", a["observed_us"]), until=b["observed_us"],
        lower_batch=stock_lower, upper_batch=stock_upper, lower_request_batch=stock_request_lower,
        upper_completed_batch=right.get("stock_completed_batch_id", 0),
        lower_quote=left.get("stock", (0, 0))[1] or 0,
        upper_quote=right.get("stock", (0, 0))[1] or 0, current=b["stock"], timeline=True)
    result["stock"]["quote_rows_delta"] = right.get("stock", (0,))[0] - left.get("stock", (0,))[0]
    result["stock"]["watermarks_available"] = not any(
        marks.get("stock_watermark_unavailable") for marks in (left, right))
    result["stock"]["sample_run_changed"] = a["stock"].get("run_id") != b["stock"].get("run_id")
    result["stock"]["sample_symbols_changed"] = set(a["stock"].get("symbols") or ()) != set(
        b["stock"].get("symbols") or ())
    result["stock"]["sample_interval_changed"] = (
        a["stock"].get("interval_seconds") != b["stock"].get("interval_seconds"))
    result["stock_csv"] = reconcile_stock(directory, day, lower_batch=stock_lower,
                                          upper_batch=right.get("stock_completed_batch_id", 0))
    return result


def bars_sufficient(window, run):
    bars = window.get("ctp_bars")
    if not bars:
        return False
    storage = bars["storage"]
    count = storage.get("window_rows", 0)
    return (storage["status"] == "read" and count > 0 and storage["runs"] == {run: count}
            and count == bars["after"][0] - bars["before"][0]
            and not storage["unexpected_rows"] and not storage["outside_session_rows"]
            and not storage["future_event_rows"]
            and all(bars["products"][product].get("bar_count", 0) > 0 for product in INDEX_PRODUCTS))


def stock_storage_matches(window, symbols):
    evidence = window["stock"]
    rows = evidence["symbols"]
    return (evidence["status"] == "read" and evidence["watermarks_available"]
            and not evidence["cross_run"] and not evidence["cross_symbols"]
            and window["stock_csv"]["status"] == "matched" and set(rows) == set(symbols)
            and sum(row["new_rows"] for row in rows.values()) == evidence["quote_rows_delta"])


def closing_stock_evidence(directory, day, last, tail):
    marks = last["watermarks"]
    lower = marks.get("stock_completed_batch_id", 0)
    upper = marks.get("batches", EMPTY_WATERMARK)[1] or 0
    if tail is None or lower >= upper:
        return None
    # A later reservation must never enter the closed window's request cohort.
    cutoff = last["observed_us"] + STOCK_TIMEOUT
    evidence = status.stock_evidence(
        directory / "stock-data", day, 0, until=cutoff, lower_batch=lower, upper_batch=upper,
        upper_completed_batch=tail["watermarks"].get("stock_completed_batch_id", 0),
        lower_quote=marks.get("stock", (0, 0))[1] or 0,
        upper_quote=tail["watermarks"].get("stock", (0, 0))[1] or 0, current=tail["stock"], timeline=True)
    completed = [batch["id"] for batch in evidence.get("timeline", [])
                 if batch["outcome"] not in ("reserved", "interrupted")]
    evidence["csv"] = (reconcile_stock(directory, day, lower_batch=lower, upper_batch=max(completed))
                       if completed else {"status": "no_completed_batch"})
    return evidence


def summarize(directory, day, samples, event_window, project_events, *, stock_tail=None):
    pairs = list(zip(samples, samples[1:]))
    stable_ctp = stable(samples, "collector") and all(ctp_delta(a, b) is not None for a, b in pairs)
    stable_stock = stable(samples, "stock")
    windows = [interval_evidence(directory, day, a, b, event_window, stable_ctp) for a, b in pairs]
    connected = all(row["ctp"]["heartbeat_current"] and row["ctp"]["connected"] and row["ctp"]["logged_in"]
                    for row in samples)
    subscribed = all(row["ctp"]["subscription_state"] == "complete" for row in samples)
    callbacks = stable_ctp and all(
        all(group["accepted"] > 0 for group in window["ctp_delta"]["products"].values()) for window in windows)
    start, end = samples[0]["observed_us"], samples[-1]["observed_us"]
    elapsed = end - start
    in_session = event_window is not None and event_window[0] <= start < end < event_window[1]
    scope_ok = project_events == [] and in_session and elapsed >= 600_000_000
    uninterrupted = stable_ctp and all(
        not any(window["ctp_delta"]["counters"][key] for key in ("connections", "disconnections"))
        for window in windows)
    increments = {key: sum(window["ctp_delta"]["counters"][key] for window in windows)
                  for key in sorted(CURRENT_COUNTERS)} if stable_ctp else {}
    ctp_rows = [row for window in windows
                for row in window.get("ctp_bars", {}).get("storage", {}).pop("timeline", [])]
    ctp_result, ctp_availability = ctp_timeline(ctp_rows, samples, event_window, increments)
    if not (stable_ctp and all(bars_sufficient(window, samples[0]["ctp"]["run_id"]) for window in windows)):
        ctp_result["failure_reasons"].append("market_storage_or_identity")
    bars = not ctp_result["failure_reasons"]
    ctp_live = scope_ok and connected and subscribed and callbacks and bars and uninterrupted
    ctp_result["failure_reasons"].extend(reason for passed, reason in (
        (scope_ok, "window_or_container_lifecycle"), (connected, "connection_or_login"),
        (subscribed, "subscription_incomplete"), (callbacks, "missing_product_callbacks"),
        (uninterrupted, "connection_changed")) if not passed)

    tail = closing_stock_evidence(directory, day, samples[-1], stock_tail)
    batches = {}
    for evidence in [*(window["stock"] for window in windows), tail or {}]:
        for batch in evidence.pop("timeline", []):
            batch_id = batch["id"]
            batch["reserved"] |= batches.get(batch_id, {}).get("reserved", False)
            batch["reserved"] &= start <= batch["requested_ms"] * 1000 <= end
            batches[batch_id] = batch
    closing = (stock_tail or samples[-1])["stock"]
    stock_result, stock_availability = stock_timeline(
        [batches[batch_id] for batch_id in sorted(batches)], samples, closing)
    stock_checks = (
        (scope_ok, "window_or_container_lifecycle"),
        (stable_stock and (stock_tail is None or
                          identity(stock_tail, "stock") == identity(samples[-1], "stock")), "stock_identity"),
        (all(row["stock"].get("credentials_configured") is True for row in samples), "credentials_missing"),
        (all(stock_storage_matches(window, samples[0]["stock"].get("symbols") or [])
             for window in windows), "stock_storage_or_csv"),
        (tail is None or (tail["status"] == "read" and not tail["cross_run"] and not tail["cross_symbols"]
                          and not stock_tail["watermarks"].get("stock_watermark_unavailable")
                          and tail["csv"]["status"] in ("matched", "no_completed_batch")), "tail_storage_or_csv"),
    )
    stock_result["failure_reasons"].extend(reason for passed, reason in stock_checks if not passed)
    stock_live = not stock_result["failure_reasons"]
    joint = overlap(ctp_availability, stock_availability, samples)
    joint["failure_reasons"].extend(reason for passed, reason in
                                    ((ctp_live, "ctp_continuity"), (stock_live, "stock_continuity")) if not passed)
    return {"stable_ctp_identity": stable_ctp, "stable_stock_identity": stable_stock, "ctp_increment": increments,
            "ctp_connected_and_logged_in": connected, "ctp_subscription_complete": subscribed,
            "ctp_callbacks_continuous": callbacks, "ctp_bar_commits_continuous": bars,
            "ctp_connection_uninterrupted": uninterrupted, "ctp_evidence_sufficient": ctp_live,
            "stock_evidence_sufficient": stock_live, "dual_source_continuity_verified": not joint["failure_reasons"],
            "ctp_continuity": ctp_result, "stock_continuity": stock_result, "stock_tail": tail,
            "dual_source_overlap": joint,
            "elapsed_us": elapsed, "continuous_session": in_session, "project_lifecycle_events": project_events,
            "windows": windows}


def session_window(day, start, finish):
    if any(point.strftime("%Y%m%d") != day or session_state(point) != "continuous"
           for point in (start, finish)):
        return None
    # Both points must be in the same A-share segment.
    if (start.hour < 12) != (finish.hour < 12):
        return None
    stocks_open = start.replace(hour=9 if start.hour < 12 else 13,
                               minute=30 if start.hour < 12 else 0, second=0, microsecond=0)
    stocks_close = start.replace(hour=11 if start.hour < 12 else 14,
                                minute=30 if start.hour < 12 else 57, second=0, microsecond=0)
    markets = [row for row in sessions(start, "CFFEX")["markets"] if row["product"] in INDEX_PRODUCTS]
    if len(markets) != len(INDEX_PRODUCTS) or any(
            not row["is_continuous"] or row["trading_day"] != day for row in markets):
        return None
    lower = max(stocks_open, *(status.datetime.fromisoformat(row["current_session"]["start"]) for row in markets))
    upper = min(stocks_close, *(status.datetime.fromisoformat(row["current_session"]["end"]) for row in markets))
    if not lower + timedelta(seconds=30) <= start <= finish < upper - timedelta(seconds=30):
        return None
    return int(lower.timestamp() * 1_000_000), int(upper.timestamp() * 1_000_000)


def project_inventory(project):
    return docker("ps", "--no-trunc", "-q", "--filter", f"label=com.docker.compose.project={project}").split()


@contextmanager
def watch_project(project, start_us):
    actions = ("create", "start", "restart", "die", "destroy", "stop", "oom", "pause", "unpause", "kill")
    filters = [argument for action in actions for argument in ("--filter", f"event={action}")]
    with tempfile.TemporaryFile(mode="w+t") as output, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(("docker", "events", "--since", docker_time(start_us),
                               "--filter", f"label=com.docker.compose.project={project}",
                               "--filter", "type=container", *filters, "--format", "{{json .}}"),
                              stdout=output, stderr=errors, text=True) as watcher:
            events = []
            try:
                yield events
            finally:
                if watcher.poll() is None:
                    watcher.terminate()
                else:
                    events.append({"action": "docker_event_watch_unavailable"})
                try:
                    watcher.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    watcher.kill()
                    watcher.wait()
                    events.append({"action": "docker_event_watch_timeout"})
                output.seek(0)
                for line in output:
                    item = json.loads(line)
                    events.append({"action": item["Action"], "id": item["Actor"]["ID"], "time_ns": item["timeNano"]})


def docker_time(stamp):
    return status.datetime.fromtimestamp(stamp / 1_000_000, status.SHANGHAI).isoformat(timespec="microseconds")


def resources(directory, day, cid, previous):
    stamp = time.time_ns() // 1000
    row = json.loads(docker("stats", "--no-stream", "--format", "{{json .}}", cid))
    memory = row["MemUsage"].split(" / ")[0].strip()
    mem = re.fullmatch(r"([0-9.]+)\s*(B|KiB|MiB|GiB|TiB)", memory)
    files = [directory / sub / (name + suffix)
             for sub, name in (("data", day + ".sqlite"), ("data", "collector-runtime.sqlite"),
                               ("stock-data", day + ".sqlite"))
             for suffix in ("", "-wal", "-shm", "-journal")]
    logs = None
    if previous is not None:
        data = subprocess.check_output(("docker", "logs", "--since", docker_time(previous),
                                        "--until", docker_time(stamp), cid),
                                       stderr=subprocess.STDOUT, timeout=20)
        logs = len(data)
    return {"time_us": stamp, "cpu_percent": float(row["CPUPerc"].rstrip("%")),
            "memory_bytes": round(float(mem[1]) * 1024 ** ("B", "KiB", "MiB", "GiB", "TiB").index(mem[2]))
            if mem else None, "sqlite_bytes": sum(status.size(path) for path in files), "log_bytes": logs}


def resource_summary(rows):
    def aggregate(values):
        if not values or any(value is None for value in values):
            return None
        ordered = sorted(values)
        return {"median": statistics.median(ordered), "p95": ordered[ceil(.95 * len(ordered)) - 1],
                "max": max(ordered), "samples": len(ordered)}

    sizes = [row["sqlite_bytes"] for row in rows]
    logs = [row["log_bytes"] for row in rows[1:]]
    return {"cpu_percent": aggregate([row["cpu_percent"] for row in rows]),
            "memory_bytes": aggregate([row["memory_bytes"] for row in rows]),
            "sqlite_bytes": aggregate(sizes),
            "sqlite_growth_bytes": aggregate([b - a for a, b in zip(sizes, sizes[1:])]),
            "sqlite_net_growth_bytes": sizes[-1] - sizes[0],
            "log_output_growth_bytes": aggregate(logs), "log_output_total_bytes": sum(logs),
            "log_measurement": "Docker stdout/stderr output bytes returned by interval, independent of disk rotation"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("day")
    parser.add_argument("container")
    parser.add_argument("--seconds", type=int, choices=(600, 900), default=900)
    options = parser.parse_args()
    status.parse_day(options.day)
    now = status.datetime.now(status.SHANGHAI)
    window = session_window(options.day, now, now + timedelta(seconds=options.seconds + 20))
    if window is None:
        print(json.dumps({"status": "PENDING_TRADING_WINDOW", "day": options.day}))
        return 2
    cid, *_, project, service = docker("inspect", "--format", IDENTITY_FORMAT, options.container).split()
    if service != "monitor" or project_inventory(project) != [cid]:
        parser.error("expected one running monitor container in the deployment project")
    samples, metrics = [], []
    stock_tail = None
    with watch_project(project, time.time_ns() // 1000) as events:
        start = time.monotonic()
        offsets = sorted(set(range(0, options.seconds + 1, 30)) | {options.seconds // 2})
        for offset in offsets:
            time.sleep(max(0, start + offset - time.monotonic()))
            if offset in (0, options.seconds // 2, options.seconds):
                row = sample(options.directory, options.day, cid)
                row["project_containers"] = project_inventory(project)
                samples.append(row)
                print(json.dumps({"sample": row}, ensure_ascii=False), flush=True)
                if offset == 0:
                    start = time.monotonic()
            if offset % 30 == 0:
                metric = resources(options.directory, options.day, cid, metrics[-1]["time_us"] if metrics else None)
                metrics.append(metric)
                print(json.dumps({"resources": metric}), flush=True)
        marks = samples[-1]["watermarks"]
        if (marks.get("batches", EMPTY_WATERMARK)[1] or 0) > marks.get("stock_completed_batch_id", 0):
            time.sleep(max(0, (samples[-1]["observed_us"] + STOCK_TIMEOUT - time.time_ns() // 1000) / 1_000_000))
            stock_tail = sample(options.directory, options.day, cid)
            stock_tail["project_containers"] = project_inventory(project)
            print(json.dumps({"stock_tail_sample": stock_tail}, ensure_ascii=False), flush=True)
    if any(row["project_containers"] != [cid] for row in [*samples, *([stock_tail] if stock_tail else [])]):
        events.append({"action": "project_inventory_mismatch"})
    result = summarize(options.directory, options.day, samples, window, events, stock_tail=stock_tail)
    result.update(resource_summary=resource_summary(metrics))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["dual_source_continuity_verified"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
