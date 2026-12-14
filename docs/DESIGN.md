# Design note

Due T+0:45. One page; bullets are fine. Update it at the end and say where you changed your mind. Copy in any chat answer you relied on.

## 1. Data model

- tools: name, URL, input/output schema, runtime settings, filters.
- agents / agent_permissions: agent identity and allowed tools.
- rate_limits: agent, tool, window, count.
- calls: agent, tool, idempotency key, input (JSONB), status, attempts, max_attempts, result, timestamps.
- audit_events: sequence, call ID, event data, previous hash, current hash.
- audit_head: latest sequence and hash.

## 2. Rate limit

- Fixed one-minute window, 10 calls per agent/tool.
- Atomic conditional upsert in Postgres using database time. No in-memory counters.
- Reserve the idempotency key and consume quota in the same transaction.
- Duplicates and retries don't consume additional quota.
- Fixed window is simpler but allows bursts around window boundaries.

## 3. No double runs

- Unique constraint on (agent_id, idempotency_key).
Same key and input: return stored result or wait for the running call. Different input: 409.
- States: pending, running, succeeded, failed, unknown.
- Persist state and attempt count before calling the tool.
- Compare tool ID and input using PostgreSQL JSONB equality instead of a separate request hash.
- Pass call ID downstream for deduplication. Recover pending calls after restart; retry interrupted calls only when downstream deduplication is supported. Otherwise mark unknown.
- Gateway alone cannot guarantee exactly-once external execution.

## 4. Audit chain

- SHA-256 of canonical event data and previous hash.
- Lock audit_head when appending to prevent concurrent writers from forking the chain.
- Save terminal call state and audit event in the same transaction.
- Verify sequence, hashes and chain head from a consistent snapshot.
- Mask PII before storing audit data. Never log credentials.
- Global chain may become a write bottleneck. Not tamper-proof against full database access.

## 5. Concurrency

- Per-tool in-memory limit. Reject excess calls with 503 rather than queue.
- Release slots in finally; restart clears local slots.
- Circuit breaker: closed/open/half-open, one recovery probe.
- Every retry acquires a slot and checks the breaker.
- Retry 5xx, connection errors and timeouts when safe, with exponential backoff. No retries on 4xx.
- No open DB transactions during HTTP calls.
- Remote execution may survive a local timeout or crash; strict remote limits need tool cooperation.

## 6. Safety filters

- Limit body size and JSON depth early.
- Configurable input/output filters per tool. Fail closed and audit changes/blocks.
- Input: URL guard, SQL/shell/traversal patterns.
- Output: size, schema, email/phone masking, prompt injection checks.
- Regex checks are heuristic. DNS checks alone don't prevent rebinding.

## 7. Order of checks

- Size/depth - identity - tool lookup - permission - schema - input filters - idempotency.
- Existing call: replay/wait.
- New call: concurrency/breaker admission - atomic key/quota reservation - persist running state.
- Execute/retry - output filters - save result + audit - respond.
- Audit rejected requests too.

## 8. Features 9–13

- Async: durable jobs, polling, signed webhook outbox with delivery IDs.
- Approval: additional call state, approver and expiry.
- Credentials: encrypted per-tool credentials, rotation.
- Audit scale: cursor pagination, protected checkpoints.
- Performance: concurrent load test, latency and memory measurements.

## 9. Not building

- No UI, real authentication, Redis, ORM.
- Single-worker and trusted registry assumption.
- Cut features 8-13 due to time constraints.
- Tail-deletion detection is implemented, but the full audit-at-scale feature is not done.

## Changes during the day

- Initial design.
- Used JSONB equality instead of a separate request hash to simplify idempotency comparison.
- Persist max_attempts at admission to preserve the retry budget across restarts.

## What I've proven

- Tool registry - 4 points.
- Policy engine - 10 points.
- Idempotency - 10 points.
- Retries - 6 points.
- Crash safety - 10 points.
- Tamper-evident audit log - 10 points.
- Concurrency controls - 10 points.

Total: 60/100. 44 tests passed.