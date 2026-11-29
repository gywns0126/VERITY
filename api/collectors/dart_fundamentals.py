"""
DART 펀더멘털 batch wrapper — Phase 2-A (2026-05-01)

Phase 0.5 결정 2 / 결정 14 적용:
  1순위: DART 분기 보고서 (debt_ratio, op_margin, roe — PL/BS 항목)
  2순위: yfinance .KS suffix (per/pbr 가격 의존 + DART 누락 종목 fallback)
  제외:  pykrx (환경 부적합), KIS (rate limit)

기존 인프라 재활용:
  - api/collectors/dart_corp_code.py — ticker → corp_code 매핑
  - api/collectors/DartScout.py:_get_fnltt_data — 분기 보고서 캐시

설계:
  - 주 1회 (월요일) 갱신 권고 (FUND-CHANGE 측정 결과 — PBR/ROE/op_margin 분기 의존)
  - max_workers=10 (DART rate limit 일 1만건 고려)
  - 모든 외부 호출 timeout 명시 (결정 16 wrapper 의무)
"""
from __future__ import annotations

import functools
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout, as_completed
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

# DART rate limit 안전 마진 — 일 1만건 / 주 1회 갱신 시 5,000 종목 OK
DART_BATCH_MAX_WORKERS_DEFAULT = 10
DART_PER_TICKER_TIMEOUT_S = 15.0


def _parse_int(value) -> int:
    if value is None:
        return 0
    s = str(value).strip().replace(",", "")
    if not s or s == "-":
        return 0
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return 0


def _sga_split_identity(row: dict, request_context: dict | None) -> tuple | None:
    """응답의 공시·사업연도·당기명과 실제 요청의 연결 범위를 대조한다."""
    if not isinstance(request_context, dict) or any(
            not request_context.get(key) for key in
            ("ticker", "corp_code", "bsns_year", "reprt_code", "fs_div")):
        return None
    if request_context["fs_div"] not in ("CFS", "OFS"):
        return None
    keys = ("corp_code", "bsns_year", "reprt_code", "rcept_no",
            "sj_div", "thstrm_nm", "currency")
    if any(not row.get(key) for key in keys) or row["sj_div"] not in ("IS", "CIS"):
        return None
    if row["currency"] != "KRW" or any(
            str(row[key]) != str(request_context[key]) for key in
            ("corp_code", "bsns_year", "reprt_code")):
        return None
    # 이 API의 공식 응답에는 ticker/fs_div가 없다. 있다면 요청과 모순되는지만 검사한다.
    if ((row.get("stock_code") and str(row["stock_code"]) != str(request_context["ticker"]))
            or (row.get("fs_div") and row["fs_div"] != request_context["fs_div"])):
        return None
    if not re.fullmatch(r"\d{14}", str(row["rcept_no"])):
        return None
    if row.get("thstrm_dt"):
        dates = re.findall(r"20\d{2}[.\-/]\d{2}[.\-/]\d{2}", str(row["thstrm_dt"]))
        if len(dates) != 2:
            return None
        try:
            start, end = (datetime.strptime(re.sub(r"[.\-/]", "", date), "%Y%m%d") for date in dates)
            if start > end:
                return None
        except ValueError:
            return None
    return tuple(str(row[key]).strip() for key in keys) + (
        str(row.get("thstrm_dt") or "").strip(),
        str(row.get("account_detail") or "").strip(),
    )


def _sga_split_amount(row: dict) -> int | None:
    value = row.get("thstrm_amount")
    raw = str(value).strip() if value is not None else ""
    if not re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)", raw):
        return None
    return int(raw.replace(",", ""))


def _total_account_label(row: dict) -> str:
    """Normalize only decoration; callers must still match a complete total label.

    Roman numbering is accepted only without an account ID. Never strip words
    such as ownership, continuing/discontinued operations or per-share qualifiers.
    """
    label = re.sub(r"\s+", "", str(row.get("account_nm") or ""))
    label = re.sub(r"\(주\d+(?:,\d+)*\)$", "", label)
    if not str(row.get("account_id") or "").strip():
        label = re.sub(r"^(?:[IVXLCDM]+|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ]+)[.．]", "", label)
    return label


def _operating_income_priority(row: dict) -> int:
    aid = str(row.get("account_id") or "")
    if aid in ("dart_OperatingIncomeLoss", "ifrs-full_ProfitLossFromOperatingActivities"):
        return 2
    if aid.startswith(("ifrs-full_", "ifrs_")):
        return 0
    return int(_total_account_label(row) in ("영업이익", "영업이익(손실)"))


def _net_income_priority(row: dict) -> int:
    """Total profit/loss outranks exact-label fallback, independent of its value.

    Owner/NCI attribution, EPS and reclassification lines are not the total.
    A conflicting standard IFRS concept cannot be rescued by a familiar label.
    """
    aid = str(row.get("account_id") or "")
    if aid in ("ifrs-full_ProfitLoss", "ifrs_ProfitLoss"):
        return 2
    if aid.startswith(("ifrs-full_", "ifrs_")):
        return 0
    label = _total_account_label(row)
    return int(bool(re.fullmatch(
        r"(?:연결)?(?:당기|분기|반기)(?:순이익(?:\(손실\))?|순손실|순손익)", label)))


def _extract_pl_bs_from_dart(data: dict, *, source_rows=None, request_context: dict | None = None) -> dict:
    """DART fnlttSinglAcntAll.json 응답에서 PL/BS/CF 핵심 항목 추출.

    2026-05-20 확장 (실호출 audit 005930 2024 CFS 213 항목 기준):
      BS 9 + IS 5 + CF 3 (영업/투자/재무 활동 현금흐름) + 매출원가/매출총이익.
      fnlttSinglAcnt (단일계정) 30 항목 → fnlttSinglAcntAll (전체) 213 항목 전환.
    분리 SG&A 합산에는 응답에 없는 ticker/fs_div를 실제 request_context로만 확인한다.

    Returns: {
      total_assets, total_liabilities, equity,
      current_assets, current_liabilities, working_capital,
      retained_earnings, capital,
      revenue, cogs, gross_profit, operating_profit, net_income, pretax_income,
      operating_cashflow, investing_cashflow, financing_cashflow, free_cashflow
    }
    """
    out = {
        "total_assets": 0,
        "total_liabilities": 0,
        "equity": 0,
        "current_assets": 0,
        "current_liabilities": 0,
        "working_capital": 0,
        "retained_earnings": 0,
        "capital": 0,
        "revenue": 0,
        "cogs": 0,
        "gross_profit": 0,
        "operating_profit": 0,
        "net_income": 0,
        "pretax_income": 0,
        "sga": 0,             # 판매비와관리비 (IS)
        "finance_income": 0,  # 금융수익 (IS)
        "finance_cost": 0,    # 금융원가 (IS) — 이자비용+환차손 등 포함(순수 이자비용 아님)
        "income_tax": 0,      # 법인세비용 (IS)
        "investment_property": 0,  # 투자부동산 장부가(BS) — 리포트 '부동산' 섹션용 사실
        "tangible_assets": 0,      # 유형자산 장부가(BS) — 부동산 프록시 상한(토지·건물 미분리 기업 커버)
        "land": 0,                 # 토지 장부가(BS) — 감가 없는 취득원가, 숨은자산 핵심(BS 면 노출 기업만)
        "buildings": 0,            # 건물 장부가(BS)
        "real_estate_book": 0,     # 토지+건물+투자부동산 (소유 부동산 장부가 · 사용권자산 제외) — NAV 프록시 원천
        "operating_cashflow": 0,
        "investing_cashflow": 0,
        "financing_cashflow": 0,
        "free_cashflow": 0,
    }
    def _assign(field, amount, item):
        out[field] = amount
        if source_rows is not None:
            source_rows[field] = dict(item)
            if field == "sga" and request_context is not None:
                source_rows[field]["request_context"] = dict(request_context)

    sga_total_seen = False
    sga_parts = {"판매비": [], "관리비": []}
    income_rows = {field: {1: [], 2: []} for field in ("operating_profit", "net_income")}
    for item in data.get("list", []):
        sj = item.get("sj_div", "")
        acct = item.get("account_nm", "")
        aid = item.get("account_id", "")
        amount = _parse_int(item.get("thstrm_amount"))
        if sj == "BS":
            # 🚨 총계류 = account_id(IFRS 표준) 우선 매칭 + 한글 exact fallback.
            #   한글명 exact 만 하면 공백 변형('자산 총계')을 미스 → total_assets=0 → source:none 사고
            #   (2026-07-12 고영 등 21종목 실증: DART 정상 174항목인데 파서 미스). id 는 공백·표기 불변.
            #   부분일치 금지 유지 — '자본과부채총계'(=ifrs-full_EquityAndLiabilities, 별 id) 오염 0
            #   (2026-07-06 부채비율 5.8% 사고 가드 계승).
            if aid in ("ifrs-full_Assets", "ifrs_Assets") or acct == "자산총계":
                _assign("total_assets", amount, item)
            elif aid in ("ifrs-full_Liabilities", "ifrs_Liabilities") or acct == "부채총계":
                _assign("total_liabilities", amount, item)
            elif aid in ("ifrs-full_Equity", "ifrs_Equity") or acct == "자본총계":
                # 구 택소노미 접두사 'ifrs_'(언더스코어) 포함 — 자본 분모 붕괴→debt_ratio 폭발 방어.
                _assign("equity", amount, item)
            elif aid == "ifrs-full_CurrentAssets" or acct == "유동자산":
                _assign("current_assets", amount, item)
            elif aid == "ifrs-full_CurrentLiabilities" or acct == "유동부채":
                _assign("current_liabilities", amount, item)
            elif aid == "ifrs-full_RetainedEarnings" or "이익잉여금" in acct:
                _assign("retained_earnings", amount, item)
            elif aid == "ifrs-full_IssuedCapital" or acct == "자본금":
                _assign("capital", amount, item)
            elif "투자부동산" in acct:
                out["investment_property"] = max(out["investment_property"], amount)
            elif acct.strip() == "유형자산" or item.get("account_id") == "ifrs-full_PropertyPlantAndEquipment":
                out["tangible_assets"] = max(out["tangible_assets"], amount)
            elif acct.strip() == "토지":
                out["land"] = max(out["land"], amount)
            elif acct.strip() in ("건물", "건물및구축물"):
                out["buildings"] = max(out["buildings"], amount)
        elif sj in ("IS", "CIS"):
            net_priority = _net_income_priority(item)
            op_priority = _operating_income_priority(item)
            if aid in ("ifrs-full_Revenue", "ifrs_Revenue"):
                # 총계 정본 = account_id (BS/IS/CF 동일 정책). account_nm 이 '매출'/'매출액'/'영업수익'/
                #   '수익(매출액)'/'매출 및 지분법손익' 어떤 변형이든 id 불변. 구 substring '수익(매출액)' 은
                #   '기타수익(매출액)'(ifrs-full_OtherRevenue)을 잡아 revenue 오염(차바이오텍 240B vs 1.27조)·
                #   top-line '매출' 누락(LG화학 revenue=0)이라 제거.
                _assign("revenue", amount, item)
            elif out["revenue"] == 0 and (
                    acct in ("매출액", "영업수익", "매출", "매출 및 지분법손익")
                    or (not aid and _total_account_label(item) in
                        ("매출액", "수익(매출액)", "영업수익", "매출", "매출및지분법손익"))):
                # id 부재(구 비표준) fallback — 정확일치만.
                _assign("revenue", amount, item)
            elif acct == "매출원가":
                _assign("cogs", amount, item)
            elif acct == "매출총이익" or "매출총이익" in acct:
                _assign("gross_profit", amount, item)
            elif op_priority:
                # 🚨 account_id 우선(dart_ 확장, BS/IS/CF 동일 정책) + 정확일치 유지. 부분일치 절대 금지 —
                #   '계속영업이익(손실)'(세후≈순이익)·'중단영업이익(손실)'·'주당…계속영업이익(손실)'(EPS)을 흡수해
                #   op 를 자릿수/부호 파탄내던 구버그(LGES op 5,287원 vs 2.16조·GS 부호역전) 방어.
                income_rows["operating_profit"][op_priority].append(item)
            elif net_priority:
                # Total includes NCI; reported zero is an observation, not an
                # invitation to replace it with attribution/EPS/OCI amounts.
                income_rows["net_income"][net_priority].append(item)
            elif "법인세차감전" in acct or "법인세비용차감전" in acct:
                _assign("pretax_income", amount, item)
            elif _total_account_label(item) in ("판매비와관리비", "판매및일반관리비"):
                _assign("sga", amount, item)
                sga_total_seen = True
            elif re.fullmatch(r"\s*(판매비|관리비)\s*(?:\(\s*주\s*[\d,\s]+\))?\s*", acct):
                part = "판매비" if acct.strip().startswith("판매비") else "관리비"
                sga_parts[part].append(item)
            elif acct in ("금융수익", "금융이익"):
                out["finance_income"] = max(out["finance_income"], amount)
            elif acct in ("금융원가", "금융비용"):
                out["finance_cost"] = max(out["finance_cost"], amount)
            elif aid == "ifrs-full_IncomeTaxExpenseContinuingOperations" or acct == "법인세비용":
                # account_id 우선(BS/IS/CF 와 동일 정책) — '법인세비용(수익)'(삼성·SK)·'계속영업법인세효익'(SK이노)
                # 라벨변형이 account_nm 정확일치를 빠져나가 income_tax=0 스퓨리어스 발생하던 것 복구.
                _assign("income_tax", amount, item)
        elif sj == "CF":
            # 🚨 총계류 = account_id(IFRS 표준) 우선 매칭 + 한글 fallback (BS/IS 와 동일 정책 #87 을 CF 에도 적용).
            #   2025 사업보고서부터 라벨 변형 다수('영업활동 현금흐름' 공백·'영업활동순현금흐름' 등) →
            #   한글 텍스트-only 매칭이 놓쳐 현금흐름 0 (SK하이닉스·삼성전기·코웨이 실증). account_id 는 전 회사·전 연도 불변.
            #   exact id — '영업활동에서 창출된 현금'(ifrs-full_...InOperations, 소분해)과 구분해 오염 방지.
            if aid == "ifrs-full_CashFlowsFromUsedInOperatingActivities" or "영업활동현금흐름" in acct or acct == "영업활동으로 인한 현금흐름":
                _assign("operating_cashflow", amount, item)
            elif aid == "ifrs-full_CashFlowsFromUsedInInvestingActivities" or "투자활동현금흐름" in acct or acct == "투자활동으로 인한 현금흐름":
                _assign("investing_cashflow", amount, item)
            elif aid == "ifrs-full_CashFlowsFromUsedInFinancingActivities" or "재무활동현금흐름" in acct or acct == "재무활동으로 인한 현금흐름":
                _assign("financing_cashflow", amount, item)
    for field, candidates in income_rows.items():
        # Canonical totals outrank every fallback, including a conflicting pair
        # of fallback labels. Only the highest available tier decides the value.
        rows = candidates[2] or candidates[1]
        if not rows:
            continue  # Preserve the existing absent-account zero contract.
        if len({_parse_int(row.get("thstrm_amount")) for row in rows}) > 1:
            out[field] = None
            if source_rows is not None:
                source_rows.pop(field, None)
                source_rows.setdefault("_conflicts", {})[field] = [dict(row) for row in rows]
        else:
            _assign(field, _parse_int(rows[0].get("thstrm_amount")), rows[0])
    if not sga_total_seen and all(len(rows) == 1 for rows in sga_parts.values()):
        selling, administrative = sga_parts["판매비"][0], sga_parts["관리비"][0]
        identity = _sga_split_identity(selling, request_context)
        selling_amount = _sga_split_amount(selling)
        administrative_amount = _sga_split_amount(administrative)
        if (identity is not None and identity == _sga_split_identity(administrative, request_context)
                and selling_amount is not None and administrative_amount is not None):
            out["sga"] = selling_amount + administrative_amount
            if source_rows is not None:
                source_rows["sga"] = [dict(selling), dict(administrative)]
                for row in source_rows["sga"]:
                    row["request_context"] = dict(request_context)
    out["equity"] = out["total_assets"] - out["total_liabilities"]
    out["working_capital"] = out["current_assets"] - out["current_liabilities"]
    out["free_cashflow"] = out["operating_cashflow"] + out["investing_cashflow"]
    # 소유 부동산 장부가 = 토지+건물+투자부동산 (사용권자산=리스라 제외). 토지·건물 미분리 기업은
    # investment_property 만 반영(과소계상) → 광의 상한은 tangible_assets 로 별도 노출.
    out["real_estate_book"] = out["land"] + out["buildings"] + out["investment_property"]
    # gross_profit fallback — 매출 - 매출원가 (account_nm 직접 매칭 부재 시)
    if out["gross_profit"] == 0 and out["revenue"] > 0 and out["cogs"] > 0:
        out["gross_profit"] = out["revenue"] - out["cogs"]
    return out


def _compute_ratios(pl_bs: dict) -> dict:
    """PL/BS 항목 → 펀더멘털 비율 계산.

    2026-05-20 확장: roa / current_ratio / asset_turnover / gross_margin 추가.
    F-Score 단년 9/9 풀가동 + Δ 활성 (시계열 N 누적 후).
    """
    out = {
        "debt_ratio": None, "roe": None, "roa": None,
        "op_margin": None, "current_ratio": None, "asset_turnover": None,
        "gross_margin": None,
        # NAV 프록시(장부가 기반, 시가 아님) — 자산주/숨은부동산 스크리닝. 시총 대비는 다운스트림(시총 보유) 산출.
        "real_estate_to_equity": None, "real_estate_to_assets": None, "land_to_equity": None,
    }
    eq = pl_bs.get("equity", 0)
    ta = pl_bs.get("total_assets", 0)
    ni = pl_bs.get("net_income", 0)
    rev = pl_bs.get("revenue", 0)
    cur_a = pl_bs.get("current_assets", 0)
    cur_l = pl_bs.get("current_liabilities", 0)
    op = pl_bs.get("operating_profit", 0)
    gp = pl_bs.get("gross_profit", 0)

    # 🚨 magnitude 게이트 = 산술적/물리적 불가능(파싱 오염 신호)만 폐기. roa/roe 극단값은 실제 가능
    #   (일회성 처분이익 등)이라 게이트 안 함 — garbage(불가능)와 unusual-but-real 을 구분.
    if eq > 0:
        dr = round(pl_bs.get("total_liabilities", 0) / eq * 100, 2)
        out["debt_ratio"] = dr if dr <= 5000 else None   # >5000% = 자본 분모 붕괴(구 택소노미 stale) → 폐기
        if ni:
            out["roe"] = round(ni / eq * 100, 2)
    if ta > 0 and ni:
        out["roa"] = round(ni / ta * 100, 2)
    if ta > 0 and rev > 0:
        out["asset_turnover"] = round(rev / ta, 4)
    if rev > 0:
        if op is not None:
            opm = round(op / rev * 100, 2)
            out["op_margin"] = opm if opm <= 100 else None   # op>rev 산술불가(revenue 오파싱) → 폐기
        if gp > 0:
            gm = round(gp / rev * 100, 2)
            out["gross_margin"] = gm if gm <= 100 else None   # gp>rev 산술불가 → 폐기
    if cur_l > 0 and cur_a > 0:
        cr = round(cur_a / cur_l, 4)
        out["current_ratio"] = cr if cr <= 100 else None   # >100배 = 유동부채 분모 붕괴 → 폐기
    # NAV 프록시 — 소유 부동산 장부가 대비 자본/자산. 토지 단독은 취득원가라 시가 갭이 가장 큼.
    re_book = pl_bs.get("real_estate_book", 0)
    land = pl_bs.get("land", 0)
    if re_book > 0:
        if eq > 0:
            out["real_estate_to_equity"] = round(re_book / eq * 100, 2)
        if ta > 0:
            out["real_estate_to_assets"] = round(re_book / ta * 100, 2)
    if land > 0 and eq > 0:
        out["land_to_equity"] = round(land / eq * 100, 2)
    return out


def _yf_fallback_for_ticker(ticker: str) -> dict:
    """yfinance .KS / .KQ — per/pbr/누락 필드 fallback.

    ticker = 6자리 KR 종목코드.
    """
    # 2026-05-18 fix — [[yfinance_safe.yf_ticker]] anti-bot
    from api.collectors.yfinance_safe import yf_ticker
    out = {"per": None, "pbr": None, "roe": None, "debt_ratio": None, "op_margin": None}
    for suffix in (".KS", ".KQ"):
        try:
            info = yf_ticker(f"{ticker}{suffix}").info or {}
            if not info:
                continue
            per = info.get("trailingPE") or info.get("forwardPE")
            if per:
                out["per"] = round(float(per), 2)
            pbr = info.get("priceToBook")
            if pbr:
                out["pbr"] = round(float(pbr), 2)
            roe = info.get("returnOnEquity")
            if roe is not None:
                out["roe"] = round(float(roe) * 100, 2)
            debt = info.get("debtToEquity")
            if debt is not None:
                out["debt_ratio"] = round(float(debt), 2)
            op = info.get("operatingMargins")
            if op is not None:
                out["op_margin"] = round(float(op) * 100, 2)
            return out
        except Exception:
            continue
    return out


class _UncacheableDartResponse(Exception):
    """Return a provider failure to the caller without retaining it in the LRU."""


def _cache_dart_response(fetch):
    """Cache definitive replies; keep retryable payloads and the cache API usable by callers."""
    cached = functools.lru_cache(maxsize=512)(fetch)

    @functools.wraps(fetch)
    def read(*args, **kwargs):
        try:
            return cached(*args, **kwargs)
        except _UncacheableDartResponse as exc:
            return exc.args[0]

    read.cache_clear = cached.cache_clear
    read.cache_info = cached.cache_info
    return read


@_cache_dart_response
def _fetch_fnltt_all_cached(corp_code: str, bsns_year: str, fs_div: str, reprt_code: str = "11011") -> str:
    """fnlttSinglAcntAll.json 응답 cache (2026-05-20 신설, fs_div 명시).

    fs_div = "CFS" (연결, 한국 상장사 표준) / "OFS" (개별).
    list_n CFS 213 / OFS 131 (005930 2024 audit). 매출원가/CF 섹션 포함.
    reprt_code = "11011" 연간(default) / "11013" 1Q / "11012" 반기 / "11014" 3Q
      — 분기 backfill(2026-06-27) 위해 인자화. 미지정 시 연간 = 기존 주간 batch 무변.

    2026-05-23 (W3 4/4): record_dart_call(status) 로 dart_metrics 누적.
    lru_cache hit 은 미집계 — 실호출만 측정 정합.
    """
    from api.config import DART_API_KEY
    from api.observability.dart_metrics import record_dart_call
    import requests
    url = "https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json"
    params = {
        "crtfc_key": DART_API_KEY, "corp_code": corp_code,
        "bsns_year": bsns_year, "reprt_code": reprt_code, "fs_div": fs_div,
    }
    try:
        resp = requests.get(url, params=params, timeout=(10, 30))
        resp.raise_for_status()
        text = resp.text
        try:
            payload = json.loads(text)
            status = payload.get("status", "")
            if status == "000":
                payload["_retrieved_at"] = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
                text = json.dumps(payload, ensure_ascii=False)
        except Exception:
            status = ""
        record_dart_call(status)
    except Exception as e:
        record_dart_call("error")
        status = "error"
        text = json.dumps({"status": status, "message": type(e).__name__, "list": []})
    if status not in ("000", "013"):
        raise _UncacheableDartResponse(text)
    return text


def _get_fnltt_all_data(corp_code: str, bsns_year: str, fs_div: str = "CFS", reprt_code: str = "11011") -> dict:
    return json.loads(_fetch_fnltt_all_cached(corp_code, bsns_year, fs_div, reprt_code))


@_cache_dart_response
def _get_principal_accounts(corp_code: str, bsns_year: str, reprt_code: str) -> dict:
    """Additional period lookup only for non-calendar issuers; no credential logging."""
    from api.config import DART_API_KEY
    from api.observability.dart_metrics import record_dart_call
    import requests
    try:
        response = requests.get("https://opendart.fss.or.kr/api/fnlttSinglAcnt.json",
                                params={"crtfc_key": DART_API_KEY, "corp_code": corp_code,
                                        "bsns_year": bsns_year, "reprt_code": reprt_code},
                                timeout=(10, 30))
        response.raise_for_status()
        data = response.json()
        record_dart_call(data.get("status", ""))
    except Exception:
        record_dart_call("error")
        data = {"status": "error", "list": []}
    if data.get("status") not in ("000", "013"):
        raise _UncacheableDartResponse(data)
    return data


def _fetch_one_dart_fundamentals(ticker: str, bsns_year: str, reprt_code: str = "11011") -> dict:
    """한 종목 펀더멘털 — DART 우선 (fnlttSinglAcntAll CFS → OFS fallback), yfinance fallback.

    2026-05-20 정정 (fs_div audit):
      이전 = fnlttSinglAcnt.json (단일계정, fs_div 미명시, DART default OFS).
      삼성 영업이익 12.36조 (OFS) ≠ 32.73조 (CFS, 표준).
      변경 = fnlttSinglAcntAll.json fs_div=CFS 우선, 0건 시 OFS fallback.
    """
    from api.collectors.dart_corp_code import get_corp_code

    base = {
        "per": None, "pbr": None, "roe": None, "roa": None,
        "debt_ratio": None, "op_margin": None,
        "current_ratio": None, "asset_turnover": None, "gross_margin": None,
        "working_capital": 0, "retained_earnings": 0, "total_assets": 0,
        "current_assets": 0, "current_liabilities": 0, "operating_profit": 0,
        "revenue": 0, "cogs": 0, "gross_profit": 0, "net_income": 0,
        "pretax_income": 0, "sga": 0, "finance_income": 0, "finance_cost": 0, "income_tax": 0,
        "investment_property": 0, "tangible_assets": 0, "land": 0, "buildings": 0, "real_estate_book": 0,
        "real_estate_to_equity": None, "real_estate_to_assets": None, "land_to_equity": None,
        "operating_cashflow": 0, "investing_cashflow": 0, "financing_cashflow": 0,
        "free_cashflow": 0,
        "reprt_code": reprt_code, "fs_div": None,
        "report_date": None, "source": "none",
    }

    corp_code = None
    base["dart_outcome"] = "retry"
    try:
        corp_code = get_corp_code(ticker)
        if not corp_code:
            base["dart_outcome"] = "unmapped"
    except Exception:
        corp_code = None

    conflicted_fields = set()
    if corp_code:
        no_data_scopes = set()
        for fs_div in ("CFS", "OFS"):  # 연결 우선, fallback 개별
            try:
                data = _get_fnltt_all_data(corp_code, bsns_year, fs_div=fs_div, reprt_code=reprt_code)
                if data.get("status") == "013":
                    no_data_scopes.add(fs_div)
                if data.get("status") != "000":
                    continue
                source_rows = {}
                request_context = {"ticker": ticker, "corp_code": corp_code,
                                   "bsns_year": bsns_year, "reprt_code": reprt_code,
                                   "fs_div": fs_div}
                pl_bs = _extract_pl_bs_from_dart(
                    data, source_rows=source_rows, request_context=request_context)
                if pl_bs.get("total_assets", 0) <= 0:
                    continue
                ratios = _compute_ratios(pl_bs)
                base.update(ratios)
                for k in ("working_capital", "retained_earnings", "total_assets",
                          "current_assets", "current_liabilities", "operating_profit",
                          "revenue", "cogs", "gross_profit", "net_income",
                          "pretax_income", "sga", "finance_income", "finance_cost", "income_tax",
                          "investment_property", "tangible_assets", "land", "buildings", "real_estate_book",
                          "operating_cashflow", "investing_cashflow",
                          "financing_cashflow", "free_cashflow"):
                    base[k] = pl_bs.get(k, 0)
                from api.utils.source_alignment import dart_input, field_evidence
                evidence = base["_source_evidence"] = {}
                dependencies = {
                    "roe": ("net_income", "total_assets", "total_liabilities"),
                    "debt_ratio": ("total_liabilities", "total_assets"),
                    "roa": ("net_income", "total_assets"),
                    "op_margin": ("operating_profit", "revenue"),
                    "current_ratio": ("current_assets", "current_liabilities"),
                }
                definitions = {"roe": "annual_net_income_over_closing_equity",
                               "debt_ratio": "total_liabilities_over_assets_minus_liabilities",
                               "op_margin": "annual_operating_profit_over_revenue",
                               "current_ratio": "current_assets_over_current_liabilities"}
                for field in ("roe", "debt_ratio", "op_margin", "current_ratio", "roa",
                              "revenue", "operating_profit", "net_income", "operating_cashflow"):
                    keys = dependencies.get(field, (field,))
                    evidence[field] = field_evidence(
                        base.get(field), source="DART", ticker=ticker, issuer_id=corp_code,
                        definition=definitions.get(field, "annual_" + field),
                        unit="ratio" if field == "current_ratio" else "percent" if field in dependencies else "KRW",
                        inputs=[dart_input(source_rows[k]) if k in source_rows else None for k in keys])
                sga_rows = source_rows.get("sga")
                if sga_rows and (isinstance(sga_rows, list)
                                 or _sga_split_amount(sga_rows) is not None):
                    if isinstance(sga_rows, dict):
                        sga_rows = [sga_rows]
                    evidence["sga"] = field_evidence(
                        base["sga"], source="DART", ticker=ticker, issuer_id=corp_code,
                        definition=("selling_plus_administrative_expense" if len(sga_rows) == 2
                                    else "reported_sga_total"), unit="KRW",
                        inputs=[{**dart_input(row), "request_context": row.get("request_context")}
                                for row in sga_rows])
                base["source"] = "DART"
                base["fs_div"] = fs_div
                base["report_date"] = bsns_year
                # Dates belong to the filing, not to the batch that later reuses it.
                now = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
                base["fetched_at"] = base["last_successful_at"] = data.get("_retrieved_at") or now
                base["collection_status"] = "collected"
                quarterly_outcome = "reported"
                from api.builders.dart_batch_builder import _fiscal_month
                if _fiscal_month(ticker) != "12":
                    from api.utils.dart_period import verified_period
                    receipts = {str(r.get("rcept_no") or "") for r in data.get("list", [])}
                    principal = _get_principal_accounts(corp_code, bsns_year, reprt_code)
                    period = verified_period(
                        principal,
                        corp_code=corp_code, bsns_year=bsns_year, reprt_code=reprt_code,
                        fs_div=fs_div, receipt=next(iter(receipts)) if len(receipts) == 1 else "",
                        total_assets=base["total_assets"], as_of=now)
                    base.update(period or {"period_basis": "unverified"})
                    if principal.get("status") not in ("000", "013"):
                        quarterly_outcome = "retry"
                else:
                    base["period_basis"] = "calendar_inferred"
                conflicted_fields = set(source_rows.get("_conflicts", {}))
                base["dart_outcome"] = quarterly_outcome
                break
            except Exception:
                continue
        if no_data_scopes == {"CFS", "OFS"}:
            base["dart_outcome"] = "no_data"

    # yfinance fallback for any None field (특히 per/pbr — DART 가 가격 의존 비율 안 줌)
    needs_fallback = base["per"] is None or base["pbr"] is None
    needs_fallback = needs_fallback or any(base[k] is None for k in ("roe", "debt_ratio", "op_margin"))
    if needs_fallback:
        yf_data = _yf_fallback_for_ticker(ticker)
        blocked_ratios = set()
        if "operating_profit" in conflicted_fields:
            blocked_ratios.add("op_margin")
        if "net_income" in conflicted_fields:
            blocked_ratios.update(("roe", "roa"))
        for k, v in yf_data.items():
            if k not in blocked_ratios and base.get(k) is None and v is not None:
                base[k] = v
        if base["source"] == "none" and any(yf_data[k] is not None for k in yf_data):
            base["source"] = "yfinance_fallback"
        elif base["source"] == "DART" and (base["per"] is not None or base["pbr"] is not None):
            base["source"] = "DART+yfinance"

    return base


def fetch_dart_fundamentals_batch(
    tickers: list[str],
    max_workers: int = DART_BATCH_MAX_WORKERS_DEFAULT,
    timeout_per_ticker: float = DART_PER_TICKER_TIMEOUT_S,
    bsns_year: Optional[str] = None,
    reprt_code: str = "11011",
) -> dict[str, dict]:
    """KR 종목 리스트의 펀더멘털 일괄 수집.

    Args:
        tickers: 6자리 KR 종목코드 리스트.
        max_workers: ThreadPool 동시성. 기본 10 (DART rate limit 안전 마진).
        bsns_year: 분기 연도. 미지정 시 직전 회계연도 자동 선택.

    Returns:
        {ticker: {per, pbr, roe, debt_ratio, op_margin, report_date, source}}
    """
    if not tickers:
        return {}

    if bsns_year is None:
        # KST 기준 직전 연도 (3월 사업보고서 기준 — 4월 이후엔 작년 보고서 안정)
        now = datetime.now(ZoneInfo("Asia/Seoul"))
        bsns_year = str(now.year - 1) if now.month <= 4 else str(now.year - 1)

    # batch 전체 deadline — 초과 시 raise 하지 않고 완료분(partial)만 반환.
    # (기존: TimeoutError 가 호출부로 전파 → 그 run 진행분 전부 손실 → 영원히 0 수렴.
    #  이제 부분진행을 저장 → 증분 빌더가 다음 run 에 이어받아 drip-fill 수렴.)
    batch_deadline_s = min(540.0, max(120.0, len(tickers) * 0.5))

    out: dict[str, dict] = {}
    ex = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures = {
            ex.submit(_fetch_one_dart_fundamentals, t, bsns_year, reprt_code): t
            for t in tickers
        }
        try:
            for fu in as_completed(futures, timeout=batch_deadline_s):
                tk = futures[fu]
                try:
                    out[tk] = fu.result(timeout=timeout_per_ticker)
                except (FutTimeout, Exception):
                    out[tk] = {
                        "per": None, "pbr": None, "roe": None,
                        "debt_ratio": None, "op_margin": None,
                        "report_date": None, "source": "error",
                    }
        except FutTimeout:
            sys.stderr.write(
                f"[dart_fundamentals] batch deadline {batch_deadline_s:.0f}s 초과 — "
                f"완료분 {len(out)}/{len(tickers)} 반환 (나머지 다음 run drip-fill)\n"
            )
    finally:
        # 펜딩 future 즉시 취소 — drain 으로 23분 매달리던 것 방지.
        ex.shutdown(wait=False, cancel_futures=True)
    return out
