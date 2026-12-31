<a id="repository-operations"></a>

# 运行、维护与恢复

本文件只提供运行、维护、故障处理与恢复规程，不定义系统结构或业务行为。当前结构见 [Architecture](../ARCHITECTURE.md)，精确部署和读写边界见 [Contracts](README.md)。

实际命令以 [Collector 手册](../collector/README.md)、[Query 手册](../query/README.md)和[Dashboard 手册](../dashboard/README.md)为准。正式看板 `http://127.0.0.1:8102`，API `http://127.0.0.1:8001/docs`。示例日期必须换成已有源 TradingDay；启动成功不代表收到行情。

## 选择运行方式与日常检查

| 方式 | 前提 | 管理入口 |
|---|---|---|
| 前台开发 | Linux/WSL x86-64、Release 构建、query Python 3.12/.venv、Linux Node 22.12+、前端依赖、已有有效配置 | `./dev doctor`；`./dev up` 或 `./dev up <component>`；当前终端 Ctrl-C 结束 |
| Native systemd | 同上并需要用户 systemd | `./collector/scripts/native.sh up`；`status` / `logs` / `update` / `stop` |
| Docker Compose | Docker Engine + Compose v2、Git/Bash、有效配置或首次交互输入 | `./scripts/deploy.sh up SHA`；`status` / `logs` / `stop` / `verify YYYYMMDD` |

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

正式 Docker 部署使用 Linux x86-64 Engine、Compose v2、Git、Bash 和宿主 Python 3。固定版本在干净 checkout 单独构建，默认看板 8102、Query 8001。已有配置和数据目录原样复用。首次启动可交互配置，或预先准备常规 0600 INI。

```bash
export COLLECTOR_DIR="$HOME/.local/state/derivatives-monitor/wp1"
export DASHBOARD_PORT=8102 QUERY_PORT=8001
deployment_sha=$(git rev-parse HEAD)
./scripts/deploy.sh build "$deployment_sha"
./scripts/deploy.sh up "$deployment_sha"
./scripts/deploy.sh status
./scripts/deploy.sh logs
```

Windows 浏览器核对 Dashboard 根页面、`/healthz`、同源 `/api/health` 与 Query 的 `/docs`。日常 `stop` 正常停止一个容器，原有库、WAL 和 flow 保持原位。 `verify YYYYMMDD` 是宿主只读校验，繁忙交易时段使用轻量的 `status` 和按窗口采样的 `evidence`。Collector 失效后用 `watchdog_runtime_failed`、新 PID、Run、订阅和 `bar_commit` 对账，恢复参数见 [Docker heartbeat 自动恢复](contracts/deployment.md#docker-heartbeat-recovery)。

旧五服务迁移使用 `./scripts/deploy.sh cutover "$deployment_sha" "$rollback_folder"`。该入口检查盘后日历、宿主时钟与近期尾盘提交，比较两次水位后保存旧容器、镜像、挂载、旧版 Compose 和部署脚本。停止旧 writer 并验证文件锁后才启动统一镜像。切换前需要完整的旧 CTP 会话证据。新 Run 的验收条件见[部署契约](contracts/deployment.md#正式切换验收)。失败时先停止新 writer，再按记录中的容器 ID 恢复旧版。已完成切换后如需在维护窗口恢复，运行 `./scripts/deploy.sh rollback "$rollback_folder/rollback.json"`。旧容器保持停止且禁用自动启动以供该命令恢复。同一场维护窗口回滚后重试时，可向 `cutover` 传入先前的 `rollback.json`，用已验证的日库指纹重新核对关闭日库水位。恢复记录含宿主路径，应保存在本机。

### 双源状态与股票更新

`./scripts/deploy.sh evidence YYYYMMDD SINCE_US` 给出指定交易日和起始提交时间的只读证据。`./scripts/deploy.sh sample YYYYMMDD` 默认采样 15 分钟，传入 `600` 可采样 10 分钟。以北京时间选取双源重叠的连续交易时段，将 JSON 行保存到本机。终码 2 与 `PENDING_TRADING_WINDOW` 表示日历窗口不合格，终码 3 表示证据尚未达到双源连续性条件。判定和对账口径见[现场证据](verification.md#双源盘中取证)。

股票 Key 或配置更新后运行 `./scripts/deploy.sh stock-restart`。CSV 导出及本机凭据位置见[股票采集手册](../stock_collector/README.md)。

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

在线备份需 SQLite backup API 或其他已验证的一致性方案，不允许直接复制活跃主文件。运行时 SQLite 的只读锁规则仍适用。

## WSL 宿主运行观察

在审查版本的干净开发 worktree 上安装。参数取正式部署根、Compose 项目名、Docker 实际本地镜像 ID、批次 ID 和名称。批次 ID 使用 UUID，两个 user timer 直接绑定该批次的配置。以下命令在首次激活时生成 ID，重装同一批次时沿用其 ID。

```bash
session_id=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
./scripts/install_observation.sh "$HOME/.local/state/derivatives-monitor/wp1" derivatives-monitor \
  "$image_sha" "$session_id" 'Trial Run 01'
python3 -m scripts.observation_session list
systemctl --user list-timers --all 'dm-observation*.timer'
journalctl --user -u dm-observation.service -u dm-observation-report.service
```

从当前安装版本运行观察与审计命令。

```bash
cd "$(systemctl --user show -p WorkingDirectory --value dm-observation.service)"
python3 -m scripts.runtime_observation audit --date "$(TZ=Asia/Shanghai date +%Y%m%d)"
python3 -m scripts.runtime_observation --session active summary --from YYYYMMDD --to YYYYMMDD
python3 -m scripts.runtime_observation --session m1-pilot summary --from YYYYMMDD --to YYYYMMDD
```

手工报告默认保存在当前批次的 `manual/`，已封存批次默认导出至宿主状态目录的 `observation-exports/<session-id>/`。`--output` 可以指定 JSON 和 Markdown 的共同文件名前缀。指定历史复算截止使用 `--cutoff`，分窗或指定来源使用 `--window-start`、`--window-end` 和 Run 参数。严格 as-of 默认检查股票连续竞价的已发生自然分钟起点，`--as-of` 可提供带偏移的研究时点。

新版自动初报与复核写入同一状态根的 `reports/YYYYMMDD/v2/`。`close.json` 和 `review.json` 指向 `revisions/`，`history/` 保存各次发布和不可读尝试。同级 Markdown 可直接阅读。完整修订可在 SQLite 正常换日后由跨日汇总读取。复核日期沿用自然日，交易日连续性由年历判定。缺失或不可读的自动任务会在相邻调度重试，已验证且无较新待核验复核的报告可以复用。单个日期或阶段出现工具异常时，日报服务继续运行同轮其他任务并以非零状态退出。异常及待重试任务分别保存在状态根的 `report-jobs/errors/` 和 `report-jobs/pending/`，后续调度可重试跨出相邻日期的单项异常。业务质量 FAIL 的报告成功发布时，该次任务执行成功。错过多日时，逐个补跑有保留证据的日期。若有新的迟到事实，使用带时区的显式截止重算并保存修订。

```bash
python3 -m scripts.runtime_observation reconcile --date YYYYMMDD --stage close
python3 -m scripts.runtime_observation reconcile --date YYYYMMDD --stage review
python3 -m scripts.runtime_observation reconcile --date YYYYMMDD --stage review --cutoff 'YYYY-MM-DDTHH:MM:SS+08:00'
```

切换前停止两个 timer，等待正在运行的 unit 完成并核对 writer 退出时间。用 `python3 -m scripts.observation_session seal --session SESSION_ID --ended-at ISO_TIMESTAMP` 封存；首次登记 M1 Pilot 时使用 `--session m1-pilot --legacy-started-at ISO_TIMESTAMP`，起止时点取正式部署和退出记录。封存保留旧 `config.json` 和整棵证据目录。新批次的证据放在 `sessions/<session-id>/`，同日切换进入维护日；自动和手工发布均受批次边界约束。回滚时保留两边证据，以实际恢复的镜像及旧采集范围启用独立批次。持久化日报和当前复算状态的判定口径见[长期试运行证据](verification.md#长期试运行证据)。

```bash
systemctl --user disable --now dm-observation.timer dm-observation-report.timer
systemctl --user enable --now dm-observation.timer dm-observation-report.timer
```

在 `Linger=no` 时，最后一个用户会话结束后调度可能停止。WSL 停止或 Windows 休眠会产生观察空洞，恢复后按事实识别；缺少能够判定原因的宿主证据时记录 `UNKNOWN`。观察器每天分卷。建议分别在 30 天和 180 天后人工归档观察原始记录和聚合报告，先保留审查所需的日期、版本和水位。口径见[长期试运行证据](verification.md#长期试运行证据)。

在线日归档使用下文的[周末归档和回读](#周末归档和回读)入口。上述正常停机规程用于完整 Runtime 库及独立审核参考包的备份。

## 宿主自动归档

观察器安装器同时安装 `dm-archive.timer`。归档保存在 `~/.local/state/derivatives-monitor/archive`，可通过 `journalctl --user -u dm-archive.service` 回查结果。用 `systemctl --user start dm-archive.service` 手工触发一次到期检查，或用下节的 `archive verify` 独立复核已发布归档。宿主执行条件与调度见 [Deployment](contracts/deployment.md#宿主定时任务)。

## 周末归档和回读

归档 CLI 使用 Python 标准库。完整格式和状态见 [交易日归档契约](contracts/trading-day-archive.md)。源根目录使用部署的 `data/` 和 `stock-data/`，归档、下载和恢复分别使用独立目录。以现有 WSL 宿主只读命名空间为例，先设置 `FORMAL`、`OBS`、`SERVER`、`COLLECTION_REVISION` 和 `IMAGE_DIGEST`。使用批次注册表时，传 `--observer-dir "$OBS" --observer-session auto`，归档按交易日选择部署，也可指定批次 ID。省略 `--collection-revision` 和 `--image` 可按历史配置读取；若传入则须与所选批次一致。在确认年历文件及股票规则对应固定采集版本后传入 `--calendar-bound`。使用显式 `--calendar-dir` 指定审核 CFFEX 年历目录时，周末范围查询也使用该目录。

```bash
python3 -m scripts.archive list --store "$SERVER" --source-root "$FORMAL" --from 20261221 --to 20261231
systemd-run --user --wait --pipe --collect -p PrivateUsers=yes \
  -p "ReadOnlyPaths=$FORMAL $OBS" -p UMask=0077 -p Nice=10 -p IOSchedulingClass=idle \
  --working-directory="$PWD" /usr/bin/python3 -m scripts.archive create \
  --source-root "$FORMAL" --observer-dir "$OBS" --observer-session auto --store "$SERVER" \
  --calendar-bound \
  --from 20261221 --to 20261231
```

在本机或 NAS 指向日归档根目录，拉取时会自动核验。中断、坏包或更新后重跑同一命令。SSH 使用已有授权、主机密钥和两端 rsync。把 `--source` 换成本机独立目录即可使用本地传输。

```bash
python3 -m scripts.archive pull --source hg@archive-host:/srv/dm/archive \
  --dest "$HOME/dm-history" --from 20261221 --to 20261231
python3 -m scripts.archive verify --store "$HOME/dm-history" --from 20261221 --to 20261231 --json
python3 -m scripts.archive restore --store "$HOME/dm-history" --output "$HOME/dm-restore" --date 20261231
```

恢复结果位于 `$HOME/dm-restore/20261231/<revision>`。在空闲的本地端口启动 [Query](../query/README.md)，将 `DATA_DIR` 指向其中的 `market/`，将 `MARKET_CALENDAR_DIR` 指向 `calendar/`。用 `/api/market-bars?day=20261231&instrument=<实际合约>&limit=1` 查询。股票样本从 `stock/20261231.sqlite` 本地只读导出。固定参考包回放继续依照[隔离恢复规程](#备份与隔离恢复演练)。

将本地 `.receipts/日期/版本.json` 通过已有私有传输路径提供给服务端，保留 `.receipts` 层级。以同一套源路径和部署版本参数运行 `archive cleanup --dry-run --store "$SERVER" --source-root "$FORMAL" --receipts "$RECEIPT_ROOT" --date 20261231`，并传入归档时使用的观察器和年历参数。输出仅为候选和阻断原因。按现有 writer 保护，正式 Collector 持有目录锁时，清理预览会保守阻断。

使用 `archive capacity --store "$SERVER"` 估算 1、5、10、20 日周转量。传入实测或有依据的 `--runtime-per-day`、`--observer-per-day`、`--image-bytes`、`--log-bytes`；缺值为 UNKNOWN。系统预留和安全余量各默认 8 GB，可按目标盘实况调整。
