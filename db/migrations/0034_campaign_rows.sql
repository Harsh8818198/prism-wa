-- 0034_campaign_rows.sql — a campaign from a file may message one number once per row.
--
--   campaign_recipients.row_no   which row of the file this message is for. 0 for every
--                                other campaign, so "one message per person" still holds
--                                there: the key is (campaign, person, row).
--
-- Safe to run more than once. Run after 0009.

do $$
begin
  if to_regclass('public.campaign_recipients') is null then
    raise exception '0034_campaign_rows: campaign_recipients is missing. Run 0009_campaigns.sql first.';
  end if;
end $$;

alter table campaign_recipients add column if not exists row_no int not null default 0;

create unique index if not exists campaign_recipients_person_row_idx on campaign_recipients (campaign_id, contact_id, row_no);
alter table campaign_recipients drop constraint if exists campaign_recipients_campaign_id_contact_id_key;
