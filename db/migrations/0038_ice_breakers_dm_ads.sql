-- 0038_ice_breakers_dm_ads.sql — Instagram and Messenger ice breakers, and ads that open an Instagram or Messenger chat (28-Dec-2026).
--
--   social_accounts.ice_breakers            the tappable questions shown at the top of a new chat, as the owner wrote them: [{"id", "question", "reply"}] (at most 4);
--                                           "reply" is an optional ready answer sent when the question is tapped, else the flows and the AI agent answer it
--   social_accounts.ice_breakers_synced_at  when they were last accepted by Meta
--   ads.kind                                gains 'instagram_dm' and 'messenger_dm' (an ad whose button opens a chat on Instagram or Messenger)
--
-- Safe to run more than once. Additive. Run after 0037.

alter table social_accounts add column if not exists ice_breakers jsonb not null default '[]'::jsonb;
alter table social_accounts add column if not exists ice_breakers_synced_at timestamptz;

alter table ads drop constraint if exists ads_kind_check;
alter table ads add constraint ads_kind_check check (kind in ('ctwa', 'website', 'leadform', 'instagram_dm', 'messenger_dm'));
