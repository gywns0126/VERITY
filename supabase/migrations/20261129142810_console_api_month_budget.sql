-- The existing portfolio ledger enforces its own smaller daily/monthly cap.
-- Before paid execution, the billing owner records the month's verified maximum
-- for all other API charges (including prior usage and outstanding exposure).
-- No seeded zero, public billing data or automatic approval on month rollover.
begin;

create table public.console_api_month_budget (
    month_utc date primary key check (extract(day from month_utc) = 1),
    other_exposure_micro_usd bigint not null check (other_exposure_micro_usd >= 0)
);
alter table public.console_api_month_budget enable row level security;
revoke all on public.console_api_month_budget from public, anon, authenticated, service_role;

alter table public.portfolio_ai_budget_calls add column settled_day_utc date;

-- The caller holds the same mutex as the original reserve and settle RPCs.
-- Pending calls may reach the provider after rollover, and a settled older
-- reservation may be charged in the current month. Until invoice reconciliation,
-- use the full reservation instead of the legacy estimated settlement charge.
-- Each row counts once per affected month.
create function public.console_api_month_tracked(p_month date) returns numeric
language sql volatile set search_path = '' as $$
    select coalesce(sum(reserved), 0)
      from public.portfolio_ai_budget_calls
     where not settled
        or (day >= p_month and day < p_month + interval '1 month')
        or (settled_day_utc >= p_month and settled_day_utc < p_month + interval '1 month')
$$;
revoke all on function public.console_api_month_tracked(date) from public, anon, authenticated, service_role;

create function public.console_api_month_lock() returns void
language plpgsql set search_path = '' as $$
begin
    -- Reads after taking the lock must see a concurrent transaction's commit.
    if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
        raise exception using errcode = 'P4103', message = 'API month budget requires read committed';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(20261010, 1001);
end;
$$;
revoke all on function public.console_api_month_lock() from public, anon, authenticated, service_role;

create function public.console_lock_api_month_adjustment() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
    -- Record the owner's verified exposure even when it is over the ceiling.
    -- Dropping that update would leave a stale lower balance for new reserves.
    perform public.console_api_month_lock();
    if tg_op = 'DELETE' then
        return old;
    end if;
    return new;
end;
$$;
revoke all on function public.console_lock_api_month_adjustment()
    from public, anon, authenticated, service_role;
create trigger console_lock_api_month_adjustment before insert or update or delete on public.console_api_month_budget
    for each row execute function public.console_lock_api_month_adjustment();

create function public.console_record_api_settlement_day() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
    if new.settled and not old.settled then
        perform public.console_api_month_lock();
        new.settled_day_utc := (pg_catalog.clock_timestamp() at time zone 'UTC')::date;
    end if;
    return new;
end;
$$;
revoke all on function public.console_record_api_settlement_day()
    from public, anon, authenticated, service_role;
create trigger console_record_api_settlement_day before update of settled on public.portfolio_ai_budget_calls
    for each row execute function public.console_record_api_settlement_day();

create function public.console_guard_api_reservation() returns trigger
language plpgsql security definer set search_path = '' as $$
declare
    month_start date := pg_catalog.date_trunc('month', new.day::timestamp)::date;
    other_exposure bigint;
begin
    -- Reuse the reserve/settle lock, including for callers of the original RPC.
    perform public.console_api_month_lock();
    -- The historical import RPC is only available while issuance is disabled.
    if not exists (select 1 from public.portfolio_ai_budget_policy where singleton and enabled) then
        return new;
    end if;
    -- Owner changes acquire the same advisory lock. A row lock here would
    -- reverse the lock order of an UPDATE whose row is already locked.
    select other_exposure_micro_usd into other_exposure
      from public.console_api_month_budget where month_utc = month_start;
    if not found then
        raise exception using errcode = 'P4101', message = 'API month budget not reconciled';
    end if;
    if other_exposure + public.console_api_month_tracked(month_start) + new.reserved > 100000000 then
        raise exception using errcode = 'P4102', message = 'API month budget exhausted';
    end if;
    return new;
end;
$$;
revoke all on function public.console_guard_api_reservation() from public, anon, authenticated, service_role;
create trigger console_guard_api_reservation before insert on public.portfolio_ai_budget_calls
    for each row execute function public.console_guard_api_reservation();

-- The versioned route lets a new worker fail closed before this migration is applied.
create function public.portfolio_ai_budget_reserve_v2(p_keys text[]) returns jsonb
language plpgsql security definer set search_path = '' as $$
begin
    return public.portfolio_ai_budget_reserve(p_keys);
exception
    when sqlstate 'P4101' then return pg_catalog.jsonb_build_object('status', 'budget-month-unverified');
    when sqlstate 'P4102' then return pg_catalog.jsonb_build_object('status', 'budget-exhausted');
end;
$$;
revoke all on function public.portfolio_ai_budget_reserve_v2(text[]) from public, anon, authenticated, service_role;
grant execute on function public.portfolio_ai_budget_reserve_v2(text[]) to service_role;
commit;
