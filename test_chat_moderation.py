"""Regression tests for Fan Chat moderation, HTTP 422, rate limiting, and WS broadcast isolation."""
import os
from unittest.mock import AsyncMock

os.environ.pop("LLM_URL", None)
os.environ.pop("LLM_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.update(
    DB_PATH=":memory:",
    SIM="0",
    ADMIN_EMAIL="admin@k.com",
    ADMIN_PASSWORD="adminpass1",
    SECRET="chat-mod-secret",
)

import pytest
from fastapi.testclient import TestClient

import app as A


@pytest.fixture(autouse=True)
def isolate_llm(monkeypatch):
    monkeypatch.delenv("LLM_URL", raising=False)
    monkeypatch.delenv("LLM_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(A, "llm", AsyncMock(return_value=None))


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


def signup(c: TestClient, email: str, name: str) -> str:
    r = c.post("/api/auth/signup", json={"email": email, "password": "password1", "name": name})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.mark.parametrize(
    "msg",
    [
        "U r an idiot",
        "you are an idiot",
        "ur a total moron",
        "You're such a loser!",
        "1d1ot",
        "i*d*i*o*t",
        "i.d.i.o.t",
        "i d i o t",
        "iiidddiiiooot",
        "u\u200br an i\u200bd\u200bi\u200bo\u200bt",
        "you are stupid",
        "u r dumb",
        "you are a clown",
        "you are pathetic",
        "you suck",
        "shut up",
        "stfu",
        "you f*ck1ng id1ot",
        "s.h.i.t",
        "kys",
    ],
)
def test_abusive_messages_blocked(msg):
    assert A.heuristic_abusive(msg) is True


@pytest.mark.parametrize(
    "msg",
    [
        "great match",
        "what a shot!",
        "classic Scunthorpe defense",
        "class act, Essex, assistant coach",
        "you are playing so well!",
        "I am a huge fan of cricket",
        "pass the ball, quick single!",
        "thick outside edge for four",
    ],
)
def test_clean_messages_allowed(msg):
    assert A.heuristic_abusive(msg) is False


def test_chat_422_blocks_db_and_websocket_broadcast_for_all_users():
    reset_state()
    with TestClient(A.app) as c:
        fan1 = signup(c, "m1@x.com", "Fan1")
        fan2 = signup(c, "m2@x.com", "Fan2")

        with c.websocket_connect("/ws?matchId=demo&since=0") as ws1, c.websocket_connect("/ws?matchId=demo&since=0") as ws2:
            # 1. Exact reported bug message must return 422 and NEVER persist or broadcast
            bad1 = c.post("/api/matches/demo/chat", headers=H(fan1), json={"text": "U r an idiot"})
            assert bad1.status_code == 422
            assert "moderation" in bad1.json()["detail"].lower()

            # 2. Obfuscated insult also blocked with 422
            bad2 = c.post("/api/matches/demo/chat", headers=H(fan1), json={"text": "u r an 1d!0t"})
            assert bad2.status_code == 422

            # 3. Clean message accepted and broadcast to BOTH connected users
            ok = c.post("/api/matches/demo/chat", headers=H(fan1), json={"text": "great match"})
            assert ok.status_code == 200
            ev1 = ws1.receive_json()
            ev2 = ws2.receive_json()
            assert ev1["type"] == "chat" and ev1["text"] == "great match"
            assert ev2["type"] == "chat" and ev2["text"] == "great match"

            # 4. DB history contains ONLY the clean message
            hist = c.get("/api/matches/demo/chat").json()["messages"]
            assert [m["text"] for m in hist] == ["great match"]

            # 5. Rate limit remains strictly 5 messages per 10 seconds per user
            # fan1 already made 3 attempts (2 blocked + 1 accepted); 2 more accepted, 6th -> 429
            assert c.post("/api/matches/demo/chat", headers=H(fan1), json={"text": "nice over"}).status_code == 200
            assert c.post("/api/matches/demo/chat", headers=H(fan1), json={"text": "awesome catch"}).status_code == 200
            rl = c.post("/api/matches/demo/chat", headers=H(fan1), json={"text": "one more"})
            assert rl.status_code == 429
            assert int(rl.headers["retry-after"]) >= 1

            # fan2 has an independent quota and is unaffected
            assert c.post("/api/matches/demo/chat", headers=H(fan2), json={"text": "go team"}).status_code == 200
