# Agent Tool Gateway

## How to run

Run these commands from the `gateway/` directory with Docker Compose installed.

```sh
docker compose up --build --wait
```

This starts PostgreSQL 16 and two single-worker FastAPI services in the background.
The [gateway health check](http://localhost:8000/health) runs `SELECT 1` through
the asyncpg pool with a 3-second deadline and returns `{"status":"ok","database":"ok"}` or HTTP 503.
The gateway runs `schema.sql` at startup, including on existing volumes. PostgreSQL
must be available at startup. Register tools, replace agent permissions and invoke
the [slow stub](http://localhost:8001/slow/count) using the [API reference](../docs/API.md).
The gateway stores the outcome by agent and
idempotency key. Matching duplicates wait up to two seconds for a result, then
receive HTTP 202 and a call ID for `GET /calls/{call_id}`. Completed calls replay
their original response.

Run one gateway process per database schema. At startup it resumes pending calls.
For interrupted running calls it requires downstream deduplication and a remaining
attempt, otherwise it records `unknown`. The attempt limit is saved at admission.
Connection setup failures can be retried for all tools. Retries after 5xx responses
or ambiguous transport failures require `supports_idempotency=true`. Without that
guarantee, a 5xx response or timeout ends the call as `unknown` and returns HTTP
502 with `unknown_outcome`. Exhausted timeout retries return HTTP 504. The tool
may have completed its action even if the gateway never received a response.
Backoff starts at 100 ms and doubles after each failure.

### Concurrency and circuit breakers

Each tool has its own in-process limit (default five). New calls over the limit
receive HTTP 503 with `tool_busy`. Duplicates wait or replay even at capacity.
Three downstream failures without a success open the circuit for five seconds.
HTTP 4xx responses do not count toward that threshold. After cooldown, one
probe can run. Success closes the circuit. Other calls receive HTTP 503 with
`circuit_open` while the circuit is open or the probe is running.

Retries and recovered calls check both controls before recording an attempt.
If blocked, they finish with 503 and retain the previous attempt count. Slots
are released before backoff. Restarting clears local slots and breaker state.
Remote work can outlive a gateway timeout or crash.

The stub exposes `GET /slow/concurrency` for active and peak requests since
startup. Set `PUT /flaky/failure-rate?rate=1` to force failure and `rate=0` to
restore success. An explicit `fail_first` overrides this setting.

### Audit history

[`GET /audit/verify`](http://localhost:8000/audit/verify) checks the SHA-256 chain
and its stored head in one database snapshot. Each new attempt after the first
records a retry. Each completed call records one terminal event, including
failures and unknown outcomes. Replays reuse that event. Rejections record a
reason without reserving a call ID.

The audit copy masks input strings, sensitive fields and large integers, and
scrubs email and phone patterns from identifiers and field names. It omits raw
tool results, headers and error messages. These heuristics can miss personal
data. The operational calls table still holds the original input and response
for recovery and replay. Audit events survive deletion of operational rows.
Someone able to rewrite the entire chain and head can defeat verification.

The stubs store completed effects by call UUID in PostgreSQL. The slow stub delays
its first acknowledgement after recording the effect. The flaky stub fails 30%
of requests by default. Register `http://tools:8001/flaky?fail_first=2` for two
503s then success per call ID. Set `failure_status=400` to test a permanent error,
or `fail_first=0&delay=1` to delay every successful response by one second.
`GET /stats/{call_id}` on port 8001 returns request timestamps and execution count.

Use `docker compose logs -f gateway tools` to see JSON request logs. Stop the
services with `docker compose down`. PostgreSQL data persists in a named volume.

Compose supplies local defaults. Override them in the shell or a local `.env`
file before starting the services.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql://gateway:gateway@db:5432/gateway` | Local Compose database |
| `TIMEOUT_SECONDS` | `5` | Total HTTP deadline per attempt |
| `RETRY_COUNT` | `2` | Maximum retries after the initial attempt |
| `RATE_LIMIT` | `10` | New calls per agent and tool in each fixed database-clock minute |

## How to test

```sh
docker compose run --rm --build tests
```

This runs pytest with HTTPX against the Compose services. Integration tests use
unique names and remove their own rows via `DATABASE_URL`. Avoid other slow calls
while testing because the execution counter is shared. Re-run the startup command after changing application
code to refresh the running containers.

## Decisions and trade-offs

- PostgreSQL for durable state and atomic admission without Redis.
- Fixed-window rate limiting for simplicity, accepting boundary bursts.
- Downstream idempotency for safe retries and crash recovery.
- Single-worker concurrency controls to avoid distributed coordination.
- Serialized audit writes for chain consistency, at the cost of throughput.

## What I cut, and why

- Safety filters and remaining stub tools: prioritized correctness of the core execution flow.
- Background calls, webhooks, human approval and credential management: time constraint.
- Audit pagination and incremental verification: full-chain verification is sufficient for the current scope.
- Performance target: prioritized functional and concurrency tests.

## Performance numbers

- 50 concurrent requests: 10 successful, 40 rate-limited.
- 20 concurrent slow requests: peak downstream concurrency of 5.
- 44 integration and unit tests passed.

The sustained 200 requests/sec benchmark was not performed. No throughput or p95 latency claims.

## What I'd do before production

- Implement the complete input/output safety filter pipeline.
- Add real authentication, administrative authorization and encrypted credentials.
- Protect stored inputs and responses with appropriate encryption and retention policies.
- Add distributed execution ownership and concurrency controls.
- Use externally protected audit checkpoints.
- Add load testing, metrics and operational alerting.