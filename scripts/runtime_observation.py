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
from scripts.observation_identity import assess_identity
from scripts.observation_session import (
    LEGACY, ROOT as SESSION_ROOT, day_for, full_date, owns_date, require_writable,
    session_metadata, session_path)

REPORT_SCHEMA = 2
DEFAULT_CONFIG = SESSION_ROOT / "config.json"


def read_config(path):
    config = json.loads(path.read_text())
    for key in ("deployment_root", "state"):
        config[key] = Path(config[key]).resolve()
    if config["state"] == config["deployment_root"] or config["deployment_root"] in config["state"].parents:
        raise ValueError("observation output overlaps with formal deployment")
    if not 7 <= config["interval_seconds"] <= 7200 or len(set(config["symbols"])) != 5:
        raise ValueError("observation requires the configured five-symbol scope")
    meta = session_metadata(config["state"])
    if config.get("session_id") != (meta["id"] if meta and meta["id"] != LEGACY else None):
        raise ValueError("observation configuration and session do not match")
    if meta:
        if path.resolve() != config["state"] / "config.json":
            raise ValueError("registered sessions require their original configuration")
        config["session"] = meta
    return config


def report_scope(config, kind):
    scope = {"kind": kind, "project": config["project"], "service": config["service"],
             "image_sha": config["image_sha"], "collection_revision": config.get("collection_revision"),
             "symbols": sorted(config["symbols"]), "interval_seconds": config["interval_seconds"]}
    if "session_id" in config:
        scope["session_id"] = config["session_id"]
    return scope


def evidence_for(config, day, cutoff):
    base = config["state"] / "observations" / day.strftime("%Y%m%d")
    paths = [base / "samples.jsonl", base / "events.jsonl"]
    samples = [row for row in read_records(paths[0])
               if row.get("captured_through_us", row["observed_us"]) <= cutoff]
    events = [row for row in read_records(paths[1]) if row.get("at_us", row.get("end_us", 0)) <= cutoff]
    if "session_id" in config and any(row.get("session_id") != config["session_id"] for row in (*samples, *events)):
        raise ValueError("foreign evidence in observation session")
    return samples, events, sum(len(json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode()) + 1
                                for row in (*samples, *events))


def evidence_digest(samples, events):
    return hashlib.sha256(encode({"samples": samples, "events": events}).encode()).hexdigest()


def quality_results(calendar, ctp, stock, dual, runtime, events, elapsed, identity, listing_errors):
    if calendar["ctp"] == "UNKNOWN" or calendar["stock"] == "calendar_unknown":
        return "UNKNOWN", ["trading_calendar_unavailable"]
    if calendar["ctp"] == "CLOSED" and calendar["stock"] != "continuous":
        return "PASS", ["scheduled_non_trading_day"]
    fail = list(identity["conflicts"])
    warn = list(listing_errors)
    unknown = list(identity["missing"]) + identity["unverified"]
    for item in ctp["subscription_issues"]:
        (fail if item["severity"] == "FAIL" else warn).append(item["product"] + "_" + item["kind"])
    if runtime.get("active_session_unavailable_us"):
        fail.append("ctp_session_unavailable_in_trading")
    for item in runtime.get("active_subscription_failures", {}).values():
        (fail if item["recovered_us"] is None else warn).append("runtime_confirmed_subscription_failures")
    if not elapsed or not runtime.get("snapshots") or any(
            report["status"] != "read" for report in (ctp, stock, runtime)):
        unknown.append("insufficient_source_or_elapsed_session_evidence")
    for product, item in ctp["products"].items():
        listing = item["listing"]
        if listing["published"] is None:
            warn.append(product + "_listing_missing")
        elif listing["stale"] or listing["source_day"] != listing["requested_day"]:
            warn.append(product + "_listing_stale")
        if listing["source_error"]:
            warn.append(product + "_listing_source_failure")
        if listing["published"] is not None and (not listing["verified"] or listing["completeness"] == "partial"):
            warn.append(product + "_listing_unconfirmed")
        if item["published_missing_from_targets"]:
            (fail if listing["verified"] and not listing["stale"] else warn).append(
                product + "_published_target_omission")
        if item["targets_absent_from_publication"] or item["runtime_targets_outside_market_run"]:
            warn.append(product + "_listing_target_mismatch")
        if item["subscribed_contracts"] is None:
            warn.append(product + "_historical_subscription_evidence_unavailable")
    if stock.get("strict_as_of_context_status") == "unavailable":
        unknown.append("strict_as_of_context_unavailable")
    for product, item in ctp["products"].items():
        buckets = item["buckets"]
        if ctp["status"] != "read":
            continue
        if item["counts"]["invalid_bar_time"]:
            fail.append(product + "_invalid_bar_time")
        if buckets["ratio"] is None:
            continue
        if buckets["numerator"] == 0 or (product in ("IF", "IH", "IC", "IM") and buckets["ratio"] < .9):
            fail.append(product + "_product_bucket_coverage")
        elif buckets["numerator"] < buckets["denominator"]:
            warn.append(product + "_product_bucket_gaps")
        if any(contract["maximum_missing_us"] for contract in item["futures_contracts"].values()):
            warn.append(product + "_futures_contract_gaps")
        if item["counts"]["partial_bars"] or item["counts"]["invalid_last_price_callbacks"]:
            warn.append(product + "_partial_or_invalid_price")
    if ctp["status"] == "read" and (ctp["maximum_commit_gap_us"] or 0) > 3 * BAR:
        fail.append("ctp_commit_gap")
    for window in stock.get("both_source_continuity_inputs", ()):
        if window["expected_requests"]:
            fail.extend("stock_" + reason for reason in window["failure_reasons"])
    if stock["status"] == "read":
        if stock["csv"]["status"] == "mismatch":
            fail.append("stock_csv_mismatch")
        elif stock["csv"]["status"] != "matched":
            warn.append("stock_csv_unavailable")
        if not stock["stable_symbol_scope"]:
            warn.append("unstable_or_unobserved_symbol_scope")
        five = stock["five_valid_batches"]
        if five["denominator"] and five["numerator"] == 0:
            fail.append("stock_five_symbol_cross_section_empty")
        elif five["ratio"] is None or five["ratio"] < 1:
            warn.append("stock_five_symbol_cross_section_partial")
    if ctp["status"] == stock["status"] == "read":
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
    return ("FAIL" if fail else "UNKNOWN" if unknown else "WARN" if warn else "PASS"), sorted(set(fail + unknown + warn))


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


def required_observation_slots(day, calendar):
    return {slot for slot in range(at(day, 9, 15), at(day, 15, 40) + MINUTE, MINUTE)
            if schedule(datetime.fromisoformat(stamp(slot)), calendar)[3]}


def make_report(config, day, cutoff, *, start=None, end=None, ctp_run=None, stock_run=None,
                as_of=(), live_samples=None):
    calendar = calendar_day(day)
    midnight, next_midnight = at(day, 0), at(day + timedelta(days=1), 0)
    windowed = start is not None or end is not None
    left = midnight if start is None else start
    right = min(cutoff, next_midnight if end is None else end)
    if not midnight <= left <= right <= next_midnight:
        raise ValueError("audit window must fall within the requested date and cutoff")
    requested_left, requested_right = left, right
    meta = config.get("session")
    maintenance = bool(meta and not full_date(meta, day))
    if meta:
        if not owns_date(meta, day):
            raise ValueError("date is outside the observation session")
        left = max(left, meta["started_us"])
        right = min(right, meta["ended_us"] or right)
        if left > right:
            raise ValueError("audit window excludes the observation session")
    data_cutoff = min(cutoff, meta["ended_us"]) if meta and meta["ended_us"] is not None else cutoff
    root = config["deployment_root"]
    samples, events, evidence_bytes = evidence_for(config, day, data_cutoff)
    samples_in_window = [row for row in samples if left <= row["observed_us"] <= right]
    if any(not left <= point <= right for point in as_of):
        raise ValueError("as-of points must be within the requested window")
    active = clip(continuous(calendar, "IF"), left, min(right, data_cutoff - GRACE))
    ctp, ctp_availability = ctp_report(root / "data", day, calendar, left, right, data_cutoff,
                                       ctp_run, samples_in_window, windowed or maintenance)
    runtime = runtime_report(root / "data", left, right, data_cutoff, samples_in_window, ctp_run, active,
                             instrument_incidents=ctp["subscription_issues"])
    stock_windows = stock_periods(day, calendar)
    stock, stock_availability, stock_cross = stock_report(
        root / "stock-data", day, stock_windows, left, right, data_cutoff, stock_run,
        as_of, config["symbols"], config["interval_seconds"])
    shared = list(interval_intersection(clip(continuous(calendar, "IF"), left, right),
                                        clip(stock_windows, left, right)))
    dual = union_overlap(shared, ctp_availability, stock_availability, stock_cross, ctp, stock)
    fully_elapsed = (calendar["ctp"] == "OPEN" and calendar["stock"] == "continuous"
                     and left <= at(day, 9, 30) and right >= at(day, 15)
                     and cutoff >= at(day, 15) + GRACE)
    required_slots = required_observation_slots(day, calendar)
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
    identity_slots = elapsed_required
    identity = assess_identity(config, day, samples_in_window, ctp, stock, runtime, identity_slots)
    listing_errors = {}
    for row in samples_in_window:
        status = row.get("universe_status") or {}
        if status.get("error"):
            key = status.get("updated_us"), status["error"]
            error = listing_errors.setdefault(key, {"first_us": row["observed_us"], "error": status["error"],
                                                    "requested_days": status.get("requested_days"), "samples": 0})
            error["last_us"] = row["observed_us"]
            error["samples"] += 1
    outcome, issues = quality_results(
        calendar, ctp, stock, dual, runtime, events, bool(shared), identity,
        ["listing_source_refresh_failed"] if listing_errors else [])

    if bool(shared) and elapsed_required - sample_slots:
        issues.append("observer_evidence_incomplete")
        if outcome == "PASS":
            outcome = "WARN"
    result = {"schema": REPORT_SCHEMA, "observer_revision": config["revision"], "date": day.strftime("%Y%m%d"),
              "scope": report_scope(config, "window" if windowed or ctp_run or stock_run
                                    or as_of or live_samples else "daily"),
              "identity": identity, "listing_refresh_errors": list(listing_errors.values()),
              "host_evidence_sha256": evidence_digest(samples, events),
              "timezone": "Asia/Shanghai", "window_start": stamp(requested_left), "window_end": stamp(requested_right),
              "sampled_observer_revisions": sorted({row["observer_revision"] for row in samples_in_window}),
              "cutoff": stamp(cutoff), "cutoff_us": cutoff, "ctp_run_filter": ctp_run,
              "stock_run_filter": stock_run, "calendar": calendar, "full_trading_session_elapsed": fully_elapsed,
              "collection_revisions": versions,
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
    if maintenance:
        result["session_coverage"] = "maintenance"
        result["manual_review"] = sorted({*result["manual_review"], "observation_session_boundary"})
        if result["quality"] != "FAIL":
            result["quality"] = "UNKNOWN"
    result["complete_observation_day"] = complete_day(result)
    if result["quality"] == "PASS" and result["complete_observation_day"] and not persisted_progress(result):
        result["quality"] = "UNKNOWN"
        result["manual_review"] = sorted({*result["manual_review"], "source_watermark_unverified"})
    result["reliability_accepted"] = reliability_accepted(result)
    if live_samples:
        result["m1_timed_recompute"] = live_recompute(root, result["date"], live_samples)
    return result


def fmt(ratio):
    value = ratio["ratio"]
    suffix = f" ({value:.2%})" if value is not None else ""
    n = ratio["numerator"] if ratio["numerator"] is not None else "UNKNOWN"
    return f"{n}/{ratio['denominator']}{suffix}"


def known(value):
    return "UNKNOWN" if value is None else value


def observed_time(value, *, missing="UNKNOWN"):
    return missing if value is None else stamp(value)


def format_watermark(watermark):
    return {key: known(value) for key, value in watermark.items()} if watermark is not None else "UNKNOWN"


def render_day(report):
    ctp, stock, dual, runtime, resources = (report[k] for k in ("ctp", "stock", "dual", "runtime", "resources"))
    heading = (f"## {report['date']} · {report['quality']}\n\n"
               f"窗口 {report['window_start']} 至 {report['window_end']}。截止 {report['cutoff']}。"
               f"完整交易时段 {report['full_trading_session_elapsed']}，完整观察日 {report['complete_observation_day']}，"
               f"可靠性通过 {report['reliability_accepted']}。\n\n")
    identity = (f"- 观察器 `{report['observer_revision']}`。正式采集版本 "
                f"`{', '.join(report['collection_revisions']) or 'UNKNOWN'}`。\n"
                f"- CTP Run `{', '.join(ctp['runs']) or 'UNKNOWN'}`。股票 Run "
                f"`{', '.join(stock['runs']) or 'UNKNOWN'}`。\n"
                f"- CTP 水位 `{format_watermark(ctp['watermark'])}`，"
                f"股票水位 `{format_watermark(stock['watermark'])}`，"
                f"Runtime 水位 `{observed_time(runtime.get('snapshot_watermark_us'))}`。\n"
                f"- 调度样本 {fmt(report['observation_slots'])}。状态或恢复事件 {len(report['events'])} 条。\n\n")
    if session_id := report["scope"].get("session_id"):
        identity = f"- 观察批次 `{session_id}`。\n" + identity
    if report.get("session_coverage") == "maintenance":
        heading += "该日期包含部署维护边界，按部分观察日呈现。\n\n"
    table = ["| 品种 | 有效连续 Bar | 15 秒桶 | 官方公布 | 目标 | 订阅 | 有效 Bar 合约 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for product, group in ctp["products"].items():
        table.append(f"| {product} | {group['counts']['continuous_valid_bars']} | {fmt(group['buckets'])} | "
                     f"{known(group['listing']['published'])} | {known(group['target_contracts'])} | "
                     f"{known(group['subscribed_contracts'])} | {known(group['continuous_valid_bar_contracts'])} |")
    unavailable = runtime.get("active_session_unavailable_us")
    active_unavailable = len(unavailable) if unavailable is not None else "UNKNOWN"
    summary = [f"- CTP {ctp['status']}，交易阶段计数 `{ctp['phases']}`。"
               f"最长提交间隔 `{known(ctp['maximum_commit_gap_us'])}` µs。",
               f"- Runtime {runtime['status']}，{known(runtime.get('snapshots'))} 个整体快照，"
               f"{len(runtime['events'])} 条状态变化或空洞，"
               f"盘中断线或未登录快照 {active_unavailable}。"]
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
        summary.append(f"- 股票有效观测 {stock['valid_observations']}，原始响应行 {known(stock['raw_response_rows'])}，"
                       f"CSV 对账为 {stock['csv']['status']}。请求结果 `{stock['outcomes']}`，"
                       f"HTTP 状态 `{stock['http_statuses']}`。")
    else:
        summary.append(f"- 股票证据 {stock['status']}。")
    summary.extend((f"- 双源同时可用 {fmt(dual['source_level'])}，五标的同时可用 {fmt(dual['five_symbols'])}。"
                    "分母均为两源连续交易交集的微秒数。",
                    f"- 资源样本 {resources['samples']} 个，数据库和 sidecar 增量 `{resources['file_growth_bytes']}` B，"
                    f"Block IO 等计数增量 `{resources['docker_counters_delta_bytes']}` B，"
                    f"观察证据 {resources['observation_evidence_bytes']} B。",
                    f"- 人工检查项 {'、'.join(report['manual_review']) or '无'}。"))
    gate = report["identity"]
    summary.append(f"- 正式采集身份 {gate['status']}，异常键 {list(gate['conflicts'])}，"
                   f"待核验 {list(gate['missing']) + gate['unverified']}。")
    if selection := report.get("historical_evidence"):
        current = selection["current_read"]
        if selection["selected"] and current.get("unverified_newer_revisions"):
            summary.append(f"- 历史展示采用已验证的 {current['selected_quality']} 报告，"
                           f"较新修订待核验，当前验收为 {report['quality']}。")
        summary.append(f"- 日报证据 {selection}。")
    grouped = {}
    for item in ctp["subscription_issues"]:
        key = (item["product"], item["kind"], item["severity"], item.get("recovered_us") is not None)
        grouped.setdefault(key, []).append(item)
    for (product, kind, severity, _), items in sorted(grouped.items()):
        first = min((item["first_us"] for item in items if item.get("first_us") is not None), default=None)
        last = max((item["last_us"] for item in items if item.get("last_us") is not None), default=None)
        phases = sorted({phase for item in items for phase in item["phases"]})
        recovery = observed_time(max((item["recovered_us"] for item in items
                                      if item.get("recovered_us") is not None), default=None), missing="未证实")
        summary.append(f"- {product} {kind} {severity}，影响 {len({item['contract'] for item in items})} 个合约，"
                       f"{observed_time(first)} 至 {observed_time(last)}，时段 {phases}，最后确认恢复 {recovery}。")
    for run, item in runtime.get("active_subscription_failures", {}).items():
        summary.append(f"- Runtime Run {run} 确认订阅失败自 {observed_time(item.get('first_us'))} 至 "
                       f"{observed_time(item.get('last_us'))}，最多 {known(item.get('peak_contracts'))} 个，"
                       f"恢复 {observed_time(item.get('recovered_us'), missing='未证实')}。")
    for product, item in ctp["products"].items():
        listing = item["listing"]
        excluded = item["published_missing_from_targets"]
        extra = item["targets_absent_from_publication"]
        runtime_extra = item["runtime_targets_outside_market_run"]
        if excluded or extra or runtime_extra or listing["stale"] or listing["source_error"] or listing["published"] is None:
            summary.append(f"- {product} 清单来源日 {listing['source_day']}，缺目标 "
                           f"{len(excluded) if excluded is not None else 'UNKNOWN'} 个，"
                           f"清单外目标 {len(extra) if extra is not None else 'UNKNOWN'} 个，"
                           f"Runtime 清单外目标 {len(runtime_extra)} 个，陈旧 {listing['stale']}，"
                           f"来源失败 {bool(listing['source_error'])}。")
    if report["listing_refresh_errors"]:
        errors = report["listing_refresh_errors"]
        first = min((item["first_us"] for item in errors if item.get("first_us") is not None), default=None)
        last = max((item["last_us"] for item in errors if item.get("last_us") is not None), default=None)
        summary.append(f"- 清单来源失败自 {observed_time(first)} 至 {observed_time(last)}，需核对该日正式清单。")
    if timed := report.get("m1_timed_recompute"):
        summary.append(f"- M1 定时窗复算 {timed['status']}，"
                       f"{fmt(timed['overlap']) if timed.get('overlap') else 'UNKNOWN'}。")
    return heading + identity + "\n".join(table) + "\n\n" + "\n".join(summary) + "\n"


def write_atomic(path, contents):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())
        temp = Path(stream.name)
    os.replace(temp, path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def persist_report(output, report, markdown):
    # Preserve damaged revisions and publish a separately addressed replacement.
    while True:
        data = encode(report)
        digest = hashlib.sha256(data.encode()).hexdigest()
        revision = output / "revisions" / digest
        json_path, md_path = revision.with_suffix(".json"), revision.with_suffix(".md")
        if not json_path.exists() and not json_path.is_symlink() and not md_path.exists():
            write_atomic(md_path, markdown)
            write_atomic(json_path, data)
            return digest
        try:
            read_json_record(json_path, digest)
        except (OSError, ValueError):
            report = {**report, "publication": {**report["publication"], "replaces_damaged_revision": digest}}
            continue
        if not md_path.exists():
            write_atomic(md_path, markdown)
        return digest


def report_directory(state, day):
    return state / "reports" / day.strftime("%Y%m%d") / "v2"


def stage_cutoff(day, stage):
    return at(day, 16) if stage == "close" else at(day + timedelta(days=1), 8, 40)


def report_readable(report):
    return (report["calendar"]["ctp"] == "CLOSED" and report["calendar"]["stock"] == "closed"
            or (all(report[source]["status"] == "read" for source in ("ctp", "stock", "runtime"))
                and report["stock"].get("strict_as_of_context_status") != "unavailable"))


def complete_day(report):
    day = parse_day(report["date"])
    return (report["scope"]["kind"] == "daily" and report.get("session_coverage") != "maintenance"
            and report["full_trading_session_elapsed"]
            and report["cutoff_us"] >= at(day, 16) and report["identity"]["status"] == "PASS"
            and report["observation_slots"]["ratio"] == 1
            and report["runtime"].get("continuous_history_coverage", {}).get("ratio") == 1
            and report_readable(report) and report["stock"].get("strict_as_of_context_status") == "read")


def persisted_progress(report):
    market = report["ctp"].get("watermark") or {}
    stock = report["stock"].get("watermark") or {}
    return all(type(value) is int and value > 0 for value in (
        market.get("id"), market.get("committed_us"), stock.get("quote_id"),
        stock.get("committed_ms"), report["runtime"].get("snapshot_watermark_us")))


def reliability_accepted(report):
    return report["complete_observation_day"] and report["quality"] == "PASS" and persisted_progress(report)


def read_json_record(path, digest=None):
    if path.is_symlink():
        raise ValueError("report evidence symlink")
    data = path.read_bytes()
    if digest is not None and hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("report evidence fingerprint mismatch")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("invalid report object")
    return value


def is_digest(value, length=64):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{" + str(length) + r"}", value) is not None


def validate_evidence(config, day, report, cutoff, stage):
    published = report["publication"]
    captured = report["cutoff_us"]
    if (report["schema"] != REPORT_SCHEMA or report["date"] != day.strftime("%Y%m%d")
            or report["timezone"] != "Asia/Shanghai" or published["stage"] != stage
            or type(captured) is not int or not stage_cutoff(day, stage) <= captured <= cutoff
            or report["cutoff"] != stamp(captured) or report["window_start"] != stamp(at(day, 0))
            or report["window_end"] != stamp(min(captured, at(day + timedelta(days=1), 0)))
            or report["ctp_run_filter"] is not None or report["stock_run_filter"] is not None
            or not is_digest(report["observer_revision"], 40)):
        raise ValueError("report identity or time scope mismatch")
    expected = report_scope(config, "daily")
    if report["scope"] != expected:
        raise ValueError("report deployment or stock scope mismatch")
    meta = config.get("session") if "session_id" in config else None
    # Sealing later may change date ownership, but cannot rewrite a published report.
    started_on_day = bool(meta and meta["started_us"] > at(day, 0))
    if meta and (report["observer_revision"] != config["revision"]
                 or not owns_date(meta, day) or captured < meta["started_us"]
                 or meta["ended_us"] is not None and captured > meta["ended_us"]
                 or report.get("session_coverage") != ("maintenance" if started_on_day else None)):
        raise ValueError("report outside its observation session")
    identity = report["identity"]
    deployments = identity["deployments"]
    if identity["status"] == "PASS" and (len(deployments) != 1
            or deployments[0][1] != expected["image_sha"]
            or deployments[0][4] != expected["collection_revision"]
            or any(len(identity["runs"][role]) != 1 or len(identity["processes"][role]) != 1
                   for role in ("ctp", "stock"))):
        raise ValueError("report formal identity mismatch")
    if report["complete_observation_day"] != complete_day(report):
        raise ValueError("report complete day is unsupported")
    if (report["quality"] not in ("PASS", "WARN", "FAIL", "UNKNOWN")
            or report["reliability_accepted"] != reliability_accepted(report)
            or report["complete_observation_day"] and report["quality"] == "PASS"
            and not persisted_progress(report)):
        raise ValueError("report quality mismatch")
    for source, key, field, scale in (
            ("ctp", "watermark", "committed_us", 1), ("stock", "watermark", "committed_ms", 1000),
            ("runtime", None, "snapshot_watermark_us", 1)):
        data = report[source] if key is None else report[source].get(key) or {}
        value = data.get(field)
        if value is not None and (type(value) is not int or not 0 <= value * scale <= captured):
            raise ValueError("source watermark outside cutoff")
        if report[source]["status"] == "read" and key is not None:
            fields = ("id",) if source == "ctp" else ("batch_id", "completed_batch_id", "quote_id")
            for field in fields:
                mark_id = data.get(field)
                if mark_id is not None and (type(mark_id) is not int or mark_id < 0):
                    raise ValueError("invalid source watermark")
    samples, events, _ = evidence_for(config, day, captured)
    if report["host_evidence_sha256"] != evidence_digest(samples, events):
        raise ValueError("original observation evidence changed or unavailable")
    end = min(captured, at(day + timedelta(days=1), 0))
    beginning = max(at(day, 0), meta["started_us"]) if meta else at(day, 0)
    the_day = [sample for sample in samples if beginning <= sample["observed_us"] <= end]
    slots = {slot for slot in required_observation_slots(day, report["calendar"]) if beginning <= slot < end}
    measured = assess_identity(config, day, the_day, report["ctp"], report["stock"], report["runtime"], slots)
    if encode(measured) != encode(identity):
        raise ValueError("reported formal identity does not match observation evidence")


def validate_publication(day, entry):
    stage = entry["stage"]
    if stage not in ("close", "review") or not is_digest(entry["revision"]):
        raise ValueError("invalid publication stage or revision")
    if (type(entry["cutoff_us"]) is not int or type(entry["attempted_us"]) is not int
            or not stage_cutoff(day, stage) <= entry["cutoff_us"] <= entry["attempted_us"]
            or type(entry["readable"]) is not bool):
        raise ValueError("invalid publication times or readability")


def bound_report(config, day, output, entry):
    report = read_json_record(output / "revisions" / (entry["revision"] + ".json"), entry["revision"])
    if entry["cutoff_us"] != report["cutoff_us"] or entry["readable"] != report_readable(report):
        raise ValueError("publication record does not match report")
    validate_evidence(config, day, report, entry["cutoff_us"], entry["stage"])
    return report


def history(config, day, cutoff):
    """Keep verified publications separate from scoped evidence of missing publications."""
    output = report_directory(config["state"], day)
    reports, errors = [], []
    pointers, journals, unscoped, suspects = {}, {}, {}, {}
    # The writer publishes history before advancing the pointer. Read pointers first.
    for stage in ("close", "review"):
        path = output / (stage + ".json")
        try:
            pointer = read_json_record(path)
            validate_publication(day, pointer)
            if pointer["stage"] != stage or not pointer["readable"]:
                raise ValueError("invalid stage pointer")
            pointers[path.name] = pointer
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append({"publication": path.name, "reason": str(error)})

    for path in sorted((output / "history").glob("*.json")):
        try:
            if not is_digest(path.stem):
                raise ValueError("invalid publication record name")
            entry = read_json_record(path, path.stem)
            validate_publication(day, entry)
        except (OSError, ValueError, KeyError, TypeError) as error:
            unscoped[path.name] = {"publication": path.name, "reason": str(error), "unverified_journal": True}
            continue
        journals[path.name] = entry
        # A later append can preserve the scope of a missing record for older cutoffs.
        predecessors = entry.get("unverified_predecessors")
        if isinstance(predecessors, dict):
            for name, predecessor in predecessors.items():
                try:
                    if not name.endswith(".json") or not is_digest(name[:-5]):
                        raise ValueError("invalid predecessor name")
                    validate_publication(day, predecessor)
                    suspects[name] = predecessor
                except (ValueError, KeyError, TypeError):
                    continue
        if entry["cutoff_us"] > cutoff:
            continue
        try:
            reports.append((entry, bound_report(config, day, output, entry)))
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError) as error:
            errors.append({"publication": path.name, "reason": str(error), "unverified_revision": entry})

    for path, pointer in pointers.items():
        name = publication_name(encode(pointer))
        if journals.get(name) == pointer or any(pointer == entry for entry in journals.values()):
            continue
        reason = "stage pointer has no verified publication"
        if any((entry["stage"], entry["revision"]) == (pointer["stage"], pointer["revision"])
               for entry in journals.values()):
            # Pointer-only edits to an already journaled revision add no evidence.
            if pointer["cutoff_us"] <= cutoff:
                errors.append({"publication": path, "reason": reason})
            continue
        try:
            bound_report(config, day, output, pointer)
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError) as error:
            if pointer["cutoff_us"] <= cutoff:
                errors.append({"publication": path, "reason": f"{reason}: {error}"})
            continue
        suspects[name] = {key: pointer[key] for key in ("stage", "revision", "cutoff_us", "attempted_us", "readable")}

    for name in sorted(suspects.keys() - journals.keys()):
        predecessor = suspects[name]
        damage = unscoped.pop(name, None)
        if predecessor["cutoff_us"] <= cutoff:
            reason = "stage pointer has no verified publication"
            if damage:
                reason = f"{reason}: {damage['reason']}"
            errors.append({"publication": name, "reason": reason, "unverified_revision": predecessor,
                           "pointer_publication": True})
    errors.extend(unscoped.values())
    return reports, errors


def publication_name(journal):
    return hashlib.sha256(journal.encode()).hexdigest() + ".json"


def rank(entry):
    return entry["cutoff_us"], entry["stage"] == "review", entry["attempted_us"], entry["revision"]


def latest_readable(reports, stage=None):
    return max(((entry, report) for entry, report in reports if entry["readable"]
                and (stage is None or entry["stage"] == stage)),
               key=lambda candidate: rank(candidate[0]), default=(None, None))


def publish_day(config, report, stage, attempted_us):
    day = parse_day(report["date"])
    if attempted_us < report["cutoff_us"]:
        raise ValueError("attempt precedes the evidence cutoff")
    state = config["state"]
    output = report_directory(state, day)
    with lock(state, ".publish-lock"):
        require_writable(config, attempted_us, day, report["cutoff_us"])
        past, errors = history(config, day, attempted_us)
        previous, old = latest_readable(past)
        existing, _ = latest_readable(past, stage)
        report = {**report, "publication": {"stage": stage}}
        validate_evidence(config, day, report, report["cutoff_us"], stage)
        markdown = render_day(report)
        digest = persist_report(output, report, markdown)
        readable = report_readable(report)
        if (readable and existing and existing["revision"] == digest
                and not any(evidence_after(existing, past, errors))):
            write_stage_pointer(output, stage, existing, markdown)
            return digest
        entry = {"revision": digest, "stage": stage, "cutoff_us": report["cutoff_us"],
                 "attempted_us": attempted_us, "readable": readable,
                 "previous_revision": previous["revision"] if previous else None}
        if readable and (revalidated := sorted({error["publication"] for error in errors
                                                if error.get("unverified_journal")})):
            entry["revalidated_publications"] = revalidated
        if readable and (predecessors := {error["publication"]: error["unverified_revision"] for error in errors
                                         if error.get("pointer_publication")
                                         and error["unverified_revision"]["stage"] == stage}):
            entry["unverified_predecessors"] = predecessors
        if old:
            entry["changes"] = {key: {"before": old[source].get(field), "after": report[source].get(field)}
                                for key, source, field in (
                                    ("market", "ctp", "watermark"), ("stock", "stock", "watermark"),
                                    ("runtime", "runtime", "snapshot_watermark_us"), ("phases", "ctp", "phases"))}
        journal = encode(entry)
        write_atomic(output / "history" / publication_name(journal), journal)
        if readable and (existing is None or rank(entry) >= rank(existing)):
            write_stage_pointer(output, stage, entry, markdown)
    return digest


def write_stage_pointer(output, stage, entry, markdown):
    pointer = output / (stage + ".json")
    try:
        if read_json_record(pointer) == entry and (output / (stage + ".md")).is_file():
            return
    except (OSError, ValueError):
        pass
    write_atomic(output / (stage + ".md"), markdown + f"\n修订对照 `{entry.get('changes')}`。\n")
    write_atomic(pointer, encode(entry))


def evidence_after(selected, records, errors):
    """Return unresolved evidence that can supersede the selected readable report."""
    revalidated = selected.get("revalidated_publications", ()) if selected else ()
    newer = []
    for error in errors:
        if entry := error.get("unverified_revision"):
            if selected is None or rank(entry) >= rank(selected):
                newer.append(error)
        elif error.get("unverified_journal") and error["publication"] not in revalidated:
            newer.append(error)
    failures = [(entry, report) for entry, report in records
                if not entry["readable"] and report["quality"] == "FAIL"
                and (selected is None or rank(entry) >= rank(selected))]
    return newer, failures


def summarize_day(config, day, cutoff):
    records, errors = history(config, day, cutoff)
    selected, historical = latest_readable(records)
    _, latest_report = max(records, key=lambda pair: rank(pair[0]), default=(None, None))
    last_entry, last_report = max(records, key=lambda pair: (pair[0]["attempted_us"], rank(pair[0])),
                                  default=(None, None))
    unverified, failures = evidence_after(selected, records, errors)
    failure, failed_report = max(failures, key=lambda pair: rank(pair[0]), default=(None, None))
    basis = historical or failed_report or latest_report
    report = dict(basis) if basis is not None else make_report(config, day, cutoff)
    legacy = report_directory(config["state"], day).parent
    current = {"status": "not_recomputed"} if last_entry else {
        "status": "read" if report_readable(report) else "unavailable",
        "sources": source_read_states(report)}
    if last_entry:
        current["last_attempt"] = {**last_entry, "sources": source_read_states(last_report),
                                   "quality": last_report["quality"]}
    if failure or unverified:
        current["selected_quality"] = report["quality"]
        report["complete_observation_day"] = False
        report["reliability_accepted"] = False
        issues = set(report["manual_review"])
        if failure:
            current["confirmed_failure"] = failure
            current["unresolved_conflicts"] = failed_report["identity"]["conflicts"]
            issues.update(failed_report["manual_review"])
        if unverified:
            current["unverified_newer_revisions"] = unverified
            issues.add("newer_report_revision_unverified")
        report["quality"] = "FAIL" if failure or report["quality"] == "FAIL" else "UNKNOWN"
        report["manual_review"] = sorted(issues)
    if (meta := config.get("session")) and not full_date(meta, day):
        report["session_coverage"] = "maintenance"
        report["complete_observation_day"] = report["reliability_accepted"] = False
        report["manual_review"] = sorted({*report["manual_review"], "observation_session_boundary"})
        if report["quality"] != "FAIL":
            current.setdefault("selected_quality", report["quality"])
            report["quality"] = "UNKNOWN"
    report["historical_evidence"] = {
        "selected": selected, "current_read": current, "validation_errors": errors,
        "legacy_reports_require_revalidation": any((legacy / (stage + ".json")).exists()
                                                    for stage in ("close", "review")),
    }
    return report


def source_read_states(report):
    states = {source: {"status": report[source]["status"], "reason": report[source].get("read_error")}
              for source in ("ctp", "stock", "runtime")}
    if report["stock"].get("strict_as_of_context_status") == "unavailable":
        states["stock_as_of"] = {"status": "unavailable", "reason": report["stock"]["strict_as_of_context_errors"]}
    return states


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
    reliable, longest_reliable, accepted_identity = 0, 0, None
    meta = config.get("session")
    first = max(first, day_for(meta["started_us"])) if meta else first
    if meta and meta["ended_us"] is not None:
        last = min(last, day_for(meta["ended_us"] - 1))
    day = first
    while day <= last:
        report = summarize_day(config, day, cutoff)
        days.append(report)
        identity = report["identity"]
        version = (identity["deployments"], identity["processes"], identity["runs"])
        if report["complete_observation_day"]:
            streak = (streak + 1) if stable == version else 1
            stable = version
            longest = max(longest, streak)
        elif report["calendar"]["ctp"] != "CLOSED" or report["calendar"]["stock"] != "closed":
            streak = 0
            stable = None
        if report["reliability_accepted"]:
            reliable = reliable + 1 if accepted_identity == version else 1
            accepted_identity = version
            longest_reliable = max(longest_reliable, reliable)
        elif report["calendar"]["ctp"] != "CLOSED" or report["calendar"]["stock"] != "closed":
            reliable = 0
            accepted_identity = None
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
    return {"schema": REPORT_SCHEMA, "timezone": "Asia/Shanghai", "cutoff": stamp(cutoff),
            **({"session": {key: meta[key] for key in ("id", "label", "started_us", "ended_us")}} if meta else {}),
            "reliability_accepted_days": sum(day["reliability_accepted"] for day in days),
            "current_consecutive_reliability_days": reliable,
            "longest_consecutive_reliability_days": longest_reliable,
            "open_day_quality": dict(Counter(day["quality"] for day in days
                                             if day["calendar"]["ctp"] != "CLOSED"
                                             or day["calendar"]["stock"] != "closed")),
            "complete_days": sum(day["complete_observation_day"] for day in days),
            "current_consecutive_complete_days": streak, "longest_consecutive_complete_days": longest,
            "capacity": forecasts, "days": days}


def reconcile(config, day, stage, cutoff, now, *, skip_completed=False):
    require_writable(config, now, day, cutoff)
    if skip_completed:
        records, errors = history(config, day, now)
        existing, _ = latest_readable(records, stage)
        unverified, failures = evidence_after(existing, records, errors)
        unresolved = [item["unverified_revision"] for item in unverified if "unverified_revision" in item]
        unresolved.extend(entry for entry, _ in failures)
        retries = [entry["cutoff_us"] for entry in unresolved if entry["stage"] == stage]
        cutoff = max([cutoff, *retries])
        if (existing and existing["cutoff_us"] >= cutoff and not retries
                and not any(item.get("unverified_journal") for item in unverified)):
            return
    report = make_report(config, day, cutoff)
    digest = publish_day(config, report, stage, now)
    print(f"{day} {stage} {report['quality']} {digest}", flush=True)


def auto(config, now):
    state, today = config["state"], now.date()
    yesterday = today - timedelta(days=1)
    attempted_us = us(now)
    jobs = state / "report-jobs"
    pending = jobs / "pending"
    scheduled = {(yesterday, "close"), (yesterday, "review"), (today, "close")}
    failed = False
    with lock(state, ".report-lock"):
        require_writable(config, attempted_us)
        meta = config.get("session")
        for path in pending.glob("*.json"):
            if match := re.fullmatch(r"([0-9]{8})-(close|review)", path.stem):
                scheduled.add((parse_day(match[1]), match[2]))
        for day, stage in sorted(scheduled):
            cutoff = stage_cutoff(day, stage)
            if cutoff > attempted_us or meta and (not owns_date(meta, day) or cutoff < meta["started_us"]):
                continue
            marker = pending / f"{day:%Y%m%d}-{stage}.json"
            try:
                reconcile(config, day, stage, cutoff, attempted_us, skip_completed=True)
                marker.unlink(missing_ok=True)
            except Exception as error:
                failed = True
                record = {"date": day.strftime("%Y%m%d"), "stage": stage, "scheduled_cutoff_us": cutoff,
                          "attempted_us": attempted_us, "error_type": type(error).__name__,
                          "reason": " ".join(str(error).split())[:500]}
                print(f"observation report job: {encode(record).strip()}", file=sys.stderr, flush=True)
                try:
                    write_atomic(marker, encode(record))
                    journal = encode(record)
                    digest = hashlib.sha256(journal.encode()).hexdigest()
                    write_atomic(jobs / "errors" / f"{digest}.json", journal)
                except OSError as journal_error:
                    print(f"observation report job journal: {journal_error}", file=sys.stderr, flush=True)
    return int(failed)


def parse_stamp(raw):
    value = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    if value.tzinfo is None:
        raise ValueError("time requires an explicit UTC offset")
    return us(value)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--config", type=Path)
    selection.add_argument("--session", help="session ID, m1-pilot, or active")
    parser.add_argument("--require-read-only", action="store_true",
                        help="Require a read-only formal mount inside the systemd service")
    commands = parser.add_subparsers(dest="command", required=True)
    observe_args = commands.add_parser("observe")
    observe_args.add_argument("--force", action="store_true")
    commands.add_parser("auto")
    repair = commands.add_parser("reconcile")
    repair.add_argument("--date", type=parse_day, required=True)
    repair.add_argument("--stage", choices=("close", "review"), required=True)
    repair.add_argument("--cutoff", type=parse_stamp)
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
        selector = args.session
        if selector == "active" or selector is None and args.config is None and (SESSION_ROOT / "active-session").exists():
            selector = (SESSION_ROOT / "active-session").read_text().strip()
        path = session_path(SESSION_ROOT, selector) / "config.json" if selector else args.config or DEFAULT_CONFIG
        config = read_config(path)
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
            return auto(config, now)
        cutoff = args.cutoff if args.cutoff is not None else us(now)
        if cutoff > us(now):
            parser.error("cutoff must not be in the future")
        if args.command == "reconcile":
            require_writable(config, us(now), args.date)
            nominal = stage_cutoff(args.date, args.stage)
            cutoff = args.cutoff if args.cutoff is not None else nominal
            if not nominal <= cutoff <= us(now):
                parser.error("reconciliation cutoff must be at or after the scheduled stage and no later than now")
            with lock(config["state"], ".report-lock"):
                reconcile(config, args.date, args.stage, cutoff, us(now))
            return 0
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
                        f"最长连续 {report['longest_consecutive_complete_days']}。\n"
                        f"可靠性通过 {report['reliability_accepted_days']}，"
                        f"当前连续 {report['current_consecutive_reliability_days']}，"
                        f"最长连续 {report['longest_consecutive_reliability_days']}。\n"
                        f"交易日质量 {report['open_day_quality']}。\n\n"
                        f"容量估算 `{report['capacity']}`。\n\n" +
                        "\n".join(render_day(day) for day in report["days"]))
            output = config["state"] / "manual" / f"{args.first:%Y%m%d}-{args.last:%Y%m%d}"
        if (meta := config.get("session")) and meta["ended_us"] is not None and args.output is None:
            output = Path.home() / ".local/state/derivatives-monitor/observation-exports" / meta["id"] / output.name
        output = args.output or output
        root = config["deployment_root"]
        if (meta and meta["ended_us"] is not None
                and (output.resolve() == config["state"] or config["state"] in output.resolve().parents)):
            parser.error("output must not alter sealed session evidence")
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
