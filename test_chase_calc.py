"""Regression tests for second-innings chase calculations (backend + frontend)."""
import os
import shutil
import subprocess
from unittest.mock import AsyncMock

os.environ.pop("LLM_URL", None)
os.environ.pop("LLM_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.update(
    DB_PATH=":memory:",
    SIM="0",
    ADMIN_EMAIL="admin@k.com",
    ADMIN_PASSWORD="adminpass1",
    SECRET="chase-calc-secret",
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


def _seed_first_innings_178_for_4():
    # 120 legal balls = 20.0 overs, 178 runs, 4 wickets
    runs_left = 178
    wkts_left = 4
    for i in range(120):
        is_w = wkts_left > 0 and i in (20, 50, 80, 110)
        if is_w:
            wkts_left -= 1
            r = 0
        elif i == 119:
            r = runs_left
        else:
            r = 1 if runs_left > 1 else 0
            if runs_left >= 2 and i < 59:
                r = 2
        runs_left -= r
        A.deliver("demo", 1, A.BAT[0], A.BOWL[i % len(A.BOWL)], r, "", 0, is_w)
    sb1 = A.scoreboard("demo", 1)
    assert sb1["runs"] == 178 and sb1["wickets"] == 4 and sb1["legalBalls"] == 120 and sb1["overs"] == "20.0"


def test_exact_reported_chase_bug_extras_and_over_boundary():
    reset_state()
    with TestClient(A.app) as c:
        _seed_first_innings_178_for_4()

        # After innings 1 ends: target is 179
        sc_mid = c.get("/api/matches/demo/scorecard").json()
        assert sc_mid["target"] == 179
        assert sc_mid["runsNeeded"] is None
        assert sc_mid["ballsRemaining"] is None

        # Bowl 5.0 overs (30 legal balls) for 39/0 -> Need 140 off 90
        for i in range(30):
            r = 2 if i < 9 else 1  # 9*2 + 21*1 = 39
            A.deliver("demo", 2, "Rohit", "Starc", r, "", 0, False)

        sc_50 = c.get("/api/matches/demo/scorecard").json()
        assert sc_50["scoreboard"]["runs"] == 39
        assert sc_50["scoreboard"]["overs"] == "5.0"
        assert sc_50["scoreboard"]["legalBalls"] == 30
        assert sc_50["target"] == 179
        assert sc_50["runsNeeded"] == 140
        assert sc_50["ballsRemaining"] == 90
        assert sc_50["requiredRunRate"] == round(140 * 6 / 90, 2)

        # Bowl balls 5.1..5.5 (5 legal balls totalling 9 runs -> 48/0 at 5.5 = 35 legal balls)
        with c.websocket_connect("/ws?matchId=demo&since=150") as ws:
            for r in (2, 2, 2, 2, 1):
                A.deliver("demo", 2, "Rohit", "Starc", r, "", 0, False)
            ws_balls = [ws.receive_json() for _ in range(5)]
            last = ws_balls[-1]
            assert last["score"]["runs"] == 48
            assert last["score"]["wickets"] == 0
            assert last["score"]["overs"] == "5.5"
            assert last["score"]["legalBalls"] == 35
            assert last["chase"]["target"] == 179
            assert last["chase"]["runsNeeded"] == 131
            assert last["chase"]["ballsRemaining"] == 85
            assert last["chase"]["requiredRunRate"] == round(131 * 6 / 85, 2)

        # Scorecard & REST /balls must agree with WebSocket ball payload
        sc_55 = c.get("/api/matches/demo/scorecard").json()
        assert sc_55["runsNeeded"] == 131
        assert sc_55["ballsRemaining"] == 85
        assert sc_55["requiredRunRate"] == round(131 * 6 / 85, 2)
        b_last = c.get("/api/matches/demo/balls?since=154").json()["balls"][0]
        assert b_last["chase"]["runsNeeded"] == 131 and b_last["chase"]["ballsRemaining"] == 85

        # Wide (+1 run, 0 legal balls): still 5.5 (35 legal), ballsRemaining stays 85
        w_ball = A.deliver("demo", 2, "Rohit", "Starc", 0, "wide", 1, False)
        assert w_ball["score"]["runs"] == 49 and w_ball["score"]["overs"] == "5.5" and w_ball["score"]["legalBalls"] == 35
        assert w_ball["chase"]["runsNeeded"] == 130 and w_ball["chase"]["ballsRemaining"] == 85

        # No-ball (+2 bat + 1 extra = 3 runs, 0 legal balls): still 5.5 (35 legal), ballsRemaining stays 85
        nb_ball = A.deliver("demo", 2, "Rohit", "Starc", 2, "nb", 1, False)
        assert nb_ball["score"]["runs"] == 52 and nb_ball["score"]["overs"] == "5.5" and nb_ball["score"]["legalBalls"] == 35
        assert nb_ball["chase"]["runsNeeded"] == 127 and nb_ball["chase"]["ballsRemaining"] == 85

        # Over boundary (5.5 -> 6.0): legal dot ball reduces ballsRemaining to 84
        ob_ball = A.deliver("demo", 2, "Rohit", "Starc", 0, "", 0, False)
        assert ob_ball["score"]["runs"] == 52 and ob_ball["score"]["overs"] == "6.0" and ob_ball["score"]["legalBalls"] == 36
        assert ob_ball["chase"]["runsNeeded"] == 127 and ob_ball["chase"]["ballsRemaining"] == 84


def test_chase_completion_all_out_overs_exhausted_and_tie():
    # 1. Target reached
    reset_state()
    _seed_first_innings_178_for_4()
    for _ in range(29):
        A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)  # 174/0
    win_ball = A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)  # 180/0 >= 179
    assert win_ball["chase"]["runsNeeded"] == 0
    assert win_ball["chase"]["requiredRunRate"] == 0.0
    assert win_ball["chase"]["ballsRemaining"] == 90
    assert win_ball["chase"]["result"] == "Chasing side won by 10 wickets (target 179)."

    # 2. All out short of target (160/10 at 16.2 = 98 legal balls)
    reset_state()
    _seed_first_innings_178_for_4()
    for i in range(88):
        r = 2 if i < 72 else 1  # 72*2 + 16*1 = 160
        A.deliver("demo", 2, "Rohit", "Starc", r, "", 0, False)
    for i in range(10):
        A.deliver("demo", 2, A.BAT[i], "Cummins", 0, "", 0, True)  # 98 legal balls
    ch_ao = A.chase_info("demo")
    assert ch_ao["runsNeeded"] == 19
    assert ch_ao["ballsRemaining"] == 22
    assert ch_ao["result"] == "Defending side won by 18 runs."

    # 3. Overs exhausted short of target (170/6 at 20.0 = 120 legal balls)
    reset_state()
    _seed_first_innings_178_for_4()
    for i in range(120):
        r = 2 if i < 50 else 1 if i < 120 else 0  # 50*2 + 70*1 = 170
        A.deliver("demo", 2, "Rohit", "Starc", r, "", 0, False)
    ch_ov = A.chase_info("demo")
    assert ch_ov["runsNeeded"] == 9
    assert ch_ov["ballsRemaining"] == 0
    assert ch_ov["requiredRunRate"] is None
    assert ch_ov["result"] == "Defending side won by 8 runs."

    # 4. Tied match (178/0 at 20.0)
    reset_state()
    _seed_first_innings_178_for_4()
    for i in range(120):
        r = 2 if i < 58 else 1  # 58*2 + 62*1 = 178
        A.deliver("demo", 2, "Rohit", "Starc", r, "", 0, False)
    ch_tie = A.chase_info("demo")
    assert ch_tie["runsNeeded"] == 1
    assert ch_tie["ballsRemaining"] == 0
    assert ch_tie["requiredRunRate"] is None
    assert ch_tie["result"] == "Match tied at 178."


def test_frontend_target_banner_updates_live_and_ignores_stale_scorecard():
    if not shutil.which("node"):
        pytest.skip("node not installed")

    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

class FakeEl {
  constructor(id) {
    this.id = id; this.value = ""; this.textContent = ""; this.innerHTML = "";
    this.hidden = false; this.disabled = false; this.children = [];
    this.scrollTop = 0; this.scrollHeight = 100; this.dataset = {};
    this.classList = { _s: new Set(), add: (c) => this.classList._s.add(c), remove: (c) => this.classList._s.delete(c), toggle: () => {}, contains: () => false };
  }
  addEventListener() {} setAttribute() {} getAttribute() { return ""; }
  closest() { return new FakeEl("c"); } appendChild(x) { this.children.push(x); }
  prepend(x) { this.children.unshift(x); } querySelector() { return null; } querySelectorAll() { return []; }
}
const els = {};
const $ = (id) => (els[id] ||= new FakeEl(id));
const store = new Map();
class FakeWS { constructor() { this.readyState = 1; } send() {} close() {} }
const code = fs.readFileSync("static/app.js", "utf8");
const ctx = {
  console, URLSearchParams, Map, Set, Date, Math, Number, String, Array, JSON, Promise, Headers,
  location: { search: "", protocol: "http:", host: "127.0.0.1:8000" },
  navigator: { onLine: true },
  localStorage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) },
  document: { getElementById: $, createElement: (t) => new FakeEl(t), createDocumentFragment: () => ({ appendChild() {} }), querySelector: () => new FakeEl("qs"), querySelectorAll: () => [] },
  window: { addEventListener() {}, speechSynthesis: { cancel() {}, speak() {} } },
  fetch: async () => ({ ok: false, status: 503, headers: new Headers(), json: async () => ({}) }),
  WebSocket: FakeWS,
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
};
vm.runInNewContext(code, ctx);

// 1. Initial scorecard at 5.0 (39/0), target 179 -> 140 off 90
vm.runInNewContext(`
  state.lastSeq = 150;
  state.scoreboard = { innings: 2, runs: 39, wickets: 0, overs: "5.0", legalBalls: 30, runRate: 7.8 };
  renderScorecardTables({
    lastSeq: 150, cycle: 1, inningsInCycle: 2, totalBalls: 120,
    target: 179, runsNeeded: 140, ballsRemaining: 90, requiredRunRate: 9.33,
    result: null, scoreboard: state.scoreboard, batters: [], bowlers: [], summaries: []
  });
`, ctx);
assert(els["target-line"].textContent.includes("Need 140 runs off 90 balls"), els["target-line"].textContent);

// 2. Live ball at 5.5 (48/0, 35 legal balls) arrives via WS without calling refreshScorecard()
vm.runInNewContext(`
  ingestBall({
    type: "ball", seq: 155, innings: 2, over: 5, ball: 5, batter: "Rohit", bowler: "Starc",
    runs: 1, batRuns: 1, extra: "", wicket: false, legal: true, commentary: "Single.",
    score: { runs: 48, wickets: 0, overs: "5.5", legalBalls: 35, runRate: 8.23 },
    chase: { cycle: 1, inningsInCycle: 2, totalBalls: 120, target: 179, runsNeeded: 131, ballsRemaining: 85, requiredRunRate: 9.25, result: null }
  }, true);
`, ctx);
assert(els["target-line"].textContent.includes("Need 131 runs off 85 balls"), els["target-line"].textContent);
assert(els["target-line"].textContent.includes("RRR 9.25"), els["target-line"].textContent);

// 3. Stale REST scorecard (lastSeq: 150) arrives late -> MUST NOT rewind to 140 off 90!
vm.runInNewContext(`
  renderScorecardTables({
    lastSeq: 150, cycle: 1, inningsInCycle: 2, totalBalls: 120,
    target: 179, runsNeeded: 140, ballsRemaining: 90, requiredRunRate: 9.33,
    result: null, scoreboard: { innings: 2, runs: 39, wickets: 0, overs: "5.0", legalBalls: 30, runRate: 7.8 },
    batters: [], bowlers: [], summaries: []
  });
`, ctx);
assert(els["target-line"].textContent.includes("Need 131 runs off 85 balls"), els["target-line"].textContent);

// 4. Wide ball at 5.5 (49/0, legalBalls stays 35) -> ballsRemaining stays 85
vm.runInNewContext(`
  ingestBall({
    type: "ball", seq: 156, innings: 2, over: 5, ball: 5, batter: "Rohit", bowler: "Starc",
    runs: 1, batRuns: 0, extra: "wide", wicket: false, legal: false, commentary: "Wide.",
    score: { runs: 49, wickets: 0, overs: "5.5", legalBalls: 35, runRate: 8.4 },
    chase: null
  }, true);
`, ctx);
assert(els["target-line"].textContent.includes("Need 130 runs off 85 balls"), els["target-line"].textContent);

// 5. Legal dot crosses boundary 5.5 -> 6.0 (legalBalls: 36) -> ballsRemaining becomes 84
vm.runInNewContext(`
  ingestBall({
    type: "ball", seq: 157, innings: 2, over: 6, ball: 0, batter: "Rohit", bowler: "Starc",
    runs: 0, batRuns: 0, extra: "", wicket: false, legal: true, commentary: "Dot.",
    score: { runs: 49, wickets: 0, overs: "6.0", legalBalls: 36, runRate: 8.17 },
    chase: null
  }, true);
`, ctx);
assert(els["target-line"].textContent.includes("Need 130 runs off 84 balls"), els["target-line"].textContent);

console.log("FRONTEND_CHASE_SYNC_OK");
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "FRONTEND_CHASE_SYNC_OK" in res.stdout


def test_exact_199_4_to_43_1_at_4_3_and_cache_busting():
    reset_state()
    with TestClient(A.app) as c:
        # 1. Verify app shell serves no-cache + versioned assets + network-first SW v4
        idx = c.get("/")
        assert idx.status_code == 200
        assert idx.headers.get("cache-control") == "no-cache"
        assert "/static/app.js?v=4" in idx.text
        assert "/static/styles.css?v=4" in idx.text
        assert c.get("/static/app.js").headers.get("cache-control") == "no-cache"
        assert c.get("/static/styles.css").headers.get("cache-control") == "no-cache"
        sw_txt = c.get("/sw.js").text
        assert "krikbuzz-live-v4" in sw_txt
        assert 'cache: "no-cache"' in sw_txt

        # 2. Seed first innings: 199/4 in 20.0 overs (120 legal balls)
        runs_left = 199
        wkts_left = 4
        for i in range(120):
            is_w = wkts_left > 0 and i in (15, 45, 75, 105)
            if is_w:
                wkts_left -= 1
                r = 0
            elif i == 119:
                r = runs_left
            elif runs_left >= 2 and i < 83:
                r = 2
            else:
                r = 1 if runs_left > 0 else 0
            runs_left -= r
            A.deliver("demo", 1, A.BAT[0], A.BOWL[i % len(A.BOWL)], r, "", 0, is_w)
        sb1 = A.scoreboard("demo", 1)
        assert sb1["runs"] == 199 and sb1["wickets"] == 4 and sb1["legalBalls"] == 120

        # 3. Connect WS across innings transition (1 -> 2), bowl 4.0 (29/0) then 4.1..4.3 (43/1)
        with c.websocket_connect("/ws?matchId=demo&since=119") as ws:
            end_inn1 = ws.receive_json()
            assert end_inn1["type"] == "ball" and end_inn1["innings"] == 1
            assert end_inn1["chase"]["innings"] == 1 and end_inn1["chase"]["target"] == 200
            assert end_inn1["chase"]["runsNeeded"] is None

            # Innings 2: 24 legal balls -> 29/0 at 4.0 overs
            for i in range(24):
                r = 2 if i < 5 else 1  # 5*2 + 19*1 = 29
                A.deliver("demo", 2, "Rohit", "Starc", r, "", 0, False)

            seen_40 = None
            for _ in range(40):
                ev = ws.receive_json()
                if ev.get("type") == "ball" and ev["score"]["legalBalls"] == 24:
                    seen_40 = ev
                    break
            assert seen_40 is not None
            assert seen_40["innings"] == 2 and seen_40["chase"]["innings"] == 2
            assert seen_40["score"]["runs"] == 29 and seen_40["score"]["overs"] == "4.0"
            assert seen_40["chase"]["target"] == 200
            assert seen_40["chase"]["runsNeeded"] == 171
            assert seen_40["chase"]["ballsRemaining"] == 96

            # Balls 4.1, 4.2, 4.3 -> +14 runs, +1 wicket = 43/1 at 4.3 (27 legal balls)
            A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)   # 35/0 (4.1)
            A.deliver("demo", 2, "Rohit", "Starc", 6, "", 0, False)   # 41/0 (4.2)
            A.deliver("demo", 2, "Rohit", "Starc", 2, "", 0, True)    # 43/1 (4.3)

            balls_after = []
            while len(balls_after) < 3:
                ev = ws.receive_json()
                if ev.get("type") == "ball" and ev["score"]["legalBalls"] >= 25:
                    balls_after.append(ev)

            b43 = balls_after[-1]
            assert b43["innings"] == 2
            assert b43["score"]["runs"] == 43
            assert b43["score"]["wickets"] == 1
            assert b43["score"]["overs"] == "4.3"
            assert b43["score"]["legalBalls"] == 27
            assert b43["chase"]["innings"] == 2
            assert b43["chase"]["target"] == 200
            assert b43["chase"]["runsNeeded"] == 157
            assert b43["chase"]["ballsRemaining"] == 93
            assert b43["chase"]["requiredRunRate"] == 10.13

        # 4. Scorecard endpoint matches WS ball 4.3 exactly
        sc = c.get("/api/matches/demo/scorecard").json()
        assert sc["scoreboard"]["runs"] == 43 and sc["scoreboard"]["wickets"] == 1
        assert sc["scoreboard"]["overs"] == "4.3" and sc["scoreboard"]["legalBalls"] == 27
        assert sc["target"] == 200
        assert sc["runsNeeded"] == 157
        assert sc["ballsRemaining"] == 93
        assert sc["requiredRunRate"] == 10.13
