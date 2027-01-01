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


def start_server(data_dir):
    env = os.environ.copy()
    env["BLOODGAUGE_ADMIN_TOKEN"] = ADMIN_TOKEN
    env["BLOODGAUGE_MAX_BODY_BYTES"] = "65536"
    env["BLOODGAUGE_RATE_LIMIT_RPS"] = "500"
    proc = subprocess.Popen(
        [BIN, "serve", "--host", "127.0.0.1", "--port", str(PORT), "--data", data_dir],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for _ in range(60):
        try:
            st, _, _ = req("GET", "/health")
            if st == 200:
                return proc
        except Exception:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError("server failed to boot")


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
    rc = subprocess.run([BIN, "serve", "--host", "0.0.0.0", "--port", "18939", "--data", "/tmp/refuse_v2"], capture_output=True)
    assert rc.returncode != 0, "expected non-loopback bind without token to fail"

    with tempfile.TemporaryDirectory(prefix="bg-v2-e2e-") as td:
        proc = start_server(td)
        try:
            auth = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

            # 1. Idle keep-alive socket MUST NOT block another client
            ka = socket.create_connection(("127.0.0.1", PORT), timeout=3)
            ka.sendall(f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nConnection: keep-alive\r\n\r\n".encode())
            _ = ka.recv(4096)
            st, _, _ = req("GET", "/health")
            assert st == 200
            ka.close()

            # 2. Admin auth gate + no wildcard CORS on /api/v1/*
            st, _, hdrs = req("GET", "/api/v1/projects")
            assert st == 401
            assert hdrs.get("Access-Control-Allow-Origin") != "*"

            # 2b. Path traversal rejection on ?project=
            st, _, _ = req("GET", "/api/v1/events?project=../../tmp/pwn", headers=auth)
            assert st == 400, f"expected 400 for path traversal project id, got {st}"
            st, _, _ = req("GET", "/api/v1/events?project=does_not_exist", headers=auth)
            assert st == 404, f"expected 404 for unknown project id, got {st}"

            # 2c. Multi-project isolation: create second project
            st, body, _ = req("POST", "/api/v1/projects", json.dumps({
                "id": "staging",
                "name": "Staging App",
                "env": "staging",
                "token": "phc_staging_e2e_key",
            }), {**auth, "Content-Type": "application/json"})
            assert st == 200, f"create project failed: {st} {body}"

            st, body, _ = req("POST", "/capture/", json.dumps({
                "api_key": "phc_staging_e2e_key",
                "event": "staging_ping",
                "distinct_id": "stg_u1",
                "uuid": "stg-uuid-1",
            }), {"Content-Type": "application/json"})
            assert st == 200

            st, body, _ = req("GET", "/api/v1/events?project=default&limit=10", headers=auth)
            assert st == 200 and json.loads(body) == []
            st, body, _ = req("GET", "/api/v1/events?project=staging&limit=10", headers=auth)
            assert st == 200 and len(json.loads(body)) == 1

            # 2d. Scoped Personal API Key creation + enforcement (before restart)
            reader_tok = "phx_reader_e2e_token_123"
            st, body, _ = req("POST", "/api/v1/api-keys", json.dumps({
                "id": "k_reader",
                "name": "Staging Reader",
                "token": reader_tok,
                "scopes": ["events:read"],
                "projects": ["staging"],
            }), {**auth, "Content-Type": "application/json"})
            assert st == 200, f"create api key failed: {st} {body}"
            reader_auth = {"Authorization": f"Bearer {reader_tok}"}
            st, _, _ = req("GET", "/api/v1/events?project=staging&limit=5", headers=reader_auth)
            assert st == 200, f"reader key should read staging events, got {st}"
            st, _, _ = req("GET", "/api/v1/events?project=default&limit=5", headers=reader_auth)
            assert st == 401, f"reader key must NOT read default project, got {st}"
            st, _, _ = req("POST", "/api/v1/flags?project=staging", json.dumps({"flag_key": "denied", "enabled": True}), {**reader_auth, "Content-Type": "application/json"})
            assert st == 401, f"reader key must NOT write flags, got {st}"

            # 3. Browser posthog-js GET /array/<api_key>/config & config.js with CORS
            st, body, hdrs = req("GET", "/array/phc_bloodgauge_default/config")
            assert st == 200 and hdrs.get("Access-Control-Allow-Origin") == "*" and '"supportedCompression"' in body
            st, body, hdrs = req("GET", "/array/phc_bloodgauge_default/config.js")
            assert st == 200 and hdrs.get("Access-Control-Allow-Origin") == "*" and "_POSTHOG_REMOTE_CONFIG" in body
            st, _, hdrs = req("GET", "/array/phc_INVALID_KEY/config")
            assert st == 401 and hdrs.get("Access-Control-Allow-Origin") == "*"

            # 4. Capture V1 POST /i/v1/analytics/events with Authorization: Bearer
            v1_payload = gzip.compress(json.dumps({
                "batch": [
                    {"event": "v1_bearer_ev", "distinct_id": "v1_u", "uuid": "e2e-v1-bearer-1", "properties": {"src": "sdk"}}
                ]
            }).encode())
            st, body, _ = req("POST", "/i/v1/analytics/events", v1_payload, {
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Authorization": "Bearer phc_bloodgauge_default",
            })
            assert st == 200 and '"e2e-v1-bearer-1":{"result":"ok"}' in body

            # 5. Reject invalid api_key with 401
            st, _, _ = req("POST", "/capture/", json.dumps({
                "api_key": "phc_COMPLETELY_WRONG_KEY",
                "event": "signup",
                "distinct_id": "bad",
            }), {"Content-Type": "application/json"})
            assert st == 401

            # 6. Transfer-Encoding: chunked POST /capture/
            cst, cbody = chunked_post("/capture/", json.dumps({
                "api_key": "phc_bloodgauge_default",
                "event": "signup",
                "distinct_id": "chunked_u",
                "uuid": "e2e-chunked-1",
            }).encode())
            assert cst == 200 and '"status":1' in cbody

            # 7. Raw JSON + dedup + gzip + base64 form + /batch/ + /identify + /i/v0/e/
            st, _, _ = req("POST", "/capture/", json.dumps({
                "api_key": "phc_bloodgauge_default",
                "event": "signup",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-1",
                "properties": {"plan": "pro"},
            }), {"Content-Type": "application/json"})
            assert st == 200
            st, _, _ = req("POST", "/capture/", json.dumps({
                "api_key": "phc_bloodgauge_default",
                "event": "signup",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-1",
            }), {"Content-Type": "application/json"})
            assert st == 200

            gz_body = gzip.compress(json.dumps({
                "api_key": "phc_bloodgauge_default",
                "event": "onboarding",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-2",
            }).encode())
            st, _, _ = req("POST", "/e/", gz_body, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
            assert st == 200

            gz_v0 = gzip.compress(json.dumps({
                "api_key": "phc_bloodgauge_default",
                "event": "v0_ev",
                "distinct_id": "bob",
                "uuid": "e2e-v0-1",
            }).encode())
            st, _, _ = req("POST", "/i/v0/e/", gz_v0, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
            assert st == 200

            raw_ev = json.dumps({
                "api_key": "phc_bloodgauge_default",
                "event": "activate",
                "distinct_id": "alice",
                "uuid": "e2e-uuid-3",
            }).encode()
            form = "data=" + urllib.parse.quote(base64.b64encode(raw_ev).decode())
            st, _, _ = req("POST", "/capture/", form, {"Content-Type": "application/x-www-form-urlencoded"})
            assert st == 200

            st, _, _ = req("POST", "/batch/", json.dumps({
                "api_key": "phc_bloodgauge_default",
                "batch": [
                    {"event": "upgrade", "distinct_id": "alice", "uuid": "e2e-uuid-4"},
                    {"event": "$pageview", "distinct_id": "bob", "uuid": "e2e-uuid-5"},
                ],
            }), {"Content-Type": "application/json"})
            assert st == 200

            st, _, _ = req("POST", "/identify", json.dumps({
                "api_key": "phc_bloodgauge_default",
                "distinct_id": "alice_user",
                "$anon_distinct_id": "alice",
                "$set": {"email": "alice@example.com", "plan": "pro"},
            }), {"Content-Type": "application/json"})
            assert st == 200

            # 8. Malformed (400) and Oversized (413)
            st, _, _ = req("POST", "/capture/", "{bad json", {"Content-Type": "application/json"})
            assert st == 400
            st, _, _ = req("POST", "/capture/", "x" * 70000, {"Content-Type": "application/json"})
            assert st == 413

            # 9. Feature flags: strict api_key + project-scoped stored person props
            st, _, _ = req("POST", "/api/v1/flags", json.dumps({
                "flag_key": "new_checkout",
                "enabled": True,
                "rollout_pct": 100,
                "filters_json": '[{"key":"plan","op":"equals","value":"pro"}]',
            }), {**auth, "Content-Type": "application/json"})
            assert st == 200

            st, _, _ = req("POST", "/flags/?v=2", json.dumps({"distinct_id": "alice_user"}), {"Content-Type": "application/json"})
            assert st == 401, f"expected 401 for missing api_key on /flags/, got {st}"

            st, body, _ = req("POST", "/flags/?v=2", json.dumps({
                "api_key": "phc_bloodgauge_default",
                "distinct_id": "alice_user",
            }), {"Content-Type": "application/json"})
            assert st == 200 and '"new_checkout":true' in body, f"stored-prop flag eval failed: {st} {body}"

            # Staging project must NOT leak default project's alice_user props
            st, body, _ = req("POST", "/flags/?v=2", json.dumps({
                "api_key": "phc_staging_e2e_key",
                "distinct_id": "alice_user",
            }), {"Content-Type": "application/json"})
            assert st == 200 and '"new_checkout":true' not in body, f"cross-project flag leak: {st} {body}"

            # 10. Events + GDPR tombstone DELETE /api/v1/persons/<id>
            st, body, _ = req("GET", "/api/v1/events?limit=20", headers=auth)
            evs = json.loads(body)
            assert len(evs) == 9, f"expected 9 deduped default events, got {len(evs)}"
            bob_pid = next(e["person_id"] for e in evs if e["distinct_id"] == "bob")

            st, body, _ = req("DELETE", f"/api/v1/persons/{bob_pid}", headers=auth)
            assert st == 200 and '"tombstoned":true' in body
            st, body, _ = req("GET", "/api/v1/events?limit=20", headers=auth)
            evs_after = json.loads(body)
            assert all(e["person_id"] != bob_pid for e in evs_after)

            # 11. Metrics & export
            st, body, _ = req("GET", "/metrics")
            assert st == 200 and "http_requests_total" in body
            st, body, _ = req("GET", "/api/v1/export?format=csv", headers=auth)
            assert st == 200 and "event_name" in body
            st, body, _ = req("GET", "/api/v1/export?format=ndjson", headers=auth)
            assert st == 200 and "signup" in body

            # 12. SIGTERM graceful drain
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            stderr = proc.stderr.read().decode("utf-8", errors="replace")
            assert rc == 0 and "drained" in stderr, f"SIGTERM drain failed: rc={rc} stderr={stderr}"

            # 13. Restart persistence of scoped Personal API Key & project isolation
            proc = start_server(td)
            st, _, _ = req("GET", "/api/v1/events?project=staging&limit=5", headers=reader_auth)
            assert st == 200, f"scoped key did not persist across restart: {st}"
            st, _, _ = req("GET", "/api/v1/events?project=default&limit=5", headers=reader_auth)
            assert st == 401
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=5) == 0

            print("HTTP E2E V2: ALL CHECKS PASSED")
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    main()
