import pytest

from app.drawdown import Series, analyze, match_tier, next_tier

TIERS = [{"drawdown": -10, "add_pct": 10}, {"drawdown": -20, "add_pct": 30}, {"drawdown": -15, "add_pct": 20}]


def make(closes, start="2024-01-01"):
    from datetime import datetime, timedelta
    d0 = datetime.strptime(start, "%Y-%m-%d")
    return Series([((d0 + timedelta(days=i)).strftime("%Y-%m-%d"), c) for i, c in enumerate(closes)])


def test_drawdown_basic():
    s = make([100, 120, 90, 110])
    a = analyze(s, TIERS)
    assert a["ath_close"] == 120 and a["ath_date"] == "2024-01-02"
    assert a["drawdown"] == pytest.approx((110 / 120 - 1) * 100)
    assert a["max_drawdown"] == pytest.approx(-25.0)
    assert a["max_dd_peak_date"] == "2024-01-02" and a["max_dd_trough_date"] == "2024-01-03"
    assert a["days_since_ath"] == 2 and a["trading_days_since_ath"] == 2


def test_at_new_high_has_zero_drawdown_and_no_tier():
    a = analyze(make([100, 110, 120]), TIERS)
    assert a["drawdown"] == 0 and a["days_since_ath"] == 0 and a["tier"] is None
    assert a["next_tier"]["drawdown"] == -10


def test_tier_matching_picks_deepest_hit():
    assert match_tier(-5, TIERS) is None
    assert match_tier(-10, TIERS)["drawdown"] == -10          # 恰好等于也触发
    assert match_tier(-17, TIERS)["drawdown"] == -15
    assert match_tier(-35, TIERS)["drawdown"] == -20
    assert next_tier(-17, TIERS)["drawdown"] == -20
    assert next_tier(-35, TIERS) is None


def test_to_next_tier_distance():
    a = analyze(make([100, 88]), TIERS)  # -12%,已触发 -10,下一档 -15
    assert a["tier"]["drawdown"] == -10 and a["next_tier"]["drawdown"] == -15
    assert a["to_next_tier"] == pytest.approx(3.0)


def test_one_year_high_ignores_older_peak():
    # 一个很早以前的高点(>1 年),近 1 年高点应是后面的
    from app.drawdown import Series as S
    s = S([("2022-01-01", 200), ("2024-01-01", 100), ("2024-06-01", 120), ("2024-12-31", 108)])
    a = analyze(s, TIERS)
    assert a["ath_close"] == 200
    assert a["high_1y"] == 120 and a["drawdown_1y"] == pytest.approx(-10.0)


def test_close_and_dd_on_non_trading_day_use_previous():
    s = make([100, 120, 90])
    assert s.close_on("2024-01-02") == ("2024-01-02", 120)
    assert s.close_on("2024-01-10") == ("2024-01-03", 90)      # 之后取最后一天
    assert s.close_on("2023-12-31") is None                    # 早于序列起点
    assert s.dd_on("2024-01-03") == pytest.approx(-25.0)
    assert s.dd_on("2023-12-31") is None


def test_empty_series():
    assert analyze(Series([]), TIERS) is None


def test_prior_day_series_uses_previous_close_for_us_indices():
    rows = [("2024-01-01", 100.0), ("2024-01-02", 120.0), ("2024-01-03", 90.0)]
    cn, us = Series(rows), Series(rows, prior_day=True)
    assert cn.ref_close("2024-01-03") == ("2024-01-03", 90.0)       # A 股指数:取当天收盘
    assert us.ref_close("2024-01-03") == ("2024-01-02", 120.0)      # 美股指数:买入日之前最近收盘
    assert us.ref_close("2024-01-01") is None                       # 之前没有数据
    assert us.ref_close("2024-01-10") == ("2024-01-03", 90.0)       # 之后的日期取最后一天
    assert us.ref_close("2024-01-02") == ("2024-01-01", 100.0)


def test_dd_ref_with_manual_point():
    s = Series([("2024-01-01", 100.0), ("2024-01-02", 120.0), ("2024-01-03", 90.0)])
    assert s.dd_ref("2024-01-03") == pytest.approx(-25.0)
    assert s.dd_ref("2024-01-03", 108.0) == pytest.approx(-10.0)    # 手填点位相对当时高点 120
    assert s.dd_ref("2024-01-03", 130.0) == 0                       # 高于历史高点 -> 回撤 0
    assert s.dd_ref("2023-12-31", 100.0) is None
