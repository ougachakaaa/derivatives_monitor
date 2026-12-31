"""Real Docker deployment acceptance with isolated CTP and TickFlow TEST DOUBLE."""
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from scripts.cutover import check_locks, identity, project_objects, rollback
from scripts.sample_live import reconcile_stock
from data_provider.market_calendar import cffex_listing_day
from tests.wp2_scale import ROOT, manifest, port
from tests.wp3_docker_recovery import until

RELEASE = os.environ.get("DM_TEST_RELEASE", "0000000000000000000000000000000000000001")
RUNTIME = "/opt/deployment/container_runtime.py"


def run(*args, **kwargs):
    return subprocess.check_output(args, cwd=ROOT, text=True, **kwargs).strip()


def query(path, sql):
    try:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
            return db.execute(sql).fetchone()
    except sqlite3.Error:
        return None


def measured_state(project, data):
    ids = run("docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
    stats = run("docker", "stats", "--no-stream", "--format", "{{json .}}", *ids)
    market = data / "data/collector-runtime.sqlite"
    return {"stats": [json.loads(line) for line in stats.splitlines()],
            "ctp": query(market, "SELECT run_id,ticks_received,bars_written FROM current_status"),
            "data_bytes": sum(path.stat().st_size for path in data.rglob("*") if path.is_file()),
            "log_bytes": sum(len(run("docker", "logs", cid, stderr=subprocess.STDOUT).encode()) for cid in ids)}


def legacy_measure(work, env, fixture, revision):
    directory = work / "legacy-scale"
    directory.mkdir()
    for name in ("data", "flow", "stock-config", "stock-data"):
        (directory / name).mkdir(mode=0o700)
    shutil.copy2(work / "config.ini", directory)
    shutil.copytree(work / "data/universe", directory / "data/universe", symlinks=True)
    (directory / "flow/control").write_text("normal\n")
    for name in ("config.json", "clock-anchor"):
        shutil.copy2(work / "stock-config" / name, directory / "stock-config")
    project = env["DM_PROJECT_NAME"] + "-legacy"
    override = directory / "override.json"
    source = json.loads(fixture.read_text())["services"]["monitor"]["volumes"]
    override.write_text(json.dumps({"services": {
        "collector": {
            "environment": {"LD_PRELOAD": "/opt/test/libfake_md.so:/opt/test/faults.so",
                            "DM_TEST_SCENARIO": "wp3-recovery", "DM_TEST_CONTROL": "/app/flow/control"},
            "volumes": [mount.replace("/roles/collector", "") for mount in source[:2]],
        },
        "universe": {"entrypoint": ["/bin/sleep", "600"], "command": []},
        "stock-collector": {
            "entrypoint": ["python", "/test/stock_docker_double.py"], "command": ["run"],
            "environment": {"PYTHONPATH": "/app"},
            "volumes": [source[2].replace("/roles/stock", "")],
        },
    }}))
    compose = ("docker", "compose", "--project-directory", str(ROOT), "-p", project,
               "-f", "tests/compose-five.yaml", "-f", str(override))
    legacy_env = dict(env, DM_IMAGE_TAG=revision, COLLECTOR_DIR=str(directory),
                      QUERY_PORT=port(), DASHBOARD_PORT=port())
    try:
        start = time.monotonic()
        run(*compose, "up", "--wait", "--wait-timeout", "75", "--no-build", "--pull", "never", env=legacy_env)
        startup = time.monotonic() - start
        samples = measure_window(project, directory)
        legacy = [identity(item) for item in project_objects(project)]
        ids = [row["id"] for row in legacy]
        run("docker", "stop", "--time", "60", *ids)
        check_locks(directory)
        run("docker", "update", "--restart=no", *ids)
        new_env = dict(legacy_env, DM_IMAGE_TAG=RELEASE, DM_PROJECT_NAME=project)
        new = ("docker", "compose", "-p", project, "-f", "compose.yaml", "-f", str(fixture))
        try:
            run(*new, "up", "--wait", "--wait-timeout", "75", "--no-build", "--pull", "never", env=new_env)
            running = [item for item in project_objects(project) if item["State"]["Running"]]
            assert len(running) == 1 and running[0]["Config"]["Labels"]["com.docker.compose.service"] == "monitor"
            record = directory / "rollback.json"
            record.write_text(json.dumps({"project": project, "directory": str(directory),
                                          "legacy": legacy, "target_sha": RELEASE}))
            rollback(record, project, directory)
            assert {item["Id"] for item in project_objects(project) if item["State"]["Running"]} == set(ids)
        finally:
            run(*new, "down", "--timeout", "60", env=new_env)
        return {"startup_seconds": startup, "samples": samples, "isolated_rollback": "passed"}
    finally:
        subprocess.run((*compose, "down", "--timeout", "60"), env=legacy_env, cwd=ROOT, check=False)


def measure_window(project, directory):
    snapshots = [measured_state(project, directory)]
    for _ in range(2):
        time.sleep(5)
        snapshots.append(measured_state(project, directory))
    return snapshots


def main():
    assert re.fullmatch(r"[0-9a-f]{40}", RELEASE)
    parent = ROOT / "artifacts"
    parent.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="wp4rs-", dir=parent))
    project = "dm-" + work.name
    for folder in ("data", "flow", "stock-config", "stock-data"):
        (work / folder).mkdir(mode=0o700)
    (work / "config.ini").write_text(
        "# TEST DOUBLE\n[config]\nFrontMdAddr=tcp://127.0.0.1:1\n"
        "DataDirectory=data\nFlowPath=flow\nConnectTimeoutSeconds=2\nRetryIntervalSeconds=1\n")
    (work / "config.ini").chmod(0o600)
    (work / "flow/control").write_text("normal\n")
    (work / "stock-config/config.json").write_text(
        '{"enabled":true,"symbols":["300302.SZ","300676.SZ","301150.SZ","300100.SZ","603618.SH"],"interval_seconds":7}')
    (work / "stock-config/clock-anchor").write_text(str(time.monotonic_ns() // 1_000_000))
    sleeper = work / "universe.py"
    sleeper.write_text("import sys, time\nif len(sys.argv) > 1: sys.exit(3)\nwhile True:\n    time.sleep(1)\n")
    manifest(work / "data", ["IF2701", "IH2701", "IC2701", "IM2701", "IO2701-C-4000",
                            "HO2701-C-3000", "MO2701-C-7000"], cffex_listing_day())
    faults = work / "faults.so"
    run("cc", "-shared", "-fPIC", "-O2", "-o", str(faults), "tests/wp3_faults.c", "-ldl")
    override = work / "override.json"
    override.write_text(json.dumps({"services": {"monitor": {
        "environment": {
            "DM_TEST_MARKET_PHASE": "active",
            "DM_TEST_COLLECTOR_PRELOAD": "/opt/test/libfake_md.so:/opt/test/faults.so",
            "DM_TEST_COLLECTOR_DM_TEST_SCENARIO": "wp3-recovery",
            "DM_TEST_COLLECTOR_DM_TEST_CONTROL": "/app/flow/control",
            "DM_TEST_STOCK_RUNNER": "/test/stock_docker_double.py",
            "DM_TEST_UNIVERSE_RUNNER": "/test/universe.py",
        },
        "volumes": [
            f"{ROOT}/collector/build/Release/libfake_md.so:/roles/collector/opt/test/libfake_md.so:ro",
            f"{faults}:/roles/collector/opt/test/faults.so:ro",
            f"{ROOT}/tests/stock_docker_double.py:/roles/stock/test/stock_docker_double.py:ro",
            f"{sleeper}:/roles/universe/test/universe.py:ro",
        ],
    }}}))
    query_port, dashboard_port = port(), port()
    env = dict(os.environ, COLLECTOR_DIR=str(work), COLLECTOR_UID=str(os.getuid()),
               COLLECTOR_GID=str(os.getgid()), DM_PROJECT_NAME=project,
               DM_COMPOSE_OVERRIDE=str(override), DM_IMAGE_TAG=RELEASE,
               QUERY_PORT=str(query_port), DASHBOARD_PORT=str(dashboard_port))
    compose = ("docker", "compose", "-p", project, "-f", "compose.yaml", "-f", str(override))
    started = time.time()
    event_path = work / "docker-events.log"
    event_stream = event_path.open("w")
    events = subprocess.Popen((
        "docker", "events", "--since", str(int(started)),
        "--filter", "type=container", "--filter", f"label=com.docker.compose.project={project}",
        "--filter", "event=create", "--filter", "event=start", "--filter", "event=die",
        "--filter", "event=stop", "--filter", "event=destroy", "--filter", "event=restart",
        "--format", "{{.Action}}"), cwd=ROOT, stdout=event_stream)
    cid = None

    def deploy(*args):
        return run("./scripts/deploy.sh", *args, env=env)

    def ids():
        return run("docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}").split()

    def processes():
        return json.loads(run("docker", "exec", cid, "/usr/bin/python3", RUNTIME, "status"))

    def runtime():
        return query(work / "data/collector-runtime.sqlite",
                     "SELECT run_id,ticks_received,bars_written FROM current_status")

    def fault(role, sig="KILL"):
        run("docker", "exec", cid, "/bin/sh", "-c", 'kill -s "$1" "$2"',
            "--", sig, str(processes()[role]["pid"]))

    def assert_web():
        for url in (f"http://127.0.0.1:{dashboard_port}/", f"http://127.0.0.1:{dashboard_port}/api/health",
                    f"http://127.0.0.1:{query_port}/docs"):
            with urlopen(url, timeout=3) as response:
                assert response.status == 200 and response.read(100)

    try:
        assert run(*compose, "config", "--services", env=env) == "monitor"
        begin = time.monotonic()
        deploy("up", RELEASE)
        startup = time.monotonic() - begin
        cid = ids()[0]
        assert len(ids()) == 1
        stock_status = work / "stock-data/status.json"
        until("unconfigured stock", lambda: stock_status.exists() and
              json.loads(stock_status.read_text())["status"] == "unconfigured")
        first = until("CTP committed", lambda: (sample := runtime()) and sample[2] and sample)
        initial = processes()
        deploy("up", RELEASE)
        assert ids() == [cid]
        assert_web()
        browser = json.loads(run("node", "dashboard/tests/deployed.mjs",
                                 f"http://127.0.0.1:{dashboard_port}", f"http://127.0.0.1:{query_port}"))
        performance = None
        if revision := os.environ.get("DM_BASELINE_SHA"):
            performance = {"single": {"startup_seconds": startup, "samples": measure_window(project, work)},
                           "legacy": legacy_measure(work, env, override, revision)}
        uid = f"{os.getuid()}:{os.getgid()}"
        run("docker", "exec", cid, "chroot", f"--userspec={uid}", "/roles/collector",
            "/usr/bin/python3", "-c",
            "assert all(len(open(path, 'rb').read(1)) == 1 for path in ('/dev/urandom','/dev/random'))")
        # Exercise the credentials and database paths with the same filesystem root
        # and effective identity as each web entrypoint.
        for role in ("query", "dashboard"):
            check = ("! test -e /app/config.ini && ! test -e /stock-config/tickflow.key && "
                     "! test -e /stock-data && ! touch /data/test-write")
            run("docker", "exec", cid, "chroot", f"--userspec={uid}", f"/roles/{role}", "/bin/sh", "-ec", check)
        key = work / "stock-config/tickflow.key"
        key.write_text("TEST-DOUBLE\n")
        key.chmod(0o600)
        deploy("stock-restart")
        until("stock SQLite commit", lambda: query(work / "stock-data/20261230.sqlite",
                                                   "SELECT COUNT(*) FROM quotes") == (5,))
        assert len(deploy("stock-export", "20261230").splitlines()) >= 6
        assert reconcile_stock(work, "20261230")["status"] == "matched"
        try:
            check_locks(work)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("live CTP writer lock was not held")
        stock_pid = processes()["stock"]["pid"]
        fault("stock")
        until("stock crash recovery", lambda: (new := processes()["stock"]["pid"]) and new != stock_pid)
        stock_pid = processes()["stock"]["pid"]
        run("docker", "exec", cid, "/usr/bin/python3", "-c", "import os, signal, sys; "
            "os.kill(int(sys.argv[1]), signal.SIGSTOP)", str(stock_pid))
        until("stock stalled PID recovery", lambda: (new := processes()["stock"]["pid"]) and new != stock_pid, 85)
        assert "service=stock event=main_loop_stale" in run("docker", "logs", cid, stderr=subprocess.STDOUT)
        for role in ("query", "dashboard"):
            prior = processes()[role]["pid"]
            fault(role)
            until(role + " recovery", lambda: (new := processes()[role]["pid"]) and new != prior)
        until("Web recovery", lambda: _web_ready(assert_web))
        assert processes()["collector"]["pid"] == initial["collector"]["pid"]
        later = until("same CTP Run still committing",
                      lambda: (row := runtime()) and row[0] == first[0] and row[2] > first[2] and row)
        assert later[1] > first[1]
        control = work / "flow/control"
        control.write_text("stall\n")
        until("main-loop stalled with callbacks",
              lambda: "event=test_double_callback_during_stall" in
              run("docker", "logs", cid, stderr=subprocess.STDOUT))
        until("watchdog acted", lambda: "event=watchdog_runtime_failed" in
              run("docker", "logs", cid, stderr=subprocess.STDOUT))
        control.write_text("normal\n")
        replacement = until("watchdog recovery", lambda: (row := runtime()) and
                            row[0] != first[0] and row[2] and row, 90)
        assert ids() == [cid] and replacement[0] != first[0]
        assert "event=watchdog_runtime_failed" in run("docker", "logs", cid, stderr=subprocess.STDOUT)
        day = max(file.stem for file in (work / "data").glob("20*.sqlite"))
        deploy("verify", day)
        deploy("evidence", day)
        deploy("status")
        failed_refresh = subprocess.run(("./scripts/deploy.sh", "refresh-universe"), env=env,
                                        cwd=ROOT, capture_output=True, timeout=30, check=False)
        assert failed_refresh.returncode == 3
        assert processes()["collector"]["pid"] and runtime()[0] == replacement[0]
        before = event_path.read_text().splitlines()
        assert before.count("create") == 1, before
        prior_restart_count = int(run("docker", "inspect", "--format", "{{.RestartCount}}", cid))
        supervisor_exit = subprocess.run(
            ("docker", "exec", cid, "/usr/bin/python3", "-c",
             "import os, pathlib, signal; "
             "os.kill(int(pathlib.Path('/proc/1/task/1/children').read_text().split()[0]), signal.SIGKILL)"),
            cwd=ROOT, capture_output=True, timeout=15, check=False)
        until("Docker restart policy after supervisor exit",
              lambda: int(run("docker", "inspect", "--format", "{{.RestartCount}}", cid)) > prior_restart_count, 40)
        assert ids() == [cid], supervisor_exit.stderr
        until("HTTP after Docker restart", lambda: _web_ready(assert_web))
        run(*compose, "up", "-d", "--no-build", "--pull", "never", "--force-recreate", env=env)
        assert len(ids()) == 1 and cid != ids()[0]
        cid = ids()[0]
        until("after recreation", lambda: _web_ready(assert_web))
        future = work / "flow/clock-offset"
        future.write_text("86400\n")
        next_day = until("cross-day CTP partitions and commits",
                         lambda: next((file.stem for file in (work / "data").glob("20*.sqlite")
                                       if file.stem > day and
                                       (result := query(file, "SELECT COUNT(*) FROM market_bars")) and result[0]), None),
                         45)
        deploy("stop")
        assert not ids()
        deploy("verify", next_day)
        deploy("verify", day)
        assert query(work / "stock-data/20261230.sqlite", "SELECT COUNT(*) FROM quotes") == (5,)
        report = {"scope": "TEST DOUBLE", "project": project, "initial": initial,
                  "ctp": [first, later, replacement], "docker_events": event_path.read_text().splitlines(),
                  "test_duration_seconds": time.time() - started, "browser": browser,
                  "performance": performance}
        (work / "evidence.json").write_text(json.dumps(report, indent=2))
        print(f"PASS: real single-container lifecycle, recovery, retention and permission tests: {work}")
    finally:
        events.terminate()
        events.wait(timeout=5)
        event_stream.close()
        if not cid and ids():
            cid = ids()[0]
        if cid:
            (work / "container.log").write_text(run("docker", "logs", cid, stderr=subprocess.STDOUT))
        subprocess.run((*compose, "down", "--timeout", "60"), env=env, cwd=ROOT, check=False)
        print(f"TEST DOUBLE artifacts: {work}")


def _web_ready(check):
    try:
        check()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
