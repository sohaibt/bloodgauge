#!/usr/bin/env python3
"""M3 Gate: >= 10,000 randomized flag evals + regex + continuity + evaluation_contexts + local_evaluation."""
import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build/bloodgauge")


def posthog_hash(key_prefix: str, distinct_id: str, salt: str = "") -> float:
    h = hashlib.sha1(f"{key_prefix}.{distinct_id}{salt}".encode("utf-8")).hexdigest()
    return int(h[:15], 16) / float(0xFFFFFFFFFFFFFFF)


def match_filter(f: dict, props: dict) -> bool:
    op = f["op"].lower()
    key = f["key"]
    if op == "is_set":
        return key in props
    if op == "is_not_set":
        return key not in props
    if key not in props:
        return op in ("is_not", "not_icontains", "not_regex")
    actual = str(props[key])
    target = str(f["value"])
    if op in ("exact", "equals", "eq", "="):
        return actual == target
    if op == "is_not":
        return actual != target
    if op in ("icontains", "contains"):
        return target.lower() in actual.lower()
    if op == "not_icontains":
        return target.lower() not in actual.lower()
    if op == "regex":
        return re.search(target, actual) is not None
    if op == "not_regex":
        return re.search(target, actual) is None
    if op == "in":
        return actual in [x.strip() for x in target.split(",")]
    if op == "gt":
        return float(actual) > float(target)
    if op == "gte":
        return float(actual) >= float(target)
    if op == "lt":
        return float(actual) < float(target)
    if op == "lte":
        return float(actual) <= float(target)
    return False


def eval_ref(flags: dict, key: str, did: str, device_id: str, pprops: dict, ctxs: list, depth: int = 0):
    if depth > 16 or key not in flags:
        return False
    f = flags[key]
    if not f["active"]:
        return False
    ev_ctxs = f.get("evaluation_contexts", [])
    if ev_ctxs:
        if not ctxs or not any(c in ev_ctxs for c in ctxs):
            return False
    for dep in f.get("depends_on", []):
        if dep == key or not eval_ref(flags, dep, did, device_id, pprops, ctxs, depth + 1):
            return False
    for flt in f.get("filters", []):
        if not match_filter(flt, pprops):
            return False
    bid = device_id if f.get("bucketing_identifier") == "device_id" and device_id else did
    if f["rollout_percentage"] < 100 and posthog_hash(f["key"], bid, "") >= f["rollout_percentage"] / 100.0:
        return False
    variants = f.get("variants", [])
    if variants:
        vh = posthog_hash(f["key"], bid, "variant")
        cum = 0.0
        for v in variants:
            cum += v["rollout_percentage"] / 100.0
            if vh < cum:
                return v["key"]
        return False
    return True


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
    with urllib.request.urlopen(r, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main():
    tmp = tempfile.mkdtemp(prefix="bg_flags_parity_")
    port = free_port()
    admin = "admin-flags-secret"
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
        phc = "phc_bloodgauge_default"

        flag_defs = [
            {"key": "rollout_50", "active": True, "rollout_percentage": 50},
            {"key": "rollout_10", "active": True, "rollout_percentage": 10},
            {"key": "inactive_flag", "active": False, "rollout_percentage": 100},
            {
                "key": "pro_only",
                "active": True,
                "rollout_percentage": 80,
                "filters": [{"key": "plan", "op": "exact", "value": "pro"}, {"key": "seats", "op": "gte", "value": "5"}],
            },
            {
                "key": "multi_ab",
                "active": True,
                "rollout_percentage": 100,
                "variants": [
                    {"key": "control", "rollout_percentage": 34},
                    {"key": "v1", "rollout_percentage": 33},
                    {"key": "v2", "rollout_percentage": 33},
                ],
            },
            {"key": "dep_child", "active": True, "rollout_percentage": 100, "depends_on": ["rollout_50"]},
            {"key": "device_bucket", "active": True, "rollout_percentage": 50, "bucketing_identifier": "device_id"},
            {"key": "country_in", "active": True, "rollout_percentage": 100, "filters": [{"key": "country", "op": "in", "value": "US,DE,JP"}]},
            {"key": "email_regex", "active": True, "rollout_percentage": 100, "filters": [{"key": "email", "op": "regex", "value": "^u[0-9]+@acme\\.com$|@vip\\.io$"}]},
            {"key": "ctx_gated", "active": True, "rollout_percentage": 100, "evaluation_contexts": ["web"]},
        ]

        flags_map = {}
        for fd in flag_defs:
            st, _ = req(f"{base}/api/projects/default/feature_flags/", "POST", fd, ah)
            assert st == 200
            flags_map[fd["key"]] = fd

        # Verify PostHog local_evaluation and /flags/definitions endpoints require valid Bearer auth and return expected shape
        st, le = req(f"{base}/api/feature_flag/local_evaluation?token={phc}", headers=ah)
        assert st == 200 and "flags" in le and "group_type_mapping" in le and "cohorts" in le and len(le["flags"]) == 10
        st, fd_defs = req(f"{base}/flags/definitions?token={phc}&send_cohorts&v=2", headers=ah)
        assert st == 200 and "flags" in fd_defs and "group_type_mapping" in fd_defs and "cohorts" in fd_defs and len(fd_defs["flags"]) == 10
        unauth_status = None
        try:
            urllib.request.urlopen(urllib.request.Request(f"{base}/flags/definitions?token={phc}&send_cohorts&v=2"), timeout=5)
        except urllib.error.HTTPError as e:
            unauth_status = e.code
        assert unauth_status == 401, f"expected 401 on /flags/definitions without Bearer auth, got {unauth_status}"

        rng = random.Random(42)
        plans = ["free", "pro", "enterprise"]
        countries = ["US", "DE", "JP", "GB", "FR", "JO"]
        n_users = 1050  # 10,500 evaluations
        total_evals = 0
        mismatches = 0
        for i in range(n_users):
            did = f"user_{i}"
            dev = f"dev_{i % 300}"
            ctxs = [] if i % 3 == 0 else (["web"] if i % 3 == 1 else ["ios"])
            props = {"plan": rng.choice(plans), "seats": str(rng.randint(1, 20)), "country": rng.choice(countries)}
            if rng.random() > 0.3:
                props["email"] = f"u{i}@{'acme.com' if rng.random() > 0.5 else ('vip.io' if rng.random() > 0.5 else 'example.org')}"
            st, body = req(
                f"{base}/flags/?v=2",
                "POST",
                {"api_key": phc, "distinct_id": did, "device_id": dev, "person_properties": props, "evaluation_contexts": ctxs},
            )
            assert st == 200
            got = body["featureFlags"]
            for k in flags_map:
                exp = eval_ref(flags_map, k, did, dev, props, ctxs)
                total_evals += 1
                if got.get(k) != exp:
                    mismatches += 1
                    if mismatches <= 5:
                        print(f"MISMATCH u={did} flag={k} ctxs={ctxs} props={props}: got={got.get(k)} exp={exp}")

        assert mismatches == 0, f"{mismatches} mismatches out of {total_evals}"

        # Verify ensure_experience_continuity across $identify
        st, _ = req(f"{base}/api/projects/default/feature_flags/", "POST", {
            "key": "cont_flag", "active": True, "rollout_percentage": 100, "ensure_experience_continuity": True,
            "variants": [{"key": "a", "rollout_percentage": 50}, {"key": "b", "rollout_percentage": 50}],
        }, ah)
        assert st == 200
        st, _ = req(f"{base}/identify/", "POST", {"api_key": phc, "distinct_id": "known_alice", "$anon_distinct_id": "anon_alice_99"})
        assert st == 200
        st, f_anon = req(f"{base}/flags/?v=2", "POST", {"api_key": phc, "distinct_id": "anon_alice_99"})
        st, f_known = req(f"{base}/flags/?v=2", "POST", {"api_key": phc, "distinct_id": "known_alice"})
        assert f_anon["featureFlags"]["cont_flag"] == f_known["featureFlags"]["cont_flag"], "continuity broken across $identify!"

        print(f"PASS test_flags_parity: {total_evals}/{total_evals} exact + regex + ctx + local_eval + continuity")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
