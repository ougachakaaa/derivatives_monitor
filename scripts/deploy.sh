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
export DM_IMAGE_TAG=local
readonly config_path="$COLLECTOR_DIR/config.ini"
readonly project_name="${DM_PROJECT_NAME:-derivatives-monitor}"
export QUERY_PORT="${QUERY_PORT:-8001}" DASHBOARD_PORT="${DASHBOARD_PORT:-8102}"
temp_config=''
trap 'if [[ -n "$temp_config" ]]; then rm -f -- "$temp_config"; fi' EXIT

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
usage() { printf 'Usage: %s {build SHA|preflight SHA|up SHA|stock-up SHA|stock-restart|logs|status|stop|refresh-universe|verify YYYYMMDD|stock-export YYYYMMDD|evidence YYYYMMDD [SINCE_US]|sample YYYYMMDD [600|900]|cutover SHA FOLDER [PRIOR_RECORD]|rollback RECORD}\n' "$0"; }
[[ "$project_name" == derivatives-monitor || "$project_name" =~ ^dm-[a-z0-9_-]+$ ]] || die '无效项目名。'
compose_files=(--file "$COMPOSE_FILE")
if [[ -n "${DM_COMPOSE_OVERRIDE:-}" ]]; then
    [[ "$project_name" != derivatives-monitor && -f "$DM_COMPOSE_OVERRIDE" ]] ||
        die 'Compose override 只支持独立测试项目。'
    compose_files+=(--file "$(realpath -- "$DM_COMPOSE_OVERRIDE")")
fi
compose() { docker compose --project-name "$project_name" "${compose_files[@]}" "$@"; }
manage() { compose exec -T monitor /usr/bin/python3 /opt/deployment/container_runtime.py "$@"; }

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
    local ids cid current_dir files role running policy
    ids=$(docker ps -aq --filter "label=com.docker.compose.project=$project_name")
    for cid in $ids; do
        read -r role running policy < <(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Running}} {{.HostConfig.RestartPolicy.Name}}' "$cid")
        files=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$cid")
        current_dir=$(docker inspect --format '{{index .Config.Labels "org.derivatives-monitor.collector-dir"}}' "$cid")
        [[ "$files" == "$COMPOSE_FILE" || ( -n "${DM_COMPOSE_OVERRIDE:-}" && "$files" == "$COMPOSE_FILE,$(realpath -- "$DM_COMPOSE_OVERRIDE")" ) ]] ||
            die '同名部署属于另一 checkout；未操作容器。'
        [[ "${current_dir:-$default_collector_dir}" == "$COLLECTOR_DIR" ]] ||
            die '同名部署绑定其他运行目录；未操作容器。'
        case "$role" in
            monitor)
                [[ -z "$monitor_id" ]] || die '检测到多个 monitor 容器。'
                monitor_id="$cid"
                ;;
            collector|universe|stock-collector|query|dashboard)
                if [[ "$running" == true || "$policy" != no ]]; then
                    [[ "$command_name" == status || "$command_name" == build || "$command_name" == preflight ]] ||
                        die '旧部署需通过维护窗口切换入口优雅停止并禁止自动启动。'
                fi
                ;;
            *) die '同项目含无法识别的容器；未操作容器。' ;;
        esac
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
    local dir
    for dir in data flow stock-data; do
        [[ -d "$COLLECTOR_DIR/$dir" && -r "$COLLECTOR_DIR/$dir" &&
           -w "$COLLECTOR_DIR/$dir" && -x "$COLLECTOR_DIR/$dir" ]] ||
            die "运行目录无所需权限：$dir"
    done
    [[ "$(stat -c '%u' -- "$config_path")" == "$COLLECTOR_UID" ]] ||
        die 'config.ini 的所有者须为运行身份。'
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

require_image() {
    local revision
    revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'         "derivatives-monitor:$DM_IMAGE_TAG") || die '本地缺少固定镜像；请先运行 build。'
    [[ "$revision" == "$DM_IMAGE_TAG" ]] || die '镜像 revision 与目标 SHA 不符。'
}

build_release() {
    [[ "$(git -C "$REPO_ROOT" rev-parse HEAD)" == "$DM_IMAGE_TAG" ]] || die '镜像 SHA 必须等于当前 HEAD。'
    [[ -z "$(git -C "$REPO_ROOT" status --porcelain)" ]] || die '固定版本构建需要干净的工作树。'
    if ! docker image inspect "derivatives-monitor:$DM_IMAGE_TAG" >/dev/null 2>&1; then
        compose build monitor
    fi
    require_image
    docker image inspect --format 'image_id={{.Id}} revision={{index .Config.Labels "org.opencontainers.image.revision"}}'         "derivatives-monitor:$DM_IMAGE_TAG"
}

status() {
    if [[ -n "$monitor_id" ]]; then
        docker inspect --format 'container={{.Id}} status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}unknown{{end}} started={{.State.StartedAt}} restart_count={{.RestartCount}} image={{.Config.Image}} image_id={{.Image}}' "$monitor_id"
        if [[ "$(docker inspect --format '{{.State.Running}}' "$monitor_id")" == true ]]; then
            manage status
        fi
    else
        printf '单容器尚未部署。\n'
    fi
    (cd "$REPO_ROOT" && python3 -m scripts.collection_status "$COLLECTOR_DIR")
}

[[ $# -ge 1 ]] || { usage >&2; exit 2; }
command_name=$1; shift
case "$command_name" in
    build|up|preflight|stock-up) [[ $# -eq 1 && "$1" =~ ^[0-9a-f]{40}$ ]] || { usage >&2; exit 2; } ;;
    cutover) [[ ( $# -eq 2 || $# -eq 3 ) && "$1" =~ ^[0-9a-f]{40}$ ]] || { usage >&2; exit 2; } ;;
    rollback) [[ $# -eq 1 ]] || { usage >&2; exit 2; } ;;
    logs|status|stop|stock-restart|refresh-universe) [[ $# -eq 0 ]] || { usage >&2; exit 2; } ;;
    stock-export|verify) [[ $# -eq 1 && "$1" =~ ^[0-9]{8}$ ]] || { usage >&2; exit 2; } ;;
    sample) [[ ( $# -eq 1 || $# -eq 2 ) && "$1" =~ ^[0-9]{8}$ && "${2:-900}" =~ ^(600|900)$ ]] || { usage >&2; exit 2; } ;;
    evidence) [[ ( $# -eq 1 || $# -eq 2 ) && "$1" =~ ^[0-9]{8}$ && "${2:-0}" =~ ^[0-9]{1,16}$ ]] ||
        { usage >&2; exit 2; } ;;
    --help|-h|help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
check_runtime_paths
case "$command_name" in
    stock-up) die '请用统一镜像的 up SHA 部署。仅更新股票配置或 Key 时使用 stock-restart。' ;;
    stock-export) (cd "$REPO_ROOT" && python3 -m stock_collector --data-dir "$COLLECTOR_DIR/stock-data" export "$1"); exit ;;
    evidence) (cd "$REPO_ROOT" && python3 -m scripts.collection_status "$COLLECTOR_DIR" "$1" "${2:-0}"); exit ;;
    verify) (cd "$REPO_ROOT" && python3 -m scripts.verify_market "$COLLECTOR_DIR/data" "$1"); exit ;;
    cutover|rollback)
        exec 8<"$COLLECTOR_DIR"
        flock -n 8 || die '维护窗口操作已在执行。'
        (cd "$REPO_ROOT" && python3 -m scripts.cutover "$command_name" "$@"); exit ;;
    build|up|preflight) DM_IMAGE_TAG=$1 ;;
esac
check_docker
case "$command_name" in
    build|up|stock-restart|stop)
        command -v flock >/dev/null || die '需要 flock（util-linux）。'
        exec 9<"$COMPOSE_FILE"
        flock -n 9 || die '另一个部署操作正在运行。'
        ;;
esac
monitor_id=
check_existing_checkout
case "$command_name" in
    build) build_release ;;
    preflight) require_image; check_config; preflight ;;
    up)
        require_image
        create_config
        check_config
        prepare_stock
        mkdir -p -- "$COLLECTOR_DIR/data" "$COLLECTOR_DIR/flow"
        preflight
        compose up --wait --wait-timeout 75 --no-build --pull never monitor
        printf '看板：http://%s\nAPI：http://%s/docs\n' "$(compose port monitor 8080)" "$(compose port monitor 8000)"
        monitor_id=$(compose ps -q monitor)
        status
        ;;
    stock-restart|refresh-universe) manage "$command_name" ;;
    logs) compose logs --follow --tail 100 monitor ;;
    status) status ;;
    sample)
        [[ -n "$monitor_id" ]] || die '单容器尚未部署。'
        (cd "$REPO_ROOT" && python3 -m scripts.sample_live "$COLLECTOR_DIR" "$1" "$monitor_id" --seconds "${2:-900}")
        ;;
    stop) compose stop --timeout 60 monitor ;;
esac
