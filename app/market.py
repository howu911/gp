"""行情模块:用 akshare 拉取指数和场内 ETF 日线,写入 SQLite。

- 指数(用于回撤):zh_sina -> ak.index_zh_daily_sina,us_sina -> ak.index_us_daily_sina。
- 场内 ETF(用于盈亏):优先东方财富 fund_etf_hist_em,失败回退新浪 fund_etf_hist_sina。
- 拉取失败时保留数据库里已有的缓存,不会清空历史。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from typing import Callable

log = logging.getLogger("gp.market")

Rows = list[tuple[str, float]]


def _rows_from_df(df, date_col: str, close_col: str) -> Rows:
    out: Rows = []
    for d, c in zip(df[date_col], df[close_col]):
        if c is None or c != c:  # NaN
            continue
        c = float(c)
        if c <= 0:
            continue
        out.append((str(d)[:10], c))
    out.sort()
    return out


def fetch_zh_sina(symbol: str) -> Rows:
    import akshare as ak

    df = ak.index_zh_daily_sina(symbol=symbol)
    return _rows_from_df(df, "date", "close")


def fetch_us_sina(symbol: str) -> Rows:
    import akshare as ak

    df = ak.index_us_daily_sina(symbol=symbol)
    return _rows_from_df(df, "date", "close")


INDEX_FETCHERS: dict[str, Callable[[str], Rows]] = {
    "zh_sina": fetch_zh_sina,
    "us_sina": fetch_us_sina,
}


def etf_sina_symbol(code: str) -> str:
    """ETF 代码 -> 新浪代码:5/6/9 开头在上交所,其余(15/16 等)在深交所。"""
    return ("sh" if code[0] in "569" else "sz") + code


def fetch_etf(code: str, start: str | None = None) -> Rows:
    import akshare as ak

    start_date = (start or "1990-01-01").replace("-", "")
    end_date = date.today().strftime("%Y%m%d")
    try:
        df = ak.fund_etf_hist_em(
            symbol=code, period="daily", start_date=start_date, end_date=end_date, adjust=""
        )
        rows = _rows_from_df(df, "日期", "收盘")
        if rows:
            return rows
    except Exception as e:  # noqa: BLE001 - 回退备用源
        log.warning("fund_etf_hist_em(%s) 失败,改用新浪: %s", code, e)
    try:
        df = ak.fund_etf_hist_sina(symbol=etf_sina_symbol(code))
        rows = _rows_from_df(df, "date", "close")
    except KeyError:  # 代码不存在时新浪返回空表,缺少 date 列
        raise ValueError("行情接口没有该代码的数据") from None
    if start:
        rows = [r for r in rows if r[0] >= start]
    return rows


_NAMES: dict = {"time": 0.0, "map": {}}
_NAMES_LOCK = threading.Lock()
NAMES_TTL = 24 * 3600  # 基金名称表一天更新一次就够


def lookup_fund_name(code: str) -> str | None:
    """按 6 位代码查基金/ETF 简称(akshare fund_name_em,全量名称表,内存缓存 24 小时)。

    查不到或接口失败返回 None;接口失败时沿用旧缓存,不影响手填名称。
    """
    with _NAMES_LOCK:
        if not _NAMES["map"] or time.time() - _NAMES["time"] > NAMES_TTL:
            try:
                import akshare as ak

                df = ak.fund_name_em()
                _NAMES["map"] = dict(zip(df["基金代码"].astype(str), df["基金简称"].astype(str)))
                _NAMES["time"] = time.time()
            except Exception as e:  # noqa: BLE001
                log.warning("获取基金名称表失败: %s", e)
        return _NAMES["map"].get(code)


def _store(conn: sqlite3.Connection, kind: str, code: str, rows: Rows) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO prices(kind, code, date, close) VALUES(?,?,?,?)",
        [(kind, code, d, c) for d, c in rows],
    )


def last_date(conn: sqlite3.Connection, kind: str, code: str) -> str | None:
    row = conn.execute(
        "SELECT MAX(date) AS d FROM prices WHERE kind = ? AND code = ?", (kind, code)
    ).fetchone()
    return row["d"] if row and row["d"] else None


def refresh_index(conn: sqlite3.Connection, idx: sqlite3.Row) -> dict:
    fetcher = INDEX_FETCHERS.get(idx["source"])
    if fetcher is None:
        return {"kind": "index", "code": idx["id"], "ok": False, "error": f"未知数据源 {idx['source']}"}
    try:
        rows = fetcher(idx["symbol"])
        if not rows:
            raise ValueError("接口返回空数据")
        _store(conn, "index", idx["id"], rows)
        conn.commit()
        return {"kind": "index", "code": idx["id"], "ok": True, "rows": len(rows), "last": rows[-1][0]}
    except Exception as e:  # noqa: BLE001
        log.exception("刷新指数 %s 失败", idx["id"])
        return {"kind": "index", "code": idx["id"], "ok": False, "error": str(e)[:200],
                "cached_last": last_date(conn, "index", idx["id"])}


def refresh_etf(conn: sqlite3.Connection, code: str) -> dict:
    try:
        last = last_date(conn, "etf", code)
        # 增量:从上次最后一天往前多取 10 天,覆盖可能被修正的近期数据
        start = None
        if last:
            start = (datetime.strptime(last, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
        rows = fetch_etf(code, start)
        if not rows:
            raise ValueError("接口返回空数据")
        _store(conn, "etf", code, rows)
        conn.commit()
        return {"kind": "etf", "code": code, "ok": True, "rows": len(rows), "last": rows[-1][0]}
    except Exception as e:  # noqa: BLE001
        log.exception("刷新 ETF %s 失败", code)
        return {"kind": "etf", "code": code, "ok": False, "error": str(e)[:200],
                "cached_last": last_date(conn, "etf", code)}


def refresh_all(conn: sqlite3.Connection, only: str | None = None) -> list[dict]:
    """刷新全部指数和 ETF。only 可限定为某个指数 id(连同其关联 ETF)。"""
    results: list[dict] = []
    if only:
        indices = conn.execute("SELECT * FROM indices WHERE id = ?", (only,)).fetchall()
        etfs = conn.execute("SELECT code FROM etfs WHERE index_id = ?", (only,)).fetchall()
    else:
        indices = conn.execute("SELECT * FROM indices ORDER BY sort, id").fetchall()
        etfs = conn.execute("SELECT code FROM etfs ORDER BY code").fetchall()
    for idx in indices:
        results.append(refresh_index(conn, idx))
    for e in etfs:
        results.append(refresh_etf(conn, e["code"]))
    return results


def load_series(conn: sqlite3.Connection, kind: str, code: str) -> Rows:
    rows = conn.execute(
        "SELECT date, close FROM prices WHERE kind = ? AND code = ? ORDER BY date", (kind, code)
    ).fetchall()
    return [(r["date"], r["close"]) for r in rows]
