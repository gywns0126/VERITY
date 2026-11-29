import json
import runpy
from pathlib import Path
from unittest.mock import Mock

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "vercel-api" / "scripts" / "build_stock_list.py"
build_stock_list = runpy.run_path(str(SCRIPT))["build_stock_list"]


def test_both_exchanges_are_available_to_search(tmp_path):
    provider = Mock()
    provider.get_market_ticker_list.side_effect = [["005930"], ["257720"]]
    provider.get_market_ticker_name.side_effect = ["삼성전자", "실리콘투"]
    target = tmp_path / "krx_stocks.json"

    assert build_stock_list(provider, target) == 2
    assert json.loads(target.read_text()) == [
        {"ticker": "005930", "name": "삼성전자", "market": "KOSPI", "yf": "005930.KS"},
        {"ticker": "257720", "name": "실리콘투", "market": "KOSDAQ", "yf": "257720.KQ"},
    ]


@pytest.mark.parametrize("second_market,second_name,error", [
    ([], "실리콘투", ValueError),
    (["257720"], "", ValueError),
    (TimeoutError(), "실리콘투", TimeoutError),
])
def test_partial_download_preserves_previous_search_index(tmp_path, second_market, second_name, error):
    provider = Mock()
    provider.get_market_ticker_list.side_effect = [["005930"], second_market]
    provider.get_market_ticker_name.side_effect = ["삼성전자", second_name]
    target = tmp_path / "krx_stocks.json"
    target.write_bytes(b'[{"ticker":"prior"}]')

    with pytest.raises(error):
        build_stock_list(provider, target)
    assert target.read_bytes() == b'[{"ticker":"prior"}]'
