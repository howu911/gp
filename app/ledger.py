"""买入/卖出记录与盈亏计算:纯函数。

每笔买入同时算两套盈亏:
- ETF 盈亏:按 ETF 人民币价格,是真实盈亏(含手续费)。
- 指数盈亏:买入时的指数点位 -> 最新点位的涨跌幅,乘以该批次的投入金额(价格 × 数量,
  不含手续费),是"完全跟踪指数"的理论盈亏。买入点位的来源(index_point_src):
  manual  交易里手填的 index_point;
  est     没手填时,按成交价折算:参考日指数收盘 × (成交价 ÷ 同日 ETF 收盘)(估算);
  close   没有该日 ETF 行情可折算时,直接取参考日指数收盘
          (非交易日取前一交易日;美股指数取买入日之前最近一个收盘)。
两者之差是偏差(溢价变化、费用、跟踪误差)。

卖出按 FIFO 匹配买入批次。已实现盈亏同样分 ETF / 指数两套,指数口径取买入日和卖出日的点位。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .drawdown import Series

EPS = 1e-9
MAX_ETF_GAP_DAYS = 5  # 折算时,同日 ETF 收盘距交易日最多相差几天(超过说明该日没有可用的 ETF 行情)


def estimate_point(
    index_s: Series | None, etf_s: Series | None, date: str, price: float | None
) -> tuple[str, float, str] | None:
    """没手填点位时的指数点位:(参考日, 点位, 来源 est/close),指数没有数据返回 None。

    折算公式:点位 = 参考日指数收盘 × 成交价 ÷ 同日 ETF 收盘。成交价等于当日收盘时,结果就是参考收盘。
    它只是估算:ETF 盘中价相对收盘的涨跌被当成指数的同比例涨跌,溢价波动和跟踪误差会带来偏差。
    """
    ref = index_s.ref_close(date) if index_s else None
    if ref is None:
        return None
    if etf_s is not None and price:
        e = etf_s.close_on(date)
        if e and e[1] > 0:
            gap = abs((datetime.strptime(date, "%Y-%m-%d") - datetime.strptime(e[0], "%Y-%m-%d")).days)
            if gap <= MAX_ETF_GAP_DAYS:
                return (ref[0], ref[1] * price / e[1], "est")
    return (ref[0], ref[1], "close")


class OversellError(ValueError):
    pass


@dataclass
class Lot:
    trade: dict
    rem: float


def _ratio(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return num / den


def _add(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return a + b


def _sum(values: list[float | None]) -> float | None:
    """任何一项缺失则整体缺失(避免把缺数据当成 0)。"""
    total = 0.0
    for v in values:
        if v is None:
            return None
        total += v
    return total


def validate_trades(trades: list[dict]) -> None:
    """检查卖出数量不超过当时持仓,否则抛 OversellError。"""
    compute_trades(trades, {}, {}, {})


def compute_trades(
    trades: list[dict],
    etf_latest: dict[str, float],
    etf_index: dict[str, str],
    index_series: dict[str, Series],
    etf_series: dict[str, Series] | None = None,
) -> list[dict]:
    """逐笔计算。返回按 (日期, id) 排序的交易行,每行包含 ETF 盈亏和指数盈亏。

    etf_series 提供各 ETF 的日线,用于没手填点位时按成交价折算指数点位;不传则直接取参考收盘。
    """
    ordered = sorted(trades, key=lambda t: (t["date"], t["id"]))
    lots: dict[str, list[Lot]] = {}
    rows: dict[int, dict[str, Any]] = {}
    etf_series = etf_series or {}

    def idx_full(t: dict) -> tuple[str, float, str] | None:
        """这笔交易对应的指数点位 (日期, 点位, 来源):手填 > 按成交价折算 > 参考收盘。"""
        if t.get("index_point"):
            return (t["date"], float(t["index_point"]), "manual")
        s = index_series.get(etf_index.get(t["etf_code"], ""))
        return estimate_point(s, etf_series.get(t["etf_code"]), t["date"], t.get("price"))

    def idx_ref(t: dict) -> tuple[str, float] | None:
        f = idx_full(t)
        return (f[0], f[1]) if f else None

    def idx_src(t: dict) -> str | None:
        f = idx_full(t)
        return f[2] if f else None

    def idx_dd(t: dict) -> float | None:
        s = index_series.get(etf_index.get(t["etf_code"], ""))
        f = idx_full(t)
        if not s or not f:
            return None
        return s.dd_ref(t["date"], f[1] if f[2] != "close" else None)

    for t in ordered:
        etf = t["etf_code"]
        row: dict[str, Any] = dict(t)
        row["index_id"] = etf_index.get(etf)
        rows[t["id"]] = row
        if t["side"] == "buy":
            lots.setdefault(etf, []).append(Lot(t, t["qty"]))
            row.update(realized_etf=0.0, realized_index=0.0)
            continue

        # 卖出:FIFO 消耗批次
        remaining = t["qty"]
        realized_etf: float | None = 0.0
        realized_index: float | None = 0.0
        queue = lots.setdefault(etf, [])
        while remaining > EPS:
            if not queue:
                raise OversellError(f"{t['date']} 卖出 {etf} 数量超过当时持仓")
            lot = queue[0]
            take = min(lot.rem, remaining)
            b = lot.trade
            etf_part = (
                (t["price"] - b["price"]) * take
                - b["fee"] * take / b["qty"]
                - t["fee"] * take / t["qty"]
            )
            realized_etf = _add(realized_etf, etf_part)
            amount = b["price"] * take
            ib, isell = idx_ref(b), idx_ref(t)
            ret = _ratio(isell[1], ib[1]) if ib and isell else None
            realized_index = _add(realized_index, amount * (ret - 1) if ret is not None else None)
            # 记到对应买入行上
            br = rows[b["id"]]
            br["realized_etf"] = br.get("realized_etf", 0.0) + etf_part
            if ret is not None and br.get("realized_index") is not None:
                br["realized_index"] += amount * (ret - 1)
            else:
                br["realized_index"] = None
            lot.rem -= take
            remaining -= take
            if lot.rem <= EPS:
                queue.pop(0)
        row.update(realized_etf=realized_etf, realized_index=realized_index)

    # 现在每个买入批次的剩余数量已确定,计算浮动盈亏
    remain_by_id = {lot.trade["id"]: lot.rem for q in lots.values() for lot in q}
    out: list[dict] = []
    for t in ordered:
        row = rows[t["id"]]
        etf = t["etf_code"]
        if t["side"] == "buy":
            rem = remain_by_id.get(t["id"], 0.0)
            row["rem_qty"] = rem
            latest = etf_latest.get(etf)
            ib = idx_ref(t)
            s = index_series.get(etf_index.get(etf, ""))
            inow = s.last() if s else None
            row["index_buy_date"] = ib[0] if ib else None
            row["index_buy_close"] = ib[1] if ib else None
            row["index_point_manual"] = bool(t.get("index_point"))
            row["index_point_src"] = idx_src(t)
            row["index_now_close"] = inow[1] if inow else None
            row["dd_at_buy"] = idx_dd(t)
            index_ret = (_ratio(inow[1], ib[1]) - 1) if ib and inow else None
            row["index_ret_pct"] = index_ret * 100 if index_ret is not None else None
            cost = t["price"] * rem + t["fee"] * (rem / t["qty"])
            amount = t["price"] * rem
            row["cost"] = cost
            row["latest_price"] = latest
            if rem <= EPS:
                row.update(market_value=0.0, float_pnl=0.0, float_pnl_pct=None,
                           index_pnl=0.0, deviation=None, deviation_pct=None)
            else:
                mv = latest * rem if latest is not None else None
                fp = mv - cost if mv is not None else None
                ip = amount * index_ret if index_ret is not None else None
                fpp = fp / cost * 100 if fp is not None and cost else None
                row.update(
                    market_value=mv,
                    float_pnl=fp,
                    float_pnl_pct=fpp,
                    index_pnl=ip,
                    deviation=(fp - ip) if fp is not None and ip is not None else None,
                    deviation_pct=(fpp - index_ret * 100) if fpp is not None and index_ret is not None else None,
                )
            row["total_pnl"] = _add(row["float_pnl"], row.get("realized_etf"))
            row["total_index_pnl"] = _add(row["index_pnl"], row.get("realized_index"))
        else:
            row["dd_at_buy"] = idx_dd(t)  # 卖出当日的指数回撤
            sp = idx_ref(t)
            row["index_buy_date"] = sp[0] if sp else None    # 卖出点在指数上的日期(图表标记用)
            row["index_buy_close"] = sp[1] if sp else None   # 卖出时的指数点位
            row["index_point_manual"] = bool(t.get("index_point"))
            row["index_point_src"] = idx_src(t)
        out.append(row)
    return out


def summarize(
    rows: list[dict],
    etf_latest: dict[str, float],
    etf_index: dict[str, str],
    index_series: dict[str, Series],
) -> dict:
    """按 ETF / 指数 / 全部持仓汇总,ETF 与指数两套口径。"""
    buys = [r for r in rows if r["side"] == "buy"]
    sells = [r for r in rows if r["side"] == "sell"]
    etfs = sorted({r["etf_code"] for r in rows})

    def pack(buy_rows: list[dict], sell_rows: list[dict]) -> dict:
        held = [r for r in buy_rows if r["rem_qty"] > EPS]
        qty = sum(r["rem_qty"] for r in held)
        cost = sum(r["cost"] for r in held)
        mv = _sum([r["market_value"] for r in held])
        fp = _sum([r["float_pnl"] for r in held])
        realized_etf = _sum([r["realized_etf"] for r in buy_rows])
        # 指数口径只统计关联了指数的 ETF(黄金等没有指数的 ETF 没有指数口径,不能把整体算成"缺失")
        linked = [r for r in buy_rows if r.get("index_id")]
        held_l = [r for r in linked if r["rem_qty"] > EPS]
        amount_l = sum(r["price"] * r["rem_qty"] for r in held_l)
        fp_l = _sum([r["float_pnl"] for r in held_l])
        ip = _sum([r["index_pnl"] for r in held_l]) if linked else None
        realized_idx = _sum([r["realized_index"] for r in linked]) if linked else None
        return {
            "qty": qty,
            "cost": cost,
            "avg_cost": cost / qty if qty > EPS else None,
            "market_value": mv,
            "float_pnl": fp,
            "float_pnl_pct": fp / cost * 100 if fp is not None and cost else None,
            "index_pnl": ip,
            "index_pnl_pct": ip / amount_l * 100 if ip is not None and amount_l else None,
            "deviation": (fp_l - ip) if fp_l is not None and ip is not None else None,
            "realized_etf": realized_etf,
            "realized_index": realized_idx,
            "total_pnl": _add(fp, realized_etf),
            "total_index_pnl": _add(ip, realized_idx),
            "buy_count": len(buy_rows),
            "sell_count": len(sell_rows),
            "unlinked_etfs": len({r["etf_code"] for r in buy_rows if not r.get("index_id")}),  # 没有关联指数的 ETF 数
        }

    by_etf: dict[str, dict] = {}
    for etf in etfs:
        b = [r for r in buys if r["etf_code"] == etf]
        s = [r for r in sells if r["etf_code"] == etf]
        p = pack(b, s)
        latest = etf_latest.get(etf)
        last_buy = max(b, key=lambda r: (r["date"], r["id"])) if b else None
        p["latest_price"] = latest
        p["last_buy_price"] = last_buy["price"] if last_buy else None
        p["last_buy_date"] = last_buy["date"] if last_buy else None
        p["vs_last_buy_pct"] = (latest / last_buy["price"] - 1) * 100 if latest and last_buy else None
        p["vs_avg_cost_pct"] = (latest / p["avg_cost"] - 1) * 100 if latest and p["avg_cost"] else None
        p["index_id"] = etf_index.get(etf)
        # 指数口径:相对最近一次买入、相对加权平均成本点位
        s_idx = index_series.get(etf_index.get(etf, ""))
        inow = s_idx.last() if s_idx else None
        p["index_vs_last_buy_pct"] = None
        if last_buy and inow and last_buy.get("index_buy_close"):
            p["index_vs_last_buy_pct"] = (inow[1] / last_buy["index_buy_close"] - 1) * 100
        p["index_vs_avg_cost_pct"] = p["index_pnl_pct"]
        by_etf[etf] = p

    by_index: dict[str, dict] = {}
    for iid in sorted({etf_index.get(e) for e in etfs if etf_index.get(e)}):
        b = [r for r in buys if r["index_id"] == iid]
        s = [r for r in sells if r["index_id"] == iid]
        p = pack(b, s)
        last_buy = max(b, key=lambda r: (r["date"], r["id"])) if b else None
        s_idx = index_series.get(iid)
        inow = s_idx.last() if s_idx else None
        p["last_buy_date"] = last_buy["date"] if last_buy else None
        p["index_vs_last_buy_pct"] = None
        if last_buy and inow and last_buy.get("index_buy_close"):
            p["index_vs_last_buy_pct"] = (inow[1] / last_buy["index_buy_close"] - 1) * 100
        by_index[iid] = p

    return {"total": pack(buys, sells), "by_index": by_index, "by_etf": by_etf}
