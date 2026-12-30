# 股票采集

正式统一容器中的独立股票进程使用 TickFlow 注册免费套餐采集固定股票名单。行为和 SQLite 字段见[采集契约](CONTRACT.md)。

部署入口首次从[配置示例](config.example.json)创建 `$COLLECTOR_DIR/stock-config/config.json`。编辑该文件可更改股票名单、采样间隔或停用服务。取得 TickFlow Key 后，在本机将其保存到同目录 `tickflow.key`，文件只包含 Key，权限为 `0600`。配置和数据与容器生命周期分离。

从已确认的部署 checkout 执行以下命令，沿用正式 `COLLECTOR_DIR` 和端口环境变量。

```bash
./scripts/deploy.sh stock-restart
./scripts/deploy.sh status
./scripts/deploy.sh stock-export YYYYMMDD
```

替换 `YYYYMMDD` 为交易日。导出是本地 CSV，包含批次和逐标的证据，错误批次也可见。休市、缺少 Key、授权错误、限频和陈旧数据可在 `status` 中区分。

在宿主机运行股票采集或其测试时，先在项目使用的 Python 环境安装 SDK 依赖。正式 Docker 镜像在构建时安装，宿主只读取证和 CSV 导出无需安装 SDK。

```bash
python3 -m pip install -r stock_collector/requirements.txt
python3 -m unittest discover -s stock_collector/tests
```
