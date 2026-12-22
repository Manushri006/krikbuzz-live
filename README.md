# Krikbuzz Live

A real-time, mobile-first cricket match centre built with **FastAPI**, **SQLite (WAL)**, **native WebSockets**, optional **Redis pub/sub (G1)**, optional **LLM commentary & moderation** (OpenAI-compatible or Gemini API), and a zero-dependency **Progressive Web App (PWA)** frontend.

## Quick Start

Copy `.env.example` to `.env` and fill in local values (never commit `.env`), or pass env vars inline:

```powershell
# Windows PowerShell (local-only example — choose your own values)
pip install -r requirements.txt
$env:ADMIN_EMAIL="admin@local.test"
$env:ADMIN_PASSWORD="<choose-local-password-min-8-chars>"
$env:SECRET="<choose-local-secret-min-16-chars>"
uvicorn app:app --host 0.0.0.0 --port 8000
```

```bash
# macOS / Linux (local-only example — choose your own values)
pip install -r requirements.txt
ADMIN_EMAIL="admin@local.test" \
ADMIN_PASSWORD="<choose-local-password-min-8-chars>" \
SECRET="<choose-local-secret-min-16-chars>" \
uvicorn app:app --host 0.0.0.0 --port 8000
```

### Local Test Logins
- **Fan account:** Sign up from the UI (**Sign in → Sign up**) or `POST /api/auth/signup` with any email, display name, and password (`>= 8` chars). Signup always assigns role `fan`.
- **Admin account (local only):** Seeded automatically on first startup using the `ADMIN_EMAIL` and `ADMIN_PASSWORD` environment variables you set above. Admin accounts unlock `+ Simulate Ball` and `+ Simulate Over` (`POST /api/matches/:id/simulate`).

Open `http://localhost:8000` in your browser (mobile or desktop). See [ARCHITECTURE.md](ARCHITECTURE.md) for the full design, ER diagram, WebSocket replay flow, AI pipeline, and scaling notes.

## Architecture

```mermaid
flowchart LR
    PWA["Mobile/Desktop PWA\n(HTML/CSS/JS + Service Worker v3)"]
    LB["HTTPS / WSS Reverse Proxy\n(Render / Nginx / Caddy)"]
    API1["FastAPI Instance 1\nSIM=1 (single writer)"]
    API2["FastAPI Instance 2\nSIM=0"]
    DB[("SQLite WAL\n(BEGIN IMMEDIATE + 30s busy timeout)")]
    REDIS[("Redis Pub/Sub\nkrikbuzz:* channels (G1)")]
    LLM["Optional LLM API\n(Gemini / OpenAI-compatible)"]

    PWA -- "REST + WSS /ws?since=" --> LB
    LB --> API1
    LB --> API2
    API1 <--> DB
    API2 <--> DB
    API1 <--> REDIS
    API2 <--> REDIS
    API1 -. "async grounded\ncommentary/moderation" .-> LLM
```

## Production Deployment

### Option A: Render (Simplest Free-Tier HTTPS/WSS Deploy)
1. Initialize git (`git init`), commit the project (`.gitignore` excludes `.env` and `*.db`), and push to GitHub.
2. In Render Dashboard, select **New → Blueprint** and connect the repository ([render.yaml](render.yaml)).
3. Supply required environment variables (`ADMIN_EMAIL`, `ADMIN_PASSWORD`, optional `CORS_ORIGINS`, optional `GEMINI_API_KEY` or `LLM_URL`/`LLM_KEY`). `SECRET` is auto-generated securely.
4. Once live, note your `https://<service>.onrender.com` URL and verify `/api/health`, WSS `/ws`, auth, chat, predictions, Ask AI, and PWA install.

> Note: Render's **free** plan uses an ephemeral disk (`/tmp/krikbuzz.db`). Attach a persistent disk (paid Starter plan) or move storage to Postgres for restarts that retain match history.

### Option B: Docker Compose (G1 Multi-Instance + Redis)
```bash
cp .env.example .env
# Edit .env with a strong SECRET (python -c "import secrets; print(secrets.token_hex(32))"),
# ADMIN_EMAIL, and ADMIN_PASSWORD (min 8 chars)
docker compose up -d --build
```
Check health:
```bash
docker compose ps
curl http://localhost:8000/api/health
curl http://localhost:8001/api/health
```
- Only `api-1` runs `SIM=1`; `api-2` runs `SIM=0`.
- Both share `SECRET`, `REDIS_URL`, and the `krikbuzz_data` volume.
- Terminate HTTPS/WSS in front of `:8000`/`:8001` via Caddy, Nginx, or Cloudflare Tunnel.

**Production URL:** *(Pending — push to GitHub & connect hosting provider to activate live URL.)*

### Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `ENV` | `development` | Set to `production` to enforce `SECRET` (>=16 chars), `ADMIN_PASSWORD` (>=8 chars), and no wildcard CORS |
| `DB_PATH` | `krikbuzz.db` | SQLite database path (parent directories created automatically) |
| `SECRET` | *(ephemeral in dev)* | **Required in production** (and shared across all G1 instances) |
| `CORS_ORIGINS` | `*` in dev / same-origin in prod | Comma-separated allowed origins (e.g. `https://krikbuzz.example.com`) |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | *(unset)* | Seeds an admin account on startup if it does not already exist |
| `SIM` / `SIM_INTERVAL` | `1` / `2.0` | Auto-simulator toggle (enable on **one** instance only); interval clamped to `<= 3.0s` |
| `DEMO_CYCLE` | `1` | Keeps match `demo` running forever across fresh 2-innings cycles with strictly increasing `seq` |
| `MAX_INNINGS` | `2` | Match innings cap; innings 2 also ends immediately on target chase |
| `REDIS_URL` | *(unset)* | Redis URL for G1 multi-instance WebSocket fan-out (installed automatically in Docker) |
| `LLM_URL`, `LLM_KEY`, `LLM_MODEL` | *(unset)* | Optional OpenAI-compatible endpoint for grounded commentary/summary & AI moderation |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | *(unset)* / `gemini-2.5-flash` | Optional Gemini API alternative when `LLM_URL`/`LLM_KEY` are unset |

When no LLM key is configured, the live feed runs uninterrupted with instant template commentary and rule-based chat moderation (and the UI accurately displays `Rule moderated`).

Optional multi-instance scaling (**G1**):
```bash
docker compose up --build
```
Starts Redis plus two FastAPI instances (`:8000` and `:8001`). Any ball, chat message, commentary update, leaderboard update, or innings summary published on one instance is broadcast to WebSocket clients connected to both via Redis pub/sub (`krikbuzz:*` channels).

## Features Covered

- **M1 Auth & Roles**: Signup / login with `scrypt` salted password hashes and HMAC-SHA256 Bearer tokens. Roles (`fan` / `admin`) are enforced on the server and re-read from SQLite on every request. Signup always assigns `fan`. Auth endpoints have basic brute-force rate limiting.
- **M2 Live Feed & Scoreboard**: Sequenced deliveries `(match_id, seq)` with cumulative runs, wickets, legal balls only (wides and no-balls do not advance overs), and exact run rate.
- **M3 Realtime & Replay**: Native WebSocket hub at `/ws?matchId=<id>&since=<seq>`. Replay and room subscription run synchronously with zero `await` between them so no ball can be missed, duplicated, or reordered.
- **M4 Predictions & Leaderboard**: Fans predict runs bucket (`0-5`, `6-10`, `11+`) for an upcoming over. Locked once the over starts (`409`), one prediction per fan per over (`409` unique constraint), scored idempotently (`10` exact, `3` adjacent bucket, `0` otherwise), live leaderboard broadcast.
- **M5 Fan Chat**: Realtime WebSocket broadcast, `5 messages / 10s` sliding-window rate limit (`429` with `Retry-After`), leetspeak/masked-profanity heuristic + optional LLM moderation (`422`), word-boundary matching avoids Scunthorpe false positives.
- **M6 Grounded AI**:
  - Instant fact-grounded commentary on every ball, optionally upgraded asynchronously by an LLM with a **numeric grounding guard** (any candidate introducing a number not in the ball facts is discarded).
  - `"Ask the match"` answers stats strictly from SQL queries (top scorer, most wickets, player stats, over summaries, boundaries, extras, run rate, leaderboard) and refuses predictions/weather/injuries/unmatched questions (`grounded: false`).
- **M7 Mobile-First Web Client**: Responsive dark stadium UI with bottom/top tabs on mobile and multi-column desktop layout, skeleton loading, empty/error states, native `<dialog>` auth with light dismiss, arrow-key tab navigation, ARIA live announcements, `tabular-nums`, and `prefers-reduced-motion`.
- **G1**: Optional Redis pub/sub multi-instance WebSocket scaling (`REDIS_URL` + `docker-compose.yml`).
- **G2**: Automatic **Innings Summary** with 3 strictly grounded highlights whenever an innings completes (120 legal balls or 10 wickets).
- **Bonus Features (All 3)**:
  1. **Wicket Push Notifications** (Web Notifications API + in-app toast & gentle chime toggle).
  2. **PWA Offline Scorecard** (`manifest.webmanifest` + Service Worker + `localStorage` cache with automatic `?since=<lastSeq>` catch-up on reconnect).
  3. **Voice "Ask the match"** (Web Speech API microphone input + optional `speechSynthesis` read-aloud).

## Required API Contract

| Endpoint | Notes |
|---|---|
| `GET /api/health` | `{ "status": "ok" }` |
| `POST /api/auth/signup` | `{ email, password, name }` → `{ token, user }` (role always `fan`) |
| `POST /api/auth/login` | `{ email, password }` → `{ token, user }` |
| `GET /api/auth/me` | Current authenticated user (Bearer token) |
| `GET /api/matches` | Match list with live scoreboard |
| `GET /api/matches/:id/scorecard` | Scoreboard, batters, bowlers, recent balls, summaries, next open over |
| `GET /api/matches/:id/balls?since=<seq>` | `{ balls: [...] }` strictly after `seq` |
| `GET /api/matches/:id/summaries` | G2 innings summaries with 3 highlights |
| `WS /ws?matchId=<id>&since=<seq>` | Replay then live stream (`type: "ball"` with increasing `seq`) |
| `POST /api/matches/:id/predictions` | `{ innings, over, bucket }` (`0-5`, `6-10`, `11+`) |
| `GET /api/matches/:id/predictions` | Authenticated user's predictions & status |
| `GET /api/matches/:id/leaderboard` | Live points leaderboard |
| `POST /api/matches/:id/chat` | `{ text }` (429 rate limit, 422 moderation) |
| `GET /api/matches/:id/chat` | Recent chat history |
| `POST /api/matches/:id/ask` | `{ question }` → `{ answer, grounded, source }` |
| `POST /api/matches/:id/simulate` | Admin only (`401` unauth, `403` fan) |

## Verification & Automated Test Results

```bash
# Full backend, security, AI, G1 pub/sub (mocked), continuous demo cycles & PWA tests
python -m pytest -v

# 50-client concurrent WebSocket fan-out latency & reconnect replay test
python test_load.py

# Syntax checks
node --check static/app.js
node --check static/sw.js
python -m py_compile app.py test_app.py test_load.py test_phase3.py test_phase4.py test_phase5.py
```

Latest verified results (no external LLM calls; LLM/Redis unit tests mocked):
- `python -m pytest -v`: **32 passed, 0 failed** in `7.60s` (`test_app.py`, `test_phase3.py`, `test_phase4.py`, `test_phase5.py`)
- `python test_load.py`: **PASSED** — `50 clients x 5 balls = 250 deliveries | avg=30.8ms, p95=54.0ms, max=54.1ms`, exact ordered replay, zero drops/duplicates
- JS & Python syntax checks: **PASSED**

## AI Usage Log

| Feature | External API Key Required? | Fallback Without API Key | Grounding / Safety |
|---|---|---|---|
| **Ball-by-ball commentary (M6)** | Optional (`GEMINI_API_KEY` or `LLM_URL`+`LLM_KEY`) | Instant fact-based template commentary | Runs async (never blocks feed). `_commentary_grounded()` rejects invented numbers, dotted decimals, word-numbers, stat terms, mismatched outcomes, and invented player names. |
| **Chat moderation (M5)** | Optional (`GEMINI_API_KEY` or `LLM_URL`+`LLM_KEY`) | Leetspeak, masked-profanity, threat regex & word-boundary stems (`422`) | If LLM times out or returns `None`, falls back to heuristic result. UI accurately shows `AI moderated` vs `Rule moderated`. |
| **Ask the Match (M6)** | **No** | Parameterized SQL aggregations only | Never calls a free-form LLM to generate numbers. Unmatched/predictive/weather/injury/personal queries return `grounded: false`. |
| **Innings summary (G2)** | Optional (`GEMINI_API_KEY` or `LLM_URL`+`LLM_KEY`) | Synchronous SQL summary with **exactly 3 highlights** | `_summary_grounded()` validates candidate sentence against source facts and keeps the 3 SQL highlights intact. |

## Known Limitations & Scaling Notes

- Rate-limit buckets are stored in memory per process; multi-instance deployments do not share quotas across nodes.
- Shared SQLite WAL across containers works for demos and low concurrency; high-scale production should migrate durable storage to Postgres and leaderboards to Redis sorted sets.
- Private responses (`/api/auth/*`, `/predictions`, `/chat`) send `Cache-Control: no-store`, and the Service Worker (`krikbuzz-live-v3`) strictly allowlists only public match read routes.
- Live Chrome UI testing and real multi-container Redis verification require Chrome remote debugging (or Playwright) and Docker/Redis, which were not available in the local development environment.

## Walkthrough Notes

1. **How a reconnecting fan gets missed balls without racing live ones**:
   In `/ws`, the server queries `balls_since(matchId, since)`, enqueues every missed ball into the client's `asyncio.Queue`, and registers that queue in `hub.rooms[matchId]` with **zero `await` between them**. Because the event loop is single-threaded per process, live balls can only be enqueued strictly after the replay batch.
2. **How we stop the AI from inventing stats**:
   - *Ask the match* never calls a free-form LLM to produce numbers: answers come directly from parameterized SQL aggregations, and unanswerable questions return a refusal.
   - *Commentary & innings summaries* generate instant SQL/template text first and accept optional LLM phrasing only if every integer in the candidate appears verbatim in the source facts (`_numbers_grounded`).
3. **What breaks first at 100,000 fans**:
   First bottlenecks are single-process file descriptor limits, outbound WebSocket fan-out bandwidth/serialization, and SQLite single-writer locks. Evolution path: stateless WebSocket edge nodes behind a load balancer fanned out via Redis pub/sub / NATS (started in G1), Postgres for durable ball replay & partitioned writes, and Redis sorted sets for O(log N) leaderboard updates.
