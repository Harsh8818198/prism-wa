-- 0037_voice_agent.sql — the AI voice agent on WhatsApp calls (28-Dec-2026). Only for workspaces that buy the "AI voice agent" add-on and switch it on.
--
--   voice_agent_settings  one row per workspace: on or off, which AI agent's knowledge it speaks from, when it picks up (first, or when nobody has within N seconds),
--                         the language and voice it greets in, what it says first and when it hands over, how long a call may last, and a monthly minutes ceiling
--   calls.answered_by     'person' (the default) or 'ai'; calls.ai_seconds is how long the AI agent talked, which is what the monthly minutes are counted from
--
-- Safe to run more than once. Additive. Run after 0036.

create table if not exists voice_agent_settings (
  tenant_id           uuid primary key references tenants(id),
  enabled             boolean not null default false,
  agent_id            uuid references ai_agents(id) on delete set null,
  mode                text not null default 'first' check (mode in ('first', 'backup')),
  answer_after_s      integer not null default 15 check (answer_after_s between 0 and 25),
  language            text not null default 'en-IN',
  voice               text not null default 'priya',
  greeting            text not null default '',
  handoff_text        text not null default '',
  max_call_s          integer not null default 300 check (max_call_s between 30 and 900),
  monthly_minutes_cap integer check (monthly_minutes_cap is null or monthly_minutes_cap >= 0),
  updated_at          timestamptz not null default now()
);

alter table calls add column if not exists answered_by text not null default 'person';
alter table calls add column if not exists ai_seconds integer;
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'calls_answered_by_check') then
    alter table calls add constraint calls_answered_by_check check (answered_by in ('person', 'ai'));
  end if;
end $$;
create index if not exists calls_ai_month_idx on calls (tenant_id, started_at) where answered_by = 'ai';

do $$
declare t text;
begin
  foreach t in array array['voice_agent_settings'] loop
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
