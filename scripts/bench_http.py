#!/usr/bin/env python3
"""Measure live HTTP ingest speed: POST /batch/ to a running server, on a new empty database.

The clock starts at the first request and stops when every event is in SQLite.
"""
import argparse
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("bin", nargs="?", default="./build/bloodgauge")
p.add_argument("--events", type=int, default=50000)
p.add_argument("--batch", type=int, default=500)
p.add_argument("--users", type=int, default=5000)
p.add_argument("--connections", type=int, default=1)
p.add_argument("--runs", type=int, default=3)
p.add_argument("--port", type=int, default=18951)
a = p.parse_args()

TOKEN = "bench-admin-token"
STEPS = ["signup", "onboarding", "activate", "upgrade"]


def get(path):
    c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
    try:
        c.request("GET", path, headers={"Authorization": f"Bearer {TOKEN}"})
        return c.getresponse().read()
    finally:
        c.close()


def rss_kb(pid):
    """Current and peak memory of the server (Linux only)."""
    try:
        with open(f"/proc/{pid}/status") as f:
            d = dict(line.split(":", 1) for line in f)
        return int(d["VmRSS"].split()[0]), int(d["VmHWM"].split()[0])
    except OSError:
        return None


def run():
    with tempfile.TemporaryDirectory(prefix="bg-bench-") as td:
        db = os.path.join(td, "bench.db")
        env = dict(os.environ, BLOODGAUGE_ADMIN_TOKEN=TOKEN)
        srv = subprocess.Popen(
            [a.bin, "serve", "--host", "127.0.0.1", "--port", str(a.port), "--db", db],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                try:
                    get("/health")
                    break
                except OSError:
                    time.sleep(0.05)
            idle = rss_kb(srv.pid)
            key = json.loads(get("/api/v1/project"))["public_key"]
            now = time.time()
            bodies = []
            for start in range(0, a.events, a.batch):
                batch = [
                    {
                        "event": STEPS[i % 4],
                        "distinct_id": f"user_{i % a.users}",
                        "uuid": str(uuid.uuid4()),
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - i % 86400)),
                        "properties": {"plan": "pro", "$current_url": f"https://example.com/p/{i % 20}"},
                    }
                    for i in range(start, min(start + a.batch, a.events))
                ]
                bodies.append(json.dumps({"api_key": key, "batch": batch}).encode())

            bad = []

            def send(mine):
                c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=60)
                for b in mine:
                    c.request("POST", "/batch/", body=b, headers={"Content-Type": "application/json"})
                    r = c.getresponse()
                    r.read()
                    if r.status != 200:
                        bad.append(r.status)
                c.close()

            threads = [threading.Thread(target=send, args=(bodies[n :: a.connections],)) for n in range(a.connections)]
            t0 = time.perf_counter()
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            answered = time.perf_counter() - t0
            get("/api/v1/project")  # an admin request makes the server save its queue
            saved_s = time.perf_counter() - t0
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
                saved = con.execute("SELECT count(*), count(DISTINCT event_uuid) FROM events").fetchone()
            peak = rss_kb(srv.pid)
            ok = not bad and saved == (a.events, a.events)
            mem = f", idle {idle[0] / 1024:.2f} MB, peak {peak[1] / 1024:.2f} MB" if idle and peak else ""
            print(
                f"{a.events / saved_s:,.0f} events/sec ({saved_s * 1000:,.0f} ms until saved, {answered * 1000:,.0f} ms until answered), "
                f"sent {a.events:,}, saved {saved[0]:,}, refused {len(bad)}{mem}"
            )
            return ok
        finally:
            srv.terminate()
            srv.wait(timeout=30)


print(f"{a.events:,} events, {a.batch} per batch, {a.connections} connection(s), {a.users:,} users")
results = [run() for _ in range(a.runs)]
sys.exit(0 if all(results) else 1)
