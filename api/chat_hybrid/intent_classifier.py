"""Compatibility classifier for the retired chat service."""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional


_FALLBACK = {
    "intent_type": "hybrid",
    "related_tickers": [],
    "complexity": "simple",
    "needs_perplexity": True,
    "needs_gemini_grounding": False,  # 비용 절감
    "reason": "classifier fallback",
    "_source": "fallback",
}


def _cache_key(query: str) -> str:
    """정규화된 쿼리 해시 — 3단 캐시의 종목뉴스 / perplexity 캐시 키로 사용."""
    norm = re.sub(r"\s+", " ", query).strip().lower()
    norm = re.sub(r"[?!.,]", "", norm)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def classify(query: str, recent_turns: Optional[List[str]] = None) -> Dict[str, Any]:
    """Return the historical cache key and classification status."""
    query = (query or "").strip()
    if not query:
        return {**_FALLBACK, "cache_key": _cache_key(""), "_source": "empty_query"}

    return {**_FALLBACK, "cache_key": _cache_key(query), "needs_perplexity": False,
            "needs_gemini_grounding": False, "_source": "disabled_by_policy"}
