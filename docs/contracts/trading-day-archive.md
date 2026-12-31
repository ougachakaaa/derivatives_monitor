# 交易日归档契约

归档 v1 供宿主按需发布和个人研究回读。操作见 [Operations](../operations.md#周末归档和回读)。数据所有权、提交和在线读取依照 [Raw](raw-boundary.md)、[TickFlow](../../stock_collector/CONTRACT.md) 和 [Calendar / Universe](market-session.md)。

## 发布与身份

- 发布目录为 `<store>/YYYYMMDD/rNNNNNNNN-<sha256>/`。最高序号为当前发布。每个发布包含 `manifest.json`、`manifest.sha256` 和白名单内的相对路径。日级锁保护临时目录校验和同文件系统原子重命名。发布后的 revision 保留。相同内容、来源状态和阶段复用 revision，捕获时间和发布时间不参与去重。
- Manifest 记录档案 schema、交易日、revision、前一 revision、阶段、来源状态、部署与 Run 身份、各库抓取区间、schema、行数、时间范围、提交水位、逻辑大小和落盘字节及 SHA-256。Market 和股票使用独立可解压的 SQLite 备份，保留盘后提交。各库快照独立。状态分别为 `available`、`missing`、`disabled`、`unreadable`、`partial`。
- Runtime 保存日切片 JSON，包括按上海日期及 Market 实际收取和提交边界选取的原始 15 秒窗口、有关 Run 及可归属于该日窗口的当前事实。保留原 Run ID，单列无法匹配的 Market Run。Market 的逗号分隔目标与 Runtime 的 JSON 目标按集合核对。切片不是可交给采集进程的 live Runtime 库。
- Universe 关联需要 Run 与同次 Runtime/coverage publication 的 generation，并要求目标一致。归档 generation 保留合约字段、发布元数据及原 manifest 哈希。无法绑定时保留 Run 目标并报告证据缺口。日历保留归档时使用的审核 CFFEX 文件及固定版本股票规则。历史部署绑定由操作者通过固定版本对照确认。WP09A 依据本地只读发布目录输入，保留校验过的日报字段、原发布及日报哈希和质量状态。日报诊断自由文本留在原证据目录。原始行情归档依据存储事实，日报的 FAIL、UNKNOWN 或缺失直接记录。
- 次日 08:40 上海时间前为 `provisional`，之后重新采样的版本为 `reviewed`。阶段表达复核时点；来源、观察证据和清理资格独立判断。线上 SQLite 快照仅从可验证的只读挂载读取已存在的 WAL/SHM。Market 用既有目录锁，股票用日文件锁。确认关闭时持共享锁读取；每次活跃 WAL 备份最多 3 秒，单次 SQLite 锁等待 100 毫秒，超时最多重试一次。Runtime 读取事务预算 50 毫秒，退出时释放 SQLite 读锁。历史库无法安全读取时记录来源状态并保留其他有效证据。

使用观察批次注册表时，日期必须完整归属单一批次。日报由该批次的原配置、样本和发布历史校验。归档记录批次 ID，并对照同身份观测的 CTP 和股票 Run。跨批次或 Run、日报归属无法验证的日期保留可读行情和来源，标记观察证据缺口并阻断清理候选。

## 下载、核验和预览

- 本地或 SSH/rsync 按 revision 传输。按日期区间使用审核年历识别休市、预期缺日和年历未知。临时下载可续传，完整本地副本在再次核验后跳过传输。损坏的本地副本在同版重新下载成功后移至隔离路径。归档内容与清单只接受白名单常规文件路径。
- 本地验收检查 manifest 和文件 SHA-256、SQLite integrity 与适用外键、dataset/schema、行数、时间和提交水位、关联身份及采集样本。恢复解压到独立目录，Market 原始文件可交给 Query，只读库和日历均来自归档。验证成功凭证绑定日期、revision、manifest SHA-256、检查和时点。凭证通过操作者控制的目录交回服务端。
- 清理预览只接受日期当前版本的成功凭证、已复核阶段且必要来源已有证据的归档。重新读取源内容并锁定已有 writer 保护，任何失败、变化、写入冲突或依据不足都阻断候选。候选路径仅限对应日期的日库。v1 的唯一清理接口是 `cleanup --dry-run`。
- 终码 `0` 表示成功，`1` 表示操作或校验失败，`2` 表示输入错误，`3` 表示缺日或来源部分可用。检查和报告按日输出。核验通过的部分归档也可以生成凭证，必要来源缺失仍阻断清理。
