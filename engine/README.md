# PC 引擎（screener.py）

这个目录是**运行在本机的 PC 引擎源码**。它和仓库里的 `web/` + `strategy.py` 一起组成一台"能跑起来的引擎"：

```
engine/            ← 你在这里（版本库）
  screener.py          主循环：候选池 / 实时快照 / 命中判定 / 看板
  sector_flow.py       板块资金矩阵（埋伏/流出/资金先行/共振）
  notifier.py          提醒（声音 / webhook）
  backtest.py          离线回测（与引擎同一套规则）
  grid_search.py       参数网格搜索
  _selftest.py         自检脚本
  datasource/          行情源：同花顺（主）/ 东财·腾讯·网易（降级）
  config.example.json  配置模板

web/               ← 仓库根目录，看板前端（唯一源）
strategy.py        ← 仓库根目录，选股规则（唯一源，手机端也用同一份）
```

## 铺到运行目录

```bash
python scripts/install_engine.py                  # 铺到默认运行目录
python scripts/install_engine.py --target D:\xxx  # 指定运行目录
python scripts/install_engine.py --check          # 只对比不写盘（漂移检测）
```

铺设内容：`engine/*.py`、`engine/datasource/*`、`mobile/` 运行时、`web/`（运行时清单）、`strategy.py`。

**不碰**：`config.json`（不存在才从 `config.example.json` 生成）、`data/`、`output/`。

## 启动

```bash
cd <运行目录>
python -X utf8 screener.py --interval 30
```

看板固定使用 `http://127.0.0.1:8321`。监听 `0.0.0.0` 且未配置 `web.token` 时会**自动生成访问令牌**，
手机端同步要用带 `?token=` 的地址（网页版「设置 → 手机同步地址」可直接复制）。

## 常用参数

| 参数 | 作用 |
|---|---|
| `--interval 30` | 轮询间隔（秒） |
| `--refresh-pool` | 忽略候选池缓存，强制重算 |
| `--as-of YYYY-MM-DD` | 回放到指定交易日 |
| `--offline` | 只用本地日线，不拉实时快照 |

## 数据

- 日线：本地 DuckDB（`db_path`，默认 `data/market.duckdb`），由 `hithink-finance` CLI 同步
- 实时快照：同花顺 REST；失败自动降级 东财 → 腾讯 → 网易
- 缓存/产物：`output/`（候选池、板块资金、日志）

## 改代码的流程

1. 改**本目录**（`engine/`）或仓库的 `web/`、`strategy.py`
2. `python scripts/install_engine.py` 铺到运行目录
3. 重启引擎
4. 提交前跑 `python scripts/install_engine.py --check`，确认运行目录与源码一致（防漂移）

> 以前引擎代码只在运行目录、不在版本库，换机就丢。现在以仓库为准，
> `--check` 会告诉你运行目录有没有被手改过。

## 离线回测与寻优

```bash
python backtest.py --strategy low_open --from 2026-01-01 --to 2026-06-30
python backtest.py --strategy limit_break --from 2026-01-01 --to 2026-06-30
python grid_search.py --to 2026-06-30 --horizon 3
```

- 参数直接来自 `strategy.DEFAULT_STRATEGY_CONFIG`，与实时引擎一致。
- `limit_break` 的 T-1 炸板由日线重建，无法区分 +3% 止盈与 -3% 止损的先后，结果页会明确标注。
- `sector_lead` 没有历史龙虎榜/板块资金快照，不接受本地日线正式回测，只做前向评估。
