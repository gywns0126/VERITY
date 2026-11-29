import importlib.util
import io
import json
import shutil
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest


VERCEL = Path(__file__).resolve().parents[1] / "vercel-api"
NASDAQ = [
    "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares",
    "CASE|Case new name - Common Stock|Q|N|N|100|N|N",
    "FRESH|Fresh - Common Stock|Q|N|N|100|N|N",
    "File Creation Time: fixture",
]
OTHER = [
    "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol",
    "OTHER.A|Other Inc. - Common Stock|N|OTHER.A|N|100|N|OTHER.A",
    "File Creation Time: fixture",
]


def _load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def packaged(tmp_path, monkeypatch):
    package = tmp_path / "package"
    package.mkdir()
    scripts, api, data = (package / name for name in ("scripts", "api", "data"))
    for directory in (scripts, api, data):
        directory.mkdir()
    shutil.copyfile(VERCEL / "scripts/build_us_stocks.py", scripts / "build_us_stocks.py")
    shutil.copyfile(VERCEL / "api/search.py", api / "search.py")
    catalog = data / "us_stocks.json"
    catalog.write_text(json.dumps([
        {"ticker": "CASE", "name": "Case old name", "name_kr": "테스트회사"},
        {"ticker": "OTHER-A", "name": "Other Inc.", "name_kr": "별칭회사"},
        {"ticker": "FRESH", "name": "Fresh", "name_kr": "  "},
        {"ticker": "LEFT", "name": "Removed listing", "name_kr": "상장폐지예시"},
        None,
    ], ensure_ascii=False), encoding="utf-8")
    network = Mock(side_effect=AssertionError("External requests are outside this test"))
    monkeypatch.setattr(urllib.request, "urlopen", network)
    builder = _load(scripts / "build_us_stocks.py")
    network.assert_not_called()
    return builder, api / "search.py", catalog


def _search(api, query):
    req = SimpleNamespace(path="/api/search?" + urlencode({"q": query, "market": "us"}),
                          wfile=io.BytesIO(), send_response=Mock(), send_header=Mock(), end_headers=Mock())
    api.handler.do_GET(req)
    req.send_response.assert_called_once_with(200)
    return json.loads(req.wfile.getvalue())


def test_builder_retains_existing_aliases_in_real_search(packaged, monkeypatch):
    builder, search_file, catalog = packaged
    monkeypatch.setattr(builder, "fetch", Mock(side_effect=[NASDAQ, OTHER]))

    builder.main()

    search = _load(search_file)
    monkeypatch.setattr(search, "_load", lambda: [])
    rows = json.loads(catalog.read_text(encoding="utf-8"))
    assert [row["ticker"] for row in rows] == ["CASE", "FRESH", "OTHER-A"]
    assert "name_kr" not in rows[1]
    assert _search(search, "테스트회사") == [rows[0]]
    assert _search(search, "테스트") == [rows[0]]
    assert _search(search, "별칭회사") == [rows[2]]
    assert _search(search, "case") == [rows[0]]
    assert _search(search, "상장폐지예시") == []
    assert rows[0]["name"] == "Case new name"
    assert rows[2]["yf"] == "OTHER-A"


@pytest.mark.parametrize("responses", [
    [[], OTHER],
    [NASDAQ, OTHER[:1]],
    [NASDAQ, OSError("provider unavailable")],
])
def test_failed_or_empty_provider_leaves_current_catalog_intact(packaged, monkeypatch, responses):
    builder, _, catalog = packaged
    original = catalog.read_bytes()
    monkeypatch.setattr(builder, "fetch", Mock(side_effect=responses))

    with pytest.raises((OSError, ValueError)):
        builder.main()

    assert catalog.read_bytes() == original


def test_invalid_existing_catalog_is_not_overwritten(packaged, monkeypatch):
    builder, _, catalog = packaged
    original = b'{"unexpected": []}'
    catalog.write_bytes(original)
    monkeypatch.setattr(builder, "fetch", Mock(side_effect=[NASDAQ, OTHER]))

    with pytest.raises(ValueError):
        builder.main()

    assert catalog.read_bytes() == original


def test_first_build_without_existing_catalog(packaged, monkeypatch):
    builder, _, catalog = packaged
    catalog.unlink()
    monkeypatch.setattr(builder, "fetch", Mock(side_effect=[NASDAQ, OTHER]))

    builder.main()

    rows = json.loads(catalog.read_text(encoding="utf-8"))
    assert [row["ticker"] for row in rows] == ["CASE", "FRESH", "OTHER-A"]
    assert all("name_kr" not in row for row in rows)


def test_partial_write_does_not_replace_catalog(packaged, monkeypatch):
    builder, _, catalog = packaged
    original = catalog.read_bytes()
    monkeypatch.setattr(builder, "fetch", Mock(side_effect=[NASDAQ, OTHER]))

    def write_failure(_rows, output, **_kwargs):
        output.write("[")
        raise OSError("disk write failed")

    monkeypatch.setattr(builder.json, "dump", write_failure)
    with pytest.raises(OSError):
        builder.main()

    assert catalog.read_bytes() == original
    assert list(catalog.parent.iterdir()) == [catalog]
