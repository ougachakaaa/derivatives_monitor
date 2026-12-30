# TickFlow 股票采集契约

## 授权、配置与时段

股票服务属于独立故障域。它使用 TickFlow 官方 Python SDK 的注册 REST 快照入口。最多五只沪深 A 股固定名单通过 `GET /v1/quotes` 的 `symbols` 参数成批请求，以 `x-api-key` 鉴权，默认间隔为 60 秒。间隔支持 7 至 7200 整秒。账户共享频率预算，同一账户的其他程序也须计入；本服务通过单写锁及预先持久化的预约约束每滚动 60 秒最多十次，超时和结果不确定的请求也占用预算。HTTP 超时为 8 秒，SDK 自动重试禁用，暂时故障等待正常轮询。429 遵循 `Retry-After` 或默认冷却 60 秒，401/403 停止请求直至重启。Key 在容器内只从只读配置目录读取。缺失、无效本地配置或禁用状态仍提供状态心跳，且不发请求。

时区为 Asia/Shanghai。经审核的 2026、2027 年历只在正常交易日的 09:30–11:30 和 13:00–14:57 连续竞价区间查询，起点包含、终点排除。午休单独标记，跳过集合竞价和盘后交易，未覆盖年份保持 `calendar_unknown`。节假日表依据[沪市 2026](https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml)、[沪市 2027](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml)、[深市 2026](https://investor.szse.cn/disclosure/notice/general/t20251222_618087.html)、[深市 2027](https://www.szse.cn/English/services/trading/calendar/)；时段规则依据[沪市](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)和[深市](https://docs.static.szse.cn/www/lawrules/rule/trade/current/W020260424690713155663.pdf#page=7)交易所公告。

本地个人研究、备份及长期留存遵守 TickFlow 的数据使用授权。原始行情仅供本地只读抽查和个人导出。API 或第三方分发不在本服务接口范围内。依据[套餐说明](https://tickflow.org/pricing/)、[OpenAPI](https://docs.tickflow.org/zh-Hans/api-reference/openapi.json)、[官方 SDK](https://github.com/tickflow-org/tickflow)和[行情口径与数据授权](https://docs.tickflow.org/zh-Hans/faq)。

## 事实存储和只读接口

- 日库文件为请求开始时交易日的 `YYYYMMDD.sqlite`，schema v1。服务单写，SQLite WAL。每个 `batches` 记录 Run、配置标的、请求起始、响应或错误到达、事务提交时点、HTTP 状态和退避截止时间。可解析的响应列表记录原始行数，历史批次或无有效响应列表时该项为空。时间戳为整数 Unix 毫秒。请求发出前独立提交预约，崩溃后结果无法确认的预约以 `interrupted` 标识并继续占预算。
- `quotes` 保存 TickFlow 源事实、证券与交易所、请求交易日、独立的来源日期和毫秒行情时间、来源 session 及可用价格、当日开高低、前收盘、累计成交量和成交额。价格单位为人民币。快照接口未明示量额单位，保持原值并记录单位 `unknown`。供应商 FAQ 中的日 K 口径不映射到实时快照。可选值缺失或无效时为 NULL。
- `observations` 按批次和配置标的记录质量及新增、重复、同时间修订、缺标的或同批冲突。规范字段相同的同标的快照只写一条 `quotes`，同时保留每次重复观察。源日期早于或异于请求日、或年龄大于采样间隔两倍且至少 120 秒时标记陈旧。超出接收时间 1 秒的时间戳标记未来时间。停牌状态仅采信来源明确提供的词值。
- 响应的行情、观察和批次归档共用一个事务。完成批次再次写入无副作用。实际观察之外不生成区间 OHLC，也不填补缺失报价。未配置或禁用时只发布状态文件。日内数据可按 [README](README.md) 只读导出。

## 采集状态

- `status.json` 版本 2。根级 `attempted` 为请求预约，`uncertain` 为结果未知的预约子集；`succeeded` 为响应数据可解析为列表的成功批次，含空列表；`http_succeeded` 计入 HTTP 2xx，即使响应体无效；`failed` 为已确认采集失败，可能与 HTTP 成功重叠。`snapshots_written` 为实际新增快照行。以上覆盖 `request_day` 的所有 Run 与名单。历史时间字段可回查之前的日库；`last_error` 可反映历史错误或当前配置、凭据错误。预约、滚动预算及尚未过期的 429 冷却跨 Run 和名单保留。
- `run` 仅统计当前请求日、当前进程 Run 和启动时加载的名单。`attempted`、`http_succeeded` 与 `valid_batches` 分别记录已完成事务的预约、HTTP 成功和含至少一个有效报价的批次。`latest_valid_source_ms` 与 `last_valid_commit_ms` 为该范围内的最新有效来源时间及最近有效批次提交时间。每日切换重置当前日统计，保留日库历史。新 Run 在首个请求前发布等待状态。
- `latest_batch` 描述当前范围内最近一次请求的传输结果、HTTP 状态、接收与提交时间、是否空列表、无法匹配到配置标的的响应行数、逐标的处置和质量。标的有合法同日来源时间、正价格、预期市场，并通过接收时的陈旧、未来时间、停牌和冲突检查时，视为有效。可选字段缺失保留质量标记。有效重复计入观测、有效批次和提交时间，新增行计数保持为零。
- `source_available` 表示当前最新批次有有效标的，`source_fresh` 表示该批至少一个有效标的在当前心跳仍满足同一来源时间窗口。本次没有新鲜行情，且至少一笔报价仅因陈旧而不可用，或已有有效报价在心跳中老化时，状态为 `stale`。仅部分标的新鲜时 `quote_state=partial`；全部新鲜为 `complete`。其他行情状态区分 `waiting`、`unavailable`、`empty_data`、`all_missing`、`all_invalid` 和 `stale`。禁用、缺少配置或 Key、配置或 Key 无效、401/403 时两个源标志为 false；可运行的新 Run 尚无请求时为 null。CLI 遇到旧版状态或过期心跳时将当前行情判断降为未知，仍可呈现历史计数。

- 宿主验收按窗口分别统计原始及有效行情。`latest_quote` 取有效观测中来源时点最新的报价，异常原始行仍保留在历史和按日导出中。对账与双源门槛见[双源盘中取证](../docs/verification.md#双源盘中取证)。
