#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import tempfile

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"

def rpc(proc, msg_id, method, params=None):
    payload = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        payload["params"] = params
    proc.stdin.write((json.dumps(payload) + "\n").encode())
    proc.stdin.flush()
    line = proc.stdout.readline().decode("utf-8", errors="replace")
    assert line, f"EOF waiting for response to {method}"
    return json.loads(line)

def run_mode(db, allow_write):
    args = [BIN, "mcp", "--db", db]
    if allow_write:
        args.append("--allow-write")
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        init = rpc(proc, 1, "initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "e2e", "version": "1.0"},
        })
        assert "result" in init, f"init failed: {init}"
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode())
        proc.stdin.flush()

        tools = rpc(proc, 2, "tools/list")
        names = [t["name"] for t in tools["result"]["tools"]]
        expected = {"get_overview", "run_funnel", "get_retention", "query_events", "list_flags", "set_flag"}
        assert set(names) == expected, f"unexpected tools: {names}"

        for idx, (tool, params) in enumerate([
            ("get_overview", {"days": 7}),
            ("run_funnel", {"steps": ["signup", "activate"], "days": 14, "window_hours": 24}),
            ("get_retention", {"start_event": "signup", "return_event": "activate", "weeks": 4}),
            ("query_events", {"limit": 10}),
            ("list_flags", {}),
        ], start=3):
            r = rpc(proc, idx, "tools/call", {"name": tool, "arguments": params})
            assert "result" in r and not r["result"].get("isError"), f"{tool} failed: {r}"

        sf = rpc(proc, 9, "tools/call", {"name": "set_flag", "arguments": {"key": "mcp_flag", "enabled": True, "rollout_pct": 50}})
        if not allow_write:
            assert sf["result"].get("isError") is True, f"expected set_flag refused without --allow-write: {sf}"
        else:
            assert not sf["result"].get("isError"), f"expected set_flag allowed with --allow-write: {sf}"
    finally:
        proc.terminate()
        proc.wait(timeout=5)

def main():
    with tempfile.TemporaryDirectory(prefix="bg-mcp-") as td:
        db = os.path.join(td, "mcp.db")
        run_mode(db, allow_write=False)
        run_mode(db, allow_write=True)
        print("MCP E2E: ALL 6 TOOLS + --allow-write GATE PASSED")

if __name__ == "__main__":
    main()
