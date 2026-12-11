-- Charger availability recorder: database schema
-- Paste this whole file into Supabase > SQL Editor > New query, then press Run.
-- Safe to run more than once.

-- One row per charging location (a DOT-NL "feature").
create table if not exists chargers (
    id               text primary key,          -- DOT-NL feature id, e.g. NL-QPA-D391C55A-...
    cpo_id           text,
    operator_name    text,
    owner_name       text,
    address          text,
    lat              double precision not null,
    lon              double precision not null,
    country          text,
    max_power_kw     real,                      -- highest power of any connector here
    has_dc           boolean not null default false,
    in_amsterdam     boolean not null default false,
    is_fast          boolean not null default false,  -- 50 kW or more, or DC
    is_motorway      boolean,                   -- filled in later (near a snelweg / verzorgingsplaats)
    first_seen       timestamptz not null default now(),
    last_seen        timestamptz not null default now()
);
create index if not exists chargers_fast_idx on chargers (is_fast) where is_fast;
create index if not exists chargers_ams_idx  on chargers (in_amsterdam) where in_amsterdam;

-- One row per group of identical connectors at a location
-- (DOT-NL reports availability as "2 of 8 Type 2 sockets at 11 kW are free").
create table if not exists connector_groups (
    id               serial primary key,
    charger_id       text not null references chargers(id) on delete cascade,
    connector_type   text not null,             -- IEC_62196_T2, IEC_62196_T2_COMBO (CCS), CHADEMO ...
    connector_format text not null default '',  -- SOCKET / CABLE
    power_type       text not null default '',  -- AC1, AC3, DC
    power_max_w      real not null default 0,
    total            smallint not null default 0,
    unique (charger_id, connector_type, connector_format, power_type, power_max_w)
);

-- Change log: a row is written ONLY when the number of free connectors changes.
-- "Nothing written" means "no change", as long as poll_runs shows the recorder was running.
create table if not exists availability_events (
    group_id     integer     not null references connector_groups(id) on delete cascade,
    observed_at  timestamptz not null,          -- when our poll saw the new value
    available    smallint    not null,
    total        smallint    not null,
    source_updated_at timestamptz,              -- the location's last_updated in DOT-NL
    primary key (group_id, observed_at)
);
create index if not exists availability_events_time_idx on availability_events (observed_at);

-- Current state per connector group (what the app shows as "free right now").
create table if not exists latest_state (
    group_id     integer primary key references connector_groups(id) on delete cascade,
    available    smallint    not null,
    total        smallint    not null,
    observed_at  timestamptz not null,          -- last poll that saw this group
    changed_at   timestamptz not null,          -- when the value last changed
    source_updated_at timestamptz
);

-- One row per run of the recorder. Used to spot gaps (GitHub sometimes delays or skips runs).
create table if not exists poll_runs (
    id              bigserial primary key,
    started_at      timestamptz not null,
    finished_at     timestamptz,
    ok              boolean,
    requests        integer,
    features_seen   integer,                    -- all of NL
    groups_tracked  integer,                    -- fast chargers + Amsterdam
    events_written  integer,
    error           text
);
create index if not exists poll_runs_started_idx on poll_runs (started_at);

-- The map tiles the recorder fetches. Worked out automatically: dense areas get smaller tiles
-- because the API returns at most 1000 locations per request.
create table if not exists scan_tiles (
    min_lon double precision not null,
    min_lat double precision not null,
    max_lon double precision not null,
    max_lat double precision not null,
    last_count integer,
    primary key (min_lon, min_lat, max_lon, max_lat)
);

-- Handy views ---------------------------------------------------------------

-- Live status per location, joined up.
create or replace view charger_status_now with (security_invoker = true) as
select c.id, c.operator_name, c.address, c.lat, c.lon, c.is_fast, c.in_amsterdam, c.max_power_kw,
       sum(s.available)::int as available, sum(s.total)::int as total,
       max(s.changed_at) as last_change, max(s.observed_at) as last_seen
from chargers c
join connector_groups g on g.charger_id = c.id
join latest_state s on s.group_id = g.id
group by c.id;

-- Recorder health: runs per hour in the last 2 days (should be about 6 per hour).
create or replace view recorder_health with (security_invoker = true) as
select date_trunc('hour', started_at) as hour,
       count(*) as runs, count(*) filter (where ok) as ok_runs,
       sum(events_written) as events, max(groups_tracked) as groups_tracked
from poll_runs
where started_at > now() - interval '2 days'
group by 1 order by 1 desc;

-- Database size, to keep an eye on the 500 MB free limit.
create or replace view storage_usage with (security_invoker = true) as
select relname as table_name,
       pg_size_pretty(pg_total_relation_size(relid)) as size,
       pg_total_relation_size(relid) as bytes
from pg_catalog.pg_statio_user_tables
order by 3 desc;

-- Keep the data private: these tables are not readable through Supabase's public API.
-- The recorder connects directly to the database, so it is not affected.
alter table chargers            enable row level security;
alter table connector_groups    enable row level security;
alter table availability_events enable row level security;
alter table latest_state        enable row level security;
alter table poll_runs           enable row level security;
alter table scan_tiles          enable row level security;
revoke all on charger_status_now, recorder_health, storage_usage from anon, authenticated;
