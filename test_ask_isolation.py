"""Regression tests for per-user Ask the Match privacy isolation."""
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
    SECRET="ask-isolation-secret",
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
    salt = os.urandom(16)
    A.db.execute(
        "INSERT INTO users(email,name,salt,pw,role) VALUES(?,?,?,?,'admin')",
        ("admin@k.com", "Admin", salt, A.hash_pw("adminpass1", salt)),
    )
    A.db.commit()


def signup(c: TestClient, email: str, name: str) -> dict:
    r = c.post("/api/auth/signup", json={"email": email, "password": "password1", "name": name})
    assert r.status_code == 200, r.text
    return r.json()


def test_ask_history_strictly_isolated_between_two_fans_and_admin():
    reset_state()
    with TestClient(A.app) as c:
        fan_a = signup(c, "fana@x.com", "FanA")
        fan_b = signup(c, "fanb@x.com", "FanB")
        admin = c.post("/api/auth/login", json={"email": "admin@k.com", "password": "adminpass1"}).json()

        # Seed shared match balls
        A.deliver("demo", 1, "Rohit", "Starc", 4, "", 0, False)
        A.deliver("demo", 1, "Kohli", "Cummins", 6, "", 0, False)
        A.deliver("demo", 1, "Kohli", "Cummins", 0, "", 0, True)

        # Unauthenticated history read must fail with 401
        assert c.get("/api/matches/demo/ask").status_code == 401

        # Each user asks distinct questions (POST response contract preserved exactly)
        r_a1 = c.post("/api/matches/demo/ask", headers=H(fan_a["token"]), json={"question": "FanA secret: who is the top scorer?"})
        assert r_a1.status_code == 200
        assert r_a1.headers.get("cache-control") == "no-store"
        assert set(r_a1.json().keys()) == {"answer", "grounded", "source"}

        r_a2 = c.post("/api/matches/demo/ask", headers=H(fan_a["token"]), json={"question": "FanA refusal: who will win?"})
        assert r_a2.status_code == 200 and r_a2.json()["grounded"] is False

        r_b1 = c.post("/api/matches/demo/ask", headers=H(fan_b["token"]), json={"question": "FanB secret: what is the current score?"})
        assert r_b1.status_code == 200 and r_b1.json()["grounded"] is True

        r_adm = c.post("/api/matches/demo/ask", headers=H(admin["token"]), json={"question": "Admin secret: how many sixes?"})
        assert r_adm.status_code == 200 and r_adm.json()["grounded"] is True

        # Shared stats remain identical for every authenticated user
        ans_a = c.post("/api/matches/demo/ask", headers=H(fan_a["token"]), json={"question": "What is the score?"}).json()
        ans_b = c.post("/api/matches/demo/ask", headers=H(fan_b["token"]), json={"question": "What is the score?"}).json()
        ans_adm = c.post("/api/matches/demo/ask", headers=H(admin["token"]), json={"question": "What is the score?"}).json()
        assert ans_a == ans_b == ans_adm and ans_a["grounded"] is True

        # Fan A sees ONLY Fan A's questions
        ha = c.get("/api/matches/demo/ask", headers=H(fan_a["token"]))
        assert ha.status_code == 200 and ha.headers.get("cache-control") == "no-store"
        qa = [x["question"] for x in ha.json()["history"]]
        assert qa == [
            "FanA secret: who is the top scorer?",
            "FanA refusal: who will win?",
            "What is the score?",
        ]

        # Fan B sees ONLY Fan B's questions (even if spoofing ?userId=<fan_a>)
        hb = c.get(f"/api/matches/demo/ask?userId={fan_a['user']['id']}", headers=H(fan_b["token"]))
        assert hb.status_code == 200
        qb = [x["question"] for x in hb.json()["history"]]
        assert qb == ["FanB secret: what is the current score?", "What is the score?"]
        assert not any("FanA" in q or "Admin" in q for q in qb)

        # Admin sees ONLY Admin's own questions (even if spoofing ?userId=<fan_a> or <fan_b>)
        hadm = c.get(f"/api/matches/demo/ask?userId={fan_a['user']['id']}", headers=H(admin["token"]))
        assert hadm.status_code == 200
        qadm = [x["question"] for x in hadm.json()["history"]]
        assert qadm == ["Admin secret: how many sixes?", "What is the score?"]
        assert not any("FanA" in q or "FanB" in q for q in qadm)

        # limit parameter returns most recent N for THIS user only
        limited = c.get("/api/matches/demo/ask?limit=1", headers=H(fan_a["token"])).json()["history"]
        assert len(limited) == 1 and limited[0]["question"] == "What is the score?"

        # Cross-match isolation: match2 has empty history for Fan A
        c.post("/api/matches/match2/simulate", headers=H(admin["token"]), json={"count": 1})
        assert c.get("/api/matches/match2/ask", headers=H(fan_a["token"])).json()["history"] == []
        assert c.get("/api/matches/missing/ask", headers=H(fan_a["token"])).status_code == 404


def test_frontend_account_switch_clears_and_isolates_ask_state():
    """Execute real static/app.js in Node VM to verify logout, switch, and in-flight race isolation."""
    if not shutil.which("node"):
        pytest.skip("node not installed")

    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

class FakeEl {
  constructor(id) {
    this.id = id;
    this.value = "";
    this.textContent = "";
    this.innerHTML = "";
    this.hidden = false;
    this.disabled = false;
    this.children = [];
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.listeners = {};
    this.classList = {
      _s: new Set(),
      add: (c) => this.classList._s.add(c),
      remove: (c) => this.classList._s.delete(c),
      toggle: (c, f) => (f ? this.classList._s.add(c) : this.classList._s.delete(c)),
      contains: (c) => this.classList._s.has(c),
    };
  }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  dispatch(ev, e = { preventDefault() {} }) { return Promise.all((this.listeners[ev] || []).map((fn) => fn(e))); }
  setAttribute() {}
  getAttribute() { return ""; }
  closest() { return new FakeEl("closest"); }
  showModal() {}
  close() {}
  appendChild(c) { this.children.push(c); this.innerHTML += c.innerHTML || ""; }
  prepend() {}
  querySelector(sel) {
    if (sel === ".empty-state") return this.innerHTML.includes("empty-state") ? { remove: () => { this.innerHTML = this.innerHTML.replace(/<p class="empty-state">.*?<\/p>/, ""); } } : null;
    if (sel === ".qa-a") return { classList: this.classList, textContent: "", innerHTML: "" };
    return null;
  }
  querySelectorAll() { return []; }
}

const els = {};
const $ = (id) => (els[id] ||= new FakeEl(id));
const store = new Map();
let cancelCalls = 0;
let deferredAskResolve = null;
const serverHistory = {
  "tok-fanA": [{ id: 1, question: "FanA private Q", answer: "FanA answer", grounded: true, source: "sql", ts: 1 }],
  "tok-admin": [{ id: 2, question: "Admin private Q", answer: "Admin answer", grounded: true, source: "sql", ts: 2 }],
  "tok-fanB": [],
};

const fetchStub = async (url, opts = {}) => {
  const auth = (opts.headers || {}).Authorization || "";
  const tok = auth.replace(/^Bearer\s+/i, "");
  const method = (opts.method || "GET").toUpperCase();
  if (url.includes("/api/matches/demo/ask") && method === "GET") {
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ history: serverHistory[tok] || [] }) };
  }
  if (url.includes("/api/matches/demo/ask") && method === "POST") {
    const body = JSON.parse(opts.body);
    if (body.question === "INFLIGHT_FANA_Q") {
      return new Promise((resolve) => { deferredAskResolve = resolve; });
    }
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ answer: "Ans: " + body.question, grounded: true, source: "sql" }) };
  }
  if (url.includes("/api/matches/demo/predictions")) {
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ predictions: [] }) };
  }
  if (url.includes("/api/matches/demo/leaderboard")) {
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ leaderboard: [] }) };
  }
  if (url.includes("/api/matches/demo/chat")) {
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ messages: [] }) };
  }
  if (url.includes("/api/matches/demo/scorecard")) {
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ scoreboard: { innings: 0, runs: 0, wickets: 0, overs: "0.0", runRate: 0 }, batters: [], bowlers: [] }) };
  }
  return { ok: false, status: 404, headers: new Headers(), json: async () => ({}) };
};

class FakeWS { constructor() { this.readyState = 1; } send() {} close() {} }
const code = fs.readFileSync("static/app.js", "utf8");
const ctx = {
  console, URLSearchParams, Map, Set, Date, Math, Number, String, Array, JSON, Promise, Headers,
  location: { search: "", protocol: "http:", host: "127.0.0.1:8000" },
  navigator: { onLine: true },
  localStorage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) },
  document: {
    getElementById: $,
    createElement: (t) => new FakeEl(t),
    createDocumentFragment: () => ({ appendChild() {} }),
    querySelector: () => new FakeEl("qs"),
    querySelectorAll: () => [],
  },
  window: {
    addEventListener() {},
    speechSynthesis: { cancel: () => { cancelCalls += 1; }, speak() {} },
    SpeechSynthesisUtterance: function(t) { this.t = t; },
  },
  speechSynthesis: { cancel: () => { cancelCalls += 1; }, speak() {} },
  fetch: fetchStub,
  WebSocket: FakeWS,
  setTimeout: (fn) => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
};
vm.runInNewContext(code, ctx);

(async () => {
  // 1. Fan A logs in -> sees only Fan A history
  vm.runInNewContext('state.token = "tok-fanA"; state.user = { id: 1, name: "FanA", email: "a@x.com", role: "fan" }; updateAuthUI();', ctx);
  await new Promise((r) => setImmediate(r));
  assert(els["ask-list"].innerHTML.includes("FanA private Q"), "FanA should see own history");
  assert(!els["ask-list"].innerHTML.includes("Admin private Q"), "FanA must not see Admin history");

  // 2. Fan A submits an in-flight question, then logs out before it resolves
  const inflight = vm.runInNewContext('submitAsk("INFLIGHT_FANA_Q")', ctx);
  assert(deferredAskResolve, "in-flight fetch should have started");
  const prevCancel = cancelCalls;
  await els["logout-btn"].dispatch("click");
  assert(cancelCalls > prevCancel, "logout should cancel speechSynthesis");
  assert(!els["ask-list"].innerHTML.includes("FanA private Q"), "logout must clear FanA questions");
  assert(!els["ask-list"].innerHTML.includes("INFLIGHT_FANA_Q"), "logout must clear in-flight question");
  assert(els["ask-list"].innerHTML.includes("empty-state"), "logout must restore empty state");

  // 3. Admin logs in -> sees only Admin history
  vm.runInNewContext('state.token = "tok-admin"; state.user = { id: 99, name: "Admin", email: "admin@x.com", role: "admin" }; updateAuthUI();', ctx);
  await new Promise((r) => setImmediate(r));
  assert(els["ask-list"].innerHTML.includes("Admin private Q"), "Admin should see own history");
  assert(!els["ask-list"].innerHTML.includes("FanA private Q"), "Admin must not see FanA history");

  // 4. Fan A's delayed response arrives now -> must be discarded!
  deferredAskResolve({ ok: true, status: 200, headers: new Headers(), json: async () => ({ answer: "FANA_LEAKED_ANS", grounded: true, source: "sql" }) });
  await inflight;
  await new Promise((r) => setImmediate(r));
  assert(!els["ask-list"].innerHTML.includes("FANA_LEAKED_ANS"), "Stale FanA answer must NOT leak into Admin UI");

  // 5. Switch to Fan B (empty history) -> must show empty state, neither FanA nor Admin
  vm.runInNewContext('state.token = "tok-fanB"; state.user = { id: 2, name: "FanB", email: "b@x.com", role: "fan" }; updateAuthUI();', ctx);
  await new Promise((r) => setImmediate(r));
  assert(els["ask-list"].innerHTML.includes("empty-state"), "FanB with no history should see empty state");
  assert(!els["ask-list"].innerHTML.includes("Admin private Q"), "FanB must not see Admin history");
  assert(!els["ask-list"].innerHTML.includes("FanA private Q"), "FanB must not see FanA history");
  console.log("FRONTEND_ASK_ISOLATION_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "FRONTEND_ASK_ISOLATION_OK" in res.stdout
