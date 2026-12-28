-- 0036_comment_rules.sql — "comment to DM" on Instagram and Facebook (28-Dec-2026, docs/WHATSAPP_COMPETITOR_GAP.md, the Instagram and Facebook list).
--
--   comment_rules   what to do when a customer comments on a post, reel or ad: which comments (any, or ones with certain words), what to send privately (a "private reply",
--                   Meta allows one per comment, within 7 days), what to answer in public (one of a few sentences, chosen at random), and how many an hour at most
--   comment_log     every comment that was looked at and what happened to it (once per comment: the same comment delivered twice does nothing the second time)
--
-- Safe to run more than once. Additive. Run after 0035.

create table if not exists comment_rules (
  id             uuid primary key default gen_random_uuid(),
  tenant_id      uuid not null references tenants(id),
  name           text not null check (char_length(name) between 1 and 80),
  enabled        boolean not null default true,
  channel        text not null check (channel in ('instagram', 'messenger')),     -- messenger = the Facebook Page's posts
  account_id     uuid references social_accounts(id) on delete cascade,            -- null: every connected account of that channel
  match_mode     text not null default 'keywords' check (match_mode in ('any', 'keywords')),
  keywords       text[] not null default '{}',
  exclude_words  text[] not null default '{}',
  dm_text        text not null default '' check (char_length(dm_text) <= 1000),
  reply_texts    text[] not null default '{}',
  once_per_post  boolean not null default true,                                    -- one private message per person per post
  max_per_hour   integer not null default 100 check (max_per_hour between 1 and 750),
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);
create index if not exists comment_rules_tenant_idx on comment_rules (tenant_id, channel, enabled);

create table if not exists comment_log (
  id             uuid primary key default gen_random_uuid(),
  tenant_id      uuid not null references tenants(id),
  rule_id        uuid references comment_rules(id) on delete set null,
  channel        text not null,
  account_ext    text not null,
  comment_id     text not null,
  post_id        text not null default '',
  commenter_id   text not null default '',
  commenter_name text not null default '',
  text           text not null default '',
  status         text not null check (status in ('sent', 'replied', 'skipped', 'failed')),   -- sent = a private message went; replied = only the public answer did
  reason         text not null default '',
  at             timestamptz not null default now()
);
create unique index if not exists comment_log_comment_idx on comment_log (tenant_id, comment_id);
create index if not exists comment_log_tenant_at_idx on comment_log (tenant_id, at desc);
create index if not exists comment_log_person_idx on comment_log (tenant_id, channel, commenter_id, post_id) where status = 'sent';

do $$
declare t text;
begin
  foreach t in array array['comment_rules', 'comment_log'] loop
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
