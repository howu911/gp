import pytest
from fastapi.testclient import TestClient

from app import db, market, notify
from app.main import app

N_INDICES = len(db.load_config()["indices"])  # 随 config.yaml 变化,不写死
FUND_NAMES = {"512880": "证券ETF国泰", "159632": "纳斯达克ETF华安"}


def idx_rows():
    # 1/1 100, 1/2 120(高点), 1/3 90 -> 回撤 -25%,触发 -20 档
    return [("2024-01-01", 100.0), ("2024-01-02", 120.0), ("2024-01-03", 90.0), ("2024-01-04", 108.0)]


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("GP_DB", str(tmp_path / "t.db"))
    # 不访问网络:用固定数据代替 akshare
    monkeypatch.setitem(market.INDEX_FETCHERS, "zh_sina", lambda symbol: idx_rows())
    monkeypatch.setitem(market.INDEX_FETCHERS, "us_sina", lambda symbol: idx_rows())
    monkeypatch.setattr(market, "fetch_etf", lambda code, start=None: [("2024-01-04", 2.0)])
    monkeypatch.setattr(market, "lookup_fund_name", lambda code: FUND_NAMES.get(code))  # 不访问网络
    with TestClient(app) as c:
        yield c


def trade(**kw):
    base = {"etf_code": "513100", "date": "2024-01-03", "side": "buy", "price": 1.0, "qty": 1000, "fee": 5}
    base.update(kw)
    return base


def test_seed_and_dashboard_after_refresh(client):
    r = client.post("/api/refresh").json()
    assert not r["busy"] and all(x["ok"] for x in r["results"])
    d = client.get("/api/dashboard").json()
    assert len(d["cards"]) == N_INDICES
    nd = next(c for c in d["cards"] if c["index"]["id"] == "ndx100")
    a = nd["analysis"]
    assert a["ath_close"] == 120 and a["drawdown"] == pytest.approx(-10.0)
    assert a["tier"]["drawdown"] == -10
    # 回撤从深到浅排序
    dds = [c["analysis"]["drawdown"] for c in d["cards"]]
    assert dds == sorted(dds)


def test_trade_crud_pnl_and_validation(client):
    client.post("/api/refresh")
    assert client.post("/api/trades", json=trade()).status_code == 200
    rows = client.get("/api/trades").json()
    t = rows["trades"][0]
    assert t["float_pnl"] == pytest.approx(2000 - 1005)         # ETF 现价 2.0
    # 纳指是美股指数:1/3 北京时间买入时美股 1/3 还没收盘,参考点位取 1/2 收盘 120(也是当时的高点)
    assert t["index_buy_close"] == 120 and t["index_now_close"] == 108 and not t["index_point_manual"]
    assert t["index_pnl"] == pytest.approx(1000 * (108 / 120 - 1))
    assert t["dd_at_buy"] == pytest.approx(0.0)
    assert rows["summary"]["total"]["cost"] == pytest.approx(1005)

    # 校验
    assert client.post("/api/trades", json=trade(etf_code="999999")).status_code == 400
    assert client.post("/api/trades", json=trade(date="2024/01/03")).status_code == 400
    assert client.post("/api/trades", json=trade(price=0)).status_code == 400
    assert client.post("/api/trades", json=trade(qty=0, amount=0)).status_code == 400
    # 金额折算成份额:1050 / 1.0 -> 1000 份(按 100 取整)
    ok = client.post("/api/trades", json=trade(qty="", amount=1050))
    assert ok.status_code == 200
    # 超卖
    assert client.post("/api/trades", json=trade(side="sell", qty=999999, date="2024-01-04")).status_code == 400

    tid = rows["trades"][0]["id"]
    assert client.put(f"/api/trades/{tid}", json=trade(price=1.1)).status_code == 200
    assert client.delete(f"/api/trades/{tid}").status_code == 200


def test_delete_buy_blocked_when_sell_depends_on_it(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(date="2024-01-02"))
    client.post("/api/trades", json=trade(side="sell", date="2024-01-04", qty=500, price=1.5))
    buy_id = next(t["id"] for t in client.get("/api/trades").json()["trades"] if t["side"] == "buy")
    assert client.delete(f"/api/trades/{buy_id}").status_code == 400
    assert len(client.get("/api/trades").json()["trades"]) == 2   # 回滚,没删掉


def test_csv_export_import_roundtrip_and_atomic_failure(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(note="第一笔"))
    csv_text = client.get("/api/trades/export.csv").text
    assert csv_text.splitlines()[0] == "date,etf_code,side,price,qty,fee,note,index_id,index_point"
    assert csv_text.splitlines()[1].endswith(",ndx100,")         # 带上关联指数,便于导入新库;没手填点位则为空
    r = client.post("/api/trades/import", content=csv_text.encode(), headers={"Content-Type": "text/csv"})
    assert r.json()["imported"] == 1
    assert len(client.get("/api/trades").json()["trades"]) == 2
    bad = "date,etf_code,price,qty\n2024-01-03,513100,1.0,100\n2024-01-03,000000,1.0,100\n"
    r = client.post("/api/trades/import", content=bad.encode(), headers={"Content-Type": "text/csv"})
    assert r.status_code == 400 and "第 3 行" in r.json()["detail"]
    assert len(client.get("/api/trades").json()["trades"]) == 2   # 整批回滚


def test_new_etf_auto_registered_with_chosen_index(client):
    client.post("/api/refresh")
    # 新 ETF 不带关联指数 -> 拒绝,且不会留下登记
    r = client.post("/api/trades", json=trade(etf_code="512880"))
    assert r.status_code == 400 and "关联的指数" in r.json()["detail"]
    assert "512880" not in {e["code"] for e in client.get("/api/etfs").json()}
    # 代码格式错误 / 指数不存在
    assert client.post("/api/trades", json=trade(etf_code="51288")).status_code == 400
    assert client.post("/api/trades", json=trade(etf_code="512880", index_id="nope")).status_code == 400
    # 带上下拉选的指数 -> 自动登记并拉到行情,两套盈亏都能算
    r = client.post("/api/trades", json=trade(etf_code="512880", index_id="spx500", etf_name="证券ETF"))
    assert r.status_code == 200
    etf = next(e for e in client.get("/api/etfs").json() if e["code"] == "512880")
    assert etf["index_id"] == "spx500" and etf["name"] == "证券ETF"
    t = client.get("/api/trades").json()["trades"][0]
    assert t["index_name"] == "标普500" and t["etf_name"] == "证券ETF"
    assert t["float_pnl"] == pytest.approx(2000 - 1005)           # ETF 盈亏
    assert t["index_pnl"] == pytest.approx(1000 * (108 / 120 - 1))  # 指数盈亏(美股指数取前一收盘 120)
    # 已登记的 ETF 不需要再传 index_id;传了不同的则拒绝(不悄悄改掉历史口径)
    assert client.post("/api/trades", json=trade(etf_code="512880")).status_code == 200
    r = client.post("/api/trades", json=trade(etf_code="512880", index_id="ndx100"))
    assert r.status_code == 400 and "已关联" in r.json()["detail"]
    assert client.post("/api/trades", json=trade(etf_code="512880", index_id="spx500")).status_code == 200


def test_new_etf_price_fetch_failure_rolls_back_registration(client, monkeypatch):
    client.post("/api/refresh")

    def boom(code, start=None):
        raise RuntimeError("无此代码")
    monkeypatch.setattr(market, "fetch_etf", boom)
    r = client.post("/api/trades", json=trade(etf_code="512881", index_id="spx500"))
    assert r.status_code == 400 and "未能获取" in r.json()["detail"]
    assert "512881" not in {e["code"] for e in client.get("/api/etfs").json()}
    assert client.get("/api/trades").json()["trades"] == []


def test_invalid_input_does_not_register_new_etf(client):
    client.post("/api/refresh")
    r = client.post("/api/trades", json=trade(etf_code="512882", index_id="spx500", price=-1))
    assert r.status_code == 400
    assert "512882" not in {e["code"] for e in client.get("/api/etfs").json()}


def test_import_csv_auto_registers_with_index_id(client):
    client.post("/api/refresh")
    text = "date,etf_code,side,price,qty,fee,note,index_id\n2024-01-03,512883,buy,1.0,100,0,,csi300\n"
    r = client.post("/api/trades/import", content=text.encode(), headers={"Content-Type": "text/csv"})
    assert r.status_code == 200 and r.json()["imported"] == 1
    assert next(e for e in client.get("/api/etfs").json() if e["code"] == "512883")["index_id"] == "csi300"


def test_manual_index_point_overrides_reference(client):
    client.post("/api/refresh")
    # 手填买入时指数点位 100(参考收盘是 120)
    assert client.post("/api/trades", json=trade(index_point=100)).status_code == 200
    t = client.get("/api/trades").json()["trades"][0]
    assert t["index_buy_close"] == 100 and t["index_point_manual"] is True
    assert t["index_pnl"] == pytest.approx(1000 * (108 / 100 - 1))
    assert t["index_ret_pct"] == pytest.approx(8.0)
    assert t["dd_at_buy"] == pytest.approx((100 / 120 - 1) * 100)    # 100 相对高点 120 -> -16.67%
    # 点位非法
    assert client.post("/api/trades", json=trade(index_point=0.0001, price=1)).status_code == 200
    assert client.post("/api/trades", json=trade(index_point=-5)).status_code == 400
    assert client.post("/api/trades", json=trade(index_point="abc")).status_code == 400
    # 编辑:清空手填后回到自动参考
    tid = t["id"]
    assert client.put(f"/api/trades/{tid}", json=trade(index_point="")).status_code == 200
    row = next(r for r in client.get("/api/trades").json()["trades"] if r["id"] == tid)
    assert row["index_buy_close"] == 120 and row["index_point_manual"] is False
    # CSV 往返保留手填点位
    client.post("/api/trades", json=trade(index_point=99.5, note="手填"))
    text = client.get("/api/trades/export.csv").text
    assert ",ndx100,99.5" in text


def test_index_ref_endpoint(client):
    client.post("/api/refresh")
    us = client.get("/api/index-ref", params={"index_id": "ndx100", "date": "2024-01-03"}).json()
    assert us["prior_day"] is True and us["date"] == "2024-01-02" and us["close"] == 120
    cn = client.get("/api/index-ref", params={"index_id": "csi300", "date": "2024-01-03"}).json()
    assert cn["prior_day"] is False and cn["date"] == "2024-01-03" and cn["close"] == 90
    early = client.get("/api/index-ref", params={"index_id": "ndx100", "date": "2024-01-01"}).json()
    assert early["close"] is None                                   # 早于起点:前端提示手填
    assert client.get("/api/index-ref", params={"index_id": "nope", "date": "2024-01-03"}).status_code == 404
    assert client.get("/api/index-ref", params={"index_id": "ndx100", "date": "bad"}).status_code == 400


def test_old_db_without_index_point_column_is_migrated(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, etf_code TEXT NOT NULL, date TEXT NOT NULL,
            side TEXT NOT NULL, price REAL NOT NULL, qty REAL NOT NULL, fee REAL NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '');
        INSERT INTO trades(etf_code, date, side, price, qty) VALUES('513100','2024-01-03','buy',1.0,100);
    """)
    conn.commit(); conn.close()
    monkeypatch.setenv("GP_DB", str(path))
    db.init_db()
    with db.session() as c:
        row = c.execute("SELECT * FROM trades").fetchone()
        assert row["index_point"] is None and row["qty"] == 100      # 旧数据保留


def test_relink_etf_recomputes_index_pnl(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade())                       # 513100 -> ndx100
    assert client.put("/api/etfs/513100", json={"index_id": "nope"}).status_code == 400
    assert client.put("/api/etfs/000000", json={"index_id": "ndx100"}).status_code == 404
    assert client.put("/api/etfs/513100", json={"name": "新名字", "index_id": "csi300"}).status_code == 200
    t = client.get("/api/trades").json()["trades"][0]
    assert t["index_id"] == "csi300" and t["index_name"] == "沪深300" and t["etf_name"] == "新名字"


def test_index_detail_and_settings(client):
    client.post("/api/refresh")
    d = client.get("/api/indices/spx500").json()
    assert len(d["dates"]) == 4 and len(d["drawdowns"]) == 4
    assert client.get("/api/indices/nope").status_code == 404
    assert client.put("/api/settings", json={"tiers": [{"drawdown": -5, "add_pct": 5}, {"drawdown": -5, "add_pct": 9}]}).status_code == 400
    assert client.put("/api/settings", json={"tiers": [{"drawdown": 5, "add_pct": 5}]}).status_code == 400
    assert client.put("/api/settings", json={"tiers": [{"drawdown": -5, "add_pct": 5}, {"drawdown": -12, "add_pct": 15}]}).status_code == 200
    assert [t["drawdown"] for t in client.get("/api/settings").json()["tiers"]] == [-5, -12]
    assert client.put("/api/settings", json={"notify": {"enabled": True, "type": "wecom", "webhook": "x"}}).status_code == 400


def test_add_and_delete_index_etf(client):
    client.post("/api/refresh")
    r = client.post("/api/indices", json={"id": "x1", "name": "测试", "source": "zh_sina", "symbol": "sh000001"})
    assert r.status_code == 200
    assert client.post("/api/indices", json={"id": "x1", "name": "dup", "source": "zh_sina", "symbol": "s"}).status_code == 400
    assert client.post("/api/indices", json={"id": "bad id", "name": "n", "source": "zh_sina", "symbol": "s"}).status_code == 400
    assert client.post("/api/indices", json={"id": "x2", "name": "n", "source": "nope", "symbol": "s"}).status_code == 400
    assert client.post("/api/etfs", json={"code": "510880", "name": "上证50ETF", "index_id": "x1"}).status_code == 200
    client.post("/api/trades", json=trade(etf_code="510880"))
    assert client.delete("/api/etfs/510880").status_code == 400      # 有交易不能删
    assert client.delete("/api/indices/x1").status_code == 400
    tid = client.get("/api/trades").json()["trades"][0]["id"]
    client.delete(f"/api/trades/{tid}")
    assert client.delete("/api/indices/x1").status_code == 200


def test_refresh_failure_keeps_cache(client, monkeypatch):
    client.post("/api/refresh")

    def boom(symbol):
        raise RuntimeError("network down")
    monkeypatch.setitem(market.INDEX_FETCHERS, "us_sina", boom)
    r = client.post("/api/refresh").json()
    failed = [x for x in r["results"] if not x["ok"]]
    assert failed and "network down" in failed[0]["error"]
    d = client.get("/api/indices/ndx100").json()
    assert len(d["dates"]) == 4                                    # 缓存还在


def enable_notify(client):
    """用新的通知配置接口添加一个渠道并开启(关闭系统告警,避免测试数据过旧触发"数据停更")。"""
    r = client.put("/api/notify/config", json={
        "enabled": True, "channels": [{"name": "t", "type": "generic", "webhook": "http://x.test/h", "enabled": True}],
        "rules": {"system": {"on": False}}})
    assert r.status_code == 200, r.text


def test_notify_disabled_records_state_without_sending(client, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda cfg, text: sent.append(text))
    client.post("/api/refresh")                          # 通知默认关闭
    assert sent == []
    enable_notify(client)
    r = client.post("/api/refresh").json()                # 开启后档位没变化,不会补发
    assert sent == [] and r["messages"] == []


def test_notify_only_on_new_deeper_tier(client, monkeypatch):
    sent = []
    sender = lambda cfg, text: sent.append(text)  # noqa: E731
    monkeypatch.setattr(notify, "send", sender)
    client.put("/api/settings", json={"tiers": [{"drawdown": -10, "add_pct": 10}, {"drawdown": -20, "add_pct": 30}]})
    enable_notify(client)
    client.post("/api/refresh")                           # 最新回撤恰为 -10%,触发 -10 档,每个指数各通知一次
    assert len(sent) == N_INDICES and "加仓提醒" in sent[0]
    with db.session() as conn:
        again = notify.check_and_notify(conn, sender)     # 没有更深档位 -> 不重复通知
    assert again == [] and len(sent) == N_INDICES
    # 回撤加深到 -25%:触发 -20 档,再通知一次
    monkey_rows = [("2024-01-01", 100.0), ("2024-01-02", 120.0), ("2024-01-03", 90.0)]
    with db.session() as conn:
        conn.execute("DELETE FROM prices WHERE kind='index' AND code='csi300' AND date='2024-01-04'")
        deeper = notify.check_and_notify(conn, sender)
    assert len(deeper) == 1 and "-20" in deeper[0] and monkey_rows
    # 发送失败不记录状态,下次重试
    def failing(cfg, text):
        raise RuntimeError("x")
    with db.session() as conn:
        conn.execute("DELETE FROM prices WHERE kind='index' AND code='csi500' AND date IN ('2024-01-04')")
        db.set_setting(conn, "notified_tier:csi500", None)
        notify.check_and_notify(conn, failing)
        retry = notify.check_and_notify(conn, sender)
    assert any("中证500" in m for m in retry)


def test_notify_payload_formats():
    assert notify.build_payload("wecom", "hi") == {"msgtype": "text", "text": {"content": "hi"}}
    assert notify.build_payload("feishu", "hi")["msg_type"] == "text"
    assert notify.build_payload("generic", "hi") == {"text": "hi"}


def test_index_point_follows_etf_price_via_ratio(client):
    client.post("/api/refresh")           # 每只 ETF 在 2024-01-04 的收盘都是 2.0(见 fixture)
    # A 股指数沪深300:2024-01-04 收盘 108;成交价 2.2 -> 108 * 2.2 / 2.0 = 118.8
    r = client.get("/api/index-ref", params={"index_id": "csi300", "date": "2024-01-04",
                                              "etf_code": "510300", "price": "2.2"}).json()
    assert r["src"] == "est" and r["close"] == 108 and r["point"] == pytest.approx(118.8)
    assert r["etf_close"] == 2.0 and r["etf_close_date"] == "2024-01-04" and r["etf_known"] is True
    # 成交价改变,点位随之改变
    r2 = client.get("/api/index-ref", params={"index_id": "csi300", "date": "2024-01-04",
                                               "etf_code": "510300", "price": "2.0"}).json()
    assert r2["point"] == pytest.approx(108)
    # 没填价格 / 价格非法 / 新 ETF / 日期离 ETF 行情太远 -> 退回参考收盘("2." 等价于 2.0,仍按价格折算)
    for params in ({"etf_code": "510300"}, {"etf_code": "510300", "price": "abc"},
                   {"etf_code": "512999", "price": "2.2"}, {"etf_code": "510300", "price": "2.2", "date": "2024-03-01"}):
        base = {"index_id": "csi300", "date": "2024-01-04"} | params
        got = client.get("/api/index-ref", params=base).json()
        assert got["src"] == "close" and got["point"] == got["close"], params
    # 美股指数:取前一收盘 90(1/3),再按价格折算 -> 90 * 2.2 / 2.0 = 99
    us = client.get("/api/index-ref", params={"index_id": "ndx100", "date": "2024-01-04",
                                               "etf_code": "513100", "price": "2.2"}).json()
    assert us["prior_day"] and us["date"] == "2024-01-03" and us["point"] == pytest.approx(99.0)

    # 保存时不手填 -> 盈亏计算用同一个折算口径,并标记为 est
    assert client.post("/api/trades", json=trade(etf_code="510300", date="2024-01-04", price=2.2, qty=1000, fee=0)).status_code == 200
    t = client.get("/api/trades").json()["trades"][0]
    assert t["index_point_src"] == "est" and t["index_buy_close"] == pytest.approx(118.8)
    assert t["index_pnl"] == pytest.approx(2200 * (108 / 118.8 - 1))            # = -200
    # 手填优先
    assert client.post("/api/trades", json=trade(etf_code="510300", date="2024-01-04", price=2.2, index_point=110)).status_code == 200
    m = client.get("/api/trades").json()["trades"][0]
    assert m["index_point_src"] == "manual" and m["index_buy_close"] == 110
    # 改成交价后重新保存(不手填),点位随之变化
    tid = t["id"]
    assert client.put(f"/api/trades/{tid}", json=trade(etf_code="510300", date="2024-01-04", price=2.0, qty=1000, fee=0)).status_code == 200
    again = next(x for x in client.get("/api/trades").json()["trades"] if x["id"] == tid)
    assert again["index_buy_close"] == pytest.approx(108)


def test_etf_info_lookup_for_unregistered_code(client):
    client.post("/api/refresh")
    # 未登记:按代码查到名称
    r = client.get("/api/etf-info", params={"code": "512880"}).json()
    assert r == {"code": "512880", "registered": False, "name": "证券ETF国泰", "index_id": None, "name_source": "lookup"}
    # 未登记且查不到:name 为空,前端提示手填
    r = client.get("/api/etf-info", params={"code": "512999"}).json()
    assert r["registered"] is False and r["name"] is None and r["name_source"] is None
    # 已登记:返回登记的名称和关联指数,不走查询
    r = client.get("/api/etf-info", params={"code": "513100"}).json()
    assert r["registered"] is True and r["index_id"] == "ndx100" and r["name_source"] == "registered"
    # 代码格式错误
    assert client.get("/api/etf-info", params={"code": "5128"}).status_code == 400
    assert client.get("/api/etf-info", params={"code": "abcdef"}).status_code == 400


def test_new_etf_name_defaults_to_lookup_then_code(client):
    client.post("/api/refresh")
    names = lambda: {e["code"]: e["name"] for e in client.get("/api/etfs").json()}  # noqa: E731
    # 没填名称:用按代码查到的简称
    assert client.post("/api/trades", json=trade(etf_code="512880", index_id="csi300")).status_code == 200
    assert names()["512880"] == "证券ETF国泰"
    # 填了名称:以你填的为准
    assert client.post("/api/trades", json=trade(etf_code="159632", index_id="ndx100", etf_name="我的纳指")).status_code == 200
    assert names()["159632"] == "我的纳指"
    # 没填也查不到:退回用代码
    assert client.post("/api/trades", json=trade(etf_code="512999", index_id="csi300")).status_code == 200
    assert names()["512999"] == "512999"


def test_fund_name_lookup_caches_and_survives_failure(monkeypatch):
    import types
    import pandas as pd
    calls = []

    def fake_fund_name_em():
        calls.append(1)
        return pd.DataFrame({"基金代码": ["513100", "159915"], "基金简称": ["纳指ETF国泰", "创业板ETF易方达"]})
    fake_ak = types.SimpleNamespace(fund_name_em=fake_fund_name_em)
    monkeypatch.setitem(__import__("sys").modules, "akshare", fake_ak)
    monkeypatch.setattr(market, "_NAMES", {"time": 0.0, "map": {}})
    assert market.lookup_fund_name("513100") == "纳指ETF国泰"
    assert market.lookup_fund_name("159915") == "创业板ETF易方达"
    assert market.lookup_fund_name("000000") is None
    assert len(calls) == 1                                         # 名称表只拉一次,之后走缓存
    # 缓存过期后接口失败:沿用旧缓存,不抛错
    market._NAMES["time"] = 0.0
    fake_ak.fund_name_em = lambda: (_ for _ in ()).throw(RuntimeError("network down"))
    assert market.lookup_fund_name("513100") == "纳指ETF国泰"
    # 从没成功过 + 接口失败:返回 None
    monkeypatch.setattr(market, "_NAMES", {"time": 0.0, "map": {}})
    assert market.lookup_fund_name("513100") is None


# ---------- 交易操作日志 / 恢复 / 备份 ----------

def _log(client, **kw):
    return client.get("/api/trade-log", params=kw).json()


def test_trade_log_records_insert_update_delete_with_full_content(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(note="第一笔", price=1.1))
    tid = client.get("/api/trades").json()["trades"][0]["id"]
    client.put(f"/api/trades/{tid}", json=trade(note="改过", price=1.2, qty=500))
    client.delete(f"/api/trades/{tid}")
    log = _log(client)
    assert [e["action"] for e in log] == ["delete", "update", "insert"]          # 新的在前
    ins, upd, dele = log[2], log[1], log[0]
    assert ins["data"]["price"] == 1.1 and ins["data"]["note"] == "第一笔"
    assert upd["data"]["old"]["price"] == 1.1 and upd["data"]["new"]["price"] == 1.2 and upd["data"]["new"]["qty"] == 500
    assert dele["data"]["note"] == "改过" and dele["data"]["qty"] == 500          # 删除时留下的是删除前的完整内容
    assert dele["restorable"] is True and ins["restorable"] is False and dele["etf_code"] == "513100"


def test_trade_log_is_append_only(client):
    import sqlite3
    client.post("/api/refresh")
    client.post("/api/trades", json=trade())
    con = sqlite3.connect(db.db_path())
    for sql in ("DELETE FROM trade_log", "UPDATE trade_log SET action='delete'"):
        with pytest.raises(sqlite3.DatabaseError, match="只增日志"):
            con.execute(sql)
    con.close()
    assert len(_log(client)) == 1


def test_failed_operations_leave_no_log_entries(client):
    client.post("/api/refresh")
    assert client.post("/api/trades", json=trade(side="sell", qty=999999)).status_code == 400   # 超卖,整体回滚
    assert client.post("/api/trades", json=trade(price=0)).status_code == 400
    bad = "date,etf_code,price,qty\n2024-01-03,513100,1.0,100\n2024-01-03,000000,1.0,100\n"
    assert client.post("/api/trades/import", content=bad.encode(), headers={"Content-Type": "text/csv"}).status_code == 400
    assert _log(client) == []                                       # 回滚的操作不应留下日志


def test_restore_deleted_trade_keeps_id_and_fields(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(note="别删我", price=1.23, qty=700, index_point=100))
    t = client.get("/api/trades").json()["trades"][0]
    client.delete(f"/api/trades/{t['id']}")
    assert client.get("/api/trades").json()["trades"] == []
    assert client.post(f"/api/trades/restore/{t['id']}").status_code == 200
    back = client.get("/api/trades").json()["trades"][0]
    assert back["id"] == t["id"] and back["note"] == "别删我" and back["price"] == 1.23
    assert back["qty"] == 700 and back["index_point_src"] == "manual"
    # 已经恢复/仍存在 -> 不能重复恢复;没有日志的 id -> 报错
    assert client.post(f"/api/trades/restore/{t['id']}").status_code == 400
    assert client.post("/api/trades/restore/99999").status_code == 400
    assert _log(client)[0]["action"] == "insert"                    # 恢复本身也留下日志
    assert not any(e["restorable"] for e in _log(client))           # 恢复后不再显示"可恢复"


def test_restore_blocked_when_etf_removed_or_would_oversell(client):
    client.post("/api/refresh")
    # ETF 被删后不能恢复其交易
    client.post("/api/trades", json=trade(etf_code="512880", index_id="csi300"))
    tid = client.get("/api/trades").json()["trades"][0]["id"]
    client.delete(f"/api/trades/{tid}")
    assert client.delete("/api/etfs/512880").status_code == 200
    r = client.post(f"/api/trades/restore/{tid}")
    assert r.status_code == 400 and "已被删除" in r.json()["detail"]
    # 恢复一笔买入会让之后的卖出变合法;反过来恢复卖出而买入已不在时则超卖,应拒绝且回滚
    client.post("/api/trades", json=trade(date="2024-01-02"))
    client.post("/api/trades", json=trade(side="sell", date="2024-01-04", qty=400, price=1.5))
    sell = next(t for t in client.get("/api/trades").json()["trades"] if t["side"] == "sell")
    buy = next(t for t in client.get("/api/trades").json()["trades"] if t["side"] == "buy")
    client.delete(f"/api/trades/{sell['id']}")
    client.delete(f"/api/trades/{buy['id']}")
    assert client.post(f"/api/trades/restore/{sell['id']}").status_code == 400                # 没有买入可卖
    assert client.get("/api/trades").json()["trades"] == []                                   # 已回滚
    assert client.post(f"/api/trades/restore/{buy['id']}").status_code == 200
    assert client.post(f"/api/trades/restore/{sell['id']}").status_code == 200


def test_backup_snapshot_prune_and_min_interval(client, tmp_path):
    import os
    import sqlite3
    from app import backup
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(note="备份里要有我"))
    p = backup.make_backup()
    assert p and p.exists() and p.parent == backup.backup_dir()
    con = sqlite3.connect(p)
    assert con.execute("SELECT note FROM trades").fetchone()[0] == "备份里要有我"          # 是完整可用的快照
    assert con.execute("SELECT COUNT(*) FROM trade_log").fetchone()[0] == 1
    con.close()
    assert backup.make_backup(min_interval=600) is None                                      # 刚备份过,跳过
    # 超过保留数量时清理最旧的
    for i in range(5):
        os.utime(backup.make_backup(), (1000 + i, 1000 + i))                                 # 造出不同的旧时间
    backup.prune(keep=3)
    assert len(backup.list_backups()) == 3
    # API:列出与手动创建
    names_before = {b["name"] for b in client.get("/api/backups").json()["items"]}
    r = client.post("/api/backups").json()
    assert r["ok"] and r["name"] not in names_before
    assert r["name"] in {b["name"] for b in client.get("/api/backups").json()["items"]}


def test_old_db_gets_log_triggers_after_migration(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old2.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, etf_code TEXT NOT NULL, date TEXT NOT NULL,
            side TEXT NOT NULL, price REAL NOT NULL, qty REAL NOT NULL, fee REAL NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '');
        INSERT INTO trades(etf_code, date, side, price, qty) VALUES('513100','2024-01-03','buy',1.0,100);
    """)
    con.commit(); con.close()
    monkeypatch.setenv("GP_DB", str(path))
    db.init_db()                                   # 先补 index_point 列,再建日志触发器
    with db.session() as c:
        c.execute("UPDATE trades SET note = 'x' WHERE id = 1")
        c.execute("DELETE FROM trades WHERE id = 1")
        acts = [r["action"] for r in c.execute("SELECT action FROM trade_log ORDER BY id")]
    assert acts == ["update", "delete"]


# ---------- ETF 显示开关 ----------

def test_etf_show_toggle_hides_from_dashboard_but_keeps_pnl(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade())                                   # 513100 -> ndx100,有持仓
    nd = lambda: next(c for c in client.get("/api/dashboard").json()["cards"] if c["index"]["id"] == "ndx100")  # noqa: E731
    assert {e["code"] for e in nd()["etfs"]} >= {"513100"} and nd()["hidden_etfs"] == 0
    before = client.get("/api/dashboard").json()["total"]

    assert client.put("/api/etfs/513100", json={"show": False}).status_code == 200
    card = nd()
    assert "513100" not in {e["code"] for e in card["etfs"]} and card["hidden_etfs"] >= 1
    assert client.get("/api/dashboard").json()["total"] == before              # 隐藏不影响持仓与盈亏汇总
    detail = client.get("/api/indices/ndx100").json()
    assert next(e for e in detail["etfs"] if e["code"] == "513100")["show"] == 0   # 详情接口仍返回,供管理面板使用
    assert len(detail["trades"]) == 1                                          # 交易记录不受影响

    # 只改名称不会把隐藏状态改回去;再显示回来
    client.put("/api/etfs/513100", json={"name": "纳指ETF(改)"})
    assert "513100" not in {e["code"] for e in nd()["etfs"]}
    assert client.put("/api/etfs/513100", json={"show": "1"}).status_code == 200
    assert "513100" in {e["code"] for e in nd()["etfs"]}
    assert client.put("/api/etfs/000000", json={"show": False}).status_code == 404


def test_add_etf_with_show_flag_and_new_etf_defaults_visible(client):
    client.post("/api/refresh")
    r = client.post("/api/etfs", json={"code": "159632", "name": "纳斯达克ETF华安", "index_id": "ndx100", "show": False})
    assert r.status_code == 200
    assert next(e for e in client.get("/api/etfs").json() if e["code"] == "159632")["show"] == 0
    client.post("/api/trades", json=trade(etf_code="512880", index_id="csi300"))   # 买入时自动登记的 ETF 默认显示
    assert next(e for e in client.get("/api/etfs").json() if e["code"] == "512880")["show"] == 1


def test_old_db_without_show_column_is_migrated(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old3.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE indices (id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL, symbol TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE etfs (code TEXT PRIMARY KEY, name TEXT NOT NULL, index_id TEXT NOT NULL REFERENCES indices(id) ON DELETE CASCADE);
        INSERT INTO indices VALUES('csi300','沪深300','zh_sina','sh000300',0);
        INSERT INTO etfs VALUES('510300','沪深300ETF','csi300');
    """)
    con.commit(); con.close()
    monkeypatch.setenv("GP_DB", str(path))
    db.init_db()
    with db.session() as c:
        assert c.execute("SELECT show FROM etfs WHERE code='510300'").fetchone()["show"] == 1   # 旧数据默认显示


# ---------- 不关联指数的 ETF(黄金、债券等) ----------

def test_trade_for_etf_without_index(client):
    client.post("/api/refresh")
    r = client.post("/api/trades", json=trade(etf_code="159934", index_id="none", price=1.0, qty=1000, fee=0))
    assert r.status_code == 200, r.text
    etf = next(e for e in client.get("/api/etfs").json() if e["code"] == "159934")
    assert etf["index_id"] is None and etf["index_name"] is None and etf["show"] == 1   # 登记成功,没有关联指数

    t = client.get("/api/trades").json()["trades"][0]
    assert t["float_pnl"] == pytest.approx(1000.0)                  # ETF 口径照常:现价 2.0
    assert t["index_pnl"] is None and t["deviation"] is None and t["index_buy_close"] is None and t["index_id"] is None
    # 之后可以不再选关联;选同一个"不关联"也行;改选别的指数要报错(不能悄悄改口径)
    assert client.post("/api/trades", json=trade(etf_code="159934", price=1.0, fee=0)).status_code == 200
    assert client.post("/api/trades", json=trade(etf_code="159934", index_id="none", price=1.0)).status_code == 200
    bad = client.post("/api/trades", json=trade(etf_code="159934", index_id="csi300"))
    assert bad.status_code == 400 and "不关联指数" in bad.json()["detail"]
    # 没有指数就没有点位:填了要拒绝
    assert client.post("/api/trades", json=trade(etf_code="159934", index_point=100)).status_code == 400
    # 新代码不选关联会提示可以选"不关联"
    msg = client.post("/api/trades", json=trade(etf_code="518880")).json()["detail"]
    assert "不关联指数" in msg and client.get("/api/etf-info", params={"code": "159934"}).json()["no_index"] is True


def test_totals_index_metrics_only_cover_linked_etfs(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade())                                             # 513100 关联纳指,带指数口径
    only_linked = client.get("/api/trades").json()["summary"]["total"]
    assert only_linked["index_pnl"] is not None and only_linked["unlinked_etfs"] == 0

    client.post("/api/trades", json=trade(etf_code="159934", index_id="none", price=1.0, qty=1000, fee=0))
    s = client.get("/api/trades").json()["summary"]
    tot = s["total"]
    assert tot["unlinked_etfs"] == 1
    assert tot["float_pnl"] == pytest.approx(only_linked["float_pnl"] + 1000)           # ETF 口径含黄金
    assert tot["index_pnl"] == pytest.approx(only_linked["index_pnl"])                  # 指数口径只算有指数的
    assert tot["deviation"] == pytest.approx(only_linked["deviation"])                  # 偏差同理,不被黄金污染
    g = s["by_etf"]["159934"]
    assert g["float_pnl"] == pytest.approx(1000) and g["index_pnl"] is None and g["deviation"] is None
    assert g["realized_index"] is None and g["index_id"] is None


def test_dashboard_lists_unlinked_etfs_and_detail(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(etf_code="159934", index_id="none", price=1.0, qty=1000, fee=0))
    d = client.get("/api/dashboard").json()
    assert [e["code"] for e in d["unlinked_etfs"]] == ["159934"] and d["hidden_unlinked"] == 0
    assert d["unlinked_etfs"][0]["position"]["float_pnl"] == pytest.approx(1000)
    assert all("159934" not in [e["code"] for e in c["etfs"]] for c in d["cards"])       # 不会混进指数卡片

    det = client.get("/api/etfs/159934/detail").json()
    assert det["etf"]["code"] == "159934" and det["index"] is None and len(det["trades"]) == 1
    assert client.get("/api/etfs/000000/detail").status_code == 404

    client.put("/api/etfs/159934", json={"show": False})
    d = client.get("/api/dashboard").json()
    assert d["unlinked_etfs"] == [] and d["hidden_unlinked"] == 1


def test_relink_etf_between_index_and_none(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade())                                              # 513100 -> 纳指
    assert client.put("/api/etfs/513100", json={"index_id": "none"}).status_code == 200
    t = client.get("/api/trades").json()["trades"][0]
    assert t["index_pnl"] is None and t["index_id"] is None                                # 改成不关联后,指数口径消失
    assert client.put("/api/etfs/513100", json={"name": "改名"}).status_code == 200        # 只改名不动关联
    assert next(e for e in client.get("/api/etfs").json() if e["code"] == "513100")["index_id"] is None
    assert client.put("/api/etfs/513100", json={"index_id": "ndx100"}).status_code == 200
    assert client.get("/api/trades").json()["trades"][0]["index_pnl"] is not None          # 改回来,历史盈亏按指数重算
    assert client.put("/api/etfs/513100", json={"index_id": "nope"}).status_code == 400


def test_csv_roundtrip_keeps_no_index_link(client):
    client.post("/api/refresh")
    client.post("/api/trades", json=trade(etf_code="159934", index_id="none", price=1.0, qty=1000, fee=0))
    csv_text = client.get("/api/trades/export.csv").text
    assert "159934" in csv_text and ",none," in csv_text.replace("\r", "")
    new = "date,etf_code,side,price,qty,fee,note,index_id\n2024-01-03,518880,buy,1.0,100,0,,none\n"
    r = client.post("/api/trades/import", content=new.encode(), headers={"Content-Type": "text/csv"})
    assert r.status_code == 200, r.text
    assert next(e for e in client.get("/api/etfs").json() if e["code"] == "518880")["index_id"] is None


def test_old_db_etfs_not_null_index_is_rebuilt(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old4.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE indices (id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL, symbol TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE etfs (code TEXT PRIMARY KEY, name TEXT NOT NULL, index_id TEXT NOT NULL REFERENCES indices(id) ON DELETE CASCADE, show INTEGER NOT NULL DEFAULT 1);
        INSERT INTO indices VALUES('csi300','沪深300','zh_sina','sh000300',0);
        INSERT INTO etfs VALUES('510300','沪深300ETF','csi300',0);
    """)
    con.commit(); con.close()
    monkeypatch.setenv("GP_DB", str(path))
    db.init_db()
    db.init_db()                                                    # 重复启动不应出错
    with db.session() as c:
        row = c.execute("SELECT * FROM etfs WHERE code='510300'").fetchone()
        assert (row["name"], row["index_id"], row["show"]) == ("沪深300ETF", "csi300", 0)   # 数据与隐藏状态原样保留
        c.execute("INSERT INTO etfs(code, name, index_id) VALUES('159934','黄金ETF',NULL)")   # 现在允许为空
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='etfs_old'").fetchone()
