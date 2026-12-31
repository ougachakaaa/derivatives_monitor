<a id="repository-deployment-contract"></a>

# 部署长期契约

正式 WSL 和 Linux x86-64 部署使用一个完整 Git SHA 镜像、一个 Compose service `monitor` 和一个运行容器。容器内分别运行 CTP Collector、Universe、TickFlow 股票采集、Query 和 Nginx Dashboard。后续正式下载和监控能力遵守同一单容器约束。原生 systemd 是独立开发和诊断入口，遵守同目录单 writer 约束。操作命令见 [Operations](../operations.md)。

## 数据与隔离

- `COLLECTOR_DIR` 指向已存在的宿主绝对目录。继续使用原有 `config.ini`、`data/`、`flow/`、`stock-config/`、`stock-data/`，保留日库、Runtime、Universe、WAL/SHM、股票历史及请求预算。正式升级不得重建数据库或重置状态。
- 容器使用只读根文件系统。管理器先进入各职责的独立文件系统根，再以宿主非零 UID/GID 执行。CTP 配置和股票配置分别只读挂载到各自文件系统根，既有凭据保持 0600。CTP 可写 Raw 与 flow，Universe 复用 Raw 中清单发布路径和锁，股票仅写自身数据。Query 的 Raw bind mount 为只读，Dashboard 无行情挂载。CTP 文件系统根单独挂载官方 SDK 使用的标准随机设备。进程文件系统根内无宿主或外层容器的 procfs，管理 socket 只供外层管理入口使用。正式容器无 Docker socket、privileged 和系统管理 capability。
- 正式构建由根 `Dockerfile` 与 deny-by-default 策略拥有。开发期模块镜像仍各有明确白名单。构建和运行阶段排除凭据、Raw、配置、日志、flow、参考咨询原件与本机工具。正式 CTP 只链接仓库官方 SDK。TEST DOUBLE 由隔离测试显式挂载。
- Query 继续在 8000 提供 API，Nginx 在 8080 提供编译后的 Dashboard 和同源 `/api/` 代理。宿主默认只绑定回环地址的 8001 与 8102。
- Skew 审核参考包可保存在数据目录的 `references/analytics/`，由 Query 随只读 Raw 挂载消费。详见 [Query 手册](../../query/README.md)。

## 正式切换验收

旧五服务迁移须在停止旧进程前获得当前旧 Run 的存活、登录及完整订阅证据。新容器启动后，最多等 90 秒观察不同于旧 Run、启动后有效心跳、连接、登录及逐合约订阅回执。目标集合须非空并与当前有效 Universe 精确一致。清单换代时以当前集合为准。明确订阅失败、过期或残留 Runtime、目标不符、零目标、登录未成功及待订阅超时都无法确认完整恢复。失败沿用旧容器 ID 的回滚路径。正式盘中连续性另按[现场证据](../verification.md#双源盘中取证)确认。


## 生命周期

- `scripts/deploy.sh build SHA` 在干净 checkout 构建固定版本，核对 revision 与镜像 ID。 `up SHA` 校验镜像、宿主配置、目录权限和 Compose 项目归属。容器启动先用实际 Collector 校验配置，再启动五项职责。日常预检、查询、证据及维护均使用宿主和该容器。
- `stock-restart` 终止股票进程组，确认新进程发布新 Run 后返回。股票配置和 Key 替换后通过该入口生效。 `stock-up` 已停用。 `refresh-universe` 复用同一发布工具与锁。 `stop` 保留持久目录。
- 容器 init 转发信号并回收孤儿。管理器独立管理五个进程组。组件退出后分别按 10、20、40、60 秒封顶退避，稳定运行 60 秒后复位。收到停止信号后取消全部重启，再并行终止组件。Docker `unless-stopped` 负责整个容器退出，健康探测结果用于诊断。
- Nginx、Query 和 Collector 主循环探测共同形成 Docker healthcheck。股票缺 Key、外部服务暂时不可用以及行情空窗分别通过运行事实报告。日志经容器 stdout/stderr 输出，Docker 按 10 MB × 3 轮转。
- 原生 systemd 管理器继续使用三个用户服务和 Universe 定时器。CTP 仍使用相同配置、订阅和 15 秒 Bar 约定，见 [Collector Contract](../../collector/CONTRACT.md)。

## Docker Universe

Universe 在容器内独立运行，复用既有数据目录和文件锁，执行启动补查、盘前刷新和重试。失败保留已有发布。Collector 读取原子发布的 generation，仅在代码集合改变时完成当前 Run 并重新初始化 MdApi。精确发布约束见 [Universe Tool Contract](../../collector/scripts/CONTRACT.md)。

## Runtime 自动恢复

主循环失去进展时，恢复闭环为 heartbeat stale、终止旧进程组、创建新的 Collector 进程和 Run、重新登录及订阅、观察新提交。Runtime 发布和落盘由 [Raw Boundary](raw-boundary.md#运行库与发布)定义。CTP 断线或登录等待期间如果主循环仍推进，由 Collector 处理会话恢复。

<a id="docker-heartbeat-recovery"></a>

### Docker heartbeat 自动恢复

管理器直接持有本次 Collector 的私有进展 socket。保留 WP3 的 Run、阶段和成功 publication 绑定。启动、首次有效清单及换月沿用既有 15 秒首次运行宽限、10 秒稳态窗口及每秒检查、连续两次确认。已绑定 Run 的 SQLite publication 暂时失败时仍允许主循环推进，诊断分别显示 publication 过期，连续检查发现已绑定 Run 超过 20 秒未提交时也会恢复该进程。股票主循环使用独立的进度通道，30 秒无进展时终止进程组并按原退避重启。检测到主循环失效后，管理器 TERM，最多等 30 秒后 KILL，回收预算 2 秒。配置内的最坏重新启动预算为稳态约 104 秒、启动约 109 秒，包含 60 秒最大重启退避。人工关闭时 Collector 最多等待 55 秒、其他组件最多 18 秒，随后强杀并回收。Compose 停止宽限 60 秒。上述预算依赖宿主调度与进程能够被回收；真实前置登录和首笔 Market 提交另行验收。

<a id="native-heartbeat-recovery"></a>

### Native heartbeat 自动恢复

原生 Collector unit 的 MainPID 为部署侧 `native_watchdog.py` 包装器；每次包装器只启动一个 Collector 子进程，不自行重启、不调用 Query、不写 Runtime DB。systemd 是唯一自动重启 authority。包装器复用 `healthcheck.sh` 的完整 Runtime schema、只读和存活校验；从启动前记录的 UTC 时间核对 `runs.started_us`，拒绝上一个 Process 遗留的新鲜 heartbeat，首次接受后绑定该 run_id。包装器不会独立更新 heartbeat，也不以 callback 活动替代主循环事实。

| 参数 | 固定 native 策略 |
|---|---|
| 存活窗口 | `0 <= now_us - heartbeat_us <= 10_000_000`，process_state 为 starting/running |
| 检查间隔 / 超时 | 每次检查结束后最多等待 1 秒；整个探测进程组总超时 2 秒，超时强制清理 |
| 启动宽限 | 从 Collector spawn 前起计 15 秒；首次有效发布立即结束宽限，缺失/旧 Run 等不能延长宽限 |
| 失效处理 | 宽限结束后，stale、未来 heartbeat、缺失/不兼容/不可读库、Run 身份变化或探测超时均记为 runtime_failed，开始终止 |
| 终止 | 向自有 Collector 进程组发送 SIGTERM，最多等待 60 秒；仍未退出则 SIGKILL 并回收 |
| systemd 重启 | `Restart=always`、`RestartSec=10`；非人工零退出、非零退出、信号终止均重启 |
| 限制 / 退避 | `StartLimitIntervalSec=0`；固定等待，无指数退避和次数上限 |
| unit 清理 | `KillMode=control-group`、`KillSignal=SIGTERM`、`TimeoutStopSec=60`、`SendSIGKILL=yes`、`FinalKillSignal=SIGKILL`；包装器异常退出也不得留下旧 writer |

稳态从主循环失去进展到新 Collector 启动的配置上界为 **83 秒**（10 秒存活窗口 + 1 秒检查间隔 + 2 秒探测超时 + 60 秒终止宽限 + 10 秒重启等待）；首次有效发布之前阻塞的保守上界为 **88 秒**（15 + 1 + 2 + 60 + 10）。这些是宿主、user systemd、时钟同步、进程调度与 SIGKILL 正常工作的配置时间界限，不是内核不可中断 I/O、宿主暂停或系统资源耗尽时的实时保证，也不是新 Run 成功持久化、CTP 可用或首根 Bar 的时间保证。

自动重启路径没有网络 Universe `ExecStartPre`；`up` 预刷新和既有定时器负责清单更新，重启复用已发布清单。包装器记录 `collector_spawn`、`collector_run_bound`、`runtime_failed`、`collector_terminate`、`collector_force_kill` 等事件及 Collector PID / 已知 run_id。运行库仍由 Collector 独占写入；强杀的旧 Run 可保持结束字段 NULL，不能由 supervisor 补写或推断终止事实。

只要主循环持续发布，CTP disconnect、login 等待、subscription recovery 及无 Tick 均不触发 Process restart。`systemctl stop` 和 native `stop` 不触发 `Restart=always`；停止期间包装器只清理子进程。Universe 仅使用 manager 的 `try-restart` 重启仍活跃的 unit，不通过“先查 active、再 restart”重新拉起已停止的服务。用户管理器以后重新启动时，enabled 服务的启动语义仍沿用[生命周期](#生命周期)。

工程验收使用独立的 `native-recovery` profile，保留真实 user systemd 状态、Process/Run 身份变化、恢复时间及新 Run Market commit，具体命令见 [Repository Verification](../../tests/README.md)。TEST DOUBLE 只证明自动恢复机制；Docker 闭环与真实 CTP 恢复分别见 [Acceptance](../acceptance.md#collector-第一阶段可靠性缺口)。

## 宿主定时任务

单容器部署使用同一固定 revision 的宿主观察器和只读归档工具。systemd user manager 在 16:00 生成日报，16:10 归档，08:40 复核，08:45 检查复核变化。17:15 和 20:15 提供补偿机会，持久 timer 恢复后也会查找遗漏交易日。交易日历与归档策略见 [Trading Day Archive](trading-day-archive.md)，安装和回查见 [Operations](../operations.md#宿主自动归档)。

## 长期运行环境前提

- 宿主系统时间必须可靠同步；heartbeat、received、committed、Runtime interval 和 Market close grace 均依赖 wall clock。明显时钟漂移不属于正常运行条件，须保留同步状态证据并处理异常。
- Market DB、Runtime DB 及必要 CTP flow 数据都必须位于持久目录中，遵守[数据与隔离](#数据与隔离)；container、image、binary 或 deployment 更新不得删除历史数据。
- Collector 运行身份必须能够写 data directory，磁盘须有足够空间，并能观察 Market / Runtime SQLite 及其 sidecar 的大小和增长。日志必须有 bounded rotation；Docker 参数沿用[生命周期](#生命周期)，原生部署须声明并核验实际日志容量/保留限制。
- 磁盘耗尽不得通过自动删除已存在的 Raw Market Facts 恢复；处理步骤见 [Operations](../operations.md#长期运行环境检查)。宿主或 supervisor 不运行期间不承诺自动恢复时限。

## Developer runner

本地前台开发会话（仓库根 `./dev`）的命令面、输入解析、进程所有权、开发配置不变量、doctor 账号字段边界及启动/健康证据语义由 [Developer Runner Contract](developer-runner.md)拥有；实际操作见[运行与恢复](../operations.md#前台开发会话)。

## 验收边界

统一 Docker 构建执行 Collector CTest、数据及 Query owner tests 和 Dashboard 测试。隔离环境验证真实 Engine 的单容器生命周期、独立组件恢复、访问权限、浏览器、已提交数据保留和大库只读校验。工程、正式部署和实盘分别记录。

`verify YYYYMMDD` 从宿主执行 Raw v2 只读一致性校验，使用独立临时目录存放 SQLite 临时文件。活跃库读取现存 WAL/SHM；持有共享目录锁且无非空 WAL 时才允许 immutable。精确规则见 [Raw Boundary](raw-boundary.md#只读消费与-wal)。
