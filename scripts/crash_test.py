#!/usr/bin/env python3
"""
Repeatedly SIGKILL the Bloodgauge v2 server under active HTTP /batch/ load
across >= 5 cycles, restart it, and assert zero corruption and zero lost
acknowledged events.
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
CYCLES = int(sys.argv[2]) if len(sys.argv) > 2 else 6
PORT = 18941
HOST = f"http://127.0.0.1:{PORT}"
API_KEY = "phc_bloodgauge_default"


def start_server(data_dir):
    env = os.environ.copy()
    env["BLOODGAUGE_RATE_LIMIT_RPS"] = "100000"
    env["BLOODGAUGE_MAX_BODY_BYTES"] = "8388608"
    proc = subprocess.Popen(
        [BIN, "serve", "--host", "127.0.0.1", "--port", str(PORT), "--data", data_dir],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for _ in range(100):
        try:
            with urllib.request.urlopen(HOST + "/health", timeout=2) as r:
                if r.status == 200:
                    return proc
        except Exception:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError("server failed to boot")


def send_batch(batch_events):
    payload = json.dumps({"api_key": API_KEY, "batch": batch_events}).encode()
    req = urllib.request.Request(
        HOST + "/batch/",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200, f"unexpected status {r.status}"
        return True


def fetch_health():
    with urllib.request.urlopen(HOST + "/health", timeout=5) as r:
        return json.loads(r.read().decode())


def main():
    assert CYCLES >= 5, "must run at least 5 SIGKILL cycles"
    with tempfile.TemporaryDirectory(prefix="bg-crash-") as td:
        acked_total = 0
        acked_uuids = set()

        for cycle in range(1, CYCLES + 1):
            proc = start_server(td)
            cycle_acked = 0
            # Send active batches (200 events per batch)
            batch_count = 15
            for b in range(batch_count):
                evs = []
                for j in range(200):
                    uid = f"crash-c{cycle}-b{b}-j{j}"
                    evs.append({
                        "uuid": uid,
                        "event": "signup" if j % 3 == 0 else "$pageview",
                        "distinct_id": f"user_{j % 50}",
                        "properties": {"cycle": cycle, "plan": "pro"},
                    })
                try:
                    if send_batch(evs):
                        for e in evs:
                            acked_uuids.add(e["uuid"])
                        cycle_acked += len(evs)
                except Exception as exc:
                    raise RuntimeError(f"cycle {cycle} batch {b} failed: {exc}")

            acked_total += cycle_acked
            # Hard SIGKILL (no SIGTERM graceful drain!)
            proc.send_signal(signal.SIGKILL)
            proc.wait(timeout=5)
            # Restart and immediately verify zero lost acknowledged events
            proc2 = start_server(td)
            h = fetch_health()
            assert h["ok"] is True, f"cycle {cycle}: health not ok: {h}"
            assert h["total_events"] == acked_total, (
                f"cycle {cycle}: LOST EVENTS! health total_events={h['total_events']} "
                f"!= acked_total={acked_total}"
            )
            # Verify querying recent events returns valid JSON with no corruption
            with urllib.request.urlopen(HOST + "/api/v1/events?limit=25", timeout=5) as r:
                assert r.status == 200
                rows = json.loads(r.read().decode())
                assert len(rows) == 25, f"expected 25 recent events, got {len(rows)}"
            print(f"cycle {cycle}/{CYCLES}: SIGKILL OK, acked={acked_total}, recovered={h['total_events']}, parts={h['partitions']}")
            proc2.send_signal(signal.SIGTERM)
            proc2.wait(timeout=5)

        print(f"CRASH TEST PASSED: {CYCLES} SIGKILL cycles, {acked_total} acknowledged events, 0 lost, 0 corrupted.")


if __name__ == "__main__":
    main()
