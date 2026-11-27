"""回撤计算:纯函数,不依赖数据库和网络。

回撤 = 收盘点位 / 截至当日的历史最高收盘点位 - 1,单位为百分比(如 -12.34)。
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from typing import Sequence

Rows = Sequence[tuple[str, float]]


class Series:
    """已排序的日线序列,支持按日期取收盘价和当日回撤。

    prior_day=True 用于美股指数:A 股 ETF 在北京时间白天成交时,美股当日(纽约日期)
    还没收盘,所以"买入当天的指数参考点位"应取买入日之前最近一个交易日的收盘(见 ref_close)。
    """

    def __init__(self, rows: Rows, prior_day: bool = False):
        self.prior_day = prior_day
        rows = sorted(rows)
        self.dates: list[str] = [d for d, _ in rows]
        self.closes: list[float] = [c for _, c in rows]
        self.peaks: list[float] = []  # 截至当日的历史最高收盘点位
        peak = 0.0
        for c in self.closes:
            peak = max(peak, c)
            self.peaks.append(peak)

    def __len__(self) -> int:
        return len(self.dates)

    def last(self) -> tuple[str, float] | None:
        return (self.dates[-1], self.closes[-1]) if self.dates else None

    def _pos_on(self, date: str) -> int | None:
        """返回日期 <= date 的最后一个交易日的下标;date 早于序列起点则返回 None。"""
        i = bisect_right(self.dates, date) - 1
        return i if i >= 0 else None

    def close_on(self, date: str) -> tuple[str, float] | None:
        """date 当天或之前最近一个交易日的 (实际日期, 收盘点位)。"""
        i = self._pos_on(date)
        return (self.dates[i], self.closes[i]) if i is not None else None

    def dd_on(self, date: str) -> float | None:
        """date 当天或之前最近一个交易日的回撤(%)。"""
        i = self._pos_on(date)
        if i is None:
            return None
        return (self.closes[i] / self.peaks[i] - 1) * 100

    def _pos_ref(self, date: str) -> int | None:
        """参考点位的下标:普通指数取 <= date 的最后一天;prior_day 取 < date 的最后一天。"""
        i = (bisect_left(self.dates, date) if self.prior_day else bisect_right(self.dates, date)) - 1
        return i if i >= 0 else None

    def ref_close(self, date: str) -> tuple[str, float] | None:
        """买入/卖出日的指数参考点位 (实际取值日期, 点位)。"""
        i = self._pos_ref(date)
        return (self.dates[i], self.closes[i]) if i is not None else None

    def dd_ref(self, date: str, point: float | None = None) -> float | None:
        """买入/卖出日的指数回撤(%)。point 为手填点位时,用它相对参考日之前的历史高点计算。"""
        i = self._pos_ref(date)
        if i is None:
            return None
        c = point if point else self.closes[i]
        peak = max(self.peaks[i], c)
        return (c / peak - 1) * 100

    def drawdowns(self) -> list[float]:
        return [(c / p - 1) * 100 for c, p in zip(self.closes, self.peaks)]


def match_tier(dd: float, tiers: list[dict]) -> dict | None:
    """返回已触发的最深一档(drawdown 为负数,dd 小于等于它即触发)。"""
    dd = round(dd, 6)  # 避免 -9.999999999999998 这类浮点误差让"恰好等于"的档位漏触发
    hit = None
    for t in sorted(tiers, key=lambda x: x["drawdown"], reverse=True):  # -10, -15, -20 ...
        if dd <= t["drawdown"]:
            hit = t
    return hit


def next_tier(dd: float, tiers: list[dict]) -> dict | None:
    """下一个尚未触发的档位。"""
    dd = round(dd, 6)
    for t in sorted(tiers, key=lambda x: x["drawdown"], reverse=True):
        if dd > t["drawdown"]:
            return t
    return None


def analyze(series: Series, tiers: list[dict]) -> dict | None:
    """计算一个指数的回撤指标,序列为空返回 None。"""
    n = len(series)
    if n == 0:
        return None
    last_date, last_close = series.dates[-1], series.closes[-1]

    # 历史最高点(取最近一次创出的最高点)
    ath_close = max(series.closes)
    ath_i = max(i for i, c in enumerate(series.closes) if c == ath_close)
    ath_date = series.dates[ath_i]
    dd = (last_close / ath_close - 1) * 100

    # 近 1 年高点
    cutoff = (datetime.strptime(last_date, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
    y_idx = [i for i, d in enumerate(series.dates) if d >= cutoff]
    y_close = max(series.closes[i] for i in y_idx)
    y_i = max(i for i in y_idx if series.closes[i] == y_close)
    dd_1y = (last_close / y_close - 1) * 100

    # 最大回撤(峰值到谷底)
    dds = series.drawdowns()
    trough_i = min(range(n), key=lambda i: dds[i])
    max_dd = dds[trough_i]
    peak_i = max(i for i in range(trough_i + 1) if series.closes[i] == series.peaks[trough_i])

    days_cal = (datetime.strptime(last_date, "%Y-%m-%d") - datetime.strptime(ath_date, "%Y-%m-%d")).days
    hit = match_tier(dd, tiers)
    nxt = next_tier(dd, tiers)
    return {
        "last_date": last_date,
        "last_close": last_close,
        "ath_close": ath_close,
        "ath_date": ath_date,
        "drawdown": dd,
        "high_1y": y_close,
        "high_1y_date": series.dates[y_i],
        "drawdown_1y": dd_1y,
        "max_drawdown": max_dd,
        "max_dd_peak_date": series.dates[peak_i],
        "max_dd_trough_date": series.dates[trough_i],
        "days_since_ath": days_cal if dd < 0 else 0,
        "trading_days_since_ath": (n - 1 - ath_i) if dd < 0 else 0,
        "history_start": series.dates[0],
        "tier": hit,
        "next_tier": nxt,
        # 距下一档还需下跌多少个百分点(回撤差)
        "to_next_tier": (dd - nxt["drawdown"]) if nxt else None,
    }
