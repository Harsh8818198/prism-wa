-- 0034_social_channels.sql — Instagram and Facebook Messenger chats in the same inbox as WhatsApp (27-Dec-2026, docs/WHATSAPP_COMPETITOR_GAP.md G1 and G8).
--
--   social_accounts      one connected Facebook Page (Messenger) or Instagram professional account: its id, the Page it belongs to, and the Page access
--                        token, ENCRYPTED (vault.py). `kind` + `external_id` is unique across the whole service, because a webhook names only the account
--                        and the gateway must find the workspace from it.
--   contact_identities   may now hold a person's Instagram-scoped id or Page-scoped id (kind 'instagram' / 'messenger'), so a social contact is merged
--                        and erased by the same code as a WhatsApp one. There is no separate contact table for them.
--
-- A conversation of a social contact has conversations.channel = 'instagram' | 'messenger'; the account it came through is kept in
-- conversations.external_thread_id (an existing column) so a reply leaves from the right account.
--
-- Safe to run more than once. Additive. Run after 0033.

alter table contact_identities drop constraint if exists contact_identities_kind_check;
alter table contact_identities add constraint contact_identities_kind_check
  check (kind in ('phone', 'bsuid', 'parent_bsuid', 'instagram', 'messenger'));

create table if not exists social_accounts (
  id            uuid primary key default gen_random_uuid(),
  tenant_id     uuid not null references tenants(id),
  kind          text not null check (kind in ('instagram', 'messenger')),
  external_id   text not null check (external_id ~ '^[0-9]{5,25}$'),     -- the Page id (Messenger) or the Instagram account id
  page_id       text not null check (page_id ~ '^[0-9]{5,25}$'),         -- the Page every message is sent through
  name          text not null default '',
  username      text not null default '',                                -- the Instagram handle, shown only
  token_enc     bytea not null,
  token_ver     integer not null,
  status        text not null default 'active' check (status in ('active', 'needs_attention')),
  last_error    text,
  connected_at  timestamptz not null default now()
);
create unique index if not exists social_accounts_kind_external_idx on social_accounts (kind, external_id);
create index if not exists social_accounts_tenant_idx on social_accounts (tenant_id, kind);

do $$
declare t text;
begin
  foreach t in array array['social_accounts'] loop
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
