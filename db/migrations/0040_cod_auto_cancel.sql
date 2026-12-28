-- 0040_cod_auto_cancel.sql — cancel a cash-on-delivery order nobody confirmed (28-Dec-2026).
--
--   cod_settings   per workspace: on or off, how many hours of silence cancel an order, the address of the store's cancel endpoint (optional), and which template is the COD confirmation
--   cod_orders     one row each time the COD confirmation template is sent to a contact: still waiting ('pending'), the customer answered in any way ('replied'), or cancelled by silence
--
-- Safe to run more than once. Additive. Run after 0039.

create table if not exists cod_settings (
  tenant_id       uuid primary key references tenants(id),
  enabled         boolean not null default false,
  cancel_after_h  integer not null default 24 check (cancel_after_h between 1 and 168),
  cancel_url      text not null default '',
  template_name   text not null default 'cod_confirm_request',
  updated_at      timestamptz not null default now()
);

create table if not exists cod_orders (
  id            uuid primary key default gen_random_uuid(),
  tenant_id     uuid not null references tenants(id),
  contact_id    uuid not null references contacts(id) on delete cascade,
  template_name text not null,
  sent_at       timestamptz not null default now(),
  state         text not null default 'pending' check (state in ('pending', 'replied', 'auto_cancelled')),
  resolved_at   timestamptz,
  note          text
);
create index if not exists cod_orders_due_idx on cod_orders (state, sent_at) where state = 'pending';
create index if not exists cod_orders_tenant_idx on cod_orders (tenant_id, sent_at desc);

do $$
declare t text;
begin
  foreach t in array array['cod_settings', 'cod_orders'] loop
    execute format('alter table %I enable row level security', t);
    execute format('drop policy if exists wa_tenant_isolation on %I', t);
    execute format('create policy wa_tenant_isolation on %I for all to wa_app'
                   ' using (tenant_id = wa_current_tenant()) with check (tenant_id = wa_current_tenant())', t);
    execute format('grant select, insert, update, delete on %I to wa_app', t);
    execute format('revoke all on table %I from anon, authenticated', t);
    if exists (select 1 from pg_roles where rolname = 'service_role') then
      execute format('grant all on table %I to service_role', t);
    end if;
  end loop;
end $$;
