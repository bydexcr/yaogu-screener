# -*- coding: utf-8 -*-
"""
backtest.py —— 离线回测（P3）：在历史区间内回放“妖股低吸”信号并统计结果。

规则口径与实时引擎一致：
  C1~C4 在 T-1 全市场扫描（缩量 / 30日新高 / 成交额≥5亿 / 剔除ST北交所）
  C5 命中 = T 日开盘涨跌幅 ∈ [低开区间]（默认 -8%~-5%）
统计：T 日内（开盘→收盘）、T+1..T+N 收盘相对开盘收益、胜率/均值/中位、承接(收在开盘上方) vs 走弱 分组。

用法：
  python -X utf8 backtest.py --from 2026-07-20 --to 2026-09-03 [--horizon 3]
  python -X utf8 backtest.py                     # 默认最近窗口（自动留出 horizon 个交易日观察）
⚠️ 小样本结果仅作研究参考，勿过度外推；信号数量少时谨慎看待统计。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import statistics
import sys
from pathlib import Path
from typing import Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ = None

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from strategy import DailyBar, evaluate_stock  # noqa: E402
from datasource.hithink_source import HithinkSource  # noqa: E402

STRAT_CFG_DEFAULT = {"high_ndays": 30, "t1_gain_min_pct": 8.0, "t1_amount_min_yi": 5.0,
                     "t1_volume_lt_t2": True, "t_open_pct_range": [-8.0, -5.0]}


def main() -> int:
    ap = argparse.ArgumentParser(description="妖股低吸策略离线回测")
    ap.add_argument("--db", default=str(BASE / "data" / "market.duckdb"))
    ap.add_argument("--from", dest="frm", default=None, help="起始 T 日(含)")
    ap.add_argument("--to", dest="to", default=None, help="结束 T 日(含)，需在其后留出观察期")
    ap.add_argument("--horizon", type=int, default=3, help="入场后统计 N 个交易日的收益(默认3)")
    ap.add_argument("--lo", type=float, default=-8.0, help="低开区间下限%(默认-8)")
    ap.add_argument("--hi", type=float, default=-5.0, help="低开区间上限%(默认-5)")
    args = ap.parse_args()
    cfg = dict(STRAT_CFG_DEFAULT)
    cfg["t_open_pct_range"] = [args.lo, args.hi]

    hs = HithinkSource(db_path=args.db, cache_dir=str(BASE / "output"))
    cal = hs.local_distinct_dates()
    if len(cal) < 40:
        print("本地交易日数据不足"); return 1

    # 默认范围：以可观察 horizon 的最后一个 T 日往前 40 个交易日
    last_t_idx = len(cal) - 1 - args.horizon
    to = args.to or cal[last_t_idx]
    if args.frm:
        frm = args.frm
    else:
        idx_to = cal.index(to)
        frm = cal[max(0, idx_to - 39)]
    if to not in cal or frm not in cal:
        print(f"日期不在本地交易日历内 from={frm} to={to}"); return 1

    i_to = cal.index(to)
    # 导出窗口：lookback 到 to+horizon
    look = cal[max(0, cal.index(frm) - 35)]
    end_d = cal[min(len(cal) - 1, i_to + args.horizon)]
    print(f"[回测] 窗口 {look} ~ {end_d}，T 日区间 {frm} ~ {to}，horizon={args.horizon}", flush=True)
    print("[回测] 拉取本地全市场日线…", flush=True)
    bars_map = hs.local_bar_rows(look, end_d)

    try:
        syms = hs.fetch_symbols(exchanges=["SH", "SZ"])
        names = {k: v.name for k, v in syms.items()}
    except Exception:
        names = {}

    # 组织每只股票
    by_code: Dict[str, List[DailyBar]] = {}
    for code, rows in bars_map.items():
        by_code[code] = [DailyBar(date=r.date, open=r.open, high=r.high, low=r.low,
                                  close=r.close, volume=r.volume, amount=r.amount) for r in rows]

    rows_hit: List[dict] = []
    t_idx_start = cal.index(frm)
    t_idx_end = i_to
    total_days = t_idx_end - t_idx_start + 1

    for gt in range(t_idx_start, t_idx_end + 1):
        t_date = cal[gt]
        t1 = cal[gt - 1]
        t2 = cal[gt - 2]
        day_hits = 0
        for code, bars in by_code.items():
            if code not in names:
                continue
            # 仅取 ≤ T-1 的序列评估 C1~C4（与实时一致）
            upto = [b for b in bars if b.date <= t1]
            if len(upto) <= 32:
                continue
            cand = evaluate_stock(upto[-33:], code, names[code], t1, t2, cfg,
                                  exclude_st=True, exclude_bj=True)
            if not cand:
                continue
            # T 日开盘涨跌幅（C5）与当日走势
            bt = next((b for b in bars if b.date == t_date), None)
            if not bt or cand.t1_close <= 0:
                continue
            open_pct = (bt.open / cand.t1_close - 1.0) * 100.0
            lo, hi = cfg["t_open_pct_range"]
            if not (lo <= open_pct <= hi):
                continue
            day_hits += 1
            r0 = (bt.close / bt.open - 1.0) * 100.0 if bt.open > 0 else None      # 开盘→收盘
            dd = (bt.low / bt.open - 1.0) * 100.0 if bt.open > 0 else None        # 开盘后最大回撤
            # 后续 horizon 个自身交易日
            fwd = [b for b in bars if b.date > t_date][:args.horizon]
            rr = [(f.close / bt.open - 1.0) * 100.0 if bt.open > 0 else None for f in fwd]
            rows_hit.append({
                "T": t_date, "thscode": code, "name": names[code],
                "t1_pct": round(cand.t1_pct, 2), "limitup": cand.t1_limitup,
                "vol_ratio": round(cand.volume_ratio, 3), "amount_yi": round(cand.t1_amount_yi, 2),
                "open_pct": round(open_pct, 2),
                "r0_close": round(r0, 2) if r0 is not None else None,
                "dd_low": round(dd, 2) if dd is not None else None,
                "承接": bool(bt.close >= bt.open),
                **{f"r{i + 1}": (round(rr[i], 2) if i < len(rr) and rr[i] is not None else None)
                   for i in range(args.horizon)},
            })
        print(f"  T={t_date} 命中 {day_hits} 只", flush=True)

    # 汇总
    out_csv = BASE / "output" / f"backtest_hits_{frm}_{to}_h{args.horizon}.csv"
    if rows_hit:
        with open(out_csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows_hit[0].keys()))
            w.writeheader()
            w.writerows(rows_hit)

    n = len(rows_hit)
    def _stats(key):
        vals = [r[key] for r in rows_hit if r.get(key) is not None]
        if not vals:
            return None
        pos = sum(1 for v in vals if v > 0)
        return {"n": len(vals), "mean": round(statistics.mean(vals), 2),
                "median": round(statistics.median(vals), 2),
                "win": round(pos / len(vals) * 100, 1), "worst": round(min(vals), 2),
                "best": round(max(vals), 2)}

    lines = [f"\n{'=' * 72}", f"妖股低吸回测汇总  T ∈ [{frm}, {to}]  命中 {n} 只/日",
             f"{'=' * 72}"]
    if not n:
        lines.append("该区间无 C5 命中（低开 5%~8% 的候选极少），无法统计。")
    else:
        days_n = total_days
        lines.append(f"覆盖 {days_n} 个交易日，命中 {n} 次（日均 {n / days_n:.2f}）")
        for label, key in [("T日 开盘→收盘 r0", "r0_close"),
                           *[(f"入场后 T+{k} 收盘 r{k}", f"r{k}") for k in range(1, args.horizon + 1)]]:
            s = _stats(key)
            if s:
                lines.append(f"{label:<20} n={s['n']:>3} mean={s['mean']:>7}% "
                             f"median={s['median']:>7}% win={s['win']}% worst={s['worst']}% best={s['best']}%")
        sdd = _stats("dd_low")
        if sdd:
            lines.append(f"{'入场后最大回撤 dd':<20} n={sdd['n']:>3} mean={sdd['mean']:>7}% worst={sdd['worst']}%")
        # 承接 vs 走弱分组（T 日收盘>开盘 视为承接）
        for grp, flag in [("收盘承接(close>=open)", True), ("收盘走弱(close<open)", False)]:
            sub = [r for r in rows_hit if r["承接"] == flag]
            if sub:
                vals = [r.get("r1") for r in sub if r.get("r1") is not None]
                if vals:
                    lines.append(f"{grp}: n={len(sub)} T+1均值="
                                 f"{round(statistics.mean(vals), 2)}% 胜率="
                                 f"{round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1)}%")
    lines.append(f"明细已写 {out_csv}")
    print("\n".join(lines))

    summary = {"from": frm, "to": to, "horizon": args.horizon, "hits": n,
               "days": total_days,
               "r_stats": {f"r{k}": _stats(f"r{k}") for k in range(0, args.horizon + 1)}}
    (BASE / "output" / f"backtest_summary_{frm}_{to}_h{args.horizon}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
