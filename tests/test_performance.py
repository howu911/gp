import pytest
from fastapi.testclient import TestClient

from app import market, performance
from app.drawdown import Series
from app.main import app
from tests.test_api import idx_rows


def npv(flows, r):
    from datetime import date
    d0 = min(date.fromisoformat(d) for d, _ in flows)
    return sum(a / (1 + r) ** ((date.fromisoformat(d) - d0).days / 365) for d, a in flows)


def test_xirr_known_values():
    assert performance.xirr([("2023-01-01", -100), ("2024-01-01", 110)]) == pytest.approx(0.10, abs=1e-6)
    assert performance.xirr([("2023-01-01", -100), ("2024-01-01", 80)]) == pytest.approx(-0.20, abs=1e-6)
    flows = [("2022-01-01", -100), ("2022-07-01", -100), ("2023-03-15", 60), ("2024-01-01", 190)]
    r = performance.xirr(flows)
    assert r is not None and abs(npv(flows, r)) < 1e-6                           # 多笔不规则现金流:净现值为 0


def test_xirr_none_cases():
    assert performance.xirr([]) is None
    assert performance.xirr([("2023-01-01", -100)]) is None
    assert performance.xirr([("2023-01-01", -100), ("2023-06-01", -50)]) is None            # 只有流出
    assert performance.xirr([("2023-01-01", -100), ("2023-01-01", 120)]) is None            # 同一天,无法年化
    assert performance.xirr([("2024-01-01", -100), ("2024-01-02", 200)]) is None            # 1 天翻倍:年化超出上限


def row(date, side, price, qty, fee=0.0, code="513100", id=1):
    return {"id": id, "date": date, "side": side, "price": price, "qty": qty, "fee": fee, "etf_code": code}


def test_scope_xirr_hold_and_sold():
    s = {"513100": Series([("2023-01-01", 1.0), ("2024-01-01", 1.1)])}
    held = performance.scope_xirr([row("2023-01-01", "buy", 1.0, 1000)], s)
    assert held["xirr"] == pytest.approx(10.0, abs=1e-4) and held["xirr_days"] == 365   # 期末市值 = 最新收盘 × 持仓
    fee = performance.scope_xirr([row("2023-01-01", "buy", 1.0, 1000, fee=10)], s)
    assert fee["xirr"] < held["xirr"]                                                    # 手续费拉低年化
    sold = performance.scope_xirr([row("2023-01-01", "buy", 1.0, 1000, id=1), row("2024-01-01", "sell", 1.2, 1000, id=2)], s)
    assert sold["xirr"] == pytest.approx(20.0, abs=1e-4)                                 # 全部卖出:只看已发生的现金流
    assert performance.scope_xirr([], s)["xirr"] is None
    assert performance.scope_xirr([row("2023-01-01", "buy", 1.0, 1000, code="999999")], s)["xirr"] is None   # 持仓无行情


def test_curve_replay():
    s = {"513100": Series([("2024-01-02", 1.0), ("2024-01-03", 1.2), ("2024-01-04", 1.5)])}
    rows = [row("2024-01-02", "buy", 1.0, 1000, fee=5, id=1), row("2024-01-04", "sell", 1.4, 400, fee=2, id=2)]
    c = performance.curve(rows, s)
    assert c["dates"] == ["2024-01-02", "2024-01-03", "2024-01-04"]
    assert c["value"] == [1000.0, 1200.0, 900.0]                                     # 最后一天持仓 600 份 × 1.5
    assert c["invested"] == [1005.0, 1005.0, 1005.0 - (560 - 2)]                      # 卖出收回 560-2
    assert c["pnl"] == [-5.0, 195.0, pytest.approx(900 - 447.0)]
    assert performance.curve([], s) == {"dates": [], "value": [], "invested": [], "pnl": []}
    early = performance.curve([row("2023-12-01", "buy", 1.0, 100)], s)               # 成交日早于行情:先按成交价估
    assert early["dates"][0] == "2023-12-01" and early["value"][0] == 100.0 and early["pnl"][0] == 0.0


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


def test_api_summary_has_xirr_and_curve(client):
    assert client.get("/api/portfolio/curve").json() == {"dates": [], "value": [], "invested": [], "pnl": []}
    assert client.get("/api/trades").json()["summary"]["total"]["xirr"] is None
    t = {"etf_code": "513100", "date": "2023-01-04", "side": "buy", "price": 1.0, "qty": 1000, "fee": 0}
    assert client.post("/api/trades", json=t).status_code == 200
    s = client.get("/api/trades").json()["summary"]
    assert s["total"]["xirr"] == pytest.approx(100.0, abs=1e-3) and s["total"]["xirr_days"] == 365   # 1.0 -> 2.0 恰一年
    assert s["by_etf"]["513100"]["xirr"] == pytest.approx(100.0, abs=1e-3)
    assert s["by_index"]["ndx100"]["xirr"] == pytest.approx(100.0, abs=1e-3)
    d = client.get("/api/dashboard").json()
    assert d["total"]["xirr"] == pytest.approx(100.0, abs=1e-3)
    c = client.get("/api/portfolio/curve").json()
    assert c["dates"] == ["2023-01-04", "2024-01-04"] and c["pnl"] == [0.0, 1000.0] and c["value"] == [1000.0, 2000.0]
