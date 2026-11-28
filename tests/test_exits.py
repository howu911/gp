import pytest

from app import db, exits, notify, valuation
from tests.test_notify import client, put_cfg, sent, session  # noqa: F401  (复用夹具)


def buy(client, qty=1000, price=1.0, date="2024-01-02", code="513100"):
    r = client.post("/api/trades", json={"etf_code": code, "date": date, "side": "buy", "price": price, "qty": qty, "fee": 0})
    assert r.status_code == 200, r.text


def sell(client, qty, price=1.5, date="2024-01-03", code="513100"):
    r = client.post("/api/trades", json={"etf_code": code, "date": date, "side": "sell", "price": price, "qty": qty, "fee": 0})
    assert r.status_code == 200, r.text


def set_price(code, close, date="2024-01-10"):
    with session() as conn:
        conn.execute("INSERT INTO prices(kind, code, date, close) VALUES('etf', ?, ?, ?) "
                     "ON CONFLICT(kind, code, date) DO UPDATE SET close = excluded.close", (code, date, close))


def cfg(client, **rules):
    base = {"system": {"on": False}, "tier": {"on": False}, "move": {"on": False},
            "morning": {"on": False}, "close": {"on": False}}
    base.update(rules)
    return put_cfg(client, rules=base)


def tp(client):
    with session() as conn:
        return exits.check_takeprofit(conn)


# ---------- 配置校验 ----------
def test_config_defaults_and_validation(client):
    r = client.get("/api/notify/config").json()["rules"]
    assert [s["pct"] for s in r["takeprofit"]["steps"]] == [15, 30, 50] and r["valuation"]["levels"] == [70, 85]
    body = lambda rules: {"enabled": True, "channels": [], "rules": rules}   # noqa: E731
    assert client.put("/api/notify/config", json=body({"takeprofit": {"steps": [{"pct": 10, "sell_pct": 60}, {"pct": 20, "sell_pct": 50}]}})).status_code == 400   # 合计 > 100
    assert client.put("/api/notify/config", json=body({"takeprofit": {"steps": [{"pct": 10, "sell_pct": 20}, {"pct": 10, "sell_pct": 20}]}})).status_code == 400   # 重复
    assert client.put("/api/notify/config", json=body({"takeprofit": {"steps": []}})).status_code == 400
    assert client.put("/api/notify/config", json=body({"takeprofit": {"steps": [{"pct": "x", "sell_pct": 20}]}})).status_code == 400
    assert client.put("/api/notify/config", json=body({"valuation": {"levels": [0]}})).status_code == 400
    ok = client.put("/api/notify/config", json=body({"takeprofit": {"steps": [{"pct": 30, "sell_pct": 40}, {"pct": 10, "sell_pct": 20}]},
                                                     "valuation": {"levels": [85, 70, 70], "held_only": False}}))
    assert ok.status_code == 200
    r = ok.json()["rules"]
    assert [s["pct"] for s in r["takeprofit"]["steps"]] == [10, 30] and r["valuation"] == {"on": True, "levels": [70, 85], "held_only": False}


# ---------- 止盈 ----------
def test_takeprofit_crossing_all_steps_at_once(client, sent):
    cfg(client)
    buy(client)                                  # 1.0 买入,最新价 2.0 = +100%,三档全部越过
    m = tp(client)
    assert len(m) == 1 and "【止盈提醒】" in m[0] and "513100" in m[0] and "+100.00%" in m[0]
    assert "+50% 阶梯" in m[0] and "累计卖出买入量的 80%" in m[0] and "约 800 份" in m[0]     # 20+30+30 = 80% × 1000 份
    assert len(sent) == 1
    assert tp(client) == [] and len(sent) == 1                                    # 同一档不重复


def test_takeprofit_ladder_reset_and_suggested_qty(client, sent):
    cfg(client)
    buy(client)
    set_price("513100", 1.12)
    assert tp(client) == []                                                       # +12% 还没到 15%
    set_price("513100", 1.2)
    m = tp(client)
    assert len(m) == 1 and "+15% 阶梯" in m[0] and "约 200 份" in m[0]
    set_price("513100", 1.35)
    m = tp(client)
    assert len(m) == 1 and "+30% 阶梯" in m[0] and "累计卖出买入量的 50%" in m[0] and "约 500 份" in m[0]
    set_price("513100", 1.27)                                                     # 回落但没到 30-5,不重置、不提醒
    assert tp(client) == []
    set_price("513100", 1.1)                                                      # 回落到 25% 以下 → 重置
    assert tp(client) == []
    set_price("513100", 1.2)
    assert len(tp(client)) == 1                                                   # 再到 15%:重新提醒


def test_takeprofit_accounts_for_already_sold(client, sent):
    cfg(client)
    buy(client)
    sell(client, 300)                                                             # 已卖 300 份
    set_price("513100", 1.2)                                                      # +15% 档:计划累计 200 份,已卖够了
    assert tp(client) == [] and sent == []
    set_price("513100", 1.35)                                                     # +30% 档:累计 500 份,还差 200
    m = tp(client)
    assert len(m) == 1 and "你已卖 300 份" in m[0] and "约 200 份" in m[0]


def test_takeprofit_off_state_and_sold_out(client, sent):
    cfg(client, takeprofit={"on": False})
    buy(client)
    assert tp(client) == []
    cfg(client, takeprofit={"on": True})
    assert len(tp(client)) == 1
    sell(client, 1000, date="2024-01-05")                                         # 全部卖出
    assert tp(client) == []
    with session() as conn:
        assert db.get_setting(conn, "tp:513100") == 0                             # 已清仓:状态重置
    buy(client, date="2024-01-08")                                                # 新一轮持仓
    assert len(tp(client)) == 1


def test_takeprofit_no_channel_records_state_without_flooding(client):
    put_cfg(client, channels=[], rules={"system": {"on": False}, "tier": {"on": False}, "move": {"on": False},
                                       "morning": {"on": False}, "close": {"on": False}})
    buy(client)
    assert len(tp(client)) == 1                                                   # 没渠道:文本照常产生
    cfg(client)                                                                   # 之后配置渠道
    assert tp(client) == []                                                       # 不会补发旧档位


def test_takeprofit_all_channels_failed_retries_next_time(client, monkeypatch):
    cfg(client)
    buy(client)

    def boom(c, text):
        raise RuntimeError("down")
    monkeypatch.setattr(notify, "send", boom)
    assert len(tp(client)) == 1
    got = []
    monkeypatch.setattr(notify, "send", lambda c, text: got.append(text))
    assert len(tp(client)) == 1 and len(got) == 1                                 # 下次刷新重试成功


# ---------- 估值 ----------
def seed_val(pe_pct, code="NDX", pe=25.0):
    from tests.test_valuation import item
    data = valuation.parse_items([item(code, pe, 7.0, pe_pct / 100, 0.5, "mid")])
    with session() as conn:
        valuation.refresh(conn, fetch=lambda: data)


def vx(client):
    with session() as conn:
        return exits.check_valuation(conn)


def test_valuation_levels_hysteresis_and_held_only(client, sent):
    cfg(client)
    seed_val(75)
    assert vx(client) == []                                                       # 没持有:不提醒(held_only)
    buy(client)                                                                   # 513100 -> 纳指100
    m = vx(client)
    assert len(m) == 1 and "纳斯达克100" in m[0] and "75%" in m[0] and "超过 70% 线" in m[0] and "停止新增" in m[0]
    assert "你持有 纳指ETF 513100" in m[0] and len(sent) == 1
    assert vx(client) == []                                                       # 不重复
    seed_val(90)
    m = vx(client)
    assert len(m) == 1 and "超过 85% 线" in m[0] and "再减一批" in m[0]
    seed_val(82)                                                                  # 回落但没到 85-5:不重置
    assert vx(client) == []
    seed_val(60)                                                                  # 回落到 80 以下:重置到 70 线以下
    assert vx(client) == []
    seed_val(72)
    assert len(vx(client)) == 1                                                   # 再次超过 70:重新提醒


def test_valuation_not_held_option_and_off(client, sent):
    cfg(client, valuation={"held_only": False})
    seed_val(80)
    m = vx(client)
    assert len(m) == 1 and "纳斯达克100" in m[0]                                   # 不要求持有
    cfg(client, valuation={"on": False})
    seed_val(95)
    assert vx(client) == []


# ---------- 接入刷新流程 ----------
def test_refresh_runs_exit_checks(client, sent):
    cfg(client)
    buy(client)
    r = client.post("/api/refresh").json()
    assert any("【止盈提醒】" in x for x in r["messages"])
    assert [t for _, t in sent if "【止盈提醒】" in t]
    log = client.get("/api/notify/log?limit=10").json()
    assert any(l["kind"] == "takeprofit" for l in log)
