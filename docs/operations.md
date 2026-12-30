<a id="repository-operations"></a>

# 运行、维护与恢复

本文件只提供运行、维护、故障处理与恢复规程，不定义系统结构或业务行为。当前结构见 [Architecture](../ARCHITECTURE.md)，精确部署和读写边界见 [Contracts](README.md)。

实际命令以 [Collector 手册](../collector/README.md)、[Query 手册](../query/README.md)和[Dashboard 手册](../dashboard/README.md)为准。默认看板 `http://127.0.0.1:8101`，API `http://127.0.0.1:8000/docs`。示例日期必须换成已有源 TradingDay；启动成功不代表收到行情。

## 选择运行方式与日常检查

| 方式 | 前提 | 管理入口 |
|---|---|---|
| 前台开发 | Linux/WSL x86-64、Release 构建、query Python 3.12/.venv、Linux Node 22.12+、前端依赖、已有有效配置 | `./dev doctor`；`./dev up` 或 `./dev up <component>`；当前终端 Ctrl-C 结束 |
| Native systemd | 同上并需要用户 systemd | `./collector/scripts/native.sh up`；`status` / `logs` / `update` / `stop` |
| Docker Compose | Docker Engine + Compose v2、Git/Bash、有效配置或首次交互输入 | `./scripts/deploy.sh up`；`status` / `logs` / `stop` / `verify YYYYMMDD` |

同一数据目录只能有一个 Collector。离线测试无需启动真实服务；文档整理无需执行 up/update/stop。宿主安装步骤见各模块 README，不依赖历史报告中 `/tmp` 下的工具路径。

本地前台入口的实现与验证状态见 [Acceptance](acceptance.md)。持久部署的具体步骤如下；工具自身参数入口见 [`collector/scripts` 手册](../collector/scripts/README.md)。

<a id="native-systemd-部署"></a>

## Native systemd 部署

准备好 Collector Release build、`query/.venv`、Dashboard 依赖、有效 `collector/config.ini` 和用户级 systemd 后，执行 `./collector/scripts/native.sh up`。该命令校验依赖和配置、刷新 Universe，将已有配置备份到 `collector/tmp/native-backups/`，校验候选配置后把 `InstrumentsFile` 设为 `data/universe/current/instruments.txt` 并原子替换配置；随后启用并重启 Collector、Query、Dashboard 三个用户服务并启动 Universe timer。因此 `up` 不是只读检查或单纯前台启动。

使用同一入口的 `status`、`logs`、`update` 和 `stop` 管理部署。`update` 获取公开清单且可能在订阅集变化时正常重启活跃 Collector；`stop` 停止服务和 timer，但不取消 enable。Windows 浏览器默认访问 `http://localhost:8101`，FastAPI 文档为 `http://localhost:8000/docs`；WSL 或 Windows 停止、睡眠时采集不会继续。长期禁用自动启动：

```bash
systemctl --user disable derivatives-monitor-{collector,query,dashboard}.service derivatives-monitor-universe.timer
```

Collector 由部署侧 heartbeat 包装器启动，systemd 的 MainPID 是包装器；实际 Collector PID 和 run_id 见 `collector_spawn` / `collector_run_bound` 日志。`runtime_failed` 后可按 `collector_terminate`、`collector_force_kill`、新 spawn/bind 和新 Run 的 Market commit 核对恢复链路。参数、恢复上界和人工 stop 语义统一见 [Native heartbeat 自动恢复](contracts/deployment.md#native-heartbeat-recovery)。不要把 systemd active 或仅新 PID 当成恢复采集的证据。

native `up` 还会预检 sqlite3 CLI 和 healthcheck 使用的 shell/coreutils，并把部署时 PATH 写入 Collector unit。自动重启复用已有 Universe，不再执行启动前网络刷新；升级已有 native 部署需重新执行 `up` 安装 unit。安全工程验证使用 `python3 tests/run.py native-recovery`，只创建独立 TEST DOUBLE unit，不能用正式服务做 stall 注入。

<a id="docker-compose-部署"></a>

## Docker Compose 部署

要求 Linux x86-64 Docker Engine、Compose v2、Git 和 Bash。正式部署先构建本地完整 Git SHA 标签镜像，再指定 SHA 预检并启动。单独构建不会替换运行容器。首次运行创建权限受限的 `collector/config.ini`，已有配置原样复用。默认页面端口为 8101、API 端口为 8000，可用 `DASHBOARD_PORT` 与 `QUERY_PORT` 调整。

原生服务仍在运行或默认端口被占用时，在 WSL 与 Windows 分别确认备用端口后使用独立目录。例如：

```bash
export COLLECTOR_DIR="$HOME/.local/state/derivatives-monitor/runtime"
export DASHBOARD_PORT=8102 QUERY_PORT=8001
install -d -m 700 -- "$COLLECTOR_DIR"
deployment_sha=$(git rev-parse HEAD)
./scripts/deploy.sh build "$deployment_sha"
./scripts/deploy.sh up "$deployment_sha"
./scripts/deploy.sh status
./scripts/deploy.sh logs
./scripts/deploy.sh stop
```

首次可交互建配置，或在运行目录准备权限为 `0600` 的 `config.ini`。复用原生配置时，先将需要的已发布合约清单复制到独立目录，确认 `InstrumentsFile` 以容器内配置所在位置解析，且位于已挂载的数据目录。保留原生 Market DB、Runtime DB 和 flow。部署脚本会报告实际宿主地址。Windows 浏览器用该地址打开页面，并核对 Dashboard 的 `/healthz`、同源 `/api/health`、Query 的 `/healthz` 与 `/docs`。管理同一 Docker 部署时保持相同目录和端口设置。

更新前可将各服务当前镜像 ID 分别打上本地回滚标签，并留存当前 Compose 版本和配置。若更新后的服务有故障，先用部署入口停止本项目，再把保留的镜像标回 Compose 对应的 `derivatives-monitor-*:local` 标签。在配置与镜像兼容的前提下，使用与保留镜像对应版本的 Compose 文件和相同目录、端口与 UID/GID 执行 `docker compose -p derivatives-monitor -f compose.yaml up -d --no-build --pull never`，然后复核健康、数据完整性与浏览器访问。运行前须导出 `COLLECTOR_DIR`、`COLLECTOR_UID=$(id -u)` 和 `COLLECTOR_GID=$(id -g)`，并先通过部署入口的 `status` 核对归属。遇到不兼容的持久库，停在故障排查并保留库、WAL 和 SHM。

`logs` 跟随项目各服务日志，`status` 查看项目各服务状态、重启次数和采集摘要，`stop` 正常停止并保留数据，`verify YYYYMMDD` 在隔离容器中只读检查指定交易日。不要同时运行 native Collector 和 Docker Collector 写同一数据目录。若需保留 Query/Dashboard 而只停止容器 Collector：

```bash
docker stop --time 60 "$(docker ps -q --filter label=com.docker.compose.project=derivatives-monitor --filter label=com.docker.compose.service=collector)"
```

恢复采集时向 `./scripts/deploy.sh up` 提供已验证的 SHA。对自动恢复，从 `watchdog_runtime_failed`、`watchdog_terminate` 和必要时的 `watchdog_force_kill` 核对旧进程退出，再以新 `watchdog_run_bound`、订阅和 `bar_commit` 核对恢复。 `runtime_publication_stale` 时用 `status_write_failed` 和独立的 Market commit 诊断。精确规则见 [Docker heartbeat 恢复](contracts/deployment.md#docker-heartbeat-recovery)。

磁盘告警时只读核对剩余空间、日库/WAL、运行库、清单和日志大小。若 Market 写入失败反复重启，可先人工停止 Collector 并保留 Query 供只读诊断。保留已有日库、WAL 和 Runtime，修复存储后再恢复采集。需要逐合约成功日志时，按 [Collector 配置契约](../collector/CONTRACT.md#行情接入与配置接口)临时启用明细。Compose、镜像输入、挂载和停止宽限的精确约束见 [Deployment Contract](contracts/deployment.md)。

日常分别检查主循环心跳、连接/登录、逐合约订阅、最后 callback 接收/Bar 提交、源 TradingDay 和清单/日历版本；查看 `bar_commit` 与两次只读 Bar 行数/最近 bucket 和 event time 确认推进。市场 CLOSED/BREAK、不活跃合约无推送、订阅失败与进程健康是不同状态，计数与证据口径见 [Raw Boundary](contracts/raw-boundary.md#collector-运行诊断协议)，不要在它们之间直接互推。

### 双源状态与股票更新

从原部署 checkout 和运行目录执行 `./scripts/deploy.sh status`。Docker 容器状态与持久化采集事实分别显示。使用 `./scripts/deploy.sh evidence YYYYMMDD SINCE_US` 取得逐品种和逐标的脱敏计数，含数据库与 WAL 大小、接收和提交等时间。可省略 Unix 微秒起点来查看整日。连续交易时在开始、中途和结束各记录一次，确认真正递增的回调与提交。CTP 的延迟统计配对同一 Bar 的收盘事件与接收时间，覆盖已提交 Bar 的收盘观察。

股票更新使用 `./scripts/deploy.sh stock-up SHA`，本机修改配置或 Key 后执行 `./scripts/deploy.sh stock-restart`。按交易日 CSV、凭据配置及授权范围见[股票采集手册](../stock_collector/README.md)。

### 清单刷新与行情对账

维护进程启动后补查清单，在已确认交易日内检查 08:45、09:00、09:15 盘前时点（北京时间）。手工刷新沿用同一运行目录及项目：

```bash
COLLECTOR_DIR="$HOME/.local/state/derivatives-monitor/wp1" DASHBOARD_PORT=8102 QUERY_PORT=8001 ./scripts/deploy.sh refresh-universe
python3 -m data_provider.contract_coverage --data-dir "$HOME/.local/state/derivatives-monitor/wp1/data"
python3 -m data_provider.contract_coverage --data-dir "$HOME/.local/state/derivatives-monitor/wp1/data" --day YYYYMMDD --since-us UTC_EPOCH_MICROSECONDS
```

将 `YYYYMMDD` 替换为 Collector 报告的原始 CTP 交易日，并选取需要检查的提交窗口。对比清单代次、目标集合、登录、回执、窗口内接收和实际提交。正式 Docker 由挂载目录内的 Universe 决定目标，配置 INI 路径及权限按 [Deployment Contract](contracts/deployment.md) 核对。若更新 INI 时替换了文件 inode，使用正式部署入口重新挂载并核对生效。

## 长期运行环境检查

按 [Deployment 前提](contracts/deployment.md#长期运行环境前提)在固定机器上记录以下检查结果，并使用[现场模板](live-acceptance-template.md#collector-第一阶段可靠性验收)归档。下面的本地只读命令按实际配置目录替换路径。

- **时钟**：使用 `timedatectl status` 查看同步状态，并记录实际时间同步服务的状态与偏移证据；若宿主不支持该命令，使用所部署同步服务的只读诊断。时间异常时先排查宿主同步，不把时间倒退产生的空洞解释成正常采集。
- **写入身份与空间**：核对服务 UID/GID、挂载读写属性，以 Collector 运行身份执行 `test -w collector/data`，用 `df -h collector/data` 和 `df -i collector/data` 查看容量与 inode；这些检查不替代真实 SQLite 成功提交证据。
- **数据库增长**：用 `du -sh collector/data` 记录总量；分别记录各 Market 日库、`collector-runtime.sqlite` 及现存 sidecar 的字节数，多次比较增长与剩余容量。不删除库或 sidecar，也不以文件 mtime 替代 heartbeat。
- **日志**：核对 Compose 的 logging 配置；原生部署可用 `journalctl --user --disk-usage` 查看实际占用，并记录承载日志的 journald 有效容量/保留配置。不能只凭当前日志较小判定已具有 bounded rotation。

Runtime History、native 自动恢复的工程事实及 Docker/现场待验项见 [Acceptance](acceptance.md#collector-第一阶段可靠性缺口)。单独 status/healthcheck 不能作为恢复闭环已成立的证明。

## 前台开发会话

先按三个组件 README 完成 [Collector 构建与配置](../collector/README.md#构建与测试)、[Query 安装](../query/README.md#安装启动与测试)及 [Dashboard 依赖安装](../dashboard/README.md#本地开发)。Runner 只使用已有产物和配置；不会创建配置、刷新 Universe、安装、构建或调用持久部署管理器。

从仓库根目录先检查全部运行条件，再启动本次终端拥有的三个组件：

```bash
./dev doctor --config collector/config.ini
./dev up --config collector/config.ini --query-port 8000 --dashboard-port 8101
```

也可只检查或运行一个组件；单组件不要求另外两个组件的依赖存在：

```bash
./dev doctor collector --config collector/config.ini
./dev up collector --config collector/config.ini

./dev doctor query --data-dir collector/data --query-port 8000
./dev up query --data-dir collector/data --query-port 8000

QUERY_URL=http://127.0.0.1:8000 ./dev doctor dashboard --dashboard-port 8101
QUERY_URL=http://127.0.0.1:8000 ./dev up dashboard --dashboard-port 8101
```

启动选项放在 `up` 或所选组件之后；旧顶层 `./dev collector/query/dashboard` 已退役。参数解析、路径基准、环境变量优先级和联合派生规则以 [Developer Runner Contract](contracts/developer-runner.md#repository-developer-runner-contract) 为准；联合会话不要设置与派生值冲突的 `DATA_DIR` 或 `QUERY_URL`。诊断只检查本地运行条件，不证明 CTP 登录、行情推进、Raw 可读或 Skew 可计算。

保持 `./dev` 在前台；Ctrl-C、SIGTERM 或终端 SIGHUP 会触发本次自有进程的正常收尾，Query/Dashboard 退出或失败不会连带停止 Collector（信号与所有权边界见 [Developer Runner Contract](contracts/developer-runner.md#repository-developer-runner-contract)）。已有端口或 writer 冲突应通过其原管理入口处理。需要跨终端自动启动、重启、状态和日志管理时，改用上表的 native systemd 或 Docker Compose 入口，不要同时写同一 Raw 目录。

## 更新参考与软件

- 原生 `update` 获取并发布公开清单，可能正常重启 Collector；不要把维护命令当成只读检查。具体失败、旧清单保留和发布判定见 [Universe Tool Contract](../collector/scripts/CONTRACT.md)，Docker 使用独立的 Universe 服务维护清单。
- 日历当前覆盖 2026 CFFEX/SHFE 和 2027 CFFEX，跨年前按[年历维护规则](../data_provider/calendars/README.md)审核并发布新版本；发布后的生效行为与 UNKNOWN 语义见 [Data Provider Contract](../data_provider/CONTRACT.md#data-provider-calendar-contract)及共享 [Market Session Contract](contracts/market-session.md#market-session-shared-contract)。
- 软件更新前保留版本、日志和数据。构建与配置预检成功后部署，使用正常 SIGTERM 提交已封口 Bar；当前未结束 bucket 不持久化。Bar 周期固定为 15 秒，不存在运行时采样周期配置。
- 不删除运行依赖的 `collector/build/` 工具、不清理配置/data/flow；Raw、universe 原响应与 generations 暂不自动轮转，观察剩余磁盘并制定保留策略。磁盘故障时优先保留证据，不能删库换取“健康”。

## 故障处理

Query 冷构建若因 PyPI 下载超时或连接重置失败，先检查 Docker 构建网络。WSL 已配置可从 Docker 构建环境访问的代理时，可以先单独构建 Query，再从正式入口重试。设置同一运行目录及端口，导出 `COLLECTOR_UID=$(id -u)` 和 `COLLECTOR_GID=$(id -g)`，并用 `./scripts/deploy.sh status` 核对项目归属：

```bash
docker compose -p derivatives-monitor -f compose.yaml build --build-arg HTTPS_PROXY --build-arg HTTP_PROXY query
./scripts/deploy.sh up
```

API 失败先检查 `/healthz` 与数据读取错误；Collector 可能仍正常采集。心跳缺失/过期不能用旧 JSON 判定健康；Collector Health 的目标语义见 [Contract](contracts/collector-health.md)，当前 unknown/stale 诊断输出与接入缺口见 [Acceptance](acceptance.md#collector-health-缺口)。CTP 断线后的重连由 SDK 处理，应用重新登录订阅；不可声称补回断线期间行情。

持久化错误非零退出；检查空间、权限、writer 冲突及日志。保留未提交 WAL，避免删除 sidecar。崩溃后由正常 Collector/SQLite 恢复，再正常停止验证；不直接改库或伪造 run 结束状态。

Collector 活跃但所查历史日已关闭且缺 sidecar 时，Query 按 [Read Path](contracts/read-path.md#sqlite-只读限制)返回 503。需要读取该日时安排正常停止 Collector 并保留 Query；不得为了绕过错误改成 RW 或直接设置 immutable。若此限制阻断 MVP 的日常回看，记录为未满足 G4，而非隐藏错误。

## 备份与隔离恢复演练

推荐 MVP 使用计划停机备份，步骤可审查且不引入第二个 Raw writer：

1. 记录版本、数据目录、实际日文件、Raw schema、固定 Bar/grace 参数、run ID 和清单/Calendar 版本；选定不覆盖已有文件的备份目的目录。
2. 正常停止 Collector；关闭读连接。确认服务已终止且目录 writer 锁已释放。若是异常退出先完成正常恢复，不删除 WAL；存在非空 WAL 时不能只复制主文件。
3. 对已正常关闭、无非空 WAL 的日库逐个执行只读 `integrity_check` 和 `foreign_key_check`，记录 dataset 身份、行数、run 来源、最大 id、文件 SHA-256。复制日库及重放所需的不可变 Universe generation、Calendar、已审核 ReferenceBundle 和来源原件，记录对应算法版本。配置备份单独以受限权限保存，不进 Git。
4. 把备份复制到全新的隔离恢复目录。比较 SHA-256 和只读完整性、dataset、行数/最大 id；不要覆盖实际 `collector/data/`。按[Query 手册](../query/README.md)使用 `--data-dir` 指向恢复目录，读取样本分钟并比较固定 revision 输出；通过现有离线参考包导入与 Skew API，对相同 Raw revision、ReferenceBundle 和算法版本执行指标重放对账，业务判定仍以 [Analytics / Skew Contract](../analytics/contracts/analytics-skew.md)为准。若没有已审核的生产参考包，将指标重放记为未执行，不得用 TEST DOUBLE 代替 live recovery evidence。
5. 记录备份/恢复耗时、哈希、检查结果和输出路径。恢复原 Collector 后确认同日追加和新心跳，已提交记录未减少；演练日志与真实数据证据单独保存。

备份还须包含 `collector-runtime.sqlite`：正常停止并关闭读连接后，按[运行库协议](contracts/raw-boundary.md#collector-运行诊断协议)只读检查 schema、完整性、runs 生命周期、当前两表身份及 runtime_snapshots 的归属与窗口约束，记录文件哈希并复制到同一隔离备份。异常退出遗留 journal 时先由正常 writer 恢复再停机，不直接复制主文件或删除 journal。恢复副本须核对可关联的 Runtime 与 Market run provenance；没有产出行情的 run 可以没有日库投影，Snapshot 缺失或终止字段为 NULL 不单独证明损坏。重建 Runtime 库前形成的旧 Market provenance 不得用来回填启动或历史观察。旧两表库不是可恢复的当前 Runtime History，开发期显式重建边界见下一段。必要 flow 数据在正常停机后另行保留，不与配置或凭据一起提交 Git。

开发期不兼容 Runtime 库仅按 [Deployment 的有限例外](contracts/deployment.md#数据与隔离)显式重建：停止 Collector、关闭读连接并确认 writer 锁释放，核对实际 DataDirectory 和不兼容 schema，仅删除旧 `collector-runtime.sqlite`，然后启动已实现当前协议的版本创建新库。存在异常退出 journal 时先完成正常恢复及停机，不直接清理 sidecar；不得删除 Market 日库或从其回填 Runtime History。该操作丢弃旧格式运行历史，不是备份恢复或自动升级步骤。

在线备份需 SQLite backup API 或其他已验证的一致性方案，不允许直接复制活跃主文件。当前没有自动在线备份工具；不要把上述人工规程记成已完成演练。运行时 SQLite 的只读锁规则仍适用。
