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
Each new call makes one HTTP attempt. The gateway stores the outcome by agent and
idempotency key. Matching duplicates wait up to two seconds for a result, then
receive HTTP 202 and a call ID for `GET /calls/{call_id}`. Completed calls replay
their original response. An interrupted call can remain running until crash
recovery is implemented.

Use `docker compose logs -f gateway tools` to see JSON request logs. Stop the
services with `docker compose down`. PostgreSQL data persists in a named volume.

Compose supplies local defaults. Override them in the shell or a local `.env`
file before starting the services.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql://gateway:gateway@db:5432/gateway` | Local Compose database |
| `TIMEOUT_SECONDS` | `5` | Downstream tool timeout |
| `RETRY_COUNT` | `2` | Future retries after the initial attempt |
| `RATE_LIMIT` | `10` | New calls per agent and tool in each fixed database-clock minute |

## How to test

```sh
docker compose run --rm --build tests
```

This runs pytest with HTTPX against the Compose services. Integration tests use
unique names and remove their own rows via `DATABASE_URL`. Avoid other slow calls
while testing because the execution counter is shared. Re-run the startup command after changing application
code to refresh the running containers.
