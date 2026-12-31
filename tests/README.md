# Repository Verification

根 `tests/` 拥有跨模块测试与 repository-level verification。模块内部行为、fixture、oracle 和 SDK 校验留在对应模块；本目录的 runner 只选择 scope、调用 owner 入口、聚合结果并保存证据。结果分类、TEST DOUBLE、证据身份和现场边界统一见[验证证据语义](../docs/verification.md)。

<a id="profiles"></a>

## Profiles

从仓库根目录运行：

```bash
python3 tests/run.py docs
python3 tests/run.py analytics-contract
python3 tests/run.py analytics
python3 tests/run.py offline
python3 tests/run.py native
python3 tests/run.py native-recovery
python3 tests/run.py browser
python3 tests/run.py packaging
python3 tests/run.py docker
python3 tests/run.py docker-recovery
```

| Profile | 前提与动作 |
|---|---|
| `archive` | 隔离 TEST DOUBLE 日归档、下载、校验和恢复，以及只读盘中证据回归 |
| `docs` | 检查链接、authority、依赖方向、模块 Docker policy、Collector SDK manifest，并运行检查器自测；不访问外网 |
| `analytics-contract` | 标准库核对 Analytics 拥有的冻结策略、fixture、生成器哈希、价格/IV/delta/远期/两翼及失败回归 |
| `analytics` | 在 contract 检查上运行生产 Analytics、Skew HTTP 与临时 SQLite TEST DOUBLE 回归 |
| `offline` | 重建 Collector，运行 CTest、Collector runtime SQLite/HTTP/healthcheck 闭环、developer runner、Query、Universe、部署替身、股票采集、SQLite CLI、React 与前端构建 |
| `native` | 重建 Collector，运行合成夜盘和真实 HTTP 独立停启测试；仅临时数据和随机端口 |
| `native-recovery` | 重建 Collector、CTest、native watchdog/Universe 离线回归和 Runtime smoke；使用可用 user systemd、sqlite3 CLI、唯一临时 unit 和 TEST DOUBLE SDK，按正式参数验证 heartbeat stall / 强杀后的新 Process、新 Run 和 Market commit，并验证 session recovery 不重启、人工 stop 保持。只操作本次测试 unit，不安装或更改正式服务 |
| `browser` | `native` 范围加 Playwright 浏览器闭环 |
| `packaging` | 用统一镜像和模块 Dockerfile 的 `context-audit` 导出实际上下文，按模块 policy 核对精确文件与字节 |
| `docker` | 包含 `packaging`，再通过隔离 Compose 项目验证统一镜像生命周期、Nginx 代理、只读挂载、v2 Market Bar 持久化及股票 HTTP TEST DOUBLE，使用项目标签及 Docker events 核对创建与停止。HTTP 测试同时记录[当前 v2 读取边界](../docs/acceptance.md) |
| `docker-recovery` | 以真实 Docker Engine、独立项目和 TEST DOUBLE MdApi 验证单容器的股票、Web 和 Collector 独立恢复、人工停止与重建。需要 Docker Compose 和 C/C++ 编译工具。 |

每个 profile 独立；缺依赖、跳过或零项测试按 `NOT_RUN` 处理，不能由其他 profile 的通过替代。`browser` 已覆盖 native HTTP，无需为同一版本重复运行 `native`。报告写入 `artifacts/verification/<UTC>-<profile>-<id>/`。

`docker-recovery` 在 `artifacts/wp4rs-*/evidence.json` 记录故障与恢复事件，保留隔离数据供校验。使用 `python3 -m tests.wp2_scale --fake-md collector/build/Release/libfake_md.so --steady-seconds 180 --watchdog` 复跑规模测试，正式镜像标签之外可用 `--compose-file` 和 `--collector-image` 对比基线。`--limits` 使用 2 vCPU、2 GiB 的四服务容器配额，`--profile-runtime` 收集额外的 Runtime 分段耗时。Collector 测量模式由隔离运行显式设置 `DM_RUNTIME_PROFILE=1`。

`native-recovery` 需要数分钟，真实 systemd 验证的 TEST DOUBLE 配置、unit、日志、Runtime/Market 数据和 `evidence.json` 保存在 `artifacts/native-recovery/<id>/`，路径记录在对应 step 日志。用 monotonic clock 核对恢复时间；结束、失败或中断均清理本次 unit，保留隔离数据证据。缺少 user manager 明确为 `NOT_RUN`；本 profile 不证明真实 CTP 或 Docker 自动恢复。

WP2 的 Compose 规模验收使用已构建的正式镜像和 Collector 测试共享库：

```bash
python3 -m tests.wp2_scale --fake-md collector/build/Release/libfake_md.so
```

运行 100、1,200、2,000 合约的 TEST DOUBLE，写入隔离目录，逐档启停并报告订阅、回调、写入和资源数据。WP2 的 Windows Edge 换月检查使用正在运行的 Dashboard 和已安装前端依赖，从 Windows 执行 `node dashboard/tests/rollover.mjs`。

## Ownership

- `collector/tests/`：Collector runtime、配置、SDK、存储、部署替身与容器生命周期。
- `data_provider/tests/`：Raw read、Calendar、coverage 与 Market Frame owner 行为。
- `analytics/tests/`：Skew 与 Indicator service、冻结 fixture、contract checker 与独立 oracle；`query/tests/`：HTTP adapter 与 composition integration。
- `dashboard/tests/`：React 组件和浏览器交互。
- `tests/`：runner、文档与 repository invariants、developer runner、跨进程和 Docker 闭环。

生产与 TEST DOUBLE 的边界、报告字段和现场门槛见[验证证据语义](../docs/verification.md)，当前缺口见[根 Acceptance](../docs/acceptance.md)及各模块 Acceptance。

## Targeted Commands

Developer runner：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_dev*.py' -v
PYTHONDONTWRITEBYTECODE=1 python3 tests/dev_runner_smoke.py
```

Analytics / Skew：

```bash
python3 analytics/tests/analytics_contract.py
python3 -m unittest analytics.tests.test_analytics_contract -v
```

外部 oracle 仅在独立环境中复核，不加入生产依赖；默认比较且不覆盖 fixture：

```bash
python3 -m venv artifacts/analytics-oracle-env
artifacts/analytics-oracle-env/bin/python -m pip install -r analytics/tests/analytics-oracle-requirements.txt
artifacts/analytics-oracle-env/bin/python analytics/tests/analytics_oracle.py
```

生成器拒绝覆盖已有输出。不得因实现失败重生成 expected、修改冻结容差，或把合成结果登记为真实行情验收。
