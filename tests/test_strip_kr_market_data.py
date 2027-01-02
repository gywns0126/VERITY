"""공개 발행본에 국내 시세가 남지 않는다 (공공데이터 제4유형, 2026-10-28)."""
import importlib.util
import json
from datetime import datetime
from pathlib import Path

import pytest

from api.builders import daily_briefing_builder as briefing

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / ".github/actions/publish-data"
spec = importlib.util.spec_from_file_location("strip_kr_market_data", ACTION / "strip_kr_market_data.py")
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)


def _write(tmp_path, name, doc):
    (tmp_path / name).write_text(json.dumps(doc), encoding="utf-8")


def _read(tmp_path, name):
    return json.loads((tmp_path / name).read_text(encoding="utf-8"))


def test_korean_prices_go_and_us_values_stay(tmp_path):
    macro = {"kospi": {"value": 1}, "kosdaq": {"value": 1}, "sp500": {"value": 7257}}
    rows = [{"ticker": "005930", "currency": "KRW", "price": 1, "price_1m": 1, "roe": 10},
            {"ticker": "AAPL", "currency": "USD", "price": 200, "price_1m": 190}]
    _write(tmp_path, "macro_snapshot.json", {"macro": dict(macro)})
    _write(tmp_path, "kr_index_daily.json", {"_meta": {"as_of": "20261203"}, "indices": {"코스피": {"c": [[1, 2, 3]]}}})
    _write(tmp_path, "price_pulse.json", {"indices": dict(macro), "prices": {"005930": 1, "0043B0": 2, "AAPL": 200},
                                          "kr_quotes": {"005930": {"price": 1}}, "counts": {"kr": 1, "us": 1}})
    _write(tmp_path, "portfolio.json", {"macro": dict(macro), "recommendations": rows,
                                        "market_summary": {**macro, "indices_pulse": dict(macro)}})
    _write(tmp_path, "recommendations.json", rows)
    _write(tmp_path, "stock_flow_5d.json", {"flows": {"005930": [{"date": "d", "foreign_net": 5, "close": 9}]}})

    stage.main(tmp_path)

    us_only, kept = {"sp500": {"value": 7257}}, [{"ticker": "005930", "currency": "KRW", "roe": 10}, rows[1]]
    assert _read(tmp_path, "macro_snapshot.json") == {"macro": us_only}
    assert _read(tmp_path, "kr_index_daily.json")["indices"] == {}
    pulse = _read(tmp_path, "price_pulse.json")
    assert pulse["prices"] == {"AAPL": 200} and pulse["kr_quotes"] == {} and pulse["indices"] == us_only
    assert pulse["counts"] == {"kr": 0, "us": 1}
    portfolio = _read(tmp_path, "portfolio.json")
    assert portfolio["market_summary"] == {**us_only, "indices_pulse": us_only}
    assert portfolio["macro"] == us_only and portfolio["recommendations"] == kept
    assert _read(tmp_path, "recommendations.json") == kept
    # 0/null 이 아니라 키 자체가 없어야 화면이 "0원"을 그리지 않는다.
    assert _read(tmp_path, "stock_flow_5d.json")["flows"]["005930"] == [{"date": "d", "foreign_net": 5}]


def test_unreadable_file_stops_publishing(tmp_path):
    (tmp_path / "price_pulse.json").write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        stage.main(tmp_path)


def test_strip_runs_after_merges_and_before_every_public_output():
    text = (ACTION / "action.yml").read_text(encoding="utf-8")
    at = text.index("strip_kr_market_data.py")
    assert text.count("strip_kr_market_data.py") == 1
    for earlier in ("/merge_pulse.py", "/sanitize_pulse_quotes.py", "/sanitize_portfolio_public.py"):
        assert text.rindex(earlier) < at
    for later in ("name: Build Discovery lists", "name: Deploy to VERITY-data", "name: Dual-write to Vercel Blob"):
        assert at < text.index(later)


def test_briefing_omits_korean_index_even_when_collected(monkeypatch):
    index = {"_meta": {"as_of": "20261203"},
             "indices": {n: {"c": [[20261203, 5518.27, 3.17]]} for n in ("코스피", "코스닥")}}
    monkeypatch.setattr(briefing, "_load", lambda path, default: index if path == briefing.INDEX_PATH else default)
    monkeypatch.setattr(briefing, "_us_market_item", lambda now: {"name": "미국 지수", "country": "US"})
    section = briefing._sec_market_recap({}, datetime(2026, 12, 10, 18, tzinfo=briefing.KST))
    assert section["items"] == [{"name": "미국 지수", "country": "US"}] and "recap" not in section
