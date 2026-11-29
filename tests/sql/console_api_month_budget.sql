-- Run only in a disposable DB with the portfolio budget and console migrations.
begin;
do $$
declare
    month_start date := date_trunc('month', now() at time zone 'UTC')::date;
    next_month date := (month_start + interval '1 month')::date;
    funds jsonb;
    k text := repeat('a',64);
    next_key text := repeat('b',64);
    old_key text := repeat('c',64);
    future_key text := repeat('d',64);
    old_day date := month_start - 1;
    old_nonce uuid;
begin
    if has_table_privilege('service_role','public.console_api_month_budget','UPDATE')
       or has_table_privilege('service_role','public.console_api_month_budget','INSERT')
       or has_function_privilege('anon','public.portfolio_ai_budget_reserve_v2(text[])','EXECUTE')
       or not has_function_privilege('service_role','public.portfolio_ai_budget_reserve_v2(text[])','EXECUTE') then
        raise exception 'budget privileges';
    end if;
    perform public.portfolio_ai_budget_import(pg_catalog.jsonb_build_array(
        pg_catalog.jsonb_build_object('key', old_key, 'day', old_day, 'reserved', 10000, 'settled', false)
    ));
    perform public.portfolio_ai_budget_enable(1, 10000);
    select reservation_id into old_nonce from public.portfolio_ai_budget_calls where key = old_key;
    insert into public.console_api_month_budget values ((month_start - interval '1 month')::date,0);
    if public.portfolio_ai_budget_reserve_v2(array[k])->>'status' <> 'budget-month-unverified' then
        raise exception 'carried unverified opening balance';
    end if;
    if exists (select 1 from public.portfolio_ai_budget_calls where key=k) then
        raise exception 'unfunded reservation persisted';
    end if;
    insert into public.console_api_month_budget values (month_start,99990001);
    if public.portfolio_ai_budget_reserve_v2(array[k])->>'status' <> 'budget-exhausted' then
        raise exception 'current cap omitted prior pending reservation';
    end if;
    update public.console_api_month_budget set other_exposure_micro_usd = 99980000
      where month_utc = month_start;
    funds := public.portfolio_ai_budget_reserve_v2(array[k]);
    if funds->>'status' <> 'reserved' then raise exception 'exact cap rejected'; end if;
    if public.portfolio_ai_budget_reserve_v2(array[k])->>'status' <> 'already-reserved' then
        raise exception 'duplicate reservation';
    end if;
    if public.portfolio_ai_budget_reserve_v2(array[next_key])->>'status' <> 'budget-exhausted' then
        raise exception 'outstanding request lost';
    end if;
    begin
        perform public.portfolio_ai_budget_reserve(array[next_key]);
        raise exception 'legacy caller bypass';
    exception when sqlstate 'P4102' then null;
    end;
    update public.console_api_month_budget set other_exposure_micro_usd = 20000000
      where month_utc = month_start;
    update public.console_api_month_budget set other_exposure_micro_usd = 101000000
      where month_utc = month_start;
    if (select other_exposure_micro_usd from public.console_api_month_budget where month_utc = month_start)
       is distinct from 101000000
       or public.portfolio_ai_budget_reserve_v2(array[next_key])->>'status' <> 'budget-exhausted'
       or exists (select 1 from public.portfolio_ai_budget_calls where key=next_key) then
        raise exception '$101 actual exposure was lost or allowed a paid reservation';
    end if;
    update public.console_api_month_budget set other_exposure_micro_usd = 99980000
      where month_utc = month_start;
    if public.portfolio_ai_budget_reserve_v2(array[next_key,old_key])->>'status' <> 'already-reserved' then
        raise exception 'old reservation alias may trigger a second call';
    end if;
    perform public.portfolio_ai_budget_settle(old_key,old_nonce,5000);
    if (select settled_day_utc from public.portfolio_ai_budget_calls where key = old_key)
        is distinct from (pg_catalog.clock_timestamp() at time zone 'UTC')::date then
        raise exception 'older reservation settled today lacked billing day';
    end if;
    if public.portfolio_ai_budget_settle(old_key,old_nonce,5000)->>'status' <> 'already-settled' then
        raise exception 'settlement is not idempotent';
    end if;
    begin
        perform public.portfolio_ai_budget_settle(old_key,old_nonce,4999);
        raise exception 'conflicting duplicate settlement accepted';
    exception when sqlstate '22023' then null;
    end;
    if public.portfolio_ai_budget_reserve_v2(array[next_key])->>'status' <> 'budget-exhausted' then
        raise exception 'older call settled in current month not counted';
    end if;
    update public.console_api_month_budget set other_exposure_micro_usd = 99985001
      where month_utc = month_start;
    if public.console_api_month_tracked(month_start) <> 20000
       or (select charge from public.portfolio_ai_budget_calls where key = old_key) <> 5000
       or public.portfolio_ai_budget_reserve_v2(array[next_key])->>'status' <> 'budget-exhausted' then
        raise exception 'console cap lost the older maximum or changed legacy charge';
    end if;
    perform public.portfolio_ai_budget_settle(k,(funds->>'reservation_id')::uuid,1);
    update public.console_api_month_budget set other_exposure_micro_usd = 99970000
      where month_utc = month_start;
    -- The reserve RPC always uses the live UTC date. Insert a synthetic row
    -- directly to exercise its exact insert trigger at the next-month date.
    begin
        insert into public.portfolio_ai_budget_calls(key, day, reserved, reservation_id)
            values (future_key, next_month, 10000, pg_catalog.gen_random_uuid());
        raise exception 'unverified future month accepted';
    exception when sqlstate 'P4101' then null;
    end;
    insert into public.console_api_month_budget values (next_month, 101000000);
    if public.portfolio_ai_budget_reserve_v2(array[next_key])->>'status' <> 'reserved' then
        raise exception 'future overage blocked an unrelated current month';
    end if;
    update public.console_api_month_budget set other_exposure_micro_usd = 101000000
      where month_utc = month_start;
    update public.console_api_month_budget set other_exposure_micro_usd = 99980000
      where month_utc = next_month;
    if public.console_api_month_tracked(next_month) <> 10000 then
        raise exception 'future month lost pending exposure or retained an earlier settled charge';
    end if;
    insert into public.portfolio_ai_budget_calls(key, day, reserved, reservation_id)
        values (future_key, next_month, 10000, pg_catalog.gen_random_uuid());
    if public.portfolio_ai_budget_reserve_v2(array[k])->>'status' <> 'already-settled' then
        raise exception 'settled key changed';
    end if;
    delete from public.console_api_month_budget where month_utc = month_start;
    if public.portfolio_ai_budget_reserve_v2(array[repeat('e',64)])->>'status' <> 'budget-month-unverified' then
        raise exception 'deleted monthly verification still authorized new reservations';
    end if;
end;
$$;
rollback;
