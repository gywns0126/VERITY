"""Crash and retry the normal v1 writer with an existing account and append-only trail."""
import json
from datetime import datetime

import pytest

from api.execution import paper_track as paper


PREFIX = '{"type":"legacy","memo":"원본"}\n'.encode()
TICK = datetime.fromisoformat("2026-09-04T13:01:00+09:00")


@pytest.fixture
def book(tmp_path, monkeypatch):
    state = paper._new_state("2026-09-03")
    state["positions"]["005930"] = {"qty": 2, "buy_price": 9_000}
    state["pending"] = [{"side": "sell", "ticker": "005930", "created": "2026-09-03"}]
    state_path = tmp_path / "exec_paper_state.json"
    trail_path = tmp_path / "exec_paper_trail.jsonl"
    state_path.write_text(json.dumps(state))
    trail_path.write_bytes(PREFIX)
    quote = {"source": "kis", "price": 10_000, "symbol": "005930.KS",
             "observed_at": "2026-09-04T13:00:55+09:00", "available_at": TICK.isoformat()}
    monkeypatch.setattr(paper, "_now", lambda: TICK)
    monkeypatch.setattr(paper, "_observed_quotes", lambda *_: {"005930": quote})
    monkeypatch.setattr(paper, "_fetch_moderation_exposure", lambda: 0.5)
    return state_path, trail_path


def _run(directory):
    return paper.run_paper_track([], str(directory), source_as_of=TICK.isoformat())


@pytest.mark.parametrize("failure", ["state_replace", "before_append", "partial_append", "after_append"])
def test_one_fill_after_interruption_and_same_tick_retries(book, monkeypatch, failure):
    state_path, trail_path = book
    original_state = state_path.read_bytes()
    with monkeypatch.context() as injected:
        if failure == "state_replace":
            def fail_replace(*_):
                raise OSError("injected replace failure")
            injected.setattr(paper.os, "replace", fail_replace)
        else:
            def fail_during_projection(commit, batch):
                payload = batch["jsonl"].encode()
                size = {"before_append": 0, "partial_append": len(payload) // 2, "after_append": len(payload)}[failure]
                with commit.trail_path.open("ab") as f:
                    f.write(payload[:size])
                raise OSError("injected append failure")
            injected.setattr(paper._PaperCommit, "_recover", fail_during_projection)
        with pytest.raises(OSError, match="injected"):
            _run(state_path.parent)
    if failure == "state_replace":
        assert state_path.read_bytes() == original_state
        assert trail_path.read_bytes() == PREFIX
    else:
        assert json.loads(state_path.read_bytes())["trades"] == 1

    for _ in range(2):
        summary = _run(state_path.parent)
        assert summary["trades_total"] == 1 and not summary["positions"]
        assert summary["cash"] == 10_019_977
    suffix = json.loads(state_path.read_bytes())["_trail_commit"]["jsonl"].encode()
    assert trail_path.read_bytes() == PREFIX + suffix
    fills = [json.loads(line) for line in suffix.splitlines()]
    assert [(row["type"], row["qty"], row["price"]) for row in fills] == [("fill_sell", 2, 10_000)]


@pytest.mark.parametrize("conflict", [
    "extra_event", "changed_prefix", "lost_prefix", "missing_state", "invalid_state", "pre_cutover_state",
])
def test_inconsistent_persisted_files_halt_before_another_trade(book, monkeypatch, conflict):
    state_path, trail_path = book
    legacy_state = state_path.read_bytes()
    _run(state_path.parent)
    original = trail_path.read_bytes()
    if conflict == "extra_event":
        trail_path.write_bytes(original + b'{"foreign":1}\n')
    elif conflict == "changed_prefix":
        trail_path.write_bytes(b"!" + original[1:])
    elif conflict == "lost_prefix":
        trail_path.write_bytes(b"")
    elif conflict == "missing_state":
        state_path.unlink()
    elif conflict == "pre_cutover_state":
        state_path.write_bytes(legacy_state)
    else:
        state_path.write_bytes(b'{"truncated"')
    state_before = state_path.read_bytes() if state_path.exists() else None
    trail_before = trail_path.read_bytes()
    monkeypatch.setattr(paper, "_observed_quotes", lambda *_: pytest.fail("quote access before recovery"))
    with pytest.raises(ValueError):
        _run(state_path.parent)
    assert (state_path.read_bytes() if state_path.exists() else None) == state_before
    assert trail_path.read_bytes() == trail_before


def test_local_overlapping_writer_cannot_load_stale_state(book):
    state_path, trail_path = book
    with paper._paper_cycle(state_path.parent):
        with pytest.raises(BlockingIOError):
            _run(state_path.parent)
        assert trail_path.read_bytes() == PREFIX
    assert _run(state_path.parent)["trades_total"] == 1
