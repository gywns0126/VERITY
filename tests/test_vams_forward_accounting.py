from copy import deepcopy

import pytest

from api.vams import engine


def _portfolio(*holdings):
    return {"vams": {"cash": 1_000_000, "holdings": list(holdings)}}


def _holding(ticker="SYN"):
    return {
        "ticker": ticker, "name": ticker, "asset_class": "US_STOCK",
        "current_price": 20_000, "quantity": 10, "total_cost": 180_000,
    }


def _buy(ticker="SYN", asset_class="US_STOCK"):
    return {"type": "BUY", "ticker": ticker, "asset_class": asset_class,
            "quantity": 10, "date": "2026-05-01"}


def _sale(kind, quantity, total, date, **kwargs):
    return {"type": kind, "ticker": "SYN", "quantity": quantity, "total": total,
            "date": date, **kwargs}


def test_partial_retry_does_not_move_cash_or_repeat_order(monkeypatch):
    monkeypatch.setattr(engine, "_estimate_slippage", lambda *_: 0)
    holding = _holding()
    portfolio = _portfolio(holding)
    stale_holding = deepcopy(holding)
    history = [_buy()]
    target = {"exit_pct": 50}
    first = engine.execute_partial_sell(portfolio, holding, "target_1", target, history)
    assert first["sold_qty"] == 5
    assert holding["quantity"] == 5
    assert portfolio["vams"]["cash"] == 1_099_985
    assert history[1]["commission_krw"] == 15
    assert history[1]["asset_class"] == "US_STOCK"

    snapshot = deepcopy((portfolio, history, stale_holding))
    for candidate in (holding, stale_holding):
        retry = engine.execute_partial_sell(portfolio, candidate, "target_1", target, history)
        assert retry == {"target_id": "target_1", "sold_qty": 0, "status": "already_executed"}
    assert (portfolio, history, stale_holding) == snapshot


def test_buy_and_full_sale_record_actual_commission(monkeypatch):
    monkeypatch.setattr(engine, "_estimate_slippage", lambda *_: 0)
    monkeypatch.setattr(engine, "_apply_fractional_kelly", lambda amount, _: amount)
    monkeypatch.setattr(engine, "_apply_volatility_adj", lambda amount, _: (amount, {}))
    monkeypatch.setattr(engine, "_append_exit_log", lambda _: None)
    portfolio, history = _portfolio(), []
    stock = {"ticker": "000001", "name": "fixture", "price": 20_000}
    holding = engine.execute_buy(portfolio, stock, history, {"max_per_stock": 100_000})
    assert holding["quantity"] == 5
    assert holding["total_cost"] == 100_015
    assert history[0]["commission_krw"] == 15
    engine.execute_sell(portfolio, holding, "fixture", history)
    assert history[1]["commission_krw"] == 15
    assert history[1]["total"] == 99_985
    assert portfolio["vams"]["cash"] == 999_970


@pytest.mark.parametrize("asset_class", ["KR_STOCK", "US_STOCK", None])
def test_realized_cost_is_consistent_for_full_or_split_sale(asset_class):
    buy = _buy(asset_class=asset_class)
    full = _sale("SELL", 10, 200_000, "2026-05-03", pnl=1_000, asset_class=asset_class)
    partial = _sale("PARTIAL_SELL", 5, 100_000, "2026-05-02",
                    target_id="target_1", remaining_quantity=5, partial_pnl=500)
    duplicate = {**partial, "date": "2026-05-02 10:00", "remaining_quantity": 0}
    close = {**full, "quantity": 5, "total": 100_000, "pnl": 500}
    phantom = {**full, "date": "2026-05-04"}

    result_full = engine.compute_adjusted_return(_portfolio(), [buy, full])
    result_split = engine.compute_adjusted_return(
        _portfolio(), [buy, partial, duplicate, close, phantom]
    )
    assert result_split["deductions"] == result_full["deductions"]
    deductions = result_split["deductions"]
    assert deductions["spread_slippage_realized"] == 100
    assert deductions["sell_tax_realized"] == (400 if asset_class == "KR_STOCK" else 0)
    assert deductions["us_fx_cost_realized"] == (600 if asset_class == "US_STOCK" else 0)
    assumptions = result_split["assumptions"]
    assert assumptions["us_capital_gains_realized_pnl_krw"] == (1_000 if asset_class == "US_STOCK" else 0)
    assert assumptions["unclassified_realized_sales"] == (2 if asset_class is None else 0)
    assert assumptions["excluded_full_sales"] == 1
    assert assumptions["excluded_partial_sales"] == 1


def test_new_and_legacy_positions_preserve_running_remaining_quantity_ladder(monkeypatch):
    monkeypatch.setattr(engine, "_estimate_slippage", lambda *_: 0)
    monkeypatch.setattr(engine, "_apply_fractional_kelly", lambda value, _: value)
    monkeypatch.setattr(engine, "_apply_volatility_adj", lambda value, _: (value, {}))
    plan = {"target_1": {"price": 1_010, "exit_pct": 50},
            "target_2": {"price": 1_020, "exit_pct": 30}}
    p, h = _portfolio(), []
    stock = {"ticker": "000001", "name": "case", "price": 1000, "trade_plan": {"exit_targets": plan}}
    new = engine.execute_buy(p, stock, h, {"max_per_stock":100_000})
    assert new["entry_quantity"] == new["quantity"] == 100
    assert new["position_id"] == h[0]["position_id"]
    new["current_price"] = 1030
    fills = engine.check_partial_exit(p, new, h)
    assert [r["sold_qty"] for r in fills] == [50, 15]
    assert new["quantity"] == 35 and new["trailing_active"]
    assert all(r["position_id"] == new["position_id"] for r in h)
    assert engine.check_partial_exit(p, new, h) == []

    legacy = {**deepcopy(new), "quantity": 100, "exit_history": [], "total_cost": 100_000}
    del legacy["entry_quantity"], legacy["position_id"]
    old_fills = engine.check_partial_exit(_portfolio(legacy), legacy, [])
    assert [r["sold_qty"] for r in old_fills] == [50, 15]
    assert legacy["quantity"] == 35


def test_tier_cap_counts_new_fill_once_and_rejection_keeps_cash(monkeypatch):
    from api import config
    monkeypatch.setattr(config, "CAPITAL_3TIER_HARD_CAP_ENABLED", True)
    monkeypatch.setattr(engine, "_estimate_slippage", lambda *_: 0)
    monkeypatch.setattr(engine, "_apply_fractional_kelly", lambda a, _: a)
    monkeypatch.setattr(engine, "_apply_volatility_adj", lambda a, _: (a, {}))
    stock = {"ticker": "000001", "name": "fixture", "price": 20_000}
    for allowance, expected in [(100_014, False), (100_015, True)]:
        p, h = _portfolio(), []
        p["vams"]["tier_capital_allocation"] = dict.fromkeys(["conservative","moderate","aggressive"], allowance)
        prior = deepcopy(p)
        bought = engine.execute_buy(p,stock,h,{"max_per_stock":100_000})
        assert bool(bought) is expected
        if not expected:
            assert p == prior and h == []


def test_old_full_exit_cannot_close_another_lot_or_invent_a_quantity():
    from api.vams.trade_ledger import reconstruct
    events = [_buy(), _sale("SELL", 2, 100_000, "2026-05-02", pnl=10),
              {**_buy(), "date":"2026-05-03", "position_id":"new-lot"},
              _sale("SELL", 10, 190_000, "2026-05-04",pnl=-100),
              _sale("SELL", 10, 200_000, "2026-05-05",position_id="new-lot",pnl=100)]
    untouched = deepcopy(events)
    r = reconstruct(events)
    assert [row["reason"] for row in r["invalid_full_sales"]] == ["quantity_mismatch","position_id_mismatch"]
    assert len(r["unresolved_prior_positions"]) == 1 and not r["open_positions"]
    assert [row["pnl"] for row in r["episodes"]] == [100]
    assert events == untouched


def test_cost_window_uses_exact_reset_time_and_a_separate_opening_balance():
    reset="2026-05-17T14:12:07.968520+09:00"
    p=_portfolio()
    p["vams"]["reset_meta"]={"reset_at":reset}
    new_buy={**_buy(), "date":"2026-05-17 14:13","timestamp":"2026-05-17T05:13:00Z"}
    full=_sale("SELL",10,200_000,"2026-05-17 14:14",pnl=1000)
    previous=[_buy(), {**full,"timestamp":"2026-05-17T05:12:07Z"}]
    mixed=engine.compute_adjusted_return(p,previous+[new_buy,full])
    expected=engine.compute_adjusted_return(p,[new_buy,full])
    assert mixed["assumptions"]["outside_or_undated_cost_window_rows"] == 2
    assert mixed["deductions"] == expected["deductions"]
    # An older buy before a capital reset cannot validate an unmatched new sale.
    orphan=engine.compute_adjusted_return(p,[_buy(),full])
    assert orphan["assumptions"]["excluded_full_sales"] == 1
    assert orphan["deductions"]["us_fx_cost_realized"] == 0


def test_atomic_history_dump_failure_preserves_valid_generation(tmp_path, monkeypatch):
    import json
    old = b'[{"type":"BUY"}]'
    path = tmp_path/"history.json"
    path.write_bytes(old)
    initial_entries = set(tmp_path.iterdir())
    monkeypatch.setattr(engine,"VERITY_MODE","prod")
    monkeypatch.setattr(engine,"HISTORY_PATH",str(path))
    monkeypatch.setattr(engine,"DATA_DIR",str(tmp_path))
    def fail(value,stream,**_):
        stream.write("[")
        raise OSError(28,"synthetic full disk")
    with monkeypatch.context() as local:
        local.setattr(json,"dump",fail)
        with pytest.raises(OSError):
            engine.save_history([{"type":"SELL"}])
    assert path.read_bytes() == old and engine.load_history() == [{"type":"BUY"}]
    assert set(tmp_path.iterdir()) == initial_entries


def test_recovered_backup_and_empty_recommendations_preserve_correct_sources(tmp_path,monkeypatch):
    import json
    pf=tmp_path/"portfolio.json"
    rec=tmp_path/"recommendations.json"
    backup=tmp_path/"portfolio.json.bak"
    for name,value in {"VERITY_MODE":"prod","DATA_DIR":str(tmp_path),
                       "PORTFOLIO_PATH":str(pf),"RECOMMENDATIONS_PATH":str(rec),
                       "HISTORY_PATH":str(tmp_path/"history.json")}.items():
        monkeypatch.setattr(engine,name,value)
    backup.write_text('{"vams":{"cash":128}}')
    pf.write_text("[BROKEN")
    rec.write_text('[{"ticker":"OLD"}]')
    p = engine.load_portfolio()
    assert p["vams"]["cash"] == 128
    p["recommendations"]=[]
    engine.save_portfolio(p)
    assert json.loads(backup.read_text()) == {"vams":{"cash":128}}
    assert json.loads(rec.read_text()) == [] and engine.load_portfolio() == p


def test_forward_batch_disagreement_and_position_quantity_guard():
    holding={**_holding(),"position_id":"n"}
    p = _portfolio(holding)
    h=[{**_buy(),"position_id":"n","vams_batch_id":"batch"}]
    with pytest.raises(RuntimeError,match="세대"):
        engine._assert_exit_state_matches_ledger(p,h)
    p["vams"]["ledger_batch_id"]="batch"
    engine._assert_exit_state_matches_ledger(p,h)
    holding["quantity"]=9
    with pytest.raises(RuntimeError,match="SYN"):
        engine._assert_exit_state_matches_ledger(p,h)
    with pytest.raises(RuntimeError,match="세대"):
        engine._assert_exit_state_matches_ledger(p,[])


def test_dividend_entitlement_once_and_separate_old_state_on_save_error(tmp_path,monkeypatch):
    import json
    from datetime import datetime
    from api.collectors import dividend_kr, dividend_us
    from api.vams import currency_migration, holding_metadata_backfill, fx_hedge_regime, validation
    for name,value in {"VERITY_MODE":"prod","DATA_DIR":str(tmp_path),"HISTORY_PATH":str(tmp_path/"history.json")}.items():
        monkeypatch.setattr(engine,name,value)
    now=datetime.fromisoformat("2026-11-30T17:00:00+09:00")
    monkeypatch.setattr(engine,"now_kst",lambda:now)
    monkeypatch.setattr(engine,"_consume_pending_fx_hedge",lambda _:None)
    monkeypatch.setattr(currency_migration,"run",lambda _:{"converted":[],"unresolved":[]})
    monkeypatch.setattr(holding_metadata_backfill,"run",lambda _:{"filled":0})
    monkeypatch.setattr(fx_hedge_regime,"run",lambda *_:{})
    monkeypatch.setattr(validation,"compute_validation_report",lambda *_:{})
    kr={"ticker":"990001","ex_date":"2026-11-30","announced_amount_per_share":40,
        "confirmed_amount_per_share":50,"is_confirmed":True}
    us={"ticker":"TEST","ex_date":"2026-11-30","amount_per_share_usd":1,"is_confirmed":True}
    kr_today={**kr,"ticker":"990002"}
    monkeypatch.setattr(dividend_kr,"get_ex_dates_today",lambda tickers:[{**kr,"ex_date_estimated":True},
                        {**kr,"is_confirmed":False},kr,kr,kr_today])
    queried_us_days = []
    def lookup_us(tickers, market_date):
        queried_us_days.append(market_date)
        return [us,us]
    monkeypatch.setattr(dividend_us,"get_ex_dates_today",lookup_us)
    hs=[{"ticker":tk,"name":tk,"currency":currency,"quantity":2,"buy_date":buy,"buy_price":1000,
         "total_cost":2000,"current_price":1000,"entry_currency":currency}
        for tk,currency,buy in [("990001","KRW","2026-11-28"),("TEST","USD","2026-11-28"),("990002","KRW","2026-11-30")]]
    p=_portfolio(*hs)
    p["macro"]={"usd_krw":{"value":1300}}
    engine.save_history([{"ticker":h["ticker"],"type":"BUY","quantity":2,"date":h["buy_date"]} for h in hs])
    before=deepcopy(p)
    with monkeypatch.context() as failing:
        def full_disk(*_): raise OSError(28,"synthetic failure")
        failing.setattr(engine,"save_history",full_disk)
        with pytest.raises(OSError): engine.run_vams_cycle(p,[],{})
    assert p == before and len(engine.load_history()) == 3
    engine.run_vams_cycle(p,[],{})
    assert p["vams"]["cash"] == 1_002_700
    divs=[row for row in engine.load_history() if row["type"]=="DIVIDEND"]
    assert [(r["ticker"],r["total"]) for r in divs] == [("990001",100),("TEST",2600)]
    assert {r["vams_batch_id"] for r in divs} == {p["vams"]["ledger_batch_id"]}
    engine.run_vams_cycle(p,[],{})
    assert len(engine.load_history()) == 5 and p["vams"]["cash"] == 1_002_700
    monkeypatch.setattr(engine, "now_kst", lambda: datetime.fromisoformat("2026-12-01T02:00:00+09:00"))
    engine.run_vams_cycle(p, [], {})
    assert queried_us_days == ["2026-11-30"] * 4
    assert len(engine.load_history()) == 5 and p["vams"]["cash"] == 1_002_700


def test_automatic_reason_is_structured_and_stale_full_retry_moves_no_cash(monkeypatch):
    holding = _holding()
    p, rows, exits = _portfolio(holding), [], []
    monkeypatch.setattr(engine, "_append_exit_log", lambda _: pytest.fail("unexpected disk write"))
    result = engine.execute_sell(p, holding, "고정 손절 (-21.0% ≤ -20%) [profile_default]", rows,
                                 automatic_stop=True, exit_records=exits)
    assert result and rows[-1]["rule_id"] == "fixed_stop"
    assert exits[0]["is_stop_loss"] is True
    saved = deepcopy((p, rows))
    with pytest.raises(RuntimeError, match="stale holding"):
        engine.execute_sell(p, holding, "rule", rows, exit_records=exits)
    assert (p, rows) == saved and len(exits) == 1


def test_failed_portfolio_publish_cannot_overwrite_newer_ledger_pair(tmp_path,monkeypatch):
    import json
    pf, hist, rec = (tmp_path / name for name in ("portfolio.json","history.json","recommendations.json"))
    for name,value in {"VERITY_MODE":"prod","DATA_DIR":str(tmp_path),"HISTORY_PATH":str(hist),
                       "PORTFOLIO_PATH":str(pf),"RECOMMENDATIONS_PATH":str(rec)}.items():
        monkeypatch.setattr(engine,name,value)
    held = {"vams":{"holdings":[],"cash":100,"ledger_batch_id":"confirmed"}}
    hist.write_text('[{"vams_batch_id":"confirmed"}]')
    engine.save_portfolio(held)
    before=pf.read_bytes()
    with pytest.raises(RuntimeError,match="세대"):
        engine.save_portfolio({"vams":{"holdings":[],"cash":999}})
    assert pf.read_bytes()==before
