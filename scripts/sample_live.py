"""Collect three read-only samples from one deployed release and reconcile stock CSV."""
import argparse
import csv
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import time

from data_provider.errors import DataProviderError
from data_provider.storage import Store
from scripts import collection_status as status
from stock_collector.store import export, read_only


def docker(*args):
    return subprocess.check_output(("docker", *args), text=True, timeout=15).strip()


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
        with read_only(path) as db:
            db.execute("BEGIN")
            result["stock"] = tuple(db.execute("SELECT COUNT(*),MAX(id) FROM quotes").fetchone())
            result["batches"] = tuple(db.execute(
                "SELECT COUNT(*),MAX(id),MAX(committed_ms) FROM batches").fetchone())
    return result


def reconcile_stock(directory, day):
    path = directory / "stock-data" / (day + ".sqlite")
    if not path.is_file():
        return {"status": "no_stock_day"}
    for _ in range(3):
        before = watermarks(directory, day)
        buffer = StringIO()
        export(path, buffer)
        buffer.seek(0)
        rows = list(csv.DictReader(buffer))
        with read_only(path) as db:
            expected = set(tuple(row) for row in db.execute("""
                SELECT b.id, o.symbol, o.disposition, q.source_ms, q.last_price, b.committed_ms
                FROM batches b LEFT JOIN observations o ON o.batch_id=b.id
                LEFT JOIN quotes q ON q.id=o.quote_id
            """))
        after = watermarks(directory, day)
        if (before["batches"], before["stock"]) == (after["batches"], after["stock"]):
            actual = {(int(row["batch_id"]), row["symbol"] or None, row["disposition"] or None,
                       int(row["source_ms"]) if row["source_ms"] else None,
                       float(row["last_price"]) if row["last_price"] else None,
                       int(row["committed_ms"]) if row["committed_ms"] else None) for row in rows}
            return {"status": "matched" if actual == expected and len(rows) == len(expected) else "mismatch",
                    "csv_rows": len(rows), "sqlite_rows": len(expected)}
    return {"status": "retry_concurrent_write"}


def sample(directory, day, cid, since):
    store = Store(directory / "data")
    runtime = status.ctp_runtime(store.directory)
    listing = status.ctp_coverage(store)
    row = status.ctp_status(store, day, runtime, listing)
    return {
        "observed_at": status.datetime.now(status.SHANGHAI).isoformat(),
        "container": docker("inspect", "--format",
                            "{{.Id}} {{.Image}} {{.Config.Image}} {{.State.StartedAt}} {{.RestartCount}}", cid),
        "processes": json.loads(docker("exec", cid, "/usr/bin/python3", "/opt/deployment/container_runtime.py", "status")),
        "resources": json.loads(docker("stats", "--no-stream", "--format", "{{json .}}", cid)),
        "disk_free_bytes": shutil.disk_usage(directory).free,
        "watermarks": watermarks(directory, day),
        "ctp": row,
        "ctp_evidence": status.ctp_evidence(store, day, since, runtime, listing),
        "stock": status.stock_status(directory / "stock-data"),
        "stock_evidence": status.stock_evidence(directory / "stock-data", day, since),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("day")
    parser.add_argument("container")
    options = parser.parse_args()
    status.parse_day(options.day)
    since = time.time_ns() // 1000
    started = time.monotonic()
    samples = []
    for seconds in (0, 300, 600):
        time.sleep(max(0, started + seconds - time.monotonic()))
        data = sample(options.directory, options.day, options.container, since)
        samples.append(data)
        print(json.dumps({"sample": data}, ensure_ascii=False), flush=True)
    first, last = samples[0], samples[-1]
    stable = all(row["container"] == first["container"] and
                 row["ctp"]["run_id"] == first["ctp"]["run_id"] for row in samples)
    increments = {}
    if stable:
        for key in ("ticks_received", "bars_written", "partial_bars", "late_callbacks"):
            baseline, final = first["ctp"].get(key), last["ctp"].get(key)
            increments[key] = final - baseline if baseline is not None and final is not None else None
    print(json.dumps({"stable_ctp_identity": stable, "ctp_increment": increments,
                      "stock_csv": reconcile_stock(options.directory, options.day)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
