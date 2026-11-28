"""指数估值:PE / PB 及其历史百分位、股息率、ROE(数据来自蛋卷基金公开接口 index_eva)。

- 一次请求拿到全部约 60 个指数的当前估值,按指数代码匹配到本工具里的指数。
- 每次拉到的数据按日期存进 valuations 表,日积月累就是估值历史;拉取失败时仪表盘继续显示最近一次的数据。
- 百分位是蛋卷自己的口径(窗口约 10 年,起点见 begin_at),不是本工具计算的,仅作参考。
- 覆盖不到的指数(如上证指数、自己加的小众指数)不显示估值,不会报错。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("gp.valuation")
BJT = timezone(timedelta(hours=8))
URL = "https://danjuanfunds.com/djapi/index_eva/dj"
LEVELS = {"low": "低估", "mid": "适中", "high": "偏高"}
US_CODES = {".NDX": "NDX", ".INX": "SP500"}     # 新浪美股指数符号 -> 蛋卷指数代码


def danjuan_code(source: str, symbol: str) -> str | None:
    """本工具的指数 -> 蛋卷指数代码。sh000300 -> SH000300;美股用对照表;其余返回 None。"""
    if source == "zh_sina":
        return symbol.upper()
    if source == "us_sina":
        return US_CODES.get(symbol.upper())
    return None


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def parse_items(items: list[dict]) -> dict[str, dict]:
    """蛋卷返回 -> {指数代码: 估值}。百分位换算成 0~100;PE/PB 为 0 表示没有数据,记为 None。"""
    out: dict[str, dict] = {}
    for it in items or []:
        code = str(it.get("index_code") or "").upper()
        if not code:
            continue
        ts = _f(it.get("ts"))
        date = datetime.fromtimestamp(ts / 1000, BJT).strftime("%Y-%m-%d") if ts else datetime.now(BJT).strftime("%Y-%m-%d")

        def pos(k):
            x = _f(it.get(k))
            return x if x and x > 0 else None

        def per(k):
            x = _f(it.get(k))
            return round(x * 100, 2) if x is not None else None
        pe, pb = pos("pe"), pos("pb")
        out[code] = {
            "date": date, "pe": pe, "pb": pb,
            "pe_pct": per("pe_percentile") if pe else None, "pb_pct": per("pb_percentile") if pb else None,
            "roe": per("roe"), "yield": per("yeild"), "bond_yield": per("bond_yeild"),
            "level": it.get("eva_type") if it.get("eva_type") in LEVELS else None,
        }
    return out


def fetch_all() -> dict[str, dict]:
    r = httpx.get(URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    r.raise_for_status()
    return parse_items(r.json()["data"]["items"])


def refresh(conn: sqlite3.Connection, fetch=None) -> dict:
    """拉取并保存估值。返回 {ok, saved, error}。失败不抛异常,也不动已有数据。"""
    try:
        data = (fetch or fetch_all)()
    except Exception as e:  # noqa: BLE001 - 第三方接口随时可能变动
        log.warning("指数估值拉取失败: %s", e)
        return {"ok": False, "saved": 0, "error": str(e)[:200]}
    saved = 0
    for idx in conn.execute("SELECT id, source, symbol FROM indices").fetchall():
        v = data.get(danjuan_code(idx["source"], idx["symbol"]) or "")
        if not v or (v["pe"] is None and v["pb"] is None):
            continue
        conn.execute(
            "INSERT INTO valuations(index_id, date, pe, pb, pe_pct, pb_pct, roe, yield, bond_yield, level) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(index_id, date) DO UPDATE SET "
            "pe=excluded.pe, pb=excluded.pb, pe_pct=excluded.pe_pct, pb_pct=excluded.pb_pct, roe=excluded.roe, "
            "yield=excluded.yield, bond_yield=excluded.bond_yield, level=excluded.level",
            (idx["id"], v["date"], v["pe"], v["pb"], v["pe_pct"], v["pb_pct"], v["roe"], v["yield"], v["bond_yield"], v["level"]))
        saved += 1
    return {"ok": True, "saved": saved, "error": None}


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["level_text"] = LEVELS.get(d.get("level") or "", "")
    return d


def latest(conn: sqlite3.Connection) -> dict[str, dict]:
    """每个指数最近一次的估值:{index_id: {...}}。"""
    rows = conn.execute(
        "SELECT v.* FROM valuations v JOIN (SELECT index_id, MAX(date) AS d FROM valuations GROUP BY index_id) m "
        "ON v.index_id = m.index_id AND v.date = m.d").fetchall()
    return {r["index_id"]: _row(r) for r in rows}


def history(conn: sqlite3.Connection, index_id: str, limit: int = 800) -> list[dict]:
    rows = conn.execute("SELECT * FROM valuations WHERE index_id = ? ORDER BY date DESC LIMIT ?", (index_id, limit)).fetchall()
    return [_row(r) for r in reversed(rows)]


def last_fetch_date(conn: sqlite3.Connection) -> str | None:
    r = conn.execute("SELECT MAX(date) AS d FROM valuations").fetchone()
    return r["d"] if r else None


def brief(v: dict | None) -> str:
    """一句话:PE 13.6(分位 70%) PB 1.36(分位 26%) 偏高,给通知用。"""
    if not v:
        return ""
    parts = []
    if v.get("pe") is not None:
        parts.append(f"PE {v['pe']:.1f}" + (f"(分位 {v['pe_pct']:.0f}%)" if v.get("pe_pct") is not None else ""))
    if v.get("pb") is not None:
        parts.append(f"PB {v['pb']:.2f}" + (f"(分位 {v['pb_pct']:.0f}%)" if v.get("pb_pct") is not None else ""))
    if v.get("level_text"):
        parts.append(v["level_text"])
    return " ".join(parts)
