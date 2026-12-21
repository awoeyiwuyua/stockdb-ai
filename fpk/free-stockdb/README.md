# Free-StockDB 原生飞牛应用包 (`.fpk`)

本目录用于构建飞牛 fnOS 原生应用 `free-stockdb-<ver>-x86_64.fpk`，将上游 `free-stockdb` 行情底座（`stockdb` + `数据更新`）从 `stockdb-ai` Docker 容器彻底剥离出来独立运行。

## 运行边界

- **引擎端口**：`7899`（原生 `stockdb` 二进制）
- **桌面状态面板**：`7898`（`app/bin/ui_server.py`，纯 Python 3 标准库，含每日 `15:50` 定时同步与 `data1/CURRENT` 失败防损坏自动回退）
- **数据卷**：飞牛应用数据目录 `@appdata/free-stockdb`（`TRIM_PKGVAR`），安装或升级不丢失数据
- **安装提醒**：安装时存储空间务必选择空间充足的 **存储空间 1 (`/vol1`)**

## 原生同步与容器的盘后校验

0.9.9 的原生面板负责定时同步和手动补同步。更新器完成下载后，面板还要收到 remote1 重载确认，并从引擎读到当天日线，才会在 `sync.log` 写入带日期的成功事件。休市或上游尚未发布当日日线时，下载可以完成，面板仍会提示生效未验证。此时不要手工补写成功事件。

使用独立引擎的 `stockdb-ai` 需连接原生 7899 端口，配置以下环境变量和只读文件挂载。

| 环境变量 | 容器内的值 | 来源或作用 |
|---|---|---|
| `STOCKDB_NATIVE_SYNC` | `1` | 同步和引擎管理交给原生面板，停用容器内更新器 |
| `STOCKDB_SYNC_LOG` | `/run/native-sync.log` | 只读挂载原生应用数据目录的 `sync.log`，用于核验收盘事件 |
| `STOCKDB_NATIVE_LOG` | `/run/native-ui.log` | 只读挂载同目录的 `ui.log`，用于识别运行中的引擎版本 |

若容器镜像尚未包含配套修复，重新创建容器时须保留 `app.py`、`interfaces/mcp/market_v3.py`、`interfaces/web/handlers.py` 和 `storage/providers/free_stockdb.py` 的只读挂载。重建或轮转原生日志后，核对容器内可见的文件是否仍与原生日志一致。验收需检查引擎版本、最近交易日、带日期的盘后成功事件和新查询的日线终态。原有快照保持原状。

## 上游发新版时如何重打 `.fpk`

1. 下载新版 `free-stockdb-manylinux-x64-v<ver>-more-power.tar`，解压其中的 `stockdb` 与 `数据更新` 放入 `app/bin/` 并赋予可执行权限（`chmod +x`）。
2. 更新 `manifest` 中的 `version` 字段。
3. 在 NAS 上执行：
   ```bash
   fnpack build -d /path/to/free-stockdb
   ```
4. 将产出的 `.fpk` 在飞牛「应用中心 → 手动安装」覆盖升级即可，已有行情数据保留不变。
