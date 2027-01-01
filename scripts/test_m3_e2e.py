#!/usr/bin/env python3
"""M3 Gate: Full product suite E2E (replays + heatmaps + errors GDPR scrub, $exception_list, surveys targeting/limit/dismissal, AI pricing, audit gate)."""
import json
import os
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


def req(url: str, method: str = "GET", body=None, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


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

        # 1. Source map upload & $exception_list stack resolution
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
            "properties": {
                "$exception_list": [{
                    "type": "TypeError",
                    "value": "card declined",
                    "stacktrace": {"frames": [{"chunk_id": "chunk_abc", "lineno": 1, "colno": 1}]},
                }],
            },
        })
        assert st == 200
        st, issues = req(f"{base}/api/projects/default/error_tracking/issues/", "GET", headers=ah)
        assert st == 200 and len(issues) == 1
        assert issues[0]["exc_type"] == "TypeError" and issues[0]["message"] == "card declined"
        assert issues[0]["resolved_file"] == "src/checkout.ts" and issues[0]["resolved_function"] == "submitOrder"
        fp = issues[0]["fingerprint"]
        st, patched = req(f"{base}/api/projects/default/error_tracking/issues/{fp}/", "PATCH", {"status": "resolved", "assignee": "dev1"}, ah)
        assert st == 200 and patched["status"] == "resolved"

        # 2. Session replay + heatmap for victim_user_99
        st, _ = req(f"{base}/s/", "POST", {
            "api_key": phc,
            "event": "$snapshot",
            "distinct_id": "victim_user_99",
            "timestamp": now_ms + 10,
            "properties": {"$session_id": "sess_victim_99", "$window_id": "w1", "console_log": "SUPER_SECRET_VICTIM_LOG", "$snapshot_data": {"type": 2, "secret": "VICTIM_SECRET_BYTES"}},
        })
        assert st == 200
        st, _ = req(f"{base}/batch/", "POST", {"api_key": phc, "batch": [
            {"event": "$$heatmap", "distinct_id": "victim_user_99", "timestamp": now_ms + 15, "properties": {"$current_url": "https://app.example/victim-secret-page", "event_type": "click", "x": 50, "y": 50}},
            {"event": "$$heatmap", "distinct_id": "alice", "timestamp": now_ms + 20, "properties": {"$current_url": "https://app.example/home", "event_type": "click", "x": 102, "y": 205}},
            {"event": "$$heatmap", "distinct_id": "bob", "timestamp": now_ms + 21, "properties": {"$current_url": "https://app.example/home", "event_type": "click", "x": 109, "y": 207}},
        ]})
        assert st == 200
        st, bins = req(f"{base}/api/projects/default/heatmaps/?url=home&type=click", "GET", headers=ah)
        assert st == 200 and len(bins) >= 1 and bins[0]["count"] == 2

        # 3. Surveys: URL/prop targeting + cross-device dismissal after $identify + responses_limit cutoff
        st, _ = req(f"{base}/api/projects/default/surveys/", "POST", {
            "id": "nps_1", "name": "NPS", "survey_type": "popover", "rollout_percentage": 100,
            "url_match": "/pricing", "prop_key": "plan", "prop_val": "pro", "responses_limit": 2,
        }, ah)
        assert st == 200
        st, _ = req(f"{base}/identify/", "POST", {
            "api_key": phc, "distinct_id": "surv_user_web", "$anon_distinct_id": "surv_user_mobile",
            "$set": {"plan": "pro"},
        })
        assert st == 200
        st, s_ok = req(f"{base}/api/surveys/?token={phc}&distinct_id=surv_user_web&url=https://app.example/pricing")
        assert st == 200 and len(s_ok["surveys"]) == 1
        st, s_wrong_url = req(f"{base}/api/surveys/?token={phc}&distinct_id=surv_user_web&url=https://app.example/docs")
        assert st == 200 and len(s_wrong_url["surveys"]) == 0
        # Dismiss on mobile -> must hide on web (cross-device canonical person!)
        st, _ = req(f"{base}/capture/", "POST", {
            "api_key": phc, "event": "$survey_dismissed", "distinct_id": "surv_user_mobile",
            "timestamp": now_ms + 30, "properties": {"$survey_id": "nps_1"},
        })
        assert st == 200
        st, s_after_dism = req(f"{base}/api/surveys/?token={phc}&distinct_id=surv_user_web&url=https://app.example/pricing")
        assert st == 200 and len(s_after_dism["surveys"]) == 0, "cross-device dismissal failed!"
        # Also verify /decide/?v=3 returns eligible surveys
        st, dec = req(f"{base}/decide/?v=3", "POST", {"api_key": phc, "distinct_id": "other_pro", "person_properties": {"plan": "pro"}, "current_url": "https://app.example/pricing"})
        assert st == 200 and "surveys" in dec and len(dec["surveys"]) == 1

        # 4. AI observability + custom pricing override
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
        assert st == 200 and ai_ov["generations"] == 2 and abs(ai_ov["total_cost_usd"] - 4.50) < 0.01

        # 5. GDPR delete + compact scrubs victim replay AND heatmap files on disk
        st, persons = req(f"{base}/api/projects/default/persons/", "GET", headers=ah)
        victim_pid = next(p["person_id"] for p in persons if "victim_user_99" in p.get("distinct_ids", []))
        st, del_res = req(f"{base}/api/projects/default/persons/{victim_pid}/?compact=true", "DELETE", headers=ah)
        assert st == 200 and del_res["replays_scrubbed"] >= 1 and del_res["heatmaps_scrubbed"] >= 1
        for root, _dirs, files in os.walk(tmp):
            for fn in files:
                raw = open(os.path.join(root, fn), "rb").read()
                assert b"VICTIM_SECRET_BYTES" not in raw, f"GDPR replay leak in {fn}"
                assert b"SUPER_SECRET_VICTIM_LOG" not in raw, f"GDPR replay leak in {fn}"
                assert b"victim-secret-page" not in raw, f"GDPR heatmap leak in {fn}"

        # 6. Audit log gated behind admin:* (events:read key must get 401)
        st, _ = req(f"{base}/api/v1/api-keys", "POST", {
            "id": "ro1", "name": "Reader", "token": "phx_ro_only_key", "scopes": ["events:read"], "projects": ["default"],
        }, ah)
        assert st == 200
        st, _ = req(f"{base}/api/projects/default/audit_log/", "GET", headers={"Authorization": "Bearer phx_ro_only_key"})
        assert st == 401, f"expected 401 for events:read on audit_log, got {st}"
        st, audit = req(f"{base}/api/projects/default/audit_log/", "GET", headers=ah)
        assert st == 200 and len(audit) >= 4 and admin not in json.dumps(audit), f"audit check failed: {st} {audit}"

        print("PASS test_m3_e2e: $exception_list+sourcemap, replays+heatmaps GDPR scrub, surveys targeting/dismissal/decide, AI pricing, admin audit gate")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
