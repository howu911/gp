"""当日涨跌与分时走势(腾讯行情,非官方接口)。

只用 httpx + json,不依赖 pandas,内存开销可忽略。数据都是"按需拉取 + 内存缓存":
  - 批量报价:qt.gtimg.cn 一次请求取回所有品种(现价、昨收、涨跌幅、时间)
  - 分时:web.ifzq.gtimg.cn,A 股指数/ETF 与美股指数各一个接口,每个品种约 12KB
接口随时可能变动:任何失败都返回上一份缓存(标记 stale),没有缓存才抛异常,由调用方降级显示。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import market

log = logging.getLogger("gp.intraday")

QUOTE_URL = "https://qt.gtimg.cn/q={codes}"
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={code}"
US_MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/UsMinute/query?code={code}"
HEADERS = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = 5.0
BJT = timezone(timedelta(hours=8))

TTL_OPEN_QUOTE, TTL_OPEN_MINUTE, TTL_CLOSED = 15, 30, 600   # 秒:盘中短缓存,收盘后长缓存

_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


# ---------- 代码映射 ----------
def index_codes(source: str, symbol: str) -> dict | None:
    """本项目的指数配置 -> 腾讯代码。zh_sina 的 sh000300 原样可用;us_sina 的 .NDX -> usNDX / us.NDX。"""
    if source == "zh_sina":
        return {"quote": symbol, "minute": symbol, "us": False}
    if source == "us_sina":
        name = symbol.lstrip(".").upper()
        return {"quote": "us" + name, "minute": "us." + name, "us": True}
    return None


def etf_codes(code: str) -> dict:
    sym = market.etf_sina_symbol(code)
    return {"quote": sym, "minute": sym, "us": False}


# ---------- 交易时段(用于决定缓存多久、前端是否自动刷新) ----------
def is_open(us: bool, now: datetime | None = None) -> bool:
    """粗略判断是否在交易时段(含集合竞价前后各留余量)。美股按北京时间 21:15~次日 05:15,覆盖夏令时/冬令时。"""
    now = (now or datetime.now(BJT)).astimezone(BJT)
    m = now.hour * 60 + now.minute
    wd = now.weekday()  # 0=周一
    if not us:
        return wd < 5 and 9 * 60 + 15 <= m <= 15 * 60 + 35
    if m >= 21 * 60 + 15:
        return wd < 5          # 周一~周五晚上
    if m <= 5 * 60 + 15:
        return 1 <= wd <= 5    # 周二~周六凌晨(属于前一天的美股交易日)
    return False


# ---------- 请求与缓存 ----------
def _get(url: str) -> bytes:
    r = httpx.get(url, headers=HEADERS, timeout=TIMEOUT, follow_redirects=True)
    r.raise_for_status()
    return r.content


def _cached(key: str, ttl: float, loader):
    """返回 (值, 是否过期数据)。加锁避免多个请求同时打上游;上游失败时回退到旧缓存。"""
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1], False
        try:
            val = loader()
        except Exception as e:  # noqa: BLE001 - 第三方接口任何异常都按失败处理
            log.warning("行情接口失败 %s: %s", key, e)
            if hit:
                return hit[1], True
            raise
        _cache[key] = (now, val)
        return val, False


# ---------- 报价 ----------
_LINE = re.compile(r'v_(\w+)="(.*)"')


def _fmt_time(s: str) -> str:
    """'20261127161409' 或 '2026-11-27 14:15:59' -> '2026-11-27 16:14'"""
    s = s.strip()
    if re.fullmatch(r"\d{14}", s):
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}"
    return s[:16]


def _norm_quote(f: list[str]) -> dict | None:
    """字段:1 名称 3 现价 4 昨收 30 时间。涨跌幅自己算,避免依赖接口的字段位置。"""
    try:
        price, prev = float(f[3]), float(f[4])
    except (IndexError, ValueError):
        return None
    if price <= 0:
        return None
    t = _fmt_time(f[30]) if len(f) > 30 else ""
    return {"name": f[1], "price": price, "prev_close": prev or None,
            "change": price - prev if prev else None,
            "pct": (price / prev - 1) * 100 if prev else None,
            "time": t, "date": t[:10]}


def parse_quotes(text: str) -> dict[str, dict]:
    out = {}
    for line in text.split(";"):
        m = _LINE.search(line.strip())
        if not m:
            continue
        q = _norm_quote(m.group(2).split("~"))
        if q:
            out[m.group(1)] = q
    return out


def get_quotes(codes: list[str]) -> tuple[dict[str, dict], bool]:
    """批量报价 -> ({腾讯代码: 报价}, 是否为过期缓存)。"""
    codes = sorted(set(codes))
    if not codes:
        return {}, False
    ttl = TTL_OPEN_QUOTE if any(is_open(c.startswith("us")) for c in codes) else TTL_CLOSED
    return _cached("q:" + ",".join(codes), ttl,
                   lambda: parse_quotes(_get(QUOTE_URL.format(codes=",".join(codes))).decode("gbk", "ignore")))


# ---------- 分时 ----------
def parse_minute(raw: bytes | str, code: str, us: bool) -> dict:
    j = json.loads(raw)
    d = (j.get("data") or {}).get(code)
    if not d:
        raise ValueError("行情接口没有该品种的分时数据")
    body = d.get("data") or {}
    date = str(body.get("date") or "")
    date = f"{date[0:4]}-{date[4:6]}-{date[6:8]}" if len(date) == 8 else date
    qt = ((d.get("qt") or {}).get(code)) or []
    q = _norm_quote(qt) if qt else None

    points, last_cum = [], 0.0
    for line in body.get("data") or []:
        p = line.split()
        if len(p) < 2:
            continue
        price = float(p[1])
        cum = float(p[2]) if len(p) > 2 else 0.0          # 接口给的是当日累计成交量,这里换算成每分钟成交量
        vol = max(cum - last_cum, 0.0) if points else 0.0  # 首个点含集合竞价/开盘累计,不画柱子
        last_cum = max(cum, last_cum)
        points.append([f"{p[0][:2]}:{p[0][2:]}", price, vol])
    if not points:
        raise ValueError("分时数据为空")
    prev = q["prev_close"] if q else None
    last = points[-1][1]
    return {"name": q["name"] if q else code, "date": date, "prev_close": prev, "last": last,
            "change": last - prev if prev else None, "pct": (last / prev - 1) * 100 if prev else None,
            "points": points}


def get_minute(minute_code: str, us: bool) -> tuple[dict, bool]:
    url = (US_MINUTE_URL if us else MINUTE_URL).format(code=minute_code)
    ttl = TTL_OPEN_MINUTE if is_open(us) else TTL_CLOSED
    data, stale = _cached("m:" + minute_code, ttl, lambda: parse_minute(_get(url), minute_code, us))
    return {**data, "open": is_open(us), "us": us}, stale
