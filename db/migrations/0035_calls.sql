-- 0035_calls.sql — WhatsApp calling (27-Dec-2026, docs/WHATSAPP_COMPETITOR_GAP.md G2): customers ring the business on WhatsApp and a person answers in
-- the app; a person can ring a customer back once the customer has said yes.
--
--   calls             one call, either way: who, when, how it ended, how long, who took it. The inbound offer (SDP) is kept only until it is answered;
--                     the answer to an outbound call is kept until the app has applied it. A call is tied to a conversation, so merge and erase of a contact
--                     take its calls with it (the conversation is already handled by both).
--   call_permissions  whether a customer has said a business may call them (Meta's call_permission_request), per conversation
--
-- Safe to run more than once. Additive. Run after 0034.

create table if not exists calls (
  id              uuid primary key default gen_random_uuid(),
  tenant_id       uuid not null references tenants(id),
  conversation_id uuid not null references conversations(id) on delete cascade,
  number_id       uuid references phone_numbers(id) on delete set null,
  wa_call_id      text not null,
  direction       text not null check (direction in ('inbound', 'outbound')),
  status          text not null default 'ringing' check (status in ('ringing', 'answered', 'completed', 'missed', 'rejected', 'failed', 'cancelled')),
  agent_id        uuid references agents(id) on delete set null,         -- who answered, or who placed it
  offer_sdp       text,
  answer_sdp      text,
  started_at      timestamptz not null default now(),
  answered_at     timestamptz,
  ended_at        timestamptz,
  duration_s      integer,
  error           text,
  recording_id    text,
  transcript      text,
  summary         text
);
create unique index if not exists calls_wa_call_idx on calls (tenant_id, wa_call_id);
create index if not exists calls_conversation_idx on calls (conversation_id, started_at desc);
create index if not exists calls_tenant_started_idx on calls (tenant_id, started_at desc);

create table if not exists call_permissions (
  conversation_id uuid primary key references conversations(id) on delete cascade,
  tenant_id       uuid not null references tenants(id),
  state           text not null check (state in ('requested', 'granted', 'declined', 'revoked')),
  permanent       boolean not null default false,
  expires_at      timestamptz,
  updated_at      timestamptz not null default now()
);

do $$
declare t text;
begin
  foreach t in array array['calls', 'call_permissions'] loop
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
