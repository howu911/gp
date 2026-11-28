"""盘中涨跌幅异动提醒。

每分钟由调度器调用一次(只在交易时段有实际工作):一次批量取回所有指数/ETF 的实时报价,
按"阈值 + 阶梯"判断:指数默认 ±2%、ETF 默认 ±3%,之后每多 1% 再提醒一次;同一标的、同一方向、同一级别每个交易日只提醒一次。

防误报:
- 过期缓存(行情源暂时不可用)不当作新行情;
- 只有报价的时间戳发生了变化才算"行情在走"(收盘后/休市时报价不动,不会重复提醒;服务刚启动的第一次只记录基准);
- 价格为 0 或涨跌幅超过 ±30% 视为脏数据,直接忽略。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

from . import db, intraday, notify

log = logging.getLogger("gp.alerts")
MAX_SANE_PCT = 30.0
_last_seen: dict[str, str] = {}      # 腾讯代码 -> 上次看到的报价时间戳


def _targets(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for i in conn.execute("SELECT * FROM indices ORDER BY sort, id"):
        m = intraday.index_codes(i["source"], i["symbol"])
        if m:
            out.append({"code": m["quote"], "us": m["us"], "is_index": True, "label": i["name"], "tag": ""})
    for e in conn.execute("SELECT * FROM etfs WHERE show = 1 ORDER BY code"):
        m = intraday.etf_codes(e["code"])
        out.append({"code": m["quote"], "us": False, "is_index": False, "label": e["name"], "tag": f" {e['code']}"})
    return out


def check_moves(conn: sqlite3.Connection, sender=None, now: datetime | None = None) -> list[str]:
    """检查一轮,返回本轮产生的提醒文本。"""
    cfg = notify.get_config(conn)
    rule = cfg["rules"]["move"]
    if not cfg["enabled"] or not rule["on"]:
        return []
    targets = [t for t in _targets(conn) if intraday.is_open(t["us"], now)]
    if not targets:
        return []
    try:
        quotes, stale = intraday.get_quotes([t["code"] for t in targets])
    except Exception as e:  # noqa: BLE001 - 行情源失败,下一分钟再试
        log.warning("异动检查取行情失败: %s", e)
        return []
    if stale:
        return []

    sent: list[str] = []
    for t in targets:
        q = quotes.get(t["code"])
        if not q or q.get("pct") is None or q["price"] <= 0 or abs(q["pct"]) > MAX_SANE_PCT:
            continue
        seen, _last_seen[t["code"]] = _last_seen.get(t["code"]), q["time"]
        if seen is None or seen == q["time"]:
            continue                                                  # 第一次只记基准;报价没动不算新行情
        pct = q["pct"]
        if (rule["direction"] == "down" and pct > 0) or (rule["direction"] == "up" and pct < 0):
            continue
        thr = rule["index_pct"] if t["is_index"] else rule["etf_pct"]
        if abs(pct) < thr:
            continue
        level = int((abs(pct) - thr) // rule["step"] + 1e-9)          # 0 = 刚到阈值,1 = 再多一个步长 ...
        direction = "up" if pct > 0 else "dn"
        key = f"alert:{q['date']}:{t['code']}:{direction}"
        if level <= db.get_setting(conn, key, -1):
            continue                                                  # 这一级今天已经提醒过
        crossed = thr + level * rule["step"]
        text = (f"【异动】{t['label']}{t['tag']} 今日 {pct:+.2f}%\n"
                f"现价 {q['price']:,.3f}  昨收 {q['prev_close']:,.3f}  涨跌 {q['change']:+,.3f}\n"
                f"已超过 ±{crossed:g}% 档{'(美股,北京时间夜间)' if t['us'] else ''}  {q['time']}")
        res = notify.deliver(conn, "move", f"异动 {t['label']}", text, sender=sender, now=now,
                             quiet_override=t["us"] and cfg["quiet"]["us_override"])
        if res["failed"] and not res["sent"]:
            continue                                                  # 全部渠道失败:不记状态,下一分钟重试
        db.set_setting(conn, key, level)                              # 其余情况(含免打扰跳过)都记下,避免事后补发过时消息
        sent.append(text)
    _cleanup(conn, now)
    return sent


def _cleanup(conn: sqlite3.Connection, now: datetime | None) -> None:
    """去重状态只需要保留最近几天。"""
    cutoff = ((now or datetime.now(notify.BJT)) - timedelta(days=3)).strftime("%Y-%m-%d")
    conn.execute("DELETE FROM settings WHERE key LIKE 'alert:%' AND key < ?", (f"alert:{cutoff}",))
