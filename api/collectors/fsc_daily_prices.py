# -*- coding: utf-8 -*-
"""FscDailyPrices — 금융위원회_주식시세정보 (공공데이터포털 1160100) 일봉 수집.

🚨 시세 재배포 컴플라이언스 (2026-09-17 재확인):
  KRX/KIS raw 시세 = 개인 비사업자 제3자 재배포 불가 → 공개 차트 발행 중단(2026-07-02).
  본 collector 의 source = 금융위 공공데이터 (data.go.kr/data/15094808) —
  2026-07-04의 "이용허락범위 제한 없음" 확인은 현재 이용 권한의 근거가 아니다.
  https://www.data.go.kr/data/15094808/openapi.do (수정일 2026-09-07)는
  공공누리 4유형 및 상업 여부와 무관한 제3자 무단 제공·재배포 금지를 명시한다.
  신규 공개 활용은 별도 권한 확인 전 보류. 기존 소비처 권한도 재확인 필요.
  이 주석 정정은 기존 수집·발행 중단이나 별도 계약 유무의 확인을 뜻하지 않는다.
  · T+1 영업일 지연 (전일 종가까지, 익영업일 13시 이후 갱신) — 당일/실시간 없음.
  · 공개 라벨 의무: "일봉 · 전일까지 · 금융위 공공데이터 (T+1)". 실시간 = 네이버 link-out.
  · 4-카테고리 실호출 검증 완료 (KOSPI 대형/KOSDAQ/우선주/일자별 벌크 2,873종목).
  상세 = docs/MIGRATION_KRX_QUOTE_REDISTRIBUTION_2026_07.md.

산출 = data/kr_chart_daily/chunk_00..39.json (+ meta.json) + data/kr_close_latest.json.
  · 청크 = int(단축코드, 36) % 40 — 코드에 'K' 포함 우선주 변형 대응 (base36).
    프론트(PublicLiveChart)도 동일 산식: parseInt(code, 36) % 40. 양측 검증 완료.
  · 종목당 최근 KEEP_DAYS(250) 거래일, 캔들 = [basDt, 시, 고, 저, 종, 거래량] 오름차순.
  · publish-data action 이 kr_chart_daily/ 디렉토리째 VERITY-data + Blob dual-write.
  · kr_close_latest.json = 전 종목 최신 종가 평면 맵(청크 파생, ~50KB). 소비 = PublicHoldingsTab
    평가손익. 청크는 종목당 250봉이라 보유목록이 통째 받기엔 무겁다(1청크 ~780KB).

키 = PUBLIC_DATA_API_KEY (data.go.kr 일반 인증키, 기존 관세청/공정위 collector 와 공용).
  serviceKey 는 직접 quote (미인코딩 원본 재인코딩 깨짐 — ftc_group_equity 패턴).
트래픽 = daily 2콜 (최신일 발견 1 + 벌크 1) / backfill ~5-600콜 1회. 한도 10,000/일 여유.

사용 (🚨 파일 직접 실행 — `-m` 은 collectors/__init__ 이 dotenv 를 당겨 pip 필요):
  python api/collectors/fsc_daily_prices.py --mode daily      # cron (평일 14:23 KST)
  python api/collectors/fsc_daily_prices.py --mode backfill   # 최초 1회 (250거래일)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

# 2026-12-07 이후 구 주소(/service/…, 접미사 없음)는 폐기 응답(코드 12)이다. V3 = 같은 필드·같은 키.
BASE_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetStockSecuritiesInfoService_V3/getStockPriceInfo_V3"
)
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
OUT_DIR = os.path.join(_REPO_ROOT, "data", "kr_chart_daily")
HOT_PATH = os.path.join(_REPO_ROOT, "data", "hot_stock.json")
CLOSE_LATEST_PATH = os.path.join(_REPO_ROOT, "data", "kr_close_latest.json")
N_CHUNKS = 40

# 거래대금 상위 = "그날 핫한 종목" 후보. ETF/ETN 제외(개별 종목만) — mrktCtg 에 ETF 플래그 없어 발행사 prefix 로 배제.
_ETF_PREFIXES = ("KODEX", "TIGER", "KBSTAR", "ARIRANG", "ACE", "SOL", "PLUS", "HANARO",
                 "KOSEF", "TIMEFOLIO", "RISE", "WOORI", "히어로즈", "마이다스", "파워",
                 "1Q", "BNK", "FOCUS", "KCGI", "TREX", "KIWOOM")
KEEP_DAYS = 250          # ~1년 거래일 (52주 고저 계산 가능)
_BULK_ROWS = 5000        # 전 종목 ~2,900 → 1콜 (실측 2026-07-04: 2,873건 0.3s)
_REQ_TIMEOUT = 60
# GH 러너 → apis.data.go.kr 은 간헐적으로 ConnectTimeout (거부·403 아님 = 방화벽 드롭).
# 실측 2026-08-03~08-07: 최근 30 run 중 7 실패, 전부 `<urlopen error timed out>`.
# 한국 IP(개발 맥)는 같은 시각 0.9초 정상 → 러너 IP 추첨 의존. 연결 계층만 재시도한다.
# 국민연금 수집기(nps_employment)와 같은 뿌리 — 같은 게이트웨이(apis.data.go.kr).
_NET_RETRIES = 3
_NET_BACKOFF = (5, 20)   # 초 — 1차 실패 후 5s, 2차 후 20s (총 대기 ≤ 25s, 슬롯 10분 안)
_KST = timezone(timedelta(hours=9))


def _api_key() -> str:
    key = (os.environ.get("PUBLIC_DATA_API_KEY") or "").strip()
    if not key:
        # 로컬 실행 fallback — .env 직접 파싱 (workflow 는 secrets env 주입)
        env_path = os.path.join(_REPO_ROOT, ".env")
        if os.path.exists(env_path):
            for line in open(env_path, encoding="utf-8"):
                if line.startswith("PUBLIC_DATA_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    return key


def _gateway_reason(error: urllib.error.HTTPError) -> str:
    """오류 본문에서 고정 필드(코드·메시지)만 뽑는다. 본문 전체·URL(인증키 포함)은 남기지 않는다."""
    try:
        doc = json.loads(error.read(4096).decode("utf-8", "replace"))
        header = doc["OpenAPI_ServiceResponse"]["cmmMsgHeader"]
        return f"{header.get('returnReasonCode')} {header.get('errMsg')}"
    except Exception:  # 본문 형식이 달라도 HTTP 코드는 호출부가 남긴다
        return "사유 미상"


def _call(params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """단일 호출 → response.body dict. 게이트웨이/키 에러 = 로깅 후 None."""
    key = _api_key()
    if not key:
        print("[fsc_daily_prices] PUBLIC_DATA_API_KEY 없음", file=sys.stderr)
        return None
    qs = "serviceKey=" + urllib.parse.quote(key, safe="") + "&resultType=json"
    for k, v in params.items():
        qs += f"&{urllib.parse.quote(str(k))}={urllib.parse.quote(str(v))}"
    url = f"{BASE_URL}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    body = None
    for attempt in range(_NET_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=_REQ_TIMEOUT) as r:
                body = r.read().decode("utf-8", "replace")
            break
        except urllib.error.HTTPError as e:
            # 게이트웨이가 준 사유(폐기·미신청·한도)를 남긴다 — 상태 코드만으로는 구분되지 않는다.
            reason = _gateway_reason(e)
            if e.code < 500 or attempt == _NET_RETRIES - 1:
                print(f"[fsc_daily_prices] 호출 거부 {params}: HTTP {e.code} {reason}", file=sys.stderr)
                return None
            time.sleep(_NET_BACKOFF[min(attempt, len(_NET_BACKOFF) - 1)])
        except Exception as e:  # 연결 계층만 재시도 — 응답 에러는 아래에서 별도 처리
            if attempt < _NET_RETRIES - 1:
                delay = _NET_BACKOFF[min(attempt, len(_NET_BACKOFF) - 1)]
                print(f"[fsc_daily_prices] 연결 실패 {attempt + 1}/{_NET_RETRIES} ({e}) "
                      f"— {delay}s 후 재시도", file=sys.stderr)
                time.sleep(delay)
                continue
            print(f"[fsc_daily_prices] 호출 실패 {params}: {e}", file=sys.stderr)
            return None
    try:
        doc = json.loads(body or "")
        header = (doc.get("response") or {}).get("header") or {}
        if header.get("resultCode") != "00":
            print(f"[fsc_daily_prices] API 에러 {header}", file=sys.stderr)
            return None
        return (doc.get("response") or {}).get("body") or {}
    except Exception as e:  # 게이트웨이 XML 봉투(키/쿼터) 포함 — JSON 파싱 실패로 수렴
        print(f"[fsc_daily_prices] 응답 파싱 실패 {params}: {e}", file=sys.stderr)
        return None


def fetch_day(bas_dt: str) -> Optional[List[Dict[str, Any]]]:
    """1 거래일 전 종목 시세. 휴장일 = 빈 리스트, **호출 실패 = None**.

    🚨 둘을 구분해야 한다 (2026-08-09). 갭 채움 루프가 빈 리스트를 "휴장일" 로 보고
    건너뛰는데, 호출 실패도 빈 리스트면 그날을 조용히 건너뛴 채 as_of 가 latest 로
    올라간다 = 영구 구멍인데 신선도 보드에는 "신선" 으로 보인다.
    """
    body = _call({"numOfRows": _BULK_ROWS, "pageNo": 1, "basDt": bas_dt})
    if body is None:  # 연결·키·파싱 실패 — 휴장일 아님
        return None
    items = (body.get("items") or {}).get("item") or []
    total = int(body.get("totalCount") or 0)
    # 페이지 초과 방어 — 상장 종목 폭증 시 paginate (현 2,873 << 5,000)
    page = 2
    while len(items) < total and page <= 3:
        more = _call({"numOfRows": _BULK_ROWS, "pageNo": page, "basDt": bas_dt})
        extra = ((more or {}).get("items") or {}).get("item") or []
        if not extra:
            break
        items.extend(extra)
        page += 1
    return items


_MAX_GAP_DAYS = 30  # 갭 채움 상한 (하루 1콜). 2026-12 주소 폐기로 14거래일이 비어 10→30


def _candidate_days(cur: str, latest: str, max_days: int = _MAX_GAP_DAYS) -> List[str]:
    """`cur` 다음 날부터 `latest` 까지 후보 거래일 (주말 제외, 오름차순).

    공휴일 표는 들지 않는다 — 휴장일은 API 가 빈 리스트를 주므로 호출부가 skip 한다.
    `cur` 가 비었으면(최초 수집) latest 하루만. 이력 확보는 `--mode backfill` 담당.
    상한 초과 시 최근 `max_days` 만 남긴다(버린 구간은 호출부가 로그로 신고).
    순수 함수 — 단위 테스트 대상.
    """
    if not latest:
        return []
    if not cur or cur >= latest:
        return [latest]
    try:
        d = datetime.strptime(cur, "%Y%m%d") + timedelta(days=1)
        end = datetime.strptime(latest, "%Y%m%d")
    except ValueError:  # as_of 형식 파손 = 갭 계산 포기, 최신 하루만
        return [latest]
    out: List[str] = []
    while d <= end:
        if d.weekday() < 5:  # 토·일 제외 (API 빈 응답 낭비 차단)
            out.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    if len(out) > max_days:
        out = out[-max_days:]
    return out or [latest]


def latest_available_date() -> Optional[str]:
    """API 가 보유한 최신 거래일 (삼성전자 최신 1행 — 응답 basDt 내림차순 실측 확인)."""
    body = _call({"numOfRows": 1, "pageNo": 1, "likeSrtnCd": "005930"})
    items = ((body or {}).get("items") or {}).get("item") or []
    return items[0].get("basDt") if items else None


def _chunk_idx(code: str) -> int:
    return int(code, 36) % N_CHUNKS


def _to_int(v: Any) -> int:
    try:
        return int(float(str(v).replace(",", "")))
    except Exception:
        return 0


def _row_to_candle(row: Dict[str, Any]) -> Optional[List[int]]:
    bas = _to_int(row.get("basDt"))
    c = _to_int(row.get("clpr"))
    if bas <= 0 or c <= 0:
        return None
    o, h, l = _to_int(row.get("mkp")), _to_int(row.get("hipr")), _to_int(row.get("lopr"))
    # 거래 성립 없는 날(시/고/저 0) = 종가 flat 캔들
    if o <= 0 or h <= 0 or l <= 0:
        o = h = l = c
    return [bas, o, h, l, c, _to_int(row.get("trqu"))]


def _load_chunks() -> List[Dict[str, Any]]:
    chunks: List[Dict[str, Any]] = []
    for i in range(N_CHUNKS):
        p = os.path.join(OUT_DIR, f"chunk_{i:02d}.json")
        try:
            with open(p, encoding="utf-8") as f:
                chunks.append(json.load(f))
        except Exception:
            chunks.append({"as_of": "", "stocks": {}})
    return chunks


def _save_chunks(chunks: List[Dict[str, Any]], as_of: str) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    n_stocks = 0
    for i, ch in enumerate(chunks):
        ch["as_of"] = as_of
        n_stocks += len(ch["stocks"])
        p = os.path.join(OUT_DIR, f"chunk_{i:02d}.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(ch, f, ensure_ascii=False, separators=(",", ":"))
    meta = {
        "as_of": as_of,
        "stocks": n_stocks,
        "chunks": N_CHUNKS,
        "keep_days": KEEP_DAYS,
        "source": "금융위원회_주식시세정보 (data.go.kr/data/15094808)",
        "updated_at": datetime.now(_KST).isoformat(timespec="seconds"),
    }
    with open(os.path.join(OUT_DIR, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(f"[fsc_daily_prices] saved as_of={as_of} stocks={n_stocks}")


def _append_rows(chunks: List[Dict[str, Any]], rows: List[Dict[str, Any]]) -> None:
    for row in rows:
        code = str(row.get("srtnCd") or "").strip().upper()
        if len(code) != 6:
            continue
        candle = _row_to_candle(row)
        if candle is None:
            continue
        try:
            idx = _chunk_idx(code)
        except ValueError:
            continue
        stocks = chunks[idx]["stocks"]
        ent = stocks.get(code)
        if ent is None:
            ent = {"n": str(row.get("itmsNm") or code), "m": str(row.get("mrktCtg") or ""), "c": []}
            stocks[code] = ent
        ent["n"] = str(row.get("itmsNm") or ent["n"])  # 종목명 변경 추종
        arr = ent["c"]
        if arr and arr[-1][0] == candle[0]:
            arr[-1] = candle          # 같은 날 재수집 = 교체 (멱등)
        elif arr and arr[-1][0] > candle[0]:
            # 과거일 삽입 (backfill 순서 어긋남 방어) — 정렬 삽입
            arr.append(candle)
            arr.sort(key=lambda x: x[0])
            # 같은 날 중복 제거 (뒤 우선)
            dedup: Dict[int, List[int]] = {}
            for cd in arr:
                dedup[cd[0]] = cd
            ent["c"] = sorted(dedup.values(), key=lambda x: x[0])
        else:
            arr.append(candle)
        if len(ent["c"]) > KEEP_DAYS:
            ent["c"] = ent["c"][-KEEP_DAYS:]


def _is_etf_like(name: str) -> bool:
    n = str(name or "").upper()
    if any(n.startswith(p) for p in _ETF_PREFIXES):
        return True
    return ("레버리지" in name) or ("인버스" in name) or ("선물" in name) or ("ETN" in n)


def emit_hot_stock(rows: List[Dict[str, Any]], as_of: str) -> None:
    """전 종목 rows → 거래대금(trPrc) 상위 개별종목 = '그날 핫한 종목'.
    source = 금융위 공공데이터. EOD(전 거래일) 사실; 재배포 권한은 상단 최신 안내 참조.
    """
    cand: List[Dict[str, Any]] = []
    for r in rows:
        mk = str(r.get("mrktCtg") or "")
        if mk not in ("KOSPI", "KOSDAQ"):
            continue
        cd = str(r.get("srtnCd") or "").strip().upper()
        nm = str(r.get("itmsNm") or "")
        if len(cd) != 6 or _is_etf_like(nm):
            continue
        tp = _to_int(r.get("trPrc"))
        if tp <= 0:
            continue
        fl = None
        try:
            fl = round(float(str(r.get("fltRt")).replace(",", "")), 2)
        except (TypeError, ValueError):
            fl = None
        cand.append({"ticker": cd, "name": nm, "market": mk, "trPrc": tp, "fltRt": fl})
    if not cand:
        print("[fsc_daily_prices] hot_stock 후보 0 — skip", file=sys.stderr)
        return
    cand.sort(key=lambda x: -x["trPrc"])
    top = cand[:5]
    hot = {"ticker": top[0]["ticker"], "name": top[0]["name"], "market": top[0]["market"],
           "label": "거래대금 1위"}
    doc = {
        "_meta": {
            "as_of": as_of,
            "source": "금융위원회_주식시세정보 (data.go.kr/data/15094808 · 거래대금 상위)",
            "basis": "직전 거래일 거래대금(trPrc) 순 — 사실. 추천 아님.",
            "generated_at": datetime.now(_KST).isoformat(timespec="seconds"),
        },
        "hot": hot,
        "top": top,
    }
    with open(HOT_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[fsc_daily_prices] hot_stock as_of={as_of} → {hot['name']}({hot['ticker']}) "
          f"거래대금={top[0]['trPrc'] / 1e8:.0f}억")


_LIMIT_PCT = 30.5   # KRX 가격제한폭 ±30% + 반올림 여유. 초과 = 자본변경/정지재개 의심.


def emit_close_latest(chunks: List[Dict[str, Any]], as_of: str,
                      rows: Optional[List[Dict[str, Any]]] = None) -> None:
    """전 종목 최신 종가 1행 맵 → data/kr_close_latest.json (경량 ~50KB).

    🚨 2026-07-31 신설 — 보유종목 평가손익 오표시 사고 수정.
      옛 소스 = stock_flow_5d.json 마지막 close. 그 파일은 시총순 회전 수집(하루 500종목,
      forward 누적)이라 **종목마다 마지막 종가 날짜가 제각각**(어제~5주 전). 실측 2026-07-31:
      1,801종목 중 71% 가 직전 거래일 종가와 불일치 / 36% 는 5%+ / 23% 는 10%+ 괴리
      → 하락한 종목이 플러스 수익률로 표시(부호 역전). 청크(kr_chart_daily)는 전 종목
      동일 as_of 라 이 왜곡이 없다 — 다만 청크 1개 ~780KB 라 보유목록이 통째 받기엔 무겁다.
      → 청크에서 마지막 캔들 종가만 추출한 평면 맵을 별도 발행(소비 = PublicHoldingsTab).
    수록 = 청크 최신 as_of 와 같은 날 종가만 (거래정지/상장폐지 종목의 옛 종가 혼입 차단).

    🚨 2026-08-03 등락률 정정 — 자본변경/거래정지 재개 구간에서 전일 종가 차분이 거짓이 된다.
      실측(20260731): 플루토스 481→2,310 = **+380%**, 금호전기 894→4,115 = **+360%**,
      비비안 −35%. 셋 다 KRX 가격제한폭(±30%)을 넘어 물리적으로 불가능한 값이다.
      원인 = 금융위는 정지 기간 동안 **직전 종가를 거래량 0 으로 반복** 제공하고, 재개일에는
      자본변경(액면병합 등) 후 가격을 준다. 두 행을 그냥 빼면 병합 배수가 등락률로 둔갑한다.
      원천의 `fltRt` 는 **수정주가 기준**이라 정확했다(각각 −3.95% / −7.94%).
      → ① 등락률은 원천 fltRt 우선(`chg`), ② 정지·제한폭 초과 구간은 prev 자체를 빼서
         소비자가 재계산해도 거짓이 나오지 않게 한다. 되돌리지 말 것.
    """
    src_chg: Dict[str, float] = {}
    if rows:
        for r in rows:
            code = str(r.get("srtnCd") or "").strip().upper()
            if len(code) != 6:
                continue
            try:
                src_chg[code] = float(str(r.get("fltRt")).replace(",", ""))
            except (TypeError, ValueError):
                pass

    prices: Dict[str, int] = {}
    prev: Dict[str, int] = {}
    chg: Dict[str, float] = {}
    prev_as_of = ""
    stale = 0
    suspect = 0
    for ch in chunks:
        for code, ent in (ch.get("stocks") or {}).items():
            candles = ent.get("c") or []
            if not candles:
                continue
            last = candles[-1]
            if str(last[0]) != str(as_of):
                stale += 1      # 당일 미거래(정지·폐지) = 평가가 제외 → 프론트가 "시세 없음" 표기
                continue
            close = int(last[4])
            if close > 0:
                prices[code] = close
            # 전일 종가 — 등락률 소비자(모닝브리핑 총자산 증감·ETF 구성종목 히트맵)용.
            # 청크는 전 종목 동일 거래일 축이라 두 행이 **연속 거래일**임이 보장된다.
            if close > 0 and len(candles) >= 2:
                prow = candles[-2]
                p = int(prow[4])
                pvol = int(prow[5]) if len(prow) > 5 else 0
                calc = ((close - p) / p * 100) if p > 0 else None
                # 정지(거래량 0) 또는 제한폭 초과 = 두 행의 가격 기준이 다르다 → prev 비수록.
                bad = p <= 0 or pvol == 0 or (calc is not None and abs(calc) > _LIMIT_PCT)
                if bad:
                    suspect += 1
                else:
                    prev[code] = p
                    if not prev_as_of:
                        prev_as_of = str(prow[0])
                    if calc is not None:
                        chg[code] = round(calc, 2)
            # 원천 fltRt 가 있으면 그것이 진실(수정주가 기준) — 차분 계산을 덮는다.
            if code in prices and code in src_chg:
                chg[code] = round(src_chg[code], 2)
    if len(prices) < 500:
        print(f"[fsc_daily_prices] close_latest 종목 부족 ({len(prices)}) — skip", file=sys.stderr)
        return
    doc = {
        "_meta": {
            "as_of": as_of,
            "prev_as_of": prev_as_of,
            "count": len(prices),
            "prev_count": len(prev),
            "chg_count": len(chg),
            "chg_source": "원천 fltRt 우선(수정주가 기준), 없으면 전일 대비 차분",
            "excluded_stale": stale,
            "excluded_suspect": suspect,
            "source": "금융위원회_주식시세정보 (data.go.kr/data/15094808)",
            "basis": "직전 거래일 종가 (T+1). 실시간 아님 — 평가 기준가·등락률 SoT. "
                     "자본변경·거래정지 재개 종목은 prev 비수록(차분이 거짓이 되므로).",
            "generated_at": datetime.now(_KST).isoformat(timespec="seconds"),
        },
        "prices": prices,
        "prev": prev,
        "chg": chg,
    }
    with open(CLOSE_LATEST_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[fsc_daily_prices] close_latest as_of={as_of} 종목={len(prices)} "
          f"(전일 {len(prev)}·{prev_as_of} / 등락률 {len(chg)} / "
          f"당일 미거래 제외 {stale} / 자본변경·정지 제외 {suspect})")


def _close_latest_current(as_of: str) -> bool:
    """평가가 맵이 이미 최신인가. 날짜뿐 아니라 **스키마**도 본다 —
    필드를 추가(prev 등)했는데 날짜가 같아 재발행이 skip 되면 소비자가 조용히 옛 스키마를 받는다."""
    try:
        with open(CLOSE_LATEST_PATH, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return False
    if str((doc.get("_meta") or {}).get("as_of") or "") != str(as_of):
        return False
    # chg 는 2026-08-03 추가 — 날짜가 같아도 옛 스키마면 재발행시킨다.
    return bool(doc.get("prices")) and bool(doc.get("prev")) and bool(doc.get("chg"))


def run_daily() -> bool:
    latest = latest_available_date()
    if not latest:
        print("[fsc_daily_prices] 최신 거래일 발견 실패", file=sys.stderr)
        return False
    chunks = _load_chunks()
    cur = max((ch.get("as_of") or "") for ch in chunks)
    if cur and cur >= latest:
        print(f"[fsc_daily_prices] 이미 최신 (as_of={cur})")
        # 청크가 최신이어도 평가가 맵이 뒤처졌으면 여기서 따라잡는다(신규 도입/발행 누락/스키마 변경 복구).
        if not _close_latest_current(cur):
            emit_close_latest(chunks, cur)
        return True

    # 🚨 갭 채움 — latest 하루만 가져오면 건너뛴 날은 영구히 빈다 (2026-08-09).
    #   옛 동작: 하루 3슬롯이 전부 실패한 날 → 다음 날 run 이 latest 만 당겨서 그날 캔들이 소실.
    #   신선도 보드는 최신 as_of 만 보므로 이 구멍을 영원히 못 잡는다(52주 고저·거래일 수 오염).
    #   러너 IP 간헐 차단(실패율 23%)에 대한 진짜 대응 = "매번 성공" 이 아니라 "가끔 성공해도 복구".
    days = _candidate_days(cur, latest)
    full = _candidate_days(cur, latest, max_days=10 ** 6)
    if len(full) > len(days):  # 상한 초과분은 조용히 버리지 않는다
        print(f"[fsc_daily_prices] 갭 {len(full)}일 > 상한 {_MAX_GAP_DAYS}일 — "
              f"{full[0]}~{days[0]} 구간은 `--mode backfill` 필요", file=sys.stderr)

    fetched = 0
    last_good: Optional[str] = None
    last_rows: List[Dict[str, Any]] = []
    stopped_at: Optional[str] = None
    for day in days:  # 오름차순 — 옛 날짜부터 채운다
        rows = fetch_day(day)
        if rows is None:
            # 🚨 호출 실패 = 휴장일 아님. 건너뛰면 그날이 영구히 비는데 as_of 는 올라가
            #   "신선한 구멍" 이 된다. 여기서 멈추고 **연속 구간까지만** 저장한다.
            stopped_at = day
            break
        if not rows:
            continue  # 진짜 휴장일 = 빈 응답 (공휴일 표를 들 필요 없음)
        if len(rows) < 500:  # 전 종목 벌크가 이상 축소 = API 이상 → 기존 데이터 보존
            print(f"[fsc_daily_prices] 벌크 이상 ({day} rows={len(rows)}) — 중단", file=sys.stderr)
            return False
        _append_rows(chunks, rows)
        fetched += 1
        last_good, last_rows = day, rows

    if fetched == 0 or not last_good:  # 한 날도 못 받음 = 전량 실패 (조용한 성공 금지)
        print(f"[fsc_daily_prices] 수집 0일 ({days[0]}~{days[-1]}) — 전량 실패", file=sys.stderr)
        return False

    # as_of = 실제로 연속 확보한 마지막 날. latest 를 못 채웠으면 그 사실을 커서에 남긴다
    # (커서를 latest 로 올리면 남은 날을 다음 run 이 영영 안 찾는다).
    _save_chunks(chunks, last_good)
    emit_hot_stock(last_rows, last_good)  # 거래대금 1위 = 리포트 콜드 랜딩 디폴트
    emit_close_latest(chunks, last_good, last_rows)  # 평가 기준가 + 등락률(원천 fltRt)
    if fetched > 1:
        print(f"[fsc_daily_prices] 갭 채움 {fetched}일 ({days[0]}~{last_good})")
    if stopped_at:
        print(f"[fsc_daily_prices] {stopped_at} 호출 실패 — as_of={last_good} 까지만 저장. "
              f"남은 {stopped_at}~{latest} 은 다음 run 이 이어서 채운다", file=sys.stderr)
    return True


def run_backfill(target_days: int = KEEP_DAYS) -> bool:
    """과거 → 현재 순으로 target_days 거래일 수집 후 청크 재구축."""
    chunks: List[Dict[str, Any]] = [{"as_of": "", "stocks": {}} for _ in range(N_CHUNKS)]
    today = datetime.now(_KST).date()
    # 주중일 중 휴장일 ~8% — 여유 계수(×1.15)로 스캔해 목표 거래일 확보 후 KEEP_DAYS 로 trim
    dates: List[str] = []
    d = today
    scanned = 0
    want_weekdays = int(target_days * 1.15) + 5
    while len(dates) < want_weekdays and scanned < int(target_days * 2.0) + 30:
        if d.weekday() < 5:
            dates.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
        scanned += 1
    got = 0
    for bas in reversed(dates):  # 과거 → 현재 (append 경로 최적)
        rows = fetch_day(bas)
        if rows:
            _append_rows(chunks, rows)
            got += 1
            if got % 20 == 0:
                print(f"[fsc_daily_prices] backfill {got} 거래일 (~{bas})")
        time.sleep(0.15)  # 공용 키 쿼터 예의
    as_of = max(
        (ent["c"][-1][0] for ch in chunks for ent in ch["stocks"].values() if ent["c"]),
        default=0,
    )
    if got < 100 or as_of <= 0:
        print(f"[fsc_daily_prices] backfill 불충분 (거래일 {got}) — abort", file=sys.stderr)
        return False
    _save_chunks(chunks, str(as_of))
    emit_close_latest(chunks, str(as_of))
    print(f"[fsc_daily_prices] backfill 완료 — 거래일 {got}")
    return True


def run_history(out_dir: str) -> bool:
    """전 종목 전체 히스토리 (2020-01-02~, API 보유 전량) → per-ticker JSON.

    소비 = PublicLiveChart MAX(전체) 탭 lazy fetch. git 비커밋 — Blob 직행
    (repo 165MB 부담 회피). 월 1회 갱신 (최근 250일은 일일 청크가 fresh 담당,
    MAX 뷰는 client 에서 히스토리+최근 청크 병합 → 히스토리 파일 약간 stale 무해).
    유니버스 = data/kr_chart_daily/ 청크의 종목 목록. 종목당 1콜 (numOfRows=5000
    ≥ 보유 1,595행), ~2,992콜 (한도 10,000/일 내).
    """
    chunks = _load_chunks()
    tickers = sorted(code for ch in chunks for code in ch["stocks"].keys())
    if len(tickers) < 500:
        print(f"[fsc_daily_prices] 유니버스 부족 ({len(tickers)}) — 청크 먼저 backfill", file=sys.stderr)
        return False
    dest = os.path.join(out_dir, "kr_chart_history")
    os.makedirs(dest, exist_ok=True)

    # 🚨 병렬 8스레드 (2026-07-04 N=1 audit 학습) — GH 러너(해외)→data.go.kr RTT ~1.2s/콜.
    #   직렬 2,992콜 = 60분+ → timeout 90분 초과 취소. 8병렬 ≈ 8분 (~8tps, 게이트웨이 한도 내).
    def _one(code: str) -> bool:
        body = _call({"numOfRows": _BULK_ROWS, "pageNo": 1, "likeSrtnCd": code})
        items = ((body or {}).get("items") or {}).get("item") or []
        candles: List[List[int]] = []
        name, mkt = code, ""
        for row in items:  # like 매칭 방어 — 정확 코드만
            if str(row.get("srtnCd") or "").strip().upper() != code:
                continue
            cd = _row_to_candle(row)
            if cd:
                candles.append(cd)
            name = str(row.get("itmsNm") or name)
            mkt = str(row.get("mrktCtg") or mkt)
        if len(candles) < 2:
            return False
        candles.sort(key=lambda x: x[0])
        with open(os.path.join(dest, f"{code}.json"), "w", encoding="utf-8") as f:
            json.dump({"t": code, "n": name, "m": mkt, "c": candles}, f, ensure_ascii=False, separators=(",", ":"))
        return True

    ok_n = 0
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for ok in ex.map(_one, tickers):
            done += 1
            if ok:
                ok_n += 1
            if done % 200 == 0:
                print(f"[fsc_daily_prices] history {done}/{len(tickers)} (ok {ok_n})", flush=True)
    print(f"[fsc_daily_prices] history 완료 — {ok_n}/{len(tickers)} 종목 → {dest}", flush=True)
    return ok_n >= 500


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["daily", "backfill", "history"], default="daily")
    ap.add_argument("--days", type=int, default=KEEP_DAYS)
    ap.add_argument("--out", default="_history_dist", help="history 모드 산출 디렉토리 (git 비커밋)")
    args = ap.parse_args()
    if args.mode == "backfill":
        ok = run_backfill(args.days)
    elif args.mode == "history":
        ok = run_history(args.out)
    else:
        ok = run_daily()
    sys.exit(0 if ok else 1)
