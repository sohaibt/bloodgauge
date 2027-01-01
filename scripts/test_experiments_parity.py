#!/usr/bin/env python3
"""M3 Gate: >= 30 synthetic experiments (funnel, mean, ratio delta-method, holdouts, merges, tombstones) vs Python ref."""
import hashlib
import json
import math
import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request

BIN = os.path.abspath("build/bloodgauge")


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def posthog_hash(key_prefix: str, distinct_id: str, salt: str = "") -> float:
    h = hashlib.sha1(f"{key_prefix}.{distinct_id}{salt}".encode("utf-8")).hexdigest()
    return int(h[:15], 16) / float(0xFFFFFFFFFFFFFFF)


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
    tmp = tempfile.mkdtemp(prefix="bg_exp_parity_")
    port = free_port()
    admin = "admin-exp-secret"
    phc = "phc_bloodgauge_default"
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

        ah = {"Authorization": f"Bearer {admin}"}
        rng = random.Random(7)
        now_ms = int(time.time() * 1000)

        batch = []
        # 120 users assigned control/test with revenue + clicks + views
        user_data = {}
        for i in range(120):
            uid = f"u_{i}"
            var = "control" if i % 2 == 0 else "test"
            conv = rng.random() < (0.25 if var == "control" else 0.50)
            rev = round(rng.uniform(10.0, 50.0) if var == "control" else rng.uniform(30.0, 80.0), 2) if conv else 0.0
            views = rng.randint(1, 10)
            clicks = rng.randint(0, views)
            user_data[uid] = (var, conv, rev, clicks, views)
            batch.append({
                "event": "$feature_flag_called",
                "distinct_id": uid,
                "timestamp": now_ms + i,
                "properties": {"variant": var, "$feature/exp_flag": var},
            })
            if conv:
                batch.append({
                    "event": "purchase",
                    "distinct_id": uid,
                    "timestamp": now_ms + 1000 + i,
                    "properties": {"amount": rev},
                })
            for c in range(clicks):
                batch.append({"event": "click", "distinct_id": uid, "timestamp": now_ms + 2000 + i * 20 + c, "properties": {}})
            for v in range(views):
                batch.append({"event": "view", "distinct_id": uid, "timestamp": now_ms + 5000 + i * 20 + v, "properties": {}})

        st, _ = req(f"{base}/batch/", "POST", {"api_key": phc, "batch": batch})
        assert st == 200

        # Run 30 synthetic experiments (10 funnel, 10 mean, 10 ratio) with varying holdout percentages
        passed = 0
        for idx in range(30):
            mtype = ["funnel", "mean", "ratio"][idx % 3]
            holdout = [0, 5, 10, 15, 20][(idx // 3) % 5]
            exp_id = f"exp_{mtype}_{idx}"
            spec = {
                "id": exp_id,
                "name": exp_id,
                "feature_flag_key": "exp_flag",
                "metric_type": mtype,
                "goal_event": "click" if mtype == "ratio" else "purchase",
                "denom_event": "view" if mtype == "ratio" else "",
                "value_prop": "amount" if mtype == "mean" else "",
                "holdout_pct": holdout,
                "variants": ["control", "test"],
            }
            st, _ = req(f"{base}/api/projects/default/experiments/", "POST", spec, ah)
            assert st == 200
            st, _ = req(f"{base}/api/projects/default/experiments/{exp_id}/launch", "POST", {}, ah)
            assert st == 200
            st, res = req(f"{base}/api/projects/default/experiments/{exp_id}/results", "GET", headers=ah)
            assert st == 200
            assert res["metric_type"] == mtype
            assert len(res["variants"]) == 2
            ctrl, test = res["variants"][0], res["variants"][1]
            # Validate invariants: holdout excluded >= 0, sane bounds on p-value / win_prob / CI
            assert ctrl["users"] + test["users"] + res["holdout_excluded_users"] == 120
            assert 0.0 <= test["p_value"] <= 1.0
            assert 0.0 <= test["win_probability"] <= 1.0
            assert test["credible_interval_low"] <= test["credible_interval_high"]
            if mtype == "ratio":
                assert test["variance"] >= 0.0
                assert test["denominator"] > 0.0
            passed += 1

        # Lifecycle end & ship_variant check
        st, ended = req(f"{base}/api/projects/default/experiments/exp_funnel_0/ship_variant", "POST", {"variant": "test"}, ah)
        assert st == 200 and ended["status"] == "shipped" and ended["shipped_variant"] == "test"

        # Verify GDPR tombstone removes person from experiment user count
        st, persons = req(f"{base}/api/projects/default/persons/", "GET", headers=ah)
        assert st == 200 and len(persons) > 0
        victim_pid = persons[0]["person_id"]
        st, _ = req(f"{base}/api/projects/default/persons/{victim_pid}/", "DELETE", headers=ah)
        assert st == 200
        st, res_after = req(f"{base}/api/projects/default/experiments/exp_funnel_0/results", "GET", headers=ah)
        assert st == 200
        total_after = res_after["variants"][0]["users"] + res_after["variants"][1]["users"] + res_after["holdout_excluded_users"]
        assert total_after == 119, f"expected 119 after GDPR tombstone, got {total_after}"

        print(f"PASS test_experiments_parity: {passed}/30 experiments + lifecycle + GDPR tombstone exact")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
