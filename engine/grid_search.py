# -*- coding: utf-8 -*-
"""
grid_search.py —— 低开区间参数网格寻优（P3+）
在历史窗口内一次性构建每日 C1~C4 候选，再对多组「低开区间」快速评估，
输出各区间组合的命中数 / T+1 胜率 / 均值 / 入场回撤 等汇总并排序。

用法：
  python -X utf8 grid_search.py --to 2026-09-03 --horizon 3
  python -X utf8 grid_search.py --from 2026-04-01 --to 2026-09-03 --width 3 4
⚠️ 小样本仅供研究排序，勿当作可靠结论；命中<3 的组合会标注样本过少。
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import statistics
import sys
from pathlib import Path
from typing import Dict, List

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from strategy import DailyBar, evaluate_stock  # noqa: E402
from datasource.hithink_source import HithinkSource  # noqa: E402

STRAT_CFG = {"high_ndays": 30, "t1_gain_min_pct": 8.0, "t1_amount_min_yi": 5.0,
             "t1_volume_lt_t2": True}


def build_grid(widths: List[int], lo_min: float = -10.0, hi_max: float = -3.0) -> List[tuple]:
    out = []
    for w in widths:
        for hi in (-8.0, -7.0, -6.0, -5.0, -4.0):
            lo = round(hi - w, 1)
            if lo < lo_min or hi > hi_max or hi < lo:
                continue
            if not any(abs(a - lo) < 1e-6 and abs(b - hi) < 1e-6 for a, b in out):
                out.append((lo, hi))
    return sorted(out, key=lambda p: p[0])


def main() -> int:
    ap = argparse.ArgumentParser(description="低开区间参数网格寻优")
    ap.add_argument("--db", default=str(BASE / "data" / "market.duckdb"))
    ap.add_argument("--from", dest="frm", default=None)
    ap.add_argument("--to", dest="to", default=None)
    ap.add_argument("--horizon", type=int, default=3)
    ap.add_argument("--width", type=float, nargs="*", default=[3, 4, 5], help="低开区间宽度集合")
    ap.add_argument("--lo", type=float, default=-10.0)
    ap.add_argument("--hi", type=float, default=-3.0)
    args = ap.parse_args()

    hs = HithinkSource(db_path=args.db, cache_dir=str(BASE / "output"))
    cal = hs.local_distinct_dates()
    if len(cal) < 60:
        print("本地交易日数据不足"); return 1

    last_t_idx = len(cal) - 1 - args.horizon
    to = args.to or cal[last_t_idx]
    i_to = cal.index(to)
    frm = args.frm or cal[max(0, i_to - 89)]     # 默认约 90 个交易日
    i_frm = cal.index(frm)
    look = cal[max(0, i_frm - 35)]
    end_d = cal[min(len(cal) - 1, i_to + args.horizon)]
    print(f"[网格] 窗口 {look}~{end_d}，T ∈ [{frm},{to}]，horizon={args.horizon}，候选扫描中…", flush=True)

    bars_map = hs.local_bar_rows(look, end_d)
    try:
        syms = hs.fetch_symbols(exchanges=["SH", "SZ"])
        names = {k: v.name for k, v in syms.items()}
    except Exception:
        names = {}

    # 预组织：每只股票 日期->bar 与 升序日期序列（便于 bisect 切片）
    own_dates: Dict[str, List[str]] = {}
    own_bars: Dict[str, Dict[str, DailyBar]] = {}
    for code, rows in bars_map.items():
        if code not in names:
            continue
        dts = []
        mp = {}
        for r in rows:
            dts.append(r.date)
            mp[r.date] = r
        own_dates[code] = dts
        own_bars[code] = mp

    # 第一步：逐 T 日构建候选（C1~C4），并携带当日 bar 与后续 horizon 收盘
    day_cands: Dict[str, List[dict]] = {}
    for gt in range(i_frm, i_to + 1):
        t_date, t1, t2 = cal[gt], cal[gt - 1], cal[gt - 2]
        lst = []
        for code in own_dates:
            dts = own_dates[code]
            j1 = bisect.bisect_left(dts, t1)
            if j1 >= len(dts) or dts[j1] != t1 or j1 < 32:
                continue
            upto = [own_bars[code][d] for d in dts[j1 - 32: j1 + 1]]
            cand = evaluate_stock(upto, code, names[code], t1, t2, STRAT_CFG,
                                  exclude_st=True, exclude_bj=True)
            if not cand:
                continue
            bt = own_bars[code].get(t_date)
            if not bt:
                continue
            rest = [own_bars[code][d] for d in dts[bisect.bisect_right(dts, t_date):][:args.horizon]]
            lst.append({"code": code, "name": names[code], "c": cand, "bt": bt, "fwd": rest})
        day_cands[t_date] = lst
        print(f"  {t_date} 候选 {len(lst)}", flush=True)

    grid = build_grid(args.width, args.lo, args.hi)
    rows_out = []
    for lo, hi in grid:
        hits = []
        for t_date, lst in day_cands.items():
            for it in lst:
                bt = it["bt"]
                base = it["c"].t1_close
                if base <= 0 or bt.open <= 0:
                    continue
                op = (bt.open / base - 1.0) * 100.0
                if not (lo <= op <= hi):
                    continue
                r0 = (bt.close / bt.open - 1.0) * 100.0
                dd = (bt.low / bt.open - 1.0) * 100.0
                rets = [(f.close / bt.open - 1.0) * 100.0 for f in it["fwd"]]
                hits.append({"T": t_date, "code": it["code"], "name": it["name"],
                             "op": op, "r0": r0, "dd": dd,
                             "r1": rets[0] if len(rets) >= 1 else None,
                             "rn": rets[args.horizon - 1] if len(rets) >= args.horizon else None,
                             "cheng": bt.close >= bt.open})
        if not hits:
            rows_out.append({"lo": lo, "hi": hi, "hits": 0}); continue
        r1v = [h["r1"] for h in hits if h["r1"] is not None]
        rnv = [h["rn"] for h in hits if h["rn"] is not None]
        r0v = [h["r0"] for h in hits]
        ddv = [h["dd"] for h in hits]
        def agg(vals):
            return {"n": len(vals),
                    "mean": round(statistics.mean(vals), 2) if vals else None,
                    "med": round(statistics.median(vals), 2) if vals else None,
                    "win": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1) if vals else None,
                    "worst": round(min(vals), 2) if vals else None}
        rows_out.append({
            "lo": lo, "hi": hi, "hits": len(hits),
            "r0": agg(r0v), "dd": agg(ddv), "r1": agg(r1v), f"r{args.horizon}": agg(rnv),
            "承接_n": sum(1 for h in hits if h["cheng"]),
        })

    # 排序：命中≥3 优先看 T+1 胜率，其次命中数；小样本置底
    rows_out.sort(key=lambda r: (-(r.get("hits", 0) >= 3 and (r["r1"].get("win") if r.get("r1") else 0) or -1),
                                 -r.get("hits", 0)))
    print("\n" + "=" * 100)
    print(f"低开区间网格（T+{args.horizon} 口径 r{args.horizon}）：候选≥3 按 (命中≥3, T+1胜率) 降序")
    print("=" * 100)
    print(f"{'低开区间':>10}{'命中':>6}{'r0均值':>9}{'dd最差':>9}{'T+1均值':>9}{'T+1中位':>9}{'T+1胜率':>9}"
          f"{'rN均值':>9}{'rN胜率':>9}{'承接n':>6}")
    best = None
    for r in rows_out:
        if r["hits"] == 0:
            print(f"{str(r['lo']) + '~' + str(r['hi']):>10}{0:>6}   (无命中)")
            continue
        r1, rn = r["r1"], r[f"r{args.horizon}"]
        lab = f"{r['lo']}~{r['hi']}"
        def _p(v, suffix="%"):
            return (f"{v}{suffix}" if v is not None else "-")
        print(f"{lab:>10}{r['hits']:>6}"
              f"{(r['r0']['mean'] or 0):>9}{(r['dd']['worst'] or 0):>9}"
              f"{_p(r1['mean'] if r1 else None, '%'):>9}"
              f"{_p(r1['med'] if r1 else None, '%'):>9}"
              f"{_p(r1['win'] if r1 else None):>9}"
              f"{_p(rn['mean'] if rn else None, '%'):>9}"
              f"{_p(rn['win'] if rn else None):>9}{r['承接_n']:>6}"
              + ("  <== 样本<3" if r["hits"] < 3 else ""))
        if r["hits"] >= 3 and best is None:
            best = r
    if best:
        print(f"\n建议优先参考（命中≥3中排序最靠前）: 低开 [{best['lo']}, {best['hi']}]% 命中{best['hits']}")

    out = Path(BASE / "output" / f"grid_{frm}_{to}_h{args.horizon}.json")
    out.write_text(json.dumps({"from": frm, "to": to, "horizon": args.horizon,
                               "rows": rows_out}, ensure_ascii=False, indent=1), encoding="utf-8")
    csvf = Path(BASE / "output" / f"grid_{frm}_{to}_h{args.horizon}.csv")
    with open(csvf, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["lo", "hi", "hits", "r0_mean", "dd_worst", "r1_mean", "r1_med", "r1_win",
                    f"r{args.horizon}_mean", f"r{args.horizon}_win", "cheng_n"])
        for r in rows_out:
            r1 = r.get("r1") or {}
            rn = r.get(f"r{args.horizon}") or {}
            w.writerow([r["lo"], r["hi"], r["hits"],
                        (r.get("r0") or {}).get("mean"), (r.get("dd") or {}).get("worst"),
                        r1.get("mean"), r1.get("med"), r1.get("win"),
                        rn.get("mean"), rn.get("win"), r.get("承接_n", 0)])
    print(f"结果已写 {csvf}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
