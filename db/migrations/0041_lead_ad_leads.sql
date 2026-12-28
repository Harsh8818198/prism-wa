-- 0041_lead_ad_leads.sql — people who filled in a Facebook or Instagram lead form (28-Dec-2026).
--
--   lead_ad_leads   one row per form submission Meta told us about (leadgen webhook), with what the person typed, the ad and form it came from, and where it stands in Prism:
--                   'new' (not looked at), 'imported' (handed to Leads & Outreach by the app), 'dismissed'
--
-- Safe to run more than once. Additive. Run after 0040.

create table if not exists lead_ad_leads (
  id            uuid primary key default gen_random_uuid(),
  tenant_id     uuid not null references tenants(id),
  leadgen_id    text not null check (leadgen_id ~ '^[0-9]{5,30}$'),
  page_id       text not null default '',
  form_id       text not null default '',
  ad_id         text not null default '',
  ad_name       text not null default '',
  campaign_name text not null default '',
  name          text not null default '',
  email         text not null default '',
  phone         text not null default '',
  company       text not null default '',
  title         text not null default '',
  city          text not null default '',
  fields        jsonb not null default '{}'::jsonb,        -- every answer, as the form asked it: {"question key": "answer"}
  created_at    timestamptz not null default now(),        -- when the person submitted
  received_at   timestamptz not null default now(),
  state         text not null default 'new' check (state in ('new', 'imported', 'dismissed')),
  unique (tenant_id, leadgen_id)
);
create index if not exists lead_ad_leads_state_idx on lead_ad_leads (tenant_id, state, created_at desc);

do $$
declare t text;
begin
  foreach t in array array['lead_ad_leads'] loop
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
