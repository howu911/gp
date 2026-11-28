"""减仓提醒:① ETF 持仓收益率到达止盈阶梯;② 持有的指数 PE 历史百分位超过提醒线。

每次行情刷新、估值更新后检查一次(日线口径,和加仓档位提醒一样不在盘中反复触发)。
状态存在 settings 表:tp:<ETF 代码> 记已提醒到第几档、vx:<指数 id> 记已提醒到第几条线。
- 只在"新到达更高一档"时提醒一次;回落超过 RESET_GAP 个百分点后重置,之后再次到达会再提醒。
- 没有发送出去(总开关关闭、没有渠道、规则关闭)时也记录状态,避免之后开启时一次性推送;
  只有"尝试发送但所有渠道都失败"才不记录,下次再试。
- 不受免打扰限制(一天最多收盘后一两次)。
"""
from __future__ import annotations

import logging
import math
import sqlite3

from . import db, notify, service, valuation

log = logging.getLogger("gp.exits")
RESET_GAP = 5.0     # 收益率/百分位回落到所在档位以下超过这么多个百分点,才算"回落",重置后可再提醒
EPS = 1e-9
LOT = 100           # 场内 ETF 一手 100 份


def _level(value: float, thresholds: list[float]) -> int:
    return sum(1 for t in thresholds if value >= t)


def _next_state(prev: int, level: int, value: float, thresholds: list[float]) -> tuple[str, int]:
    """返回 (动作, 新状态):up 要提醒;reset 回落重置(不提醒);keep 不变。"""
    if level > prev:
        return "up", level
    if level < prev:
        if value < thresholds[prev - 1] - RESET_GAP:
            return "reset", level
        return "keep", prev
    return "keep", prev


def _record(conn: sqlite3.Connection, key: str, state: int, res: dict | None) -> None:
    if res and res["failed"] and not res["sent"]:
        return                       # 尝试发送但全部失败:不记录,下次再试
    db.set_setting(conn, key, state)


def _fmt(x: float, d: int = 2) -> str:
    return f"{x:,.{d}f}"


def _trade_totals(conn: sqlite3.Connection) -> dict[str, tuple[float, float]]:
    out: dict[str, list[float]] = {}
    for t in service.all_trades(conn):
        b = out.setdefault(t["etf_code"], [0.0, 0.0])
        b[0 if t["side"] == "buy" else 1] += t["qty"]
    return {k: (v[0], v[1]) for k, v in out.items()}      # 累计买入份数, 累计卖出份数


def check_takeprofit(conn: sqlite3.Connection, sender=None) -> list[str]:
    cfg = notify.get_config(conn)
    rule = cfg["rules"]["takeprofit"]
    if not rule["on"]:
        return []
    steps = sorted(rule["steps"], key=lambda s: s["pct"])
    pcts = [s["pct"] for s in steps]
    _rows, summary = service.compute_pnl(conn)
    totals = _trade_totals(conn)
    names = {r["code"]: r["name"] for r in conn.execute("SELECT code, name FROM etfs")}
    messages: list[str] = []
    for code, p in summary["by_etf"].items():
        key = f"tp:{code}"
        prev = int(db.get_setting(conn, key, 0) or 0)
        prev = min(prev, len(steps))
        ret = p.get("float_pnl_pct")
        if p["qty"] <= EPS:                       # 已全部卖出:重置,下一轮持仓重新计
            if prev:
                db.set_setting(conn, key, 0)
            continue
        if ret is None:
            continue
        action, state = _next_state(prev, _level(ret, pcts), ret, pcts)
        if action == "reset":
            db.set_setting(conn, key, state)
            continue
        if action != "up":
            continue
        step = steps[state - 1]
        cum = sum(s["sell_pct"] for s in steps[:state])                  # 累计应卖比例
        bought, sold = totals.get(code, (0.0, 0.0))
        todo = cum / 100 * bought - sold                                  # 按计划还应再卖多少份
        if todo <= EPS:                                                   # 你已经卖得比计划还多:不用提醒
            db.set_setting(conn, key, state)
            continue
        todo = min(todo, p["qty"])
        shares = math.floor(todo / LOT) * LOT if todo >= LOT else round(todo)
        price = p.get("latest_price") or 0
        name = names.get(code, code)
        text = (
            f"【止盈提醒】{name} {code} 持仓收益 {ret:+.2f}%\n"
            f"成本 {_fmt(p['avg_cost'], 3)}  现价 {_fmt(price, 3)}  持仓 {_fmt(p['qty'], 0)} 份(浮盈 {p['float_pnl']:+,.2f})\n"
            f"已到 +{step['pct']:g}% 阶梯:计划累计卖出买入量的 {cum:g}%,"
            f"你已卖 {_fmt(sold, 0)} 份,本次建议再卖约 {_fmt(shares, 0)} 份(约 {_fmt(shares * price)} 元)。\n"
            f"规则:" + " / ".join(f"+{s['pct']:g}% 卖 {s['sell_pct']:g}%" for s in steps) +
            f",剩余 {max(0.0, 100 - sum(s['sell_pct'] for s in steps)):g}% 作底仓。仅供参考,请自行决定。"
        )
        messages.append(text)
        res = notify.deliver(conn, "takeprofit", f"止盈提醒 {name}", text, quiet_override=True, sender=sender)
        _record(conn, key, state, res)
    return messages


def check_valuation(conn: sqlite3.Connection, sender=None) -> list[str]:
    cfg = notify.get_config(conn)
    rule = cfg["rules"]["valuation"]
    if not rule["on"]:
        return []
    levels = sorted(rule["levels"])
    vals = valuation.latest(conn)
    _rows, summary = service.compute_pnl(conn)
    etfs = [dict(r) for r in conn.execute("SELECT code, name, index_id FROM etfs")]
    messages: list[str] = []
    for idx in conn.execute("SELECT id, name FROM indices ORDER BY sort, id").fetchall():
        v = vals.get(idx["id"])
        if not v:
            continue
        metric, pctv = ("PE", v.get("pe_pct")) if v.get("pe_pct") is not None else ("PB", v.get("pb_pct"))
        if pctv is None:
            continue
        held = [e for e in etfs if e["index_id"] == idx["id"] and (summary["by_etf"].get(e["code"]) or {}).get("qty", 0) > EPS]
        if rule["held_only"] and not held:
            continue
        key = f"vx:{idx['id']}"
        prev = min(int(db.get_setting(conn, key, 0) or 0), len(levels))
        action, state = _next_state(prev, _level(pctv, levels), pctv, levels)
        if action == "reset":
            db.set_setting(conn, key, state)
            continue
        if action != "up":
            continue
        line = levels[state - 1]
        hint = "估值偏高:建议停止新增,可开始分批减仓" if state == 1 else "估值很高:建议再减一批"
        lines = [f"【估值提醒】{idx['name']} {metric} 历史百分位 {pctv:.0f}%,已超过 {line:g}% 线(数据 {v['date']})",
                 f"PE {_fmt(v['pe'], 1) if v.get('pe') is not None else '—'}"
                 f"(分位 {_fmt(v['pe_pct'], 0) if v.get('pe_pct') is not None else '—'}%)  "
                 f"PB {_fmt(v['pb']) if v.get('pb') is not None else '—'}"
                 f"(分位 {_fmt(v['pb_pct'], 0) if v.get('pb_pct') is not None else '—'}%)  {v.get('level_text') or ''}".rstrip()]
        for e in held:
            p = summary["by_etf"][e["code"]]
            lines.append(f"你持有 {e['name']} {e['code']}:{_fmt(p['qty'], 0)} 份,市值 {_fmt(p['market_value'])},"
                         f"浮盈 {p['float_pnl']:+,.2f}({p['float_pnl_pct']:+.2f}%)" if p.get("float_pnl_pct") is not None
                         else f"你持有 {e['name']} {e['code']}:{_fmt(p['qty'], 0)} 份")
        lines.append(f"{hint}。百分位是蛋卷基金口径,仅供参考。")
        text = "\n".join(lines)
        messages.append(text)
        res = notify.deliver(conn, "valuation", f"估值提醒 {idx['name']}", text, quiet_override=True, sender=sender)
        _record(conn, key, state, res)
    return messages


def check_all(conn: sqlite3.Connection, sender=None) -> list[str]:
    out: list[str] = []
    for fn in (check_takeprofit, check_valuation):
        try:
            out += fn(conn, sender=sender)
        except Exception:  # noqa: BLE001 - 一个检查出错不能影响另一个和行情刷新
            log.exception("减仓提醒检查失败: %s", fn.__name__)
    return out
