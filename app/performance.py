"""整体收益分析:XIRR 年化收益(资金加权)和资产/盈亏曲线。纯函数,只依赖交易行和行情序列。

口径(都是 ETF 的真实口径,含手续费):
- 买入 = 现金流出 价格×数量+手续费;卖出 = 现金流入 价格×数量-手续费;
  仍持有的部分按最新收盘价折成"期末市值",作为最后一笔流入。
- XIRR:让所有现金流按实际日期折现后净现值为 0 的年化收益率(一年按 365 天)。
  它考虑了"什么时候投入了多少钱",所以分批加仓的整体年化比"收益/成本"更真实。
- 持有时间很短时年化数字没有意义(涨 1% 年化成几万倍),所以结果超出 ±10000% 时不给出,
  不足 30 天的由前端标注"仅供参考"。
"""
from __future__ import annotations

from datetime import date as _date

EPS = 1e-9
MAX_RATE = 100.0          # 年化 > 10000% 视为无意义
MIN_RATE = -0.9999


def _d(s: str) -> _date:
    return _date.fromisoformat(s[:10])


def xirr(flows: list[tuple[str, float]]) -> float | None:
    """flows: [(YYYY-MM-DD, 金额)],流出为负、流入为正。返回年化收益率(0.1 = 10%);无法计算返回 None。"""
    flows = [(d, a) for d, a in flows if a and abs(a) > EPS]
    if len(flows) < 2:
        return None
    if not (any(a < 0 for _, a in flows) and any(a > 0 for _, a in flows)):
        return None
    d0 = min(_d(d) for d, _ in flows)
    pts = [((_d(d) - d0).days / 365.0, a) for d, a in flows]
    if max(t for t, _ in pts) <= 0:
        return None

    def npv(r: float) -> float:
        return sum(a / (1.0 + r) ** t for t, a in pts)

    lo, hi = MIN_RATE, MAX_RATE
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if f_mid == 0:
            return mid
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
        if hi - lo < 1e-12:
            break
    return (lo + hi) / 2


def _trade_flows(rows: list[dict]) -> list[tuple[str, float]]:
    out = []
    for r in rows:
        gross = r["price"] * r["qty"]
        out.append((r["date"], -(gross + r["fee"]) if r["side"] == "buy" else gross - r["fee"]))
    return out


def scope_xirr(rows: list[dict], etf_series: dict) -> dict:
    """一组交易(一只 ETF / 一个指数 / 全部)的年化。返回 {xirr(百分数或 None), days(第一笔到期末的天数)}。"""
    out = {"xirr": None, "xirr_days": None}
    if not rows:
        return out
    flows = _trade_flows(rows)
    held_end: list[str] = []
    terminal = 0.0
    for code in {r["etf_code"] for r in rows}:
        qty = sum(r["qty"] if r["side"] == "buy" else -r["qty"] for r in rows if r["etf_code"] == code)
        if qty <= EPS:
            continue
        s = etf_series.get(code)
        last = s.last() if s is not None and len(s) else None
        if not last:
            return out                       # 持仓的 ETF 没有行情,无法估期末市值
        terminal += qty * last[1]
        held_end.append(last[0])
    first = min(d for d, _ in flows)
    if held_end:
        end = max(held_end)
        flows.append((end, terminal))
    else:
        end = max(d for d, _ in flows)       # 已全部卖出:只看已发生的现金流
    out["xirr_days"] = (_d(end) - _d(first)).days
    x = xirr(flows)
    out["xirr"] = x * 100 if x is not None else None
    return out


def attach_xirr(summary: dict, rows: list[dict], etf_series: dict, etf_index: dict) -> None:
    """把年化写进 summary 的 total / by_etf / by_index(原地修改)。"""
    summary["total"].update(scope_xirr(rows, etf_series))
    for code, p in summary["by_etf"].items():
        p.update(scope_xirr([r for r in rows if r["etf_code"] == code], etf_series))
    for iid, p in summary["by_index"].items():
        p.update(scope_xirr([r for r in rows if etf_index.get(r["etf_code"]) == iid], etf_series))


def curve(rows: list[dict], etf_series: dict) -> dict:
    """逐日回放:持仓市值、累计净投入(买入花的钱减去卖出收回的钱)、累计盈亏 = 市值 - 净投入。

    日期取所有相关 ETF 的交易日行情日期加上成交日;某只 ETF 在成交日之前没有行情时,市值暂按成交价估。
    """
    if not rows:
        return {"dates": [], "value": [], "invested": [], "pnl": []}
    trades = sorted(rows, key=lambda r: (r["date"], r.get("id", 0)))
    first = trades[0]["date"]
    codes = sorted({r["etf_code"] for r in trades})
    closes: dict[str, dict[str, float]] = {}
    dates = {r["date"] for r in trades}
    for c in codes:
        s = etf_series.get(c)
        m = dict(zip(s.dates, s.closes)) if s is not None and len(s) else {}
        closes[c] = m
        dates.update(d for d in m if d >= first)
    qty = {c: 0.0 for c in codes}
    last_px: dict[str, float] = {}
    invested = 0.0
    out = {"dates": [], "value": [], "invested": [], "pnl": []}
    i = 0
    for d in sorted(x for x in dates if x >= first):
        while i < len(trades) and trades[i]["date"] <= d:
            t = trades[i]
            sign = 1 if t["side"] == "buy" else -1
            qty[t["etf_code"]] += sign * t["qty"]
            invested += sign * t["price"] * t["qty"] + t["fee"]      # 手续费无论买卖都是多花的钱
            last_px.setdefault(t["etf_code"], t["price"])
            i += 1
        value = 0.0
        for c in codes:
            if d in closes[c]:
                last_px[c] = closes[c][d]
            if qty[c] > EPS and c in last_px:
                value += qty[c] * last_px[c]
        out["dates"].append(d)
        out["value"].append(round(value, 2))
        out["invested"].append(round(invested, 2))
        out["pnl"].append(round(value - invested, 2))
    return out
