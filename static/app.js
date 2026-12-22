// Krikbuzz Live — mobile-first real-time match centre client (zero dependencies)
const MATCH_ID = new URLSearchParams(location.search).get("matchId") || "demo";
const CACHE_KEY = `krikbuzz_cache_${MATCH_ID}`;
const TOKEN_KEY = "krikbuzz_token";

const $ = (id) => document.getElementById(id);

const state = {
  token: localStorage.getItem(TOKEN_KEY) || "",
  user: null,
  lastSeq: 0,
  balls: [],          // ascending by seq, capped at 160 for DOM speed
  ballsBySeq: new Map(),
  renderedFeedSeqs: new Set(),
  chatIds: new Set(),
  chatIdOrder: [],
  cycle: 1,
  inningsInCycle: 0,
  chase: null,
  scoreboard: { innings: 0, runs: 0, wickets: 0, overs: "0.0", legalBalls: 0, runRate: 0 },
  ws: null,
  wsOpenedOnce: false,
  initialLoadedAt: 0,
  reconnectMs: 1000,
  reconnectTimer: null,
  scorecardRefreshTimer: null,
  authMode: "login",
  notifEnabled: localStorage.getItem("krikbuzz_notif") === "1",
  chatCooldownTimer: null,
  recognition: null,
  listening: false,
  predUserEdited: false,
  authGen: 0,
  lastAskUserId: null,
  loadErrors: new Set(),
};

// ---------------------------------------------------------------- helpers
function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function ballBadge(b) {
  if (b.wicket) return { label: "W", cls: "ball-w" };
  if (b.extra === "wide") return { label: "Wd", cls: "ball-ex" };
  if (b.extra === "nb") return { label: b.batRuns ? `${b.batRuns}nb` : "Nb", cls: "ball-ex" };
  if (b.batRuns === 6) return { label: "6", cls: "ball-6" };
  if (b.batRuns === 4) return { label: "4", cls: "ball-4" };
  return { label: String(b.batRuns ?? b.runs ?? 0), cls: "" };
}

function showToast(text, kind = "info") {
  const el = document.createElement("div");
  el.className = `toast ${kind === "wicket" ? "wicket" : ""}`;
  el.textContent = text;
  $("toast-region").appendChild(el);
  setTimeout(() => el.remove(), kind === "wicket" ? 5000 : 3500);
}

function announce(text) {
  const r = $("live-announcer");
  r.textContent = "";
  setTimeout(() => { r.textContent = text; }, 30);
}

function authHeaders() {
  return state.token
    ? { "Content-Type": "application/json", Authorization: `Bearer ${state.token}` }
    : { "Content-Type": "application/json" };
}

async function api(path, opts = {}) {
  try {
    const res = await fetch(path, {
      ...opts,
      headers: { ...authHeaders(), ...(opts.headers || {}) },
    });
    let data = null;
    try { data = await res.json(); } catch { data = null; }
    return { res, data, error: null };
  } catch (err) {
    return { res: { ok: false, status: 0, headers: new Headers() }, data: null, error: err };
  }
}

function setLoadError(key, failed, msg = "Unable to load live match data.") {
  if (failed) state.loadErrors.add(key);
  else state.loadErrors.delete(key);
  const banner = $("error-banner");
  if (!banner) return;
  if (state.loadErrors.size > 0) {
    $("error-text").textContent = msg;
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

function scheduleScorecardRefresh() {
  if (state.scorecardRefreshTimer) return;
  state.scorecardRefreshTimer = setTimeout(() => {
    state.scorecardRefreshTimer = null;
    refreshScorecard();
  }, 600);
}

function saveCache() {
  try {
    const payload = {
      lastSeq: state.lastSeq,
      scoreboard: state.scoreboard,
      chase: state.chase,
      balls: state.balls.slice(-40),
      savedAt: Date.now(),
    };
    localStorage.setItem(CACHE_KEY, JSON.stringify(payload));
  } catch { /* ignore storage quota errors */ }
}

function loadCache() {
  try {
    const raw = localStorage.getItem(CACHE_KEY);
    if (!raw) return false;
    const c = JSON.parse(raw);
    if (c.scoreboard) state.scoreboard = c.scoreboard;
    if (c.chase) {
      state.chase = c.chase;
      if (typeof c.chase.cycle === "number") state.cycle = c.chase.cycle;
      if (typeof c.chase.inningsInCycle === "number") state.inningsInCycle = c.chase.inningsInCycle;
    }
    if (Array.isArray(c.balls)) {
      state.balls = [];
      state.ballsBySeq.clear();
      for (const b of c.balls) {
        if (!state.ballsBySeq.has(b.seq)) {
          state.ballsBySeq.set(b.seq, b);
          state.balls.push(b);
        }
      }
      state.balls.sort((a, b) => a.seq - b.seq);
    }
    if (typeof c.lastSeq === "number") state.lastSeq = c.lastSeq;
    renderScoreboard();
    renderFeed();
    return true;
  } catch { return false; }
}

// ---------------------------------------------------------------- UI rendering
function setConnState(kind, label) {
  const badge = $("conn-badge");
  badge.className = `conn-badge conn-${kind}`;
  $("conn-label").textContent = label;
  $("offline-banner").hidden = navigator.onLine;
}

function renderTargetBanner() {
  const targetLine = $("target-line");
  if (!targetLine) return;
  const ch = state.chase;
  const sb = state.scoreboard || {};
  if (!ch || (ch.innings != null && sb.innings != null && ch.innings > 0 && sb.innings > 0 && ch.innings !== sb.innings)) {
    targetLine.hidden = true;
    return;
  }
  const innInCycle = ch.inningsInCycle || state.inningsInCycle || sb.innings || 0;
  if (ch.result) {
    targetLine.hidden = false;
    targetLine.textContent = ch.result;
    return;
  }
  if (ch.target != null && innInCycle === 2) {
    const totalBalls = Number.isInteger(ch.totalBalls) ? ch.totalBalls : 120;
    const need = Number.isInteger(ch.runsNeeded)
      ? Math.max(0, ch.runsNeeded)
      : Math.max(0, Number(ch.target) - Number(sb.runs ?? 0));
    const ballsLeft = Number.isInteger(ch.ballsRemaining)
      ? Math.max(0, ch.ballsRemaining)
      : Math.max(0, totalBalls - Number(sb.legalBalls ?? 0));
    const rrr = typeof ch.requiredRunRate === "number"
      ? ch.requiredRunRate
      : (need === 0 ? 0 : (ballsLeft > 0 ? (need * 6) / ballsLeft : null));
    const rrrTxt = rrr !== null ? ` · RRR ${Number(rrr).toFixed(2)}` : "";
    targetLine.hidden = false;
    targetLine.textContent = `Target ${ch.target} · Need ${need} run${need === 1 ? "" : "s"} off ${ballsLeft} ball${ballsLeft === 1 ? "" : "s"}${rrrTxt}`;
    return;
  }
  if (ch.target != null) {
    targetLine.hidden = false;
    targetLine.textContent = `Target set: ${ch.target}`;
    return;
  }
  targetLine.hidden = true;
}

function renderScoreboard(highlight = "") {
  const sb = state.scoreboard;
  const innLabel = sb.innings
    ? (state.cycle && state.cycle > 1 && state.inningsInCycle
      ? `Cycle ${state.cycle} · Innings ${state.inningsInCycle}`
      : `Innings ${sb.innings}`)
    : "Pre-match";
  $("innings-label").textContent = innLabel;
  $("score-runs").textContent = sb.runs ?? 0;
  $("score-wkts").textContent = sb.wickets ?? 0;
  $("score-overs").textContent = sb.overs ?? "0.0";
  $("score-rr").textContent = Number(sb.runRate ?? 0).toFixed(2);
  $("seq-chip").textContent = `seq #${state.lastSeq}`;
  renderTargetBanner();

  const recent = state.balls.slice(-8);
  const strip = $("recent-strip");
  if (!recent.length) {
    strip.innerHTML = `<span class="muted small">Waiting for first ball…</span>`;
  } else {
    strip.innerHTML = recent.map((b) => {
      const { label, cls } = ballBadge(b);
      return `<span class="ball-chip ${cls}" title="Over ${b.over}.${b.ball}: ${escapeHtml(b.batter)} off ${escapeHtml(b.bowler)}">${escapeHtml(label)}</span>`;
    }).join("");
  }

  const last = state.balls[state.balls.length - 1];
  $("latest-ball-line").textContent = last
    ? `${last.over}.${last.ball} · ${last.commentary || `${last.bowler} to ${last.batter}, ${last.runs} run(s)`}`
    : "Connecting to live commentary stream…";

  if (highlight) {
    const hero = document.querySelector(".hero-card");
    hero.classList.remove("flash-ball", "flash-wicket");
    void hero.offsetWidth;
    hero.classList.add(highlight === "wicket" ? "flash-wicket" : "flash-ball");
  }
}

function buildFeedElement(b) {
  const { label, cls } = ballBadge(b);
  const sc = b.score || {};
  const extraTxt = b.extra ? ` · ${escapeHtml(b.extra.toUpperCase())}` : "";
  const el = document.createElement("article");
  el.className = "feed-item";
  el.dataset.seq = String(b.seq);
  el.innerHTML = `
    <span class="ball-chip ${cls}">${escapeHtml(label)}</span>
    <div>
      <div class="feed-over">Inn ${escapeHtml(b.innings)} · ${escapeHtml(b.over)}.${escapeHtml(b.ball)} · ${escapeHtml(b.bowler)} to ${escapeHtml(b.batter)}${extraTxt}</div>
      <div class="feed-comm" id="comm-${escapeHtml(b.seq)}">${escapeHtml(b.commentary || `${b.runs} run(s)`)}</div>
      <div class="feed-sub">seq #${escapeHtml(b.seq)}</div>
    </div>
    <div class="feed-score">${escapeHtml(sc.runs ?? 0)}/${escapeHtml(sc.wickets ?? 0)}<br>${escapeHtml(sc.overs ?? "0.0")} ov</div>
  `;
  return el;
}

function renderFeed(fullReset = false) {
  const list = $("feed-list");
  $("feed-count").textContent = `${state.balls.length} ball${state.balls.length === 1 ? "" : "s"}`;
  if (!state.balls.length) {
    state.renderedFeedSeqs.clear();
    list.innerHTML = `<p class="empty-state">No deliveries recorded yet.</p>`;
    return;
  }

  // Remove empty-state or skeleton placeholders before incremental insert
  const placeholders = list.querySelectorAll(".empty-state, .skeleton-line");
  if (placeholders.length) placeholders.forEach((el) => el.remove());

  const recentAsc = state.balls.slice(-80);
  if (fullReset || !state.renderedFeedSeqs.size) {
    state.renderedFeedSeqs.clear();
    const frag = document.createDocumentFragment();
    for (let i = recentAsc.length - 1; i >= 0; i--) {
      const b = recentAsc[i];
      state.renderedFeedSeqs.add(b.seq);
      frag.appendChild(buildFeedElement(b));
    }
    list.innerHTML = "";
    list.appendChild(frag);
    return;
  }

  // Incremental prepend: preserve scroll position if user scrolled down
  const toAdd = recentAsc.filter((b) => !state.renderedFeedSeqs.has(b.seq));
  if (!toAdd.length) return;
  const prevScrollTop = list.scrollTop;
  const prevScrollHeight = list.scrollHeight;
  const frag = document.createDocumentFragment();
  for (let i = toAdd.length - 1; i >= 0; i--) {
    const b = toAdd[i];
    state.renderedFeedSeqs.add(b.seq);
    frag.appendChild(buildFeedElement(b));
  }
  list.prepend(frag);
  while (list.children.length > 80) {
    const lastEl = list.lastElementChild;
    const seq = Number(lastEl?.dataset?.seq);
    if (!Number.isNaN(seq)) state.renderedFeedSeqs.delete(seq);
    lastEl.remove();
  }
  if (prevScrollTop > 40) {
    list.scrollTop = prevScrollTop + (list.scrollHeight - prevScrollHeight);
  }
}

function renderScorecardTables(sc) {
  if (!sc) return;
  const isFresh = typeof sc.lastSeq !== "number" || sc.lastSeq >= state.lastSeq;
  if (isFresh) {
    if (typeof sc.cycle === "number") state.cycle = sc.cycle;
    if (typeof sc.inningsInCycle === "number") state.inningsInCycle = sc.inningsInCycle;
    state.chase = {
      innings: sc.scoreboard?.innings ?? null,
      cycle: sc.cycle ?? state.cycle,
      inningsInCycle: sc.inningsInCycle ?? state.inningsInCycle,
      totalBalls: sc.totalBalls ?? 120,
      target: sc.target ?? null,
      runsNeeded: sc.runsNeeded ?? null,
      ballsRemaining: sc.ballsRemaining ?? null,
      requiredRunRate: sc.requiredRunRate ?? null,
      result: sc.result ?? null,
    };
  }
  if (sc.matchName) {
    $("match-title").textContent = sc.matchName;
  }
  if (typeof sc.aiModeration === "boolean") {
    $("chat-policy-label").textContent = sc.aiModeration
      ? "5 / 10s · AI moderated"
      : "5 / 10s · Rule moderated";
  }
  renderTargetBanner();
  if (typeof sc.viewers === "number") {
    $("viewers-chip").hidden = false;
    $("viewers-chip").textContent = `${sc.viewers} live`;
  }
  if (sc.batters && sc.batters.length) {
    $("batting-tbody").innerHTML = sc.batters.map((p) => `
      <tr>
        <td>${escapeHtml(p.name)}${p.out ? "" : "*"}</td>
        <td class="num"><strong>${p.runs}</strong></td>
        <td class="num">${p.balls}</td>
        <td class="num">${p.fours}</td>
        <td class="num">${p.sixes}</td>
        <td class="num">${p.strikeRate.toFixed(1)}</td>
      </tr>
    `).join("");
  }
  if (sc.bowlers && sc.bowlers.length) {
    $("bowling-tbody").innerHTML = sc.bowlers.map((p) => `
      <tr>
        <td>${escapeHtml(p.name)}</td>
        <td class="num">${escapeHtml(p.overs)}</td>
        <td class="num">${p.runs}</td>
        <td class="num"><strong>${p.wickets}</strong></td>
        <td class="num">${p.economy.toFixed(2)}</td>
      </tr>
    `).join("");
  }
  if (sc.matchEnded) {
    $("pred-submit").disabled = true;
    $("pred-msg").className = "form-msg";
    $("pred-msg").textContent = "Match completed — predictions are closed.";
  } else if (sc.nextOpen && !state.predUserEdited) {
    $("pred-submit").disabled = false;
    $("pred-inn").value = sc.nextOpen.innings;
    $("pred-over").value = sc.nextOpen.over;
  }
  if (sc.summaries && sc.summaries.length) {
    renderSummary(sc.summaries[0]);
  }
}

function renderSummary(s) {
  if (!s) return;
  $("summary-card").hidden = false;
  $("summary-pill").textContent = `INNINGS ${s.innings} SUMMARY`;
  $("summary-text").textContent = s.summary;
  $("summary-highlights").innerHTML = (s.highlights || []).map((h) => `<li>${escapeHtml(h)}</li>`).join("");
}

function renderLeaderboard(rows) {
  const ol = $("leaderboard-list");
  if (!rows || !rows.length) {
    ol.innerHTML = `<li class="muted small">No scored predictions yet. Be the first!</li>`;
    return;
  }
  ol.innerHTML = rows.map((r) => `
    <li class="lb-row rank-${r.rank}">
      <span class="lb-rank">${r.rank}</span>
      <span>${escapeHtml(r.name)} <span class="muted small">(${r.predictions} scored)</span></span>
      <span class="lb-pts">${r.points} pts</span>
    </li>
  `).join("");
}

function renderMyPredictions(rows) {
  const wrap = $("my-preds-wrap");
  if (!state.user || !rows || !rows.length) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  $("my-preds-list").innerHTML = rows.map((p) => {
    const badge = p.status === "scored"
      ? `<strong style="color:${p.points === 10 ? "var(--accent-bright)" : p.points === 3 ? "var(--six)" : "var(--text-dim)"}">+${p.points} pts</strong>`
      : `<span class="muted small">pending</span>`;
    const actual = p.actualBucket ? ` · actual ${escapeHtml(p.actualRuns)} (${escapeHtml(p.actualBucket)})` : "";
    return `<li><span>Inn ${escapeHtml(p.innings)}, Over ${escapeHtml(p.over)} → <strong>${escapeHtml(p.bucket)}</strong>${actual}</span>${badge}</li>`;
  }).join("");
}

function appendChatMessage(m) {
  if (m.id != null && state.chatIds.has(m.id)) return;
  if (m.id != null) {
    state.chatIds.add(m.id);
    state.chatIdOrder.push(m.id);
    while (state.chatIdOrder.length > 80) {
      const oldest = state.chatIdOrder.shift();
      state.chatIds.delete(oldest);
    }
  }
  const list = $("chat-list");
  const empty = list.querySelector(".empty-state");
  if (empty) empty.remove();
  const timeStr = m.ts ? new Date(m.ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
  const el = document.createElement("div");
  el.className = "chat-bubble";
  el.innerHTML = `<div class="chat-head"><span>${escapeHtml(m.user)}</span><span class="chat-time">${timeStr}</span></div><div class="chat-text">${escapeHtml(m.text)}</div>`;
  list.appendChild(el);
  while (list.children.length > 80) list.firstElementChild.remove();
  list.scrollTop = list.scrollHeight;
}

function updateAuthUI() {
  const btn = $("auth-btn");
  const pill = $("user-pill");
  const isAdmin = state.user?.role === "admin";
  $("simulate-btn").hidden = !isAdmin;
  $("simulate-over-btn").hidden = !isAdmin;

  const curUid = state.user?.id ?? null;
  if (curUid !== state.lastAskUserId) {
    state.authGen += 1;
    state.lastAskUserId = curUid;
    resetAskUI();
  }

  if (state.user) {
    btn.textContent = state.user.name;
    btn.classList.remove("btn-primary");
    btn.classList.add("btn-ghost");
    pill.hidden = false;
    pill.textContent = `${state.user.name} (${state.user.role})`;
    $("auth-signed-in").hidden = false;
    $("signed-in-info").textContent = `Signed in as ${state.user.name} <${state.user.email}> · Role: ${state.user.role}`;
    $("auth-submit").hidden = true;
    $("auth-name-wrap").hidden = true;
    $("auth-email").closest(".field").hidden = true;
    $("auth-password").closest(".field").hidden = true;
    document.querySelector(".auth-switch").hidden = true;
    $("auth-dialog-title").textContent = "Account";
    refreshMyPredictions();
    refreshAskHistory();
  } else {
    btn.textContent = "Sign in";
    btn.classList.add("btn-primary");
    btn.classList.remove("btn-ghost");
    pill.hidden = true;
    $("auth-signed-in").hidden = true;
    $("auth-submit").hidden = false;
    $("auth-email").closest(".field").hidden = false;
    $("auth-password").closest(".field").hidden = false;
    document.querySelector(".auth-switch").hidden = false;
    setAuthMode(state.authMode);
    $("my-preds-wrap").hidden = true;
    $("my-preds-list").innerHTML = "";
  }
}

// ---------------------------------------------------------------- Wicket Push Notifications (Bonus)
function updateNotifUI() {
  $("notif-btn").setAttribute("aria-pressed", state.notifEnabled ? "true" : "false");
}

function notifyWicket(b) {
  if (!state.notifEnabled) return;
  const title = `WICKET! ${b.bowler} dismisses ${b.batter}`;
  const body = `Inn ${b.innings} · ${b.score.runs}/${b.score.wickets} (${b.score.overs} ov)`;
  showToast(title, "wicket");

  // Optional gentle chime via Web Audio API
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "triangle";
    osc.frequency.setValueAtTime(660, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(440, ctx.currentTime + 0.18);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.22);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.24);
  } catch { /* audio blocked */ }

  if ("Notification" in window && Notification.permission === "granted") {
    const showPlain = () => {
      try { new Notification(title, { body, icon: "/icon.svg" }); } catch { /* ignore */ }
    };
    if (navigator.serviceWorker?.getRegistration) {
      navigator.serviceWorker.getRegistration()
        .then((reg) => (reg ? reg.showNotification(title, { body, icon: "/icon.svg", tag: `wkt-${b.seq}` }) : showPlain()))
        .catch(showPlain);
    } else {
      showPlain();
    }
  }
}

async function toggleNotifications() {
  if (!state.notifEnabled) {
    let denied = false;
    if ("Notification" in window && Notification.permission === "default") {
      try {
        const perm = await Notification.requestPermission();
        denied = perm === "denied";
      } catch { /* fall back to toast */ }
    } else if ("Notification" in window && Notification.permission === "denied") {
      denied = true;
    }
    state.notifEnabled = true;
    localStorage.setItem("krikbuzz_notif", "1");
    showToast(
      denied || !("Notification" in window)
        ? "Browser push unavailable — using in-app wicket toast & chime"
        : "Wicket alerts enabled"
    );
  } else {
    state.notifEnabled = false;
    localStorage.setItem("krikbuzz_notif", "0");
    showToast("Wicket alerts muted");
  }
  updateNotifUI();
}

// ---------------------------------------------------------------- Realtime WebSocket + Replay
function ingestBall(msg, isLive = true) {
  if (state.ballsBySeq.has(msg.seq)) return;
  state.ballsBySeq.set(msg.seq, msg);
  state.balls.push(msg);
  state.balls.sort((a, b) => a.seq - b.seq);
  if (state.balls.length > 160) {
    const removed = state.balls.shift();
    state.ballsBySeq.delete(removed.seq);
  }
  if (msg.seq > state.lastSeq) state.lastSeq = msg.seq;
  const prevInnings = state.scoreboard?.innings ?? 0;
  if (msg.score) {
    state.scoreboard = { innings: msg.innings, ...msg.score };
  }
  if (msg.chase) {
    state.chase = msg.chase;
    if (typeof msg.chase.cycle === "number") state.cycle = msg.chase.cycle;
    if (typeof msg.chase.inningsInCycle === "number") state.inningsInCycle = msg.chase.inningsInCycle;
  } else if (prevInnings && prevInnings !== msg.innings) {
    // Never carry chase state from a previous innings when ball.chase is absent
    state.chase = null;
  } else if (state.chase && state.chase.target != null && state.chase.inningsInCycle === 2 && msg.score) {
    // Fallback for older cached/minimal ball payloads: use integer legalBalls, never decimal overs
    const totalBalls = Number.isInteger(state.chase.totalBalls) ? state.chase.totalBalls : 120;
    const need = Math.max(0, Number(state.chase.target) - Number(msg.score.runs ?? 0));
    const ballsLeft = Math.max(0, totalBalls - Number(msg.score.legalBalls ?? 0));
    state.chase = {
      ...state.chase,
      innings: msg.innings,
      runsNeeded: need,
      ballsRemaining: ballsLeft,
      requiredRunRate: need === 0 ? 0 : (ballsLeft > 0 ? Number(((need * 6) / ballsLeft).toFixed(2)) : null),
    };
  }
  renderScoreboard(isLive ? (msg.wicket ? "wicket" : "ball") : "");
  renderFeed();
  saveCache();

  if (isLive) {
    if (!$("mini-scorecard").hidden) {
      scheduleScorecardRefresh();
    }
    if (msg.wicket) {
      notifyWicket(msg);
      announce(`Wicket! ${msg.bowler} gets ${msg.batter}. Score ${msg.score.runs} for ${msg.score.wickets}.`);
    } else if (msg.batRuns === 6 || msg.batRuns === 4) {
      announce(`${msg.batRuns === 6 ? "Six" : "Four"}! ${msg.batter} off ${msg.bowler}. Score ${msg.score.runs} for ${msg.score.wickets}.`);
    }
  }
}

function connectWS() {
  if (state.reconnectTimer) {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }
  if (state.ws && (state.ws.readyState === 0 || state.ws.readyState === 1)) {
    return;
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/ws?matchId=${encodeURIComponent(MATCH_ID)}&since=${state.lastSeq}`;
  setConnState("connecting", state.lastSeq ? `Catching up (#${state.lastSeq})` : "Connecting");

  const ws = new WebSocket(url);
  state.ws = ws;

  ws.onopen = () => {
    const isReconnect = state.wsOpenedOnce;
    state.wsOpenedOnce = true;
    state.reconnectMs = 1000;
    setConnState("live", "Live");
    $("offline-banner").hidden = true;
    // Skip redundant fetches immediately after initial init(); always resync on reconnect
    if (isReconnect || Date.now() - state.initialLoadedAt > 2000) {
      refreshScorecard();
      refreshLeaderboard();
      loadChatHistory();
      if (state.token) refreshMyPredictions();
    }
  };

  ws.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }

    if (msg.type === "ball") {
      ingestBall(msg, true);
    } else if (msg.type === "commentary") {
      const existing = state.ballsBySeq.get(msg.ballSeq);
      if (existing) existing.commentary = msg.text;
      const el = document.getElementById(`comm-${msg.ballSeq}`);
      if (el) el.textContent = msg.text;
      if (existing && state.balls[state.balls.length - 1]?.seq === msg.ballSeq) {
        $("latest-ball-line").textContent = `${existing.over}.${existing.ball} · ${msg.text}`;
      }
      saveCache();
    } else if (msg.type === "chat") {
      appendChatMessage(msg);
    } else if (msg.type === "leaderboard") {
      renderLeaderboard(msg.leaderboard);
      refreshMyPredictions();
    } else if (msg.type === "over_complete") {
      showToast(
        msg.result
          ? msg.result
          : `Over ${msg.over} done: ${msg.runs} runs (${msg.bucket})`
      );
      if (msg.matchEnded) {
        $("pred-submit").disabled = true;
        $("pred-msg").className = "form-msg";
        $("pred-msg").textContent = msg.result || "Match completed — predictions are closed.";
      } else if (!state.predUserEdited && msg.nextInnings != null && msg.nextOver != null) {
        $("pred-inn").value = msg.nextInnings;
        $("pred-over").value = msg.nextOver;
      }
      refreshScorecard();
      refreshMyPredictions();
    } else if (msg.type === "summary") {
      renderSummary(msg);
      showToast(`Innings ${msg.innings} summary ready!`);
    }
  };

  ws.onclose = () => {
    setConnState("offline", "Reconnecting…");
    $("offline-banner").hidden = navigator.onLine;
    state.reconnectTimer = setTimeout(() => {
      state.reconnectMs = Math.min(state.reconnectMs * 1.6, 12000);
      connectWS();
    }, state.reconnectMs);
  };

  ws.onerror = () => {
    try { ws.close(); } catch { /* noop */ }
  };
}

// Keep-alive ping so proxies don't drop idle sockets
setInterval(() => {
  if (state.ws && state.ws.readyState === 1) {
    state.ws.send("ping");
  }
}, 25000);

window.addEventListener("online", () => {
  $("offline-banner").hidden = true;
  showToast("Back online — syncing missed balls…");
  connectWS();
});
window.addEventListener("offline", () => {
  setConnState("offline", "Offline");
  $("offline-banner").hidden = false;
});

// ---------------------------------------------------------------- REST loaders
async function refreshScorecard() {
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/scorecard`);
  if (res.ok && data) {
    setLoadError("scorecard", false);
    const isFresh = typeof data.lastSeq !== "number" || data.lastSeq >= state.lastSeq;
    if (isFresh && data.scoreboard) state.scoreboard = data.scoreboard;
    renderScorecardTables(data);
    renderScoreboard();
    if (!state.balls.length) renderFeed();
    saveCache();
  } else {
    setLoadError("scorecard", true, data?.detail || "Unable to load live scorecard. Check your connection and retry.");
    if (!state.balls.length) {
      $("feed-list").innerHTML = `<p class="empty-state">Could not load deliveries right now. Tap Retry above.</p>`;
    }
  }
}

async function refreshLeaderboard() {
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/leaderboard`);
  if (res.ok && data) {
    setLoadError("leaderboard", false);
    renderLeaderboard(data.leaderboard);
  } else {
    setLoadError("leaderboard", true, data?.detail || "Unable to refresh leaderboard right now.");
  }
}

async function refreshMyPredictions() {
  if (!state.token) return;
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/predictions`);
  if (res.ok && data) {
    setLoadError("predictions", false);
    renderMyPredictions(data.predictions);
  } else if (res.status !== 401) {
    setLoadError("predictions", true, data?.detail || "Unable to load your predictions.");
  }
}

async function loadChatHistory() {
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/chat?limit=50`);
  if (res.ok && data) {
    setLoadError("chat", false);
    if (data.messages?.length) {
      const list = $("chat-list");
      const empty = list.querySelector(".empty-state");
      if (empty) empty.remove();
      data.messages.forEach(appendChatMessage);
    }
  } else {
    setLoadError("chat", true, data?.detail || "Unable to load chat history.");
  }
}

$("retry-btn")?.addEventListener("click", () => {
  refreshScorecard();
  refreshLeaderboard();
  loadChatHistory();
  if (state.token) refreshMyPredictions();
  connectWS();
});

async function restoreSession() {
  if (!state.token) return updateAuthUI();
  const { res, data } = await api("/api/auth/me");
  if (res.ok && data?.user) {
    state.user = data.user;
  } else if (res.status === 401) {
    // Only clear stored token when the server explicitly rejects it
    state.token = "";
    localStorage.removeItem(TOKEN_KEY);
    state.user = null;
  }
  updateAuthUI();
}

// ---------------------------------------------------------------- Auth Dialog
const authDialog = $("auth-dialog");

function setAuthMode(mode) {
  state.authMode = mode;
  const isSignup = mode === "signup";
  $("mode-login").classList.toggle("active", !isSignup);
  $("mode-signup").classList.toggle("active", isSignup);
  $("auth-name-wrap").hidden = !isSignup;
  $("auth-name").required = isSignup;
  $("auth-submit").textContent = isSignup ? "Create fan account" : "Log in";
  $("auth-dialog-title").textContent = isSignup ? "Join Krikbuzz Live" : "Sign in to Krikbuzz Live";
  $("auth-password").autocomplete = isSignup ? "new-password" : "current-password";
  $("auth-error").textContent = "";
}

function openAuthDialog() {
  $("auth-error").textContent = "";
  authDialog.showModal();
}

$("auth-btn").addEventListener("click", openAuthDialog);
$("auth-close").addEventListener("click", () => authDialog.close());
// Light dismiss on backdrop click
authDialog.addEventListener("click", (e) => {
  if (e.target === authDialog) authDialog.close();
});
$("mode-login").addEventListener("click", () => setAuthMode("login"));
$("mode-signup").addEventListener("click", () => setAuthMode("signup"));

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (state.user) { authDialog.close(); return; }
  const email = $("auth-email").value.trim();
  const password = $("auth-password").value;
  const name = $("auth-name").value.trim();
  const endpoint = state.authMode === "signup" ? "/api/auth/signup" : "/api/auth/login";
  const body = state.authMode === "signup" ? { email, password, name } : { email, password };

  $("auth-submit").disabled = true;
  $("auth-error").textContent = "";
  const { res, data } = await api(endpoint, { method: "POST", body: JSON.stringify(body) });
  $("auth-submit").disabled = false;

  if (!res.ok) {
    $("auth-error").textContent = data?.detail || "Authentication failed";
    return;
  }
  state.token = data.token;
  state.user = data.user;
  localStorage.setItem(TOKEN_KEY, state.token);
  updateAuthUI();
  authDialog.close();
  showToast(`Welcome, ${data.user.name}!`);
});

$("logout-btn").addEventListener("click", () => {
  state.token = "";
  state.user = null;
  localStorage.removeItem(TOKEN_KEY);
  setLoadError("predictions", false);
  $("my-preds-list").innerHTML = "";
  $("pred-msg").textContent = "";
  resetAskUI();
  updateAuthUI();
  authDialog.close();
  showToast("Signed out");
});

// ---------------------------------------------------------------- Tabs (with arrow keys)
const tabButtons = [...document.querySelectorAll('[role="tab"]')];
function activateTab(btn) {
  tabButtons.forEach((b) => {
    const selected = b === btn;
    b.setAttribute("aria-selected", selected ? "true" : "false");
    b.tabIndex = selected ? 0 : -1;
    const panel = $(b.getAttribute("aria-controls"));
    if (panel) panel.hidden = !selected;
  });
}
tabButtons.forEach((btn, idx) => {
  btn.addEventListener("click", () => activateTab(btn));
  btn.addEventListener("keydown", (e) => {
    let next = idx;
    if (e.key === "ArrowRight") next = (idx + 1) % tabButtons.length;
    else if (e.key === "ArrowLeft") next = (idx - 1 + tabButtons.length) % tabButtons.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = tabButtons.length - 1;
    else return;
    e.preventDefault();
    tabButtons[next].focus();
    activateTab(tabButtons[next]);
  });
});

// ---------------------------------------------------------------- Scorecard & Admin actions
$("toggle-scorecard-btn").addEventListener("click", () => {
  const panel = $("mini-scorecard");
  const open = panel.hidden;
  panel.hidden = !open;
  $("toggle-scorecard-btn").setAttribute("aria-expanded", String(open));
  if (open) refreshScorecard();
});

$("dismiss-summary-btn").addEventListener("click", () => { $("summary-card").hidden = true; });
$("notif-btn").addEventListener("click", toggleNotifications);

async function triggerSimulate(count) {
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/simulate`, {
    method: "POST",
    body: JSON.stringify({ count }),
  });
  if (!res.ok) showToast(data?.detail || "Simulate failed", "wicket");
}
$("simulate-btn").addEventListener("click", () => triggerSimulate(1));
$("simulate-over-btn").addEventListener("click", () => triggerSimulate(6));

// ---------------------------------------------------------------- Predictions
$("pred-inn").addEventListener("input", () => { state.predUserEdited = true; });
$("pred-over").addEventListener("input", () => { state.predUserEdited = true; });

$("pred-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msgEl = $("pred-msg");
  if (!state.token) {
    msgEl.className = "form-msg error";
    msgEl.textContent = "Sign in to lock in a prediction.";
    openAuthDialog();
    return;
  }
  const innings = Number($("pred-inn").value);
  const over = Number($("pred-over").value);
  const bucket = document.querySelector('input[name="bucket"]:checked')?.value || "0-5";

  $("pred-submit").disabled = true;
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/predictions`, {
    method: "POST",
    body: JSON.stringify({ innings, over, bucket }),
  });
  $("pred-submit").disabled = false;

  if (!res.ok) {
    msgEl.className = "form-msg error";
    msgEl.textContent = data?.detail || "Could not submit prediction.";
    return;
  }
  state.predUserEdited = false;
  msgEl.className = "form-msg ok";
  msgEl.textContent = `Locked: Inn ${innings}, Over ${over} → ${bucket} runs!`;
  refreshMyPredictions();
  refreshLeaderboard();
});

// ---------------------------------------------------------------- Chat
$("chat-input").addEventListener("input", (e) => {
  $("chat-count").textContent = `${e.target.value.length}/300`;
});

function startChatCooldown(seconds) {
  if (state.chatCooldownTimer) clearInterval(state.chatCooldownTimer);
  let left = seconds;
  const msgEl = $("chat-msg");
  const update = () => {
    msgEl.className = "form-msg error";
    msgEl.textContent = `Rate limited (5/10s). Try again in ${left}s.`;
  };
  update();
  state.chatCooldownTimer = setInterval(() => {
    left -= 1;
    if (left <= 0) {
      clearInterval(state.chatCooldownTimer);
      state.chatCooldownTimer = null;
      msgEl.textContent = "";
    } else {
      update();
    }
  }, 1000);
}

$("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msgEl = $("chat-msg");
  if (!state.token) {
    msgEl.className = "form-msg error";
    msgEl.textContent = "Sign in to join fan chat.";
    openAuthDialog();
    return;
  }
  const input = $("chat-input");
  const text = input.value.trim();
  if (!text) return;

  $("chat-send").disabled = true;
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/chat`, {
    method: "POST",
    body: JSON.stringify({ text }),
  });
  $("chat-send").disabled = false;

  if (res.status === 429) {
    const retry = Number(res.headers.get("Retry-After")) || 5;
    startChatCooldown(retry);
    return;
  }
  if (res.status === 422) {
    msgEl.className = "form-msg error";
    msgEl.textContent = data?.detail || "Message blocked by moderation.";
    return;
  }
  if (!res.ok) {
    msgEl.className = "form-msg error";
    msgEl.textContent = data?.detail || "Failed to send message.";
    return;
  }
  input.value = "";
  $("chat-count").textContent = "0/300";
  msgEl.className = "form-msg ok";
  msgEl.textContent = "Sent!";
  setTimeout(() => { if (msgEl.textContent === "Sent!") msgEl.textContent = ""; }, 1800);
});

// ---------------------------------------------------------------- Ask the Match + Voice (Bonus)
const ASK_EMPTY_HTML = `<p class="empty-state">Ask any stat question (or tap the mic). Answers come strictly from recorded balls — never guessed.</p>`;

function resetAskUI() {
  const list = $("ask-list");
  if (list) list.innerHTML = ASK_EMPTY_HTML;
  const input = $("ask-input");
  if (input) input.value = "";
  const msg = $("ask-msg");
  if (msg) msg.textContent = "";
  const send = $("ask-send");
  if (send) send.disabled = false;
  setLoadError("ask", false);
  if ("speechSynthesis" in window) {
    try { window.speechSynthesis.cancel(); } catch { /* ignore */ }
  }
  if (state.listening && state.recognition) {
    try { state.recognition.stop(); } catch { /* ignore */ }
  }
}

function appendAskEntry(entry) {
  const list = $("ask-list");
  const empty = list.querySelector(".empty-state");
  if (empty) empty.remove();
  const item = document.createElement("div");
  item.className = "qa-item";
  const ansCls = entry.grounded ? "qa-a" : "qa-a refusal";
  const badge = entry.grounded ? "Verified from SQL ball data" : "Refused — not in match data";
  item.innerHTML = `<div class="qa-q">${escapeHtml(entry.question)}</div><div class="${ansCls}">${escapeHtml(entry.answer)}<br><span class="qa-badge">${badge}</span></div>`;
  list.appendChild(item);
  list.scrollTop = list.scrollHeight;
}

async function refreshAskHistory() {
  if (!state.token || !state.user) {
    resetAskUI();
    return;
  }
  const reqGen = state.authGen;
  const reqUserId = state.user.id;
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/ask?limit=50`);
  if (state.authGen !== reqGen || state.user?.id !== reqUserId) return;
  if (res.ok && data && Array.isArray(data.history)) {
    setLoadError("ask", false);
    const list = $("ask-list");
    list.innerHTML = "";
    if (!data.history.length) {
      list.innerHTML = ASK_EMPTY_HTML;
    } else {
      data.history.forEach(appendAskEntry);
    }
  } else if (res.status !== 401) {
    setLoadError("ask", true, data?.detail || "Unable to load your Ask the Match history.");
  }
}

async function submitAsk(questionText) {
  const q = questionText.trim();
  if (!q) return;
  const msgEl = $("ask-msg");
  if (!state.token || !state.user) {
    msgEl.className = "form-msg error";
    msgEl.textContent = "Sign in to ask the match.";
    openAuthDialog();
    return;
  }

  const reqGen = state.authGen;
  const reqUserId = state.user.id;
  const list = $("ask-list");
  const empty = list.querySelector(".empty-state");
  if (empty) empty.remove();

  const item = document.createElement("div");
  item.className = "qa-item";
  item.innerHTML = `<div class="qa-q">${escapeHtml(q)}</div><div class="qa-a muted">Checking match database…</div>`;
  list.appendChild(item);
  list.scrollTop = list.scrollHeight;

  $("ask-send").disabled = true;
  const { res, data } = await api(`/api/matches/${encodeURIComponent(MATCH_ID)}/ask`, {
    method: "POST",
    body: JSON.stringify({ question: q }),
  });
  // Discard stale responses if user logged out or switched accounts mid-request
  if (state.authGen !== reqGen || state.user?.id !== reqUserId) return;
  $("ask-send").disabled = false;

  const ansEl = item.querySelector(".qa-a");
  if (!res.ok) {
    ansEl.classList.add("refusal");
    ansEl.textContent = data?.detail || "Could not answer right now.";
    return;
  }
  ansEl.classList.remove("muted");
  if (!data.grounded) ansEl.classList.add("refusal");
  ansEl.innerHTML = `${escapeHtml(data.answer)}<br><span class="qa-badge">${data.grounded ? "Verified from SQL ball data" : "Refused — not in match data"}</span>`;
  list.scrollTop = list.scrollHeight;

  if ($("speak-toggle").checked && "speechSynthesis" in window) {
    try {
      window.speechSynthesis.cancel();
      window.speechSynthesis.speak(new SpeechSynthesisUtterance(data.answer));
    } catch { /* ignore */ }
  }
}

$("ask-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = $("ask-input");
  const q = input.value;
  input.value = "";
  submitAsk(q);
});

document.querySelectorAll(".chip[data-q]").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("ask-input").value = btn.dataset.q;
    submitAsk(btn.dataset.q);
    $("ask-input").value = "";
  });
});

// Voice input & speech synthesis graceful fallbacks
if (!("speechSynthesis" in window)) {
  const speakLabel = $("speak-toggle")?.closest("label");
  if (speakLabel) speakLabel.hidden = true;
}

const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!SpeechRec) {
  $("voice-btn").title = "Voice input not supported in this browser";
  $("voice-btn").setAttribute("aria-label", "Voice input not supported in this browser");
  $("voice-btn").disabled = true;
} else {
  const rec = new SpeechRec();
  rec.lang = "en-IN";
  rec.interimResults = true;
  rec.maxAlternatives = 1;
  state.recognition = rec;

  rec.onstart = () => {
    state.listening = true;
    $("voice-btn").classList.add("listening");
    $("voice-btn").setAttribute("aria-pressed", "true");
    $("ask-msg").className = "form-msg ok";
    $("ask-msg").textContent = "Listening… speak your question";
  };

  rec.onresult = (event) => {
    const transcript = [...event.results].map((r) => r[0].transcript).join("");
    $("ask-input").value = transcript;
    if (event.results[event.results.length - 1].isFinal) {
      $("ask-input").value = "";
      submitAsk(transcript);
    }
  };

  rec.onerror = (ev) => {
    $("ask-msg").className = "form-msg error";
    $("ask-msg").textContent = `Voice error: ${ev.error}`;
  };

  rec.onend = () => {
    state.listening = false;
    $("voice-btn").classList.remove("listening");
    $("voice-btn").setAttribute("aria-pressed", "false");
    if ($("ask-msg").textContent.startsWith("Listening")) $("ask-msg").textContent = "";
  };

  $("voice-btn").addEventListener("click", () => {
    if (state.listening) rec.stop();
    else {
      try { rec.start(); } catch { rec.stop(); }
    }
  });
}

// ---------------------------------------------------------------- Service Worker & Init
if ("serviceWorker" in navigator) {
  navigator.serviceWorker
    .register("/sw.js", { updateViaCache: "none" })
    .then((reg) => reg.update().catch(() => {}))
    .catch(() => {});
}

(async function init() {
  updateNotifUI();
  loadCache();                // instant offline-ready first paint
  await restoreSession();
  await Promise.allSettled([
    refreshScorecard(),
    refreshLeaderboard(),
    loadChatHistory(),
  ]);
  state.initialLoadedAt = Date.now();
  connectWS();                // replays every ball strictly after state.lastSeq
})();
