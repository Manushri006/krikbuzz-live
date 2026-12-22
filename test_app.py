import asyncio
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.pop("LLM_URL", None)
os.environ.pop("LLM_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.update(
    DB_PATH=":memory:",
    SIM="0",
    ADMIN_EMAIL="admin@k.com",
    ADMIN_PASSWORD="adminpass1",
    SECRET="test-secret-key",
)

import pytest
from fastapi.testclient import TestClient
import app as A

_REAL_LLM_SYNC = A._llm_sync


@pytest.fixture(autouse=True)
def isolate_llm(monkeypatch):
    """Ensure no test ever hits external LLM endpoints."""
    monkeypatch.delenv("LLM_URL", raising=False)
    monkeypatch.delenv("LLM_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(A, "llm", AsyncMock(return_value=None))
    monkeypatch.setattr(
        A,
        "_llm_sync",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("External _llm_sync called in test")),
    )


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def signup(c, email, name="Fan"):
    r = c.post("/api/auth/signup", json={"email": email, "password": "password1", "name": name})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def reset_state():
    # Clean tables between tests so each test runs independently on the in-memory DB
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
    # Re-seed admin
    salt = os.urandom(16)
    A.db.execute(
        "INSERT INTO users(email,name,salt,pw,role) VALUES(?,?,?,?,'admin')",
        ("admin@k.com", "Admin", salt, A.hash_pw("adminpass1", salt)),
    )
    A.db.commit()


def test_full_contract():
    reset_state()
    with TestClient(A.app) as c:
        # Health & web app shell
        assert c.get("/api/health").json() == {"status": "ok"}
        assert c.get("/").status_code == 200
        assert c.get("/manifest.webmanifest").status_code == 200
        assert c.get("/sw.js").status_code == 200

        # Auth & roles
        fan = signup(c, "f1@x.com", "Fan")
        assert c.get("/api/auth/me", headers=H(fan)).json()["user"]["role"] == "fan"
        assert c.get("/api/auth/me").status_code == 401
        assert c.post("/api/auth/signup", json={"email": "f1@x.com", "password": "password1", "name": "x"}).status_code == 409
        assert c.post("/api/auth/login", json={"email": "f1@x.com", "password": "bad"}).status_code == 401
        admin = c.post("/api/auth/login", json={"email": "admin@k.com", "password": "adminpass1"}).json()
        assert admin["user"]["role"] == "admin"

        # Role escalation attempt ignored
        r = c.post("/api/auth/signup", json={"email": "h@x.com", "password": "password1", "name": "h", "role": "admin"})
        assert r.json()["user"]["role"] == "fan"

        # Simulate is admin only
        assert c.post("/api/matches/demo/simulate").status_code == 401
        assert c.post("/api/matches/demo/simulate", headers=H(fan)).status_code == 403

        # Predictions before over 1 starts
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 1, "bucket": "6-10"}).status_code == 200
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 1, "bucket": "0-5"}).status_code == 409
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 0, "bucket": "bad"}).status_code == 422

        # Simulate 3 balls
        r = c.post("/api/matches/demo/simulate", headers=H(admin["token"]), json={"count": 3})
        assert [b["seq"] for b in r.json()["balls"]] == [1, 2, 3]

        # WebSocket replay + live ordering
        with c.websocket_connect("/ws?matchId=demo&since=1") as ws:
            assert [ws.receive_json()["seq"] for _ in range(2)] == [2, 3]
            c.post("/api/matches/demo/simulate", headers=H(admin["token"]), json={"count": 2})
            got = []
            while len(got) < 2:
                m = ws.receive_json()
                if m["type"] == "ball":
                    got.append(m["seq"])
            assert got == [4, 5]

        # REST replay
        assert [b["seq"] for b in c.get("/api/matches/demo/balls?since=3").json()["balls"]] == [4, 5]

        # Scoreboard legal balls & runs integrity
        balls = c.get("/api/matches/demo/balls").json()["balls"]
        legal = sum(b["legal"] for b in balls)
        assert balls[-1]["score"]["legalBalls"] == legal
        assert balls[-1]["score"]["runs"] == sum(b["runs"] for b in balls)

        # Scorecard endpoint
        sc = c.get("/api/matches/demo/scorecard").json()
        assert sc["scoreboard"]["runs"] == balls[-1]["score"]["runs"]
        assert sc["lastSeq"] == 5

        # Over 0 is locked now
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 0, "bucket": "0-5"}).status_code == 409

        # Finish over 0 and over 1 -> scored on leaderboard
        c.post("/api/matches/demo/simulate", headers=H(admin["token"]), json={"count": 12})
        lb = c.get("/api/matches/demo/leaderboard").json()["leaderboard"]
        assert lb and lb[0]["name"] == "Fan" and lb[0]["points"] in (0, 3, 10)
        my_preds = c.get("/api/matches/demo/predictions", headers=H(fan)).json()["predictions"]
        assert my_preds and my_preds[0]["status"] == "scored"

        # Chat: moderation + rate limit + history
        f2 = signup(c, "f2@x.com", "F2")
        assert c.post("/api/matches/demo/chat", headers=H(f2), json={"text": "what a shot!"}).status_code == 200
        assert c.post("/api/matches/demo/chat", headers=H(f2), json={"text": "you f*ck1ng id1ot"}).status_code == 422
        assert c.post("/api/matches/demo/chat", headers=H(f2), json={"text": "classic Scunthorpe defense"}).status_code == 200
        for _ in range(2):
            assert c.post("/api/matches/demo/chat", headers=H(f2), json={"text": "go team"}).status_code == 200
        assert c.post("/api/matches/demo/chat", headers=H(f2), json={"text": "one too many"}).status_code == 429
        hist = c.get("/api/matches/demo/chat").json()["messages"]
        assert len(hist) == 4  # blocked message was not persisted

        # Ask: grounded answers & refusals
        a1 = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "Who is the top scorer?"}).json()
        assert a1["grounded"] is True and "runs" in a1["answer"]
        a2 = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "Who will win?"}).json()
        assert a2["grounded"] is False and "can't answer" in a2["answer"]
        a3 = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "What happened in over 0?"}).json()
        assert a3["grounded"] is True and "Over 0" in a3["answer"]
        a4 = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "Who leads the leaderboard?"}).json()
        assert a4["grounded"] is True and "Fan" in a4["answer"]


def test_bucket_and_moderation():
    assert [A.bucket_of(x) for x in (0, 5, 6, 10, 11, 30)] == [0, 0, 1, 1, 2, 2]
    assert A.heuristic_abusive("fuck")
    assert A.heuristic_abusive("you f*ck1ng idiot")
    assert A.heuristic_abusive("sh!t")
    assert A.heuristic_abusive("kys")
    assert not A.heuristic_abusive("class act, Scunthorpe, Essex, assistant coach")


def test_extras_and_exact_prediction_scoring():
    reset_state()
    with TestClient(A.app) as c:
        fan_exact = signup(c, "exact@x.com", "Exact")
        fan_next = signup(c, "next@x.com", "Next")
        fan_miss = signup(c, "miss@x.com", "Miss")

        assert c.post("/api/matches/demo/predictions", headers=H(fan_exact), json={"innings": 1, "over": 0, "bucket": "6-10"}).status_code == 200
        assert c.post("/api/matches/demo/predictions", headers=H(fan_next), json={"innings": 1, "over": 0, "bucket": "0-5"}).status_code == 200
        assert c.post("/api/matches/demo/predictions", headers=H(fan_miss), json={"innings": 1, "over": 0, "bucket": "11+"}).status_code == 200

        # Bowl 1 wide (not legal!) + 1 no-ball (not legal!) + 6 legal balls totaling 8 runs -> bucket 6-10
        A.deliver("demo", 1, "Rohit", "Starc", 0, "wide", 1, False)  # 1 run, 0 legal
        A.deliver("demo", 1, "Rohit", "Starc", 1, "nb", 1, False)    # 2 runs, 0 legal
        A.deliver("demo", 1, "Rohit", "Starc", 4, "", 0, False)      # 4 runs, 1 legal
        A.deliver("demo", 1, "Rohit", "Starc", 1, "", 0, False)      # 1 run, 2 legal
        A.deliver("demo", 1, "Gill", "Starc", 0, "", 0, False)       # 0 runs, 3 legal
        A.deliver("demo", 1, "Gill", "Starc", 0, "", 0, False)       # 0 runs, 4 legal
        A.deliver("demo", 1, "Gill", "Starc", 0, "", 0, False)       # 0 runs, 5 legal
        # Before 6th legal ball: still unscored
        assert c.get("/api/matches/demo/leaderboard").json()["leaderboard"][0]["points"] == 0
        # 6th legal ball completes over 0: total 8 runs -> bucket 1 ("6-10")
        A.deliver("demo", 1, "Gill", "Starc", 0, "", 0, False)

        # Wait — exact=1 (6-10) -> 10 pts, next=0 (0-5) -> 3 pts, miss=2 (11+) -> 3 pts too (dist 1)!
        # Let's double check scoring math: |0-1|=1 -> 3, |2-1|=1 -> 3, |1-1|=0 -> 10.
        lb = {r["name"]: r["points"] for r in c.get("/api/matches/demo/leaderboard").json()["leaderboard"]}
        assert lb == {"Exact": 10, "Next": 3, "Miss": 3}

        # Re-settling must be idempotent
        assert A.settle("demo", 1, True) is False
        lb2 = {r["name"]: r["points"] for r in c.get("/api/matches/demo/leaderboard").json()["leaderboard"]}
        assert lb2 == lb

        # Check legal ball count = 6 (overs = 1.0), total runs = 8
        sb = A.scoreboard("demo")
        assert sb["overs"] == "1.0"
        assert sb["legalBalls"] == 6
        assert sb["runs"] == 8

        # Check player-specific Ask the match (1 nb + 4 + 1 = 6 bat runs off 3 balls)
        rohit = c.post("/api/matches/demo/ask", headers=H(fan_exact), json={"question": "How many runs has Rohit scored?"}).json()
        assert rohit["grounded"] is True and "Rohit has scored 6 run(s) off 3 ball(s)" in rohit["answer"]


def test_innings_rollover_by_wickets_and_summary():
    reset_state()
    with TestClient(A.app) as c:
        # 10 wickets end innings 1 and generate G2 summary with 3 highlights
        for i in range(10):
            A.deliver("demo", 1, A.BAT[i], "Bumrah", 0 if i % 2 else 4, "", 0, True)

        sb1 = A.scoreboard("demo", 1)
        assert A.ended(sb1) is True
        sums = c.get("/api/matches/demo/summaries").json()["summaries"]
        assert len(sums) == 1
        assert sums[0]["innings"] == 1
        assert len(sums[0]["highlights"]) == 3

        # Next simulated ball rolls cleanly into innings 2
        b_next = A.sim_ball("demo")
        assert b_next["innings"] == 2
        assert A.scoreboard("demo")["innings"] == 2


def test_innings_rollover_by_120_legal_balls(monkeypatch):
    reset_state()
    # Deterministic legal delivery (avoids random 6% wide/no-ball on innings 2 ball 1)
    monkeypatch.setattr(A.random, "random", lambda: 0.5)
    with TestClient(A.app) as c:
        for i in range(120):
            A.deliver("demo", 1, "Kohli", "Cummins", 1, "", 0, False)

        sb1 = A.scoreboard("demo", 1)
        assert sb1["legalBalls"] == 120
        assert sb1["overs"] == "20.0"
        assert sb1["runs"] == 120
        assert A.ended(sb1) is True

        sums = c.get("/api/matches/demo/summaries").json()["summaries"]
        assert len(sums) == 1
        assert len(sums[0]["highlights"]) == 3

        # Next simulated ball starts innings 2
        b_next = A.sim_ball("demo")
        assert b_next["innings"] == 2
        assert b_next["over"] == 0
        assert b_next["ball"] == 1


def test_private_endpoints_not_cached_by_sw_and_headers():
    sw_text = (Path(__file__).parent / "static" / "sw.js").read_text(encoding="utf-8")
    assert "krikbuzz-live-v1" not in sw_text
    assert 'url.pathname.startsWith("/api/matches")' not in sw_text
    assert "scorecard|balls|leaderboard|summaries" in sw_text

    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "cache@x.com", "CacheFan")
        assert c.get("/api/auth/me", headers=H(fan)).headers.get("cache-control") == "no-store"
        assert c.get("/api/matches/demo/predictions", headers=H(fan)).headers.get("cache-control") == "no-store"
        assert c.get("/api/matches/demo/chat").headers.get("cache-control") == "no-store"


def test_concurrent_deliver_sequence_integrity():
    reset_state()
    errors = []
    results = []
    res_lock = threading.Lock()

    def worker(n):
        for _ in range(n):
            try:
                m = A.deliver("demo", 1, "Rohit", "Starc", 1, "", 0, False)
                with res_lock:
                    results.append(m["seq"])
            except Exception as exc:
                with res_lock:
                    errors.append(exc)

    threads = [threading.Thread(target=worker, args=(10,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Concurrent deliver errors: {errors}"
    assert sorted(results) == list(range(1, 41))
    sb = A.scoreboard("demo", 1)
    assert sb["runs"] == 40
    assert sb["legalBalls"] == 40


def test_predictions_after_innings_end_and_partial_over_actual_bucket():
    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "partial@x.com", "Partial")
        # Predict innings 1, over 1 -> 0-5 (will be a partial over of 4 legal balls)
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 1, "bucket": "0-5"}).status_code == 200
        for i in range(6):
            A.deliver("demo", 1, A.BAT[i], "Starc", 0, "", 0, True)
        for i in range(3):
            A.deliver("demo", 1, A.BAT[6 + i], "Cummins", 0, "", 0, True)
        A.deliver("demo", 1, A.BAT[9], "Cummins", 2, "", 0, True)  # 10th wicket, over 1 has 4 legal balls & 2 runs

        # Unbowled overs in completed innings 1 must be locked (409)
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 2, "bucket": "0-5"}).status_code == 409
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 1, "over": 5, "bucket": "6-10"}).status_code == 409
        # Innings 2 over 0 is open
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 2, "over": 0, "bucket": "6-10"}).status_code == 200
        # Beyond MAX_INNINGS rejected (422)
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 3, "over": 0, "bucket": "0-5"}).status_code == 422

        # Partial over prediction must be scored WITH actualBucket populated
        preds = c.get("/api/matches/demo/predictions", headers=H(fan)).json()["predictions"]
        inn1_p = next(p for p in preds if p["innings"] == 1 and p["over"] == 1)
        assert inn1_p["status"] == "scored"
        assert inn1_p["points"] == 10
        assert inn1_p["actualRuns"] == 2
        assert inn1_p["actualBucket"] == "0-5"


def test_simulator_stops_at_max_innings(monkeypatch):
    monkeypatch.setattr(A, "DEMO_CYCLE", False)
    reset_state()
    with TestClient(A.app) as c:
        admin_tok = c.post("/api/auth/login", json={"email": "admin@k.com", "password": "adminpass1"}).json()["token"]
        fan_tok = signup(c, "endfan@x.com", "EndFan")

        # Complete innings 1 (10 wickets)
        for i in range(10):
            A.deliver("demo", 1, A.BAT[i], "Bumrah", 1, "", 0, True)
        # Complete innings 2 up to 9 wickets
        for i in range(9):
            A.deliver("demo", 2, A.BAT[i], "Starc", 1, "", 0, True)
        # Finish 10th wicket of innings 2
        A.deliver("demo", 2, A.BAT[9], "Starc", 0, "", 0, True)

        sc = c.get("/api/matches/demo/scorecard").json()
        assert sc["matchEnded"] is True
        assert sc["nextOpen"] is None

        # Simulator refuses to create innings 3
        with pytest.raises(ValueError, match="completed"):
            A.sim_ball("demo")
        assert c.post("/api/matches/demo/simulate", headers=H(admin_tok), json={"count": 5}).status_code == 409
        # Predictions are locked once match is completed
        assert c.post("/api/matches/demo/predictions", headers=H(fan_tok), json={"innings": 2, "over": 5, "bucket": "0-5"}).status_code == 409


def test_no_duplicate_ws_broadcasts_and_llm_upgrade(monkeypatch):
    reset_state()
    b = A.deliver("demo", 1, "Rohit", "Starc", 4, "", 0, False)
    sync_sum = A.build_innings_summary("demo", 1)

    events = []
    monkeypatch.setattr(A.hub, "publish", lambda mid, obj: events.append(obj))

    # LLM returns None -> zero duplicate broadcasts
    monkeypatch.setattr(A, "llm", AsyncMock(return_value=None))
    asyncio.run(A.commentate("demo", b))
    asyncio.run(A.finalize_summary("demo", 1, sync_sum))
    assert events == []

    # LLM returns ungrounded commentary (wrong player) -> rejected, zero broadcasts
    monkeypatch.setattr(A, "llm", AsyncMock(return_value="Kohli smashes Starc for a blazing 4!"))
    asyncio.run(A.commentate("demo", b))
    assert events == []

    # LLM returns valid grounded commentary -> exactly one upgrade broadcast
    valid_line = "Rohit drives Starc crisply for 4!"
    monkeypatch.setattr(A, "llm", AsyncMock(return_value=valid_line))
    asyncio.run(A.commentate("demo", b))
    assert len(events) == 1
    assert events[0]["type"] == "commentary"
    assert events[0]["source"] == "llm"
    assert events[0]["text"] == valid_line
    row = A.db.execute("SELECT commentary FROM balls WHERE match_id='demo' AND seq=?", (b["seq"],)).fetchone()
    assert row["commentary"] == valid_line

    # Valid LLM summary upgrade -> exactly one broadcast
    events.clear()
    valid_sum = f"Innings 1 finished on 4/0 in 0.1 overs (RR 24.0) with Rohit scoring 4."
    monkeypatch.setattr(A, "llm", AsyncMock(return_value=valid_sum))
    asyncio.run(A.finalize_summary("demo", 1, sync_sum))
    assert len(events) == 1
    assert events[0]["type"] == "summary"
    assert events[0]["summary"] == valid_sum


def test_commentary_and_summary_grounding():
    reset_state()
    ball = A.deliver("demo", 1, "Rohit", "Starc", 0, "", 0, False)  # dot ball, over 0.1

    assert A._numbers_grounded("12.3", "over 12 and ball 3") is False
    assert A._commentary_grounded("Tidy dot ball from Starc to Rohit.", ball, "demo") is True
    # Invented digits, word-numbers, stats, wrong outcomes, invented players
    assert A._commentary_grounded("Rohit hits 12 off Starc.", ball, "demo") is False
    assert A._commentary_grounded("Rohit takes two runs off Starc.", ball, "demo") is False
    assert A._commentary_grounded("Quick single for Rohit off Starc.", ball, "demo") is False
    assert A._commentary_grounded("Rohit reaches his century off Starc.", ball, "demo") is False
    assert A._commentary_grounded("WICKET! Starc dismisses Rohit.", ball, "demo") is False
    assert A._commentary_grounded("SIX! Rohit launches Starc.", ball, "demo") is False
    assert A._commentary_grounded("Dot ball from Starc to Kohli.", ball, "demo") is False
    assert A._commentary_grounded("Warner hits a clean drive off Starc.", ball, "demo") is False
    assert A._commentary_grounded("A brilliant wide from Starc.", ball, "demo") is False

    # Summary grounding rejects invented numbers and players
    facts = "Innings 1 ended on 4/0 in 0.1 overs (RR 24.0). Top scorer: Rohit made 4 off 1 balls."
    assert A._summary_grounded("Rohit made 4 as innings 1 ended on 4/0.", facts, "demo") is True
    assert A._summary_grounded("Kohli made 4 as innings 1 ended on 4/0.", facts, "demo") is False
    assert A._summary_grounded("Rohit made 99 as innings 1 ended on 99/0.", facts, "demo") is False
    assert A._summary_grounded("Rohit made ten runs as innings 1 ended on 4/0.", facts, "demo") is False


def test_signup_rate_limit_and_bounded_bucket():
    reset_state()
    with TestClient(A.app) as c:
        for i in range(10):
            r = c.post("/api/auth/signup", json={"email": f"rl{i}@x.com", "password": "password1", "name": f"U{i}"})
            assert r.status_code == 200
        blocked = c.post("/api/auth/signup", json={"email": "rl10@x.com", "password": "password1", "name": "U10"})
        assert blocked.status_code == 429
        assert "retry-after" in {k.lower() for k in blocked.headers.keys()}

    # Verify stale pruning & max_keys cap
    bucket = {}
    old_ts = time.time() - 120.0
    for i in range(600):
        bucket[f"stale:{i}"] = deque([old_ts])
    A._check_rate(bucket, "fresh:1", limit=5, window=60.0, msg="rl", max_keys=50)
    assert "stale:0" not in bucket
    assert len(bucket) <= 50

    bucket2 = {}
    now = time.time()
    for i in range(30):
        bucket2[f"live:{i}"] = deque([now - (30 - i) * 0.1])
    A._check_rate(bucket2, "live:new", limit=5, window=60.0, msg="rl", max_keys=10)
    assert len(bucket2) <= 10


def test_llm_moderation_mock(monkeypatch):
    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "mod@x.com", "ModFan")
        monkeypatch.setattr(A, "llm", AsyncMock(return_value="BLOCK"))
        r1 = c.post("/api/matches/demo/chat", headers=H(fan), json={"text": "subtle harassment phrasing"})
        assert r1.status_code == 422
        assert c.get("/api/matches/demo/chat").json()["messages"] == []

        monkeypatch.setattr(A, "llm", AsyncMock(return_value="ALLOW"))
        r2 = c.post("/api/matches/demo/chat", headers=H(fan), json={"text": "great bowling spell"})
        assert r2.status_code == 200
        assert len(c.get("/api/matches/demo/chat").json()["messages"]) == 1


def test_demo_continuous_cycles_replay_preds_and_summaries():
    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "cycle@x.com", "CycleFan")
        assert A.SIM_INTERVAL <= 3.0

        # Cycle 1: Innings 1 (10 wickets, 10 runs) -> target 11
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 2, "over": 0, "bucket": "11+"}).status_code == 200
        for i in range(10):
            A.deliver("demo", 1, A.BAT[i], "Bumrah", 1, "", 0, True)
        # Innings 2: chase target in 2 sixes (12/0 >= 11)
        A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)
        A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)

        sc1 = c.get("/api/matches/demo/scorecard").json()
        assert sc1["continuous"] is True
        assert sc1["matchEnded"] is False
        assert sc1["cycle"] == 1
        assert sc1["result"] == "Chasing side won by 10 wickets (target 11)."
        assert sc1["nextOpen"] == {"innings": 3, "over": 0}
        assert sc1["lastSeq"] == 12

        # Predict Cycle 2 opening over (innings 3, over 0)
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 3, "over": 0, "bucket": "0-5"}).status_code == 200

        # Simulator MUST NOT stop after Cycle 1 — rolls into Cycle 2 (innings 3)
        b_c2 = A.sim_ball("demo")
        assert b_c2["innings"] == 3
        assert b_c2["seq"] == 13
        assert b_c2["over"] == 0 and b_c2["ball"] in (0, 1)

        # Complete Cycle 2 (innings 3 & 4) -> rolls into Cycle 3 (innings 5)
        for i in range(10):
            A.deliver("demo", 3, A.BAT[i], "Cummins", 0, "", 0, True)
        for i in range(10):
            A.deliver("demo", 4, A.BAT[i], "Zampa", 0, "", 0, True)
        b_c3 = A.sim_ball("demo")
        assert b_c3["innings"] == 5
        assert b_c3["seq"] == 34

        # Verify strictly increasing seq across all 3 cycles via WebSocket replay
        with c.websocket_connect("/ws?matchId=demo&since=10") as ws:
            got = [ws.receive_json()["seq"] for _ in range(24)]
            assert got == list(range(11, 35))

        # Every completed innings has a summary with EXACTLY 3 highlights
        sums = c.get("/api/matches/demo/summaries").json()["summaries"]
        assert {s["innings"] for s in sums} == {1, 2, 3, 4}
        assert all(len(s["highlights"]) == 3 for s in sums)

        # Predictions across Cycle 1 & Cycle 2 both settled properly
        preds = {(p["innings"], p["over"]): p for p in c.get("/api/matches/demo/predictions", headers=H(fan)).json()["predictions"]}
        assert preds[(2, 0)]["status"] == "scored" and preds[(2, 0)]["points"] == 10
        assert preds[(3, 0)]["status"] == "scored" and preds[(3, 0)]["points"] in (0, 3, 10)


def test_configured_llm_providers_and_fallback(monkeypatch):
    """Test both OpenAI-compatible and Gemini REST paths plus timeout/error fallback (mocked HTTP)."""
    import io
    import json as _json
    import urllib.request

    # Restore real _llm_sync for this test (urllib.request.urlopen is mocked — zero network calls!)
    monkeypatch.setattr(A, "_llm_sync", _REAL_LLM_SYNC)

    class FakeResp:
        def __init__(self, body: dict):
            self._b = _json.dumps(body).encode()
        def read(self):
            return self._b
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    # 1. OpenAI-compatible path
    monkeypatch.setenv("LLM_URL", "https://mock-llm.local/v1/chat/completions")
    monkeypatch.setenv("LLM_KEY", "fake-openai-key")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=4: FakeResp({"choices": [{"message": {"content": "Rohit drives Starc for 4!"}}]}),
    )
    assert A._llm_sync("sys", "usr") == "Rohit drives Starc for 4!"

    # 2. Gemini REST path
    monkeypatch.delenv("LLM_URL", raising=False)
    monkeypatch.delenv("LLM_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=4: FakeResp({"candidates": [{"content": {"parts": [{"text": "BLOCK"}]}}]}),
    )
    assert A._llm_sync("sys", "usr") == "BLOCK"

    # 3. Network failure/timeout falls back gracefully to None (never raises or blocks)
    def boom(*a, **kw):
        raise TimeoutError("mock timeout")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert A._llm_sync("sys", "usr") is None
