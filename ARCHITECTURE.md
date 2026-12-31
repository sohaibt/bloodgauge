# Bloodgauge Architecture

Bloodgauge is a single-binary, PostHog-compatible product analytics, funnel, retention, and feature-flag engine written in Blood `0.0.25`.

## Module Layout

- `pkg/core` (`bloodgauge.core`):
  - `types.blood`: Shared event, person, funnel, retention, overview, and feature-flag data structures.
  - `security.blood`: Constant-time token comparison (`std.crypto.ct_eq`), deterministic flag bucketing (`std.hash.Xxh64`), `std.SecureMap` helpers, payload limits, and loopback checks.
  - `decode.blood`: PostHog payload decoding for raw JSON, gzip (`std.compress.gzip`), and base64 form-encoded (`std.enc.base64_decode_vec`) bodies, plus `/capture/`, `/e/`, `/batch/`, `/identify`, `/flags/`, and `/decide/` normalization.
  - `db.blood`: SQLite WAL storage layer (`bsqlite` + `sql` + `sql.sqlite`), automatic schema migration, idempotent `event_uuid` deduplication, person/distinct_id merge logic, retention pruning, and `daily_sketches` persistence.
  - `batcher.blood`: Bounded async write-behind batcher flushing on size (1,000 events) or interval (250 ms), with crash-safe drain on `SIGINT`/`SIGTERM`.
  - `analytics.blood`: `sketch.HyperLogLog` daily cardinality sketches (DAU/WAU/MAU), `bitmap.Roaring` compressed person-ID bitmaps for multi-step funnels and cohort retention with exact ordered timestamp verification, property breakdowns, and CSV/NDJSON export (`csv`).
  - `flags.blood`: Deterministic percentage-rollout and property-filter feature-flag engine backed by `cache.Cache` with immediate invalidation on API updates. The server also reloads all flags once a second, so changes made by `bloodgauge mcp` reach live traffic.
  - `core_tests.blood`: Unit tests, exact SQL vs bitmap accuracy checks, and a `verify` property test for the queue limit and idempotent deduplication.
- `pkg/mcp` (`bloodgauge.mcp`):
  - `server.blood`: Built-in stdio MCP server (`mcp`, `mcp.stdio`, `jsonrpc`) exposing `get_overview`, `run_funnel`, `get_retention`, `query_events`, `list_flags`, and write-gated `set_flag`.
- `pkg/bench` (`bloodgauge.bench`):
  - `runner.blood`: Deterministic dataset generator and reproducible benchmark runner (`--events`, `--users`, `--seed`, `--markdown`, `--json-out`).
- `app` (`bloodgauge`):
  - `main.blood`: CLI dispatcher (`serve`, `mcp`, `bench`, `--version`, `--help`).
  - `server.blood`: `http` server implementing PostHog-compatible routes, GCRA rate limiting (`ratelimit`), Prometheus metrics (`metrics`), recent events over SSE (`/api/v1/stream`, one batch of up to 20 for each reconnect), admin API with constant-time `BLOODGAUGE_ADMIN_TOKEN` auth, and signal-aware shutdown drain (`std.sys.Signals`).
  - `dashboard.blood`: Embedded single-binary web dashboard (Overview, Funnels, Retention, Live Events & Persons, Feature Flags, Setup Wizard) with zero external CDN fetches and responsive desktop/mobile layout.

## Data Flow

1. PostHog SDKs (`posthog-js`, `posthog-node`, `posthog-python`) send HTTP requests to `/capture/`, `/e/`, `/batch/`, `/identify`, `/flags/?v=2`, or `/decide/?v=3`.
2. The HTTP handler enforces payload cap (`413`), GCRA rate limit (`429`), CORS headers, and decompresses/decodes gzip or base64 payloads.
3. Events are pushed into the bounded write-behind batcher.
4. Every 250 ms, when 1,000 events are queued, or on `SIGINT`/`SIGTERM`, the batcher first resolves or creates `persons` and `distinct_ids` (handling `$identify`, `$set`, `$set_once`), and leaves out events with an unknown project key. It then commits a single SQLite WAL transaction that:
   - inserts events with `INSERT OR IGNORE` on `event_uuid`,
   - updates per-`(project_id, day_ymd, event_name)` `sketch.HyperLogLog` and `bitmap.Roaring` indexes.
5. Feature-flag evaluations read from `cache.Cache` and compute deterministic hash buckets in memory. If a request sends no person properties, the server saves the queue and reads the stored ones from SQLite.
6. The embedded dashboard and stdio MCP server read from the same SQLite WAL database and pre-aggregated indexes.

## Security Model

- All maps keyed by untrusted HTTP headers, query strings, event names, or JSON property keys use `std.SecureMap` (SipHash), never `std.Map`.
- Admin UI and write endpoints require `BLOODGAUGE_ADMIN_TOKEN` (constant-time `std.crypto.ct_eq`, `HttpOnly; SameSite=Lax` cookie after login).
- The server refuses to start on any address if `BLOODGAUGE_ADMIN_TOKEN` is unset, because a loopback bind behind a proxy is public too. `--no-auth` turns this off for loopback binds only.
- Each new database gets a random project key. The key of every event is checked before it enters the queue.
- Plain HTTP only; terminate HTTPS with Caddy (`Caddyfile`), Nginx, or Cloudflare Tunnel.
- The IP address of a request is not stored. Event properties are saved as sent. Configurable `BLOODGAUGE_RETENTION_DAYS` (default 90 days) prunes old events automatically.
