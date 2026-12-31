#!/usr/bin/env python3
import base64
import gzip
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
PORT = 18931
HOST = f"http://127.0.0.1:{PORT}"
ADMIN_TOKEN = "test-admin-token-42"

def req(method, path, body=None, headers=None):
    hdrs = headers.copy() if headers else {}
    data = body if isinstance(body, (bytes, bytearray)) else (body.encode() if body is not None else None)
    r = urllib.request.Request(HOST + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace"), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace"), dict(e.headers)

def chunked_post(path, payload_bytes):
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    try:
        chunk_hdr = f"{len(payload_bytes):x}\r\n".encode()
        raw = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{PORT}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
        ).encode() + chunk_hdr + payload_bytes + b"\r\n0\r\n\r\n"
        s.sendall(raw)
        resp = b""
        while True:
            d = s.recv(4096)
            if not d:
                break
            resp += d
        status_line = resp.split(b"\r\n", 1)[0].decode()
        return int(status_line.split()[1]), resp.decode("utf-8", errors="replace")
    finally:
        s.close()

def main():
    # 0. Non-loopback bind without BLOODGAUGE_ADMIN_TOKEN must refuse to start
    rc = subprocess.run([BIN, "serve", "--host", "0.0.0.0", "--port", "18939", "--db", "/tmp/refuse.db"], capture_output=True)
    assert rc.returncode != 0, "expected non-loopback bind without token to fail"

    with tempfile.TemporaryDirectory(prefix="bg-e2e-") as td:
        db = os.path.join(td, "e2e.db")
        env = os.environ.copy()
        env["BLOODGAUGE_ADMIN_TOKEN"] = ADMIN_TOKEN
        env["BLOODGAUGE_MAX_BODY_BYTES"] = "65536"
        env["BLOODGAUGE_RATE_LIMIT_RPS"] = "50"
        proc = subprocess.Popen(
            [BIN, "serve", "--host", "127.0.0.1", "--port", str(PORT), "--db", db],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            ok = False
            for _ in range(50):
                try:
                    st, _, _ = req("GET", "/health")
                    if st == 200:
                        ok = True
                        break
                except Exception:
                    time.sleep(0.05)
            assert ok, "server failed to boot"

            # Every new database gets its own project key
            st, body, _ = req("GET", "/api/v1/project", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
            assert st == 200
            key = json.loads(body)["public_key"]

            # 1. Idle keep-alive socket MUST NOT block another client
            ka = socket.create_connection(("127.0.0.1", PORT), timeout=3)
            ka.sendall(f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nConnection: keep-alive\r\n\r\n".encode())
            _ = ka.recv(4096)
            st, _, _ = req("GET", "/health")
            assert st == 200, "second client blocked by idle keep-alive socket"
            ka.close()

            # 2. Dashboard HTML (no external CDNs, no inline onclick XSS handlers)
            st, html, _ = req("GET", "/")
            assert st == 200 and "Bloodgauge" in html
            assert "https://" not in html and "http://" not in html, "dashboard must have zero external CDN fetches"
            assert "onclick=\"toggleFlag" not in html and "onclick=\"delFlag" not in html

            # 3. Admin auth gate + no wildcard CORS on /api/v1/*
            st, _, hdrs = req("GET", "/api/v1/overview?days=7")
            assert st == 401
            assert hdrs.get("Access-Control-Allow-Origin") != "*", "admin route must not emit wildcard CORS"
            auth = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
            st, body, hdrs = req("GET", "/api/v1/overview?days=7", headers=auth)
            assert st == 200 and hdrs.get("Access-Control-Allow-Origin") != "*"

            # 3b. Browser posthog-js GET /array/<api_key>/config & config.js with CORS
            st, body, hdrs = req("GET", f"/array/{key}/config")
            assert st == 200 and hdrs.get("Access-Control-Allow-Origin") == "*" and '"supportedCompression"' in body, f"array config failed: {st} {hdrs} {body}"
            st, body, hdrs = req("GET", f"/array/{key}/config.js")
            assert st == 200 and hdrs.get("Access-Control-Allow-Origin") == "*" and "_POSTHOG_REMOTE_CONFIG" in body, f"array config.js failed: {st} {hdrs} {body}"
            st, _, hdrs = req("GET", "/array/phc_INVALID_KEY/config")
            assert st == 401 and hdrs.get("Access-Control-Allow-Origin") == "*", f"expected 401 + CORS for bad array config key, got {st} {hdrs}"

            # 3c. Capture V1 POST /i/v1/analytics/events with Authorization: Bearer <api_key> and NO body api_key
            v1_payload = gzip.compress(json.dumps({
                "batch": [
                    {"event": "v1_bearer_ev", "distinct_id": "v1_u", "uuid": "e2e-v1-bearer-1", "properties": {"src": "sdk"}}
                ]
            }).encode())
            st, body, _ = req("POST", "/i/v1/analytics/events", v1_payload, {
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Authorization": f"Bearer {key}",
            })
            assert st == 200 and '"e2e-v1-bearer-1":{"result":"ok"}' in body, f"Capture V1 Bearer failed: {st} {body}"
            st, _, _ = req("POST", "/i/v1/analytics/events", v1_payload, {
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Authorization": "Bearer phc_WRONG_BEARER",
            })
            assert st == 401, f"expected 401 for bad Capture V1 Bearer, got {st}"

            # 4. Reject invalid/missing api_key with 401
            st, _, _ = req("POST", "/capture/", json.dumps({
                "api_key": "phc_COMPLETELY_WRONG_KEY",
                "event": "signup",
                "distinct_id": "bad",
            }), {"Content-Type": "application/json"})
            assert st == 401, f"expected 401 for bad api_key, got {st}"

            # 5. Transfer-Encoding: chunked POST /capture/
            cst, cbody = chunked_post("/capture/", json.dumps({
                "api_key": key,
                "event": "signup",
                "distinct_id": "chunked_u",
                "uuid": "e2e-chunked-1",
            }).encode())
            assert cst == 200 and '"status":1' in cbody, f"chunked POST failed: {cst} {cbody}"

            # 6. Raw JSON + dedup + gzip + base64 form + /batch/ + /identify
            st, _, _ = req("POST", "/capture/", json.dumps({
                "api_key": key,
                "event": "signup",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-1",
                "properties": {"plan": "pro"},
            }), {"Content-Type": "application/json"})
            assert st == 200
            st, _, _ = req("POST", "/capture/", json.dumps({
                "api_key": key,
                "event": "signup",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-1",
            }), {"Content-Type": "application/json"})
            assert st == 200

            gz_body = gzip.compress(json.dumps({
                "api_key": key,
                "event": "onboarding",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-2",
            }).encode())
            st, _, _ = req("POST", "/e/", gz_body, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
            assert st == 200

            raw_ev = json.dumps({
                "api_key": key,
                "event": "activate",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-3",
            }).encode()
            form = "data=" + urllib.parse.quote(base64.b64encode(raw_ev).decode())
            st, _, _ = req("POST", "/capture/", form, {"Content-Type": "application/x-www-form-urlencoded"})
            assert st == 200

            st, _, _ = req("POST", "/batch/", json.dumps({
                "api_key": key,
                "batch": [
                    {"event": "upgrade", "distinct_id": "alice", "uuid": "e2e-uuid-4"},
                    {"event": "$pageview", "distinct_id": "bob", "uuid": "e2e-uuid-5"},
                ],
            }), {"Content-Type": "application/json"})
            assert st == 200

            st, _, _ = req("POST", "/identify", json.dumps({
                "api_key": key,
                "distinct_id": "alice_user",
                "$anon_distinct_id": "alice",
                "$set": {"email": "alice@example.com", "plan": "pro"},
            }), {"Content-Type": "application/json"})
            assert st == 200

            # 7. Malformed (400) and Oversized (413)
            st, _, _ = req("POST", "/capture/", "{bad json", {"Content-Type": "application/json"})
            assert st == 400
            st, _, _ = req("POST", "/capture/", "x" * 70000, {"Content-Type": "application/json"})
            assert st == 413

            # 8. Feature flag validation (reject bad key with ') + stored person properties on /flags/?v=2
            st, _, _ = req("POST", "/api/v1/flags", json.dumps({
                "flag_key": "evil'alert(1)",
                "enabled": True,
                "rollout_pct": 100,
            }), {**auth, "Content-Type": "application/json"})
            assert st == 400, f"expected 400 for invalid flag_key, got {st}"

            st, _, _ = req("POST", "/api/v1/flags", json.dumps({
                "flag_key": "new_checkout",
                "enabled": True,
                "rollout_pct": 100,
                "filters_json": '[{"key":"plan","op":"equals","value":"pro"}]',
            }), {**auth, "Content-Type": "application/json"})
            assert st == 200

            # Evaluate WITHOUT repeating person_properties (must read stored person props)
            st, body, _ = req("POST", "/flags/?v=2", json.dumps({
                "distinct_id": "alice_user",
            }), {"Content-Type": "application/json"})
            assert st == 200 and '"new_checkout":true' in body, f"stored-prop flag eval failed: {st} {body}"

            st, body, _ = req("POST", "/decide/?v=3", json.dumps({
                "distinct_id": "bob",
                "person_properties": {"plan": "free"},
            }), {"Content-Type": "application/json"})
            assert st == 200 and '"new_checkout":false' in body

            # 9. Funnel + breakdown + events + metrics + SSE after_id dedup + export
            st, body, _ = req("POST", "/api/v1/funnel", json.dumps({
                "steps": ["signup", "onboarding"],
                "days": 7,
                "window_hours": 24,
            }), {**auth, "Content-Type": "application/json"})
            assert st == 200
            fn = json.loads(body)
            assert fn["steps"][0]["count"] == 2 and fn["steps"][1]["count"] == 1, f"unexpected funnel: {fn}"

            st, body, _ = req("GET", "/api/v1/breakdown?prop=plan&days=7", headers=auth)
            assert st == 200

            st, body, _ = req("GET", "/api/v1/events?limit=20", headers=auth)
            evs = json.loads(body)
            assert len(evs) == 8, f"expected 8 deduped events, got {len(evs)}"
            max_id = max(e["id"] for e in evs)

            st, body, _ = req("GET", f"/api/v1/stream?after_id={max_id}", headers=auth)
            assert st == 200 and "data:" not in body, f"SSE after_id should not duplicate existing rows: {body}"

            st, body, _ = req("GET", "/metrics")
            assert st == 200 and "bloodgauge_http_requests_total" in body
            st, body, _ = req("GET", "/api/v1/export?format=csv", headers=auth)
            assert st == 200 and "event_name" in body
            st, body, _ = req("GET", "/api/v1/export?format=ndjson", headers=auth)
            assert st == 200 and "signup" in body

            # 10. SIGTERM graceful drain
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            stderr = proc.stderr.read().decode("utf-8", errors="replace")
            assert rc == 0 and "drained" in stderr, f"SIGTERM drain failed: rc={rc} stderr={stderr}"

            print("HTTP E2E: ALL CHECKS PASSED")
        finally:
            if proc.poll() is None:
                proc.kill()

if __name__ == "__main__":
    main()
