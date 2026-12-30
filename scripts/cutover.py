"""Guarded migration of the five-service project and recovery by exact container ID."""
import argparse
from contextlib import ExitStack
from datetime import datetime, time as day_time
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from data_provider.market_calendar import INDEX_PRODUCTS, ZONE, sessions
from data_provider.storage import Store
from scripts.collection_status import ctp_coverage, ctp_runtime, ctp_subscription
from scripts.sample_live import watermarks
from stock_collector.calendar import session_state


ROOT = Path(__file__).resolve().parents[1]
LEGACY = {"collector", "universe", "stock-collector", "query", "dashboard"}


def command(*args):
    return subprocess.check_output(args, text=True, cwd=ROOT, timeout=100).strip()


def project_objects(project):
    ids = command("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}").split()
    return json.loads(command("docker", "inspect", *ids)) if ids else []


def role(container):
    return container["Config"]["Labels"]["com.docker.compose.service"]


def identity(container):
    labels = container["Config"]["Labels"]
    return {
        "id": container["Id"], "image_id": container["Image"], "image": container["Config"]["Image"],
        "revision": labels["org.opencontainers.image.revision"], "role": role(container),
        "started": container["State"]["StartedAt"], "restart_count": container["RestartCount"],
        "restart_policy": container["HostConfig"]["RestartPolicy"]["Name"],
        "mounts": container["Mounts"], "ports": container["HostConfig"]["PortBindings"],
    }


def gate_clock():
    now = datetime.now(ZONE)
    if now.time() < day_time(15, 2):
        raise ValueError("CUTOVER_PENDING: only the post-close maintenance window is authorized")
    if shutil.which("powershell.exe"):
        before = time.time()
        reference = float(command("powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                  "[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()")) / 1000
        after = time.time()
        if abs(reference - (before + after) / 2) > 5:
            raise ValueError("CUTOVER_PENDING: WSL/Windows time differs by more than five seconds")
    elif command("timedatectl", "show", "-p", "NTPSynchronized", "--value") != "yes":
        raise ValueError("CUTOVER_PENDING: host time synchronization unavailable")
    rows = sessions(now, "CFFEX")["markets"]
    relevant = [row for row in rows if row["product"] in INDEX_PRODUCTS]
    if (len(relevant) != len(INDEX_PRODUCTS) or any(row["session_state"] != "CLOSED" for row in relevant)
            or session_state(now) != "closed"):
        raise ValueError("CUTOVER_PENDING: market calendar does not confirm that both sources are closed")
    return now


def check_locks(directory):
    with ExitStack() as stack:
        for path in (directory / "data/.collector.lock", directory / "stock-data/.writer.lock"):
            try:
                lock = stack.enter_context(path.open("rb"))
            except FileNotFoundError:
                if path.name == ".collector.lock":
                    raise
                continue
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def ctp_session(directory, day=None):
    store = Store(directory / "data")
    for _ in range(4):
        runtime = ctp_runtime(store.directory)
        listing = ctp_coverage(store) if runtime else None
        state = ctp_subscription(runtime, listing, day)
        if state not in ("runtime_unknown", "universe_unknown"):
            break
        time.sleep(.12)
    row = runtime[0] if runtime else {}
    return dict({key: row.get(key) for key in (
        "run_id", "target_count", "subscribed_count", "subscription_failed",
        "ticks_received", "bars_written", "heartbeat_us")}, subscription_state=state,
        universe_generation=listing["generation"] if listing else None)


def confirm_ctp_session(directory, old, day=None, timeout=90, *, started_after_us=0):
    if not old or not old.get("run_id") or old.get("subscription_state") != "complete":
        raise ValueError("CUTOVER_PENDING: legacy CTP session evidence is missing or incomplete")
    deadline = time.monotonic() + timeout
    last_state = "runtime_unknown"
    while time.monotonic() < deadline:
        session = ctp_session(directory, day)
        last_state = session["subscription_state"]
        if session["run_id"] == old["run_id"]:
            last_state = "old_run"
        elif last_state == "complete" and session["run_id"] and session["heartbeat_us"] >= started_after_us:
            return session
        elif last_state == "failed":
            break
        time.sleep(1)
    raise ValueError(f"new CTP Run did not restore full subscriptions ({last_state}); restoring legacy stack")


def closed_day_digest(path):
    """Fingerprint a closed file without treating it as a live SQLite snapshot."""
    if path.is_symlink():
        raise ValueError("daily database must not be a symlink")
    wal = path.with_suffix(".sqlite-wal")
    if wal.is_symlink() or (wal.exists() and wal.stat().st_size):
        return None
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    if wal.exists() and wal.stat().st_size:
        return None
    return checksum.hexdigest()


def rollback(path, project, directory):
    record = json.loads(path.read_text())
    if record["project"] != project or Path(record["directory"]) != directory:
        raise ValueError("rollback project or data directory mismatch")
    containers = project_objects(project)
    legacy = {row["id"]: row for row in record["legacy"]}
    if not legacy.keys() <= {item["Id"] for item in containers}:
        raise ValueError("rollback containers are missing")
    new = []
    for item in containers:
        labels = item["Config"]["Labels"]
        if labels.get("org.derivatives-monitor.collector-dir") != str(directory):
            raise ValueError("rollback container belongs to another directory")
        if item["Id"] in legacy:
            if item["Image"] != legacy[item["Id"]]["image_id"]:
                raise ValueError("rollback image ID mismatch")
        elif role(item) == "monitor" and labels.get("org.opencontainers.image.revision") == record["target_sha"]:
            new.append(item["Id"])
        else:
            raise ValueError("unexpected project container")
    for cid in new:
        command("docker", "stop", "--time", "60", cid)
        command("docker", "update", "--restart=no", cid)
    running = {item["Id"] for item in project_objects(project) if item["State"]["Running"]}
    if any(cid in running for cid in new):
        raise ValueError("new writer still running")
    if not any(row["id"] in running and row["role"] in {"collector", "stock-collector"}
               for row in legacy.values()):
        check_locks(directory)
    for cid, row in legacy.items():
        command("docker", "update", "--restart=" + row["restart_policy"], cid)
    for cid in new:
        command("docker", "rm", cid)
    stopped = sorted(legacy.keys() - running)
    if stopped:
        command("docker", "start", *stopped)
    print(f"restored {len(legacy)} legacy containers using {path}")


def cutover(sha, folder, project, directory, prior_record=None):
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("expected a complete Git SHA")
    now = gate_clock()
    day = now.strftime("%Y%m%d")
    containers = project_objects(project)
    for item in containers:
        labels = item["Config"]["Labels"]
        if (labels.get("com.docker.compose.project.config_files") != str(ROOT / "compose.yaml")
                or labels.get("org.derivatives-monitor.collector-dir") != str(directory)):
            raise ValueError("existing project does not belong to this checkout and directory")
    if len(containers) != 5 or {role(item) for item in containers} != LEGACY:
        raise ValueError("expected precisely the five legacy containers")
    legacy = [identity(item) for item in containers]
    revisions = {row["revision"] for row in legacy}
    if len(revisions) != 1:
        raise ValueError("expected a common legacy revision")
    revision = revisions.pop()
    for container in containers:
        if not container["State"]["Running"]:
            raise ValueError("legacy baseline must be running")
    target_revision = command("docker", "image", "inspect", "--format",
                              '{{index .Config.Labels "org.opencontainers.image.revision"}}', f"derivatives-monitor:{sha}")
    if target_revision != sha:
        raise ValueError("target image revision mismatch")
    command("./scripts/deploy.sh", "preflight", sha)
    daily_path = directory / "data" / f"{day}.sqlite"
    proof = None
    if prior_record:
        proof = json.loads(prior_record.read_text())
        if (proof["day"] != day or proof["project"] != project or proof["directory"] != str(directory)
                or {row["id"] for row in proof["legacy"]} != {row["id"] for row in legacy}
                or proof.get("ctp_history_check", {}).get("method") != "closed_verify_and_sha256"):
            raise ValueError("prior maintenance record does not establish the same closed day")

    def closing_state():
        current = watermarks(directory, day)
        if not current["ctp"] and proof:
            previous_digest = proof["ctp_history_check"]["sha256"]
            if closed_day_digest(daily_path) == previous_digest:
                current["ctp"] = tuple(proof["before"]["ctp"])
        return current

    before = closing_state()
    if not before.get("ctp"):
        raise ValueError("CUTOVER_PENDING: missing same-day CTP watermark")
    cutoff = now.replace(hour=14, minute=57, second=0, microsecond=0).timestamp() * 1_000_000
    if not before["ctp"][2] or before["ctp"][2] < cutoff:
        raise ValueError("CUTOVER_PENDING: final Market Bar commit is not established")
    time.sleep(45)
    if gate_clock().date() != now.date() or closing_state() != before:
        raise ValueError("CUTOVER_PENDING: closing watermarks are not stable")
    old_ctp_session = ctp_session(directory, day)
    if not old_ctp_session["run_id"] or old_ctp_session["subscription_state"] != "complete":
        raise ValueError("CUTOVER_PENDING: legacy CTP session evidence is missing or incomplete")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    for file in ("compose.yaml", "scripts/deploy.sh"):
        (folder / Path(file).name).write_text(command("git", "show", f"{revision}:{file}") + "\n")
    path = folder / "rollback.json"
    record = {"project": project, "directory": str(directory), "target_sha": sha, "legacy": legacy,
              "maintenance_checked_at": now.isoformat(), "day": day, "before": before,
              "old_ctp_session": old_ctp_session}
    path.write_text(json.dumps(record, indent=2))
    resource_ids = [row["id"] for row in legacy]
    (folder / "legacy-stats.jsonl").write_text(command(
        "docker", "stats", "--no-stream", "--format", "{{json .}}", *resource_ids) + "\n")
    ids = [row["id"] for row in legacy]
    try:
        command("docker", "stop", "--time", "60", *ids)
        if any(item["State"]["Running"] for item in project_objects(project)):
            raise ValueError("legacy containers are still running")
        check_locks(directory)
        if watermarks(directory, day) != before:
            raise ValueError("graceful stop changed the closing watermarks")
        checked = command("./scripts/deploy.sh", "verify", day)
        (folder / "closed-day-verify.json").write_text(checked + "\n")
        closed_digest = closed_day_digest(daily_path)
        command("docker", "update", "--restart=no", *ids)
        launch_us = time.time_ns() // 1000
        subprocess.run(("./scripts/deploy.sh", "up", sha), cwd=ROOT, check=True, timeout=100)
        record["new_ctp_session"] = confirm_ctp_session(directory, old_ctp_session, day, started_after_us=launch_us)
        after = watermarks(directory, day)
        running = [item for item in project_objects(project) if item["State"]["Running"]]
        if after["ctp"] is None and closed_digest and closed_day_digest(daily_path) == closed_digest:
            # New Collector owns the directory lock. A closed history without WAL
            # sidecars cannot be opened as a live SQLite snapshot in that state.
            # The validated closed database is still present byte for byte.
            after["ctp"] = before["ctp"]
            record["ctp_history_check"] = {"method": "closed_verify_and_sha256", "sha256": closed_digest}
        else:
            record["ctp_history_check"] = {"method": "before_and_after_sqlite_watermarks"}
        if len(running) != 1 or role(running[0]) != "monitor" or after != before:
            raise ValueError("running project count or historical watermark mismatch")
        record["after"], record["new"] = after, identity(running[0])
        path.write_text(json.dumps(record, indent=2))
    except BaseException:
        rollback(path, project, directory)
        raise
    print(f"cutover verified; recovery record: {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("cutover", "rollback"))
    parser.add_argument("path_or_sha")
    parser.add_argument("folder", type=Path, nargs="?")
    parser.add_argument("prior_record", type=Path, nargs="?")
    args = parser.parse_args()
    directory = Path(os.environ["COLLECTOR_DIR"]).resolve(strict=True)
    project = os.environ.get("DM_PROJECT_NAME", "derivatives-monitor")
    if project != "derivatives-monitor" or os.environ.get("DM_COMPOSE_OVERRIDE"):
        parser.error("maintenance entrypoint requires the formal project")
    try:
        if args.action == "cutover" and args.folder:
            cutover(args.path_or_sha, args.folder, project, directory, args.prior_record)
        elif args.action == "rollback" and not args.folder:
            gate_clock()
            rollback(Path(args.path_or_sha), project, directory)
        else:
            parser.error("cutover SHA FOLDER [PRIOR_RECORD] or rollback RECORD")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Maintenance stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
