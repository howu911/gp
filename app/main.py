"""FastAPI 入口:REST API + 静态页面。启动:python -m app  或  uvicorn app.main:app"""
from __future__ import annotations

import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import alerts, backup, db, exits, intraday, market, notify, reports, service, valuation
from .ledger import OversellError

log = logging.getLogger("gp")
STATIC = Path(__file__).resolve().parent / "static"
_refresh_lock = threading.Lock()
_scheduler = None


def run_refresh(only: str | None = None) -> dict:
    """刷新行情 -> 记录结果 -> 检查加仓档位通知。同一时间只允许一个刷新在跑。"""
    if not _refresh_lock.acquire(blocking=False):
        return {"busy": True, "results": [], "messages": []}
    try:
        with db.session() as conn:
            results = market.refresh_all(conn, only)
            messages = notify.check_and_notify(conn)
            try:
                messages += notify.check_system(conn, results)       # 行情刷新失败 / 数据停更告警
            except Exception:  # noqa: BLE001 - 告警本身出错不能影响刷新结果
                log.exception("系统告警检查失败")
            val = valuation.refresh(conn)                            # 指数估值(失败只记日志,不算行情故障)
            messages += exits.check_all(conn)                        # 止盈阶梯 / 估值偏高提醒
            db.set_setting(conn, "last_refresh", {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "results": results,
            })
        return {"busy": False, "results": results, "messages": messages, "valuation": val}
    finally:
        _refresh_lock.release()


def _safe_backup(min_interval: float = 0) -> None:
    try:
        backup.make_backup(min_interval)
    except Exception as e:  # noqa: BLE001 - 备份失败不能影响服务
        log.exception("数据库备份失败")
        try:
            with db.session() as conn:
                notify.notify_backup_failure(conn, f"{type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001 - 连通知都失败(比如数据库本身坏了)只能留日志
            log.exception("备份失败通知也未能发出")


def _job_valuation() -> None:
    try:
        with db.session() as conn:
            valuation.refresh(conn)
            exits.check_valuation(conn)
    except Exception:  # noqa: BLE001
        log.exception("估值刷新失败")


def _job_move_alerts() -> None:
    if not (intraday.is_open(False) or intraday.is_open(True)):   # 休市时什么都不做,连数据库都不开
        return
    try:
        with db.session() as conn:
            alerts.check_moves(conn)
    except Exception:  # noqa: BLE001
        log.exception("异动检查失败")


def _job_report(kind: str) -> None:
    try:
        with db.session() as conn:
            reports.run_report(conn, kind)
    except Exception:  # noqa: BLE001
        log.exception("定时报告失败: %s", kind)


def sync_report_jobs() -> None:
    """按通知设置(时间/是否启用/仅工作日)重新注册早报和日报的定时任务;保存设置后立即生效。"""
    if not _scheduler:
        return
    from apscheduler.triggers.cron import CronTrigger
    with db.session() as conn:
        rules = notify.get_config(conn)["rules"]
    for kind in ("morning", "close"):
        job_id = f"report_{kind}"
        if _scheduler.get_job(job_id):
            _scheduler.remove_job(job_id)
        r = rules[kind]
        if r["on"]:
            hh, mm = r["time"].split(":")
            _scheduler.add_job(_job_report, CronTrigger(day_of_week="mon-fri" if r["weekdays_only"] else "*",
                                                        hour=int(hh), minute=int(mm)),
                               args=[kind], id=job_id, misfire_grace_time=1800, coalesce=True)


def _startup_valuation() -> None:
    with db.session() as conn:
        fresh = valuation.last_fetch_date(conn) == datetime.now(notify.BJT).strftime("%Y-%m-%d")
    if not fresh:
        _job_valuation()


def _start_scheduler() -> None:
    global _scheduler
    cfg = db.load_config().get("schedule", {}) or {}
    if os.environ.get("GP_NO_SCHEDULER"):
        return
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    # 每天 03:00 备份数据库(与行情刷新开关无关)
    _scheduler.add_job(_safe_backup, CronTrigger(hour=3, minute=0), id="daily_backup",
                       misfire_grace_time=6 * 3600, coalesce=True)
    if cfg.get("enabled", True):
        for key, dow in (("cn_close", "mon-fri"), ("us_close", "tue-sat")):
            hh, mm = str(cfg.get(key, "16:30" if key == "cn_close" else "07:30")).split(":")
            _scheduler.add_job(run_refresh, CronTrigger(day_of_week=dow, hour=int(hh), minute=int(mm)),
                               id=key, misfire_grace_time=3600, coalesce=True)
    # 指数估值:每天早上更新一次(早报 08:30 之前);启动时若今天还没拉过,马上补一次
    _scheduler.add_job(_job_valuation, CronTrigger(hour=8, minute=20), id="valuation",
                       misfire_grace_time=3600, coalesce=True)
    _scheduler.add_job(_startup_valuation, "date", id="valuation_boot")
    # 盘中异动检查:每分钟一次(休市时直接返回);不与行情刷新开关绑定
    _scheduler.add_job(_job_move_alerts, "interval", seconds=60, id="move_alerts", max_instances=1, coalesce=True)
    _scheduler.start()
    sync_report_jobs()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(level=logging.INFO)
    db.init_db()
    if not os.environ.get("GP_NO_BACKUP"):
        _safe_backup(min_interval=600)  # 启动时先留一份快照(10 分钟内重复启动则跳过)
    _start_scheduler()
    yield
    if _scheduler:
        _scheduler.shutdown(wait=False)


app = FastAPI(title="回撤追踪与买入盈亏", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def home():
    # app.js / style.css 带上文件修改时间作版本号,首页本身不缓存:
    # 否则浏览器会按 last-modified 启发式缓存旧的 JS,前端改了也看不到
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "style.css"):
        v = int((STATIC / name).stat().st_mtime)
        html = html.replace(f'/static/{name}"', f'/static/{name}?v={v}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def bad(msg: str, code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail=msg)


# ---------- 仪表盘 / 指数 ----------

@app.get("/api/dashboard")
def api_dashboard():
    with db.session() as conn:
        return service.dashboard(conn)


@app.get("/api/etfs/{code}/detail")
def api_etf_detail(code: str):
    """没有关联指数的 ETF 的详情页数据。"""
    with db.session() as conn:
        d = service.etf_detail(conn, code)
    if d is None:
        raise bad("ETF 不存在", 404)
    return d


@app.get("/api/quotes")
def api_quotes():
    """当日涨跌 + 实时参考回撤。行情源失败时 ok=false,不影响仪表盘其余内容。"""
    with db.session() as conn:
        return service.quotes(conn)


@app.get("/api/intraday")
def api_intraday(kind: str = "index", id: str = ""):
    """某个指数/ETF 的当日(或最近交易日)分时走势。"""
    with db.session() as conn:
        try:
            d = service.intraday_detail(conn, kind, id)
        except Exception as e:  # noqa: BLE001 - 第三方行情接口失败
            raise bad(f"分时行情获取失败:{e}", 502)
    if d is None:
        raise bad("指数或 ETF 不存在", 404)
    return d


@app.get("/api/indices/{index_id}")
def api_index_detail(index_id: str):
    with db.session() as conn:
        d = service.index_detail(conn, index_id)
    if d is None:
        raise bad("指数不存在", 404)
    return d


_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")


@app.post("/api/indices")
def api_add_index(body: dict = Body(...)):
    iid = str(body.get("id", "")).strip()
    name = str(body.get("name", "")).strip()
    source = str(body.get("source", "")).strip()
    symbol = str(body.get("symbol", "")).strip()
    if not _ID_RE.match(iid):
        raise bad("id 只能包含字母、数字、下划线,长度 1-32")
    if not name or not symbol:
        raise bad("名称和代码不能为空")
    if source not in market.INDEX_FETCHERS:
        raise bad(f"数据源应为 {', '.join(market.INDEX_FETCHERS)}")
    with db.session() as conn:
        if conn.execute("SELECT 1 FROM indices WHERE id = ?", (iid,)).fetchone():
            raise bad("该 id 已存在")
        nxt = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 AS n FROM indices").fetchone()["n"]
        conn.execute("INSERT INTO indices(id, name, source, symbol, sort) VALUES(?,?,?,?,?)",
                     (iid, name, source, symbol, nxt))
    return run_refresh(iid)


@app.put("/api/indices/{index_id}")
def api_update_index(index_id: str, body: dict = Body(...)):
    with db.session() as conn:
        cur = conn.execute("SELECT * FROM indices WHERE id = ?", (index_id,)).fetchone()
        if not cur:
            raise bad("指数不存在", 404)
        name = str(body.get("name", cur["name"])).strip() or cur["name"]
        source = str(body.get("source", cur["source"])).strip()
        symbol = str(body.get("symbol", cur["symbol"])).strip() or cur["symbol"]
        if source not in market.INDEX_FETCHERS:
            raise bad(f"数据源应为 {', '.join(market.INDEX_FETCHERS)}")
        conn.execute("UPDATE indices SET name=?, source=?, symbol=? WHERE id=?",
                     (name, source, symbol, index_id))
        if source != cur["source"] or symbol != cur["symbol"]:
            conn.execute("DELETE FROM prices WHERE kind='index' AND code=?", (index_id,))
    if source != cur["source"] or symbol != cur["symbol"]:
        return run_refresh(index_id)
    return {"ok": True}


@app.delete("/api/indices/{index_id}")
def api_delete_index(index_id: str):
    with db.session() as conn:
        used = conn.execute(
            "SELECT COUNT(*) AS n FROM trades WHERE etf_code IN (SELECT code FROM etfs WHERE index_id = ?)",
            (index_id,)).fetchone()["n"]
        if used:
            raise bad(f"该指数关联的 ETF 还有 {used} 笔交易记录,请先删除这些交易")
        conn.execute("DELETE FROM prices WHERE kind='etf' AND code IN (SELECT code FROM etfs WHERE index_id=?)",
                     (index_id,))
        conn.execute("DELETE FROM prices WHERE kind='index' AND code=?", (index_id,))
        conn.execute("DELETE FROM etfs WHERE index_id=?", (index_id,))
        conn.execute("DELETE FROM indices WHERE id=?", (index_id,))
        conn.execute("DELETE FROM settings WHERE key = ?", (f"notified_tier:{index_id}",))
    return {"ok": True}


@app.get("/api/etfs")
def api_etfs():
    with db.session() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT e.*, i.name AS index_name FROM etfs e LEFT JOIN indices i ON i.id = e.index_id ORDER BY e.code")]


def _flag(v, default: int) -> int:
    """把前端传来的开关值(true/false/1/0/"1"...)规范成 0/1;没传用默认值。"""
    if v is None:
        return default
    return 0 if v in (False, 0, "0", "false", "False", "") else 1


@app.post("/api/etfs")
def api_add_etf(body: dict = Body(...)):
    code = str(body.get("code", "")).strip()
    name = str(body.get("name", "")).strip()
    index_id = str(body.get("index_id", "")).strip()
    if not re.match(r"^\d{6}$", code):
        raise bad("ETF 代码应为 6 位数字")
    if not name:
        raise bad("名称不能为空")
    with db.session() as conn:
        if index_id == service.NO_INDEX:      # 没有对应指数的 ETF(黄金、债券等)
            index_id = None
        elif not conn.execute("SELECT 1 FROM indices WHERE id = ?", (index_id,)).fetchone():
            raise bad("关联的指数不存在;没有对应指数的 ETF 请选「不关联指数」")
        if conn.execute("SELECT 1 FROM etfs WHERE code = ?", (code,)).fetchone():
            raise bad("该 ETF 已存在")
        conn.execute("INSERT INTO etfs(code, name, index_id, show) VALUES(?,?,?,?)",
                     (code, name, index_id, _flag(body.get("show"), 1)))
    with db.session() as conn:
        return market.refresh_etf(conn, code)


@app.put("/api/etfs/{code}")
def api_update_etf(code: str, body: dict = Body(...)):
    """修改 ETF 名称、关联指数或是否显示(show)。改关联会让该 ETF 的全部历史交易按新指数重新计算指数口径盈亏;
    隐藏只影响仪表盘卡片和详情页的展示,交易记录与盈亏汇总不变。"""
    with db.session() as conn:
        cur = conn.execute("SELECT * FROM etfs WHERE code = ?", (code,)).fetchone()
        if not cur:
            raise bad("ETF 不存在", 404)
        name = str(body.get("name", cur["name"]) or "").strip() or cur["name"]
        index_id = cur["index_id"]
        if "index_id" in body:                 # "none" = 不关联指数
            want = str(body.get("index_id") or "").strip()
            if want == service.NO_INDEX:
                index_id = None
            elif conn.execute("SELECT 1 FROM indices WHERE id = ?", (want,)).fetchone():
                index_id = want
            else:
                raise bad("关联的指数不存在")
        show = _flag(body.get("show"), cur["show"])
        conn.execute("UPDATE etfs SET name=?, index_id=?, show=? WHERE code=?", (name, index_id, show, code))
    return {"ok": True}


@app.delete("/api/etfs/{code}")
def api_delete_etf(code: str):
    with db.session() as conn:
        used = conn.execute("SELECT COUNT(*) AS n FROM trades WHERE etf_code = ?", (code,)).fetchone()["n"]
        if used:
            raise bad(f"该 ETF 还有 {used} 笔交易记录,请先删除这些交易")
        conn.execute("DELETE FROM prices WHERE kind='etf' AND code=?", (code,))
        conn.execute("DELETE FROM etfs WHERE code=?", (code,))
    return {"ok": True}


# ---------- 交易 ----------

@app.get("/api/etf-info")
def api_etf_info(code: str):
    """输入 ETF 代码时的联想:已登记的返回登记信息,未登记的按代码查基金简称。"""
    code = code.strip()
    if not re.fullmatch(r"\d{6}", code):
        raise bad("ETF 代码应为 6 位数字")
    with db.session() as conn:
        row = conn.execute("SELECT * FROM etfs WHERE code = ?", (code,)).fetchone()
    if row:
        return {"code": code, "registered": True, "name": row["name"], "index_id": row["index_id"],
                "no_index": row["index_id"] is None, "name_source": "registered"}
    name = market.lookup_fund_name(code)
    return {"code": code, "registered": False, "name": name, "index_id": None,
            "name_source": "lookup" if name else None}


@app.get("/api/index-ref")
def api_index_ref(index_id: str, date: str, etf_code: str | None = None, price: str | None = None):
    """表单预填:买入点位(按 ETF 成交价折算;没有可折算的行情时取参考收盘),口径与盈亏计算一致。"""
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise bad("日期格式应为 YYYY-MM-DD") from None
    try:
        p = float(price) if price not in (None, "") else None
    except ValueError:
        p = None  # 价格还没输完整(如 "2.")时当作没填
    with db.session() as conn:
        r = service.index_reference(conn, index_id, date, etf_code, p if p and p > 0 else None)
    if r is None:
        raise bad("指数不存在", 404)
    return r


@app.get("/api/trades")
def api_trades():
    with db.session() as conn:
        rows, summary = service.compute_pnl(conn)
        names = {r["code"]: r["name"] for r in conn.execute("SELECT code, name FROM etfs")}
        idx_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM indices")}
    for r in rows:
        r["etf_name"] = names.get(r["etf_code"], "")
        r["index_name"] = idx_names.get(r.get("index_id"), "")
    rows.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    return {"trades": rows, "summary": summary}


@app.get("/api/portfolio/curve")
def api_portfolio_curve():
    with db.session() as conn:
        return service.portfolio_curve(conn)


def _insert_checked(conn, items: list[dict]) -> None:
    for it in items:
        conn.execute(
            "INSERT INTO trades(etf_code, date, side, price, qty, fee, note, index_point) VALUES(?,?,?,?,?,?,?,?)",
            (it["etf_code"], it["date"], it["side"], it["price"], it["qty"], it["fee"], it["note"],
             it["index_point"]))
    try:
        service.check_oversell(conn, service.all_trades(conn))
    except OversellError as e:
        raise bad(str(e)) from None


@app.post("/api/trades")
def api_add_trade(body: dict = Body(...)):
    with db.session() as conn:
        try:
            item = service.normalize_trade(conn, body)
        except ValueError as e:
            raise bad(str(e)) from None
        _insert_checked(conn, [item])
    return {"ok": True}


@app.put("/api/trades/{trade_id}")
def api_update_trade(trade_id: int, body: dict = Body(...)):
    with db.session() as conn:
        if not conn.execute("SELECT 1 FROM trades WHERE id = ?", (trade_id,)).fetchone():
            raise bad("交易不存在", 404)
        try:
            it = service.normalize_trade(conn, body)
        except ValueError as e:
            raise bad(str(e)) from None
        conn.execute(
            "UPDATE trades SET etf_code=?, date=?, side=?, price=?, qty=?, fee=?, note=?, index_point=? WHERE id=?",
            (it["etf_code"], it["date"], it["side"], it["price"], it["qty"], it["fee"], it["note"],
             it["index_point"], trade_id))
        try:
            service.check_oversell(conn, service.all_trades(conn))
        except OversellError as e:
            raise bad(str(e)) from None
    return {"ok": True}


@app.delete("/api/trades/{trade_id}")
def api_delete_trade(trade_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
        try:
            service.check_oversell(conn, service.all_trades(conn))
        except OversellError:
            raise bad("删除后会导致后面的卖出数量超过持仓,请先删除或修改对应的卖出记录") from None
    return {"ok": True}


@app.get("/api/trade-log")
def api_trade_log(limit: int = 50):
    """交易操作记录(只增日志):新增/修改/删除的完整内容,用来查看和恢复误删。"""
    with db.session() as conn:
        return service.list_trade_log(conn, max(1, min(limit, 500)))


@app.post("/api/trades/restore/{trade_id}")
def api_restore_trade(trade_id: int):
    with db.session() as conn:
        try:
            d = service.restore_trade(conn, trade_id)
        except OversellError as e:
            raise bad(f"恢复后会让后面的卖出超过持仓:{e}") from None
        except ValueError as e:
            raise bad(str(e)) from None
    return {"ok": True, "restored": d}


@app.get("/api/valuation")
def api_valuation():
    """每个指数最近一次估值快照(PE/PB/百分位/股息率);没有数据的指数不在其中。"""
    with db.session() as conn:
        return valuation.latest(conn)


@app.get("/api/valuation/{index_id}/history")
def api_valuation_history(index_id: str):
    with db.session() as conn:
        return valuation.history(conn, index_id)


@app.get("/api/backups")
def api_backups():
    return {"dir": str(backup.backup_dir()), "keep": backup.KEEP, "items": backup.list_backups()}


@app.post("/api/backups")
def api_make_backup():
    p = backup.make_backup()
    return {"ok": True, "name": p.name if p else None}


@app.get("/api/trades/export.csv")
def api_export():
    with db.session() as conn:
        text = service.export_csv(conn)
    return PlainTextResponse(text, media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="trades.csv"'})


@app.post("/api/trades/import")
async def api_import(request: Request):
    text = (await request.body()).decode("utf-8-sig", errors="replace")
    try:
        raw = service.parse_csv(text)
    except ValueError as e:
        raise bad(str(e)) from None
    with db.session() as conn:
        items = []
        for n, r in enumerate(raw, start=2):  # 表头是第 1 行
            try:
                items.append(service.normalize_trade(conn, r))
            except ValueError as e:
                raise bad(f"第 {n} 行:{e}") from None
        _insert_checked(conn, items)
    return {"ok": True, "imported": len(items)}


# ---------- 行情刷新 / 设置 ----------

@app.post("/api/refresh")
def api_refresh(index_id: str | None = None):
    return run_refresh(index_id)


@app.get("/api/status")
def api_status():
    with db.session() as conn:
        return {"last_refresh": db.get_setting(conn, "last_refresh"),
                "scheduler": bool(_scheduler)}


@app.get("/api/settings")
def api_settings():
    with db.session() as conn:
        return {
            "tiers": db.get_setting(conn, "tiers", []),
            "notify": db.get_setting(conn, "notify", {}),
            "indices": [dict(r) for r in conn.execute("SELECT * FROM indices ORDER BY sort, id")],
            "etfs": [dict(r) for r in conn.execute("SELECT * FROM etfs ORDER BY code")],
            "sources": list(market.INDEX_FETCHERS),
        }


@app.put("/api/settings")
def api_save_settings(body: dict = Body(...)):
    with db.session() as conn:
        if "tiers" in body:
            tiers = []
            for t in body["tiers"]:
                try:
                    dd, pct = float(t["drawdown"]), float(t["add_pct"])
                except (KeyError, TypeError, ValueError):
                    raise bad("档位需包含数字 drawdown 和 add_pct") from None
                if dd >= 0 or dd < -100:
                    raise bad("回撤档位应在 -100 到 0 之间(负数)")
                if pct < 0:
                    raise bad("加仓比例不能为负")
                tiers.append({"drawdown": dd, "add_pct": pct})
            if len({t["drawdown"] for t in tiers}) != len(tiers):
                raise bad("回撤档位不能重复")
            tiers.sort(key=lambda t: -t["drawdown"])
            db.set_setting(conn, "tiers", tiers)
        if "notify" in body:
            n = body["notify"] or {}
            kind = n.get("type", "wecom")
            if kind not in ("wecom", "feishu", "generic"):
                raise bad("通知类型应为 wecom / feishu / generic")
            webhook = str(n.get("webhook", "")).strip()
            if n.get("enabled") and not webhook.startswith(("http://", "https://")):
                raise bad("启用通知需要填写 http(s) 开头的 webhook 地址")
            db.set_setting(conn, "notify", {"enabled": bool(n.get("enabled")), "type": kind, "webhook": webhook})
    return {"ok": True}


# ---------- 通知 ----------

@app.get("/api/notify/config")
def api_notify_config():
    with db.session() as conn:
        return notify.public_config(notify.get_config(conn))


@app.put("/api/notify/config")
def api_notify_save(body: dict = Body(...)):
    try:
        with db.session() as conn:
            cfg = notify.save_config(conn, body)
    except ValueError as e:
        raise bad(str(e)) from None
    sync_report_jobs()
    return notify.public_config(cfg)


def _last_error(conn) -> str:
    row = conn.execute("SELECT error FROM notify_log WHERE status = 'failed' ORDER BY id DESC LIMIT 1").fetchone()
    return (row["error"] if row else "") or "未知错误"


@app.post("/api/notify/test")
def api_notify_test(body: dict | None = Body(None)):
    """给指定渠道(不传则给所有渠道)发一条测试消息,不受总开关和免打扰限制。"""
    cid = (body or {}).get("channel_id") or None
    with db.session() as conn:
        res = notify.deliver(conn, "test", "测试消息", "【回撤追踪】这是一条测试消息", force=True, channel_id=cid)
        err = _last_error(conn) if res["failed"] else ""
    if res["skipped"]:
        raise bad("还没有可用的渠道:请先添加渠道并保存")
    if res["failed"]:
        raise bad(f"发送失败:{err}")
    return {"ok": True, "sent": res["sent"]}


@app.post("/api/notify/preview")
def api_notify_preview(body: dict = Body(...)):
    """按当前设置生成一份报告文字,不发送。"""
    kind = body.get("kind")
    if kind not in ("morning", "close"):
        raise bad("kind 应为 morning 或 close")
    with db.session() as conn:
        return {"text": reports.build(conn, kind)}


@app.post("/api/notify/send-report")
def api_notify_send_report(body: dict = Body(...)):
    """立即发送一份报告(忽略启用开关和休市判断)。"""
    kind = body.get("kind")
    if kind not in ("morning", "close"):
        raise bad("kind 应为 morning 或 close")
    with db.session() as conn:
        res = reports.run_report(conn, kind, force=True)
        err = _last_error(conn) if res.get("failed") else ""
    if res.get("skipped"):
        raise bad("没有可用的渠道:请先添加渠道并保存")
    if res.get("failed"):
        raise bad(f"发送失败:{err}")
    return {"ok": True, "sent": res["sent"], "text": res["text"]}


@app.get("/api/notify/log")
def api_notify_log(limit: int = 50):
    with db.session() as conn:
        return notify.list_log(conn, max(1, min(limit, 300)))


@app.post("/api/notify/log/{log_id}/resend")
def api_notify_resend(log_id: int):
    try:
        with db.session() as conn:
            notify.resend(conn, log_id)
    except ValueError as e:
        raise bad(str(e)) from None
    return {"ok": True}
