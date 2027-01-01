#!/usr/bin/env python3
"""M3 Gate: >= 2,000 mutated/malformed requests across M3 + capture endpoints (0 crashes, 0 500s, 0 unexpected 200s)."""
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build/bloodgauge")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def send_raw(url: str, method: str, payload: bytes, headers: dict) -> int:
    r = urllib.request.Request(url, data=payload if method != "GET" else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            resp.read()
            return resp.status
    except urllib.error.HTTPError as e:
        e.read()
        return e.code


def main():
    tmp = tempfile.mkdtemp(prefix="bg_fuzz_m3_")
    port = free_port()
    admin = "admin-fuzz-secret"
    proc = subprocess.Popen(
        [BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", tmp, "--admin-token", admin, "--rate-limit", "100000"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1)
                break
            except Exception:
                time.sleep(0.05)

        ah = {"Authorization": f"Bearer {admin}", "Content-Type": "application/json"}
        pub = {"Content-Type": "application/json"}
        endpoints = [
            ("/capture/", "POST", pub),
            ("/batch/", "POST", pub),
            ("/s/", "POST", pub),
            ("/flags/?v=2", "POST", pub),
            ("/api/projects/default/feature_flags/", "POST", ah),
            ("/api/projects/default/experiments/", "POST", ah),
            ("/api/projects/default/surveys/", "POST", ah),
            ("/api/projects/default/error_tracking/symbol_sets/upload", "POST", ah),
            ("/api/projects/default/error_tracking/symbol_sets/bulk_check_upload", "POST", ah),
            ("/api/projects/default/ai/pricing/", "POST", ah),
        ]
        bad_payloads = [
            b"",
            b"{",
            b"[]",
            b"null",
            b"\xff\xfe\xfd\x00",
            b'{"key":"f1","unknown_field":123}',
            b'{"key":"f_badbool","active":"maybe"}',
            b'{"key":"f_trunc"',
            b'{"id":"s_trunc"',
            b'{"key":"../evil","active":true}',
            b'{"key":".leading","active":true}',
            b'{"key":"f1","rollout_percentage":999}',
            b'{"id":"e1","metric_type":"bogus","goal_event":"x"}',
            b'{"id":"s1","survey_type":"invalid","rollout_percentage":-5}',
            b'{"chunk_id":"../escape","sourcemap":{"version":3,"mappings":"@@@@"}}',
            b'{"chunk_id":"ok","sourcemap":{"version":2,"mappings":"AAAA"}}',
            b'{"model":"","input_per_mtok":-1,"output_per_mtok":0}',
            b'{"api_key":"phc_wrong","event":"x","distinct_id":"d"}',
            b'{"api_key":"phc_bloodgauge_default","properties":{"a":' + b"[" * 40 + b"}}",
        ]
        rng = random.Random(1337)
        total = 2100
        status_counts = {}
        server_errors = 0
        unexpected_200 = 0
        for i in range(total):
            path, method, hdrs = rng.choice(endpoints)
            if i < len(bad_payloads) * len(endpoints):
                payload = bad_payloads[i % len(bad_payloads)]
            else:
                base_p = rng.choice(bad_payloads)
                if rng.random() < 0.35:
                    b = bytearray(base_p)
                    if b:
                        idx = rng.randrange(len(b))
                        b[idx] = rng.randrange(256)
                    payload = bytes(b)
                else:
                    payload = base_p
            code = send_raw(f"{base}{path}", method, payload, hdrs)
            status_counts[code] = status_counts.get(code, 0) + 1
            if code >= 500:
                server_errors += 1
                print(f"5XX! {path} code={code} payload={payload[:80]!r}")
            if code == 200:
                unexpected_200 += 1
                if unexpected_200 <= 5:
                    print(f"UNEXPECTED_200! {path} payload={payload[:80]!r}")

        health_code = send_raw(f"{base}/health", "GET", b"", {})
        assert health_code == 200, f"server unhealthy after fuzz: {health_code}"
        assert server_errors == 0, f"got {server_errors} 5xx responses!"
        assert unexpected_200 == 0, f"got {unexpected_200} unexpected 200 responses on malformed inputs!"
        print(f"PASS test_fuzz_m3: {total} requests, 0 crashes, 0 5xx, 0 unexpected 200s, statuses={status_counts}")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
