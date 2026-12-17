# SF Radar: Fase 1, fonti e architettura

> Stato: **proposta in attesa di approvazione**. Nessun codice applicativo scritto.
> Verifica fonti eseguita il 2026-12-11 da un container cloud (IP datacenter), cioè lo stesso profilo di rete di un runner GitHub Actions.

## 1. Conclusione

**Una pipeline basata solo su RSS non basta. Le fonti a più alto valore per un Delivery Manager (Release Notes, Product & Feature Retirements, blog Developers/Admin) non sono leggibili in modo deterministico da un IP datacenter.**
Propongo un'ingestion **ibrida a tre livelli**:

1. **RSS/API deterministici** dove le fonti rispondono: Newsroom, Salesforce Blog, Trust API.
2. **Discovery agent** (Claude API con `web_search` + `web_fetch` server-side, domini in allowlist) per Help, Retirements e i blog protetti da WAF.
3. **Fallback automatico**: un adapter che fallisce N volte di fila viene marcato `degraded` e il digest lo segnala. Nessun buco silenzioso.

## 2. Esito della verifica delle fonti (fatti misurati)

| Fonte | Endpoint testato | Esito | Struttura | Decisione |
|---|---|---|---|---|
| Salesforce Newsroom | `salesforce.com/news/feed/` | ✅ 200 RSS | 10 item (~8 giorni), `content:encoded` completo, nessuna categoria utile, **nessuna paginazione** | Tier 1, RSS |
| Salesforce Blog | `salesforce.com/blog/feed/` | ✅ 200 RSS | 10 item = **solo ~2 giorni** di storico | Tier 2, RSS, esecuzione **giornaliera obbligatoria** |
| Trust: Security Advisories | `api.status.salesforce.com/v1/generalMessages` | ✅ 200 JSON | 30 messaggi (es. *Security Advisory: … Connected Applications*, CVE), `productKeys`, date | Tier 1, API (categoria sicurezza) |
| Trust: Release calendar | `api.status.salesforce.com/v1/maintenances` | ✅ 200 JSON | `releaseType: Major`, `plannedStartTime` per istanza (es. *Spring '27 → 2027-02-19*) | Tier 1, API (calendario release) |
| Engineering Blog | `engineering.salesforce.com/feed/` | ✅ 200 RSS | Paginabile (`?paged=N`), contenuti di ingegneria interna | Tier 3, **off di default** (basso segnale per la delivery) |
| Architects (Medium) | `medium.com/feed/salesforce-architects` | ⚠️ 200 ma **fermo a ottobre 2024** | — | **Scartata** (fonte morta) |
| Architects Site | `architect.salesforce.com` | ❌ 403 Akamai | — | Via discovery agent |
| Developers Blog | `developer.salesforce.com/blogs/feed` | ❌ 403 WAF | — | Via discovery agent; ritest da runner GH |
| Admin Blog | `admin.salesforce.com/feed` | ❌ 403 WAF | — | Via discovery agent; ritest da runner GH |
| Salesforce Ben | `salesforceben.com/feed/` | ❌ 403 Cloudflare challenge | — | Via discovery agent (solo segnale secondario) |
| Release Notes (Help) | `help.salesforce.com/s/articleView?id=release-notes…` | ⚠️ 200 ma **SPA Aura**: HTML vuoto, il rendering headless fallisce (bootstrap 400) | — | Via discovery agent |
| Release Notes (PDF) | `resources.docs.salesforce.com/{rel}/…pdf` | ⚠️ Esistono fino a **Winter '25 (252)**, poi 404 | Server con catena TLS incompleta (manca l'intermedio DigiCert G2) | **Scartata**: Salesforce ha dismesso i PDF |
| Product & Feature Retirements (Help) | `help.salesforce.com` (KB) | ⚠️ SPA, come sopra | — | Via discovery agent |

**Regola applicata:** i blocchi WAF/Cloudflare **non vengono aggirati** (niente spoofing dello user-agent, niente solver di challenge). Si usano canali alternativi legittimi.

### Ipotesi da validare all'inizio della Fase 2 (servono la chiave API e un run su GitHub Actions)
- **H1:** `web_search` (indice di Anthropic) restituisce snippet aggiornati dalle pagine Help su retirement e release notes con `allowed_domains=[help.salesforce.com, developer.salesforce.com, admin.salesforce.com, salesforceben.com]`. Se H1 non regge, il piano B sono i post *Release Readiness* e *Retirements* su RSS reachable più un seed manuale curato.
- **H2:** i feed Developers/Admin rispondono 200 dal runner GitHub Actions. È un IP diverso, ma resta datacenter, quindi la probabilità stimata è bassa.

## 3. Architettura

```
                 ┌────────────── config/sources.yaml (registry) ──────────────┐
                 ▼                                                            │
 ┌─────────────────────────────┐                                              │
 │ INGESTION (adapter plugin)  │  RssAdapter · TrustApiAdapter · WebDiscovery │
 │  HTTP: retry+backoff,       │  (Claude web_search/web_fetch)               │
 │  ETag/Last-Modified, timeout│                                              │
 └──────────────┬──────────────┘                                              │
                ▼                                                             │
 ┌─────────────────────────────┐   dedup: URL canonica (hash) +               │
 │ NORMALIZE + DEDUP (SQLite)  │   content hash del titolo normalizzato       │
 └──────────────┬──────────────┘   (cross-source)                             │
                ▼                                                             │
 ┌─────────────────────────────┐   keyword/regex scoring (retire, deprecat,   │
 │ PRE-FILTER (deterministico) │   end of life, enforce, API version, licens, │
 │  taglia ~60-70% del rumore  │   Agentforce, Data Cloud, security…)         │
 └──────────────┬──────────────┘                                              │
                ▼                                                             │
 ┌─────────────────────────────┐   structured output (JSON schema) →          │
 │ ANALYSIS (Claude API)       │   categoria, urgenza, exec summary, action,  │
 │  + portfolio.yaml context   │   estrazione retirement (cosa/data/migraz.)  │
 └──────────────┬──────────────┘                                              │
                ▼                                                             │
 ┌─────────────────────────────┐                                              │
 │ RETIREMENT TRACKER          │   upsert per feature_key; storico dei cambi  │
 │  (registro scadenze)        │   data (i rinvii sono frequenti)             │
 └──────────────┬──────────────┘                                              │
                ▼                                                             │
 ┌─────────────────────────────┐                                              │
 │ DELIVERY (Notifier plugin)  │   Markdown locale → Slack/Teams webhook →    │
 │  idempotente per canale     │   Email (SMTP)                               │
 └─────────────────────────────┘                                              │
         ▲ cron / GitHub Actions (giornaliero) · CLI: run | ingest | digest | deadlines | sources-check
```

### Struttura cartelle (sottoprogetto autonomo nel monorepo, stesso pattern di `football_ev_engine/`)

```
sf_radar/
├── pyproject.toml              # pacchetto indipendente, Python ≥3.11
├── README.md
├── config/
│   ├── sources.yaml            # registry fonti: id, tipo, url, tier, enabled, cadenza
│   ├── portfolio.example.yaml  # cloud/feature in uso nella practice → impatto sui progetti
│   └── keywords.yaml           # regole del pre-filter (manutenibili senza codice)
├── src/sf_radar/
│   ├── config.py               # pydantic-settings (env: ANTHROPIC_API_KEY, webhook…)
│   ├── models.py               # RawItem, AnalyzedItem, Retirement (pydantic)
│   ├── logging_setup.py        # logging strutturato (JSON opzionale)
│   ├── http.py                 # client httpx condiviso: retry, timeout, conditional GET
│   ├── ingestion/
│   │   ├── base.py             # Protocol SourceAdapter.fetch() -> list[RawItem]
│   │   ├── rss.py
│   │   ├── trust_api.py        # security advisories + release calendar
│   │   └── web_discovery.py    # Claude web_search/web_fetch, domini in allowlist
│   ├── storage/
│   │   ├── schema.sql
│   │   ├── migrations.py       # PRAGMA user_version
│   │   └── repository.py
│   ├── filtering/prefilter.py
│   ├── analysis/
│   │   ├── prompts.py          # prompt versionati (prompt_version salvato in DB)
│   │   └── analyzer.py
│   ├── delivery/
│   │   ├── base.py             # Protocol Notifier.send(digest)
│   │   ├── markdown.py
│   │   ├── slack.py · teams.py · email.py
│   ├── pipeline.py             # orchestrazione + metriche del run
│   └── cli.py                  # typer
├── tests/                      # fixture = feed reali salvati (nessuna rete nei test)
├── data/                       # sf_radar.db (gitignored, persistito via cache GH Actions)
└── output/digests/             # YYYY-MM-DD.md
.github/workflows/sf-radar.yml
```

## 4. Schema SQLite

```sql
-- Registry e salute delle fonti
CREATE TABLE sources (
  id TEXT PRIMARY KEY,                 -- 'sf_newsroom', 'trust_security', ...
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('rss','trust_api','web_discovery')),
  url TEXT NOT NULL,
  tier INTEGER NOT NULL DEFAULT 2,     -- 1 = alta autorevolezza
  enabled INTEGER NOT NULL DEFAULT 1,
  etag TEXT, last_modified TEXT,       -- conditional GET
  last_fetch_at TEXT, last_status TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,  -- ≥3 → 'degraded' nel digest
  last_error TEXT
);

-- Ogni esecuzione: osservabilità e controllo costi
CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running','ok','partial','failed')),
  items_fetched INTEGER DEFAULT 0, items_new INTEGER DEFAULT 0,
  items_analyzed INTEGER DEFAULT 0,
  llm_input_tokens INTEGER DEFAULT 0, llm_output_tokens INTEGER DEFAULT 0,
  web_searches INTEGER DEFAULT 0, est_cost_usd REAL DEFAULT 0,
  error TEXT
);

-- Item grezzi: livello di deduplicazione
CREATE TABLE items (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  guid TEXT,
  url TEXT NOT NULL,
  url_hash TEXT NOT NULL UNIQUE,       -- sha256 dell'URL canonicalizzato (senza utm/bc/…)
  title TEXT NOT NULL,
  title_hash TEXT NOT NULL,            -- sha256 del titolo normalizzato → near-dup cross-source
  published_at TEXT,                   -- ISO-8601 UTC
  fetched_at TEXT NOT NULL,
  summary TEXT, content TEXT,
  prefilter_score INTEGER,
  status TEXT NOT NULL DEFAULT 'new'
    CHECK (status IN ('new','filtered_out','analyzed','irrelevant','error')),
  first_run_id INTEGER REFERENCES runs(id),
  UNIQUE (source_id, guid)
);
CREATE INDEX ix_items_status ON items(status);
CREATE INDEX ix_items_title_hash ON items(title_hash);

-- Output dell'LLM (1:1 con item rilevante), riproducibile tramite prompt_version
CREATE TABLE analyses (
  item_id INTEGER PRIMARY KEY REFERENCES items(id),
  category TEXT NOT NULL CHECK (category IN ('NOVITA','DISMISSIONE_EOL','LICENSING_AI')),
  urgency TEXT NOT NULL CHECK (urgency IN ('ALTO','MEDIO','BASSO')),
  relevance_score INTEGER NOT NULL,    -- 0-100, soglia di inclusione nel digest
  title_it TEXT NOT NULL,
  executive_summary TEXT NOT NULL,
  action_item TEXT NOT NULL,
  products TEXT,                       -- JSON array: ['Sales Cloud','Data Cloud',...]
  portfolio_hits TEXT,                 -- JSON: match con portfolio.yaml
  model TEXT NOT NULL, prompt_version TEXT NOT NULL,
  analyzed_at TEXT NOT NULL
);

-- Registro dismissioni: un record per feature, aggiornato nel tempo
CREATE TABLE retirements (
  id INTEGER PRIMARY KEY,
  feature_key TEXT NOT NULL UNIQUE,    -- slug normalizzato, es. 'workflow-rules'
  feature_name TEXT NOT NULL,
  product_area TEXT,
  announced_at TEXT,
  retirement_date TEXT,                -- data di EOL/retirement
  enforcement_date TEXT,               -- data di enforcement, se diversa
  date_confidence TEXT NOT NULL CHECK (date_confidence IN ('confirmed','estimated','tbd')),
  status TEXT NOT NULL DEFAULT 'announced'
    CHECK (status IN ('announced','postponed','retired','cancelled')),
  impact TEXT, migration_path TEXT,
  first_item_id INTEGER REFERENCES items(id),
  last_item_id INTEGER REFERENCES items(id),
  updated_at TEXT NOT NULL
);
CREATE INDEX ix_retirements_date ON retirements(retirement_date);

-- Storico delle modifiche (rinvii, cambi di stato): audit trail e alert sui cambi data
CREATE TABLE retirement_events (
  id INTEGER PRIMARY KEY,
  retirement_id INTEGER NOT NULL REFERENCES retirements(id),
  item_id INTEGER REFERENCES items(id),
  change_type TEXT NOT NULL CHECK (change_type IN ('created','date_changed','status_changed','info_updated')),
  old_value TEXT, new_value TEXT,
  observed_at TEXT NOT NULL
);

-- Calendario release (da Trust API maintenances), aggregato per release
CREATE TABLE releases (
  release_name TEXT PRIMARY KEY,       -- "Spring '27"
  first_window_start TEXT, last_window_end TEXT,
  instances_count INTEGER, updated_at TEXT NOT NULL
);

-- Consegne idempotenti: nessun doppio invio sullo stesso canale
CREATE TABLE deliveries (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  channel TEXT NOT NULL,               -- 'markdown','slack','teams','email'
  item_id INTEGER REFERENCES items(id),-- NULL = digest intero
  artifact TEXT,                       -- path del .md o id messaggio
  status TEXT NOT NULL CHECK (status IN ('sent','failed','skipped')),
  sent_at TEXT NOT NULL, error TEXT,
  UNIQUE (channel, item_id)
);
```

**Scelte chiave sullo schema**
- **Due livelli di dedup.** `url_hash` blocca il ri-processo della stessa pagina. `title_hash` intercetta la stessa notizia ripresa da più fonti (es. Newsroom e SF Ben), così si risparmia una chiamata LLM e il digest non ha duplicati.
- **`retirements` separata da `analyses`.** La dismissione è un'entità con un ciclo di vita, non una notizia. Salesforce rinvia spesso le date (Workflow Rules/Process Builder ne sono l'esempio), quindi `retirement_events` consente l'alert **"data spostata"**, che per un Delivery Manager vale quanto l'annuncio iniziale.
- **`prompt_version` e `model` in `analyses`.** Rendono possibile la rianalisi mirata quando si migliora il prompt.
- **`runs` con token e costo stimato.** Il budget resta sotto controllo fin dal primo giorno.

## 5. Vincoli operativi emersi

| Vincolo | Impatto | Mitigazione |
|---|---|---|
| RSS Salesforce Blog = ~2 giorni di storico, nessuna paginazione | Un run saltato fa perdere item | Cron giornaliero più 2 cron di backup (pattern già in uso in `football-agent.yml`) |
| GitHub evicta la cache dopo 7 giorni di inattività | Si perde lo storico delle dismissioni | DB in cache Actions più export settimanale `retirements.json` committato (registro versionato) |
| Fonti Help non leggibili deterministicamente | Rischio di mancare un retirement | Discovery agent più warning `degraded` nel digest più seed curato dei retirement noti |
| Nessuna `ANTHROPIC_API_KEY` in questo ambiente | Le ipotesi H1/H2 non sono validabili ora | Chiave come secret GitHub o env locale prima della Fase 2 |

## 6. Stima costi LLM (assunzioni esplicite)
- Volume stimato: circa 25-40 item grezzi al giorno; dopo il pre-filter circa 5-12 da analizzare.
- Analisi con `claude-opus-5-5` (4 $/20 $ per MTok): circa 3k token in e 600 out per item ≈ **0,02 $/item**, quindi meno di 0,30 $/giorno.
- Discovery: circa 5-10 web search al giorno (prezzo per ricerca da verificare sul listino corrente).
- **Totale stimato: meno di 15 $/mese.** Il costo non è un vincolo decisionale.

---

## 7. Aggiornamento dopo l'approvazione (2026-12-11): architettura a costo zero

Vincoli confermati dall'utente: **taglio generico a 360°**, **nessun costo**, **digest via email** sulla casella Gmail personale.

| Componente | Scelta gratuita | Evidenza |
|---|---|---|
| Esecuzione | GitHub Actions (repo pubblico: minuti illimitati) | Workflow sonda eseguito con successo |
| LLM | ~~GitHub Models~~ → **Groq, piano gratuito** (`openai/gpt-oss-120b`), provider intercambiabile (Gemini, OpenRouter) o nessun LLM | Vedi la correzione in fondo |
| Fonti bloccate | **Google News RSS** con query `site:` al posto del discovery agent a pagamento | Help, Developers Blog, Admin Blog e Salesforce Ben restituiscono titoli recenti |
| Salesforce Ben | RSS diretto (200 dal runner) con **fallback automatico** su Google News | 403 dal container di sviluppo, 200 da GitHub |
| Email | Gmail SMTP con App Password (secret GitHub) | — (Fase 4) |
| Persistenza | SQLite nella cache di Actions; **nessun digest né DB committati** (il repo è pubblico) | — (Fase 4) |

Il "discovery agent" basato su Claude `web_search` (sezione 1, livello 2) è **sostituito da Google News**, che è gratuito. La Claude API resta un'opzione a pagamento se in futuro servisse più profondità.

Limiti noti del piano gratuito, gestiti nel design:
- **Quota di GitHub Models.** Esistono limiti giornalieri per richieste e token: le notizie vanno analizzate a lotti (più item per chiamata). Se la quota finisce, il digest parte comunque in **modalità estrattiva** (titoli + estratti, senza LLM).
- **Gli item da Google News contengono solo titolo, editore e data.** Il prompt deve vietare deduzioni non supportate dal testo e marcare "da verificare" ciò che si basa sul solo titolo.
- **Rumore delle pagine Help** (aggiornamenti generici della documentazione). Lo gestisce il pre-filter della Fase 3.

### Correzione (Fase 3): GitHub Models non è disponibile

Il "200 OK" della sonda era un **falso positivo**: l'endpoint risponde `OK` in testo semplice a qualunque
richiesta, anche senza autenticazione. La documentazione ufficiale conferma: *"As of July 30, 2026,
GitHub Models has been fully retired."*

Alternative gratuite verificate sulla documentazione dei provider il 2026-12-11:

| Provider | Modello | Limiti piano gratuito | Uso dei dati | JSON con schema |
|---|---|---|---|---|
| **Groq** (scelto) | `openai/gpt-oss-120b` | 30 req/min, 1.000 req/giorno, 8K token/min, 200K token/giorno | Non conservati di default | Sì (strict) |
| Gemini | `gemini-3.6-flash` | Non riportati in chiaro nella documentazione | **Usati per migliorare i prodotti Google** | Non verificato |
| OpenRouter | modelli `:free` | 20 req/min, 50 req/giorno | Non dichiarato | Non dichiarato |

Il design non dipende dal provider:
- si cambia con `SF_RADAR_LLM_PROVIDER`;
- senza chiave, o a quota esaurita, il digest esce comunque in **modalità estrattiva** (classificazione a
regole ed estratto del testo, con le notizie basate sul solo titolo indicate come tali).
