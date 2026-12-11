# SF Radar

Salesforce ecosystem intelligence & alerting pipeline: news, retirements,
licensing and security advisories, summarised for a Practice / Delivery
Manager and delivered by email. Runs on free infrastructure (GitHub Actions,
GitHub Models, Gmail SMTP).

Status: **phases 2 (ingestion, deduplication) and 3 (pre-filter, LLM analysis,
retirements register) done**; phase 4 (email delivery, schedule) next. Design: `docs/PHASE1_ARCHITECTURE.md`.

## Run

```bash
cd sf_radar
pip install -e '.[dev]'
python -m sf_radar ingest            # read every enabled source, store new items
python -m sf_radar ingest --source trust_messages
python -m sf_radar sources           # health of each source (failures, last success)
python -m sf_radar stats             # counts and latest new items
python -m sf_radar releases          # upcoming major release windows (Trust API)
python -m sf_radar analyze           # pre-filter, then classify and summarise queued items
python -m sf_radar run               # ingest + analyze
python -m sf_radar deadlines         # retirements register, soonest first
python -m pytest                     # offline tests (fixtures, mocked network)
```

Settings come from the environment: `SF_RADAR_DB` (default `data/sf_radar.db`),
`SF_RADAR_SOURCES` (default `config/sources.yaml`), `SF_RADAR_LOG_LEVEL`,
`SF_RADAR_LOG_JSON=1`.

## Analysis

1. **Pre-filter** (`config/keywords.yaml`): keyword scoring by source tier; drops
   clear noise (stock news, job posts, Help pages whose title carries no signal).
2. **LLM**, in batches of 5 with a strict JSON schema: category (NOVITÀ,
   DISMISSIONE / EOL, LICENSING / AI), urgency, Italian executive summary,
   action item, and, for retirements, feature, dates and migration path.
3. **Retirements register**: one row per feature; date changes are logged, and a
   later date marks the retirement `postponed`.

| Variable | Default | |
|---|---|---|
| `SF_RADAR_LLM_PROVIDER` | `groq` | `groq`, `gemini`, `openrouter` or `none` |
| `GROQ_API_KEY` / `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | none | without it the run is extractive |
| `SF_RADAR_LLM_MODEL` | provider default | e.g. `openai/gpt-oss-120b` |
| `SF_RADAR_LLM_BATCH` / `SF_RADAR_LLM_MAX_ITEMS` | 5 / 60 | items per call / per run |

Without a key, or once the free quota is used up, items are classified by rules
and summarised extractively, so the digest always goes out.

## Sources

Defined in `config/sources.yaml`; each is read independently, so one failing
source never stops a run. Sources that refuse automated clients are read
through Google News search, never by impersonating a browser.

| Source | Channel |
|---|---|
| Salesforce Newsroom, Salesforce Blog | RSS |
| Trust: security & service advisories, release calendar | Trust status API |
| Help (retirements, release updates), Developers Blog, Admins Blog | Google News |
| Salesforce Ben | RSS, falls back to Google News when blocked |

## Deduplication

1. Same canonical URL (tracking parameters removed) or same source GUID: skipped.
2. Same normalised headline from any source within 45 days: stored as
   `duplicate` and linked to the first copy, so it is never analysed twice.
