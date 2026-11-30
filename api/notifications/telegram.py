"""
텔레그램 알림 모듈
- 손절/매수 알림
- 일일 리포트 전송
- 최종 메시지 중복 방지 (파일 기반 영속, hash 기반, TTL = TELEGRAM_ALERT_DEDUPE_HOURS)
- 통수 적재 (data/telegram_volume.jsonl) — quiet hours v0 효과 측정용
"""
from __future__ import annotations
import hashlib
import json
import math
import os
import re
import sys
import time
import requests
from typing import Any, Dict, List, Optional

from api.intelligence.display_verdict import BUY_GRADES, recommendation_grade, recommendation_quality
from api.notifications.essential_policy import (
    should_send_notification, is_essential_alert, essential_only_enabled,
)

from api.config import (
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_ALERT_DEDUPE_HOURS,
    now_kst,
)


# 🚨 2026-08-17 — env 우회 신설. 아래 `_DEDUPE_STORE_PATH` 는 처음부터 우회가 있어
#   테스트가 tmp 로 돌렸는데, 이 원장만 하드코딩이라 **테스트가 운영 원장에 실제로 append**
#   해왔다. 실측: origin/main 의 telegram_volume.jsonl 2,991행 중 **84행이 픽스처**
#   ("동일 본문"·"야간 routine 알림"·"긴급 critical" — tests/test_quiet_hours.py 발) ·
#   6/03 8행 · 8/16 32행 · 8/17 44행. 소비처에 오퍼레이터 콕핏(`cockpit_aggregate.py`)과
#   `novelty.py` 가 있어 관측이 오염된다. 두 경로의 규약을 대칭으로 맞춘다.
_VOLUME_LEDGER_PATH = os.environ.get("TELEGRAM_VOLUME_LEDGER_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "telegram_volume.jsonl",
)
_VOLUME_LEDGER_MAX = 10000

_DEDUPE_STORE_PATH = os.environ.get("TELEGRAM_DEDUPE_STORE_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "telegram_dedupe_global.json",
)
_DEDUPE_STORE_MAX = 2000


def _append_volume_ledger(entry: Dict[str, Any]) -> None:
    """매 send_message 호출 시 1 line 적재. try/finally + logged=True stderr.

    feedback_data_collection_verification_mandatory 정합:
      - silent skip 절대 금지 (실패해도 stderr 명시)
      - logged=True 표식
    적재 schema: ts_kst, outcome (sent/quiet_skip/dedupe_skip/policy_skip/no_token/api_fail/exception),
                 bypass_quiet, fingerprint, msg_first_line (헤더 1줄, 종목명 마스킹 X — fp 로 식별)
    """
    logged = False
    blocked = ""
    try:
        # 🚨 적재 시점 schema 가드 (2026-08-15 배선). 사후 detect 가 아니라 사전 차단이다.
        #    구조 위반(필수 필드 부재/타입 불일치)만 막고, 못 보던 outcome 값은 통과 + 경고.
        #    import 는 지연 — jsonl_schemas 가 pandera/pandas 를 끌어오므로 모듈 임포트 비용을
        #    telegram.py 전체에 지우지 않는다.
        try:
            from api.observability.jsonl_schemas import (
                TELEGRAM_VOLUME_SCHEMA, TELEGRAM_VOLUME_ENUMS, guard_append,
            )
            ok, blocked = guard_append(
                entry, TELEGRAM_VOLUME_SCHEMA, TELEGRAM_VOLUME_ENUMS,
                label="telegram_volume.jsonl",
            )
            if not ok:
                return
        except ImportError:
            pass  # 가드 부재로 적재를 막지 않는다 — 원 결함보다 수집 중단이 나쁘다

        os.makedirs(os.path.dirname(_VOLUME_LEDGER_PATH), exist_ok=True)
        existing: List[Dict[str, Any]] = []
        if os.path.isfile(_VOLUME_LEDGER_PATH):
            with open(_VOLUME_LEDGER_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        existing.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        existing.append(entry)
        if len(existing) > _VOLUME_LEDGER_MAX:
            existing = existing[-_VOLUME_LEDGER_MAX:]
        with open(_VOLUME_LEDGER_PATH, "w", encoding="utf-8") as f:
            for item in existing:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        logged = True
    finally:
        sys.stderr.write(
            f"[telegram_volume] outcome={entry.get('outcome')} "
            f"bypass_quiet={entry.get('bypass_quiet')} logged={logged}"
            + (f" BLOCKED={blocked}" if blocked else "")
            + "\n"
        )


def _html_escape(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_observed_metric(fields: object, key: str, unit: str) -> str:
    """Format an observed score or probability for a Telegram report."""
    value = fields.get(key) if isinstance(fields, dict) else None
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return "미확인"
    try:
        if math.isfinite(float(value)):
            return f"{value}{unit}"
    except (ValueError, OverflowError):
        pass
    return "미확인"


# ── 최종 메시지 중복 방지 (파일 기반 영속, 2026-05-12) ──
# 이전: 프로세스 내 set 만 — 5분 cron 새 프로세스마다 빈 set 이라 cross-cron dedupe 사실상 무효.
# 사례: 5/12 05:28~05:57 동일 fp `bba9b1...` 7회 통과 → 사용자 spam 호소.
# 변경: data/telegram_dedupe_global.json 에 {fp: last_sent_unix} 저장.
#       TTL = TELEGRAM_ALERT_DEDUPE_HOURS (default 8h).
#       cron 간 / 프로세스 간 영속 적용.
# (alert-item 단위 dedupe 는 telegram_dedupe.py — portfolio.json 메타에 따로 저장 / 이쪽은 최종 합쳐진 message 단위.)


def _dedupe_load() -> Dict[str, float]:
    try:
        if os.path.isfile(_DEDUPE_STORE_PATH):
            with open(_DEDUPE_STORE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): float(v) for k, v in data.items()}
    except (json.JSONDecodeError, ValueError, OSError) as e:
        sys.stderr.write(f"[telegram_dedupe_store] load fail: {e}\n")
    return {}


def _dedupe_save(store: Dict[str, float]) -> None:
    try:
        os.makedirs(os.path.dirname(_DEDUPE_STORE_PATH), exist_ok=True)
        if len(store) > _DEDUPE_STORE_MAX:
            # 가장 오래된 항목부터 잘라냄
            keep = sorted(store.items(), key=lambda kv: kv[1], reverse=True)[:_DEDUPE_STORE_MAX]
            store = dict(keep)
        with open(_DEDUPE_STORE_PATH, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False)
    except OSError as e:
        sys.stderr.write(f"[telegram_dedupe_store] save fail: {e}\n")


def _dedupe_prune(store: Dict[str, float], now: float) -> None:
    ttl = max(1, TELEGRAM_ALERT_DEDUPE_HOURS) * 3600
    stale = [k for k, ts in store.items() if (now - float(ts)) > ttl]
    for k in stale:
        del store[k]


def _dedupe_check_and_mark(fp: str, now: Optional[float] = None) -> bool:
    """True 이면 신규 (지금 발송 가능), False 이면 TTL 내 이미 발송됨 (skip).
    신규일 때 즉시 mark 하여 race 좁힘.
    """
    now = now if now is not None else time.time()
    ttl = max(1, TELEGRAM_ALERT_DEDUPE_HOURS) * 3600
    store = _dedupe_load()
    _dedupe_prune(store, now)
    last = store.get(fp)
    if last is not None and (now - float(last)) < ttl:
        _dedupe_save(store)
        return False
    store[fp] = now
    _dedupe_save(store)
    return True


def _dedupe_release(fp: str) -> None:
    """전송 실패 시 호출 — 다음 시도 허용."""
    store = _dedupe_load()
    if fp in store:
        del store[fp]
        _dedupe_save(store)


def reset_message_dedupe_cache() -> None:
    """테스트/수동 리셋용. 파일까지 비움."""
    try:
        if os.path.isfile(_DEDUPE_STORE_PATH):
            os.remove(_DEDUPE_STORE_PATH)
    except OSError:
        pass

# 정규화 — 타임스탬프/분-단위 차이가 동일 의미 메시지를 중복 처리하지 못 하는 것 방지
_TS_PATTERNS = [
    re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?"),  # 2026-04-20 14:30:00
    re.compile(r"\d{2}:\d{2}(:\d{2})?"),                        # 14:30, 14:30:00
    re.compile(r"\d+[일시분초]\s*전"),                            # "3분 전", "1시간 전"
    re.compile(r"\d{4}-\d{2}-\d{2}"),                           # 2026-04-20
]


def _message_fingerprint(text: str) -> str:
    """메시지 본문 정규화 후 SHA-256. 공백/타임스탬프/상대시각 차이는 무시."""
    t = text or ""
    for pat in _TS_PATTERNS:
        t = pat.sub("", t)
    t = re.sub(r"\s+", " ", t).strip()
    return hashlib.sha256(t.encode("utf-8")).hexdigest()[:24]


def send_message(text: str, dedupe: bool = True, *, bypass_quiet: bool = False,
                 source: str = "", notification_kind: str = "unspecified") -> bool:
    """텔레그램 메시지 전송.

    dedupe=True (기본): 프로세스 내 이미 보낸 동일 메시지면 skip (완전 중복 방지).
    dedupe=False: hash 체크 우회 (강제 발송 — 예: 상태 업데이트 재전송).
    bypass_quiet=True: 야간 묵음(Quiet Hours) 우회. CRITICAL 채널 (deadman, 자동매매 체결,
        VAMS 손절, circuit breaker, 수동 명령 응답) 만 사용.
    source: 발송 source 식별자 (예: "kis_token_refresh", "cron_health_monitor",
        "sec_8k_alert", "vams_circuit"). volume_ledger 추적 + spam 시 source 즉시 식별
        가능 (P1-4 dispatch_chain hotfix 후속 2026-05-16). 미설정이면 GITHUB_WORKFLOW
        env 에서 자동 추정.
    """
    import os as _os
    # source 자동 추정 — 빈 source 시 GH Actions env 에서 workflow 이름 가져옴
    if not source:
        source = _os.environ.get("GITHUB_WORKFLOW") or _os.environ.get("VERITY_TELEGRAM_SOURCE") or "unknown"

    fp_full = _message_fingerprint(text)
    first_line = (text or "").split("\n", 1)[0][:120]
    base_entry: Dict[str, Any] = {
        "ts_kst": now_kst().strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "bypass_quiet": bool(bypass_quiet),
        "fingerprint": fp_full,
        "msg_first_line": first_line,
        "source": source,
    }

    if not should_send_notification(text, source=source, kind=notification_kind):
        _append_volume_ledger({**base_entry, "outcome": "policy_skip"})
        return False

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(f"[Telegram] 토큰/챗ID 미설정 → 콘솔 출력:\n{text}")
        _append_volume_ledger({**base_entry, "outcome": "no_token"})
        return False

    if not bypass_quiet:
        try:
            from api.notifications.quiet_hours import is_quiet_hours, quiet_hours_label
            if is_quiet_hours():
                print(f"[Telegram] quiet hours skip ({quiet_hours_label()})")
                _append_volume_ledger({**base_entry, "outcome": "quiet_skip"})
                return False
        except Exception as e:
            print(f"[Telegram] quiet hours check failed (fail-open): {e}")

    if dedupe:
        fp = fp_full
        # 영속 dedupe: 다른 cron 프로세스에서 TTL 내 같은 fp 발송했으면 skip.
        if not _dedupe_check_and_mark(fp):
            print(f"[Telegram] 중복 메시지 스킵 (fp={fp}, TTL={TELEGRAM_ALERT_DEDUPE_HOURS}h)")
            _append_volume_ledger({**base_entry, "outcome": "dedupe_skip"})
            return False
    else:
        fp = None

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }

    try:
        resp = requests.post(url, json=payload, timeout=10)
        if resp.status_code == 200:
            print("[Telegram] 메시지 전송 성공")
            _append_volume_ledger({**base_entry, "outcome": "sent"})
            return True
        else:
            # 실패 시 fingerprint 해제 — 다음 번 재시도 허용
            if fp is not None:
                _dedupe_release(fp)
            print(f"[Telegram] 전송 실패: {resp.status_code} {resp.text}")
            _append_volume_ledger({**base_entry, "outcome": "api_fail", "status_code": resp.status_code})
            return False
    except Exception as e:
        if fp is not None:
            _dedupe_release(fp)
        print(f"[Telegram] 오류: {e}")
        _append_volume_ledger({**base_entry, "outcome": "exception"})
        return False




# 알림 문구 → 유형 shape. 수치와 선행 종목명을 지워 같은 규칙이 한 줄로 모이게 한다.
#   "삼성전자 수익률 -8.3% — 손절선 접근" → "· 수익률 # — 손절선 접근"
#   "기아 수익률 -12.7% — 손절선 접근"   → "· 수익률 # — 손절선 접근"
_SHAPE_NUM = re.compile(r"[\d,.\-+%]+")


def _alert_shape(msg: str) -> str:
    body = _SHAPE_NUM.sub("#", msg or "")
    # 선행 고유명사(종목명) 1토큰 제거 — 뒤에 조사/공백이 오는 첫 어절
    parts = body.split(" ", 1)
    if len(parts) == 2 and len(parts[0]) <= 12:
        body = "· " + parts[1]
    return body[:80]


_ALERT_TYPE_LEDGER_PATH = os.path.join(
    os.path.dirname(_VOLUME_LEDGER_PATH), "alert_type_ledger.jsonl")


def _append_alert_type_ledger(crit: List[Dict[str, Any]],
                              rest: List[Dict[str, Any]]) -> None:
    """알림 **유형별** 적재 (2026-08-07 신설, 관측 전용).

    배경: volume 장부는 배치 헤더만 남겨 "🚨 VERITY 긴급 알림" 83건(3주)이 어느 유형에서
    나왔는지 알 수 없었다. CRITICAL 안에 매크로 국면 서술(VIX·리세션확률·미장급락 —
    같은 국면이면 며칠씩 반복)과 보유 종목 액션(손절 접근·매도 권고 — 1회성·행동 가능)이
    섞여 있는데, 비율을 모르면 어느 쪽을 낮출지 정할 수 없다.

    🚨 발송 여부와 무관하게 **생성된 알림**을 기록한다 — quiet hours·dedupe 로 안 간 것도
    "시스템이 긴급이라고 판단한 횟수"라 정비 근거에 필요하다.
    실패해도 알림 경로를 죽이지 않는다.
    """
    if not crit and not rest:
        return
    try:
        os.makedirs(os.path.dirname(_ALERT_TYPE_LEDGER_PATH), exist_ok=True)
        ts = now_kst().strftime("%Y-%m-%dT%H:%M:%S+09:00")
        with open(_ALERT_TYPE_LEDGER_PATH, "a", encoding="utf-8") as f:
            for level, group in (("CRITICAL", crit), ("OTHER", rest)):
                for a in group:
                    # 🚨 발신원이 스키마 둘을 쓴다 — vams/engine 은 `type`,
                    #   alert_engine 은 `category`. 하나만 읽으면 대부분 unknown 이 된다
                    #   (alert_engine 에 "type" 0건 / "category" 다수). 둘 다 남기고
                    #   집계 키는 type → category 순으로 폴백한다.
                    f.write(json.dumps({
                        "ts_kst": ts,
                        "level": level,
                        "key": a.get("type") or a.get("category") or "unknown",
                        "type": a.get("type"),
                        "category": a.get("category"),
                        "declared_level": a.get("level"),
                        # 수치·종목명을 지운 형태 — 같은 규칙이 같은 shape 로 모인다
                        "shape": _alert_shape(str(a.get("message") or "")),
                    }, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001 — 관측 실패가 알림을 죽이지 않는다
        print(f"[telegram] alert_type ledger 실패: {type(e).__name__}: {e}", file=sys.stderr)


# 🚨 2026-08-17 — 야간(quiet hours) 통과 자격. PM 지시 "알림이 너무 많다" 실측 후 도입.
#   실측(최근 8일, 픽스처 제외): 실발송 98건 중 **야간 30건(31%)** 이고 그중 **28건이
#   "🚨 긴급" 묶음**이었다. CRITICAL 내역 = macro 125 · earnings 63 · STOP_LOSS 40 · unknown 19
#   — 즉 **macro+earnings 가 CRITICAL 의 76%** 인데 이 둘이 새벽 0·2·4·5시에 깨웠다.
#
#   기준: **돈이 움직이는 것만 깨운다.** 손절·노출차단·부분청산·신규매수는 행동 가능하고
#   시점이 중요하다. 거시 국면·실적 발표는 정보성이라 장 열릴 때 봐도 늦지 않는다
#   (게다가 같은 국면이면 며칠씩 반복된다 — 장부 함수 docstring 이 이미 지적한 성질).
#
#   🚨 레벨(CRITICAL)은 건드리지 않는다 — 그건 다른 소비처가 읽는다. 여기서 바꾸는 것은
#   **야간 통과 자격뿐**이고, 낮에는 종전과 동일하게 전부 발송된다.
_QUIET_BYPASS_KEYS = {"STOP_LOSS", "EXPOSURE_BLOCK", "PARTIAL_EXIT", "NEW_BUY"}


def _alert_key(a: Dict[str, Any]) -> str:
    """장부와 **같은 폴백 순서** — type → category → unknown. 두 스키마가 공존한다."""
    return str(a.get("type") or a.get("category") or "unknown")


def _may_bypass_quiet(alerts: List[Dict[str, Any]]) -> bool:
    """묶음에 집행 계열이 하나라도 있으면 야간 통과.

    🚨 보수적으로 OR 로 판정한다 — 손절 1건이 거시 5건과 같이 묶였다고 그 손절을
    아침까지 묻어두면 안 된다. 묶음을 쪼개는 것은 별건(발송 횟수가 늘어난다).
    """
    return any(_alert_key(a) in _QUIET_BYPASS_KEYS for a in alerts)


def send_alerts(alerts: list[dict], *, sent_alerts: Optional[List[Dict[str, Any]]] = None) -> bool:
    """알림 목록 전송. 성공 시 True (토큰 미설정 시 콘솔만이면 False).

    2026-05-12 정책 변경 (사용자 spam 호소):
      - 묶음 단위 bypass 폐기. CRITICAL 알림과 나머지(WARNING/INFO) 분리하여 각각 묶음 발송.
      - 집행 계열 CRITICAL 포함 묶음만 야간 통과. WARNING/INFO는 quiet hours 적용.
      - TELEGRAM_CRITICAL_ONLY=1 이면 CRITICAL 외 묶음을 생략한다.
      - essential 모드는 생성 원장을 보존한 뒤 필요한 항목만 발송한다.
    """
    if not alerts:
        return False

    try:
        from api.config import TELEGRAM_CRITICAL_ONLY
    except Exception:
        TELEGRAM_CRITICAL_ONLY = False  # type: ignore

    crit = [a for a in alerts if str(a.get("level", "")).upper() == "CRITICAL"]
    rest = [a for a in alerts if str(a.get("level", "")).upper() != "CRITICAL"]

    sent_any = False

    # 🚨 2026-08-07 — 묶음 안의 **유형**을 별도 장부에 남긴다.
    #   volume 장부는 배치 헤더("🚨 VERITY 긴급 알림")만 기록해, 3주간 긴급 83건이
    #   어느 유형에서 나왔는지 셀 수 없었다. 어느 알림이 시끄러운지 모르면 정비도 못 한다.
    #   발송 성공 여부와 무관하게 **생성된 알림**을 기록한다(quiet/dedupe 로 안 간 것도 관측 대상).
    _append_alert_type_ledger(crit, rest)

    # Record every generated alert above; restrict only the outgoing batches.
    essential_only = essential_only_enabled()
    if essential_only:
        crit = [a for a in crit if is_essential_alert(a)]
        rest = [a for a in rest if is_essential_alert(a)]

    if crit:
        lines = ["<b>🚨 긴급 알림</b>\n"]
        for alert in crit:
            lines.append(alert["message"])
        # 🚨 2026-08-17 — 종전에는 CRITICAL 묶음이 **무조건** 야간을 통과했다.
        #   실측상 그 통과의 대부분이 거시·실적(정보성)이라 새벽에 깨웠다.
        #   이제 집행 계열이 포함된 묶음만 통과한다 (`_may_bypass_quiet`).
        if send_message("\n".join(lines), bypass_quiet=_may_bypass_quiet(crit),
                        notification_kind="essential" if essential_only else "unspecified"):
            sent_any = True
            if sent_alerts is not None:
                sent_alerts.extend(crit)

    if rest and not TELEGRAM_CRITICAL_ONLY:
        lines = ["<b>🔔 알림</b>\n"]
        for alert in rest:
            lines.append(alert["message"])
        if send_message("\n".join(lines), bypass_quiet=False,
                        notification_kind="essential" if essential_only else "unspecified"):
            sent_any = True
            if sent_alerts is not None:
                sent_alerts.extend(rest)

    return sent_any


def send_daily_report(portfolio: dict):
    """일일 요약 리포트 + 비서 브리핑 전송"""
    briefing = portfolio.get("briefing", {})
    vams = portfolio.get("vams", {})
    total = vams.get("total_asset", 0)
    cash = vams.get("cash", 0)
    ret = vams.get("total_return_pct", 0)
    holdings = vams.get("holdings", [])

    lines = [
        "<b>📋 일일 브리핑</b>",
        f"━━━━━━━━━━━━━━━",
    ]

    if briefing:
        lines.append(f"\n<b>{briefing.get('headline', '')}</b>")
        actions = briefing.get("action_items", [])
        if actions:
            lines.append("")
            for a in actions[:3]:
                lines.append(f"  → {a}")

        counts = briefing.get("alert_counts", {})
        parts = []
        if counts.get("critical"):
            parts.append(f"🔴긴급 {counts['critical']}")
        if counts.get("warning"):
            parts.append(f"🟡주의 {counts['warning']}")
        if counts.get("info"):
            parts.append(f"🔵참고 {counts['info']}")
        if parts:
            lines.append(f"\n경고: {' | '.join(parts)}")

    tr = portfolio.get("tail_risk_digest_last") or {}
    today = now_kst().strftime("%Y-%m-%d")
    tr_line = (tr.get("one_liner") or "").strip()
    if tr.get("date_kst") == today and tr_line:
        lines.append(
            f"\n<i>⚠ 오늘 꼬리위험 알림 요약: {_html_escape(tr_line)}</i>"
        )

    lines.extend([
        f"\n<b>포트폴리오</b>",
        f"💰 {total:,.0f}원 ({ret:+.2f}%) | 보유 {len(holdings)}종목",
    ])

    if holdings:
        for h in holdings:
            emoji = "🟢" if h.get("return_pct", 0) >= 0 else "🔴"
            lines.append(
                f"  {emoji} {h['name']}: {h.get('return_pct', 0):+.1f}%"
            )

    recs = portfolio.get("recommendations", [])
    buys = [r for r in recs if recommendation_grade(r) in BUY_GRADES]
    dual_rows = [r for r in recs if isinstance(r.get("dual_consensus"), dict)]
    if dual_rows:
        agree_n = sum(
            1 for r in dual_rows
            if bool((r.get("dual_consensus") or {}).get("agreement", False))
        )
        manual_rows = [
            r for r in dual_rows
            if bool((r.get("dual_consensus") or {}).get("manual_review_required", False))
        ]
        agree_pct = round(agree_n / max(len(dual_rows), 1) * 100, 1)
        lines.append(
            f"\n<b>AI 합의</b>: 합의율 {agree_pct}% | 수동검토 {len(manual_rows)}건"
        )
        if manual_rows:
            top_manual = ", ".join(r.get("name", "?") for r in manual_rows[:3])
            lines.append(f"  ⚠️ 수동검토: {top_manual}")

    if buys:
        lines.append(f"\n<b>매수 추천:</b>")
        for r in buys[:3]:
            ts = format_observed_metric(r.get("timing"), "timing_score", "점")
            lines.append(f"  🎯 {r['name']} (타이밍 {ts})")
            quality = recommendation_quality(r)
            if quality:
                lines.append(f"    {quality}")

    events = portfolio.get("global_events", [])
    upcoming = [e for e in events if isinstance(e.get("d_day"), (int, float)) and 0 <= e["d_day"] <= 3]
    if upcoming:
        lines.append(f"\n<b>임박 이벤트:</b>")
        for e in upcoming[:2]:
            dd = int(e["d_day"])
            tag = "오늘(D-Day)" if dd == 0 else f"D-{dd}"
            lines.append(f"  ⚡ {tag} {e['name']}")

    ci = portfolio.get("commodity_impact") or {}
    narr = ci.get("narrative_lines") or []
    if narr:
        lines.append(f"\n<b>🛢 원자재 브리핑</b>")
        for ln in narr[:3]:
            lines.append(f"  {ln}")

    if not narr:
        try:
            from api.intelligence.alert_engine import get_commodity_daily_footer
            comm_f = get_commodity_daily_footer(portfolio)
        except Exception:
            comm_f = ""
        if comm_f:
            lines.append("")
            lines.append(f"<i>🛢 {comm_f}</i>")

    send_message("\n".join(lines), notification_kind="routine")


def send_morning_briefing(portfolio: dict):
    """장 개장 전 모닝 브리핑 — quick 모드 결과 기반"""
    briefing = portfolio.get("briefing", {})
    macro = portfolio.get("macro", {})
    mood = macro.get("market_mood", {})
    events = portfolio.get("global_events", [])
    rotation = portfolio.get("sector_rotation", {})
    vams = portfolio.get("vams", {})
    ret = vams.get("total_return_pct", 0)
    holdings = vams.get("holdings", [])
    recs = portfolio.get("recommendations", [])

    lines = [
        "<b>☀️ 모닝 브리핑</b>",
        "━━━━━━━━━━━━━━━",
    ]

    if briefing.get("headline"):
        lines.append(f"\n<b>{briefing['headline']}</b>")

    mood_score = int(mood.get("score", 50) or 50)
    lines.append(f"\n<b>시장 분위기</b>: {mood.get('label', '—')} ({mood_score}점)")

    fx = macro.get("usd_krw", {})
    vix = macro.get("vix", {})
    sp = macro.get("sp500", {})
    ndx = macro.get("nasdaq", {})
    spc = sp.get("change_pct")
    try:
        ndxc = float(ndx.get("change_pct") or 0)
    except (TypeError, ValueError):
        ndxc = 0.0
    try:
        usd_pct = float(fx.get("change_pct") or 0)
    except (TypeError, ValueError):
        usd_pct = 0.0
    try:
        vix_v = float(vix.get("value") or 0)
    except (TypeError, ValueError):
        vix_v = 0.0
    try:
        spf = float(spc) if spc is not None else None
    except (TypeError, ValueError):
        spf = None

    # 실시간 수치는 항상 fresh 데이터로 노출 (LLM prose 박제 금지 정합, 2026-06-03).
    # 옛: mood 60 등 조건에 걸려 숨겨지면 prose 의 stale 수치만 노출되는 사고 → 조건 제거.
    macro_bits = []
    if spf is not None:
        macro_bits.append(f"S&P {spf:+.2f}%")
    if ndx.get("change_pct") is not None:
        macro_bits.append(f"NDX {ndxc:+.2f}%")
    if vix.get("value") is not None:
        macro_bits.append(f"VIX {vix.get('value')}")
    if fx.get("value") is not None:
        macro_bits.append(f"환율 {fx.get('value')}")
    if macro_bits:
        lines.append(" | ".join(macro_bits))

    upcoming = [e for e in events if isinstance(e.get("d_day"), (int, float)) and 0 <= e["d_day"] <= 7]
    if upcoming:
        lines.append(f"\n<b>이번 주 이벤트</b>")
        for e in upcoming[:4]:
            dd = int(e["d_day"])
            tag = "오늘(D-Day)" if dd == 0 else f"D-{dd}"
            lines.append(f"  {tag} {e['name']}")

    if rotation.get("cycle_label"):
        lines.append(f"\n<b>섹터 전략</b>: {rotation['cycle_label']}")

    if holdings:
        lines.append(f"\n<b>포트폴리오</b> ({ret:+.2f}%)")
        for h in holdings[:5]:
            emoji = "\U0001F7E2" if (h.get("return_pct") or 0) >= 0 else "\U0001F534"
            lines.append(f"  {emoji} {h['name']}: {h.get('return_pct', 0):+.1f}%")

    dual_rows = [r for r in recs if isinstance(r.get("dual_consensus"), dict)]
    if dual_rows:
        manual_rows = [
            r for r in dual_rows
            if bool((r.get("dual_consensus") or {}).get("manual_review_required", False))
        ]
        if manual_rows:
            names = ", ".join(r.get("name", "?") for r in manual_rows[:2])
            lines.append(f"\n<b>AI 수동검토</b>: {len(manual_rows)}건 ({names})")

    # Claude 모닝 전략 코멘트 (full에서 생성된 것)
    # 신선도 게이트 (2026-06-05): generate_morning_strategy 가 None 을 반환하면 STEP 10.7 이
    # 옛 blob 을 덮어쓰지 못하고, load_portfolio() carry-forward 로 stale blob 이 매 아침
    # 재전송됨 — 6/3 fix 이전 환각(삼성 65,000원/VIX 19.23/환율 1482.7)이 3차 surface 한 사고.
    # generated_at 가 없거나(=pre-fix 또는 재생성 실패) 20h 초과면 코멘트 섹션 자체를 생략한다.
    # (저녁 full ~20시 생성 → 아침 08시 송출 = ~12h. 20h 윈도우는 직전 저녁분만 통과.)
    ms = portfolio.get("claude_morning_strategy") or {}
    scenario = (ms.get("scenario") or "").strip()
    strategy_fresh = False
    gen_at = (ms.get("generated_at") or "").strip()
    if scenario and gen_at:
        try:
            from datetime import datetime
            gen_dt = datetime.fromisoformat(gen_at)
            age_h = (now_kst() - gen_dt).total_seconds() / 3600.0
            strategy_fresh = 0 <= age_h <= 20
        except Exception:
            strategy_fresh = False
    if scenario and strategy_fresh:
        lines.append(f"\n<b>🧠 Claude 전략 코멘트</b>")
        lines.append(scenario)
        for wp in (ms.get("watch_points") or [])[:2]:
            lines.append(f"  • {wp}")
        risk_note = (ms.get("risk_note") or "").strip()
        if risk_note:
            lines.append(f"  ⚠️ {risk_note}")
        top_comment = (ms.get("top_pick_comment") or "").strip()
        if top_comment:
            lines.append(f"  🎯 {top_comment}")

    actions = briefing.get("action_items", [])
    if actions:
        lines.append(f"\n<b>오늘 액션</b>")
        for a in actions[:3]:
            lines.append(f"  → {a}")

    try:
        from api.notifications.quiet_hours import (
            quiet_hours_label,
            is_quiet_hours,
        )
        from api.config import TELEGRAM_QUIET_HOURS_ENABLED
        if TELEGRAM_QUIET_HOURS_ENABLED:
            lines.append(
                f"\n<i>🌙 야간 묵음 {quiet_hours_label()} 적용 중 (critical 만 즉시)</i>"
            )
    except Exception:
        pass

    lines.append("\n<i>장 개장 전 모닝 브리핑</i>")
    # 모닝 브리핑은 KST 09:00 cron — quiet hours 밖이지만 안전하게 bypass.
    send_message("\n".join(lines), bypass_quiet=True, notification_kind="routine")


def send_deadman_alert(reasons: list[str]) -> bool:
    """Deadman's Switch 발동 — 긴급 중단 알림"""
    lines = [
        "<b>🚨 긴급: 분석 중단됨</b>",
        "<b>Deadman's Switch 발동</b>",
        "",
    ]
    for r in reasons:
        lines.append(f"  ⛔ {r}")
    lines.extend([
        "",
        "데이터 소스 복구 확인 후 수동 재실행 필요:",
        "<code>ANALYSIS_MODE=full</code> → workflow_dispatch",
    ])
    return send_message("\n".join(lines), bypass_quiet=True, notification_kind="essential")


def send_cross_verification_alert(
    disagreements: list[dict],
    weights_used: Optional[Dict[str, Any]] = None,
) -> bool:
    """Gemini vs Claude 의견 분열 알림"""
    if not disagreements:
        return False
    lines = [
        "<b>⚠️ AI 의견 분열 감지</b>",
        "Gemini와 Claude의 판단이 다릅니다.",
        "",
    ]
    if weights_used:
        lines.append(
            f"가중치: Gemini {weights_used.get('gemini', '-')} / Claude {weights_used.get('claude', '-')}"
        )
        lines.append("")
    for d in disagreements[:5]:
        name = d.get("name", "?")
        gemini_rec = d.get("gemini_rec", "?")
        claude_rec = d.get("claude_rec", "?")
        reason = d.get("reason", "")
        conflict_level = d.get("conflict_level")
        lines.append(f"<b>{name}</b>")
        lines.append(f"  Gemini: {gemini_rec} → Claude: {claude_rec}")
        if conflict_level:
            lvl_label = str(conflict_level).upper()
            lines.append(f"  충돌강도: {lvl_label}")
        if reason:
            lines.append(f"  💬 {reason[:100]}")
        lines.append("")
    lines.append("<i>두 AI 판단이 갈리는 종목은 신중하게 접근하세요.</i>")
    return send_message("\n".join(lines), notification_kind="routine")


def _postmortem_sample_caveat(n: int) -> tuple[str, str]:
    """RULE 7: 자기 진단 site 노출 시 'N/가설' 명시 의무.

    교훈 = N건 오심 위 LLM 패턴 추론 — 표본 부족 시 단정형 구조결론 금지.
    반환 = (상단 caveat 라인, 교훈 라벨 태그). N>=100 이면 둘 다 빈 문자열.
    """
    if n <= 0:
        return "", ""
    if n < 30:
        return f"가설 · N={n} · 통계 무의미", " (가설)"
    if n < 100:
        return f"예비 결과 · N={n} · 검증 진행 중", " (예비)"
    return "", ""


def send_postmortem_report(report: dict) -> bool:
    """AI 오심 포스트모텀 리포트 전송"""
    if not report or not report.get("failures"):
        return False

    n = report.get("analyzed_count", 0)
    caveat, lesson_tag = _postmortem_sample_caveat(n)

    lines = [
        "<b>🔍 AI 오심 복기 리포트</b>",
        f"<i>기간: {report.get('period', '?')} | 분석: {n}건</i>",
        "",
    ]

    if caveat:
        lines.append(f"⚠️ <i>{caveat}</i>")
        lines.append("")

    summary = report.get("summary", "")
    if summary:
        lines.append(f"{summary}")
        lines.append("")

    for f in report.get("failures", [])[:5]:
        emoji = "📉" if f.get("type") == "false_buy" else "📈"
        lines.append(f"{emoji} <b>{f.get('name', '?')}</b>")
        lines.append(f"  판정: {f.get('original_rec', '?')} → 실제: {f.get('actual_return', 0):+.1f}%")
        reason = f.get("postmortem", "")
        if reason:
            lines.append(f"  💬 {reason[:120]}")
        lines.append("")

    lesson = report.get("lesson", "")
    if lesson:
        lines.append(f"<b>교훈{lesson_tag}:</b> {lesson}")

    return send_message("\n".join(lines), notification_kind="routine")


def send_vams_simulation_report(portfolio: dict) -> bool:
    """VAMS 시뮬레이션 누적 성과 리포트"""
    vams = portfolio.get("vams", {})
    sim = vams.get("simulation_stats", {})
    if not sim:
        return False

    lines = [
        "<b>📊 VAMS 시뮬레이션 성과</b>",
        f"━━━━━━━━━━━━━━━",
        f"💰 총자산: <b>{vams.get('total_asset', 0):,.0f}원</b>",
        f"📈 누적 수익률: <b>{vams.get('total_return_pct', 0):+.2f}%</b>",
        f"💵 현금: {vams.get('cash', 0):,.0f}원",
        f"🏷 보유: {len(vams.get('holdings', []))}종목",
        "",
        f"<b>누적 통계</b>",
        f"  총 매매: {sim.get('total_trades', 0)}회",
        f"  승률: {sim.get('win_rate', 0):.1f}%",
        f"  실현 손익: {sim.get('realized_pnl', 0):+,.0f}원",
        f"  최대 낙폭: {sim.get('max_drawdown_pct', 0):.1f}%",
        f"  최고 자산: {sim.get('peak_asset', 0):,.0f}원",
    ]

    best = sim.get("best_trade")
    worst = sim.get("worst_trade")
    if best:
        lines.append(f"\n  🏆 최고: {best.get('name', '?')} ({best.get('pnl', 0):+,.0f}원)")
    if worst:
        lines.append(f"  💀 최악: {worst.get('name', '?')} ({worst.get('pnl', 0):+,.0f}원)")

    return send_message("\n".join(lines), notification_kind="routine")


def send_export_trade_top3(
    top_rows: List[Dict[str, Any]],
    pipeline_note: Optional[str] = None,
) -> bool:
    """수출 모멘텀 기준 상위 3종목 요약 전송"""
    lines = [
        "<b>📦 오늘의 수출 유망 종목 TOP 3</b>",
        "<i>거래대금 상위 스캔 → HS 매핑 → 관세청 수출 추이</i>",
        "",
    ]
    if pipeline_note:
        lines.append(f"⚠️ {pipeline_note}")
        lines.append("")

    if not top_rows:
        lines.append("집계 가능한 수출 증가율 데이터가 없습니다. API 키·HS 매핑을 확인하세요.")
        return send_message("\n".join(lines), notification_kind="routine")

    for i, r in enumerate(top_rows, 1):
        mom = r.get("mom_export_pct")
        yoy = r.get("yoy_export_pct")
        mom_s = f"{mom:+.1f}%" if mom is not None else "n/a"
        yoy_s = f"{yoy:+.1f}%" if yoy is not None else "n/a"
        lines.append(f"<b>{i}. {r.get('name', '?')}</b> ({r.get('ticker', '')})")
        lines.append(f"   품목: {r.get('product', '')}")
        lines.append(f"   HS: {r.get('hscode', '')} | 기준월: {r.get('latest_yymm', '')}")
        lines.append(f"   수출액 전월비 {mom_s} · 전년동월비 {yoy_s}")
        lines.append("")

    return send_message("\n".join(lines), notification_kind="routine")


# ══════════════════════════════════════════════════
#  Trading 알림 (타이밍 전이 / 가상매매 / 실매매)
# ══════════════════════════════════════════════════

_TRANSITION_HEADER = {
    "enter_buy": ("🟢", "매수 진입 신호"),
    "enter_strong_buy": ("🟢🟢", "강한 매수 진입"),
    "escalate_buy": ("🟢⬆️", "매수 시그널 강화"),
    "cool_down": ("🟡", "상승 동력 약화"),
    "reverse_sell": ("🔴", "매도 전환 신호"),
    "reverse_strong_sell": ("🔴🔴", "강한 매도 전환"),
    "enter_sell": ("🔴", "매도 신호"),
    "enter_strong_sell": ("🔴🔴", "강한 매도 신호"),
    "escalate_sell": ("🔴⬆️", "매도 시그널 강화"),
    "recover": ("🔵", "회복 신호"),
    "recover_strong": ("🔵🟢", "강한 회복 전환"),
}


def send_timing_signal_alert(transitions: List[Dict[str, Any]]) -> bool:
    """매수/매도 타이밍 action 전이 알림 (수동 매매용)."""
    if not transitions:
        return False

    lines = ["<b>⏱ 매수/매도 타이밍 알림</b>", ""]

    for t in transitions:
        icon, label = _TRANSITION_HEADER.get(
            t.get("significance", ""), ("⚪", "타이밍 변화")
        )
        name = _html_escape(str(t.get("name", "?")))
        ticker = _html_escape(str(t.get("ticker", "")))
        hold_tag = " 🏷 <b>보유중</b>" if t.get("is_held") else ""
        from_a = t.get("from_action", "?")
        to_a = t.get("to_action", "?")
        score = t.get("score", 50)
        prev_score = t.get("prev_score", 50)
        safety = t.get("safety_score", 0)
        price = t.get("price")
        currency = t.get("currency", "KRW")

        lines.append(f"{icon} <b>{name}</b> ({ticker}){hold_tag}")
        lines.append(f"   {label}: {from_a} → <b>{to_a}</b>")
        lines.append(f"   타이밍 {prev_score}점 → <b>{score}점</b> | 안심 {safety}점")
        if price:
            if currency == "USD":
                lines.append(f"   현재가: ${float(price):,.2f}")
            else:
                lines.append(f"   현재가: {int(float(price)):,}원")

        reasons = t.get("reasons") or []
        for r in reasons[:3]:
            lines.append(f"   • {_html_escape(str(r))}")
        lines.append("")

    lines.append("<i>타이밍 전이 감지</i>")
    return send_message("\n".join(lines), notification_kind="routine")


def send_paper_trade_alert(events: List[Dict[str, Any]]) -> bool:
    """VAMS 가상매매 체결 요약 알림.

    events: [{type, name, ticker, qty, price, reason, pnl?}, ...]
    """
    if not events:
        return False

    buys = [e for e in events if e.get("type") == "NEW_BUY"]
    sells = [e for e in events if e.get("type") == "STOP_LOSS"]
    blocks = [e for e in events if e.get("type") == "EXPOSURE_BLOCK"]

    lines = ["<b>📝 VAMS 가상매매 체결</b>", ""]

    if buys:
        lines.append(f"<b>🟢 신규 매수 ({len(buys)}건)</b>")
        for e in buys:
            name = _html_escape(str(e.get("name", "?")))
            qty = e.get("qty", 0)
            price = e.get("price", 0)
            reason = _html_escape(str(e.get("reason", ""))[:60])
            lines.append(f"  ✅ {name} {qty}주 @ {price:,.0f}")
            if reason:
                lines.append(f"     └ {reason}")
        lines.append("")

    if sells:
        lines.append(f"<b>🔴 손절/익절 ({len(sells)}건)</b>")
        for e in sells:
            name = _html_escape(str(e.get("name", "?")))
            pnl = e.get("pnl", 0)
            reason = _html_escape(str(e.get("reason", ""))[:60])
            emoji = "💰" if pnl >= 0 else "💀"
            lines.append(f"  {emoji} {name}: {pnl:+,.0f}원")
            if reason:
                lines.append(f"     └ {reason}")
        lines.append("")

    if blocks:
        lines.append(f"<b>⛔ 매수 차단 ({len(blocks)}건)</b>")
        for e in blocks[:3]:
            name = _html_escape(str(e.get("name", "?")))
            reason = _html_escape(str(e.get("reason", ""))[:80])
            lines.append(f"  {name}: {reason}")

    return send_message("\n".join(lines), notification_kind="routine")


def send_auto_trade_intent(orders: List[Dict[str, Any]], dry_run: bool = False) -> bool:
    """실거래 주문 제출 직전 알림."""
    if not orders:
        return False

    header = "🤖 <b>자동매매 주문 예정</b>"
    if dry_run:
        header += " <i>[DRY RUN]</i>"

    lines = [header, ""]

    for o in orders:
        side = o.get("side", "?").upper()
        name = _html_escape(str(o.get("name", o.get("ticker", "?"))))
        ticker = _html_escape(str(o.get("ticker", "")))
        qty = o.get("qty", 0)
        price = o.get("price", 0)
        market = o.get("market", "KR")
        currency = "USD" if market == "US" else "KRW"

        side_icon = "🟢" if side == "BUY" else "🔴"
        price_str = f"${price:,.2f}" if currency == "USD" else f"{int(price):,}원"
        total_str = (
            f"${price * qty:,.2f}" if currency == "USD"
            else f"{int(price * qty):,}원"
        )

        lines.append(f"{side_icon} <b>{side}</b> {name} ({ticker})")
        lines.append(f"   {qty}주 @ {price_str} = {total_str}")

        reason = _html_escape(str(o.get("reason", ""))[:80])
        if reason:
            lines.append(f"   💬 {reason}")
        lines.append("")

    if dry_run:
        lines.append("<i>⚠️ DRY RUN 모드 — 실제 주문은 전송되지 않습니다</i>")

    return send_message("\n".join(lines), bypass_quiet=True, notification_kind="routine" if dry_run else "essential")


def send_auto_trade_filled(results: List[Dict[str, Any]]) -> bool:
    """실거래 주문 체결 후 알림."""
    lines = []
    for r in results:
        if not isinstance(r, dict) or r.get("execution_mode") != "live" or r.get("fill_source") != "live":
            continue
        side, status = r.get("side"), r.get("status")
        qty, requested, price = r.get("filled_qty"), r.get("qty"), r.get("filled_price")
        order_id = r.get("order_id")
        if (side not in ("BUY", "SELL") or r.get("success") is not True
                or not isinstance(order_id, str) or not order_id.strip()
                or type(qty) is not int or type(requested) is not int or not 0 < qty <= requested
                or type(price) not in (int, float) or not math.isfinite(price) or price <= 0):
            continue
        if status != ("FILLED" if qty == requested else "PARTIALLY_FILLED"):
            continue

        name = _html_escape(str(r.get("name", r.get("ticker", "?"))))
        ticker = _html_escape(str(r.get("ticker", "")))
        currency = "USD" if r.get("market") == "US" else "KRW"
        price_str = f"${price:,.2f}" if currency == "USD" else f"{int(price):,}원"
        icon = "🟢" if side == "BUY" else "🔴"
        lines.append(f"{icon} <b>{side}</b> {name} ({ticker})")
        label = "전량 체결" if qty == requested else f"부분 체결 (주문 {requested}주)"
        lines.append(f"   {label}: {qty}주 @ {price_str}")
        lines.append(f"   주문번호: <code>{_html_escape(order_id)}</code>")

        pnl = r.get("pnl")
        if side == "SELL" and type(pnl) in (int, float) and math.isfinite(pnl):
            emoji = "💰" if pnl >= 0 else "💀"
            lines.append(f"   {emoji} 실현손익: {pnl:+,.0f}원")
        lines.append("")

    if not lines:
        return False
    lines[:0] = ["<b>✅ 자동매매 체결</b>", ""]
    return send_message("\n".join(lines), bypass_quiet=True, notification_kind="essential")


def send_auto_trade_failed(order: Dict[str, Any], error: str) -> bool:
    """실거래 주문 실패 알림."""
    side = order.get("side", "?").upper()
    name = _html_escape(str(order.get("name", order.get("ticker", "?"))))
    ticker = _html_escape(str(order.get("ticker", "")))
    qty = order.get("qty", 0)

    lines = [
        "<b>⚠️ 자동매매 주문 실패</b>",
        "",
        f"{side} {name} ({ticker}) {qty}주",
        f"사유: {_html_escape(str(error)[:200])}",
    ]
    return send_message("\n".join(lines), bypass_quiet=True, notification_kind="essential")


def send_auto_trade_blocked(blocks: List[Dict[str, Any]]) -> bool:
    """자동매매 차단 사유 요약 (일일 한도 초과, 킬스위치, 장외시간 등)."""
    if not blocks:
        return False

    lines = ["<b>🛡 자동매매 차단</b>", ""]
    for b in blocks[:10]:
        name = _html_escape(str(b.get("name", b.get("ticker", "?"))))
        reason = _html_escape(str(b.get("reason", ""))[:100])
        lines.append(f"  • {name}: {reason}")

    return send_message("\n".join(lines), notification_kind="essential")
