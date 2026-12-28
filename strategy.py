# -*- coding: utf-8 -*-
"""
strategy.py —— 妖股低吸选股策略核心（纯逻辑，无 IO）

条件（T 为当前交易日，T-1/T-2 为往前数第 1/2 个交易日）：
  C1  T-1 涨停 或 涨幅 > t1_gain_min_pct%(默认 8.0)
  C2  [可选] T-1 成交量 < T-2 成交量，由 t1_volume_lt_t2 控制（默认 False）
  C3  [可选] T-1 收盘价创出 high_ndays(默认 30) 日新高，由 require_new_high 控制
      （默认 False：降级为评分项）
  C4  T-1 成交额 >= t1_amount_min_yi 亿元(默认 10.0)
  C5  T 日开盘涨跌幅 ∈ t_open_pct_range(默认 [-10, -3])

过滤：剔除 ST / 北交所；only_main_board 默认 True，只留主板。

【2026-11 策略调整】离线 walk-forward（250 个交易日 / 31007 条 C1 样本）显示：
  · 低开窗口 -10~-3% 的样本外胜率比 -8~-5% 高约 7pp，深低开(<=-5%)反而最差
  · 仅主板 优于含双创（双创在低吸里胜率 <36%）
  · 缩量 / 30 日新高 在不同折里被选进又被剔除，稳定性差 → 降级为评分项
  因此 DEFAULT_STRATEGY_CONFIG 采用：关闭 C2/C3 硬过滤、只做主版、成交额 >=10 亿、
  低开 -10~-3%。调用方仍可显式传入旧参数作为回测对照组。
"""
from __future__ import annotations

from copy import deepcopy
import re
from dataclasses import dataclass, field, asdict
from typing import Optional, Sequence

ST_RE = re.compile(r"ST", re.IGNORECASE)
BJ_CODE_RE = re.compile(r"^(?:4[3-9]\d{4}|8[3-9]\d{4}|920\d{3})$")

# 所有运行入口共享的唯一推荐参数。调用方只需覆盖自己关心的键，
# 缺失键不会再静默退回 2026-11 调整前的旧口径。
DEFAULT_STRATEGY_CONFIG = {
    "t1_gain_min_pct": 8.0,
    "t1_volume_lt_t2": False,
    "require_new_high": False,
    "only_main_board": True,
    "high_ndays": 30,
    "t1_amount_min_yi": 10.0,
    "t_open_pct_range": [-10.0, -3.0],
    "main_open_pct_range": [-7.0, -3.0],
    "deep_open_pct_range": [-10.0, -7.0],
    "limit_break_t1_min_pct": 5.0,
    "limit_break_amount_min_yi": 10.0,
    "limit_break_open_pct_range": [-5.0, -2.0],
    "limit_break_require_reclaim_open": True,
    "lead_t1_pct_min": -3.0,
    "lead_t1_pct_max": 6.0,
    "lead_amount_min_yi": 3.0,
    "lead_open_pct_range": [-5.0, 3.0],
    "pullback_amount_min_yi": 5.0,
    "pullback_vol_shrink_max": 0.8,
    "pullback_t1_pct_min": -5.0,
    "pullback_t1_pct_max": 3.0,
    "pullback_ma_near_pct": 3.5,
    "pullback_open_pct_range": [-3.0, 4.0],
    "pullback_require_reclaim_open": True,
}

DEFAULT_MARKET_FILTER = {
    "enabled": True,
    "max_break_ratio_pct": 45.0,
    "max_limit_down": 20,
}


def market_filter_state(sentiment: Optional[dict],
                        cfg_filter: Optional[dict] = None) -> dict:
    """根据当日情绪快照判断是否进入退潮禁做区。数据缺失时保持放行。"""
    cfg = {**DEFAULT_MARKET_FILTER, **(cfg_filter or {})}
    if not cfg.get("enabled", True) or not isinstance(sentiment, dict) or not sentiment:
        return {"risk_off": False, "reasons": [], "label": "正常"}
    reasons = []
    br = sentiment.get("break_ratio_pct")
    try:
        if br is not None and float(br) >= float(cfg["max_break_ratio_pct"]):
            reasons.append(f"炸板率 {float(br):.1f}% ≥ {float(cfg['max_break_ratio_pct']):.1f}%")
    except (TypeError, ValueError):
        pass
    try:
        lu = int(sentiment.get("limit_up", -1))
        ld = int(sentiment.get("limit_down", -1))
        if ld >= int(cfg["max_limit_down"]) and ld >= lu:
            reasons.append(f"跌停 {ld} ≥ 涨停 {lu}")
    except (TypeError, ValueError):
        pass
    return {"risk_off": bool(reasons), "reasons": reasons,
            "label": "退潮过滤" if reasons else "正常"}


def execution_state(cand: "Candidate", last_price: Optional[float],
                    cfg_strategy: Optional[dict] = None) -> str:
    """区分技术命中与实际可执行状态；不修改 cand.hit。"""
    if not cand.hit:
        return ""
    cfg = strategy_config(cfg_strategy)
    sid = cand.strategy or "low_open"
    if sid == "limit_break" and cfg.get("limit_break_require_reclaim_open", True):
        if last_price is None or cand.open_price is None:
            return "pending"
        return "confirmed" if last_price > cand.open_price else "pending"
    if sid == "trend_pullback" and cfg.get("pullback_require_reclaim_open", True):
        if last_price is None or cand.open_price is None:
            return "pending"
        return "confirmed" if last_price > cand.open_price else "pending"
    if sid == "low_open":
        if last_price is None or cand.open_price is None:
            return "pending"
        return "confirmed" if last_price >= cand.open_price else "pending"
    return "confirmed"


def strategy_config(overrides: Optional[dict] = None) -> dict:
    """返回补全后的策略配置副本；不修改 DEFAULT_STRATEGY_CONFIG 或入参。"""
    out = deepcopy(DEFAULT_STRATEGY_CONFIG)
    if overrides:
        out.update(deepcopy(overrides))
        # 旧版 main 为 [-10,-3]、deep 为 [-15,-10]，而 only_main_board=True 时
        # 主板不可能跌到 -15%；缺少新分区键时自动迁移到 -7~-3 / -10~-7。
        old_deep = out.get("deep_open_pct_range")
        if "main_open_pct_range" not in overrides and isinstance(old_deep, list):
            try:
                if float(old_deep[0]) == -15.0 and float(old_deep[1]) == -10.0:
                    out["deep_open_pct_range"] = deepcopy(DEFAULT_STRATEGY_CONFIG["deep_open_pct_range"])
            except (TypeError, ValueError, IndexError):
                pass
    return out


# ---------------------------------------------------------------- 代码/板块工具
def split_thscode(thscode: str):
    """'600000.SH' -> ('600000', 'SH')"""
    if "." in thscode:
        code, exch = thscode.rsplit(".", 1)
        return code, exch.upper()
    return thscode, ""


def is_bj(thscode: str) -> bool:
    code, exch = split_thscode(thscode)
    if exch == "BJ":
        return True
    return bool(BJ_CODE_RE.match(code)) and exch != "SH"


def is_st(name: Optional[str]) -> bool:
    if not name:
        return False
    return bool(ST_RE.search(name))


def board_key(thscode: str) -> str:
    """返回板块：gem(创业板) / star(科创板) / main(主板) / bj / other"""
    code, exch = split_thscode(thscode)
    if is_bj(thscode):
        return "bj"
    if code.startswith(("300", "301")):
        return "gem"
    if code.startswith(("688", "689")):
        return "star"
    if code.startswith(("60", "00")):
        return "main"
    return "other"


def is_limit_up_like(pct_pct: float, thscode: str) -> bool:
    """按板块粗略判断是否(接近)涨停，仅用于展示标签，不参与筛选。"""
    b = board_key(thscode)
    if b == "bj":                      # 北交所 30% 涨跌幅
        return pct_pct >= 29.7
    if b == "gem" or b == "star":      # 创业板 / 科创板 20%
        return pct_pct >= 19.7
    return pct_pct >= 9.8              # 主板 10%


# ---------------------------------------------------------------- 数据模型
@dataclass
class DailyBar:
    date: str          # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: float      # 股
    amount: float      # 元


# ============================================================================
# 策略注册表
#   每个策略 = 一组 T-1 选股条件 + 一条 T 日触发规则 + 一套退出规则
#   页面按这里的顺序与文案渲染「策略长条卡」，弹窗内容也由这里驱动
# ============================================================================
STRATEGIES = [
    {
        "id": "low_open",
        "name": "低吸反包",
        "logic": "T-1 涨停/大涨，T 日恐慌低开 → 开盘低吸，赌日内修复",
        "cond": "T-1 涨幅 >8% 或涨停 · 仅主板 · 成交额 ≥10 亿",
        "trigger": "T 日开盘 −10%~−3%（主栏 −7%~−3% / 深水 −10%~−7%）",
        "exit": "日内收盘卖出；跌破 −3% 止损",
        "data": "全市场日线 + T-1 涨停池",
        "accent": "hit",
        "validated": True,
        "evidence": "3 折 walk-forward（250 日）：选参后 54~57% 胜率、日均 +1.2~1.9%；"
                    "低开 −10~−3% 与仅主板 3/3 折稳定，缩量/新高不稳定已降级为评分项",
    },
    {
        "id": "limit_break",
        "name": "炸板回封",
        "logic": "T-1 冲涨停被砸（炸板），T 日小幅低开不破前低 → 有资金但没守住，回封概率高",
        "cond": "T-1 炸板 · T-1 涨幅 ≥5% · 成交额 ≥10 亿",
        "trigger": "T 日开盘 −5%~−2%，不破 T-1 最低价，并等待价格重新站上开盘价",
        "exit": "日内 +3% 止盈 / −3% 止损（回封失败就走）",
        "data": "T-1 炸板池 + 全市场日线",
        "accent": "warn",
        "validated": True,
        "evidence": "400 日回测：开盘 −8~+2% 原设无优势（+0.24%、胜率 39.9%、三折递减）；"
                    "收紧到 −5~−2% + 额≥10亿 + 涨≥5% 后 +0.71%（胜率 43.5%、日内 52.7%），三折全正",
    },
    {
        "id": "trend_pullback",
        "name": "趋势回踩",
        "logic": "20/60 日上升趋势中缩量回踩 10 日线，次日重新站上开盘价后确认",
        "cond": "收盘>MA20>MA60且MA20上行 · 回踩MA10 · 缩量≤80% · 成交额≥5亿",
        "trigger": "T 日开盘 −3%~+4%，不破 T-1 低点，并等待价格重新站上开盘价",
        "exit": "持股 3~5 日；+3%~+5% 止盈 / −3% 左右止损",
        "data": "全市场日线（手机端暂不计算）",
        "accent": "accent",
        "validated": False,
        "evidence": "新上线，尚无足够长周期样本；先作为研究策略纸面/模拟观察，补齐成本与样本外验证后再决定是否升级为核心策略",
    },
    {
        "id": "sector_lead",
        "name": "板块资金先行",
        "logic": "板块龙虎榜净买入但板块还没涨（钱先进、价未动）→ 潜伏板块内强势股",
        "cond": "所属板块在「资金先行」象限 · T-1 涨幅 −3%~+6% · 成交额 ≥3 亿",
        "trigger": "T 日开盘 −5%~+3%",
        "exit": "持股 2~3 日；+5% 止盈 / −5% 止损",
        "data": "板块资金矩阵（龙虎榜）+ 日线（手机端不计算）",
        "accent": "accent",
        "validated": False,
        "evidence": "仅 31 个交易日快照可用（板块资金历史从 2026-09 起累积）：持有 2~3 日 +1.3~1.7%、"
                    "胜率约 50%、中位≈0，且 10 月≈0 / 11 月 +0.86% 月份间不一致 —— 证据不足，参数待验证",
    },
]

STRATEGY_BY_ID = {s["id"]: s for s in STRATEGIES}


def strategy_meta(strategy_id: str) -> dict:
    return STRATEGY_BY_ID.get(strategy_id) or STRATEGY_BY_ID["low_open"]


@dataclass
class Candidate:
    """通过 C1~C4（T-1 静态条件）的候选股"""
    thscode: str
    name: str
    board: str
    t1_date: str
    t2_date: str
    t1_pct: float            # T-1 涨幅 %
    t1_limitup: bool         # 展示用：是否接近涨停
    t1_close: float
    t1_volume: float
    t2_volume: float
    t1_amount_yi: float
    volume_ratio: float      # T-1量 / T-2量
    high_ndays: int
    high30_margin_pct: float # T-1收盘较前30日最高收盘高出 %
    # T-1 涨停质量标签（P1：来自同花顺涨停池，仅在取到数据时填充）
    continue_day_cnt: Optional[int] = None
    continue_text: str = ""
    limit_up_time: str = ""
    limit_up_reason: str = ""
    seal_money_yi: Optional[float] = None
    # 综合评分（P1：连板/缩量/封板时间/成交额）
    score: float = 0.0
    # 日内状态机（P2：hit=低开命中 / confirm=承接确认 / broken=走弱预警）
    sig: str = ""
    sig_since: Optional[str] = None
    # 命中区间归属（P4副栏：main=低开5~8%主栏 / deep=深水低吸7~10% / 空=未命中）
    zone: str = ""
    # 动态部分（每 30s 刷新）
    open_price: Optional[float] = None
    prev_close: Optional[float] = None
    open_pct: Optional[float] = None
    last_price: Optional[float] = None
    last_pct: Optional[float] = None
    hit: bool = False        # C5 命中
    hit_since: Optional[str] = None
    alert_round: int = 0
    hit_time: str = ""               # 命中时间（详情弹窗显示；策略命中也要写回）
    execution_state: str = ""        # confirmed / pending / blocked
    blocked_reason: str = ""         # 市场过滤或执行条件未满足的原因
    # ---- 多策略标签（S1 低吸反包 / S2 炸板回封 / S3 板块资金先行）----
    strategy: str = "low_open"       # 产出该候选的策略 id
    strategy_name: str = ""           # 展示用中文名（引擎按注册表回填）
    sector: str = ""                  # S3：所属板块；S2：同板块涨停数等放 extra
    reason_text: str = ""             # 一句话入选理由（页面卡片上直接显示）
    extra: dict = field(default_factory=dict)   # 策略专属数值（弹窗详情用）
    t1_low: float = 0.0               # T-1 最低价（S2 炸板回封判断"不破前低"）

    def to_dict(self) -> dict:
        d = asdict(self)
        # 兜底：inf / nan 不是合法 JSON（json.dumps 会写成 Infinity/NaN，前端 JSON.parse 直接抛错）
        for k, v in list(d.items()):
            if isinstance(v, float) and (v != v or v == float("inf") or v == float("-inf")):
                d[k] = None
        return d


def enrich_with_limit_pool(cands: Sequence[Candidate], lu_map: dict) -> None:
    """把同花顺 T-1 涨停池明细合并进候选并计算综合评分（就地修改）。"""
    for c in cands:
        m = lu_map.get(c.thscode)
        if m:
            c.continue_day_cnt = m.get("continue_day_cnt")
            c.continue_text = m.get("continue_day_text") or ""
            c.limit_up_time = m.get("limit_up_time") or ""
            c.limit_up_reason = m.get("limit_up_reason") or ""
            sm = m.get("seal_money")
            c.seal_money_yi = round(sm / 1e8, 2) if isinstance(sm, (int, float)) else None
    _score_candidates(cands)


def _score_candidates(cands: Sequence[Candidate]) -> None:
    """评分(0~100，仅排序参考)：连板高度 + 缩量程度 + 封板早晚 + 成交额规模。"""
    for c in cands:
        s = 30.0
        if c.continue_day_cnt:                       # 首板12分，每多一板再加
            s += min(max(c.continue_day_cnt, 1), 4) * 12.0
        elif not c.t1_limitup:
            s += 4.0                                 # 涨幅>8%但非涨停
        shrink = 1.0 - min(max(c.volume_ratio, 0.0), 1.0)   # 缩得越狠分越高
        s += shrink * 40.0
        s += min(max(c.t1_amount_yi - 5.0, 0.0) / 10.0, 1.0) * 10.0   # 5亿起步，超15亿满分
        # T-1 创 30 日新高：不再做硬过滤，但仍是资金延续性的正面信号，进评分
        if c.high30_margin_pct > 0:
            s += 6.0
        if c.limit_up_time:
            hm = c.limit_up_time
            if hm <= "09:35":
                s += 8.0
            elif hm <= "10:30":
                s += 5.0
            elif hm <= "13:00":
                s += 2.0
        c.score = round(max(0.0, min(s, 100.0)), 1)


@dataclass
class CycleResult:
    ts: str
    t_date: str
    t1_date: str
    t2_date: str
    pool_size: int
    hit_list: list = field(default_factory=list)   # 命中的 candidate dict
    pool_list: list = field(default_factory=list)  # 全部候选 dict（已带动态数据）
    new_hits: list = field(default_factory=list)   # 本轮新命中（主栏）
    deep_new: list = field(default_factory=list)   # 本轮新命中（深水副栏）
    errors: list = field(default_factory=list)


# ---------------------------------------------------------------- 策略判定
def check_c1(bar_t1: DailyBar, bar_t2: DailyBar, min_gain_pct: float) -> float:
    """返回 T-1 涨幅%；>min_gain_pct(默认8) 即满足「涨停或涨幅大于8%」。"""
    if bar_t2.close <= 0:
        return float("-inf")
    return (bar_t1.close / bar_t2.close - 1.0) * 100.0


def is_new_high(close_t1: float, prev_closes: Sequence[float]) -> bool:
    """T-1 收盘价须严格高于此前 high_ndays 根K线的最高收盘（创 N 日新高）。"""
    if len(prev_closes) == 0:
        return False
    prev_high = max(prev_closes)
    return close_t1 > prev_high


def _locate_t1(bars: Sequence[DailyBar], t1_date: str, t2_date: str):
    """返回 (i1, i2) 下标；缺数据返回 (None, None)。"""
    i1 = i2 = None
    for idx, b in enumerate(bars):
        if b.date == t1_date:
            i1 = idx
        if b.date == t2_date:
            i2 = idx
        if i1 is not None and i2 is not None:
            break
    if i1 is None or i2 is None:
        return None, None
    return i1, i2


def _base_candidate(bars: Sequence[DailyBar], i1: int, i2: int, thscode: str, name: str,
                    t1_date: str, t2_date: str, strategy_id: str, high_ndays: int) -> Optional[Candidate]:
    """用 T-1/T-2 两根日线填充 Candidate 的公共字段（各策略共用）。"""
    b1, b2 = bars[i1], bars[i2]
    if not b2.close or b2.close <= 0:
        return None
    pct1 = (b1.close / b2.close - 1.0) * 100.0
    prev_closes = [b.close for b in bars[max(0, i1 - high_ndays):i1]]
    prev_high = max(prev_closes) if prev_closes else b1.close
    margin = (b1.close / prev_high - 1.0) * 100.0 if prev_high > 0 else 0.0
    meta = strategy_meta(strategy_id)
    return Candidate(
        thscode=thscode,
        name=name or thscode,
        board=board_key(thscode),
        t1_date=t1_date,
        t2_date=t2_date,
        t1_pct=round(pct1, 2),
        t1_limitup=is_limit_up_like(pct1, thscode),
        t1_close=round(b1.close, 2),
        t1_volume=b1.volume,
        t2_volume=b2.volume,
        t1_amount_yi=round(b1.amount / 1e8, 2),
        volume_ratio=round(b1.volume / b2.volume, 3) if b2.volume > 0 else float("inf"),
        high_ndays=high_ndays,
        high30_margin_pct=round(margin, 2),
        strategy=strategy_id,
        strategy_name=meta.get("name", strategy_id),
        t1_low=round(b1.low, 2),
    )


def evaluate_limit_break(bars: Sequence[DailyBar], thscode: str, name: str,
                         t1_date: str, t2_date: str, cfg_strategy: dict,
                         break_info: Optional[dict] = None,
                         exclude_st: bool = True, exclude_bj: bool = True) -> Optional[Candidate]:
    """S2 炸板回封：T-1 曾涨停但被砸（炸板），仍保留一定涨幅与成交额。

    break_info 来自 T-1 炸板池（可选）：含 最高涨幅/封板时长/炸板时间 等，
    有则写进 extra 供页面展示。
    """
    cfg = strategy_config(cfg_strategy)
    if exclude_bj and is_bj(thscode):
        return None
    if exclude_st and is_st(name):
        return None
    if break_info is None:
        return None                      # 不在炸板池：直接不参与本策略
    high_ndays = int(cfg["high_ndays"])
    # 默认值来自 400 日回测（见 docs/STRATEGY_VALIDATION.md）：
    # 原设 涨≥3% / 额≥5亿 / 开盘 -8~+2 无优势；收紧后三折全正
    min_pct = float(cfg["limit_break_t1_min_pct"])
    amount_min = float(cfg["limit_break_amount_min_yi"]) * 1e8

    i1, i2 = _locate_t1(bars, t1_date, t2_date)
    if i1 is None or i1 < high_ndays:
        return None
    cand = _base_candidate(bars, i1, i2, thscode, name, t1_date, t2_date, "limit_break", high_ndays)
    if cand is None:
        return None
    if cand.t1_pct < min_pct:
        return None                      # 炸板后收得太难看，不接
    if bars[i1].amount < amount_min:
        return None
    cand.extra = {
        "open_times": break_info.get("open_times"),
        "first_time": break_info.get("first_time") or "",
        "break_time": break_info.get("break_time") or "",
        "turnover_ratio_pct": break_info.get("turnover_ratio_pct"),
        "reason": break_info.get("reason") or "",
        "reconstructed": bool(break_info.get("reconstructed")),
    }
    cand.reason_text = "T-1 炸板（开板 %s 次 · 首封 %s），收 %+.2f%%，T 日低开不破 %.2f 可接" % (
        break_info.get("open_times") if break_info.get("open_times") is not None else "—",
        break_info.get("first_time") or "—", cand.t1_pct, cand.t1_low)
    return cand


def evaluate_sector_lead(bars: Sequence[DailyBar], thscode: str, name: str,
                         t1_date: str, t2_date: str, cfg_strategy: dict,
                         sector_name: str = "", sector_info: Optional[dict] = None,
                         exclude_st: bool = True, exclude_bj: bool = True) -> Optional[Candidate]:
    """S3 板块资金先行：所属板块「龙虎榜净买入但板块未涨」，个股自身温和走强。

    sector_name/sector_info 由引擎从板块资金矩阵的「资金先行」象限取。
    """
    cfg = strategy_config(cfg_strategy)
    if exclude_bj and is_bj(thscode):
        return None
    if exclude_st and is_st(name):
        return None
    if not sector_name:
        return None                      # 不在资金先行板块里
    high_ndays = int(cfg["high_ndays"])
    lo = float(cfg["lead_t1_pct_min"])
    hi = float(cfg["lead_t1_pct_max"])
    amount_min = float(cfg["lead_amount_min_yi"]) * 1e8
    main_only = bool(cfg["only_main_board"])
    if main_only and board_key(thscode) != "main":
        return None

    i1, i2 = _locate_t1(bars, t1_date, t2_date)
    if i1 is None or i1 < high_ndays:
        return None
    cand = _base_candidate(bars, i1, i2, thscode, name, t1_date, t2_date, "sector_lead", high_ndays)
    if cand is None:
        return None
    if not (lo <= cand.t1_pct <= hi):
        return None                      # 追高或太弱都不做
    if bars[i1].amount < amount_min:
        return None
    info = sector_info or {}
    cand.sector = sector_name
    cand.extra = {
        "sector": sector_name,
        "sector_kind": info.get("kind") or "",
        "sector_net_yi": info.get("net_yi"),
        "sector_org_yi": info.get("org_yi"),
        "sector_lhb_stocks": info.get("lhb_stocks"),
        "sector_ret5": info.get("ret5"),
    }
    cand.reason_text = "板块「%s」资金先行（龙虎榜净买 %s 亿），个股 T-1 %+.2f%% 温和走强" % (
        sector_name,
        info.get("net_yi") if info.get("net_yi") is not None else "—",
        cand.t1_pct)
    return cand


def evaluate_trend_pullback(bars: Sequence[DailyBar], thscode: str, name: str,
                            t1_date: str, t2_date: str, cfg_strategy: dict,
                            exclude_st: bool = True, exclude_bj: bool = True) -> Optional[Candidate]:
    """趋势回踩：上升趋势中缩量回踩 MA10，等待次日重新站上开盘价确认。"""
    cfg = strategy_config(cfg_strategy)
    if exclude_bj and is_bj(thscode):
        return None
    if exclude_st and is_st(name):
        return None
    if bool(cfg.get("only_main_board", True)) and board_key(thscode) != "main":
        return None
    i1, i2 = _locate_t1(bars, t1_date, t2_date)
    if i1 is None or i2 is None or i1 < 65:
        return None
    closes = [b.close for b in bars[:i1 + 1]]
    mean = lambda seq: sum(seq) / len(seq) if seq else 0.0
    ma10 = mean(closes[-10:])
    ma20 = mean(closes[-20:])
    ma60 = mean(closes[-60:])
    ma20_prev5 = mean(closes[-25:-5])
    ma60_prev5 = mean(closes[-65:-5])
    t1 = bars[i1]
    if ma10 <= 0 or ma20 <= 0 or ma60 <= 0:
        return None
    if not (t1.close > ma20 > ma60):
        return None
    if ma20 <= ma20_prev5 or ma60 < ma60_prev5 * 0.995:
        return None
    lo_pct = float(cfg["pullback_t1_pct_min"])
    hi_pct = float(cfg["pullback_t1_pct_max"])
    amount_min = float(cfg["pullback_amount_min_yi"]) * 1e8
    near_pct = float(cfg["pullback_ma_near_pct"])
    shrink_max = float(cfg["pullback_vol_shrink_max"])
    cand = _base_candidate(bars, i1, i2, thscode, name, t1_date, t2_date,
                           "trend_pullback", 60)
    if cand is None or not (lo_pct <= cand.t1_pct <= hi_pct):
        return None
    if t1.amount < amount_min:
        return None
    if t1.close < ma20 * 0.995:
        return None
    pullback_dist = min(abs(t1.low - ma10), abs(t1.close - ma10)) / ma10 * 100.0
    if pullback_dist > near_pct:
        return None
    prev5 = bars[max(0, i1 - 5):i1]
    avg_vol = mean([b.volume for b in prev5])
    vol_ratio5 = (t1.volume / avg_vol) if avg_vol > 0 else float("inf")
    if vol_ratio5 > shrink_max:
        return None
    slope20 = (ma20 / ma20_prev5 - 1.0) * 100.0
    trend_score = 52.0 + max(0.0, slope20) * 7.0 + max(0.0, shrink_max - vol_ratio5) * 25.0
    trend_score += min(t1.amount / 1e8, 20.0) * 0.5
    cand.score = round(max(0.0, min(100.0, trend_score)), 1)
    cand.extra = {
        "ma10": round(ma10, 2), "ma20": round(ma20, 2), "ma60": round(ma60, 2),
        "ma20_slope_pct": round(slope20, 2), "pullback_dist_pct": round(pullback_dist, 2),
        "vol_ratio5": round(vol_ratio5, 2),
    }
    cand.reason_text = (
        "MA20>MA60 且 MA20 上行 %.2f%%；T-1 缩量至 5 日均量 %.0f%%，"
        "回踩 MA10 距离 %.2f%%，成交额 %.1f 亿"
        % (slope20, vol_ratio5 * 100.0, pullback_dist, cand.t1_amount_yi)
    )
    return cand


def evaluate_stock(bars: Sequence[DailyBar], thscode: str, name: str,
                   t1_date: str, t2_date: str, cfg_strategy: dict,
                   exclude_st: bool = True, exclude_bj: bool = True) -> Optional[Candidate]:
    """对单只股票做 C1~C4 判定。bars 为该股升序日线（须覆盖 T-1 往前至少 high_ndays 个交易日）。
    返回通过者(Candidate)或 None。"""
    cfg = strategy_config(cfg_strategy)
    if exclude_bj and is_bj(thscode):
        return None
    if exclude_st and is_st(name):
        return None

    high_ndays = int(cfg["high_ndays"])
    min_gain = float(cfg["t1_gain_min_pct"])
    amount_min = float(cfg["t1_amount_min_yi"]) * 1e8
    vol_lt = bool(cfg["t1_volume_lt_t2"])
    need_high = bool(cfg["require_new_high"])
    main_only = bool(cfg["only_main_board"])
    if main_only and board_key(thscode) != "main":
        return None

    if len(bars) <= high_ndays:
        return None

    # 定位 T-1 / T-2
    i1 = None
    i2 = None
    for idx, b in enumerate(bars):
        if b.date == t1_date:
            i1 = idx
        if b.date == t2_date:
            i2 = idx
        if i1 is not None and i2 is not None:
            break
    if i1 is None or i2 is None or i1 < high_ndays or i2 < 0:
        return None  # 数据不足或非交易日

    b1 = bars[i1]
    b2 = bars[i2]

    # C1: T-1 涨停或涨幅 > 8%
    pct1 = check_c1(b1, b2, min_gain)
    # 容差：10.8/10.0 这类除法在二进制浮点下会得到 8.000000000000007%，
    # 不加容差会让「正好 +8.0%」混进候选池（而界面显示 8.0%，与规则自相矛盾）。
    if pct1 <= min_gain + 1e-9:
        return None

    # C2: T-1 量 < T-2 量
    if vol_lt and not (b1.volume < b2.volume):
        return None

    # C3: T-1 收盘创 N 日新高（require_new_high=False 时只算评分，不做过滤）
    prev_closes = [b.close for b in bars[i1 - high_ndays: i1]]
    if need_high and not is_new_high(b1.close, prev_closes):
        return None

    # C4: T-1 成交额 >= 阈值
    if b1.amount < amount_min:
        return None

    prev_high = max(prev_closes)
    margin = (b1.close / prev_high - 1.0) * 100.0 if prev_high > 0 else 0.0
    cand = Candidate(
        thscode=thscode,
        name=name or thscode,
        board=board_key(thscode),
        t1_date=t1_date,
        t2_date=t2_date,
        t1_pct=round(pct1, 2),
        t1_limitup=is_limit_up_like(pct1, thscode),
        t1_close=round(b1.close, 2),
        t1_volume=b1.volume,
        t2_volume=b2.volume,
        t1_amount_yi=round(b1.amount / 1e8, 2),
        volume_ratio=round(b1.volume / b2.volume, 3) if b2.volume > 0 else float("inf"),
        high_ndays=high_ndays,
        high30_margin_pct=round(margin, 2),
        strategy="low_open",
        strategy_name=strategy_meta("low_open").get("name", "低吸反包"),
        t1_low=round(b1.low, 2),
    )
    return cand


def apply_trigger(cand: Candidate, open_price: Optional[float],
                  prev_close: Optional[float], last_price: Optional[float],
                  last_pct: Optional[float], cfg_strategy: dict,
                  strategy_id: str = "") -> bool:
    """按策略判定 T 日是否触发（命中），并写入开盘/现价等动态字段。

    · low_open    ：开盘涨跌幅 ∈ t_open_pct_range（默认 -10~-3）
    · limit_break ：开盘 ∈ limit_break_open_pct_range（默认 -5~-2）且开盘不跌破 T-1 最低价
    · sector_lead ：开盘 ∈ lead_open_pct_range（默认 -5~+3）
    · trend_pullback：开盘 ∈ pullback_open_pct_range（默认 -3~+4）且不显著跌破 T-1 低点
    """
    cfg = strategy_config(cfg_strategy)
    sid = strategy_id or cand.strategy or "low_open"
    meta = strategy_meta(sid)
    cand.open_price = open_price
    cand.prev_close = prev_close
    cand.last_price = last_price
    cand.last_pct = last_pct
    cand.open_pct = None
    if not (open_price is not None and prev_close and prev_close > 0):
        cand.hit = False
        return False
    cand.open_pct = round((open_price / prev_close - 1.0) * 100.0, 2)
    if sid == "limit_break":
        lo, hi = cfg["limit_break_open_pct_range"]
        ok = lo <= cand.open_pct <= hi
        if ok and cand.t1_low and open_price < cand.t1_low:
            ok = False                    # 跌破 T-1 最低价：回封假设不成立
        cand.hit = bool(ok)
        cand.extra = dict(cand.extra or {})
        cand.extra["t1_low"] = cand.t1_low
        return cand.hit
    if sid == "sector_lead":
        lo, hi = cfg["lead_open_pct_range"]
        cand.hit = bool(lo <= cand.open_pct <= hi)
        return cand.hit
    if sid == "trend_pullback":
        lo, hi = cfg["pullback_open_pct_range"]
        ok = lo <= cand.open_pct <= hi
        if ok and cand.t1_low and open_price < cand.t1_low * 0.995:
            ok = False
        cand.hit = bool(ok)
        return cand.hit
    lo, hi = cfg["t_open_pct_range"]
    cand.hit = bool(lo <= cand.open_pct <= hi)
    return cand.hit


def apply_cond5(cand: Candidate, open_price: Optional[float],
                prev_close: Optional[float], last_price: Optional[float],
                last_pct: Optional[float], cfg_strategy: dict) -> bool:
    """C5：T 日开盘涨跌幅 ∈ [lo, hi]，返回是否命中（低吸反包策略的触发）。"""
    if cand.strategy and cand.strategy != "low_open":
        return apply_trigger(cand, open_price, prev_close, last_price, last_pct,
                             cfg_strategy, cand.strategy)
    cfg = strategy_config(cfg_strategy)
    lo, hi = cfg["t_open_pct_range"]
    cand.open_price = open_price
    cand.prev_close = prev_close
    cand.last_price = last_price
    cand.last_pct = last_pct
    cand.open_pct = None
    if open_price is not None and prev_close and prev_close > 0:
        cand.open_pct = round((open_price / prev_close - 1.0) * 100.0, 2)
        cand.hit = lo <= cand.open_pct <= hi
    else:
        cand.hit = False
    return cand.hit


DEFAULT_INTRADAY_CFG = {
    "confirm_above_open": True,     # 现价 >= 开盘价 视为承接确认
    "broken_below_open_pct": -3.0,  # 现价较开盘价再跌超过 3% → 走弱预警
    "broken_below_prev_pct": -9.0,  # 现价较昨收跌破 -9%（近跌停）→ 走弱预警
}


def intraday_flags(cfg_intraday: Optional[dict], hit: bool,
                   open_price: Optional[float], last_price: Optional[float],
                   last_pct: Optional[float]) -> tuple:
    """P2 日内状态机判定（纯函数，返回 (confirmed, broken)）。
    仅对 C5 命中股生效；承接确认默认=现价收复开盘价；走弱=跌破开盘价X%或逼近昨收-9%。"""
    c = {**DEFAULT_INTRADAY_CFG, **(cfg_intraday or {})}
    if not hit or last_price is None or open_price is None or last_pct is None:
        return False, False
    confirmed = bool(c.get("confirm_above_open", True)) and last_price >= open_price
    broken = (last_pct <= float(c.get("broken_below_prev_pct", -9.0))
              or last_price < open_price * (1.0 + float(c.get("broken_below_open_pct", -3.0)) / 100.0))
    return bool(confirmed), bool(broken)
