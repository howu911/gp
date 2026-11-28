"""通知:渠道(企业微信 / 飞书 / 通用 webhook)、发送记录、免打扰,以及日线加仓档位提醒。

盘中涨跌异动见 alerts.py,早报/收盘日报见 reports.py。它们都通过 deliver() 发送,统一处理总开关、
免打扰、多渠道、失败重试和发送记录。

配置存在 settings 表的 notify_v2;还没保存过 v2 时,由旧的 notify(单个 webhook)自动派生出一个渠道,
所以升级前的设置继续有效。
档位提醒的状态存在 notified_tier:<指数id>,记录上次已通知的档位回撤值:
回撤收窄到未触发任何档位时重置,下次再跌破才会再次通知。
"""
from __future__ import annotations

import copy
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import httpx

from . import db
from .drawdown import Series, analyze

log = logging.getLogger("gp.notify")
BJT = timezone(timedelta(hours=8))
CHANNEL_TYPES = ("wecom", "feishu", "generic")
LOG_KEEP = 300

DEFAULTS: dict = {
    "enabled": True,                                   # 总开关;没有任何渠道时什么都不会发
    "quiet": {"on": True, "start": "23:00", "end": "07:00", "us_override": True},   # 免打扰;美股夜间异动可穿透
    "channels": [],                                    # {id, name, type, webhook, enabled}
    "rules": {
        "tier": {"on": True},                          # 日线收盘后触发更深一档
        "move": {"on": True, "index_pct": 2.0, "etf_pct": 3.0, "step": 1.0, "direction": "both"},   # 分时涨跌幅异动
        "morning": {"on": True, "time": "08:30", "weekdays_only": True,
                    "sections": {"overnight": True, "drawdown": True, "watch": True, "holdings": True}},
        "close": {"on": True, "time": "16:40", "weekdays_only": True,
                  "sections": {"moves": True, "day_pnl": True, "drawdown": True, "holdings": True}},
        "system": {"on": True, "stale_days": 7},       # 行情刷新失败 / 数据停更
        "backup": {"on": True},                        # 数据库自动备份失败
        # 止盈:ETF 持仓收益率到达阶梯时提醒;sell_pct = 该阶梯卖出量占「累计买入份数」的百分比(各阶梯累加,剩余是底仓)
        "takeprofit": {"on": True, "steps": [{"pct": 15.0, "sell_pct": 20.0}, {"pct": 30.0, "sell_pct": 30.0},
                                             {"pct": 50.0, "sell_pct": 30.0}]},
        # 估值偏高:指数 PE 历史百分位超过这些线时提醒(默认只提醒你持有 ETF 的指数)
        "valuation": {"on": True, "levels": [70.0, 85.0], "held_only": True},
    },
}


# ---------- 渠道发送 ----------
def build_payload(kind: str, text: str) -> dict:
    if kind == "feishu":
        return {"msg_type": "text", "content": {"text": text}}
    if kind == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    return {"text": text}


def send(cfg: dict, text: str) -> None:
    resp = httpx.post(cfg["webhook"], json=build_payload(cfg.get("type", "wecom"), text), timeout=10)
    resp.raise_for_status()


# ---------- 配置 ----------
def default_config() -> dict:
    return copy.deepcopy(DEFAULTS)


def _merge(base: dict, over: dict | None) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if k == "channels":
            out[k] = copy.deepcopy(v or [])
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def get_config(conn: sqlite3.Connection) -> dict:
    stored = db.get_setting(conn, "notify_v2")
    if stored is not None:
        return _merge(DEFAULTS, stored)
    cfg = default_config()                              # 兼容升级前的单 webhook 设置
    legacy = db.get_setting(conn, "notify", {}) or {}
    cfg["enabled"] = bool(legacy.get("enabled"))
    if legacy.get("webhook"):
        cfg["channels"] = [{"id": "default", "name": "默认渠道", "type": legacy.get("type", "wecom"),
                            "webhook": legacy["webhook"], "enabled": True}]
    return cfg


def mask_webhook(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    return u[:26] + "…" + u[-4:] if len(u) > 36 else u[:10] + "…"


def public_config(cfg: dict) -> dict:
    """给前端:webhook 打码,只告知是否已设置。"""
    out = copy.deepcopy(cfg)
    for c in out["channels"]:
        c["webhook_masked"] = mask_webhook(c.get("webhook", ""))
        c["webhook_set"] = bool(c.get("webhook"))
        c.pop("webhook", None)
    return out


_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _time(v, label: str) -> str:
    v = str(v or "").strip()
    if not _TIME.match(v):
        raise ValueError(f"{label}应为 HH:MM 格式,如 08:30")
    return v


def _num(v, label: str, lo: float, hi: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{label}不是有效数字") from None
    if not (lo <= f <= hi):
        raise ValueError(f"{label}应在 {lo:g} 到 {hi:g} 之间")
    return f


def normalize_config(body: dict, old: dict) -> dict:
    """校验并规范化前端提交的配置。渠道 webhook 留空表示沿用该渠道原来的地址(前端拿到的是打码值)。"""
    cfg = default_config()
    cfg["enabled"] = bool(body.get("enabled", old["enabled"]))
    q = body.get("quiet") or {}
    cfg["quiet"] = {"on": bool(q.get("on", old["quiet"]["on"])),
                    "start": _time(q.get("start", old["quiet"]["start"]), "免打扰开始时间"),
                    "end": _time(q.get("end", old["quiet"]["end"]), "免打扰结束时间"),
                    "us_override": bool(q.get("us_override", old["quiet"]["us_override"]))}

    old_hooks = {c["id"]: c.get("webhook", "") for c in old.get("channels", [])}
    channels, ids = [], set()
    for i, c in enumerate(body.get("channels", old["channels"]) or [], 1):
        kind = str(c.get("type", "wecom"))
        if kind not in CHANNEL_TYPES:
            raise ValueError("渠道类型应为 wecom / feishu / generic")
        cid = str(c.get("id") or "") or uuid.uuid4().hex[:8]
        if cid in ids:
            raise ValueError("渠道 id 重复")
        ids.add(cid)
        name = str(c.get("name") or "").strip()[:30] or f"渠道{i}"
        hook = str(c.get("webhook") or "").strip() or old_hooks.get(cid, "")
        enabled = bool(c.get("enabled", True))
        if hook and not hook.startswith(("http://", "https://")):
            raise ValueError(f"渠道「{name}」的 webhook 地址应以 http:// 或 https:// 开头")
        if enabled and not hook:
            raise ValueError(f"渠道「{name}」启用时需要填写 webhook 地址")
        channels.append({"id": cid, "name": name, "type": kind, "webhook": hook, "enabled": enabled})
    cfg["channels"] = channels

    r, o = body.get("rules") or {}, old["rules"]
    tier = r.get("tier") or {}
    cfg["rules"]["tier"] = {"on": bool(tier.get("on", o["tier"]["on"]))}
    mv = r.get("move") or {}
    direction = str(mv.get("direction", o["move"]["direction"]))
    if direction not in ("both", "up", "down"):
        raise ValueError("异动方向应为 both / up / down")
    cfg["rules"]["move"] = {
        "on": bool(mv.get("on", o["move"]["on"])), "direction": direction,
        "index_pct": _num(mv.get("index_pct", o["move"]["index_pct"]), "指数异动阈值", 0.1, 50),
        "etf_pct": _num(mv.get("etf_pct", o["move"]["etf_pct"]), "ETF 异动阈值", 0.1, 50),
        "step": _num(mv.get("step", o["move"]["step"]), "阶梯步长", 0.1, 20)}
    for kind, label in (("morning", "早报"), ("close", "日报")):
        s, so = r.get(kind) or {}, o[kind]
        secs = s.get("sections") or {}
        cfg["rules"][kind] = {
            "on": bool(s.get("on", so["on"])), "time": _time(s.get("time", so["time"]), f"{label}时间"),
            "weekdays_only": bool(s.get("weekdays_only", so["weekdays_only"])),
            "sections": {k: bool(secs.get(k, so["sections"][k])) for k in so["sections"]}}
    sy = r.get("system") or {}
    cfg["rules"]["system"] = {"on": bool(sy.get("on", o["system"]["on"])),
                              "stale_days": int(_num(sy.get("stale_days", o["system"]["stale_days"]), "停更天数", 1, 60))}
    bk = r.get("backup") or {}
    cfg["rules"]["backup"] = {"on": bool(bk.get("on", o["backup"]["on"]))}
    tp = r.get("takeprofit") or {}
    steps = []
    for i, st in enumerate(tp.get("steps", o["takeprofit"]["steps"]), 1):
        steps.append({"pct": _num((st or {}).get("pct"), f"止盈第 {i} 档收益率", 1, 1000),
                      "sell_pct": _num((st or {}).get("sell_pct"), f"止盈第 {i} 档卖出比例", 1, 100)})
    steps.sort(key=lambda x: x["pct"])
    if not 1 <= len(steps) <= 8:
        raise ValueError("止盈阶梯应有 1~8 档")
    if len({x["pct"] for x in steps}) != len(steps):
        raise ValueError("止盈阶梯的收益率不能重复")
    if sum(x["sell_pct"] for x in steps) > 100 + 1e-9:
        raise ValueError("止盈各档卖出比例合计不能超过 100%(剩余部分作为底仓)")
    cfg["rules"]["takeprofit"] = {"on": bool(tp.get("on", o["takeprofit"]["on"])), "steps": steps}
    vl = r.get("valuation") or {}
    levels = sorted({_num(x, "估值提醒线", 1, 99) for x in vl.get("levels", o["valuation"]["levels"])})
    if not 1 <= len(levels) <= 5:
        raise ValueError("估值提醒线应有 1~5 条(1~99 之间的百分位)")
    cfg["rules"]["valuation"] = {"on": bool(vl.get("on", o["valuation"]["on"])), "levels": levels,
                                 "held_only": bool(vl.get("held_only", o["valuation"]["held_only"]))}
    return cfg


def save_config(conn: sqlite3.Connection, body: dict) -> dict:
    cfg = normalize_config(body, get_config(conn))
    db.set_setting(conn, "notify_v2", cfg)
    return cfg


# ---------- 免打扰 / 发送 / 记录 ----------
def in_quiet(quiet: dict, now: datetime | None = None) -> bool:
    if not quiet.get("on"):
        return False
    now = (now or datetime.now(BJT)).astimezone(BJT)
    cur = now.strftime("%H:%M")
    s, e = quiet["start"], quiet["end"]
    return (s <= cur < e) if s <= e else (cur >= s or cur < e)       # 跨午夜,如 23:00-07:00


def _log(conn: sqlite3.Connection, kind: str, title: str, text: str, ch: dict | None, status: str, error: str | None):
    conn.execute(
        "INSERT INTO notify_log(ts, kind, title, text, channel_id, channel_name, status, error) VALUES(?,?,?,?,?,?,?,?)",
        (datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"), kind, title, text,
         ch["id"] if ch else "", ch["name"] if ch else "", status, error))
    conn.execute("DELETE FROM notify_log WHERE id <= (SELECT MAX(id) FROM notify_log) - ?", (LOG_KEEP,))


def deliver(conn: sqlite3.Connection, kind: str, title: str, text: str, *, quiet_override: bool = False,
            force: bool = False, channel_id: str | None = None, sender=None, now: datetime | None = None) -> dict:
    """发给所有启用的渠道。返回 {sent, failed, skipped}:skipped 非空表示没有尝试发送(总开关/无渠道/免打扰)。

    force=True(测试、手动发送、重发):忽略总开关、免打扰和渠道的启用状态。失败会立刻重试一次,每次结果都写入发送记录。
    """
    sender = sender or send           # 调用时才取 send,方便测试替换
    cfg = get_config(conn)
    res = {"sent": 0, "failed": 0, "skipped": None}
    if not force and not cfg["enabled"]:
        res["skipped"] = "总开关关闭"
        return res
    chans = [c for c in cfg["channels"] if c.get("webhook") and (channel_id is None or c["id"] == channel_id)
             and (force or c.get("enabled", True))]
    if not chans:
        res["skipped"] = "没有可用渠道"
        return res
    if not force and not quiet_override and in_quiet(cfg["quiet"], now):
        _log(conn, kind, title, text, None, "skipped", "免打扰时段,未发送")
        res["skipped"] = "免打扰"
        return res
    for c in chans:
        err = None
        for _attempt in (1, 2):
            try:
                sender({"type": c["type"], "webhook": c["webhook"]}, text)
                err = None
                break
            except Exception as e:  # noqa: BLE001 - webhook 任何失败都按发送失败处理
                err = str(e)[:200] or e.__class__.__name__
        _log(conn, kind, title, text, c, "ok" if err is None else "failed", err)
        res["sent" if err is None else "failed"] += 1
        if err:
            log.warning("通知发送失败 %s: %s", c["name"], err)
    return res


def list_log(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM notify_log ORDER BY id DESC LIMIT ?", (limit,))]


def resend(conn: sqlite3.Connection, log_id: int, sender=None) -> dict:
    row = conn.execute("SELECT * FROM notify_log WHERE id = ?", (log_id,)).fetchone()
    if not row:
        raise ValueError("记录不存在")
    if not row["channel_id"]:
        raise ValueError("这条记录没有发出过(免打扰),不能重发")
    cfg = get_config(conn)
    if not any(c["id"] == row["channel_id"] for c in cfg["channels"]):
        raise ValueError("原渠道已被删除")
    res = deliver(conn, row["kind"], row["title"], row["text"], force=True, channel_id=row["channel_id"], sender=sender)
    if res["failed"]:
        raise ValueError("重发失败,详情见发送记录")
    return res


# ---------- 日线加仓档位提醒 ----------
def check_and_notify(conn: sqlite3.Connection, sender=None) -> list[str]:
    """检查所有指数的档位变化,返回本次产生的提醒文本。

    没有发送出去(总开关关闭、没有渠道、规则关闭)时也会记录当前档位,这样之后开启通知不会一次性推送所有已触发的档位;
    只有"尝试发送但所有渠道都失败"才不记录,下次刷新再试。档位提醒不受免打扰限制(每天只在收盘后触发一两次)。
    """
    tiers = db.get_setting(conn, "tiers", []) or []
    rule_on = get_config(conn)["rules"]["tier"]["on"]
    messages: list[str] = []
    from .market import load_series

    for idx in conn.execute("SELECT * FROM indices ORDER BY sort, id").fetchall():
        a = analyze(Series(load_series(conn, "index", idx["id"])), tiers)
        if not a:
            continue
        key = f"notified_tier:{idx['id']}"
        prev = db.get_setting(conn, key)  # 上次已通知的档位 drawdown 值,None 表示没有
        tier = a["tier"]
        if tier is None:
            if prev is not None:
                db.set_setting(conn, key, None)
            continue
        if prev is not None and tier["drawdown"] >= prev:
            continue  # 没有触发更深的档位
        text = (
            f"【加仓提醒】{idx['name']} 距历史高点回撤 {a['drawdown']:.2f}%,"
            f"触发 {tier['drawdown']}% 档,建议加仓比例 {tier['add_pct']}%。"
            f"(最新 {a['last_close']:.2f},高点 {a['ath_close']:.2f} @ {a['ath_date']},数据日期 {a['last_date']})"
        )
        messages.append(text)
        if rule_on:
            res = deliver(conn, "tier", f"加仓提醒 {idx['name']}", text, quiet_override=True, sender=sender)
            if res["failed"] and not res["sent"]:
                continue  # 没发出去就不记录,下次刷新再试
        db.set_setting(conn, key, tier["drawdown"])
    return messages


# ---------- 系统告警:行情刷新失败 / 数据停更 ----------
def _once_today(conn: sqlite3.Connection, key: str, today: str) -> bool:
    """同一件事一天只提醒一次;返回 True 表示今天还没提醒过(并记下)。"""
    k = f"alert:{today}:{key}"
    if db.get_setting(conn, k) is not None:
        return False
    db.set_setting(conn, k, 1)
    return True


def check_system(conn: sqlite3.Connection, results: list[dict], sender=None, today: str | None = None) -> list[str]:
    cfg = get_config(conn)["rules"]["system"]
    if not cfg["on"]:
        return []
    today = today or datetime.now(BJT).strftime("%Y-%m-%d")
    msgs: list[str] = []
    failed = [r for r in results if not r.get("ok")]
    if failed and _once_today(conn, "refresh_fail", today):
        lines = [f"{r.get('code')}: {str(r.get('error', ''))[:80]}" for r in failed[:8]]
        msgs.append(f"【行情异常】{len(failed)} 项行情刷新失败(显示的是缓存数据):\n" + "\n".join(lines))
    limit = (datetime.fromisoformat(today) - timedelta(days=cfg["stale_days"])).strftime("%Y-%m-%d")
    stale = []
    for idx in conn.execute("SELECT id, name FROM indices ORDER BY sort, id"):
        last = conn.execute("SELECT MAX(date) AS d FROM prices WHERE kind='index' AND code=?", (idx["id"],)).fetchone()["d"]
        if last and last < limit and _once_today(conn, f"stale:{idx['id']}", today):
            stale.append(f"{idx['name']}(最新数据 {last})")
    if stale:
        msgs.append(f"【数据停更】以下指数超过 {cfg['stale_days']} 天没有新数据:" + "、".join(stale))
    for m in msgs:
        deliver(conn, "system", m.split("】")[0].lstrip("【"), m, quiet_override=True, sender=sender)
    return msgs


def notify_backup_failure(conn: sqlite3.Connection, error: str, sender=None, today: str | None = None) -> bool:
    """数据库备份失败时提醒(每天最多一条,不受免打扰限制)。返回是否真的发出了消息。"""
    if not get_config(conn)["rules"]["backup"]["on"]:
        return False
    today = today or datetime.now(BJT).strftime("%Y-%m-%d")
    if not _once_today(conn, "backup_fail", today):
        return False
    text = (f"【备份失败】数据库自动备份失败:{str(error)[:150]}\n"
            "请检查磁盘空间和 data/backups 目录权限;在此之前数据没有新的备份。")
    res = deliver(conn, "system", "备份失败", text, quiet_override=True, sender=sender)
    return bool(res["sent"])
