import asyncio
import json
import os
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

import asyncpg
import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, HttpUrl, field_validator
from referencing.exceptions import Unresolvable

import audit
import calls
from controls import Rejected, ToolControl
from request_logging import log_request
from schemas import check_schema, constraint_message, validator

DATABASE_URL = os.environ["DATABASE_URL"]
DB_HEALTH_TIMEOUT_SECONDS = 3
TIMEOUT_SECONDS = float(os.getenv("TIMEOUT_SECONDS", "5"))
RETRY_COUNT = int(os.getenv("RETRY_COUNT", "2"))
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "10"))
if RETRY_COUNT < 0:
    raise ValueError("RETRY_COUNT must be nonnegative")
if RATE_LIMIT < 1:
    raise ValueError("RATE_LIMIT must be positive")


async def configure_connection(conn):
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with asyncpg.create_pool(DATABASE_URL, min_size=0, max_size=10, init=configure_connection) as pool:
        await pool.execute(Path(__file__).with_name("schema.sql").read_text())
        app.state.pool = pool
        app.state.controls = {}
        async with httpx.AsyncClient() as client:
            app.state.client = client
            # Snapshot before serving requests so recovery never picks up new calls.
            unfinished = await pool.fetch(
                """SELECT call_id FROM calls WHERE status IN ('pending', 'running')
                   ORDER BY created_at"""
            )
            async with asyncio.TaskGroup() as tasks:
                for row in unfinished:
                    tasks.create_task(execute(row["call_id"], str(row["call_id"])))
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


@app.get("/audit/verify")
async def verify_audit():
    return await audit.verify(app.state.pool)


async def reject(request, http_status, code, message, conn=None):
    event = dict(
        agent_id=request.headers.get("X-Agent-ID", ""),
        tool=request.path_params.get("tool_name", ""),
        payload=getattr(request.state, "audit_input", None),
        route=request.scope["route"].path, attempts=0, http_status=http_status, reason=code,
    )
    if conn is None:
        async with app.state.pool.acquire() as db, db.transaction():
            await audit.append(db, "rejected", **event)
    else:
        await audit.append(conn, "rejected", **event)
    return JSONResponse(status_code=http_status, content={"error": {"code": code, "message": message}})


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    if "tool_name" in request.path_params and isinstance(exc.body, dict):
        request.state.audit_input = exc.body.get("input")
    issue = exc.errors()[0]
    field = ".".join(map(str, issue["loc"]))
    malformed = issue["type"] == "json_invalid" or issue["loc"][0] == "header"
    if malformed:
        return await reject(request, 400, "malformed_request", f"{field}: {issue['msg']}")
    return await reject(request, 422, "schema_validation_failure", f"{field}: {issue['msg']}")


class Tool(BaseModel):
    name: str = Field(pattern=r"^[^/\s]+$")
    url: HttpUrl
    input_schema: dict
    output_schema: dict = {"type": "object"}
    timeout_seconds: float = Field(default=TIMEOUT_SECONDS, gt=0, strict=True, allow_inf_nan=False)
    max_concurrency: int = Field(default=5, gt=0, le=2147483647, strict=True)
    supports_idempotency: bool = Field(default=False, strict=True)
    filters: list[Literal["url_guard", "input_injection", "pii_masking", "output_injection"]] = []

    validate_schemas = field_validator("input_schema", "output_schema")(check_schema)

    @field_validator("url")
    @classmethod
    def reject_credentials(cls, url):
        if url.username or url.password:
            raise ValueError("Tool URL must not contain credentials")
        return url


@app.post("/tools", status_code=201)
async def register_tool(tool: Tool, request: Request):
    row = await app.state.pool.fetchrow(
        """INSERT INTO tools (name, url, input_schema, output_schema, timeout_seconds,
                              max_concurrency, supports_idempotency, filters)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
           ON CONFLICT (name) DO NOTHING RETURNING *""",
        tool.name, str(tool.url), tool.input_schema, tool.output_schema, tool.timeout_seconds,
        tool.max_concurrency, tool.supports_idempotency, tool.filters,
    )
    if row is None:
        return await reject(request, 409, "duplicate_tool", "Tool name already registered")
    return dict(row)


@app.get("/tools")
async def list_tools():
    return [dict(row) for row in await app.state.pool.fetch("SELECT * FROM tools ORDER BY id")]


class Permissions(BaseModel):
    tools: list[str]


@app.put("/agents/{agent_id}/permissions")
async def replace_permissions(agent_id: str, body: Permissions, request: Request):
    names = list(dict.fromkeys(body.tools))
    if not agent_id.strip():
        return await reject(request, 422, "schema_validation_failure", "Agent ID cannot be blank")
    async with app.state.pool.acquire() as conn, conn.transaction():
        rows = await conn.fetch("SELECT id FROM tools WHERE name = ANY($1::text[])", names)
        if len(rows) != len(names):
            return await reject(request, 404, "tool_not_found", "Unknown tool in permission list", conn)
        # Lock the agent row until commit so concurrent replacements cannot merge.
        await conn.execute("INSERT INTO agents VALUES ($1) ON CONFLICT DO NOTHING", agent_id)
        await conn.fetchval("SELECT agent_id FROM agents WHERE agent_id=$1 FOR UPDATE", agent_id)
        await conn.execute("DELETE FROM agent_permissions WHERE agent_id=$1", agent_id)
        await conn.executemany(
            "INSERT INTO agent_permissions (agent_id, tool_id) VALUES ($1, $2)",
            [(agent_id, row["id"]) for row in rows],
        )
    return {"agent_id": agent_id, "tools": names}


class Invocation(BaseModel):
    input: dict


@app.post("/tools/{tool_name}/invoke")
async def invoke(
    tool_name: str, body: Invocation, request: Request,
    x_agent_id: str = Header(pattern=r"\S"),
    idempotency_key: str = Header(pattern=r"\S"),
):
    request.state.audit_input = body.input
    tool = await app.state.pool.fetchrow(
        """SELECT t.*, p.agent_id IS NOT NULL AS allowed
           FROM tools t LEFT JOIN agent_permissions p ON p.tool_id=t.id AND p.agent_id=$2
           WHERE t.name=$1""",
        tool_name, x_agent_id,
    )
    if tool is None:
        return await reject(request, 404, "tool_not_found", "Unknown tool")
    if not tool["allowed"]:
        return await reject(request, 403, "permission_denied", "Agent cannot call this tool")

    try:
        issue = next(validator(tool["input_schema"]).iter_errors(body.input), None)
    except (Unresolvable, RecursionError):
        return await reject(request, 422, "schema_validation_failure", "Cannot resolve input schema")
    if issue:
        return await reject(request, 422, "schema_validation_failure", constraint_message(issue, "input"))

    pool = app.state.pool
    control = tool_control(tool)
    try:
        # Keep ownership through commit and dispatch, including cancellation.
        with ExitStack() as first_slot:
            call_id, dispatch = await calls.reserve(
                pool, x_agent_id, idempotency_key, tool["id"], body.input,
                RATE_LIMIT, RETRY_COUNT + 1, lambda: first_slot.enter_context(control.slot()),
            )
            if call_id is not None:
                return await execute(call_id, request.state.request_id, first_slot, dispatch)
    except calls.RateLimited:
        return await reject(request, 429, "rate_limit_exceeded", "Rate limit exceeded")
    except Rejected as exc:
        return await reject(request, 503, exc.code, exc.message)

    response = await calls.replay(pool, x_agent_id, idempotency_key, tool["id"], body.input)
    if response is None:
        return await reject(request, 409, "idempotency_conflict", "Key already used with another tool or input")
    return response


def tool_control(tool):
    controls = app.state.controls
    if tool["id"] not in controls:
        controls[tool["id"]] = ToolControl(tool["max_concurrency"])
    return controls[tool["id"]]


async def execute(call_id, request_id, first_slot=None, dispatch=None):
    pool = app.state.pool
    call = await pool.fetchrow(
        """SELECT c.status, c.input, c.attempts, c.max_attempts, t.url, t.id, t.max_concurrency,
                  t.timeout_seconds, t.supports_idempotency
           FROM calls c JOIN tools t ON t.id=c.tool_id WHERE c.call_id=$1""",
        call_id,
    )
    control = tool_control(call)
    attempts = call["attempts"]
    safe = call["supports_idempotency"]
    headers = {"X-Request-ID": request_id, "X-Call-ID": str(call_id),
               "Idempotency-Key": str(call_id)}

    async def failure(status, code, message, state="failed"):
        return await calls.finish(pool, call_id, status, {
            "call_id": str(call_id), "status": state, "attempts": attempts,
            "error": {"code": code, "message": message},
        })

    if call["status"] == "running" and (not safe or attempts >= call["max_attempts"]):
        return await failure(502, "unknown_outcome", "Interrupted tool call", "unknown")

    retry_reason = "interrupted"
    while attempts < call["max_attempts"]:
        if attempts:
            await asyncio.sleep(0.1 * 2 ** (attempts - 1))
        try:
            # Exit the slot before backoff, response persistence or replay.
            with ExitStack() as slots:
                if first_slot is None:
                    dispatch = slots.enter_context(control.slot())
                else:
                    slots.enter_context(first_slot.pop_all())
                    first_slot = None
                try:
                    attempts = await calls.start_attempt(pool, call_id, retry_reason)
                except (TimeoutError, ValueError) as exc:
                    # Do not route persistence errors through downstream retry handling.
                    raise RuntimeError("Could not persist attempt") from exc
                with dispatch:
                    async with asyncio.timeout(call["timeout_seconds"]):
                        response = await app.state.client.post(
                            call["url"], json=call["input"], headers=headers, timeout=None
                        )
                    response.raise_for_status()
                    result = response.json()
                    if not isinstance(result, dict):
                        raise ValueError("Expected a JSON object")
        except Rejected as exc:
            return await failure(503, exc.code, exc.message)
        except httpx.HTTPStatusError as exc:
            retry_reason = f"http_{exc.response.status_code}"
            if exc.response.is_server_error and not safe:
                return await failure(502, "unknown_outcome", "Tool outcome unknown", "unknown")
            if not exc.response.is_server_error or attempts >= call["max_attempts"]:
                return await failure(502, "downstream_failure", "Tool call failed")
        except (TimeoutError, httpx.TransportError) as exc:
            retry_reason = type(exc).__name__
            # A failed connection setup is safe to retry even without deduplication.
            if not safe and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                return await failure(502, "unknown_outcome", "Tool outcome unknown", "unknown")
            if attempts >= call["max_attempts"]:
                if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                    return await failure(504, "downstream_timeout", "Tool timed out")
                return await failure(502, "downstream_failure", "Tool connection failed")
        except (httpx.HTTPError, ValueError):
            return await failure(502, "downstream_failure", "Invalid tool response")
        else:
            return await calls.finish(pool, call_id, 200, {
                "call_id": str(call_id), "status": "succeeded",
                "result": result, "attempts": attempts,
            })


@app.get("/calls/{call_id}")
async def get_call(call_id: UUID, request: Request, x_agent_id: str = Header(pattern=r"\S")):
    row = await app.state.pool.fetchrow(
        "SELECT agent_id, status, attempts, http_status, response FROM calls WHERE call_id=$1",
        call_id,
    )
    if row is None:
        return await reject(request, 404, "call_not_found", "Unknown call")
    if row["agent_id"] != x_agent_id:
        return await reject(request, 403, "permission_denied", "Call belongs to another agent")
    if row["http_status"] is not None:
        return {**row["response"], "http_status": row["http_status"]}
    return {"call_id": str(call_id), "status": row["status"], "attempts": row["attempts"]}
