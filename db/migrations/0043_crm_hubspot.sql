-- 0043_crm_hubspot.sql — send new contacts to HubSpot (28-Dec-2026).
--
--   crm_connections  one per workspace and provider: the HubSpot private-app token (encrypted), on or off, since when, and the last error
--   crm_links        which HubSpot contact a Prism contact became, so one person is never sent twice
--
-- Safe to run more than once. Additive. Run after 0042.

create table if not exists crm_connections (
  tenant_id     uuid not null references tenants(id),
  provider      text not null check (provider in ('hubspot')),
  token_enc     bytea not null,
  token_ver     integer not null,
  enabled       boolean not null default true,
  since         timestamptz not null default now(),
  last_error    text,
  last_ok_at    timestamptz,
  created_at    timestamptz not null default now(),
  primary key (tenant_id, provider)
);

create table if not exists crm_links (
  tenant_id    uuid not null references tenants(id),
  provider     text not null,
  contact_id   uuid not null references contacts(id) on delete cascade,
  external_id  text not null,
  synced_at    timestamptz not null default now(),
  primary key (tenant_id, provider, contact_id)
);

do $$
declare t text;
begin
  foreach t in array array['crm_connections', 'crm_links'] loop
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
