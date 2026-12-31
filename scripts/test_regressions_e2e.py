#!/usr/bin/env python3
"""End-to-end checks for four bugs that stopped or exposed a running server.

Each check starts its own server, so one failure does not hide the others."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
TOKEN = "test-admin-token-42"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, token=TOKEN, args=(), db=None):
        self.port, self.token = free_port(), token
        self.dir = tempfile.TemporaryDirectory(prefix="bg-regress-")
        self.db = db or os.path.join(self.dir.name, "t.db")
        env = {k: v for k, v in os.environ.items() if not k.startswith("BLOODGAUGE_")}
        if token:
            env["BLOODGAUGE_ADMIN_TOKEN"] = token
        self.log_path = os.path.join(self.dir.name, "log")
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen(
                [BIN, "serve", "--host", "127.0.0.1", "--port", str(self.port), "--db", self.db, *args],
                env=env, stdout=log, stderr=log)
        self.up = False
        for _ in range(100):
            if self.proc.poll() is not None:
                break
            try:
                self.up = self.req("GET", "/health")[0] == 200
                break
            except OSError:
                time.sleep(0.05)
        self.key = self.req("GET", "/api/v1/project")[1]["public_key"] if self.up else ""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.dir.cleanup()

    def req(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token and path.startswith("/api/") else {}
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def raw(self, data):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            s.sendall(data)
            try:
                return s.recv(4096)
            except OSError:
                return b""

    def log(self):
        with open(self.log_path) as f:
            return f.read()

    def saved(self):
        with sqlite3.connect(self.db) as c:
            return c.execute("SELECT COUNT(*) FROM events").fetchone()[0]


def mcp_set_flag(db, **arguments):
    p = subprocess.Popen([BIN, "mcp", "--db", db, "--allow-write"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def rpc(i, method, params):
        p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n").encode())
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    try:
        rpc(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "e2e", "version": "1"}})
        p.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        r = rpc(2, "tools/call", {"name": "set_flag", "arguments": arguments})
        assert not r["result"].get("isError"), r
        return json.loads(r["result"]["content"][0]["text"])
    finally:
        p.terminate()
        p.wait(timeout=5)


def check_strange_header():
    """A non-ASCII letter on byte 7 of Authorization used to stop the whole server."""
    with Server() as s:
        for head in ("Bearer\u00fc1234", "Bear\u20ac1234"):
            out = s.raw(f"GET /api/v1/overview HTTP/1.1\r\nHost: x\r\nAuthorization: {head}\r\n\r\n".encode())
            assert b" 401 " in out, f"expected 401, got {out[:80]!r}"
            body = b'{"event":"a","distinct_id":"b"}'
            out = s.raw(f"POST /i/v1/analytics/events HTTP/1.1\r\nHost: x\r\nAuthorization: {head}\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            assert b" 401 " in out, f"expected 401, got {out[:80]!r}"
        assert s.proc.poll() is None, "server stopped"


def check_bad_event_key():
    """One event with a wrong key inside a good batch used to block all saving."""
    with Server() as s:
        code, _ = s.req("POST", "/batch/", {"api_key": s.key, "batch": [
            {"event": "x", "distinct_id": "a"}, {"event": "y", "distinct_id": "b", "api_key": "wrong"}]})
        assert code == 401, f"expected 401 for a wrong key inside a batch, got {code}"
        for i in range(5):
            assert s.req("POST", "/capture/", {"api_key": s.key, "event": "ok", "distinct_id": f"u{i}"})[0] == 200
        code, _ = s.req("POST", "/batch/", {"api_key": s.key, "batch": [
            {"event": "ok", "distinct_id": "a", "api_key": s.key}, {"event": "ok", "distinct_id": "b"}]})
        assert code == 200, "an event that repeats the right key must be accepted"
        time.sleep(1)
        assert s.saved() == 7, f"expected 7 saved events, got {s.saved()}"


def check_admin_password():
    """Loopback without a password used to start, although a proxy makes it public."""
    with Server(token=None) as s:
        assert not s.up and s.proc.returncode == 1, "server started without BLOODGAUGE_ADMIN_TOKEN"
        assert "--no-auth" in s.log(), s.log()
    with Server(token=None, args=("--no-auth",)) as s:
        assert s.up and "warning: --no-auth" in s.log(), s.log()
    with Server(args=("--no-auth",)) as s:
        s.token = None
        assert s.req("GET", "/api/v1/overview")[0] == 401, "--no-auth must not switch off a password that is set"


def check_project_key():
    """Every install used to share one public project key."""
    with Server() as a, Server() as b:
        assert a.key != b.key, "two new databases have the same project key"
        assert a.req("POST", "/capture/", {"api_key": "phc_bloodgauge_default", "event": "e", "distinct_id": "d"})[0] == 401
    with tempfile.TemporaryDirectory(prefix="bg-old-") as d:
        db = os.path.join(d, "old.db")
        with Server(db=db):
            pass
        with sqlite3.connect(db) as c:
            c.execute("UPDATE projects SET public_key = 'phc_bloodgauge_default'")
        c.close()
        with Server(db=db) as s:
            assert s.key == "phc_bloodgauge_default", "an old database must keep its key"
            assert "old shared project key" in s.log(), s.log()


def check_flag_updates():
    """Turning a flag on used to reset it to 100%, and MCP changes never reached the live server."""
    filters = '[{"key":"plan","op":"equals","value":"pro"}]'
    with Server() as s:
        for key in ("web", "ai"):
            s.req("POST", "/api/v1/flags", {"flag_key": key, "enabled": False, "rollout_pct": 10,
                                            "filters_json": filters, "payload_json": '{"v":1}'})
        for f in (s.req("POST", "/api/v1/flags", {"flag_key": "web", "enabled": True})[1],
                  mcp_set_flag(s.db, key="ai", enabled=True)):
            got = (f["enabled"], f["rollout_pct"], f["filters_json"], f["payload_json"])
            assert got == (True, 10, filters, '{"v":1}'), f"flag was reset: {f}"
        live = lambda: s.req("POST", "/flags/?v=2", {"distinct_id": "u"})[1]["featureFlags"].get("live")
        s.req("POST", "/api/v1/flags", {"flag_key": "live", "enabled": True})
        assert live() is True
        mcp_set_flag(s.db, key="live", enabled=False)
        time.sleep(1.5)
        assert live() is False, "the live server still serves a flag that MCP turned off"


def main():
    failed = 0
    for check in (check_strange_header, check_bad_event_key, check_admin_password, check_project_key, check_flag_updates):
        try:
            check()
            print(f"ok    {check.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL  {check.__name__}: {type(e).__name__}: {e}")
    print("REGRESSION E2E: ALL CHECKS PASSED" if not failed else f"REGRESSION E2E: {failed} FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
