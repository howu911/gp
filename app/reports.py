"""定时报告:早报(隔夜美股 + 回撤总览 + 重点关注 + 持仓)和收盘日报(今日涨跌 + 当日持仓盈亏 + 回撤 + 持仓)。

文字消息,各段落可在通知页勾选。数据来自仪表盘汇总和实时报价,行情源不可用时对应段落自动省略。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from . import notify, service, valuation

WEEK = "一二三四五六日"
NEAR_TIER = 1.0        # 距下一档不足这么多个百分点时,列入"重点关注"


def _p(v, d: int = 2) -> str:
    return "—" if v is None else f"{v:+.{d}f}%"


def _n(v, d: int = 2) -> str:
    return "—" if v is None else f"{v:,.{d}f}"


def _m(v) -> str:
    return "—" if v is None else f"{v:+,.2f}"


def _head(title: str, now: datetime) -> str:
    return f"【{title}】{now:%Y-%m-%d} 周{WEEK[now.weekday()]} {now:%H:%M}"


def _safe_quotes(conn: sqlite3.Connection) -> dict:
    try:
        q = service.quotes(conn, include_hidden=True)
        return q if q.get("ok") else {"indices": {}, "etfs": {}}
    except Exception:  # noqa: BLE001
        return {"indices": {}, "etfs": {}}


def _drawdown_lines(cards: list[dict]) -> list[str]:
    lines = []
    for c in cards:
        a = c["analysis"]
        if not a:
            continue
        tier = f" 已触发 {a['tier']['drawdown']}% 档(建议加仓 {a['tier']['add_pct']}%)" if a["tier"] else ""
        val = valuation.brief(c.get("valuation"))
        lines.append(f"· {c['index']['name']} {a['drawdown']:.2f}%{tier}" + (f"\n   估值:{val}" if val else ""))
    return lines


def _watch_lines(cards: list[dict]) -> list[str]:
    out = []
    for c in cards:
        a = c["analysis"]
        if a and a["next_tier"] and a["to_next_tier"] is not None and a["to_next_tier"] <= NEAR_TIER:
            out.append(f"· {c['index']['name']} 距 {a['next_tier']['drawdown']}% 档只差 {a['to_next_tier']:.2f} 个百分点")
    return out


def _holdings_lines(total: dict) -> list[str]:
    if not total.get("buy_count"):
        return []
    lines = [f"· 持仓成本 {_n(total['cost'])}  市值 {_n(total['market_value'])}",
             f"· ETF 浮盈 {_m(total['float_pnl'])}({_p(total['float_pnl_pct'])})"]
    if total.get("index_pnl") is not None:
        lines.append(f"· 指数口径浮盈 {_m(total['index_pnl'])}({_p(total['index_pnl_pct'])})  偏差 {_m(total['deviation'])}")
    return lines


def build_morning(conn: sqlite3.Connection, sections: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(notify.BJT)
    d = service.dashboard(conn)
    cards = d["cards"]
    out = [_head("早报", now)]
    if sections.get("overnight"):
        q = _safe_quotes(conn)["indices"]
        us = [(c["index"]["name"], q.get(c["index"]["id"])) for c in cards if c["index"]["source"] == "us_sina"]
        us = [(n, x) for n, x in us if x]
        if us:
            out += ["", "■ 隔夜美股"] + [f"· {n} {_p(x['pct'])}({_n(x['price'])},{x['date']})" for n, x in us]
    if sections.get("drawdown"):
        lines = _drawdown_lines(cards)
        if lines:
            out += ["", "■ 回撤总览(日线,距历史高点)"] + lines
    if sections.get("watch"):
        lines = _watch_lines(cards)
        if lines:
            out += ["", f"■ 重点关注(距下一档不足 {NEAR_TIER:g} 个百分点)"] + lines
    if sections.get("holdings"):
        lines = _holdings_lines(d["total"])
        if lines:
            out += ["", "■ 持仓"] + lines
    return "\n".join(out)


def build_close(conn: sqlite3.Connection, sections: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(notify.BJT)
    d = service.dashboard(conn)
    cards = d["cards"]
    q = _safe_quotes(conn)
    out = [_head("日报", now)]
    if sections.get("moves"):
        idx = [(c["index"]["name"], q["indices"].get(c["index"]["id"])) for c in cards]
        idx = [(n, x) for n, x in idx if x]
        if idx:
            out += ["", "■ 今日涨跌(指数)"] + [f"· {n} {_p(x['pct'])}" for n, x in idx]
        etfs = []
        for c in cards:
            etfs += [(e["name"], e["code"], q["etfs"].get(e["code"])) for e in c["etfs"]]
        etfs += [(e["name"], e["code"], q["etfs"].get(e["code"])) for e in d["unlinked_etfs"]]
        etfs = [(n, code, x) for n, code, x in etfs if x]
        if etfs:
            out += ["", "■ 今日涨跌(ETF)"] + [f"· {n} {code} {_p(x['pct'])}" for n, code, x in etfs]
    if sections.get("day_pnl"):
        with_pos = service.etf_positions(conn)
        rows, tot = [], 0.0
        for code, (name, qty) in with_pos.items():
            x = q["etfs"].get(code)
            if x and x.get("change") is not None:
                v = qty * x["change"]
                tot += v
                rows.append(f"· {name} {code} {_m(v)}({qty:,.0f} 份 × {x['change']:+.3f})")
        if rows:
            out += ["", f"■ 当日持仓盈亏(估算 {_m(tot)})"] + rows + ["(份数 × 今日价差,未计入今日买卖和手续费)"]
    if sections.get("drawdown"):
        lines = _drawdown_lines(cards)
        if lines:
            out += ["", "■ 回撤与档位"] + lines
    if sections.get("holdings"):
        lines = _holdings_lines(d["total"])
        if lines:
            out += ["", "■ 持仓"] + lines
    return "\n".join(out)


def _has_today_quotes(conn: sqlite3.Connection, now: datetime) -> bool:
    """收盘日报:A 股指数今天有行情才发,休市日(节假日)不发。"""
    q = _safe_quotes(conn)["indices"]
    a_share = {r["id"] for r in conn.execute("SELECT id FROM indices WHERE source = 'zh_sina'")}
    today = now.strftime("%Y-%m-%d")
    return any(v.get("date") == today for k, v in q.items() if k in a_share)


def build(conn: sqlite3.Connection, kind: str, now: datetime | None = None) -> str:
    sections = notify.get_config(conn)["rules"][kind]["sections"]
    return (build_morning if kind == "morning" else build_close)(conn, sections, now)


def run_report(conn: sqlite3.Connection, kind: str, *, force: bool = False, sender=None,
               now: datetime | None = None) -> dict:
    """生成并发送一份报告。force=True 用于手动发送(忽略开关和休市判断)。"""
    now = now or datetime.now(notify.BJT)
    rule = notify.get_config(conn)["rules"][kind]
    if not force and not rule["on"]:
        return {"skipped": "未启用"}
    if not force and kind == "close" and not _has_today_quotes(conn, now):
        return {"skipped": "今天没有 A 股行情(休市日),日报未发送"}
    text = build(conn, kind, now)
    res = notify.deliver(conn, kind, "早报" if kind == "morning" else "收盘日报", text,
                         quiet_override=True, force=force, sender=sender, now=now)
    return {"text": text, **res}
