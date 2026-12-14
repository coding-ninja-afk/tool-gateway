import asyncio
import os
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from request_logging import log_request

DATABASE_URL = os.environ["DATABASE_URL"]
DB_HEALTH_TIMEOUT_SECONDS = 3
TIMEOUT_SECONDS = float(os.getenv("TIMEOUT_SECONDS", "5"))
RETRY_COUNT = int(os.getenv("RETRY_COUNT", "2"))
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "10"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with asyncpg.create_pool(DATABASE_URL, min_size=0, max_size=10) as pool:
        app.state.pool = pool
        yield


app = FastAPI(lifespan=lifespan)
app.middleware("http")(log_request)


@app.get("/health")
async def health(request: Request):
    try:
        async with asyncio.timeout(DB_HEALTH_TIMEOUT_SECONDS):
            await request.app.state.pool.fetchval("SELECT 1")
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
        return JSONResponse(
            status_code=503,
            content={"error": {"code": "unavailable", "message": "Database unavailable"}},
        )
    return {"status": "ok", "database": "ok"}
