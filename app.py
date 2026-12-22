"""Krikbuzz Live - real-time match centre backend & PWA host.

Run:
    ADMIN_EMAIL=a@b.c ADMIN_PASSWORD=secret123 SECRET=... uvicorn app:app --host 0.0.0.0 --port 8000

Optional environment variables:
    DB_PATH       SQLite database path (default: krikbuzz.db)
    SIM           "1" to run the always-live demo ball simulator (default: "1")
    SIM_INTERVAL  Seconds between simulated deliveries (default: 2.0, must be <= 3)
    REDIS_URL     Redis URL for multi-instance WebSocket fan-out (G1), e.g. redis://localhost:6379/0
    LLM_URL       OpenAI-compatible chat completions URL (Groq, OpenRouter, etc.)
    LLM_KEY       API key for LLM_URL
    LLM_MODEL     Model name for LLM_URL (default: llama-3.1-8b-instant)
    GEMINI_API_KEY Optional Gemini API key (used if LLM_URL/LLM_KEY are unset)
    GEMINI_MODEL   Gemini model name (default: gemini-2.5-flash)
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import urllib.request
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

try:
    import redis.asyncio as aioredis  # optional, for G1 multi-instance pub/sub
except Exception:
    aioredis = None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

ENV = os.getenv("ENV", "development").strip().lower()
IS_PROD = ENV == "production"
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "krikbuzz.db"))
_SECRET_EPHEMERAL = not bool(os.getenv("SECRET"))
SECRET = os.getenv("SECRET") or secrets.token_hex(32)  # set shared SECRET when running >1 instance
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
SIM_ON = os.getenv("SIM", "1") == "1"
SIM_INTERVAL = min(max(float(os.getenv("SIM_INTERVAL", "2.0")), 0.1), 3.0)
REDIS_URL = os.getenv("REDIS_URL", "").strip()
BUCKETS = ["0-5", "6-10", "11+"]
OVERS = 20
TOTAL_INNINGS_BALLS = OVERS * 6
MAX_INNINGS = int(os.getenv("MAX_INNINGS", "2"))
DEMO_MATCH_ID = "demo"
DEMO_CYCLE = os.getenv("DEMO_CYCLE", "1") == "1"

# ---------------------------------------------------------------- database
if DB_PATH != ":memory:":
    Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
db.row_factory = sqlite3.Row
_db_write_lock = threading.RLock()
db.executescript("""
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=30000;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  email TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  salt BLOB NOT NULL,
  pw BLOB NOT NULL,
  role TEXT NOT NULL DEFAULT 'fan'
);
CREATE TABLE IF NOT EXISTS matches(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS balls(
  match_id TEXT,
  seq INTEGER,
  innings INTEGER,
  over INTEGER,
  ball INTEGER,
  batter TEXT,
  bowler TEXT,
  runs INTEGER,
  bat_runs INTEGER,
  extra TEXT,
  wicket INTEGER,
  legal INTEGER,
  cr INTEGER,
  cw INTEGER,
  cl INTEGER,
  commentary TEXT,
  ts REAL,
  PRIMARY KEY(match_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_balls_inn ON balls(match_id, innings, over);
CREATE TABLE IF NOT EXISTS preds(
  id INTEGER PRIMARY KEY,
  match_id TEXT,
  user_id INTEGER,
  innings INTEGER,
  over INTEGER,
  bucket INTEGER,
  points INTEGER,
  UNIQUE(match_id, user_id, innings, over)
);
CREATE TABLE IF NOT EXISTS chat(
  id INTEGER PRIMARY KEY,
  match_id TEXT,
  user_id INTEGER,
  name TEXT,
  text TEXT,
  ts REAL
);
CREATE INDEX IF NOT EXISTS ix_chat_match ON chat(match_id, id);
CREATE TABLE IF NOT EXISTS summaries(
  match_id TEXT,
  innings INTEGER,
  summary TEXT,
  highlights TEXT,
  ts REAL,
  PRIMARY KEY(match_id, innings)
);
CREATE TABLE IF NOT EXISTS ask_history(
  id INTEGER PRIMARY KEY,
  match_id TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  question TEXT NOT NULL,
  answer TEXT NOT NULL,
  grounded INTEGER NOT NULL,
  source TEXT NOT NULL,
  ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ask_user ON ask_history(match_id, user_id, id);
INSERT OR IGNORE INTO matches VALUES('demo', 'Krikbuzz XI vs Live XI');
""")
db.commit()


@contextmanager
def db_immediate_tx():
    """Serialize write transactions across threads and processes (SQLite BEGIN IMMEDIATE)."""
    with _db_write_lock:
        started = False
        if not db.in_transaction:
            for attempt in range(10):
                try:
                    db.execute("BEGIN IMMEDIATE")
                    started = True
                    break
                except sqlite3.OperationalError as e:
                    if ("locked" in str(e).lower() or "busy" in str(e).lower()) and attempt < 9:
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    raise
        try:
            yield
            db.commit()
        except Exception:
            if started or db.in_transaction:
                db.rollback()
            raise


# ---------------------------------------------------------------- auth & security
_auth_hits: dict[str, deque] = defaultdict(deque)
_ask_hits: dict[int, deque] = defaultdict(deque)
_chat_hits: dict[int, deque] = defaultdict(deque)
_AUTH_MAX_KEYS = 10000


def _prune_rate_bucket(bucket: dict, now: float, window: float, max_keys: int = _AUTH_MAX_KEYS):
    stale = [k for k, q in bucket.items() if not q or now - q[-1] > window]
    for k in stale:
        bucket.pop(k, None)
    if len(bucket) > max_keys:
        # Evict oldest-updated entries to keep memory strictly bounded
        overflow = len(bucket) - max_keys
        oldest = sorted(bucket.items(), key=lambda item: item[1][-1] if item[1] else 0.0)[:overflow]
        for k, _ in oldest:
            bucket.pop(k, None)


def _check_rate(bucket: dict, key, limit: int, window: float, msg: str, max_keys: int = _AUTH_MAX_KEYS):
    now = time.time()
    if len(bucket) > min(512, max_keys):
        _prune_rate_bucket(bucket, now, window, max_keys)
    q = bucket.get(key)
    if q is None:
        if len(bucket) >= max_keys:
            _prune_rate_bucket(bucket, now, window, max_keys - 1)
        q = deque()
        bucket[key] = q
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        retry = max(1, int(window - (now - q[0])) + 1)
        raise HTTPException(429, msg, headers={"Retry-After": str(retry)})
    q.append(now)


def hash_pw(pw: str, salt: bytes) -> bytes:
    return hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


def sign(uid: int) -> str:
    payload = {"u": uid, "e": int(time.time()) + 7 * 86400}
    p = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(SECRET.encode(), p.encode(), hashlib.sha256).hexdigest()
    return f"{p}.{sig}"


def verify(tok: str) -> Optional[int]:
    try:
        p, s = tok.split(".")
        expected = hmac.new(SECRET.encode(), p.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(s, expected):
            return None
        d = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
        return d["u"] if d["e"] > time.time() else None
    except Exception:
        return None


def pub_user(r):
    return {"id": r["id"], "email": r["email"], "name": r["name"], "role": r["role"]}


async def current_user(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    uid = verify(authorization[7:].strip())
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None
    if not row:
        raise HTTPException(401, "invalid token")
    return row  # role is always re-read from DB on every request


class Cred(BaseModel):
    email: str
    password: str
    name: Optional[str] = None


# ---------------------------------------------------------------- realtime hub (+ optional Redis pub/sub G1)
class Hub:
    """Per-match rooms. Each client owns an asyncio.Queue; ordering = enqueue order."""

    def __init__(self):
        self.rooms: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self.instance_id = secrets.token_hex(4)
        self._redis = None
        self._pubsub_task: Optional[asyncio.Task] = None

    def local_publish(self, mid: str, payload: str):
        for q in list(self.rooms[mid]):
            if q.qsize() > 2000:  # slow consumer: drop it; client will replay via ?since=
                self.rooms[mid].discard(q)
                q.put_nowait(None)
            else:
                q.put_nowait(payload)

    def publish(self, mid: str, obj: dict):
        payload = json.dumps(obj)
        self.local_publish(mid, payload)
        if self._redis is not None:
            envelope = json.dumps({"origin": self.instance_id, "mid": mid, "payload": payload})
            spawn(self._redis_publish(mid, envelope))

    async def _redis_publish(self, mid: str, envelope: str):
        try:
            await self._redis.publish(f"krikbuzz:{mid}", envelope)
        except Exception:
            pass

    async def start_redis(self, url: str):
        if not url or aioredis is None:
            return
        try:
            self._redis = aioredis.from_url(url, decode_responses=True)
            await self._redis.ping()
            self._pubsub_task = asyncio.create_task(self._redis_listen())
        except Exception as e:
            print(f"Redis disabled (connection failed): {e}")
            self._redis = None

    async def _redis_listen(self):
        pubsub = self._redis.pubsub()
        await pubsub.psubscribe("krikbuzz:*")
        try:
            async for msg in pubsub.listen():
                if msg.get("type") != "pmessage":
                    continue
                data = json.loads(msg["data"])
                if data.get("origin") == self.instance_id:
                    continue
                self.local_publish(data["mid"], data["payload"])
        except asyncio.CancelledError:
            pass
        finally:
            await pubsub.aclose()

    async def stop_redis(self):
        if self._pubsub_task:
            self._pubsub_task.cancel()
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None

    def total_clients(self, mid: Optional[str] = None) -> int:
        if mid is not None:
            return len(self.rooms.get(mid, ()))
        return sum(len(s) for s in self.rooms.values())


hub = Hub()
_tasks: set[asyncio.Task] = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


# ---------------------------------------------------------------- scoring helpers
def fmt_score(cr: int, cw: int, cl: int) -> dict:
    return {
        "runs": cr,
        "wickets": cw,
        "overs": f"{cl // 6}.{cl % 6}",
        "legalBalls": cl,
        "runRate": round(cr * 6 / cl, 2) if cl else 0.0,
    }


def scoreboard(mid: str, inn: Optional[int] = None) -> dict:
    if inn is None:
        r = db.execute("SELECT max(innings) m FROM balls WHERE match_id=?", (mid,)).fetchone()
        inn = r["m"]
    if inn is None:
        return {"innings": 0, **fmt_score(0, 0, 0)}
    r = db.execute(
        "SELECT cr,cw,cl FROM balls WHERE match_id=? AND innings=? ORDER BY seq DESC LIMIT 1",
        (mid, inn),
    ).fetchone()
    if not r:
        return {"innings": inn, **fmt_score(0, 0, 0)}
    return {"innings": inn, **fmt_score(r["cr"], r["cw"], r["cl"])}


def ended(sb: dict) -> bool:
    return sb["legalBalls"] >= OVERS * 6 or sb["wickets"] >= 10


def _is_cycle_match(mid: str) -> bool:
    return mid == DEMO_MATCH_ID and DEMO_CYCLE


def _cycle_of(inn: int) -> int:
    return ((inn - 1) // MAX_INNINGS) + 1 if inn >= 1 else 1


def _innings_in_cycle(inn: int) -> int:
    return ((inn - 1) % MAX_INNINGS) + 1 if inn >= 1 else 0


def match_ended(sb: dict) -> bool:
    return sb["innings"] >= MAX_INNINGS and ended(sb)


def match_target(mid: str, for_inn: Optional[int] = None) -> Optional[int]:
    if MAX_INNINGS < 2:
        return None
    if for_inn is None:
        for_inn = scoreboard(mid)["innings"]
    if for_inn < 1:
        return None
    iic = _innings_in_cycle(for_inn)
    if iic == 2:
        prev_inn = for_inn - 1
        has_prev = db.execute(
            "SELECT 1 FROM balls WHERE match_id=? AND innings=? LIMIT 1", (mid, prev_inn)
        ).fetchone()
        if not has_prev:
            return None
        sb_prev = scoreboard(mid, prev_inn)
        if not ended(sb_prev):
            return None
        return sb_prev["runs"] + 1
    if iic == 1:
        sb_cur = scoreboard(mid, for_inn)
        if ended(sb_cur):
            return sb_cur["runs"] + 1
    return None


def target_chased(mid: str, sb: Optional[dict] = None) -> bool:
    if sb is None:
        sb = scoreboard(mid)
    if MAX_INNINGS != 2 or _innings_in_cycle(sb["innings"]) != 2:
        return False
    target = match_target(mid, sb["innings"])
    return target is not None and sb["runs"] >= target


def innings_ended(mid: str, inn: int, sb: Optional[dict] = None) -> bool:
    if sb is None:
        sb = scoreboard(mid, inn)
    return ended(sb) or target_chased(mid, sb)


def cycle_completed(mid: str, sb: Optional[dict] = None) -> bool:
    if sb is None:
        sb = scoreboard(mid)
    return sb["innings"] >= 1 and _innings_in_cycle(sb["innings"]) >= MAX_INNINGS and innings_ended(mid, sb["innings"], sb)


def is_match_complete(mid: str, sb: Optional[dict] = None) -> bool:
    if sb is None:
        sb = scoreboard(mid)
    if _is_cycle_match(mid):
        return False
    return match_ended(sb) or target_chased(mid, sb)


def match_result(mid: str, sb: Optional[dict] = None) -> Optional[str]:
    if sb is None:
        sb = scoreboard(mid)
    if not cycle_completed(mid, sb):
        return None
    if MAX_INNINGS != 2 or _innings_in_cycle(sb["innings"]) < 2:
        return f"Innings {sb['innings']} completed on {sb['runs']}/{sb['wickets']}."
    sb_prev = scoreboard(mid, sb["innings"] - 1)
    if sb["runs"] > sb_prev["runs"]:
        wkts_left = max(0, 10 - sb["wickets"])
        return f"Chasing side won by {wkts_left} wicket{'s' if wkts_left != 1 else ''} (target {sb_prev['runs'] + 1})."
    if sb["runs"] < sb_prev["runs"]:
        margin = sb_prev["runs"] - sb["runs"]
        return f"Defending side won by {margin} run{'s' if margin != 1 else ''}."
    return f"Match tied at {sb['runs']}."


def _llm_configured() -> bool:
    return bool((os.getenv("LLM_URL") and os.getenv("LLM_KEY")) or os.getenv("GEMINI_API_KEY"))


def chase_info(mid: str, sb: Optional[dict] = None, prev_sb_cache: Optional[dict] = None) -> dict:
    """Authoritative chase state derived strictly from integer legalBalls and runs."""
    if sb is None:
        sb = scoreboard(mid)
    inn = int(sb.get("innings", 0))
    if inn < 1:
        return {
            "innings": 0,
            "cycle": 1,
            "inningsInCycle": 0,
            "totalBalls": TOTAL_INNINGS_BALLS,
            "target": None,
            "runsNeeded": None,
            "ballsRemaining": None,
            "requiredRunRate": None,
            "result": None,
        }

    cyc = _cycle_of(inn)
    iic = _innings_in_cycle(inn)
    prev_inn = inn - 1 if iic == 2 else None
    target = None
    prev_sb = None
    if iic == 2 and MAX_INNINGS >= 2 and prev_inn >= 1:
        if prev_sb_cache is not None and prev_inn in prev_sb_cache:
            prev_sb = prev_sb_cache[prev_inn]
        else:
            has_prev = db.execute(
                "SELECT 1 FROM balls WHERE match_id=? AND innings=? LIMIT 1", (mid, prev_inn)
            ).fetchone()
            prev_sb = scoreboard(mid, prev_inn) if has_prev else None
            if prev_sb_cache is not None:
                prev_sb_cache[prev_inn] = prev_sb
        if prev_sb and ended(prev_sb):
            target = int(prev_sb["runs"]) + 1
    elif iic == 1 and MAX_INNINGS >= 2 and ended(sb):
        target = int(sb["runs"]) + 1

    runs_needed = None
    balls_rem = None
    rrr = None
    result = None

    if iic == 2 and target is not None:
        cur_runs = int(sb["runs"])
        cur_legal = int(sb["legalBalls"])
        runs_needed = max(0, target - cur_runs)
        balls_rem = max(0, TOTAL_INNINGS_BALLS - cur_legal)
        if runs_needed == 0:
            rrr = 0.0
        elif balls_rem > 0:
            rrr = round(runs_needed * 6 / balls_rem, 2)
        else:
            rrr = None
        if cur_runs >= target or ended(sb):
            if cur_runs > int(prev_sb["runs"]):
                wkts_left = max(0, 10 - int(sb["wickets"]))
                result = f"Chasing side won by {wkts_left} wicket{'s' if wkts_left != 1 else ''} (target {target})."
            elif cur_runs < int(prev_sb["runs"]):
                margin = int(prev_sb["runs"]) - cur_runs
                result = f"Defending side won by {margin} run{'s' if margin != 1 else ''}."
            else:
                result = f"Match tied at {cur_runs}."
    elif iic >= MAX_INNINGS and ended(sb):
        result = f"Innings {inn} completed on {sb['runs']}/{sb['wickets']}."

    return {
        "innings": inn,
        "cycle": cyc,
        "inningsInCycle": iic,
        "totalBalls": TOTAL_INNINGS_BALLS,
        "target": target,
        "runsNeeded": runs_needed,
        "ballsRemaining": balls_rem,
        "requiredRunRate": rrr,
        "result": result,
    }


def ball_msg(r, prev_sb_cache: Optional[dict] = None) -> dict:
    score = fmt_score(r["cr"], r["cw"], r["cl"])
    sb = {"innings": r["innings"], **score}
    return {
        "type": "ball",
        "seq": r["seq"],
        "matchId": r["match_id"],
        "innings": r["innings"],
        "over": r["over"],
        "ball": r["ball"],
        "batter": r["batter"],
        "bowler": r["bowler"],
        "runs": r["runs"],
        "batRuns": r["bat_runs"],
        "extra": r["extra"],
        "wicket": bool(r["wicket"]),
        "legal": bool(r["legal"]),
        "commentary": r["commentary"],
        "score": score,
        "chase": chase_info(r["match_id"], sb, prev_sb_cache=prev_sb_cache),
        "ts": r["ts"],
    }


def balls_since(mid: str, since: int) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM balls WHERE match_id=? AND seq>? ORDER BY seq", (mid, since)
    ).fetchall()
    prev_cache: dict[int, Optional[dict]] = {}
    return [ball_msg(r, prev_sb_cache=prev_cache) for r in rows]


def bucket_of(runs: int) -> int:
    return 0 if runs <= 5 else 1 if runs <= 10 else 2


def leaderboard(mid: str, limit: int = 100) -> list[dict]:
    rows = db.execute(
        """SELECT u.id, u.name, COALESCE(SUM(p.points),0) pts, COUNT(p.points) scored, COUNT(*) total
           FROM preds p JOIN users u ON u.id=p.user_id
           WHERE p.match_id=?
           GROUP BY u.id
           ORDER BY pts DESC, scored DESC, u.name
           LIMIT ?""",
        (mid, limit),
    ).fetchall()
    return [
        {
            "rank": i + 1,
            "userId": r["id"],
            "name": r["name"],
            "points": r["pts"],
            "predictions": r["scored"],
            "totalPredictions": r["total"],
        }
        for i, r in enumerate(rows)
    ]


def settle(mid: str, inn: int, force_all: bool) -> bool:
    """Score every completed over of the innings. Idempotent (only rows with points IS NULL)."""
    changed = False
    with db_immediate_tx():
        overs = db.execute(
            "SELECT over, SUM(runs) r, SUM(legal) l FROM balls WHERE match_id=? AND innings=? GROUP BY over",
            (mid, inn),
        ).fetchall()
        for o in overs:
            if o["l"] < 6 and not force_all:
                continue
            actual = bucket_of(o["r"])
            pending = db.execute(
                "SELECT id, bucket FROM preds WHERE match_id=? AND innings=? AND over=? AND points IS NULL",
                (mid, inn, o["over"]),
            ).fetchall()
            for p in pending:
                d = abs(p["bucket"] - actual)
                pts = 10 if d == 0 else 3 if d == 1 else 0
                db.execute("UPDATE preds SET points=? WHERE id=?", (pts, p["id"]))
                changed = True
    return changed


def build_scorecard(mid: str) -> dict:
    sb = scoreboard(mid)
    inn = sb["innings"]
    batters = []
    bowlers = []
    recent_balls = []
    if inn > 0:
        bat_rows = db.execute(
            """SELECT batter,
                      SUM(bat_runs) AS runs,
                      SUM(CASE WHEN extra='' THEN 1 WHEN extra='nb' THEN 1 ELSE 0 END) AS balls,
                      SUM(CASE WHEN bat_runs=4 AND extra IN ('','nb') THEN 1 ELSE 0 END) AS fours,
                      SUM(CASE WHEN bat_runs=6 AND extra IN ('','nb') THEN 1 ELSE 0 END) AS sixes,
                      MAX(wicket) AS out
               FROM balls
               WHERE match_id=? AND innings=?
               GROUP BY batter
               ORDER BY runs DESC, balls ASC
               LIMIT 12""",
            (mid, inn),
        ).fetchall()
        batters = [
            {
                "name": r["batter"],
                "runs": r["runs"],
                "balls": r["balls"],
                "fours": r["fours"],
                "sixes": r["sixes"],
                "strikeRate": round(r["runs"] * 100 / r["balls"], 1) if r["balls"] else 0.0,
                "out": bool(r["out"]),
            }
            for r in bat_rows
        ]
        bowl_rows = db.execute(
            """SELECT bowler,
                      SUM(legal) AS legal_balls,
                      SUM(runs) AS runs,
                      SUM(wicket) AS wickets,
                      SUM(CASE WHEN extra IN ('wide','nb') THEN 1 ELSE 0 END) AS extras
               FROM balls
               WHERE match_id=? AND innings=?
               GROUP BY bowler
               ORDER BY wickets DESC, runs ASC
               LIMIT 10""",
            (mid, inn),
        ).fetchall()
        bowlers = [
            {
                "name": r["bowler"],
                "overs": f"{r['legal_balls'] // 6}.{r['legal_balls'] % 6}",
                "runs": r["runs"],
                "wickets": r["wickets"],
                "extras": r["extras"],
                "economy": round(r["runs"] * 6 / r["legal_balls"], 2) if r["legal_balls"] else 0.0,
            }
            for r in bowl_rows
        ]
        rec = db.execute(
            "SELECT * FROM balls WHERE match_id=? AND innings=? ORDER BY seq DESC LIMIT 12",
            (mid, inn),
        ).fetchall()
        recent_balls = [ball_msg(r) for r in reversed(rec)]

    last_row = db.execute(
        "SELECT seq, innings, over FROM balls WHERE match_id=? ORDER BY seq DESC LIMIT 1", (mid,)
    ).fetchone()
    match_row = db.execute("SELECT name FROM matches WHERE id=?", (mid,)).fetchone()
    is_continuous = _is_cycle_match(mid)
    is_inn_done = innings_ended(mid, inn, sb) if inn > 0 else False
    is_match_done = is_match_complete(mid, sb) if inn > 0 else False
    chase = chase_info(mid, sb)
    next_open = {"innings": 1, "over": 0}
    if last_row:
        if is_match_done:
            next_open = None
        elif is_inn_done:
            next_open = {"innings": last_row["innings"] + 1, "over": 0}
        elif last_row["over"] + 1 >= OVERS:
            if not is_continuous and last_row["innings"] >= MAX_INNINGS:
                next_open = None
            else:
                next_open = {"innings": last_row["innings"] + 1, "over": 0}
        else:
            next_open = {"innings": last_row["innings"], "over": last_row["over"] + 1}

    sum_rows = db.execute(
        "SELECT innings, summary, highlights, ts FROM summaries WHERE match_id=? ORDER BY innings DESC LIMIT 5",
        (mid,),
    ).fetchall()
    summaries = [
        {"innings": r["innings"], "summary": r["summary"], "highlights": json.loads(r["highlights"]), "ts": r["ts"]}
        for r in sum_rows
    ]

    llm_on = _llm_configured()
    return {
        "matchId": mid,
        "matchName": match_row["name"] if match_row else mid,
        "scoreboard": sb,
        "cycle": chase["cycle"],
        "inningsInCycle": chase["inningsInCycle"],
        "continuous": is_continuous,
        "ended": is_inn_done,
        "matchEnded": is_match_done,
        "totalBalls": chase["totalBalls"],
        "target": chase["target"],
        "runsNeeded": chase["runsNeeded"],
        "ballsRemaining": chase["ballsRemaining"],
        "requiredRunRate": chase["requiredRunRate"],
        "result": chase["result"],
        "lastSeq": last_row["seq"] if last_row else 0,
        "nextOpen": next_open,
        "batters": batters,
        "bowlers": bowlers,
        "recentBalls": recent_balls,
        "summaries": summaries,
        "viewers": hub.total_clients(mid),
        "aiModeration": llm_on,
        "aiCommentary": llm_on,
    }


# ---------------------------------------------------------------- LLM (optional, never blocks live feed)
def _llm_sync(system: str, user: str, max_tokens: int = 80) -> Optional[str]:
    url, key = os.getenv("LLM_URL"), os.getenv("LLM_KEY")
    if url and key:
        body = json.dumps({
            "model": os.getenv("LLM_MODEL", "llama-3.1-8b-instant"),
            "max_tokens": max_tokens,
            "temperature": 0.5,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }).encode()
        req = urllib.request.Request(
            url, body, {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=4) as r:
                return json.load(r)["choices"][0]["message"]["content"].strip()
        except Exception:
            return None

    gemini_key = os.getenv("GEMINI_API_KEY")
    if gemini_key:
        model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        g_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
        body = json.dumps({
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"parts": [{"text": user}]}],
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.5},
        }).encode()
        req = urllib.request.Request(g_url, body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=4) as r:
                data = json.load(r)
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception:
            return None

    return None


async def llm(system: str, user: str, max_tokens: int = 80) -> Optional[str]:
    return await asyncio.to_thread(_llm_sync, system, user, max_tokens)


_WORD_NUMS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000, "dozen": 12, "double": 2, "triple": 3,
}
_FORBIDDEN_BALL_STATS = re.compile(
    r"\b(century|half[\s-]?century|hat[\s-]?trick|record|fastest|average|avg|"
    r"strike[\s-]?rate|economy|econ|partnership|career|season|tournament|"
    r"milestone|maiden|fifer|five[\s-]?for)\b",
    re.I,
)
_SAFE_CAPS = {
    "OUT", "WICKET", "GONE", "FOUR", "SIX", "HUGE", "CRACKING", "MASSIVE",
    "BOOM", "BANG", "DOT", "WIDE", "OVER", "BALL", "NO", "YES", "WHAT",
    "GREAT", "TIDY", "BIG", "BRILLIANT", "SUPERB", "CLEAN", "EASY", "OH",
    "INNINGS", "TEMPO", "TOP", "BEST", "MOST", "LED", "SCORER", "BOWLER",
    "RR", "SR", "LBW", "T20", "IPL", "XI", "THE", "A", "AN", "AND", "OR",
    "IN", "ON", "AT", "TO", "OFF", "BY", "FROM", "FOR", "WITH", "AS",
}


def _numbers_grounded(candidate: str, facts: str) -> bool:
    cand_nums = set(re.findall(r"\d+(?:\.\d+)?", candidate))
    fact_nums = set(re.findall(r"\d+(?:\.\d+)?", facts))
    return cand_nums <= fact_nums


def _known_players(mid: str) -> set[str]:
    names = set(BAT) | set(BOWL)
    for col in ("batter", "bowler"):
        rows = db.execute(f"SELECT DISTINCT {col} FROM balls WHERE match_id=?", (mid,)).fetchall()
        names.update(r[0] for r in rows if r[0])
    return names


def _has_invented_player(text: str, allowed_players: set[str], known_players: set[str]) -> bool:
    allowed_lower = {p.lower() for p in allowed_players}
    # 1. Reject any known roster/match player not allowed in this event
    for p in known_players:
        if p.lower() in allowed_lower:
            continue
        if re.search(rf"\b{re.escape(p)}\b", text, re.I):
            return True
    # 2. Reject unknown capitalized proper-noun-like tokens in name positions
    #    (e.g. "to Warner", "from Smith", "Dhoni hits") that aren't allowed players or safe words
    name_ctx = re.compile(
        r"\b(?:to|from|by|off|bowls|dismisses|gets|strikes)\s+([A-Z][a-z]{2,})\b"
        r"|\b([A-Z][a-z]{2,})\s+(?:hits|smashes|launches|sends|strikes|bowls|takes|walks|falls|scores|makes|edges|clips|pushes|drives|pulls|cuts)\b"
    )
    for m in name_ctx.finditer(text):
        tok = m.group(1) or m.group(2)
        if tok.lower() not in allowed_lower and tok.upper() not in _SAFE_CAPS:
            return True
    return False


def _commentary_grounded(candidate: str, b: dict, mid: str) -> bool:
    if _FORBIDDEN_BALL_STATS.search(candidate):
        return False
    allowed_nums = {str(b["batRuns"]), str(b["runs"]), str(b["over"]), str(b["ball"]), f"{b['over']}.{b['ball']}"}
    cand_nums = set(re.findall(r"\d+(?:\.\d+)?", candidate))
    if not (cand_nums <= allowed_nums):
        return False

    run_allowed = {int(b["batRuns"]), int(b["runs"])}
    low = candidate.lower()

    # Check word numbers against allowed ball values
    for word in re.findall(r"\b[a-z]+\b", low):
        if word in _WORD_NUMS:
            val = _WORD_NUMS[word]
            if val not in {int(b["batRuns"]), int(b["runs"]), int(b["over"]), int(b["ball"])}:
                return False

    # Check explicit run count phrases like "two runs", "4 runs", "a single"
    if re.search(r"\bsingle\b", low) and 1 not in run_allowed:
        return False
    for m in re.finditer(r"\b(\d+|one|two|three|four|five|six|zero)\s+(?:bat\s+)?runs?\b", low):
        raw_v = m.group(1)
        val = int(raw_v) if raw_v.isdigit() else _WORD_NUMS.get(raw_v)
        if val is not None and val not in run_allowed:
            return False

    # Outcome consistency: wicket / extra / boundary claims must match the ball
    has_neg_wicket = bool(re.search(r"\bno\s+wicket\b|\bnot\s+out\b", low))
    if not has_neg_wicket and re.search(r"\b(wicket|out|dismiss\w*|gone|bowled|lbw|caught|stumped)\b", low):
        if not b["wicket"]:
            return False
    if re.search(r"\b(four|boundary)\b", low) and b["batRuns"] != 4 and b["runs"] != 4:
        return False
    if re.search(r"\b(six|maximum)\b", low) and b["batRuns"] != 6:
        return False
    if re.search(r"\bwide\b", low) and b["extra"] != "wide":
        return False
    if re.search(r"\bno[\s-]?ball\b", low) and b["extra"] != "nb":
        return False

    # Check invented player names
    allowed_players = {b["batter"], b["bowler"]}
    if _has_invented_player(candidate, allowed_players, _known_players(mid)):
        return False
    return True


def _summary_grounded(candidate: str, facts: str, mid: str) -> bool:
    if not _numbers_grounded(candidate, facts):
        return False
    fact_nums = {int(n) for n in re.findall(r"\b\d+\b", facts)}
    for word in re.findall(r"\b[a-z]+\b", candidate.lower()):
        if word in _WORD_NUMS and _WORD_NUMS[word] not in fact_nums:
            return False
    known = _known_players(mid)
    allowed = {p for p in known if re.search(rf"\b{re.escape(p)}\b", facts, re.I)}
    if _has_invented_player(candidate, allowed, known):
        return False
    return True


def template_commentary(b: dict) -> str:
    who, bw = b["batter"], b["bowler"]
    if b["wicket"]:
        return random.choice([
            f"OUT! {bw} strikes and {who} has to walk back.",
            f"WICKET! Massive breakthrough for {bw}, dismissing {who}.",
            f"GONE! {who} falls to {bw}. Huge moment!",
        ])
    if b["extra"] == "wide":
        return f"Wide down the line from {bw}, extra run added."
    if b["extra"] == "nb":
        return f"No-ball from {bw}! {who} takes {b['batRuns']} bat run(s) on the bonus."
    r = b["batRuns"]
    if r == 6:
        return random.choice([
            f"SIX! {who} launches {bw} cleanly over the rope!",
            f"HUGE SIX! {who} sends {bw} soaring into the stands.",
        ])
    if r == 4:
        return random.choice([
            f"FOUR! {who} pierces the gap off {bw}.",
            f"CRACKING FOUR! {who} finds the boundary off {bw}.",
        ])
    if r == 0:
        return random.choice([
            f"Dot ball, {bw} keeps {who} pinned down.",
            f"Tidy delivery from {bw}, no run for {who}.",
        ])
    return f"{who} rotates strike with {r} run{'s' if r > 1 else ''} off {bw}."


async def commentate(mid: str, b: dict):
    base_text = b.get("commentary") or ""
    facts = (
        f"over {b['over']}.{b['ball']}; bowler {b['bowler']}; batter {b['batter']}; "
        f"bat runs {b['batRuns']}; total ball runs {b['runs']}; "
        f"extra {b['extra'] or 'none'}; wicket {'yes' if b['wicket'] else 'no'}"
    )
    out = await llm(
        "You are a crisp cricket commentator. Write ONE vivid line, max 20 words, using ONLY the facts given. "
        "Never add numbers, players or statistics not in the facts.",
        facts,
        max_tokens=50,
    )
    if not out:
        return  # Keep existing template commentary without duplicate DB write or WS broadcast
    line = out.splitlines()[0].strip().strip('"')
    if not line or len(line) > 200 or line == base_text or not _commentary_grounded(line, b, mid):
        return
    with db_immediate_tx():
        db.execute("UPDATE balls SET commentary=? WHERE match_id=? AND seq=?", (line, mid, b["seq"]))
    hub.publish(mid, {"type": "commentary", "ballSeq": b["seq"], "text": line, "source": "llm"})


def build_innings_summary(mid: str, inn: int) -> dict:
    """Compute a strictly SQL-grounded innings summary with 3 highlights (G2)."""
    sb = scoreboard(mid, inn)
    fours = db.execute(
        "SELECT COUNT(*) FROM balls WHERE match_id=? AND innings=? AND bat_runs=4 AND extra IN ('','nb')", (mid, inn)
    ).fetchone()[0]
    sixes = db.execute(
        "SELECT COUNT(*) FROM balls WHERE match_id=? AND innings=? AND bat_runs=6 AND extra IN ('','nb')", (mid, inn)
    ).fetchone()[0]
    extras = db.execute(
        "SELECT COUNT(*) FROM balls WHERE match_id=? AND innings=? AND extra!=''", (mid, inn)
    ).fetchone()[0]

    top_bat = db.execute(
        """SELECT batter, SUM(bat_runs) r, SUM(CASE WHEN extra='' OR extra='nb' THEN 1 ELSE 0 END) bf
           FROM balls WHERE match_id=? AND innings=? GROUP BY batter ORDER BY r DESC, bf ASC LIMIT 1""",
        (mid, inn),
    ).fetchone()
    top_bowl = db.execute(
        """SELECT bowler, SUM(wicket) w, SUM(runs) r, SUM(legal) l
           FROM balls WHERE match_id=? AND innings=? GROUP BY bowler ORDER BY w DESC, r ASC LIMIT 1""",
        (mid, inn),
    ).fetchone()

    h1 = (
        f"Top scorer: {top_bat['batter']} made {top_bat['r']} off {top_bat['bf']} balls."
        if top_bat
        else "Batting highlight unavailable."
    )
    if top_bowl and top_bowl["w"] > 0:
        h2 = f"Best bowler: {top_bowl['bowler']} took {top_bowl['w']} wicket(s) for {top_bowl['r']} runs."
    elif top_bowl:
        h2 = f"Most economical: {top_bowl['bowler']} conceded {top_bowl['r']} runs without a wicket."
    else:
        h2 = "Bowling highlight unavailable."
    h3 = f"Tempo: {fours} four(s), {sixes} six(es), and {extras} extra(s) at RR {sb['runRate']}."

    summary_text = f"Innings {inn} ended on {sb['runs']}/{sb['wickets']} in {sb['overs']} overs (RR {sb['runRate']})."
    return {
        "innings": inn,
        "summary": summary_text,
        "highlights": [h1, h2, h3],
        "ts": time.time(),
    }


async def finalize_summary(mid: str, inn: int, base_summary: Optional[dict] = None):
    s = dict(base_summary) if base_summary else build_innings_summary(mid, inn)
    facts = s["summary"] + " " + " ".join(s["highlights"])
    out = await llm(
        "Summarize this cricket innings in one punchy sentence (max 25 words) using ONLY facts and numbers given.",
        facts,
        max_tokens=60,
    )
    if not out:
        return  # Sync SQL-grounded summary is already persisted and broadcast
    line = out.splitlines()[0].strip().strip('"')
    if not line or len(line) > 220 or line == s["summary"] or not _summary_grounded(line, facts, mid):
        return
    s["summary"] = line
    with db_immediate_tx():
        db.execute(
            "INSERT OR REPLACE INTO summaries(match_id, innings, summary, highlights, ts) VALUES(?,?,?,?,?)",
            (mid, inn, s["summary"], json.dumps(s["highlights"]), s["ts"]),
        )
    hub.publish(mid, {"type": "summary", **s})


# ---------------------------------------------------------------- delivering a ball
def deliver(
    mid: str,
    inn: int,
    batter: str,
    bowler: str,
    bat_runs: int,
    extra: str,
    extra_runs: int,
    wicket: bool,
) -> dict:
    legal = 0 if extra in ("wide", "nb") else 1
    runs = bat_runs + extra_runs
    ts = time.time()
    draft = {
        "batter": batter, "bowler": bowler, "batRuns": bat_runs,
        "extra": extra, "wicket": bool(wicket), "runs": runs,
    }
    initial_comm = template_commentary(draft)

    with db_immediate_tx():
        prev = db.execute(
            "SELECT cr,cw,cl FROM balls WHERE match_id=? AND innings=? ORDER BY seq DESC LIMIT 1",
            (mid, inn),
        ).fetchone()
        cr, cw, cl = (prev["cr"], prev["cw"], prev["cl"]) if prev else (0, 0, 0)
        over = cl // 6
        ballno = (cl + legal - 1) % 6 + 1 if legal else cl % 6
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM balls WHERE match_id=?", (mid,)).fetchone()[0]
        db.execute(
            "INSERT INTO balls VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mid, seq, inn, over, ballno, batter, bowler, runs, bat_runs, extra,
                int(wicket), legal, cr + runs, cw + int(wicket), cl + legal, initial_comm, ts,
            ),
        )
        row = db.execute("SELECT * FROM balls WHERE match_id=? AND seq=?", (mid, seq)).fetchone()
    msg = ball_msg(row)
    hub.publish(mid, msg)  # 1) fan-out immediately (never blocked by LLM)

    try:
        asyncio.get_running_loop()
        spawn(commentate(mid, msg))  # 2) async LLM upgrade if configured
    except RuntimeError:
        pass

    sb = {"innings": inn, **fmt_score(cr + runs, cw + int(wicket), cl + legal)}
    is_chased = target_chased(mid, sb)
    is_end = ended(sb) or is_chased
    is_cycle_end = is_end and _innings_in_cycle(inn) >= MAX_INNINGS
    is_match_done = is_cycle_end and not _is_cycle_match(mid)
    over_done = bool(legal and (cl + 1) % 6 == 0)

    if over_done or is_end:
        over_runs = db.execute(
            "SELECT COALESCE(SUM(runs),0) FROM balls WHERE match_id=? AND innings=? AND over=?",
            (mid, inn, over),
        ).fetchone()[0]
        hub.publish(
            mid,
            {
                "type": "over_complete",
                "innings": inn,
                "over": over,
                "runs": over_runs,
                "bucket": BUCKETS[bucket_of(over_runs)],
                "nextInnings": None if is_match_done else (inn + 1 if is_end else inn),
                "nextOver": None if is_match_done else (0 if is_end else over + 1),
                "matchEnded": is_match_done,
                "cycleCompleted": is_cycle_end,
                "cycle": _cycle_of(inn + 1) if (is_cycle_end and _is_cycle_match(mid)) else _cycle_of(inn),
                "result": match_result(mid, sb) if is_cycle_end else None,
            },
        )
        if settle(mid, inn, is_end):
            hub.publish(mid, {"type": "leaderboard", "leaderboard": leaderboard(mid, 10)})

    if is_end:
        # Store instant SQL-grounded summary synchronously so REST reads immediately see it
        sync_sum = build_innings_summary(mid, inn)
        with db_immediate_tx():
            db.execute(
                "INSERT OR REPLACE INTO summaries(match_id, innings, summary, highlights, ts) VALUES(?,?,?,?,?)",
                (mid, inn, sync_sum["summary"], json.dumps(sync_sum["highlights"]), sync_sum["ts"]),
            )
        hub.publish(mid, {"type": "summary", **sync_sum})
        try:
            asyncio.get_running_loop()
            spawn(finalize_summary(mid, inn, sync_sum))
        except RuntimeError:
            pass

    return msg


BAT = ["Rohit", "Gill", "Kohli", "Iyer", "Pant", "Pandya", "Jadeja", "Axar", "Kuldeep", "Bumrah", "Siraj", "Shami"]
BOWL = ["Starc", "Cummins", "Hazlewood", "Zampa", "Maxwell"]


def sim_ball(mid: str) -> dict:
    sb = scoreboard(mid)
    if is_match_complete(mid, sb):
        raise ValueError("match completed")
    if sb["innings"] == 0:
        inn = 1
    elif innings_ended(mid, sb["innings"], sb):
        inn = sb["innings"] + 1
    else:
        inn = sb["innings"]
    prev = sb if inn == sb["innings"] else {"legalBalls": 0, "wickets": 0}
    w, over = prev["wickets"], prev["legalBalls"] // 6
    batter = random.choice(BAT[min(w, len(BAT) - 2): min(w, len(BAT) - 2) + 2])
    bowler = BOWL[over % len(BOWL)]
    r = random.random()
    if r < 0.04:
        return deliver(mid, inn, batter, bowler, 0, "wide", 1, False)
    if r < 0.06:
        return deliver(mid, inn, batter, bowler, random.choice([0, 1, 4]), "nb", 1, False)
    if r < 0.11:
        return deliver(mid, inn, batter, bowler, 0, "", 0, True)
    runs = random.choices([0, 1, 2, 3, 4, 6], [33, 33, 9, 1, 14, 10])[0]
    return deliver(mid, inn, batter, bowler, runs, "", 0, False)


async def sim_loop():
    while True:
        try:
            if not _is_cycle_match(DEMO_MATCH_ID) and is_match_complete(DEMO_MATCH_ID):
                return
            sim_ball(DEMO_MATCH_ID)
        except ValueError:
            if not _is_cycle_match(DEMO_MATCH_ID):
                return
        except Exception as e:
            print("sim error:", e)
        await asyncio.sleep(SIM_INTERVAL)


def _resolve_cors_origins() -> list[str]:
    if CORS_ORIGINS:
        return CORS_ORIGINS
    # In production, default to same-origin only (no wildcard CORS)
    return [] if IS_PROD else ["*"]


def _validate_production_config():
    if not IS_PROD:
        return
    raw_secret = os.getenv("SECRET", "").strip()
    if len(raw_secret) < 16:
        raise RuntimeError("ENV=production requires SECRET env var with at least 16 characters.")
    ap = os.getenv("ADMIN_PASSWORD", "")
    ae = os.getenv("ADMIN_EMAIL", "")
    if ae and len(ap) < 8:
        raise RuntimeError("ENV=production requires ADMIN_PASSWORD of at least 8 characters when ADMIN_EMAIL is set.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    _validate_production_config()
    if _SECRET_EPHEMERAL:
        print("WARNING: SECRET env var not set; using ephemeral token secret (tokens reset on restart and won't verify across instances).")
    if REDIS_URL and aioredis is None:
        print("WARNING: REDIS_URL is set, but the 'redis' package is not installed; multi-instance pub/sub is disabled.")
    if IS_PROD and not CORS_ORIGINS:
        print("INFO: CORS_ORIGINS unset in production; cross-origin browser requests are disabled (same-origin only).")
    ae, ap = os.getenv("ADMIN_EMAIL"), os.getenv("ADMIN_PASSWORD")
    if ae and ap and not db.execute("SELECT 1 FROM users WHERE email=?", (ae.lower(),)).fetchone():
        salt = secrets.token_bytes(16)
        db.execute(
            "INSERT INTO users(email,name,salt,pw,role) VALUES(?,?,?,?,'admin')",
            (ae.lower(), "Admin", salt, hash_pw(ap, salt)),
        )
        db.commit()
    if REDIS_URL:
        await hub.start_redis(REDIS_URL)
    task = asyncio.create_task(sim_loop()) if SIM_ON else None
    yield
    if task:
        task.cancel()
    await hub.stop_redis()


app = FastAPI(title="Krikbuzz Live", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_resolve_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

@app.middleware("http")
async def _no_stale_app_shell(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in ("/", "/static/app.js", "/static/styles.css"):
        response.headers["Cache-Control"] = "no-cache"
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def need_match(mid: str):
    if not db.execute("SELECT 1 FROM matches WHERE id=?", (mid,)).fetchone():
        raise HTTPException(404, "match not found")


# ---------------------------------------------------------------- Web App & PWA routes
@app.get("/", include_in_schema=False)
async def index():
    p = STATIC_DIR / "index.html"
    if not p.exists():
        return {"service": "Krikbuzz Live", "status": "ok"}
    return FileResponse(p)


@app.get("/manifest.webmanifest", include_in_schema=False)
async def manifest():
    p = STATIC_DIR / "manifest.webmanifest"
    return FileResponse(p, media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    p = STATIC_DIR / "sw.js"
    return FileResponse(
        p,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/icon.svg", include_in_schema=False)
async def icon_svg():
    return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon-192.png", include_in_schema=False)
async def icon_192():
    return FileResponse(STATIC_DIR / "icon-192.png", media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon-512.png", include_in_schema=False)
async def icon_512():
    return FileResponse(STATIC_DIR / "icon-512.png", media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


# ---------------------------------------------------------------- REST API
@app.get("/api/health")
async def health():
    return {"status": "ok"}


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/auth/signup")
async def signup(c: Cred, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    _check_rate(_auth_hits, f"signup:{ip}", limit=10, window=60.0, msg="too many signup attempts; try again soon")
    email = c.email.strip().lower()
    if not EMAIL_RE.match(email) or len(c.password) < 8 or not (c.name and 1 <= len(c.name.strip()) <= 50):
        raise HTTPException(422, "valid email, name (1-50 chars), and password (min 8 chars) required")
    salt = secrets.token_bytes(16)
    pw = await asyncio.to_thread(hash_pw, c.password, salt)
    # Role is strictly forced to 'fan' on the server regardless of client payload
    try:
        with db_immediate_tx():
            cur = db.execute(
                "INSERT INTO users(email,name,salt,pw,role) VALUES(?,?,?,?,'fan')",
                (email, c.name.strip(), salt, pw),
            )
            u = db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "email already registered")
    response.headers["Cache-Control"] = "no-store"
    return {"token": sign(u["id"]), "user": pub_user(u)}


@app.post("/api/auth/login")
async def login(c: Cred, request: Request, response: Response):
    email = c.email.strip().lower()
    ip = request.client.host if request.client else "unknown"
    _check_rate(_auth_hits, f"login:{ip}:{email}", limit=25, window=60.0, msg="too many login attempts; try again soon")
    u = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    salt = u["salt"] if u else b"\0" * 16
    pw = await asyncio.to_thread(hash_pw, c.password, salt)
    if not u or not hmac.compare_digest(pw, u["pw"]):
        raise HTTPException(401, "invalid credentials")
    response.headers["Cache-Control"] = "no-store"
    return {"token": sign(u["id"]), "user": pub_user(u)}


@app.get("/api/auth/me")
async def me(response: Response, user=Depends(current_user)):
    response.headers["Cache-Control"] = "no-store"
    return {"user": pub_user(user)}


@app.get("/api/matches")
async def matches():
    rows = db.execute("SELECT * FROM matches").fetchall()
    return {
        "matches": [
            {"id": m["id"], "name": m["name"], "scoreboard": scoreboard(m["id"])} for m in rows
        ]
    }


@app.get("/api/matches/{mid}")
async def match(mid: str):
    need_match(mid)
    row = db.execute("SELECT * FROM matches WHERE id=?", (mid,)).fetchone()
    return {"id": mid, "name": row["name"], "scoreboard": scoreboard(mid)}


@app.get("/api/matches/{mid}/scorecard")
async def scorecard(mid: str):
    need_match(mid)
    return build_scorecard(mid)


@app.get("/api/matches/{mid}/balls")
async def balls(mid: str, since: int = 0):
    need_match(mid)
    return {"balls": balls_since(mid, since)}


@app.get("/api/matches/{mid}/summaries")
async def summaries(mid: str):
    need_match(mid)
    rows = db.execute(
        "SELECT innings, summary, highlights, ts FROM summaries WHERE match_id=? ORDER BY innings DESC",
        (mid,),
    ).fetchall()
    return {
        "summaries": [
            {
                "innings": r["innings"],
                "summary": r["summary"],
                "highlights": json.loads(r["highlights"]),
                "ts": r["ts"],
            }
            for r in rows
        ]
    }


class SimReq(BaseModel):
    count: int = 1


@app.post("/api/matches/{mid}/simulate")
async def simulate(mid: str, req: SimReq = SimReq(), user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "admin only")
    with db_immediate_tx():
        db.execute("INSERT OR IGNORE INTO matches VALUES(?,?)", (mid, mid))
    if is_match_complete(mid):
        raise HTTPException(409, "match already completed")
    out = []
    for _ in range(max(1, min(req.count, 130))):
        try:
            out.append(sim_ball(mid))
        except ValueError:
            break
    return {"balls": out}


class PredReq(BaseModel):
    innings: int
    over: int
    bucket: str


@app.post("/api/matches/{mid}/predictions")
async def predict(mid: str, p: PredReq, user=Depends(current_user)):
    need_match(mid)
    if p.bucket not in BUCKETS or not (0 <= p.over < OVERS) or p.innings < 1:
        raise HTTPException(422, "bucket must be 0-5, 6-10 or 11+; over 0-19; innings >= 1")
    if not _is_cycle_match(mid) and p.innings > MAX_INNINGS:
        raise HTTPException(422, f"innings must be between 1 and {MAX_INNINGS}")
    sb = scoreboard(mid)
    if is_match_complete(mid, sb):
        raise HTTPException(409, "match completed: predictions are locked")
    last = db.execute(
        "SELECT innings, over FROM balls WHERE match_id=? ORDER BY seq DESC LIMIT 1", (mid,)
    ).fetchone()
    if last:
        if p.innings < last["innings"] or (p.innings == last["innings"] and innings_ended(mid, last["innings"])):
            raise HTTPException(409, "innings already completed: predictions are locked")
        if (p.innings, p.over) <= (last["innings"], last["over"]):
            raise HTTPException(409, "over already started: predictions are locked")
        if p.innings > last["innings"] + 1:
            raise HTTPException(422, "innings too far ahead")
    try:
        with db_immediate_tx():
            db.execute(
                "INSERT INTO preds(match_id,user_id,innings,over,bucket) VALUES(?,?,?,?,?)",
                (mid, user["id"], p.innings, p.over, BUCKETS.index(p.bucket)),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "already predicted this over")
    return {"ok": True, "innings": p.innings, "over": p.over, "bucket": p.bucket}


@app.get("/api/matches/{mid}/predictions")
async def my_predictions(mid: str, response: Response, user=Depends(current_user)):
    need_match(mid)
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(
        "SELECT innings, over, bucket, points FROM preds WHERE match_id=? AND user_id=? ORDER BY innings DESC, over DESC LIMIT 40",
        (mid, user["id"]),
    ).fetchall()
    out = []
    for r in rows:
        ov = db.execute(
            "SELECT COUNT(*) cnt, COALESCE(SUM(runs),0) runs, COALESCE(SUM(legal),0) legal FROM balls WHERE match_id=? AND innings=? AND over=?",
            (mid, r["innings"], r["over"]),
        ).fetchone()
        is_scored = r["points"] is not None
        out.append({
            "innings": r["innings"],
            "over": r["over"],
            "bucket": BUCKETS[r["bucket"]],
            "points": r["points"],
            "status": "scored" if is_scored else "pending",
            "actualRuns": ov["runs"] if (ov["legal"] > 0 or (is_scored and ov["cnt"] > 0)) else None,
            "actualBucket": BUCKETS[bucket_of(ov["runs"])] if (ov["legal"] >= 6 or (is_scored and ov["cnt"] > 0)) else None,
        })
    return {"predictions": out}


@app.get("/api/matches/{mid}/leaderboard")
async def lb(mid: str):
    need_match(mid)
    return {"leaderboard": leaderboard(mid)}


# ---------------------------------------------------------------- Fan Chat & Moderation
LEET = str.maketrans({
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b",
    "@": "a", "$": "s", "!": "i", "|": "i",
})
ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
SPACED_LETTERS = re.compile(r"(?<![a-z])(?:[a-z][\s._*\-]+){2,}[a-z](?![a-z])")
MASKED_PATTERNS = [
    re.compile(r"\bf[\W_]*[u*@#]+[\W_]*c[\W_]*k", re.I),
    re.compile(r"\bs[\W_]*h[\W_]*[i1!*]+[\W_]*t", re.I),
    re.compile(r"\bb[\W_]*[i1!*]+[\W_]*t[\W_]*c[\W_]*h", re.I),
    re.compile(r"\ba[\W_]*[s$*]+[\W_]*[s$*]+[\W_]*h[\W_]*[o0*]+[\W_]*l[\W_]*e", re.I),
    re.compile(r"\bc[\W_]*[u*]+[\W_]*n[\W_]*t", re.I),
    re.compile(r"\b[i1!*|][\W_]*d[\W_]*[i1!*|][\W_]*[o0*][\W_]*t", re.I),
    re.compile(r"\bm[\W_]*[o0*][\W_]*r[\W_]*[o0*][\W_]*n", re.I),
    re.compile(r"\bs[\W_]*t[\W_]*[u*]+[\W_]*p[\W_]*[i1!*|][\W_]*d", re.I),
    re.compile(r"\bd[\W_]*[i1!*|][\W_]*c[\W_]*k", re.I),
    re.compile(r"\bs[\W_]*t[\W_]*f[\W_]*u\b", re.I),
]
STEMS = [
    "fuck", "shit", "bitch", "bastard", "asshole", "cunt", "slut", "whore",
    "madarchod", "bhenchod", "chutiya", "bsdk", "nigg", "faggot", "retard",
    "idiot", "moron", "dumbass", "dickhead", "dipshit", "jackass", "bullshit",
    "scumbag", "douche", "prick", "stfu", "loser",
]
EXACT_INSULTS = {"jerk", "dick", "twat", "wanker", "dumb", "stupid"}
DIRECTED_INSULTS = re.compile(
    r"\b(?:u|you|ur|youre|you\s+re)\s+"
    r"(?:(?:r|are|is|re|such|so|very|really|totally|literally|just|freaking|effing|a|an|the)\s+)+"
    r"(?:idiot\w*|moron\w*|stupid|dumb\w*|loser\w*|clown\w*|jerk\w*|trash|garbage|pathetic|"
    r"worthless|useless|fool\w*|brainless|scum\w*|dick\w*|prick\w*|suck\w*)\b"
    r"|\b(?:u|you)\s+(?:suck|stink)\b"
    r"|\b(?:shut\s+(?:the\s+\w+\s+)?up|stfu|gtfo|piece\s+of\s+sh\w+|son\s+of\s+a\s+b\w+)\b"
)
THREATS = re.compile(r"kill\s+(yourself|urself)|\bkys\b|go\s+die|i\s+will\s+(kill|hurt)\s+you|\brape\b")


def _normalize_for_mod(text: str) -> tuple[str, str]:
    cleaned = ZERO_WIDTH.sub("", text)
    deacc = "".join(ch for ch in unicodedata.normalize("NFKD", cleaned) if not unicodedata.combining(ch))
    raw = deacc.lower().translate(LEET)
    # Variant 1: preserve double letters (e.g. "asshole"), collapse 3+ repeats
    v1 = re.sub(r"(.)\1{2,}", r"\1\1", raw)
    # Variant 2: collapse all repeats (catches "iiidddiiiooot" -> "idiot")
    v2 = re.sub(r"(.)\1+", r"\1", raw)
    # Join spaced/punctuated single-letter obfuscations like "i d i o t" or "i.d.i.o.t"
    v1 = SPACED_LETTERS.sub(lambda m: re.sub(r"[\s._*\-]+", "", m.group(0)), v1)
    v2 = SPACED_LETTERS.sub(lambda m: re.sub(r"[\s._*\-]+", "", m.group(0)), v2)
    return v1, v2


def heuristic_abusive(text: str) -> bool:
    stripped = ZERO_WIDTH.sub("", text).lower()
    if any(p.search(stripped) for p in MASKED_PATTERNS):
        return True
    v1, v2 = _normalize_for_mod(text)
    for variant in (v1, v2):
        if THREATS.search(variant) or DIRECTED_INSULTS.search(variant):
            return True
        toks = re.findall(r"[a-z]+", variant)
        if any(t in EXACT_INSULTS for t in toks):
            return True
        # Word-boundary aware stem matching avoids Scunthorpe/Essex/class false positives
        if any(
            (s in t) if len(s) >= 6 else (t.startswith(s) or t.endswith(s))
            for t in toks
            for s in STEMS
        ):
            return True
    return False


async def abusive(text: str) -> bool:
    if heuristic_abusive(text):
        return True
    v = await llm(
        "You are a chat moderator for a live cricket fan chat. Reply with exactly BLOCK if the message "
        "contains abuse, hate, harassment or threats, otherwise reply with exactly ALLOW.",
        text,
        max_tokens=10,
    )
    return bool(v) and v.strip().upper().startswith("BLOCK")


class ChatReq(BaseModel):
    text: str


@app.post("/api/matches/{mid}/chat")
async def chat(mid: str, c: ChatReq, user=Depends(current_user)):
    need_match(mid)
    _check_rate(_chat_hits, user["id"], limit=5, window=10.0, msg="rate limit: 5 messages per 10 seconds")
    text = c.text.strip()
    if not text or len(text) > 300:
        raise HTTPException(422, "message must be 1-300 characters")
    if await abusive(text):
        raise HTTPException(422, "message blocked by moderation")
    now = time.time()
    with db_immediate_tx():
        cur = db.execute(
            "INSERT INTO chat(match_id,user_id,name,text,ts) VALUES(?,?,?,?,?)",
            (mid, user["id"], user["name"], text, now),
        )
    m = {"type": "chat", "id": cur.lastrowid, "user": user["name"], "text": text, "ts": now}
    hub.publish(mid, m)
    return m


@app.get("/api/matches/{mid}/chat")
async def chat_history(mid: str, response: Response, limit: int = 50):
    need_match(mid)
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(
        "SELECT id,name,text,ts FROM chat WHERE match_id=? ORDER BY id DESC LIMIT ?",
        (mid, max(1, min(limit, 200))),
    ).fetchall()
    return {
        "messages": [
            {"id": r["id"], "user": r["name"], "text": r["text"], "ts": r["ts"]}
            for r in reversed(rows)
        ]
    }


# ---------------------------------------------------------------- Ask the match (SQL-grounded only)
NO = "I can't answer that from the recorded match data."


def ask_answer(mid: str, q: str) -> tuple[str, bool]:
    ql = q.lower().strip()
    if re.search(
        r"will win|going to win|predict|forecast|who wins|chance|probabilit|weather|rain|pitch|injur|salary|age\b|wife|born|height|toss",
        ql,
    ):
        return NO, False
    if not db.execute("SELECT 1 FROM balls WHERE match_id=? LIMIT 1", (mid,)).fetchone():
        return "No balls have been bowled yet, so there is nothing to report.", True

    sb = scoreboard(mid)

    # Leaderboard query
    if re.search(r"leaderboard|leading fan|top fan|prediction.*leader|most points", ql):
        top = leaderboard(mid, 1)
        if not top:
            return "No predictions have been scored yet.", True
        return f"{top[0]['name']} leads the prediction leaderboard with {top[0]['points']} points.", True

    # Over-specific query (e.g. "runs in over 2" or "what happened in over 0")
    ov_m = re.search(r"\bover\s+(\d+)\b", ql)
    if ov_m:
        ov_num = int(ov_m.group(1))
        rows = db.execute(
            "SELECT SUM(runs) r, SUM(wicket) w, SUM(legal) l FROM balls WHERE match_id=? AND innings=? AND over=?",
            (mid, sb["innings"], ov_num),
        ).fetchone()
        if not rows or rows["r"] is None:
            return f"Over {ov_num} has not been bowled in innings {sb['innings']} yet.", True
        return (
            f"Innings {sb['innings']}, Over {ov_num}: {rows['r']} run(s), {rows['w']} wicket(s), "
            f"{rows['l']} legal ball(s).",
            True,
        )

    # Specific player stats (check recorded batters/bowlers)
    bat_names = [r["batter"] for r in db.execute("SELECT DISTINCT batter FROM balls WHERE match_id=?", (mid,)).fetchall()]
    bowl_names = [r["bowler"] for r in db.execute("SELECT DISTINCT bowler FROM balls WHERE match_id=?", (mid,)).fetchall()]
    mentioned_bat = next((p for p in bat_names if re.search(rf"\b{re.escape(p.lower())}\b", ql)), None)
    mentioned_bowl = next((p for p in bowl_names if re.search(rf"\b{re.escape(p.lower())}\b", ql)), None)

    if mentioned_bat and re.search(r"run|score|bat|strike|four|six|stat|how many|doing", ql):
        r = db.execute(
            """SELECT SUM(bat_runs) runs,
                      SUM(CASE WHEN extra='' OR extra='nb' THEN 1 ELSE 0 END) bf,
                      SUM(CASE WHEN bat_runs=4 AND extra IN ('','nb') THEN 1 ELSE 0 END) f4,
                      SUM(CASE WHEN bat_runs=6 AND extra IN ('','nb') THEN 1 ELSE 0 END) s6
               FROM balls WHERE match_id=? AND batter=?""",
            (mid, mentioned_bat),
        ).fetchone()
        sr = round(r["runs"] * 100 / r["bf"], 1) if r["bf"] else 0.0
        return (
            f"{mentioned_bat} has scored {r['runs']} run(s) off {r['bf']} ball(s) "
            f"(SR {sr}, {r['f4']} four(s), {r['s6']} six(es)) in this match.",
            True,
        )

    if mentioned_bowl and re.search(r"wicket|bowl|conced|econ|stat|over|how many|took|taken", ql):
        r = db.execute(
            """SELECT SUM(wicket) w, SUM(runs) runs, SUM(legal) l
               FROM balls WHERE match_id=? AND bowler=?""",
            (mid, mentioned_bowl),
        ).fetchone()
        econ = round(r["runs"] * 6 / r["l"], 2) if r["l"] else 0.0
        return (
            f"{mentioned_bowl} has taken {r['w']} wicket(s) for {r['runs']} run(s) "
            f"in {r['l'] // 6}.{r['l'] % 6} overs (Econ {econ}) in this match.",
            True,
        )

    if re.search(r"top scorer|most runs|highest scor|leading (run|bat)|best bat|scored (the )?most", ql):
        rows = db.execute(
            "SELECT batter, SUM(bat_runs) s FROM balls WHERE match_id=? GROUP BY batter ORDER BY s DESC, batter",
            (mid,),
        ).fetchall()
        top = [r for r in rows if r["s"] == rows[0]["s"]]
        return (
            f"{' and '.join(r['batter'] for r in top)} "
            f"{'are tied as top scorers' if len(top) > 1 else 'is the top scorer'} "
            f"with {rows[0]['s']} runs in this match.",
            True,
        )

    if re.search(r"(most|top|leading|best).*(wicket|bowler)|who.*(took|taken|has).*wicket", ql):
        rows = db.execute(
            "SELECT bowler, SUM(wicket) w FROM balls WHERE match_id=? GROUP BY bowler ORDER BY w DESC, bowler",
            (mid,),
        ).fetchall()
        if rows[0]["w"] == 0:
            return "No wickets have fallen yet.", True
        top = [r for r in rows if r["w"] == rows[0]["w"]]
        return (
            f"{' and '.join(r['bowler'] for r in top)} "
            f"{'lead' if len(top) > 1 else 'leads'} with {rows[0]['w']} wicket(s) in this match.",
            True,
        )

    if "wicket" in ql:
        return f"{sb['wickets']} wicket(s) have fallen in innings {sb['innings']}.", True
    if re.search(r"run rate|\brr\b", ql):
        return f"The run rate in innings {sb['innings']} is {sb['runRate']} after {sb['overs']} overs.", True
    if re.search(r"\bsix(es)?\b", ql):
        n = db.execute(
            "SELECT COUNT(*) FROM balls WHERE match_id=? AND bat_runs=6 AND extra IN ('','nb')", (mid,)
        ).fetchone()[0]
        return f"{n} six(es) have been hit in this match.", True
    if re.search(r"\bfours?\b|boundar", ql):
        n = db.execute(
            "SELECT COUNT(*) FROM balls WHERE match_id=? AND bat_runs=4 AND extra IN ('','nb')", (mid,)
        ).fetchone()[0]
        return f"{n} four(s) have been hit in this match.", True
    if re.search(r"extras?|\bwides?\b|no.?balls?", ql):
        n = db.execute(
            "SELECT COUNT(*) FROM balls WHERE match_id=? AND extra!=''", (mid,)
        ).fetchone()[0]
        return f"{n} extra delivery(ies) (wides/no-balls) have been bowled in this match.", True
    if re.search(r"score|total|runs so far|how many runs|current", ql):
        return f"Innings {sb['innings']}: {sb['runs']}/{sb['wickets']} after {sb['overs']} overs.", True
    if re.search(r"last ball|latest ball|just happened|recent", ql):
        r = db.execute(
            "SELECT * FROM balls WHERE match_id=? ORDER BY seq DESC LIMIT 1", (mid,)
        ).fetchone()
        extra_str = f" ({r['extra']})" if r["extra"] else ""
        return (
            f"Over {r['over']}.{r['ball']}: {r['bowler']} to {r['batter']}, "
            f"{r['runs']} run(s){extra_str}{', WICKET' if r['wicket'] else ''}.",
            True,
        )

    return NO, False


class AskReq(BaseModel):
    question: str


@app.post("/api/matches/{mid}/ask")
async def ask(mid: str, a: AskReq, response: Response, user=Depends(current_user)):
    need_match(mid)
    _check_rate(_ask_hits, user["id"], limit=30, window=60.0, msg="ask rate limit exceeded; slow down slightly")
    q = a.question.strip()
    if not q or len(q) > 300:
        raise HTTPException(422, "question must be 1-300 characters")
    answer, grounded = ask_answer(mid, q)
    source = "sql" if grounded else "refusal"
    now = time.time()
    with db_immediate_tx():
        db.execute(
            "INSERT INTO ask_history(match_id, user_id, question, answer, grounded, source, ts) VALUES(?,?,?,?,?,?,?)",
            (mid, user["id"], q, answer, int(grounded), source, now),
        )
    response.headers["Cache-Control"] = "no-store"
    return {"answer": answer, "grounded": grounded, "source": source}


@app.get("/api/matches/{mid}/ask")
async def ask_history(mid: str, response: Response, limit: int = 50, user=Depends(current_user)):
    need_match(mid)
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(
        "SELECT id, question, answer, grounded, source, ts FROM ask_history "
        "WHERE match_id=? AND user_id=? ORDER BY id DESC LIMIT ?",
        (mid, user["id"], max(1, min(limit, 100))),
    ).fetchall()
    return {
        "history": [
            {
                "id": r["id"],
                "question": r["question"],
                "answer": r["answer"],
                "grounded": bool(r["grounded"]),
                "source": r["source"],
                "ts": r["ts"],
            }
            for r in reversed(rows)
        ]
    }


# ---------------------------------------------------------------- WebSocket
@app.websocket("/ws")
async def ws(websocket: WebSocket, matchId: str = "demo", since: int = 0):
    if not db.execute("SELECT 1 FROM matches WHERE id=?", (matchId,)).fetchone():
        await websocket.close(code=4404)
        return
    await websocket.accept()
    q: asyncio.Queue = asyncio.Queue()
    # Replay and room registration happen with NO await between them:
    # guaranteed zero missed, duplicated, or out-of-order deliveries.
    for m in balls_since(matchId, since):
        q.put_nowait(json.dumps(m))
    hub.rooms[matchId].add(q)

    async def writer():
        while (s := await q.get()) is not None:
            await websocket.send_text(s)
        await websocket.close()

    wt = asyncio.create_task(writer())
    try:
        while True:
            txt = await websocket.receive_text()
            if txt == "ping":
                q.put_nowait('{"type":"pong"}')
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.rooms[matchId].discard(q)
        wt.cancel()
