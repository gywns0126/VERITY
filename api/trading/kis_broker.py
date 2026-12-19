"""
한국투자증권 OpenAPI 브로커 (실전 전용).

REST API 래퍼: 인증(OAuth), 현재가, 호가(10호가), 일봉/분봉 차트,
계좌 잔고 조회, 현금 주문(매수/매도), 주문 체결 조회.

환경변수 (api/config.py 에서 로드):
  KIS_APP_KEY, KIS_APP_SECRET, KIS_ACCOUNT_NO
  KIS_OPENAPI_BASE_URL  (https://openapi.koreainvestment.com:9443)
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

_PROD_URL = "https://openapi.koreainvestment.com:9443"

# ── KIS 연결 circuit breaker (2026-06-18) ─────────────────────────────────────
# 사고: KIS 외부 불통 시 시세/호가/체결 콜이 각 connect timeout(10s)로 직렬 실패 →
#   realtime 12종목×3콜 ≈ 6분 + market/overseas overview 소진 → main.py 10분 watchdog
#   SIGTERM 이 첫 save_portfolio 전 발동 → portfolio 미저장 알림 (6/4·6/10·6/18 재발).
# 메모리 project_kis_realtime_watchdog_2026_06_04 가 예고한 "재발 시 circuit breaker".
# 동작: 연속 연결 실패 N회 → process-wide open(차단). open 중 _get/_post 는 네트워크 시도
#   없이 즉시 raise → 기존 build_*_snapshot except 가 잡아 빠르게 None 반환 → 예산 보호.
#   cooldown 만료 시 half-open(1회 시도 허용). 성공 1회 = 즉시 close(reset).
_KIS_CB_FAIL_THRESHOLD = 3      # 연속 연결 실패 N회 → trip
_KIS_CB_COOLDOWN_S = 60.0       # trip 후 차단 시간 (realtime cron 30분 간격 < cooldown 무관)


class KISCircuitOpen(RuntimeError):
    """KIS 연결 불통 감지 → circuit open. 네트워크 시도 없이 즉시 실패 (watchdog 예산 보호)."""


class KISSharedTokenReadError(RuntimeError):
    """Safe diagnostic for a failed shared-token read on the issuance path."""

    ALLOWED_REASONS = frozenset({
        "http", "connection", "timeout", "invalid_json", "invalid_rows",
        "incomplete_row", "fingerprint_missing", "fingerprint_mismatch",
        "issued_time_invalid", "expiry_time_invalid", "expired_inside_guard", "unknown",
    })

    def __init__(self, reason: str, http_status: Optional[int] = None) -> None:
        self.reason = reason if type(reason) is str and reason in self.ALLOWED_REASONS else "unknown"
        self.http_status = (
            http_status if self.reason == "http" and type(http_status) is int and 100 <= http_status <= 599
            else None
        )
        super().__init__(self.reason)


# 토큰 파일 캐시 경로 — 하루에 1번만 발급받기 위해 디스크에 저장
# GitHub Actions: workspace 내 경로 우선, 로컬: ~/.cache 폴백
_TOKEN_CACHE_DIR = os.environ.get(
    "KIS_TOKEN_CACHE_DIR",
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
)
_TOKEN_CACHE_PATH = os.path.join(_TOKEN_CACHE_DIR, "verity_kis_token.json")

import hashlib  # noqa: E402  (공유 store fingerprint)


# ── KIS 공유 토큰 store publish (GH Actions 단일 발급원, PM 결정 2026-05-31) ──
# RULE 1 단일 발급원 = GH Actions (기존 file-lock 24h 가드로 조율). GH 가 발급 직후
# Supabase kis_shared_token 에 토큰 '값' publish → Railway/Vercel 은 읽기 소비.
# Railway 등 타 subsystem 자체 발급 절대 금지 (5/31 dual-issuer 사고).
def _kis_shared_enabled() -> bool:
    # os.environ 직접 — import 시점 config 상수 캐싱 회피 (runtime/test env 정합).
    flag_on = os.environ.get("KIS_SHARED_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")
    return bool(
        flag_on
        and os.environ.get("SUPABASE_URL", "").strip()
        and os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    )


def _kis_app_key_fp(app_key: str) -> str:
    return hashlib.sha256(app_key.encode("utf-8")).hexdigest()[:12]


def _kis_store_id(broker: str = "operator") -> str:
    """공유 store 행 id. 🚨 오퍼레이터는 반드시 'kis_rest' — 기존 행/소비자와 호환.

    다계좌(PM 2026-08-07)로 키가 늘어도 오퍼레이터 행 id 는 절대 바꾸지 않는다. 바꾸면
    Railway/Vercel 소비자가 전부 토큰을 못 찾고, RULE 1 상 재발급도 못 해 거래가 멈춘다.
    """
    return "kis_rest" if broker == "operator" else f"kis_rest__{broker}"


def _kis_publish_shared_token(token: str, expires_dt, issued_dt, app_key: str,
                              broker: str = "operator") -> None:
    """발급 직후 Supabase upsert — GH 단일 발급원의 SoT. 실패해도 caller(분석) 진행."""
    if not _kis_shared_enabled():
        return
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    try:
        body = {
            "id": _kis_store_id(broker),
            "access_token": token,
            "expires_at": expires_dt.isoformat(),
            "issued_at": issued_dt.isoformat(),
            "app_key_fp": _kis_app_key_fp(app_key),
            "updated_at": datetime.now(KST).isoformat(),
        }
        r = requests.post(
            f"{url}/rest/v1/kis_shared_token",
            headers={
                "apikey": key,
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates",
            },
            params={"on_conflict": "id"},
            json=body,
            timeout=8, allow_redirects=False,
        )
        r.raise_for_status()
        if not 200 <= r.status_code < 300:
            raise RuntimeError("KIS shared publication unconfirmed")
        logger.info("KIS 공유 store publish (issued=%s) — Railway/Vercel 소비 대상", body["issued_at"])
    except Exception as e:
        if os.environ.get("KIS_GIT_ISSUANCE_RESERVATION") == "1":
            raise RuntimeError("KIS shared publication unconfirmed") from None
        logger.warning("KIS 공유 store publish 실패 (GH cache 는 유지): %s", e)


def _kis_load_shared_token(app_key: str, broker: str = "operator", *, fail_closed: bool = False):
    """Supabase 공유 store 에서 최신 유효 토큰 read (GH 소비자용, cutover 완성 2026-06-03).

    배경: cutover(5/31)는 publish(GH→Supabase)만 만들고 GH 소비자 read 경로는 없었음. GH run 은
    actions/cache 파일에만 의존 → 날짜-key immutability 버그(00:03 KST 첫 run 이 당일 key 를 전날
    토큰으로 저장 → 01시 로테이션분이 cache 에 안 들어감)로 만료 토큰 잔존 → 매 run 인증 실패.
    이 함수로 GH 소비자도 Supabase always-latest 를 read → 버그 우회.

    RULE 1: read-only. Strict callers block issuance when the store state cannot be established.
    Returns: (token, expires_dt, issued_dt) 또는 None.
    """
    if not _kis_shared_enabled():
        return None
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    response = None
    http_status = None
    try:
        response = requests.get(
            f"{url}/rest/v1/kis_shared_token",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            params={
                "id": f"eq.{_kis_store_id(broker)}",
                "select": "access_token,expires_at,issued_at,app_key_fp",
                "limit": "1",
            },
            timeout=8,
        )
        response.raise_for_status()
        try:
            rows = response.json()
        except ValueError:
            raise KISSharedTokenReadError("invalid_json") from None
        if not isinstance(rows, list) or (rows and not isinstance(rows[0], dict)):
            raise KISSharedTokenReadError("invalid_rows") from None
        if not rows:
            return None
        row = rows[0]
        token = row.get("access_token")
        expires_str = row.get("expires_at")
        if not isinstance(token, str) or not token.strip() or not expires_str:
            raise KISSharedTokenReadError("incomplete_row") from None
        # app_key 일치 검증 (타 계정 토큰 사용 차단)
        fp = row.get("app_key_fp")
        if fail_closed and not fp:
            raise KISSharedTokenReadError("fingerprint_missing") from None
        if fp and fp != _kis_app_key_fp(app_key):
            raise KISSharedTokenReadError("fingerprint_mismatch") from None
        try:
            expires_dt = datetime.fromisoformat(expires_str)
        except (TypeError, ValueError):
            raise KISSharedTokenReadError("expiry_time_invalid") from None
        if expires_dt.tzinfo is None:
            raise KISSharedTokenReadError("expiry_time_invalid") from None

        issued_str = row.get("issued_at") or ""
        try:
            issued_dt = datetime.fromisoformat(issued_str) if issued_str else None
        except (TypeError, ValueError):
            raise KISSharedTokenReadError("issued_time_invalid") from None
        now = datetime.now(KST)
        if fail_closed:
            # Issuers need an authoritative timestamp even when their checkout is stale.
            if issued_dt is None or issued_dt.tzinfo is None or issued_dt > now:
                raise KISSharedTokenReadError("issued_time_invalid") from None
            if now >= expires_dt and now - issued_dt < timedelta(hours=24):
                raise KISSharedTokenReadError("expired_inside_guard") from None
        if now >= expires_dt:
            return None  # 만료 토큰 — 사용 X
        return (token.strip(), expires_dt, issued_dt)
    except KISSharedTokenReadError as error:
        reason = error.reason
    except requests.HTTPError as error:
        reason = "http"
        failed_response = error.response if error.response is not None else response
        http_status = getattr(failed_response, "status_code", None)
    except requests.Timeout:
        reason = "timeout"
    except requests.ConnectionError:
        reason = "connection"
    except Exception:
        reason = "unknown"

    if fail_closed:
        raise KISSharedTokenReadError(reason, http_status) from None
    logger.warning("KIS 공유 store read 실패 (file cache fallback 유지): %s", reason)
    return None


def _kis_shared_fp_conflict(app_key: str, broker: str = "operator") -> Optional[str]:
    """같은 slug 의 공유 store 에 **다른 앱키로 발급된 유효 토큰**이 있으면 그 지문을 돌려준다.

    🚨 2026-08-09 신설 — RULE 1 잠재 구멍. `_kis_load_shared_token` 은 app_key_fp 불일치를
      "행 없음" 과 똑같이 None 으로 돌려준다. 그래서 호출부가 구분하지 못하고 **발급 경로로
      흘러간다.** 지금 그걸 막는 건 파일 락 하나뿐인데, 락이 굳으면(2026-08-09 글롭 미매칭
      사고) 24h 가드가 항상 통과해 두 번째 토큰이 나간다.

      slug 는 계정 1개에 대응한다(store 행 id = kis_rest__<slug>). 같은 slug 인데 env 앱키가
      store 와 다르다 = ① 내 키가 stale 이거나 ② 같은 계좌에 등록된 두 번째 앱이다.
      **둘 다 발급하면 안 된다** — ①은 쓸모없는 토큰이고 ②는 그 계좌 하루 2토큰이다.
      (다중 계좌는 slug 를 나눠 각자 버킷을 갖는다 — 0928af2 설계. 이 검사와 충돌하지 않는다.)

    실측 배경: 로컬 .env 지문 c72f47d5d28e ≠ GH 발급분 728e2190409c (2026-08-09).
    Returns: 충돌 시 store 쪽 지문, 아니면 None(행 없음·만료·일치 전부 포함).
    """
    if not _kis_shared_enabled() or not app_key:
        return None
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    try:
        r = requests.get(
            f"{url}/rest/v1/kis_shared_token",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            params={"id": f"eq.{_kis_store_id(broker)}",
                    "select": "expires_at,app_key_fp", "limit": "1"},
            timeout=8,
        )
        r.raise_for_status()
        rows = r.json()
    except Exception as e:  # noqa: BLE001 — store 미도달로 발급을 막지는 않는다(가용성)
        logger.warning("KIS 공유 store fp 대조 실패: %s", e)
        return None
    if not rows:
        return None
    fp = (rows[0].get("app_key_fp") or "").strip()
    exp = (rows[0].get("expires_at") or "").strip()
    if not fp or fp == _kis_app_key_fp(app_key):
        return None
    try:
        if datetime.now(KST) >= datetime.fromisoformat(exp):
            return None            # 만료분은 충돌 아님 — 새로 받아야 한다
    except (TypeError, ValueError):
        return None
    return fp


class OrderSide(Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(Enum):
    MARKET = "00"
    LIMIT = "00"
    MARKET_OPEN = "01"
    MARKET_CLOSE = "02"
    AFTER_MARKET = "05"
    CONDITION_LIMIT = "06"


@dataclass
class OrderResult:
    success: bool
    order_id: Optional[str] = None
    message: str = ""
    filled_qty: int = 0
    filled_price: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)
    rt_cd: Optional[str] = None

    @classmethod
    def from_order_response(cls, response):
        if not isinstance(response, dict):
            return cls(success=False, message="KIS 주문 응답 형식 미확인")
        code = response.get("rt_cd")
        code = code if isinstance(code, str) and code.isascii() and code.isdigit() else None
        output = response.get("output")
        output = output if isinstance(output, dict) else {}
        output = {key: value for key, value in output.items() if key != "rt_cd"}
        number = output.get("ODNO")
        if isinstance(number, str):
            number = number.strip()
        order_id = (number if isinstance(number, str) and number.isascii()
                    and number.isdigit() and number.strip("0") else None)
        return cls(success=bool(code == "0" and order_id), order_id=order_id, message=response.get("msg1", ""),
                   raw=output, rt_cd=code)


class KISBroker:
    """한국투자증권 OpenAPI REST 래퍼."""

    # ── 연결 circuit breaker 상태 (process-wide, class var) ──
    _cb_consecutive_failures: int = 0
    _cb_open_until: float = 0.0

    @classmethod
    def _cb_check_open(cls) -> None:
        """open 이면 즉시 raise. cooldown 만료 시 half-open(reset 후 1회 시도 허용)."""
        if cls._cb_open_until:
            remaining = cls._cb_open_until - time.monotonic()
            if remaining > 0:
                raise KISCircuitOpen(
                    f"KIS circuit open — 연결 불통 감지({cls._cb_consecutive_failures}연속), "
                    f"{remaining:.0f}s 차단 중 (호출 스킵)"
                )
            # cooldown 만료 → half-open: 카운터/타이머 reset, 1회 실제 시도 허용
            cls._cb_open_until = 0.0
            cls._cb_consecutive_failures = 0

    @classmethod
    def _cb_record_ok(cls) -> None:
        cls._cb_consecutive_failures = 0
        cls._cb_open_until = 0.0

    @classmethod
    def _cb_record_conn_fail(cls) -> None:
        cls._cb_consecutive_failures += 1
        if cls._cb_consecutive_failures >= _KIS_CB_FAIL_THRESHOLD and not cls._cb_open_until:
            cls._cb_open_until = time.monotonic() + _KIS_CB_COOLDOWN_S
            logger.warning(
                "KIS circuit breaker TRIP — %d 연속 연결 실패, %.0fs 차단 "
                "(외부 불통 추정, watchdog 예산 보호)",
                cls._cb_consecutive_failures, _KIS_CB_COOLDOWN_S,
            )

    def __init__(self, cache_only: bool = False, broker: str = "operator"):
        """
        Args:
            cache_only: True 면 신규 토큰 발급 절대 금지. cache 토큰만 사용.
                       cache 없으면 authenticate() RuntimeError raise.
                       2026-05-16 price_pulse 5분 폭주 사고 후 신설.
                       price_pulse 같은 고빈도 consumer 가 신규 발급 source 되는 것 차단.
                       정상 source = kis_token_refresh (KST 23:45 1일 1회) + daily_realtime backup.
        """
        # 🚨 다계좌 (PM 2026-08-07) — 오퍼레이터는 **기존 env 변수명 그대로**. 이름을 바꾸면
        #   배포 env 를 전부 다시 넣어야 하고, 하나라도 빠지면 RULE 1 상 재발급도 못 한다.
        #   추가 계좌만 KIS_APP_KEY__<SLUG> 계열을 쓴다. 키별로 토큰 버킷·락·store 행이 분리되며
        #   1일 1토큰 가드도 **키마다 독립**으로 걸린다(한 키 발급이 다른 키 락을 건드리지 않음).
        self.broker_slug: str = (broker or "operator").strip() or "operator"
        _sfx = "" if self.broker_slug == "operator" else f"__{self.broker_slug.upper()}"
        self.app_key: str = os.environ.get(f"KIS_APP_KEY{_sfx}", "").strip().strip('"')
        self.app_secret: str = os.environ.get(f"KIS_APP_SECRET{_sfx}", "").strip().strip('"')
        raw_acct = os.environ.get(f"KIS_ACCOUNT_NO{_sfx}", "").strip().strip('"').replace("-", "")
        self.account_cano: str = raw_acct[:8] if len(raw_acct) >= 8 else raw_acct
        self.account_prdt: str = raw_acct[8:10] if len(raw_acct) >= 10 else "01"
        self.base_url: str = os.environ.get(
            "KIS_OPENAPI_BASE_URL", _PROD_URL
        ).strip().strip('"').rstrip("/")
        # 토큰 디스크 캐시 — 오퍼레이터는 기존 파일명 그대로(verity_kis_token.json).
        # 키가 섞이면 A 키 토큰으로 B 계좌에 붙는 사고가 나므로 파일부터 분리한다.
        self._cache_path: str = (
            _TOKEN_CACHE_PATH if self.broker_slug == "operator"
            else os.path.join(_TOKEN_CACHE_DIR, f"verity_kis_token__{self.broker_slug}.json")
        )
        self._token: Optional[str] = None
        self._token_expires: Optional[datetime] = None
        self._issued_date: str = ""
        self._last_auth_issued = False
        # 🚨 2026-08-02 RULE 1 이중발급 fix: 워크플로가 KIS_CACHE_ONLY=1 로 소비자를 발급금지(읽기전용)
        #   강제 가능. daily_analysis/daily_analysis_full 이 이 플래그로 순수 소비자화 → 발급자는
        #   kis_token_refresh(주) + daily_realtime(백업) 만 남김 (7/21·6/26 이중발급 실증 대응).
        env_cache_only = os.environ.get("KIS_CACHE_ONLY", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self._cache_only: bool = cache_only or env_cache_only
        self._load_cached_token()

    def _load_cached_token(self) -> None:
        """디스크 캐시에서 토큰을 로드한다. 만료 전이면 그대로 사용, 만료 후라도 issued_date는 기억.

        2026-05-16: 매 단계 print() stderr 추가 — workflow log 에서 즉시 진단 가능.
        (logger.info 가 GH Actions workflow log 에 안 잡혀 5/16 폭주 사고 진단 지연됨)
        """
        import sys
        try:
            with open(self._cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            token = cached.get("access_token", "")
            expires_str = cached.get("expires_at", "")
            app_key = cached.get("app_key", "")
            issued_date = cached.get("issued_date", "")
            if not token:
                print(f"[kis_cache] reject — token empty", file=sys.stderr)
                return
            if not expires_str:
                print(f"[kis_cache] reject — expires_str empty", file=sys.stderr)
                return
            if app_key != self.app_key:
                print("[kis_cache] reject — app_key mismatch", file=sys.stderr)
                return
            expires = datetime.fromisoformat(expires_str)
            self._issued_date = issued_date
            if datetime.now(KST) < expires:
                self._token = token
                self._token_expires = expires
                print(
                    f"[kis_cache] HIT — expires={expires.isoformat(timespec='seconds')} issued={issued_date}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[kis_cache] expired — issued={issued_date} expires={expires.isoformat(timespec='seconds')} now={datetime.now(KST).isoformat(timespec='seconds')}",
                    file=sys.stderr,
                )
        except FileNotFoundError:
            print(f"[kis_cache] file not found: {self._cache_path}", file=sys.stderr)
        except (KeyError, ValueError):
            print("[kis_cache] parse error", file=sys.stderr)
        except Exception:
            print("[kis_cache] unexpected error", file=sys.stderr)

    def _apply_shared_token(self) -> bool:
        """Supabase 공유 store 의 유효 토큰을 self._token 에 적재 (cutover GH 소비자, 2026-06-03).

        RULE 1: read-only — 발급 X. file cache 가 만료/부재일 때 fallback. 유효 토큰 적재 시 True.
        """
        import sys
        loaded = _kis_load_shared_token(self.app_key, self.broker_slug)
        if not loaded:
            return False
        token, expires_dt, issued_dt = loaded
        self._token = token
        self._token_expires = expires_dt
        if issued_dt:
            self._issued_date = issued_dt.strftime("%Y-%m-%d")
        print(
            f"[kis_shared] HIT — Supabase 공유 store 토큰 사용 "
            f"expires={expires_dt.isoformat(timespec='seconds')}",
            file=sys.stderr,
        )
        logger.info("KIS 공유 store read HIT (cutover GH 소비자) — file cache 날짜-key 버그 우회")
        return True

    def _save_cached_token(self) -> None:
        """발급된 토큰을 디스크에 저장 (권한 0600). issued_date 포함.

        2026-05-16: silent fail 금지. print stderr 명시.
        """
        import sys
        try:
            cache_dir = os.path.dirname(self._cache_path)
            if cache_dir:
                os.makedirs(cache_dir, exist_ok=True)
            with open(self._cache_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "access_token": self._token,
                        "expires_at": self._token_expires.isoformat() if self._token_expires else "",
                        "app_key": self.app_key,
                        "issued_date": self._issued_date,
                    },
                    f,
                )
            os.chmod(self._cache_path, 0o600)
            print(
                f"[kis_cache] SAVED — path={_TOKEN_CACHE_PATH} expires={self._token_expires.isoformat(timespec='seconds') if self._token_expires else 'N/A'}",
                file=sys.stderr,
            )
        except Exception as e:
            print(f"[kis_cache] SAVE FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            raise  # silent fail 금지 — 디스크 cache update 실패는 사고 직결

    @property
    def is_configured(self) -> bool:
        return bool(self.app_key and self.app_secret)

    @property
    def has_account(self) -> bool:
        return bool(self.account_cano and len(self.account_cano) == 8)

    @property
    def is_paper(self) -> bool:
        """모의투자 서버 여부 (실전: False, 모의: True)."""
        return _PROD_URL not in self.base_url

    def _tr_id(self, real_id: str) -> str:
        return real_id

    def _base_headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "text/plain",
            "charset": "UTF-8",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
        }

    def _auth_headers(self) -> Dict[str, str]:
        token = self._ensure_token()
        h = self._base_headers()
        h["authorization"] = f"Bearer {token}"
        return h

    def _ensure_token(self) -> str:
        now = datetime.now(KST)
        if self._token and self._token_expires and now < self._token_expires:
            return self._token
        return self.authenticate()

    def authenticate(self, force_refresh: bool = False) -> str:
        """OAuth 접근 토큰 발급 (유효기간 약 24시간).

        🚨 KIS = 1일 1토큰. ABSOLUTE. (memory: project_kis_token_policy)

        Args:
            force_refresh: True면 시작 캐시만 건너뛴다. 24시간 발급 제한은 유지된다.

        KIS는 하루 1개 토큰만 발급 가능. 같은 날 두 번째 발급 = 계좌 제재 위험.

        5중 방어 (2026-05-16 cache-only 추가):
          0) ★ cache-only 모드 (price_pulse 등 고빈도 consumer) — 신규 발급 절대 금지.
             cache 없으면 즉시 RuntimeError. 5/16 5분 폭주 사고 후 신설.
          1) 메모리/디스크 cache — 같은 runner 내 중복 차단
          2) 디스크 재로드 — 다른 runner 의 cache restore 감지
          3) ★ 24h minimum interval 강제 (2026-05-29 23h→24h, 5/27+5/28 사고) —
             cache 토큰 issued_at 기준 24h 이내면 만료 직전이어도 cache 반환.
             자정 트랜지션 race (5/13 00:00,00:01 두 cron 동시 발급 사고) 차단.
          4) ★ 파일 기반 lock (repo commit) — lock 파일에 ISO 시각 기록.
             기존 날짜 비교는 자정 트랜지션 무력. now - lock_time < 24h 면 issued.
             concurrency group 분리된 cron 도 차단.
        """
        import sys
        self._last_auth_issued = False
        now = datetime.now(KST)
        today_str = now.strftime("%Y-%m-%d")

        # 0. cache-only 모드 (price_pulse 등) — 신규 발급 절대 금지
        if self._cache_only:
            if self._token and self._token_expires and now < self._token_expires:
                return self._token
            # 메모리에 없으면 디스크 재로드 시도
            self._load_cached_token()
            if self._token and self._token_expires and now < self._token_expires:
                return self._token
            # 2026-06-03 fix: file cache 만료/부재 시 Supabase 공유 store read (cache_only 경로 완성).
            #   cache_only consumer(price_pulse 등)도 actions/cache 날짜-key immutability 버그로
            #   만료 토큰 잔존 시 KR 가격 yfinance fallback 으로 강등되던 것 우회.
            #   8defc4ff 가 일반(cache_only=False) 경로에만 fallback 추가 → 고빈도 consumer 누락분 보강.
            #   🚨 RULE 1: read-only(발급 X) — 이미 발급된 shared 값 read. cache_only 정신(신규 발급 금지)과
            #   완전 정합. Supabase 없거나 만료면 종전대로 raise.
            if self._apply_shared_token():
                return self._token
            print(
                "[kis_auth] cache_only mode — no valid token, refusing to issue new",
                file=sys.stderr,
            )
            raise RuntimeError(
                "KIS broker cache-only 모드: 유효 cache 토큰 없음. "
                "신규 발급 source (kis_token_refresh / daily_realtime) 가 먼저 발급해야 함."
            )

        # 1. 메모리 유효 토큰
        if not force_refresh and self._token and self._token_expires and now < self._token_expires:
            return self._token

        # Force refresh only bypasses local cache, never the shared 24h issuance guard.
        # Queued workflows can check out a commit preceding another runner's issuance.
        if os.environ.get("KIS_GIT_ISSUANCE_RESERVATION") == "1" and not _kis_shared_enabled():
            raise RuntimeError("KIS issuer shared store is unavailable")
        if _kis_shared_enabled():
            _loaded = _kis_load_shared_token(self.app_key, self.broker_slug, fail_closed=True)
            if _loaded:
                _tok, _exp, _iss = _loaded
                if _iss and _exp and (now - _iss) < timedelta(hours=24) and now < _exp:
                    self._token = _tok
                    self._token_expires = _exp
                    self._issued_date = _iss.strftime("%Y-%m-%d")
                    logger.info("KIS shared-store-first HIT — 최근(<24h) 공유 토큰 재사용, 발급 스킵")
                    return self._token

        # 2. 디스크 재로드
        if not force_refresh:
            self._load_cached_token()
            if self._token and self._token_expires and now < self._token_expires:
                logger.info("KIS 디스크 재로드 → 유효 토큰 발견 (API 호출 차단)")
                return self._token

        # 2.5. ★ minimum interval 가드 (2026-05-13 강화 / 2026-05-22 RULE 1 정정 / 2026-05-29 24h).
        #      cache 토큰의 issued_at = expires_at - 24h.
        #      🚨 KIS = 1일 1토큰(발급 간격 최소 24h) ABSOLUTE. force_refresh 무관 24h 통일.
        #      옛 6h(force_refresh) drift 제거: 21:09 발급 후 force_refresh 가 같은 날
        #      2번째 토큰 발급 가능했던 경로 차단 (5/22 사고 인접 latent bug).
        #      2026-05-29: 23h → 24h. 5/27 00:08+23:08 (간격 23h) / 5/28 22:11 (간격 23h)
        #      매일 알림 사고. PM 결정 옵션 A (가드만 fix).
        self._load_cached_token()
        if self._token and self._token_expires:
            issued_at = self._token_expires - timedelta(hours=24)
            # RULE 1: 발급 간격 최소 24h 고정. 2026-06-11 정정 — 5/29 fix(bec3c7a67)가
            #   docstring/주석/_is_recently_issued 4곳은 23→24 했으나 이 리터럴만 누락(drift).
            interval_h = 24
            if now < issued_at + timedelta(hours=interval_h):
                logger.warning(
                    "KIS %dh minimum interval — issued_at≈%s, now=%s, 차이=%s. "
                    "force_refresh=%s 무시하고 cache 반환.",
                    interval_h,
                    issued_at.isoformat(timespec="seconds"),
                    now.isoformat(timespec="seconds"),
                    now - issued_at,
                    force_refresh,
                )
                return self._token

        # 3. ★ 파일 기반 lock (시각 기반) — 2026-05-22 RULE 1 정정: force_refresh 포함 전 caller 강제.
        #    옛 `not force_refresh` 조건 = force_refresh=True 가 파일 lock(cross-runner truth)을
        #    bypass → fresh runner(빈 cache)에서 2번째 토큰 발급 가능했음. 24h lock 무조건 적용.
        #    (수동 재발급 = data/.kis_issued_date.txt 삭제 escape hatch 유지.)
        # 2026-05-29 RULE 1 정정: hours=23 → 24. 5/27 00:08+23:08 / 5/28 22:11 매일 알림 사고.
        # 23h 가드 = preflight 00:08 + 23:45 cron = 23h37m > 23h 통과 → 2번째 발급 위반.
        # PM 결정 5/29 옵션 A (가드만 fix). cron schedule 변경 보류 → daily_realtime backup 의존.
        if self._is_recently_issued(hours=24):
            # 오늘 이미 발급됨 — 디스크 cache 복원 후 반환 시도
            self._load_cached_token()
            if self._token:
                logger.warning(
                    "KIS 오늘(%s) 이미 발급됨 (daily lock) → cache 토큰 사용",
                    today_str,
                )
                return self._token
            # 2026-06-03 fix: file cache 만료/부재 시 Supabase 공유 store read (cutover GH 소비자 완성).
            #   actions/cache 날짜-key immutability 버그(00:03 첫 run 이 전날 토큰을 당일 key 로 저장 →
            #   01시 로테이션분 미반영)로 만료 토큰 잔존 → 매 run 인증 실패하던 것 우회.
            #   RULE 1: read-only(발급 X) — 이미 발급된 값 read. Supabase 없거나 만료면 종전대로 raise.
            if self._apply_shared_token():
                return self._token
            raise RuntimeError(
                f"KIS 토큰 오늘({today_str}) 이미 발급되었으나 file/공유 store 모두 없음 → "
                "다음 workflow 의 cache restore 대기. "
                "(수동 재발급 원하면 data/.kis_issued_date.txt 삭제 후 실행)"
            )

        if not force_refresh and self._issued_date == today_str:
            if self._token:
                logger.warning(
                    "KIS 토큰 만료 근접이나 오늘(%s) 이미 발급됨 — 기존 토큰 재사용",
                    today_str,
                )
                return self._token
            raise RuntimeError(
                f"KIS 토큰 만료, 오늘({today_str}) 이미 발급 완료 → 재발급 불가. "
                "다음 00:00 KST 자동 갱신 대기."
            )

        if not self.is_configured:
            raise RuntimeError("KIS_APP_KEY / KIS_APP_SECRET 미설정")

        # 🚨 RULE 1 최종 관문 (2026-08-09) — 여기부터가 실제 발급이다.
        #   같은 slug 의 공유 store 에 **다른 앱키로 발급된 유효 토큰**이 있으면 발급하지 않는다.
        #   위 파일 락이 유일한 방어였는데, 락은 커밋 전파에 의존해 stale 해질 수 있다
        #   (8/9 글롭 미매칭으로 이틀 동결된 전례). store 는 cross-runner 실시간 truth 라
        #   락이 굳어도 이 검사는 산다. fail-closed 가 정답 — 못 쓰는 토큰을 더 받느니 멈춘다.
        _conflict = _kis_shared_fp_conflict(self.app_key, self.broker_slug)
        if _conflict:
            raise RuntimeError("KIS 발급 차단 (RULE 1): 공유 store 앱키 불일치")

        if os.environ.get("KIS_GIT_ISSUANCE_RESERVATION") == "1":
            from api.trading.kis_issuance_reservation import reserve_issuance
            with reserve_issuance(self.broker_slug):
                return self._request_new_token(now)
        return self._request_new_token(now)

    def _request_new_token(self, now: datetime) -> str:
        url = f"{self.base_url}/oauth2/tokenP"
        body = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
        }
        resp = requests.post(
            url, json=body, headers=self._base_headers(), timeout=10, allow_redirects=False,
        )
        resp.raise_for_status()
        if resp.status_code != 200:
            raise RuntimeError("KIS provider acceptance unconfirmed")
        data = resp.json()
        token = data["access_token"]
        reserved = os.environ.get("KIS_GIT_ISSUANCE_RESERVATION") == "1"
        if reserved and (not isinstance(token, str) or not token.strip()):
            raise RuntimeError("KIS provider acceptance unconfirmed")
        expires_str = data.get("access_token_token_expired", "")
        if expires_str:
            expiry = datetime.strptime(expires_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        else:
            expiry = now + timedelta(hours=20)
        if reserved:
            accepted = datetime.now(KST)
            if not expires_str or not accepted < expiry <= accepted + timedelta(hours=24, minutes=1):
                raise RuntimeError("KIS provider expiry unconfirmed")
            now = accepted
        self._token = token
        self._token_expires = expiry
        self._last_auth_issued = True
        self._issued_date = now.strftime("%Y-%m-%d")
        logger.info(
            "KIS 토큰 신규 발급 완료 (만료: %s, 발급일: %s)",
            self._token_expires,
            self._issued_date,
        )
        self._save_cached_token()
        self._mark_issued_today()  # ★ 파일 lock 기록 — 같은 날 재발급 차단
        # ★ GH 단일 발급원 — 발급 직후 Supabase 공유 store publish (Railway/Vercel 소비).
        #   KIS_SHARED_TOKEN=1 일 때만. file lock 이 GH 내부 1일 1발급 보장 = publish 도 1/day.
        _kis_publish_shared_token(self._token, self._token_expires, now, self.app_key, self.broker_slug)
        return self._token

    # ── 파일 기반 daily lock (하루 1회 보장) ──

    def _daily_lock_path(self) -> str:
        """git repo commit 가능한 경로 — data/.kis_issued_date.txt.
        workflow 의 'git add data/' 로 자동 포함되어 다음 실행이 checkout 시 받음."""
        # 🚨 오퍼레이터 = 기존 파일명 유지(.kis_issued_date.txt). 워크플로 git add 경로가
        #   이 이름에 묶여 있고, 이름이 바뀌면 락이 propagate 되지 않아 러너마다 재발급한다
        #   (= RULE 1 위반). 추가 계좌만 접미사를 붙이고, 워크플로 git add 도 함께 넓힌다.
        fname = (".kis_issued_date.txt" if self.broker_slug == "operator"
                 else f".kis_issued_date__{self.broker_slug}.txt")
        try:
            from api.config import DATA_DIR
            return os.path.join(DATA_DIR, fname)
        except Exception:
            return os.path.join(os.getcwd(), "data", fname)

    def _is_issued_today(self) -> bool:
        """[deprecated 2026-05-13] 오늘 이미 발급됐는지 lock 파일에서 확인.
        자정 트랜지션에서 무력 (date string 비교 한계). _is_recently_issued() 사용 권장.
        backward compat 로 유지 — kis_token_refresh.yml workflow 호출함.
        """
        try:
            with open(self._daily_lock_path(), "r", encoding="utf-8") as f:
                last = f.read().strip()
            # ISO timestamp 포맷 우선, 실패 시 옛 YYYY-MM-DD 비교 fallback
            if "T" in last:
                last_date = last.split("T", 1)[0]
            else:
                last_date = last
            today = datetime.now(KST).strftime("%Y-%m-%d")
            return last_date == today
        except (FileNotFoundError, OSError):
            return False
        except Exception as e:
            logger.debug("daily lock 읽기 오류: %s", e)
            return False

    def _is_recently_issued(self, hours: int = 24) -> bool:
        """lock 파일 시각 기반 — now - lock_time < hours 이면 True.
        2026-05-13 신규: 자정 트랜지션 race 차단 (5/13 00:00,00:01 두 cron 동시 발급 사고).
        2026-05-29 default 23 → 24: KIS 정책 "발급 간격 최소 24시간" 정합 (5/27+5/28 위반 사고).
        """
        try:
            with open(self._daily_lock_path(), "r", encoding="utf-8") as f:
                last = f.read().strip()
            now = datetime.now(KST)
            # ISO timestamp 포맷
            if "T" in last:
                lock_dt = datetime.fromisoformat(last)
                if lock_dt.tzinfo is None:
                    lock_dt = lock_dt.replace(tzinfo=KST)
                return (now - lock_dt) < timedelta(hours=hours)
            # A legacy date records no time of day. A production issuer must
            # allow 24h after the latest possible issuance on that date.
            if last and len(last) == 10 and last[4] == "-":
                lock_dt = datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=KST)
                if os.environ.get("KIS_GIT_ISSUANCE_RESERVATION") == "1":
                    lock_dt += timedelta(days=1)
                return (now - lock_dt) < timedelta(hours=hours)
            return False
        except (FileNotFoundError, OSError):
            return False
        except Exception as e:
            logger.debug("lock 시각 파싱 오류: %s", e)
            return False

    def _mark_issued_today(self) -> None:
        """발급 성공 직후 호출 — ISO timestamp 기록 (2026-05-13 시각 기반으로 변경)."""
        try:
            p = self._daily_lock_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            now_iso = datetime.now(KST).strftime("%Y-%m-%dT%H:%M:%S+09:00")
            with open(p, "w", encoding="utf-8") as f:
                f.write(now_iso)
            logger.info("KIS lock 기록 (시각 기반): %s", now_iso)
        except Exception as e:
            logger.warning("lock 작성 실패: %s", e)

    def _get(self, path: str, tr_id: str, params: Dict[str, str]) -> Dict[str, Any]:
        self._cb_check_open()
        url = f"{self.base_url}{path}"
        headers = self._auth_headers()
        headers["tr_id"] = self._tr_id(tr_id)
        headers["custtype"] = "P"
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=10)
        except (requests.ConnectionError, requests.Timeout):
            self._cb_record_conn_fail()  # connect/read timeout = KIS 불통 신호
            raise
        resp.raise_for_status()
        self._cb_record_ok()
        payload = resp.json()
        if path.endswith("/trading/inquire-balance"):
            # KIS returns F/M in the response header before the last page.
            marker = resp.headers.get("tr_cont", "").strip().upper()
            if marker not in ("", "D", "E"):
                raise RuntimeError("KIS 잔고 목록 전체 페이지 미확인")
            if not marker and isinstance(payload, dict):
                for key, value in payload.items():
                    if str(key).lower() in ("ctx_area_nk100", "ctx_area_nk200") and str(value or "").strip():
                        raise RuntimeError("KIS 잔고 목록의 마지막 페이지 미확인")
        return payload

    def _post(self, path: str, tr_id: str, body: Dict[str, str]) -> Dict[str, Any]:
        self._cb_check_open()
        url = f"{self.base_url}{path}"
        headers = self._auth_headers()
        headers["tr_id"] = self._tr_id(tr_id)
        headers["custtype"] = "P"
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=10, allow_redirects=False)
        except (requests.ConnectionError, requests.Timeout):
            self._cb_record_conn_fail()
            raise
        if not 200 <= resp.status_code < 300:
            if 400 <= resp.status_code < 500:
                try:
                    rejection = resp.json()
                except ValueError:
                    rejection = None
                if (isinstance(rejection, dict) and isinstance(rejection.get("rt_cd"), str)
                        and rejection["rt_cd"].isascii() and rejection["rt_cd"].isdigit()
                        and int(rejection["rt_cd"]) > 0):
                    return rejection
            raise RuntimeError(f"KIS 주문 응답 미확인 (HTTP {resp.status_code})")
        self._cb_record_ok()
        return resp.json()

    # ──────────────────────────────────────────────
    # 시세 조회
    # ──────────────────────────────────────────────

    def get_current_price(self, ticker: str) -> Dict[str, Any]:
        """현재가 시세 조회. 반환: output dict (stck_prpr 등 50+ 필드)."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            "FHKST01010100",
            {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS inquire-price 실패: {data.get('msg1', data)}")
        return data.get("output", {})

    def get_asking_price(self, ticker: str) -> Dict[str, Any]:
        """호가(10호가) + 예상 체결가 조회. 반환: {output1: 호가, output2: 예상체결}."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
            "FHKST01010200",
            {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS asking-price 실패: {data.get('msg1', data)}")
        return {"output1": data.get("output1", {}), "output2": data.get("output2", {})}

    def get_daily_chart(
        self, ticker: str, start_date: str, end_date: str, period: str = "D"
    ) -> List[Dict[str, Any]]:
        """일/주/월봉 차트. period: D/W/M. 날짜형식: YYYYMMDD."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            "FHKST03010100",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": start_date,
                "FID_INPUT_DATE_2": end_date,
                "FID_PERIOD_DIV_CODE": period,
                "FID_ORG_ADJ_PRC": "0",
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS daily-chart 실패: {data.get('msg1', data)}")
        return data.get("output2", [])

    def get_minute_chart(
        self, ticker: str, time_from: str = "090000", include_prev: str = "N"
    ) -> List[Dict[str, Any]]:
        """분봉 차트 (당일). time_from: HHMMSS."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
            "FHKST03010200",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_HOUR_1": time_from,
                "FID_PW_DATA_INCU_YN": include_prev,
                "FID_ETC_CLS_CODE": "",
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS minute-chart 실패: {data.get('msg1', data)}")
        return data.get("output2", [])

    # ──────────────────────────────────────────────
    # 계좌
    # ──────────────────────────────────────────────

    @staticmethod
    def _holdings_from_response(data: Any) -> List[Dict[str, Any]]:
        if not isinstance(data, dict) or data.get("rt_cd") != "0":
            raise RuntimeError("KIS 잔고 응답 미확인")
        rows = data.get("output1")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise RuntimeError("KIS 잔고 목록 형식 미확인")
        return rows

    def get_balance(self) -> Dict[str, Any]:
        """계좌 잔고 조회. 반환: {holdings: [...], summary: {...}}."""
        if not self.has_account:
            raise RuntimeError("KIS_ACCOUNT_NO 미설정 (8+2자리)")
        data = self._get(
            "/uapi/domestic-stock/v1/trading/inquire-balance",
            "VTTC8434R" if self.is_paper else "TTTC8434R",
            {
                "CANO": self.account_cano,
                "ACNT_PRDT_CD": self.account_prdt,
                "AFHR_FLPR_YN": "N",
                "INQR_DVSN": "02",
                "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "00",
                "OFL_YN": "",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )
        holdings = self._holdings_from_response(data)
        summary = data.get("output2", [{}])
        return {"holdings": holdings, "summary": summary[0] if summary else {}}

    # ──────────────────────────────────────────────
    # 주문
    # ──────────────────────────────────────────────

    def place_order(
        self,
        ticker: str,
        side: OrderSide,
        qty: int,
        price: int = 0,
        order_type: str = "00",
        context: Optional[Dict[str, Any]] = None,
    ) -> OrderResult:
        """
        현금 주문 (매수/매도).
        order_type: "00" 지정가, "01" 시장가, "05" 장후시간외 등.
        price: 시장가 주문 시 0.
        context: Brain 시그널 컨텍스트. {"brain_grade", "brain_score", "regime", "vams_profile", "reason"}
                 — 메타데이터 trade_log 에 함께 기록.
        """
        if not self.has_account:
            return OrderResult(success=False, message="KIS_ACCOUNT_NO 미설정")

        if side == OrderSide.BUY:
            tr_id = "TTTC0802U" if not self.is_paper else "VTTC0802U"
        else:
            tr_id = "TTTC0801U" if not self.is_paper else "VTTC0801U"

        body = {
            "CANO": self.account_cano,
            "ACNT_PRDT_CD": self.account_prdt,
            "PDNO": ticker,
            "ORD_DVSN": order_type,
            "ORD_QTY": str(qty),
            "ORD_UNPR": str(price),
        }

        try:
            data = self._post("/uapi/domestic-stock/v1/trading/order-cash", tr_id, body)
            result = OrderResult.from_order_response(data)
        except Exception as e:
            result = OrderResult(success=False, message=str(e))
        self._log_trade_action(ticker, side, qty, price, context, result)
        return result

    def _log_trade_action(
        self,
        ticker: str,
        side: OrderSide,
        qty: int,
        price: float,
        context: Optional[Dict[str, Any]],
        result: OrderResult,
    ) -> None:
        """주문 요청 결과와 요청 수량·단가를 기록한다."""
        try:
            from api.metadata.user_actions import log_action
            ctx = context or {}
            # context 가 source 명시했으면 그대로, 없으면 KIS_AUTO 기본 (auto_trader / cron 경로)
            source = ctx.get("source", "KIS_AUTO")
            status = "unknown"
            if result.rt_cd == "0" and result.order_id:
                status = "accepted"
            elif result.rt_cd == "1":
                status = "rejected"
            log_action(
                source=source,
                ticker=ticker,
                action="BUY" if side == OrderSide.BUY else "SELL",
                order_status=status,
                order_id=result.order_id,
                execution_mode=({_PROD_URL: "live", "https://openapivts.koreainvestment.com:29443":
                                 "kis_paper"}.get(self.base_url, "unverified")),
                requested_qty=qty,
                requested_price=float(price) if price else None,
                reason=ctx.get("reason") or "KIS 주문 요청",
                brain_grade=ctx.get("brain_grade"),
                brain_score=ctx.get("brain_score"),
                regime=ctx.get("regime"),
                vams_profile=ctx.get("vams_profile"),
            )
        except Exception as e:
            logger.warning("trade_log 기록 실패: %s", type(e).__name__)

    def get_order_history(self, start_date: str = "", end_date: str = "") -> List[Dict[str, Any]]:
        """주문 체결 내역 조회."""
        if not self.has_account:
            raise RuntimeError("KIS_ACCOUNT_NO 미설정")
        now = datetime.now(KST)
        if not start_date:
            start_date = now.strftime("%Y%m%d")
        if not end_date:
            end_date = now.strftime("%Y%m%d")

        data = self._get(
            "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
            "TTTC8001R",
            {
                "CANO": self.account_cano,
                "ACNT_PRDT_CD": self.account_prdt,
                "INQR_STRT_DT": start_date,
                "INQR_END_DT": end_date,
                "SLL_BUY_DVSN_CD": "00",
                "INQR_DVSN": "00",
                "PDNO": "",
                "CCLD_DVSN": "00",
                "ORD_GNO_BRNO": "",
                "ODNO": "",
                "INQR_DVSN_3": "00",
                "INQR_DVSN_1": "",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS order-history 실패: {data.get('msg1', data)}")
        return data.get("output1", [])

    # ──────────────────────────────────────────────
    # 헬퍼: portfolio.json용 변환
    # ──────────────────────────────────────────────

    def build_orderbook_snapshot(self, ticker: str) -> Optional[Dict[str, Any]]:
        """StockDetailPanel이 쓸 수 있는 호가 스냅샷 dict."""
        try:
            raw = self.get_asking_price(ticker)
        except Exception as e:
            logger.warning("KIS 호가 조회 실패(%s): %s", ticker, e)
            return None

        o1 = raw["output1"]
        _int = lambda k: int(o1.get(k, "0") or "0")

        rows = []
        for i in range(10, 0, -1):
            ask_p = _int(f"askp{i}")
            ask_v = _int(f"askp_rsqn{i}")
            if ask_p > 0:
                rows.append({"price": ask_p, "ask_vol": ask_v, "bid_vol": None, "side": "ask"})

        current = _int("stck_prpr")
        rows.append({"price": current, "ask_vol": None, "bid_vol": None, "side": "current", "highlight": True})

        for i in range(1, 11):
            bid_p = _int(f"bidp{i}")
            bid_v = _int(f"bidp_rsqn{i}")
            if bid_p > 0:
                rows.append({"price": bid_p, "ask_vol": None, "bid_vol": bid_v, "side": "bid"})

        total_ask = _int("total_askp_rsqn")
        total_bid = _int("total_bidp_rsqn")

        return {
            "current_price": current,
            "rows": rows,
            "total_ask_vol": total_ask,
            "total_bid_vol": total_bid,
            "timestamp": datetime.now(KST).isoformat(),
        }

    def build_price_snapshot(self, ticker: str) -> Optional[Dict[str, Any]]:
        """현재가 + 기본 시세 정보 dict."""
        try:
            o = self.get_current_price(ticker)
        except Exception as e:
            logger.warning("KIS 현재가 조회 실패(%s): %s", ticker, e)
            return None

        _int = lambda k: int(o.get(k, "0") or "0")
        _float = lambda k: float(o.get(k, "0") or "0")

        return {
            "price": _int("stck_prpr"),
            "change_amount": _int("prdy_vrss"),
            "change_pct": _float("prdy_ctrt"),
            "volume": _int("acml_vol"),
            "trading_value": _int("acml_tr_pbmn"),
            "open": _int("stck_oprc"),
            "high": _int("stck_hgpr"),
            "low": _int("stck_lwpr"),
            "high_52w": _int("stck_dryc_hgpr") or _int("w52_hgpr"),
            "low_52w": _int("stck_dryc_lwpr") or _int("w52_lwpr"),
            "upper_limit": _int("stck_mxpr"),
            "lower_limit": _int("stck_llam"),
            "per": _float("per"),
            "pbr": _float("pbr"),
            "eps": _float("eps"),
            "market_cap": _int("hts_avls"),
            "source": "kis",
            "timestamp": datetime.now(KST).isoformat(),
        }

    def build_chart_data(self, ticker: str, days: int = 90) -> Optional[List[Dict[str, Any]]]:
        """일봉 차트 데이터 (OHLCV)."""
        now = datetime.now(KST)
        end = now.strftime("%Y%m%d")
        start = (now - timedelta(days=days)).strftime("%Y%m%d")
        try:
            raw = self.get_daily_chart(ticker, start, end)
        except Exception as e:
            logger.warning("KIS 일봉 조회 실패(%s): %s", ticker, e)
            return None

        candles = []
        for r in reversed(raw):
            candles.append({
                "date": r.get("stck_bsop_date", ""),
                "open": int(r.get("stck_oprc", 0) or 0),
                "high": int(r.get("stck_hgpr", 0) or 0),
                "low": int(r.get("stck_lwpr", 0) or 0),
                "close": int(r.get("stck_clpr", 0) or 0),
                "volume": int(r.get("acml_vol", 0) or 0),
            })
        return candles if candles else None

    # ──────────────────────────────────────────────
    # Brain 분석용 데이터 수집
    # ──────────────────────────────────────────────

    def get_investor_trend(self, ticker: str) -> Dict[str, Any]:
        """종목별 투자자(외인/기관/개인) 매매동향."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-investor",
            "FHKST01010900",
            {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS investor 실패: {data.get('msg1', data)}")
        return data.get("output", [])

    def get_invest_opinion(self, ticker: str) -> List[Dict[str, Any]]:
        """종목 투자의견 (증권사 목표가/의견).

        2026-06-02 정공법 fix (KIS 공식 샘플 invest_opinion.py 대조):
        FID_COND_SCR_DIV_CODE("16633") + 조회기간(DATE_1/2) 필수 — 기존 누락 →
        `INPUT FIELD NOT FOUND [FID_COND_SCR_DIV_CODE]` 매 종목 실패. 최근 1년 의견.
        """
        _now = datetime.now(KST)
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/invest-opinion",
            "FHKST663300C0",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_COND_SCR_DIV_CODE": "16633",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": (_now - timedelta(days=365)).strftime("%Y%m%d"),
                "FID_INPUT_DATE_2": _now.strftime("%Y%m%d"),
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS invest-opinion 실패: {data.get('msg1', data)}")
        return data.get("output", [])

    def get_estimate_perform(self, ticker: str) -> Dict[str, Any]:
        """종목 추정실적.

        2026-06-02 정공법 fix (KIS 공식 샘플 estimate_perform.py 대조):
        이 TR 은 FID_* 스키마가 아니라 단일 `SHT_CD`(종목코드) 만 받음 — 기존 FID_INPUT_ISCD
        전송 → `INPUT FIELD NOT FOUND [SHT_CD]` 매 종목 실패.
        """
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/estimate-perform",
            "HHKST668300C0",
            {"SHT_CD": ticker},
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS estimate 실패: {data.get('msg1', data)}")
        return {"output1": data.get("output1", {}), "output2": data.get("output2", [])}

    def get_financial_ratio(self, ticker: str) -> List[Dict[str, Any]]:
        """재무비율 (수익성/안정성/성장성 종합)."""
        data = self._get(
            "/uapi/domestic-stock/v1/finance/financial-ratio",
            "FHKST66430300",
            {
                "FID_DIV_CLS_CODE": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": ticker,
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS financial-ratio 실패: {data.get('msg1', data)}")
        return data.get("output", [])

    def get_income_statement(self, ticker: str) -> List[Dict[str, Any]]:
        """손익계산서."""
        data = self._get(
            "/uapi/domestic-stock/v1/finance/income-statement",
            "FHKST66430200",
            {
                "FID_DIV_CLS_CODE": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": ticker,
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS income-statement 실패: {data.get('msg1', data)}")
        return data.get("output", [])

    def get_short_sale_daily(self, ticker: str) -> List[Dict[str, Any]]:
        """공매도 일별 추이.

        2026-06-02 정공법 fix (KIS 공식 샘플 daily_short_sale.py 대조):
        일별 series 는 output2(array) — output1 은 단일 object(요약). 기존 output1 반환 →
        호출부 `shorts[:5]` 가 dict 슬라이싱 `TypeError: unhashable type: 'slice'`. + 조회기간
        명시(빈 문자열이면 output2 미populate 가능)해 최근 ~15일 일별 row 확보.
        """
        _now = datetime.now(KST)
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/daily-short-sale",
            "FHPST04830000",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": (_now - timedelta(days=15)).strftime("%Y%m%d"),
                "FID_INPUT_DATE_2": _now.strftime("%Y%m%d"),
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS short-sale 실패: {data.get('msg1', data)}")
        return data.get("output2", [])

    def get_credit_balance_daily(self, ticker: str) -> List[Dict[str, Any]]:
        """신용잔고 일별 추이.

        2026-06-02 정공법 fix (KIS 공식 샘플 daily_credit_balance.py 대조):
        FID_COND_SCR_DIV_CODE("20476") + 결제일자(DATE_1) 필수 — 기존 누락 →
        `INPUT FIELD NOT FOUND [FID_COND_SCR_DIV_CODE]` 매 종목 실패. 응답 key 도
        `output`(array) — 기존 `output1` 오독. DATE_2 미사용(샘플 정합).
        """
        _now = datetime.now(KST)
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/daily-credit-balance",
            "FHPST04760000",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_COND_SCR_DIV_CODE": "20476",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": _now.strftime("%Y%m%d"),
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS credit-balance 실패: {data.get('msg1', data)}")
        return data.get("output", [])

    def get_program_trade(self, ticker: str, *, end_date: str = "") -> List[Dict[str, Any]]:
        """종목별 프로그램매매 추이 (일별).

        KIS 공식 예제(open-trading-api program_trade_by_stock_daily) 대조: 요청은 FID_INPUT_DATE_1
        하나, 일별 행은 `output`, 순매수 수량은 `whol_smtn_ntby_qty`. 종전 `output1`·`ntby_qty`
        읽기는 빈 목록 또는 0 대입으로 끝나 Brain 가점이 조용히 꺼져 있었다.
        """
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/program-trade-by-stock-daily",
            "FHPPG04650201",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": end_date,
            },
        )
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS program-trade 실패: {data.get('msg1', data)}")
        rows = data.get("output")
        if not isinstance(rows, list):
            raise ValueError("KIS program-trade: missing daily output")
        return rows

    @staticmethod
    def program_net_by_day(rows: List[Dict[str, Any]], *, sessions=None) -> Dict[str, int]:
        """KRX 일별 전체 프로그램 순매수 주수. 결측을 0주로 변환하지 않는다."""
        daily = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("KIS program-trade: invalid daily row")
            day = row.get("stck_bsop_date")
            if not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day):
                raise ValueError("KIS program-trade: invalid session")
            datetime.strptime(day, "%Y%m%d")
            if sessions is not None and day not in sessions:
                continue
            if day in daily:
                raise ValueError("KIS program-trade: duplicate session")
            value = str(row.get("whol_smtn_ntby_qty", "")).strip()
            if not re.fullmatch(r"[+-]?[0-9]+", value):
                raise ValueError("KIS program-trade: missing or invalid net shares")
            daily[day] = int(value)
        return daily

    @staticmethod
    def _completed_program_sessions(now: datetime) -> List[str]:
        """최근 완료된 KRX 3거래일(최신순). 휴장일 자료가 해당 연도를 덮지 못하면 추정하지 않는다."""
        from api.utils import market_calendar

        # 시간외 단일가(~18:00)까지 끝난 뒤만 당일을 완료로 본다. 장중/장전 행은 집계에서 제외.
        end = now.date() if now.hour >= 20 else now.date() - timedelta(days=1)
        start = end - timedelta(days=21)
        holiday_years = {d.year for d in market_calendar._load_holidays("KR")}
        if not {start.year, end.year} <= holiday_years:
            raise ValueError("KIS program-trade: KRX holiday calendar does not cover the window")
        days = [end - timedelta(days=i) for i in range((end - start).days + 1)]
        completed = [d for d in days if market_calendar.is_trading_day(d, "KR")][:3]
        if len(completed) != 3:
            raise ValueError("KIS program-trade: KRX sessions unavailable")
        return [day.strftime("%Y%m%d") for day in completed]

    # ──────────────────────────────────────────────
    # Brain용 통합 스냅샷 빌더
    # ──────────────────────────────────────────────

    def build_brain_snapshot(self, ticker: str) -> Dict[str, Any]:
        """종목별 Brain 분석에 필요한 모든 KIS 데이터를 한번에 수집."""
        result: Dict[str, Any] = {}

        try:
            inv_rows = self.get_investor_trend(ticker)
            if inv_rows:
                foreign_net = 0
                inst_net = 0
                for row in (inv_rows if isinstance(inv_rows, list) else [inv_rows]):
                    prsn = str(row.get("prsn_ntby_qty", "0") or "0")
                    frgn = str(row.get("frgn_ntby_qty", "0") or "0")
                    orgn = str(row.get("orgn_ntby_qty", "0") or "0")
                    try:
                        foreign_net = int(frgn.replace(",", ""))
                        inst_net = int(orgn.replace(",", ""))
                    except (ValueError, TypeError):
                        pass
                result["investor"] = {
                    "foreign_net": foreign_net,
                    "institution_net": inst_net,
                    "source": "kis",
                }
        except Exception as e:
            logger.debug("KIS investor(%s): %s", ticker, e)

        try:
            opinions = self.get_invest_opinion(ticker)
            if opinions:
                latest = opinions[0] if isinstance(opinions, list) else opinions
                result["invest_opinion"] = {
                    "opinion": latest.get("invt_opnn", ""),
                    "target_price": int(latest.get("stck_prpr", 0) or 0),
                    "analyst_firm": latest.get("mbcr_name", ""),
                    "date": latest.get("stck_bsop_date", ""),
                    "source": "kis",
                }
            else:
                # 2026-05-30 — 4 silent fail audit (estimate 패턴 9616f772 정합)
                print(f"[KIS_opinion_empty] {ticker}: empty response", file=sys.stderr)
        except Exception as e:
            logger.debug("KIS opinion(%s): %s", ticker, e)
            print(f"[KIS_opinion_fail] {ticker}: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)

        try:
            est = self.get_estimate_perform(ticker)
            if est.get("output2"):
                rows = est["output2"]
                latest = rows[0] if rows else {}
                result["estimate"] = {
                    "est_revenue": latest.get("sals_ntin", ""),
                    "est_operating_profit": latest.get("bsop_prti", ""),
                    "est_net_income": latest.get("thtr_ntin", ""),
                    "period": latest.get("stac_yymm", ""),
                    "source": "kis",
                }
            else:
                # 2026-05-29 — estimate 결손 audit 진단. output2 empty 시 stderr 1줄 (root cause 진단용)
                # [[project_data_audit_2026_05_27]] — 5/27 진단 "cache mismatch" 부정확, 실 root cause = output2 empty 또는 rt_cd != 0
                print(f"[KIS_estimate_empty] {ticker}: rt_cd=0 output2 empty (TR=HHKST668300C0)", file=sys.stderr)
        except Exception as e:
            logger.debug("KIS estimate(%s): %s", ticker, e)
            # 2026-05-29 — exception silent fail 진단 추가. 5/27 audit 결손 4건 회수 sprint
            print(f"[KIS_estimate_fail] {ticker}: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)

        try:
            ratios = self.get_financial_ratio(ticker)
            if ratios:
                latest = ratios[0] if isinstance(ratios, list) else ratios
                _f = lambda k: float(str(latest.get(k, "0") or "0").replace(",", "") or "0")
                result["financial_ratio"] = {
                    "roe": _f("roe_val"),
                    # ⚠️ 2026-06-17(RULE10): bsop_prfi_inrt = 영업이익'증가율'(inrt=증가율)이지
                    # ROA/영업이익률 아님 — 정확 KIS 필드 verify 전까지 기존 roa 라벨 보존(소비처 영향 회피).
                    "roa": _f("bsop_prfi_inrt"),
                    "debt_ratio": _f("lblt_rate"),
                    "current_ratio": _f("crnt_rate"),
                    # operating_margin 매핑 제거(2026-06-17): 증가율을 margin 으로 오독해 lynch
                    # turnaround(흑자전환) 신호 손상. None → lynch 가 top-level(yfinance/DART) 정상 margin fallback.
                    "operating_income_growth": _f("bsop_prfi_inrt"),
                    "period": latest.get("stac_yymm", ""),
                    "source": "kis",
                }
        except Exception as e:
            logger.debug("KIS ratio(%s): %s", ticker, e)

        try:
            shorts = self.get_short_sale_daily(ticker)
            if shorts:
                recent = shorts[:5]
                total_short = sum(int(r.get("ssts_cntg_qty", 0) or 0) for r in recent)
                total_vol = sum(int(r.get("acml_vol", 0) or 0) for r in recent)
                short_ratio = (total_short / total_vol * 100) if total_vol > 0 else 0
                result["short_sale"] = {
                    "avg_short_ratio_5d": round(short_ratio, 2),
                    "latest_short_qty": int(shorts[0].get("ssts_cntg_qty", 0) or 0),
                    "latest_short_amt": int(shorts[0].get("ssts_cntg_amt", 0) or 0),
                    "source": "kis",
                }
            else:
                # 2026-05-30 — 4 silent fail audit (estimate 패턴 9616f772 정합)
                print(f"[KIS_short_empty] {ticker}: empty response", file=sys.stderr)
        except Exception as e:
            logger.debug("KIS short(%s): %s", ticker, e)
            print(f"[KIS_short_fail] {ticker}: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)

        try:
            credits = self.get_credit_balance_daily(ticker)
            if credits:
                latest = credits[0]
                result["credit_balance"] = {
                    "credit_balance_qty": int(latest.get("crdt_ldos_blnc_qty", 0) or 0),
                    "credit_rate": float(latest.get("crdt_rate", 0) or 0),
                    "source": "kis",
                }
            else:
                # 2026-05-30 — 4 silent fail audit (estimate 패턴 9616f772 정합)
                print(f"[KIS_credit_empty] {ticker}: empty response", file=sys.stderr)
        except Exception as e:
            logger.debug("KIS credit(%s): %s", ticker, e)
            print(f"[KIS_credit_fail] {ticker}: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)

        try:
            pgm = self.get_program_trade(ticker)
            if pgm:
                recent = self._completed_program_sessions(datetime.now(KST))
                daily = self.program_net_by_day(pgm, sessions=recent)
                if len(daily) != 3:
                    raise ValueError("KIS program-trade: incomplete or stale three-session window")
                result["program_trade"] = {
                    "net_buy_3d": sum(daily[day] for day in recent),
                    "latest_net_buy": daily[recent[0]],
                    "sessions": recent,
                    "source": "kis",
                }
            else:
                # 2026-05-30 — 4 silent fail audit (estimate 패턴 9616f772 정합)
                print(f"[KIS_program_empty] {ticker}: empty response", file=sys.stderr)
        except Exception as e:
            logger.debug("KIS program(%s): %s", ticker, e)
            print(f"[KIS_program_fail] {ticker}: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)

        return result

    # ══════════════════════════════════════════════════
    #  국내 시장 전반 — 순위/업종/VI/뉴스
    # ══════════════════════════════════════════════════

    def get_volume_rank(self, market: str = "J", top_n: int = 30) -> List[Dict]:
        """거래량 순위."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/volume-rank",
            "FHPST01710000",
            {
                "FID_COND_MRKT_DIV_CODE": market,
                "FID_COND_SCR_DIV_CODE": "20171",
                "FID_INPUT_ISCD": "0000",
                "FID_DIV_CLS_CODE": "0",
                "FID_BLNG_CLS_CODE": "0",
                "FID_TRGT_CLS_CODE": "111111111",
                "FID_TRGT_EXLS_CLS_CODE": "000000",
                "FID_INPUT_PRICE_1": "",
                "FID_INPUT_PRICE_2": "",
                "FID_VOL_CNT": "",
                "FID_INPUT_DATE_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_fluctuation_rank(self, sort: str = "0", top_n: int = 30) -> List[Dict]:
        """등락률 순위. sort: 0=상승, 1=하락."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/fluctuation",
            "FHPST01700000",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "20170",
                "fid_input_iscd": "0000",
                "fid_rank_sort_cls_code": sort,
                "fid_input_cnt_1": "0",
                "fid_prc_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_trgt_cls_code": "0",
                "fid_trgt_exls_cls_code": "0",
                "fid_div_cls_code": "0",
                "fid_rsfl_rate1": "",
                "fid_rsfl_rate2": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_market_cap_rank(self, top_n: int = 30) -> List[Dict]:
        """시가총액 순위."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/market-cap",
            "FHPST01740000",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "20174",
                "fid_input_iscd": "0000",
                "fid_div_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_input_date_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_volume_power_rank(self, top_n: int = 30) -> List[Dict]:
        """체결강도 상위 종목."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/volume-power",
            "FHPST01680000",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "20168",
                "fid_input_iscd": "0000",
                "fid_div_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_input_date_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_dividend_rate_rank(self, top_n: int = 30) -> List[Dict]:
        """배당률 상위."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/dividend-rate",
            "HHKDB13470100",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "13470",
                "fid_input_iscd": "0000",
                "fid_div_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_input_date_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_short_sale_rank(self, top_n: int = 30) -> List[Dict]:
        """공매도 상위 종목."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/short-sale",
            "FHPST04820000",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_COND_SCR_DIV_CODE": "20482",
                "FID_INPUT_ISCD": "0000",
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_DATE_2": "",
                "FID_INPUT_CNT_1": "",
            },
        )
        return (data.get("output1", data.get("output", [])) or [])[:top_n]

    def get_foreign_institution_total(self) -> List[Dict]:
        """외인·기관 매매종목 가집계."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/foreign-institution-total",
            "FHPTJ04400000",
            {
                "FID_COND_MRKT_DIV_CODE": "V",
                "FID_COND_SCR_DIV_CODE": "16440",
                "FID_INPUT_ISCD": "0000",
                "FID_DIV_CLS_CODE": "0",
                "FID_RANK_SORT_CLS_CODE": "0",
                "FID_ETC_CLS_CODE": "",
                "FID_TRGT_CLS_CODE": "",
                "FID_TRGT_EXLS_CLS_CODE": "",
            },
        )
        return data.get("output", []) or []

    def get_index_price(self, index_cd: str = "0001") -> Dict[str, Any]:
        """업종 현재지수. index_cd: 0001=코스피, 1001=코스닥."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-index-price",
            "FHPUP02100000",
            {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": index_cd},
        )
        return data.get("output", {})

    def get_index_daily(self, index_cd: str = "0001", period: str = "D") -> List[Dict]:
        """업종 일자별 지수. index_cd: 0001=코스피, 1001=코스닥."""
        now = datetime.now(KST)
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-index-daily-price",
            "FHPUP02120000",
            {
                "FID_COND_MRKT_DIV_CODE": "U",
                "FID_INPUT_ISCD": index_cd,
                "FID_INPUT_DATE_1": (now - timedelta(days=90)).strftime("%Y%m%d"),
                "FID_INPUT_DATE_2": now.strftime("%Y%m%d"),
                "FID_PERIOD_DIV_CODE": period,
            },
        )
        return data.get("output", []) or []

    def get_vi_status(self) -> List[Dict]:
        """VI (변동성완화장치) 현황."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-vi-status",
            "FHPST01390000",
            {
                "FID_COND_MRKT_DIV_CODE": "V",
                "FID_INPUT_ISCD": "",
            },
        )
        return data.get("output", []) or []

    def get_news_title(self, ticker: str = "") -> List[Dict]:
        """종합 시황/공시 (제목)."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/news-title",
            "FHKST01011800",
            {
                "FID_NEWS_OFER_ENTP_CODE": "0",
                "FID_COND_MRKT_CLS_CODE": "",
                "FID_INPUT_ISCD": ticker,
                "FID_TITL_CNTT": "",
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_SRNO": "",
                "FID_COND_SCR_DIV_CODE": "11800",
            },
        )
        return data.get("output", []) or []

    def get_market_funds(self) -> Dict[str, Any]:
        """증시자금 종합 (고객예탁금, 미수금, 신용 등)."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/mktfunds",
            "FHKST649100C0",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": "0000",
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_DATE_2": "",
            },
        )
        return data.get("output", {})

    def get_credit_balance_rank(self, top_n: int = 20) -> List[Dict]:
        """신용잔고 상위."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/credit-balance",
            "FHKST17010000",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "11701",
                "fid_input_iscd": "0000",
                "fid_div_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_input_date_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_near_new_highlow(self, cls: str = "0", top_n: int = 20) -> List[Dict]:
        """신고·신저 근접종목. cls: 0=52주신고, 1=52주신저."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/near-new-highlow",
            "FHPST01870000",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "20187",
                "fid_input_iscd": "0000",
                "fid_rank_sort_cls_code": cls,
                "fid_div_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_input_date_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def get_finance_ratio_rank(self, top_n: int = 20) -> List[Dict]:
        """재무비율 순위 (전 종목 대상)."""
        data = self._get(
            "/uapi/domestic-stock/v1/ranking/finance-ratio",
            "FHPST01750000",
            {
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "20175",
                "fid_input_iscd": "0000",
                "fid_div_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_input_date_1": "",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    # ── 국내 종목별 심층 ──

    def get_daily_trade_volume(self, ticker: str) -> List[Dict]:
        """종목별 일별 매수매도 체결량."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-daily-trade-volume",
            "FHKST03010800",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_DATE_2": "",
                "FID_PERIOD_DIV_CODE": "D",
            },
        )
        return data.get("output", []) or []

    def get_price_distribution(self, ticker: str) -> Dict[str, Any]:
        """매물대/거래비중."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/pbar-tratio",
            "FHPST01130000",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
            },
        )
        return {"output1": data.get("output1", {}), "output2": data.get("output2", [])}

    def get_balance_sheet(self, ticker: str) -> List[Dict]:
        """대차대조표."""
        data = self._get(
            "/uapi/domestic-stock/v1/finance/balance-sheet",
            "FHKST66430100",
            {
                "FID_DIV_CLS_CODE": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": ticker,
            },
        )
        return data.get("output", []) or []

    def get_profit_ratio(self, ticker: str) -> List[Dict]:
        """수익성비율."""
        data = self._get(
            "/uapi/domestic-stock/v1/finance/profit-ratio",
            "FHKST66430400",
            {
                "FID_DIV_CLS_CODE": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": ticker,
            },
        )
        return data.get("output", []) or []

    def get_stability_ratio(self, ticker: str) -> List[Dict]:
        """안정성비율."""
        data = self._get(
            "/uapi/domestic-stock/v1/finance/stability-ratio",
            "FHKST66430600",
            {
                "FID_DIV_CLS_CODE": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": ticker,
            },
        )
        return data.get("output", []) or []

    def get_growth_ratio(self, ticker: str) -> List[Dict]:
        """성장성비율."""
        data = self._get(
            "/uapi/domestic-stock/v1/finance/growth-ratio",
            "FHKST66430800",
            {
                "FID_DIV_CLS_CODE": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": ticker,
            },
        )
        return data.get("output", []) or []

    def get_time_conclusion(self, ticker: str) -> List[Dict]:
        """당일 시간대별 체결."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/inquire-time-itemconclusion",
            "FHPST01060000",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_HOUR_1": "",
            },
        )
        return data.get("output", []) or []

    def build_conclusion_snapshot(self, ticker: str, top_n: int = 20) -> Optional[Dict[str, Any]]:
        """시간대별 체결 데이터를 프론트엔드용으로 변환."""
        try:
            rows = self.get_time_conclusion(ticker)
        except Exception as e:
            logger.warning("KIS 체결 조회 실패(%s): %s", ticker, e)
            return None
        if not rows:
            return None

        trades = []
        total_buy_vol = 0
        total_sell_vol = 0
        for r in rows[:top_n]:
            hour_raw = str(r.get("stck_cntg_hour", "") or "")
            price = int(r.get("stck_prpr", "0") or "0")
            change = int(r.get("prdy_vrss", "0") or "0")
            sign = str(r.get("prdy_vrss_sign", "3") or "3")
            vol = int(r.get("cntg_vol", "0") or "0")
            change_pct = float(r.get("prdy_ctrt", "0") or "0")
            # sign: 1=상한,2=상승,3=보합,4=하한,5=하락
            side = "buy" if sign in ("1", "2") else ("sell" if sign in ("4", "5") else "neutral")
            if side == "buy":
                total_buy_vol += vol
            elif side == "sell":
                total_sell_vol += vol

            time_fmt = f"{hour_raw[:2]}:{hour_raw[2:4]}:{hour_raw[4:6]}" if len(hour_raw) >= 6 else hour_raw
            trades.append({
                "time": time_fmt,
                "price": price,
                "change": change,
                "change_pct": change_pct,
                "volume": vol,
                "side": side,
            })

        strength = 0.0
        if total_sell_vol > 0:
            strength = round(total_buy_vol / total_sell_vol * 100, 1)
        elif total_buy_vol > 0:
            strength = 999.9

        return {
            "trades": trades,
            "strength_pct": strength,
            "total_buy_vol": total_buy_vol,
            "total_sell_vol": total_sell_vol,
            "timestamp": datetime.now(KST).isoformat(),
        }

    def get_invest_opinion_by_sec(self, ticker: str) -> List[Dict]:
        """증권사별 투자의견."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/invest-opbysec",
            "FHKST663400C0",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_DATE_2": "",
            },
        )
        return data.get("output", []) or []

    def get_investor_daily(self, ticker: str) -> List[Dict]:
        """종목별 투자자매매동향 (일별)."""
        data = self._get(
            "/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily",
            "FHPTJ04160001",
            {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": ticker,
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_DATE_2": "",
            },
        )
        return data.get("output", []) or []

    def get_ksdinfo_dividend(self, ticker: str = "") -> List[Dict]:
        """예탁원 배당일정."""
        data = self._get(
            "/uapi/domestic-stock/v1/ksdinfo/dividend",
            "HHKDB669102C0",
            {
                "HIGH_GB": "",
                "CTS_YN": "N",
                "F_DT": "",
                "T_DT": "",
                "SHT_CD": ticker,
            },
        )
        return data.get("output1", []) or []

    def get_ksdinfo_shareholder_meeting(self, ticker: str = "") -> List[Dict]:
        """예탁원 주주총회 일정."""
        data = self._get(
            "/uapi/domestic-stock/v1/ksdinfo/sharehld-meet",
            "HHKDB669111C0",
            {
                "HIGH_GB": "",
                "CTS_YN": "N",
                "F_DT": "",
                "T_DT": "",
                "SHT_CD": ticker,
            },
        )
        return data.get("output1", []) or []

    # ══════════════════════════════════════════════════
    #  해외주식 — 시세/호가/차트
    # ══════════════════════════════════════════════════

    # 거래소 코드: NAS(나스닥), NYS(뉴욕), AMS(아멕스),
    #   HKS(홍콩), SHS(상해), SZS(심천), TSE(도쿄), HNX(하노이), HSX(호치민)

    _EXCD_TO_EXCG = {
        "NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX",
        "HKS": "SEHK", "SHS": "SHAA", "SZS": "SZAA",
        "TSE": "TKSE", "HNX": "HASE", "HSX": "VNSE",
    }

    def overseas_price(self, excd: str, ticker: str) -> Dict[str, Any]:
        """해외주식 현재체결가."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/price",
            "HHDFS00000300",
            {"AUTH": "", "EXCD": excd, "SYMB": ticker},
        )
        return data.get("output", {})

    def overseas_price_detail(self, excd: str, ticker: str) -> Dict[str, Any]:
        """해외주식 현재가 상세."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/price-detail",
            "HHDFS76200200",
            {"AUTH": "", "EXCD": excd, "SYMB": ticker},
        )
        return data.get("output", {})

    def overseas_asking_price(self, excd: str, ticker: str) -> Dict[str, Any]:
        """해외주식 호가."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/inquire-asking-price",
            "HHDFS76200100",
            {"AUTH": "", "EXCD": excd, "SYMB": ticker},
        )
        return data.get("output", {})

    def overseas_daily_price(self, excd: str, ticker: str, period: str = "D",
                             bymd: str = "", modp: str = "1") -> List[Dict]:
        """해외주식 일별 시세 (HHDFS76240000). output2 = [{xymd,clos,open,high,low,tvol,...}].
        🚨 미국 개별주 1년치 일봉의 유일한 실질 경로 (FHKST03030100/inquire-daily-chartprice 는
           지수·환율 전용 = 개별주 불가, 2026-08-02 확인).
        🚨 MODP: '1'=수정주가(액면분할·병합 반영, 분석 기본값), '0'=원주가. 국내 FID_ORG_ADJ_PRC(0:수정)
           와 값이 반대이므로 주의. 공분산/수익률엔 반드시 수정주가('1').
        bymd = 조회 기준일자(YYYYMMDD, 빈값=최근). 1회 최대 ~100건 → caller 가 bymd 를 이전 페이지
           최소일 하루 전으로 갱신하며 페이지네이션(252거래일 = 3회+)."""
        gubn = {"D": "0", "W": "1", "M": "2"}.get(period, "0")
        data = self._get(
            "/uapi/overseas-price/v1/quotations/dailyprice",
            "HHDFS76240000",
            {
                "AUTH": "", "EXCD": excd, "SYMB": ticker,
                "GUBN": gubn, "BYMD": bymd, "MODP": modp, "KEYB": "",
            },
        )
        return data.get("output2", data.get("output", [])) or []

    def overseas_daily_chart(self, excd: str, ticker: str,
                             start: str = "", end: str = "",
                             period: str = "D") -> List[Dict]:
        """해외주식 기간별 시세 (일/주/월/년)."""
        now = datetime.now(KST)
        if not end:
            end = now.strftime("%Y%m%d")
        if not start:
            start = (now - timedelta(days=120)).strftime("%Y%m%d")
        prd_map = {"D": "0", "W": "1", "M": "2"}
        data = self._get(
            "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice",
            "FHKST03030100",
            {
                "FID_COND_MRKT_DIV_CODE": "N",
                "FID_INPUT_ISCD": f"{excd}{ticker}" if len(ticker) < 8 else ticker,
                "FID_INPUT_DATE_1": start,
                "FID_INPUT_DATE_2": end,
                "FID_PERIOD_DIV_CODE": prd_map.get(period, "0"),
            },
        )
        return data.get("output2", []) or []

    def overseas_minute_chart(self, excd: str, ticker: str,
                              nmin: str = "30", keyb: str = "") -> List[Dict]:
        """해외주식 분봉."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
            "HHDFS76950200",
            {
                "AUTH": "", "EXCD": excd, "SYMB": ticker,
                "NMIN": nmin, "PINC": "0",
                "NEXT": "", "NREC": "120", "FILL": "",
                "KEYB": keyb,
            },
        )
        return data.get("output2", []) or []

    def overseas_ccnl(self, excd: str, ticker: str) -> List[Dict]:
        """해외주식 체결 추이."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/inquire-ccnl",
            "HHDFS76200300",
            {"AUTH": "", "EXCD": excd, "SYMB": ticker},
        )
        return data.get("output", []) or []

    # ── 해외주식 순위/분석 ──

    # 해외 랭킹 API 공통 필수 파라미터 (NDAY/VOL_RANG/PRC1/PRC2 누락 시 OPSQ2001 에러)
    _OVS_RANK_COMMON = {
        "AUTH": "", "NDAY": "0", "VOL_RANG": "0",
        "PRC1": "0", "PRC2": "0", "KEYB": "",
    }

    def overseas_volume_rank(self, excd: str = "NAS", top_n: int = 30) -> List[Dict]:
        """해외주식 거래량 순위."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": "0"}
        data = self._get("/uapi/overseas-stock/v1/ranking/trade-vol", "HHDFS76310010", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_updown_rank(self, excd: str = "NAS", sort: str = "0",
                             top_n: int = 30) -> List[Dict]:
        """해외주식 등락률 순위. sort: 0=상승, 1=하락."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": sort}
        data = self._get("/uapi/overseas-stock/v1/ranking/updown-rate", "HHDFS76290000", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_market_cap_rank(self, excd: str = "NAS", top_n: int = 30) -> List[Dict]:
        """해외주식 시가총액 순위. CURR_GB 필수 (0=전체)."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": "0", "CURR_GB": "0"}
        data = self._get("/uapi/overseas-stock/v1/ranking/market-cap", "HHDFS76350100", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_price_fluct(self, excd: str = "NAS", sort: str = "0",
                             top_n: int = 30) -> List[Dict]:
        """해외주식 가격 급등/급락. sort: 0=급등, 1=급락. MINX/MAXX 필수."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": sort,
                  "MINX": "0", "MAXX": "0"}
        data = self._get("/uapi/overseas-stock/v1/ranking/price-fluct", "HHDFS76260000", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_volume_surge(self, excd: str = "NAS", top_n: int = 30) -> List[Dict]:
        """해외주식 거래량 급증. MINX/MAXX 필수."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": "0",
                  "MINX": "0", "MAXX": "0"}
        data = self._get("/uapi/overseas-stock/v1/ranking/volume-surge", "HHDFS76270000", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_volume_power_rank(self, excd: str = "NAS", top_n: int = 30) -> List[Dict]:
        """해외주식 체결강도 순위."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": "0"}
        data = self._get("/uapi/overseas-stock/v1/ranking/volume-power", "HHDFS76280000", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_trade_amount_rank(self, excd: str = "NAS", top_n: int = 30) -> List[Dict]:
        """해외주식 거래대금 순위."""
        params = {**self._OVS_RANK_COMMON, "EXCD": excd, "GUBN": "0"}
        data = self._get("/uapi/overseas-stock/v1/ranking/trade-pbmn", "HHDFS76320010", params)
        return (data.get("output2") or data.get("output") or [])[:top_n]

    def overseas_new_highlow(self, excd: str = "NAS", cls: str = "0",
                             top_n: int = 30) -> List[Dict]:
        """해외주식 신고/신저가. cls: 0=신고가, 1=신저가."""
        data = self._get(
            "/uapi/overseas-stock/v1/ranking/new-highlow",
            "HHDFS76300000",
            {"AUTH": "", "EXCD": excd, "GUBN": cls, "KEYB": ""},
        )
        return (data.get("output", []) or [])[:top_n]

    def overseas_trade_growth(self, excd: str = "NAS", top_n: int = 30) -> List[Dict]:
        """해외주식 거래증가율 순위."""
        data = self._get(
            "/uapi/overseas-stock/v1/ranking/trade-growth",
            "HHDFS76330000",
            {"AUTH": "", "EXCD": excd, "GUBN": "0", "KEYB": ""},
        )
        return (data.get("output", []) or [])[:top_n]

    # ── 해외 뉴스 ──

    def overseas_news(self, top_n: int = 30) -> List[Dict]:
        """해외뉴스 종합 (제목)."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/news-title",
            "HHPSTH60100C1",
            {
                "FID_NEWS_OFER_ENTP_CODE": "0",
                "FID_COND_MRKT_CLS_CODE": "",
                "FID_INPUT_ISCD": "",
                "FID_TITL_CNTT": "",
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_SRNO": "",
                "FID_COND_SCR_DIV_CODE": "21601",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def overseas_breaking_news(self, top_n: int = 20) -> List[Dict]:
        """해외속보 (제목)."""
        data = self._get(
            "/uapi/overseas-price/v1/quotations/brknews-title",
            "FHKST01011801",
            {
                "FID_NEWS_OFER_ENTP_CODE": "0",
                "FID_COND_MRKT_CLS_CODE": "",
                "FID_INPUT_ISCD": "",
                "FID_TITL_CNTT": "",
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_SRNO": "",
                "FID_COND_SCR_DIV_CODE": "11801",
            },
        )
        return (data.get("output", []) or [])[:top_n]

    def overseas_country_holiday(self) -> List[Dict]:
        """국가별 시장 휴장일."""
        data = self._get(
            "/uapi/overseas-stock/v1/quotations/countries-holiday",
            "CTOS5011R",
            {
                "TRAD_DT": datetime.now(KST).strftime("%Y%m%d"),
                "CTX_AREA_NK": "",
                "CTX_AREA_FK": "",
            },
        )
        return data.get("output", []) or []

    # ── 해외주식 주문/계좌 ──

    _US_BUY_TR = "TTTT1002U"
    _US_SELL_TR = "TTTT1006U"
    _OVERSEAS_EXCG_MAP = {
        "NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX",
        "HKS": "SEHK", "SHS": "SHAA", "SZS": "SZAA",
        "TSE": "TKSE", "HNX": "HASE", "HSX": "VNSE",
    }
    _OVERSEAS_TR_MAP = {
        "NASD": {"buy": "TTTT1002U", "sell": "TTTT1006U"},
        "NYSE": {"buy": "TTTT1002U", "sell": "TTTT1006U"},
        "AMEX": {"buy": "TTTT1002U", "sell": "TTTT1006U"},
        "SEHK": {"buy": "TTTS1002U", "sell": "TTTS1001U"},
        "SHAA": {"buy": "TTTS0202U", "sell": "TTTS1005U"},
        "SZAA": {"buy": "TTTS0305U", "sell": "TTTS0304U"},
        "TKSE": {"buy": "TTTS0308U", "sell": "TTTS0307U"},
        "HASE": {"buy": "TTTS0311U", "sell": "TTTS0310U"},
        "VNSE": {"buy": "TTTS0311U", "sell": "TTTS0310U"},
    }

    def overseas_order(self, excd: str, ticker: str, side: str,
                       qty: int, price: float = 0, order_type: str = "00",
                       context: Optional[Dict[str, Any]] = None) -> OrderResult:
        """해외주식 매수/매도. side: 'buy'/'sell'. order_type: '00'=지정가, '01'=시장가(미국만).
        context: Brain 시그널 컨텍스트 — 메타데이터 trade_log 에 함께 기록."""
        if not self.has_account:
            raise RuntimeError("KIS_ACCOUNT_NO 미설정")
        excg = self._OVERSEAS_EXCG_MAP.get(excd, excd)
        tr_map = self._OVERSEAS_TR_MAP.get(excg)
        if not tr_map:
            raise ValueError(f"미지원 거래소: {excd}")
        tr_id = tr_map[side]
        body = {
            "CANO": self.account_cano,
            "ACNT_PRDT_CD": self.account_prdt,
            "OVRS_EXCG_CD": excg,
            "PDNO": ticker,
            "ORD_QTY": str(qty),
            "OVRS_ORD_UNPR": f"{price:.2f}" if price else "0",
            "SLL_TYPE": "00",
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": order_type,
        }
        try:
            data = self._post("/uapi/overseas-stock/v1/trading/order", tr_id, body)
            result = OrderResult.from_order_response(data)
        except Exception as e:
            result = OrderResult(success=False, message=str(e))
        self._log_trade_action(ticker, OrderSide(side), qty, price, context, result)
        return result

    def overseas_balance(self) -> List[Dict]:
        """USD NASD 잔고. 실전은 미국 전체, 증권사 모의는 나스닥만 조회한다."""
        if not self.has_account:
            raise RuntimeError("KIS_ACCOUNT_NO 미설정")
        data = self._get(
            "/uapi/overseas-stock/v1/trading/inquire-balance",
            "VTTS3012R" if self.is_paper else "TTTS3012R",
            {
                "CANO": self.account_cano,
                "ACNT_PRDT_CD": self.account_prdt,
                "OVRS_EXCG_CD": "NASD",
                "TR_CRCY_CD": "USD",
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": "",
            },
        )
        return self._holdings_from_response(data)

    def overseas_order_history(self, start_date: str = "", end_date: str = "") -> List[Dict]:
        """해외주식 체결 내역."""
        if not self.has_account:
            raise RuntimeError("KIS_ACCOUNT_NO 미설정")
        now = datetime.now(KST)
        if not start_date:
            start_date = (now - timedelta(days=7)).strftime("%Y%m%d")
        if not end_date:
            end_date = now.strftime("%Y%m%d")
        data = self._get(
            "/uapi/overseas-stock/v1/trading/inquire-ccnl",
            "TTTS3035R",
            {
                "CANO": self.account_cano,
                "ACNT_PRDT_CD": self.account_prdt,
                "PDNO": "",
                "ORD_STRT_DT": start_date,
                "ORD_END_DT": end_date,
                "SLL_BUY_DVSN": "00",
                "CCLD_NCCS_DVSN": "00",
                "OVRS_EXCG_CD": "",
                "SORT_SQN": "DS",
                "ORD_DT": "",
                "ORD_GNO_BRNO": "",
                "ODNO": "",
                "CTX_AREA_NK200": "",
                "CTX_AREA_FK200": "",
            },
        )
        return data.get("output", []) or []

    def overseas_psamount(self, excd: str = "NASD", ticker: str = "") -> Dict[str, Any]:
        """해외주식 매수가능금액 조회."""
        if not self.has_account:
            raise RuntimeError("KIS_ACCOUNT_NO 미설정")
        data = self._get(
            "/uapi/overseas-stock/v1/trading/inquire-psamount",
            "TTTS3007R",
            {
                "CANO": self.account_cano,
                "ACNT_PRDT_CD": self.account_prdt,
                "OVRS_EXCG_CD": excd,
                "OVRS_ORD_UNPR": "0",
                "ITEM_CD": ticker,
            },
        )
        return data.get("output", {})

    # ── 해외주식 Brain 스냅샷 ──

    def build_overseas_brain_snapshot(self, excd: str, ticker: str) -> Dict[str, Any]:
        """해외 종목 Brain 분석용 데이터 일괄 수집."""
        result: Dict[str, Any] = {}
        try:
            p = self.overseas_price_detail(excd, ticker)
            if p:
                _f = lambda k: float(str(p.get(k, "0") or "0").replace(",", "") or "0")
                result["price"] = {
                    "current": _f("last"),
                    "change": _f("diff"),
                    "change_pct": _f("rate"),
                    "volume": int(_f("tvol")),
                    "amount": _f("tamt"),
                    "high_52w": _f("h52p"),
                    "low_52w": _f("l52p"),
                    "per": _f("perx"),
                    "pbr": _f("pbrx"),
                    "eps": _f("epsx"),
                    "market_cap": _f("tomv"),
                    "source": "kis",
                }
        except Exception as e:
            logger.debug("KIS overseas price(%s/%s): %s", excd, ticker, e)
        return result

    # ── 시장전반 통합 빌더 ──

    def build_market_overview(self) -> Dict[str, Any]:
        """국내 시장 전반 데이터 일괄 수집 (순위, 업종, VI 등)."""
        result: Dict[str, Any] = {}
        try:
            result["kospi"] = self.get_index_price("0001")
        except Exception as e:
            logger.debug("KIS kospi: %s", e)
        try:
            result["kosdaq"] = self.get_index_price("1001")
        except Exception as e:
            logger.debug("KIS kosdaq: %s", e)
        try:
            result["volume_rank"] = self.get_volume_rank(top_n=20)
        except Exception as e:
            logger.debug("KIS vol rank: %s", e)
        try:
            result["fluctuation_up"] = self.get_fluctuation_rank(sort="0", top_n=15)
        except Exception as e:
            logger.debug("KIS fluct up: %s", e)
        try:
            result["fluctuation_down"] = self.get_fluctuation_rank(sort="1", top_n=15)
        except Exception as e:
            logger.debug("KIS fluct down: %s", e)
        try:
            result["foreign_institution"] = self.get_foreign_institution_total()[:20]
        except Exception as e:
            logger.debug("KIS foreign: %s", e)
        try:
            result["short_sale_rank"] = self.get_short_sale_rank(top_n=15)
        except Exception as e:
            logger.debug("KIS short rank: %s", e)
        try:
            result["vi_status"] = self.get_vi_status()[:10]
        except Exception as e:
            logger.debug("KIS vi: %s", e)
        try:
            result["market_funds"] = self.get_market_funds()
        except Exception as e:
            logger.debug("KIS mktfunds: %s", e)
        try:
            result["news"] = self.get_news_title()[:15]
        except Exception as e:
            logger.debug("KIS news: %s", e)
        result["timestamp"] = datetime.now(KST).isoformat()
        return result

    def build_overseas_market_overview(self, exchanges: List[str] = None) -> Dict[str, Any]:
        """해외 시장 전반 데이터 일괄 수집."""
        if exchanges is None:
            exchanges = ["NAS", "NYS"]
        result: Dict[str, Any] = {}
        for excd in exchanges:
            mkt: Dict[str, Any] = {}
            try:
                mkt["volume_rank"] = self.overseas_volume_rank(excd, top_n=15)
            except Exception as e:
                logger.debug("KIS overseas vol %s: %s", excd, e)
            try:
                mkt["updown_rank"] = self.overseas_updown_rank(excd, sort="0", top_n=15)
            except Exception as e:
                logger.debug("KIS overseas updown %s: %s", excd, e)
            try:
                mkt["price_fluct"] = self.overseas_price_fluct(excd, sort="0", top_n=10)
            except Exception as e:
                logger.debug("KIS overseas fluct %s: %s", excd, e)
            try:
                mkt["volume_surge"] = self.overseas_volume_surge(excd, top_n=10)
            except Exception as e:
                logger.debug("KIS overseas surge %s: %s", excd, e)
            try:
                mkt["market_cap"] = self.overseas_market_cap_rank(excd, top_n=15)
            except Exception as e:
                logger.debug("KIS overseas cap %s: %s", excd, e)
            result[excd] = mkt
        try:
            result["news"] = self.overseas_news(top_n=15)
        except Exception as e:
            logger.debug("KIS overseas news: %s", e)
        try:
            result["breaking"] = self.overseas_breaking_news(top_n=10)
        except Exception as e:
            logger.debug("KIS overseas breaking: %s", e)
        result["timestamp"] = datetime.now(KST).isoformat()
        return result
