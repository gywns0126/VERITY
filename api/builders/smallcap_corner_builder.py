"""KR 소형주 코너 유니버스 빌더 (AlphaNest 병렬 트랙 Phase 0).

방치된 중·소형주 코너 = 애널리스트 0~1명 / 기관 capacity 못 드는 구간 = 우리 홈그라운드 엣지.
메인 funnel(25) · brain 산식 · VAMS 검증 trail 과 **완전 별개** — 새 파일만 만든다(teardown 0).

코너 정의 (투명, 튜닝가능 상수):
  · 시총 MKTCAP_MIN ~ MKTCAP_MAX (300억~3000억) — <300억 dead/shell 차단, >3000억 = 대형(타사 커버) 제외
  · 재무 보유 (debt_ratio non-null) — Brain fact 입력 최소조건
출력: data/smallcap_corner.json — 트랙의 funnel-top. Phase 3 에서 이 리스트를 verity_brain.analyze_all 별도 호출.

입력(read-only):
  · data/krx_mktcap.json          — ticker -> {mktcap, close, shares}
  · data/dart_quarterly_snapshots.jsonl — 종목별 재무 (최신 분기)
  · data/kr_listed.json           — ticker -> {name, market(KS/KQ)}
  · data/disclosure_forensics.json — 공시 forensic 깊이 보유 여부 플래그

LLM 0 (RULE 6). 점수/랭킹 0 — 유니버스 정의일 뿐 (Brain 통과는 Phase 3, 공개 노출은 사실만 RULE 7).
"""
import json
import os
import re
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

from api.utils.dart_period import valid_period_end

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MKTCAP_PATH = os.path.join(_ROOT, "data", "krx_mktcap.json")
FINANCIALS_PATH = os.path.join(_ROOT, "data", "dart_quarterly_snapshots.jsonl")
LISTED_PATH = os.path.join(_ROOT, "data", "kr_listed.json")
FORENSICS_PATH = os.path.join(_ROOT, "data", "disclosure_forensics.json")
OUTPUT_PATH = os.path.join(_ROOT, "data", "smallcap_corner.json")

KST = timezone(timedelta(hours=9))
_EOK = 100_000_000  # 1억

# 코너 밴드 (튜닝가능). 텐배거 핵심은 300~1500억이나 코너 풀은 300~3000억으로 잡는다.
MKTCAP_MIN = 300 * _EOK
MKTCAP_MAX = 3000 * _EOK


def _now_kst() -> datetime:
    return datetime.now(KST)


def _receipt_day(row: dict) -> str:
    receipt = str(row.get("rcept_no") or "")
    if not re.fullmatch(r"[0-9]{14}", receipt):
        return ""
    try:
        return datetime.strptime(receipt[:8], "%Y%m%d").date().isoformat()
    except ValueError:
        return ""


def _latest_filing(versions: list[tuple[dict, str]]) -> dict:
    """Prefer a later comparable DART receipt only when the order is known."""
    first = versions[0][0]
    if len(versions) == 1 or any(not filed for _, filed in versions):
        return first
    scopes = {(r.get("reprt_code"), r.get("fs_div"), r.get("period_start")) for r, _ in versions}
    if len(scopes) != 1:
        return first
    newest = max(filed for _, filed in versions)
    finalists = [r for r, filed in versions if filed == newest]
    values = ("debt_ratio", "net_income", "roa", "gross_margin")
    if len({tuple(r.get(key) for key in values) for r in finalists}) > 1:
        return first
    return finalists[0]


def _read_latest_financials(path: str, as_of: str) -> Dict[str, Dict[str, Any]]:
    """두 공개 필터의 최신 분기 선택. 접수일이 모호하면 기존 관측을 보존."""
    latest: dict[str, tuple[str, list[tuple[dict, str]]]] = {}
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("debt_ratio") is None:  # placeholder 행 skip
                continue
            tk = str(r.get("ticker") or "").strip()
            if not tk:
                continue
            qe = str(r.get("quarter_end") or "")
            if not valid_period_end(qe, as_of=as_of):
                continue
            collected = [str(r.get(key) or "")[:10] for key in ("last_successful_at", "fetched_at")]
            valid_days = [day for day in collected if valid_period_end(day, as_of=as_of)]
            if any(collected) and (not valid_days or qe > min(valid_days)):
                continue
            filed = _receipt_day(r)
            if filed > min(valid_days, default=as_of):
                continue
            version = (r, filed if qe <= filed else "")
            current = latest.get(tk)
            if current is None or qe > current[0]:
                latest[tk] = (qe, [version])
            elif qe == current[0]:
                current[1].append(version)
    return {tk: _latest_filing(versions) for tk, (_, versions) in latest.items()}


def _latest_financials() -> Dict[str, Dict[str, Any]]:
    return _read_latest_financials(FINANCIALS_PATH, _now_kst().date().isoformat())


def _mktcap_of(v: Any) -> Optional[float]:
    if isinstance(v, dict):
        m = v.get("mktcap")
        return float(m) if m is not None else None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def main() -> int:
    if not os.path.exists(MKTCAP_PATH):
        print(f"[smallcap_corner] 입력 부재: {MKTCAP_PATH} — skip")
        return 0
    mkt = (json.load(open(MKTCAP_PATH, encoding="utf-8")).get("map")) or {}
    fin = _latest_financials()
    listed = json.load(open(LISTED_PATH, encoding="utf-8")) if os.path.exists(LISTED_PATH) else {}
    forensic_tickers = set()
    if os.path.exists(FORENSICS_PATH):
        forensic_tickers = {
            str(s.get("ticker")) for s in (json.load(open(FORENSICS_PATH, encoding="utf-8")).get("stocks") or [])
        }

    stocks = []
    for tk, v in mkt.items():
        tk = str(tk)
        mc = _mktcap_of(v)
        if mc is None or not (MKTCAP_MIN <= mc < MKTCAP_MAX):
            continue
        f = fin.get(tk)
        if f is None:  # 재무 floor — Brain fact 입력 최소조건
            continue
        meta = listed.get(tk) or {}
        stocks.append({
            "ticker": tk,
            "name": meta.get("name") or (v.get("name") if isinstance(v, dict) else "") or "",
            "market": meta.get("market") or "",
            "mktcap_eok": round(mc / _EOK),
            "close": (v.get("close") if isinstance(v, dict) else None),
            "financials": {
                "debt_ratio": f.get("debt_ratio"),
                "roa": f.get("roa"),
                "gross_margin": f.get("gross_margin"),
                "net_income": f.get("net_income"),
                "quarter_end": f.get("quarter_end"),
            },
            "has_forensic_depth": tk in forensic_tickers,
        })

    stocks.sort(key=lambda s: s["mktcap_eok"])
    forensic_n = sum(1 for s in stocks if s["has_forensic_depth"])
    out = {
        "_meta": {
            "generated_at": _now_kst().isoformat(),
            "track": "kr_smallcap_corner",
            "band_eok": [MKTCAP_MIN // _EOK, MKTCAP_MAX // _EOK],
            "count": len(stocks),
            "with_forensic_depth": forensic_n,
            "source": "krx_mktcap × dart_quarterly_snapshots × kr_listed × disclosure_forensics",
            "note": "메인 funnel/VAMS 와 별개 병렬 트랙. 유동성(거래대금) enrichment = Phase 1. 점수/Brain = Phase 3.",
        },
        "stocks": stocks,
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"[smallcap_corner] 적재 OK at={out['_meta']['generated_at']} | "
          f"{len(stocks)}종목 (forensic 깊이 {forensic_n}) | band {MKTCAP_MIN // _EOK}~{MKTCAP_MAX // _EOK}억 | out={OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
