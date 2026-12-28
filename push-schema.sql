-- Run once in the Supabase SQL Editor for the IPAWS Alert Monitoring Service.
-- These tables are accessed only by the Cloudflare Worker using its service-role secret.
create table if not exists public.push_subscriptions (
  id uuid primary key default gen_random_uuid(),
  endpoint text not null unique,
  subscription jsonb not null,
  states jsonb not null default '[]'::jsonb,
  categories jsonb not null default '["WEA","EAS","NWS"]'::jsonb,
  include_tests boolean not null default false,
  user_agent text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create table if not exists public.push_deliveries (
  id bigserial primary key,
  subscription_id uuid not null references public.push_subscriptions(id) on delete cascade,
  alert_key text not null,
  delivered_at timestamptz not null default now(),
  unique(subscription_id, alert_key)
);
create index if not exists push_deliveries_delivered_at_idx on public.push_deliveries(delivered_at);
alter table public.push_subscriptions enable row level security;
alter table public.push_deliveries enable row level security;
