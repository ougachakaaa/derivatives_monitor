#!/usr/bin/env python3
"""Supervise one Collector in Compose. Docker owns every restart."""

import errno
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time


SECOND = 1_000_000_000
STARTUP = 15 * SECOND
STALE = 10 * SECOND
CHECK_INTERVAL = SECOND
FAULT_TERM = 30
MANUAL_TERM = 55
REAP_GRACE = 2
FAULT_COOLDOWN = 10
HEALTH_ADDRESS = "\0derivatives-monitor-collector-watchdog"
RUN_ID = re.compile(r"[0-9a-f]{32}")


def log(event, **fields):
    details = " ".join(f"{key}={value}" for key, value in fields.items())
    print(f"event=watchdog_{event} utc_us={time.time_ns() // 1000} "
          f"mono_ns={time.monotonic_ns()} {details}", flush=True)


class Progress:
    def __init__(self, started):
        self.started = started
        self.phase = "starting"
        self.run = None
        self.last_packet = started - 1
        self.last_progress = started
        self.last_commit = None
        self.heartbeat = 0
        self.failures = 0

    def accept(self, packet, now):
        try:
            phase, timestamp, run, heartbeat = packet.decode("ascii").split()
            timestamp, heartbeat = int(timestamp), int(heartbeat)
        except (ValueError, UnicodeError):
            return
        if not self.last_packet < timestamp <= now:
            return

        if phase == "waiting_for_universe" and self.phase in ("starting", "waiting_for_universe"):
            self.last_progress = timestamp
            self.set_phase(phase)
        elif phase == "initializing" and self.phase == "waiting_for_universe":
            self.started = timestamp
            self.set_phase(phase)
        elif phase == "switching_run" and self.phase == "active" and run == self.run:
            self.set_phase(phase)
        elif phase == "runtime" and RUN_ID.fullmatch(run):
            if self.run == run and self.phase == "active":
                if heartbeat and heartbeat <= self.heartbeat:
                    return
                self.last_progress = timestamp
            elif heartbeat > 0 and ((self.run is None and self.phase in ("starting", "initializing"))
                                    or (run != self.run and self.phase == "switching_run")):
                self.run = run
                self.last_progress = timestamp
                self.set_phase("active")
                log("run_bound", run_id=run, heartbeat_us=heartbeat)
            else:
                return
            if heartbeat > 0:
                self.heartbeat = heartbeat
                self.last_commit = timestamp
        else:
            return
        self.last_packet = timestamp

    def set_phase(self, phase):
        if self.phase != phase:
            self.phase = phase
            log("phase", phase=phase, run_id=self.run or "-")

    def stale_reason(self, now):
        if self.phase in ("starting", "initializing"):
            return "startup_timeout" if now - self.started > STARTUP else None
        if now - self.last_progress > STALE:
            return "main_loop_stale"
        if self.phase == "active" and now - self.last_commit > 20 * SECOND:
            return "runtime_publication_stale"
        return None

    def health(self, now):
        stale = self.stale_reason(now)
        detail = stale or self.phase
        healthy = self.phase in ("waiting_for_universe", "active", "switching_run") and not stale
        if healthy and self.phase != "waiting_for_universe" and now - self.last_commit > STALE:
            healthy = False
            detail = "runtime_publication_stale"
        return f"{int(healthy)} {detail} run_id={self.run or '-'} heartbeat_us={self.heartbeat}\n"


def check_health():
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(.2)
            client.connect(HEALTH_ADDRESS)
            result = client.recv(256).decode("ascii")
        print(result.strip())
        return 0 if result.startswith("1 ") else 1
    except OSError as error:
        print(f"watchdog_unavailable errno={error.errno}")
        return 1


def exited(child):
    # Keep the leader unreaped until its process group has been cleaned up.
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def signal_group(child, sig):
    try:
        os.killpg(child.pid, sig)
    except ProcessLookupError:
        pass


def cleanup(child, grace):
    if not exited(child):
        log("terminate", collector_pid=child.pid, signal="SIGTERM")
        signal_group(child, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while not exited(child) and time.monotonic() < deadline:
            time.sleep(.1)
    forced = not exited(child)
    if forced:
        log("force_kill", collector_pid=child.pid, signal="SIGKILL")
    signal_group(child, signal.SIGKILL)
    try:
        result = child.wait(timeout=REAP_GRACE)
        log("child_exit", collector_pid=child.pid, returncode=result)
    except subprocess.TimeoutExpired:
        result = -signal.SIGKILL
        log("reap_timeout", collector_pid=child.pid)
    return result, forced


def serve_health(listener, progress):
    try:
        connection, _ = listener.accept()
    except BlockingIOError:
        return
    with connection:
        connection.setblocking(False)
        try:
            connection.send(progress.health(time.monotonic_ns()).encode("ascii"))
        except (BlockingIOError, BrokenPipeError, ConnectionResetError):
            pass


def monitor(child, channel, listener, progress, stopping):
    next_check = time.monotonic_ns()
    watched = [listener, channel]
    while not stopping() and not exited(child):
        ready, _, _ = select.select(watched, [], [], .2)
        if channel in ready:
            for _ in range(16):
                try:
                    packet = channel.recv(256)
                except BlockingIOError:
                    break
                if not packet:
                    watched.remove(channel)
                    break
                progress.accept(packet, time.monotonic_ns())
        if listener in ready:
            serve_health(listener, progress)
        now = time.monotonic_ns()
        if now >= next_check:
            next_check = now + CHECK_INTERVAL
            reason = progress.stale_reason(now)
            progress.failures = progress.failures + 1 if reason else 0
            if progress.failures >= 2:
                log("runtime_failed", collector_pid=child.pid, reason=reason, phase=progress.phase,
                    run_id=progress.run or "-", heartbeat_us=progress.heartbeat,
                    last_progress_mono_ns=progress.last_progress)
                return True
    return False


def supervise(args):
    stop = False

    def request_stop(_signal, _frame):
        nonlocal stop
        stop = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)

    child = None
    fault = False
    failed = False
    result, forced = 0, False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(HEALTH_ADDRESS)
            listener.listen(4)
            listener.setblocking(False)
            channel, inherited = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with channel, inherited:
                channel.setblocking(False)
                parent_env = dict(os.environ, DM_WATCHDOG_FD=str(inherited.fileno()))
                progress = Progress(time.monotonic_ns())
                if not stop:
                    child = subprocess.Popen(args, env=parent_env, pass_fds=(inherited.fileno(),),
                                             start_new_session=True)
                    inherited.close()
                    log("spawn", supervisor_pid=os.getpid(), collector_pid=child.pid)
                    fault = monitor(child, channel, listener, progress, lambda: stop)
    except OSError as error:
        failed = True
        log("supervisor_error", errno=error.errno or errno.EIO)
    finally:
        if child is not None:
            result, forced = cleanup(child, MANUAL_TERM if stop else FAULT_TERM)

    if not stop:
        deadline = time.monotonic() + FAULT_COOLDOWN
        log("cooldown", seconds=FAULT_COOLDOWN)
        while not stop and time.monotonic() < deadline:
            time.sleep(.1)
    if stop:
        log("stopped", forced=int(forced))
        return 137 if forced else 0
    if failed:
        return 72
    if fault:
        return 71
    return 128 - result if result < 0 else result or 70


if __name__ == "__main__":
    sys.exit(check_health() if sys.argv[1:] == ["--healthcheck"] else
             supervise(["/opt/collector/data_collector", *sys.argv[1:]]))
