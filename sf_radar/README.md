# SF Radar

Salesforce ecosystem intelligence & alerting pipeline: news, retirements,
licensing and security advisories, summarised for a Practice / Delivery
Manager and delivered by email. Runs on free infrastructure (GitHub Actions,
GitHub Models, Gmail SMTP).

Status: **phase 2 (ingestion + deduplication) done**; phase 3 (LLM analysis)
and phase 4 (email delivery, schedule) next. Design: `docs/PHASE1_ARCHITECTURE.md`.

## Run

```bash
cd sf_radar
pip install -e '.[dev]'
python -m sf_radar ingest            # read every enabled source, store new items
python -m sf_radar ingest --source trust_messages
python -m sf_radar sources           # health of each source (failures, last success)
python -m sf_radar stats             # counts and latest new items
python -m sf_radar releases          # upcoming major release windows (Trust API)
python -m pytest                     # offline tests (fixtures, mocked network)
```

Settings come from the environment: `SF_RADAR_DB` (default `data/sf_radar.db`),
`SF_RADAR_SOURCES` (default `config/sources.yaml`), `SF_RADAR_LOG_LEVEL`,
`SF_RADAR_LOG_JSON=1`.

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
