#!/usr/bin/env bash
# Install one committed observer revision for the current WSL user.
set -euo pipefail
umask 077

if [[ $# != 5 ]]; then
    printf 'Usage: %s DEPLOYMENT_ROOT COMPOSE_PROJECT EXPECTED_IMAGE_SHA SESSION_ID SESSION_LABEL\n' "$0" >&2
    exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
formal_root=$(realpath -e -- "$1")
project=$2
image=$3
session_id=$4
session_label=$5
revision=$(git rev-parse HEAD)
if [[ ! $project =~ ^[a-z0-9][a-z0-9_-]*$ || ! $image =~ ^sha256:[a-f0-9]{64}$ || ! $session_id =~ ^[a-f0-9]{32}$ ]]; then
    printf 'Invalid Compose project, image SHA or session ID\n' >&2
    exit 2
fi
if [[ $formal_root =~ [[:space:]\"\\%] || $HOME =~ [[:space:]\"\\%] ]]; then
    printf 'Systemd installation paths require plain absolute paths\n' >&2
    exit 2
fi
if [[ -n $(git status --porcelain --untracked-files=no -- scripts data_provider stock_collector) ]]; then
    printf 'Commit observer source and its dependencies before installing\n' >&2
    exit 2
fi

share="$HOME/.local/share/derivatives-monitor/observation"
registry="$HOME/.local/state/derivatives-monitor/observation"
state="$registry/sessions/$session_id"
units="$HOME/.config/systemd/user"
release="$share/$revision"
archive="$HOME/.local/state/derivatives-monitor/archive"
if [[ "$share/" == "$formal_root/"* || "$state/" == "$formal_root/"* || "$archive/" == "$formal_root/"* ]]; then
    printf 'Observer paths must be outside the formal deployment\n' >&2
    exit 2
fi
mapfile -t targets < <(docker ps -q --no-trunc --filter "label=com.docker.compose.project=$project" \
    --filter label=com.docker.compose.service=monitor)
if [[ ${#targets[@]} != 1 || $(docker inspect --format '{{.Image}}' "${targets[0]}") != "$image" ]]; then
    printf 'Expected exactly one running target on the pinned image\n' >&2
    exit 2
fi

collection_revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
if [[ ! $collection_revision =~ ^[a-f0-9]{40}$ || $(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${targets[0]}") != "$collection_revision" ]]; then
    printf 'Expected matching pinned image and container OCI revisions\n' >&2
    exit 2
fi

for role_path in data stock-data; do
    if ! docker inspect --format '{{range .Mounts}}{{println .Source}}{{end}}' "${targets[0]}" |
        grep -Fx -- "$formal_root/$role_path" >/dev/null; then
        printf 'Formal data path is not mounted on the target: %s\n' "$role_path" >&2
        exit 2
    fi
done

mkdir -p -- "$share" "$registry" "$units"
exec 9>"$registry/.installer-lock"
flock -n 9
if [[ ! -d "$release" ]]; then
    staging=$(mktemp -d "$share/.install.XXXXXX")
    git archive "$revision" scripts data_provider stock_collector | tar -x -C "$staging"
    mv -- "$staging" "$release"
fi
container_started=$(docker inspect --format '{{.State.StartedAt}}' "${targets[0]}")
python3 - "$formal_root" "$registry" "$project" "$image" "$revision" "$collection_revision" \
    "$session_id" "$session_label" "${targets[0]}" "$container_started" <<'PYTHON'
from pathlib import Path
import sys

from scripts.observation_session import install
from stock_collector.__main__ import config

root, registry, project, image, revision, collection_revision, session_id, label, container, started = sys.argv[1:]
enabled, symbols, interval_ms = config(Path(root) / "stock-config/config.json")
if not enabled or len(symbols) != 5 or interval_ms != 60_000:
    raise SystemExit("expected the enabled five-symbol, 60-second formal stock scope")
install(Path(registry), session_id, label, Path(root), project, image, revision, collection_revision,
        container, started, symbols, interval_ms)
PYTHON

for task in observe report; do
    if [[ $task == observe ]]; then
        unit=dm-observation
        command=observe
        timeout=45
    else
        unit=dm-observation-report
        command=auto
        timeout=240
    fi
    cat > "$units/$unit.service" <<UNIT
[Unit]
Description=Derivatives Monitor host observation ($task)

[Service]
Type=oneshot
WorkingDirectory=$release
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -m scripts.runtime_observation --config $state/config.json --require-read-only $command
TimeoutStartSec=$timeout
Nice=10
IOSchedulingClass=idle
UMask=0077
NoNewPrivileges=yes
PrivateUsers=yes
ReadOnlyPaths=$formal_root $release
UNIT
done

cat > "$units/dm-observation.timer" <<'UNIT'
[Unit]
Description=Schedule due host observation slots

[Timer]
OnCalendar=*-*-* *:*:00 Asia/Shanghai
AccuracySec=2s
Persistent=true

[Install]
WantedBy=timers.target
UNIT

cat > "$units/dm-observation-report.timer" <<'UNIT'
[Unit]
Description=Generate daily and next-day derivatives observation reports

[Timer]
OnCalendar=*-*-* 08:40:00 Asia/Shanghai
OnCalendar=*-*-* 16:00:00 Asia/Shanghai
AccuracySec=5s
Persistent=true

[Install]
WantedBy=timers.target
UNIT

cat > "$units/dm-archive.service" <<UNIT
[Unit]
Description=Derivatives Monitor trading-day archive
After=dm-observation-report.service

[Service]
Type=oneshot
WorkingDirectory=$release
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -m scripts.archive_schedule --source-root $formal_root --observer-dir $registry --store $archive
TimeoutStartSec=20min
Nice=15
IOSchedulingClass=idle
UMask=0077
NoNewPrivileges=yes
PrivateUsers=yes
ReadOnlyPaths=$formal_root $release $registry
UNIT

cat > "$units/dm-archive.timer" <<'UNIT'
[Unit]
Description=Archive after the close and review with missed-day compensation

[Timer]
OnCalendar=*-*-* 08:45:00 Asia/Shanghai
OnCalendar=*-*-* 16:10:00 Asia/Shanghai
OnCalendar=*-*-* 17:15:00 Asia/Shanghai
OnCalendar=*-*-* 20:15:00 Asia/Shanghai
AccuracySec=5s
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemd-analyze --user verify "$units/dm-observation.service" "$units/dm-observation.timer" \
    "$units/dm-observation-report.service" "$units/dm-observation-report.timer" \
    "$units/dm-archive.service" "$units/dm-archive.timer"
systemctl --user daemon-reload
systemctl --user enable --now dm-observation.timer dm-observation-report.timer dm-archive.timer
systemctl --user start dm-observation.service
printf 'Observer revision %s installed at %s for session %s\n' "$revision" "$release" "$session_id"
