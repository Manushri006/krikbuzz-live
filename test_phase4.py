"""Phase 4 quality, PWA PNG icons, cricket scoring, target-chase, and AI flag tests."""
import os
import struct
from pathlib import Path
from unittest.mock import AsyncMock

os.environ.pop("LLM_URL", None)
os.environ.pop("LLM_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.update(
    DB_PATH=":memory:",
    SIM="0",
    ADMIN_EMAIL="admin@k.com",
    ADMIN_PASSWORD="adminpass1",
    SECRET="phase4-test-secret",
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


def signup(c: TestClient, email: str, name: str = "Fan") -> str:
    r = c.post("/api/auth/signup", json={"email": email, "password": "password1", "name": name})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack("!II", data[16:24])
    return w, h


def test_pwa_png_icons_manifest_and_sw_v3():
    with TestClient(A.app) as c:
        for path, expected in (("/icon-192.png", (192, 192)), ("/icon-512.png", (512, 512))):
            r = c.get(path)
            assert r.status_code == 200
            assert "image/png" in r.headers["content-type"]
            assert "max-age=86400" in r.headers.get("cache-control", "")
            assert _png_size(r.content) == expected

        mf = c.get("/manifest.webmanifest").json()
        srcs = {i["src"]: i["sizes"] for i in mf["icons"]}
        assert srcs["/icon-192.png"] == "192x192"
        assert srcs["/icon-512.png"] == "512x512"

        sw = (Path(__file__).parent / "static" / "sw.js").read_text(encoding="utf-8")
        assert "krikbuzz-live-v3" in sw
        assert '"/icon-192.png"' in sw
        assert '"/icon-512.png"' in sw


def test_noball_boundaries_counted_in_scorecard_summary_and_ask():
    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "nb@x.com", "NBFan")
        A.deliver("demo", 1, "Rohit", "Starc", 4, "nb", 1, False)  # 4 off bat + 1 nb
        A.deliver("demo", 1, "Rohit", "Starc", 6, "nb", 1, False)  # 6 off bat + 1 nb

        sc = c.get("/api/matches/demo/scorecard").json()
        rohit = sc["batters"][0]
        assert rohit["runs"] == 10 and rohit["fours"] == 1 and rohit["sixes"] == 1 and rohit["balls"] == 2

        s = A.build_innings_summary("demo", 1)
        assert "1 four(s), 1 six(es), and 2 extra(s)" in s["highlights"][2]

        fours_ans = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "How many fours?"}).json()["answer"]
        sixes_ans = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "How many sixes?"}).json()["answer"]
        bat_ans = c.post("/api/matches/demo/ask", headers=H(fan), json={"question": "How many runs has Rohit scored?"}).json()["answer"]
        assert "1 four(s)" in fours_ans
        assert "1 six(es)" in sixes_ans
        assert "1 four(s), 1 six(es)" in bat_ans


def test_target_chase_ends_match_and_settles_partial_over(monkeypatch):
    monkeypatch.setattr(A, "DEMO_CYCLE", False)
    reset_state()
    with TestClient(A.app) as c:
        fan = signup(c, "chase@x.com", "Chaser")
        admin = c.post("/api/auth/login", json={"email": "admin@k.com", "password": "adminpass1"}).json()["token"]

        # Innings 1: 10 wickets, total 10 runs -> target 11
        for i in range(10):
            A.deliver("demo", 1, A.BAT[i], "Bumrah", 1, "", 0, True)

        # Predict innings 2 over 0 -> 11+ (exact match once chased in 2 sixes)
        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 2, "over": 0, "bucket": "11+"}).status_code == 200

        with c.websocket_connect("/ws?matchId=demo&since=10") as ws:
            A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)  # 6/0 (not chased yet)
            assert A.is_match_complete("demo") is False
            A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)  # 12/0 >= 11 -> CHASED!
            events = []
            for _ in range(8):
                ev = ws.receive_json()
                events.append(ev)
                if ev["type"] == "summary":
                    break
            ov_ev = next(e for e in events if e["type"] == "over_complete")
            assert ov_ev["matchEnded"] is True
            assert ov_ev["nextInnings"] is None
            assert "won by 10 wickets" in ov_ev["result"]

        sc = c.get("/api/matches/demo/scorecard").json()
        assert sc["matchEnded"] is True
        assert sc["target"] == 11
        assert "Chasing side won by 10 wickets (target 11)." == sc["result"]
        assert sc["nextOpen"] is None
        assert len(sc["summaries"]) == 2  # both innings 1 and innings 2 summarized

        preds = c.get("/api/matches/demo/predictions", headers=H(fan)).json()["predictions"]
        assert preds[0]["status"] == "scored" and preds[0]["points"] == 10
        assert preds[0]["actualRuns"] == 12 and preds[0]["actualBucket"] == "11+"

        assert c.post("/api/matches/demo/predictions", headers=H(fan), json={"innings": 2, "over": 1, "bucket": "0-5"}).status_code == 409
        assert c.post("/api/matches/demo/simulate", headers=H(admin), json={"count": 1}).status_code == 409


def test_defending_win_and_tied_match_results():
    reset_state()
    for i in range(10):
        A.deliver("demo", 1, A.BAT[i], "Bumrah", 2, "", 0, True)  # 20
    for i in range(10):
        A.deliver("demo", 2, A.BAT[i], "Starc", 1, "", 0, True)   # 10
    assert A.match_result("demo") == "Defending side won by 10 runs."

    reset_state()
    for i in range(10):
        A.deliver("demo", 1, A.BAT[i], "Bumrah", 1, "", 0, True)  # 10
    for i in range(10):
        A.deliver("demo", 2, A.BAT[i], "Starc", 1, "", 0, True)   # 10
    assert A.match_result("demo") == "Match tied at 10."


def test_ai_moderation_status_flag(monkeypatch):
    reset_state()
    with TestClient(A.app) as c:
        sc_off = c.get("/api/matches/demo/scorecard").json()
        assert sc_off["aiModeration"] is False and sc_off["aiCommentary"] is False
        assert sc_off["matchName"] == "Krikbuzz XI vs Live XI"

        monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-flag-only")
        sc_on = c.get("/api/matches/demo/scorecard").json()
        assert sc_on["aiModeration"] is True and sc_on["aiCommentary"] is True
