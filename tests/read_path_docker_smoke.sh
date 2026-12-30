#!/usr/bin/env bash
# Isolated real three-container acceptance. Never touches production data/config.
set -euo pipefail
case "${KEEP_RUNNING:-0}" in 0|1) ;; *) echo 'KEEP_RUNNING must be 0 or 1' >&2; exit 2 ;; esac
repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if ! docker version >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    echo 'Docker Engine + Compose v2 required; three-container test NOT RUN.' >&2; exit 1
fi
work=$(mktemp -d /tmp/dm-read-docker.XXXXXX)
project="dm-read-$(basename "$work" | tr '[:upper:].' '[:lower:]-')"
export COLLECTOR_DIR="$work/collector" QUERY_PORT=0 DASHBOARD_PORT=0
COLLECTOR_UID=$(id -u); COLLECTOR_GID=$(id -g)
export COLLECTOR_UID COLLECTOR_GID
mkdir -p "$COLLECTOR_DIR/data" "$COLLECTOR_DIR/flow" "$COLLECTOR_DIR/stock-config" "$COLLECTOR_DIR/stock-data"
printf '%s\n' '{"enabled":true,"symbols":["600000.SH"],"interval_seconds":7}' > "$COLLECTOR_DIR/stock-config/config.json"
compose() { docker compose --project-directory "$repo_dir" -p "$project" -f "$repo_dir/tests/compose-five.yaml" -f "$work/override.yaml" "$@"; }
cleanup() {
    local result=$?
    trap - EXIT
    compose logs --no-color > "$work/services.log" 2>&1 || true
    if [[ $result -eq 0 && ${KEEP_RUNNING:-0} == 1 ]]; then
        printf 'Synthetic demo retained (TEST DOUBLE, no real CTP).\nProject: %s\nData: %s/data\n' "$project" "$COLLECTOR_DIR"
        printf 'Dashboard: http://%s\nAPI: http://%s/docs\n' "$(compose port dashboard 8080)" "$(compose port query 8000)"
        printf 'Stop and remove demo containers (data retained): bash %q\n' "$work/stop.sh"
        exit 0
    fi
    compose down --timeout 60 >/dev/null 2>&1 || true
    docker rm -f "$project-extract" >/dev/null 2>&1 || true
    docker image rm "$project:collector" "$project:query" "$project:dashboard" "$project:stock" "$project:build" >/dev/null 2>&1 || true
    if [[ $result -eq 0 ]]; then rm -rf -- "$work"; else echo "Synthetic evidence retained at $work" >&2; fi
    exit "$result"
}
trap cleanup EXIT
# A standalone cleanup command remains usable from any working directory.
{
    printf '#!/usr/bin/env bash\nset -euo pipefail\n'
    printf 'export COLLECTOR_DIR=%q COLLECTOR_UID=%q COLLECTOR_GID=%q QUERY_PORT=0 DASHBOARD_PORT=0\n' "$COLLECTOR_DIR" "$COLLECTOR_UID" "$COLLECTOR_GID"
    printf 'docker compose --project-directory %q -p %q -f %q -f %q down --timeout 60\n' "$repo_dir" "$project" "$repo_dir/tests/compose-five.yaml" "$work/override.yaml"
    printf 'docker image rm %q %q %q %q %q\n' "$project:collector" "$project:query" "$project:dashboard" "$project:stock" "$project:build"
} > "$work/stop.sh"
cat > "$COLLECTOR_DIR/config.ini" <<'INI'
[config]
FrontMdAddr=tcp://127.0.0.1:1
Instruments=IF2609
DataDirectory=data
FlowPath=flow
StatusIntervalSeconds=1
ConnectTimeoutSeconds=20
RunSeconds=0
INI
chmod 600 "$COLLECTOR_DIR/config.ini"
cat > "$work/override.yaml" <<YAML
services:
  collector:
    command: ["--config", "/app/config.ini"]
    image: $project:collector
    environment:
      DM_TEST_DAY1: "20260904"
      DM_TEST_DAY2: "20260907"
      LD_PRELOAD: /opt/test/libfake_md.so
    volumes:
      - type: bind
        source: $work/libfake_md.so
        target: /opt/test/libfake_md.so
        read_only: true
  query:
    image: $project:query
  dashboard:
    image: $project:dashboard
  stock-collector:
    image: $project:stock
    entrypoint: ["python", "/test/stock_docker_double.py"]
    command: ["run"]
    environment:
      PYTHONPATH: /app
    volumes:
      - $repo_dir/tests/stock_docker_double.py:/test/stock_docker_double.py:ro
YAML
compose build collector query dashboard stock-collector
docker build -f "$repo_dir/collector/Dockerfile" --target build -t "$project:build" "$repo_dir"
docker create --name "$project-extract" "$project:build" /bin/true >/dev/null
docker cp "$project-extract:/build/libfake_md.so" "$work/libfake_md.so"
docker rm "$project-extract" >/dev/null
chmod 644 "$work/libfake_md.so"
python3 -c 'import time; print(int(time.monotonic()*1000))' > "$COLLECTOR_DIR/stock-config/clock-anchor"
compose up -d --no-build --pull never collector query dashboard stock-collector

# Query through Nginx using a disposable HTTP client from the backend image.
http() {
    docker run --rm --network "${project}_default" --entrypoint python "$project:query" -c '
import json, sys, urllib.error, urllib.request
try:
    response = urllib.request.urlopen("http://dashboard:8080" + sys.argv[1], timeout=6)
except urllib.error.HTTPError as error:
    response = error
with response:
    assert response.status == int(sys.argv[2]), (response.status, response.read())
    value = json.load(response)
for key in sys.argv[3:]:
    value = value[key]
print(value if isinstance(value, (str, int)) else json.dumps(value))
' "$@"
}
rows() {
    # Query's active read-only mount must see committed v2 rows independently
    # of the current v1 HTTP reader. SQLite uses the writer's WAL and SHM.
    compose exec -T query python -c '
import sqlite3
with sqlite3.connect("file:/data/20260907.sqlite?mode=ro", uri=True, timeout=1) as db:
    print(db.execute("SELECT COUNT(*) FROM market_bars").fetchone()[0])
'
}
wait_rows() {
    local attempt value
    for ((attempt=0; attempt<75; attempt++)); do
        value=$(rows 2>/dev/null) || value=0
        if [[ "$value" =~ ^[0-9]+$ ]] && ((value >= $1)); then return 0; fi
        sleep 1
    done
    echo 'No increasing v2 SQLite Market Bar count' >&2; return 1
}
wait_rows 2
http /api/health 200 | tee "$work/health.json"
[[ $(http /api/health 200 collector status) == running ]]
[[ $(http /api/days 200 days | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["day"])') == 20260907 ]]
http /api/coverage 200 > "$work/coverage.json"
http /api/sessions 200 > "$work/sessions.json"
# The current reader still serves the v1 snapshots API. Verify the actual
# incompatibility against a v2 file with already observed WAL/SHM and rows.
for endpoint in summary snapshots; do
    [[ $(http "/api/$endpoint?day=20260907" 503 error) == 'Unsupported schema or mismatched trading day' ]]
done
http '/api/market-bars?day=20260907' 404
before=$(rows)
wait_rows "$((before + 2))"
for service in collector query dashboard; do
    cid=$(compose ps -q "$service")
    healthy=false
    for ((attempt=0; attempt<30; attempt++)); do
        if [[ $(docker inspect -f '{{.State.Health.Status}}' "$cid") == healthy ]]; then healthy=true; break; fi
        sleep 1
    done
    [[ "$healthy" == true ]]
done
compose exec -T dashboard wget -q -O - http://127.0.0.1:8080/ | tee "$work/index.html"
grep -q '/assets/' "$work/index.html"
compose exec -T query python -c '
from pathlib import Path
assert not Path("/app/config.ini").exists()
try: Path("/data/SHOULD_NOT_EXIST").write_text("bad")
except OSError: pass
else: raise AssertionError("data mount accepted a write")
import sqlite3
with sqlite3.connect("file:/data/20260907.sqlite?mode=ro", uri=True, timeout=1) as db:
    assert db.execute("PRAGMA user_version").fetchone() == (2,)
    assert db.execute("SELECT COUNT(*) FROM runs WHERE source LIKE ?", ("%TEST DOUBLE%",)).fetchone()[0] > 0
    try: db.execute("DELETE FROM market_bars")
    except sqlite3.OperationalError as error:
        assert error.sqlite_errorcode == sqlite3.SQLITE_READONLY
    else: raise AssertionError("SQLite accepted a write")
'
collector_id=$(compose ps -q collector)
query_id=$(compose ps -q query)
compose up -d --no-build --pull never collector query dashboard
[[ $(compose ps -q collector) == "$collector_id" && $(compose ps -q query) == "$query_id" ]]
before=$(rows)
compose stop query dashboard
sleep 3
[[ $(docker inspect -f '{{.State.Running}}' "$collector_id") == true ]]
compose up -d --no-build --pull never query dashboard
wait_rows "$((before + 2))"
wait_stock() {
    local field=$1 expected=$2
    for ((attempt=0; attempt<35; attempt++)); do
        if python3 - "$COLLECTOR_DIR/stock-data/status.json" "$field" "$expected" <<'PY2'
import json, sys
from pathlib import Path
path, field, expected = sys.argv[1:]
try:
    value = json.loads(Path(path).read_text()).get(field)
except (OSError, ValueError):
    sys.exit(1)
sys.exit(str(value) != expected)
PY2
        then return 0; fi
        sleep 1
    done
    echo "Stock status did not reach $field=$expected" >&2
    return 1
}
wait_stock status unconfigured
wait_stock source_available False
wait_stock source_fresh False
[[ ! -e "$COLLECTOR_DIR/stock-data/20261230.sqlite" ]]
(umask 077; printf '%s\n' 'TEST-DOUBLE-WRONG' > "$COLLECTOR_DIR/stock-config/tickflow.key")
before=$(rows)
compose restart stock-collector
wait_stock status invalid_credentials
wait_stock quote_state unavailable
wait_rows "$((before + 2))"
[[ $(compose ps -q collector) == "$collector_id" ]]
printf '%s\n' 'TEST-DOUBLE' > "$COLLECTOR_DIR/stock-config/tickflow.key"
compose restart stock-collector
wait_stock snapshots_written 1
wait_stock succeeded 1
wait_stock quote_state complete
wait_stock source_fresh True
before=$(rows)
compose stop --timeout 60 collector
[[ $(docker inspect -f '{{.State.ExitCode}}' "$collector_id") == 0 ]]
[[ $(http /api/health 200 collector status) == stopped ]]
stock_id=$(compose ps -q stock-collector)
compose up -d --no-build --pull never --force-recreate stock-collector
[[ $(compose ps -q stock-collector) != "$stock_id" ]]
stock_snapshot_counts() {
    python3 - "$COLLECTOR_DIR/stock-data/20261230.sqlite" <<'PY2'
import sqlite3, sys
from pathlib import Path
with sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=2) as db:
    print(*db.execute("SELECT count(*), (SELECT count(*) FROM quotes) FROM observations "
                      "WHERE disposition='duplicate'").fetchone())
PY2
}
for ((attempt=0; attempt<35; attempt++)); do
    if stock_snapshot_counts | grep -Eq '^[1-9][0-9]* 1$'; then break; fi
    sleep 1
done
(( attempt < 35 ))
[[ $(http /api/health 200 collector status) == stopped ]]
compose stop stock-collector
[[ $(docker inspect -f '{{.State.ExitCode}}' "$(compose ps -aq stock-collector)") == 0 ]]
echo 'PASS: TEST DOUBLE HTTP stock snapshots, missing/invalid key, restart dedup, independent stock/CTP failures and stops.'
for day in 20260904 20260907; do
    docker run --rm --network none --read-only --user "$COLLECTOR_UID:$COLLECTOR_GID" \
        --mount "type=bind,src=$COLLECTOR_DIR/data,dst=/app/data,readonly" \
        --entrypoint /bin/sh "$project:collector" /opt/collector/verify.sh "$day"
done
http '/api/summary?day=20260904' 503
[[ $(stat -c '%u:%g' "$COLLECTOR_DIR/data/20260907.sqlite") == "$COLLECTOR_UID:$COLLECTOR_GID" ]]
compose up -d --no-build --pull never --force-recreate collector query
wait_rows "$((before + 2))"
[[ $(compose ps -q collector) != "$collector_id" && $(compose ps -q query) != "$query_id" ]]
[[ $(http /api/health 200 collector status) == running ]]
echo 'PASS: three images, app healthchecks, Nginx API proxy, shared readonly WAL, explicit v2 HTTP rejection, independent stops, persistence and recreation.'
echo 'Synthetic TEST DOUBLE input only; real CTP acceptance remains separate.'
