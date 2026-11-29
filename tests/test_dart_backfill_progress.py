"""Offline CLI and checkpoint contracts for the two DART backfills."""
import builtins
import json
import socket
import sys
from datetime import datetime, timezone

import pytest

from api.builders import dart_batch_builder as batch
from api.builders import dart_meta_backfill_builder as meta
from api.builders import dart_quarterly_backfill_builder as quarterly
from api.collectors import dart_fundamentals


NOW = datetime(2026, 11, 29, 10, tzinfo=timezone.utc)
CORP = "00111111"
OLD = "2024|11011"
NEW = "2025|11013"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external side effect")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(meta.subprocess, "run", forbidden)
    monkeypatch.setattr(meta, "_git_commit_and_push_incremental", lambda state: None)
    monkeypatch.setattr(meta.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(meta, "now_kst", lambda: NOW)
    monkeypatch.setattr(batch, "_now_kst", lambda: NOW)
    monkeypatch.setattr(quarterly, "_now_kst", lambda: NOW)


def test_new_quarter_waits_for_storage_and_reuses_original_timestamp(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    snapshots = tmp_path / "dart_quarterly_snapshots.jsonl"
    tickers = ["000001", "000002", "000003"]
    old_row = '{"ticker":"000001","quarter_end":"2024-12-31"}\n'
    snapshots.write_text(old_row)
    progress.write_text(json.dumps({
        "schema": "v3", "years": [2024], "universe": tickers, "skip_keys": [OLD],
        "cur_key": None, "ticker_idx": 0, "units_done": 3, "done": True,
    }))
    monkeypatch.setattr(quarterly, "PROGRESS_PATH", str(progress))
    monkeypatch.setattr(quarterly, "_target_years", lambda: [2024])
    monkeypatch.setattr(quarterly, "_periods", lambda: [
        {"year": "2025", "reprt_code": "11013"}, {"year": "2024", "reprt_code": "11011"}])
    monkeypatch.setattr(batch, "OUTPUT_PATH", str(tmp_path / "fundamentals.json"))
    monkeypatch.setattr(batch, "_fiscal_month", lambda ticker: "12")
    fund = {"source": "DART", "total_assets": 65, "report_date": "2025",
            "reprt_code": "11013", "collection_status": "reused",
            "last_successful_at": "2025-06-03T09:00:00+09:00"}
    monkeypatch.setattr(dart_fundamentals, "fetch_dart_fundamentals_batch",
                        lambda tickers, **kw: {tickers[0]: fund,
                                              tickers[1]: dict(fund, period_basis="unverified"),
                                              tickers[2]: {"source": "yfinance_fallback", "dart_outcome": "no_data"}})

    def fail_open(path, mode, *args, **kwargs):
        if mode == "a":
            raise OSError("synthetic full disk")
        return builtins.open(path, mode, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(batch, "open", fail_open, raising=False)
        assert quarterly.main() == 1
    paused = json.loads(progress.read_text())
    assert not paused["done"] and paused["skip_keys"] == [OLD]
    assert paused["ticker_idx"] == 0 and paused["units_done"] == 3
    assert snapshots.read_text() == old_row

    assert quarterly.main() == 0
    done = json.loads(progress.read_text())
    assert done["done"] and set(done["skip_keys"]) == {OLD, NEW}
    assert done["units_done"] == 6 and done["last_chunk_appended"] == 1
    rows = snapshots.read_text().splitlines()
    assert len(rows) == 2 and rows[0] + "\n" == old_row
    assert json.loads(rows[1])["last_successful_at"] == fund["last_successful_at"]
    assert quarterly.main() == 0
    assert snapshots.read_text().splitlines() == rows


@pytest.fixture
def filings(tmp_path, monkeypatch):
    monkeypatch.setattr(meta, "META_DIR", str(tmp_path))
    monkeypatch.setattr(meta, "PROGRESS_PATH", str(tmp_path / "progress.json"))
    monkeypatch.setattr(meta, "_get_kospi_kosdaq_corp_codes", lambda: [("000001", CORP)])
    return tmp_path / (CORP + ".jsonl")


def filing(number):
    return {"rcept_no": str(number), "report_nm": "분기보고서"}


def page(page_no, total_page, *numbers):
    return {"status": "000", "page_no": page_no, "total_page": total_page,
            "list": [filing(number) for number in numbers]}


def inject_provider(monkeypatch, replies):
    calls = []
    def call(endpoint, params, *, single_attempt):
        assert single_attempt
        calls.append((params["corp_code"], params["bgn_de"], int(params["page_no"])))
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(meta, "_call", call)
    return calls


@pytest.mark.parametrize("failure", [{"status": "020"}, {"status": "timeout"}, OSError("offline")])
def test_meta_page_failure_resumes_without_dropping_or_repeating_rows(filings, monkeypatch, failure):
    filings.write_text(json.dumps(filing(10)) + "\n")
    old_bytes = filings.read_bytes()
    calls = inject_provider(monkeypatch, [page(1, 2, 11), failure])
    state = meta.run_backfill(start_year=2025, end_year=2025)
    assert state["corp_codes_done"] == [] and state["current_page"] == 2
    assert state["current_year"] == 2025 and state["daily_call_count"] == 2
    assert [json.loads(row)["rcept_no"] for row in filings.read_text().splitlines()] == ["10", "11"]
    assert [c[-1] for c in calls] == [1, 2]

    retried = inject_provider(monkeypatch, [page(2, 2, 11, 12)])
    final = meta.run_backfill(start_year=2025, end_year=2025)
    assert [c[-1] for c in retried] == [2]
    assert final["corp_codes_done"] == [CORP] and final["total_calls"] == 3
    assert final["total_entries"] == 2 and filings.read_bytes().startswith(old_bytes)
    assert [json.loads(line)["rcept_no"] for line in filings.read_text().splitlines()] == ["10", "11", "12"]


def test_meta_quota_can_stop_between_pages_and_013_finishes_empty_year(filings, monkeypatch):
    calls = inject_provider(monkeypatch, [page(1, 2, 11), page(2, 2, 12), {"status": "013"}])
    state = meta.run_backfill(max_calls=1, start_year=2024, end_year=2025)
    assert state["daily_call_count"] == 1 and state["current_page"] == 2
    assert state["corp_codes_done"] == []
    final = meta.run_backfill(max_calls=3, start_year=2024, end_year=2025)
    assert final["corp_codes_done"] == [CORP] and final["total_entries"] == 2
    assert calls == [(CORP, "20240101", 1), (CORP, "20240101", 2), (CORP, "20250101", 1)]


def test_meta_cli_reports_first_page_failure_as_retryable(filings, monkeypatch, capsys):
    inject_provider(monkeypatch, [{"status": "020"}])
    monkeypatch.setattr(sys, "argv", ["dart_meta_backfill_builder", "--start-year", "2025", "--end-year", "2025"])
    meta.main()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "retry_pending"
    assert out["corp_codes_done"] == 0 and out["current_page"] == 1
    assert out["retry_reason"] == "020" and not filings.exists()


def test_quarterly_keeps_successes_when_other_tickers_timeout(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    monkeypatch.setattr(quarterly, "PROGRESS_PATH", str(progress))
    monkeypatch.setattr(quarterly, "CHUNK_TICKERS", 3)
    tickers = ["000001", "000002", "000003", "000004"]
    periods = [{"year": "2025", "reprt_code": "11013"}]
    p = {"units_done": 0, "skip_keys": [], "done": False}
    saved = []
    calls = []
    def fetch(tickers, **kwargs):
        calls.append(list(tickers))
        found = {tk: {"source": "DART", "total_assets": 1} for tk in tickers}
        if len(calls) == 1:
            found.pop("000001")
            found["000003"] = {"source": "error"}
        return found

    def append(snapshot):
        saved.extend(snapshot["fundamentals"])
        return len(snapshot["fundamentals"])

    monkeypatch.setattr(dart_fundamentals, "fetch_dart_fundamentals_batch", fetch)
    with pytest.raises(RuntimeError, match="incomplete ticker"):
        quarterly._process_chunk(p, periods, tickers, append)
    p = json.loads(progress.read_text())
    assert p["units_done"] == 1 and saved == ["000002"] and not p["done"]
    monkeypatch.setattr(quarterly, "CHUNK_TICKERS", 1)
    quarterly._process_chunk(p, periods, tickers, append)
    assert not p["done"]
    quarterly._process_chunk(p, periods, tickers, append)
    quarterly._process_chunk(p, periods, tickers, append)
    assert calls == [tickers[:3], ["000001"], ["000003"], ["000004"]]
    assert sorted(saved) == tickers and p["units_done"] == 4 and p["done"]


def test_metadata_rows_survive_interrupted_checkpoint_and_replay(filings, monkeypatch):
    calls = inject_provider(monkeypatch, [page(1, 1, 11), page(1, 1, 11)])
    save = meta._save_progress
    def fail_on_completion(state):
        if CORP in state["corp_codes_done"]:
            raise OSError("synthetic checkpoint failure")
        save(state)

    with monkeypatch.context() as failed:
        failed.setattr(meta, "_save_progress", fail_on_completion)
        with pytest.raises(OSError, match="checkpoint"):
            meta.run_backfill(start_year=2025, end_year=2025)
    prior_bytes = filings.read_bytes()
    paused = meta._load_progress()
    assert paused["current_page"] == 1 and paused["daily_call_count"] == 1
    final = meta.run_backfill(start_year=2025, end_year=2025)
    assert len(calls) == 2 and filings.read_bytes() == prior_bytes
    assert final["total_entries"] == 1 and final["total_calls"] == 2


def test_new_company_does_not_inherit_legacy_cursor(filings, monkeypatch):
    other = "00999999"
    state = meta._load_progress()
    state.update(current_corp_code=CORP, current_year=2025)
    meta._save_progress(state)
    monkeypatch.setattr(meta, "_get_kospi_kosdaq_corp_codes",
                        lambda: [("000000", other), ("000001", CORP)])
    calls = inject_provider(monkeypatch, [{"status": "013"} for _ in range(3)])
    final = meta.run_backfill(start_year=2024, end_year=2025)
    assert calls == [(CORP, "20250101", 1), (other, "20240101", 1), (other, "20250101", 1)]
    assert final["corp_codes_done"] == sorted([other, CORP])


def test_vanished_later_page_rechecks_year_and_deduplicates(filings, monkeypatch):
    calls = inject_provider(monkeypatch, [page(1, 2, 11), {"status": "013"}, page(1, 1, 11)])
    blocked = meta.run_backfill(start_year=2025, end_year=2025)
    assert not blocked["corp_codes_done"] and blocked["current_page"] == 1
    done = meta.run_backfill(start_year=2025, end_year=2025)
    assert done["corp_codes_done"] == [CORP] and done["total_entries"] == 1
    assert [c[-1] for c in calls] == [1, 2, 1]


def quarterly_input(tmp_path, monkeypatch, tickers):
    period = {"year": "2025", "reprt_code": "11013"}
    progress = tmp_path / "q-progress.json"
    progress.write_text(json.dumps({
        "schema": "v3", "years": [2025], "universe": tickers, "skip_keys": [],
        "cur_key": None, "ticker_idx": 0, "units_done": 0, "done": False,
    }))
    monkeypatch.setattr(quarterly, "PROGRESS_PATH", str(progress))
    monkeypatch.setattr(quarterly, "_target_years", lambda: [2025])
    monkeypatch.setattr(quarterly, "_periods", lambda: [period])
    monkeypatch.setattr(batch, "OUTPUT_PATH", str(tmp_path / "snapshot.json"))
    monkeypatch.setattr(batch, "_fiscal_cache", {tk: "12" for tk in tickers})
    return progress


def public_provider_boundaries(monkeypatch, statuses):
    """Real mapping lookup, collector, cache, batch, writer and CLI; stub HTTP and Yahoo inputs."""
    import requests
    from types import SimpleNamespace
    from api.collectors import dart_corp_code, yfinance_safe
    from api.observability import dart_metrics

    def get(url, params, **kwargs):
        assert url.endswith("/fnlttSinglAcntAll.json")
        corp, scope = params["corp_code"], params["fs_div"]
        calls.append((corp, scope))
        response = statuses[corp][scope]
        if isinstance(response, Exception):
            raise response
        payload = {"status": response}
        if response == "000":
            payload["list"] = [{"sj_div": "BS", "account_id": "ifrs-full_Assets",
                                "account_nm": "자산총계", "thstrm_amount": "100"}]
        return SimpleNamespace(text=json.dumps(payload), raise_for_status=lambda: None)

    calls = []
    monkeypatch.setattr(dart_corp_code, "_mapping_cache", {c[-6:]: c for c in statuses})
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(yfinance_safe, "yf_ticker", lambda _: SimpleNamespace(info={"trailingPE": 11}))
    monkeypatch.setattr(dart_metrics, "record_dart_call", lambda *args: None)
    return calls


def test_provider_to_quarterly_separates_no_data_failure_success_and_cache(tmp_path, monkeypatch):
    empty, mixed, transient, success = ["71000001", "71000002", "71000003", "71000004"]
    statuses = {empty: {"CFS": "013", "OFS": "013"},
                mixed: {"CFS": "020", "OFS": "013"},
                transient: {"CFS": OSError(), "OFS": "020"},
                success: {"CFS": "000"}}
    tickers = [c[-6:] for c in statuses]
    progress = quarterly_input(tmp_path, monkeypatch, tickers)
    calls = public_provider_boundaries(monkeypatch, statuses)
    assert quarterly.main() == 1
    state = json.loads(progress.read_text())
    assert not state["done"] and state["units_done"] == 2
    assert state["retry_tickers"] == [mixed[-6:], transient[-6:]]
    snapshots = tmp_path / "dart_quarterly_snapshots.jsonl"
    first = snapshots.read_bytes()
    assert json.loads(first)["ticker"] == success[-6:]
    assert sorted(calls) == sorted([(empty,"CFS"),(empty,"OFS"),(mixed,"CFS"),(mixed,"OFS"),
                                    (transient,"CFS"),(transient,"OFS"),(success,"CFS")])
    assert dart_fundamentals._fetch_one_dart_fundamentals(empty[-6:], "2025", "11013")["per"] == 11
    statuses[mixed]["CFS"] = "000"
    statuses[transient] = {"CFS": "013", "OFS": "013"}
    calls.clear()
    assert quarterly.main() == 0
    assert json.loads(progress.read_text())["done"]
    assert snapshots.read_bytes().startswith(first)
    assert len(snapshots.read_text().splitlines()) == 2
    assert sorted(calls) == sorted([(mixed, "CFS"), (transient, "CFS"), (transient, "OFS")])


def test_quarterly_cli_honors_one_remaining_unit_for_new_and_retry_work(tmp_path, monkeypatch, capsys):
    corps = ["72000001", "72000002", "72000003"]
    statuses = {c: {"CFS": "013", "OFS": "013"} for c in corps}
    tickers = [c[-6:] for c in corps]
    progress = quarterly_input(tmp_path, monkeypatch, tickers)
    calls = public_provider_boundaries(monkeypatch, statuses)
    monkeypatch.setattr(quarterly, "CHUNK_TICKERS", 3)
    monkeypatch.setattr(quarterly, "RUN_UNIT_CAP", 1)
    assert quarterly.main() == 0
    state = json.loads(progress.read_text())
    assert not state["done"] and state["ticker_idx"] == 1 and state["units_done"] == 1
    assert calls == [(corps[0], "CFS"), (corps[0], "OFS")]
    state.update(ticker_idx=3, retry_tickers=tickers[1:])
    progress.write_text(json.dumps(state))
    calls.clear()
    assert quarterly.main() == 0
    state = json.loads(progress.read_text())
    assert state["retry_tickers"] == [tickers[2]] and not state["done"] and state["units_done"] == 2
    assert calls == [(corps[1], "CFS"), (corps[1], "OFS")]
    assert quarterly.main() == 0
    assert json.loads(progress.read_text())["done"]
    assert "run_units=1" in capsys.readouterr().err


def test_metadata_one_budget_unit_allows_at_most_one_http_send(filings, monkeypatch):
    import requests
    from api.collectors import DartScout
    from api.observability import dart_metrics
    calls = []
    def send(self, request, **kwargs):
        calls.append(self.max_retries.total)
        raise requests.exceptions.ReadTimeout("synthetic")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(dart_metrics, "record_dart_call", lambda *args: None)
    unfinished = meta.run_backfill(max_calls=1, start_year=2025, end_year=2025)
    assert calls == [0] and unfinished["total_calls"] == 1 and not unfinished["corp_codes_done"]
    meta.run_backfill(max_calls=1, start_year=2025, end_year=2025)
    assert calls == [0]
    calls.clear()
    DartScout._call("list.json", {})
    assert calls == [3, 3, 3]  # other users retain the original retry policy


def test_legacy_fallback_is_deferred_and_legacy_positive_row_can_be_saved(tmp_path, monkeypatch):
    tickers = ["771101", "771102"]
    p = quarterly_input(tmp_path, monkeypatch, tickers)
    records = {tickers[0]: {"source": "DART", "total_assets": 1, "report_date": "2025",
                             "reprt_code": "11013"},
               tickers[1]: {"source": "yfinance_fallback", "per": 8}}
    monkeypatch.setattr(dart_fundamentals, "fetch_dart_fundamentals_batch",
                        lambda requested, **kwargs: {t: records[t] for t in requested})
    assert quarterly.main() == 1
    state = json.loads(p.read_text())
    assert state["units_done"] == 1 and state["retry_tickers"] == [tickers[1]]
    assert json.loads((tmp_path / "dart_quarterly_snapshots.jsonl").read_text())["ticker"] == tickers[0]


def test_noncalendar_principal_failure_retries_without_requesting_cached_financials(tmp_path, monkeypatch):
    import requests
    from api.collectors import dart_corp_code, yfinance_safe
    from api.observability import dart_metrics
    from types import SimpleNamespace
    corp, tk = "73555101", "555101"
    progress = quarterly_input(tmp_path, monkeypatch, [tk])
    monkeypatch.setattr(batch, "_fiscal_cache", {tk: "06"})
    monkeypatch.setattr(dart_corp_code, "_mapping_cache", {tk: corp})
    monkeypatch.setattr(yfinance_safe, "yf_ticker", lambda _: SimpleNamespace(info={}))
    monkeypatch.setattr(dart_metrics, "record_dart_call", lambda *_: None)
    common = {"corp_code": corp, "bsns_year": "2025", "reprt_code": "11013",
              "fs_div": "CFS", "rcept_no": "20250517000001"}
    asset = dict(common, sj_div="BS", account_id="ifrs-full_Assets", account_nm="자산총계",
                 thstrm_dt="2025.03.31 현재", thstrm_amount="100")
    pl = dict(common, sj_div="IS", account_nm="매출액", thstrm_amount="10",
              thstrm_dt="2025.01.01 ~ 2025.03.31")
    principal = [{"status": "020"}, {"status": "000", "list": [asset, pl]}]
    endpoints = []
    def get(url, params, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        endpoints.append(endpoint)
        reply = ({"status": "000", "list": [asset]} if endpoint == "fnlttSinglAcntAll.json"
                 else principal.pop(0))
        return SimpleNamespace(text=json.dumps(reply), json=lambda:reply, raise_for_status=lambda:None)
    monkeypatch.setattr(requests, "get", get)
    assert quarterly.main() == 1
    assert json.loads(progress.read_text())["retry_tickers"] == [tk]
    assert quarterly.main() == 0
    assert endpoints == ["fnlttSinglAcntAll.json", "fnlttSinglAcnt.json", "fnlttSinglAcnt.json"]
    assert json.loads((tmp_path / "dart_quarterly_snapshots.jsonl").read_text())["quarter_end"] == "2025-03-31"
