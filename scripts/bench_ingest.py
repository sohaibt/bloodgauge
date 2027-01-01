#!/usr/bin/env python3
"""
Live HTTP /batch/ flood benchmark for Bloodgauge v2 Milestone 1.
Emits realistic PostHog-shaped properties ($current_url, $pathname, $referrer,
$browser, $os, $device_type, $session_id, plan, country).
"""
import gzip
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
TOTAL_EVENTS = int(sys.argv[2]) if len(sys.argv) > 2 else 1_000_000
BATCH_SIZE = 1000
WORKERS = 8
PORT = 18942
API_KEY = "phc_bloodgauge_default"


def get_rss_kb(pid):
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        return int(out) if out else 0
    except Exception:
        return 0


def dir_bytes(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            if os.path.exists(fp):
                total += os.path.getsize(fp)
    return total


def build_batch_payload(worker_id, batch_idx):
    evs = []
    base = worker_id * 10_000_000 + batch_idx * BATCH_SIZE
    names = ("signup", "onboarding", "activate", "upgrade", "$pageview")
    plans = ("free", "pro", "enterprise")
    countries = ("US", "DE", "GB", "CA", "JP")
    browsers = ("Chrome", "Safari", "Firefox", "Arc")
    oses = ("macOS", "iOS", "Windows", "Linux")
    devices = ("Desktop", "Mobile", "Tablet")
    paths = ("/", "/pricing", "/docs", "/dashboard", "/settings")
    refs = ("https://google.com", "https://github.com", "https://news.ycombinator.com", "")
    for i in range(BATCH_SIZE):
        n = base + i
        uid = n % 50000
        p = paths[n % 5]
        evs.append({
            "uuid": f"b{n}",
            "event": names[n % 5],
            "distinct_id": f"u{uid}",
            "properties": {
                "$current_url": f"https://app.example.com{p}",
                "$pathname": p,
                "$referrer": refs[n % 4],
                "$browser": browsers[n % 4],
                "$os": oses[n % 4],
                "$device_type": devices[n % 3],
                "$session_id": f"s_{uid}_{(n // 10) % 4}",
                "plan": plans[n % 3],
                "country": countries[n % 5],
            },
        })
    return json.dumps({"api_key": API_KEY, "batch": evs}).encode()


def main():
    bin_bytes = os.path.getsize(BIN)
    with open(BIN, "rb") as f:
        gz_bytes = len(gzip.compress(f.read(), compresslevel=9))

    with tempfile.TemporaryDirectory(prefix="bg-bench-http-") as td:
        env = os.environ.copy()
        env["BLOODGAUGE_RATE_LIMIT_RPS"] = "10000000"
        env["BLOODGAUGE_MAX_BODY_BYTES"] = "8388608"
        proc = subprocess.Popen(
            [BIN, "serve", "--host", "127.0.0.1", "--port", str(PORT), "--data", td],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(100):
                try:
                    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=2)
                    c.request("GET", "/health")
                    r = c.getresponse()
                    r.read()
                    c.close()
                    if r.status == 200:
                        break
                except Exception:
                    time.sleep(0.05)

            time.sleep(0.2)
            idle_rss_mb = get_rss_kb(proc.pid) / 1024.0
            peak_rss_kb = get_rss_kb(proc.pid)

            total_batches = TOTAL_EVENTS // BATCH_SIZE
            per_worker = total_batches // WORKERS
            errors = []
            stop_mon = threading.Event()

            def monitor_rss():
                nonlocal peak_rss_kb
                while not stop_mon.is_set():
                    rss = get_rss_kb(proc.pid)
                    if rss > peak_rss_kb:
                        peak_rss_kb = rss
                    time.sleep(0.1)

            mon = threading.Thread(target=monitor_rss, daemon=True)
            mon.start()

            worker_payloads = [
                [build_batch_payload(w, b) for b in range(per_worker)]
                for w in range(WORKERS)
            ]

            t0 = time.perf_counter()

            def worker(wid):
                conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
                try:
                    for body in worker_payloads[wid]:
                        conn.request(
                            "POST",
                            "/batch/",
                            body=body,
                            headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                        )
                        resp = conn.getresponse()
                        resp.read()
                        if resp.status != 200:
                            errors.append(resp.status)
                            break
                except Exception as exc:
                    errors.append(str(exc))
                finally:
                    conn.close()

            threads = [threading.Thread(target=worker, args=(w,)) for w in range(WORKERS)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
            c.request("GET", "/health")
            r = c.getresponse()
            health = json.loads(r.read().decode())
            c.close()
            elapsed = time.perf_counter() - t0
            stop_mon.set()
            mon.join(timeout=1)

            sent_events = WORKERS * per_worker * BATCH_SIZE
            eps = sent_events / elapsed if elapsed > 0 else 0

            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=15)
            disk_mb = dir_bytes(td) / (1024.0 * 1024.0)

            print(json.dumps({
                "binary_mb": round(bin_bytes / (1024.0 * 1024.0), 3),
                "binary_gzip_mb": round(gz_bytes / (1024.0 * 1024.0), 3),
                "idle_rss_mb": round(idle_rss_mb, 2),
                "peak_rss_mb": round(peak_rss_kb / 1024.0, 2),
                "events_sent": sent_events,
                "events_queryable": health.get("total_events", 0),
                "partitions": health.get("partitions", 0),
                "elapsed_s": round(elapsed, 3),
                "ingest_eps": round(eps, 1),
                "disk_mb": round(disk_mb, 2),
                "errors": errors,
            }, indent=2))
            assert not errors, f"HTTP errors during flood: {errors[:5]}"
            assert health.get("total_events", 0) == sent_events, (
                f"mismatch: queryable={health.get('total_events')} != sent={sent_events}"
            )
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    main()
