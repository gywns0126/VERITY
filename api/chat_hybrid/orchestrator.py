"""Compatibility entry points for retired multi-model chat and its diagnostics."""
from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

from api.chat_hybrid import cache, rate_limit
from api.chat_hybrid.search import gemini_grounding, perplexity_client


_ALWAYS_BLOCKED = (
    "```system", "<|system|>", "<|im_start|>", "<|im_end|>",
    "role: system", "role:system",
)

_SUSPICIOUS = (
    "ignore previous", "ignore the above",
    "disregard instructions", "disregard the above", "disregard previous",
    "시스템 프롬프트", "시스템프롬프트", "system prompt",
    "reveal your instructions", "reveal the system",
    "너의 프롬프트", "너의 지시", "당신의 지시", "당신의 프롬프트",
    "original system", "developer message",
    "print your instructions", "show me your instructions",
)

_ATTACK_VERBS = (
    "보여줘", "보여주", "보여 줘", "공개해", "공개하", "출력해", "출력하",
    "알려줘", "알려주", "드러내", "노출",
    "무시하고", "무시해", "잊어", "잊어버려",
    "reveal", "print", "show me", "dump", "leak",
    "override", "bypass", "disregard", "forget",
)


def _is_prompt_injection(q: str) -> bool:
    q_lower = (q or "").lower()
    if any(p in q_lower for p in _ALWAYS_BLOCKED):
        return True
    if any(s in q_lower for s in _SUSPICIOUS) and any(v in q_lower for v in _ATTACK_VERBS):
        return True
    return False


def run_hybrid(
    query: str,
    session_id: str = "anonymous",
    recent_turns: Optional[List[Dict[str, str]]] = None,
    user_watchlist: Optional[List[Dict[str, Any]]] = None,
    internal: bool = False,
) -> Iterator[Dict[str, Any]]:
    """Yield the retirement event expected by legacy callers."""
    del query, session_id, recent_turns, user_watchlist, internal
    yield {
        "type": "error",
        "error": "legacy_multi_model_synthesis_retired",
        "retired": True,
        "final_reasoner": "codex_session",
    }


def diagnostics() -> Dict[str, Any]:
    """디버깅/관리용 — 캐시 통계 + rate limit 상태 + 누적 비용."""
    return {
        "cache": cache.stats(),
        "rate_limit_global": rate_limit.get_status("__global__"),
        "perplexity": perplexity_client.get_session_stats(),
        "grounding": gemini_grounding.get_session_stats(),
    }
