#!/usr/bin/env bash
# Host entrypoint. INI values are data; never source/eval the configuration.
set +x
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly script_dir
REPO_ROOT="$(cd -- "$script_dir/.." && pwd -P)"
readonly default_collector_dir="$REPO_ROOT/collector"
COLLECTOR_DIR="${COLLECTOR_DIR:-$default_collector_dir}"
[[ "$COLLECTOR_DIR" == /* && -d "$COLLECTOR_DIR" ]] || {
    printf 'Error: COLLECTOR_DIR 必须是已存在的绝对目录。\n' >&2
    exit 1
}
runtime_dir="$(cd -- "$COLLECTOR_DIR" && pwd -P)"
[[ "$runtime_dir" != "$default_collector_dir" || "${COLLECTOR_DIR%/}" == "$default_collector_dir" ]] || {
    printf 'Error: 独立运行目录不能指向原生 Collector 目录。\n' >&2
    exit 1
}
COLLECTOR_DIR="$runtime_dir"
COMPOSE_FILE="$REPO_ROOT/compose.yaml"
COLLECTOR_UID="$(id -u)"
COLLECTOR_GID="$(id -g)"
export REPO_ROOT COLLECTOR_DIR COMPOSE_FILE COLLECTOR_UID COLLECTOR_GID
readonly -a services=(collector query dashboard universe stock-collector)
export DM_IMAGE_TAG=local
readonly config_path="$COLLECTOR_DIR/config.ini"
readonly project_name='derivatives-monitor'
temp_config=''
trap 'if [[ -n "$temp_config" ]]; then rm -f -- "$temp_config"; fi' EXIT

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
usage() { printf 'Usage: %s {build SHA|up [SHA]|stock-up SHA|stock-restart|logs|status|stop|refresh-universe|verify YYYYMMDD|stock-export YYYYMMDD|evidence YYYYMMDD [SINCE_US]}\n' "$0"; }
compose() { docker compose --project-name "$project_name" --file "$COMPOSE_FILE" "$@"; }

check_docker() {
    command -v docker >/dev/null 2>&1 || die 'Docker 未安装或不在 PATH 中。'
    local server
    if ! server=$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}' 2>&1); then
        printf '%s\n' "$server" >&2
        die 'Docker 不可用；请启动 Docker，并在 Docker Desktop 中启用此 WSL 的集成。'
    fi
    case "$server" in linux/amd64|linux/x86_64) ;; *) die '需要 Linux x86-64 Docker Engine。' ;; esac
    docker compose version >/dev/null 2>&1 || die '需要 Docker Compose v2（docker compose）。'
    [[ "$COLLECTOR_DIR" != *,* ]] || die '部署目录不能包含逗号（Docker bind mount 限制）。'
}

ini_value() {
    awk -v key="$1" '
        function trim(s) { sub(/^[ \t\r\n]+/, "", s); sub(/[ \t\r\n]+$/, "", s); return s }
        { line=trim($0) }
        line == "" || line ~ /^[#;]/ { next }
        line ~ /^\[.*\]$/ { section=trim(substr(line,2,length(line)-2)); next }
        section == "config" { p=index(line,"="); if (p && trim(substr(line,1,p-1))==key) value=trim(substr(line,p+1)) }
        END { print value }
    ' "$2"
}

create_config() {
    [[ ! -e "$config_path" && ! -L "$config_path" ]] || return 0
    [[ -t 0 ]] || die '首次部署需要交互终端填写配置；也可预先创建 collector/config.ini。'
    local default_front default_broker front broker user password
    default_front=$(ini_value FrontMdAddr "$default_collector_dir/config.example.ini")
    default_broker=$(ini_value BrokerID "$default_collector_dir/config.example.ini")
    printf '首次配置：请填写已确认的行情接入信息，账号可留空。\n' >&2
    read -r -p "FrontMdAddr [$default_front]: " front
    read -r -p "BrokerID [$default_broker]: " broker
    read -r -p 'UserID（可留空）: ' user
    read -r -s -p 'Password（隐藏输入，可留空）: ' password
    printf '\n' >&2
    # Publish atomically without replacing a configuration created by another process.
    temp_config=$(mktemp "$COLLECTOR_DIR/.config-XXXXXX")
    chmod 600 "$temp_config"
    {
        printf '[config]\nFrontMdAddr=%s\nBrokerID=%s\nUserID=%s\nPassword=%s\n' "${front:-$default_front}" "${broker:-$default_broker}" "$user" "$password"
        printf 'UserProductInfo=DM-Linux\nInstruments=\n'
        printf 'DataDirectory=data\nFlowPath=flow\nStatusIntervalSeconds=10\nConnectTimeoutSeconds=120\nRetryIntervalSeconds=5\nSubscriptionBatchSize=100\nRunSeconds=0\n'
    } > "$temp_config"
    unset password
    ln -T -- "$temp_config" "$config_path" || die '配置已存在，未覆盖；请检查后重新运行。'
    rm -f -- "$temp_config"; temp_config=''
    printf '已保存本地配置（权限 0600）；后续运行将复用此文件。\n'
}

check_config() {
    [[ -f "$config_path" && -r "$config_path" && ! -L "$config_path" ]] || die '运行目录的 config.ini 必须是可读的常规文件。'
    [[ "$(stat -c '%a' -- "$config_path")" == 600 ]] || die 'config.ini 权限必须为 0600。'
    # Match the C++ parser's section/whitespace/last-value rules. Never print raw lines,
    # since a malformed line can contain credentials. Full field checks run in the image.
    awk '
        function trim(s) { sub(/^[ \t\r\n]+/, "", s); sub(/[ \t\r\n]+$/, "", s); return s }
        function fail(message) { print "Error: " message > "/dev/stderr"; bad=1 }
        BEGIN {
            split("FrontMdAddr BrokerID UserID Password UserProductInfo Instruments InstrumentsFile FlowPath DataDirectory StatusIntervalSeconds ConnectTimeoutSeconds RetryIntervalSeconds SubscriptionBatchSize RunSeconds LogInstrumentDetails", keys)
            for (i in keys) allowed[keys[i]]=1
        }
        { line=trim($0) }
        line == "" || line ~ /^[#;]/ { next }
        line ~ /^\[.*\]$/ { section=trim(substr(line,2,length(line)-2)); next }
        section == "config" {
            p=index(line,"="); if (!p) { fail("INI syntax error at line " NR); next }
            key=trim(substr(line,1,p-1)); values[key]=trim(substr(line,p+1))
            if (!(key in allowed)) fail("unknown Collector config key at line " NR)
        }
        END {
            if (values["FrontMdAddr"]=="") fail("FrontMdAddr is required")
            if (values["DataDirectory"]!="" && values["DataDirectory"]!="data") fail("Docker requires DataDirectory=data")
            if (values["FlowPath"]!="" && values["FlowPath"]!="flow") fail("Docker requires FlowPath=flow")
            if (values["RunSeconds"]!="" && values["RunSeconds"]!="0") fail("Docker requires RunSeconds=0")
            exit bad ? 1 : 0
        }
    ' "$config_path"
}

check_existing_checkout() {
    local cid runtime_dir service project_files
    # Docker Desktop can represent WSL mounts with an internal path. Use the Compose
    # project config label to identify the checkout instead of comparing mount sources.
    for service in "${services[@]}"; do
        cid=$(compose ps --all --quiet "$service")
        [[ -n "$cid" ]] || continue
        project_files=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$cid")
        [[ "$project_files" == "$COMPOSE_FILE" ]] || die '同名部署属于另一 checkout；请从原目录管理，未替换容器。'
        runtime_dir=$(docker inspect --format '{{index .Config.Labels "org.derivatives-monitor.collector-dir"}}' "$cid")
        [[ "${runtime_dir:-$default_collector_dir}" == "$COLLECTOR_DIR" ]] ||
            die '同名部署已绑定其他运行目录；请从原运行目录管理。'
    done
}

check_runtime_paths() {
    local name path native_path
    for name in data flow stock-config stock-data; do
        path="$COLLECTOR_DIR/$name"
        native_path="$default_collector_dir/$name"
        if [[ "$COLLECTOR_DIR" != "$default_collector_dir" || "$name" == stock-* ]]; then
            [[ ! -L "$path" ]] || die "独立运行目录的 $name 不能是符号链接。"
            [[ "$COLLECTOR_DIR" != "$default_collector_dir" ]] || continue
            native_path=$(realpath -m -- "$native_path")
            [[ "$path/" != "$native_path/"* && "$native_path/" != "$path/"* ]] ||
                die "独立运行目录的 $name 与原生路径重叠。"
            [[ ! "$path" -ef "$native_path" ]] || die "独立运行目录的 $name 与原生目录相同。"
        fi
    done
}

preflight() {
    mkdir -p -- "$COLLECTOR_DIR/data" "$COLLECTOR_DIR/flow"
    docker run --rm --network none --user "$COLLECTOR_UID:$COLLECTOR_GID" \
        --mount "type=bind,src=$config_path,dst=/app/config.ini,readonly" \
        --mount "type=bind,src=$COLLECTOR_DIR/data,dst=/app/data" \
        --mount "type=bind,src=$COLLECTOR_DIR/flow,dst=/app/flow" \
        --entrypoint /bin/sh "derivatives-monitor-collector:$DM_IMAGE_TAG" -ec '
            /opt/collector/data_collector --config /app/config.ini --managed-universe --check-config
            for directory in /app/data /app/flow; do
                probe=$(mktemp "$directory/.deploy-write-XXXXXX") || exit 1
                rm -f "$probe"
            done
            for file in /app/data/* /app/data/.collector.lock /app/flow/*; do
                if [ -e "$file" ] && [ ! -w "$file" ]; then
                    echo "Error: runtime path is not writable: $file" >&2; exit 1
                fi
            done
        '
    docker run --rm --network none --read-only --user "$COLLECTOR_UID:$COLLECTOR_GID" \
        --mount "type=bind,src=$COLLECTOR_DIR/data,dst=/data,readonly" \
        --entrypoint python "derivatives-monitor-query:$DM_IMAGE_TAG" -c \
        'from data_provider.storage import Store; s=Store("/data"); s.check_directory(); s.days(); print("Query shared directory readable")'
    docker run --rm --network none --read-only --tmpfs /tmp:mode=1777 \
        --user "$COLLECTOR_UID:$COLLECTOR_GID" --entrypoint nginx "derivatives-monitor-dashboard:$DM_IMAGE_TAG" -t
}

prepare_stock() {
    local folder="$COLLECTOR_DIR/stock-config" example="$REPO_ROOT/stock_collector/config.example.json"
    (umask 077; mkdir -p -- "$folder" "$COLLECTOR_DIR/stock-data")
    if [[ ! -e "$folder/config.json" && ! -L "$folder/config.json" ]]; then
        temp_config=$(mktemp "$folder/.config-XXXXXX")
        cat -- "$example" > "$temp_config"
        ln -T -- "$temp_config" "$folder/config.json" || die '股票配置已存在，未覆盖。'
        rm -f -- "$temp_config"; temp_config=''
    fi
    [[ -w "$COLLECTOR_DIR/stock-data" ]] || die '股票数据目录不可写。'
}

build_release() {
    local service
    local -a missing=()
    [[ "$(git -C "$REPO_ROOT" rev-parse HEAD)" == "$DM_IMAGE_TAG" ]] || die '镜像 SHA 必须等于当前 HEAD。'
    [[ -z "$(git -C "$REPO_ROOT" status --porcelain)" ]] || die '固定版本构建需要干净的工作树。'
    for service in "${services[@]}"; do
        if ! docker image inspect "derivatives-monitor-$service:$DM_IMAGE_TAG" >/dev/null 2>&1; then
            missing+=("$service")
        fi
    done
    if (( ${#missing[@]} )); then compose build "${missing[@]}"; fi
}

require_images() {
    local service
    for service in "$@"; do
        docker image inspect "derivatives-monitor-$service:$DM_IMAGE_TAG" >/dev/null 2>&1 ||
            die "本地缺少 $service:$DM_IMAGE_TAG，请先运行 build。"
    done
}

status() {
    local cid service
    for service in "${services[@]}"; do
        cid=$(compose ps --all --quiet "$service")
        if [[ -z "$cid" ]]; then printf '%s: 尚未部署。\n' "$service"; continue; fi
        printf '%s: ' "$service"
        docker inspect --format 'status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}unknown{{end}} restart_count={{.RestartCount}} last_exit_code={{.State.ExitCode}} image={{.Config.Image}} image_id={{.Image}}' "$cid"
    done
    (cd "$REPO_ROOT" && python3 -m scripts.collection_status "$COLLECTOR_DIR")
}

[[ $# -ge 1 ]] || { usage >&2; exit 2; }
command_name=$1; shift
case "$command_name" in
    build|stock-up) [[ $# -eq 1 && "$1" =~ ^[0-9a-f]{40}$ ]] || { usage >&2; exit 2; } ;;
    up) [[ $# -eq 0 || ( $# -eq 1 && "$1" =~ ^[0-9a-f]{40}$ ) ]] || { usage >&2; exit 2; } ;;
    logs|status|stop|stock-restart|refresh-universe) [[ $# -eq 0 ]] || { usage >&2; exit 2; } ;;
    stock-export) [[ $# -eq 1 && "$1" =~ ^[0-9]{8}$ ]] || { usage >&2; exit 2; } ;;
    evidence) [[ ( $# -eq 1 || $# -eq 2 ) && "$1" =~ ^[0-9]{8}$ && "${2:-0}" =~ ^[0-9]{1,16}$ ]] ||
        { usage >&2; exit 2; } ;;
    verify) [[ $# -eq 1 && "$1" =~ ^[0-9]{8}$ ]] || { usage >&2; exit 2; } ;;
    --help|-h|help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
check_runtime_paths
case "$command_name" in
    stock-export) (cd "$REPO_ROOT" && python3 -m stock_collector --data-dir "$COLLECTOR_DIR/stock-data" export "$1"); exit ;;
    evidence) (cd "$REPO_ROOT" && python3 -m scripts.collection_status "$COLLECTOR_DIR" "$1" "${2:-0}"); exit ;;
    up|build|stock-up) if [[ $# -eq 1 ]]; then DM_IMAGE_TAG=$1; fi ;;
esac
check_docker
case "$command_name" in
    build|up|stock-up|stock-restart|stop)
        command -v flock >/dev/null || die '需要 flock（util-linux）。'
        exec 9<"$COMPOSE_FILE"
        flock -n 9 || die '另一个部署操作正在运行。'
        ;;
esac
check_existing_checkout
case "$command_name" in
    build) build_release ;;
    up)
        if [[ "$DM_IMAGE_TAG" == local ]]; then
            for service in "${services[@]}"; do
                cid=$(compose ps --all --quiet "$service")
                [[ -z "$cid" ]] && continue
                current_image=$(docker inspect --format '{{.Config.Image}}' "$cid")
                [[ ! "$current_image" =~ :[0-9a-f]{40}$ ]] || die '当前为固定版本部署；更新需要显式提供 SHA。'
            done
        fi
        create_config
        check_config
        prepare_stock
        if [[ "$DM_IMAGE_TAG" == local ]]; then compose build "${services[@]}"; else require_images "${services[@]}"; fi
        preflight
        compose up --detach --no-build --pull never "${services[@]}"
        printf '已启动采集、清单维护和查询服务，行情状态请单独核对。\n'
        dashboard_address=$(compose port dashboard 8080)
        query_address=$(compose port query 8000)
        printf '看板：http://%s\nAPI：http://%s/docs\n' "$dashboard_address" "$query_address"
        status
        ;;
    stock-up)
        prepare_stock
        require_images stock-collector
        compose up --detach --no-deps --no-build --pull never stock-collector
        ;;
    stock-restart) compose restart stock-collector ;;
    logs) compose logs --follow --tail 100 "${services[@]}" ;;
    status) status ;;
    refresh-universe)
        compose exec -T universe python collector/scripts/universe.py --data-dir /data
        ;;
    stop)
        compose stop --timeout 60 "${services[@]}"
        printf '所有项目服务已停止；配置、数据和 flow 保留。\n'
        ;;
    verify)
        [[ -f "$COLLECTOR_DIR/data/$1.sqlite" ]] || die "运行目录中找不到日文件：data/$1.sqlite。"
        cid=$(compose ps --all --quiet collector)
        image_name="derivatives-monitor-collector:$DM_IMAGE_TAG"
        if [[ -n "$cid" ]]; then image_name=$(docker inspect --format '{{.Image}}' "$cid"); fi
        docker run --rm --network none --read-only --user "$COLLECTOR_UID:$COLLECTOR_GID" \
            --mount "type=bind,src=$COLLECTOR_DIR/data,dst=/app/data,readonly" \
            --entrypoint /bin/sh "$image_name" /opt/collector/verify.sh "$1"
        ;;
esac
