# Bloodgauge v2

Single-binary, zero-external-database product analytics, feature flags, experimentation, session replay, heatmaps, error tracking, AI LLM observability, webhook alerting, and dual MCP server written in Blood.

## Highlights

- **Single binary, zero runtime dependencies:** `1.26 MB` uncompressed (`0.74 MB` gzipped) built with `--opt z --lto full` on Apple Clang.
- **Custom columnar storage engine (no SQLite):** CRC32-framed WAL with crash recovery, zstd-compressed per-property dictionary-encoded `.bgpart` partitions, 256 KB `k=12` Bloom filters, Roaring bitmaps, union-find person merges, and physical GDPR right-to-erasure scrubbing across partitions, WAL, replays, heatmaps, and errors.
- **Vectorized HogQL & Product Analytics:** `TrendsQuery` (with period-over-period comparison), exact `FunnelsQuery`, `RetentionQuery`, dynamic/static cohorts, `FROM sessions`, `HAVING`, and CSV/NDJSON export.
- **Full Product Suite:** SHA-1 PostHog-parity feature flags (multivariate variants, regex, dependencies, continuity, evaluation contexts, `local_evaluation`), experiments (holdout groups, backing flag sync, Bayesian posterior win probability, Welch's t-test, delta-method ratio variance), surveys (targeting, cross-device dismissal, response limits), session replays, heatmaps, error tracking with VLQ source map resolution, AI `$ai_generation` cost tracking, and append-only fsynced audit logs.
- **Platform Features:** Real-time webhook alerts (cooldown dedup + SSRF protection with `--allow-local-webhooks` gate for local testing), optional async PostgreSQL v3 replica (`--postgres-url` with redacted status), live SSE event stream (`/api/projects/:id/stream`), dual 12-tool MCP server (stdio `bloodgauge mcp` and HTTP `POST /mcp`, read-only by default with prompt-injection framing), and an embedded zero-CDN dark/light multi-project dashboard.

## Measured Benchmarks (Apple Silicon, Final v2 Release Binary)

| Metric | Measured Value |
| --- | --- |
| Release binary (uncompressed) | `1,317,079` bytes (`1.26 MB`) |
| Release binary (gzipped) | `779,021` bytes (`0.74 MB`) |
| 1,000,000-event ingest (`bloodgauge bench`) | `362,904 events/sec` (`2.76 s`) |
| 1,000,000-event disk footprint | `25.22 MB` (`26.45 bytes/event`) |
| 10-query HogQL suite (1M events, exact) | `31.59 ms` total (`0.009 ms` count) |
| 4-step exact funnel (1M events) | `50.75 ms` |
| Feature flag eval p95 | `0.792 us` |
| Demo seed (300,000 events) | `705 ms` |

Reproduce with:

```sh
./build/bloodgauge bench --events 1000000 --users 50000
python3 scripts/bench_10q.py build/bloodgauge 1000000 50000
```

## Quick Start

```sh
# Build release binary
BLOOD_CC=/usr/bin/clang blood build app/main.blood --release --opt z --lto full -o build/bloodgauge

# Seed 300,000 realistic events and launch dashboard on http://127.0.0.1:8080
./build/bloodgauge demo --port 8080

# Production server with admin token
BLOODGAUGE_ADMIN_TOKEN=your-secret ./build/bloodgauge serve --host 0.0.0.0 --port 8080 --data ./data

# Local stdio MCP server (read-only by default; pass --allow-write to enable mutations)
./build/bloodgauge mcp --data ./data
```

## Verification Suites

All suites pass against the release binary:

- `blood check --all-errors` and `blood test` (`22/22` passed)
- `scripts/test_http_e2e.py` (multi-project capture, auth, scoped keys, GDPR)
- `scripts/test_insights_parity.py` (`37/37` exact HogQL/Trends/Funnels/Retention/GDPR checks)
- `scripts/test_flags_parity.py` (`10,500/10,500` exact PostHog SHA-1/regex/context/continuity checks)
- `scripts/test_experiments_parity.py` (`30/30` exact `<1e-5` math + backing flag sync + GDPR checks)
- `scripts/test_m3_e2e.py` (`$exception_list` + sourcemaps, replay/heatmap GDPR scrub, surveys, AI pricing, audit gate)
- `scripts/test_fuzz_m3.py` (`2,100` malformed requests, `0` crashes, `0` 5xx, `0` unexpected 200s)
- `scripts/test_mcp_e2e.py` (`12/12` tools over HTTP + stdio, write gates, prompt-injection framing)
- `scripts/test_m4_platform.py` (webhook alerts + cooldown + SSRF, SSE `/stream`, Postgres PGv3 sync, demo `300k`)
- `scripts/test_ui_qa.py` (`0` external CDN URLs, `0` leaked secrets, `13/13` dashboard views)
- `scripts/crash_test.py` (`6` `SIGKILL` cycles, `18,000` acked events, `0` lost, `0` corrupted)

## Security Defaults

- Constant-time token comparison and `std.SecureMap` (SipHash) for untrusted keys.
- Scoped Personal API Keys (`events:read`, `query:read`, `flags:read`, `flags:write`, `experiments:write`, `alerts:write`, `persons:write`, `admin:*`).
- Audit log (`GET /api/projects/:id/audit_log/`) requires `admin:*` and stores hashed actor IDs only.
- Webhook SSRF guard blocks `169.254.*` and cloud metadata unconditionally; loopback requires explicit `--allow-local-webhooks`.
- Postgres status endpoint strictly redacts passwords.
- MCP defaults to read-only and frames visitor-authored text inside `<untrusted_visitor_data>` tags.
- Zero external CDN dependencies in the embedded dashboard.

## License

MIT
