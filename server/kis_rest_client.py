"""
KIS REST API 클라이언트 — Railway 상시 구동용.

토큰 전략:
  GH Actions 단일 발급원의 공유 토큰을 메모리·디스크 캐시로 재사용한다.
  만료 여유 5분은 소비 유효성 검사이며 발급 주기가 아니다.
  Railway의 기본 동작은 발급 금지이며 발급 간격 최소 24시간 가드를 유지한다.
"""
from __future__ import annotations

import hashlib
import json as _json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

import requests

from server.config import (
    KIS_APP_KEY,
    KIS_APP_SECRET,
    KIS_ACCOUNT_NO,
    broker_credentials,
    KIS_BASE_URL,
    SUPABASE_URL,
    SUPABASE_SERVICE_ROLE_KEY,
)

logger = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))

_lock = threading.Lock()
_token: Optional[str] = None
_token_expires: float = 0.0  # unix timestamp
_token_source: str = "none"  # shared_consumer / tmp_cache / legacy_stale_guard / self_issue / none (RULE 1 관측성)

_TOKEN_CACHE_PATH = os.path.join(
    os.environ.get("XDG_CACHE_HOME", "/tmp"),
    "verity_kis_rest_token.json",
)

# 🚨 RULE 1 — KIS 발급 간격 최소 24h. 발급원 = GH Actions 단일 (PM 결정 2026-05-31).
# Railway(이 모듈) = KIS_SHARED_TOKEN=1 시 순수 소비자 (Supabase 공유 store 읽기, 발급 금지).
# 공유 모드 off 도 기본 발급 금지. legacy 는 KIS_ALLOW_SELF_ISSUE=1 명시 opt-in + 24h 가드.
_MIN_ISSUE_INTERVAL_S = 24 * 3600


def _app_key_fp() -> str:
    """app_key fingerprint — GH publish 분과 자기 키 일치 검증용. 키 노출 없음."""
    return hashlib.sha256(KIS_APP_KEY.encode("utf-8")).hexdigest()[:12]


def _shared_enabled() -> bool:
    # flag 는 os.environ 직접 (import 시점 캐싱 회피). URL/KEY 는 deploy env (config).
    flag_on = os.environ.get("KIS_SHARED_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")
    return bool(flag_on and SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)


def _sb_headers() -> dict:
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }


def _read_shared_token() -> Optional[dict]:
    """Supabase kis_shared_token 단일 행 읽기. 실패/없음 = None (caller fallback)."""
    if not _shared_enabled():
        return None
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/kis_shared_token",
            headers=_sb_headers(),
            params={"id": "eq.kis_rest", "select": "*"},
            timeout=8,
        )
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as e:
        logger.warning("KIS 공유 토큰 read 실패 (fallback): %s", e)
        return None


def _parse_ts(iso: Optional[str]) -> float:
    """ISO timestamptz → unix ts. 실패 시 0.0."""
    if not iso:
        return 0.0
    try:
        s = iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.timestamp()
    except Exception:
        return 0.0


def _load_cached_token() -> bool:
    """디스크 캐시에서 유효한 토큰을 메모리로 로드. 성공 시 True."""
    global _token, _token_expires
    try:
        with open(_TOKEN_CACHE_PATH, "r", encoding="utf-8") as f:
            cached = _json.load(f)
        token = cached.get("access_token", "")
        expires_ts = cached.get("expires_ts", 0)
        app_key = cached.get("app_key", "")
        if token and expires_ts and app_key == KIS_APP_KEY:
            if time.time() < expires_ts:
                _token = token
                _token_expires = expires_ts
                logger.info("KIS REST 토큰 디스크 캐시 적중 (남은: %.0f분)", (expires_ts - time.time()) / 60)
                return True
    except (FileNotFoundError, _json.JSONDecodeError, KeyError):
        pass
    except Exception as e:
        logger.debug("토큰 캐시 로드 실패 (무시): %s", e)
    return False


def _save_cached_token() -> None:
    """현재 메모리 토큰을 디스크에 저장. 파일 권한 0600 강제 (preflight MAJ-5)."""
    try:
        os.makedirs(os.path.dirname(_TOKEN_CACHE_PATH) or "/tmp", exist_ok=True)
        with open(_TOKEN_CACHE_PATH, "w", encoding="utf-8") as f:
            _json.dump({
                "access_token": _token,
                "expires_ts": _token_expires,
                "app_key": KIS_APP_KEY,
            }, f)
        # /tmp 기본 permission 은 0644 — 같은 머신의 다른 프로세스 읽기 가능.
        # 토큰 탈취 시 실자금 거래 가능하므로 owner-only 로 제한.
        try:
            os.chmod(_TOKEN_CACHE_PATH, 0o600)
        except OSError:
            pass  # Windows 등 chmod 미지원 환경은 무시
    except Exception as e:
        logger.debug("토큰 캐시 저장 실패 (무시): %s", e)


def _get_token() -> str:
    """KIS REST 토큰 — 발급원 = GH Actions 단일 (PM 결정 2026-05-31).

    🚨 RULE 1 — KIS 1일 1토큰. 사고 2026-05-31: Railway(/tmp 6h) + GH(file lock 24h)
    두 발급원 독립 발급 → 하루 2토큰. /tmp 는 재시작마다 초기화돼 6h 가드 무력 → 재시작마다
    신규 발급. 해법: 발급원을 GH 1곳으로 일원화, GH 가 Supabase 공유 store 에 publish.

    조회 순서 (KIS_SHARED_TOKEN=1 — 순수 소비자, 발급 절대 안 함):
      1. 메모리 cache 유효 → 반환
      2. Supabase 공유 store (GH publish 분) 유효 → 사용 + /tmp cache. 반환.
      3. /tmp cache fallback (Supabase 일시 장애).
      4. 어디에도 없음 → RuntimeError. GH 가 아직 publish 안 함 — 소비자는 발급 금지.
         (잔고 읽기는 오류 전파, 기타 _get/_post 는 {} 반환. 다음 GH publish 까지 대기.)

    공유 모드가 꺼져도 기본 발급 금지. KIS_ALLOW_SELF_ISSUE=1 명시 opt-in 시에만
    legacy 자체 발급 + /tmp + 24h 가드 경로를 허용한다.
    """
    global _token, _token_expires, _token_source
    with _lock:
        # 1) 메모리 cache 유효
        if _token and time.time() < _token_expires:
            return _token

        # 2) Supabase 공유 store (GH 단일 발급원 publish 분) — Railway 는 읽기만
        srow = _read_shared_token()
        if srow:
            s_tok = srow.get("access_token", "")
            s_exp = _parse_ts(srow.get("expires_at"))
            if s_tok and s_exp and srow.get("app_key_fp") == _app_key_fp():
                if time.time() < s_exp - 300:  # 유효 (5분 여유)
                    _token, _token_expires = s_tok, s_exp - 300
                    _token_source = "shared_consumer"
                    _save_cached_token()
                    logger.info("KIS REST 공유 store 소비 (GH 발급분, 남은: %.0f분)", (s_exp - time.time()) / 60)
                    return _token

        # 3) /tmp cache fallback (Supabase 일시 장애 대비)
        if _load_cached_token():
            _token_source = "tmp_cache"
            return _token  # type: ignore

        # ★ 순수 소비자 모드 — store/cache 어디에도 없음 → 발급 금지 (RULE 1 GH 단일 발급원).
        if _shared_enabled():
            raise RuntimeError(
                "KIS REST 공유 store 유효 토큰 없음 (소비자 모드). "
                "GH Actions 단일 발급원이 아직 발급/publish 안 함 — Railway 발급 금지 (RULE 1)."
            )

        # 🚨 RULE 1 fail-closed (2026-06-17 dual-issuer 사고) — KIS_SHARED_TOKEN/SUPABASE env 가
        #    하나라도 누락되면 _shared_enabled()=False 가 되어 옛 설계는 곧장 self-issue 했다(fail-OPEN).
        #    env 실수 한 번 = 2토큰 발급 = 계좌 제재. 이제 self-issue 는 명시적 opt-in 일 때만 허용.
        #    기본 = 발급 금지(fail-CLOSED). 의도적 legacy 롤백 시에만 KIS_ALLOW_SELF_ISSUE=1 설정.
        if os.environ.get("KIS_ALLOW_SELF_ISSUE", "").strip().lower() not in ("1", "true", "yes", "on"):
            raise RuntimeError(
                "KIS REST 발급 금지 (RULE 1 fail-closed). 공유 store/캐시 없음 + "
                "KIS_ALLOW_SELF_ISSUE 미설정 — Railway self-issue 차단. env 누락이면 "
                "KIS_SHARED_TOKEN=1 / SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY 설정 후 재배포."
            )

        # ── 이하 legacy 롤백 경로 (KIS_ALLOW_SELF_ISSUE=1 명시 opt-in) — 자체 발급 + 24h 가드 ──
        # 4) ★ 24h minimum interval 가드 — cache 만료 직전이어도 24h 안 지났으면 cache 반환.
        #    2026-05-31 RULE 1 정정: 6h → 24h. _load_cached_token() fail 했지만 disk stale 가능.
        try:
            with open(_TOKEN_CACHE_PATH, "r", encoding="utf-8") as f:
                stale = _json.load(f)
            stale_expires = float(stale.get("expires_ts", 0))
            stale_token = stale.get("access_token", "")
            if stale_token and stale_expires:
                # issued_at = expires - 24h (KIS 정책)
                stale_issued = stale_expires - 24 * 3600
                if time.time() - stale_issued < _MIN_ISSUE_INTERVAL_S:
                    logger.warning(
                        "KIS REST 24h minimum interval — stale cache 반환 (정책 위반 차단). "
                        "issued_ts=%.0f, expires_ts=%.0f, now=%.0f",
                        stale_issued, stale_expires, time.time(),
                    )
                    _token = stale_token
                    _token_expires = stale_expires
                    _token_source = "legacy_stale_guard"
                    return _token
        except (FileNotFoundError, _json.JSONDecodeError, KeyError, ValueError):
            pass
        except Exception as e:
            logger.debug("stale cache 검사 실패 (무시): %s", e)

        # 5) 새 발급 (24h 가드 통과 — 당일 미발급 확정 시에만 도달)
        r = requests.post(
            f"{KIS_BASE_URL}/oauth2/tokenP",
            json={
                "grant_type": "client_credentials",
                "appkey": KIS_APP_KEY,
                "appsecret": KIS_APP_SECRET,
            },
            timeout=10,
        )
        r.raise_for_status()
        d = r.json()
        _token = d["access_token"]
        exp_str = d.get("access_token_token_expired", "")
        try:
            exp_dt = datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            _token_expires = exp_dt.timestamp() - 300  # 5분 여유
        except Exception:
            _token_expires = time.time() + 20 * 3600
        _token_source = "self_issue"
        _save_cached_token()
        logger.info("KIS REST 토큰 신규 발급 (legacy 롤백 모드, 만료: %s)", exp_str)
        return _token


def token_status() -> dict:
    """런타임 KIS REST 토큰 상태 — /health 노출용 (RULE 1 관측성, 2026-06-07).

    rule1_ok=False (shared_flag=True 인데 source='self_issue') = Railway 자체 발급 = P0.
    토큰 값/키는 노출 안 함 (app_key_fp = sha256 prefix 12, 키 일치 확인용).
    """
    now = time.time()
    return {
        "shared_flag": _shared_enabled(),
        "source": _token_source,
        "has_valid_token": bool(_token and now < _token_expires),
        "remaining_hours": round((_token_expires - now) / 3600, 1) if _token_expires else None,
        "app_key_fp": _app_key_fp(),
        # self_issue 면 shared_flag 무관하게 위반 — env 누락 시 거짓 True 보고 차단 (2026-06-17 사고).
        "rule1_ok": _token_source != "self_issue",
    }


# 계좌별 토큰 메모리 캐시 — {slug: (token, expires_ts)}. 오퍼레이터는 기존 전역 경로를 쓴다.
_alt_tokens: dict = {}


def _read_shared_token_for(store_id: str) -> Optional[dict]:
    """공유 store 의 특정 행 read. 🚨 read-only — 이 모듈은 어떤 계좌에 대해서도 발급하지 않는다."""
    if not _shared_enabled():
        return None
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/kis_shared_token",
            headers=_sb_headers(),
            params={"id": f"eq.{store_id}", "select": "*"},
            timeout=8,
        )
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as e:
        logger.warning("KIS 공유 토큰 read 실패 (%s): %s", store_id, e)
        return None


def _get_token_for(broker: str) -> str:
    """계좌 슬러그의 토큰. 오퍼레이터는 기존 경로 그대로(동작 불변).

    🚨 추가 계좌는 **공유 store 읽기 전용**. 자체 발급 경로가 아예 없다 — RULE 1 상
    발급원은 GH Actions 하나뿐이고, 여기에 발급을 허용하면 2026-05-31 dual-issuer 사고가
    키 수만큼 재현된다. store 에 없으면 예외로 끊어 주문이 실패하게 둔다.
    """
    if broker == "operator":
        return _get_token()

    creds = broker_credentials(broker)
    if not creds:
        raise BrokerMismatch(f"알 수 없는 계좌 슬러그: {broker!r}")

    cached = _alt_tokens.get(broker)
    if cached and time.time() < cached[1]:
        return cached[0]

    row = _read_shared_token_for(f"kis_rest__{broker}")
    if not row:
        raise RuntimeError(
            f"계좌 {broker!r} 의 공유 토큰 없음 — GH Actions 가 아직 발급/publish 안 함. "
            "Railway 는 발급하지 않는다(RULE 1)."
        )
    fp = hashlib.sha256(creds["app_key"].encode("utf-8")).hexdigest()[:12]
    if row.get("app_key_fp") != fp:
        raise BrokerMismatch(
            f"계좌 {broker!r} 의 store 지문 불일치 — env 앱키와 발급된 토큰이 다른 키다. 주문 차단."
        )
    tok, exp = row.get("access_token", ""), _parse_ts(row.get("expires_at"))
    if not tok or not exp or time.time() >= exp - 300:
        raise RuntimeError(f"계좌 {broker!r} 의 공유 토큰 만료 — 다음 발급까지 대기.")
    _alt_tokens[broker] = (tok, exp - 300)
    return tok


def _headers(tr_id: str, broker: str = "operator") -> dict:
    creds = broker_credentials(broker) if broker != "operator" else None
    return {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {_get_token_for(broker)}",
        "appkey": creds["app_key"] if creds else KIS_APP_KEY,
        "appsecret": creds["app_secret"] if creds else KIS_APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
    }


def _get(path: str, tr_id: str, params: dict, broker: str = "operator", *,
         raise_on_error: bool = False) -> dict:
    try:
        r = requests.get(
            f"{KIS_BASE_URL}{path}",
            headers=_headers(tr_id, broker),
            params=params,
            timeout=8,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        if raise_on_error:
            if isinstance(e, BrokerMismatch):
                raise
            logger.warning("KIS REST 잔고 요청 실패: %s", type(e).__name__)
            raise RuntimeError("KIS balance unavailable") from None
        logger.warning("KIS REST 요청 실패 %s: %s", path, e)
        return {}


def _post(path: str, tr_id: str, body: dict, broker: str = "operator") -> dict:
    try:
        r = requests.post(
            f"{KIS_BASE_URL}{path}",
            headers=_headers(tr_id, broker),
            json=body,
            timeout=8,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        logger.warning("KIS REST POST 실패 %s: %s", path, e)
        return {}


def _split_account(raw: str) -> tuple[str, str]:
    raw = (raw or "").replace("-", "")
    cano = raw[:8] if len(raw) >= 8 else raw
    prdt = raw[8:10] if len(raw) >= 10 else "01"
    return cano, prdt


def _account_parts() -> tuple[str, str]:
    return _split_account(KIS_ACCOUNT_NO)


class BrokerMismatch(RuntimeError):
    """요청한 계좌와 이 프로세스가 쥔 토큰의 앱키가 다름 — 발주 금지."""


def _account_parts_for(broker: str) -> tuple[str, str]:
    """슬러그 → (CANO, ACNT_PRDT_CD). 안전하지 않으면 예외로 끊는다.

    🚨 핵심 안전 속성 — **한 요청 안에서 자격증명 3종(토큰·앱키·계좌번호)이 항상 한 사람
    것으로 묶인다.** 이 함수는 계좌번호만 풀고, 토큰과 appkey 헤더는 _headers(tr_id, broker)
    가 같은 슬러그로 조립한다. 지문 대조는 _get_token_for() 가 공유 store 의 app_key_fp 와
    env 앱키를 맞춰 수행하므로, env 와 발급된 토큰이 다른 키면 거기서 끊긴다.
    잘못된 계좌 체결은 되돌릴 수 없으므로 어느 단계도 조용히 통과시키지 않는다.
    """
    creds = broker_credentials(broker)
    if not creds:
        env_names = (
            "KIS_APP_KEY / KIS_APP_SECRET / KIS_ACCOUNT_NO"
            if broker == "operator"
            else "KIS_APP_KEY__<SLUG> / KIS_APP_SECRET__<SLUG> / KIS_ACCOUNT_NO__<SLUG>"
        )
        raise BrokerMismatch(
            f"알 수 없거나 미설정된 계좌 슬러그: {broker!r}. "
            f"BROKER_SLUGS allowlist 와 {env_names} env 를 확인."
        )
    return _split_account(creds["account_no"])


# ── 일봉 ──

def fetch_daily(ticker: str, days: int = 365) -> list:
    now = datetime.now(KST)
    d = _get(
        "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
        "FHKST03010100",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_DATE_1": (now - timedelta(days=days)).strftime("%Y%m%d"),
            "FID_INPUT_DATE_2": now.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "0",
        },
    )
    candles = []
    for r in reversed(d.get("output2", [])):
        o = int(r.get("stck_oprc", 0) or 0)
        h = int(r.get("stck_hgpr", 0) or 0)
        l = int(r.get("stck_lwpr", 0) or 0)
        c = int(r.get("stck_clpr", 0) or 0)
        v = int(r.get("acml_vol", 0) or 0)
        if h > 0:
            candles.append({
                "date": r.get("stck_bsop_date", ""),
                "open": o, "high": h, "low": l, "close": c, "volume": v,
            })
    return candles


def _fetch_period(ticker: str, period_div: str, days: int) -> list:
    """주봉(W)/월봉(M) 장기 차트 — fetch_daily 와 동일 TR, FID_PERIOD_DIV_CODE 만 변경.

    KIS FHKST03010100 은 호출당 ~100건 캡(연속조회 미사용). 일봉=~5개월, 주봉=~2년, 월봉=~8년.
    상주 토큰 읽기 재사용 — 신규 토큰 발급 없음(RULE 1). 추가 호출은 사용자가 장기 탭 누를 때만.
    """
    now = datetime.now(KST)
    d = _get(
        "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
        "FHKST03010100",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_DATE_1": (now - timedelta(days=days)).strftime("%Y%m%d"),
            "FID_INPUT_DATE_2": now.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": period_div,
            "FID_ORG_ADJ_PRC": "0",
        },
    )
    candles = []
    for r in reversed(d.get("output2", [])):
        o = int(r.get("stck_oprc", 0) or 0)
        h = int(r.get("stck_hgpr", 0) or 0)
        l = int(r.get("stck_lwpr", 0) or 0)
        c = int(r.get("stck_clpr", 0) or 0)
        v = int(r.get("acml_vol", 0) or 0)
        if h > 0:
            candles.append({
                "date": r.get("stck_bsop_date", ""),
                "open": o, "high": h, "low": l, "close": c, "volume": v,
            })
    return candles


def fetch_weekly(ticker: str) -> list:
    """주봉 ~2년 (100주 캡). 중기 추이."""
    return _fetch_period(ticker, "W", 365 * 3)


def fetch_monthly(ticker: str) -> list:
    """월봉 ~8년 (100개월 캡). 전체 기간 장기 추이."""
    return _fetch_period(ticker, "M", 365 * 9)


def fetch_full_history(ticker: str) -> list:
    """전체 상장 기간 월봉 — yfinance(KIS 무관·토큰 0). KIS 일/주/월봉은 호출당 100건 캡이라
    수십 년 전 IPO 까지 못 감 → 장기 '전체' 탭 전용 deep source. KOSPI(.KS)→KOSDAQ(.KQ) 순 시도.
    yfinance 커버리지(보통 2000년대 초~)만큼, 월봉이라 ~수백 캔들로 가벼움. 실패 시 빈 리스트(graceful)."""
    try:
        import yfinance as yf
    except Exception:
        return []
    for suf in (".KS", ".KQ"):
        try:
            hist = yf.Ticker(f"{ticker}{suf}").history(
                period="max", interval="1mo", auto_adjust=False
            )
            if hist is None or hist.empty:
                continue
            out = []
            for idx, row in hist.iterrows():
                try:
                    o = float(row.get("Open") or 0)
                    h = float(row.get("High") or 0)
                    lo = float(row.get("Low") or 0)
                    c = float(row.get("Close") or 0)
                    v = int(row.get("Volume") or 0)
                except Exception:
                    continue
                if h <= 0 or c <= 0:
                    continue
                out.append({
                    "date": idx.strftime("%Y%m%d"),
                    "open": round(o), "high": round(h), "low": round(lo),
                    "close": round(c), "volume": v,
                })
            if out:
                return out
        except Exception:
            continue
    return []


# ── 분봉 ──

def fetch_minute(ticker: str) -> list:
    d = _get(
        "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
        "FHKST03010200",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_HOUR_1": "090000",
            "FID_PW_DATA_INCU_YN": "N",
            "FID_ETC_CLS_CODE": "",
        },
    )
    candles = []
    for r in reversed(d.get("output2", [])):
        o = int(r.get("stck_oprc", 0) or 0)
        h = int(r.get("stck_hgpr", 0) or 0)
        l = int(r.get("stck_lwpr", 0) or 0)
        c = int(r.get("stck_prpr", r.get("stck_clpr", 0)) or 0)
        v = int(r.get("cntg_vol", r.get("acml_vol", 0)) or 0)
        t = r.get("stck_cntg_hour", "")
        if h > 0:
            time_fmt = f"{t[:2]}:{t[2:4]}" if len(t) >= 4 else t
            candles.append({"time": time_fmt, "open": o, "high": h, "low": l, "close": c, "volume": v})
    return candles


# ── 호가 ──

def fetch_orderbook(ticker: str) -> dict:
    d = _get(
        "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
        "FHKST01010200",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
    )
    o1 = d.get("output1", {})
    _i = lambda k: int(o1.get(k, "0") or "0")

    asks, bids = [], []
    for i in range(10, 0, -1):
        p = _i(f"askp{i}")
        v = _i(f"askp_rsqn{i}")
        if p > 0:
            asks.append({"price": p, "volume": v, "side": "ask"})
    for i in range(1, 11):
        p = _i(f"bidp{i}")
        v = _i(f"bidp_rsqn{i}")
        if p > 0:
            bids.append({"price": p, "volume": v, "side": "bid"})

    return {
        "ticker": ticker,
        "asks": asks,
        "bids": bids,
        "total_ask_vol": _i("total_askp_rsqn"),
        "total_bid_vol": _i("total_bidp_rsqn"),
        "timestamp": datetime.now(KST).isoformat(),
    }


# ── 체결 ──

def fetch_trades(ticker: str) -> list:
    d = _get(
        "/uapi/domestic-stock/v1/quotations/inquire-time-itemconclusion",
        "FHPST01060000",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_HOUR_1": "",
        },
    )
    trades = []
    for r in (d.get("output", []) or [])[:30]:
        h = str(r.get("stck_cntg_hour", "") or "")
        price = int(r.get("stck_prpr", "0") or "0")
        change = int(r.get("prdy_vrss", "0") or "0")
        sign = str(r.get("prdy_vrss_sign", "3") or "3")
        vol = int(r.get("cntg_vol", "0") or "0")
        pct = float(r.get("prdy_ctrt", "0") or "0")
        side = "buy" if sign in ("1", "2") else ("sell" if sign in ("4", "5") else "neutral")
        time_fmt = f"{h[:2]}:{h[2:4]}:{h[4:6]}" if len(h) >= 6 else h
        if price > 0:
            trades.append({
                "time": time_fmt, "price": price,
                "change": change, "change_pct": pct,
                "volume": vol, "side": side,
            })
    return trades


# ── 현재가 ──

def fetch_price(ticker: str) -> dict:
    d = _get(
        "/uapi/domestic-stock/v1/quotations/inquire-price",
        "FHKST01010100",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
    )
    o = d.get("output", {})
    _i = lambda k: int(o.get(k, "0") or "0")
    _f = lambda k: float(o.get(k, "0") or "0")
    return {
        "price": _i("stck_prpr"),
        "prev_close": _i("stck_sdpr"),
        "change": _i("prdy_vrss"),
        "change_pct": _f("prdy_ctrt"),
        "volume": _i("acml_vol"),
        "open": _i("stck_oprc"),
        "high": _i("stck_hgpr"),
        "low": _i("stck_lwpr"),
        "upper_limit": _i("stck_mxpr"),
        "lower_limit": _i("stck_llam"),
    }


# ── 해외주식 현재가 (2026-08-09 신설) ────────────────────────────────────────
# 🚨 왜 Railway 에 두나: 오퍼레이터 챗이 US 종목을 물으면 가격 축이 0 이었다. KIS 해외
#   현재가 API 는 kis_broker 에 이미 있었지만 **소비 경로**가 없었다. 로컬에서 직접 부르면
#   자체 토큰 발급이 필요한데(로컬 .env 앱키 ≠ GH 발급 앱키) 그건 RULE 1 위반이다.
#   Railway 는 공유 store 순수 소비자(발급 0)라 여기 두는 것이 유일하게 정합한 자리다.
_US_EXCD_ORDER = ("NAS", "NYS", "AMS")
_US_EXCD_CACHE: Dict[str, str] = {}   # 티커 → 거래소. 거래소 맵이 없어 탐색 결과를 재사용한다.


def fetch_us_price(ticker: str, excd: str = "") -> dict:
    """해외주식 현재체결가 — /uapi/overseas-price/v1/quotations/price (HHDFS00000300).

    excd 미지정이면 NAS→NYS→AMS 순으로 탐색하고 성공한 거래소를 캐시한다(유니버스에
    거래소 맵이 없다). 값 없으면 {} — 조인/응답을 막지 않는다.
    """
    tk = (ticker or "").strip().upper()
    if not tk:
        return {}
    order = (excd,) if excd else (_US_EXCD_CACHE.get(tk),) + _US_EXCD_ORDER
    for ex in order:
        if not ex:
            continue
        o = _get("/uapi/overseas-price/v1/quotations/price", "HHDFS00000300",
                 {"AUTH": "", "EXCD": ex, "SYMB": tk}).get("output") or {}
        try:
            last = float(o.get("last") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if last <= 0:
            continue
        _US_EXCD_CACHE[tk] = ex
        _f = lambda k: float(o.get(k) or 0)         # noqa: E731
        return {
            "price": last,
            "prev_close": _f("base") or None,
            "change": _f("diff") or None,
            "change_pct": _f("rate"),
            "volume": int(_f("tvol")),
            "amount": _f("tamt") or None,
            "currency": o.get("curr") or "USD",
            "excd": ex,
            "sign": o.get("sign"),          # 1상한 2상승 3보합 4하한 5하락
            "tradable": o.get("ordy"),      # 주문 가능 여부 문자열
        }
    return {}


def fetch_index(index_cd: str = "0001") -> dict:
    """업종 현재지수 — inquire-index-price, tr_id FHPUP02100000 (kis_broker.get_index_price 미러).

    index_cd: 0001=코스피, 1001=코스닥. KIS_SHARED_TOKEN 순수 소비자(발급 0, RULE 1 안전).
    필드 방어 파싱 — 값 0 이면 프론트가 macro_snapshot 폴백 (PM 2026-08-03 KR 지수 실시간화).
    """
    try:
        d = _get(
            "/uapi/domestic-stock/v1/quotations/inquire-index-price",
            "FHPUP02100000",
            {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": index_cd},
        )
        o = d.get("output") if isinstance(d, dict) else None
        if isinstance(o, list):  # 일부 KIS TR = output 이 list — dict 가정 시 AttributeError(500 사고 2026-08-03)
            o = o[0] if o and isinstance(o[0], dict) else {}
        if not isinstance(o, dict):
            o = {}

        def _f(k: str) -> float:
            try:
                return float(o.get(k, "0") or "0")
            except (TypeError, ValueError):
                return 0.0

        out = {
            "price": _f("bstp_nmix_prpr"),
            "change": _f("bstp_nmix_prdy_vrss"),
            "change_pct": _f("bstp_nmix_prdy_ctrt"),
            "volume": _f("acml_vol"),
        }
        if out["price"] <= 0 and isinstance(d, dict):
            logger.warning("fetch_index %s 값 0 — rt_cd=%s keys=%s", index_cd, d.get("rt_cd"), list(d)[:6])
        return out
    except Exception as e:  # 어떤 예외도 500 승격 금지 — 프론트는 스냅샷 폴백
        logger.warning("fetch_index 실패 %s: %s", index_cd, e)
        return {"price": 0.0, "change": 0.0, "change_pct": 0.0, "volume": 0.0, "error": str(e)[:120]}


def _valid_price_bar(open_price: float, high: float, low: float, close: float) -> bool:
    # The provider can leave individual fields empty on a partially reported day.
    return math.isfinite(high) and 0 < low <= open_price <= high and low <= close <= high


def fetch_index_daily(index_cd: str = "0001") -> list:
    """업종 일자별 지수(일봉) — FHPUP02120000 (kis_broker.get_index_daily 미러, 90일).

    fetch_daily(종목)와 동일 캔들 shape 로 파싱: [{date,open,high,low,close,volume}] 과거→최신.
    지수 = 소수라 float. 전 경로 방어 (500 승격 금지 — 2026-08-03 NameError 사고 계열 교훈).
    """
    try:
        now = datetime.now(KST)
        d = _get(
            "/uapi/domestic-stock/v1/quotations/inquire-index-daily-price",
            "FHPUP02120000",
            {
                "FID_COND_MRKT_DIV_CODE": "U",
                "FID_INPUT_ISCD": index_cd,
                # 🚨 실측(2026-08-03): 이 TR 은 DATE_1 을 역방향 앵커로 해석 — DATE_1 직전 ~100봉 반환,
                #   DATE_2 무시. now-90d 를 넣으면 석 달 전에서 끊긴 창이 온다. 앵커 = 오늘.
                "FID_INPUT_DATE_1": now.strftime("%Y%m%d"),
                "FID_INPUT_DATE_2": now.strftime("%Y%m%d"),
                "FID_PERIOD_DIV_CODE": "D",
            },
        )
        rows = d.get("output") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            rows = d.get("output2") if isinstance(d, dict) and isinstance(d.get("output2"), list) else []

        def _f(r: dict, k: str) -> float:
            try:
                return float(r.get(k, "0") or "0")
            except (TypeError, ValueError):
                return 0.0

        candles = []
        for r in reversed(rows):
            if not isinstance(r, dict):
                continue
            o = _f(r, "bstp_nmix_oprc")
            h = _f(r, "bstp_nmix_hgpr")
            l = _f(r, "bstp_nmix_lwpr")
            cl = _f(r, "bstp_nmix_prpr")
            v = _f(r, "acml_vol")
            if _valid_price_bar(o, h, l, cl) and math.isfinite(v) and v >= 0:
                candles.append({
                    "date": r.get("stck_bsop_date", "") or "",
                    "open": o, "high": h, "low": l, "close": cl, "volume": v,
                })
        return candles
    except Exception as e:
        logger.warning("fetch_index_daily 실패 %s: %s", index_cd, e)
        return []


# 미국 지수 심볼 (KIS 해외지수) — PM 2026-08-05 "나스닥·필라델피아 반도체 정보량 없다".
_US_INDEX_CODES = {
    "nasdaq": "COMP",   # 나스닥종합
    "sp500": "SPX",     # S&P 500
    "sox": "SOX",       # 필라델피아 반도체
    "dow": "DJI",       # 다우존스
}


def fetch_us_index_daily(key: str = "nasdaq", days: int = 200) -> list:
    """미국 지수 일봉 — inquire-daily-chartprice(FHKST03030100, 해외 N). fetch_daily 캔들 shape 정합.

    필드는 국내와 다름(ovrs_nmix_*). rt_cd/필드 부재 시 빈 리스트(프론트 폴백) — 500 승격 금지.
    """
    try:
        code = _US_INDEX_CODES.get(key, key.upper())
        now = datetime.now(KST)
        d = _get(
            "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice",
            "FHKST03030100",
            {
                "FID_COND_MRKT_DIV_CODE": "N",
                "FID_INPUT_ISCD": code,
                "FID_INPUT_DATE_1": (now - timedelta(days=days)).strftime("%Y%m%d"),
                "FID_INPUT_DATE_2": now.strftime("%Y%m%d"),
                "FID_PERIOD_DIV_CODE": "D",
            },
        )
        rows = d.get("output2") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            logger.warning("fetch_us_index_daily %s output2 부재 rt_cd=%s", key,
                           d.get("rt_cd") if isinstance(d, dict) else "?")
            return []

        def _f(r: dict, *keys: str) -> float:
            for k in keys:
                v = r.get(k)
                if v not in (None, ""):
                    try:
                        return float(str(v).replace(",", ""))
                    except (TypeError, ValueError):
                        continue
            return 0.0

        out = []
        for r in reversed(rows):
            if not isinstance(r, dict):
                continue
            h = _f(r, "ovrs_nmix_hgpr", "stck_hgpr")
            o = _f(r, "ovrs_nmix_oprc", "stck_oprc")
            low = _f(r, "ovrs_nmix_lwpr", "stck_lwpr")
            close = _f(r, "ovrs_nmix_prpr", "stck_clpr")
            volume = _f(r, "acml_vol")
            if not _valid_price_bar(o, h, low, close) or not math.isfinite(volume) or volume < 0:
                continue
            out.append({
                "date": r.get("stck_bsop_date", "") or r.get("xymd", ""),
                "open": o, "high": h, "low": low, "close": close, "volume": volume,
            })
        return out
    except Exception as e:
        logger.warning("fetch_us_index_daily 실패 %s: %s", key, e)
        return []


def fetch_program_trade(market: str = "K") -> dict:
    """KIS 프로그램매매 종합현황(시간) — comp-program-trade-today, tr_id FHPPG04600101.

    2026-06-03: KRX getJsonData 스크래핑(해외IP 차단 + 안티봇 LOGOUT)을 KIS 공식 API 로 대체.
    토큰 인증이라 IP/안티봇 무관. market: K(코스피)/Q(코스닥). output 구조는 raw 반환 —
    collector 측에서 차익/비차익 순매수 필드 매핑 (실호출로 필드명 확정 후).
    """
    d = _get(
        "/uapi/domestic-stock/v1/quotations/comp-program-trade-today",
        "FHPPG04600101",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_MRKT_CLS_CODE": market,
            "FID_SCTN_CLS_CODE": "",
            "FID_INPUT_ISCD": "",
            "FID_COND_MRKT_DIV_CODE1": "",
            "FID_INPUT_HOUR_1": "",
        },
    )
    return d


# ── 국내 주문 ──

def place_kr_order(ticker: str, side: str, qty: int, price: int, order_type: str,
                   broker: str = "operator") -> dict:
    cano, prdt = _account_parts_for(broker)
    tr_id = "TTTC0802U" if side == "buy" else "TTTC0801U"
    data = _post(
        "/uapi/domestic-stock/v1/trading/order-cash",
        tr_id,
        {
            "CANO": cano,
            "ACNT_PRDT_CD": prdt,
            "PDNO": ticker.zfill(6),
            "ORD_DVSN": order_type,
            "ORD_QTY": str(qty),
            "ORD_UNPR": str(price),
        },
        broker,
    )
    if data.get("rt_cd") != "0":
        return {"success": False, "message": data.get("msg1", "주문 실패"), "raw": data}
    output = data.get("output", {})
    return {"success": True, "order_id": output.get("ODNO", ""), "message": data.get("msg1", "주문 접수"), "raw": data}


# ── 해외 주문 ──

def place_us_order(excd: str, ticker: str, side: str, qty: int, price: float, order_type: str,
                   broker: str = "operator") -> dict:
    cano, prdt = _account_parts_for(broker)
    tr_id = "TTTT1002U" if side == "buy" else "TTTT1006U"
    data = _post(
        "/uapi/overseas-stock/v1/trading/order",
        tr_id,
        {
            "CANO": cano,
            "ACNT_PRDT_CD": prdt,
            "OVRS_EXCG_CD": excd,
            "PDNO": ticker,
            "ORD_DVSN": order_type,
            "ORD_QTY": str(qty),
            "OVRS_ORD_UNPR": str(price),
        },
        broker,
    )
    if data.get("rt_cd") != "0":
        return {"success": False, "message": data.get("msg1", "주문 실패"), "raw": data}
    output = data.get("output", {})
    return {"success": True, "order_id": output.get("ODNO", ""), "message": data.get("msg1", "주문 접수"), "raw": data}


# ── 잔고 조회 ──

def get_balance(market: str = "kr", broker: str = "operator") -> dict:
    cano, prdt = _account_parts_for(broker)
    if market == "us":
        data = _get(
            "/uapi/overseas-stock/v1/trading/inquire-balance",
            "TTTS3012R",
            {
                "CANO": cano, "ACNT_PRDT_CD": prdt,
                "OVRS_EXCG_CD": "NASD", "TR_CRCY_CD": "USD",
                "CTX_AREA_FK200": "", "CTX_AREA_NK200": "",
            },
            broker,
            raise_on_error=True,
        )
    else:
        data = _get(
            "/uapi/domestic-stock/v1/trading/inquire-balance",
            "TTTC8434R",
            {
                "CANO": cano, "ACNT_PRDT_CD": prdt,
                "AFHR_FLPR_YN": "N", "OFL_YN": "",
                "INQR_DVSN": "02", "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "01", "CTX_AREA_FK100": "", "CTX_AREA_NK100": "",
            },
            broker,
            raise_on_error=True,
        )
    # KR/US summary shapes differ; empty holdings and zero amounts are valid.
    # An absent/failed summary is unavailable, never an empty account.
    if (not isinstance(data, dict) or data.get("rt_cd") != "0"
            or not isinstance(data.get("output1"), list)
            or not isinstance(data.get("output2"), (dict, list))):
        raise RuntimeError("KIS balance unavailable")
    summaries = data["output2"]
    summary = (summaries[0] if summaries else None) if isinstance(summaries, list) else summaries
    if not isinstance(summary, dict) or not summary:
        raise RuntimeError("KIS balance unavailable")
    if market != "us":
        # The KR balance card requires these three amounts from output2[0].
        try:
            if not isinstance(summaries, list):
                raise ValueError
            for field in ("dnca_tot_amt", "tot_evlu_amt", "evlu_pfls_smtl_amt"):
                value = summary.get(field)
                if isinstance(value, bool) or not math.isfinite(float(value)):
                    raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise RuntimeError("KIS balance unavailable") from None
    return data
