# -*- coding: utf-8 -*-
"""策略核心离线自测（构造合成K线验证 C1~C4 各分支）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from strategy import (Candidate, DailyBar, board_key, enrich_with_limit_pool,  # noqa
                      evaluate_stock, is_bj, is_limit_up_like, is_new_high, is_st)

CFG = {"high_ndays": 30, "t1_gain_min_pct": 8.0, "t1_amount_min_yi": 5.0,
       "t1_volume_lt_t2": True, "require_new_high": True, "only_main_board": False}
D1, D2 = "2026-09-08", "2026-09-07"


def mk_bars(n=32, closes=None, volumes=None, amounts=None):
    """T-2 索引 n-2，T-1 索引 n-1。默认前30日收盘100~105缓慢上行，T-2放量1000万股，T-1缩量900万股且涨停。"""
    closes = closes or ([100 + i * 0.2 for i in range(n - 2)] + [110.0, 121.0])  # T-2=110, T-1=121 (+10%)
    volumes = volumes or ([1000.0] * (n - 2) + [2000.0, 1500.0])
    amounts = amounts or ([2e8] * (n - 2) + [6e8, 7e8])
    dates = [f"2026-07-{i+1:02d}" for i in range(n - 2)] + [D2, D1]
    bars = [DailyBar(date=dates[i], open=closes[i], high=closes[i] * 1.01, low=closes[i] * 0.99,
                     close=closes[i], volume=volumes[i], amount=amounts[i]) for i in range(n)]
    return bars


passed = 0


def check(name, cond):
    global passed
    assert cond, f"FAIL: {name}"
    passed += 1
    print(f"  ok  {name}")


# 1) 标准命中：T-1 +10% 缩量 30日新高 成交额7亿
c = evaluate_stock(mk_bars(), "600001.SH", "测试股份", D1, D2, CFG)
check("标准 C1~C4 命中", c is not None and abs(c.t1_pct - 10.0) < 0.01 and c.t1_limitup and c.t1_amount_yi == 7.0)

# 2) T-1 放量（量不缩）→ C2 失败
bars_vol = mk_bars()
bars_vol[-1] = DailyBar(date=D1, open=121, high=121, low=121, close=121.0, volume=3000.0, amount=7e8)
c2 = evaluate_stock(bars_vol, "600001.SH", "测试股份", D1, D2, CFG)
check("T-1放量 → 淘汰", c2 is None)

# 3) T-1 未创新高（此前某日更高收盘）→ C3 失败
bars_hi = mk_bars()
bars_hi[20] = DailyBar(date=bars_hi[20].date, open=500, high=500, low=500, close=500.0,
                       volume=1e6, amount=3e8)  # 更早更高收盘
c3 = evaluate_stock(bars_hi, "600001.SH", "测试股份", D1, D2, CFG)
check("未创30日新高 → 淘汰", c3 is None)

# 4) 成交额不足 5 亿 → C4 失败
bars_amt = mk_bars(amounts=[4e8] * 32)
c4 = evaluate_stock(bars_amt, "600001.SH", "测试股份", D1, D2, CFG)
check("成交额<5亿 → 淘汰", c4 is None)

# 5) T-1 涨幅不足 8%（如+7%）→ C1 失败
bars_g = mk_bars(closes=[100 + i * 0.2 for i in range(30)] + [110.0, 117.7])  # +7%
c5 = evaluate_stock(bars_g, "600001.SH", "测试股份", D1, D2, CFG)
check("T-1涨幅7% → 淘汰", c5 is None)

# 6) 创业板 +19.9% 缩量创新高 → 命中（20cm 板也算涨停）
c6 = evaluate_stock(mk_bars(closes=[100 + i * 0.2 for i in range(30)] + [110.0, 131.9]),
                    "300001.SZ", "创业测试", D1, D2, CFG)
check("创业板+19.9% → 命中", c6 is not None and c6.t1_limitup)

# 7) 名称含 ST → 过滤
check("ST 名称过滤", evaluate_stock(mk_bars(), "600001.SH", "*ST测试", D1, D2, CFG) is None)
check("*ST 识别", is_st("*ST海投"))

# 8) 北交所过滤 & 识别
check("BJ 后缀过滤", evaluate_stock(mk_bars(), "920001.BJ", "北交测试", D1, D2, CFG) is None)
check("北交所代码识别", is_bj("430047.BJ") and is_bj("830001.BJ") and is_bj("920001.BJ") and not is_bj("300001.SZ"))
check("科创板代码", board_key("688981.SH") == "star")
check("主板代码", board_key("600519.SH") == "main" and board_key("000001.SZ") == "main")
check("创业板代码", board_key("300750.SZ") == "gem")

# 9) 数据不足 31 根K线（次新）→ 跳过
c9 = evaluate_stock(mk_bars(n=15), "600001.SH", "测试股份", D1, D2, CFG)
check("上市不足31日 → 跳过", c9 is None)

# 9b) 恰好 31 根（i1==30，前30根为比较窗口）→ 应通过
c9b = evaluate_stock(mk_bars(n=31), "600001.SH", "测试股份", D1, D2, CFG)
check("恰好31根K线 → 通过", c9b is not None)

# 10) is_new_high 边界
check("新高判定严格大于", is_new_high(100.0, [99.0, 100.0]) is False and is_new_high(100.1, [99.0, 100.0]) is True)

# 11) 涨停池标签合并 + 评分（P1）
c11 = evaluate_stock(mk_bars(), "600001.SH", "测试股份", D1, D2, CFG)
enrich_with_limit_pool([c11], {"600001.SH": {"continue_day_cnt": 2, "continue_day_text": "2连板",
                                              "limit_up_time": "09:31", "seal_money": 12.5e8,
                                              "limit_up_reason": "AI+算力"}})
check("连板标签合并", c11.continue_day_cnt == 2 and c11.continue_text == "2连板" and c11.limit_up_time == "09:31")
check("封单折算(亿)", abs(c11.seal_money_yi - 12.5) < 0.01)
check("评分生成(连板2+强缩量+早封)", 50 < c11.score <= 100)
# 12) 无涨停池数据也应有基础评分
c12 = evaluate_stock(mk_bars(), "600002.SH", "测试股份", D1, D2, CFG)
enrich_with_limit_pool([c12], {})
check("空标签评分>0", c12.score > 0 and c12.continue_text == "")

print(f"\nALL {passed} CHECKS PASSED")
