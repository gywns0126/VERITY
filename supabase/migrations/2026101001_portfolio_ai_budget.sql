-- Private, shared AI-call budget ledger. No prompt, response, or member identity
-- is stored here. Apply before enabling any caller-side Supabase integration.
begin;
set local lock_timeout = '5s';
set local statement_timeout = '15s';
select pg_catalog.pg_advisory_xact_lock(20261010, 1001);

create table public.portfolio_ai_budget_policy (
    singleton boolean primary key default true check (singleton),
    enabled boolean not null default false
);
insert into public.portfolio_ai_budget_policy(singleton, enabled) values (true, false);

create table public.portfolio_ai_budget_calls (
    key text primary key check (key ~ '^[0-9a-f]{64}$'),
    day date not null,
    reserved bigint not null check (reserved between 0 and 10000),
    charge bigint not null default 0 check (charge between 0 and 10000),
    reservation_id uuid not null,
    settled boolean not null default false,
    check (not settled or charge <= reserved),
    unique (reservation_id)
);

alter table public.portfolio_ai_budget_policy enable row level security;
alter table public.portfolio_ai_budget_calls enable row level security;
create policy portfolio_ai_budget_policy_service_read
    on public.portfolio_ai_budget_policy for select to service_role using (true);
create policy portfolio_ai_budget_calls_service_read
    on public.portfolio_ai_budget_calls for select to service_role using (true);
revoke all on public.portfolio_ai_budget_policy, public.portfolio_ai_budget_calls
    from public, anon, authenticated, service_role;
grant select on public.portfolio_ai_budget_policy, public.portfolio_ai_budget_calls to service_role;

create or replace function public.portfolio_ai_budget_reserve(p_keys text[])
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    v_key text;
    v_existing public.portfolio_ai_budget_calls%rowtype;
    v_today date;
    v_month_start date;
    v_month_total numeric;
    v_day_total numeric;
    v_reservation_id uuid;
begin
    if p_keys is null or pg_catalog.cardinality(p_keys) < 1 or pg_catalog.cardinality(p_keys) > 4
       or exists (select 1 from pg_catalog.unnest(p_keys) as k(value)
                  where value is null or value !~ '^[0-9a-f]{64}$')
       or (select pg_catalog.count(*) <> pg_catalog.count(distinct value)
           from pg_catalog.unnest(p_keys) as k(value)) then
        raise exception 'invalid_budget_keys' using errcode = '22023';
    end if;

    if not pg_catalog.pg_try_advisory_xact_lock(20261010, 1001) then
        raise exception 'portfolio_ai_budget_lock_busy' using errcode = '55P03';
    end if;
    if not coalesce((select enabled from public.portfolio_ai_budget_policy where singleton), false) then
        return pg_catalog.jsonb_build_object('status', 'disabled');
    end if;

    foreach v_key in array p_keys loop
        select * into v_existing from public.portfolio_ai_budget_calls where key = v_key;
        if found then
            return pg_catalog.jsonb_build_object(
                'status', case when v_existing.settled then 'already-settled' else 'already-reserved' end,
                'key', v_key
            );
        end if;
    end loop;

    v_today := (pg_catalog.clock_timestamp() at time zone 'UTC')::date;
    v_month_start := pg_catalog.date_trunc('month', v_today::timestamp)::date;
    select coalesce(pg_catalog.sum(case when settled then charge else reserved end), 0)
      into v_month_total
      from public.portfolio_ai_budget_calls
     where day >= v_month_start and day < (v_month_start + interval '1 month')::date;
    select coalesce(pg_catalog.sum(case when settled then charge else reserved end), 0)
      into v_day_total
      from public.portfolio_ai_budget_calls where day = v_today;
    if v_month_total + 10000 > 10000000 or v_day_total + 10000 > 300000 then
        return pg_catalog.jsonb_build_object('status', 'budget-exhausted');
    end if;

    v_reservation_id := pg_catalog.gen_random_uuid();
    insert into public.portfolio_ai_budget_calls(key, day, reserved, charge, reservation_id, settled)
        values (p_keys[1], v_today, 10000, 0, v_reservation_id, false);
    return pg_catalog.jsonb_build_object(
        'status', 'reserved', 'key', p_keys[1], 'reservation_id', v_reservation_id
    );
end;
$$;

create or replace function public.portfolio_ai_budget_settle(
    p_key text, p_reservation_id uuid, p_charged bigint
)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    v_existing public.portfolio_ai_budget_calls%rowtype;
begin
    if p_key is null or p_key !~ '^[0-9a-f]{64}$' or p_reservation_id is null
       or p_charged is null or p_charged < 0 or p_charged > 10000 then
        raise exception 'invalid_budget_settlement' using errcode = '22023';
    end if;
    if not pg_catalog.pg_try_advisory_xact_lock(20261010, 1001) then
        raise exception 'portfolio_ai_budget_lock_busy' using errcode = '55P03';
    end if;
    select * into v_existing from public.portfolio_ai_budget_calls where key = p_key;
    if not found or v_existing.reservation_id <> p_reservation_id then
        raise exception 'budget_reservation_mismatch' using errcode = '22023';
    end if;
    if v_existing.settled then
        if v_existing.charge <> p_charged then
            raise exception 'budget_settlement_conflict' using errcode = '22023';
        end if;
        return pg_catalog.jsonb_build_object('status', 'already-settled');
    end if;
    update public.portfolio_ai_budget_calls set charge = p_charged, settled = true where key = p_key;
    return pg_catalog.jsonb_build_object('status', 'settled');
end;
$$;

create or replace function public.portfolio_ai_budget_import(p_rows jsonb)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    v_row jsonb;
    v_key text;
    v_day date;
    v_reserved bigint;
    v_settled boolean;
    v_charge bigint;
    v_existing public.portfolio_ai_budget_calls%rowtype;
    v_count bigint := 0;
begin
    if p_rows is null or pg_catalog.jsonb_typeof(p_rows) <> 'array' then
        raise exception 'invalid_budget_import' using errcode = '22023';
    end if;
    if pg_catalog.jsonb_array_length(p_rows) > 10000 then
        raise exception 'invalid_budget_import' using errcode = '22023';
    end if;
    if not pg_catalog.pg_try_advisory_xact_lock(20261010, 1001) then
        raise exception 'portfolio_ai_budget_lock_busy' using errcode = '55P03';
    end if;
    if coalesce((select enabled from public.portfolio_ai_budget_policy where singleton), false) then
        raise exception 'budget_import_requires_disabled_policy' using errcode = '55000';
    end if;

    for v_row in select value from pg_catalog.jsonb_array_elements(p_rows) as e(value) loop
        v_count := v_count + 1;
        if pg_catalog.jsonb_typeof(v_row) <> 'object' then
            raise exception 'invalid_budget_import_row' using errcode = '22023';
        end if;
        if (select pg_catalog.count(*) from pg_catalog.jsonb_object_keys(v_row)) <> 4
           or not (v_row ?& array['key','day','reserved','settled']) then
            raise exception 'invalid_budget_import_row' using errcode = '22023';
        end if;
        if pg_catalog.jsonb_typeof(v_row->'key') <> 'string'
           or v_row->>'key' !~ '^[0-9a-f]{64}$'
           or pg_catalog.jsonb_typeof(v_row->'day') <> 'string'
           or v_row->>'day' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
           or pg_catalog.jsonb_typeof(v_row->'reserved') <> 'number'
           or v_row->>'reserved' !~ '^(0|[1-9][0-9]*)$'
           or pg_catalog.jsonb_typeof(v_row->'settled') <> 'boolean' then
            raise exception 'invalid_budget_import_row' using errcode = '22023';
        end if;
        begin
            v_key := v_row->>'key';
            v_day := (v_row->>'day')::date;
            v_reserved := (v_row->>'reserved')::bigint;
        exception when others then
            raise exception 'invalid_budget_import_row' using errcode = '22023';
        end;
        v_settled := (v_row->>'settled')::boolean;
        if v_reserved < 0 or v_reserved > 10000 then
            raise exception 'invalid_budget_import_row' using errcode = '22023';
        end if;
        -- Import omits historical charge and nonce. Conservatively retain the
        -- full reservation as charge for settled rows; unknown rows stay reserved.
        v_charge := case when v_settled then v_reserved else 0 end;
        insert into public.portfolio_ai_budget_calls(key, day, reserved, charge, reservation_id, settled)
            values (v_key, v_day, v_reserved, v_charge, pg_catalog.gen_random_uuid(), v_settled)
            on conflict (key) do nothing;
        select * into v_existing from public.portfolio_ai_budget_calls where key = v_key;
        if v_existing.day <> v_day or v_existing.reserved <> v_reserved
           or v_existing.settled <> v_settled or v_existing.charge <> v_charge then
            raise exception 'budget_import_conflict' using errcode = '22023';
        end if;
    end loop;
    return pg_catalog.jsonb_build_object('status', 'imported', 'count', v_count);
end;
$$;

create or replace function public.portfolio_ai_budget_enable(
    p_expected_count bigint, p_expected_total bigint
)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    v_count bigint;
    v_total numeric;
begin
    if p_expected_count is null or p_expected_count < 0
       or p_expected_total is null or p_expected_total < 0 then
        raise exception 'invalid_budget_enable_expectation' using errcode = '22023';
    end if;
    if not pg_catalog.pg_try_advisory_xact_lock(20261010, 1001) then
        raise exception 'portfolio_ai_budget_lock_busy' using errcode = '55P03';
    end if;
    select pg_catalog.count(*),
           coalesce(pg_catalog.sum(case when settled then charge else reserved end), 0)
      into v_count, v_total from public.portfolio_ai_budget_calls;
    if v_count <> p_expected_count or v_total <> p_expected_total then
        raise exception 'budget_enable_reconciliation_failed' using errcode = '22023';
    end if;
    update public.portfolio_ai_budget_policy set enabled = true where singleton;
    return pg_catalog.jsonb_build_object('status', 'enabled', 'count', v_count, 'total', v_total);
end;
$$;

revoke all on function public.portfolio_ai_budget_reserve(text[]) from public, anon, authenticated, service_role;
revoke all on function public.portfolio_ai_budget_settle(text,uuid,bigint) from public, anon, authenticated, service_role;
revoke all on function public.portfolio_ai_budget_import(jsonb) from public, anon, authenticated, service_role;
revoke all on function public.portfolio_ai_budget_enable(bigint,bigint) from public, anon, authenticated, service_role;
grant execute on function public.portfolio_ai_budget_reserve(text[]) to service_role;
grant execute on function public.portfolio_ai_budget_settle(text,uuid,bigint) to service_role;
grant execute on function public.portfolio_ai_budget_import(jsonb) to service_role;
grant execute on function public.portfolio_ai_budget_enable(bigint,bigint) to service_role;

do $$ begin
    if has_table_privilege('anon','public.portfolio_ai_budget_calls','SELECT')
       or has_table_privilege('authenticated','public.portfolio_ai_budget_calls','SELECT')
       or has_table_privilege('service_role','public.portfolio_ai_budget_calls','INSERT')
       or has_table_privilege('service_role','public.portfolio_ai_budget_calls','UPDATE')
       or has_table_privilege('service_role','public.portfolio_ai_budget_calls','DELETE')
       or has_table_privilege('anon','public.portfolio_ai_budget_policy','SELECT')
       or has_table_privilege('authenticated','public.portfolio_ai_budget_policy','SELECT')
       or has_table_privilege('service_role','public.portfolio_ai_budget_policy','INSERT')
       or has_table_privilege('service_role','public.portfolio_ai_budget_policy','UPDATE')
       or has_table_privilege('service_role','public.portfolio_ai_budget_policy','DELETE')
       or not has_table_privilege('service_role','public.portfolio_ai_budget_policy','SELECT')
       or not has_table_privilege('service_role','public.portfolio_ai_budget_calls','SELECT') then
        raise exception 'portfolio AI budget table privileges are unsafe';
    end if;
    if has_function_privilege('anon','public.portfolio_ai_budget_reserve(text[])','EXECUTE')
       or has_function_privilege('authenticated','public.portfolio_ai_budget_reserve(text[])','EXECUTE')
       or not has_function_privilege('service_role','public.portfolio_ai_budget_reserve(text[])','EXECUTE')
       or has_function_privilege('anon','public.portfolio_ai_budget_settle(text,uuid,bigint)','EXECUTE')
       or has_function_privilege('authenticated','public.portfolio_ai_budget_settle(text,uuid,bigint)','EXECUTE')
       or not has_function_privilege('service_role','public.portfolio_ai_budget_settle(text,uuid,bigint)','EXECUTE')
       or has_function_privilege('anon','public.portfolio_ai_budget_import(jsonb)','EXECUTE')
       or has_function_privilege('authenticated','public.portfolio_ai_budget_import(jsonb)','EXECUTE')
       or not has_function_privilege('service_role','public.portfolio_ai_budget_import(jsonb)','EXECUTE')
       or has_function_privilege('anon','public.portfolio_ai_budget_enable(bigint,bigint)','EXECUTE')
       or has_function_privilege('authenticated','public.portfolio_ai_budget_enable(bigint,bigint)','EXECUTE')
       or not has_function_privilege('service_role','public.portfolio_ai_budget_enable(bigint,bigint)','EXECUTE') then
        raise exception 'portfolio AI budget RPC privileges are unsafe';
    end if;
end $$;

commit;
