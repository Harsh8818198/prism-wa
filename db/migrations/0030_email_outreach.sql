-- 0030_email_outreach.sql — e-mail sent from the server, so a send keeps going when the desktop app is closed (28/29-Nov-2026: Email Outreach's
-- "Send from the server").
--
--   email_mailboxes      a customer's own mailbox: where to send (SMTP) and read (IMAP), its password ENCRYPTED (vault.py), and how fast it may send
--                        (a gap between two mails plus a random extra, a daily cap, optionally hours and days)
--   email_blasts         one message to a list, as Email Outreach sends it: subject, text ({name} filled per person), when it starts, whether a
--                        copy goes into the mailbox's Sent folder, and whether it is sending, paused, done or stopped
--   email_blast_files    the files attached to a blast, kept until the blast is deleted
--   email_enrolments     one person on the list (a blast) — or in a sequence of several touches: what to send them, when, and how it ended
--   email_sends          every mail handed to the mail server, once per (person, touch): "sending" is written BEFORE the SMTP call, so a crash
--                        never sends the same mail twice
--   email_events         what happened, in order (sent, replied, bounced, said stop, failed, finished, stopped)
--   email_suppressions   addresses that must never be mailed again by this workspace (bounced, said stop)
--
-- Safe to run more than once. Additive. Run after 0029.

create table if not exists email_mailboxes (
  id                uuid primary key default gen_random_uuid(),
  tenant_id         uuid not null references tenants(id),
  address           text not null,
  from_name         text not null default '',
  smtp_host         text not null,
  smtp_port         integer not null check (smtp_port in (465, 587)),      -- Render blocks port 25 on every plan
  smtp_security     text not null check (smtp_security in ('ssl', 'starttls')),
  imap_host         text not null default '',                              -- '' = replies are not read, so a reply does not stop a sequence
  imap_port         integer not null default 993,
  username          text not null,
  secret_enc        bytea not null,
  secret_ver        integer not null,
  daily_cap         integer not null default 50 check (daily_cap between 0 and 100000),       -- 0 = no daily limit
  gap_seconds       integer not null default 10 check (gap_seconds between 1 and 3600),
  jitter_seconds    integer not null default 0 check (jitter_seconds between 0 and 3600),       -- a random 0..this on top of the gap
  start_hour        integer not null default 0 check (start_hour between 0 and 23),
  end_hour          integer not null default 24 check (end_hour between 1 and 24),
  skip_sundays      boolean not null default false,
  timezone          text not null default 'Asia/Kolkata',
  footer            text not null default '',
  enabled           boolean not null default true,
  last_sent_at      timestamptz,
  next_allowed_at   timestamptz,                                           -- the gap (and its random extra) ends here
  paused_until      timestamptz,                                           -- after the mail server refused the login or said slow down
  last_error        text,
  inbox_uidvalidity bigint,
  inbox_last_uid    bigint,
  inbox_checked_at  timestamptz,
  inbox_error       text,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now()
);
create unique index if not exists email_mailboxes_address_idx on email_mailboxes (tenant_id, lower(address));

create table if not exists email_blasts (
  id            uuid primary key default gen_random_uuid(),
  tenant_id     uuid not null references tenants(id),
  mailbox_id    uuid not null references email_mailboxes(id) on delete cascade,
  subject       text not null,
  body          text not null,
  list_name     text not null default '',
  copy_to_sent  boolean not null default true,
  state         text not null default 'sending' check (state in ('sending', 'paused', 'done', 'stopped')),
  start_at      timestamptz not null default now(),
  days          smallint[] not null default '{0,1,2,3,4,5,6}',            -- the days it may send on, Monday = 0, in its time zone
  start_hour    integer not null default 0 check (start_hour between 0 and 23),
  end_hour      integer not null default 24 check (end_hour between 1 and 24),
  timezone      text not null default 'Asia/Kolkata',
  bounce_pause_percent integer not null default 5 check (bounce_pause_percent between 0 and 100),   -- 0 = never pause for bounces
  one_click_unsubscribe boolean not null default true,                   -- RFC 8058: Gmail and Outlook show an Unsubscribe button
  stop_on_auto_reply boolean not null default true,                      -- an out-of-office stops that person's follow-ups
  paused_reason text,                                                    -- set when the server paused it itself (bounces)
  total         integer not null default 0,
  created_at    timestamptz not null default now(),
  finished_at   timestamptz,
  updated_at    timestamptz not null default now()
);
create index if not exists email_blasts_tenant_idx on email_blasts (tenant_id, created_at desc);

create table if not exists email_blast_files (
  id         bigserial primary key,
  tenant_id  uuid not null references tenants(id),
  blast_id   uuid not null references email_blasts(id) on delete cascade,
  name       text not null,
  mime       text not null default 'application/octet-stream',
  data       bytea not null
);
create index if not exists email_blast_files_blast_idx on email_blast_files (blast_id);

create table if not exists email_enrolments (
  id              uuid primary key default gen_random_uuid(),
  n               bigserial,                                             -- the order people were enrolled in: who goes first
  tenant_id       uuid not null references tenants(id),
  mailbox_id      uuid not null references email_mailboxes(id) on delete cascade,
  blast_id        uuid references email_blasts(id) on delete cascade,    -- null for a sequence
  sequence_name   text not null default '',
  to_email        text not null,
  to_name         text not null default '',
  company         text not null default '',
  steps           jsonb not null,                                        -- [{"after_days": 0, "subject": "...", "body": "..."}], written for this person
  next_step       integer not null default 0,
  next_due_at     timestamptz,
  state           text not null default 'active' check (state in ('active', 'done', 'stopped')),
  stop_reason     text,                                                  -- replied, auto_replied, bounced, said_stop, stopped_by_you, failed
  thread_id       text,                                                  -- the Message-ID of touch 1: later touches answer it, and a reply names it
  attempts        integer not null default 0,                            -- temporary failures of the touch now due
  reply_snippet   text,
  unsub_token     text unique,                                           -- the one-click unsubscribe link's token
  started_at      timestamptz not null default now(),
  finished_at     timestamptz,
  updated_at      timestamptz not null default now()
);
create unique index if not exists email_enrolments_one_active_idx on email_enrolments (mailbox_id, lower(to_email)) where state = 'active';
create index if not exists email_enrolments_due_idx on email_enrolments (mailbox_id, next_due_at) where state = 'active';
create index if not exists email_enrolments_tenant_idx on email_enrolments (tenant_id, updated_at desc);
create index if not exists email_enrolments_blast_idx on email_enrolments (blast_id, state);

create table if not exists email_sends (
  id            bigserial primary key,
  tenant_id     uuid not null references tenants(id),
  enrolment_id  uuid not null references email_enrolments(id) on delete cascade,
  mailbox_id    uuid not null references email_mailboxes(id) on delete cascade,
  step          integer not null,
  message_id    text not null,
  subject       text not null default '',
  state         text not null check (state in ('sending', 'sent', 'failed', 'unknown')),
  error         text,
  at            timestamptz not null default now(),
  unique (enrolment_id, step)
);
create index if not exists email_sends_mailbox_day_idx on email_sends (mailbox_id, at desc);
create index if not exists email_sends_message_idx on email_sends (message_id);

create table if not exists email_events (
  id            bigserial primary key,
  tenant_id     uuid not null references tenants(id),
  enrolment_id  uuid references email_enrolments(id) on delete set null,
  kind          text not null check (kind in ('sent', 'replied', 'bounced', 'said_stop', 'failed', 'finished', 'stopped')),
  to_email      text not null,
  step          integer,
  subject       text not null default '',
  detail        text not null default '',
  at            timestamptz not null default now()
);
create index if not exists email_events_tenant_idx on email_events (tenant_id, id);

create table if not exists email_suppressions (
  tenant_id   uuid not null references tenants(id),
  email       text not null,
  reason      text not null,
  at          timestamptz not null default now(),
  primary key (tenant_id, email)
);

do $$
declare t text;
begin
  foreach t in array array['email_mailboxes', 'email_blasts', 'email_blast_files', 'email_enrolments', 'email_sends', 'email_events', 'email_suppressions'] loop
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
  execute 'grant usage, select on sequence email_sends_id_seq to wa_app';
  execute 'grant usage, select on sequence email_enrolments_n_seq to wa_app';
  execute 'grant usage, select on sequence email_events_id_seq to wa_app';
  execute 'grant usage, select on sequence email_blast_files_id_seq to wa_app';
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    execute 'grant usage, select on sequence email_sends_id_seq to service_role';
    execute 'grant usage, select on sequence email_enrolments_n_seq to service_role';
    execute 'grant usage, select on sequence email_events_id_seq to service_role';
    execute 'grant usage, select on sequence email_blast_files_id_seq to service_role';
  end if;
end $$;
