# Agent Tool Gateway

## How to run

Run these commands from the `gateway/` directory with Docker Compose installed.

```sh
docker compose up --build --wait
```

This starts PostgreSQL 16 and two single-worker FastAPI services in the background.
The [gateway health check](http://localhost:8000/health) runs `SELECT 1` through
the asyncpg pool with a 3-second deadline and returns `{"status":"ok","database":"ok"}` or HTTP 503.
The [stub service](http://localhost:8001/health) currently exposes only its health
check. Tool behavior and gateway features are pending.

Use `docker compose logs -f gateway tools` to see JSON request logs. Stop the
services with `docker compose down`. PostgreSQL data persists in a named volume.

Compose supplies local defaults. Override them in the shell or a local `.env`
file before starting the services.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql://gateway:gateway@db:5432/gateway` | Local Compose database |
| `TIMEOUT_SECONDS` | `5` | Downstream tool timeout |
| `RETRY_COUNT` | `2` | Future retries after the initial attempt |
| `RATE_LIMIT` | `10` | Future calls per minute per agent and tool |

## How to test

```sh
docker compose run --rm --build tests
```

This runs pytest with HTTPX against the Compose services. It checks both health
responses and request IDs. Re-run the startup command after changing application
code to refresh the running containers.
