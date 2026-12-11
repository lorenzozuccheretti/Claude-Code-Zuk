-- SF Radar schema, version 1. Timestamps are ISO-8601 UTC text.

CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  target TEXT NOT NULL,                 -- url or google news query
  tier INTEGER NOT NULL DEFAULT 2,
  enabled INTEGER NOT NULL DEFAULT 1,
  etag TEXT,
  last_modified TEXT,
  last_fetch_at TEXT,
  last_success_at TEXT,
  last_status TEXT,                     -- ok | not_modified | error
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_error TEXT
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running','ok','partial','failed')),
  items_fetched INTEGER NOT NULL DEFAULT 0,
  items_new INTEGER NOT NULL DEFAULT 0,
  items_duplicate INTEGER NOT NULL DEFAULT 0,
  items_analyzed INTEGER NOT NULL DEFAULT 0,
  llm_calls INTEGER NOT NULL DEFAULT 0,
  llm_input_tokens INTEGER NOT NULL DEFAULT 0,
  llm_output_tokens INTEGER NOT NULL DEFAULT 0,
  error TEXT
);

CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  guid TEXT NOT NULL,
  url TEXT NOT NULL,
  url_hash TEXT NOT NULL UNIQUE,        -- sha256(canonical url)
  title TEXT NOT NULL,
  title_hash TEXT NOT NULL,             -- sha256(normalised title): cross-source duplicates
  publisher TEXT,
  published_at TEXT,
  fetched_at TEXT NOT NULL,
  summary TEXT,
  content TEXT,
  prefilter_score INTEGER,
  status TEXT NOT NULL DEFAULT 'new'
    CHECK (status IN ('new','duplicate','filtered_out','analyzed','irrelevant','error')),
  duplicate_of INTEGER REFERENCES items(id),
  first_run_id INTEGER REFERENCES runs(id),
  UNIQUE (source_id, guid)
);
CREATE INDEX IF NOT EXISTS ix_items_status ON items(status);
CREATE INDEX IF NOT EXISTS ix_items_title_hash ON items(title_hash);
CREATE INDEX IF NOT EXISTS ix_items_published ON items(published_at);

CREATE TABLE IF NOT EXISTS analyses (
  item_id INTEGER PRIMARY KEY REFERENCES items(id),
  category TEXT NOT NULL CHECK (category IN ('NOVITA','DISMISSIONE_EOL','LICENSING_AI')),
  urgency TEXT NOT NULL CHECK (urgency IN ('ALTO','MEDIO','BASSO')),
  relevance_score INTEGER NOT NULL CHECK (relevance_score BETWEEN 0 AND 100),
  title_it TEXT NOT NULL,
  executive_summary TEXT NOT NULL,
  action_item TEXT NOT NULL,
  products TEXT,                        -- JSON array
  needs_verification INTEGER NOT NULL DEFAULT 0,  -- built from the headline only
  model TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  analyzed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS retirements (
  id INTEGER PRIMARY KEY,
  feature_key TEXT NOT NULL UNIQUE,
  feature_name TEXT NOT NULL,
  product_area TEXT,
  announced_at TEXT,
  retirement_date TEXT,
  enforcement_date TEXT,
  date_confidence TEXT NOT NULL CHECK (date_confidence IN ('confirmed','estimated','tbd')),
  status TEXT NOT NULL DEFAULT 'announced'
    CHECK (status IN ('announced','postponed','retired','cancelled')),
  impact TEXT,
  migration_path TEXT,
  first_item_id INTEGER REFERENCES items(id),
  last_item_id INTEGER REFERENCES items(id),
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_retirements_date ON retirements(retirement_date);

CREATE TABLE IF NOT EXISTS retirement_events (
  id INTEGER PRIMARY KEY,
  retirement_id INTEGER NOT NULL REFERENCES retirements(id),
  item_id INTEGER REFERENCES items(id),
  change_type TEXT NOT NULL CHECK (change_type IN ('created','date_changed','status_changed','info_updated')),
  old_value TEXT,
  new_value TEXT,
  observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS releases (
  release_name TEXT NOT NULL,           -- "Spring '27"
  scope TEXT NOT NULL,                  -- "Core", "Health Cloud", ...
  first_start TEXT NOT NULL,
  last_end TEXT NOT NULL,
  instances INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (release_name, scope)
);

CREATE TABLE IF NOT EXISTS deliveries (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  channel TEXT NOT NULL,                -- markdown | email | slack | teams
  item_id INTEGER REFERENCES items(id), -- NULL = the digest as a whole
  artifact TEXT,
  status TEXT NOT NULL CHECK (status IN ('sent','failed','skipped')),
  sent_at TEXT NOT NULL,
  error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_deliveries_item ON deliveries(channel, item_id) WHERE item_id IS NOT NULL;
