"""Backfill due trading days with the host's read-only archive service."""
import argparse
from datetime import datetime, time as wall_time, timedelta
import json
from pathlib import Path
import re
from types import SimpleNamespace
import time

from data_provider.market_calendar import DEFAULT_DIRECTORY, ZONE, parse_day
from scripts.archive import (ERRORS, ArchiveSource, create, ensure_directory, independent, latest,
                             trading_day)
from scripts.archive_format import read_manifest
from scripts.archive_sources import read_only_mount
from scripts.observation_host import lock
from scripts.runtime_observation import encode, write_atomic
from stock_collector.calendar import session_state

DAY_FILE = re.compile(r"(20[0-9]{6})\.sqlite")
COMPENSATION_SECONDS = 3600
MAX_DAYS_PER_RUN = 4


def eligible(day, now):
    date = parse_day(day)
    return (date < now.date() or (date == now.date() and now.time() >= wall_time(16, 10))) and (
        trading_day(DEFAULT_DIRECTORY, day) == "expected" or
        session_state(datetime.combine(date, wall_time(10), ZONE)) == "continuous")


def report_version(registry, day):
    files = []
    for root in (registry, *(registry / "sessions").glob("*")):
        for stage in ("close", "review"):
            pointer = root / "reports" / day / "v2" / f"{stage}.json"
            try:
                files.append([root.name, stage, pointer.stat().st_mtime_ns])
            except FileNotFoundError:
                continue
    return sorted(files)


def run_schedule(root, registry, store, now, requested_day=None):
    for source in (root, registry):
        independent(source, store)
    for name in ("data", "stock-data"):
        if not read_only_mount(root / name):
            raise ValueError("automatic archive requires read-only producer mounts")
    ensure_directory(store)
    ledger_path = store / ".schedule.json"
    with lock(store, ".schedule-lock"):
        ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
        raw_days = {match[1] for name in ("data", "stock-data") for path in (root / name).glob("*.sqlite")
                    if (match := DAY_FILE.fullmatch(path.name))}
        days = [requested_day] if requested_day else sorted(raw_days | set(ledger))
        due = []
        for day in days:
            if not eligible(day, now):
                continue
            token = report_version(registry, day)
            state = ledger.get(day, {})
            reviewed = now >= datetime.combine(parse_day(day) + timedelta(days=1), wall_time(8, 45), ZONE)
            revision = latest(ArchiveSource(store), day)
            changed = token != state.get("reports") or reviewed != state.get("review_due")
            if requested_day or changed or revision != state.get("revision") or (
                    state.get("retry", True) and now.timestamp() - state.get("attempt", 0) >= COMPENSATION_SECONDS):
                due.append((day, token, reviewed, state.get("attempt", 0)))
        # Protect the current day from backlog, then prefer days least recently attempted.
        due.sort(key=lambda item: (item[0] != now.strftime("%Y%m%d"), item[3], item[0]))
        results = []
        for day, token, reviewed, _ in due[:MAX_DAYS_PER_RUN]:
            args = SimpleNamespace(source_root=root, observer_dir=registry, observer_session="auto",
                                   store=store, calendar_dir=DEFAULT_DIRECTORY, stock_disabled=False,
                                   collection_revision=None, image=None, calendar_bound=True, automatic=True)
            began = time.monotonic()
            try:
                result = create(args, day, now)
                if revision := result.get("revision"):
                    archive = read_manifest(store / day / revision, day, revision)
                    compressed = sum(row["bytes"] for row in archive["files"] if row["path"].endswith(".gz"))
                    original = sum(row.get("sqlite_bytes", 0) for row in archive["sources"].values())
                    result.update(compressed_bytes=compressed, original_sqlite_bytes=original,
                                  compression_ratio=round(compressed / original, 5) if original else None)
            except ERRORS as error:
                result = dict(day=day, status="failed", reason=str(error))
            result["elapsed_seconds"] = round(time.monotonic() - began, 3)
            retry = result["status"] not in ("created", "unchanged") or result.get("partial", False)
            ledger[day] = dict(attempt=now.timestamp(), reports=token, review_due=reviewed,
                               retry=retry, revision=result.get("revision"))
            write_atomic(ledger_path, encode(ledger))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
        return results


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source-root", type=Path, required=True)
    cli.add_argument("--observer-dir", type=Path, required=True)
    cli.add_argument("--store", type=Path, required=True)
    cli.add_argument("--date", help="rerun one due trading day")
    args = cli.parse_args()
    try:
        results = run_schedule(args.source_root.resolve(), args.observer_dir.resolve(), args.store.resolve(),
                               datetime.now(ZONE), args.date)
    except ERRORS as error:
        print(json.dumps(dict(status="failed", reason=str(error)), ensure_ascii=False), flush=True)
        return 1
    if not results:
        print(json.dumps(dict(status="idle")), flush=True)
    return int(any(row["status"] == "failed" for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
