-- 0032 — Email Outreach's deadline reminders ride the same keyed schedules as payment reminders (30-Nov-2026).
--
-- One reminder per person, the morning after their deadline, from a list the owner keeps in Email Outreach. It is a row in
-- email_enrolments with kind = 'reminder' and an ext_key of its own ('rem:...'), exactly like a payment ladder ('pay:...').
-- Only the allowed kinds change.

alter table email_enrolments drop constraint if exists email_enrolments_kind_check;
alter table email_enrolments add constraint email_enrolments_kind_check check (kind in ('outreach', 'payment', 'reminder'));
