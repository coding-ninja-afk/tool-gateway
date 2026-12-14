import asyncio
import json
import os
from contextlib import asynccontextmanager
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

import calls
from request_logging import log_request
from schemas import check_schema, constraint_message, validator

DATABASE_URL = os.environ["DATABASE_URL"]
DB_HEALTH_TIMEOUT_SECONDS = 3
TIMEOUT_SECONDS = float(os.getenv("TIMEOUT_SECONDS", "5"))
RETRY_COUNT = int(os.getenv("RETRY_COUNT", "2"))
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "10"))
if RATE_LIMIT < 1:
    raise ValueError("RATE_LIMIT must be positive")


async def configure_connection(conn):
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with asyncpg.create_pool(DATABASE_URL, min_size=0, max_size=10, init=configure_connection) as pool:
        await pool.execute(Path(__file__).with_name("schema.sql").read_text())
        app.state.pool = pool
        async with httpx.AsyncClient() as client:
            app.state.client = client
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


def error(http_status, code, message, **extra):
    return JSONResponse(
        status_code=http_status, content={"error": {"code": code, "message": message}, **extra}
    )


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    issue = exc.errors()[0]
    field = ".".join(map(str, issue["loc"]))
    malformed = issue["type"] == "json_invalid" or issue["loc"][0] == "header"
    if malformed:
        return error(400, "malformed_request", f"{field}: {issue['msg']}")
    return error(422, "schema_validation_failure", f"{field}: {issue['msg']}")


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
async def register_tool(tool: Tool):
    row = await app.state.pool.fetchrow(
        """INSERT INTO tools (name, url, input_schema, output_schema, timeout_seconds,
                              max_concurrency, supports_idempotency, filters)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
           ON CONFLICT (name) DO NOTHING RETURNING *""",
        tool.name, str(tool.url), tool.input_schema, tool.output_schema, tool.timeout_seconds,
        tool.max_concurrency, tool.supports_idempotency, tool.filters,
    )
    if row is None:
        return error(409, "duplicate_tool", "Tool name already registered")
    return dict(row)


@app.get("/tools")
async def list_tools():
    return [dict(row) for row in await app.state.pool.fetch("SELECT * FROM tools ORDER BY id")]


class Permissions(BaseModel):
    tools: list[str]


@app.put("/agents/{agent_id}/permissions")
async def replace_permissions(agent_id: str, body: Permissions):
    names = list(dict.fromkeys(body.tools))
    if not agent_id.strip():
        return error(422, "schema_validation_failure", "Agent ID cannot be blank")
    async with app.state.pool.acquire() as conn, conn.transaction():
        rows = await conn.fetch("SELECT id FROM tools WHERE name = ANY($1::text[])", names)
        if len(rows) != len(names):
            return error(404, "tool_not_found", "Unknown tool in permission list")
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
    tool = await app.state.pool.fetchrow(
        """SELECT t.*, p.agent_id IS NOT NULL AS allowed
           FROM tools t LEFT JOIN agent_permissions p ON p.tool_id=t.id AND p.agent_id=$2
           WHERE t.name=$1""",
        tool_name, x_agent_id,
    )
    if tool is None:
        return error(404, "tool_not_found", "Unknown tool")
    if not tool["allowed"]:
        return error(403, "permission_denied", "Agent cannot call this tool")

    try:
        issue = next(validator(tool["input_schema"]).iter_errors(body.input), None)
    except (Unresolvable, RecursionError):
        return error(422, "schema_validation_failure", "Cannot resolve input schema")
    if issue:
        return error(422, "schema_validation_failure", constraint_message(issue, "input"))

    pool = app.state.pool
    try:
        call_id = await calls.reserve(
            pool, x_agent_id, idempotency_key, tool["id"], body.input, RATE_LIMIT
        )
    except calls.RateLimited:
        return error(429, "rate_limit_exceeded", "Rate limit exceeded")
    if call_id is None:
        response = await calls.replay(pool, x_agent_id, idempotency_key, tool["id"], body.input)
        if response is None:
            return error(409, "idempotency_conflict", "Key already used with another tool or input")
        return response

    http_status, result = await execute(tool, body.input, request.state.request_id, str(call_id))
    return await calls.finish(pool, call_id, http_status, result)


async def execute(tool, payload, request_id, call_id):
    def failure(code, message):
        return {"call_id": call_id, "status": "failed", "attempts": 1,
                "error": {"code": code, "message": message}}

    try:
        response = await app.state.client.post(
            tool["url"], json=payload, timeout=tool["timeout_seconds"],
            headers={
                "X-Request-ID": request_id,
                "X-Call-ID": call_id,
                "Idempotency-Key": call_id,
            },
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            return 502, failure("downstream_failure", "Expected a JSON object")
    except httpx.TimeoutException:
        return 504, failure("downstream_timeout", "Tool timed out")
    except (httpx.HTTPError, ValueError):
        return 502, failure("downstream_failure", "Tool call failed")
    return 200, {"call_id": call_id, "status": "succeeded", "result": result, "attempts": 1}


@app.get("/calls/{call_id}")
async def get_call(call_id: UUID, x_agent_id: str = Header(pattern=r"\S")):
    row = await app.state.pool.fetchrow(
        "SELECT agent_id, status, attempts, http_status, response FROM calls WHERE call_id=$1",
        call_id,
    )
    if row is None:
        return error(404, "call_not_found", "Unknown call")
    if row["agent_id"] != x_agent_id:
        return error(403, "permission_denied", "Call belongs to another agent")
    if row["http_status"] is not None:
        return {**row["response"], "http_status": row["http_status"]}
    return {"call_id": str(call_id), "status": row["status"], "attempts": row["attempts"]}
