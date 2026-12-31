"""Low-frequency host evidence collection and local append-only observation files."""
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import statistics
import subprocess
import select
import time

from data_provider.contract_coverage import read_json, reception_snapshot
from data_provider.market_calendar import ZONE
from data_provider.runtime_status import diagnostic, read_runtime_status
from data_provider.storage import Store
from scripts.collection_status import stock_status
from scripts.observation_audit import MINUTE, READ_ERRORS, SECOND, at, calendar_day, stamp, us
from scripts.observation_identity import session_container
from scripts.observation_session import require_writable
from stock_collector.store import read_only

BOUNDARIES = {(0, 0), (9, 15), (9, 25), (9, 30), (11, 30), (12, 55),
              (13, 0), (14, 57), (15, 0), (15, 27), (15, 40), (16, 0)}
HOST_FIELDS = ("cpu_percent", "memory_bytes", "disk_free_bytes", "observer_cpu_us",
               "observer_rss_bytes", "elapsed_us")
STOCK_FIELDS = ("run_id", "heartbeat_ms", "heartbeat_current", "status", "quote_state", "request_day",
                "symbols", "interval_seconds", "attempted", "succeeded", "http_succeeded", "failed",
                "uncertain", "snapshots_written", "last_request_ms", "last_write_ms", "run")


def schedule(now, calendar):
    h, m = now.hour, now.minute
    minute = h * 60 + m
    boundary = (h, m) == (0, 0) or (calendar["ctp"] == "OPEN" and (h, m) in BOUNDARIES)
    if calendar["ctp"] == "UNKNOWN" or calendar["stock"] == "calendar_unknown":
        phase, cadence = "calendar_unknown", 60
    elif calendar["ctp"] != "OPEN" and calendar["stock"] != "continuous":
        phase, cadence = "non_trading", 60
    elif 555 <= minute < 570 or 775 <= minute < 780:
        phase, cadence = "preparation", 1
    elif 570 <= minute < 690 or 780 <= minute < 900:
        phase, cadence = "continuous", 1
    elif 690 <= minute < 775:
        phase, cadence = "lunch_break", 15
    elif 927 <= minute <= 940:
        phase, cadence = "post_close_watch", 1
    else:
        phase, cadence = "closed", 30
    return phase, cadence, boundary, boundary or minute % cadence == 0


def next_due(slot, day_calendar):
    dt = datetime.fromisoformat(stamp(slot))
    for offset in range(1, 61):
        target = dt + timedelta(minutes=offset)
        if schedule(target, day_calendar)[3]:
            return slot + offset * MINUTE
    return slot + 60 * MINUTE


def docker(*args, timeout=4):
    return subprocess.check_output(("docker", *args), text=True, timeout=timeout,
                                   stderr=subprocess.DEVNULL).strip()


def target_container(project, service):
    try:
        ids = docker("ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
                     "--filter", f"label=com.docker.compose.service={service}").splitlines()
        if not ids:
            return {"state": "absent"}, None
        result = docker("inspect", "--format",
                        "{{.Id}} {{.Image}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}} "
                        "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} "
                        "{{.State.OOMKilled}} {{.State.Pid}} {{index .Config.Labels \"org.opencontainers.image.revision\"}}",
                        *ids)
        entries = []
        for line in result.splitlines():
            ident, image, started, restarts, state, health, oom, pid, revision = line.split()
            entries.append(dict(id=ident, image_sha=image, started=started, restart_count=int(restarts),
                                state=state, health=health, oom_killed=oom == "true",
                                host_pid=int(pid), revision=revision))
        running = [value for value in entries if value["state"] == "running"]
        if len(running) > 1:
            return {"state": "multiple_running", "running_count": len(running)}, None
        if not entries:
            return {"state": "UNKNOWN"}, "docker_inspect"
        return dict((running or sorted(entries, key=lambda entry: entry["started"], reverse=True))[0],
                    running_count=len(running)), None
    except subprocess.CalledProcessError:
        # Failed client access can also be permissions or a socket failure.
        try:
            info = subprocess.run(("systemctl", "is-active", "docker.service"), capture_output=True,
                                  text=True, timeout=2, check=False)
            if info.stdout.strip() in ("inactive", "failed"):
                return {"state": "docker_stopped"}, "docker_unavailable"
        except (OSError, subprocess.SubprocessError):
            pass
        return {"state": "UNKNOWN"}, "docker_unavailable"
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"state": "UNKNOWN"}, "docker_unavailable"


def bytes_value(value):
    match = re.fullmatch(r"\s*([0-9.]+)\s*(B|kB|KB|MB|GB|TB|KiB|MiB|GiB|TiB)\s*", value)
    if match is None:
        raise ValueError("unrecognized Docker size")
    unit = match[2]
    base = 1024 if "i" in unit else 1000
    power = {"B": 0, "k": 1, "K": 1, "M": 2, "G": 3, "T": 4}[unit[0]]
    return round(float(match[1]) * base**power)


def file_size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def log_output(cid, previous, now):
    if previous is None or now <= previous:
        return None
    # Bound retained stdout and stderr even if the engine returns a log burst.
    try:
        proc = subprocess.Popen(("docker", "logs", "--tail", "1000", "--since", stamp(previous),
                                 "--until", stamp(now), cid), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        try:
            total, lines, deadline = 0, 0, time.monotonic() + 3
            while time.monotonic() < deadline:
                if not select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                block = os.read(proc.stdout.fileno(), 16384)
                if not block:
                    return total if proc.wait(timeout=1) == 0 else None
                total += len(block)
                lines += block.count(b"\n")
                if total > 262144 or lines >= 1000:
                    break
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def cgroup_io(container):
    pid = container.get("host_pid")
    if not pid:
        return None
    base = Path("/sys/fs/cgroup")
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if not line.startswith("0::/"):
                continue
            path = (base / line.removeprefix("0::/")).resolve()
            if base not in path.parents or container["id"] not in path.name:
                return None
            totals = Counter()
            for device in (path / "io.stat").read_text().splitlines():
                values = dict(item.split("=", 1) for item in device.split()[1:])
                totals.update(read=int(values.get("rbytes", 0)), written=int(values.get("wbytes", 0)))
            return totals if totals else None
    except (OSError, ValueError):
        pass
    return None


def resources(root, day, container, previous, now):
    files = {}
    for key, path in (("market", root / "data" / (day + ".sqlite")),
                      ("runtime", root / "data/collector-runtime.sqlite"),
                      ("stock", root / "stock-data" / (day + ".sqlite"))):
        files[key] = file_size(path)
        for suffix in ("wal", "shm", "journal"):
            files[key + "_" + suffix] = file_size(path.with_name(path.name + "-" + suffix))
    cid = container.get("id")
    result = {"file_bytes": files, "docker_log_file_bytes": None, "log_output_bytes": None}
    try:
        result["disk_free_bytes"] = shutil.disk_usage(root).free
    except OSError:
        result["disk_free_bytes"] = None
    if container["state"] != "running":
        return result, None
    error = None
    try:
        row = json.loads(docker("stats", "--no-stream", "--format", "{{json .}}", cid))
        result["cpu_percent"] = float(row["CPUPerc"].rstrip("%"))
        result["memory_bytes"] = bytes_value(row["MemUsage"].split("/")[0])
        for field, first, second in (("NetIO", "network_rx_bytes", "network_tx_bytes"),
                                     ("BlockIO", "block_read_bytes", "block_write_bytes")):
            result[first], result[second] = [bytes_value(part) for part in row[field].split("/")]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        error = "docker_stats"
    result["block_io_basis"] = "rounded_docker_stats"
    if exact := cgroup_io(container):
        result.update(block_read_bytes=exact["read"], block_write_bytes=exact["written"],
                      block_io_basis="cgroup_v2_io.stat")
    try:
        log_path = docker("inspect", "--format", "{{.LogPath}}", cid)
        if log_path and Path(log_path).is_absolute():
            result["docker_log_file_bytes"] = file_size(Path(log_path))
    except (OSError, subprocess.SubprocessError):
        pass
    before = previous and previous.get("container") or {}
    if (before.get("id"), before.get("started"), before.get("restart_count")) == (
            cid, container.get("started"), container.get("restart_count")):
        result["log_output_bytes"] = log_output(cid, previous["observed_us"], now)
    return result, error


def watermarks(root, day):
    errors, result = [], {}
    try:
        with Store(root / "data")._validated_snapshot(day, schema_version=2) as db:
            row = db.execute("SELECT id,committed_us,run_id FROM market_bars ORDER BY id DESC LIMIT 1").fetchone()
            result["market"] = tuple(row) if row else None
    except READ_ERRORS:
        if (root / "data" / (day + ".sqlite")).exists():
            errors.append("market_read")
    try:
        with read_only(root / "stock-data" / (day + ".sqlite")) as db:
            quote = db.execute("SELECT max(id) FROM quotes").fetchone()[0]
            row = db.execute("SELECT id,committed_ms,run_id FROM batches ORDER BY id DESC LIMIT 1").fetchone()
            result["stock"] = {"max_quote_id": quote, "latest_batch": tuple(row) if row else None}
    except FileNotFoundError:
        pass
    except READ_ERRORS:
        errors.append("stock_read")
    return result, errors


def read_records(path):
    try:
        with path.open() as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        yield value
                except ValueError:
                    continue
    except FileNotFoundError:
        pass


def last_sample(state, day):
    candidates = [path for path in (state / "observations").glob("*/samples.jsonl")
                  if path.parent.name <= day]
    for path in sorted(candidates, reverse=True):
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 524288))
            for line in reversed(stream.read().splitlines()):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return None


@contextmanager
def lock(state, name):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / name).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def append(path, rows):
    data = "".join(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n" for row in rows)
    if data:
        with path.open("a+b") as stream:
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            stream.write(data.encode())
    return len(data.encode())


def gap_event(previous, current):
    if not previous:
        return None
    elapsed = current["slot_us"] - previous["slot_us"]
    if elapsed < 0:
        return {"kind": "clock_regressed", "start_us": current["slot_us"],
                "end_us": previous["slot_us"], "at_us": current["observed_us"], "cause": "UNKNOWN"}
    changed_boot = previous.get("boot_id") != current.get("boot_id")
    if elapsed <= previous["next_due_us"] - previous["slot_us"] and not changed_boot:
        return None
    elapsed_wall = current["observed_us"] - previous["observed_us"]
    elapsed_monotonic = current["monotonic_us"] - previous["monotonic_us"]
    elapsed_boot = current["boottime_us"] - previous["boottime_us"]
    if changed_boot:
        cause = "host_restarted"
    elif elapsed_boot - elapsed_monotonic > 30 * SECOND:
        cause = "host_suspended"
    elif abs(elapsed_wall - elapsed_boot) > 30 * SECOND:
        cause = "UNKNOWN_host_clock_or_vm_pause"
    else:
        cause = "UNKNOWN_scheduler_or_host"
    return {"kind": "sampling_gap", "start_us": previous["next_due_us"], "end_us": current["slot_us"],
            "wall_elapsed_us": elapsed_wall, "cause": cause}


def observe(config, now, *, force=False):
    phase, cadence, boundary, due = schedule(now, calendar_day(now.date()))
    if not due and not force:
        return None
    root, state = config["deployment_root"], config["state"]
    day, slot = now.strftime("%Y%m%d"), us(now) // MINUTE * MINUTE
    with lock(state, ".observe-lock"):
        require_writable(config, us(now))
        previous = last_sample(state, day)
        if previous and previous["slot_us"] == slot and not force:
            return None
        start_cpu = time.process_time_ns()
        started = time.monotonic_ns()
        current = {"schema": 1, "observer_revision": config["revision"], "observed_us": us(now),
                   "slot_us": slot, "phase": phase, "cadence_minutes": cadence, "boundary": boundary,
                   "next_due_us": next_due(slot, calendar_day(now.date())),
                   "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                   "monotonic_us": started // 1000,
                   "boottime_us": time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000}
        if "session_id" in config:
            current["session_id"] = config["session_id"]
        container, error = target_container(config["project"], config["service"])
        current["container"] = container
        errors = [error] if error else []
        alerts = []
        processes = {}
        if container["state"] == "running":
            if container["image_sha"] != config["image_sha"]:
                alerts.append("unexpected_image")
            current["session_container"] = session_container(config, container)
            if current["session_container"] == "foreign":
                alerts.append("unexpected_session_container")
            try:
                output = json.loads(docker("exec", container["id"], "/usr/bin/python3",
                                           "/opt/deployment/container_runtime.py", "status"))
                for role in ("collector", "stock"):
                    started_role = output[role]
                    processes[role] = {k: started_role.get(k) for k in ("pid", "started_us", "state")}
                    if started_role["state"] != "running":
                        alerts.append(role + "_process_abnormal")
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                errors.append("process_evidence_unavailable")
        elif container["state"] not in ("UNKNOWN", "docker_stopped"):
            alerts.append("container_" + container["state"])
        current["processes"] = processes
        try:
            runtime = read_runtime_status(root / "data")
        except READ_ERRORS:
            runtime = None
        state_ctp = diagnostic(runtime)
        ctp = dict(runtime[0]) if runtime else {}
        ctp.update(heartbeat_current=state_ctp["process_alive"], runtime_state=state_ctp["status"])
        current["ctp"] = ctp
        if not ctp["heartbeat_current"] and container["state"] == "running":
            (alerts if runtime is not None else errors).append("ctp_runtime_" + ctp["runtime_state"])
        stock = stock_status(root / "stock-data")
        current["stock"] = {key: stock.get(key) for key in STOCK_FIELDS}
        latest = stock.get("latest_batch") or {}
        current["stock"]["latest_batch"] = {key: latest.get(key) for key in
                                             ("id", "outcome", "http_status", "requested_ms",
                                              "committed_ms", "valid_symbols")}
        if stock["status"] in ("unknown", "stale") and container["state"] == "running":
            (alerts if stock.get("run_id") else errors).append("stock_runtime_" + stock["status"])
        if phase == "continuous":
            if ctp["heartbeat_current"] and not ctp["logged_in"]:
                alerts.append("ctp_session_unavailable")
            if stock.get("quote_state") in ("unavailable", "all_invalid", "all_missing", "stale"):
                alerts.append("stock_quote_" + stock["quote_state"])
        try:
            universe = read_json(root / "data/.universe-status.json")
            current["universe_generation"] = universe.get("generation")
            current["universe_status"] = {key: universe.get(key) for key in
                                          ("updated_us", "requested_days", "source_current", "error")}
        except READ_ERRORS:
            current["universe_generation"] = None
        abnormal = sorted((row["instrument_id"], row["subscription"]) for row in runtime[1]
                          if row["subscription"] != "subscribed") if runtime else []
        current["subscription_signature"] = hashlib.sha256(json.dumps(
            [ctp.get("run_id"), ctp.get("connections"), ctp.get("logged_in"), abnormal]
        ).encode()).hexdigest() if runtime else None
        changed = not previous or current["subscription_signature"] != previous.get("subscription_signature")
        prior_probe = previous.get("subscription_probe") if previous and not changed else None
        current["subscription_probe"] = prior_probe
        pending = phase == "continuous" and ctp.get("logged_in") and any(
            state in ("pending", "not_sent") for _, state in abnormal)
        probe_due = pending and (prior_probe is None or (not prior_probe["confirmed"]
                                 and current["observed_us"] - prior_probe["first_us"] >= MINUTE))
        if runtime and ctp["heartbeat_current"] and (changed or probe_due or
                boundary or not previous or current.get("universe_generation") != previous.get("universe_generation")
                or ctp["run_id"] != (previous.get("ctp") or {}).get("run_id")):
            if pending:
                current["subscription_probe"] = {"first_us": prior_probe["first_us"] if prior_probe else
                                                 current["observed_us"], "confirmed": bool(prior_probe) and (
                                                     prior_probe["confirmed"] or probe_due)}
            _, reception, _ = reception_snapshot(root / "data", ctp, {r["instrument_id"] for r in runtime[1]})
            current["instruments"] = {row["instrument_id"]: [
                row["subscription"], row["ticks_received"], row["late_callbacks"],
                reception.get(row["instrument_id"], (None, None))[0] if reception is not None else None,
            ] for row in runtime[1]}
        current["watermarks"], read_errors = watermarks(root, day)
        errors.extend(read_errors)
        current["resources"], error = resources(root, day, container, previous, current["observed_us"])
        if error:
            errors.append(error)
        # A state read may see a concurrent writer advancing after the timer fired.
        current["captured_through_us"] = time.time_ns() // 1000
        current["elapsed_us"] = (time.monotonic_ns() - started) // 1000
        current["observer_cpu_us"] = (time.process_time_ns() - start_cpu) // 1000
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        current["observer_child_cpu_us"] = round((children.ru_utime + children.ru_stime) * SECOND)
        current["observer_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        current["observer_child_peak_rss_bytes"] = children.ru_maxrss * 1024
        current["measurement_errors"] = sorted(set(errors))
        current["collector_alerts"] = sorted(set(alerts))
        current["outcome"] = ("failed" if not ctp.get("run_id") and not stock.get("run_id")
                              and container["state"] == "UNKNOWN" else "partial" if errors else "success")
        # Persist only changed error events plus rolling first/last/count in the latest sample.
        prior = previous.get("active_errors", {}) if previous else {}
        current["active_errors"] = {key: {"first_us": prior.get(key, {}).get("first_us", current["observed_us"]),
                                           "last_us": current["observed_us"],
                                           "count": prior.get(key, {}).get("count", 0) + 1}
                                    for key in sorted(set(errors + alerts))}
        events = [{"kind": "error_started", "error": key, "at_us": current["observed_us"]}
                  for key in current["active_errors"].keys() - prior.keys()]
        events.extend({"kind": "error_recovered", "error": key, "at_us": current["observed_us"], **prior[key]}
                      for key in prior.keys() - current["active_errors"].keys())
        if gap := gap_event(previous, current):
            events.append(gap)
        old_signature = previous.get("signature") if previous else None
        signature = {"container": [container.get(key) for key in
                                   ("id", "state", "health", "restart_count", "image_sha", "started")],
                     "ctp": [ctp.get(key) for key in ("run_id", "connected", "logged_in")],
                     "stock": current["stock"]["run_id"],
                     "processes": processes, "phase": phase}
        old_container = previous.get("container", {}) if previous else {}
        if (current.get("session_container") == "recovered"
                and (container["id"], container["started"]) != (old_container.get("id"), old_container.get("started"))):
            events.append({"kind": "container_recovered", "at_us": current["observed_us"],
                           "previous": {key: old_container.get(key) for key in ("id", "started", "restart_count")},
                           "current": {key: container[key] for key in ("id", "started", "restart_count")},
                           "processes": processes, "runs": {"ctp": ctp.get("run_id"),
                                                             "stock": current["stock"]["run_id"]}})
        if signature != old_signature:
            events.append({"kind": "state_change", "at_us": current["observed_us"],
                           "previous": old_signature, "current": signature})
        if "instruments" in current:
            current["instrument_evidence_basis"] = "current subscription and cumulative Run counters"
        current["signature"] = signature
        out = state / "observations" / day
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        if "session_id" in config:
            for event in events:
                event["session_id"] = config["session_id"]
        append(out / "samples.jsonl", [current])
        append(out / "events.jsonl", events)
        return {"outcome": current["outcome"], "slot": stamp(slot), "errors": sorted(set(errors)),
                "alerts": current["collector_alerts"], "elapsed_us": current["elapsed_us"],
                "observer_revision": config["revision"],
                **({"session_id": config["session_id"]} if "session_id" in config else {})}


def distribution(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    return {"samples": len(values), "median": statistics.median(values),
            "p95": values[(95 * len(values) + 99) // 100 - 1], "max": values[-1]}


def resource_report(samples, evidence_bytes):
    rows = [row for row in samples if "resources" in row]
    file_growth = {}
    file_peaks = {}
    if rows:
        first, last = (row["resources"]["file_bytes"] for row in (rows[0], rows[-1]))
        for key in first.keys() & last.keys():
            values = [row["resources"]["file_bytes"][key] for row in rows
                      if row["resources"]["file_bytes"].get(key) is not None]
            file_peaks[key] = max(values, default=None)
            file_growth[key] = (last[key] - first[key] if first[key] is not None
                                and last[key] is not None else None)
    deltas = {}
    totals = Counter()
    for a, b in zip(rows, rows[1:]):
        phase = a["phase"] if b["phase"] == a["phase"] else "boundary"
        ident = ("id", "started", "restart_count")
        if (a["container"].get("id") is None or any(a["container"].get(key) != b["container"].get(key)
               for key in ident) or b["slot_us"] > a["next_due_us"]):
            continue
        entry = deltas.setdefault(phase, Counter())
        entry["measured_elapsed_us"] += b["observed_us"] - a["observed_us"]
        for key in ("block_write_bytes", "block_read_bytes", "network_rx_bytes", "network_tx_bytes"):
            if key.startswith("block_") and a["resources"].get("block_io_basis") != b["resources"].get("block_io_basis"):
                continue
            left, right = a["resources"].get(key), b["resources"].get(key)
            if left is not None and right is not None and right >= left:
                entry[key] += right - left
                entry[key + "_intervals"] += 1
                totals[key] += right - left
        for key in ("market", "runtime", "stock", "market_wal", "runtime_wal", "stock_wal"):
            left, right = (r["resources"]["file_bytes"].get(key) for r in (a, b))
            if left is not None and right is not None:
                entry[key + "_growth_bytes"] += right - left
    log_outputs = [r["resources"]["log_output_bytes"] for r in rows
                   if r["resources"].get("log_output_bytes") is not None]
    growth_values = [file_growth.get(k) for k in ("market", "runtime", "stock")]
    growth = sum(growth_values) if len(rows) >= 2 and None not in growth_values else None
    if growth is not None:
        growth += evidence_bytes
    temporary = sum(value for key, value in file_peaks.items() if key.endswith(("wal", "journal"))
                    and value is not None)
    return {
        "samples": len(rows), "first_us": rows[0]["observed_us"] if rows else None,
        "last_us": rows[-1]["observed_us"] if rows else None,
        "distributions": {key: distribution([r.get(key, r["resources"].get(key)) for r in rows])
                          for key in (*HOST_FIELDS, "observer_child_cpu_us", "observer_child_peak_rss_bytes")},
        "file_growth_bytes": file_growth, "file_peak_bytes": file_peaks,
        "file_latest_bytes": rows[-1]["resources"]["file_bytes"] if rows else {},
        "docker_counters_delta_bytes": dict(totals), "deltas_by_phase": deltas,
        "docker_counters_basis": {
            "block": sorted({r["resources"]["block_io_basis"] for r in rows
                             if r["resources"].get("block_io_basis")}),
            "network": "rounded Docker CLI counters",
            "identity": "matching container start/restart identity",
        },
        "docker_log_file_bytes": distribution([r["resources"].get("docker_log_file_bytes") for r in rows]),
        "docker_log_output_bytes": sum(log_outputs) if log_outputs else None,
        "docker_log_output_measured_intervals": len(log_outputs),
        "observation_evidence_bytes": evidence_bytes,
        "retained_growth_bytes": growth, "temporary_file_peak_bytes": temporary if rows else None,
        "write_attribution": "UNKNOWN: container-level IO includes journal rewrites, checkpoints, logs and other writes",
    }
