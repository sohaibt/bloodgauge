#!/usr/bin/env python3
"""M4 Gate: Webhook alerts (delivery + cooldown + SSRF), live SSE /stream, Postgres PGv3 sync + checkpoint, and demo 300k."""
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build/bloodgauge")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(url: str, method: str = "GET", body=None, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


def start_webhook_server():
    received = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(ln).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, fmt, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1], received


def start_pg_mock():
    """Minimal real PostgreSQL v3 wire-protocol server (trust auth + Query/CommandComplete/ReadyForQuery)."""
    queries = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        srv.settimeout(0.5)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            try:
                # StartupMessage: 4B len + 4B proto + params
                hdr = conn.recv(4)
                if len(hdr) < 4:
                    conn.close(); continue
                slen = struct.unpack("!I", hdr)[0]
                _ = conn.recv(slen - 4)
                # AuthenticationOk ('R', len=8, code=0) + ReadyForQuery ('Z', len=5, 'I')
                conn.sendall(b"R" + struct.pack("!II", 8, 0) + b"Z" + struct.pack("!I", 5) + b"I")
                while True:
                    mhdr = conn.recv(5)
                    if len(mhdr) < 5:
                        break
                    mtype = mhdr[0:1]
                    mlen = struct.unpack("!I", mhdr[1:5])[0]
                    payload = b""
                    while len(payload) < mlen - 4:
                        chunk = conn.recv(mlen - 4 - len(payload))
                        if not chunk:
                            break
                        payload += chunk
                    if mtype == b"X":
                        break
                    if mtype == b"Q":
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                        queries.append(sql)
                        tag = b"INSERT 0 1\x00" if sql.startswith("INSERT") else b"CREATE TABLE\x00"
                        conn.sendall(b"C" + struct.pack("!I", 4 + len(tag)) + tag + b"Z" + struct.pack("!I", 5) + b"I")
            finally:
                conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return stop, srv, port, queries


def main():
    wh_srv, wh_port, wh_hits = start_webhook_server()
    pg_stop, pg_srv, pg_port, pg_queries = start_pg_mock()
    tmp = tempfile.mkdtemp(prefix="bg_m4_plat_")
    port = free_port()
    admin = "m4-admin-secret"
    phc = "phc_bloodgauge_default"
    ah = {"Authorization": f"Bearer {admin}"}
    pg_url = f"postgres://bg:super_secret_pw@127.0.0.1:{pg_port}/analytics"
    proc = subprocess.Popen(
        [
            BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", tmp,
            "--admin-token", admin, "--rate-limit", "100000",
            "--allow-local-webhooks", "--postgres-url", pg_url,
        ],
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

        # 1. SSRF blocks cloud metadata + @ userinfo even with --allow-local-webhooks
        for bad_url in [
            "http://169.254.169.254/latest/meta-data/",
            "http://evil@169.254.169.254/latest/meta-data/",
        ]:
            st, _ = req(f"{base}/api/projects/default/alerts/", "POST", {
                "id": "ssrf1", "rule_type": "event_threshold",
                "webhook_url": bad_url, "threshold": 1,
            }, ah)
            assert st == 400, f"expected 400 SSRF block for {bad_url}, got {st}"

        # 2. Webhook alert fires once, cooldown suppresses second immediate eval
        st, _ = req(f"{base}/api/projects/default/alerts/", "POST", {
            "id": "a1", "name": "Signup Spike", "rule_type": "event_threshold",
            "event_name": "signup", "webhook_url": f"http://127.0.0.1:{wh_port}/hook",
            "threshold": 2, "cooldown_seconds": 600,
        }, ah)
        assert st == 200
        st, _ = req(f"{base}/batch/", "POST", {"api_key": phc, "batch": [
            {"event": "signup", "distinct_id": "u1"},
            {"event": "signup", "distinct_id": "u2"},
        ]})
        assert st == 200
        st, r1 = req(f"{base}/api/projects/default/alerts/evaluate", "POST", {}, ah)
        assert st == 200 and len(json.loads(r1)) == 1 and len(wh_hits) == 1
        st, r2 = req(f"{base}/api/projects/default/alerts/evaluate", "POST", {}, ah)
        assert st == 200 and len(json.loads(r2)) == 0 and len(wh_hits) == 1, "cooldown failed!"

        # 3. Live SSE /stream
        st, sse = req(f"{base}/api/projects/default/stream", "GET", headers=ah)
        assert st == 200 and "event: metric" in sse and "signup" in sse

        # 4. Postgres PGv3 non-blocking catch-up sync + password strictly redacted in status
        st, sync_res = req(f"{base}/api/projects/default/postgres/sync", "POST", {}, ah)
        assert st == 200 and json.loads(sync_res)["ok"] is True
        assert any("CREATE TABLE IF NOT EXISTS bloodgauge_events" in q for q in pg_queries)
        assert sum(1 for q in pg_queries if q.startswith("INSERT INTO bloodgauge_events")) >= 2
        st, pg_st_raw = req(f"{base}/api/projects/default/postgres/status", "GET", headers=ah)
        assert st == 200 and "super_secret_pw" not in pg_st_raw
        pg_st = json.loads(pg_st_raw)
        assert pg_st["enabled"] is True and pg_st["total_rows_synced"] >= 2

        # 5. Demo mode seeds 300k events cleanly
        demo_dir = tempfile.mkdtemp(prefix="bg_demo_")
        try:
            t0 = time.monotonic()
            d_res = subprocess.run([BIN, "demo", "--data", demo_dir, "--events", "300000", "--no-serve"], text=True, capture_output=True, timeout=30)
            elapsed = time.monotonic() - t0
            assert d_res.returncode == 0, f"demo failed: {d_res.stderr}"
            ask_res = subprocess.run(
                [BIN, "ask", "SELECT count() FROM events", "--data", demo_dir, "--project", "default", "--format", "json"],
                text=True, capture_output=True, timeout=15,
            )
            assert ask_res.returncode == 0, f"ask on demo default failed: {ask_res.stderr}"
            ask_json = json.loads(ask_res.stdout)
            demo_count = int(ask_json["results"][0][0])
            assert demo_count == 300000, f"expected 300000 events in default after demo, got {demo_count}"
            demo_port = free_port()
            d_srv = subprocess.Popen(
                [BIN, "serve", "--host", "127.0.0.1", "--port", str(demo_port), "--data", demo_dir, "--rate-limit", "100000"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                dbase = f"http://127.0.0.1:{demo_port}"
                for _ in range(50):
                    try:
                        urllib.request.urlopen(f"{dbase}/health", timeout=1)
                        break
                    except Exception:
                        time.sleep(0.05)
                st_fl, fl_raw = req(f"{dbase}/api/projects/default/feature_flags/", "GET")
                assert st_fl == 200 and len(json.loads(fl_raw)) >= 1, f"expected sample flag in default demo: {st_fl} {fl_raw}"
                st_ai, ai_raw = req(f"{dbase}/api/projects/default/ai/overview", "GET")
                ai_ov = json.loads(ai_raw)
                assert st_ai == 200 and ai_ov.get("generations", 0) > 0 and ai_ov.get("total_cost_usd", 0) > 0, f"expected AI overview data in demo: {st_ai} {ai_raw}"
            finally:
                d_srv.terminate()
                d_srv.wait(timeout=5)
            print(f"DEMO 300k: seeded in {elapsed:.2f}s into default (count={demo_count}, flags>=1, ai_gens={ai_ov['generations']})")
        finally:
            shutil.rmtree(demo_dir, ignore_errors=True)

        print("PASS test_m4_platform: webhook alerts+cooldown+SSRF, SSE /stream, Postgres PGv3 sync+redaction, demo 300k")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        wh_srv.shutdown()
        pg_stop.set()
        pg_srv.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
