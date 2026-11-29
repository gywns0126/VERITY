"""Production-mode clients, offline transports and shared cache behavior."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from api import config
from api.clients import perplexity_client as batch
from api.collectors import newsapi_client as news
from api.chat_hybrid import orchestrator
from api.chat_hybrid.search import perplexity_client as hybrid


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(config, "VERITY_MODE", "prod")
    monkeypatch.setattr(batch, "PERPLEXITY_API_KEY", "test-only")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "test-only")
    post = Mock(side_effect=requests.ConnectionError("offline fixture"))
    get = Mock(side_effect=requests.ConnectionError("offline fixture"))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(news._SESSION, "get", get)
    return post, get


def test_batch_and_both_hybrid_clients_hold_before_post(production):
    post, _ = production
    expected_stats = batch.get_session_stats()
    result = batch.call_perplexity("public query", caller="offline_validation")
    post.assert_not_called()
    assert result["status"] == "billing_hold" and result["error"]
    assert batch.get_session_stats() == expected_stats

    deployed_path = Path(__file__).resolve().parents[1] / "vercel-api/api/chat_hybrid/search/perplexity_client.py"
    spec = importlib.util.spec_from_file_location("deployed_hybrid", deployed_path)
    deployed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deployed)
    for client in (hybrid, deployed):
        before = client.get_session_stats()
        result = client.search("public query", complexity="complex")
        post.assert_not_called()
        assert result["ok"] is False and result["status"] == "billing_hold"
        assert client.get_session_stats() == before


def test_newsapi_key_does_not_authorize_overage(production):
    _, get = production
    assert news.get_market_news("test-only") == []
    assert news.get_us_stock_news("TEST", "Example", "test-only") == []
    get.assert_not_called()


def test_retired_chat_preserves_cache_and_never_calls_a_paid_provider(monkeypatch, production):
    post, _ = production
    read, write = Mock(), Mock()
    monkeypatch.setattr(orchestrator.cache, "get", read)
    monkeypatch.setattr(orchestrator.cache, "set_value", write)
    events = list(orchestrator.run_hybrid("example"))
    assert len(events) == 1 and events[0]["retired"] is True
    post.assert_not_called()
    read.assert_not_called()
    write.assert_not_called()


def test_free_news_still_reaches_sentiment_when_newsapi_is_held(production, monkeypatch):
    from api.collectors import news_sentiment

    monkeypatch.setattr(config, "NEWS_API_KEY", "test-only")
    monkeypatch.setattr(news_sentiment.time, "sleep", lambda seconds: None)
    headline = {"title": "Example reports growth", "url": "https://example.org/filing",
                "source": "Example RSS"}
    rss = Mock(return_value=[headline])
    monkeypatch.setattr(news_sentiment, "_fetch_google_news_rss", rss)
    result = news_sentiment.get_stock_sentiment("Example", market="US", ticker="TEST")
    assert rss.call_count == 3
    assert any(item["title"] == headline["title"] for item in result["detail"])
    production[1].assert_not_called()
