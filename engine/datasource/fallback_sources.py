# -*- coding: utf-8 -*-
"""
fallback_sources.py —— 辅助数据源（同花顺不可用时自动降级）
  东财(eastmoney): 实时 + 日K      腾讯(tencent): 实时 + 日K     网易(netease): 日K
全部使用标准库 urllib，无第三方依赖。任何失败抛 SourceError。
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Sequence, Tuple

from .base import DailyBarRow, Quote, SourceError

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
TIMEOUT = 8


def _http_get(url: str, encoding: str = "utf-8") -> str:
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
    except Exception as e:  # URLError/Timeout/HTTPError/OSError
        raise SourceError(f"HTTP 请求失败: {e}")
    try:
        return raw.decode(encoding, errors="replace")
    except Exception:
        return raw.decode("utf-8", errors="replace")


# ------------------------------------------------------------------ 代码映射
def _em_secid(thscode: str) -> str:
    code, exch = (thscode.split(".") + [""])[:2]
    mkt = "1" if exch == "SH" else "0"
    return f"{mkt}.{code}"


def _qt_prefix(thscode: str) -> str:
    code, exch = (thscode.split(".") + [""])[:2]
    return ("sh" if exch == "SH" else "sz") + code


def _ntes_code(thscode: str) -> str:
    code, exch = (thscode.split(".") + [""])[:2]
    return ("0" if exch == "SH" else "1") + code


# ------------------------------------------------------------------ 东财
class EastMoney:
    name = "eastmoney"

    def quotes(self, thscodes: Sequence[str]) -> Dict[str, Quote]:
        if not thscodes:
            return {}
        secids = ",".join(_em_secid(c) for c in thscodes)
        url = ("https://push2.eastmoney.com/api/qt/ulist.np/get"
               f"?fltt=2&secids={secids}&fields=f1,f2,f3,f4,f5,f6,f12,f13,f14,f15,f16,f17,f18")
        text = _http_get(url)
        data = (json.loads(text).get("data") or {}).get("diff") or []
        out: Dict[str, Quote] = {}
        for d in data:
            code6 = str(d.get("f12") or "")
            mkt = d.get("f13")
            exch = "SH" if mkt == 1 else ("SZ" if mkt == 0 else "")
            if not code6 or not exch:
                continue
            ths = f"{code6}.{exch}"
            out[ths] = Quote(
                thscode=ths, name=str(d.get("f14") or ""),
                last_price=_f(d.get("f2")), change_pct=_f(d.get("f3")),
                amount=_f(d.get("f6")), high=_f(d.get("f15")), low=_f(d.get("f16")),
                open_price=_f(d.get("f17")), prev_close=_f(d.get("f18")),
                source=self.name,
            )
        return out

    def daily(self, thscode: str, start: str, end: str) -> List[DailyBarRow]:
        """东财不复权日K；volume 手->股。"""
        url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
               f"?secid={_em_secid(thscode)}&klt=101&fqt=0"
               "&fields1=f1,f2,f3,f4,f5,f6"
               "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
               f"&beg={start.replace('-', '')}&end={end.replace('-', '')}")
        data = json.loads(_http_get(url)).get("data") or {}
        rows: List[DailyBarRow] = []
        for line in (data.get("klines") or []):
            p = line.split(",")
            if len(p) < 7:
                continue
            try:
                rows.append(DailyBarRow(date=p[0], open=float(p[1]), close=float(p[2]),
                                        high=float(p[3]), low=float(p[4]),
                                        volume=float(p[5]) * 100.0, amount=float(p[6])))
            except ValueError:
                continue
        return rows


# ------------------------------------------------------------------ 腾讯
class Tencent:
    name = "tencent"

    def quotes(self, thscodes: Sequence[str]) -> Dict[str, Quote]:
        if not thscodes:
            return {}
        q = ",".join(_qt_prefix(c) for c in thscodes)
        text = _http_get(f"https://qt.gtimg.cn/q={q}", encoding="gbk")
        out: Dict[str, Quote] = {}
        for line in text.split(";"):
            line = line.strip()
            if '="' not in line:
                continue
            payload = line.split('="', 1)[1].rstrip('"')
            f = payload.split("~")
            if len(f) < 40:
                continue
            code = f[2]
            exch = "SH" if f[0] in ("sh", "SH") else ("SZ" if f[0] in ("sz", "SZ") else "")
            if not exch:
                continue
            ths = f"{code}.{exch}"
            out[ths] = Quote(
                thscode=ths, name=f[1],
                last_price=_f(f[3]), prev_close=_f(f[4]), open_price=_f(f[5]),
                change_pct=_f(f[32]), high=_f(f[33]), low=_f(f[34]),
                amount=(_f(f[37]) or 0) * 10000.0 if _f(f[37]) is not None else None,
                source=self.name,
            )
        return out

    def daily(self, thscode: str, start: str, end: str, n: int = 40) -> List[DailyBarRow]:
        """腾讯前复权日K(降级用，注意复权口径与主源可能不同)。"""
        pref = _qt_prefix(thscode)
        url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={pref},day,,,{n},qfq")
        data = json.loads(_http_get(url)).get("data") or {}
        node = data.get(pref) or {}
        klines = node.get("qfqday") or node.get("day") or []
        rows: List[DailyBarRow] = []
        for p in klines:
            if len(p) < 6:
                continue
            try:
                rows.append(DailyBarRow(date=p[0], open=float(p[1]), close=float(p[2]),
                                        high=float(p[3]), low=float(p[4]),
                                        volume=float(p[5]) * 100.0, amount=0.0))
            except (ValueError, TypeError):
                continue
        return rows


# ------------------------------------------------------------------ 网易(仅日K)
class Netease:
    name = "netease"

    def daily(self, thscode: str, start: str, end: str) -> List[DailyBarRow]:
        import csv
        import io
        url = ("https://quotes.money.163.com/service/chddata.html"
               f"?code={_ntes_code(thscode)}&start={start.replace('-', '')}&end={end.replace('-', '')}"
               "&fields=TCLOSE;HIGH;LOW;TOPEN;VOTURNOVER;VATURNOVER")
        text = _http_get(url, encoding="gbk")
        rows: List[DailyBarRow] = []
        try:
            rd = csv.reader(io.StringIO(text))
            header = next(rd, None)
            if not header:
                return rows
            for line in rd:
                if len(line) < 7:
                    continue
                try:
                    rows.append(DailyBarRow(date=line[0], close=float(line[3]), high=float(line[4]),
                                            low=float(line[5]), open=float(line[6]),
                                            volume=float(line[7]) if line[7] not in ("", "None") else 0.0,
                                            amount=float(line[8]) if len(line) > 8 and line[8] not in ("", "None") else 0.0))
                except (ValueError, IndexError):
                    continue
        except Exception:
            raise SourceError("网易日K解析失败")
        return rows


_SOURCES = {"eastmoney": EastMoney, "tencent": Tencent, "netease": Netease}


def fallback_quotes(priority: Sequence[str], thscodes: Sequence[str]) -> Dict[str, Quote]:
    """按 priority 依次尝试实时行情源，全部失败抛 SourceError。"""
    last = None
    for src in priority:
        if src not in _SOURCES or src == "hithink":
            continue
        try:
            q = _SOURCES[src]().quotes(thscodes)
            if q:
                return q
        except SourceError as e:
            last = e
    raise SourceError(f"全部辅助行情源失败: {last}")


def fallback_daily(thscode: str, start: str, end: str,
                   priority: Sequence[str]) -> List[DailyBarRow]:
    last = None
    for src in priority:
        if src not in _SOURCES or src == "hithink":
            continue
        try:
            rows = _SOURCES[src]().daily(thscode, start, end)
            if rows:
                return rows
        except SourceError as e:
            last = e
    raise SourceError(f"全部辅助日K源失败({thscode}): {last}")


def _f(v) -> Optional[float]:
    if v is None or v == "" or v == "-" or v == "None":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
