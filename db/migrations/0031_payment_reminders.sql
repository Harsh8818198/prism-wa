-- 0031 — payment reminders from the server (Email inquiry automation, 30-Nov-2026).
--
-- An unpaid invoice gets a reminder ladder (before the due date, on it, then firmer at +7 / +15 / +30 days) sent from the customer's own
-- mailbox with Prism closed. It rides on the Email Outreach engine (0030): the same mailboxes, pace, daily cap, Sent-folder copy, crash
-- safety and inbox reading. What is new:
--   * kind = 'payment' rows in email_enrolments, one per invoice, found again by ext_key (the desktop's invoice key), so a change on the
--     desktop (paid, part-paid, promise to pay, paused) replaces the ladder instead of starting a second one;
--   * the one-active-sequence-per-address rule is for outreach only: a customer with three unpaid invoices has three ladders;
--   * an attachment per ladder (the statement of account), sent with the rungs that ask for it, replaced on every sync.

alter table email_enrolments add column if not exists kind text not null default 'outreach';
alter table email_enrolments add column if not exists ext_key text;
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'email_enrolments_kind_check') then
    alter table email_enrolments add constraint email_enrolments_kind_check check (kind in ('outreach', 'payment'));
  end if;
end $$;

drop index if exists email_enrolments_one_active_idx;
create unique index if not exists email_enrolments_one_active_idx on email_enrolments (mailbox_id, lower(to_email))
  where state = 'active' and kind = 'outreach';
create unique index if not exists email_enrolments_ext_key_idx on email_enrolments (tenant_id, ext_key) where ext_key is not null;
create index if not exists email_enrolments_payment_idx on email_enrolments (tenant_id, lower(to_email)) where kind = 'payment';

create table if not exists email_enrolment_files (
  id            bigserial primary key,
  tenant_id     uuid not null references tenants(id),
  enrolment_id  uuid not null references email_enrolments(id) on delete cascade,
  name          text not null,
  mime          text not null default 'application/octet-stream',
  data          bytea not null
);
create index if not exists email_enrolment_files_idx on email_enrolment_files (enrolment_id);

do $$
begin
  execute 'alter table email_enrolment_files enable row level security';
  execute 'drop policy if exists wa_tenant_isolation on email_enrolment_files';
  execute 'create policy wa_tenant_isolation on email_enrolment_files for all to wa_app'
          ' using (tenant_id = wa_current_tenant()) with check (tenant_id = wa_current_tenant())';
  execute 'grant select, insert, update, delete on email_enrolment_files to wa_app';
  execute 'revoke all on table email_enrolment_files from anon, authenticated';
  execute 'grant usage, select on sequence email_enrolment_files_id_seq to wa_app';
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    execute 'grant all on table email_enrolment_files to service_role';
    execute 'grant usage, select on sequence email_enrolment_files_id_seq to service_role';
  end if;
end $$;
