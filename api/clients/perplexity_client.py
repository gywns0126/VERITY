"""
Perplexity Sonar API 공용 클라이언트

모든 Perplexity 호출(분기 리서치, 매크로 이벤트, 실적 요약, 리스크 탐지)이
이 모듈을 경유한다. 호출 카운터·비용을 중앙에서 추적.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional

import requests

from api.chat_hybrid.paid_sources import billing_hold
from api.mocks import mockable
from api.config import PERPLEXITY_API_KEY, PERPLEXITY_MODEL

# Perplexity API 는 OpenAI-compatible chat completions endpoint 사용.
# 기존 "/v1/sonar" 는 404 (존재하지 않는 path) — 공식 endpoint 로 수정.
_API_URL = "https://api.perplexity.ai/chat/completions"

_lock = threading.Lock()
_call_count = 0
_total_cost = 0.0


@mockable("perplexity.sonar")
def call_perplexity(
    query: str,
    system_prompt: str = "",
    max_tokens: int = 2000,
    temperature: float = 0.1,
    *,
    model: Optional[str] = None,
    search_mode: Optional[str] = None,
    search_domain_filter: Optional[list] = None,
    search_recency_filter: Optional[str] = None,
    response_format: Optional[dict] = None,
    caller: str = "clients_pplx",
) -> Dict[str, Any]:
    """Perplexity Sonar API 단일 호출.

    Args:
        search_mode: "web" (default) / "academic" / "sec" — SEC filings 전용 검색
        search_domain_filter: ["sec.gov", "investor.tesla.com"] 등 domain 제한
        search_recency_filter: "hour" / "day" / "week" / "month" / "year"
        model: 호출별 override (default = PERPLEXITY_MODEL = sonar-pro)
        caller: 원장(llm_cost) call_type 라벨. 🚨 2026-08-25 — 8월 419호출 중 416이
            기본값 "clients_pplx" 하나로 뭉쳐 소비자 8곳 중 누가 썼는지 원장으로 구분
            불가했다(시간대 클러스터로 역추정해야 했음). 신규 호출부는 반드시 지정할 것 —
            tests/test_perplexity_caller_labels.py 가 미지정 호출부를 막는다.

    Returns:
        성공: {"content": str, "citations": list, "model": str, "usage": dict}
        실패: {"error": str}
    """
    global _call_count, _total_cost

    if not PERPLEXITY_API_KEY:
        return {"error": "PERPLEXITY_API_KEY 미설정"}

    hold = billing_hold("perplexity")
    if hold:
        return {"status": "billing_hold", "error": hold}

    headers = {
        "Authorization": f"Bearer {PERPLEXITY_API_KEY}",
        "Content-Type": "application/json",
    }
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": query})

    payload: Dict[str, Any] = {
        "model": model or PERPLEXITY_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if search_mode:
        payload["search_mode"] = search_mode
    if search_domain_filter:
        payload["search_domain_filter"] = search_domain_filter
    if search_recency_filter:
        payload["search_recency_filter"] = search_recency_filter
    if response_format:
        payload["response_format"] = response_format

    try:
        resp = requests.post(_API_URL, headers=headers, json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return {"error": str(e)}

    choice = data.get("choices", [{}])[0]
    message = choice.get("message", {})
    usage = data.get("usage", {})

    try:  # 관측 배선 — import 실패해도 본업 무영향
        from api.metadata.llm_cost import log_perplexity
        log_perplexity(data, str(payload.get("model") or ""), caller)
    except Exception:  # noqa: BLE001
        pass

    cost_obj = usage.get("cost", {})
    run_cost = 0.0
    if isinstance(cost_obj, dict):
        run_cost = cost_obj.get("total_cost", 0)
    elif isinstance(cost_obj, (int, float)):
        run_cost = float(cost_obj)

    with _lock:
        _call_count += 1
        _total_cost += run_cost

    content = message.get("content", "")

    try:
        from api.tracing import get_tracer
        get_tracer().log_ai(
            provider="perplexity", model=data.get("model", PERPLEXITY_MODEL),
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            prompt_preview=query[:500], response_preview=content[:500],
            call_type="sonar_search",
        )
    except Exception:
        pass

    return {
        "content": content,
        "citations": data.get("citations", []),
        "model": data.get("model", ""),
        "usage": usage,
    }


def get_session_stats() -> Dict[str, Any]:
    """현재 프로세스의 Perplexity 누적 호출 수·비용."""
    with _lock:
        return {"calls": _call_count, "cost_usd": round(_total_cost, 4)}


def reset_session_stats() -> None:
    """세션 통계 초기화 (테스트용)."""
    global _call_count, _total_cost
    with _lock:
        _call_count = 0
        _total_cost = 0.0
