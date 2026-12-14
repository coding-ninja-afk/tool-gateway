import asyncio
import os
import random
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import asyncpg
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from request_logging import log_request


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1) as pool:
        await pool.execute("""
            CREATE TABLE IF NOT EXISTS stub_calls (
                call_id uuid PRIMARY KEY,
                received_at timestamptz[] NOT NULL,
                completed boolean NOT NULL DEFAULT false
            )
        """)
        app.state.pool = pool
        yield


app = FastAPI(lifespan=lifespan)
app.state.executions = 0
app.state.active = 0
app.state.peak = 0
app.state.failure_rate = 0.3
app.middleware("http")(log_request)


@app.get("/health")
async def health():
    return {"status": "ok"}


async def run_stub(call_id, fail_first=0, failure_status=503, failure_rate=0):
    call_id = call_id or uuid4()
    row = await app.state.pool.fetchrow(
        """INSERT INTO stub_calls (call_id, received_at) VALUES ($1, ARRAY[clock_timestamp()])
           ON CONFLICT (call_id) DO UPDATE
           SET received_at = array_append(stub_calls.received_at, clock_timestamp())
           RETURNING cardinality(received_at) AS attempts, completed""",
        call_id,
    )
    if not row["completed"]:
        if row["attempts"] <= fail_first or random.random() < failure_rate:
            raise HTTPException(failure_status, "Simulated failure")
        # The durable effect is recorded before delaying the HTTP acknowledgement.
        executed = await app.state.pool.fetchval(
            """UPDATE stub_calls SET completed=true
               WHERE call_id=$1 AND NOT completed RETURNING true""", call_id,
        )
        if executed:
            return True
    return False


class SlowInput(BaseModel, extra="forbid"):
    delay: float = Field(default=1, ge=0, le=10)


@app.post("/slow")
async def slow(body: SlowInput, x_call_id: UUID | None = Header(None)):
    app.state.active += 1
    app.state.peak = max(app.state.peak, app.state.active)
    try:
        if await run_stub(x_call_id):
            app.state.executions += 1
            await asyncio.sleep(body.delay)
        return {"message": "completed"}
    finally:
        app.state.active -= 1


@app.get("/slow/concurrency")
async def slow_concurrency():
    return {"active": app.state.active, "peak": app.state.peak}


@app.get("/slow/count")
async def slow_count():
    return {"count": app.state.executions}


@app.put("/flaky/failure-rate")
async def set_failure_rate(rate: float = Query(ge=0, le=1)):
    app.state.failure_rate = rate
    return {"failure_rate": rate}


@app.post("/flaky")
async def flaky(
    x_call_id: UUID | None = Header(None),
    fail_first: int | None = Query(None, ge=0),
    failure_status: int = Query(503, ge=400, le=599),
    delay: float = Query(0, ge=0, le=10),
):
    await run_stub(x_call_id, fail_first or 0, failure_status,
                   app.state.failure_rate if fail_first is None else 0)
    await asyncio.sleep(delay)
    return {"message": "completed"}


@app.get("/stats/{call_id}")
async def stats(call_id: UUID):
    row = await app.state.pool.fetchrow(
        "SELECT received_at, completed FROM stub_calls WHERE call_id=$1", call_id,
    )
    if not row:
        raise HTTPException(404, "Unknown call")
    return {"attempts": [t.timestamp() for t in row["received_at"]],
            "executions": int(row["completed"])}
