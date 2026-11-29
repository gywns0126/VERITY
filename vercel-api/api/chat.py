"""HTTP compatibility endpoint for retired public chat."""
from http.server import BaseHTTPRequestHandler
import json


# 프롬프트 인젝션 필터 — 2단 구조로 false positive 억제.
#   1) _ALWAYS_BLOCKED — 시스템 프롬프트 문법/역할 마커. 정상 질문에 나올 일 없음.
#   2) _SUSPICIOUS — 공격 어휘 후보. 단독으론 일반 주제에도 등장하므로
#      _ATTACK_VERBS (공개/노출/덮어쓰기 류) 와 공존할 때만 차단.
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


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_POST(self):
        self._json_response(410, {"ok": False, "status": "disabled_by_policy",
                                  "error": "AI 채팅은 사용 중단 상태입니다."})

    def _cors(self):
        # API_ALLOWED_ORIGINS 화이트리스트 — wildcard 금지 (2026-04-25 preflight 감사 BLK-3).
        # 미설정이면 ACAO 헤더 자체를 안 붙여 브라우저가 차단 (fail-closed).
        try:
            from api.cors_helper import resolve_origin  # type: ignore
        except Exception:
            resolve_origin = lambda _o: ""  # noqa: E731
        origin = resolve_origin(self.headers.get("Origin") or "")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _json_response(self, code: int, data: dict):
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
