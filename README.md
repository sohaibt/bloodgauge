# Bloodgauge

A single-binary, PostHog-compatible product analytics, funnel, retention, and feature-flag engine written in [Blood](https://github.com/anomalyco/blood) (`0.0.25`).

![Bloodgauge: PostHog-compatible analytics, funnels, and feature flags in one Blood binary](assets/hero.png)

> **Pre-alpha notice:** Blood `0.0.25` is early pre-alpha software. Bloodgauge is suited for indie projects, staging or internal tools, and benchmarking. Terminate HTTPS in front of Bloodgauge with Caddy, Nginx, or Cloudflare Tunnel, and keep backups of your SQLite file.
>
> **Old events are deleted.** By default Bloodgauge deletes events older than 90 days. Set `BLOODGAUGE_RETENTION_DAYS` to keep them longer (`0` keeps everything).

Bloodgauge is an independent project. It is not made by, or connected to, PostHog.

## Highlights

- **Single native binary:** `5.9 MB` release binary on macOS Apple Silicon (zero Node, JVM, Python, ClickHouse, Kafka, or Redis required).
- **Works with PostHog SDKs for the basics:** events, identify, and on/off feature flags. See the [compatibility matrix](#compatibility-matrix-v1) for what is missing. Tested with `posthog-node` 6.15.0 on Linux (`scripts/test_posthog_node.mjs`). That version uses Capture V1 `/i/v1/analytics/events` over gzip and `/flags/`. The server also accepts the classic `/capture/`, `/e/`, `/batch/`, `/i/v0/e/`, `/identify`, and `/decide/?v=3`.
- **Low memory footprint:** `7.41 MB` idle server RSS.
- **Fast analytics primitives:** `sketch.HyperLogLog` for DAU/WAU/MAU, `bitmap.Roaring` for cohort retention and funnel candidate pruning, `cache.Cache` for in-memory feature flags, `ratelimit.AtomicLimiter` for GCRA rate limiting, and `metrics.Registry` for Prometheus `/metrics`.
- **Embedded dashboard:** 6 views (Overview, Funnels, Retention, Live Events & Persons, Feature Flags, Setup Wizard) served directly from the binary with zero external CDN requests.
- **Built-in stdio MCP server:** `bloodgauge mcp` exposes 6 tools, with `set_flag` gated behind `--allow-write`.
- **Property-tested queue:** `blood test` includes a `verify` property test with 16 random runs for the queue limit and duplicate events.

## Measured Benchmarks (Apple Silicon)

Most numbers come from `./build/bloodgauge bench --events 1000000 --users 50000 --seed 1` on macOS arm64. Memory numbers come from `ps` and `/usr/bin/time -l`. The live HTTP row was measured on the maintainer's Mac. On a 4-core Linux server (Intel Xeon, 2.1 GHz), `scripts/bench_http.py` measured about `14,000 events/sec`, with all 50,000 events saved.

| Metric | Measured Value |
|---|---|
| Release binary size | `5.9 MB` |
| Idle HTTP server RSS | `7.41 MB` (`7,584 KB`) |
| 1M-event ingest throughput (50k users) | `22,545 events/sec` (`44,357 ms`) |
| Live HTTP `/batch/` throughput (50k events, 500/batch) | `23,069 events/sec` (`31.59 MB` peak server RSS, `7.69 MB` idle RSS) |
| DAU/WAU/MAU sketch query (30d) | `1.65 ms` (approx `12,476` vs exact `12,500`, error `0.19%`) |
| 4-week cohort retention query | `0.71 ms` |
| Feature flag eval p95 (one cached flag, without HTTP) | `0.375 us` |
| Exact 4-step funnel query (1M events, `50000 -> 49996 -> 49496 -> 41396`) | `589.15 ms` |
| SQLite DB size (1M events, with covering funnel index) | `278,769,664 bytes` (`265.9 MB`) |
| Peak RSS during in-process 1M-event bench generator + SQLite page cache | `218.6 MB` (`229,228,544 bytes`) |

## Quick Start

1. Install Blood with the steps in its [Get started guide](https://github.com/anomalyco/blood#get-started). This project pins Blood `0.0.25`, and `blood` offers to download that version if you have another one.
2. Build and start Bloodgauge from this folder:

```sh
# Get the Blood packages (needed once, or the build fails)
blood pkg fetch

# Build the release binary
blood build bloodgauge.main --release -o build/bloodgauge

# Start on loopback (behind Caddy/Nginx/Cloudflare for TLS)
# Keep the admin password: you need it to open the dashboard
export BLOODGAUGE_ADMIN_TOKEN="$(openssl rand -hex 24)"
echo "Admin password: $BLOODGAUGE_ADMIN_TOKEN"
./build/bloodgauge serve \
  --host 127.0.0.1 --port 8080 --db bloodgauge.db

# Run the built-in MCP server (read-only by default)
./build/bloodgauge mcp --db bloodgauge.db

# Allow MCP set_flag writes explicitly
./build/bloodgauge mcp --db bloodgauge.db --allow-write

# Reproduce the benchmark
./bench --events 1000000 --users 50000
```

The server does not start without `BLOODGAUGE_ADMIN_TOKEN`. For a quick test on your own computer, `serve --no-auth` runs without a password. Never use `--no-auth` behind Caddy, Nginx, or a tunnel, because then anyone can read your data.

## Point Your Existing PostHog SDK

Each new database gets its own random project key. The server prints it at start, and the Setup Wizard in the dashboard shows it. Use it in place of `YOUR_PROJECT_KEY`.

```js
import { PostHog } from 'posthog-node'

const client = new PostHog('YOUR_PROJECT_KEY', {
  host: 'http://127.0.0.1:8080',
})
```

```js
import posthog from 'posthog-js'

posthog.init('YOUR_PROJECT_KEY', {
  api_host: 'http://127.0.0.1:8080',
  person_profiles: 'identified_only',
})
```

## Compatibility Matrix (v1)

| Feature | Status |
|---|---|
| `POST /capture/`, `/e/`, `/i/v0/e/`, `/batch/` (JSON, gzip, base64 form) | Supported |
| `POST /i/v1/analytics/events` (PostHog Capture V1, gzip) | Supported |
| `POST /identify`, `$identify`, `$set`, `$set_once` | Supported |
| `POST /flags/?v=2`, `POST /decide/?v=3` (on/off flags with rollout % and property filters) | Supported |
| `GET /health`, `GET /metrics` (Prometheus) | Supported |
| Trends (DAU/WAU/MAU), Funnels, Retention | Supported |
| Property breakdowns | Newest 20,000 matching events |
| Live events (SSE) | Checks every 3 seconds, up to 20 events each time |
| CSV/NDJSON export | Newest 500 events |
| Embedded 6-view web dashboard (no external CDNs) | Supported |
| Built-in stdio MCP server (6 tools, `--allow-write` gate) | Supported |
| `alias()` / `$create_alias`, group analytics | Not supported yet |
| Flags with more than two versions (multivariate), local flag evaluation | Not supported yet |
| PostHog HTML snippet (`array.js`) | Not supported yet (use the npm package) |
| Session replay video blobs | Deferred |
| Full HogQL SQL dialect | Deferred |
| Multi-node clustering / ClickHouse | Out of scope (single-node) |
| Built-in TLS termination / OAuth SSO | Out of scope (use Caddy/Nginx/Cloudflare) |

## Security Defaults

- Plain HTTP on `127.0.0.1:8080` by default; `Caddyfile` and `Dockerfile` included for TLS reverse proxy deployment.
- The server refuses to start if `BLOODGAUGE_ADMIN_TOKEN` is unset. `--no-auth` turns this off, and only on `127.0.0.1`.
- Each new database gets a random project key.
- Admin routes enforce constant-time token comparison (`std.crypto.ct_eq`) via `Authorization: Bearer` or `HttpOnly; SameSite=Lax` cookie.
- Untrusted HTTP/JSON keys use `std.SecureMap` (SipHash) instead of `std.Map`.
- Default `2 MB` payload cap (`413`), GCRA rate limiting (`429`), and configurable `BLOODGAUGE_RETENTION_DAYS` (default `90`).
- Bloodgauge does not store the IP address of a request and sends no telemetry. Event properties are saved as sent, so an IP address that your app puts in a property is saved.

## Tests

```sh
blood check --all-errors
blood test
python3 scripts/test_http_e2e.py ./build/bloodgauge
python3 scripts/test_mcp_e2e.py ./build/bloodgauge
python3 scripts/test_regressions_e2e.py ./build/bloodgauge

# Real posthog-node package (needs Node 22.22 or later)
npm install --no-save --ignore-scripts posthog-node@6.15.0
node scripts/test_posthog_node.mjs ./build/bloodgauge

# Live HTTP speed
python3 scripts/bench_http.py ./build/bloodgauge
```

## License

MIT License. See [LICENSE](LICENSE).
