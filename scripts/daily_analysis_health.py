"""Classify completed workflow runs using the exact attempt's analysis step and input receipt."""

import json
import subprocess
from datetime import datetime
from pathlib import Path


def _time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def _receipt(directory, run_id, attempt):
    path = Path(directory) / f"{run_id}-{attempt}.json"
    try:
        with path.open(encoding="utf-8") as stream:
            row = json.load(stream)
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    if (str(row.get("analysis_run_id")), str(row.get("analysis_run_attempt"))) != (str(run_id), str(attempt)):
        return None
    return row


def analyze_jobs(run_id, attempt):
    """Asking for the specific attempt avoids borrowing evidence from a rerun."""
    try:
        cmd = ["gh", "run", "view", str(run_id), "--attempt", str(attempt), "--json", "jobs"]
        payload = json.loads(subprocess.check_output(cmd, text=True, timeout=15, stderr=subprocess.DEVNULL))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        return []
    return [job for job in jobs if isinstance(job, dict) and job.get("name") == "analyze"]


def classify(jobs, receipt):
    """A successful shell alone cannot prove the three monitored inputs' quality."""
    if len(jobs) != 1:
        return "unknown", "jobs_unavailable"
    job = jobs[0]
    if job.get("conclusion") == "skipped":
        return "skipped", "job_skipped"
    steps = job.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        return "unknown", "analysis_step_unavailable"
    indexes = [i for i, step in enumerate(steps) if step.get("name") == "Run analysis"]
    if len(indexes) != 1:
        return "unknown", "analysis_step_unavailable"
    index = indexes[0]
    step = steps[index]
    outcome = step.get("conclusion")
    if outcome == "skipped":
        return "skipped", "step_skipped"
    if outcome in {"failure", "timed_out", "cancelled"}:
        return "failed", str(outcome)
    if outcome != "success":
        return "unknown", "analysis_outcome_unavailable"
    # This adjacent step is gated on (full or full_us) and prod, in addition
    # to the same writer gate and the just-completed Run analysis step.
    if (job.get("conclusion") == "success" and index + 1 < len(steps)
            and steps[index + 1].get("name") == "Deliver completed operator analysis before postprocessing"
            and steps[index + 1].get("conclusion") == "skipped"):
        return "skipped", "step_success_production_full_gate_skipped"
    if not receipt:
        return "unknown", "step_success_missing_receipt"
    start, end = _time(step.get("startedAt")), _time(step.get("completedAt"))
    stamp = _time(receipt.get("analysis_completed_at"))
    if not stamp or not start or not end or not start <= stamp <= end:
        return "unknown", "step_success_unverified_time"
    if receipt.get("input_status") == "complete":
        return "completed", "step_success"
    if receipt.get("input_status") == "partial":
        return "partial", "step_success"
    return "unknown", "step_success_unverified_inputs"


def summarize(runs, receipt_dir, fetch_jobs=analyze_jobs):
    counts = dict(completed=0, partial=0, skipped=0, failed=0, unknown=0)
    rows = []
    executed = 0
    for run in runs:
        run_id, attempt = run.get("databaseId"), run.get("attempt")
        if str(run_id).isdigit() and str(attempt).isdigit() and int(attempt) >= 1:
            status, reason = classify(fetch_jobs(run_id, attempt), _receipt(receipt_dir, run_id, attempt))
        else:
            status, reason = "unknown", "attempt_identity_unavailable"
        counts[status] += 1
        executed += reason.startswith("step_success")
        rows.append({"run_id": run_id, "attempt": attempt, "created_at": run.get("createdAt"),
                     "status": status, "reason": reason})
    return {"counts": counts, "step_success": executed, "runs": rows}
