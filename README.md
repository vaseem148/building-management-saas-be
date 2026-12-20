# Binaya API

**Multi-tenant building management for residential towers in Dubai.** One property company runs
several towers; residents report faults, technicians fix them, guards run the gate, managers watch
the SLA clock. This repository is the Python backend: FastAPI on PostgreSQL, with tenant isolation
enforced by PostgreSQL row-level security.

Web app (Next.js, English/Arabic, offline-first gate PWA):
[vaseem148/building-management-saas-fe](https://github.com/vaseem148/building-management-saas-fe)

[![CI](https://github.com/vaseem148/building-management-saas-be/actions/workflows/ci.yml/badge.svg)](https://github.com/vaseem148/building-management-saas-be/actions/workflows/ci.yml)

## What it does

| Area | Highlights |
| --- | --- |
| **Maintenance tickets** | Claude triage (category, priority, English + Arabic summary) with a keyword fallback; semantic duplicate detection with pgvector ("3 neighbours already reported this, join?"); auto-assignment to the least-loaded technician with the right skill who covers the tower; workflow with roles; comments, internal notes, photos; full audit timeline |
| **SLA engine** | 4 h / 24 h / 72 h / 7 d targets by priority, clock paused while on hold, at-risk at 75 %, breach flagging and two-level escalation by a background job |
| **Predictive maintenance** | Recurring faults (3+ tickets on the same asset within 60 days) and a Holt-Winters weekly forecast per category with an 80 % band (summer AC load is visible a year ahead) |
| **Visitor passes** | Ed25519-signed QR passes that a gate tablet verifies offline; single-entry passes admit exactly once even under concurrent scans; offline scans sync later with the server as the authority; walk-in approvals, revocation, blacklist |
| **Community** | Notices in English and Arabic with read receipts; units directory and resident invites |
| **Platform** | Super-admin console: organisations, plans, invoices; per-org billing page |
| **Real time** | WebSockets fed by PostgreSQL `LISTEN/NOTIFY`, so any number of API instances fan out the same events |

## Stack

| Layer | Choice |
| --- | --- |
| Language / runtime | Python 3.12, [uv](https://docs.astral.sh/uv/) |
| Web framework | FastAPI, Pydantic v2, pydantic-settings, uvicorn |
| Database | PostgreSQL 16 + pgvector, SQLAlchemy 2 (async, asyncpg), Alembic |
| Tenancy | PostgreSQL row-level security (`FORCE ROW LEVEL SECURITY`, two NOLOGIN roles) |
| Auth | Argon2id, 15-minute JWT access tokens, rotating refresh tokens (hashed, httpOnly cookie) with reuse detection |
| Background work | Job queue in PostgreSQL (`FOR UPDATE SKIP LOCKED`, retries with jittered backoff, dead letters) and a scheduler. No Redis |
| AI | Anthropic Python SDK, `claude-opus-5-5`, structured outputs, low effort, server-side fallback, 5 s timeout, circuit breaker |
| Embeddings | fastembed (multilingual MiniLM, 384-d) or feature hashing |
| Forecasting | statsmodels Holt-Winters exponential smoothing |
| Observability | structlog JSON logs with request ids, Prometheus `/metrics`, `/api/health` |
| Quality | Ruff, mypy `--strict`, pytest + pytest-asyncio + httpx, Hypothesis property tests |
| Dev database | [pgserver](https://github.com/orm011/pgserver): a real PostgreSQL 16 started from Python, no Docker needed |

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        WEB["Next.js web app<br/>EN / AR, resident & technician mobile views"]
        GATE["Gate PWA<br/>IndexedDB queue, offline signature check"]
    end
    subgraph API["FastAPI (stateless, N instances)"]
        R["Routers<br/>auth deps, rate limits"] --> SV["Services"]
        SV --> TR["Triage<br/>Claude -> rules"]
        SV --> EM["Embeddings<br/>fastembed / hash"]
        SV --> ML["Holt-Winters &<br/>recurring faults"]
        JR["Job runner + scheduler"] --> SV
        HUB["Realtime hub"]
    end
    WEB -- "REST /api/*" --> R
    GATE -- "REST /api/gate/*" --> R
    WEB -- "WebSocket /api/ws?ticket=" --> HUB
    SV -- "SET LOCAL ROLE binaya_app<br/>+ tenant settings" --> PG[("PostgreSQL 16<br/>RLS + pgvector")]
    JR -- "FOR UPDATE SKIP LOCKED" --> PG
    PG -- "LISTEN / NOTIFY" --> HUB
    PG -- "NOTIFY binaya_jobs" --> JR
    TR -. "HTTPS, 5 s timeout" .-> CLAUDE["Claude API"]
```

Every request runs in its own transaction. An event (`ticket.created`, `gate.check_in`, ...) is
written with `pg_notify` inside that transaction, so it is delivered only if the transaction
commits; each API instance listens on the channel and pushes the event to the WebSockets that are
allowed to see it (same org, right tower, right role or user).

### Data model (core tables)

```mermaid
erDiagram
    ORGANIZATIONS ||--o{ TOWERS : owns
    TOWERS ||--o{ UNITS : contains
    UNITS ||--o{ UNIT_RESIDENTS : "lived in by"
    USERS ||--o{ UNIT_RESIDENTS : "resident of"
    USERS ||--o{ USER_TOWERS : "staff covers"
    TOWERS ||--o{ USER_TOWERS : "covered by"
    TOWERS ||--o{ TICKETS : has
    UNITS |o--o{ TICKETS : "reported in"
    TICKETS ||--o{ TICKET_EVENTS : "audit timeline"
    TICKETS ||--o{ TICKET_COMMENTS : discussion
    TICKETS ||--o{ TICKET_FOLLOWERS : "joined by"
    UNITS ||--o{ VISITOR_PASSES : hosts
    VISITOR_PASSES ||--o{ GATE_EVENTS : "scanned as"
    VISITOR_PASSES ||--o{ VISITS : admits
    TOWERS ||--o{ NOTICES : publishes
    NOTICES ||--o{ NOTICE_READS : "read receipts"
    ORGANIZATIONS ||--o{ INVOICES : "billed by"
```

Every tenant table carries `org_id`; tower-scoped tables also carry `tower_id`. Tickets store a
`vector(384)` embedding (pgvector) for duplicate search.

### Ticket lifecycle

```mermaid
stateDiagram-v2
    [*] --> open: resident reports (triaged)
    open --> assigned: auto-assign or manager
    reopened --> assigned: manager
    assigned --> open: unassign
    assigned --> in_progress: start
    reopened --> in_progress: start
    assigned --> on_hold: hold (SLA paused)
    in_progress --> on_hold: hold (SLA paused)
    on_hold --> in_progress: resume
    in_progress --> resolved: resolve
    on_hold --> resolved: resolve
    resolved --> closed: resident confirms + rating, or auto-close after 72 h
    resolved --> reopened: resident says not fixed
    open --> closed: cancel (manager)
    assigned --> closed: cancel (manager)
    reopened --> closed: cancel (manager)
    closed --> [*]
```

The transition table lives in [`app/modules/tickets/domain.py`](app/modules/tickets/domain.py) and
is checked by Hypothesis property tests (random walks never leave the state machine, residents can
only confirm or reopen, `allowed_actions` always agrees with `next_status`).

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 for you). No Docker, no
PostgreSQL installation needed.

```bash
uv sync                                                # Python 3.12 + dependencies
uv run python -m app                                   # or: uv run uvicorn app.main:app --port 4003
```

On first start the API starts an embedded PostgreSQL 16 in `.pgdata/` (about 8 s), applies the
migrations, seeds two years of realistic demo data (about 11 s) and downloads the multilingual
embedding model into `.cache/fastembed` (241 MB, once). Then open:

- API docs: <http://localhost:4003/api/docs>
- Health: <http://localhost:4003/api/health>
- Metrics: <http://localhost:4003/metrics>

To use your own PostgreSQL 16 with pgvector instead, set `DATABASE_URL`.

### Demo accounts

All passwords are `Demo@123`.

| Email | Role | Sees |
| --- | --- | --- |
| `admin@binaya.demo` | Org admin, Seabright Property Management | All three towers, billing |
| `manager@binaya.demo` | Property manager | Marina Pearl Tower and Lakeview Heights only |
| `tech@binaya.demo` | Technician (AC/HVAC, electrical) | Own job queue |
| `guard@binaya.demo` | Security guard | Marina Pearl Tower gate |
| `resident@binaya.demo` | Resident, unit 1204 Marina Pearl | Own tickets, passes, notices |
| `resident2@binaya.demo` | Resident of another company (Oasis Lane) | Nothing from Seabright |
| `superadmin@binaya.demo` | Platform super admin | Organisations, plans, invoices |

The seed is fictional but realistic: 2 companies, 5 towers, 692 units, 700 users, 4,198 tickets
over 112 weeks with Dubai seasonality (AC tickets peak in summer), 25,501 audit events, 268 visitor
passes, 421 gate events, notices with read receipts and 18 invoices. Story tickets make the demo
coherent: a lift that keeps failing (recurring fault), a breached SLA, an at-risk emergency, a
ticket waiting for the resident's confirmation.

## Configuration

| Variable | Default | Notes |
| --- | --- | --- |
| `ENV` | `development` | `production` enforces real secrets and `DATABASE_URL`, secure cookies, JSON logs |
| `PORT` | `4003` | |
| `DATABASE_URL` | unset | Unset: embedded PostgreSQL in `.pgdata/`. Neon: use the **direct** (non-pooled) URL, `LISTEN/NOTIFY` needs a session |
| `WEB_ORIGIN` | `http://localhost:3003` | Comma-separated. Used for CORS and the WebSocket `Origin` check |
| `JWT_SECRET`, `PASS_SIGNING_SECRET` | dev values | Required (32+ random characters) in production |
| `AI_TRIAGE_ENABLED` | `true` | Uses Claude when credentials exist, otherwise keyword rules |
| `ANTHROPIC_API_KEY` | unset | Or sign in once with `ant auth login` |
| `ANTHROPIC_MODEL` | `claude-opus-5-5` | |
| `AI_TIMEOUT_SECONDS` | `5` | |
| `EMBEDDINGS_PROVIDER` | `fastembed` | `hash` for small machines (see Deploy) |
| `JOBS_ENABLED`, `JOB_WORKERS`, `SCHEDULER_ENABLED`, `REALTIME_ENABLED` | `true`, `2`, `true`, `true` | |
| `RATE_LIMIT_AUTH_PER_MINUTE`, `RATE_LIMIT_AI_PER_MINUTE` | `20`, `40` | Per client IP |

See [`.env.example`](.env.example).

## How tenant isolation works (row-level security)

Isolation does not depend on remembering a `WHERE org_id = ...` in every query. PostgreSQL enforces
it:

1. The migration creates two `NOLOGIN` roles: `binaya_app` (requests acting for a tenant) and
   `binaya_system` (sign-in, jobs, the super-admin console). The connection user is granted both.
2. Every tenant table has `ENABLE` **and** `FORCE ROW LEVEL SECURITY` and a policy
   `org_id = app_current_org()`. Tower-scoped tables (towers, units, tickets, passes, visits, gate
   events, walk-ins, notices, blacklist) add a `RESTRICTIVE` policy `app_tower_allowed(tower_id)`,
   so a property manager only sees the towers they are assigned to.
3. When a request's transaction begins, a SQLAlchemy `after_begin` hook runs
   `SET LOCAL ROLE binaya_app` and `set_config('app.org_id', ..., true)` /
   `set_config('app.tower_scope', ..., true)`. `LOCAL` means the settings die with the
   transaction, so a pooled connection can never leak one tenant's context into the next request.
4. With no tenant context, `app_current_org()` is `NULL` and every policy is false: a forgotten
   setting returns nothing instead of everything.
5. Tenants have no privileges at all on `refresh_tokens` and `ws_tickets`, and only `INSERT` on the
   job queue (they cannot read other tenants' job payloads).

The tests prove it with raw SQL: `SELECT * FROM tickets` as an org admin returns only that
organisation's rows, a property manager's `SELECT DISTINCT tower_id` returns exactly their two
towers, a cross-tenant `UPDATE` touches 0 rows and a cross-tenant `INSERT` is rejected by the
policy ([`tests/test_rls.py`](tests/test_rls.py)).

## How visitor passes stay secure offline

A gate tablet must keep admitting visitors when the building Wi-Fi drops, without letting a
screenshot of a pass become a key.

- **Signed tokens.** A pass QR holds `BNY1.<payload>.<signature>`: pass id, tower, validity
  window, single/multi entry and the visitor's name, signed with **Ed25519**. The key pair is
  derived from `PASS_SIGNING_SECRET` with HKDF; the public key is published at
  `/api/public/pass-keys` (with a `kid`, so keys can rotate).
- **Offline verification.** The gate PWA caches the public key and a bundle (today's passes,
  revocations, blacklist). It verifies the Ed25519 signature, tower and time window in the browser,
  records the scan in IndexedDB and shows the result immediately.
- **Server authority.** When the tablet is back online it posts its queue to `/api/gate/sync`.
  Events are replayed in scan order. A single-entry pass is consumed with one conditional
  `UPDATE ... WHERE status = 'active' AND used_count = 0 ... RETURNING id`, so the database decides
  who was first. A second offline admission of the same pass becomes `duplicate`: the visitor is
  already inside, so it is recorded and **flagged for the manager** instead of silently dropped.
- **Idempotency.** Every offline scan carries a `client_event_id` with a unique index. A retried
  batch returns the original results and records nothing twice.
- **Revocation and blacklist** are checked online at scan time and shipped in the offline bundle.
  The share link (`/p/<slug>`) shows the visitor only the host's first name and a masked unit
  (`12••`).

Proof, against a running API (`uv run python scripts/concurrency.py`):

```text
Binaya gate concurrency check  -> http://127.0.0.1:4003
  20 parallel scans of one single-entry pass (1381 ms): {'already_used': 19, 'accepted': 1}
     exactly one admitted ........................ PASS
  2 offline tablets admitted the same visitor: {'accepted': 1, 'duplicate': 1}
     server keeps one, flags the other ........... PASS
  retried sync batch -> 'accepted', gate events recorded: 2
     idempotent replay ........................... PASS
```

The same scenarios run in the test suite without a server ([`tests/test_passes.py`](tests/test_passes.py)).

## AI triage and duplicate detection

**Triage.** When a resident describes a fault (in English or Arabic), the API asks Claude for a
category, a priority, one-line summaries in both languages and a confidence, using the SDK's
structured outputs:

```python
await client.beta.messages.parse(
    model="claude-opus-5-5",
    max_tokens=1024,
    system=SYSTEM_PROMPT,  # Dubai context: 45 C summers, AC failure is urgent, ...
    messages=[{"role": "user", "content": ticket_text}],
    output_format=TriageResult,  # Pydantic model -> JSON schema
    output_config={"effort": "low"},
    betas=["server-side-fallback-2026-07-01"],
    fallbacks="default",  # if Claude declines, the API retries on a fallback model
)
```

Production guards around it:

- 5 s timeout; a circuit breaker opens after 3 failures (60 s cooldown) and stays open on
  authentication errors, so a missing key costs one attempt, not one per ticket.
- A `refusal` stop reason or an unparsable answer falls back to rules.
- **Keyword rules (English + Arabic) are always computed.** They are the fallback and also a safety
  floor: words like smoke, sparks, gas, flooding or people trapped in a lift force `emergency` even
  if the model said otherwise. In summer a normal-priority AC fault is raised to `high`.
- Every ticket records `triage_source: "ai" | "rules"`, and managers can override the triage.

**Enable AI locally:** `ant auth login` (browser sign-in, no key to copy) or set
`ANTHROPIC_API_KEY`, then restart the API. `/api/health` shows `ai.enabled` and the breaker state.
Without credentials everything works with `source: "rules"`.

**Duplicates.** Each ticket is embedded (`"<category> <area or apartment>: <description>"`) and
stored in a pgvector column. The preview endpoint searches active tickets of the same tower from the
last 14 days by cosine similarity, so a resident sees "Lift B stuck between floors, reported 20
minutes ago, 2 neighbours following" and can join it instead of filing a duplicate.

| Provider | Model | Threshold | Calibration (cosine) |
| --- | --- | --- | --- |
| `fastembed` (default) | `paraphrase-multilingual-MiniLM-L12-v2`, ONNX, 384-d, works across English and Arabic | 0.78 | duplicates 0.815 to 0.978 (incl. English vs Arabic), different faults at most 0.754 |
| `hash` | signed feature hashing of words and character n-grams, 384-d | 0.55 | paraphrases 0.80 to 0.85, same asset but a different fault 0.45, unrelated 0.07; no cross-language matching |

The model loads in the background after startup; a ticket filed before it is ready is saved without
a vector and the `embeddings.backfill` job embeds it later. If the model cannot be downloaded the API
switches to hashing and logs a warning.

## Predictive maintenance

- **Recurring faults:** 3 or more tickets for the same asset (a unit, or a tower + common area such
  as "Lift B") and category within 60 days are flagged on the ticket and listed on the manager
  dashboard.
- **Forecast:** weekly ticket counts per category (up to three years of complete weeks) are fitted
  with additive Holt-Winters (52-week season) and forecast 12 weeks ahead with an 80 % prediction
  band derived from the residuals. Shorter histories degrade to damped Holt, then to a mean. Fits
  run in a worker thread and are cached for 10 minutes.

## API documentation

Interactive OpenAPI docs at `/api/docs`, schema at `/api/openapi.json` (the web app generates its
TypeScript types from it). Errors always look like:

```json
{ "error": { "code": "INVALID_TRANSITION", "message": "Cannot start a ticket that is closed", "details": [], "requestId": "9f2c..." } }
```

Main route groups: `/api/auth`, `/api/tickets`, `/api/passes`, `/api/gate`, `/api/walk-ins`,
`/api/blacklist`, `/api/public`, `/api/notices`, `/api/towers`, `/api/units`, `/api/invites`,
`/api/staff`, `/api/dashboard`, `/api/admin`, `/api/org/billing`, `/api/realtime/ticket` and the
WebSocket `/api/ws`.

## Testing

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy app                 # strict
uv run pytest                   # 79 tests, about 50 s
```

The suite runs against a real PostgreSQL: locally a fresh `binaya_test` database on the embedded
server, in CI a `pgvector/pgvector:pg16` service (`TEST_DATABASE_URL`). The app is started through
its real lifespan (migrations, full seed, `LISTEN/NOTIFY` listener). Background workers are off and
tests drain the queue explicitly, so nothing is timing-dependent. No test opens a network port: the
WebSocket tests drive the ASGI app directly.

Covered: sign-in for every role, refresh rotation and reuse detection, RLS with raw SQL,
cross-tenant API access, triage through the real Anthropic SDK with a mocked transport (effort and
fallback parameters, refusal, timeout, auth errors, breaker), rules in English and Arabic,
duplicates and joining, auto-assignment, the full workflow with role checks and internal notes, SLA
breach and escalation, 20 concurrent gate scans, offline sync conflicts and idempotent replay,
revocation, blacklist, wrong tower, the job queue (dedupe, rollback, `SKIP LOCKED`, retries, dead
letters), WebSocket origin and ticket checks and cross-org event isolation, notices, dashboards,
Holt-Winters, recurring faults, and Hypothesis properties for the SLA clock and the state machine.

## Docker and CI

```bash
docker build -t binaya-api .
docker run -p 4003:4003 -e DATABASE_URL=postgresql://... -e JWT_SECRET=... -e PASS_SIGNING_SECRET=... \
  -e WEB_ORIGIN=http://localhost:3003 binaya-api
```

The image is `python:3.12-slim` with uv, production dependencies only, precompiled bytecode and a
non-root user. GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs Ruff,
mypy and pytest against a `pgvector/pgvector:pg16` service on every push and pull request.

## Deploy (Render + Neon, free tiers)

1. **Database:** create a Neon project (PostgreSQL 16), then in its SQL editor run
   `CREATE EXTENSION IF NOT EXISTS vector;`. Copy the **direct** connection string (not the
   `-pooler` host): the API holds a `LISTEN` session for real-time events, which a transaction pooler
   does not support.
2. **API:** in Render choose *New > Blueprint* and point it at this repository. [`render.yaml`](render.yaml)
   creates a free Python web service in Frankfurt, builds with uv, generates `JWT_SECRET` and
   `PASS_SIGNING_SECRET`, and health-checks `/api/health`. Set `DATABASE_URL` when asked. The first
   boot migrates and seeds the demo data.
3. **Web:** deploy the web app on Vercel with `API_URL` pointing at the Render URL, then set the
   API's `WEB_ORIGIN` to the Vercel URL (CORS and WebSocket origin check) and redeploy.
4. Optional: add `ANTHROPIC_API_KEY` to enable Claude triage.

**Why `EMBEDDINGS_PROVIDER=hash` on Render:** the free plan has 512 MB of RAM and an ephemeral disk.
The multilingual model is a 241 MB download that would be repeated on every cold start and adds the
ONNX runtime to memory. With hashing, a production-mode boot of this API measured about 285 MB
resident after serving the dashboards and forecasts, leaving headroom. The trade-off is weaker
paraphrase matching and no English-to-Arabic duplicate matching; on a paid instance set
`EMBEDDINGS_PROVIDER=fastembed`. The free plan also sleeps after inactivity, so the first request
after a pause is slow.

## Project structure

```text
app/
  main.py               app factory, lifespan (migrate, seed, jobs, listener), job registry
  core/                 config, db sessions + RLS binding, auth deps, errors, middleware,
                        jobs (queue, runner, scheduler), realtime (hub, LISTEN/NOTIFY), metrics
  ai/                   Claude triage + circuit breaker, keyword rules (EN/AR), embeddings
  ml/                   Holt-Winters forecast, recurring-fault detection
  modules/              auth, tickets, passes (gate, walk-ins, blacklist), notices, property,
                        dashboard, orgs (super admin, billing), realtime (WebSocket), system
  seed/                 deterministic demo data generator
migrations/             Alembic (async env, advisory lock), 0001 = schema + RLS layer
scripts/concurrency.py  gate race-condition demo against a running API
tests/                  pytest suite (real PostgreSQL)
```

## Interview talking points

- **Why RLS instead of query filters?** A missing filter is a data breach; a missing RLS context is
  an empty result. `SET LOCAL` inside the transaction makes it safe with connection pooling, and
  `FORCE` applies the policies to the table owner too.
- **Transactional outbox without extra infrastructure:** jobs and events are written in the same
  transaction as the business change, so they exist only if it commits. `FOR UPDATE SKIP LOCKED`
  lets several workers share one queue without double processing; a reaper requeues stuck jobs.
- **Exactly-once admission:** a conditional `UPDATE ... RETURNING` is the lock. No read-then-write
  race, no application mutex, works across instances.
- **Offline-first with a single source of truth:** the tablet is allowed to be optimistic, the
  server reconciles in scan order and turns conflicts into flagged events, and client event ids
  make sync retries safe.
- **Asymmetric signatures for passes:** gates hold only a public key, so a stolen tablet cannot mint
  passes. HKDF derives the key from one secret; `kid` allows rotation.
- **Refresh token rotation with reuse detection:** tokens are stored hashed; replaying an already
  rotated token revokes the whole family. For 30 seconds a used token still works, because a page that
  is reloaded while it loads never receives its new cookie.
- **LLM in production:** structured outputs instead of parsing prose, low effort for a
  classification task, a server-side fallback for refusals, a timeout, a circuit breaker, a cache,
  deterministic rules as fallback and as a safety floor, and the source recorded on every ticket.
- **Embeddings with honest thresholds:** calibrated on real examples per provider, plus a backfill
  job so ticket creation never waits for a model.
- **Forecasting that degrades gracefully:** Holt-Winters needs two seasons; with less data the API
  says so (`method: holt` or `mean`) instead of inventing a season.
- **Real-time that scales out:** `LISTEN/NOTIFY` fan-out means any instance can serve any socket;
  sockets authenticate with a single-use 30-second ticket instead of putting a JWT in the URL, and
  the `Origin` header is checked.
- **Testing against the real database:** RLS, `SKIP LOCKED` and pgvector cannot be mocked
  meaningfully, so the suite runs on PostgreSQL 16 locally (embedded) and in CI (service container).

## Known limitations

- Email (invites, escalations) is logged instead of sent; plug in an email provider in
  `app/modules/property/service.py` and the escalation job.
- Photos are stored in PostgreSQL (3 MB limit, JPEG/PNG/WebP) because the free hosting disk is
  ephemeral; object storage would be the next step.
- The hash embedder cannot match English against Arabic descriptions; fastembed can.
- Rate limits are per instance (in memory).

## License

MIT
