-- viral-finder schema v1
-- Safe to re-run: "if not exists" / "create or replace" everywhere. No drop, no delete, no data lost.
-- Creates objects ONLY inside its own schema viral_finder: 2 tables, 2 views, 3 functions.
-- Nothing in "public", no extensions, nothing exposed to the public API.
-- Uninstall at any time: ask Claude to delete the viral_finder schema (it removes this schema only).

create schema if not exists viral_finder;
comment on schema viral_finder is 'viral-finder v1';

-- Accounts you track (one row per Instagram handle, lowercase, no @).
create table if not exists viral_finder.accounts (
  handle          text primary key,
  niche           text,
  active          boolean not null default true,
  added_at        timestamptz not null default now(),
  last_scraped_at timestamptz,
  last_reel_count integer
);

-- One row per Reel. Views are refreshed on every scrape (they only go up).
create table if not exists viral_finder.reels (
  shortcode     text primary key,             -- the code in instagram.com/reel/<shortcode>/
  handle        text not null references viral_finder.accounts (handle) on delete cascade,
  posted_at     date,
  views         bigint not null default 0,
  hook          text,                         -- first line of the caption, filled for outliers
  first_seen_at timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
create index if not exists reels_handle_posted_idx on viral_finder.reels (handle, posted_at desc);

-- Row Level Security on, no policy: even if someone exposes this schema to the API, nothing is readable.
alter table viral_finder.accounts enable row level security;
alter table viral_finder.reels enable row level security;

-- An account's "normal" views = MEDIAN views of its 30 latest Reels, skipping the 2 newest
-- (still gaining views). Median, not average: one viral hit doesn't move it.
-- Fewer than 5 usable Reels = no baseline (the account is left out of the ranking).
create or replace view viral_finder.account_baseline as
with ranked as (
  select handle, views,
         row_number() over (partition by handle order by posted_at desc nulls last, shortcode) as rn
  from viral_finder.reels
  where views > 0
)
select handle,
       percentile_cont(0.5) within group (order by views)::numeric as median_views,
       count(*)::int as sample_size
from ranked
where rn between 3 and 32
group by handle
having count(*) >= 5;

-- Outlier score = views / that account's median. 3.0 = this Reel did 3 times its usual views.
create or replace view viral_finder.outliers as
select r.handle,
       r.views,
       round(b.median_views)                          as median_views,
       round(r.views / nullif(b.median_views, 0), 1)  as multiple,
       'https://www.instagram.com/reel/' || r.shortcode || '/' as url,
       r.shortcode,
       r.posted_at,
       r.hook,
       r.first_seen_at
from viral_finder.reels r
join viral_finder.account_baseline b on b.handle = r.handle
join viral_finder.accounts a on a.handle = r.handle and a.active
where b.median_views > 0;

-- Loads one page of scraped Reels in a compact format:
--   {"handle": [["shortCode", views, "YYYY-MM-DD"], ...], "other_handle": [], ...}
-- A handle with an empty list is recorded as scraped with 0 Reels (private or wrong handle).
-- Upserts: new Reels are added, known Reels get their new view count. Returns 1 row per handle.
create or replace function viral_finder.load_reels(p jsonb, p_niche text default null)
returns table (handle text, reels_in_page integer, reels_stored integer)
language plpgsql
set search_path = ''
as $$
begin
  insert into viral_finder.accounts as a (handle, niche)
  select lower(ltrim(k, '@')), p_niche
  from jsonb_object_keys(p) k
  on conflict on constraint accounts_pkey do update
    set niche = coalesce(excluded.niche, a.niche);

  insert into viral_finder.reels as r (shortcode, handle, posted_at, views)
  select distinct on (e->>0)
         e->>0,
         lower(ltrim(j.key, '@')),
         nullif(left(e->>2, 10), '')::date,
         coalesce(nullif(e->>1, '')::numeric, 0)::bigint
  from jsonb_each(p) j
  cross join lateral jsonb_array_elements(j.value) e
  where coalesce(e->>0, '') <> ''
  on conflict on constraint reels_pkey do update set
    views      = greatest(excluded.views, r.views),
    posted_at  = coalesce(excluded.posted_at, r.posted_at),
    updated_at = now();

  update viral_finder.accounts a
     set last_scraped_at = now(),
         last_reel_count = jsonb_array_length(p -> k.key)
    from (select key from jsonb_each(p)) k
   where a.handle = lower(ltrim(k.key, '@'));

  return query
  select lower(ltrim(j.key, '@')),
         jsonb_array_length(j.value),
         (select count(*)::int from viral_finder.reels x where x.handle = lower(ltrim(j.key, '@')))
  from jsonb_each(p) j;
end;
$$;

-- Saves hook lines: {"shortCode": "first line of the caption", ...}. Returns how many were saved.
create or replace function viral_finder.set_hooks(p jsonb)
returns integer
language sql
set search_path = ''
as $$
  with u as (
    update viral_finder.reels r
       set hook = left(regexp_replace(h.value, '\s+', ' ', 'g'), 140)
      from jsonb_each_text(p) h
     where r.shortcode = h.key
    returning 1
  )
  select count(*)::int from u;
$$;

-- The ranking Claude shows you. Outliers first seen in the last p_new_hours are flagged as new.
create or replace function viral_finder.top_outliers(p_limit integer default 10, p_min_multiple numeric default 2, p_new_hours integer default 2)
returns table (handle text, views bigint, median_views numeric, multiple numeric, url text, shortcode text, posted_at date, hook text, is_new boolean)
language sql
stable
set search_path = ''
as $$
  select o.handle, o.views, o.median_views, o.multiple, o.url, o.shortcode, o.posted_at, o.hook,
         o.first_seen_at > now() - make_interval(hours => p_new_hours)
  from viral_finder.outliers o
  where o.multiple >= p_min_multiple
  order by o.multiple desc, o.views desc
  limit p_limit;
$$;

-- Private by default: a Supabase project's public API roles get no access to this schema.
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'anon') then
    execute 'revoke all on schema viral_finder from anon';
    execute 'revoke all on all tables in schema viral_finder from anon';
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    execute 'revoke all on schema viral_finder from authenticated';
    execute 'revoke all on all tables in schema viral_finder from authenticated';
  end if;
end $$;

select 'viral_finder schema ready' as status;
