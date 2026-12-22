"""Phase 3 comprehensive integration, security, AI, WebSocket, PWA, and G1 Redis pub/sub tests."""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from unittest.mock import AsyncMock

os.environ.pop("LLM_URL", None)
os.environ.pop("LLM_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.update(
    DB_PATH=":memory:",
    SIM="0",
    ADMIN_EMAIL="admin@k.com",
    ADMIN_PASSWORD="adminpass1",
    SECRET="phase3-test-secret",
)

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app as A


@pytest.fixture(autouse=True)
def isolate_llm(monkeypatch):
    monkeypatch.delenv("LLM_URL", raising=False)
    monkeypatch.delenv("LLM_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(A, "llm", AsyncMock(return_value=None))
    monkeypatch.setattr(
        A,
        "_llm_sync",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("External _llm_sync called")),
    )


def H(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def reset_state():
    A.db.executescript("""
        DELETE FROM balls;
        DELETE FROM preds;
        DELETE FROM chat;
        DELETE FROM summaries;
        DELETE FROM ask_history;
        DELETE FROM users;
        DELETE FROM matches;
        INSERT INTO matches VALUES('demo', 'Krikbuzz XI vs Live XI');
    """)
    A.db.commit()
    A._chat_hits.clear()
    A._ask_hits.clear()
    A._auth_hits.clear()
    salt = os.urandom(16)
    A.db.execute(
        "INSERT INTO users(email,name,salt,pw,role) VALUES(?,?,?,?,'admin')",
        ("admin@k.com", "Admin", salt, A.hash_pw("adminpass1", salt)),
    )
    A.db.commit()


def signup(c: TestClient, email: str, name: str = "Fan") -> dict:
    r = c.post("/api/auth/signup", json={"email": email, "password": "password1", "name": name})
    assert r.status_code == 200, r.text
    return r.json()


def _make_token(uid: int, exp: int, secret: str) -> str:
    p = base64.urlsafe_b64encode(json.dumps({"u": uid, "e": exp}).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), p.encode(), hashlib.sha256).hexdigest()
    return f"{p}.{sig}"


# ---------------------------------------------------------------- Auth & Security
def test_token_security_and_live_role_recheck():
    reset_state()
    with TestClient(A.app) as c:
        fan_data = signup(c, "sec@x.com", "SecFan")
        uid = fan_data["user"]["id"]
        tok = fan_data["token"]

        # Expired token
        expired = _make_token(uid, int(time.time()) - 10, A.SECRET)
        assert c.get("/api/auth/me", headers=H(expired)).status_code == 401

        # Wrong signature / wrong secret
        wrong_secret = _make_token(uid, int(time.time()) + 3600, "wrong-secret")
        assert c.get("/api/auth/me", headers=H(wrong_secret)).status_code == 401

        # Tampered payload with original signature
        _, sig = tok.split(".")
        fake_p = base64.urlsafe_b64encode(json.dumps({"u": 1, "e": int(time.time()) + 3600}).encode()).decode().rstrip("=")
        assert c.get("/api/auth/me", headers=H(f"{fake_p}.{sig}")).status_code == 401

        # Malformed tokens
        for bad in ("", "not-a-token", "a.b.c", "Basic abc"):
            hdr = {"Authorization": bad} if bad.startswith("Basic") else H(bad)
            assert c.get("/api/auth/me", headers=hdr).status_code == 401

        # Protected endpoints reject unauthenticated callers
        assert c.post("/api/matches/demo/predictions", json={"innings": 1, "over": 0, "bucket": "0-5"}).status_code == 401
        assert c.get("/api/matches/demo/predictions").status_code == 401
        assert c.post("/api/matches/demo/chat", json={"text": "hi"}).status_code == 401
        assert c.post("/api/matches/demo/ask", json={"question": "score?"}).status_code == 401
        assert c.post("/api/matches/demo/simulate", json={"count": 1}).status_code == 401

        # Live DB role promotion & demotion reflected immediately (no stale token role)
        assert c.post("/api/matches/demo/simulate", headers=H(tok), json={"count": 1}).status_code == 403
        A.db.execute("UPDATE users SET role='admin' WHERE id=?", (uid,))
        A.db.commit()
        assert c.get("/api/auth/me", headers=H(tok)).json()["user"]["role"] == "admin"
        assert c.post("/api/matches/demo/simulate", headers=H(tok), json={"count": 1}).status_code == 200
        A.db.execute("UPDATE users SET role='fan' WHERE id=?", (uid,))
        A.db.commit()
        assert c.post("/api/matches/demo/simulate", headers=H(tok), json={"count": 1}).status_code == 403

        # Signup validation errors
        for payload in (
            {"email": "bad-email", "password": "password1", "name": "Ok"},
            {"email": "ok@x.com", "password": "short", "name": "Ok"},
            {"email": "ok@x.com", "password": "password1", "name": "   "},
            {"email": "ok@x.com", "password": "password1", "name": "x" * 51},
        ):
            assert c.post("/api/auth/signup", json=payload).status_code == 422


def test_login_rate_limit_and_404s():
    reset_state()
    with TestClient(A.app) as c:
        for _ in range(25):
            r = c.post("/api/auth/login", json={"email": "nobody@x.com", "password": "wrongpassword"})
            assert r.status_code == 401
        rl = c.post("/api/auth/login", json={"email": "nobody@x.com", "password": "wrongpassword"})
        assert rl.status_code == 429
        assert int(rl.headers["retry-after"]) >= 1

        tok = signup(c, "m404@x.com", "F")["token"]
        for path in (
            "/api/matches/missing",
            "/api/matches/missing/scorecard",
            "/api/matches/missing/balls",
            "/api/matches/missing/summaries",
            "/api/matches/missing/leaderboard",
            "/api/matches/missing/chat",
        ):
            assert c.get(path).status_code == 404
        assert c.get("/api/matches/missing/predictions", headers=H(tok)).status_code == 404
        assert c.post("/api/matches/missing/predictions", headers=H(tok), json={"innings": 1, "over": 0, "bucket": "0-5"}).status_code == 404
        assert c.post("/api/matches/missing/chat", headers=H(tok), json={"text": "hi"}).status_code == 404
        assert c.post("/api/matches/missing/ask", headers=H(tok), json={"question": "score?"}).status_code == 404


# ---------------------------------------------------------------- WebSocket & Events
def test_websocket_events_ping_and_4404():
    reset_state()
    with TestClient(A.app) as c:
        # Unknown match closes with 4404
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect("/ws?matchId=unknown&since=0") as ws:
                ws.receive_text()
        assert exc.value.code == 4404

        fan = signup(c, "wsfan@x.com", "WSFan")["token"]
        admin = c.post("/api/auth/login", json={"email": "admin@k.com", "password": "adminpass1"}).json()["token"]
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 0, "bucket": "0-5"}).status_code == 200

        with c.websocket_connect("/ws?matchId=demo&since=0") as ws:
            # Ping / pong keepalive
            ws.send_text("ping")
            assert ws.receive_json() == {"type": "pong"}

            # Live chat broadcast
            c.post("/api/matches/demo/chat", headers=H(fan), json={"text": "Hello stadium!"})
            chat_ev = ws.receive_json()
            assert chat_ev["type"] == "chat" and chat_ev["text"] == "Hello stadium!"

            # Chat rate limit returns Retry-After >= 1
            for _ in range(4):
                assert c.post("/api/matches/demo/chat", headers=H(fan), json={"text": "cheer"}).status_code == 200
            rl = c.post("/api/matches/demo/chat", headers=H(fan), json={"text": "spam"}).status_code
            assert rl == 429

            # Complete over 0 (6 legal balls) -> ball x6, over_complete, leaderboard events
            for _ in range(6):
                A.deliver("demo", 1, "Rohit", "Starc", 0, "", 0, False)
            seen_types = set()
            for _ in range(15):
                ev = ws.receive_json()
                seen_types.add(ev["type"])
                if {"ball", "over_complete", "leaderboard"} <= seen_types:
                    break
            assert {"ball", "over_complete", "leaderboard"} <= seen_types

        # Admin simulate creates isolated match2 and never leaks to demo
        c.post("/api/matches/match2/simulate", headers=H(admin), json={"count": 2})
        assert len(c.get("/api/matches/match2/balls").json()["balls"]) == 2
        assert len(c.get("/api/matches/demo/balls").json()["balls"]) == 6
        assert len(c.get("/api/matches").json()["matches"]) == 2


def test_hub_slow_consumer_drop():
    h = A.Hub()
    q = asyncio.Queue()
    for i in range(2001):
        q.put_nowait(str(i))
    h.rooms["demo"].add(q)
    h.local_publish("demo", '{"type":"ball"}')
    assert q not in h.rooms["demo"]


# ---------------------------------------------------------------- Complete Ask AI Coverage
def test_ask_ai_all_branches_and_rate_limit():
    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "ask@x.com", "Asker")["token"]

        # Empty match response
        r0 = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "What is the score?"}).json()
        assert r0["grounded"] is True and "No balls" in r0["answer"]

        # Build controlled match data with ties, fours, sixes, extras, wickets
        A.deliver("demo", 1, "Rohit", "Starc", 4, "", 0, False)      # 4 (4)
        A.deliver("demo", 1, "Kohli", "Starc", 4, "", 0, False)      # 4 (4) - tie top scorer
        A.deliver("demo", 1, "Gill", "Cummins", 6, "", 0, False)     # 6 (6) - now Gill leads
        A.deliver("demo", 1, "Rohit", "Cummins", 2, "", 0, True)     # wicket #1, Rohit=6 ties Gill=6
        A.deliver("demo", 1, "Iyer", "Starc", 0, "wide", 1, False)   # wide
        A.deliver("demo", 1, "Iyer", "Cummins", 1, "nb", 1, False)   # nb

        def ask(q: str) -> dict:
            r = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": q})
            assert r.status_code == 200, r.text
            return r.json()

        assert ask("Who is the top scorer?")["answer"].startswith("Gill and Rohit are tied")
        assert "Cummins leads with 1 wicket" in ask("Who took the most wickets?")["answer"]
        assert "Cummins has taken 1 wicket(s)" in ask("How did Cummins bowl?")["answer"]
        assert "Rohit has scored 6 run(s)" in ask("How many runs has Rohit scored?")["answer"]
        assert "1 wicket(s) have fallen" in ask("How many wickets?")["answer"]
        assert "run rate" in ask("What is the RR?")["answer"].lower()
        assert "1 six(es)" in ask("How many sixes?")["answer"]
        assert "2 four(s)" in ask("How many boundaries?")["answer"]
        assert "2 extra delivery" in ask("Any extras or wides?")["answer"]
        assert "19/1" in ask("What is the current score?")["answer"]
        assert "nb" in ask("What happened on the last ball?")["answer"].lower()
        assert "Over 0:" in ask("What happened in over 0?")["answer"]
        assert "not been bowled" in ask("What happened in over 9?")["answer"]
        assert "No predictions have been scored" in ask("Who leads the leaderboard?")["answer"]

        # Refusals
        for q in (
            "Who will win this match?",
            "Will it rain tomorrow?",
            "Is Rohit injured?",
            "What is Kohli's salary?",
            "Tell me a joke about penguins",
        ):
            res = ask(q)
            assert res["grounded"] is False and res["source"] == "refusal"

        # Validation
        assert c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "   "}).status_code == 422
        assert c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "a" * 301}).status_code == 422

        # Rate limit (30 / 60s)
        A._ask_hits.clear()
        for _ in range(30):
            assert c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "RR?"}).status_code == 200
        rl = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "RR?"})
        assert rl.status_code == 429 and int(rl.headers["retry-after"]) >= 1


def test_scorecard_stats_accuracy():
    reset_state()
    with TestClient(A.app) as c:
        A.deliver("demo", 1, "Rohit", "Starc", 4, "", 0, False)
        A.deliver("demo", 1, "Rohit", "Starc", 6, "", 0, False)
        A.deliver("demo", 1, "Rohit", "Starc", 0, "wide", 1, False)
        A.deliver("demo", 1, "Rohit", "Starc", 0, "", 0, True)

        sc = c.get("/api/matches/demo/scorecard").json()
        assert sc["scoreboard"] == {
            "innings": 1,
            "runs": 11,
            "wickets": 1,
            "overs": "0.3",
            "legalBalls": 3,
            "runRate": 22.0,
        }
        rohit = sc["batters"][0]
        assert rohit["name"] == "Rohit" and rohit["runs"] == 10 and rohit["balls"] == 3
        assert rohit["fours"] == 1 and rohit["sixes"] == 1 and rohit["out"] is True
        starc = sc["bowlers"][0]
        assert starc["name"] == "Starc" and starc["wickets"] == 1 and starc["extras"] == 1
        assert starc["overs"] == "0.3" and starc["runs"] == 11


# ---------------------------------------------------------------- G1 Multi-Instance Redis Pub/Sub
class _FakeBus:
    def __init__(self):
        self.subscribers: list[asyncio.Queue] = []

    async def publish(self, channel: str, message: str):
        for q in list(self.subscribers):
            await q.put({"type": "pmessage", "channel": channel, "data": message})


class _FakePubSub:
    def __init__(self, bus: _FakeBus):
        self.bus = bus
        self.q: asyncio.Queue = asyncio.Queue()

    async def psubscribe(self, pattern: str):
        assert pattern == "krikbuzz:*"
        self.bus.subscribers.append(self.q)

    async def listen(self):
        while True:
            yield await self.q.get()

    async def aclose(self):
        if self.q in self.bus.subscribers:
            self.bus.subscribers.remove(self.q)


class _FakeRedis:
    def __init__(self, bus: _FakeBus, fail_ping: bool = False):
        self.bus = bus
        self.fail_ping = fail_ping

    async def ping(self):
        if self.fail_ping:
            raise ConnectionError("redis unreachable")

    async def publish(self, channel: str, message: str):
        await self.bus.publish(channel, message)

    def pubsub(self):
        return _FakePubSub(self.bus)

    async def aclose(self):
        pass


def test_g1_two_instance_redis_pubsub_and_origin_dedup(monkeypatch):
    async def run():
        bus = _FakeBus()

        class FakeRedisMod:
            @staticmethod
            def from_url(url, decode_responses=True):
                return _FakeRedis(bus)

        monkeypatch.setattr(A, "aioredis", FakeRedisMod)
        hub_a, hub_b = A.Hub(), A.Hub()
        await hub_a.start_redis("redis://fake:6379/0")
        await hub_b.start_redis("redis://fake:6379/0")
        await asyncio.sleep(0.02)

        qa, qb, q_other = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        hub_a.rooms["demo"].add(qa)
        hub_b.rooms["demo"].add(qb)
        hub_b.rooms["other"].add(q_other)

        payloads = [
            {"type": "ball", "seq": 1},
            {"type": "chat", "id": 1, "text": "go!"},
            {"type": "commentary", "ballSeq": 1, "text": "Four!"},
            {"type": "leaderboard", "leaderboard": []},
            {"type": "summary", "innings": 1, "summary": "Done"},
        ]
        for p in payloads:
            hub_a.publish("demo", p)
        await asyncio.sleep(0.05)

        got_a = [json.loads(qa.get_nowait()) for _ in range(len(payloads))]
        got_b = [json.loads(qb.get_nowait()) for _ in range(len(payloads))]
        assert got_a == payloads
        assert got_b == payloads
        assert qa.empty() and qb.empty() and q_other.empty()

        await hub_a.stop_redis()
        await hub_b.stop_redis()

    asyncio.run(run())


def test_g1_redis_connection_failure_graceful_fallback(monkeypatch):
    async def run():
        class FailingRedisMod:
            @staticmethod
            def from_url(url, decode_responses=True):
                return _FakeRedis(_FakeBus(), fail_ping=True)

        monkeypatch.setattr(A, "aioredis", FailingRedisMod)
        h = A.Hub()
        await h.start_redis("redis://bad:6379/0")
        assert h._redis is None
        q = asyncio.Queue()
        h.rooms["demo"].add(q)
        h.publish("demo", {"type": "ball", "seq": 99})
        assert json.loads(q.get_nowait())["seq"] == 99

    asyncio.run(run())


# ---------------------------------------------------------------- PWA & Static Assets
def test_pwa_and_static_assets():
    with TestClient(A.app) as c:
        idx = c.get("/")
        assert idx.status_code == 200 and "Krikbuzz Live" in idx.text

        mf = c.get("/manifest.webmanifest")
        assert mf.status_code == 200
        assert "application/manifest+json" in mf.headers["content-type"]
        data = mf.json()
        assert data["name"] == "Krikbuzz Live"
        assert data["display"] == "standalone"
        assert data["start_url"] == "/"
        assert data["icons"]

        sw = c.get("/sw.js")
        assert sw.status_code == 200
        assert sw.headers.get("service-worker-allowed") == "/"
        assert sw.headers.get("cache-control") == "no-cache"

        icon = c.get("/icon.svg")
        assert icon.status_code == 200 and "image/svg+xml" in icon.headers["content-type"]

        assert c.get("/static/app.js").status_code == 200
        assert c.get("/static/styles.css").status_code == 200
