# -*- coding: utf-8 -*-
"""数据源抽象与公共类型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Sequence


class SourceError(RuntimeError):
    """数据源不可用/失败"""

    def __init__(self, message: str = "", code: Optional[str] = None):
        super().__init__(message)
        self.code = code


@dataclass
class SymbolInfo:
    thscode: str
    ticker: str
    name: str
    exchange: str = ""


@dataclass
class Quote:
    thscode: str
    name: str = ""
    open_price: Optional[float] = None
    prev_close: Optional[float] = None   # 昨收（=T-1收盘）
    last_price: Optional[float] = None
    change_pct: Optional[float] = None   # 现价较昨收 %
    high: Optional[float] = None
    low: Optional[float] = None
    amount: Optional[float] = None       # 当日成交额(元)，尽力而为
    ts: Optional[int] = None
    source: str = ""


@dataclass
class DailyBarRow:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float   # 统一为“股”
    amount: float   # 元
