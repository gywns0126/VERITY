"""Compatibility responses for retired Gemini grounding."""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def search(query: str, max_tokens: int = 500, tickers: Optional[List[str]] = None) -> Dict[str, Any]:
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "빈 쿼리", "latency_ms": 0}

    return {"ok": False, "status": "disabled_by_policy",
            "error": "Gemini API 사용 중단 (사용자 정책)", "latency_ms": 0}


def get_session_stats() -> Dict[str, Any]:
    return {"calls": 0, "cost_usd": 0.0}


def reset_session_stats() -> None:
    """Retained for callers that reset per-session stats."""
