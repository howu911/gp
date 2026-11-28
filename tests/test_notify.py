from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import alerts, db, intraday, market, notify, reports
from app.main import app
from tests.test_api import idx_rows
from tests.test_intraday import quote_text

BJT = notify.BJT
HOOK = "http://x.test/hook"


@pytest.fixture(autouse=True)
def clean():
    intraday._cache.clear()
    alerts._last_seen.clear()
    yield
    intraday._cache.clear()
    alerts._last_seen.clear()


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("GP_DB", str(tmp_path / "t.db"))
    monkeypatch.setitem(market.INDEX_FETCHERS, "zh_sina", lambda symbol: idx_rows())
    monkeypatch.setitem(market.INDEX_FETCHERS, "us_sina", lambda symbol: idx_rows())
    monkeypatch.setattr(market, "fetch_etf", lambda code, start=None: [("2024-01-04", 2.0)])
    monkeypatch.setattr(market, "lookup_fund_name", lambda code: None)
    with TestClient(app) as c:
        c.post("/api/refresh")
        yield c


@pytest.fixture()
def sent(monkeypatch):
    box = []
    monkeypatch.setattr(notify, "send", lambda cfg, text: box.append((cfg["webhook"], text)))
    return box


def put_cfg(client, **kw):
    body = {"enabled": True, "channels": [{"name": "测试群", "type": "generic", "webhook": HOOK, "enabled": True}],
            "rules": {"system": {"on": False}}}
    body.update(kw)
    r = client.put("/api/notify/config", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def session():
    return db.session()


# ---------- 配置 ----------
def test_defaults_and_legacy_migration(client, sent):
    cfg = client.get("/api/notify/config").json()
    assert cfg["enabled"] is False and cfg["channels"] == []                   # 升级前通知是关的,默认不发
    assert cfg["rules"]["move"]["index_pct"] == 2.0 and cfg["rules"]["morning"]["time"] == "08:30"
    assert cfg["rules"]["close"]["time"] == "16:40" and cfg["quiet"]["start"] == "23:00"
    # 旧版单 webhook 设置自动变成一个渠道,继续有效
    client.put("/api/settings", json={"notify": {"enabled": True, "type": "wecom", "webhook": HOOK}})
    cfg = client.get("/api/notify/config").json()
    assert cfg["enabled"] and len(cfg["channels"]) == 1 and cfg["channels"][0]["type"] == "wecom"
    with session() as conn:
        assert notify.deliver(conn, "test", "t", "hello")["sent"] == 1
    assert sent == [(HOOK, "hello")]


def test_save_config_validates_and_masks_webhook(client):
    cfg = put_cfg(client)
    ch = cfg["channels"][0]
    assert "webhook" not in ch and ch["webhook_set"] and ch["webhook_masked"] and ch["id"]    # 不回传明文
    bad = lambda **kw: client.put("/api/notify/config", json=kw).status_code                  # noqa: E731
    assert bad(quiet={"start": "25:00"}) == 400
    assert bad(rules={"morning": {"time": "8:30"}}) == 400
    assert bad(rules={"move": {"direction": "sideways"}}) == 400
    assert bad(rules={"move": {"index_pct": 0}}) == 400
    assert bad(channels=[{"name": "x", "type": "sms", "webhook": HOOK}]) == 400
    assert bad(channels=[{"name": "x", "type": "wecom", "webhook": "ftp://a", "enabled": True}]) == 400
    assert bad(channels=[{"name": "x", "type": "wecom", "webhook": "", "enabled": True}]) == 400   # 启用必须有地址
    # 留空 webhook = 沿用原地址(前端拿到的是打码值,保存时不会把它覆盖掉)
    cfg = client.put("/api/notify/config", json={"channels": [{"id": ch["id"], "name": "改名", "type": "generic", "webhook": "", "enabled": True}]}).json()
    assert cfg["channels"][0]["name"] == "改名" and cfg["channels"][0]["webhook_set"]
    with session() as conn:
        assert notify.get_config(conn)["channels"][0]["webhook"] == HOOK


# ---------- 发送 ----------
def test_deliver_switches_quiet_hours_retry_and_log(client, sent):
    put_cfg(client)
    night = datetime(2026, 11, 27, 23, 30, tzinfo=BJT)
    day = datetime(2026, 11, 27, 10, 0, tzinfo=BJT)
    with session() as conn:
        assert notify.deliver(conn, "t", "a", "x", now=night)["skipped"] == "免打扰" and sent == []
        assert notify.deliver(conn, "t", "a", "x", now=night, quiet_override=True)["sent"] == 1     # 穿透免打扰
        assert notify.deliver(conn, "t", "a", "x", now=night, force=True)["sent"] == 1               # 手动发送不受限
        assert notify.deliver(conn, "t", "a", "x", now=day)["sent"] == 1
        assert notify.in_quiet({"on": True, "start": "23:00", "end": "07:00"}, datetime(2026, 11, 27, 6, 59, tzinfo=BJT))
        assert not notify.in_quiet({"on": True, "start": "23:00", "end": "07:00"}, datetime(2026, 11, 27, 7, 0, tzinfo=BJT))
        assert not notify.in_quiet({"on": False, "start": "00:00", "end": "23:59"}, day)

        calls = []

        def flaky(cfg, text):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("临时故障")
        assert notify.deliver(conn, "t", "重试", "x", sender=flaky, now=day)["sent"] == 1 and len(calls) == 2   # 失败后立即重试一次

        def dead(cfg, text):
            raise RuntimeError("dead")
        res = notify.deliver(conn, "t", "失败", "x", sender=dead, now=day)
        assert res["failed"] == 1 and res["sent"] == 0
        rows = notify.list_log(conn)
        assert rows[0]["status"] == "failed" and "dead" in rows[0]["error"]
        assert any(r["status"] == "skipped" for r in rows)                      # 免打扰那次也有记录
        n_before = len(sent)
        notify.resend(conn, rows[0]["id"], sender=lambda cfg, text: sent.append((cfg["webhook"], text)))
        assert len(sent) == n_before + 1


def test_deliver_master_switch_and_no_channel(client, sent):
    with session() as conn:
        assert notify.deliver(conn, "t", "a", "x")["skipped"] in ("总开关关闭", "没有可用渠道")
    put_cfg(client, enabled=False)
    with session() as conn:
        assert notify.deliver(conn, "t", "a", "x")["skipped"] == "总开关关闭" and sent == []


# ---------- 盘中异动 ----------
QUOTES: dict = {}


def fake_get(url):
    codes = url.split("q=")[1].split(",")
    return quote_text({c: QUOTES[c] for c in codes if c in QUOTES}).encode("gbk")


@pytest.fixture()
def market_open(monkeypatch):
    monkeypatch.setattr(intraday, "is_open", lambda us, now=None: True)
    monkeypatch.setattr(intraday, "_get", fake_get)
    QUOTES.clear()
    yield
    QUOTES.clear()


def poll(client, tick, **px):
    """px: 腾讯代码 -> (现价, 昨收);tick 是报价时间戳(变化才算行情在走)"""
    QUOTES.clear()
    for code, (price, prev) in px.items():
        QUOTES[code] = (f"名称{code}", price, prev, f"20261127{tick}")
    intraday._cache.clear()
    with session() as conn:
        return alerts.check_moves(conn, now=datetime(2026, 11, 27, 10, 30, tzinfo=BJT))


def test_move_alert_ladder_dedupe_and_direction(client, sent, market_open):
    put_cfg(client)
    assert poll(client, "100000", sh000300=(4000, 3900)) == []                 # 第一次只记基准
    assert poll(client, "100000", sh000300=(4000, 3900)) == []                 # 报价时间没变 = 没有新行情
    m = poll(client, "100100", sh000300=(4000, 3900))                           # 时间变了,+2.56% 超过 ±2%
    assert len(m) == 1 and "沪深300" in m[0] and "+2.56%" in m[0] and "±2%" in m[0]
    assert poll(client, "100200", sh000300=(4010, 3900)) == []                  # 同一级别(2%~3%)今天不重复
    m = poll(client, "100300", sh000300=(4090, 3900))                           # +4.87%:再多两档,提醒
    assert len(m) == 1 and "±4%" in m[0]
    m = poll(client, "100400", sh000300=(3800, 3900))                           # 反方向 -2.56% 是另一条
    assert len(m) == 1 and "-2.56%" in m[0]
    assert len([t for _, t in sent if "【异动】" in t]) == 3
    # 只提醒下跌:上涨不再发
    put_cfg(client, rules={"system": {"on": False}, "move": {"direction": "down"}})
    assert poll(client, "100500", sh000300=(4300, 3900)) == []
    assert poll(client, "100600", sh000300=(4400, 3900)) == []


def test_move_alert_ignores_dirty_data_stale_cache_and_disabled(client, sent, market_open, monkeypatch):
    put_cfg(client)
    poll(client, "100000", sh000300=(4000, 3900))
    assert poll(client, "100100", sh000300=(6000, 3900)) == []                  # +53% 视为脏数据
    assert poll(client, "100200", sh000300=(0.0001, 3900)) == []                # 价格异常
    real_get_quotes = intraday.get_quotes
    monkeypatch.setattr(intraday, "get_quotes", lambda codes: ({}, True))       # 行情源失败回退的旧缓存不算新行情
    with session() as conn:
        assert alerts.check_moves(conn) == []
    monkeypatch.setattr(intraday, "get_quotes", real_get_quotes)
    put_cfg(client, rules={"system": {"on": False}, "move": {"on": False}})
    assert poll(client, "100300", sh000300=(4000, 3900)) == [] and poll(client, "100400", sh000300=(4100, 3900)) == []


def test_move_alert_quiet_hours_us_override(client, sent, market_open):
    put_cfg(client)
    night = datetime(2026, 11, 27, 23, 30, tzinfo=BJT)

    def poll_night(tick, **px):
        QUOTES.clear()
        for code, (price, prev) in px.items():
            QUOTES[code] = (f"名称{code}", price, prev, f"2026-11-27 {tick}")
        intraday._cache.clear()
        with session() as conn:
            return alerts.check_moves(conn, now=night)

    both = {"sh000300": (4000, 3900), "usNDX": (26600, 26000)}
    poll_night("23:01:00", **both)
    m = poll_night("23:02:00", **both)
    assert len(m) == 2                                                           # 两个都触发并记状态
    texts = [t for _, t in sent]
    assert any("纳斯达克100" in t and "美股" in t for t in texts)                # 美股穿透免打扰
    assert not any("沪深300" in t for t in texts)                                # A 股夜间被免打扰挡住
    with session() as conn:
        assert any(r["status"] == "skipped" for r in notify.list_log(conn))
    # 免打扰被挡住的不会事后补发
    assert poll_night("23:03:00", **both) == []


# ---------- 报告 ----------
def test_reports_content_and_send(client, sent, market_open):
    put_cfg(client)
    client.post("/api/trades", json={"etf_code": "513100", "date": "2024-01-03", "side": "buy", "price": 1.0, "qty": 1000, "fee": 0})
    QUOTES.update({"usNDX": ("纳斯达克100", 26726.39, 26046.9, "2026-11-27 14:15:59"),
                   "sh000300": ("沪深300", 4063.06, 3900.55, "20261127161409"),
                   "sh513100": ("纳指ETF", 2.1, 2.0, "20261127161447")})
    m = client.post("/api/notify/preview", json={"kind": "morning"}).json()["text"]
    assert m.startswith("【早报】") and "■ 隔夜美股" in m and "+2.61%" in m and "■ 回撤总览" in m and "已触发" in m and "■ 持仓" in m
    c = client.post("/api/notify/preview", json={"kind": "close"}).json()["text"]
    assert "■ 今日涨跌(指数)" in c and "+4.17%" in c and "■ 今日涨跌(ETF)" in c and "+5.00%" in c
    assert "当日持仓盈亏(估算 +100.00)" in c and "1,000 份" in c                  # 1000 份 × 0.1
    assert client.post("/api/notify/preview", json={"kind": "weekly"}).status_code == 400
    assert sent == []                                                            # 预览不发送

    r = client.post("/api/notify/send-report", json={"kind": "morning"}).json()
    assert r["ok"] and r["sent"] == 1 and sent[-1][1] == r["text"]
    # 去掉段落设置后,对应内容消失
    put_cfg(client, rules={"system": {"on": False}, "morning": {"sections": {"overnight": False, "holdings": False}}})
    m2 = client.post("/api/notify/preview", json={"kind": "morning"}).json()["text"]
    assert "隔夜美股" not in m2 and "■ 持仓" not in m2 and "回撤总览" in m2


def test_scheduled_close_report_skips_on_non_trading_day(client, sent, market_open):
    put_cfg(client)
    QUOTES.update({"sh000300": ("沪深300", 4063.06, 3900.55, "20261127161409")})
    with session() as conn:
        holiday = reports.run_report(conn, "close", now=datetime(2026, 11, 28, 16, 40, tzinfo=BJT))     # 周六:A 股指数日期不是今天
        assert "休市" in holiday["skipped"]
        workday = reports.run_report(conn, "close", now=datetime(2026, 11, 27, 16, 40, tzinfo=BJT))
        assert workday["sent"] == 1
    put_cfg(client, rules={"system": {"on": False}, "close": {"on": False}})     # 不能在上面的事务里改配置(会锁库)
    with session() as conn:
        assert reports.run_report(conn, "close", now=datetime(2026, 11, 27, 16, 40, tzinfo=BJT))["skipped"] == "未启用"
        assert reports.run_report(conn, "close", force=True, now=datetime(2026, 11, 28, 9, 0, tzinfo=BJT))["sent"] == 1


# ---------- 系统告警 / 接口 ----------
def test_system_alerts_once_per_day(client, sent):
    put_cfg(client, rules={"system": {"on": True, "stale_days": 7}})
    results = [{"kind": "index", "code": "ndx100", "ok": False, "error": "network down"}, {"kind": "index", "code": "x", "ok": True}]
    with session() as conn:
        m = notify.check_system(conn, results, today="2026-11-27")
        assert any("行情异常" in x and "network down" in x for x in m)
        assert any("数据停更" in x for x in m)                                    # 测试数据是 2024 年的
        assert notify.check_system(conn, results, today="2026-11-27") == []      # 同一天不重复
        assert len(notify.check_system(conn, results, today="2026-11-28")) >= 1  # 第二天再提醒
    put_cfg(client, rules={"system": {"on": False}})
    with session() as conn:
        assert notify.check_system(conn, results, today="2026-12-30") == []


def test_backup_failure_notice_once_per_day(client, sent):
    put_cfg(client, rules={"system": {"on": False}})
    with session() as conn:
        assert notify.notify_backup_failure(conn, "OSError: No space left on device", today="2026-11-27") is True
        assert notify.notify_backup_failure(conn, "again", today="2026-11-27") is False      # 同一天不重复
        assert notify.notify_backup_failure(conn, "next day", today="2026-11-28") is True
    texts = [t for _, t in sent]
    assert len(texts) == 2 and "【备份失败】" in texts[0] and "No space left" in texts[0]
    put_cfg(client, rules={"system": {"on": False}, "backup": {"on": False}})
    with session() as conn:
        assert notify.notify_backup_failure(conn, "x", today="2026-12-30") is False           # 单独关闭
    assert len(sent) == 2


def test_safe_backup_failure_triggers_notice(client, sent, monkeypatch):
    from app import backup, main
    put_cfg(client, rules={"system": {"on": False}})
    main._safe_backup()                                                                       # 正常备份:不通知
    assert not [t for _, t in sent if "备份失败" in t]
    def boom(min_interval=0):
        raise OSError("disk full")
    monkeypatch.setattr(backup, "make_backup", boom)
    main._safe_backup()                                                                       # 失败不抛异常,但要通知
    assert [t for _, t in sent if "备份失败" in t and "disk full" in t]
    cfg = client.get("/api/notify/config").json()
    assert cfg["rules"]["backup"] == {"on": True}


def test_notify_api_test_log_resend(client, monkeypatch):
    assert client.post("/api/notify/test").status_code == 400                    # 没有渠道
    ch = put_cfg(client)["channels"][0]
    ok = []
    monkeypatch.setattr(notify, "send", lambda cfg, text: ok.append(text))
    assert client.post("/api/notify/test", json={"channel_id": ch["id"]}).json() == {"ok": True, "sent": 1} and len(ok) == 1

    def boom(cfg, text):
        raise RuntimeError("webhook 404")
    monkeypatch.setattr(notify, "send", boom)
    r = client.post("/api/notify/test")
    assert r.status_code == 400 and "webhook 404" in r.json()["detail"]
    log = client.get("/api/notify/log").json()
    assert log[0]["status"] == "failed" and log[-1]["status"] == "ok" and log[0]["channel_name"] == "测试群"
    monkeypatch.setattr(notify, "send", lambda cfg, text: ok.append(text))
    assert client.post(f"/api/notify/log/{log[0]['id']}/resend").status_code == 200
    assert client.post("/api/notify/log/99999/resend").status_code == 400


def test_sync_report_jobs_is_noop_without_scheduler(client):
    from app import main
    assert main._scheduler is None            # 测试环境关闭了调度器
    main.sync_report_jobs()                   # 不应报错
