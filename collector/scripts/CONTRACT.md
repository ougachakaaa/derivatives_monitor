<a id="universe-tool-contract"></a>

# Universe tool 长期契约

本契约只定义 `collector/scripts/universe.py` 自身拥有的来源抓取、校验、保留和发布行为。Calendar/Universe 的跨模块版本、日期交接与消费者语义见共享 [Market Session Contract](../../docs/contracts/market-session.md)；系统服务管理见 [Deployment Contract](../../docs/contracts/deployment.md)。

## 能力边界与来源

- 工具按 [MVP](../../docs/mvp.md) 默认采集 IF、IH、IC、IM、IO、HO、MO，沿用 CFFEX 日期文件及 Sina 期权备用发现。通过 `--legacy-scope` 可复验 CFFEX 国债和 SHFE AU/AG 期货。SHFE 使用官方黄金页面 `api.js` 引用的 ContractBaseInfo 日期接口（`ContractBaseInfo<YYYYMMDD>.dat`），只取上市日/到期日/产品类型等清单元数据；工具不把来源中的价格写入持久行情。
- CFFEX 正式范围使用共享 Calendar 确定日期文件，盘后沿用当天。旧范围的 SHFE 使用共享 Calendar 给出的当前/下一逻辑交易日，支持夜盘前发布的次日清单。`--date` 显式指定时两交易所均按该日期查询。缺失 Calendar 时保留旧 SHFE 清单并明确失败，不靠自然日期猜测夜盘归属。
- 来源代码、来源日期、上市日、到期日与产品类型严格验证；SHFE 精确代码为小写 `au` / `ag`。

## 保留、发布与失败

- manifest v1 保留 `products` 键，并记录 exchange、各产品 requested day、来源、完整性和 stale/error 状态；每个产品的已发现精确代码去重。具体字段的跨模块解释由共享 Market Session Contract 拥有。
- SHFE 来源失败或部分返回时按产品保留未到期旧代码并标记 stale/未完整确认；初次 SHFE 无可用代码不能伪装完整覆盖，已有 CFFEX 清单继续可用。
- 全量空清单拒绝发布并保留现有清单。可用结果沿用锁保护和原子 generation 切换。正式 Docker 仅接收 generation 的 `scope` 文件标明 `cffex-index` 的订阅文件；失败必须明确记录。
- 只有已发布合约集变化、从 [Collector 运行库](../../docs/contracts/raw-boundary.md#collector-运行诊断协议)读取的目标订阅集与清单不一致，或已有订阅诊断无法解析时，才请求正常重启指定的活跃 Collector。工具不依据 Market Session 启动或停止 Collector，也不成为 C++ 运行时依赖。
- 重启请求使用 systemd `try-restart`，由 manager 判断活跃状态；不先查询 active 再无条件 restart。人工停止意图与完整生命周期遵守 [Deployment](../../docs/contracts/deployment.md#native-heartbeat-recovery)。

正式清单按产品报告来源日、代次、实际发现、保留和增减，以及月份和行权价 C/P 差异。官方当日来源与链条完整性是独立事实。C/P 配对、已审年历及月份规则可以发现缺口，期权链缺少独立总数时保留未知。正式范围按优先级使用当前官方 `expiry`、同代码既有官方 `expiry`，再按[共享年历规则](../../docs/contracts/market-session.md#calendar-session-rules)推导。候选与旧代码均按目标交易日判断，到期日当天保留，目标交易日超过可确认到期日时剔除。`expiry` 保留官方值。`effective_expiry`、`expiry_source`（`official`、`calendar`、`unknown`）和 `expiry_reason` 表达本次判定依据。缺少确认依据时保留代码，产品标记 stale 并报告到期未知。显式 legacy 范围沿用原口径。官方成功和备用、部分缺失、保留及过期分别报告。

## 验收边界

解析、来源日期、部分失败、旧代码保留、原子发布和重启判定可用明确的 TEST DOUBLE 离线验证。真实 SHFE 清单成功与真实行情权限分别验收；合成来源或时钟不能替代实盘记录，当前证据见[根 Acceptance](../../docs/acceptance.md)。
