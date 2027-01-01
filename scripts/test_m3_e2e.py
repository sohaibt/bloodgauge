#!/usr/bin/env python3
"""M3 Gate: Full product suite E2E (replays + GDPR scrub, heatmaps, surveys, errors + VLQ sourcemap, AI pricing, audit log)."""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request

BIN = os.path.abspath("build/bloodgauge")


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
    with urllib.request.urlopen(r, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main():
    tmp = tempfile.mkdtemp(prefix="bg_m3_e2e_")
    port = free_port()
    admin = "admin-m3-secret"
    phc = "phc_bloodgauge_default"
    ah = {"Authorization": f"Bearer {admin}"}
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

        now_ms = int(time.time() * 1000)

        # 1. Source map upload & bulk_check_upload + exception resolution
        st, bc = req(f"{base}/api/projects/default/error_tracking/symbol_sets/bulk_check_upload", "POST", {"chunk_ids": ["chunk_abc"]}, ah)
        assert st == 200 and bc["missing_chunk_ids"] == ["chunk_abc"]

        sm = {
            "version": 3,
            "sources": ["src/checkout.ts"],
            "names": ["submitOrder"],
            "mappings": "AAAAA",
            "sourcesContent": ["export function submitOrder() { throw new Error('card declined'); }"],
        }
        st, up = req(f"{base}/api/projects/default/error_tracking/symbol_sets/upload", "POST", {"chunk_id": "chunk_abc", "sourcemap": sm}, ah)
        assert st == 200 and up["segments"] == 1

        st, _ = req(f"{base}/capture/", "POST", {
            "api_key": phc,
            "event": "$exception",
            "distinct_id": "alice",
            "timestamp": now_ms,
            "properties": {"$exception_type": "TypeError", "$exception_message": "card declined", "chunk_id": "chunk_abc", "line": 1, "col": 1},
        })
        assert st == 200
        st, issues = req(f"{base}/api/projects/default/error_tracking/issues/", "GET", headers=ah)
        assert st == 200 and len(issues) == 1
        assert issues[0]["resolved_file"] == "src/checkout.ts"
        assert issues[0]["resolved_function"] == "submitOrder"
        fp = issues[0]["fingerprint"]
        st, patched = req(f"{base}/api/projects/default/error_tracking/issues/{fp}/", "PATCH", {"status": "resolved", "assignee": "dev1"}, ah)
        assert st == 200 and patched["status"] == "resolved"

        # 2. Session replay ingestion + playback + GDPR physical scrub
        st, _ = req(f"{base}/s/", "POST", {
            "api_key": phc,
            "event": "$snapshot",
            "distinct_id": "victim_user_99",
            "timestamp": now_ms + 10,
            "properties": {"$session_id": "sess_victim_99", "$window_id": "w1", "console_log": "SUPER_SECRET_VICTIM_LOG", "$snapshot_data": {"type": 2, "secret": "VICTIM_SECRET_BYTES"}},
        })
        assert st == 200
        st, recs = req(f"{base}/api/projects/default/session_recordings/", "GET", headers=ah)
        assert st == 200 and any(r["session_id"] == "sess_victim_99" for r in recs)

        # 3. Heatmap ingestion & query
        st, _ = req(f"{base}/batch/", "POST", {"api_key": phc, "batch": [
            {"event": "$$heatmap", "distinct_id": "alice", "timestamp": now_ms + 20, "properties": {"$current_url": "https://app.example/home", "event_type": "click", "x": 102, "y": 205}},
            {"event": "$$heatmap", "distinct_id": "bob", "timestamp": now_ms + 21, "properties": {"$current_url": "https://app.example/home", "event_type": "click", "x": 109, "y": 207}},
        ]})
        assert st == 200
        st, bins = req(f"{base}/api/projects/default/heatmaps/?url=home&type=click", "GET", headers=ah)
        assert st == 200 and len(bins) >= 1 and bins[0]["count"] == 2

        # 4. Surveys CRUD + delivery + stats + responses_limit
        st, _ = req(f"{base}/api/projects/default/surveys/", "POST", {
            "id": "nps_1", "name": "NPS", "survey_type": "popover", "rollout_percentage": 100, "responses_limit": 2,
        }, ah)
        assert st == 200
        st, pub_s = req(f"{base}/api/surveys/?token={phc}", "GET")
        assert st == 200 and len(pub_s["surveys"]) == 1
        st, _ = req(f"{base}/batch/", "POST", {"api_key": phc, "batch": [
            {"event": "$survey_shown", "distinct_id": "alice", "timestamp": now_ms + 30, "properties": {"$survey_id": "nps_1"}},
            {"event": "$survey_sent", "distinct_id": "alice", "timestamp": now_ms + 31, "properties": {"$survey_id": "nps_1", "$survey_response": "9"}},
        ]})
        assert st == 200
        st, s_stat = req(f"{base}/api/projects/default/surveys/nps_1/stats", "GET", headers=ah)
        assert st == 200 and s_stat["shown"] == 1 and s_stat["responses"] == 1 and not s_stat["limit_reached"]

        # 5. AI observability + custom pricing override
        st, _ = req(f"{base}/api/projects/default/ai/pricing/", "POST", {
            "model": "my-custom-llm", "provider": "self", "input_per_mtok": 1.0, "output_per_mtok": 2.0,
        }, ah)
        assert st == 200
        st, _ = req(f"{base}/batch/", "POST", {"api_key": phc, "batch": [
            {"event": "$ai_generation", "distinct_id": "alice", "timestamp": now_ms + 40, "properties": {"$ai_model": "gpt-4o", "$ai_provider": "openai", "$ai_input_tokens": 1000000, "$ai_output_tokens": 0, "$ai_latency": 250}},
            {"event": "$ai_generation", "distinct_id": "alice", "timestamp": now_ms + 41, "properties": {"$ai_model": "my-custom-llm", "$ai_provider": "self", "$ai_input_tokens": 1000000, "$ai_output_tokens": 500000, "$ai_latency": 150}},
        ]})
        assert st == 200
        st, ai_ov = req(f"{base}/api/projects/default/ai/overview/", "GET", headers=ah)
        assert st == 200 and ai_ov["generations"] == 2
        assert abs(ai_ov["total_cost_usd"] - 4.50) < 0.01, f"expected $4.50, got {ai_ov['total_cost_usd']}"

        # 6. GDPR delete + compact scrubs victim replay file on disk
        st, persons = req(f"{base}/api/projects/default/persons/", "GET", headers=ah)
        victim_pid = next(p["person_id"] for p in persons if "victim_user_99" in p.get("distinct_ids", []))
        st, del_res = req(f"{base}/api/projects/default/persons/{victim_pid}/?compact=true", "DELETE", headers=ah)
        assert st == 200 and del_res["tombstoned"] is True and del_res["replays_scrubbed"] >= 1
        st, recs_after = req(f"{base}/api/projects/default/session_recordings/", "GET", headers=ah)
        assert not any(r["session_id"] == "sess_victim_99" for r in recs_after)
        # Verify zero residual victim bytes across ALL files on disk
        for root, _dirs, files in os.walk(tmp):
            for fn in files:
                fp_disk = os.path.join(root, fn)
                raw = open(fp_disk, "rb").read()
                assert b"VICTIM_SECRET_BYTES" not in raw, f"GDPR leak in {fp_disk}"
                assert b"SUPER_SECRET_VICTIM_LOG" not in raw, f"GDPR leak in {fp_disk}"

        # 7. Audit log recorded mutations without leaking raw admin token
        st, audit = req(f"{base}/api/projects/default/audit_log/", "GET", headers=ah)
        assert st == 200 and len(audit) >= 4
        audit_blob = json.dumps(audit)
        assert admin not in audit_blob, "raw secret leaked in audit log!"

        print("PASS test_m3_e2e: sourcemaps+errors, replays+GDPR scrub, heatmaps, surveys, AI pricing, audit log")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
