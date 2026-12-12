"""Remove Korean index levels and stock prices from the staged public bundle.

금융위 시세 공공데이터(15094806·15094807·15094808)는 2026-10-28 부터 공공누리 제4유형 —
비상업이어도 제3자 제공·재배포 금지. 발행본(_public_dist)만 고치고 원본 data/ 는 건드리지 않는다.
키를 지운다(0·null 로 두지 않는다): 소비처의 Number(null)=0 이 "0원"으로 보이는 사고 방지.

남겨 둔 것(별도 결정): kr_close_latest · kr_prior_fy_close · ETF 가격 · 시총·PER 등 파생값.
회원 둥지 평가와 발견 정렬이 이 값을 쓴다.
"""
import json
import re
import sys
from pathlib import Path

KR_CODE = re.compile(r"\d[0-9A-Z]{5}")
KR_INDICES = ("kospi", "kosdaq")
ROW_PRICE_KEYS = frozenset({
    "price", "current_price", "volume", "trading_value", "high_52w", "low_52w", "drop_from_high_pct",
    "sparkline", "sparkline_weekly", "trends", "technical",
    "volatility_20d", "volatility_60d",
})


def _drop(target, keys):
    if isinstance(target, dict):
        for key in keys:
            target.pop(key, None)


def strip_macro(doc):
    _drop(doc.get("macro"), KR_INDICES)


def strip_index(doc):
    doc["indices"] = {}


def strip_pulse(doc):
    _drop(doc.get("indices"), KR_INDICES)
    prices = doc.get("prices")
    if isinstance(prices, dict):
        doc["prices"] = {k: v for k, v in prices.items() if not KR_CODE.fullmatch(k)}
    doc["kr_quotes"] = {}
    if isinstance(doc.get("counts"), dict):
        doc["counts"]["kr"] = 0


def strip_rows(rows):
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and (row.get("currency") == "KRW" or KR_CODE.fullmatch(str(row.get("ticker") or ""))):
            # price_1m/price_3m/price_bar_*/price_as_of 등도 가격 계열이라 접두사로 함께 제거.
            _drop(row, [k for k in row if k in ROW_PRICE_KEYS or k.startswith("price_")])


def strip_portfolio(doc):
    strip_macro(doc)
    summary = doc.get("market_summary")
    _drop(summary, KR_INDICES)
    if isinstance(summary, dict):
        _drop(summary.get("indices_pulse"), KR_INDICES)
    strip_rows(doc.get("recommendations"))


def strip_recommendations(doc):
    strip_rows(doc if isinstance(doc, list) else doc.get("recommendations"))


def strip_flow(doc):
    for rows in (doc.get("flows") or {}).values():
        for row in rows if isinstance(rows, list) else []:
            _drop(row, ("close",))


RULES = {
    "macro_snapshot.json": strip_macro,
    "kr_index_daily.json": strip_index,
    "price_pulse.json": strip_pulse,
    "portfolio.json": strip_portfolio,
    "recommendations.json": strip_recommendations,
    "stock_flow_5d.json": strip_flow,
}


def main(dist):
    """A broken file raises: publishing must stop rather than leak prices."""
    for name, rule in RULES.items():
        path = Path(dist) / name
        if not path.exists():
            print(f"  · {name} absent")
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        rule(doc)
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        print(f"  ✓ {name}")


if __name__ == "__main__":
    main(sys.argv[1])
