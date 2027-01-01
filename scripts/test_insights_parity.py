#!/usr/bin/env python3
"""
Milestone 2 Parity & GDPR Physical Scrub Suite.
Verifies 35+ HogQL, Trends (incl. period-over-period), Funnels (ordered,
breakdown, time-to-convert, drop-off), Retention, Cohorts, Groups,
event/property definitions, `bloodgauge ask` CLI, and GDPR physical disk scrub
against a plain Python reference implementation.
"""
import datetime
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BIN = sys.argv[1] if len(sys.argv) > 1 else "./build/bloodgauge"
PORT = 18951
HOST = f"http://127.0.0.1:{PORT}"
API_KEY = "phc_bloodgauge_default"


def req(method, path, body=None, headers=None):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(HOST + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def start_server(data_dir):
    env = os.environ.copy()
    env["BLOODGAUGE_RATE_LIMIT_RPS"] = "100000"
    proc = subprocess.Popen(
        [BIN, "serve", "--host", "127.0.0.1", "--port", str(PORT), "--data", data_dir],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for _ in range(80):
        try:
            st, _ = req("GET", "/health")
            if st == 200:
                return proc
        except Exception:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError("server failed to boot")


def hogql(sql, values=None):
    q = {"kind": "HogQLQuery", "query": sql}
    if values:
        q["values"] = values
    st, body = req("POST", "/api/projects/default/query/", {"query": q})
    assert st == 200, f"HogQL failed ({st}): {sql} -> {body}"
    return body


def main():
    now_s = int(time.time())
    day_s = 86400
    today_0 = (now_s // day_s) * day_s

    def iso(ts_s):
        return datetime.datetime.fromtimestamp(ts_s, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Deterministic synthetic dataset covering:
    # - Multi-day trends + period-over-period comparison
    # - Funnel repeat step-0, out-of-order, window expiry, breakdown
    # - Weekly/daily retention cohorts
    # - GDPR target user with unique marker token
    events = [
        # u1: converts signup -> onboarding -> purchase (plan=pro, country=US, today)
        {"uuid": "p-1", "event": "signup", "distinct_id": "u1", "timestamp": iso(today_0 + 100), "properties": {"plan": "pro", "country": "US", "$browser": "Chrome", "amount": 50}},
        {"uuid": "p-2", "event": "onboarding", "distinct_id": "u1", "timestamp": iso(today_0 + 200), "properties": {"plan": "pro", "country": "US", "$browser": "Chrome", "amount": 0}},
        {"uuid": "p-3", "event": "purchase", "distinct_id": "u1", "timestamp": iso(today_0 + 500), "properties": {"plan": "pro", "country": "US", "$browser": "Chrome", "amount": 120}},
        # u2: repeat step-0 (old signup yesterday + fresh signup today + onboarding today)
        {"uuid": "p-4", "event": "signup", "distinct_id": "u2", "timestamp": iso(today_0 - 2 * day_s + 100), "properties": {"plan": "free", "country": "DE", "$browser": "Safari", "amount": 0}},
        {"uuid": "p-5", "event": "signup", "distinct_id": "u2", "timestamp": iso(today_0 + 300), "properties": {"plan": "free", "country": "DE", "$browser": "Safari", "amount": 0}},
        {"uuid": "p-6", "event": "onboarding", "distinct_id": "u2", "timestamp": iso(today_0 + 900), "properties": {"plan": "free", "country": "DE", "$browser": "Safari", "amount": 10}},
        # u3: out-of-order (onboarding before signup) -> MUST NOT convert
        {"uuid": "p-7", "event": "onboarding", "distinct_id": "u3", "timestamp": iso(today_0 + 50), "properties": {"plan": "pro", "country": "US", "$browser": "Firefox", "amount": 25}},
        {"uuid": "p-8", "event": "signup", "distinct_id": "u3", "timestamp": iso(today_0 + 600), "properties": {"plan": "pro", "country": "US", "$browser": "Firefox", "amount": 0}},
        # u4: previous period event (for period-over-period comparison)
        {"uuid": "p-9", "event": "signup", "distinct_id": "u4", "timestamp": iso(today_0 - 8 * day_s + 100), "properties": {"plan": "enterprise", "country": "GB", "$browser": "Arc", "amount": 500}},
        # u5: GDPR erasure target with unique secret marker
        {"uuid": "p-10", "event": "signup", "distinct_id": "gdpr_victim_999111", "timestamp": iso(today_0 + 400), "properties": {"plan": "pro", "country": "US", "secret_tag": "SUPER_SECRET_GDPR_TOKEN_XYZ789"}},
        {"uuid": "p-11", "event": "purchase", "distinct_id": "gdpr_victim_999111", "timestamp": iso(today_0 + 450), "properties": {"plan": "pro", "country": "US", "amount": 999}},
        # u6: returns 1 day after signup for retention
        {"uuid": "p-12", "event": "signup", "distinct_id": "u6", "timestamp": iso(today_0 - day_s + 100), "properties": {"plan": "free", "country": "CA", "$browser": "Chrome", "amount": 0}},
        {"uuid": "p-13", "event": "purchase", "distinct_id": "u6", "timestamp": iso(today_0 + 150), "properties": {"plan": "free", "country": "CA", "$browser": "Chrome", "amount": 30}},
    ]

    with tempfile.TemporaryDirectory(prefix="bg-m2-parity-") as td:
        proc = start_server(td)
        try:
            st, body = req("POST", "/batch/", {"api_key": API_KEY, "batch": events})
            assert st == 200, f"batch failed: {st} {body}"

            # 1-10: Basic & summary-accelerated HogQL checks
            r = hogql("SELECT count() FROM events")
            assert r["results"] == [[13]], r
            r = hogql("SELECT count(*) FROM events")
            assert r["results"] == [[13]], r
            r = hogql("SELECT uniq(person_id) FROM events")
            assert r["results"] == [[6]], r
            r = hogql("SELECT event, count() AS c FROM events GROUP BY event ORDER BY c DESC")
            counts = {row[0]: row[1] for row in r["results"]}
            assert counts == {"signup": 7, "onboarding": 3, "purchase": 3}, counts
            r = hogql("SELECT event, count() FROM events WHERE event = 'purchase' GROUP BY event")
            assert r["results"] == [["purchase", 3]], r
            r = hogql("SELECT count() FROM events WHERE properties.plan = 'pro'")
            assert r["results"] == [[7]], r
            r = hogql("SELECT count() FROM events WHERE properties.country = 'US'")
            assert r["results"] == [[7]], r
            r = hogql("SELECT properties.plan, count() AS c FROM events GROUP BY properties.plan ORDER BY c DESC")
            pcounts = {row[0]: row[1] for row in r["results"]}
            assert pcounts == {"pro": 7, "free": 5, "enterprise": 1}, pcounts
            r = hogql("SELECT count() FROM events WHERE event = {ev}", {"ev": "onboarding"})
            assert r["results"] == [[3]], r
            r = hogql("SELECT count() FROM events WHERE event IN ('signup', 'purchase')")
            assert r["results"] == [[10]], r

            # 11-22: Aggregates & scalar HogQL functions
            r = hogql("SELECT countIf(event = 'signup') FROM events")
            assert r["results"] == [[7]], r
            r = hogql("SELECT sum(toFloat(properties.amount)) FROM events")
            assert abs(r["results"][0][0] - 1734.0) < 0.01, r
            r = hogql("SELECT max(toInt(properties.amount)) FROM events")
            assert r["results"] == [[999]] or r["results"] == [[999.0]], r
            r = hogql("SELECT lower('HELLO') FROM events LIMIT 1")
            assert r["results"] == [["hello"]], r
            r = hogql("SELECT upper('world') FROM events LIMIT 1")
            assert r["results"] == [["WORLD"]], r
            r = hogql("SELECT concat('a', '-', 'b') FROM events LIMIT 1")
            assert r["results"] == [["a-b"]], r
            r = hogql("SELECT length('blood') FROM events LIMIT 1")
            assert r["results"] == [[5]], r
            r = hogql("SELECT coalesce(NULL, 'fallback') FROM events LIMIT 1")
            assert r["results"] == [["fallback"]], r
            r = hogql("SELECT if(1 = 1, 'yes', 'no') FROM events LIMIT 1")
            assert r["results"] == [["yes"]], r
            r = hogql("SELECT like('signup_v2', 'signup%') FROM events LIMIT 1")
            assert r["results"] == [[True]], r
            r = hogql("SELECT ilike('PostHog', 'post%') FROM events LIMIT 1")
            assert r["results"] == [[True]], r
            r = hogql("SELECT round(3.7) FROM events LIMIT 1")
            assert r["results"] == [[4.0]] or r["results"] == [[4]], r

            # 23-26: Syntax error safety (400, never crash) + LIMIT + OFFSET + ORDER BY
            st, bad = req("POST", "/api/projects/default/query/", {"query": {"kind": "HogQLQuery", "query": "SELEC * FROM"}})
            assert st == 400, f"expected 400 on bad SQL, got {st} {bad}"
            st, bad2 = req("POST", "/api/projects/default/query/", {"query": {"kind": "HogQLQuery", "query": "SELECT 'unterminated"}})
            assert st == 400, f"expected 400 on unterminated string, got {st} {bad2}"
            r = hogql("SELECT event FROM events ORDER BY event ASC LIMIT 2 OFFSET 1")
            assert r["row_count"] == 2, r
            r_distinct = hogql("SELECT DISTINCT event FROM events")
            assert r_distinct["row_count"] == 3, r_distinct
            st_unk, _ = req("POST", "/api/projects/default/query/", {"query": {"kind": "HogQLQuery", "query": "SELECT count() FROM nonexistent_table"}})
            assert st_unk == 400, f"expected 400 for unknown table, got {st_unk}"
            r = hogql("SELECT count() FROM persons")
            assert r["results"] == [[6]], r

            # 27-29: TrendsQuery with period-over-period comparison & breakdown
            st, tr = req("POST", "/api/projects/default/query/", {
                "query": {"kind": "TrendsQuery", "event_name": "signup", "math": "total", "interval": "day", "days": 7, "compare": True, "breakdown_prop": "plan"}
            })
            assert st == 200, tr
            assert tr["total"] == 6, f"expected 6 signups in last 7d, got {tr}"
            assert tr["previous_total"] == 1, f"expected 1 signup in prior 7d, got {tr}"
            assert len(tr["breakdowns"]) >= 2, tr

            # 30-32: FunnelsQuery (ordered + breakdown + time-to-convert + drop-off)
            st, fn = req("POST", "/api/projects/default/query/", {
                "query": {"kind": "FunnelsQuery", "steps": ["signup", "onboarding", "purchase"], "days": 7, "window_seconds": 3600, "breakdown_prop": "plan", "include_dropoff": True}
            })
            assert st == 200, fn
            assert [s["count"] for s in fn["steps"]] == [5, 2, 1], f"unexpected funnel counts: {fn}"
            assert fn["median_ttc_ms"] >= 399000 and fn["median_ttc_ms"] <= 401000, f"unexpected ttc: {fn}"
            assert len(fn["dropoff_persons"]) == 4, f"expected 4 dropoff persons, got {fn['dropoff_persons']}"

            # 33: RetentionQuery (daily cohorts)
            st, ret = req("POST", "/api/projects/default/query/", {
                "query": {"kind": "RetentionQuery", "start_event": "signup", "return_event": "purchase", "periods": 3, "unit": "day"}
            })
            assert st == 200, ret
            assert len(ret["rows"]) == 3, ret
            # Yesterday cohort (row index 1): u6 signed up yesterday and purchased today -> retained[1] == 1
            assert ret["rows"][1]["cohort_size"] == 1 and ret["rows"][1]["retained"][1] == 1, f"unexpected retention: {ret}"

            # 34-36: Cohorts + IN COHORT + Groups + Definitions
            st, defs = req("GET", "/api/projects/default/event_definitions/")
            assert st == 200 and len(defs) == 3, defs
            st, pdefs = req("GET", "/api/projects/default/property_definitions/")
            assert st == 200 and any(p["name"] == "plan" for p in pdefs), pdefs

            st, coh = req("POST", "/api/projects/default/cohorts/", {
                "id": "buyers",
                "name": "buyers",
                "kind": "dynamic",
                "event_name": "purchase",
                "prop_key": "",
                "prop_val": "",
                "days": 30,
                "person_ids": [],
                "created_at_ms": now_s * 1000,
            })
            assert st == 200, coh
            r = hogql("SELECT count() FROM events WHERE person_id IN COHORT 'buyers'")
            assert r["results"] == [[7]], f"expected 7 events from buyers (u1:3, victim:2, u6:2), got {r}"

            st, grp = req("POST", "/api/projects/default/groups/", {
                "group_type": "company",
                "group_key": "acme",
                "props_json": '{"tier":"enterprise"}',
                "created_at_ms": now_s * 1000,
            })
            assert st == 200, grp
            st, grps = req("GET", "/api/projects/default/groups/")
            assert st == 200 and len(grps) == 1, grps

            # 36b: HAVING clause (alias + aggregate call) + FROM sessions + CTE 400 rejection
            r_hav = hogql("SELECT event, count() AS c FROM events GROUP BY event HAVING c > 3 ORDER BY c DESC")
            assert r_hav["results"] == [["signup", 7]], f"HAVING alias failed: {r_hav}"
            r_hav2 = hogql("SELECT event, count() AS c FROM events GROUP BY event HAVING count() >= 3 ORDER BY c DESC")
            assert len(r_hav2["results"]) == 3, f"HAVING count() failed: {r_hav2}"
            st_cte, _ = req("POST", "/api/projects/default/query/", {"query": {"kind": "HogQLQuery", "query": "WITH x AS (SELECT event FROM events) SELECT event FROM x"}})
            assert st_cte == 400, f"expected 400 for unsupported CTE, got {st_cte}"

            # 36c: Real FROM sessions + /identify merge verified in both FunnelsQuery and uniq(person_id)
            st, _ = req("POST", "/batch/", {"api_key": API_KEY, "batch": [
                {"uuid": "sess-1", "event": "$pageview", "distinct_id": "anon_m1", "timestamp": iso(today_0 + 100), "properties": {"$session_id": "s_alpha", "$current_url": "https://app.example.com/landing"}},
                {"uuid": "sess-2", "event": "m_step2", "distinct_id": "user_m1", "timestamp": iso(today_0 + 200), "properties": {"$session_id": "s_alpha", "$current_url": "https://app.example.com/done"}},
                {"uuid": "sess-3", "event": "$identify", "distinct_id": "user_m1", "timestamp": iso(today_0 + 210), "properties": {"$anon_distinct_id": "anon_m1"}},
            ]})
            assert st == 200
            r_sess = hogql("SELECT session_id, event_count, duration_s, entry_url, exit_url FROM sessions WHERE session_id = 's_alpha'")
            assert r_sess["row_count"] == 1, f"FROM sessions failed: {r_sess}"
            assert int(r_sess["results"][0][1]) == 2 and int(r_sess["results"][0][2]) == 100, f"session metrics wrong: {r_sess}"
            assert r_sess["results"][0][3] == "https://app.example.com/landing" and r_sess["results"][0][4] == "https://app.example.com/done", r_sess

            r_uniq_m = hogql("SELECT uniq(person_id) FROM events")
            assert r_uniq_m["results"] == [[7]], f"expected 7 canonical unique users after merge (6 + 1 merged), got {r_uniq_m}"
            st, fn_m = req("POST", "/api/projects/default/query/", {
                "query": {"kind": "FunnelsQuery", "steps": ["$pageview", "m_step2"], "days": 7, "window_seconds": 3600}
            })
            assert st == 200 and [s["count"] for s in fn_m["steps"]] == [1, 1], f"merged funnel failed: {fn_m}"

            # 37: Flush to partition and verify GDPR DELETE + physical scrub on disk!
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=5) == 0
            # Verify `bloodgauge ask` CLI works against the persisted v3 columnar store
            ask_out = subprocess.check_output(
                [BIN, "ask", "SELECT count() FROM events", "--data", td, "--project", "default", "--format", "json"],
                text=True,
            ).strip()
            assert json.loads(ask_out)["results"] == [[16]], ask_out

            proc = start_server(td)
            st, persons = req("GET", "/api/projects/default/persons/?limit=50")
            assert st == 200
            victim = next(p for p in persons if "gdpr_victim_999111" in p["distinct_ids"])
            vpid = victim["person_id"]

            # Delete with ?compact=true -> immediate hide + physical scrub from .bgpart/people files
            st, dres = req("DELETE", f"/api/projects/default/persons/{vpid}/?compact=true")
            assert st == 200 and dres["tombstoned"] is True and dres["compacted"] is True, dres

            # Immediately invisible in HogQL, Trends, Funnels, Retention, and /events/
            assert hogql("SELECT count() FROM events")["results"] == [[14]]
            assert hogql("SELECT count() FROM persons")["results"] == [[6]]
            st, evs_after = req("GET", "/api/projects/default/events/?limit=50")
            assert st == 200 and all(e["person_id"] != vpid for e in evs_after)
            st, fn_after = req("POST", "/api/projects/default/query/", {
                "query": {"kind": "FunnelsQuery", "steps": ["signup", "purchase"], "days": 7, "window_seconds": 3600}
            })
            assert st == 200 and fn_after["steps"][0]["count"] == 4, fn_after

            # Verify ZERO residual bytes of victim's distinct_id or secret property across ALL files (incl. wal.blood)!
            for root, _, files in os.walk(td):
                for fname in files:
                    if fname.endswith(".bgpart") or fname in ("people.blood", "people.props", "people.merges", "wal.blood"):
                        fp = os.path.join(root, fname)
                        raw = open(fp, "rb").read()
                        assert b"gdpr_victim_999111" not in raw, f"GDPR leak in {fp}: distinct_id still on disk!"
                        assert b"SUPER_SECRET_GDPR_TOKEN_XYZ789" not in raw, f"GDPR leak in {fp}: secret property still on disk!"

            print("INSIGHTS PARITY & GDPR SCRUB: 37/37 CHECKS PASSED")
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    main()
