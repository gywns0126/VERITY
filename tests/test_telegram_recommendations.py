"""Recommendation displays use the saved verdict. Tests never send a message."""
from unittest.mock import Mock

import pytest

from api.intelligence import alert_engine
from api.notifications import telegram, telegram_bot


@pytest.mark.parametrize(("grades", "action", "expected"), [
    ({"recommendation": "WATCH", "verity_brain": {"grade": "BUY"}}, "STRONG_BUY", "watch"),
    ({"recommendation": "AVOID", "display_verdict": {"final": "BUY"}}, "BUY", "none"),
    ({"recommendation": "STRONG_BUY"}, "HOLD", "buy"),
    ({"recommendation": "BUY"}, "HOLD", "buy"),
    ({"display_verdict": {"final": "BUY"}}, "HOLD", "buy"),
    ({"verity_brain": {"grade": "STRONG_BUY"}}, "HOLD", "buy"),
    ({"grade": "WATCH"}, "BUY", "watch"),
    ({"grade": "BUY"}, "HOLD", "buy"),
    ({"recommendation": None, "grade": "BUY"}, "BUY", "none"),
    ({"display_verdict": {}, "grade": "BUY"}, "BUY", "none"),
    ({"recommendation": ["BUY"]}, "STRONG_BUY", "none"),
    ({}, "BUY", "none"),
])
def test_recommendation_query_and_daily_report(monkeypatch, grades, action, expected):
    row = {"name": "Fixture Co", "ticker": "FIX", "timing": {"action": action}, **grades}
    portfolio = {"recommendations": [row]}
    monkeypatch.setattr(telegram_bot, "load_latest_data", lambda: portfolio)
    transport = Mock()
    monkeypatch.setattr(telegram, "send_message", transport)

    answer = telegram_bot.handle_query("오늘 뭐 사야 돼?")
    assert ("🎯 매수 추천" in answer) == (expected == "buy")
    assert ("👀 관찰 종목" in answer) == (expected == "watch")
    assert ("Fixture Co" in answer) == (expected != "none")

    telegram.send_daily_report(portfolio)
    transport.assert_called_once()
    text = transport.call_args.args[0]
    assert ("<b>매수 추천:</b>" in text) == (expected == "buy")
    assert ("Fixture Co" in text) == (expected == "buy")
    assert transport.call_args.kwargs == {"notification_kind": "routine"}


def test_strong_timing_observation_and_buy_action_are_separate():
    def signal(name, **grades):
        return {"name": name, "ticker": name, "timing": {"action": "STRONG_BUY"},
                "multi_factor": {"multi_score": 60}, **grades}

    watch = signal("Monitor", recommendation="WATCH")
    avoided = signal("Avoided", recommendation="AVOID")
    approved = signal("Legacy", display_verdict={"final": "STRONG_BUY"})
    ungraded = signal("Ungraded", recommendation=None, grade="BUY")

    mixed, = alert_engine._check_timing_opportunities([watch, avoided, approved])
    assert mixed["level"] == "INFO" and mixed["category"] == "opportunity"
    assert all(name in mixed["message"] for name in ("Monitor", "Avoided", "Legacy"))
    assert mixed["action"] == "분할 매수 고려 (Legacy)"

    observation, = alert_engine._check_timing_opportunities([avoided, ungraded])
    assert "Avoided" in observation["message"] and "Ungraded" in observation["message"]
    assert observation["action"] is None
    approved["multi_factor"]["multi_score"] = 59
    assert alert_engine._check_timing_opportunities([approved]) == []


def test_missing_metrics_do_not_masquerade_as_observed_scores(monkeypatch):
    missing = {"name": "Missing", "recommendation": "BUY", "multi_factor": None,
               "timing": None, "prediction": {"up_probability": None}}
    zero = {"name": "Zero", "recommendation": "STRONG_BUY", "safety_score": 0,
            "multi_factor": {"multi_score": 0}, "timing": {"timing_score": 0},
            "prediction": {"up_probability": 0}}
    portfolio = {"recommendations": [missing, zero]}
    answer = telegram_bot._answer_recommendations(portfolio)
    assert "안심 미확인 | 종합 미확인" in answer
    assert "타이밍 미확인 | AI상승확률 미확인" in answer
    assert "안심 0점 | 종합 0점" in answer
    assert "타이밍 0점 | AI상승확률 0%" in answer

    transport = Mock()
    monkeypatch.setattr(telegram, "send_message", transport)
    telegram.send_daily_report(portfolio)
    report = transport.call_args.args[0]
    assert "Missing (타이밍 미확인)" in report
    assert "Zero (타이밍 0점)" in report

    missing["recommendation"] = "WATCH"
    watch = telegram_bot._answer_recommendations({"recommendations": [missing]})
    assert "안심 미확인 | 종합 미확인 | 타이밍 미확인" in watch


@pytest.mark.parametrize("value", [None, 0, 67.5])
def test_stock_detail_preserves_missing_observed_and_zero_metrics(value):
    def section(key):
        return {key: value} if value is not None else None

    stock = {"name": "Fixture Co", "display_verdict": {"final": "WATCH"},
             "safety_score": value, "multi_factor": section("multi_score"),
             "timing": section("timing_score"), "prediction": section("up_probability"),
             "flow": section("flow_score"), "technical": section("rsi")}
    if stock["technical"]:
        stock["technical"]["macd_signal"] = value
    result = telegram_bot._answer_stock("Fixture Co", {"recommendations": [stock]})
    points = "미확인" if value is None else f"{value}점"
    probability = "미확인" if value is None else f"{value}%"
    assert "추천: <b>WATCH</b>" in result
    assert f"안심점수: {points}" in result and f"종합점수: {points}" in result
    assert f"<b>타이밍:</b> {points}" in result and f"<b>수급:</b> {points}" in result
    assert f"<b>AI상승확률:</b> {probability}" in result
    observed = "미확인" if value is None else str(value)
    assert f"<b>RSI:</b> {observed} | <b>MACD 신호:</b> {observed}" in result


def test_recommendation_sources_are_visible_without_promoting_monitor(monkeypatch):
    from api.intelligence.daily_actions import compute_daily_actions
    from api.intelligence.display_verdict import apply_display_verdict
    row = {"name": "Fixture", "ticker": "FIX", "recommendation": "BUY",
           "consensus": {"consensus_available": False, "score_source": "flow_fallback"},
           "prediction": {"method": "rule_based", "up_probability": 55}}
    apply_display_verdict(row)
    portfolio = {"recommendations": [row]}
    card = compute_daily_actions(portfolio)["buy"]
    assert card["verdict"] == "BUY" and card["brain_score"] is None
    transport = Mock()
    monkeypatch.setattr(telegram, "send_message", transport)
    telegram.send_daily_report(portfolio)
    answer = telegram_bot._answer_stock("Fixture", portfolio)
    for text in (card["reason"], answer, telegram_bot._answer_recommendations(portfolio),
                 transport.call_args.args[0]):
        assert "수급 점수 대체" in text and "Brain 미채점" in text
    assert "규칙 기반 상승 추정" in answer and "AI상승확률" not in answer
