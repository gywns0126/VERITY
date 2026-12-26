#!/usr/bin/env python3
"""daily_briefing_builder — 모닝 브리핑 (홈 최상단 카드 단일 채널, PM 2026-07-05).

기존 발행 피드 재조립만 (신규 수집 0 · LLM 0 · 결정론 — RULE 6/7).
전 섹션 = 일어난 사실 + 예정된 사실. "주목/추천/유망" 류 판단 동사 금지.

섹션:
  us_filings   — 밤사이 미국: us_financials_incremental 이 감지·재수집한 10-K/Q 제출 종목
  earnings     — 실적 공시 예상 창(±7일)에 든 종목 (자체계산 어닝 캘린더, KR+US)
  disclosures  — 최근 DART 카탈리스트 공시 (최신 수집일 기준)
  insider      — 최근 7일 내부자 변동 상위 (|증감 주식수| 기준 사실 나열)
  flow         — 최근 거래일 외인·기관 동반 순매수 (추정금액 = 순매수주수×종가, 자체계산 라벨)
  warnings_n   — KRX 시장경보 종목 수

출력: data/daily_briefing.json (채널 중립 구조체 — 후일 발송 렌더러 재사용)
      + data/daily_briefing_history.jsonl append (v1 diff 용)
      + data/briefing_days/ 날짜별 원본 관측과 세션 비교 (기존 과거 본문 합성 없음)
🚨 RULE 4: cron의 명시 경로 commit + publish-data의 공개 허용 목록을 함께 유지한다.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from api.builders.briefing_timeline import US_TZ, record_briefing, record_us_briefing, session_phase, trading_day

KST = timezone(timedelta(hours=9))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

OUT_PATH = os.path.join(_ROOT, "data", "daily_briefing.json")
HIST_PATH = os.path.join(_ROOT, "data", "daily_briefing_history.jsonl")

CATALYST_PATH = os.path.join(_ROOT, "data", "dart_catalyst_alerts.jsonl")
INSIDER_PATH = os.path.join(_ROOT, "data", "insider_trades.json")
WARN_PATH = os.path.join(_ROOT, "data", "market_warnings.json")
FLOW_PATH = os.path.join(_ROOT, "data", "stock_flow_5d.json")
INDEX_PATH = os.path.join(_ROOT, "data", "kr_index_daily.json")
MACRO_PATH = os.path.join(_ROOT, "data", "macro_snapshot.json")
CHART_DIR = os.path.join(_ROOT, "data", "kr_chart_daily")
HOT_PATH = os.path.join(_ROOT, "data", "hot_stock.json")
US_STATE_PATH = os.path.join(_ROOT, "data", "metadata", "us_fin_incremental_state.json")
KR_REPORT_PATH = os.path.join(_ROOT, "data", "stock_report_public.json")
US_REPORT_PATH = os.path.join(_ROOT, "data", "us_stock_report_public.json")

_US_INDICES = (
    ("sp500", "S&P 500"), ("nasdaq", "나스닥"),
    ("dji", "다우"), ("sox", "필라델피아 반도체"),
)


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


# 금융위 시세·지수 공공데이터 = 제4유형(2026-10-28~, 제3자 제공·재배포 금지). 시세 계약 전에는 켜지 않는다.
KR_MARKET_DATA_PUBLIC = False


def _source_day(value: Any, today: datetime) -> str:
    """Validate a supplied US market date; collection time cannot replace it."""
    raw = str(value or "").strip()
    if re.fullmatch(r"\d{8}", raw):
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return ""
    return parsed.isoformat() if parsed <= today.astimezone(US_TZ).date() else ""


def _source_observed_at(value: Any, now: datetime) -> str:
    raw = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None or parsed > now.astimezone(parsed.tzinfo):
        return ""
    return parsed.isoformat()


def _us_market_item(now: datetime) -> Dict[str, Any] | None:
    """Normalize US index observations, which may include a current daily bar."""
    doc = _load(MACRO_PATH, {})
    macro = doc.get("macro") if isinstance(doc, dict) else None
    if not isinstance(macro, dict):
        return None
    values: Dict[str, float] = {}
    index_meta: Dict[str, Dict[str, str]] = {}
    labels: List[str] = []
    supplied_days: List[str] = []
    for key, label in _US_INDICES:
        row = macro.get(key)
        if not isinstance(row, dict) or row.get("status") != "ok":
            continue
        value, change = row.get("value"), row.get("change_pct")
        if (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
                or value <= 0 or not isinstance(change, (int, float)) or isinstance(change, bool)
                or not math.isfinite(change)):
            continue
        observed_at = _source_observed_at(row.get("as_of"), now)
        if not observed_at:
            continue
        raw_day = row.get("data_date")
        data_date = _source_day(raw_day, now) if raw_day not in (None, "") else ""
        if raw_day not in (None, "") and not data_date:
            continue
        source = str(row.get("source") or "").strip().lower()
        if source not in {"fred", "yfinance"}:
            continue
        # Legacy *_close keys carry the supplied index value, not proof of a final close.
        values[f"{key}_close"] = value
        values[f"{key}_pct"] = change
        meta = {"source": source, "as_of": observed_at, "collected_at": observed_at}
        if data_date:
            meta["data_date"] = data_date
            supplied_days.append(data_date)
        index_meta[key] = meta
        labels.append(f"{label} {change:+.2f}%")
    if not labels:
        return None
    item: Dict[str, Any] = {"name": "미국 지수", "country": "US", "text": " · ".join(labels),
                            "values": values, "index_meta": index_meta}
    # A shared supplied data date is independent of the observation's session phase.
    if len(supplied_days) == len(index_meta) and len(set(supplied_days)) == 1:
        item["as_of"] = supplied_days[0]
    return item


def _names() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in (KR_REPORT_PATH, US_REPORT_PATH):
        doc = _load(p, {})
        arr = doc.get("stocks") or []
        rows = arr if isinstance(arr, list) else list(arr.values())
        for s in rows:
            tk = str(s.get("ticker") or "")
            if tk:
                out[tk] = str(s.get("name_ko") or s.get("name") or tk)
    return out


def _sec_us_filings(names: Dict[str, str]) -> Dict[str, Any]:
    st = _load(US_STATE_PATH, {})
    tks = [str(t) for t in (st.get("last_run_tickers") or [])][:8]
    return {
        "title": "밤사이 미국 공시",
        "items": [{"ticker": t, "country": "US", "name": names.get(t, t), "text": "10-K/Q 재무 공시 제출 → 재무 반영 완료"} for t in tks],
        "as_of": st.get("last_processed") or "",
        "note": f"SEC EDGAR 일일 인덱스 감지분 (기준 {st.get('last_processed') or '—'})",
    }


def _sec_earnings(names: Dict[str, str], today: datetime) -> Dict[str, Any]:
    lo = today.strftime("%Y-%m-%d")
    hi = (today + timedelta(days=7)).strftime("%Y-%m-%d")
    items: List[Dict[str, Any]] = []
    for p in (KR_REPORT_PATH, US_REPORT_PATH):
        doc = _load(p, {})
        arr = doc.get("stocks") or []
        rows = arr if isinstance(arr, list) else list(arr.values())
        for s in rows:
            for c in (s.get("calendar") or []):
                d = str(c.get("date") or "")
                if c.get("kind") == "실적" and lo <= d <= hi:
                    items.append({"ticker": str(s.get("ticker") or ""), "name": names.get(str(s.get("ticker") or ""), s.get("name")), "date": d,
                                  "country": "US" if p == US_REPORT_PATH else "KR"})
                    break
    items.sort(key=lambda x: x["date"])
    return {
        "title": "이번 주 실적 공시 예상",
        "items": items[:10],
        "note": "과거 제출 패턴 자체계산 ±7일 창 · 확정 공시 시 갱신",
    }


def _sec_disclosures() -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    try:
        with open(CATALYST_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        rows.append(row)
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    # Preserve the source title and receipt identity. A DART category is not an event title.
    valid = []
    for row in rows:
        if not re.fullmatch(r"\d{6}", str(row.get("ticker") or "")):
            continue
        if not re.fullmatch(r"\d{14}", str(row.get("rcept_no") or "")):
            continue
        day = str(row.get("rcept_dt") or "")
        try:
            parsed = datetime.strptime(day, "%Y%m%d")
            if parsed.strftime("%Y%m%d") != day:
                continue
        except ValueError:
            continue
        valid.append(row)
    if not valid:
        return {"title": "최근 주요 공시", "items": [], "note": "DART 접수 기준"}
    last_dt = max(str(r["rcept_dt"]) for r in valid)
    day = sorted((r for r in valid if str(r["rcept_dt"]) == last_dt),
                 key=lambda r: str(r["rcept_no"]), reverse=True)
    items = []
    seen = set()
    for r in day:
        key = str(r["rcept_no"])
        if key in seen:
            continue
        seen.add(key)
        items.append({
            "ticker": str(r["ticker"]),
            "name": str(r.get("name") or ""),
            "text": str(r.get("report_nm") or "").strip() or "공시 제목 미제공",
            "title": str(r.get("report_nm") or "").strip(),
            "label": str(r.get("pblntf_label") or ""),
            "date": f"{last_dt[:4]}-{last_dt[4:6]}-{last_dt[6:]}",
            "is_correction": bool(r.get("is_correction")),
            "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + key,
        })
        if len(items) >= 8:
            break
    d = f"{last_dt[:4]}.{last_dt[4:6]}.{last_dt[6:]}" if len(last_dt) == 8 else last_dt
    return {"title": "최근 주요 공시", "items": items, "note": f"DART 접수 {d} 기준 · 수집 공시 중 최근 접수일 · 영향 판단 아님"}


def _sec_insider(names: Dict[str, str], today: datetime) -> Dict[str, Any]:
    doc = _load(INSIDER_PATH, {})
    lo = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    rows: List[Dict[str, Any]] = []
    for s in (doc.get("stocks") or []):
        for t in (s.get("trades") or []):
            d = str(t.get("date") or "")
            ch = t.get("change")
            if d >= lo and isinstance(ch, (int, float)) and ch:
                rows.append({"ticker": str(s.get("ticker") or ""), "name": str(s.get("name") or ""),
                             "person": str(t.get("person") or ""), "change": ch, "date": d})
    rows.sort(key=lambda x: abs(x["change"]), reverse=True)
    items = []
    for r in rows[:6]:
        side = "매수" if r["change"] > 0 else "매도"
        items.append({"ticker": r["ticker"], "name": r["name"],
                      "as_of": r["date"], "values": {"shares_change": r["change"]},
                      "text": f"{r['person']} · {abs(r['change']):,.0f}주 {side} ({r['date'][5:]})"})
    return {"title": "최근 7일 내부자 변동", "items": items, "note": "DART 임원·주요주주 보고 사실 · 증감 주식수 기준"}


def _sec_flow(names: Dict[str, str]) -> Dict[str, Any]:
    doc = _load(FLOW_PATH, {})
    flows = doc.get("flows") or {}
    latest = ""
    for _tk, arr in flows.items():
        if isinstance(arr, list) and arr:
            d = str(arr[-1].get("date") or "")
            if d > latest:
                latest = d
    rows: List[Dict[str, Any]] = []
    for tk, arr in flows.items():
        if not (isinstance(arr, list) and arr):
            continue
        r = arr[-1]
        if str(r.get("date") or "") != latest:
            continue
        fn, inn, close = r.get("foreign_net"), r.get("inst_net"), r.get("close")
        if not all(isinstance(v, (int, float)) for v in (fn, inn, close)):
            continue
        if fn > 0 and inn > 0:  # 동반 순매수 (사실 필터)
            rows.append({"ticker": str(tk), "amt": (fn + inn) * close})
    rows.sort(key=lambda x: x["amt"], reverse=True)
    items = [{"ticker": r["ticker"], "name": names.get(r["ticker"], r["ticker"]),
              "values": {"estimated_net_krw": r["amt"]},
              "text": f"외인·기관 동반 순매수 · 추정 {r['amt'] / 1e8:,.0f}억원"} for r in rows[:5]]
    d = f"{latest[5:]}" if latest else "—"
    return {"title": "외인·기관 동반 순매수", "items": items, "as_of": latest,
            "note": f"거래일 {d} · 추정금액 = 순매수주수×종가 (자체계산)"}


def _sec_market_recap(names: Dict[str, str], now: datetime | None = None) -> Dict[str, Any]:
    """전 거래일 시장 분해 — 지수·종목/섹터 breadth + 급등락×같은날 공시 병기 (PM 2026-07-11 v2).

    전부 사실: 지수/섹터 등락(금융위 지수시세정보) · 전 종목 등락 개수(금융위 주식시세) ·
    같은 날 DART 공시 병기. 흐름 한 줄 = breadth 개수 조건 템플릿 (LLM 0, 결정론).
    🚨 인과 단어 금지 — "때문/영향/재료" 없이 병렬 사실만. 인과 조립 = 독자.
    병기 우선순위 = 공시 유형 사전 고정 (I 공급·수주 > B 주요사항 > C 발행 > D 지분) —
    지분공시만 있는 날은 1행 상한 (도배 방지, 사전 고정 규칙 = 편집 판단 0).
    """
    now = now or datetime.now(KST)
    us_item = _us_market_item(now)
    if not KR_MARKET_DATA_PUBLIC:
        return {"title": "직전 거래일 시장", "items": [us_item] if us_item else [],
                "note": "미국 지수 = macro_snapshot 수집값 · 지수별 기준일·수집시각 별도"}
    idx_doc = _load(INDEX_PATH, {})
    indices = idx_doc.get("indices") or {}
    anchor = str((idx_doc.get("_meta") or {}).get("as_of") or "")
    ks = (indices.get("코스피") or {}).get("c") or []
    kq = (indices.get("코스닥") or {}).get("c") or []
    if not (anchor and ks and kq):
        return {"title": "직전 거래일 시장", "items": [us_item] if us_item else [],
                "note": "미국 지수 = macro_snapshot 수집값 · 지수별 기준일·수집시각 별도"}
    ks_chg, kq_chg = ks[-1][2], kq[-1][2]

    # 코스피200 섹터 — 파생 변형(비중상한/TOP/테마) 제외한 순수 섹터만
    _EXCL = ("비중상한", "TOP", "제외", "ESG", "기후", "고배당", "중소형")
    sect = []
    for n, e in indices.items():
        if not n.startswith("코스피 200 ") or any(x in n for x in _EXCL):
            continue
        c = e.get("c") or []
        if c and c[-1][2] is not None:
            sect.append((n.replace("코스피 200 ", ""), c[-1][2]))
    s_up = sorted([x for x in sect if x[1] > 0], key=lambda x: -x[1])
    s_down = sorted([x for x in sect if x[1] < 0], key=lambda x: x[1])

    # 같은 날 공시 map — 유형 우선순위 (I 공급·수주=0 > B=1 > C=2 > D=3), 낮을수록 먼저
    _PRIO = {"I": 0, "B": 1, "C": 2, "D": 3}
    cat: Dict[str, tuple] = {}
    try:
        with open(CATALYST_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(r.get("rcept_dt") or "") != anchor or not r.get("ticker"):
                    continue
                nm = str(r.get("report_nm") or "").strip()
                for pre in ("[기재정정]", "[첨부정정]", "[첨부추가]"):
                    if nm.startswith(pre):
                        nm = nm[len(pre):]
                # 일상 프로그램 발행(ELS/DLS 일괄신고 등) = 사업 사건 아님 — 병기 제외 (결정론 블랙리스트)
                if "일괄신고" in nm or "파생결합증권" in nm:
                    continue
                pr = _PRIO.get(str(r.get("pblntf_ty") or ""), 4)
                tk = str(r["ticker"])
                if tk not in cat or pr < cat[tk][0]:
                    cat[tk] = (pr, nm[:26])
    except OSError:
        pass

    # 전 종목 등락 breadth + 급등락×공시 교집합 — kr_chart_daily 전 청크 1패스
    n_up = n_down = 0
    movers: List[Dict[str, Any]] = []
    try:
        for i in range(40):
            ch = _load(os.path.join(CHART_DIR, f"chunk_{i:02d}.json"), {})
            for tk, ent in (ch.get("stocks") or {}).items():
                c = ent.get("c") or []
                if len(c) < 2 or str(c[-1][0]) != anchor or not c[-2][4]:
                    continue
                chg = (c[-1][4] / c[-2][4] - 1) * 100
                if chg > 0:
                    n_up += 1
                elif chg < 0:
                    n_down += 1
                if tk in cat and abs(chg) >= 3 and c[-1][4] * c[-1][5] >= 3e9:
                    # 등락 3%↑ + 거래대금 30억↑ (표시 노이즈 제외, display 필터)
                    movers.append({"ticker": tk, "name": ent.get("n") or names.get(tk, tk),
                                   "chg": chg, "prio": cat[tk][0], "nm": cat[tk][1]})
    except OSError:
        pass
    n_tot = n_up + n_down

    # 흐름 한 줄 — 종목 breadth 조건 템플릿 (사실 파생 문장, 인과 0)
    headline = ""
    if n_tot >= 100 and ks_chg is not None:
        if ks_chg > 0 and n_down >= n_tot * 2 / 3:
            headline = f"코스피는 올랐지만 {n_tot:,}개 종목 중 {n_down:,}개는 내렸어요"
        elif ks_chg < 0 and n_down >= n_tot * 2 / 3:
            headline = f"{n_tot:,}개 종목 중 {n_down:,}개가 내린 넓은 하락이었어요"
        elif ks_chg > 0 and n_up >= n_tot * 2 / 3:
            headline = f"{n_tot:,}개 종목 중 {n_up:,}개가 오른 넓은 상승이었어요"
        elif ks_chg < 0 and n_up >= n_tot * 2 / 3:
            headline = f"코스피는 내렸지만 {n_tot:,}개 종목 중 {n_up:,}개는 올랐어요"
        else:
            headline = f"종목 상승 {n_up:,} · 하락 {n_down:,} — 방향이 갈린 날이었어요"

    items: List[Dict[str, Any]] = [
        {"name": "지수", "country": "KR", "as_of": anchor,
         "text": f"코스피 {ks_chg:+.2f}% · 코스닥 {kq_chg:+.2f}%",
         "values": {"kospi_pct": ks_chg, "kosdaq_pct": kq_chg,
                    "kospi_close": ks[-1][1], "kosdaq_close": kq[-1][1]}},
    ]
    if us_item:
        items.append(us_item)
    if headline:
        items.append({"name": "흐름", "text": headline})
    if s_down:
        items.append({"name": "내린 쪽", "text": " · ".join(f"{n} {v:+.1f}%" for n, v in s_down[:2])})
    if s_up:
        items.append({"name": "올린 쪽", "text": " · ".join(f"{n} {v:+.1f}%" for n, v in s_up[:2])})
    hot_doc = _load(HOT_PATH, {}) or {}
    hot = hot_doc.get("hot") or {}
    if hot.get("ticker") and str((hot_doc.get("_meta") or {}).get("as_of")) == anchor:
        items.append({"ticker": hot["ticker"], "name": hot.get("name", hot["ticker"]),
                      "text": "거래대금 1위"})

    # 병기 rows — 우선순위(유형) → |등락| 정렬. 지분공시(D)뿐인 날 = 1행 상한 (도배 방지)
    movers.sort(key=lambda x: (x["prio"], -abs(x["chg"])))
    picked = movers[:3]
    if picked and all(m["prio"] >= 3 for m in picked):
        picked = picked[:1]
    for m in picked:
        items.append({"ticker": m["ticker"], "name": m["name"],
                      "text": f"{m['chg']:+.1f}% · 같은 날 공시: {m['nm']}", "mover": True})

    d = f"{anchor[4:6]}/{anchor[6:8]}"
    return {"title": "직전 거래일 시장", "items": items, "as_of": anchor,
            "recap": {"date": d, "kospi": ks_chg, "kosdaq": kq_chg,
                      "kospi_close": ks[-1][1], "kosdaq_close": kq[-1][1], "headline": headline},
            "note": f"기준 {d} · 지수·섹터·등락 = 금융위 공공데이터(전 거래일) · 공시 병기 = 사실, 인과 해석 아님"}


def _session(now: datetime) -> str:
    """Verified scheduled sessions only; unknown calendars remain explicit."""
    local = now.astimezone(KST)
    phase = session_phase(local, trading_day(local.date()))
    return {"pre": "장전", "open": "장중", "post": "장마감", "closed": "휴장", "unknown": "일정 확인 필요"}[phase]


def main() -> int:
    ok = False
    try:
        now = datetime.now(KST)
        names = _names()
        warn_doc = _load(WARN_PATH, {})
        warnings = warn_doc.get("warnings") or {}
        sections = [
            _sec_market_recap(names, now),
            _sec_us_filings(names),
            _sec_earnings(names, now),
            _sec_disclosures(),
            _sec_insider(names, now),
            _sec_flow(names),
        ]
        for category, section in zip(("market_recap", "us_filings", "earnings", "disclosures", "insider", "flow"), sections):
            section["id"] = category
        sections = [s for s in sections if s.get("items")]  # 빈 섹션 숨김 (정직 — 채우기용 잡음 금지)
        out = {
            "date": now.strftime("%Y-%m-%d"),
            "generated_at": now.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
            # 🚨 2026-07-28 상시 갱신 전환 (PM: "모닝 브리핑에서 모닝을 빼고 수시로 체크하는거지").
            #   옛 구조 = publish_at 07:30 고정 + 컴포넌트 embargo → 아침 한 번 읽는 물건.
            #   새 구조 = 하루 여러 번 재조립, 컴포넌트는 받는 즉시 노출. publish_at 은 옛 컴포넌트
            #   호환을 위해 과거 시각(자정)으로 남겨 embargo 가 항상 해제된 상태가 되게 한다.
            "publish_at": now.strftime("%Y-%m-%d") + "T00:00:00+09:00",
            "session": _session(now),
            # 시장 recap 이 어느 날 종가인지 — 금융위 공공데이터는 T+1 이라 오늘 종가가 아니다.
            # 컴포넌트가 이 값으로 "직전 거래일 MM.DD 종가 기준" 을 정확히 찍는다(PM 혼동 지점).
            "recap_as_of": next((s2.get("as_of") for s2 in sections if s2.get("id") == "market_recap"), ""),
            "weekday": ["월", "화", "수", "목", "금", "토", "일"][now.weekday()],
            "warnings_n": len(warnings),
            "sections": sections,
            "disclaimer": "전부 공시·수집 사실과 자체계산 예상 창 · 점수·추천·매매의견 아님",
        }
        # Preserve this actual run before updating the compatibility latest file.
        record_briefing(out)
        record_us_briefing(out, us_tickers={tk for tk in names if not re.fullmatch(r"\d{6}", tk)})
        with open(OUT_PATH, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        # 🚨 2026-08-21 — 등장 티커를 남긴다. 종전엔 date/n_sections/n_items 카운트뿐이라
        #   307일치가 쌓여 있어도 "회원 보유종목과 며칠에 한 번 겹치나" 를 **소급 측정할 수
        #   없었다**. 브리핑 개인화(보유 종목 승격) 가치를 판정할 유일한 근거가 이 목록이다.
        #   실측 참고(8/21) — 종목 항목 41건·고유 KR 30·US 11 / VAMS 11종목 겹침 1 ·
        #   대형주 10 가정 겹침 4. 표본 1일이라 이 값으로 설계를 정하지 않는다.
        #   🚨 이 파일은 **run 마다 append** 된다(하루 여러 행). 분석 시 date 로 dedupe 할 것 —
        #   generated_at 을 함께 남기는 이유가 그것이다(마지막 행 채택).
        _tks = sorted({i["ticker"] for s in sections for i in (s.get("items") or [])
                       if isinstance(i, dict) and i.get("ticker")})
        with open(HIST_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"date": out["date"], "generated_at": out["generated_at"],
                                "n_sections": len(sections),
                                "n_items": sum(len(s["items"]) for s in sections),
                                "n_tickers": len(_tks), "tickers": _tks},
                               ensure_ascii=False) + "\n")
        print(f"[daily_briefing] logged=True · {out['date']} · 섹션 {len(sections)} · "
              f"항목 {sum(len(s['items']) for s in sections)} -> {os.path.relpath(OUT_PATH, _ROOT)}", file=sys.stderr)
        ok = True
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"[daily_briefing] FAILED: {e!r}", file=sys.stderr)
        return 1
    finally:
        if not ok:
            print("[daily_briefing] logged=False", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
