"""cron_health_monitor — daily_analysis_full + universe_scan + macro_collect 점검.

배경 (2026-05-10):
  5/10 1500/5000 stage SIGTERM 결함 후 universe_scan + macro_collect 분리.
  5/11 평일 schedule 부터 새 cron 흐름 적용. 자동 점검 + 텔레그램 verdict.

입력 (feedback_scheduled_routine_input_first 정합):
  - data/metadata/runtime_load_log.jsonl  (universe + daily_analysis 적재)
  - data/macro_snapshot.json              (macro_collect 결과)
  - data/universe_candidates.json         (universe_scan 결과)
  - GitHub API run list                   (workflow run status)

출력:
  - stdout: 일별 요약 + verdict
  - 텔레그램: --notify flag 시 bypass_quiet alert

Verdict:
  PASS    — 모든 cron success + 임계 안
  WARNING — 일부 metric 임계 초과 (yf_fail > 5%, candidate < 30 등)
  FAIL    — cron failure / SIGTERM / 0건 candidates 등
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

KST = timezone(timedelta(hours=9))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


LOCAL_HEARTBEAT_MAX_AGE_H = 48  # 맥미니 생존 신호는 매일 21:40 KST


def _now_kst() -> datetime:
    return datetime.now(KST)


def _gh_run_list(workflow: str, limit: int = 5) -> List[Dict[str, Any]]:
    """gh CLI 로 직전 workflow run list."""
    try:
        result = subprocess.run(
            ["gh", "run", "list", f"--workflow={workflow}", "--limit", str(limit), "--json",
             "databaseId,status,conclusion,createdAt,startedAt,updatedAt,event,displayTitle,headBranch"],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            sys.stderr.write(f"[cron_health] gh run list 실패: {result.stderr}\n")
            return []
        return json.loads(result.stdout) or []
    except Exception as e:
        sys.stderr.write(f"[cron_health] gh CLI 호출 실패: {e}\n")
        return []


def _paused_workflows() -> set[str]:
    """GitHub 에서 손으로 꺼 둔 워크플로 파일명. 조회 실패 = 빈 집합(전부 감시하는 엄격 쪽).

    2026-12-30: 끈 작업은 마지막 실행 결과와 산출물이 그대로 남아 장애처럼 보인다.
    상태를 매번 조회하므로 다시 켜면 감시도 그대로 돌아온다. 휴면으로 GitHub 이 스스로 끈
    작업(disabled_inactivity)은 의도한 중지가 아니라서 제외하지 않는다.
    """
    try:
        result = subprocess.run(
            ["gh", "workflow", "list", "--all", "--limit", "500", "--json", "path,state"],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            sys.stderr.write(f"[cron_health] gh workflow list 실패: {result.stderr}\n")
            return set()
        return {
            os.path.basename(str(w.get("path") or ""))
            for w in json.loads(result.stdout) or []
            if w.get("state") == "disabled_manually"
        }
    except Exception as e:
        sys.stderr.write(f"[cron_health] 워크플로 상태 조회 실패: {e}\n")
        return set()


def _kis_lock_commits(now: datetime) -> int:
    """Count commits touching the lock, using path-filtered history for a shallow checkout."""
    path = "data/.kis_issued_date.txt"
    try:
        shallow, head = subprocess.check_output(
            ["git", "rev-parse", "--is-shallow-repository", "HEAD"],
            cwd=_REPO_ROOT, text=True, timeout=10, stderr=subprocess.DEVNULL,
        ).splitlines()
        if shallow == "true":
            repo = os.environ.get("GITHUB_REPOSITORY")
            if not repo:
                return -1
            since = (now - timedelta(hours=24)).astimezone(timezone.utc).isoformat()
            cmd = ["gh", "api", "--method", "GET", f"repos/{repo}/commits",
                   "--paginate", "--jq", ".[].sha", "-f", f"path={path}",
                   "-f", f"sha={head}", "-f", f"since={since}", "-f", "per_page=100"]
        else:
            cmd = ["git", "log", "--since=24 hours ago", "--pretty=format:%H", "--", path]
        rows = subprocess.check_output(cmd, cwd=_REPO_ROOT, text=True, timeout=20,
                                       stderr=subprocess.DEVNULL).splitlines()
        return len(set(rows))
    except (ValueError, OSError, subprocess.SubprocessError):
        return -1


def _kis_monitor_status(now: datetime) -> tuple[int, list[str], str]:
    if __package__:
        from .infra_status_monitor import check_kis
    else:
        from infra_status_monitor import check_kis

    lock = check_kis(Path(_REPO_ROOT) / "data" / ".kis_issued_date.txt", now)
    count = _kis_lock_commits(now)
    issues = []
    if lock["status"] != "OK":
        issues.append("🔴 KIS 발급 락 신선도 확인 실패")
    if count < 0:
        issues.append("🔴 KIS 최근 24시간 락 변경 이력 확인 실패")
    runs = _gh_run_list("kis_token_refresh.yml", limit=10)
    completed = _latest_completed_main_run([
        r for r in runs if r.get("conclusion") in (*_FAIL_CONCLUSIONS, "success")
    ])
    if completed is None:
        issues.append("🔴 KIS 주 발급 작업 결과 확인 실패")
    elif completed["conclusion"] != "success":
        issues.append("🔴 KIS 주 발급 작업 실패")
    return count, issues, lock["detail"]


def _load_runtime_log() -> List[Dict[str, Any]]:
    path = os.path.join(_REPO_ROOT, "data", "metadata", "runtime_load_log.jsonl")
    if not os.path.isfile(path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return out


def _load_json(path: str) -> Optional[Dict[str, Any]]:
    full = os.path.join(_REPO_ROOT, path)
    if not os.path.isfile(full):
        return None
    try:
        with open(full, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _filter_recent(entries: List[Dict[str, Any]], hours: int, ts_key: str = "createdAt") -> List[Dict[str, Any]]:
    cutoff = _now_kst() - timedelta(hours=hours)
    out = []
    for e in entries:
        ts_str = e.get(ts_key, "")
        if not ts_str:
            continue
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=KST)
        if ts >= cutoff:
            out.append(e)
    return out


def _drop_resolved_fails(
    completed_runs: List[Dict[str, Any]],
    fails: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """fail 후 같은 workflow 의 success 가 떨어지면 resolved 로 간주.

    2026-05-18 추가됨 — 24h 윈도우 fail count 가 fix 이후에도 빨간불 유지하는
    frustration 증폭 결함. e.g. universe_scan FAIL 16:17 + FAIL 16:28 후
    f95ad860 numba fix → SUCCESS 16:31. 옛 logic = 5/18 16:00 까지 빨간불 유지.
    신: latest_success_ts 이전 fail = resolved (alert 대상에서 drop),
        이후 fail = current (실제 결함 alert 유지).
    success 0 = drop X (전부 current).
    """
    sorted_runs = sorted(completed_runs, key=lambda r: r.get("createdAt", ""))
    latest_success_ts = ""
    for r in sorted_runs:
        if r.get("conclusion") == "success":
            latest_success_ts = r.get("createdAt", "") or latest_success_ts
    if not latest_success_ts:
        return list(fails)
    return [f for f in fails if (f.get("createdAt", "") or "") > latest_success_ts]


def _split_fail_vs_cancel(
    bad_runs: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """conclusion 분리: 실 결함(failure/timed_out) vs 취소(cancelled).

    2026-05-18 추가됨 — cancellation = 코드 결함 아님 (concurrency / 수동 stop /
    runner 이슈). 옛 logic = `conclusion != 'success'` 단일 묶음 → cancel 1건도
    FAIL 격상. 신: real_fail 만 FAIL 격상, cancel 은 >3/24h 임계에서만 WARNING.
    """
    real_fail = [
        r for r in bad_runs
        if r.get("conclusion") in ("failure", "timed_out", "startup_failure")
    ]
    cancelled = [r for r in bad_runs if r.get("conclusion") == "cancelled"]
    return real_fail, cancelled


def _is_run_on_kst_weekend(run: Dict[str, Any]) -> bool:
    """workflow run 의 createdAt 이 KST 토/일 인지 검사.

    2026-05-18 추가됨 — 현재 weekday 만 검사하던 옛 logic 결함.
    Sun 07:09 KST 발생한 daily_analysis_full fail 이 Mon 00:55 KST 모니터에
    잡힐 때 (24h 윈도우 포함) is_weekend=False 라 FAIL 격상. 실제는 KRX 휴장
    transient → fail 의 발생 시각 기준 weekday 검사로 교정.
    """
    ts_str = run.get("createdAt", "")
    if not ts_str:
        return False
    try:
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=KST)
    ts_kst = ts.astimezone(KST)
    return ts_kst.weekday() >= 5


def _count_expected_price_pulse_in_window(now_utc: datetime, hours: int = 24) -> int:
    """직전 N시간 윈도우 내 price_pulse 발화 예상 슬롯 수.

    2026-05-18 추가됨 — 현재 weekday 만 보는 옛 dispatch_chain 검사 결함.
    Mon 00:00~09:00 KST = is_weekend=False 인데 직전 24h = 일요일+토 후반 = 시장 0.
    옛 logic = 무조건 FAIL → false alarm. 정공법 = dispatch_pulse._resolve_events
    logic 을 윈도우 내 매 5분 슬롯 simulate → 발화 예상 슬롯 수 산출.
    expected=0 → skip alarm (정상 baseline), actual<expected*0.5 → FAIL.
    """
    start = now_utc - timedelta(hours=hours)
    cursor = start
    count = 0
    while cursor < now_utc:
        py_wd = cursor.weekday()  # 0=Mon..6=Sun
        is_weekday = py_wd <= 4
        is_sun_thu = py_wd in (6, 0, 1, 2, 3)
        hour = cursor.hour
        minute = cursor.minute
        # dispatch_pulse._resolve_events 의 price_pulse 게이트 정합
        kr_pre = (hour == 23 and minute >= 30 and is_sun_thu)
        kr_main = ((hour <= 5) or (hour == 6 and minute <= 40)) and is_weekday
        us_main = (
            (hour == 13 and minute >= 30) or
            (14 <= hour <= 19) or
            (hour == 20 and minute == 0)
        ) and is_weekday
        if kr_pre or kr_main or us_main:
            count += 1
        cursor += timedelta(minutes=5)
    return count


def _is_price_pulse_slot_active(now_utc: datetime) -> bool:
    """현재 시각이 price_pulse 발화 슬롯(장중)인지 — 위 simulate 게이트의 '현재 1슬롯' 판.

    2026-07-07 추가 — dispatch_chain 건강도를 GH run success 수가 아니라
    산출물 신선도로 판정하기 위한 '지금 장중인가' 게이트.
    """
    py_wd = now_utc.weekday()
    is_weekday = py_wd <= 4
    is_sun_thu = py_wd in (6, 0, 1, 2, 3)
    hour = now_utc.hour
    minute = now_utc.minute
    kr_pre = (hour == 23 and minute >= 30 and is_sun_thu)
    kr_main = ((hour <= 5) or (hour == 6 and minute <= 40)) and is_weekday
    us_main = (
        (hour == 13 and minute >= 30) or
        (14 <= hour <= 19) or
        (hour == 20 and minute == 0)
    ) and is_weekday
    return bool(kr_pre or kr_main or us_main)


def _price_pulse_output_stale_min(now_utc: datetime) -> Optional[float]:
    """data/price_pulse.json updated_at 기준 stale 분(minutes). 못 읽으면 None.

    2026-07-07 추가 — dispatch_chain 건강도의 ground truth = 산출물 실 갱신 신선도.
    price_pulse.yml 은 cancel-in-progress:false 큐잉 → 다수 run 이 cancelled/superseded
    되나 각 run 은 이 파일을 실제 갱신함(24h 갱신 131회 실측). 따라서 GH run
    conclusion=="success" 카운트는 undercount(오탐). 신선도가 진짜 판정 기준.
    """
    path = os.path.join(_REPO_ROOT, "data", "price_pulse.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        raw = d.get("updated_at")
        if not raw:
            return None
        ts = datetime.fromisoformat(raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now_utc - ts.astimezone(timezone.utc)).total_seconds() / 60.0
    except Exception:
        return None


def _count_expected_daily_full_in_window(now_utc: datetime, hours: int = 24) -> int:
    """직전 N시간 윈도우 내 daily_analysis_full 발화 예상 슬롯 수 (UTC schedule 기준).

    2026-05-18 추가됨 — 월요일 KST 00:00~16:07 사이 = 직전 24h 가 일요일+토 후반,
    실 cron 도래 0건 정상인데 옛 logic ('total==0 + not is_weekend → WARNING')
    이 매 월요일 false alarm 발화. 정공법 = schedule 시각 simulate → expected=0 시 suppress.

    cron schedule (.github/workflows/daily_analysis_full.yml:10-25):
      - '7 7 * * 1-5'   UTC Mon~Fri 07:07 = KST 16:07 (KR 마감 full)
      - '30 21 * * 2-5' UTC Tue~Fri 21:30 = KST 06:30 Wed~Sat (US 마감 full)
      - '7 0 * * 6'     UTC Sat 00:07 = KST 09:07 Sat (주간 리포트)
    월간/분기/반기/연간은 sparse → 무시 (false negative 무시 가능 수준).
    """
    start = now_utc - timedelta(hours=hours)
    cursor = start.replace(second=0, microsecond=0)
    count = 0
    while cursor < now_utc:
        wd = cursor.weekday()  # UTC weekday (0=Mon..6=Sun)
        hh = cursor.hour
        mm = cursor.minute
        # '7 7 * * 1-5' UTC Mon~Fri 07:07
        if wd <= 4 and hh == 7 and mm == 7:
            count += 1
        # '30 21 * * 2-5' UTC Tue~Fri 21:30
        elif wd in (1, 2, 3, 4) and hh == 21 and mm == 30:
            count += 1
        # '7 0 * * 6' UTC Sat 00:07
        elif wd == 5 and hh == 0 and mm == 7:
            count += 1
        cursor += timedelta(minutes=1)
    return count


# bespoke 블록이 이미 다루는 / 자기참조 / 고빈도 = generic sweep 제외 (중복·noise 방지).
_SWEEP_EXCLUDE = {
    "cron_health_monitor.yml", "cron_health_audit.yml",   # self
    "daily_analysis_full.yml", "universe_scan.yml", "macro_collect.yml",  # 위 bespoke
    "price_pulse.yml", "hourly_pulse.yml",                 # 고빈도 (별도/expected)
    "kis_token_refresh.yml", "daily_realtime.yml",         # KIS bespoke + RULE 1
}

# CI 회귀 = transient cron(KRX hiccup·주말 skip·rate-limit)과 질적으로 다른 실 코드 결함 신호.
# sweep 의 generic WARNING(noise 차단용)에 묻히면 안 됨 → 이 allowlist 만 FAIL(🔴) 격상.
# 2026-06-17 학습: tests.yml 5연속 실패가 21h 동안 🟡 로만 떠 frustration. allowlist 격상으로 해소.
# 기준 = push/PR 트리거 결정론적 코드/콘텐츠 게이트 (외부 데이터 무의존). schedule data cron 은 제외.
#   - tests.yml: pytest (코드 회귀)
#   - rule7_audit.yml: pre_registration_audit.py — RULE 7 자기산식 가설표기 강제 (콘텐츠 위반)
# 신 push/PR 게이트 추가 시 = 파일명 한 줄 추가.
_SWEEP_CI_CRITICAL = {"tests.yml", "rule7_audit.yml"}

# 원인이 확정돼 있고 조치가 시간 대기인 것 = 연속 실패해도 격상하지 않는다(알림 피로 차단).
# 값 = 사유. 원인 미확정이면 여기 넣지 말 것 — "아는 고장" 과 "안 보이는 고장" 을 섞으면
# sweep 이 무력해진다. 해소되면 즉시 삭제.
_SWEEP_KNOWN_DEGRADED = {
    # 2026-08-08: GH 러너 IP → apis.data.go.kr ConnectTimeout(방화벽 드롭). 한국 IP 는 정상.
    # 재시도 창 = 매월 16~25일. 즉시 복구는 로컬(한국 IP) 실행.
    "nps_employment.yml": "러너 IP 차단(월 16~25일 재시도 창)",
}

# 🚨 2026-08-19 신설 — **의도된 게이트 실패**. `exit 1` 을 고장이 아니라 **알림 채널**로
#   쓰는 워크플로들이다. 감사가 P0 를 찾으면 exit 1 로 빨간불을 켜는 설계라서,
#   `conclusion == failure` 를 그대로 "silent 실패" 로 보고하면 **정반대**가 된다 —
#   조용하지 않았고 그게 신호였다.
#
#   실측 계기 (2026-08-19 cron health FAIL) — 셋 다 "감시목록 밖 silent 실패" 로 보고됐는데
#   로그를 열어보니 전부 설계된 exit 1 이었다:
#     · attribution_freshness_audit  "귀속·신선도 감사 P0 발견 — run 로그/summary 확인" exit 1
#     · self_assets_weekly           cron_health=ALERT · vams_hit=WARN (yml 주석이 직접 명시)
#     · site_audit                   "[site_audit] FAIL N건 — exit 1 (게이트 빨강)"
#
#   🚨 등급을 낮추되 **삼키지 않는다.** 문구를 "게이트 발동" 으로 바꿔 무엇을 보라고 지목한다.
#   같은 형태의 오분류를 같은 날 `public_data` 알림에서도 고쳤다(비핵심 소스가 🔴 를 내던 것).
_SWEEP_INTENTIONAL_GATE = {
    "attribution_freshness_audit.yml": "귀속·신선도 감사 P0 발견 시 exit 1 (설계)",
    "self_assets_weekly.yml": "자기 자산 정체 ALERT 시 exit 1 (설계 — trail 은 always() 로 커밋됨)",
    "site_audit.yml": "사이트 감사 FAIL 시 exit 1 (게이트 빨강, 설계)",
}

# 연속 실패 임계 — 1~2회는 transient(러너 IP 추첨·게이트웨이 hiccup) 로 흡수하고,
# 3연속부터는 "스스로 낫지 않는 고장" 으로 본다. 2026-06-17 tests.yml 5연속 21h 학습의 일반화.
_SWEEP_PERSISTENT_STREAK = 3

_SLA_PATH = os.path.join(_REPO_ROOT, "data", "freshness_sla.json")
_YML_RE = re.compile(r"[a-z0-9_]+\.yml")


def _workflow_stream_map() -> Dict[str, List[str]]:
    """워크플로 파일명 → 그 워크플로가 만드는 freshness 스트림 id 목록.

    출처 = `data/freshness_sla.json` 의 `streams[].cadence` 안에 적힌 yml 파일명
    (예: "30분(시간당 2회) crypto_collect.yml"). 71 스트림 중 47이 yml 을 명시한다.
    읽기 실패·매핑 없음 = 빈 dict → 판정은 엄격 쪽(격상 유지)으로 떨어진다.
    """
    out: Dict[str, List[str]] = {}
    try:
        with open(_SLA_PATH, encoding="utf-8") as f:
            streams = (json.load(f) or {}).get("streams") or []
    except Exception:
        return out
    for s in streams:
        sid = s.get("id")
        if not sid:
            continue
        for yml in _YML_RE.findall(str(s.get("cadence") or "")):
            out.setdefault(yml, []).append(sid)
    return out

_FAIL_CONCLUSIONS = ("failure", "timed_out", "startup_failure")

_DEFAULT_BRANCH = "main"


def _latest_completed_main_run(runs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """runs(gh run list, 최신순) 에서 main 브랜치 완료 run 중 최신 1개 반환 (없으면 None).

    2026-07-23: sweep 가 branch 무관 latest(completed[0]) 를 집어 PR 브랜치(event=pull_request)
    CI 실패를 'main CI 회귀 (코드 결함)' 로 오판 → false P0 (newstab PR #142 tests/rule7 실패가
    main 회귀로 격상 알림). production 건강 = main only. PR CI 실패는 PR 자체에 red X 로 표시되고
    머지 전이라 프로덕션과 무관. schedule/dispatch cron 은 headBranch=main 이라 무영향 —
    실질 필터 대상은 CI workflow 의 PR-triggered run 뿐. 순수 함수 — 단위 테스트 대상.
    """
    for r in runs:  # 최신순 (gh run list)
        if r.get("status") != "completed":
            continue
        if r.get("headBranch") != _DEFAULT_BRANCH:
            continue
        return r
    return None


def _sweep_workflow_latest_failures(
    paused: frozenset[str] | set[str] = frozenset(),
) -> List[Dict[str, Any]]:
    """전 workflow 의 최신 완료 run 이 failure 인 것 sweep (윈도우 무관).

    2026-06-07 신설 — dart_batch(주간)가 3주 silent 실패한 학습. 기존 analyze 는
    bespoke 몇 개만 봐서, 감시 목록 밖 ~30 workflow 가 실패해도 알림 0이었다.
    이 sweep 은 .github/workflows/*.yml 전부의 최신 run 결론을 확인 → 현재 깨진 것 포착.
    """
    import glob as _glob
    out: List[Dict[str, Any]] = []
    wf_dir = os.path.join(_REPO_ROOT, ".github", "workflows")
    for path in sorted(_glob.glob(os.path.join(wf_dir, "*.yml"))):
        name = os.path.basename(path)
        if name in _SWEEP_EXCLUDE or name in paused:
            continue
        # limit=10: PR 활동 burst 시 최근 run 이 전부 PR 브랜치일 수 있어 main run 확보 여유.
        runs = _gh_run_list(name, limit=10)
        latest = _latest_completed_main_run(runs)  # main 브랜치 완료 run 만 (PR 실패 오판 차단)
        if latest is None:
            continue
        if latest.get("conclusion") in _FAIL_CONCLUSIONS:
            age_h = None
            try:
                ts = datetime.fromisoformat(str(latest.get("createdAt", "")).replace("Z", "+00:00"))
                age_h = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
            except Exception:
                pass
            out.append({
                "workflow": name,
                "conclusion": latest.get("conclusion"),
                "age_h": round(age_h, 1) if age_h is not None else None,
                "title": latest.get("displayTitle", "?"),
                "streak": _main_failure_streak(runs),
            })
    return out


def _main_failure_streak(runs: List[Dict[str, Any]]) -> int:
    """최신 완료 main run 부터 연속 실패 개수 (성공을 만나면 중단).

    2026-08-08 신설 — sweep 이 "최신 1건 실패" 만 보고 전부 같은 ⚠ 로 찍어,
    러너 IP 추첨으로 한 번 튕긴 것과 며칠째 못 도는 것이 구분되지 않았다.
    kr_chart_daily(최근 30run 중 7실패, 슬롯 다중이라 데이터는 착지)와
    nps_employment(매 회차 실패, 데이터 정지)가 같은 줄로 보이던 문제.
    호출 없이 이미 받아온 runs(limit=10)만 쓴다. 순수 함수 — 단위 테스트 대상.
    """
    streak = 0
    for r in runs:  # 최신순
        if r.get("status") != "completed" or r.get("headBranch") != _DEFAULT_BRANCH:
            continue
        if r.get("conclusion") in _FAIL_CONCLUSIONS:
            streak += 1
        else:
            break
    return streak


def _sweep_severity_and_findings(
    workflow_failures: List[Dict[str, Any]],
    base_severity: str,
    stale_ids: Optional[List[str]] = None,
    wf_streams: Optional[Dict[str, List[str]]] = None,
) -> tuple[str, List[str]]:
    """sweep 결과 → (severity, findings 추가분).

    CI allowlist(_SWEEP_CI_CRITICAL) 실패 = 실 코드 회귀 → FAIL 격상(🔴).
    3연속 이상 실패(_SWEEP_PERSISTENT_STREAK) = 스스로 낫지 않는 고장 → FAIL 격상(🔴).
      단 아래 셋은 격상 제외:
        - _SWEEP_KNOWN_DEGRADED (원인 확정 + 조치가 시간 대기)
        - 🚨 _SWEEP_INTENTIONAL_GATE (2026-08-19 신설) — `exit 1` 이 **고장이 아니라 신호**인 것.
          감사가 P0 를 찾으면 빨간불을 켜는 설계라, 이걸 "silent 실패" 로 보고하면 정반대다.
          조용하지 않았고 그게 신호였다. 등급은 🟡 로 내리되 **삼키지 않고** 무엇을 보라고 지목한다.
        - 🚨 **산출물이 신선한 경우** — 그 워크플로가 만드는 freshness 스트림이 전부 stale 아님.

    산출물 게이트가 필요한 이유(2026-08-09): run 실패는 건강의 대리 지표일 뿐이고,
    사이트가 보는 것은 산출물이다. `kr_chart_daily` 는 하루 3슬롯이라 일부 run 이 실패해도
    데이터는 착지한다 — 그런데 3연속 실패만 보고 P0 를 울리면, 주말 내내(다음 정기 슬롯은
    월요일) 같은 알림이 매시간 반복된다. 실제로 8/9 07:23 에 그렇게 울렸다.
    반대로 스트림이 stale 하면 그때는 진짜 고장이므로 격상한다.
    매핑을 못 찾은 워크플로(스트림 미등록)는 **엄격 쪽**(격상 유지) — 신선도를 증명할 수 없으므로.
    `stale_ids=None`(freshness 판정 자체가 실패)도 같은 이유로 엄격 쪽.

    순수 함수 — I/O 없음(매핑·stale 목록은 호출자가 주입). 단위 테스트 대상.
    """
    findings: List[str] = []
    if not workflow_failures:
        return base_severity, findings

    # 의도된 게이트는 발견 직후 확인용 신호다. 최신 실패가 오래 남는 GitHub UI 특성 때문에
    # 24시간 뒤에도 현재 장애처럼 매 report 에 반복 노출하지 않는다.
    workflow_failures = [
        w for w in workflow_failures
        if not (w.get("workflow") in _SWEEP_INTENTIONAL_GATE
                and w.get("age_h") is not None and float(w["age_h"]) > 24.0)
    ]
    if not workflow_failures:
        return base_severity, findings

    _streams = wf_streams or {}
    _stale = set(stale_ids or [])

    def _fresh_artifacts(wf: Dict[str, Any]) -> Optional[List[str]]:
        """산출물이 전부 신선하면 스트림 id 목록, 아니면 None(= 증명 실패)."""
        if stale_ids is None:
            return None
        ids = _streams.get(wf["workflow"]) or []
        if not ids:
            return None
        return ids if all(i not in _stale for i in ids) else None

    def _persistent(wf: Dict[str, Any]) -> bool:
        return (
            int(wf.get("streak") or 0) >= _SWEEP_PERSISTENT_STREAK
            and wf["workflow"] not in _SWEEP_KNOWN_DEGRADED
            and wf["workflow"] not in _SWEEP_CI_CRITICAL  # CI 는 아래 has_ci 가 이미 격상
            and wf["workflow"] not in _SWEEP_INTENTIONAL_GATE  # exit 1 이 신호인 것
            and _fresh_artifacts(wf) is None
        )

    has_ci = any(w["workflow"] in _SWEEP_CI_CRITICAL for w in workflow_failures)
    has_persistent = any(_persistent(w) for w in workflow_failures)
    if has_ci or has_persistent:
        severity = "FAIL"
    elif base_severity == "PASS":
        severity = "WARNING"
    else:
        severity = base_severity
    for wf in workflow_failures[:8]:
        age_txt = f"{wf['age_h']:.0f}h 전" if wf.get("age_h") is not None else "시점?"
        streak = int(wf.get("streak") or 0)
        streak_txt = f", {streak}연속" if streak >= 2 else ""
        if wf["workflow"] in _SWEEP_CI_CRITICAL:
            findings.append(
                f"🔴 {wf['workflow']} 최신 run {wf['conclusion']} ({age_txt}{streak_txt}) — main CI 회귀 (코드 결함)"
            )
        elif _persistent(wf):
            findings.append(
                f"🔴 {wf['workflow']} {streak}연속 실패 ({age_txt}) — 스스로 낫지 않는 고장, 원인 진단 필요"
            )
        elif _fresh_artifacts(wf):
            findings.append(
                f"⚠ {wf['workflow']} 최신 run {wf['conclusion']} ({age_txt}{streak_txt}) — 산출물은 신선"
                f"({'·'.join(_fresh_artifacts(wf) or [])}), 실행만 실패"
            )
        elif wf["workflow"] in _SWEEP_INTENTIONAL_GATE:
            # 🚨 고장이 아니라 게이트 발동 — 삼키지 않고 "무엇을 보라" 로 바꾼다
            findings.append(
                f"🟡 {wf['workflow']} 게이트 발동 ({age_txt}{streak_txt}) "
                f"— {_SWEEP_INTENTIONAL_GATE[wf['workflow']]}. run 로그에서 발견 내용 확인"
            )
        elif wf["workflow"] in _SWEEP_KNOWN_DEGRADED:
            findings.append(
                f"⚠ {wf['workflow']} 최신 run {wf['conclusion']} ({age_txt}{streak_txt}) "
                f"— 원인 확정: {_SWEEP_KNOWN_DEGRADED[wf['workflow']]}"
            )
        else:
            findings.append(
                f"⚠ {wf['workflow']} 최신 run {wf['conclusion']} ({age_txt}{streak_txt}) — 감시목록 밖 silent 실패"
            )
    return severity, findings


def analyze(hours_window: int = 24) -> Dict[str, Any]:
    """직전 N시간 cron 결과 종합 분석.

    2026-05-17 weekday 정합 fix ([[feedback_weekday_check_mandatory]] 같은 패턴 학습):
      - universe_scan cron = 평일 (월~금) KST 15:30 만 → 토/일 도래 0 = 정상 baseline
      - daily_analysis_full KR mode = cron 월~금, US mode = 화~토 (UTC) → 일요일 = 도래 거의 0,
        도래 시 KRX 휴장 → KRX API transient fail expected
      - weekend = severity FAIL 결정 영향 X (정상 baseline, 알림 noise 차단)
    """
    findings: List[str] = []
    severity = "PASS"  # PASS / WARNING / FAIL

    # 주말 / 휴장일 detect — 일요일 = KR/US 둘 다 휴장, 토요일 = US 단축 + KR 휴장
    _now = _now_kst()
    _weekday = _now.weekday()  # 0=Mon ~ 5=Sat 6=Sun
    is_weekend = _weekday >= 5  # 토/일

    paused_workflows = _paused_workflows()

    # 1) daily_analysis_full
    daily_runs = _gh_run_list("daily_analysis_full.yml", limit=10)
    daily_recent = _filter_recent(daily_runs, hours_window)
    daily_full_runs = [r for r in daily_recent if r.get("status") == "completed"]

    daily_full_bad = [r for r in daily_full_runs if r.get("conclusion") != "success"]
    # 2026-05-18 추가됨 — cancel ≠ real fail 분리 + latest_success 이후 fail 만 alert.
    _real_fail_all, _cancel_all = _split_fail_vs_cancel(daily_full_bad)
    daily_full_fail = _drop_resolved_fails(daily_full_runs, _real_fail_all)
    daily_cancel = _cancel_all  # cancel = 빈도 임계만, supersede 무관
    daily_summary = {
        "total": len(daily_full_runs),
        "success": len([r for r in daily_full_runs if r.get("conclusion") == "success"]),
        "failure": len(daily_full_fail),
        "cancelled": len(daily_cancel),
        "resolved_fail": len(_real_fail_all) - len(daily_full_fail),
    }

    if daily_full_fail:
        # 2026-05-18 fix — fail 의 발생 시각 (createdAt) 기준 weekday 검사.
        # 옛: 현재 weekday 만 검사 → Sun 발생 fail 이 Mon 00-09 KST 모니터에 잡히면 FAIL 격상.
        # 신: fail 마다 KST weekday 검사 → 모든 fail 이 주말 = WARNING, 평일 fail 존재 = FAIL.
        weekend_fails = [r for r in daily_full_fail if _is_run_on_kst_weekend(r)]
        weekday_fails = [r for r in daily_full_fail if not _is_run_on_kst_weekend(r)]
        if weekday_fails:
            severity = "FAIL"
            findings.append(
                f"daily_analysis_full fail {len(weekday_fails)}건 "
                f"(최근: {weekday_fails[0].get('displayTitle', '?')})"
            )
        if weekend_fails:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(
                f"daily_analysis_full 주말 fail {len(weekend_fails)}건 "
                f"(KRX 휴장 transient 의심)"
            )
    if len(daily_cancel) >= 3:
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(
            f"daily_analysis_full cancel {len(daily_cancel)}건/24h "
            f"(>3건 = concurrency/runner 이슈 의심)"
        )
    elif daily_summary["total"] == 0:
        # 2026-05-18 fix — 옛: 평일이면 무조건 WARNING. 월요일 00:00~16:07 KST 사이
        # = 직전 24h 가 일요일+토 후반 = expected=0 인데 false alarm 발화.
        # 신: schedule UTC 시각 simulate → expected=0 시 suppress.
        _now_utc = _now.astimezone(timezone.utc)
        expected_daily_full = _count_expected_daily_full_in_window(_now_utc, hours=hours_window)
        if expected_daily_full == 0:
            # 도래 예정 슬롯 0 = 정상 baseline (alarm suppress)
            pass
        else:
            severity = "WARNING" if severity != "FAIL" else severity
            findings.append(
                f"daily_analysis_full {hours_window}h 내 실행 없음 "
                f"(expected={expected_daily_full})"
            )

    # 2) universe_scan
    uni_runs = _gh_run_list("universe_scan.yml", limit=10)
    uni_recent = _filter_recent(uni_runs, hours_window)
    uni_completed = [r for r in uni_recent if r.get("status") == "completed"]
    uni_bad = [r for r in uni_completed if r.get("conclusion") != "success"]
    # 2026-05-18 추가됨 — cancel ≠ real fail 분리 + latest_success 이후 fail 만 alert.
    _uni_real_all, _uni_cancel = _split_fail_vs_cancel(uni_bad)
    uni_fail = _drop_resolved_fails(uni_completed, _uni_real_all)

    uni_summary = {
        "total": len(uni_completed),
        "success": len([r for r in uni_completed if r.get("conclusion") == "success"]),
        "failure": len(uni_fail),
        "cancelled": len(_uni_cancel),
        "resolved_fail": len(_uni_real_all) - len(uni_fail),
    }
    if uni_fail:
        if is_weekend:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(f"universe_scan fail {uni_summary['failure']}건 (주말 transient 의심)")
        else:
            severity = "FAIL"
            findings.append(f"universe_scan fail {uni_summary['failure']}건")
    if len(_uni_cancel) >= 3:
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(
            f"universe_scan cancel {len(_uni_cancel)}건/24h "
            f"(>3건 = concurrency/runner 이슈 의심)"
        )
    # universe_scan 도래 0 = 평일/주말 무관 정상 baseline (universe_scan cron = 평일 KST 15:30 만,
    # 토/일 = 도래 0 정상 / 평일 15:30 전 = 도래 0 정상). 알림 X.

    # 3) macro_collect
    macro_runs = _gh_run_list("macro_collect.yml", limit=10)
    macro_recent = _filter_recent(macro_runs, hours_window)
    macro_completed = [r for r in macro_recent if r.get("status") == "completed"]
    # cancelled = 공유 concurrency 그룹 pending 축출(동시성 양보) — 결함 아님 (다음 30분 run 이 메꿔 신선도 무영향,
    # 2026-07-05 오탐: cancelled 4건 → fail_rate 30% FAIL). 실 결함(failure/timed_out)만 분자.
    macro_real_fail = [r for r in macro_completed if r.get("conclusion") in ("failure", "timed_out", "startup_failure")]
    macro_cancelled = [r for r in macro_completed if r.get("conclusion") == "cancelled"]
    macro_effective = [r for r in macro_completed if r.get("conclusion") != "cancelled"]
    macro_fail_rate = len(macro_real_fail) / len(macro_effective) if macro_effective else 0.0
    macro_summary = {
        "total": len(macro_completed),
        "fail_rate": round(macro_fail_rate, 3),
        "cancelled": len(macro_cancelled),
    }
    if macro_fail_rate > 0.2 and len(macro_effective) >= 5:
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(f"macro_collect fail_rate {macro_fail_rate:.0%} (≥20%)")

    # 4) runtime_load_log 최근 entry
    rt_log = _load_runtime_log()
    rt_recent: List[Dict[str, Any]] = []
    cutoff = _now_kst() - timedelta(hours=hours_window)
    for r in rt_log:
        try:
            ts = datetime.fromisoformat(r.get("run_id", ""))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=KST)
            if ts >= cutoff:
                rt_recent.append(r)
        except (ValueError, TypeError):
            continue

    yf_fail_max = max((r.get("yfinance_failure_rate", 0) or 0) for r in rt_recent) if rt_recent else 0
    rate_limit_max = max((r.get("rate_limit_violations", 0) or 0) for r in rt_recent) if rt_recent else 0
    triggers_seen = set()
    for r in rt_recent:
        for t in (r.get("fail_triggers") or []):
            triggers_seen.add(t)

    if yf_fail_max > 0.05:
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(f"yf_fail_max {yf_fail_max:.1%} (>5%)")
    if rate_limit_max > 0:
        findings.append(f"rate_limit {rate_limit_max}건 (wrapper cooler 정상 동작 의미일 수도)")
    if triggers_seen:
        # execution_time_50pct_overrun 만 단독은 baseline 산식 결함 가능 — INFO 레벨
        critical_triggers = triggers_seen - {"execution_time_50pct_overrun"}
        if critical_triggers:
            severity = "FAIL" if severity != "FAIL" else severity
            findings.append(f"fail_triggers: {', '.join(sorted(critical_triggers))}")

    # 5) universe_candidates 신선도
    # 2026-05-17 임계 정합 fix — funnel 1-4 미구현 (commit 5b10a44, 5/11 추가됨) → 25건 = 의도된 baseline.
    # 옛 30 임계 = funnel 의도 (5,000→1,000→300→100→25) 정합인데 현재 5,000→25 직접 압축 = 25 정상.
    # 진짜 결함 = 20 미만 (funnel 정공법 후 실측에서 25 이상 baseline) 또는 KR/US 비대칭.
    # [[project_stock_filter_v0_enhancement]] + [[project_funnel_5stage_sprint]] 정합.
    uni_snap = _load_json("data/universe_candidates.json")
    if uni_snap:
        diag = uni_snap.get("diagnostics", {})
        cand = diag.get("candidates_count", 0)
        kr = diag.get("kr_count", 0)
        us = diag.get("us_count", 0)
        if cand < 20:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(f"universe_candidates {cand}건 (<20 진짜 결함 임계, funnel 미구현 baseline=25)")
        if us == 0:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(f"universe US 0건 (yf wrapper 결함 의심)")
    elif not is_weekend:
        # 평일에만 없음 = 진짜 결함. 주말 = 옛 universe_candidates 그대로 (force_orphan publish-data 갱신 안 함)
        findings.append("universe_candidates.json 없음 (universe_scan 첫 cron 전 또는 fail)")

    # 6) macro_snapshot 신선도
    macro_snap = _load_json("data/macro_snapshot.json")
    macro_age_h: Optional[float] = None
    if macro_snap:
        ts_str = macro_snap.get("collected_at", "")
        try:
            ts = datetime.fromisoformat(ts_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=KST)
            macro_age_h = (_now_kst() - ts).total_seconds() / 3600
            # 2026-05-18 임계 완화 — macro_collect GH cron */30 silent skip 빈발 ([[feedback_gh_short_cron_silent_skip]]),
            # 24h commit 빈도 ~33% (16/48 expected). 평균 gap ~70분, max ~3.5h. 매크로는 일/주 변화 → 3h stale 허용.
            # 실제 baseline 운영 1주일 후 재조정 (3h → 2h 회귀 후보).
            if macro_age_h > 3:
                severity = "WARNING" if severity == "PASS" else severity
                findings.append(f"macro_snapshot stale {macro_age_h:.1f}h (>3h)")
        except ValueError:
            pass

    # 6.5) fred_health 신선도 sentinel (2026-05-20 신설 — 5/18 silent gap 사고 학습)
    # [[project_fred_health_gap_2026_05_18]]: 5/18 macro_collect 8회 success 인데 fred_health.jsonl
    # ~11h 신규 entry 0 (sprint commit 폭주 중 rebase drop / GH */30 silent skip 의심). 당시 우연 발견.
    # fred_health 는 macro_collect (*/30) + full analysis 가 매번 _log_fred_health 로 append → 정상이면
    # 최신 entry age < 1h. macro_collect success 가 있는데 fred entry 가 stale = 적재 decoupling 신호.
    # macro success guard: macro_collect 자체 down 은 step 3 가 이미 알람 → 중복 회피 (success ≥3 일 때만).
    # 정합: [[feedback_data_collection_verification_mandatory]] (silent skip 자동 detect), CLAUDE.md RULE 4.
    fred_age_h: Optional[float] = None
    macro_success_n = len([r for r in macro_completed if r.get("conclusion") == "success"])
    fred_path = os.path.join(_REPO_ROOT, "data", "metadata", "fred_health.jsonl")
    try:
        last_ts = None
        with open(fred_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts_raw = json.loads(line).get("ts_utc")
                except (ValueError, TypeError):
                    continue
                # ISO8601 UTC (...Z) = lexicographic sort = 시간순. append-order 무관하게 max 추적.
                if ts_raw and (last_ts is None or ts_raw > last_ts):
                    last_ts = ts_raw
        if last_ts:
            ts = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
            fred_age_h = (_now_kst() - ts.astimezone(KST)).total_seconds() / 3600
            if fred_age_h > 3 and macro_success_n >= 3:
                severity = "WARNING" if severity == "PASS" else severity
                findings.append(
                    f"fred_health stale {fred_age_h:.1f}h 인데 macro_collect success "
                    f"{macro_success_n}회/24h (적재 decoupling = 5/18 silent gap 패턴 의심)"
                )
    except FileNotFoundError:
        pass
    except Exception as e:
        findings.append(f"fred_health 신선도 점검 실패: {type(e).__name__}: {e}")

    # 6.7) 로컬 맥 하트비트 (2026-06-26 신설 — 로컬 레이크 SPOF 가시화)
    # event_study/kr_flow/가격레이크 = 로컬 ~/VERITY_data_lake/*.duckdb 의존, CI(GH Actions) 못 닿음.
    # 맥미니가 매일 21:40 KST 에 local_lake_heartbeat.py 로 heartbeat_at 을 main 에 발행 → 그게 멈추면
    # = 맥미니 꺼짐(또는 발행 실패) = 로컬 산출물·DB 백업·맥미니 자체 알림이 함께 멈춘 신호.
    # 2026-12-31: 발행이 매일로 바뀌어 임계 10일 → 48시간. 한 번 빠진 것은 넘기고 두 번째에 잡는다.
    #   WARNING 은 텔레그램이 나가지 않으므로 FAIL 로 올린다(맥미니는 자기가 꺼진 것을 알릴 수 없음).
    # graceful: 파일 부재(첫 발행 전) = skip.
    hb = _load_json("data/local_lake_health.json")
    if hb:
        try:
            hb_ts = datetime.fromisoformat(hb.get("heartbeat_at", ""))
            if hb_ts.tzinfo is None:
                hb_ts = hb_ts.replace(tzinfo=KST)
            hb_age_h = (_now_kst() - hb_ts).total_seconds() / 3600
            if hb_age_h > LOCAL_HEARTBEAT_MAX_AGE_H:
                severity = "FAIL"
                # "🔴 " 로 시작해야 알림 지문(_finding_is_failure_driver)에 잡힌다.
                findings.append(
                    f"🔴 맥미니 생존 신호 끊김 {hb_age_h / 24:.1f}일 — 꺼짐 또는 전송 실패. "
                    f"DB 백업과 로컬 자료 갱신도 멈췄을 수 있음"
                )
            else:
                stale_arts = [a["name"] for a in hb.get("artifacts", []) if a.get("status") == "stale"]
                if stale_arts:
                    severity = "WARNING" if severity == "PASS" else severity
                    findings.append(f"로컬 아티팩트 stale: {', '.join(stale_arts)} (맥 생존, 로컬 잡 지연)")
        except (ValueError, TypeError):
            severity = "FAIL"
            findings.append("🔴 맥미니 생존 신호의 시각을 읽지 못함 — 꺼졌는지 판단할 수 없음")

    # 6.8) regime_drift 가드 소비 (2026-07-08 신설, shadow→active flip)
    # scripts/regime_drift_audit.py (주1) 가 하드코딩 시장값 임계(sanity 경계·페널티·신호 밴드)를
    # 실 macro 와 대조 → regime_drift_audit.jsonl 에 flag 적재. KOSPI 5000 sanity 오탐(분석 오중단)
    # 계열 재발 방지. BREACH(실값이 sanity 밖 = 임박 오탐/오중단) = FAIL, SATURATED/NEAR_CAP
    # (캘리 드리프트) = WARNING. 가드 자체 stale(>10일 = 주1+마진) = 가드 정지 알람.
    # graceful: 파일 부재(첫 run 전) = skip. RULE 4 = 읽기만(jsonl 은 regime_drift_audit.yml 이 발행).
    rd_path = os.path.join(_REPO_ROOT, "data", "metadata", "regime_drift_audit.jsonl")
    try:
        rd_last = None
        with open(rd_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if rd_last is None or (obj.get("ts_kst") or "") > (rd_last.get("ts_kst") or ""):
                    rd_last = obj
        if rd_last:
            # 가드 자체 신선도 (주1 감사 정지 = 하드코딩 임계 무감시 복귀)
            try:
                rd_ts = datetime.fromisoformat(rd_last.get("ts_kst", ""))
                if rd_ts.tzinfo is None:
                    rd_ts = rd_ts.replace(tzinfo=KST)
                rd_age_d = (_now_kst() - rd_ts.astimezone(KST)).total_seconds() / 86400
                if rd_age_d > 10:
                    severity = "WARNING" if severity == "PASS" else severity
                    findings.append(f"regime_drift 가드 stale {rd_age_d:.1f}일 (>10일, 주1 감사 정지 의심)")
            except (ValueError, TypeError):
                pass
            # flag 소비 (status=="flag" = BREACH/NEAR_CAP/SATURATED 만, WARN_ON/UNSUITABLE 은 정보성 제외)
            flagged_rows = [r for r in rd_last.get("rows", []) if r.get("status") == "flag"]
            if flagged_rows:
                has_breach = any("BREACH" in str(fl) for r in flagged_rows for fl in r.get("flags", []))
                names = ", ".join(r.get("name", "?") for r in flagged_rows)
                if has_breach:
                    severity = "FAIL"
                    findings.append(
                        f"🚨 regime_drift BREACH — 하드코딩 임계가 실값 밖: {names} "
                        f"(KOSPI 5000 오탐 계열 — sanity 상/하한 즉시 상향)"
                    )
                else:
                    severity = "WARNING" if severity == "PASS" else severity
                    findings.append(
                        f"regime_drift 캘리 드리프트: {names} (밴드 포화/cap 근접 — 재캘리 검토)"
                    )
    except FileNotFoundError:
        pass
    except Exception as e:
        findings.append(f"regime_drift 가드 점검 실패: {type(e).__name__}: {e}")

    # 7) Claude final_review (STEP 10.8, 2026-05-11 추가) — 종합 시장 검수 verdict
    #
    # 2026-05-20 PM 결정 (A안 분리) — Claude 검수는 severity (🔴/🟡) 를 흔들지 않는다.
    # WHY: 검수 verdict (REVIEW_REQUIRED/CAUTION) 는 LLM 의 시장 환경 판단 (CAPE %ile /
    #      USD-KRW / 등급 정합) 으로 인프라 health 와 직교. score (62/72) 는 claude_analyst.py
    #      에 하드코딩 임계 없이 LLM 이 자체 부여 = 재현 불가능한 soft 신호.
    #      이 soft 신호가 hard ops 알림 (KIS 토큰 / yf_fail / dispatch_chain) 과 같은 🔴 로
    #      합쳐지면 진짜 P0 가 시장 caution 에 묻히고 alert fatigue 발생 (5/20 FAIL = 인프라
    #      전부 녹색인데 USD-KRW 1505 caution 한 줄로 🔴).
    # DATA: 5/19 score 72 (CAUTION/🟡) → 5/20 score 62 (REVIEW_REQUIRED/🔴), 동일 시장.
    #       인프라 지표 (daily 4/4, macro 0% fail, macro 0.17h, yf 0.1%) 는 양일 모두 정상.
    # EXPECTED: cron health 🔴/🟡 = 인프라 전용. 시장 caution 은 별도 라벨 줄로만 노출하고
    #       정기 시황은 hourly_pulse 채널이 담당. 인프라 녹색 + 시장 caution = 알림 미발화 (정상).
    # 정합: [[feedback_no_new_llm_narrative_features]] (LLM 판단 회의), CLAUDE.md RULE 6.
    portfolio = _load_json("data/portfolio.json")
    final_review = (portfolio or {}).get("claude_final_review") or {}
    final_verdict = final_review.get("claude_final_verdict")
    final_score = final_review.get("review_score")
    # NOTE: final_verdict 는 severity 에 영향 X (인프라 직교). 별도 라벨 줄 (_format_summary)
    #       + jsonl persist 로만 노출. findings (= severity 근거 목록) 에는 싣지 않음.

    # 8) 🚨 KIS 토큰 발급 추적 (2026-05-16 5분 폭주 사고 후 신설)
    # data/.kis_issued_date.txt commit 수 24h 내 = 발급 횟수 proxy.
    # ABSOLUTE: 1일 1토큰. 2회 = WARNING, ≥3회 = FAIL (계좌 제재 위험).
    kis_lock_commits_24h, kis_issues, kis_lock_detail = _kis_monitor_status(_now)
    if kis_issues:
        severity = "FAIL"
        findings.extend(kis_issues)

    if kis_lock_commits_24h >= 3:
        severity = "FAIL"
        findings.append(
            f"🚨 KIS 발급 락 변경 {kis_lock_commits_24h}회/24h "
            "(실제 발급 횟수 확인 필요)"
        )
    elif kis_lock_commits_24h == 2:
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(
            f"⚠ KIS 발급 락 변경 {kis_lock_commits_24h}회/24h "
            "(실제 발급 횟수 확인 필요)"
        )

    # 9) 🌀 dispatch_chain 안정성 (2026-05-17 P3-3 신설, 2026-05-18 expected-slot 정합 fix)
    # Vercel cron → repository_dispatch → 4 워크플로 chain. slot drop rate detect.
    #
    # 2026-07-07 fix — 옛 logic = conclusion=="success" GH run 만 카운트 → 매일 false FAIL.
    # price_pulse.yml = cancel-in-progress:false 큐잉 → 다수 run 이 cancelled/superseded 되나
    # 각 run 은 data/price_pulse.json 을 실제 갱신함 (24h 산출물 갱신 131회 실측, expected≈135).
    # success-only 카운트 = undercount → 매일 오탐 → cron_health fail_rate 부풀림 →
    # self_assets_weekly ALERT exit1 캐스케이드. 정공법 = 산출물 신선도(ground truth) 를 FAIL
    # 권위로, GH run-ratio 는 참고(WARNING)로만. (2026-05-18 expected-slot simulate 유지)
    now_utc = datetime.now(timezone.utc)
    price_pulse_runs = _gh_run_list("price_pulse.yml", limit=200)
    price_pulse_24h = _filter_recent(price_pulse_runs, 24)
    price_pulse_success = [r for r in price_pulse_24h if r.get("conclusion") == "success"]
    # 실 발화(dispatched) = success + cancelled/superseded + in-progress — 모두 산출물 갱신함
    pp_dispatched = [
        r for r in price_pulse_24h
        if r.get("conclusion") in ("success", "cancelled", "", None)
    ]
    pp_n_24h = len(pp_dispatched)
    pp_expected_24h = _count_expected_price_pulse_in_window(now_utc, hours=24)
    pp_stale_min = _price_pulse_output_stale_min(now_utc)
    # 꺼 둔 작업의 산출물이 멈춘 것은 장애가 아니다. 아래 두 판정을 모두 건너뛴다.
    pp_paused = "price_pulse.yml" in paused_workflows
    pp_slot_active = _is_price_pulse_slot_active(now_utc) and not pp_paused
    pp_dispatch_summary = {
        "total_24h": len(price_pulse_24h),
        "dispatched_24h": pp_n_24h,
        "success_24h": len(price_pulse_success),
        "expected_24h": pp_expected_24h,
        "output_stale_min": round(pp_stale_min, 1) if pp_stale_min is not None else None,
        "slot_active": pp_slot_active,
        "paused": pp_paused,
    }
    # 1차 판정 = 산출물 신선도 (ground truth). 장중(slot_active)인데 갱신 끊김 = 진짜 outage.
    if pp_slot_active and pp_stale_min is not None:
        if pp_stale_min > 25:
            severity = "FAIL"
            findings.append(
                f"🌀 price_pulse 산출물 stale {pp_stale_min:.0f}분 "
                f"(장중인데 data/price_pulse.json 갱신 끊김 — 실 outage)"
            )
        elif pp_stale_min > 12:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(
                f"⚠ price_pulse 산출물 {pp_stale_min:.0f}분 stale (장중, 지연 의심)"
            )
    # 2차 참고 = dispatched-ratio. 신선도 판정이 우선이라 FAIL 승격 X, ratio 극저 시 WARNING 만.
    elif not pp_paused and pp_expected_24h > 0 and pp_n_24h / pp_expected_24h < 0.5:
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(
            f"⚠ dispatch_chain price_pulse dispatched {pp_n_24h}/{pp_expected_24h}회/24h "
            f"(ratio {pp_n_24h / pp_expected_24h:.0%}, 산출물 신선도 별도 확인)"
        )
    # slot_active=False = 현재 시장 시간 부재 (주말/장 마감 후 = 정상 baseline, skip)

    # 10) 2028 Vision metric — Antifragility + FOMO Score 분기별 측정
    # (Perplexity Q6 학계 자문 정합). 운영 누적 부족 시 산식 산출 못 함 — 정상.
    # 분기별 cron 시점 (3/1, 6/1, 9/1, 12/1) 만 발화. 평시 = skip (성능 부담 회피).
    antifragility_result = None
    fomo_result = None
    now_kst_dt = _now_kst()
    is_quarter_start = now_kst_dt.day == 1 and now_kst_dt.month in (3, 6, 9, 12)
    if is_quarter_start:
        try:
            from api.quant.antifragility import assess_antifragility, append_ledger as af_append
            from api.quant.fomo_score import compute_fomo_score, load_vams_history, append_ledger as fomo_append
            # VAMS history → 일별 수익률 (proxy)
            hist = load_vams_history()
            if hist:
                # FOMO Score
                fomo_result = compute_fomo_score(hist, days_window=90)
                fomo_append({"ts_kst": now_kst_dt.isoformat(timespec="seconds"), **fomo_result})
                if fomo_result.get("fomo_score") is not None and fomo_result["fomo_score"] > 0.3:
                    severity = "WARNING" if severity == "PASS" else severity
                    findings.append(
                        f"🧘 FOMO Score {fomo_result['fomo_score']:+.2f} "
                        f"({fomo_result['interpretation']})"
                    )
                # Antifragility (return series 추정 — VAMS history 의 trade outcome 활용)
                # 운영 누적 부족 시 None — 별 sprint 에서 정밀 산출
                # 본 hook = 큐 트리거만, 산식 자체는 별 호출
        except Exception as e:
            findings.append(f"vision metric 산출 실패: {type(e).__name__}: {e}")

    # N) 전 workflow 최신-run 실패 sweep (bespoke 밖 cron silent 실패 포착 — dart_batch 3주 학습)
    # 🚨 판정은 여기서 하지 않는다 — 산출물 신선도(블록 O)를 봐야 격상 여부가 정해진다.
    #   run 실패는 대리 지표, 사이트가 보는 것은 산출물. 2026-08-09 주말 반복 P0 학습.
    workflow_failures = _sweep_workflow_latest_failures(paused_workflows)

    # O) freshness SLA 능동 판정 (2026-07-06 flip — shadow 관측 6/27~7/6 게이트 통과 후 승격)
    # 게이트 trail: macro dispatch N=2(7/3) + 월요일 9 run 무오탐(7/6, 주말 유효 age 검증).
    # 판정 = freshness_sla.json 매니페스트 × schedule-aware 유효 age (shadow 와 동일 산정 재사용).
    # P0 stale = FAIL + critical(즉시 빨강) / P1·P2 stale = WARNING. shadow jsonl 관측 병행 유지.
    freshness_summary: Dict[str, Any] = {}
    _stale_ids_for_sweep: Optional[List[str]] = None  # None = 판정 실패 → sweep 은 엄격 쪽
    try:
        if _REPO_ROOT not in sys.path:  # `python scripts/...` 실행 시 sys.path[0]=scripts/ — repo root 필요
            sys.path.insert(0, _REPO_ROOT)
        from scripts.freshness_shadow_monitor import build_observations, format_freshness_alarm
        _fresh_obs = build_observations()
        _issue_rows = [r for r in _fresh_obs.get("rows", []) if r.get("would_alarm")]
        _unmeasurable_rows = [r for r in _issue_rows if r.get("status") == "unmeasurable"]
        _stale_rows = [r for r in _issue_rows if r.get("status") != "unmeasurable"]
        # Sweep must not call an unmeasurable artifact fresh, even though it is not stale.
        _stale_ids_for_sweep = [r["id"] for r in _issue_rows]
        freshness_summary = {
            "checked": _fresh_obs.get("checked"),
            "stale_ids": [r["id"] for r in _stale_rows],
            "unmeasurable_ids": [r["id"] for r in _unmeasurable_rows],
        }
        _stale_p0 = [r for r in _stale_rows if r.get("criticality") == "P0"]
        _stale_rest = [r for r in _stale_rows if r.get("criticality") != "P0"]
        if _stale_p0:
            severity = "FAIL"
            findings.append(
                # 🚨 2026-08-19 — 임계를 `:.0f` 로 찍어 **90분(1.5h)이 "2h" 로 반올림**됐다.
                #   알림에 "crypto 1.9h>2h" 가 나갔는데 1.9>2 는 거짓이라 읽는 사람이
                #   판정을 의심하게 된다. 판정은 정확했고 **표시만 거짓**이었다.
                #   임계는 분 단위 원본을 그대로 쓰고, 시간 환산은 소수 1자리로 맞춘다.
                "freshness P0 stale: " + ", ".join(
                    format_freshness_alarm(r) for r in _stale_p0
                )
            )
        if _stale_rest:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(
                "freshness stale(P1+): " + ", ".join(
                    format_freshness_alarm(r) for r in _stale_rest
                )
            )
        if _unmeasurable_rows:
            severity = "WARNING" if severity == "PASS" else severity
            findings.append(
                "freshness 측정불가: " + ", ".join(
                    format_freshness_alarm(r) for r in _unmeasurable_rows
                )
            )
    except Exception as e:  # 판정 실패 = 모니터 결함 가시화 (silent pass 금지)
        freshness_summary = {"error": f"{type(e).__name__}: {e}"[:150]}
        severity = "WARNING" if severity == "PASS" else severity
        findings.append(f"freshness 판정 실패: {type(e).__name__}")

    # N-후속) sweep 판정 — 산출물 신선도(O)를 반영해 격상 여부 결정.
    severity, _sweep_findings = _sweep_severity_and_findings(
        workflow_failures, severity, _stale_ids_for_sweep, _workflow_stream_map()
    )
    findings.extend(_sweep_findings)

    return {
        "severity": severity,
        "findings": findings,
        "freshness_summary": freshness_summary,
        "workflow_latest_failures": workflow_failures,
        "paused_workflows": sorted(paused_workflows),
        "daily_summary": daily_summary,
        "universe_scan_summary": uni_summary,
        "macro_collect_summary": macro_summary,
        "runtime_metrics": {
            "yf_fail_max": yf_fail_max,
            "rate_limit_max": rate_limit_max,
            "fail_triggers_seen": sorted(triggers_seen),
            "rt_log_count": len(rt_recent),
        },
        "universe_diag": (uni_snap or {}).get("diagnostics", {}) if uni_snap else None,
        "macro_age_h": round(macro_age_h, 2) if macro_age_h is not None else None,
        "fred_age_h": round(fred_age_h, 2) if fred_age_h is not None else None,
        "claude_final_verdict": final_verdict,
        "claude_final_score": final_score,
        "claude_final_concerns": (final_review.get("concerns") or [])[:2],
        "kis_lock_commits_24h": kis_lock_commits_24h,
        "kis_lock_detail": kis_lock_detail,
        "dispatch_chain_summary": pp_dispatch_summary,
        "vision_metric": {
            "is_quarter_start": is_quarter_start,
            "fomo_score": fomo_result,
            "antifragility": antifragility_result,
        },
        "window_hours": hours_window,
        "checked_at": _now_kst().strftime("%Y-%m-%dT%H:%M:%S+09:00"),
    }


def _emoji(severity: str) -> str:
    return {"PASS": "✅", "WARNING": "🟡", "FAIL": "🔴"}.get(severity, "•")


def _esc(text: Any) -> str:
    """2026-05-17 fix — telegram parse_mode=HTML 정합.

    findings 의 변수 부분 (e.g. "universe_candidates 25건 (<30 임계)") 의 `<` 가
    HTML start tag 로 parse 됨 → "Unsupported start tag" 400 error → exit 1.
    `<` `>` `&` 3개 escape (HTML 표준).
    """
    from html import escape as _html_escape
    return _html_escape(str(text), quote=False)


def _format_summary(report: Dict[str, Any]) -> List[str]:
    s = report["severity"]
    lines = [
        f"<b>{_emoji(s)} cron health — {_esc(s)}</b>",
        f"<i>직전 {_esc(report['window_hours'])}h, checked {_esc(report['checked_at'])}</i>",
        "",
        f"<b>daily_analysis_full</b>: success {report['daily_summary']['success']}/{report['daily_summary']['total']}, fail {report['daily_summary']['failure']}"
        + (f" (resolved {report['daily_summary'].get('resolved_fail', 0)})" if report['daily_summary'].get('resolved_fail') else "")
        + (f" / cancel {report['daily_summary'].get('cancelled', 0)}" if report['daily_summary'].get('cancelled') else ""),
        f"<b>universe_scan</b>: success {report['universe_scan_summary']['success']}/{report['universe_scan_summary']['total']}"
        + (f", fail {report['universe_scan_summary'].get('failure', 0)}" if report['universe_scan_summary'].get('failure') else "")
        + (f" (resolved {report['universe_scan_summary'].get('resolved_fail', 0)})" if report['universe_scan_summary'].get('resolved_fail') else "")
        + (f" / cancel {report['universe_scan_summary'].get('cancelled', 0)}" if report['universe_scan_summary'].get('cancelled') else ""),
        f"<b>macro_collect</b>: total {report['macro_collect_summary']['total']}, fail_rate {report['macro_collect_summary']['fail_rate']:.1%}",
    ]
    if report.get("kis_lock_commits_24h") == 0:
        lines.append("• KIS 잠금 커밋: 최근 24시간 0건")
    if report.get("kis_lock_detail") and any("KIS" in str(f) for f in report["findings"]):
        lines.append(f"• KIS 발급 락: {_esc(report['kis_lock_detail'])}")
    if report.get("universe_diag"):
        d = report["universe_diag"]
        lines.append(
            f"<b>candidates</b>: {_esc(d.get('candidates_count', '?'))}개 "
            f"(KR {_esc(d.get('kr_count', '?'))} + US {_esc(d.get('us_count', '?'))})"
        )
    if report.get("macro_age_h") is not None:
        lines.append(f"<b>macro 신선도</b>: {report['macro_age_h']}h")
    fs = report.get("freshness_summary") or {}
    if fs.get("checked") is not None:
        _stale_ids = fs.get("stale_ids") or []
        _unmeasurable_ids = fs.get("unmeasurable_ids") or []
        lines.append(
            f"<b>freshness SLA</b>: checked {fs['checked']}, stale "
            + (", ".join(_stale_ids) if _stale_ids else "0")
            + ", 측정불가 " + (", ".join(_unmeasurable_ids) if _unmeasurable_ids else "0")
        )
    if report.get("paused_workflows"):
        lines.append(f"<b>꺼 둔 작업</b>: {len(report['paused_workflows'])}개 (감시 제외)")
    rm = report["runtime_metrics"]
    lines.append(f"<b>yf_fail_max</b>: {rm['yf_fail_max']:.1%} / <b>rate_limit_max</b>: {rm['rate_limit_max']}")

    # Claude 시장 검수 (STEP 10.8) — health status (🔴/🟡) 와 직교한 별도 시장 판단 줄.
    # 2026-05-20 A안 분리: severity 에 영향 X. "시장검수" 라벨로 인프라 health 와 구분.
    cv = report.get("claude_final_verdict")
    if cv:
        cs = report.get("claude_final_score", "?")
        lines.append(f"<b>🤖 Claude 시장검수</b>: {_esc(cv)} (score {_esc(cs)}) <i>· health 무관</i>")
        cc = report.get("claude_final_concerns", [])
        for c in cc[:2]:
            lines.append(f"  · {_esc(c[:80])}")

    if report["findings"]:
        lines.append("")
        lines.append("<b>발견</b>:")
        for f in report["findings"]:
            lines.append(f"• {_esc(f)}")

    return lines


def _format_recovery_summary(report: Dict[str, Any]) -> List[str]:
    return [
        "<b>✅ cron health — RECOVERED</b>",
        f"<i>checked {_esc(report['checked_at'])}</i>",
        "",
        f"이전 중요 장애가 해소됐습니다. 현재 상태: {_esc(report.get('severity') or 'unknown')}",
    ]


_INCIDENT_NUMBER_RE = re.compile(
    r"(?<![a-z0-9_])[-+]?\d+(?:[.,]\d+)*(?:시간|분|일|회|건|개|h|%)?(?![a-z0-9_])",
    re.IGNORECASE,
)
_ALERT_SENT_STATES = {"sent", "already_sent"}


def _canonical_incident_finding(value: Any) -> Optional[str]:
    """Finding identity without clocks, ages, counters, or known informational noise."""
    text = str(value or "").strip().casefold()
    if not text:
        return None
    # This line is diagnostic context only and never changes severity.
    if text.startswith("rate_limit ") and "wrapper cooler" in text:
        return None
    text = re.sub(r"\(최근:[^)]*\)", "", text)
    text = _INCIDENT_NUMBER_RE.sub("#", text)
    return re.sub(r"\s+", " ", text).strip()


def _finding_is_failure_driver(issue: str) -> bool:
    """True when a canonical finding is one of analyze()'s FAIL drivers."""
    if issue.startswith("🔴 "):
        return True
    if issue.startswith("daily_analysis_full fail "):
        return True
    if issue.startswith("universe_scan fail ") and "주말 transient" not in issue:
        return True
    if issue.startswith("fail_triggers:"):
        return True
    if issue.startswith("freshness p0 stale:"):
        return True
    if issue.startswith("🚨 regime_drift breach"):
        return True
    if issue.startswith("🚨 kis 토큰 발급 "):
        return True
    if issue.startswith("🌀 price_pulse 산출물 stale ") and "실 outage" in issue:
        return True
    return False


def _incident_fingerprint(report: Dict[str, Any]) -> Optional[str]:
    severity = str(report.get("severity") or "")
    if severity != "FAIL" and not _has_critical_signal(report):
        return None
    all_issues = sorted({
        issue for issue in (
            _canonical_incident_finding(value)
            for value in (report.get("findings") or [])
        ) if issue
    })
    # While FAIL is active, changes in incidental WARNING context (ages, stale P1
    # inventory, counters) must not create a fresh incident every hour.  Keep the
    # actual FAIL-driving set.  Fall back to every finding if a future FAIL source
    # is not yet classified, so an unknown critical failure is never hidden.
    failure_drivers = [issue for issue in all_issues if _finding_is_failure_driver(issue)]
    critical_issues = [
        issue for issue in all_issues
        if _has_critical_signal({"findings": [issue.replace("kis", "KIS").replace("p0", "P0")]})
    ]
    issues = sorted(set(failure_drivers + critical_issues))
    if severity == "FAIL" and not issues:
        issues = all_issues
    if report.get("kis_lock_commits_24h") == 0:
        issues.append("kis-lock-missing")
    fred_age = report.get("fred_age_h")
    if isinstance(fred_age, (int, float)) and fred_age > 24:
        issues.append("fred-over-24h")
    payload = json.dumps(
        {"severity": severity, "issues": issues},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _alert_history_path() -> str:
    return os.path.join(_REPO_ROOT, "data", "metadata", "cron_health.jsonl")


def _load_previous_alert_entry(path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    try:
        with open(path or _alert_history_path(), "r", encoding="utf-8") as f:
            lines = [line for line in f.read().splitlines() if line.strip()]
        return json.loads(lines[-1]) if lines else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _entry_incident_fingerprint(entry: Optional[Dict[str, Any]]) -> Optional[str]:
    if not entry:
        return None
    # Recompute from retained evidence so rows written by the previous policy
    # do not become artificial transitions on deployment.
    return _incident_fingerprint(entry)


def _plan_alert(
    report: Dict[str, Any],
    previous: Optional[Dict[str, Any]],
    *,
    notify_enabled: bool,
    always_notify: bool,
) -> Dict[str, Any]:
    """Plan one durable transition notification from the previous persisted report."""
    current_fp = _incident_fingerprint(report)
    previous_fp = _entry_incident_fingerprint(previous)
    previous_status = str((previous or {}).get("alert_notification_status") or "")
    recovery_fp = None

    if current_fp is not None:
        if always_notify:
            event, wanted = "snapshot", True
        elif previous_fp is None:
            event, wanted = "opened", True
        elif current_fp != previous_fp:
            event, wanted = "changed", True
        elif previous_status not in _ALERT_SENT_STATES:
            event, wanted = "retry", True
        else:
            event, wanted = "unchanged", False
    else:
        if previous_fp is not None:
            recovery_fp = previous_fp
            event, wanted = "recovered", True
        elif (previous or {}).get("alert_event") == "recovered" \
                and previous_status not in _ALERT_SENT_STATES:
            recovery_fp = (previous or {}).get("alert_recovered_fingerprint")
            event, wanted = "recovered", bool(recovery_fp)
        else:
            event, wanted = "healthy", False

    should_notify = bool(notify_enabled and wanted)
    if should_notify:
        notification_status = "pending"
    elif wanted:
        notification_status = "disabled"
    elif current_fp is not None and previous_status in _ALERT_SENT_STATES:
        notification_status = "already_sent"
    else:
        notification_status = "not_needed"
    return {
        "should_notify": should_notify,
        "event": event,
        "notification_status": notification_status,
        "incident_fingerprint": current_fp,
        "recovered_fingerprint": recovery_fp,
    }


def _notify_telegram(lines: List[str]) -> bool:
    try:
        sys.path.insert(0, _REPO_ROOT)
        from api.notifications.telegram import send_message
        msg = "\n".join(lines)
        sent = bool(send_message(msg, dedupe=False, bypass_quiet=True,
                                 notification_kind="essential"))
        sys.stderr.write(f"[cron_health] telegram sent={sent}\n")
        return sent
    except Exception as e:
        sys.stderr.write(f"[cron_health] telegram FAIL: {e}\n")
        return False


def _persist_report(report: Dict[str, Any]) -> None:
    """2026-05-17 Phase 3 audit fix — cron_health 결과 jsonl persist.

    옛 구현 = 텔레그램 push 만 + stdout 출력 휘발. 운영자가 과거 trend 추적 불가
    (어제 detect 했는지 / 어떤 결함이 반복인지). jsonl append 하여 SystemHealthBar
    surface 가능 + 사후 audit 가능.

    silent skip 차단 — feedback_data_collection_verification_mandatory 정합.
    """
    path = _alert_history_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 경량 entry — 큰 nested 산출물 제외 (findings 만 + summary scalar)
        entry = {
            "ts_kst": report.get("checked_at"),
            "severity": report.get("severity"),
            "findings": report.get("findings") or [],
            "window_hours": report.get("window_hours"),
            "daily_summary": report.get("daily_summary"),
            "universe_scan_summary": report.get("universe_scan_summary"),
            "macro_collect_summary": report.get("macro_collect_summary"),
            "kis_lock_commits_24h": report.get("kis_lock_commits_24h"),
            "kis_lock_detail": report.get("kis_lock_detail"),
            "claude_final_verdict": report.get("claude_final_verdict"),
            "claude_final_score": report.get("claude_final_score"),
            "dispatch_chain_summary": report.get("dispatch_chain_summary"),
            "macro_age_h": report.get("macro_age_h"),
            "fred_age_h": report.get("fred_age_h"),
            "freshness_summary": report.get("freshness_summary"),
            "alert_incident_fingerprint": report.get("alert_incident_fingerprint"),
            "alert_event": report.get("alert_event"),
            "alert_notification_status": report.get("alert_notification_status"),
            "alert_recovered_fingerprint": report.get("alert_recovered_fingerprint"),
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        sys.stderr.write(f"[cron_health] persisted to {os.path.basename(path)}\n")
    except Exception as e:
        # 명시 stderr — silent skip X
        sys.stderr.write(f"[cron_health] persist FAIL: {type(e).__name__}: {e}\n")


def _mark_persisted_notification(
    report: Dict[str, Any], status: str, path: Optional[str] = None,
) -> bool:
    """Atomically mark only the current persisted row after the send attempt."""
    target = path or _alert_history_path()
    try:
        with open(target, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        index = next(i for i in range(len(lines) - 1, -1, -1) if lines[i].strip())
        current = json.loads(lines[index])
        if (current.get("ts_kst") != report.get("checked_at")
                or current.get("alert_event") != report.get("alert_event")
                or current.get("alert_incident_fingerprint")
                != report.get("alert_incident_fingerprint")):
            raise ValueError("latest persisted report does not match notification")
        current["alert_notification_status"] = status
        lines[index] = json.dumps(current, ensure_ascii=False, default=str)
        tmp = target + ".notify.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, target)
        report["alert_notification_status"] = status
        return True
    except Exception as e:
        sys.stderr.write(f"[cron_health] notification state persist FAIL: {type(e).__name__}: {e}\n")
        return False


def _prev_run_severity() -> Optional[str]:
    """직전 cron_health run 의 severity. jsonl 마지막에서 두 번째 = 직전
    (이번 entry 는 main 에서 _persist_report 가 이미 추가한 상태). 없으면 None.
    """
    path = _alert_history_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        prev = json.loads(lines[-2])
        return prev.get("severity")
    except Exception:
        return None


def _has_critical_signal(report: Dict[str, Any]) -> bool:
    """단발성 FAIL 이라도 즉시 workflow 빨강 으로 격상할 P0 signal.

    기준:
      - findings 에 'fail_triggers' 포함 (daily_analysis alert_thresholds trigger)
      - findings 에 'universe_scan fail' 포함 (인프라 결함)
      - kis_lock_commits_24h == 0 (KIS 토큰 발급 누락, RULE 1 위반 위험)
      - fred_age_h > 24 (매크로 trail 단절)
      - KIS 관련 FAIL ("KIS ABSOLUTE", "≥3회") = RULE 1 P0
      - freshness P0 stale (핵심 노출 데이터 SLA 위반 — 2026-07-06 flip)
    """
    findings = report.get("findings") or []
    for f in findings:
        if not isinstance(f, str):
            continue
        if "fail_triggers" in f:
            return True
        if "universe_scan fail" in f:
            return True
        if "KIS" in f and (f.startswith("🔴 KIS ") or "발급 락 변경" in f or "ABSOLUTE" in f or "≥3회" in f or "토큰 발급" in f):
            return True
        if "freshness P0 stale" in f:
            return True
    kis = report.get("kis_lock_commits_24h")
    if isinstance(kis, int) and kis == 0:
        return True
    fred_age = report.get("fred_age_h")
    if isinstance(fred_age, (int, float)) and fred_age > 24:
        return True
    return False


def _is_repeat_of_escalated_incident(report: Dict[str, Any]) -> bool:
    """같은 장애를 오늘(KST) 이미 텔레그램과 실패 종료로 알렸으면 True.

    새 장애·변경·전송 실패 재시도는 항상 False 다. 날짜가 바뀌면 다시 False 가 되어,
    낫지 않은 장애는 매일 한 번 이상 실패로 남는다. 기록을 못 읽어도 False(실패 유지).
    비 P0 는 첫 회가 exit 0 이므로 이전 기록 2건이 있어야 이미 실패로 알린 것이다.
    """
    if report.get("alert_event") != "unchanged" \
            or report.get("alert_notification_status") != "already_sent":
        return False
    today = str(report.get("checked_at") or "")[:10]
    fingerprint = report.get("alert_incident_fingerprint")
    needed = 1 if _has_critical_signal(report) else 2
    try:
        with open(_alert_history_path(), "r", encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except (OSError, json.JSONDecodeError):
        return False
    if not rows or rows[-1].get("ts_kst") != report.get("checked_at"):
        return False  # 이번 결과가 저장되지 않았다 — 기록을 근거로 조용히 넘기지 않는다.
    repeats = 0
    for row in reversed(rows[:-1]):
        if not today or str(row.get("ts_kst") or "")[:10] != today \
                or row.get("severity") != "FAIL" \
                or row.get("alert_incident_fingerprint") != fingerprint:
            break
        repeats += 1
    return repeats >= needed


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=int, default=24, help="lookback window 시간")
    p.add_argument("--notify", action="store_true", help="텔레그램 push")
    p.add_argument("--always-notify", action="store_true", help="PASS 도 push (default WARNING/FAIL 만)")
    args = p.parse_args()

    report = analyze(hours_window=args.hours)
    lines = _format_summary(report)
    print("\n".join(lines))

    previous_alert = _load_previous_alert_entry()
    alert_plan = _plan_alert(
        report, previous_alert,
        notify_enabled=args.notify,
        always_notify=args.always_notify,
    )
    report["alert_incident_fingerprint"] = alert_plan["incident_fingerprint"]
    report["alert_event"] = alert_plan["event"]
    report["alert_notification_status"] = alert_plan["notification_status"]
    report["alert_recovered_fingerprint"] = alert_plan["recovered_fingerprint"]

    # 2026-05-17 Phase 3 — jsonl persist (텔레그램 push 와 별개, 항상 append)
    _persist_report(report)

    if alert_plan["should_notify"]:
        telegram_lines = (
            _format_recovery_summary(report)
            if alert_plan["event"] == "recovered" else lines
        )
        if alert_plan["event"] != "recovered" and report["severity"] == "PASS":
            telegram_lines = list(telegram_lines)
            telegram_lines[0] = "<b>🚨 cron health — 중요 신호 감지</b>"
            fred_age = report.get("fred_age_h")
            if isinstance(fred_age, (int, float)) and fred_age > 24:
                telegram_lines.append(f"• FRED 상태 기록 경과: {_esc(fred_age)}시간")
        sent = _notify_telegram(telegram_lines)
        _mark_persisted_notification(report, "sent" if sent else "failed")

    # 2026-05-27 Hybrid exit policy (PM 명시 승인, AskUserQuestion):
    #   - PASS/WARNING → exit 0 (기존 그대로)
    #   - FAIL + P0 critical signal → exit 1 즉시 (workflow 빨강 + PM glance)
    #   - FAIL + 직전 run 도 FAIL (consecutive) → exit 1 (지속 결함, 격상)
    #   - FAIL 단발 (직전 PASS/WARNING) → exit 0 + Telegram only (email noise 차단)
    # WHY: 49 fail/일 GH email noise → ~80% 감소 + Telegram 으로 모든 결함 전달 유지.
    # DATA: 5/26 KST 49건 fail email + AUP filter 부담 (대량 동일 발신자).
    # 2026-12-25: 이미 알린 같은 장애의 당일 재확인은 exit 0 + 경고 주석. 매시간 같은
    #   장애로 실패 메일이 나가던 것(12/17~24 183회)만 줄이고, 감지·기록·전환 알림은 그대로다.
    if report["severity"] != "FAIL":
        return 0
    if _is_repeat_of_escalated_incident(report):
        print("::warning title=cron health FAIL 지속::이미 알린 장애가 아직 해소되지 않았습니다. "
              "상세는 위 '발견' 목록과 cron_health.jsonl 을 확인하세요.")
        return 0
    if _has_critical_signal(report):
        sys.stderr.write("[cron_health] P0 critical — exit 1 (workflow 빨강 즉시)\n")
        return 1
    prev = _prev_run_severity()
    if prev == "FAIL":
        sys.stderr.write("[cron_health] consecutive FAIL — exit 1 (지속 결함)\n")
        return 1
    sys.stderr.write("[cron_health] single FAIL — exit 0 (중복 workflow 알림 차단)\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
