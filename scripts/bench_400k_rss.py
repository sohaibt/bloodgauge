#!/usr/bin/env python3
"""
Milestone 2 High-Cardinality Memory Stress Test.
Generates high-cardinality user dataset (configurable users/events, default
400,000 unique users / 5,000,000 events) and measures peak RSS while running
Funnel + Retention queries.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
EVENTS = int(sys.argv[2]) if len(sys.argv) > 2 else 5_000_000
USERS = int(sys.argv[3]) if len(sys.argv) > 3 else 400_000


def get_rss_kb(pid):
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        return int(out) if out else 0
    except Exception:
        return 0


def main():
    td = tempfile.mkdtemp(prefix="bg-400k-")
    try:
        print(f"Generating {EVENTS} events / {USERS} users into {td}...", flush=True)
        out = subprocess.check_output(
            [BIN, "bench", "--events", str(EVENTS), "--users", str(USERS), "--data", td],
            text=True,
        ).strip()
        ingest = json.loads(out)
        with open(os.path.join(td, "auth.json"), "w") as f:
            json.dump({
                "projects": [
                    {"id": "bench", "name": "Bench", "env": "prod", "token": "phc_bench_default", "created_at_ms": int(time.time() * 1000)}
                ],
                "api_keys": [],
            }, f)

        port = 18953
        host = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen(
            [BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", td],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        peak_kb = 0
        stop_ev = threading.Event()

        def mon():
            nonlocal peak_kb
            while not stop_ev.is_set():
                r = get_rss_kb(proc.pid)
                if r > peak_kb:
                    peak_kb = r
                time.sleep(0.05)

        t = threading.Thread(target=mon, daemon=True)
        t.start()
        try:
            for _ in range(200):
                try:
                    with urllib.request.urlopen(host + "/health", timeout=2) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.05)

            idle_mb = get_rss_kb(proc.pid) / 1024.0

            def post_query(q_obj):
                r = urllib.request.Request(
                    host + "/api/projects/bench/query/",
                    data=json.dumps({"query": q_obj}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(r, timeout=120) as resp:
                    return json.loads(resp.read().decode())

            fn = post_query({
                "kind": "FunnelsQuery",
                "steps": ["signup", "onboarding", "activate", "upgrade"],
                "days": 30,
                "window_seconds": 86400,
            })
            ret = post_query({
                "kind": "RetentionQuery",
                "start_event": "signup",
                "return_event": "activate",
                "periods": 7,
                "unit": "day",
            })
            stop_ev.set()
            t.join(timeout=1)

            print(json.dumps({
                "events": EVENTS,
                "users": USERS,
                "disk_mb": round(ingest["disk_bytes"] / (1024 * 1024), 2),
                "idle_rss_mb": round(idle_mb, 2),
                "peak_rss_mb": round(peak_kb / 1024.0, 2),
                "funnel_ms": round(float(fn["query_ms"]), 2),
                "retention_ms": round(float(ret["query_ms"]), 2),
            }, indent=2))
        finally:
            stop_ev.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    main()
