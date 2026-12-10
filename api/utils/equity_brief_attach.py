"""
equity_brief_attach — US 종목 stock dict 에 equity_research_brief field 주입.

Brain v6 prep (2026-05-17). project_perplexity_equity_brief 정합:
- data/equity_research/<TICKER>.json (주 1회 cron, equity_research_brief.py)
- → stock dict 에 'equity_research_brief' field 부착
- → verity_brain._compute_fact_score 가 equity_brief_verdict component 산출
- → verdict는 관측 전용. 대체 입력의 반영 여부는 해당 회차의 실제 가중치로 확인.

stale 처리:
- max_stale_days = 10 (주 1회 + 3일 마진)
- 그 이상이면 cache miss → component=50 neutral (component map 자동 처리)
- silent skip 절대 금지 (feedback_data_collection_verification_mandatory)
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

KST = timezone(timedelta(hours=9))

REPO_ROOT = Path(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
EQUITY_RESEARCH_DIR = REPO_ROOT / "data" / "equity_research"


def _us_candidate(stock):
    return isinstance(stock, dict) and (
        stock.get("currency") == "USD" or str(stock.get("market", "")).upper() in
        ("US", "NASDAQ", "NYSE", "NYS"))


def _brief_metadata(brief, ticker, as_of, max_stale_days):
    """The producer emits an explicit offset. File mtime is never an observation."""
    if brief is None:
        return "missing_brief", None
    if not isinstance(brief, dict) or brief.get("_error"):
        return "invalid_brief", None
    identity = brief.get("ticker")
    if not isinstance(identity, str) or identity.upper() != ticker.upper():
        return "identity_mismatch", None
    stamp = brief.get("generated_at")
    if not isinstance(stamp, str):
        return "missing_generated_at", None
    try:
        generated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if generated.utcoffset() is None:
            return "unknown_timezone", None
        age = as_of - generated
    except (ValueError, OverflowError):
        return "invalid_generated_at", None
    if age < timedelta(0):
        return "future", generated.isoformat()
    if age > timedelta(days=max_stale_days):
        return "expired", generated.isoformat()
    return "available", generated.isoformat()


def _lookup_brief(ticker, base_dir, as_of, max_stale_days):
    if not isinstance(ticker, str) or not ticker or Path(ticker).name != ticker:
        return None, "invalid_identity", None
    path = base_dir / f"{ticker.upper()}.json"
    try:
        brief = json.loads(path.read_text())
    except FileNotFoundError:
        return None, "not_found", None
    except (ValueError, OSError):
        return None, "unreadable", None
    status, generated = _brief_metadata(brief, ticker, as_of, max_stale_days)
    return brief if status == "available" else None, status, generated


def load_equity_brief(
    ticker: str, *, max_stale_days: int = 10, base_dir: Optional[Path] = None,
) -> Optional[Dict[str, any]]:
    """Return only a matching, dated brief inside the exact validity window."""
    brief, _, _ = _lookup_brief(ticker, base_dir or EQUITY_RESEARCH_DIR, datetime.now(KST), max_stale_days)
    return brief


def attach_briefs_to_stocks(
    stocks: List[Dict[str, any]], *, max_stale_days: int = 10,
    base_dir: Optional[Path] = None, receipt: Optional[dict] = None,
    as_of: Optional[datetime] = None,
) -> int:
    """Attach locally verified briefs and remove any previous copy before lookup."""
    checked_at = as_of or datetime.now(KST)
    observations = {}
    attempted = []
    attached = []
    us_total = 0
    for stock in stocks:
        if _us_candidate(stock):
            stock.pop("equity_research_brief", None)
    if receipt is not None:
        receipt.update(completed=False, attempted=attempted, attached=attached,
                       observations=observations, checked_at=checked_at.isoformat(),
                       max_stale_days=max_stale_days)
    for stock in stocks:
        if not _us_candidate(stock):
            continue
        us_total += 1
        ticker = stock.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            continue
        attempted.append(ticker)
        brief, status, generated = _lookup_brief(
            ticker, base_dir or EQUITY_RESEARCH_DIR, checked_at, max_stale_days)
        observations[ticker] = {"status": status, "generated_at": generated}
        if brief is not None:
            stock["equity_research_brief"] = brief
            attached.append(ticker)
    if receipt is not None:
        receipt["completed"] = True
        receipt["us_total"] = us_total
    print(f"[equity_brief] attached={len(attached)}/{us_total} (US only, max_stale={max_stale_days}d)",
          file=sys.stderr)
    return len(attached)


def discard_invalid_carried_briefs(stocks, receipt):
    """Exclude unresolved carried inputs from *new* scores, preserving prior results."""
    blocked = set()
    rejected = {}
    reused = {}
    checked_at = datetime.now(KST)
    threshold = receipt.get("max_stale_days", 10)
    for stock in stocks:
        if not _us_candidate(stock) or not stock.get("_carried"):
            continue
        ticker = stock.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            continue
        brief = stock.get("equity_research_brief")
        consensus = stock.get("consensus")
        uses_brief = isinstance(consensus, dict) and consensus.get("score_source") == "us_perplexity_consensus"
        stamp = stock["_carried"]
        if not isinstance(stamp, dict):
            stamp = stock["_carried"] = {"legacy": True}
        if stamp.get("brief_revalidation_required"):
            blocked.add(ticker)
            rejected[ticker] = {"status": "prior_unresolved_brief", "generated_at": None}
            continue
        if brief is None and not uses_brief:
            continue
        status, generated = _brief_metadata(brief, ticker, checked_at, threshold)
        if status != "available":
            stock.pop("equity_research_brief", None)
            if uses_brief:
                stock.pop("consensus", None)
            blocked.add(ticker)
            stamp["brief_revalidation_required"] = True
            rejected[ticker] = {"status": status, "generated_at": generated}
        else:
            reused[ticker] = generated
    receipt["carried_rejections"] = rejected
    receipt["carried_reused_at"] = reused
    return blocked


def _fallback_trace(stock, brain):
    """Read the producer and this run's factor receipts, never a cached Brain grade."""
    def mapping(value):
        return value if isinstance(value, dict) else {}

    cons = mapping(stock.get("consensus"))
    fact = mapping(brain.get("fact_score"))
    sentiment = mapping(brain.get("sentiment_score"))
    fact_weights = fact.get("weights_effective")
    axes = sentiment.get("active_axes")
    opinion = mapping(sentiment.get("components")).get("consensus_opinion")
    route = cons.get("score_source")
    flow = mapping(cons.get("flow_input"))
    if route == "flow_fallback":
        route = flow.get("source", "flow_fallback_origin_unknown")
    return {
        "consensus_source": route or "unobserved",
        "consensus_score": cons.get("consensus_score"),
        "fact_consensus_component": mapping(fact.get("components")).get("consensus"),
        "fundamental_blend": cons.get("fundamental_blend_receipt"),
        "flow_observed_fields": flow.get("observed_fields"),
        "direct_fact_consensus_weight": fact_weights.get("consensus", 0)
        if isinstance(fact_weights, dict) else None,
        "sentiment_opinion_source": sentiment.get("consensus_opinion_source", "unobserved"),
        "sentiment_opinion_score": opinion,
        "sentiment_opinion_weighted": "consensus_opinion" in axes if isinstance(axes, list) else None,
    }


def summarize_brief_coverage(candidates, receipt, brain_stocks):
    """Attachment and actual alternative inputs for this run's US candidate cohort."""
    attempted = set(receipt.get("attempted", []))
    attached = set(receipt.get("attached", []))
    affected = []
    eligible = carried = present = unidentified = 0
    for stock in candidates:
        if not isinstance(stock, dict):
            unidentified += 1
            continue
        market = str(stock.get("market") or "").upper()
        currency = str(stock.get("currency") or "").upper()
        if not _us_candidate(stock):
            if currency != "KRW" and market not in ("KR", "KOSPI", "KOSDAQ", "KQ", "KS"):
                unidentified += 1
            continue
        if stock.get("_carried"):
            carried += 1
            continue
        eligible += 1
        ticker = stock.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            ticker = None
        if ticker and ticker in attached and stock.get("equity_research_brief"):
            present += 1
            continue
        affected.append({
            "ticker": ticker, "attach_attempted": ticker in attempted,
            "brief_available_to_scoring": bool(stock.get("equity_research_brief")),
            **_fallback_trace(stock, brain_stocks.get(ticker) or {}),
        })
    if not receipt.get("completed") or unidentified or not candidates:
        status = "unknown"
    elif receipt.get("carried_rejections"):
        status = "partial"
    elif not eligible:
        status = "not_applicable"
    else:
        status = "partial" if affected else "complete"
    result = {
        "input_status": status, "eligible_count": eligible, "attached_count": present,
        "unattached_count": len(affected),
        "missing_count": sum(not row["brief_available_to_scoring"] for row in affected),
        "carried_us_count": carried,
        "unidentified_market_count": unidentified,
        "initial_lookup_count": receipt.get("us_total"),
        "initial_attachment_count": len(receipt.get("attached", [])) if receipt.get("completed") else None,
        "affected_tickers": [r["ticker"] for r in affected if r["ticker"]],
        "affected_candidates": affected,
        "lookup_observations": receipt.get("observations", {}),
        "lookup_checked_at": receipt.get("checked_at"),
        "max_stale_days": receipt.get("max_stale_days"),
        "carried_rejections": receipt.get("carried_rejections", {}),
        "carried_reused_at": receipt.get("carried_reused_at", {}),
    }
    # GitHub logs are public. Keep per-ticker sources and values in the operator artifact.
    public_routes = {"consensus", "us_perplexity_consensus", "flow_fallback_origin_unknown",
                     "neutral_flow_collection_error", "us_flow", "neutral_missing_us_flow_inputs"}
    counts = Counter(row["consensus_source"] if isinstance(row["consensus_source"], str)
                     and row["consensus_source"] in public_routes else "unobserved" for row in affected)
    print(f"[us_brief_coverage] {status} attached={present}/{eligible}"
          f" carried_US={carried} unresolved_market={unidentified} consensus_routes={dict(counts)}")
    return result


if __name__ == "__main__":
    # CLI: universe_candidates 의 US 종목 부착 dry-run
    import json as _json
    universe_path = REPO_ROOT / "data" / "universe_candidates.json"
    if not universe_path.exists():
        print("[equity_brief] universe_candidates.json 없음 — dry-run test 만")
        sample = [
            {"ticker": "CRM", "market": "NYSE"},
            {"ticker": "AAPL", "market": "NASDAQ"},
            {"ticker": "005930", "market": "KR"},
        ]
        attached = attach_briefs_to_stocks(sample)
        print(f"sample attached: {attached}")
        for s in sample:
            if "equity_research_brief" in s:
                b = s["equity_research_brief"]
                print(f"  {s['ticker']}: verdict={b.get('brief_verdict')}, score component")
    else:
        u = _json.loads(universe_path.read_text())
        candidates = u.get("candidates", [])
        attached = attach_briefs_to_stocks(candidates)
        print(f"universe US 부착: {attached}")
