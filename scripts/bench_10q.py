#!/usr/bin/env python3
"""
Milestone 2 10-Query HogQL + 4-Step Funnel Benchmark.
Generates realistic PostHog events via `bloodgauge bench` and measures
10 standard queries + 4-step exact funnel latency and disk footprint.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
EVENTS = int(sys.argv[2]) if len(sys.argv) > 2 else 1_000_000
USERS = int(sys.argv[3]) if len(sys.argv) > 3 else 50_000

QUERIES = [
    ("Q1 total count", "SELECT count() FROM events"),
    ("Q2 uniq users", "SELECT uniq(person_id) FROM events"),
    ("Q3 events breakdown", "SELECT event, count() AS c FROM events GROUP BY event ORDER BY c DESC"),
    ("Q4 events + uniq", "SELECT event, count() AS c, uniq(person_id) AS u FROM events GROUP BY event ORDER BY c DESC"),
    ("Q5 count signup", "SELECT count() FROM events WHERE event = 'signup'"),
    ("Q6 count upgrade", "SELECT count() FROM events WHERE event = 'upgrade'"),
    ("Q7 by plan", "SELECT properties.plan, count() AS c FROM events GROUP BY properties.plan ORDER BY c DESC"),
    ("Q8 by country", "SELECT properties.country, count() AS c FROM events GROUP BY properties.country ORDER BY c DESC"),
    ("Q9 by browser", "SELECT properties.$browser, count() AS c FROM events GROUP BY properties.$browser ORDER BY c DESC"),
    ("Q10 top 5 events", "SELECT event, count() AS c FROM events GROUP BY event ORDER BY c DESC LIMIT 5"),
]


def main():
    td = tempfile.mkdtemp(prefix=f"bg-10q-{EVENTS}-")
    try:
        # Populate via bloodgauge bench (realistic 9-property v3 columnar store)
        out = subprocess.check_output(
            [BIN, "bench", "--events", str(EVENTS), "--users", str(USERS), "--data", td],
            text=True,
        ).strip()
        ingest_report = json.loads(out)

        # Start server on populated data dir so queries hit warm ProjectStore (no startup cost per query)
        import urllib.request
        port = 18952
        host = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen(
            [BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", td],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # Register 'bench' project in auth.json before starting if needed
        proc.kill()
        proc.wait()
        with open(os.path.join(td, "auth.json"), "w") as f:
            json.dump({
                "projects": [
                    {"id": "bench", "name": "Bench", "env": "prod", "token": "phc_bench_default", "created_at_ms": int(time.time() * 1000)}
                ],
                "api_keys": [],
            }, f)

        proc = subprocess.Popen(
            [BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", td],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(100):
                try:
                    with urllib.request.urlopen(host + "/health", timeout=2) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.05)

            def post_query(q_obj):
                r = urllib.request.Request(
                    host + "/api/projects/bench/query/",
                    data=json.dumps({"query": q_obj}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(r, timeout=60) as resp:
                    return json.loads(resp.read().decode())

            total_ms = 0.0
            timings = []
            for label, sql in QUERIES:
                res = post_query({"kind": "HogQLQuery", "query": sql})
                qms = float(res["query_ms"])
                total_ms += qms
                timings.append({"query": label, "ms": round(qms, 3), "path": res["fast_path"], "rows": res["row_count"]})

            funnel = post_query({
                "kind": "FunnelsQuery",
                "steps": ["signup", "onboarding", "activate", "upgrade"],
                "days": 30,
                "window_seconds": 86400,
            })

            print(json.dumps({
                "events": EVENTS,
                "users": USERS,
                "disk_mb": round(ingest_report["disk_bytes"] / (1024 * 1024), 2),
                "bytes_per_event": round(ingest_report["bytes_per_event"], 2),
                "total_10q_ms": round(total_ms, 2),
                "queries": timings,
                "funnel_4step_ms": round(float(funnel["query_ms"]), 2),
                "funnel_steps": [s["count"] for s in funnel["steps"]],
            }, indent=2))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    main()
