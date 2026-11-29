import pytest

from app.drawdown import Series
from app.ledger import OversellError, compute_trades, summarize, validate_trades

# 指数:1/1=1000, 1/2=1100(新高), 1/3=990, 1/4=1210
INDEX = Series([("2024-01-01", 1000), ("2024-01-02", 1100), ("2024-01-03", 990), ("2024-01-04", 1210)])
ETF_INDEX = {"E1": "idx"}
SERIES = {"idx": INDEX}


def T(id, date, side, price, qty, fee=0.0, etf="E1"):
    return {"id": id, "etf_code": etf, "date": date, "side": side, "price": price, "qty": qty, "fee": fee, "note": ""}


def run(trades, latest=1.5):
    rows = compute_trades(trades, {"E1": latest}, ETF_INDEX, SERIES)
    return {r["id"]: r for r in rows}, rows


def test_single_buy_both_pnls_and_deviation():
    # 在 1/3 以 1.0 买 1000 份,手续费 5;ETF 现价 1.5;指数 990 -> 1210
    r, _ = run([T(1, "2024-01-03", "buy", 1.0, 1000, 5)])
    b = r[1]
    assert b["cost"] == pytest.approx(1005)
    assert b["float_pnl"] == pytest.approx(1500 - 1005)
    assert b["float_pnl_pct"] == pytest.approx(495 / 1005 * 100)
    assert b["index_buy_close"] == 990 and b["index_now_close"] == 1210
    assert b["index_ret_pct"] == pytest.approx((1210 / 990 - 1) * 100)
    assert b["index_pnl"] == pytest.approx(1000 * (1210 / 990 - 1))      # 按投入金额(不含手续费)
    assert b["deviation"] == pytest.approx(b["float_pnl"] - b["index_pnl"])
    assert b["dd_at_buy"] == pytest.approx((990 / 1100 - 1) * 100)


def test_buy_on_non_trading_day_uses_previous_close():
    r, _ = run([T(1, "2024-01-06", "buy", 1.0, 100)])   # 之后无数据 -> 取 1/4
    assert r[1]["index_buy_date"] == "2024-01-04" and r[1]["index_buy_close"] == 1210
    r, _ = run([T(2, "2023-12-31", "buy", 1.0, 100)])   # 早于指数起点 -> 缺失而不是 0
    assert r[2]["index_buy_close"] is None and r[2]["index_pnl"] is None and r[2]["deviation"] is None
    assert r[2]["float_pnl"] is not None                  # ETF 盈亏不受影响


def test_fifo_sell_realized_and_remaining():
    trades = [
        T(1, "2024-01-01", "buy", 1.0, 1000, 10),
        T(2, "2024-01-03", "buy", 2.0, 500, 0),
        T(3, "2024-01-04", "sell", 3.0, 1200, 6),   # 先吃掉第一批 1000,再吃第二批 200
    ]
    r, _ = run(trades, latest=3.0)
    assert r[1]["rem_qty"] == 0 and r[2]["rem_qty"] == pytest.approx(300)
    # 第一批:(3-1)*1000 - 10 - 6*1000/1200 = 1985
    assert r[1]["realized_etf"] == pytest.approx(2000 - 10 - 5)
    # 第二批:(3-2)*200 - 0 - 6*200/1200 = 199
    assert r[2]["realized_etf"] == pytest.approx(200 - 1)
    assert r[3]["realized_etf"] == pytest.approx(r[1]["realized_etf"] + r[2]["realized_etf"])
    # 卖出行也要带指数日期和点位(仪表盘图表标记卖出点用)
    assert r[3]["index_buy_date"] == "2024-01-04" and r[3]["index_buy_close"] == 1210
    # 指数口径:第一批 1000 * (1210/1000 - 1)=210;第二批 200*2.0=400 投入 * (1210/990 - 1)
    assert r[1]["realized_index"] == pytest.approx(1000 * 0.21)
    assert r[2]["realized_index"] == pytest.approx(400 * (1210 / 990 - 1))
    # 第二批剩余 300 份的浮盈:市值 900 - 成本 600
    assert r[2]["float_pnl"] == pytest.approx(300.0)
    assert r[1]["float_pnl"] == 0


def test_oversell_rejected():
    with pytest.raises(OversellError):
        validate_trades([T(1, "2024-01-01", "buy", 1, 100), T(2, "2024-01-02", "sell", 1, 101)])
    # 同一天:按 id 顺序,先买后卖合法
    validate_trades([T(1, "2024-01-01", "buy", 1, 100), T(2, "2024-01-01", "sell", 1, 100)])
    # 先卖后买(日期更早)不合法
    with pytest.raises(OversellError):
        validate_trades([T(1, "2024-01-02", "buy", 1, 100), T(2, "2024-01-01", "sell", 1, 50)])


def test_summary_totals_and_comparisons():
    trades = [T(1, "2024-01-01", "buy", 1.0, 1000), T(2, "2024-01-03", "buy", 1.2, 500)]
    _, rows = run(trades, latest=1.5)
    s = summarize(rows, {"E1": 1.5}, ETF_INDEX, SERIES)
    e = s["by_etf"]["E1"]
    assert e["qty"] == 1500 and e["cost"] == pytest.approx(1600)
    assert e["avg_cost"] == pytest.approx(1600 / 1500)
    assert e["float_pnl"] == pytest.approx(1500 * 1.5 - 1600)
    assert e["last_buy_price"] == 1.2 and e["vs_last_buy_pct"] == pytest.approx((1.5 / 1.2 - 1) * 100)
    assert e["vs_avg_cost_pct"] == pytest.approx((1.5 / (1600 / 1500) - 1) * 100)
    # 指数:1000 投入在 1000 点,600 投入在 990 点;现在 1210
    exp_idx = 1000 * (1210 / 1000 - 1) + 600 * (1210 / 990 - 1)
    assert e["index_pnl"] == pytest.approx(exp_idx)
    assert e["index_vs_last_buy_pct"] == pytest.approx((1210 / 990 - 1) * 100)
    assert s["by_index"]["idx"]["float_pnl"] == pytest.approx(e["float_pnl"])
    assert s["total"]["deviation"] == pytest.approx(e["float_pnl"] - exp_idx)


def test_missing_latest_price_gives_none_not_zero():
    rows = compute_trades([T(1, "2024-01-01", "buy", 1.0, 100)], {}, ETF_INDEX, SERIES)
    s = summarize(rows, {}, ETF_INDEX, SERIES)
    assert rows[0]["float_pnl"] is None
    assert s["total"]["float_pnl"] is None and s["total"]["market_value"] is None


def test_manual_index_point_overrides_close_for_buy_and_sell():
    # 手填买入点位 1000(当日收盘 990),卖出点位 1100(当日收盘 1210)
    b = T(1, "2024-01-03", "buy", 1.0, 1000)
    b["index_point"] = 1000
    s = T(2, "2024-01-04", "sell", 2.0, 400)
    s["index_point"] = 1100
    _, rows = run([b, s], latest=2.0)
    r = {x["id"]: x for x in rows}
    assert r[1]["index_buy_close"] == 1000 and r[1]["index_point_manual"] is True
    assert r[1]["realized_index"] == pytest.approx(400 * (1100 / 1000 - 1))          # 卖出的 400 份按手填点位
    assert r[1]["index_pnl"] == pytest.approx(600 * (1210 / 1000 - 1))              # 剩余 600 份:点位 1000 -> 现在 1210
    assert r[2]["index_buy_close"] == 1100 and r[2]["index_point_manual"] is True   # 卖出行显示卖出点位


def test_prior_day_series_in_ledger():
    us = Series([("2024-01-01", 1000), ("2024-01-02", 1100), ("2024-01-03", 990), ("2024-01-04", 1210)], prior_day=True)
    rows = compute_trades([T(1, "2024-01-03", "buy", 1.0, 1000)], {"E1": 1.5}, ETF_INDEX, {"idx": us})
    assert rows[0]["index_buy_close"] == 1100 and rows[0]["index_buy_date"] == "2024-01-02"
    assert rows[0]["dd_at_buy"] == 0                                                # 1/2 的 1100 就是高点


# ---------- 按成交价折算指数点位 ----------
from app.ledger import estimate_point  # noqa: E402

ETF_S = Series([("2024-01-02", 2.0), ("2024-01-03", 2.2), ("2024-01-04", 2.4)])


def test_estimate_point_scales_reference_close_by_price_over_etf_close():
    # A 股指数:1/3 指数收盘 990,ETF 收盘 2.2;成交价 2.31(高 5%)-> 990 * 2.31/2.2 = 1039.5
    d, p, src = estimate_point(INDEX, ETF_S, "2024-01-03", 2.31)
    assert (d, src) == ("2024-01-03", "est") and p == pytest.approx(990 * 2.31 / 2.2)
    # 成交价恰等于当日收盘 -> 等于参考收盘
    assert estimate_point(INDEX, ETF_S, "2024-01-03", 2.2)[1] == pytest.approx(990)
    # 美股指数(prior_day):参考日取前一天 1/2 收盘 1100,仍按同日 ETF 收盘折算
    us = Series([(d_, c) for d_, c in zip(INDEX.dates, INDEX.closes)], prior_day=True)
    d, p, src = estimate_point(us, ETF_S, "2024-01-03", 2.42)
    assert d == "2024-01-02" and src == "est" and p == pytest.approx(1100 * 2.42 / 2.2)


def test_estimate_point_falls_back_to_close():
    assert estimate_point(INDEX, ETF_S, "2024-01-03", None)[2] == "close"       # 没填成交价
    assert estimate_point(INDEX, None, "2024-01-03", 2.3)[2] == "close"         # 没有 ETF 行情
    far = estimate_point(INDEX, ETF_S, "2024-01-20", 2.3)                       # ETF 行情已落后 16 天,不折算
    assert far[2] == "close" and far[1] == 1210
    assert estimate_point(None, ETF_S, "2024-01-03", 2.3) is None               # 指数没数据
    assert estimate_point(INDEX, ETF_S, "2023-12-30", 2.3) is None              # 早于指数起点


def test_ledger_uses_estimate_and_manual_wins():
    est_trade = T(1, "2024-01-03", "buy", 2.31, 1000)
    man_trade = T(2, "2024-01-03", "buy", 2.31, 1000)
    man_trade["index_point"] = 1000
    rows = compute_trades([est_trade, man_trade], {"E1": 2.4}, ETF_INDEX, SERIES, {"E1": ETF_S})
    r = {x["id"]: x for x in rows}
    assert r[1]["index_point_src"] == "est" and r[1]["index_buy_close"] == pytest.approx(990 * 2.31 / 2.2)
    assert r[1]["index_pnl"] == pytest.approx(2310 * (1210 / (990 * 2.31 / 2.2) - 1))
    assert r[2]["index_point_src"] == "manual" and r[2]["index_buy_close"] == 1000
    # 不传 etf_series 时退回参考收盘,行为和以前一致
    rows = compute_trades([est_trade], {"E1": 2.4}, ETF_INDEX, SERIES)
    assert rows[0]["index_point_src"] == "close" and rows[0]["index_buy_close"] == 990
