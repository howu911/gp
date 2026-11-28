import pytest
from fastapi.testclient import TestClient

from app import db, market, notify, reports, valuation
from app.main import app
from tests.test_api import idx_rows

TS = 1795708800000   # 2026-11-27(北京时间)


def item(code, pe, pb, pe_p, pb_p, level="mid", **kw):
    return {"index_code": code, "pe": pe, "pb": pb, "pe_percentile": pe_p, "pb_percentile": pb_p, "roe": 0.0993,
            "yeild": 0.0296, "bond_yeild": 0.05, "ts": TS, "eva_type": level, **kw}


ITEMS = [item("SH000300", 13.643, 1.3554, 0.7012, 0.2552, "high"), item("NDX", 25.1447, 7.7913, 0.1288, 0.5264, "mid"),
         item("SZ399393", 0, 0.696, 0, 0.0628, "low"), item("HKHSI", 10.0, 1.0, 0.4, 0.35, "high")]


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("GP_DB", str(tmp_path / "t.db"))
    monkeypatch.setitem(market.INDEX_FETCHERS, "zh_sina", lambda symbol: idx_rows())
    monkeypatch.setitem(market.INDEX_FETCHERS, "us_sina", lambda symbol: idx_rows())
    monkeypatch.setattr(market, "fetch_etf", lambda code, start=None: [("2024-01-04", 2.0)])
    monkeypatch.setattr(market, "lookup_fund_name", lambda code: None)
    with TestClient(app) as c:
        yield c


def test_code_mapping():
    assert valuation.danjuan_code("zh_sina", "sh000300") == "SH000300"
    assert valuation.danjuan_code("zh_sina", "sz399006") == "SZ399006"
    assert valuation.danjuan_code("us_sina", ".NDX") == "NDX"
    assert valuation.danjuan_code("us_sina", ".INX") == "SP500"
    assert valuation.danjuan_code("us_sina", ".DJI") is None
    assert valuation.danjuan_code("other", "x") is None


def test_parse_items():
    p = valuation.parse_items(ITEMS + [{"index_code": ""}, {"pe": 1}])
    h = p["SH000300"]
    assert h["date"] == "2026-11-27" and h["pe"] == 13.643 and h["pe_pct"] == 70.12 and h["pb_pct"] == 25.52
    assert h["yield"] == 2.96 and h["roe"] == 9.93 and h["level"] == "high"
    assert p["SZ399393"]["pe"] is None and p["SZ399393"]["pe_pct"] is None and p["SZ399393"]["pb"] == 0.696   # PE=0 表示没有数据
    assert set(p) == {"SH000300", "NDX", "SZ399393", "HKHSI"}
    assert valuation.parse_items([item("X", 1, 1, 0.1, 0.1, "weird")])["X"]["level"] is None


def test_refresh_saves_matching_indices_and_keeps_old_on_failure(client):
    with db.session() as conn:
        r = valuation.refresh(conn, fetch=lambda: valuation.parse_items(ITEMS))
        assert r == {"ok": True, "saved": 2, "error": None}                      # csi300 + ndx100(上证50 等没返回的跳过)
        v = valuation.latest(conn)
        assert set(v) == {"csi300", "ndx100"} and v["csi300"]["level_text"] == "偏高"
        valuation.refresh(conn, fetch=lambda: valuation.parse_items(ITEMS))      # 同一天重复拉取:更新而不是新增
        assert len(valuation.history(conn, "csi300")) == 1

        def boom():
            raise RuntimeError("network down")
        r = valuation.refresh(conn, fetch=boom)
        assert r["ok"] is False and "network down" in r["error"]
        assert set(valuation.latest(conn)) == {"csi300", "ndx100"}               # 旧数据还在
        assert "PE 13.6(分位 70%) PB 1.36(分位 26%) 偏高" == valuation.brief(valuation.latest(conn)["csi300"])
        assert valuation.brief(None) == ""


def test_api_dashboard_detail_and_refresh(client, monkeypatch):
    client.post("/api/refresh")
    d = client.get("/api/dashboard").json()
    assert all(c["valuation"] is None for c in d["cards"])                       # 没有数据时不报错
    assert client.get("/api/indices/csi300").json()["valuation"] is None
    monkeypatch.setattr(valuation, "fetch_all", lambda: valuation.parse_items(ITEMS))
    r = client.post("/api/refresh").json()
    assert r["valuation"]["ok"] and r["valuation"]["saved"] == 2
    d = client.get("/api/dashboard").json()
    cards = {c["index"]["id"]: c for c in d["cards"]}
    assert cards["csi300"]["valuation"]["pe_pct"] == 70.12 and cards["ndx100"]["valuation"]["pe"] == 25.1447
    assert cards["sse"]["valuation"] is None                                     # 不在覆盖范围的指数没有估值
    assert client.get("/api/indices/csi300").json()["valuation"]["pb"] == 1.3554
    assert set(client.get("/api/valuation").json()) == {"csi300", "ndx100"}
    assert len(client.get("/api/valuation/csi300/history").json()) == 1


def test_valuation_failure_does_not_break_refresh(client, monkeypatch):
    def boom():
        raise RuntimeError("blocked")
    monkeypatch.setattr(valuation, "fetch_all", boom)
    r = client.post("/api/refresh").json()
    assert all(x["ok"] for x in r["results"]) and r["valuation"]["ok"] is False


def test_morning_report_includes_valuation(client, monkeypatch):
    monkeypatch.setattr(valuation, "fetch_all", lambda: valuation.parse_items(ITEMS))
    client.post("/api/refresh")
    with db.session() as conn:
        text = reports.build(conn, "morning")
    assert "沪深300" in text and "估值:PE 13.6(分位 70%) PB 1.36(分位 26%) 偏高" in text
