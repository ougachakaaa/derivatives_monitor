"""Observation batch identity and lifecycle, stored separately from legacy evidence."""
import argparse
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from data_provider.market_calendar import ZONE
from scripts.observation_audit import at, stamp, us

ROOT = Path.home() / ".local/state/derivatives-monitor/observation"
SESSION_ID = re.compile(r"(?:[a-f0-9]{32}|m1-pilot)")
LEGACY = "m1-pilot"
DOCKER_TIME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
                         r"(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")


def session_path(root, session_id):
    if not SESSION_ID.fullmatch(session_id):
        raise ValueError("invalid observation session ID")
    return Path(root) if session_id == LEGACY else Path(root) / "sessions" / session_id


def session_metadata(state):
    path = state / "session.json"
    if path.is_symlink():
        raise ValueError("observation session metadata is a symlink")
    try:
        meta = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    identity = meta["id"]
    start, end = meta["started_us"], meta["ended_us"]
    if (not SESSION_ID.fullmatch(identity) or type(start) is not int or start <= 0
            or end is not None and (type(end) is not int or end <= start)
            or identity != LEGACY and state.name != identity
            or hashlib.sha256((state / "config.json").read_bytes()).hexdigest() != meta["config_sha256"]):
        raise ValueError("invalid observation session metadata or configuration")
    return meta


def day_for(instant):
    return datetime.fromisoformat(stamp(instant)).date()


def owns_date(meta, day):
    return (day >= day_for(meta["started_us"])
            and (meta["ended_us"] is None or at(day, 0) < meta["ended_us"]))


def full_date(meta, day):
    return (owns_date(meta, day) and meta["started_us"] <= at(day, 0)
            and (meta["ended_us"] is None or meta["ended_us"] >= at(day + timedelta(days=1), 0)))


def require_writable(config, now, day=None, cutoff=None):
    # Reload after acquiring the caller's writer lock. A concurrent seal takes the same locks.
    meta = session_metadata(config["state"])
    if meta is None:
        if config.get("session"):
            raise ValueError("observation session metadata is missing")
        return
    if (meta["ended_us"] is not None or now < meta["started_us"]
            or day is not None and not owns_date(meta, day)
            or cutoff is not None and cutoff < meta["started_us"]):
        raise ValueError("write is outside the active observation session")


def read_time(value):
    match = DOCKER_TIME.fullmatch(value)
    if match is None:
        raise ValueError("expected an RFC3339 timestamp with a timezone")
    base, fraction, offset = match.groups()
    micros = (fraction or "").ljust(6, "0")[:6]
    return us(datetime.fromisoformat(f"{base}.{micros}{'+00:00' if offset == 'Z' else offset}"))


def install(root, session_id, label, formal_root, project, image, revision,
            collection_revision, container_id, container_started, symbols, interval_ms):
    from scripts.runtime_observation import encode, write_atomic
    from scripts.observation_host import lock

    if session_id == LEGACY:
        raise ValueError("M1 Pilot can only be registered from its existing configuration")
    state = session_path(root, session_id)
    active = root / "active-session"
    legacy_config = root / "config.json"
    config = dict(deployment_root=str(formal_root), state=str(state), project=project, service="monitor",
                  image_sha=image, revision=revision, collection_revision=collection_revision,
                  symbols=symbols, interval_seconds=interval_ms // 1000, session_id=session_id)
    encoded = encode(config)
    meta = dict(id=session_id, label=label, started_us=read_time(container_started), ended_us=None,
                container_id=container_id, container_started=container_started,
                config_sha256=hashlib.sha256(encoded.encode()).hexdigest())
    with lock(root, ".session-lock"):
        if legacy_config.exists() and not (session_metadata(root) or {}).get("ended_us"):
            raise ValueError("seal the existing M1 Pilot before activating a new observation session")
        if active.exists() and (current := active.read_text().strip()) != session_id:
            previous = session_metadata(session_path(root, current))
            if previous is None or previous["ended_us"] is None:
                raise ValueError("seal the previous observation session before activating a new one")
            if meta["started_us"] < previous["ended_us"]:
                raise ValueError("observation sessions must not overlap")
        if legacy_config.exists() and meta["started_us"] < session_metadata(root)["ended_us"]:
            raise ValueError("the new deployment predates the M1 Pilot seal")
        recorded = session_metadata(state)
        if recorded is not None and recorded != meta:
            raise ValueError("observation session ID already belongs to another activation")
        if recorded is None:
            config_path = state / "config.json"
            if config_path.exists() and config_path.read_text() != encoded:
                raise ValueError("observation session configuration already exists")
            write_atomic(config_path, encoded)
            write_atomic(state / "session.json", encode(meta))
        write_atomic(active, session_id + "\n")
    return state


def seal(state, end, legacy_started=None):
    from scripts.observation_host import lock
    from scripts.runtime_observation import encode, write_atomic

    state = state.resolve()
    with lock(state, ".report-lock"), lock(state, ".observe-lock"), lock(state, ".publish-lock"):
        meta = session_metadata(state)
        if meta is None:
            if legacy_started is None:
                raise ValueError("provide the M1 Pilot deployment start when registering its existing evidence")
            config = (state / "config.json").read_bytes()
            if json.loads(config).get("session_id"):
                raise ValueError("missing metadata for a configured session")
            meta = dict(id=LEGACY, label="M1 Pilot", started_us=legacy_started, ended_us=None,
                        config_sha256=hashlib.sha256(config).hexdigest())
        if end <= meta["started_us"]:
            raise ValueError("observation session end must follow its start")
        if meta["ended_us"] is not None and meta["ended_us"] != end:
            raise ValueError("observation session is already sealed")
        if meta["ended_us"] is None:
            write_atomic(state / "session.json", encode({**meta, "ended_us": end}))


def main():
    from scripts.runtime_observation import read_config

    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    close = commands.add_parser("seal")
    close.add_argument("--session", required=True)
    close.add_argument("--ended-at", type=read_time, required=True)
    close.add_argument("--legacy-started-at", type=read_time)
    args = parser.parse_args()
    try:
        if args.command == "seal":
            if args.ended_at > us(datetime.now(ZONE)):
                raise ValueError("observation session cannot end in the future")
            seal(session_path(args.root, args.session), args.ended_at, args.legacy_started_at)
        else:
            states = [args.root, *sorted((args.root / "sessions").glob("*"))]
            for state in states:
                if meta := session_metadata(state):
                    config = read_config(state / "config.json")
                    print(json.dumps({**meta, **{key: config[key] for key in (
                        "project", "service", "revision", "collection_revision", "image_sha",
                        "symbols", "interval_seconds")}}, ensure_ascii=False))
        return 0
    except (ValueError, OSError, TypeError, KeyError) as error:
        print(f"observation session: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
