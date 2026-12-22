"""50-client realtime WebSocket latency & reconnect replay verification.

Run while the server is up (or let this script spawn uvicorn on an ephemeral port):
    python test_load.py
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import websockets

PORT = 8765
HOST = "127.0.0.1"
BASE = f"http://{HOST}:{PORT}"
WS_BASE = f"ws://{HOST}:{PORT}/ws"
ADMIN_EMAIL = "loadadmin@k.com"
ADMIN_PASSWORD = "loadpassword1"
NUM_CLIENTS = 50
NUM_BALLS = 5


def post_json(path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def wait_for_health():
    for _ in range(50):
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Server did not start in time")


async def run_load():
    # Admin login
    tok = post_json("/api/auth/login", {"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})["token"]

    # Seed 2 initial balls so we can also test reconnect replay from seq=0
    seed = post_json("/api/matches/demo/simulate", {"count": 2}, tok)["balls"]
    assert [b["seq"] for b in seed] == [1, 2]

    # Connect 50 concurrent WebSocket clients (half from since=0, half from since=1)
    clients = []
    for i in range(NUM_CLIENTS):
        since = 0 if i < NUM_CLIENTS // 2 else 1
        ws = await websockets.connect(f"{WS_BASE}?matchId=demo&since={since}")
        clients.append((i, since, ws))

    # Drain replay balls for all 50 clients
    for i, since, ws in clients:
        expected = [1, 2] if since == 0 else [2]
        got = []
        while len(got) < len(expected):
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            if msg.get("type") == "ball":
                got.append(msg["seq"])
        assert got == expected, f"client {i} replay mismatch: {got} != {expected}"

    print(f"[OK] All {NUM_CLIENTS} clients completed exact ordered replay.")

    # Measure fan-out latency across all 50 clients for NUM_BALLS live deliveries
    max_latency_ms = 0.0
    all_latencies = []

    for expected_seq in range(3, 3 + NUM_BALLS):
        t0 = time.perf_counter()
        post_json("/api/matches/demo/simulate", {"count": 1}, tok)

        async def recv_one(idx, ws):
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                if msg.get("type") == "ball":
                    assert msg["seq"] == expected_seq, f"client {idx} got seq {msg['seq']}, expected {expected_seq}"
                    return (time.perf_counter() - t0) * 1000.0

        lats = await asyncio.gather(*(recv_one(i, ws) for i, _, ws in clients))
        ball_max = max(lats)
        max_latency_ms = max(max_latency_ms, ball_max)
        all_latencies.extend(lats)

    # Close all sockets cleanly
    await asyncio.gather(*(ws.close() for _, _, ws in clients))

    avg_ms = sum(all_latencies) / len(all_latencies)
    p95_ms = sorted(all_latencies)[int(0.95 * len(all_latencies)) - 1]
    print(
        f"[OK] 50 clients x {NUM_BALLS} balls = {len(all_latencies)} deliveries | "
        f"avg={avg_ms:.1f}ms, p95={p95_ms:.1f}ms, max={max_latency_ms:.1f}ms"
    )
    assert max_latency_ms < 1000.0, f"Exceeded 1s realtime SLA: {max_latency_ms:.1f}ms"
    print("[PASS] Every ball reached all 50 clients well under 1 second with zero drops or duplicates.")


def main():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        db_path = tf.name
    env = {
        **os.environ,
        "DB_PATH": db_path,
        "SIM": "0",
        "LLM_URL": "",
        "LLM_KEY": "",
        "GEMINI_API_KEY": "",
        "ADMIN_EMAIL": ADMIN_EMAIL,
        "ADMIN_PASSWORD": ADMIN_PASSWORD,
        "SECRET": "load-test-secret",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", HOST, "--port", str(PORT), "--log-level", "warning"],
        env=env,
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    try:
        wait_for_health()
        asyncio.run(run_load())
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        for p in (db_path, db_path + "-wal", db_path + "-shm"):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


if __name__ == "__main__":
    main()
