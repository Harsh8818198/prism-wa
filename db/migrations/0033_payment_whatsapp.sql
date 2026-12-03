-- 0033 — payment reminders on WhatsApp, with a UPI QR (Email inquiry automation, phase 3, 1-Dec-2026).
--
-- A payment ladder (0031) can now also reach the customer on WhatsApp: a rung that says "wa": true is sent as the approved template
-- prism_payment_due (a QR in the header, a Pay by UPI button and two quick replies) from the workspace's WhatsApp number, on the same
-- date as its e-mail. The e-mail rungs and the WhatsApp rungs walk the same ladder, each with its own pointer, so one never holds the
-- other back. What is new on a ladder:
--   to_phone    the customer's WhatsApp number (digits, with the country code); null = e-mail only
--   wa_step     the last rung that went on WhatsApp (-1 = none); a rung at or below it is never sent again
--   wa_due_at   when the next WhatsApp rung is due (null = none left); the worker picks ladders by it
--   wa_note     why a WhatsApp rung could not go (no number connected, template not approved...), for the owner
--   upi         {vpa, name, amount_paise, note}: what the QR asks for
--   pay_token   the random name of the ladder's public pay page (/pay/<token>): it shows the QR and the UPI ID and names nobody else
-- and one row per WhatsApp rung that went (email_wa_sends), unique on (ladder, rung): the outbox's own idempotency key is the second lock.

alter table email_enrolments add column if not exists to_phone text;
alter table email_enrolments add column if not exists wa_step int not null default -1;
alter table email_enrolments add column if not exists wa_due_at timestamptz;
alter table email_enrolments add column if not exists wa_note text;
alter table email_enrolments add column if not exists upi jsonb;
alter table email_enrolments add column if not exists pay_token text;
create unique index if not exists email_enrolments_pay_token_idx on email_enrolments (pay_token) where pay_token is not null;
create index if not exists email_enrolments_wa_due_idx on email_enrolments (wa_due_at) where wa_due_at is not null;
create index if not exists email_enrolments_phone_idx on email_enrolments (tenant_id, to_phone) where to_phone is not null;

create table if not exists email_wa_sends (
  id            bigserial primary key,
  tenant_id     uuid not null references tenants(id),
  enrolment_id  uuid not null references email_enrolments(id) on delete cascade,
  step          int not null,
  outbox_id     uuid,
  at            timestamptz not null default now(),
  unique (enrolment_id, step)
);

do $$
begin
  execute 'alter table email_wa_sends enable row level security';
  execute 'drop policy if exists wa_tenant_isolation on email_wa_sends';
  execute 'create policy wa_tenant_isolation on email_wa_sends for all to wa_app'
          ' using (tenant_id = wa_current_tenant()) with check (tenant_id = wa_current_tenant())';
  execute 'grant select, insert, update, delete on email_wa_sends to wa_app';
  execute 'revoke all on table email_wa_sends from anon, authenticated';
  execute 'grant usage, select on sequence email_wa_sends_id_seq to wa_app';
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    execute 'grant all on table email_wa_sends to service_role';
    execute 'grant usage, select on sequence email_wa_sends_id_seq to service_role';
  end if;
end $$;
