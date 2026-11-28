import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import intraday, market
from app.main import app
from tests.test_api import idx_rows


def _quote_fields(name, price, prev, t, n=88):
    f = [""] * n
    f[1], f[3], f[4], f[30] = name, str(price), str(prev), t
    return "~".join(f)


def quote_text(items):
    """items: {腾讯代码: (名称, 现价, 昨收, 时间)} -> 接口原文格式"""
    return "".join(f'v_{c}="{_quote_fields(*v)}";\n' for c, v in items.items())


MINUTE_A = {"code": 0, "data": {"sh000300": {
    "data": {"date": "20261127", "data": ["0930 3909.08 1000 1.0", "0931 3898.01 4000 2.0", "0932 3892.77 3500 3.0"]},
    "qt": {"sh000300": _quote_fields("沪深300", 3892.77, 3900.55, "20261127161409").split("~")}}}}


@pytest.fixture(autouse=True)
def clean_cache():
    intraday._cache.clear()
    yield
    intraday._cache.clear()


def test_code_mapping():
    assert intraday.index_codes("zh_sina", "sh000300") == {"quote": "sh000300", "minute": "sh000300", "us": False}
    assert intraday.index_codes("us_sina", ".NDX") == {"quote": "usNDX", "minute": "us.NDX", "us": True}
    assert intraday.index_codes("other", "x") is None
    assert intraday.etf_codes("513100")["quote"] == "sh513100"
    assert intraday.etf_codes("159915")["quote"] == "sz159915"


def test_parse_quotes_computes_pct_and_formats_time():
    q = intraday.parse_quotes(quote_text({
        "sh000300": ("沪深300", 4063.06, 3900.55, "20261127161409"),
        "usNDX": ("纳斯达克100", 26726.39, 26046.90, "2026-11-27 14:15:59"),
        "sh999999": ("停牌", 0, 0, ""),                       # 无效报价:丢弃
    }))
    assert set(q) == {"sh000300", "usNDX"}
    a = q["sh000300"]
    assert a["name"] == "沪深300" and a["time"] == "2026-11-27 16:14" and a["date"] == "2026-11-27"
    assert a["pct"] == pytest.approx((4063.06 / 3900.55 - 1) * 100) and a["change"] == pytest.approx(162.51)
    assert q["usNDX"]["time"] == "2026-11-27 14:15"


def test_parse_minute_converts_cumulative_volume_and_keeps_prev_close():
    m = intraday.parse_minute(json.dumps(MINUTE_A), "sh000300", False)
    assert m["date"] == "2026-11-27" and m["prev_close"] == 3900.55 and m["name"] == "沪深300"
    # 接口给的是累计量:每分钟量 = 相邻差;首点不画;累计回退(脏数据)不出现负量
    assert m["points"] == [["09:30", 3909.08, 0.0], ["09:31", 3898.01, 3000.0], ["09:32", 3892.77, 0.0]]
    assert m["last"] == 3892.77 and m["pct"] == pytest.approx((3892.77 / 3900.55 - 1) * 100)
    with pytest.raises(ValueError):
        intraday.parse_minute(json.dumps({"code": 0, "data": {}}), "sh000300", False)


def test_is_open_a_share_and_us_sessions():
    bj = lambda s: datetime.fromisoformat(s + "+08:00")                    # noqa: E731
    assert intraday.is_open(False, bj("2026-11-27 10:00")) and not intraday.is_open(False, bj("2026-11-27 16:00"))
    assert not intraday.is_open(False, bj("2026-11-28 10:00"))              # 周六
    assert intraday.is_open(True, bj("2026-11-27 23:00"))                   # 周五晚 = 美股周五交易日
    assert intraday.is_open(True, bj("2026-11-28 02:00"))                   # 周六凌晨仍是周五的美股盘
    assert not intraday.is_open(True, bj("2026-11-28 23:00"))               # 周六晚没有美股
    assert not intraday.is_open(True, bj("2026-11-27 12:00"))


def test_cache_and_stale_fallback(monkeypatch):
    calls = []

    def fake(url):
        calls.append(url)
        return quote_text({"sh000300": ("沪深300", 4000, 3900, "20261127161409")}).encode("gbk")

    monkeypatch.setattr(intraday, "_get", fake)
    monkeypatch.setattr(intraday, "is_open", lambda us, now=None: False)   # 收盘:长缓存
    q1, s1 = intraday.get_quotes(["sh000300"])
    q2, s2 = intraday.get_quotes(["sh000300"])
    assert q1 == q2 and not s1 and not s2 and len(calls) == 1               # 第二次走缓存

    monkeypatch.setattr(intraday, "TTL_CLOSED", 0)                           # 让缓存过期,上游失败 -> 回退旧数据并标记 stale

    def boom(url):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(intraday, "_get", boom)
    q3, s3 = intraday.get_quotes(["sh000300"])
    assert q3 == q1 and s3
    with pytest.raises(RuntimeError):                                         # 从没成功过的品种 -> 抛出,由 API 降级
        intraday.get_quotes(["sh510300"])


# ---------- API ----------
@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("GP_DB", str(tmp_path / "t.db"))
    monkeypatch.setitem(market.INDEX_FETCHERS, "zh_sina", lambda symbol: idx_rows())    # 最高收盘 120
    monkeypatch.setitem(market.INDEX_FETCHERS, "us_sina", lambda symbol: idx_rows())
    monkeypatch.setattr(market, "fetch_etf", lambda code, start=None: [("2024-01-04", 2.0)])
    with TestClient(app) as c:
        c.post("/api/refresh")
        yield c


def fake_upstream(price, prev):
    def get(url):
        if "qt.gtimg.cn" in url:
            codes = url.split("q=")[1].split(",")
            return quote_text({c: (f"名称{c}", price, prev, "20261127161409") for c in codes}).encode("gbk")
        code = url.split("code=")[1]
        d = {"code": 0, "data": {code: {"data": {"date": "20261127", "data": ["0930 %s 100" % price, "0931 %s 300" % price]},
                                         "qt": {code: _quote_fields("某品种", price, prev, "20261127161409").split("~")}}}}
        return json.dumps(d).encode()
    return get


def test_api_quotes_with_live_reference_drawdown(client, monkeypatch):
    monkeypatch.setattr(intraday, "_get", fake_upstream(price=108.0, prev=100.0))   # 日线最高 120 -> 108 距高点 -10%
    d = client.get("/api/quotes").json()
    assert d["ok"] and not d["stale"] and len(d["indices"]) >= 5 and len(d["etfs"]) >= 5
    q = d["indices"]["csi300"]
    assert q["price"] == 108 and q["pct"] == pytest.approx(8.0) and q["date"] == "2026-11-27"
    assert q["live_dd"] == pytest.approx(-10.0) and q["live_tier"]["drawdown"] == -10
    assert q["live_to_next"] == pytest.approx(5.0)                                  # 距 -15 档还差 5 个百分点
    # 实时价创新高 -> 参考回撤为 0,不触发任何档位
    intraday._cache.clear()
    monkeypatch.setattr(intraday, "_get", fake_upstream(price=130.0, prev=125.0))
    q = client.get("/api/quotes").json()["indices"]["csi300"]
    assert q["live_dd"] == pytest.approx(0.0) and q["live_tier"] is None


def test_api_quotes_degrades_when_upstream_down(client, monkeypatch):
    def boom(url):
        raise RuntimeError("down")
    monkeypatch.setattr(intraday, "_get", boom)
    r = client.get("/api/quotes")
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["indices"] == {}
    assert client.get("/api/dashboard").status_code == 200                           # 仪表盘本身不受影响


def test_api_intraday(client, monkeypatch):
    monkeypatch.setattr(intraday, "_get", fake_upstream(price=108.0, prev=100.0))
    d = client.get("/api/intraday", params={"kind": "index", "id": "csi300"}).json()
    assert d["kind"] == "index" and d["name"] == "沪深300" and d["date"] == "2026-11-27"
    assert d["prev_close"] == 100 and d["last"] == 108 and len(d["points"]) == 2 and d["us"] is False
    n = client.get("/api/intraday", params={"kind": "index", "id": "ndx100"}).json()
    assert n["us"] is True                                                             # 美股指数走美股分时接口
    e = client.get("/api/intraday", params={"kind": "etf", "id": "513100"}).json()
    assert e["kind"] == "etf" and e["id"] == "513100"
    assert client.get("/api/intraday", params={"kind": "etf", "id": "000000"}).status_code == 404
    assert client.get("/api/intraday", params={"kind": "index", "id": "nope"}).status_code == 404
    assert client.get("/api/intraday", params={"kind": "bad", "id": "x"}).status_code == 404
    monkeypatch.setattr(intraday, "_cache", {})
    monkeypatch.setattr(intraday, "_get", lambda url: (_ for _ in ()).throw(RuntimeError("down")))
    assert client.get("/api/intraday", params={"kind": "index", "id": "csi300"}).status_code == 502


def test_quotes_skip_hidden_etfs(client, monkeypatch):
    monkeypatch.setattr(intraday, "_get", fake_upstream(price=108.0, prev=100.0))
    assert "513100" in client.get("/api/quotes").json()["etfs"]
    client.put("/api/etfs/513100", json={"show": False})
    intraday._cache.clear()
    assert "513100" not in client.get("/api/quotes").json()["etfs"]          # 隐藏的 ETF 不再请求行情
