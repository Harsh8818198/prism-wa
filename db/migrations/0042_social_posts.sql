-- 0042_social_posts.sql — schedule an Instagram post, reel or story (28-Dec-2026).
--
--   social_posts        one scheduled or published post: which Instagram account, what (a picture, a reel or a story from the Media Library), the caption, when, and where it stands:
--                       'scheduled' -> 'processing' (Instagram is preparing the container) -> 'published' | 'failed' | 'cancelled'
--   public_media_links  a short-lived public address for one Media Library file, because Instagram fetches the file itself and so it must be reachable without signing in
--
-- Safe to run more than once. Additive. Run after 0041.

create table if not exists social_posts (
  id            uuid primary key default gen_random_uuid(),
  tenant_id     uuid not null references tenants(id),
  account_id    uuid not null references social_accounts(id) on delete cascade,
  kind          text not null check (kind in ('image', 'reel', 'story')),
  asset_id      uuid references media_assets(id) on delete set null,
  caption       text not null default '',
  scheduled_at  timestamptz not null,
  state         text not null default 'scheduled' check (state in ('scheduled', 'processing', 'published', 'failed', 'cancelled')),
  container_id  text,
  media_id      text,
  permalink     text,
  error         text,
  checks        integer not null default 0,
  next_check_at timestamptz,
  created_by    uuid,
  created_at    timestamptz not null default now(),
  published_at  timestamptz
);
create index if not exists social_posts_due_idx on social_posts (state, scheduled_at) where state in ('scheduled', 'processing');
create index if not exists social_posts_tenant_idx on social_posts (tenant_id, scheduled_at desc);

create table if not exists public_media_links (
  token       text primary key,
  tenant_id   uuid not null references tenants(id),
  asset_id    uuid not null references media_assets(id) on delete cascade,
  expires_at  timestamptz not null
);
create index if not exists public_media_links_expiry_idx on public_media_links (expires_at);

do $$
declare t text;
begin
  foreach t in array array['social_posts', 'public_media_links'] loop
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
