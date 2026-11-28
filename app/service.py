"""把数据库、回撤引擎、盈亏引擎组装起来,供 API 使用。"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import sqlite3
from datetime import datetime

from . import db, intraday, ledger, market, performance, valuation
from .drawdown import Series, analyze, match_tier, next_tier
from .market import load_series


def load_context(conn: sqlite3.Connection) -> dict:
    """一次性加载指数序列、ETF 最新价、ETF->指数映射、档位。"""
    tiers = db.get_setting(conn, "tiers", []) or []
    indices = [dict(r) for r in conn.execute("SELECT * FROM indices ORDER BY sort, id")]
    etfs = [dict(r) for r in conn.execute("SELECT * FROM etfs ORDER BY code")]
    # 美股指数:A 股白天买入时美股当日还没收盘,参考点位取买入日之前最近一个收盘
    series = {i["id"]: Series(load_series(conn, "index", i["id"]), prior_day=(i["source"] == "us_sina"))
              for i in indices}
    # ETF 日线:最新价用于盈亏,整段序列用于"按成交价折算指数点位"
    etf_series = {e["code"]: Series(load_series(conn, "etf", e["code"])) for e in etfs}
    etf_latest = {code: s.closes[-1] for code, s in etf_series.items() if len(s)}
    return {
        "tiers": tiers,
        "indices": indices,
        "etfs": etfs,
        "series": series,
        "etf_series": etf_series,
        "etf_latest": etf_latest,
        "etf_index": {e["code"]: e["index_id"] for e in etfs},
    }


def all_trades(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY date, id")]


def compute_pnl(conn: sqlite3.Connection, ctx: dict | None = None) -> tuple[list[dict], dict]:
    ctx = ctx or load_context(conn)
    rows = ledger.compute_trades(all_trades(conn), ctx["etf_latest"], ctx["etf_index"], ctx["series"],
                                 ctx["etf_series"])
    summary = ledger.summarize(rows, ctx["etf_latest"], ctx["etf_index"], ctx["series"])
    performance.attach_xirr(summary, rows, ctx["etf_series"], ctx["etf_index"])   # 年化收益(XIRR)
    return rows, summary


def portfolio_curve(conn: sqlite3.Connection) -> dict:
    """资产曲线:逐日持仓市值、累计净投入、累计盈亏。"""
    ctx = load_context(conn)
    return performance.curve(all_trades(conn), ctx["etf_series"])


def dashboard(conn: sqlite3.Connection) -> dict:
    ctx = load_context(conn)
    _rows, summary = compute_pnl(conn, ctx)
    cards = []
    vals = valuation.latest(conn)
    for idx in ctx["indices"]:
        a = analyze(ctx["series"][idx["id"]], ctx["tiers"])
        etfs, hidden = [], 0
        for e in ctx["etfs"]:
            if e["index_id"] != idx["id"]:
                continue
            if not e.get("show", 1):      # 隐藏的 ETF 不在卡片上展示,但仍计入持仓与盈亏汇总
                hidden += 1
                continue
            etfs.append({**e, "latest_price": ctx["etf_latest"].get(e["code"]),
                         "position": summary["by_etf"].get(e["code"])})
        cards.append({"index": idx, "analysis": a, "etfs": etfs, "hidden_etfs": hidden,
                      "position": summary["by_index"].get(idx["id"]), "valuation": vals.get(idx["id"])})
    # 回撤从深到浅;没有数据的排在最后
    cards.sort(key=lambda c: c["analysis"]["drawdown"] if c["analysis"] else 1e9)
    # 没有关联指数的 ETF(如黄金):单独列出,只有 ETF 口径
    unlinked = [{**e, "latest_price": ctx["etf_latest"].get(e["code"]), "position": summary["by_etf"].get(e["code"])}
                for e in ctx["etfs"] if not e["index_id"] and e.get("show", 1)]
    hidden_unlinked = sum(1 for e in ctx["etfs"] if not e["index_id"] and not e.get("show", 1))
    return {"tiers": ctx["tiers"], "cards": cards, "total": summary["total"],
            "unlinked_etfs": unlinked, "hidden_unlinked": hidden_unlinked}


def etf_detail(conn: sqlite3.Connection, code: str) -> dict | None:
    """没有关联指数的 ETF 的详情:行情、持仓盈亏(只有 ETF 口径)和交易记录。"""
    ctx = load_context(conn)
    etf = next((e for e in ctx["etfs"] if e["code"] == code), None)
    if etf is None:
        return None
    rows, summary = compute_pnl(conn, ctx)
    idx = next((i for i in ctx["indices"] if i["id"] == etf["index_id"]), None)
    return {"etf": {**etf, "latest_price": ctx["etf_latest"].get(code), "position": summary["by_etf"].get(code)},
            "index": idx, "trades": [r for r in rows if r["etf_code"] == code]}


def quotes(conn: sqlite3.Connection, include_hidden: bool = False) -> dict:
    """仪表盘用:所有指数/ETF 的当日涨跌(一次批量请求),以及指数的"实时参考回撤"。

    参考回撤 = 实时价相对"已入库日线的历史最高收盘"(实时价更高则以实时价为新高)的回撤。
    它只用于展示,不参与档位通知(通知只认日线收盘,避免盘中波动反复触发)。
    行情接口失败时返回 ok=False 和空数据,仪表盘照常显示。
    """
    indices = [dict(r) for r in conn.execute("SELECT * FROM indices ORDER BY sort, id")]
    etfs = [dict(r) for r in conn.execute(
        "SELECT * FROM etfs " + ("" if include_hidden else "WHERE show = 1 ") + "ORDER BY code")]
    idx_map = {i["id"]: intraday.index_codes(i["source"], i["symbol"]) for i in indices}
    etf_map = {e["code"]: intraday.etf_codes(e["code"]) for e in etfs}
    codes = [m["quote"] for m in list(idx_map.values()) + list(etf_map.values()) if m]
    try:
        q, stale = intraday.get_quotes(codes)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), "stale": False, "indices": {}, "etfs": {}}

    tiers = db.get_setting(conn, "tiers", []) or []
    out_idx = {}
    for i in indices:
        m, quote = idx_map[i["id"]], None
        if m:
            quote = q.get(m["quote"])
        if not quote:
            continue
        item = dict(quote)
        peak = conn.execute("SELECT MAX(close) AS p FROM prices WHERE kind='index' AND code=?", (i["id"],)).fetchone()["p"]
        if peak:
            peak = max(peak, quote["price"])
            dd = (quote["price"] / peak - 1) * 100
            tier, nxt = match_tier(dd, tiers), next_tier(dd, tiers)
            item["live_dd"] = dd
            item["live_tier"] = tier
            item["live_to_next"] = (dd - nxt["drawdown"]) if nxt else None
        out_idx[i["id"]] = item
    out_etf = {code: q[m["quote"]] for code, m in etf_map.items() if m["quote"] in q}
    return {"ok": True, "stale": stale, "indices": out_idx, "etfs": out_etf}


def etf_positions(conn: sqlite3.Connection) -> dict[str, tuple[str, float]]:
    """当前有持仓的 ETF:{代码: (名称, 持仓份数)},含已隐藏的。日报估算当日盈亏用。"""
    ctx = load_context(conn)
    _rows, summary = compute_pnl(conn, ctx)
    names = {e["code"]: e["name"] for e in ctx["etfs"]}
    return {code: (names.get(code, code), p["qty"]) for code, p in summary["by_etf"].items() if p["qty"] > 1e-9}


def intraday_detail(conn: sqlite3.Connection, kind: str, key: str) -> dict | None:
    """详情页用:一个指数或 ETF 当日(或最近交易日)的分时。不存在返回 None。"""
    if kind == "index":
        row = conn.execute("SELECT * FROM indices WHERE id = ?", (key,)).fetchone()
        m = intraday.index_codes(row["source"], row["symbol"]) if row else None
        name = row["name"] if row else None
    elif kind == "etf":
        row = conn.execute("SELECT * FROM etfs WHERE code = ?", (key,)).fetchone()
        m = intraday.etf_codes(row["code"]) if row else None
        name = row["name"] if row else None
    else:
        return None
    if not row or not m:
        return None
    data, stale = intraday.get_minute(m["minute"], m["us"])
    return {**data, "kind": kind, "id": key, "name": name or data["name"], "stale": stale}


def index_reference(conn: sqlite3.Connection, index_id: str, date: str,
                    etf_code: str | None = None, price: float | None = None) -> dict | None:
    """表单预填用:该指数在 date 的买入点位,口径与"没手填点位时盈亏计算"完全一致。

    给了 etf_code 和成交价且有该日 ETF 行情时,按成交价折算(src=est),否则取参考收盘(src=close)。
    """
    idx = conn.execute("SELECT * FROM indices WHERE id = ?", (index_id,)).fetchone()
    if not idx:
        return None
    s = Series(load_series(conn, "index", index_id), prior_day=(idx["source"] == "us_sina"))
    ref = s.ref_close(date)
    etf_s = None
    if etf_code and conn.execute("SELECT 1 FROM etfs WHERE code = ?", (etf_code,)).fetchone():
        etf_s = Series(load_series(conn, "etf", etf_code))
    est = ledger.estimate_point(s, etf_s, date, price)
    etf_close = etf_s.close_on(date) if etf_s else None
    return {
        "index_id": index_id, "index_name": idx["name"], "prior_day": s.prior_day,
        "date": ref[0] if ref else None, "close": ref[1] if ref else None,     # 参考日指数收盘
        "point": est[1] if est else None, "src": est[2] if est else None,      # 实际用于计算的点位与来源
        "etf_close": etf_close[1] if etf_close else None,
        "etf_close_date": etf_close[0] if etf_close else None,
        "etf_known": etf_s is not None,
    }


def index_detail(conn: sqlite3.Connection, index_id: str) -> dict | None:
    ctx = load_context(conn)
    idx = next((i for i in ctx["indices"] if i["id"] == index_id), None)
    if idx is None:
        return None
    s = ctx["series"][index_id]
    rows, summary = compute_pnl(conn, ctx)
    etf_codes = {e["code"] for e in ctx["etfs"] if e["index_id"] == index_id}
    trades = [r for r in rows if r["etf_code"] in etf_codes]
    return {
        "index": idx,
        "analysis": analyze(s, ctx["tiers"]),
        "tiers": ctx["tiers"],
        "dates": s.dates,
        "closes": s.closes,
        "drawdowns": [round(x, 4) for x in s.drawdowns()],
        "trades": trades,
        "position": summary["by_index"].get(index_id),
        "valuation": valuation.latest(conn).get(index_id),
        "etfs": [{**e, "latest_price": ctx["etf_latest"].get(e["code"]),
                  "position": summary["by_etf"].get(e["code"])}
                 for e in ctx["etfs"] if e["index_id"] == index_id],
    }


# ---------- 交易校验与 CSV ----------

NO_INDEX = "none"   # 表单/CSV/接口里表示"不关联指数"(黄金、债券等没有对应指数的 ETF)


def link_label(conn: sqlite3.Connection, index_id: str | None) -> str:
    if not index_id:
        return "不关联指数"
    cur = conn.execute("SELECT name FROM indices WHERE id = ?", (index_id,)).fetchone()
    return f"「{cur['name']}」" if cur else index_id


def resolve_etf(conn: sqlite3.Connection, data: dict) -> str:
    """确定交易所属的 ETF,必要时自动登记。

    - ETF 已登记:沿用它已有的关联(某个指数,或"不关联指数");如果同时传了不同的关联则报错(避免悄悄改掉历史盈亏口径)。
    - ETF 未登记:必须明确选择关联指数;没有对应指数的(如黄金)选 "none"(不关联)。自动登记并拉取行情;
      拉不到行情(代码写错或网络问题)就撤销登记并报错。etf_name 可选,缺省用代码。
    """
    code = str(data.get("etf_code", "")).strip()
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("ETF 代码应为 6 位数字,如 513100")
    given = str(data.get("index_id", "") or "").strip()
    row = conn.execute("SELECT * FROM etfs WHERE code = ?", (code,)).fetchone()
    if row:
        cur = row["index_id"] or NO_INDEX
        if given and given != cur:
            now = f"已关联{link_label(conn, row['index_id'])}" if row["index_id"] else "已登记为「不关联指数」"
            raise ValueError(f"ETF {code} {now},如需改关联请在设置页修改,否则请选择同一个关联")
        return code
    if not given:
        raise ValueError(f"ETF {code} 是新代码,请选择它关联的指数;没有对应指数的(如黄金)请选「不关联指数」")
    link = None
    if given != NO_INDEX:
        if not conn.execute("SELECT 1 FROM indices WHERE id = ?", (given,)).fetchone():
            raise ValueError("选择的关联指数不存在")
        link = given
    # 名称:你填的 > 按代码查到的基金简称 > 代码本身
    name = str(data.get("etf_name", "") or "").strip() or market.lookup_fund_name(code) or code
    conn.execute("INSERT INTO etfs(code, name, index_id) VALUES(?,?,?)", (code, name, link))
    result = market.refresh_etf(conn, code)  # 内部会 commit
    if not result["ok"]:
        conn.execute("DELETE FROM prices WHERE kind='etf' AND code=?", (code,))
        conn.execute("DELETE FROM etfs WHERE code=?", (code,))
        conn.commit()
        raise ValueError(f"未能获取 ETF {code} 的行情,请检查代码是否正确:{result['error']}")
    return code


def normalize_trade(conn: sqlite3.Connection, data: dict) -> dict:
    """校验并规范化一条交易。qty 缺省时用 amount/price 按 100 份取整。

    先校验日期、价格、数量等纯输入,最后才解析/登记 ETF,避免输入有误时留下副作用。
    """
    date = str(data.get("date", "")).strip()
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise ValueError("日期格式应为 YYYY-MM-DD") from None
    side = str(data.get("side", "buy")).strip().lower()
    if side not in ("buy", "sell"):
        raise ValueError("side 只能是 buy 或 sell")
    price = _num(data.get("price"), "价格")
    if price <= 0:
        raise ValueError("价格必须大于 0")
    qty_raw = data.get("qty")
    if qty_raw in (None, "", 0, "0"):
        amount = _num(data.get("amount"), "金额")
        qty = math.floor(amount / price / 100) * 100
    else:
        qty = _num(qty_raw, "数量")
    if qty <= 0:
        raise ValueError("数量必须大于 0(金额不足一手时无法折算)")
    fee = _num(data.get("fee", 0) or 0, "手续费")
    if fee < 0:
        raise ValueError("手续费不能为负")
    index_point = None
    if data.get("index_point") not in (None, ""):
        index_point = _num(data.get("index_point"), "指数点位")
        if index_point <= 0:
            raise ValueError("指数点位必须大于 0")
    etf_code = resolve_etf(conn, data)
    if index_point is not None and not conn.execute(
            "SELECT index_id FROM etfs WHERE code = ?", (etf_code,)).fetchone()["index_id"]:
        raise ValueError(f"ETF {etf_code} 没有关联指数,不能填写指数点位(请留空)")
    return {"etf_code": etf_code, "date": date, "side": side, "price": price,
            "qty": qty, "fee": fee, "note": str(data.get("note", "") or ""),
            "index_point": index_point}


def _num(v, label: str) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{label}不是有效数字") from None
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError(f"{label}不是有效数字")
    return f


def check_oversell(conn: sqlite3.Connection, trades: list[dict]) -> None:
    ledger.validate_trades(trades)


def list_trade_log(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """最近的交易操作记录(新的在前)。restorable=True 表示这是该交易最后一次操作且是删除,可以恢复。"""
    latest = {r["trade_id"]: r["m"] for r in conn.execute(
        "SELECT trade_id, MAX(id) AS m FROM trade_log GROUP BY trade_id")}
    alive = {r["id"] for r in conn.execute("SELECT id FROM trades")}
    names = {r["code"]: r["name"] for r in conn.execute("SELECT code, name FROM etfs")}
    out = []
    for r in conn.execute("SELECT * FROM trade_log ORDER BY id DESC LIMIT ?", (limit,)):
        data = json.loads(r["data"])
        cur = data["new"] if r["action"] == "update" else data
        out.append({
            "id": r["id"], "ts": r["ts"], "action": r["action"], "trade_id": r["trade_id"], "data": data,
            "etf_code": cur["etf_code"], "etf_name": names.get(cur["etf_code"], ""),
            "restorable": r["action"] == "delete" and latest.get(r["trade_id"]) == r["id"]
                          and r["trade_id"] not in alive,
        })
    return out


def restore_trade(conn: sqlite3.Connection, trade_id: int) -> dict:
    """从日志里恢复被删除的交易(沿用原来的 id 和全部字段)。"""
    last = conn.execute("SELECT * FROM trade_log WHERE trade_id = ? ORDER BY id DESC LIMIT 1",
                        (trade_id,)).fetchone()
    if not last:
        raise ValueError("日志里没有这笔交易的记录")
    if conn.execute("SELECT 1 FROM trades WHERE id = ?", (trade_id,)).fetchone():
        raise ValueError("这笔交易现在还在,不需要恢复")
    if last["action"] != "delete":
        raise ValueError("这笔交易最近一次操作不是删除,无法恢复")
    d = json.loads(last["data"])
    if not conn.execute("SELECT 1 FROM etfs WHERE code = ?", (d["etf_code"],)).fetchone():
        raise ValueError(f"ETF {d['etf_code']} 已被删除,请先在设置页重新添加它并关联指数,再恢复这笔交易")
    conn.execute(
        "INSERT INTO trades(id, etf_code, date, side, price, qty, fee, note, index_point) VALUES(?,?,?,?,?,?,?,?,?)",
        (trade_id, d["etf_code"], d["date"], d["side"], d["price"], d["qty"], d["fee"], d["note"],
         d["index_point"]))
    check_oversell(conn, all_trades(conn))  # 恢复后会让后面的卖出超仓时,OversellError 由调用方回滚
    return d


TRADE_COLUMNS = ["date", "etf_code", "side", "price", "qty", "fee", "note", "index_id", "index_point"]


def export_csv(conn: sqlite3.Connection) -> str:
    """导出时带上 index_id(ETF 关联的指数),这样导入到新库时未登记的 ETF 也能自动登记。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TRADE_COLUMNS)
    link = {r["code"]: (r["index_id"] or NO_INDEX) for r in conn.execute("SELECT code, index_id FROM etfs")}
    for t in all_trades(conn):
        t["index_id"] = link.get(t["etf_code"], "")
        w.writerow([("" if t[c] is None else t[c]) for c in TRADE_COLUMNS])
    return buf.getvalue()


def parse_csv(text: str) -> list[dict]:
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or not {"date", "etf_code", "price"} <= set(reader.fieldnames):
        raise ValueError("CSV 表头需包含 date, etf_code, price,可选 side, qty, amount, fee, note, index_id, etf_name"
                         "(ETF 未登记时需要 index_id,没有对应指数的填 none)")
    return [dict(r) for r in reader if any((v or "").strip() for v in r.values())]
