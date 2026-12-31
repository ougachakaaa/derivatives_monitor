#!/usr/bin/env python3
"""Run the managed deployment and its bounded, container-local operations."""
import dataclasses
from datetime import datetime
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import docker_watchdog as watchdog


ROLE_ROOT = Path("/roles")
CONTROL = "/run/monitor/control.sock"
ADMIN = {
    "preflight": ("collector", ("/opt/collector/data_collector", "--config", "/app/config.ini",
                                "--managed-universe", "--check-config")),
    "refresh-universe": ("universe", ("/usr/local/bin/python", "collector/scripts/universe.py",
                                      "--data-dir", "/data")),
}
SERVICES = {
    "collector": ADMIN["preflight"][1][:-1],
    "universe": (*ADMIN["refresh-universe"][1], "--watch"),
    "stock": ("/usr/local/bin/python", "-m", "stock_collector", "run"),
    "query": ("/app/.venv/bin/uvicorn", "query.app:app", "--host", "0.0.0.0",
              "--port", "8000", "--no-proxy-headers"),
    "dashboard": ("/usr/sbin/nginx", "-e", "stderr", "-g", "daemon off;"),
}


def collector_phase(now, directory):
    from data_provider.market_calendar import Calendar
    try:
        calendar = Calendar(directory / f"{now.year}.json")
        if not calendar.start <= now.date() <= calendar.end:
            return "unknown"
        today = now.strftime("%Y%m%d")
        trading = any(day["trading_day"] == today for day in calendar.data["exchanges"]["CFFEX"]["days"])
    except (OSError, ValueError, KeyError):
        return "unknown"
    minute = now.hour * 60 + now.minute
    if not trading or minute < 540 or minute > 940:
        return "closed"
    if minute < 570:
        return "preparation"
    return "lunch" if 690 <= minute < 775 else "active"


def publish_collector_phase(now, directory):
    phase = collector_phase(now, directory)
    if os.getenv("DM_TEST_COLLECTOR_PRELOAD") and os.getenv("DM_TEST_MARKET_PHASE") == "active":
        phase = "active"
    path = ROLE_ROOT / "collector/run/dm/market-phase"
    pending = path.with_suffix(".tmp")
    pending.write_text(f"{phase} {int(now.timestamp()) + 45}\n")
    pending.chmod(0o644)
    pending.replace(path)
    return phase


def spawn(role, command, *, env=None, inherited=(), stdout=None):
    uid, gid = (int(os.environ[key]) for key in ("COLLECTOR_UID", "COLLECTOR_GID"))
    if uid <= 0 or gid <= 0:
        raise ValueError("deployment requires a non-root runtime UID and GID")

    def enter_role():
        os.chroot(ROLE_ROOT / role)
        os.chdir("/" if role == "dashboard" else "/app")
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)

    child_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONUNBUFFERED": "1", "TZ": "Asia/Shanghai", "DATA_DIR": "/data"}
    if role == "collector":
        child_env["LD_LIBRARY_PATH"] = "/opt/collector"
    elif role == "stock":
        # The SDK resolves its cache home on import. The quote-only role's
        # application directory is read-only and independent of the host UID.
        child_env["HOME"] = "/app"
    if env:
        child_env.update(env)
    return subprocess.Popen(command, env=child_env, preexec_fn=enter_role, start_new_session=True,
                            stdin=subprocess.DEVNULL, pass_fds=inherited, stdout=stdout)


@dataclasses.dataclass
class Service:
    role: str
    command: tuple
    child: subprocess.Popen | None = None
    started: float = 0
    started_us: int = 0
    next_start: float = 0
    backoff: int = 10
    deadline: float | None = None
    kill_deadline: float | None = None
    requested_restart: bool = False
    progress: watchdog.Progress | None = None
    channel: socket.socket | None = None
    next_check: int = 0
    last_stock_progress: int = 0

    def start(self):
        self.started = time.monotonic()
        self.started_us = time.time_ns() // 1000
        env = {}
        # The isolation harness supplies explicitly mounted test doubles. Releases
        # have no test inputs mounted and no test environment in Compose.
        prefix = "DM_TEST_" + self.role.upper() + "_"
        if os.environ.get(prefix + "PRELOAD"):
            env["LD_PRELOAD"] = os.environ[prefix + "PRELOAD"]
            env.update({key.removeprefix(prefix): value for key, value in os.environ.items()
                        if key.startswith(prefix + "DM_TEST_")})
        if self.role in ("stock", "universe") and os.environ.get(prefix + "RUNNER"):
            command = ("/usr/local/bin/python", os.environ[prefix + "RUNNER"])
            env["PYTHONPATH"] = "/app"
            if self.role == "stock":
                command += ("run",)
        else:
            command = self.command
        if self.role in ("collector", "stock"):
            channel, child_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                with child_end:
                    now = time.monotonic_ns()
                    self.progress = watchdog.Progress(now) if self.role == "collector" else None
                    self.last_stock_progress = now
                    key = "DM_WATCHDOG_FD" if self.role == "collector" else "DM_STOCK_WATCHDOG_FD"
                    self.child = spawn(self.role, command,
                                       env={**env, key: str(child_end.fileno())},
                                       inherited=(child_end.fileno(),))
            except BaseException:
                channel.close()
                raise
            channel.setblocking(False)
            self.channel = channel
            self.next_check = 0
            if self.role == "collector":
                watchdog.log("spawn", supervisor_pid=os.getpid(), collector_pid=self.child.pid)
        else:
            self.child = spawn(self.role, command, env=env)
        print(f"service={self.role} event=started pid={self.child.pid}", flush=True)

    def stop(self, grace):
        if self.child and self.deadline is None:
            watchdog.signal_group(self.child, signal.SIGTERM)
            self.deadline = time.monotonic() + grace

    def check_progress(self):
        if self.channel is None or self.deadline is not None:
            return
        for _ in range(16):
            try:
                packet = self.channel.recv(256)
            except BlockingIOError:
                break
            if not packet:
                break
            if self.role == "stock":
                if packet == b"progress":
                    self.last_stock_progress = time.monotonic_ns()
            else:
                self.progress.accept(packet, time.monotonic_ns())
        now = time.monotonic_ns()
        if self.role == "stock":
            if now - self.last_stock_progress > 30 * watchdog.SECOND:
                print(f"service=stock event=main_loop_stale pid={self.child.pid}", flush=True)
                self.stop(18)
            return
        if now < self.next_check:
            return
        self.next_check = now + watchdog.CHECK_INTERVAL
        reason = self.progress.stale_reason(now)
        self.progress.failures = self.progress.failures + 1 if reason else 0
        if self.progress.failures >= 2:
            watchdog.log("runtime_failed", collector_pid=self.child.pid, reason=reason,
                         phase=self.progress.phase, run_id=self.progress.run or "-",
                         heartbeat_us=self.progress.heartbeat)
            self.stop(watchdog.FAULT_TERM)

    def schedule(self, now):
        self.next_start = now + self.backoff
        self.backoff = min(self.backoff * 2, 60)

    def tick(self, now, stopping):
        if self.child:
            if watchdog.exited(self.child):
                # Kill stragglers before reaping the session leader and reusing its PID.
                watchdog.signal_group(self.child, signal.SIGKILL)
                code = self.child.wait()
                print(f"service={self.role} event=exited pid={self.child.pid} code={code}", flush=True)
                self.child = None
                if self.channel is not None:
                    self.channel.close()
                    self.channel = None
                self.deadline = self.kill_deadline = None
                if self.requested_restart:
                    self.requested_restart = False
                    self.next_start = now
                else:
                    self.schedule(now)
            elif self.deadline is not None and now >= self.deadline:
                if self.kill_deadline is None:
                    print(f"service={self.role} event=force_kill pid={self.child.pid}", flush=True)
                    watchdog.signal_group(self.child, signal.SIGKILL)
                    self.kill_deadline = now + watchdog.REAP_GRACE
                elif now >= self.kill_deadline:
                    raise RuntimeError(f"{self.role} could not be reaped")
            elif not stopping:
                if self.deadline is None and now - self.started >= 60:
                    self.backoff = 10
                self.check_progress()
        elif not stopping and now >= self.next_start:
            try:
                self.start()
            except (OSError, subprocess.SubprocessError) as error:
                print(f"service={self.role} event=spawn_failed type={type(error).__name__}", flush=True)
                self.schedule(now)

    def snapshot(self):
        return {"pid": self.child.pid if self.child else None, "started_us": self.started_us,
                "state": ("stopping" if self.deadline is not None else
                          "running" if self.child else "backoff"),
                **({"watchdog": self.progress.health(time.monotonic_ns()).strip()}
                   if self.progress is not None and self.channel is not None else {})}


def serve_request(listener, services, stopping):
    connection, _ = listener.accept()
    with connection:
        connection.settimeout(.1)
        try:
            command = connection.recv(64)
            if command == b"status":
                result = {role: service.snapshot() for role, service in services.items()}
            elif command == b"stock-restart" and not stopping:
                stock = services["stock"]
                stock.next_start = 0
                stock.requested_restart = stock.child is not None
                stock.stop(18)
                result = {"previous_pid": stock.child.pid if stock.child else None}
            else:
                result = {"error": "operation unavailable"}
            connection.send(json.dumps(result).encode("ascii"))
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            pass


def supervise():
    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    for role in SERVICES:
        for filename in ("hosts", "resolv.conf"):
            shutil.copyfile(Path("/etc") / filename, ROLE_ROOT / role / "run/dm" / filename)
    if spawn(*ADMIN["preflight"]).wait() != 0:
        return 78
    # Use the same audited, image-bound calendar as Universe. The native
    # collector and the C++ binary have no dependency on Python calendars.
    calendar_app = ROLE_ROOT / "universe/app"
    sys.path.insert(0, str(calendar_app))
    from data_provider.market_calendar import ZONE
    calendar_directory = calendar_app / "data_provider/calendars"
    phase, next_phase = None, 0
    services = {role: Service(role, command) for role, command in SERVICES.items()}
    access_path = ROLE_ROOT / "dashboard/run/dm/access.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener, \
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as access:
        for path in (Path(CONTROL), access_path):
            path.unlink(missing_ok=True)
        listener.bind(CONTROL)
        listener.listen(8)
        access.bind(str(access_path))
        access_path.chmod(0o622)
        try:
            while not stopping:
                if time.monotonic() >= next_phase:
                    now = datetime.now(ZONE)
                    current = publish_collector_phase(now, calendar_directory)
                    if current != phase:
                        print(f"service=collector event=market_phase phase={current}", flush=True)
                        if current == "preparation":
                            market = shutil.disk_usage(ROLE_ROOT / "collector/app/data")
                            stock = shutil.disk_usage(ROLE_ROOT / "stock/stock-data")
                            print(f"service=monitor event=preopen_storage market_free={market.free} "
                                  f"stock_free={stock.free}", flush=True)
                        phase = current
                    next_phase = time.monotonic() + 15 - now.second % 15
                ready, _, _ = select.select([listener, access], [], [], .2)
                if listener in ready:
                    serve_request(listener, services, stopping)
                if access in ready:
                    message = access.recv(4096).decode("utf-8", "replace")
                    print("service=dashboard " + message.replace("\n", "\\n"), flush=True)
                for service in services.values():
                    service.tick(time.monotonic(), stopping)
        finally:
            for service in services.values():
                service.stop(watchdog.MANUAL_TERM if service.role == "collector" else 18)
            while any(service.child for service in services.values()):
                for service in services.values():
                    service.tick(time.monotonic(), True)
                time.sleep(.1)
    return 0


def request(command):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(.5)
        client.connect(CONTROL)
        client.send(command.encode("ascii"))
        return json.loads(client.recv(8192))


def health():
    statuses = request("status")
    ctp = statuses["collector"].get("watchdog", "0 collector_unavailable")
    print(ctp)
    checks = [ctp.startswith("1 "), statuses["stock"]["state"] == "running"]
    for url in ("http://127.0.0.1:8000/healthz", "http://127.0.0.1:8080/healthz"):
        try:
            with urllib.request.urlopen(url, timeout=.6) as response:
                checks.append(response.status == 200)
        except (OSError, urllib.error.URLError):
            checks.append(False)
    return 0 if all(checks) else 1


def stock_run():
    reader = """import json
try:
    with open('/stock-data/status.json') as stream:
        status = json.load(stream)
    if status.get('schema_version') == 2:
        print(status['run_id'])
except (OSError, KeyError, ValueError):
    pass
"""
    process = spawn("stock", ("/usr/local/bin/python", "-c", reader), stdout=subprocess.PIPE)
    output, _ = process.communicate(timeout=2)
    return output.decode("ascii").strip()


def restart_stock():
    previous_run = stock_run()
    previous = request("stock-restart")
    if "error" in previous:
        return 1
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        service = request("status")["stock"]
        if service["pid"] and service["pid"] != previous["previous_pid"]:
            run = stock_run()
            if run and run != previous_run:
                print(f"stock restarted pid={service['pid']} run_id={run}")
                return 0
        time.sleep(.2)
    print("stock restart did not publish a new heartbeat", file=sys.stderr)
    return 1


def main():
    args = sys.argv[1:]
    if not args:
        return supervise()
    if len(args) != 1:
        return 2
    command = args[0]
    if command == "refresh-universe" and os.environ.get("DM_TEST_UNIVERSE_RUNNER"):
        return spawn("universe", ("/usr/local/bin/python", os.environ["DM_TEST_UNIVERSE_RUNNER"],
                                  "refresh")).wait()
    if command in ADMIN:
        return spawn(*ADMIN[command]).wait()
    if command == "status":
        print(json.dumps(request(command), sort_keys=True))
        return 0
    if command == "health":
        return health()
    if command == "stock-restart":
        return restart_stock()
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as error:
        print(f"container runtime: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
