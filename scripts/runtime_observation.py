"""Host entry point for WP09A observation and daily quality reports."""
import argparse
from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

from data_provider.market_calendar import ZONE, parse_day
from scripts.observation_audit import (
    BAR, GRACE, MINUTE, SECOND, at, calendar_day, clip, continuous, ctp_report, fraction,
    interval_intersection, merged, runtime_report, stamp, stock_periods, stock_report, us)
from scripts.observation_host import lock, observe, read_records, resource_report, schedule

DEFAULT_CONFIG = Path.home() / ".local/state/derivatives-monitor/observation/config.json"


def read_config(path):
    config = json.loads(path.read_text())
    for key in ("deployment_root", "state"):
        config[key] = Path(config[key]).resolve()
    if config["state"] == config["deployment_root"] or config["deployment_root"] in config["state"].parents:
        raise ValueError("observation output overlaps with formal deployment")
    if not 7 <= config["interval_seconds"] <= 7200 or len(set(config["symbols"])) != 5:
        raise ValueError("observation requires the configured five-symbol scope")
    return config


def evidence_for(config, day, cutoff):
    base = config["state"] / "observations" / day.strftime("%Y%m%d")
    paths = [base / "samples.jsonl", base / "events.jsonl"]
    samples = [row for row in read_records(paths[0])
               if row.get("captured_through_us", row["observed_us"]) <= cutoff]
    events = [row for row in read_records(paths[1]) if row.get("at_us", row.get("end_us", 0)) <= cutoff]
    return samples, events, sum(len(json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode()) + 1
                                for row in (*samples, *events))


def quality_results(calendar, ctp, stock, dual, runtime, events, elapsed):
    if calendar["ctp"] == "UNKNOWN" or calendar["stock"] == "calendar_unknown":
        return "UNKNOWN", ["trading_calendar_unavailable"]
    if calendar["ctp"] == "CLOSED" and calendar["stock"] != "continuous":
        return "PASS", ["scheduled_non_trading_day"]
    if not elapsed or not runtime.get("snapshots") or any(
            report["status"] != "read" for report in (ctp, stock, runtime)):
        return "UNKNOWN", ["insufficient_source_or_elapsed_session_evidence"]
    fail, warn = [], []
    for product, item in ctp["products"].items():
        buckets = item["buckets"]
        if buckets["ratio"] is None:
            continue
        if buckets["numerator"] == 0 or (product in ("IF", "IH", "IC", "IM") and buckets["ratio"] < .9):
            fail.append(product + "_product_bucket_coverage")
        elif buckets["numerator"] < buckets["denominator"]:
            warn.append(product + "_product_bucket_gaps")
        if any(contract["maximum_missing_us"] for contract in item["futures_contracts"].values()):
            warn.append(product + "_futures_contract_gaps")
        if item["counts"]["invalid_bar_time"]:
            fail.append(product + "_invalid_bar_time")
        if item["counts"]["partial_bars"] or item["counts"]["invalid_last_price_callbacks"]:
            warn.append(product + "_partial_or_invalid_price")
        if item["published_missing_from_targets"] or item["targets_absent_from_publication"]:
            warn.append(product + "_listing_target_mismatch")
        if item["subscribed_contracts"] is None:
            warn.append(product + "_historical_subscription_evidence_unavailable")
    if ctp["maximum_commit_gap_us"] is not None and ctp["maximum_commit_gap_us"] > 3 * BAR:
        fail.append("ctp_commit_gap")
    for window in stock.get("both_source_continuity_inputs", ()):
        if window["expected_requests"]:
            fail.extend("stock_" + reason for reason in window["failure_reasons"])
    if stock["csv"]["status"] == "mismatch":
        fail.append("stock_csv_mismatch")
    elif stock["csv"]["status"] != "matched":
        warn.append("stock_csv_unavailable")
    if not stock["stable_symbol_scope"] or len(stock["runs"]) != 1 or len(ctp["runs"]) != 1:
        warn.append("unstable_or_unobserved_run_or_symbol_scope")
    five = stock["five_valid_batches"]
    if five["denominator"] and five["numerator"] == 0:
        fail.append("stock_five_symbol_cross_section_empty")
    elif five["ratio"] is None or five["ratio"] < 1:
        warn.append("stock_five_symbol_cross_section_partial")
    if dual["source_level"]["ratio"] is not None and dual["source_level"]["ratio"] < .8:
        fail.append("dual_source_overlap_below_contract_floor")
    if stock.get("expected_requests") and any(
            not segment["source_level_us"] or segment["maximum_source_level_gap_us"] > 128 * SECOND
            for segment in dual["segments"] if segment["end_us"] - segment["start_us"] >= 128 * SECOND):
        fail.append("dual_source_continuity_gap")
    if any(event["kind"] in ("sampling_gap", "clock_regressed") for event in events):
        warn.append("observer_sampling_gap")
    if runtime["events"]:
        warn.append("runtime_state_changes_or_history_gaps")
    return ("FAIL" if fail else "WARN" if warn else "PASS"), sorted(set(fail + warn))


def union_overlap(windows, ctp_availability, stock_availability, cross_availability, ctp, stock):
    duration = sum(b - a for a, b in windows)
    totals = Counter()
    segments = []
    for a, b in windows:
        left, right, all_five = (merged(intervals, a, b) for intervals in
                                 (ctp_availability, stock_availability, cross_availability))
        common = list(interval_intersection(left, right))
        cross = list(interval_intersection(left, all_five))
        edges = [a, *(edge for pair in common for edge in pair), b]
        row = {"start_us": a, "end_us": b, "ctp_us": sum(y - x for x, y in left),
               "stock_us": sum(y - x for x, y in right), "source_level_us": sum(y - x for x, y in common),
               "five_symbols_us": sum(y - x for x, y in cross),
               "maximum_source_level_gap_us": max(y - x for x, y in zip(edges[::2], edges[1::2]))}
        segments.append(row)
        totals.update({key: row[key] for key in ("ctp_us", "stock_us", "source_level_us", "five_symbols_us")})
    readable = ctp["status"] == stock["status"] == "read"
    return {
        "ctp": fraction(totals["ctp_us"] if ctp["status"] == "read" else None, duration,
                        "shared continuous microseconds"),
        "stock": fraction(totals["stock_us"] if stock["status"] == "read" else None, duration,
                          "shared continuous microseconds"),
        "source_level": fraction(totals["source_level_us"] if readable else None, duration,
                                 "CTP and advancing valid stock source over shared continuous microseconds"),
        "five_symbols": fraction(totals["five_symbols_us"] if readable else None, duration,
                                 "CTP and five individually fresh stocks over shared continuous microseconds"),
        "segments": segments if readable else [],
    }


def live_recompute(root, day, path):
    from scripts.sample_live import session_window, summarize

    rows = list(read_records(path))
    samples = [row["sample"] for row in rows if "sample" in row]
    if len(samples) < 3 or "project_lifecycle_events" not in rows[-1]:
        return {"status": "UNKNOWN", "reason": "missing_m1_window_evidence"}
    start, end = (samples[i]["observed_us"] for i in (0, -1))
    event_window = session_window(day, datetime.fromisoformat(stamp(start)), datetime.fromisoformat(stamp(end)))
    if event_window is None:
        return {"status": "UNKNOWN", "reason": "invalid_m1_window"}
    result = summarize(root, day, samples, event_window, rows[-1]["project_lifecycle_events"])
    joint = result["dual_source_overlap"]
    return {
        "status": "PASS" if result["dual_source_continuity_verified"] else "FAIL",
        "start": stamp(start), "end": stamp(end),
        "overlap": fraction(joint["overlap_us"], result["elapsed_us"],
                            "existing live contract, window-local samples and persisted commits"),
        "maximum_gap_us": joint["maximum_overlap_gap_us"], "failure_reasons": joint["failure_reasons"],
        "source_sample_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "ctp_run_id": samples[0]["ctp"]["run_id"], "stock_run_id": samples[0]["stock"]["run_id"],
    }


def make_report(config, day, cutoff, *, start=None, end=None, ctp_run=None, stock_run=None,
                as_of=(), live_samples=None):
    calendar = calendar_day(day)
    midnight, next_midnight = at(day, 0), at(day + timedelta(days=1), 0)
    windowed = start is not None or end is not None
    left = midnight if start is None else start
    right = min(cutoff, next_midnight if end is None else end)
    if not midnight <= left <= right <= next_midnight:
        raise ValueError("audit window must fall within the requested date and cutoff")
    root = config["deployment_root"]
    samples, events, evidence_bytes = evidence_for(config, day, cutoff)
    samples_in_window = [row for row in samples if left <= row["observed_us"] <= right]
    if any(not left <= point <= right for point in as_of):
        raise ValueError("as-of points must be within the requested window")
    active = clip(continuous(calendar, "IF"), left, min(right, cutoff - GRACE))
    runtime = runtime_report(root / "data", left, right, cutoff, samples_in_window, ctp_run, active)
    ctp, ctp_availability = ctp_report(root / "data", day, calendar, left, right, cutoff,
                                       ctp_run, samples_in_window, windowed)
    stock_windows = stock_periods(day, calendar)
    stock, stock_availability, stock_cross = stock_report(
        root / "stock-data", day, stock_windows, left, right, cutoff, stock_run,
        as_of, config["symbols"], config["interval_seconds"])
    shared = list(interval_intersection(clip(continuous(calendar, "IF"), left, right),
                                        clip(stock_windows, left, right)))
    dual = union_overlap(shared, ctp_availability, stock_availability, stock_cross, ctp, stock)
    fully_elapsed = (calendar["ctp"] == "OPEN" and calendar["stock"] == "continuous"
                     and left <= at(day, 9, 30) and right >= at(day, 15)
                     and cutoff >= at(day, 15) + GRACE)
    required_slots = {slot for slot in range(at(day, 9, 15), at(day, 15, 40) + MINUTE, MINUTE)
                      if schedule(datetime.fromisoformat(stamp(slot)), calendar)[3]}
    sample_slots = {row["slot_us"] for row in samples_in_window if row["outcome"] == "success"}
    missing = sorted(required_slots - sample_slots)
    elapsed_required = {slot for slot in required_slots if left <= slot < right}
    versions = sorted({row["container"]["revision"] for row in samples_in_window
                       if row["container"].get("revision")})
    identities = {tuple(row["container"].get(key) for key in ("id", "image_sha", "started", "restart_count"))
                  for row in samples_in_window if row["container"].get("id")}
    sources = {name: sorted({source["run_id"] for row in samples_in_window
                             if (source := row.get(name)) and source.get("run_id")})
               for name in ("ctp", "stock")}
    outcome, issues = quality_results(calendar, ctp, stock, dual, runtime, events, bool(shared))
    if bool(shared) and elapsed_required - sample_slots:
        issues.append("observer_evidence_incomplete")
        if outcome == "PASS":
            outcome = "WARN"
    complete = (fully_elapsed and cutoff >= at(day, 16) and not missing and len(versions) == 1
                and len(identities) == 1 and len(ctp["runs"]) == len(stock["runs"]) == 1
                and len(sources["ctp"]) == len(sources["stock"]) == 1
                and outcome in ("PASS", "WARN") and config["image_sha"] in {item[1] for item in identities}
                and runtime.get("continuous_history_coverage", {}).get("ratio") == 1
                and all(report["status"] == "read" for report in (ctp, stock, runtime)))
    result = {"schema": 1, "observer_revision": config["revision"], "date": day.strftime("%Y%m%d"),
              "timezone": "Asia/Shanghai", "window_start": stamp(left), "window_end": stamp(right),
              "sampled_observer_revisions": sorted({row["observer_revision"] for row in samples_in_window}),
              "cutoff": stamp(cutoff), "cutoff_us": cutoff, "ctp_run_filter": ctp_run,
              "stock_run_filter": stock_run, "calendar": calendar, "full_trading_session_elapsed": fully_elapsed,
              "complete_observation_day": complete, "collection_revisions": versions,
              "container_identities": sorted(identities), "observed_source_runs": sources,
              "observation_slots": fraction(len(elapsed_required & sample_slots), len(elapsed_required),
                                            "successful host samples at scheduled slots"),
              "missing_elapsed_observation_slots_us": sorted(elapsed_required - sample_slots),
              "observation_outcomes": dict(Counter(row["outcome"] for row in samples_in_window)),
              "intentional_non_due_slots": sum(
                  not schedule(datetime.fromisoformat(stamp(slot)), calendar)[3]
                  for slot in range((left + MINUTE - 1) // MINUTE * MINUTE, right, MINUTE)),
              "last_observation": {key: samples_in_window[-1].get(key) for key in
                                   ("observed_us", "outcome", "container", "watermarks", "active_errors")}
              if samples_in_window else None,
              "events": events, "ctp": ctp, "stock": stock, "runtime": runtime, "dual": dual,
              "resources": resource_report(samples_in_window, evidence_bytes), "quality": outcome,
              "manual_review": sorted(set(issues))}
    if live_samples:
        result["m1_timed_recompute"] = live_recompute(root, result["date"], live_samples)
    return result


def fmt(ratio):
    value = ratio["ratio"]
    suffix = f" ({value:.2%})" if value is not None else ""
    n = ratio["numerator"] if ratio["numerator"] is not None else "UNKNOWN"
    return f"{n}/{ratio['denominator']}{suffix}"


def render_day(report):
    ctp, stock, dual, runtime, resources = (report[k] for k in ("ctp", "stock", "dual", "runtime", "resources"))
    heading = (f"## {report['date']} · {report['quality']}\n\n"
               f"窗口 {report['window_start']} 至 {report['window_end']}。截止 {report['cutoff']}。"
               f"完整交易时段 {report['full_trading_session_elapsed']}，完整观察日 {report['complete_observation_day']}。\n\n")
    identity = (f"- 观察器 `{report['observer_revision']}`。正式采集版本 "
                f"`{', '.join(report['collection_revisions']) or 'UNKNOWN'}`。\n"
                f"- CTP Run `{', '.join(ctp['runs']) or 'UNKNOWN'}`。股票 Run "
                f"`{', '.join(stock['runs']) or 'UNKNOWN'}`。\n"
                f"- CTP 水位 `{ctp['watermark']}`，股票水位 `{stock['watermark']}`，"
                f"Runtime 水位 `{runtime.get('snapshot_watermark_us')}`。\n"
                f"- 调度样本 {fmt(report['observation_slots'])}。状态或恢复事件 {len(report['events'])} 条。\n\n")
    table = ["| 品种 | 有效连续 Bar | 15 秒桶 | 官方公布 | 目标 | 订阅 | 有效 Bar 合约 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for product, group in ctp["products"].items():
        table.append(f"| {product} | {group['counts']['continuous_valid_bars']} | {fmt(group['buckets'])} | "
                     f"{group['listing']['published']} | {group['target_contracts']} | "
                     f"{group['subscribed_contracts']} | {group['continuous_valid_bar_contracts']} |")
    summary = [f"- CTP 交易阶段计数 `{ctp['phases']}`。最长提交间隔 `{ctp['maximum_commit_gap_us']}` µs。",
               f"- Runtime {runtime['status']}，{runtime.get('snapshots', 0)} 个整体快照，"
               f"{len(runtime['events'])} 条状态变化或空洞。"]
    for product in ("IF", "IH", "IC", "IM"):
        absent = [(code, val["maximum_missing_us"] // SECOND)
                  for code, val in ctp["products"][product]["futures_contracts"].items() if val["maximum_missing_us"]]
        if absent:
            summary.append(f"- {product} 期货有缺桶的合约及最长缺口秒数 `{absent}`。")
    for product in ("IO", "HO", "MO"):
        months = ctp["products"][product]["option_months"]
        if months:
            summary.append(f"- {product} 期权分月观察合约数及 C/P 配对 `" + ", ".join(
                f"{month} {fmt(row['observed_contracts'])} C/P {row['observed_cp_pairs']}/"
                f"{row['published_or_target_cp_pairs']}" for month, row in months.items()) + "`。")
    if stock["status"] == "read":
        for key, label in (("reservation", "预约率"), ("confirmation", "确认率"), ("http_success", "HTTP 成功率"),
                           ("five_valid_batches", "五标的同批有效率"), ("five_source_minutes", "来源自然分钟齐全率"),
                           ("strict_as_of", "严格 as-of 齐全率")):
            summary.append(f"- 股票{label} {fmt(stock[key])}，{stock[key]['basis']}。")
        summary.append(f"- 股票有效观测 {stock['valid_observations']}，原始响应行 {stock['raw_response_rows']}，"
                       f"CSV 对账为 {stock['csv']['status']}。")
    else:
        summary.append(f"- 股票证据 {stock['status']}。")
    summary.extend((f"- 双源同时可用 {fmt(dual['source_level'])}，五标的同时可用 {fmt(dual['five_symbols'])}。"
                    "分母均为两源连续交易交集的微秒数。",
                    f"- 资源样本 {resources['samples']} 个，数据库和 sidecar 增量 `{resources['file_growth_bytes']}` B，"
                    f"Block IO 等计数增量 `{resources['docker_counters_delta_bytes']}` B，"
                    f"观察证据 {resources['observation_evidence_bytes']} B。",
                    f"- 人工检查项 {'、'.join(report['manual_review']) or '无'}。"))
    if timed := report.get("m1_timed_recompute"):
        summary.append(f"- M1 定时窗复算 {timed['status']}，"
                       f"{fmt(timed['overlap']) if timed.get('overlap') else 'UNKNOWN'}。")
    return heading + identity + "\n".join(table) + "\n\n" + "\n".join(summary) + "\n"


def write_atomic(path, contents):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        stream.write(contents)
        temp = Path(stream.name)
    os.replace(temp, path)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def persist_report(output, report, markdown):
    # Bind revision identity to both inputs and audit output. The manifest/JSON is written last.
    data = encode(report)
    digest = hashlib.sha256(data.encode()).hexdigest()
    revision = output / "revisions" / digest
    paths = (revision.with_suffix(".json"), revision.with_suffix(".md"))
    if not all(path.exists() for path in paths):
        write_atomic(paths[1], markdown)
        write_atomic(paths[0], data)
    return digest


def publish_day(state, report, stage):
    output = state / "reports" / report["date"]
    markdown = render_day(report)
    with lock(state, ".publish-lock"):
        digest = persist_report(output, report, markdown)
        stage_path = output / (stage + ".json")
        previous = read_pointer(stage_path)
        other = read_pointer(output / "close.json") if stage == "review" else None
        parent = other if other else previous
        if previous and previous["revision"] == digest:
            return digest
        if parent:
            old = json.loads((output / "revisions" / (parent["revision"] + ".json")).read_text())
            changes = {"before": parent["revision"], "ctp_watermark_before": old["ctp"]["watermark"],
                       "ctp_watermark_after": report["ctp"]["watermark"], "stock_watermark_before": old["stock"]["watermark"],
                       "stock_watermark_after": report["stock"]["watermark"],
                       "phase_counts_before": old["ctp"]["phases"], "phase_counts_after": report["ctp"]["phases"]}
        else:
            changes = None
        write_atomic(output / (stage + ".md"), markdown + (f"\n修订对照 `{changes}`。\n" if changes else ""))
        write_atomic(stage_path, encode({"revision": digest, "cutoff": report["cutoff"], "changes": changes}))
    return digest


def read_pointer(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def partial_projection(report):
    """Scale observed day-file footprints by elapsed exchange time, excluding sidecars."""
    resources = report["resources"]
    last = resources["last_us"]
    if last is None:
        return None
    day = parse_day(report["date"])
    calendar = report["calendar"]
    footprints = resources["file_latest_bytes"]
    estimates = {}
    for key, periods in (("market", continuous(calendar, "IF")), ("stock", stock_periods(day, calendar))):
        full = sum(b - a for a, b in periods)
        elapsed = sum(b - a for a, b in clip(periods, at(day, 0), last))
        measured = footprints.get(key)
        # Less than half an hour is too sensitive to SQLite allocation and pre-open writes.
        if elapsed < 30 * MINUTE or not measured:
            return None
        estimates[key] = {"observed_bytes": measured, "elapsed_active_us": elapsed, "full_active_us": full,
                          "projected_day_file_bytes": (measured * full + elapsed - 1) // elapsed}
    return {
        "date": report["date"], "files": estimates,
        "projected_retained_day_files_bytes": sum(row["projected_day_file_bytes"] for row in estimates.values()),
        "excluded_from_partial_projection": ["runtime_growth", "observer_evidence_growth", "docker_log_occupancy"],
    }


def summaries(config, first, last, cutoff):
    days, longest, streak, stable = [], 0, 0, None
    day = first
    while day <= last:
        report = make_report(config, day, cutoff)
        days.append(report)
        version = (report["collection_revisions"], report["container_identities"])
        if report["complete_observation_day"]:
            streak = (streak + 1) if stable == version else 1
            stable = version
            longest = max(longest, streak)
        elif report["calendar"]["ctp"] != "CLOSED" or report["calendar"]["stock"] != "closed":
            streak = 0
            stable = None
        day += timedelta(days=1)
    growth = [d["resources"]["retained_growth_bytes"] for d in days if d["complete_observation_day"]
              and d["resources"]["retained_growth_bytes"] is not None]
    partial = [projection for d in days if (projection := partial_projection(d))]
    basis = growth or [row["projected_retained_day_files_bytes"] for row in partial]
    rate = max(basis, default=None)
    peak = max((d["resources"]["temporary_file_peak_bytes"] or 0 for d in days), default=0)
    forecast = {str(n): {"projected_additional_retained_bytes": max(0, rate) * n,
                         "observed_temporary_peak_bytes": peak} if rate is not None else None
                for n in (1, 5, 10, 20)}
    forecasts = {
        "status": "estimated" if growth else "provisional_partial_day" if partial else "UNKNOWN",
        "complete_day_retained_growth_samples_bytes": growth,
        "partial_day_file_extrapolations": partial,
        "forecast": forecast,
        "basis": ("maximum measured complete-day net data + observation evidence growth" if growth else
                  "maximum partial-day market and stock SQLite footprint scaled by elapsed market time"),
        "docker_log_occupancy": "UNKNOWN" if not any(
            d["resources"]["docker_log_file_bytes"] for d in days) else "reported separately",
    }
    return {"schema": 1, "timezone": "Asia/Shanghai", "cutoff": stamp(cutoff),
            "complete_days": sum(day["complete_observation_day"] for day in days),
            "current_consecutive_complete_days": streak, "longest_consecutive_complete_days": longest,
            "capacity": forecasts, "days": days}


def auto(config, now):
    state, today = config["state"], now.date()
    scheduled = [(today - timedelta(days=1), "close", today - timedelta(days=1), 16, 0)]
    if us(now) >= at(today, 8, 40):
        scheduled.append((today - timedelta(days=1), "review", today, 8, 40))
    if us(now) >= at(today, 16):
        scheduled.append((today, "close", today, 16, 0))
    with lock(state, ".report-lock"):
        for day, stage, cutoff_day, hour, minute in scheduled:
            cutoff = at(cutoff_day, hour, minute)
            pointer = state / "reports" / day.strftime("%Y%m%d") / (stage + ".json")
            if pointer.exists() and stage == "close":
                continue
            report = make_report(config, day, cutoff)
            digest = publish_day(state, report, stage)
            print(f"{day} {stage} {report['quality']} {digest}", flush=True)


def parse_stamp(raw):
    value = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    if value.tzinfo is None:
        raise ValueError("time requires an explicit UTC offset")
    return us(value)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--require-read-only", action="store_true",
                        help="Require a read-only formal mount inside the systemd service")
    commands = parser.add_subparsers(dest="command", required=True)
    observe_args = commands.add_parser("observe")
    observe_args.add_argument("--force", action="store_true")
    commands.add_parser("auto")
    audit_args = commands.add_parser("audit")
    audit_args.add_argument("--date", type=parse_day, required=True)
    for option in ("cutoff", "window-start", "window-end", "as-of"):
        audit_args.add_argument("--" + option, type=parse_stamp, action="append" if option == "as-of" else "store")
    for option in ("ctp-run", "stock-run"):
        audit_args.add_argument("--" + option)
    audit_args.add_argument("--live-samples", type=Path)
    range_args = commands.add_parser("summary")
    range_args.add_argument("--from", dest="first", type=parse_day, required=True)
    range_args.add_argument("--to", dest="last", type=parse_day, required=True)
    range_args.add_argument("--cutoff", type=parse_stamp)
    for subparser in (audit_args, range_args):
        subparser.add_argument("--output", type=Path, help="Output stem. Creates .json and .md")
    args = parser.parse_args()
    try:
        config = read_config(args.config)
        if args.require_read_only:
            root = config["deployment_root"]
            if not all(os.statvfs(path).f_flag & os.ST_RDONLY
                       for path in (root, root / "data", root / "stock-data")):
                raise ValueError("formal data mounts are not read-only")
        now = datetime.now(ZONE)
        if args.command == "observe":
            if result := observe(config, now, force=args.force):
                print(json.dumps(result))
            return 0
        if args.command == "auto":
            auto(config, now)
            return 0
        cutoff = args.cutoff if args.cutoff is not None else us(now)
        if cutoff > us(now):
            parser.error("cutoff must not be in the future")
        if args.command == "audit":
            if any(value and not re.fullmatch("[0-9a-f]{32}", value) for value in (args.ctp_run, args.stock_run)):
                parser.error("Run ID must be 32 lowercase hex characters")
            report = make_report(config, args.date, cutoff,
                                 start=args.window_start, end=args.window_end, ctp_run=args.ctp_run,
                                 stock_run=args.stock_run, as_of=args.as_of or (), live_samples=args.live_samples)
            markdown = render_day(report)
            output = config["state"] / "manual" / args.date.strftime("%Y%m%d")
        else:
            if not args.first <= args.last <= datetime.fromisoformat(stamp(cutoff)).date():
                parser.error("range must be ordered and end by the cutoff date")
            report = summaries(config, args.first, args.last, cutoff)
            markdown = ("# WSL 跨日质量审计\n\n"
                        f"完整观察日 {report['complete_days']}，当前连续 {report['current_consecutive_complete_days']}，"
                        f"最长连续 {report['longest_consecutive_complete_days']}。\n\n"
                        f"容量估算 `{report['capacity']}`。\n\n" +
                        "\n".join(render_day(day) for day in report["days"]))
            output = config["state"] / "manual" / f"{args.first:%Y%m%d}-{args.last:%Y%m%d}"
        output = args.output or output
        root = config["deployment_root"]
        if output.resolve() == root or root in output.resolve().parents:
            parser.error("output must be outside the formal deployment")
        target_json, target_md = (Path(str(output) + suffix) for suffix in (".json", ".md"))
        write_atomic(target_md, markdown)
        write_atomic(target_json, encode(report))
        print(target_md)
        print(target_json)
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"observation: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
