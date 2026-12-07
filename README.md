# 大A小散 · 妖股低吸雷达 + 个股综合分析

本地运行的 A 股看板：同花顺 REST 直连、**零第三方依赖**，一个 Web 层同时服务电脑浏览器和安卓 App 的 WebView。

三个页面：

| 页面 | 内容 |
|---|---|
| **个股分析** `/` | 市场全景（涨跌分布 / 热门板块 / 涨停·跌停·炸板池 / 连板梯队 / 热股榜·龙虎榜·成交额榜）+ 搜股后的 16 章深度分析 |
| **自选股** `/watchlist` | 自选列表：实时行情 + T-1 涨幅 + **今日是否在雷达池（候选/命中/深水/承接/走弱）** + 备注；拖拽排序、批量粘贴导入、CSV 导出。电脑端为主库，手机端配置电脑地址后自动同步 |
| **选股** `/radar` | 多策略选股：**低吸反包**（T-1 涨停/大涨 → T 日低开 −10%~−3%）、**炸板回封**（T-1 炸板 → T 日低开不破前低）、**板块资金先行**（龙虎榜净买但板块未涨的潜伏）；每个策略一张长条卡，点击看候选池/命中时间线/规则 |
| **复盘** `/review` | 当日盘面复盘：一句话总收口 / 盘型环境 / 资金流证据 / 主线轮动 / 高度单元 / 四分层 / 次日观察与证伪 / 股票池更新 / 风险边界 |

## 一、这个仓库里有什么

| 路径 | 作用 |
|---|---|
| `web/` | **Web 层（唯一源）**：三个页面 + 零依赖 HTTP 服务 + 数据层 + 分析/复盘引擎 |
| `engine/` | **PC 引擎源码**：主循环 / 板块资金 / 提醒 / 回测 / 行情源；用 `python scripts/install_engine.py` 铺到运行目录（`--check` 检测漂移） |
| `mobile/` | 手机端主循环（REST 直连，不依赖 DuckDB）+ 系统通知 |
| `strategy.py` | 低吸策略纯函数（C1~C5 条件、日内承接/走弱判定、候选评分） |
| `android/` | 安卓壳：Chaquopy + WebView + 前台服务 + 设置页 |
| `scripts/check_sync.py` | 校验 `web/` ↔ `android/.../web/` ↔ `mobile/` ↔ `strategy.py` 一致 |
| `.github/workflows/` | `build-apk.yml` 云构建 APK；`check.yml` 语法 / 生成物一致 / 副本一致 |
| `engine/` | **PC 引擎源码**（screener / 板块资金 / 提醒 / 回测 / 行情源），见 [engine/README.md](engine/README.md) |
| `scripts/install_engine.py` | 把 `engine/` + `web/` + `strategy.py` 铺到运行目录；`--check` 检测漂移 |
| `docs/PC_ENGINE.md` | PC 引擎使用说明 |

## 二、PC 引擎怎么跑起来

引擎源码现在也在本仓库 `engine/` 下（`screener.py` / `sector_flow.py` / `notifier.py` /
`backtest.py` / `grid_search.py` / `datasource/`）。用一个命令铺到运行目录：

```bash
python scripts/install_engine.py                  # 铺到默认运行目录
python scripts/install_engine.py --target D:\xxx # 指定运行目录
python scripts/install_engine.py --check          # 只对比不写盘（漂移检测）
```

它会写入 `engine/*.py`、`engine/datasource/*`、`web/`（运行时清单）、`strategy.py`；
**不会覆盖** 已存在的 `config.json`（里面可能是 API Key / 令牌），也不碰 `data/` 与 `output/`。

运行需要这些**本地资源**（不进仓库，属于本机数据）：

| 不进仓库 | 说明 |
|---|---|
| `config.json` | 本机配置（首次可由 `engine/config.example.json` 生成） |
| `data/market.duckdb` | 全市场日线库（约 2.4 GB，用 `hithink-finance` CLI 同步） |
| `output/` | 候选池缓存、板块资金产物、运行日志 |

只想"看盘 + 分析个股 + 复盘"：本仓库 + 手机 App 就够；
要"全市场 DuckDB + 板块资金矩阵 + 回测 + 寻优"：铺好引擎，按 [engine/README.md](engine/README.md) 启动。

## 三、快速开始

### A. 装到手机（推荐，无需本地环境）

1. 仓库 → **Actions → build-apk → Run workflow**（约 2~10 分钟）
2. 下载产物 `daxiaosan-v<版本>-apks`，装 `release/*.apk`（允许"未知来源"）
3. 首次打开填同花顺 **API Key**，点「保存并启动」

版本号与签名的细节（怎么做到"覆盖安装不用卸载"）见 [README_APP.md](README_APP.md)。

### B. 在电脑上看页面

```powershell
python web/dev_server.py      # http://127.0.0.1:8399
```

这是**联调模式**：个股分析与复盘可以用真实数据看，妖股雷达页只有骨架（没有候选池引擎）。
要看完整功能请装 App，或使用 PC 项目的引擎（不在本仓库）。

## 四、数据与口径（摘要）

- 数据源：同花顺 REST（`https://fuyao.aicubes.cn`，请求头 `X-api-key`）。
- **同花顺 REST 没有官方「主力资金 / 大单资金」指标**：复盘页的「资金流证据」用**龙虎榜净额**，页面上已标注口径。
- 龙虎榜每日只覆盖数十只上榜股，不代表全市场资金；概念聚合时同一只票会计入其所有概念，金额不可加总。

完整口径、接口清单、版式与主题说明见 [README_WEB.md](README_WEB.md)。

## 五、文档索引

| 文档 | 内容 |
|---|---|
| [README_APP.md](README_APP.md) | 安卓构建、版本号与签名、App 行为、已知边界、构建失败排查 |
| [README_WEB.md](README_WEB.md) | 三个页面、接口、数据口径、手机/桌面两套版式、浅色深色主题、前端生成脚本、三份副本 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 改什么 → 跑哪个脚本 → 同步到哪；提交前检查清单；CI 说明 |
| [docs/PC_ENGINE.md](docs/PC_ENGINE.md) | PC 引擎（策略条件 / 安装 / 运行 / 输出 / 板块资金矩阵）历史说明 |

## 六、许可与免责

本仓库未附许可证文件（默认保留所有权利）。

第三方依赖的许可情况（**均不影响本项目自由使用与分发**）：

| 依赖 | 用途 | 许可 |
|---|---|---|
| [Chaquopy](https://chaquo.com/chaquopy/) ≥ 12 | 安卓端内置 CPython | MIT（12.0 起开源，原先的商用授权限制已全部移除） |
| Python 3.11 / AndroidX / Kotlin 标准库 | 运行时与安卓壳 | PSF / Apache-2.0 |
| 本仓库 `web/`、`mobile/`、`strategy.py` | 业务代码本身 | 零第三方依赖，仅用标准库 |

数据来自同花顺金融数据服务，**仅供技术研究，不构成任何投资建议**；投资有风险，决策请独立判断。
