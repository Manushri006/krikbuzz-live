# Krikbuzz Live — Architecture

## 1. System Architecture

```mermaid
flowchart LR
    PWA["Mobile & Desktop PWA\n(index.html, styles.css, app.js, sw.js v3)"]
    CACHE[("Browser Storage\nCacheStorage + localStorage")]
    PROXY["HTTPS / WSS Proxy\n(Render / Nginx / Caddy)"]
    API1["FastAPI Node 1\n(app.py, SIM=1)"]
    API2["FastAPI Node 2\n(app.py, SIM=0)"]
    DB[("SQLite WAL\n(BEGIN IMMEDIATE, 30s busy timeout)")]
    REDIS[("Redis Pub/Sub\n(krikbuzz:* channels, G1)")]
    LLM["Optional External LLM\n(OpenAI-compatible or Gemini REST)"]

    PWA <--> CACHE
    PWA -- "REST + WSS /ws?matchId=&since=" --> PROXY
    PROXY --> API1
    PROXY --> API2
    API1 <--> DB
    API2 <--> DB
    API1 <--> REDIS
    API2 <--> REDIS
    API1 -. "async non-blocking\ncommentary / summary / mod" .-> LLM
```

## 2. Core Components

| Component | File(s) | Responsibility |
|---|---|---|
| **Frontend PWA** | `static/index.html`, `static/styles.css`, `static/app.js` | Zero-dependency responsive dark-stadium UI, incremental ball feed rendering (80-item DOM cap + scroll preservation), `<dialog>` auth, arrow-key tabs, ARIA live regions, wicket notifications/chime, voice Ask & read-aloud. |
| **Service Worker & Manifest** | `static/sw.js`, `static/manifest.webmanifest`, `static/icon-192.png`, `static/icon-512.png`, `static/icon.svg` | Precaches app shell + PNG icons (`krikbuzz-live-v3`), caches **only** allowlisted public match GET endpoints, never caches `/predictions`, `/chat`, `/ask`, or `/auth/*`. |
| **FastAPI Backend** | `app.py` | REST API, native WebSocket endpoint (`/ws`), auth (`scrypt` + HMAC-SHA256 Bearer tokens), server-enforced roles, sliding-window rate limits, delivery engine, prediction settlement, continuous `demo` simulator, SQL-grounded Ask the Match, and static/PWA host. |
| **Database** | SQLite (`DB_PATH`, WAL mode) | Durable storage for `users`, `matches`, `balls`, `preds`, `chat`, and `summaries`. Serialized writes via `_db_write_lock` + `BEGIN IMMEDIATE` + 30s `busy_timeout`. |
| **WebSocket Hub & Redis (G1)** | `Hub` class in `app.py` | Per-match `asyncio.Queue` rooms with slow-consumer eviction (`qsize > 2000`). Optional `redis.asyncio` pub/sub fans events across multiple instances using `krikbuzz:<matchId>` channels with `instance_id` origin deduplication. |

## 3. Database Data Model

```mermaid
erDiagram
    users {
        INTEGER id PK
        TEXT email UK
        TEXT name
        BLOB salt
        BLOB pw
        TEXT role "fan | admin"
    }
    matches {
        TEXT id PK
        TEXT name
    }
    balls {
        TEXT match_id PK
        INTEGER seq PK "strictly increasing per match"
        INTEGER innings "1,2 (Cycle 1), 3,4 (Cycle 2)..."
        INTEGER over "0..19"
        INTEGER ball "legal ball count in over"
        TEXT batter
        TEXT bowler
        INTEGER runs "bat_runs + extra_runs"
        INTEGER bat_runs
        TEXT extra "'' | wide | nb"
        INTEGER wicket "0 | 1"
        INTEGER legal "0 | 1"
        INTEGER cr "cumulative runs in innings"
        INTEGER cw "cumulative wickets in innings"
        INTEGER cl "cumulative legal balls in innings"
        TEXT commentary
        REAL ts
    }
    preds {
        INTEGER id PK
        TEXT match_id UK
        INTEGER user_id UK
        INTEGER innings UK
        INTEGER over UK
        INTEGER bucket "0 (0-5) | 1 (6-10) | 2 (11+)"
        INTEGER points "NULL | 0 | 3 | 10"
    }
    chat {
        INTEGER id PK
        TEXT match_id
        INTEGER user_id
        TEXT name
        TEXT text
        REAL ts
    }
    summaries {
        TEXT match_id PK
        INTEGER innings PK
        TEXT summary
        TEXT highlights "JSON array of exactly 3 strings"
        REAL ts
    }

    matches ||--o{ balls : contains
    matches ||--o{ preds : receives
    matches ||--o{ chat : hosts
    matches ||--o{ summaries : records
    users ||--o{ preds : submits
    users ||--o{ chat : posts
```

## 4. Ball Delivery & WebSocket Fan-Out Flow

```mermaid
sequenceDiagram
    participant Sim as sim_loop / Admin /simulate
    participant DB as SQLite (WAL)
    participant Hub as Hub (+ Redis Pub/Sub)
    participant WS as Connected Clients
    participant LLM as Optional LLM (async)

    Sim->>DB: BEGIN IMMEDIATE -> read prev(cr,cw,cl) & MAX(seq)+1 -> INSERT ball -> COMMIT
    Sim->>Hub: hub.publish(matchId, ball_msg)
    Hub->>WS: enqueue immediately (local rooms)
    Hub-->>WS: Redis publish krikbuzz:matchId (other nodes, origin != self)
    Sim--)LLM: asyncio.create_task(commentate(matchId, ball_msg))
    Note over Sim,WS: Live ball delivery NEVER waits for LLM
    alt LLM returns valid grounded line
        LLM->>DB: UPDATE balls SET commentary=...
        LLM->>Hub: publish {type: "commentary", source: "llm"}
    else No API key / timeout / hallucination
        Note over LLM: Discard silently (no duplicate broadcast)
    end
```

### Continuous `demo` Match Cycles
- Match ID `demo` runs continuously at `SIM_INTERVAL <= 3.0s` (default `2.0s`).
- Each cycle consists of `MAX_INNINGS = 2` innings: Cycle 1 = innings `1, 2`; Cycle 2 = innings `3, 4`; Cycle 3 = innings `5, 6`; etc.
- An innings ends on 10 wickets, 120 legal balls (`20.0` overs), or target chase in the second innings of a cycle.
- Sequence numbers (`seq`) remain strictly increasing across all cycles without schema changes or data wipes, so replay, prediction uniqueness, and permanent per-innings summaries remain collision-free.

## 5. Reconnection & Missed-Ball Replay Mechanism

1. On initial load, the client paints immediately from `localStorage` (`krikbuzz_cache_<matchId>`), restoring `lastSeq` and the last 40 deliveries.
2. Client opens `WS /ws?matchId=<id>&since=<lastSeq>`.
3. Server executes `balls_since(matchId, since)`, enqueues every missed ball into the client's `asyncio.Queue`, and registers that queue in `hub.rooms[matchId]` with **zero `await` statements between them**.
4. Because the Python asyncio event loop is single-threaded per process, live balls arriving after registration are strictly ordered after the replay batch — preventing gaps, duplicates, or out-of-order deliveries.
5. On client reconnect (`ws.onopen` after a drop), the client also refreshes scorecard, leaderboard, chat history (deduplicated via bounded `state.chatIds`), and user predictions.

## 6. Prediction Locking & Scoring

- Fans submit `{ innings, over, bucket }` where `bucket ∈ {"0-5", "6-10", "11+"}` and `over ∈ [0, 19]`.
- **Locking:** Rejected with HTTP `409` if the over has already started (`(innings, over) <= (last_innings, last_over)`), if the innings has already ended (including mid-over target chase or all-out), or if a prediction already exists (`UNIQUE(match_id, user_id, innings, over)`).
- **Settlement:** Triggered when `over_done` (6th legal ball) or `innings_ended` (partial final over settled with `force_all=True`). Idempotent — only rows with `points IS NULL` are updated:
  - Exact bucket match (`|pred - actual| == 0`): **10 pts**
  - Adjacent bucket (`|pred - actual| == 1`): **3 pts**
  - Otherwise (`|pred - actual| == 2`): **0 pts**
- When scoring changes any row, `leaderboard` is recomputed and broadcast over WebSockets.

## 7. AI Processing Flow

| Feature | Mode Without API Key | Mode With LLM API Key | Grounding / Failure Behavior |
|---|---|---|---|
| **Ball Commentary (M6)** | Instant template commentary from ball facts | Async upgrade via OpenAI-compatible or Gemini REST (4s timeout) | `_commentary_grounded()` rejects invented digits, dotted decimals, word-numbers, stat terms (`century`, `strike rate`, etc.), wrong outcome claims, and invented player names. Failure/timeout discards silently. |
| **Chat Moderation (M5)** | Leetspeak, masked-profanity, threat regex & word-boundary stems (`422`) | Runs heuristic first, then LLM `BLOCK`/`ALLOW` classifier (`422`) | If LLM times out or returns `None`, falls back to heuristic result. UI dynamically displays `Rule moderated` vs `AI moderated`. |
| **Ask the Match (M6)** | Parameterized SQL aggregations only | Parameterized SQL aggregations only (never free-form LLM) | Guarantees zero fabricated stats. Unmatched/predictive/weather/injury/personal questions return `grounded: false`, `source: "refusal"`. |
| **Innings Summary (G2)** | Synchronous SQL summary with **exactly 3 highlights** | Async optional 1-sentence summary upgrade (keeps 3 SQL highlights) | `_summary_grounded()` validates all digits, word-numbers, and player names against source facts. Failure discards silently without duplicate broadcast. |

## 8. Scaling Bottlenecks & Technical Trade-Offs

| Layer | Current Trade-Off | First Bottleneck at Scale (e.g. 100k fans) | Evolution Path |
|---|---|---|---|
| **WebSocket Fan-Out** | Single-process asyncio queues + optional Redis pub/sub (G1) | OS file descriptor limits, JSON serialization CPU, outbound bandwidth | Stateless WS edge nodes behind L4/L7 LB fanning out via Redis pub/sub or NATS |
| **Database** | SQLite WAL (`BEGIN IMMEDIATE`, 30s busy timeout) | Single-writer lock contention & cross-container volume sharing | Managed Postgres for durable balls/users/preds + partitioned writes |
| **Rate Limiting** | In-memory bounded sliding-window dicts per process | Quotas are not shared across instances | Redis token bucket / sliding-window counters |
| **Leaderboard** | SQL `GROUP BY` aggregation on read/settlement | CPU cost under high prediction volume | Redis Sorted Sets (`ZINCRBY` / `ZREVRANGE`) for O(log N) updates & reads |
| **Rendering** | Zero-dependency vanilla JS with incremental 80-item DOM cap | Minimal client footprint & fast cold paint | Add virtualized list if unbounded history browsing is needed |
