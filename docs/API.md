# API spec

Due T+1:15.

We run our checks from this file, so write it for someone who can't ask you. `brief/2-build-spec.md` (section API) lists what it has to cover.

## Gateway API

Final scope: features 1–7 are implemented. Safety filters
are accepted as configuration but not enforced. Only the
slow and flaky stub tools are implemented.

The gateway and stub service preserve a nonempty `X-Request-ID` header when provided and generate a UUID otherwise. Both return the ID in the `X-Request-ID` response header.

Agent calls require:
- X-Agent-ID: agent identity which required for invoke and get call. Caller defined string.
- Idempotency-Key: unique key per logical call, scoped to the agent.
Registry and permission endpoints are trusted administrative endpoints for this exercise.

### GET /health

Response (200):

```json
{"status": "ok", "database": "ok"}
```
If the database is unavailable, return HTTP 503 with `{"error":{"code":"unavailable","message":"Database unavailable"}}`.

### POST /tools
Registere a tool.

| Field | Type | Required | Default |
|---|---|---|---|
| name | string | Yes | — |
| url | string (HTTP/HTTPS) | Yes | — |
| input_schema | object | Yes | — |
| output_schema | object | No | {"type": "object"} |
| timeout_seconds | number > 0 | No | Env default (5s) |
| max_concurrency | integer > 0 | No | 5 |
| supports_idempotency | boolean | No | false |
| filters | string[] | No | [] |

Available filters:

- `url_guard`: reject unsafe input URLs.
- `input_injection`: SQL, shell and traversal checks.
- `pii_masking`: mask emails and phone numbers.
- `output_injection`: block suspicious prompt instructions.

Example:

```json
{
  "name": "hostile",
  "url": "http://tools:8001/hostile",
  "input_schema": {
    "type": "object",
    "properties": {
      "url": {"type": "string"}
    },
    "required": ["url"]
  },
  "filters": ["url_guard", "output_injection"],
  "supports_idempotency": true
}
```
201: returns registered tool with ID and defaults.
409: duplicate name. 
422: invalid configuration/schema/filter.

### GET /tools

Returns 200 with registered tool configurations, excluding credentials.

### PUT /agents/{agent_id}/permissions

Request:
```json
{"tools": ["tool_A", "tool_B"]}
```

Returns 200 with the updated permissions, for example:

```json
{"agent_id": "agent-1", "tools": ["tool_A", "tool_B"]}
```

Create the agent if needed and replace its existing permissions atomically. An empty array revokes all permissions. Unknown tools return 404 without changing existing permissions.

### POST /tools/{tool_name}/invoke

`tool_name` is the registered tool name, not its database ID.

Required headers: `X-Agent-ID`, `Idempotency-Key`.

Body: `input` (required object matching the registered input schema).

Example: `POST /tools/slow/invoke`

```json
{"input": {"delay": 1}}
```

200:

```json
{
  "call_id": "random_uuid",
  "status": "succeeded",
  "result": {"message": "completed"},
  "attempts": 1
}
```
- Same agent/key/tool/input: replay original status and response.
- In-flight duplicate: wait for original result.
- Different input or tool with same key: 409.
- Wait deadline exceeded: 202 with call_id and current status; poll GET /calls/{call_id}.
- Duplicates do not consume quota or execute again.

### GET /calls/{call_id}

`call_id` is a UUID. `X-Agent-ID` required.

Example: `GET /calls/random_uuid`

200: call_id, status, attempts, plus result or error and original HTTP status when terminal.

Statuses: pending, running, succeeded, failed, unknown.

404: unknown call. 403: caller is not the owner.

### GET /audit/verify

No parameters. Returns 200 with verification result.

```json
{"ok": true, "checked": 100}
```

Or:

```json
{
  "ok": false,
  "broken_sequence": 42,
  "reason": "hash_mismatch"
}
```

### Errors

Common response:

{"error": {"code": "tool_busy", "message": "Tool is busy"}}

- 400: malformed request or blocked input
- 403: permission denied
- 404: tool or call not found
- 409: idempotency conflict or duplicate tool
- 413: request too large
- 422: schema validation failure
- 429: rate limit exceeded
- 502: downstream failure, unsafe output or unknown outcome
- 503: tool busy, circuit open or service unavailable
- 504: downstream timeout

Terminal execution errors also include call_id,
status and attempts.

## Tool contract

Gateway sends POST to the registered URL with:

- Content-Type: application/json
- X-Request-ID: request tracing ID
- X-Call-ID: persistent call ID
- Idempotency-Key: persistent call ID, unchanged across retries

Body contains tool input directly, without the outer input envelope.

Stub base URL: `http://tools:8001`

| Endpoint | Input | Output/behavior |
|---|---|---|
| /slow | delay: number, optional, default 1, range 0–10s | Delayed success |
| /flaky | {} | Success or 5xx, default failure rate 30% |
| /personal-data | {} | Fake name, email, phone |
| /hostile | url: required string | Normal or hostile output |
| /destructive | record_id: required string | Simulated deletion |

Example downstream request to /slow:

```json
{"delay": 1}
```

Success (200):

```json
{"message": "completed"}
```

Successful responses are JSON objects. Retry transient 5xx, connection errors and timeouts when safe. No retries on 4xx.

Idempotent tools deduplicate by call ID.

`GET /slow/count` returns the number of accepted downstream executions, including calls that later time out.

```json
{"count": 1}
```

The counter resets on stub service restart.

Flaky tool supports optional query parameters:

- `fail_first`: number of initial failures per call ID. If omitted, failure rate is 30%.
- `failure_status`: HTTP error status (400–599), default 503.
- `delay`: successful response delay (0–10s), default 0.

Example: `/flaky?fail_first=2` fails twice before succeeding.

`GET /stats/{call_id}` returns downstream request timestamps (Unix seconds) and the durable execution count.

`GET /slow/concurrency` returns active and peak requests since stub startup.

`PUT /flaky/failure-rate?rate=1` sets the failure probability
(0–1). Explicit fail_first overrides this setting.

## Changelog

- Clarified schema support, tool identifiers and permission replacement behavior. Added /slow/count for testing.
- Added flaky tool test controls and per-call execution statistics.
- Added stub concurrency statistics and failure-rate control.