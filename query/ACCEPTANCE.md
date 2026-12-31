# Query 当前状态

HTTP 行为见 [Contract](CONTRACT.md)和 [Read Path](../docs/contracts/read-path.md)；数据与指标行为分别见 [Data Provider](../data_provider/CONTRACT.md)和 [Analytics](../analytics/ACCEPTANCE.md)。系统门槛见[根状态矩阵](../docs/acceptance.md)。

<a id="query-indicator-evidence"></a>

| 能力 | 当前状态 | 未验证事项 |
|---|---|---|
| Skew HTTP adapter | 已实现当前、分钟和日序列的参数适配、wire 与错误映射 | 真实业务闭环与性能；业务证据见 Analytics Acceptance |
| Market Indicator HTTP adapter | 已实现严格 JSON/content-type、只读 POST `/api/indicators/evaluate`、异常映射与 no-store；有 composition/error 回归 | 真实 Market Indicator 可用性；业务证据见 Analytics Acceptance |

上述 adapter 仍读取旧 Raw v1 snapshot observation。`/api/market-bars` 独立查询 Raw v2 Bar，覆盖归档恢复样本。Market Frame 的 v2 Bar 时间与 provenance 迁移仍由 [Issue #6](https://github.com/ougachakaaa/derivatives_monitor/issues/6) 跟踪。

工程回归只证明其 TEST DOUBLE 场景，不签收 G3/P1/P2。当前版本需要的回归按 [Repository Verification](../tests/README.md)执行，不从历史通过推断当前部署可用。

Collector 运行诊断已通过 Data Provider 接入唯一当前四表运行库协议；HTTP 仍只投影当前运行状态和事实，不提供 Runtime History API，也不再按连接/订阅输出 Collector healthy/degraded。完整 Health evaluator 仍见[根缺口](../docs/acceptance.md#collector-health-缺口)。
