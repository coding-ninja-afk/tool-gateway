import hashlib
import re
from datetime import datetime, timezone


GENESIS = "0" * 64
CONTACT = re.compile(r"[^\s@]+@[^\s@]+|\+?\d(?:[\s().-]*\d){6,}")
SENSITIVE = re.compile(
    r"name|email|phone|mobile|address|password|secret|token|authorization|credential|api[_-]?key|ssn",
    re.I,
)


def mask(text):
    return CONTACT.sub("[redacted]", text)


def sanitize(value):
    if isinstance(value, dict):
        return {
            mask(k): "[redacted]" if SENSITIVE.search(k) else sanitize(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    # Free text may contain names, credentials or other unlabelled personal data.
    if isinstance(value, str) or (isinstance(value, int) and abs(value) >= 1_000_000):
        return "[redacted]"
    return value


def digest(sequence, call_id, previous, canonical_data):
    prefix = f"{sequence}:{call_id or ''}:{previous}:"
    return hashlib.sha256((prefix + canonical_data).encode()).hexdigest()


async def append(conn, event, *, agent_id, tool, payload, call_id=None, **details):
    # Caller owns the transaction, including any associated call state change.
    data = {
        "event": event, "agent_id": mask(agent_id), "tool": mask(tool),
        "input": sanitize(payload), "timestamp": datetime.now(timezone.utc).isoformat(),
        **details,
    }
    # Use PostgreSQL's normalized JSONB representation on both write and verify.
    canonical = await conn.fetchval("SELECT $1::jsonb::text", data)
    head = await conn.fetchrow("SELECT * FROM audit_head WHERE singleton FOR UPDATE")
    sequence = head["sequence"] + 1
    previous = head["current_hash"]
    current = digest(sequence, call_id, previous, canonical)
    await conn.execute(
        """INSERT INTO audit_events (sequence, call_id, event_data, previous_hash, current_hash)
           VALUES ($1, $2, $3, $4, $5)""",
        sequence, call_id, data, previous, current,
    )
    await conn.execute(
        "UPDATE audit_head SET sequence=$1, current_hash=$2 WHERE singleton", sequence, current
    )


async def verify(pool):
    def broken(sequence, reason):
        return {"ok": False, "broken_sequence": sequence, "reason": reason}

    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        head = await conn.fetchrow("SELECT * FROM audit_head WHERE singleton")
        checked, previous = 0, GENESIS
        async for row in conn.cursor(
            """SELECT sequence, call_id, event_data::text AS data, previous_hash, current_hash
               FROM audit_events ORDER BY sequence"""
        ):
            sequence = checked + 1
            if row["sequence"] != sequence:
                return broken(sequence, "sequence_gap")
            if row["previous_hash"] != previous:
                return broken(sequence, "previous_hash_mismatch")
            previous = digest(sequence, row["call_id"], previous, row["data"])
            if row["current_hash"] != previous:
                return broken(sequence, "hash_mismatch")
            checked = sequence
        if head and head["sequence"] > checked:
            return broken(checked + 1, "sequence_gap")
        if not head or head["sequence"] != checked or head["current_hash"] != previous:
            return broken(checked, "head_mismatch")
        return {"ok": True, "checked": checked}
