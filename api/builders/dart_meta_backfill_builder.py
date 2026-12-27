"""
DART 1차 메타 백필 builder (2026-05-29 sprint 신설).

목적:
  KOSPI/KOSDAQ 전 종목의 2015-2026 공시 메타데이터 (list.json) 일괄 백필.
  - 출력: data/dart_kr_cache/_meta/{corp_code}.jsonl (corp_code 단위 증분 친화)
  - 진행 status: data/dart_kr_cache/_meta/_progress.json (restart 가능)
  - 분류: report_nm keyword 기반 정기/수시 자체 분류 (response 에 pblntf_ty 없음, 실호출 확인)

design:
  - DartScout._call 재사용 (overlap audit 의무 [[feedback_component_overlap_audit]])
  - 기간 1년 단위 분할 호출 (대형사 multi-page = total_page > 1 시 loop)
  - mapping.json (KOSPI corp_cls=Y / KOSDAQ K) filter
  - quota guard: 15K calls/day (5K 여유, 메모리 권장 [[project_dart_api_2026_constraints]])
  - 점검 시간 (02-06 KST) 회피
  - 3-4월/8월 마감 폭주 윈도우 = quota 50% 축소

🚨 날짜 스윕 (2026-12-27 신설) — 백필이 끝난 회사를 다시 받지 않아 목록이 멈춰 있던 결함 수리.
  실측: 회사별 파일이 2026-05 말~06 초에서 끝남 (월별 2026-05 12,352건 → 06 605건 → 07 110건).
  워크플로는 매일 success 인데 합계는 1,418,561건 그대로였다 (건수 0 + 성공 = 조용한 결손).
  - run_daily_sweep: corp_code 없이 하루 단위(bgn_de=end_de)로 list.json 을 받아 회사별 파일에 덧붙인다.
    회사 수만큼 부르지 않으므로 평시 호출 수가 하루 수십 건이다.
  - corp_cls 로 거르지 않는다. corp_cls 는 조회 시점의 분류라, 뒤에 상장폐지된 회사의 과거 공시가
    빠진다 (살아남은 회사만 남는 결손). 전체를 받아 아는 회사(기존 파일 ∪ mapping)만 남긴다.
  - 워터마크(_progress.json `sweep_watermark` = 끝까지 받은 마지막 날짜)로 이어 받는다.
    어제까지만 받는다 (오늘은 아직 접수 중).
  - rcept_no 로 중복을 막는다 (겹쳐 받아도 안전).
  - 받다가 API 오류가 나면 그날은 워터마크에 넣지 않고 exit 1. 7일 넘는 구간이 0건이어도 exit 1.

학술/실무 정합:
  - PPL Q5 (2026-05-29) = 2단 백필 전략 1차 메타
  - 회사당 연 ~100-120건 추정 → 2,500 × 11년 × ~1.5 call/year = ~41K calls = ~3일 sprint
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from api.collectors.DartScout import _call
from api.collectors.dart_corp_code import load_mapping
from api.config import DATA_DIR, now_kst

META_DIR = os.path.join(DATA_DIR, "dart_kr_cache", "_meta")
PROGRESS_PATH = os.path.join(META_DIR, "_progress.json")

DEFAULT_START_YEAR = 2015  # DART fnlttSinglAcntAll 2015~ 정합
DEFAULT_DAILY_QUOTA = 15000  # 메모리 권장 (5K 여유, DART 20K/일 한도)
PAGE_COUNT = 100  # list.json page_count max

# ── 날짜 스윕 설정 ──
SWEEP_DEFAULT_MAX_CALLS = 8000      # 한 번 실행에서 스윕이 쓸 수 있는 호출 수 (다른 DART 소비자 몫 보존)
# 60분: KST 07:00 시작 → 늦어도 UTC 23시대에 끝난다. 같은 concurrency 그룹(verity-data-write-light)의
# 다음 주자(주말 UTC 00:00 dart_catalyst_backfill · 00:13 weekend_news)를 밀어내지 않기 위한 값이다.
# 밀린 구간(2026-05 말~)을 다 받을 때까지만 이 한도를 쓰고, 그 뒤 평시는 1~3분이다.
SWEEP_DEFAULT_MAX_MINUTES = 60
SWEEP_OVERLAP_DAYS = 2              # 워터마크 앞 이틀은 다시 받는다 (rcept_no 중복 제거라 안전)
SWEEP_FIRST_RUN_LOOKBACK_DAYS = 7   # 워터마크가 없을 때: 백필 시작일(started_at) 7일 전부터
SWEEP_COMMIT_EVERY_DAYS = 10        # 이만큼 받을 때마다 중간 commit (timeout 손실 방지)
SWEEP_EMPTY_WINDOW_DAYS = 7         # 이 일수 이상 받았는데 전체 0건이면 수집 이상으로 본다

# 마감 폭주 윈도우 (KST 월일) — quota 50% 축소
SURGE_WINDOWS: Tuple[Tuple[Tuple[int, int], Tuple[int, int]], ...] = (
    ((3, 25), (4, 5)),   # 사업보고서 마감 직후
    ((8, 10), (8, 20)),  # 반기 마감 직후
)
# 점검 시간 (KST) — 호출 전면 회피
MAINTENANCE_HOUR_START = 2
MAINTENANCE_HOUR_END = 6  # exclusive


def _is_maintenance_window(now: Optional[datetime] = None) -> bool:
    n = now or now_kst()
    return MAINTENANCE_HOUR_START <= n.hour < MAINTENANCE_HOUR_END


def _is_surge_window(now: Optional[datetime] = None) -> bool:
    n = now or now_kst()
    m, d = n.month, n.day
    for (sm, sd), (em, ed) in SURGE_WINDOWS:
        if (m, d) >= (sm, sd) and (m, d) <= (em, ed):
            return True
    return False


def _effective_quota(base: int = DEFAULT_DAILY_QUOTA) -> int:
    return base // 2 if _is_surge_window() else base


def _classify_report_type(report_nm: str) -> str:
    """report_nm keyword 기반 정기/수시 자체 분류.

    정기: 사업보고서 / 반기보고서 / 분기보고서 (DART pblntf_ty A)
    수시: 그 외 모두 (B/C/D + 기타)
    """
    if not report_nm:
        return "unknown"
    for kw in ("사업보고서", "반기보고서", "분기보고서"):
        if kw in report_nm:
            return "정기"
    return "수시"


def _get_kospi_kosdaq_corp_codes() -> List[Tuple[str, str]]:
    """mapping.json 로드 → [(stock_code, corp_code), ...] KOSPI/KOSDAQ 만.

    mapping.json = {stock_code: corp_code} (dart_corp_code.build_mapping).
    stock_code 6자리 (KRX 상장 종목) 정합. 비상장 = mapping 에서 제외됨.
    """
    mapping = load_mapping()
    return sorted(mapping.items())


def _load_progress() -> Dict[str, Any]:
    if not os.path.exists(PROGRESS_PATH):
        return {
            "started_at": now_kst().isoformat(),
            "last_updated": None,
            "corp_codes_done": [],
            "current_corp_code": None,
            "current_year": None,
            "total_calls": 0,
            "total_entries": 0,
            "daily_call_count": 0,
            "daily_call_date": now_kst().date().isoformat(),
        }
    with open(PROGRESS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_progress(state: Dict[str, Any]) -> None:
    os.makedirs(META_DIR, exist_ok=True)
    state["last_updated"] = now_kst().isoformat()
    with open(PROGRESS_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def _reset_daily_count_if_new_day(state: Dict[str, Any]) -> None:
    today = now_kst().date().isoformat()
    if state.get("daily_call_date") != today:
        state["daily_call_count"] = 0
        state["daily_call_date"] = today


def _call_list_one_year(
    corp_code: str,
    year: int,
    state: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], int]:
    """1 corp_code × 1 year list.json 호출 (multi-page loop). Returns (entries, calls_made)."""
    bgn_de = f"{year}0101"
    end_de = f"{year}1231"
    all_entries: List[Dict[str, Any]] = []
    calls_made = 0

    page_no = 1
    while True:
        resp = _call("list.json", {
            "corp_code": corp_code,
            "bgn_de": bgn_de,
            "end_de": end_de,
            "page_no": str(page_no),
            "page_count": str(PAGE_COUNT),
        })
        calls_made += 1
        state["total_calls"] += 1
        state["daily_call_count"] += 1

        status = resp.get("status", "")
        if status == "013":  # 데이터 없음
            break
        if status != "000":
            print(
                f"[meta_backfill] WARN corp_code={corp_code} year={year} "
                f"page={page_no} status={status} msg={resp.get('message', '')[:40]}",
                file=sys.stderr,
            )
            break

        entries = resp.get("list", []) or []
        all_entries.extend(entries)

        total_page = int(resp.get("total_page", 1) or 1)
        if page_no >= total_page:
            break
        page_no += 1
        time.sleep(0.3)  # DartScout._call 자체 0.5s delay + 보수 마진

    return all_entries, calls_made


def _existing_rcept_nos(corp_code: str) -> set:
    """회사 파일에 이미 있는 rcept_no 집합. 파일이 없으면 빈 집합."""
    path = os.path.join(META_DIR, f"{corp_code}.jsonl")
    seen: set = set()
    if not os.path.exists(path):
        return seen
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rno = json.loads(line).get("rcept_no")
            except ValueError:
                continue
            if rno:
                seen.add(rno)
    return seen


def _save_entries_jsonl(corp_code: str, entries: List[Dict[str, Any]],
                        seen_cache: Optional[Dict[str, set]] = None) -> int:
    """corp_code 단위 jsonl append. report_type 자체 분류 추가. Returns: written count.

    2026-12-27: 이미 있는 rcept_no 는 쓰지 않는다. 날짜 스윕과 회사별 백필이 같은 파일에
    쓰게 되어, 겹쳐 받은 공시가 두 번 들어가는 것을 막는다.
    seen_cache 를 주면 회사 파일을 한 실행에서 한 번만 읽는다 (스윕이 같은 회사를 날마다 만난다).
    """
    if not entries:
        return 0
    os.makedirs(META_DIR, exist_ok=True)
    path = os.path.join(META_DIR, f"{corp_code}.jsonl")
    if seen_cache is not None:
        if corp_code not in seen_cache:
            seen_cache[corp_code] = _existing_rcept_nos(corp_code)
        seen = seen_cache[corp_code]
    else:
        seen = _existing_rcept_nos(corp_code)
    written = 0
    with open(path, "a", encoding="utf-8") as f:
        for e in entries:
            rno = e.get("rcept_no")
            if rno and rno in seen:
                continue
            if rno:
                seen.add(rno)
            e["report_type"] = _classify_report_type(e.get("report_nm", ""))
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
            written += 1
    return written


def _git_commit_and_push_incremental(state: Dict[str, Any]) -> None:
    """timeout 회피용 incremental commit + push. fail silent (다음 cycle retry).

    2026-05-30 신설 — 5/29 N=1 run cancelled at 4h timeout 시 산출물 lost 사고 학습.
    매 N ticker 처리 시 호출 → 부분 결과 회수 보장.
    """
    try:
        subprocess.run(["git", "config", "user.name", "AI Stock Bot"], check=False, timeout=5)
        subprocess.run(["git", "config", "user.email", "gywns0126@gmail.com"], check=False, timeout=5)
        # -f: data/.gitignore 가 dart_kr_cache/ 를 통째로 무시한다. -f 없이는 새 회사 파일이 빠진 채
        # _progress.json(워터마크)만 올라가, timeout 시 "받았다고 적혔는데 파일은 없는" 구멍이 생긴다.
        subprocess.run(["git", "add", "-f", "data/dart_kr_cache/_meta/"], check=False, timeout=30)
        r = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False, timeout=10)
        if r.returncode == 0:
            return  # no staged changes
        n_done = len(state.get("corp_codes_done", []))
        n_entries = state.get("total_entries", 0)
        msg = f"📊 dart_meta_backfill incremental — {n_done} ticker / {n_entries} entries"
        subprocess.run(["git", "commit", "-m", msg], check=False, timeout=30)
        subprocess.run(
            ["git", "pull", "--rebase", "--autostash", "-X", "ours", "origin", "main"],
            check=False, timeout=60,
        )
        subprocess.run(["git", "push", "origin", "main"], check=False, timeout=60)
        print(f"[meta_backfill] incremental push: {msg}", file=sys.stderr)
    except Exception as e:
        print(f"[meta_backfill] WARN incremental commit fail: {e}", file=sys.stderr)


def run_backfill(
    max_calls: int = DEFAULT_DAILY_QUOTA,
    start_year: int = DEFAULT_START_YEAR,
    end_year: Optional[int] = None,
    resume: bool = True,
) -> Dict[str, Any]:
    """1차 메타 백필 main loop. max_calls = 이번 실행 quota (default 15K).

    Returns: 최종 진행 status dict.
    """
    if _is_maintenance_window():
        print("[meta_backfill] 점검 시간 (02-06 KST) — 호출 skip, 즉시 종료", file=sys.stderr)
        return {"skipped": "maintenance_window"}

    end_year = end_year or now_kst().year
    state = _load_progress() if resume else {
        "started_at": now_kst().isoformat(),
        "last_updated": None,
        "corp_codes_done": [],
        "current_corp_code": None,
        "current_year": None,
        "total_calls": 0,
        "total_entries": 0,
        "daily_call_count": 0,
        "daily_call_date": now_kst().date().isoformat(),
    }
    _reset_daily_count_if_new_day(state)

    effective_quota = min(max_calls, _effective_quota())
    print(f"[meta_backfill] start — quota={effective_quota} (surge={_is_surge_window()}) "
          f"daily_used={state['daily_call_count']}", file=sys.stderr)

    corp_codes = _get_kospi_kosdaq_corp_codes()
    done_set = set(state.get("corp_codes_done", []))

    tickers_processed_this_run = 0

    for stock_code, corp_code in corp_codes:
        if corp_code in done_set:
            continue

        state["current_corp_code"] = corp_code

        # resume: current_year 부터 시작
        resume_year = (
            state.get("current_year") if state.get("current_corp_code") == corp_code
            else start_year
        )
        resume_year = max(resume_year or start_year, start_year)

        corp_entries_total = 0
        finished_corp = True

        for year in range(resume_year, end_year + 1):
            if state["daily_call_count"] >= effective_quota:
                print(f"[meta_backfill] daily quota 도달 ({effective_quota}). "
                      f"corp_code={corp_code} year={year} 에서 중단. resume 가능.",
                      file=sys.stderr)
                state["current_year"] = year
                finished_corp = False
                _save_progress(state)
                _git_commit_and_push_incremental(state)
                return state

            entries, calls = _call_list_one_year(corp_code, year, state)
            written = _save_entries_jsonl(corp_code, entries)
            state["total_entries"] += written
            corp_entries_total += written

            if year % 4 == 0:  # 4년마다 progress flush
                _save_progress(state)

        if finished_corp:
            done_set.add(corp_code)
            state["corp_codes_done"] = sorted(done_set)
            state["current_year"] = None
            tickers_processed_this_run += 1

            if tickers_processed_this_run % 50 == 0:
                _git_commit_and_push_incremental(state)
            if tickers_processed_this_run % 10 == 0:
                _save_progress(state)
                print(f"[meta_backfill] progress — {len(done_set)} / {len(corp_codes)} "
                      f"({100 * len(done_set) / len(corp_codes):.1f}%) "
                      f"calls={state['total_calls']} entries={state['total_entries']}",
                      file=sys.stderr)

    _save_progress(state)
    _git_commit_and_push_incremental(state)
    print(f"[meta_backfill] complete — {len(done_set)} corp_codes / "
          f"{state['total_calls']} calls / {state['total_entries']} entries",
          file=sys.stderr)
    return state


# ── 날짜 스윕 ────────────────────────────────────────────────────────────────
def _call_list_one_day(day: date, state: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int, Optional[str]]:
    """하루치 list.json (corp_code 없음, 전 분류). Returns (rows, calls_made, failure).

    failure 가 None 이 아니면 그날은 끝까지 받지 못한 것이다 — 호출자는 워터마크에 넣지 않는다.
    """
    de = day.strftime("%Y%m%d")
    rows_all: List[Dict[str, Any]] = []
    calls = 0
    page_no = 1
    total_page: Optional[int] = None
    while True:
        try:
            resp = _call("list.json", {
                "bgn_de": de,
                "end_de": de,
                "page_no": str(page_no),
                "page_count": str(PAGE_COUNT),
            })
        except Exception as e:  # raise_for_status 등 — 키·URL 은 로그에 남기지 않는다
            return rows_all, calls + 1, f"request_exception:{e.__class__.__name__}"
        calls += 1
        state["total_calls"] = state.get("total_calls", 0) + 1
        state["daily_call_count"] = state.get("daily_call_count", 0) + 1

        status = resp.get("status", "") if isinstance(resp, dict) else ""
        if status == "013":
            if page_no == 1:
                return [], calls, None      # 그날 공시 없음 (주말·휴일)
            return rows_all, calls, "empty_page_mid_pagination"
        if status != "000":
            return rows_all, calls, f"api_{status or 'unknown'}"
        rows = resp.get("list")
        try:
            tp = int(resp.get("total_page"))
        except (TypeError, ValueError):
            return rows_all, calls, "invalid_total_page"
        if not isinstance(rows, list) or not rows or tp < page_no or (total_page is not None and tp != total_page):
            return rows_all, calls, "invalid_pagination_or_rows"
        total_page = tp
        rows_all.extend(r for r in rows if isinstance(r, dict))
        if page_no >= total_page:
            return rows_all, calls, None
        page_no += 1


def _known_corp_codes() -> set:
    """남길 회사 = 이미 파일이 있는 회사 ∪ mapping.json 의 회사."""
    known = {c for _, c in _get_kospi_kosdaq_corp_codes()}
    if os.path.isdir(META_DIR):
        for name in os.listdir(META_DIR):
            if name.endswith(".jsonl"):
                known.add(name[:-len(".jsonl")])
    return known


def _sweep_start(state: Dict[str, Any], last_full: date) -> date:
    wm = state.get("sweep_watermark")
    if wm:
        return datetime.strptime(wm, "%Y%m%d").date() - timedelta(days=SWEEP_OVERLAP_DAYS - 1)
    try:
        started = datetime.fromisoformat(state.get("started_at") or "").date()
    except ValueError:
        started = last_full
    return started - timedelta(days=SWEEP_FIRST_RUN_LOOKBACK_DAYS)


def run_daily_sweep(
    state: Dict[str, Any],
    max_calls: int = SWEEP_DEFAULT_MAX_CALLS,
    max_minutes: int = SWEEP_DEFAULT_MAX_MINUTES,
    sweep_from: Optional[str] = None,
    quota: Optional[int] = None,
) -> Dict[str, Any]:
    """워터마크 다음 날부터 어제까지 하루씩 받아 회사별 파일에 덧붙인다.

    Returns: {"status": "ok" | "partial" | "failed", ...}. failed 면 main 이 exit 1.
      ok      = 어제까지 다 받음
      partial = 호출 한도·시간 한도로 멈춤 (다음 실행이 이어 받는다 — 실패 아님)
      failed  = API 오류 또는 7일 넘는 구간 0건
    """
    quota = _effective_quota() if quota is None else quota
    today = now_kst().date()
    last_full = today - timedelta(days=1)
    if sweep_from:
        # 수동 재수집: 워터마크를 그 전날로 되돌린다 (중간에 멈춰도 이어 받게).
        state["sweep_watermark"] = (
            datetime.strptime(sweep_from, "%Y%m%d").date() - timedelta(days=1)
        ).strftime("%Y%m%d")
        day = datetime.strptime(sweep_from, "%Y%m%d").date()
    else:
        day = _sweep_start(state, last_full)

    out: Dict[str, Any] = {"status": "ok", "from": day.strftime("%Y%m%d"), "days_swept": 0,
                           "calls": 0, "raw_rows": 0, "kept_rows": 0, "written": 0,
                           "failure": None, "stopped_by": None}
    known = _known_corp_codes()
    seen_cache: Dict[str, set] = {}
    t0 = time.monotonic()
    since_commit = 0

    while day <= last_full:
        if out["calls"] >= max_calls or state.get("daily_call_count", 0) >= quota:
            out.update(status="partial", stopped_by="call_budget")
            break
        if (time.monotonic() - t0) / 60.0 >= max_minutes:
            out.update(status="partial", stopped_by="time_budget")
            break

        rows, calls, failure = _call_list_one_day(day, state)
        out["calls"] += calls
        if failure:
            out.update(status="failed", failure=f"{day.strftime('%Y%m%d')}:{failure}")
            print(f"[meta_sweep] FAIL day={day} {failure} — 이 날짜는 워터마크에 넣지 않는다",
                  file=sys.stderr)
            break

        by_corp: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            cc = str(r.get("corp_code") or "").strip()
            if cc and cc in known:
                by_corp.setdefault(cc, []).append(r)
        written = 0
        for cc, items in by_corp.items():
            written += _save_entries_jsonl(cc, items, seen_cache)
        out["raw_rows"] += len(rows)
        out["kept_rows"] += sum(len(v) for v in by_corp.values())
        out["written"] += written
        out["days_swept"] += 1
        state["total_entries"] = state.get("total_entries", 0) + written

        de = day.strftime("%Y%m%d")
        if de > (state.get("sweep_watermark") or ""):
            state["sweep_watermark"] = de
        since_commit += 1
        if since_commit >= SWEEP_COMMIT_EVERY_DAYS:
            _save_progress(state)
            _git_commit_and_push_incremental(state)
            since_commit = 0
        day += timedelta(days=1)

    if out["status"] != "failed" and out["days_swept"] >= SWEEP_EMPTY_WINDOW_DAYS and out["raw_rows"] == 0:
        out.update(status="failed", failure="empty_window")

    wm = state.get("sweep_watermark")
    out["watermark"] = wm
    out["lag_days"] = (last_full - datetime.strptime(wm, "%Y%m%d").date()).days if wm else None
    out["as_of"] = now_kst().isoformat(timespec="seconds")
    state["sweep_last_run"] = out
    _save_progress(state)
    _git_commit_and_push_incremental(state)
    print(f"[meta_sweep] {out['status']} — from={out['from']} days={out['days_swept']} calls={out['calls']} "
          f"raw={out['raw_rows']} kept={out['kept_rows']} written={out['written']} "
          f"watermark={wm} lag_days={out['lag_days']} stopped_by={out['stopped_by']} "
          f"failure={out['failure']}", file=sys.stderr)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="DART 1차 메타 백필 (KOSPI/KOSDAQ 2015-current)")
    parser.add_argument("--max-calls", type=int, default=DEFAULT_DAILY_QUOTA,
                        help=f"이번 실행 호출 한도 (default {DEFAULT_DAILY_QUOTA})")
    parser.add_argument("--start-year", type=int, default=DEFAULT_START_YEAR,
                        help=f"백필 시작 연도 (default {DEFAULT_START_YEAR})")
    parser.add_argument("--end-year", type=int, default=None,
                        help="백필 종료 연도 (default = current year)")
    parser.add_argument("--no-resume", action="store_true",
                        help="진행 status 무시하고 처음부터 (testing 용)")
    parser.add_argument("--no-sweep", action="store_true", help="날짜 스윕 생략 (회사별 백필만)")
    parser.add_argument("--sweep-max-calls", type=int, default=SWEEP_DEFAULT_MAX_CALLS,
                        help=f"스윕 호출 한도 (default {SWEEP_DEFAULT_MAX_CALLS})")
    parser.add_argument("--sweep-max-minutes", type=int, default=SWEEP_DEFAULT_MAX_MINUTES,
                        help=f"스윕 시간 한도, 분 (default {SWEEP_DEFAULT_MAX_MINUTES})")
    parser.add_argument("--sweep-from", type=str, default=None,
                        help="YYYYMMDD — 이 날짜부터 다시 받는다 (워터마크를 그 전날로 되돌림)")
    args = parser.parse_args()

    result = run_backfill(
        max_calls=args.max_calls,
        start_year=args.start_year,
        end_year=args.end_year,
        resume=not args.no_resume,
    )
    sweep: Optional[Dict[str, Any]] = None
    if not args.no_sweep and "skipped" not in result:
        sweep = run_daily_sweep(
            result,
            max_calls=args.sweep_max_calls,
            max_minutes=args.sweep_max_minutes,
            sweep_from=args.sweep_from,
            quota=min(args.max_calls, _effective_quota()),
        )
    print(json.dumps({
        "total_calls": result.get("total_calls"),
        "total_entries": result.get("total_entries"),
        "corp_codes_done": len(result.get("corp_codes_done", [])),
        "current_corp_code": result.get("current_corp_code"),
        "current_year": result.get("current_year"),
        "sweep": sweep,
    }, ensure_ascii=False, indent=2))
    if sweep and sweep["status"] == "failed":
        # 건수 0 + 성공 으로 끝나던 결함의 반대편 가드 — 못 받았으면 빨갛게 끝낸다.
        print(f"::error::dart_meta 날짜 스윕 실패 — {sweep['failure']}", file=sys.stderr)
        sys.exit(1)
    if sweep and sweep["status"] == "partial":
        print(f"::warning::dart_meta 날짜 스윕 미완 — {sweep['stopped_by']}, "
              f"워터마크 {sweep['watermark']} (밀린 날 {sweep['lag_days']}일). 다음 실행이 이어 받는다",
              file=sys.stderr)


if __name__ == "__main__":
    main()
