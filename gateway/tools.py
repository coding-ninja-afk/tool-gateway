import asyncio

from pydantic import BaseModel, Field
from fastapi import FastAPI

from request_logging import log_request

app = FastAPI()
app.state.executions = 0
app.middleware("http")(log_request)


@app.get("/health")
async def health():
    return {"status": "ok"}


class SlowInput(BaseModel, extra="forbid"):
    delay: float = Field(default=1, ge=0, le=10)


@app.post("/slow")
async def slow(body: SlowInput):
    app.state.executions += 1
    await asyncio.sleep(body.delay)
    return {"message": "completed"}


@app.get("/slow/count")
async def slow_count():
    return {"count": app.state.executions}
