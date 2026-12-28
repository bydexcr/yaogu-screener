# -*- coding: utf-8 -*-
"""离线回测：使用 strategy.DEFAULT_STRATEGY_CONFIG 的统一参数口径。

支持：
  low_open    低吸反包：全市场 T-1 C1~C4 + T 日低开区间
  limit_break 炸板回封：日线重建 T-1 炸板 + T 日开盘不破 T-1 最低价

sector_lead 依赖历史龙虎榜/板块资金快照，无法用本地日线正式回测，只做前向评估。
日线无法判断 +3% 止盈与 -3% 止损谁先发生；本脚本只计算明确可验证的
r0_close / dd_low / r0_stop（最低触 -3% 按 -3% 计）与 T+1..T+N 收盘收益。
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, List, Optional

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from strategy import (DailyBar, apply_cond5, apply_trigger, board_key,  # noqa: E402
                      evaluate_limit_break, evaluate_stock, evaluate_trend_pullback,
                      strategy_config)
from datasource.hithink_source import HithinkSource  # noqa: E402

STOP_PCT = -3.0


def limit_up_price(prev_close: float, thscode: str) -> float:
    """按板块限幅计算涨停价，四舍五入到分。"""
    b = board_key(thscode)
    ratio = Decimal("0.20") if b in ("gem", "star") else Decimal("0.10")
    price = Decimal(str(prev_close)) * (Decimal("1") + ratio)
    return float(price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def daily_limit_break_info(bars: List[DailyBar], thscode: str,
                           t1_date: str) -> Optional[dict]:
    """用日线近似重建 T-1 炸板：最高触及涨停价且收盘未封住。"""
    idx = next((i for i, b in enumerate(bars) if b.date == t1_date), None)
    if idx is None or idx <= 0:
        return None
    prev = bars[idx - 1]
    cur = bars[idx]
    if prev.close <= 0:
        return None
    limit = limit_up_price(prev.close, thscode)
    if cur.high + 1e-9 < limit or cur.close >= limit - 1e-9:
        return None
    return {
        "open_times": None,
        "first_time": "",
        "break_time": "",
        "turnover_ratio_pct": None,
        "reason": "日线重建炸板",
        "reconstructed": True,
    }


def evaluate_signal(strategy: str, bars: List[DailyBar], code: str, name: str,
                    t1_date: str, t2_date: str, t_date: str, cfg: dict,
                    exclude_st: bool = True, exclude_bj: bool = True):
    """返回 (candidate, T日bar, open_pct) 或 None；与实时引擎复用同一策略函数。"""
    i1 = next((i for i, b in enumerate(bars) if b.date == t1_date), None)
    it = next((i for i, b in enumerate(bars) if b.date == t_date), None)
    if i1 is None or it is None:
        return None
    upto = bars[:i1 + 1]
    if strategy == "low_open":
        cand = evaluate_stock(upto, code, name, t1_date, t2_date, cfg,
                              exclude_st=exclude_st, exclude_bj=exclude_bj)
    elif strategy == "limit_break":
        info = daily_limit_break_info(upto, code, t1_date)
        if info is None:
            return None
        cand = evaluate_limit_break(upto, code, name, t1_date, t2_date, cfg,
                                    break_info=info, exclude_st=exclude_st,
                                    exclude_bj=exclude_bj)
    elif strategy == "trend_pullback":
        cand = evaluate_trend_pullback(upto, code, name, t1_date, t2_date, cfg,
                                       exclude_st=exclude_st, exclude_bj=exclude_bj)
    else:
        raise ValueError("unsupported backtest strategy: %s" % strategy)
    if cand is None:
        return None
    bt = bars[it]
    if bt.open <= 0 or cand.t1_close <= 0:
        return None
    last_pct = (bt.close / cand.t1_close - 1.0) * 100.0
    if strategy == "low_open":
        apply_cond5(cand, bt.open, cand.t1_close, bt.close, last_pct, cfg)
    else:
        apply_trigger(cand, bt.open, cand.t1_close, bt.close, last_pct,
                      cfg, strategy)
    if not cand.hit:
        return None
    return cand, bt, cand.open_pct


def _stats(rows: List[dict], key: str) -> Optional[dict]:
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        return None
    pos = sum(1 for v in vals if v > 0)
    return {"n": len(vals), "mean": round(statistics.mean(vals), 2),
            "median": round(statistics.median(vals), 2),
            "win": round(pos / len(vals) * 100, 1),
            "worst": round(min(vals), 2), "best": round(max(vals), 2)}


def _forward_row(cand, bt: DailyBar, open_pct: float,
                 fwd: List[DailyBar], horizon: int, cost_bps: float = 0.0) -> dict:
    buy = bt.open
    cost_pct = max(0.0, float(cost_bps)) / 100.0
    r0 = (bt.close / buy - 1.0) * 100.0 if buy > 0 else None
    dd = (bt.low / buy - 1.0) * 100.0 if buy > 0 else None
    r0_stop = STOP_PCT if dd is not None and dd <= STOP_PCT else r0
    rets = [((f.close / buy - 1.0) * 100.0 - cost_pct if buy > 0 else None) for f in fwd]
    row = {
        "T": bt.date, "thscode": cand.thscode, "name": cand.name,
        "strategy": cand.strategy, "t1_pct": round(cand.t1_pct, 2),
        "amount_yi": round(cand.t1_amount_yi, 2),
        "open_pct": round(open_pct, 2) if open_pct is not None else None,
        "r0_close": round(r0 - cost_pct, 2) if r0 is not None else None,
        "r0_stop": round(r0_stop - cost_pct, 2) if r0_stop is not None else None,
        "dd_low": round(dd, 2) if dd is not None else None,
        "承接": bool(bt.close >= buy),
    }
    for k in range(1, horizon + 1):
        row["r%d" % k] = round(rets[k - 1], 2) if len(rets) >= k and rets[k - 1] is not None else None
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description="多策略离线回测（统一实时策略口径）")
    ap.add_argument("--db", default=str(BASE / "data" / "market.duckdb"))
    ap.add_argument("--strategy", choices=("low_open", "limit_break", "trend_pullback", "sector_lead"),
                    default="low_open")
    ap.add_argument("--from", dest="frm", default=None, help="起始 T 日(含)")
    ap.add_argument("--to", dest="to", default=None, help="结束 T 日(含)")
    ap.add_argument("--horizon", type=int, default=3, help="观察 T+1..T+N")
    ap.add_argument("--lo", type=float, default=None, help="覆盖策略触发区间下限%%")
    ap.add_argument("--hi", type=float, default=None, help="覆盖策略触发区间上限%%")
    ap.add_argument("--cost-bps", type=float, default=0.0,
                    help="单笔往返成本（基点，1bp=0.01%%；建议至少 15bp）")
    args = ap.parse_args()

    if args.strategy == "sector_lead":
        print("板块资金先行没有历史龙虎榜/板块资金快照，不能用本地日线正式回测；"
              "请继续积累 sector_flow_*.json 后做前向评估。")
        return 2

    cfg = strategy_config()
    if args.strategy == "low_open":
        lo0, hi0 = cfg["t_open_pct_range"]
        cfg["t_open_pct_range"] = [lo0 if args.lo is None else args.lo,
                                   hi0 if args.hi is None else args.hi]
    elif args.strategy == "limit_break":
        lo0, hi0 = cfg["limit_break_open_pct_range"]
        cfg["limit_break_open_pct_range"] = [lo0 if args.lo is None else args.lo,
                                             hi0 if args.hi is None else args.hi]
    else:
        lo0, hi0 = cfg["pullback_open_pct_range"]
        cfg["pullback_open_pct_range"] = [lo0 if args.lo is None else args.lo,
                                          hi0 if args.hi is None else args.hi]

    hs = HithinkSource(db_path=args.db, cache_dir=str(BASE / "output"))
    cal = hs.local_distinct_dates()
    if len(cal) < 40:
        print("本地交易日数据不足")
        return 1

    last_t_idx = len(cal) - 1 - args.horizon
    to = args.to or cal[last_t_idx]
    if args.frm:
        frm = args.frm
    else:
        idx_to = cal.index(to)
        frm = cal[max(0, idx_to - 39)]
    if to not in cal or frm not in cal:
        print(f"日期不在本地交易日历内 from={frm} to={to}")
        return 1

    i_to = cal.index(to)
    look_back = 80 if args.strategy == "trend_pullback" else 35
    look = cal[max(0, cal.index(frm) - look_back)]
    end_d = cal[min(len(cal) - 1, i_to + args.horizon)]
    print(f"[回测:{args.strategy}] 窗口 {look} ~ {end_d}，T 日区间 {frm} ~ {to}，horizon={args.horizon}")
    bars_map = hs.local_bar_rows(look, end_d)
    try:
        syms = hs.fetch_symbols(exchanges=["SH", "SZ"])
        names = {k: v.name for k, v in syms.items()}
    except Exception:
        names = {}

    by_code: Dict[str, List[DailyBar]] = {
        code: [DailyBar(date=r.date, open=r.open, high=r.high, low=r.low,
                        close=r.close, volume=r.volume, amount=r.amount) for r in rows]
        for code, rows in bars_map.items()
    }

    rows_hit: List[dict] = []
    t_idx_start, t_idx_end = cal.index(frm), i_to
    total_days = t_idx_end - t_idx_start + 1

    for gt in range(t_idx_start, t_idx_end + 1):
        t_date, t1, t2 = cal[gt], cal[gt - 1], cal[gt - 2]
        day_hits = 0
        for code, bars in by_code.items():
            name = names.get(code)
            if not name:
                continue
            got = evaluate_signal(args.strategy, bars, code, name, t1, t2,
                                  t_date, cfg)
            if got is None:
                continue
            cand, bt, open_pct = got
            fwd = [b for b in bars if b.date > t_date][:args.horizon]
            rows_hit.append(_forward_row(cand, bt, open_pct, fwd, args.horizon, args.cost_bps))
            day_hits += 1
        print(f"  T={t_date} 命中 {day_hits} 只")

    out_dir = BASE / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_csv = out_dir / f"backtest_hits_{args.strategy}_{frm}_{to}_h{args.horizon}.csv"
    if rows_hit:
        with open(out_csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows_hit[0].keys()))
            w.writeheader()
            w.writerows(rows_hit)

    n = len(rows_hit)
    lines = [f"{'=' * 78}",
             f"{args.strategy} 离线回测  T ∈ [{frm}, {to}]  命中 {n} 次",
             f"{'=' * 78}"]
    if args.cost_bps:
        lines.append(f"已扣除单笔往返成本：{args.cost_bps:.1f} bp")
    if not n:
        lines.append("该区间无命中，无法统计。")
    else:
        lines.append(f"覆盖 {total_days} 个交易日，日均 {n / total_days:.2f} 次")
        for label, key in (("T日开盘→收盘 r0", "r0_close"),
                           ("T日 -3% 止损口径", "r0_stop"),
                           ("T日最大回撤", "dd_low"),
                           *[(f"T+{k} 收盘", f"r{k}") for k in range(1, args.horizon + 1)]):
            s = _stats(rows_hit, key)
            if s:
                lines.append(f"{label:<18} n={s['n']:>3} mean={s['mean']:>7}% "
                             f"median={s['median']:>7}% win={s['win']}%")
        if args.strategy == "limit_break":
            lines.append("口径提示：日线无法还原 +3% 止盈/-3% 止损先后；r0_stop 仅表示最低触及 -3% 时按 -3% 离场。")
        elif args.strategy == "trend_pullback":
            lines.append("口径提示：日线回测只验证 T 日开盘触发；实时执行仍要求价格重新站上开盘价。")
    lines.append(f"明细已写 {out_csv}")
    print("\n".join(lines))

    summary = {"strategy": args.strategy, "from": frm, "to": to, "cost_bps": args.cost_bps,
               "horizon": args.horizon, "hits": n, "days": total_days,
               "r_stats": {k: _stats(rows_hit, k) for k in
                           (["r0_close", "r0_stop", "dd_low"]
                            + [f"r{k}" for k in range(1, args.horizon + 1)])}}
    (out_dir / f"backtest_summary_{args.strategy}_{frm}_{to}_h{args.horizon}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
