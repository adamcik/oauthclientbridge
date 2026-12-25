create table if not exists tokens(
  client_id text primary key,
  token blob,
  created_at integer,
  last_updated_at integer
);
-- TODO: Consider WITHOUT ROWID;?
create index if not exists tokens_created_at on tokens(created_at);

create table if not exists grant_stats(
  day text, -- UTC YYYY-MM-DD; NULL groups events with unknown dates.
  grants_issued integer not null default 0,
  invalidations_observed integer not null default 0
);

-- SQLite permits multiple NULLs in an ordinary unique index.
create unique index if not exists grant_stats_day on grant_stats(coalesce(day, ''));

-- Short-lived compatibility hints, independent of grant history and statistics.
create table if not exists unknown_client_retries(
  client_id text primary key,
  expires_at integer not null
);
create index if not exists unknown_client_retries_expiry on unknown_client_retries(expires_at);
