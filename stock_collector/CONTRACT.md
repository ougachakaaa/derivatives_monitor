# TickFlow 股票采集契约

## 授权、配置与时段

股票服务属于独立故障域。它只使用注册免费套餐的 `POST /v1/quotes`，通过 `x-api-key` 鉴权，以 `symbols` 批量请求。服务读取最多五只沪深 A 股的固定名单，默认间隔为 60 秒。间隔支持 7 至 7200 整秒。账户共享频率预算，同一账户的其他程序也须计入；本服务通过单写锁及预先持久化的预约约束每滚动 60 秒最多十次，超时和结果不确定的请求也占用预算。HTTP 超时为 8 秒，暂时故障等待正常轮询，429 遵循 `Retry-After` 或默认冷却 60 秒，401/403 停止请求直至重启。Key 在容器内只从只读配置目录读取。缺失、无效本地配置或禁用状态仍提供状态心跳，且不发请求。

时区为 Asia/Shanghai。经审核的 2026、2027 年历只在正常交易日的 09:30–11:30 和 13:00–14:57 连续竞价区间查询，起点包含、终点排除。午休单独标记，跳过集合竞价和盘后交易，未覆盖年份保持 `calendar_unknown`。节假日表依据[沪市 2026](https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml)、[沪市 2027](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml)、[深市 2026](https://investor.szse.cn/disclosure/notice/general/t20251222_618087.html)、[深市 2027](https://www.szse.cn/English/services/trading/calendar/)；时段规则依据[沪市](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)和[深市](https://docs.static.szse.cn/www/lawrules/rule/trade/current/W020260424690713155663.pdf#page=7)交易所公告。

本地个人研究、备份及长期留存遵守 TickFlow 的数据使用授权。原始行情仅供本地只读抽查和个人导出。API 或第三方分发不在本服务接口范围内。依据[套餐说明](https://tickflow.org/pricing/)、[OpenAPI](https://docs.tickflow.org/zh-Hans/api-reference/openapi.json)、[官方 SDK](https://github.com/tickflow-org/tickflow)和[行情口径与数据授权](https://docs.tickflow.org/zh-Hans/faq)。

## 事实存储和只读接口

- 日库文件为请求开始时交易日的 `YYYYMMDD.sqlite`，schema v1。服务单写，SQLite WAL。每个 `batches` 记录 Run、配置标的、请求起始、响应或错误到达、事务提交时点、HTTP 状态和退避截止时间。时间戳为整数 Unix 毫秒。请求发出前独立提交预约，崩溃后结果无法确认的预约以 `interrupted` 标识并继续占预算。
- `quotes` 保存 TickFlow 源事实、证券与交易所、请求交易日、独立的来源日期和毫秒行情时间、来源 session 及可用价格、当日开高低、前收盘、累计成交量和成交额。价格单位为人民币。快照接口未明示量额单位，保持原值并记录单位 `unknown`。供应商 FAQ 中的日 K 口径不映射到实时快照。可选值缺失或无效时为 NULL。
- `observations` 按批次和配置标的记录质量及新增、重复、同时间修订、缺标的或同批冲突。规范字段相同的同标的快照只写一条 `quotes`，同时保留每次重复观察。源日期早于或异于请求日、或年龄大于采样间隔两倍且至少 120 秒时标记陈旧。超出接收时间 1 秒的时间戳标记未来时间。停牌状态仅采信来源明确提供的词值。
- 响应的行情、观察和批次归档共用一个事务。完成批次再次写入无副作用。实际观察之外不生成区间 OHLC，也不填补缺失报价。未配置或禁用时只发布状态文件。状态中的时间可引用上一有数据交易日，写入数与请求计数只指当前请求日，`uncertain` 单列。日内数据可按 [README](README.md) 只读导出。
