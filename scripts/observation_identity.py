"""Associate the observed formal deployment with persisted trading-session evidence."""
from collections import defaultdict

from scripts.observation_audit import at
from scripts.observation_session import read_time

CONTAINER_FIELDS = ("id", "image_sha", "started", "restart_count")
ROLES = {"ctp": "collector", "stock": "stock"}


def session_container(config, container):
    session = config.get("session") if "session_id" in config else None
    if not session or not container.get("id") or not container.get("started"):
        return None
    if (container["id"], container["started"]) == (session["container_id"], session["container_started"]):
        return "initial"
    try:
        if (container.get("running_count") == 1 and container.get("image_sha") == config["image_sha"]
                and container.get("revision") == config["collection_revision"]
                and read_time(container["started"]) > session["started_us"]):
            return "recovered"
    except (KeyError, ValueError):
        pass
    return "foreign"


def assess_identity(config, day, samples, ctp, stock, runtime, required_slots):
    opening = at(day, 9, 30)
    close = at(day, 15, 40)
    scoped = [row for row in samples if at(day, 9, 15) <= row["slot_us"] <= close]
    conflicts = defaultdict(list)
    missing = defaultdict(list)
    deployments = set()
    source_runs = {name: set() for name in ROLES}
    processes = {name: set() for name in ROLES}
    for row in scoped:
        slot = row["slot_us"]
        container = row.get("container", {})
        fields = tuple(container.get(k) for k in CONTAINER_FIELDS)
        state = container.get("state")
        health = container.get("health")
        count = container.get("running_count")
        revision = container.get("revision")
        if state not in (None, "UNKNOWN", "running") or (count is not None and count != 1):
            conflicts["formal_container_not_unique_and_running"].append(slot)
        if health in ("unhealthy", "starting") or container.get("oom_killed"):
            conflicts["formal_container_unhealthy"].append(slot)
        relation = session_container(config, container)
        if relation == "foreign":
            conflicts["formal_container_outside_session"].append(slot)
        elif relation == "recovered" and at(day, 0) <= read_time(container["started"]) <= close:
            conflicts["formal_container_restarted_on_date"].append(slot)
        if container.get("image_sha") and container["image_sha"] != config["image_sha"]:
            conflicts["formal_image_mismatch"].append(slot)
        if revision and config.get("collection_revision") and revision != config["collection_revision"]:
            conflicts["formal_oci_revision_mismatch"].append(slot)
        if (not all(field is not None for field in fields) or state is None or count is None
                or type(fields[-1]) is not int or health != "healthy" or not config.get("collection_revision")
                or revision in ("<no value>", "none", None)):
            missing["formal_container_identity_unverified"].append(slot)
        elif slot >= opening:
            deployments.add((*fields, revision))
        if slot < opening:
            continue

        for name, role in ROLES.items():
            process = row.get("processes", {}).get(role, {})
            source = row.get(name, {})
            pid, started = process.get("pid"), process.get("started_us")
            run = source.get("run_id")
            heartbeat = source.get("heartbeat_us") if name == "ctp" else source.get("heartbeat_ms")
            scale = 1 if name == "ctp" else 1000
            if process.get("state") not in (None, "running"):
                conflicts[name + "_process_not_running"].append(slot)
            if type(pid) is not int or pid <= 0 or type(started) is not int or started <= 0:
                missing[name + "_process_identity_unverified"].append(slot)
            else:
                processes[name].add((pid, started))
            if not run or not source.get("heartbeat_current") or type(heartbeat) is not int:
                missing[name + "_run_heartbeat_unverified"].append(slot)
                continue
            if type(started) is int and (heartbeat * scale + scale - 1 < started):
                conflicts[name + "_heartbeat_predates_process"].append(slot)
            source_runs[name].add(run)
    for slot in sorted(required_slots - {row["slot_us"] for row in scoped}):
        missing["formal_identity_sample_missing"].append(slot)
    if len(deployments) > 1:
        conflicts["formal_container_identity_changed"] = sorted({row["slot_us"] for row in scoped})
    for name in ROLES:
        if len(processes[name]) > 1:
            conflicts[name + "_process_restarted"] = [str(identity) for identity in sorted(processes[name])]
        if len(source_runs[name]) > 1:
            conflicts[name + "_observed_run_changed"] = sorted(source_runs[name])

    unverified = []
    for label, source, name in (("market", ctp, "ctp"), ("runtime", runtime, "ctp"), ("stock_storage", stock, "stock")):
        spans = source.get("active_run_spans", {})
        if source["status"] != "read" or not spans or not source_runs[name]:
            unverified.append(label + "_run_evidence_unavailable")
        extra = set(spans) - source_runs[name]
        if extra and source_runs[name]:
            conflicts[label + "_run_conflict"].extend(sorted(extra))
        if len(processes[name]) == 1:
            _, started = next(iter(processes[name]))
            for run, span in spans.items():
                # Stock is timestamped in whole milliseconds.
                if span["first_us"] + (999 if name == "stock" else 0) < started:
                    conflicts[label + "_fact_predates_process"].append(run)
    transitions = []
    previous = {}
    for row in scoped:
        for name, role in ROLES.items():
            process = row.get("processes", {}).get(role, {})
            instance = (process.get("pid"), process.get("started_us"), row.get(name, {}).get("run_id"))
            if all(instance) and previous.get(name, instance) != instance:
                transitions.append({"source": name, "at_us": row["slot_us"],
                                    "phase": "pre_open" if row["slot_us"] < opening else "trading_day",
                                    "before": previous[name], "after": instance})
            if all(instance):
                previous[name] = instance
    runtime_lifetimes = {row["run_id"]: row for row in runtime.get("runs", ())}
    for run, span in runtime.get("active_run_spans", {}).items():
        lifetime = runtime_lifetimes.get(run)
        if lifetime is None:
            unverified.append("runtime_run_lifetime_unverified")
        elif (span["first_us"] < lifetime["started_us"] or
              lifetime["ended_us"] is not None and span["last_us"] > lifetime["ended_us"]):
            conflicts["runtime_fact_outside_run_lifetime"].append(run)
    for run, span in ctp.get("active_run_spans", {}).items():
        lifetime = runtime_lifetimes.get(run)
        if lifetime and (span["first_us"] < lifetime["started_us"] or
                         lifetime["ended_us"] is not None and span["last_us"] > lifetime["ended_us"]):
            conflicts["market_fact_outside_run_lifetime"].append(run)

    sufficient = (len(deployments) == 1 and all(len(values) == 1 for values in
                  (*processes.values(), *source_runs.values())) and not missing and not unverified)
    return {
        "status": "FAIL" if conflicts else "PASS" if sufficient else "UNKNOWN",
        "conflicts": dict(conflicts), "missing": dict(missing), "unverified": sorted(set(unverified)),
        "process_transitions": transitions,
        "deployments": [list(row) for row in sorted(deployments)],
        "processes": {name: [list(row) for row in sorted(values)] for name, values in processes.items()},
        "runs": {name: sorted(values) for name, values in source_runs.items()},
    }
