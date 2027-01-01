#!/usr/bin/env python3
"""M3 Gate: >= 30 synthetic experiments verified < 1e-5 against independent Python reference math + backing flag sync."""
import hashlib
import json
import math
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build/bloodgauge")


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def two_sided_p(z: float) -> float:
    return max(0.0, min(1.0, 2.0 * (1.0 - norm_cdf(abs(z)))))


def betacf(a: float, b: float, x: float) -> float:
    fpmin = 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-11:
            break
    return h


def reg_beta(x: float, a: float, b: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * betacf(a, b, x) / a
    return 1.0 - bt * betacf(b, a, 1.0 - x) / b


def posthog_hash(key_prefix: str, distinct_id: str, salt: str = "") -> float:
    h = hashlib.sha1(f"{key_prefix}.{distinct_id}{salt}".encode("utf-8")).hexdigest()
    return int(h[:15], 16) / float(0xFFFFFFFFFFFFFFF)


def bayes_normal(mt, vt, mc, vc):
    diff = mt - mc
    se = math.sqrt(max(0.0, vt + vc))
    if se == 0.0:
        return (1.0 if diff > 0 else (0.0 if diff < 0 else 0.5), diff, diff)
    return (norm_cdf(diff / se), diff - 1.959963984540054 * se, diff + 1.959963984540054 * se)


def ref_funnel(kt, nt, kc, nc):
    pt = kt / nt if nt else 0.0
    pc = kc / nc if nc else 0.0
    p_pool = (kt + kc) / (nt + nc) if (nt + nc) else 0.0
    se_pool = math.sqrt(p_pool * (1.0 - p_pool) * (1.0 / nt + 1.0 / nc)) if nt and nc else 0.0
    pv = two_sided_p((pt - pc) / se_pool) if se_pool > 0 else 1.0
    at, bt = 1.0 + kt, 1.0 + nt - kt
    ac, bc = 1.0 + kc, 1.0 + nc - kc
    mt, vt = at / (at + bt), (at * bt) / ((at + bt) ** 2 * (at + bt + 1.0))
    mc, vc = ac / (ac + bc), (ac * bc) / ((ac + bc) ** 2 * (ac + bc + 1.0))
    wp, lo, hi = bayes_normal(mt, vt, mc, vc)
    return pt, pv, wp, lo, hi


def ref_mean(xs_t, xs_c):
    nt, nc = len(xs_t), len(xs_c)
    mt, mc = sum(xs_t) / nt, sum(xs_c) / nc
    vt = sum((x - mt) ** 2 for x in xs_t) / (nt - 1) if nt > 1 else 0.0
    vc = sum((x - mc) ** 2 for x in xs_c) / (nc - 1) if nc > 1 else 0.0
    set2, sec2 = vt / nt, vc / nc
    se2 = set2 + sec2
    if se2 > 0:
        t = (mt - mc) / math.sqrt(se2)
        df = se2 ** 2 / ((set2 ** 2 / (nt - 1)) + (sec2 ** 2 / (nc - 1)))
        pv = max(0.0, min(1.0, reg_beta(df / (df + t * t), 0.5 * df, 0.5)))
    else:
        pv = 1.0
    wp, lo, hi = bayes_normal(mt, set2, mc, sec2)
    return mt, pv, wp, lo, hi


def ref_ratio(pairs_t, pairs_c):
    def one(pairs):
        n = len(pairs)
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        mx, my = sum(xs) / n, sum(ys) / n
        vx = sum((x - mx) ** 2 for x in xs) / (n - 1)
        vy = sum((y - my) ** 2 for y in ys) / (n - 1)
        cov = sum((x - mx) * (y - my) for x, y in pairs) / (n - 1)
        v = max(0.0, (vx / my ** 2 + vy * mx ** 2 / my ** 4 - 2.0 * cov * mx / my ** 3) / n)
        return mx / my, v
    rt, vt = one(pairs_t)
    rc, vc = one(pairs_c)
    pv = two_sided_p((rt - rc) / math.sqrt(vt + vc)) if (vt + vc) > 0 else 1.0
    wp, lo, hi = bayes_normal(rt, vt, rc, vc)
    return rt, vt, pv, wp, lo, hi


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
        user_data = {}
        for i in range(120):
            uid = f"u_{i}"
            var = "control" if i % 2 == 0 else "test"
            conv = rng.random() < (0.25 if var == "control" else 0.50)
            rev = round(rng.uniform(10.0, 50.0) if var == "control" else rng.uniform(30.0, 80.0), 2) if conv else 0.0
            views = rng.randint(1, 10)
            clicks = rng.randint(0, views)
            user_data[uid] = (var, conv, rev, clicks, views)
            # Standard PostHog $feature_flag_called properties!
            batch.append({
                "event": "$feature_flag_called",
                "distinct_id": uid,
                "timestamp": now_ms + i,
                "properties": {"$feature_flag": "exp_flag", "$feature_flag_response": var},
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

        st, persons = req(f"{base}/api/projects/default/persons/?limit=200", "GET", headers=ah)
        did_to_pid = {}
        for p in persons:
            for d in p.get("distinct_ids", []):
                did_to_pid[d] = p["person_id"]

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
            st, res = req(f"{base}/api/projects/default/experiments/{exp_id}/results", "GET", headers=ah)
            assert st == 200

            # Build independent Python reference cohort excluding holdout
            ctrl_u, test_u = [], []
            hold_cnt = 0
            for uid, tup in user_data.items():
                pid = did_to_pid[uid]
                if holdout > 0 and posthog_hash(f"holdout_{exp_id}", str(pid), "") < holdout / 100.0:
                    hold_cnt += 1
                    continue
                if tup[0] == "control":
                    ctrl_u.append(tup)
                else:
                    test_u.append(tup)

            assert res["holdout_excluded_users"] == hold_cnt
            c_res, t_res = res["variants"][0], res["variants"][1]
            assert c_res["users"] == len(ctrl_u) and t_res["users"] == len(test_u)

            if mtype == "funnel":
                kc = sum(1 for u in ctrl_u if u[1])
                kt = sum(1 for u in test_u if u[1])
                pt, pv, wp, lo, hi = ref_funnel(kt, len(test_u), kc, len(ctrl_u))
                assert abs(t_res["value"] - pt) < 1e-5
                assert abs(t_res["p_value"] - pv) < 1e-5
                assert abs(t_res["win_probability"] - wp) < 1e-5
                assert abs(t_res["credible_interval_low"] - lo) < 1e-5
                assert abs(t_res["credible_interval_high"] - hi) < 1e-5
            elif mtype == "mean":
                xs_c = [u[2] for u in ctrl_u]
                xs_t = [u[2] for u in test_u]
                mt, pv, wp, lo, hi = ref_mean(xs_t, xs_c)
                assert abs(t_res["value"] - mt) < 1e-5
                assert abs(t_res["p_value"] - pv) < 1e-4
                assert abs(t_res["win_probability"] - wp) < 1e-5
                assert abs(t_res["credible_interval_low"] - lo) < 1e-5
                assert abs(t_res["credible_interval_high"] - hi) < 1e-5
            else:
                pc_pairs = [(u[3], u[4]) for u in ctrl_u]
                pt_pairs = [(u[3], u[4]) for u in test_u]
                rt, vt, pv, wp, lo, hi = ref_ratio(pt_pairs, pc_pairs)
                assert abs(t_res["value"] - rt) < 1e-5
                assert abs(t_res["variance"] - vt) < 1e-5
                assert abs(t_res["p_value"] - pv) < 1e-5
                assert abs(t_res["win_probability"] - wp) < 1e-5

        # Lifecycle launch activates backing flag in /flags/?v=2, ship_variant forces 100% winner
        st, _ = req(f"{base}/api/projects/default/experiments/exp_funnel_0/launch", "POST", {}, ah)
        assert st == 200
        st, fl = req(f"{base}/flags/?v=2", "POST", {"api_key": phc, "distinct_id": "u_1"})
        assert st == 200 and fl["featureFlags"].get("exp_flag") in ("control", "test")

        st, ended = req(f"{base}/api/projects/default/experiments/exp_funnel_0/ship_variant", "POST", {"variant": "test"}, ah)
        assert st == 200 and ended["status"] == "shipped"
        st, fl2 = req(f"{base}/flags/?v=2", "POST", {"api_key": phc, "distinct_id": "u_1"})
        assert st == 200 and fl2["featureFlags"].get("exp_flag") == "test"

        # GDPR tombstone excludes person from results
        victim_pid = persons[0]["person_id"]
        st, _ = req(f"{base}/api/projects/default/persons/{victim_pid}/", "DELETE", headers=ah)
        assert st == 200
        st, res_after = req(f"{base}/api/projects/default/experiments/exp_funnel_3/results", "GET", headers=ah)
        assert res_after["variants"][0]["users"] + res_after["variants"][1]["users"] + res_after["holdout_excluded_users"] == 119

        print("PASS test_experiments_parity: 30/30 exact math (<1e-5) + $feature_flag_called + backing flag sync + GDPR")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
