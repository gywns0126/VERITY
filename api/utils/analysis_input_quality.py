"""Prepare this run's scoring inputs and retain the clocks used to admit them."""
from __future__ import annotations

import json
import math
import re
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path

from api.utils.macro_provenance import EXPECTED_CADENCE_DAYS, EXPIRY_MULT


def load_input_limits(data_dir):
    """Use the operating SLA manifest. An unreadable policy cannot authorize reuse."""
    try:
        streams = json.loads((Path(data_dir) / "freshness_sla.json").read_text())["streams"]
        return {s["id"]: s["max_age_minutes"] for s in streams if isinstance(s, dict)
                and s.get("id") in {"new_listings", "macro_snapshot"}
                and type(s.get("max_age_minutes")) in (int, float) and s["max_age_minutes"] > 0}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _clock_reason(stamp, now, minutes, *, period=False):
    if minutes is None:
        return "unknown_limit"
    if not isinstance(stamp, str) or not stamp:
        return "missing_observation"
    try:
        if period and len(stamp) in (7, 10):
            # Compare calendar periods; retain the actual precision in the receipt.
            oldest = date.fromisoformat(stamp + "-01" if len(stamp) == 7 else stamp)
            elapsed = (now.date() - oldest).days * 1440
        else:
            # strftime("%z") used by the listing collector emits +0900, including
            # on older Python runtimes that require +09:00 in fromisoformat().
            stamp = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", stamp)
            observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if observed.tzinfo is None:
                return "unknown_timezone"
            elapsed = (now - observed).total_seconds() / 60
        if elapsed < 0:
            return "future_observation"
        return "expired" if elapsed > minutes else None
    except (ValueError, TypeError, OverflowError):
        return "invalid_observation"


def filter_macro_inputs(macro, snapshot, now, limits):
    """The packaging clock and the source period are independent vetoes."""
    snapshot = snapshot or {}
    diagnostics = snapshot.get("diagnostics") or {}
    collector_meta = snapshot.get("collector_meta") or {}
    if not isinstance(diagnostics, dict) or not isinstance(collector_meta, dict):
        return {}, {"status": "unavailable", "reason": "invalid_snapshot_metadata",
                    "fields": {}, "blocked_fields": []}
    meta = collector_meta.get("macro") or {}
    if not isinstance(meta, dict):
        return {}, {"status": "unavailable", "reason": "invalid_macro_metadata",
                    "fields": {}, "blocked_fields": []}
    reused_paths = diagnostics.get("reused_macro_fields") or []
    whole_reuse = "macro" in (diagnostics.get("used_prev_snapshot") or [])
    # fetched_at belongs to the last returned block, including a partial fetch;
    # last_successful_at can be older just because a single sibling failed.
    transport_at = meta.get("fetched_at") if meta or whole_reuse else snapshot.get("collected_at")
    limit = limits.get("macro_snapshot")
    receipt = {"selected_via": ("inline_failure_snapshot" if isinstance(macro, dict) and macro.get("_stale")
                                else "snapshot" if snapshot else "inline"),
               "snapshot_at": snapshot.get("collected_at"), "block_fetched_at": transport_at,
               "whole_block_reused": whole_reuse, "max_reuse_minutes": limit,
               "fields": {}, "blocked_fields": []}
    if not macro or not isinstance(macro, dict):
        return {}, {**receipt, "status": "unavailable", "reason": "empty_macro"}
    if snapshot:
        reason = _clock_reason(transport_at, now, limit)
        if reason:
            # A newer envelope/attempt cannot renew an old or undated block.
            receipt["reason"] = "block_" + reason

    view = deepcopy(macro)
    for group in ("", "fred", "ecos"):
        rows = view.get(group) if group else view
        if not isinstance(rows, dict):
            continue
        for key, row in list(rows.items()):
            if not isinstance(row, dict) or key in {"fred", "ecos", "micro_signals_meta"}:
                continue
            path = f"{group}.{key}" if group else key
            if not any(k in row for k in ("source_as_of", "date", "value", "pct", "reused",
                                           "stale", "trillions_usd", "billions_usd", "yoy_pct")):
                continue
            reused = bool(whole_reuse or row.get("reused") or path in reused_paths)
            origin = row.get("source_as_of") or row.get("date")
            if not origin and row.get("as_of_kind") == "source_as_of":
                origin = row.get("as_of")
            # ECOS source periods are monthly even when the mirrored FRED series is daily.
            cadence_days = (31 if row.get("source_period_kind") == "month"
                            else EXPECTED_CADENCE_DAYS.get(key, 1))
            field_limit = cadence_days * EXPIRY_MULT * 1440
            reason = receipt.get("reason") or _clock_reason(origin, now, field_limit, period=True)
            if not reason and row.get("source_date_status") not in (None, "ok"):
                reason = "invalid_source_period"
            if not reason and row.get("status") == "fail":
                reason = "failed_source"
            if not reason and reused:
                clock_error = _clock_reason(row.get("last_successful_at"), now, limit)
                if clock_error:
                    reason = "reuse_" + clock_error
            receipt["fields"][path] = {
                "observed_at": origin, "last_successful_at": row.get("last_successful_at"),
                "reused": reused, "max_observation_age_minutes": field_limit,
                "score_input": "excluded" if reason else "admitted", "reason": reason,
            }
            if reason:
                del rows[key]
                receipt["blocked_fields"].append(path)
    if receipt.get("reason") or len(receipt["fields"]) == len(receipt["blocked_fields"]):
        return {}, {**receipt, "status": "unavailable",
                    "reason": receipt.get("reason") or "no_admitted_observations"}
    if receipt["blocked_fields"]:
        from api.collectors.macro_data import rebuild_scoring_summaries
        rebuild_scoring_summaries(view, receipt["blocked_fields"])
    receipt["status"] = "partial" if receipt["blocked_fields"] else "complete"
    return view, receipt


def attach_new_listings(portfolio, path, quality, limits, now):
    """Drop any previous portfolio copy before reading the current source artifact."""
    portfolio.pop("new_listings", None)
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        doc = None
    doc = doc if isinstance(doc, dict) else {}
    meta = doc.get("_meta") or {}
    meta = meta if isinstance(meta, dict) else {}
    # This is the aggregated rolling-window cutoff in krx_ipo_collector.aggregate().
    origin = meta.get("collected_at")
    limit = limits.get("new_listings")
    reason = _clock_reason(origin, now, limit)
    numeric_keys = ("recent_3m_count", "baseline_5y_count", "recent_3m_avg_first_day_pct",
                    "baseline_5y_first_day_pct", "baseline_count_sigma", "baseline_return_sigma")
    if not reason and any(doc.get(k) is None for k in numeric_keys[:2]):
        reason = "missing_inputs"
    if not reason and any(type(doc[k]) not in (int, float) or not math.isfinite(doc[k])
                          for k in numeric_keys if doc.get(k) is not None):
        reason = "invalid_inputs"
    if not reason:
        portfolio["new_listings"] = doc
    quality["new_listings"] = {
        "observed_at": origin, "observation_kind": "aggregate_window_as_of",
        "max_age_minutes": limit, "score_input": "excluded" if reason else "admitted",
        "reason": reason, "horizon_signal_emitted": False, "direct_brain_points": 0,
    }
    quality["input_status"] = (
        "complete" if not reason and quality["macro"]["status"] == "complete" else "partial"
    )
