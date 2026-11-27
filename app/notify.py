"""加仓档位通知:新触发更深一档时推送一次(企业微信 / 飞书 / 通用 JSON)。

状态存在 settings 表的 notified_tier:<指数id> 里,记录上次已通知的档位回撤值。
回撤收窄到未触发任何档位时重置,下次再跌破才会再次通知。
"""
from __future__ import annotations

import logging
import sqlite3

import httpx

from . import db
from .drawdown import Series, analyze

log = logging.getLogger("gp.notify")


def build_payload(kind: str, text: str) -> dict:
    if kind == "feishu":
        return {"msg_type": "text", "content": {"text": text}}
    if kind == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    return {"text": text}


def send(cfg: dict, text: str) -> None:
    resp = httpx.post(cfg["webhook"], json=build_payload(cfg.get("type", "wecom"), text), timeout=10)
    resp.raise_for_status()


def check_and_notify(conn: sqlite3.Connection, sender=None) -> list[str]:
    """检查所有指数的档位变化,返回本次发出的消息列表。

    通知关闭时也会记录当前档位(不发送),这样之后开启通知不会一次性推送所有已触发的档位。
    """
    sender = sender or send
    cfg = db.get_setting(conn, "notify", {}) or {}
    tiers = db.get_setting(conn, "tiers", []) or []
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
        if cfg.get("enabled") and cfg.get("webhook"):
            try:
                sender(cfg, text)
            except Exception:  # noqa: BLE001
                log.exception("通知发送失败")
                continue  # 没发出去就不记录,下次刷新再试
        db.set_setting(conn, key, tier["drawdown"])
    return messages
