# -*- coding: utf-8 -*-
"""dart_meta_backfill 날짜 스윕 계약 테스트 (2026-12-27).

이 수집기가 조용히 실패하던 경로와, 스윕이 새로 만들 수 있는 실패 경로:
  ① 끝낸 회사를 다시 받지 않아 목록이 멈춘다 (2026-05 말 이후 0건인데 매일 success)
  ② 겹쳐 받은 공시가 두 번 들어간다
  ③ corp_cls 로 걸러 뒤에 상장폐지된 회사의 공시가 빠진다
  ④ 받다 만 날짜를 받은 것으로 적는다 (워터마크가 구멍을 덮는다)
  ⑤ 0건으로 계속 성공한다
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.builders import dart_meta_backfill_builder as mb  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 27, 7, 0, tzinfo=KST)          # 스윕은 12-26(어제)까지 받는다


def _row(corp, rno, dt, name="유상증자결정", stock="123456"):
    return {"corp_code": corp, "corp_name": "회사" + corp, "stock_code": stock, "corp_cls": "K",
            "report_nm": name, "rcept_no": rno, "flr_nm": "회사" + corp, "rcept_dt": dt, "rm": ""}


class FakeDart:
    """날짜별 응답을 돌려주는 list.json 대역. calls 에 받은 인자를 남긴다."""

    def __init__(self, by_day=None, fail_on=None, page_size=100):
        self.by_day = by_day or {}
        self.fail_on = fail_on or {}
        self.page_size = page_size
        self.calls = []

    def __call__(self, endpoint, params):
        assert endpoint == "list.json"
        self.calls.append(dict(params))
        de = params["bgn_de"]
        assert params["end_de"] == de, "하루 단위로 받아야 한다"
        if de in self.fail_on:
            return {"status": self.fail_on[de], "message": "x", "list": []}
        rows = self.by_day.get(de, [])
        if not rows:
            return {"status": "013", "list": []}
        page = int(params["page_no"])
        total = (len(rows) + self.page_size - 1) // self.page_size
        chunk = rows[(page - 1) * self.page_size: page * self.page_size]
        return {"status": "000", "total_page": total, "page_no": page, "list": chunk}


@pytest.fixture
def env(tmp_path, monkeypatch):
    meta = tmp_path / "_meta"
    meta.mkdir()
    monkeypatch.setattr(mb, "META_DIR", str(meta))
    monkeypatch.setattr(mb, "PROGRESS_PATH", str(meta / "_progress.json"))
    monkeypatch.setattr(mb, "now_kst", lambda: NOW)
    monkeypatch.setattr(mb, "_git_commit_and_push_incremental", lambda state: None)
    monkeypatch.setattr(mb, "_get_kospi_kosdaq_corp_codes", lambda: [("000001", "A"), ("000002", "B")])
    return meta


def _state(watermark=None, started="2026-05-31T08:00:00+09:00"):
    st = {"started_at": started, "corp_codes_done": ["A", "B"], "total_calls": 0, "total_entries": 0,
          "daily_call_count": 0, "daily_call_date": "2026-12-27"}
    if watermark:
        st["sweep_watermark"] = watermark
    return st


def _lines(meta, corp):
    p = meta / f"{corp}.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


# ── ① 멈춘 목록을 이어 받는다 ────────────────────────────────────────────────
def test_sweep_appends_new_days_and_moves_watermark(env, monkeypatch):
    (env / "A.jsonl").write_text(json.dumps(_row("A", "20260520000001", "20260520")) + "\n", encoding="utf-8")
    fake = FakeDart({"20261224": [_row("A", "20261224000001", "20261224")],
                     "20261226": [_row("B", "20261226000001", "20261226")]})
    monkeypatch.setattr(mb, "_call", fake)
    st = _state(watermark="20261223")
    out = mb.run_daily_sweep(st, quota=1000)
    assert out["status"] == "ok" and out["written"] == 2
    assert st["sweep_watermark"] == "20261226" and out["lag_days"] == 0
    assert [r["rcept_no"] for r in _lines(env, "A")] == ["20260520000001", "20261224000001"]
    assert _lines(env, "B")[0]["report_type"] == "수시"
    saved = json.loads((env / "_progress.json").read_text(encoding="utf-8"))
    assert saved["sweep_watermark"] == "20261226" and saved["sweep_last_run"]["as_of"]


def test_first_run_starts_before_backfill_start(env, monkeypatch):
    """워터마크가 없으면 백필 시작일 7일 전부터 — 2026-05 말에 멈춘 구간을 통째로 메운다."""
    fake = FakeDart({"20260601": [_row("A", "20260601000001", "20260601")]})
    monkeypatch.setattr(mb, "_call", fake)
    st = _state()
    out = mb.run_daily_sweep(st, quota=10000)
    assert out["from"] == "20260524"
    assert fake.calls[0]["bgn_de"] == "20260524" and fake.calls[-1]["bgn_de"] == "20261226"
    assert out["days_swept"] == 217 and st["sweep_watermark"] == "20261226"


def test_today_is_not_swept(env, monkeypatch):
    fake = FakeDart({"20261227": [_row("A", "20261227000001", "20261227")]})
    monkeypatch.setattr(mb, "_call", fake)
    mb.run_daily_sweep(_state(watermark="20261226"), quota=1000)
    assert all(c["bgn_de"] <= "20261226" for c in fake.calls)
    assert _lines(env, "A") == []


# ── ② 중복 ───────────────────────────────────────────────────────────────────
def test_overlap_resweep_does_not_duplicate(env, monkeypatch):
    fake = FakeDart({"20261225": [_row("A", "20261225000001", "20261225")],
                     "20261226": [_row("A", "20261226000001", "20261226")]})
    monkeypatch.setattr(mb, "_call", fake)
    st = _state(watermark="20261224")
    mb.run_daily_sweep(st, quota=1000)
    out2 = mb.run_daily_sweep(st, quota=1000)          # 같은 날을 겹쳐 다시 받는다
    assert out2["written"] == 0 and out2["kept_rows"] >= 1
    assert len(_lines(env, "A")) == 2


def test_save_entries_dedupes_within_and_across_calls(env):
    a = _row("A", "1", "20260101")
    assert mb._save_entries_jsonl("A", [dict(a), dict(a)]) == 1
    assert mb._save_entries_jsonl("A", [dict(a), _row("A", "2", "20260102")]) == 1
    assert [r["rcept_no"] for r in _lines(env, "A")] == ["1", "2"]


# ── ③ 분류로 거르지 않는다 / 모르는 회사는 버린다 ────────────────────────────
def test_no_corp_cls_filter_and_unknown_corps_dropped(env, monkeypatch):
    (env / "Z.jsonl").write_text(json.dumps(_row("Z", "20200101000001", "20200101")) + "\n", encoding="utf-8")
    delisted = _row("Z", "20261226000009", "20261226", name="상장폐지", stock="")
    delisted["corp_cls"] = "E"                           # 지금은 상장폐지된 회사 — 파일이 있으니 남긴다
    stranger = _row("Q", "20261226000010", "20261226", stock="")
    fake = FakeDart({"20261226": [delisted, stranger]})
    monkeypatch.setattr(mb, "_call", fake)
    out = mb.run_daily_sweep(_state(watermark="20261225"), quota=1000)
    assert all("corp_cls" not in c and "corp_code" not in c for c in fake.calls)
    assert out["raw_rows"] == 3 - 1 and out["kept_rows"] == 1
    assert [r["rcept_no"] for r in _lines(env, "Z")][-1] == "20261226000009"
    assert not (env / "Q.jsonl").exists()


def test_pagination_reads_all_pages(env, monkeypatch):
    rows = [_row("A", "202612260%05d" % i, "20261226") for i in range(250)]
    fake = FakeDart({"20261226": rows})
    monkeypatch.setattr(mb, "_call", fake)
    out = mb.run_daily_sweep(_state(watermark="20261225"), quota=1000)
    pages = [c["page_no"] for c in fake.calls if c["bgn_de"] == "20261226"]
    assert pages == ["1", "2", "3"] and out["written"] == 250


# ── ④ 받다 만 날짜는 받은 것으로 적지 않는다 ─────────────────────────────────
def test_api_failure_stops_and_keeps_watermark_before_failed_day(env, monkeypatch):
    fake = FakeDart({"20261224": [_row("A", "20261224000001", "20261224")],
                     "20261226": [_row("A", "20261226000001", "20261226")]}, fail_on={"20261225": "020"})
    monkeypatch.setattr(mb, "_call", fake)
    st = _state(watermark="20261223")
    out = mb.run_daily_sweep(st, quota=1000)
    assert out["status"] == "failed" and out["failure"] == "20261225:api_020"
    assert st["sweep_watermark"] == "20261224"
    assert [r["rcept_no"] for r in _lines(env, "A")] == ["20261224000001"]


def test_call_budget_stops_as_partial_and_resumes(env, monkeypatch):
    days = {"202612%02d" % d: [_row("A", "202612%02d000001" % d, "202612%02d" % d)] for d in range(1, 27)}
    fake = FakeDart(days)
    monkeypatch.setattr(mb, "_call", fake)
    st = _state(watermark="20261130")
    out = mb.run_daily_sweep(st, max_calls=5, quota=1000)
    assert out["status"] == "partial" and out["stopped_by"] == "call_budget"
    # 11-29(겹침 하루)부터 5번 = 12-03 까지
    assert st["sweep_watermark"] == "20261203" and out["lag_days"] == 23
    out2 = mb.run_daily_sweep(st, quota=1000)
    assert out2["status"] == "ok" and st["sweep_watermark"] == "20261226"
    assert len(_lines(env, "A")) == 26


def test_daily_quota_already_spent_means_no_calls(env, monkeypatch):
    fake = FakeDart({"20261226": [_row("A", "x", "20261226")]})
    monkeypatch.setattr(mb, "_call", fake)
    st = _state(watermark="20261225")
    st["daily_call_count"] = 500
    out = mb.run_daily_sweep(st, quota=500)
    assert out["status"] == "partial" and fake.calls == []


def test_sweep_from_rewinds_watermark(env, monkeypatch):
    fake = FakeDart({"20261220": [_row("A", "20261220000001", "20261220")]})
    monkeypatch.setattr(mb, "_call", fake)
    st = _state(watermark="20261226")
    out = mb.run_daily_sweep(st, sweep_from="20261220", quota=1000)
    assert fake.calls[0]["bgn_de"] == "20261220" and out["written"] == 1
    assert st["sweep_watermark"] == "20261226"


# ── ⑤ 0건으로 계속 성공하지 않는다 ───────────────────────────────────────────
def test_long_empty_window_is_failure(env, monkeypatch):
    monkeypatch.setattr(mb, "_call", FakeDart({}))
    out = mb.run_daily_sweep(_state(watermark="20261210"), quota=1000)
    assert out["days_swept"] >= 7 and out["status"] == "failed" and out["failure"] == "empty_window"


def test_short_empty_window_is_ok(env, monkeypatch):
    """주말 이틀 0건은 정상이다."""
    monkeypatch.setattr(mb, "_call", FakeDart({}))
    out = mb.run_daily_sweep(_state(watermark="20261225"), quota=1000)
    assert out["status"] == "ok"


def test_main_exits_nonzero_when_sweep_fails(env, monkeypatch):
    monkeypatch.setattr(mb, "_call", FakeDart({}, fail_on={"20261226": "020"}))
    monkeypatch.setattr(mb, "_is_maintenance_window", lambda now=None: False)
    (env / "_progress.json").write_text(json.dumps(_state(watermark="20261225")), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["x"])
    with pytest.raises(SystemExit) as e:
        mb.main()
    assert e.value.code == 1


def test_incremental_commit_force_adds_ignored_dir():
    """data/.gitignore 가 dart_kr_cache/ 를 무시한다 — -f 없이는 새 파일이 빠지고 워터마크만 올라간다."""
    src = open(mb.__file__, encoding="utf-8").read()
    assert '["git", "add", "-f", "data/dart_kr_cache/_meta/"]' in src
