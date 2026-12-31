# 当前产品验收状态

**当前产品尚未完成。** 目标和证据要求见 [MVP](mvp.md)。

| 当前交付范围 | 工程与运行事实 | 待验或待实现 |
|---|---|---|
| WSL Docker 部署 | Compose 通过一个正式容器提供 Collector、Query、Dashboard、Universe 和独立股票采集进程；运行目录与端口可独立于原生服务。Windows 浏览器、真 Docker Engine、空闲及 TEST DOUBLE 证据按部署版本留在 [WP1](https://github.com/ougachakaaa/derivatives_monitor/issues/2) | 真实 CTP 行情和目标低配环境的容量 |
| CTP 股指全合约 | 正式范围按 [MVP](mvp.md)；[WP2](https://github.com/ougachakaaa/derivatives_monitor/issues/3) 记录官方清单、实际目标、实盘登录与订阅回执，分别给出自动刷新与 TEST DOUBLE 验证 | [M1 正式审计](https://github.com/ougachakaaa/derivatives_monitor/issues/9#issuecomment-8243807754) 已取得当日公布七品种的持续实盘落盘证据，期权全挂牌独立完整性和多日稳定性待验 |
| 股票采集与状态 | TickFlow 样本服务、独立日库、只读 CLI 与按日 CSV，范围见[股票采集契约](../stock_collector/CONTRACT.md) | 双源持续真实落盘以 [WP4](https://github.com/ougachakaaa/derivatives_monitor/issues/5) 当轮证据为准；监控工作台、批量归档和回读归入 M2 |
| 按日归档与回读 | 宿主 CLI 按日发布、增量拉取、校验、隔离恢复及清理候选预览，精确行为见[归档契约](contracts/trading-day-archive.md) | 实盘与容量证据见 [WP08](https://github.com/ougachakaaa/derivatives_monitor/issues/8) |
| Raw v2 下游读取 | Collector 提交 v2 `market_bars`；Query 可发现日库并通过 `/api/market-bars` 查询 Raw v2，现行 `/api/summary` 和 `/api/snapshots` 仍通过 Data Provider 的 v1 schema 校验 | [WP5](https://github.com/ougachakaaa/derivatives_monitor/issues/6) 依据 [HTTP 契约](contracts/read-path.md) 迁移汇总、Market Frame 和 Skew provenance，并验证 Dashboard 诊断读取 |

WSL 长期试运行入口见[宿主观察](operations.md#wsl-宿主运行观察)。M2 三个完整交易日联合审查及目标规格实测仍待验。

## 既有单月 Skew 验收

下表保留原有业务及性能门槛。TEST DOUBLE 用于工程验证，实盘、人工使用和性能各需独立证据。

| 门槛 | 当前状态 | 剩余缺口 |
|---|---|---|
| G1 连续真实运行 | 待验 | 固定环境连续三个完整交易日，含 AU/AG 夜盘、跨午夜及交易日切换 |
| G2 可信数据 | Collector 已实现并离线验证 Raw v2 `market_bars`、event-time bucket、partial/continuity、累计 baseline、唯一写入与 WAL；read path 尚未适配 | Data Provider/Query 仍读取旧 schema；完成下游 v2 只读适配及真实 MO 月链验证 |
| G3 正确指标 | Skew 数值核心已实现于旧 observation 输入；新 Bar provenance/时钟尚未实现 | 先完成 Market Frame/Analytics 的 bucket/event-time 接入，再审核官方日参考包并完成至少十个真实时点独立对账 |
| G4 可用页面 | 汇报首页已实现；人工使用待验 | 真实输入上三次日常使用，验证三十秒理解且无需 SQL/日志 |
| G5 恢复可靠 | native heartbeat stale 自动终止/重启已有真实 systemd + TEST DOUBLE 工程闭环；Docker heartbeat 恢复由部署侧包装器执行，版本证据见下表 | 完成下述 Collector 可靠性缺口、最终部署版本回归及真实数据隔离备份恢复验证 |
| G6 可以交付 | 开发、原生与 Docker 入口已提供；最终交付待验 | 固定版本可复现部署，审核限制和阻断项 |
| P1 查询性能 | 未验 | 真实一天完整目标链，至少一百次核心查询，P95 ≤ 2 秒并记录错误 |
| P2 显示延迟 | 未验 | 配对同一 Bar 的 bucket、最后 event、接收、提交和显示时间，实测 ≤ 30 秒目标 |

## Collector 第一阶段可靠性缺口

**Collector 第一阶段未完成。** 完成条件由 [MVP](mvp.md#collector-第一阶段完成条件)拥有，不等同于整体 MVP；完整 Query Health evaluator 与下游页面/指标不阻塞此阶段。

| 能力 | 当前实现事实 | 剩余缺口 |
|---|---|---|
| Runtime History | Collector 已实现严格四表 Runtime schema、逐次 Run 生命周期和 append-only 自然 15 秒 runtime_snapshots；receive/commit time 直接归窗，restart 不继承窗口或计数；Data Provider、Universe、healthcheck 与相关 smoke 均校验完整当前 schema，当前状态链路仍只消费当前两表 | 补充真实长期运行证据；不能把日 Market DB 的 runs 当完整启动历史，且尚不提供 Runtime History HTTP/API/UI |
| History 发布协议 | Collector 已实现 Run 创建失败退出、pending Snapshot 与当前两表原子发布/回滚重试、终止事务、跨库独立提交，以及 restart、前后时钟跳变、缺失窗口和不兼容库拒绝；只读消费者及跨进程 TEST DOUBLE 已对齐唯一当前四表协议，不读取旧格式或建立兼容层 | 在固定环境验证 publication failure、异常终止和恢复；不建立迁移或兼容层 |
| Native heartbeat 自动恢复 | 部署侧只读包装器检测本次 Run heartbeat，失效后 TERM/KILL，systemd 创建新 Process；参数及恢复上界由 [Deployment](contracts/deployment.md#native-heartbeat-recovery)冻结。真实 user systemd + TEST DOUBLE SDK 已覆盖主循环阻塞且 callback 活动、SIGSTOP、异常退出、新 PID / run_id / Market commit，以及 session recovery 不重启和人工 stop 保持 | 固定部署版本的真实 CTP heartbeat stall / 恢复采集仍需现场证据；工程测试不证明前置可用或真实首根行情时限 |
| Docker heartbeat 自动恢复 | 按 [Deployment](contracts/deployment.md#docker-heartbeat-recovery)执行主循环失效检测、终止并独立恢复 Collector；版本级故障注入证据见 [WP3](https://github.com/ougachakaaa/derivatives_monitor/issues/4) | 真实 CTP 连续采集和固定目标服务器容量仍需现场证据 |
| 部署环境 | 已有 data/flow 持久目录约束与 Docker 日志轮转配置 | 固定环境的时钟同步、运行身份可写、剩余空间、Market/Runtime DB 增长观察及原生日志容量/保留限制仍需证据 |
| 真实连续运行 | 尚缺该阶段完整现场证据 | 按 [现场模板](live-acceptance-template.md#collector-第一阶段可靠性验收)完成连续运行、断网、强杀、heartbeat stall 和持久性安全验收，关联故障前后 Runtime/Market 事实，证明实际恢复采集 |

历史观察的协议与 Collector 存储实现已具备，Runtime History 的 HTTP/UI 消费与真实长期验证待完成。窗口内短暂 session 变化及缺失观察的解释能力受 [History 证据边界](contracts/collector-health.md#历史解释边界)约束。不得由文档检查、已有 TEST DOUBLE 或仅 unhealthy 的结果关闭上述门槛。

## Collector Health 缺口

[Collector Health 语义](contracts/collector-health.md)已冻结核心事实、生命周期与三态判定。Collector 当前状态和逐合约事实已实现于独立运行库，Data Provider、Query、coverage、Universe 与 healthcheck 从该库读取；不再使用两份 Collector JSON。具体参数和计数口径见 [Raw Boundary](contracts/raw-boundary.md#collector-运行诊断协议)。运行事实的 TEST DOUBLE 工程验证不证明实盘或完整 Health 已完成。

- 完整 Calendar Health evaluator 尚未实现，当前 HTTP 仅投影进程状态与运行事实。
- 尚需冻结多市场活动 scope 的归并、UNKNOWN Calendar、缺失/损坏事实对应的 Health 输出及原因、feed/persistence 阈值和开盘/启动宽限；不得把未知当休市或据此报告 healthy。
- 仓库整体 offline 回归仍有 developer-runner 工作目录断言不一致；运行事实独立闭环不替代完整开发会话验收。
- Runtime History 的 Collector 存储实现已完成；消费者接入和真实证据见[第一阶段可靠性缺口](#collector-第一阶段可靠性缺口)。结合 Calendar 的完整历史采集完整性解释尚未冻结，不由当前 Health 推导。

模块状态：[Data Provider](../data_provider/ACCEPTANCE.md) · [Analytics](../analytics/ACCEPTANCE.md) · [Query](../query/ACCEPTANCE.md) · [Dashboard](../dashboard/ACCEPTANCE.md)。

运行与恢复见 [Operations](operations.md)，验证命令见 [Repository Verification](../tests/README.md)，结果边界见[证据语义](verification.md)。真实验证使用[现场记录模板](live-acceptance-template.md)，原始证据单独保存，不在本文累计测试流水。
