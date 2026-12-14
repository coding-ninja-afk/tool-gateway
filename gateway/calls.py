import asyncio
from time import monotonic

from fastapi.responses import JSONResponse

import audit


class RateLimited(Exception):
    pass


async def reserve(pool, agent, key, tool_id, payload, limit, max_attempts, admit):
    async with pool.acquire() as conn, conn.transaction():
        # A competing insert waits for the winner to commit or roll back.
        call_id = await conn.fetchval(
            """INSERT INTO calls (agent_id, idempotency_key, tool_id, input, status, attempts, max_attempts)
               VALUES ($1, $2, $3, $4, 'pending', 0, $5)
               ON CONFLICT (agent_id, idempotency_key) DO NOTHING RETURNING call_id""",
            agent, key, tool_id, payload, max_attempts,
        )
        if call_id is None:
            return None, None

        # The key is still uncommitted. Busy/open rejection rolls it back, and
        # competing duplicates wait on the unique key before checking capacity.
        dispatch = admit()
        used = await conn.fetchval(
            """INSERT INTO rate_limits (agent_id, tool_id, window_start, used)
               VALUES ($1, $2, date_trunc('minute', statement_timestamp()), 1)
               ON CONFLICT (agent_id, tool_id, window_start) DO UPDATE
               SET used = rate_limits.used + 1 WHERE rate_limits.used < $3
               RETURNING used""",
            agent, tool_id, limit,
        )
        if used is None:
            # Escape the transaction so the rejected key is rolled back too.
            raise RateLimited
        return call_id, dispatch


async def replay(pool, agent, key, tool_id, payload):
    row = await pool.fetchrow(
        """SELECT call_id, status, http_status, response, tool_id=$3 AND input=$4 AS matches
           FROM calls WHERE agent_id=$1 AND idempotency_key=$2""",
        agent, key, tool_id, payload,
    )
    if not row["matches"]:
        return None

    deadline = monotonic() + 2
    while row["http_status"] is None:
        if monotonic() >= deadline:
            return JSONResponse({"call_id": str(row["call_id"]), "status": row["status"]}, 202)
        # Release the connection between polls so the executor can save its result.
        await asyncio.sleep(0.05)
        row = await pool.fetchrow(
            "SELECT call_id, status, http_status, response FROM calls WHERE call_id=$1",
            row["call_id"],
        )
    return JSONResponse(row["response"], row["http_status"])


async def start_attempt(pool, call_id, retry_reason):
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """UPDATE calls c SET status='running', attempts=c.attempts+1
               FROM tools t WHERE c.call_id=$1 AND c.tool_id=t.id AND c.attempts < c.max_attempts
               RETURNING c.attempts, c.agent_id, c.input, t.name""",
            call_id,
        )
        if row["attempts"] > 1:
            await audit.append(
                conn, "retry", call_id=call_id, agent_id=row["agent_id"], tool=row["name"],
                payload=row["input"], attempts=row["attempts"], reason=retry_reason,
            )
        return row["attempts"]


async def finish(pool, call_id, http_status, body):
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """UPDATE calls c SET status=$2, http_status=$3, response=$4, finished_at=now()
               FROM tools t WHERE c.call_id=$1 AND c.tool_id=t.id
               RETURNING c.response, c.agent_id, c.input, c.created_at, c.attempts, t.name""",
            call_id, body["status"], http_status, body,
        )
        await audit.append(
            conn, body["status"], call_id=call_id, agent_id=row["agent_id"], tool=row["name"],
            payload=row["input"], attempts=row["attempts"], http_status=http_status,
            started_at=row["created_at"].isoformat(), reason=body.get("error", {}).get("code"),
        )
    return JSONResponse(row["response"], http_status)
