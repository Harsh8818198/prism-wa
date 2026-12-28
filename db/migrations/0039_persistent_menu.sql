-- 0039_persistent_menu.sql — the persistent menu on Instagram and Messenger chats (28-Dec-2026).
--
--   social_accounts.persistent_menu            the menu as the owner wrote it: [{"id", "title", "kind": "reply" | "link", "reply" | "url"}] (at most 5)
--   social_accounts.persistent_menu_synced_at  when Meta last accepted it
--
-- Safe to run more than once. Additive. Run after 0038.

alter table social_accounts add column if not exists persistent_menu jsonb not null default '[]'::jsonb;
alter table social_accounts add column if not exists persistent_menu_synced_at timestamptz;
