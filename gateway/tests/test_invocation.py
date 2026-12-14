import asyncio
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from threading import Barrier
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest


@pytest.fixture
def api():
    with httpx.Client(base_url="http://gateway:8000") as client:
        yield client


@pytest.fixture
def agent():
    name = f"test-{uuid4()}"
    yield name

    async def cleanup():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            agents = [name, name + "-other"]
            await conn.execute("DELETE FROM calls WHERE agent_id = ANY($1::text[])", agents)
            await conn.execute("DELETE FROM agents WHERE agent_id = ANY($1::text[])", agents)
            await conn.execute("DELETE FROM tools WHERE name = ANY($1::text[])", [name, name + "-b"])
        finally:
            await conn.close()

    asyncio.run(cleanup())


def slow(name):
    return {
        "name": name,
        "url": "http://tools:8001/slow",
        "input_schema": {
            "type": "object",
            "$defs": {"seconds": {"type": "number", "minimum": 0, "maximum": 10}},
            "properties": {"delay": {"$ref": "#/$defs/seconds"}},
            "required": ["delay"],
        },
    }


def permissions(api, agent, names):
    return api.put(f"/agents/{agent}/permissions", json={"tools": names})


def invoke(api, agent, tool, delay=0, key=None):
    return api.post(
        f"/tools/{tool}/invoke", json={"input": {"delay": delay}},
        headers={"X-Agent-ID": agent, "Idempotency-Key": key or str(uuid4())},
    )


def count():
    return httpx.get("http://tools:8001/slow/count").json()["count"]


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_register_list_duplicate(api, agent):
    tool = slow(agent)
    response = api.post("/tools", json=tool)
    assert response.status_code == 201, response.text
    saved = response.json()
    assert type(saved["id"]) is int and saved["id"] > 0
    assert saved["input_schema"] == tool["input_schema"]
    assert saved["output_schema"] == {"type": "object"}
    assert saved["filters"] == []
    assert_error(api.post("/tools", json=tool), 409, "duplicate_tool")
    assert [t for t in api.get("/tools").json() if t["name"] == agent] == [saved]


@pytest.mark.parametrize("field,schema", [
    ("input_schema", {"type": "private-schema-value"}),
    ("output_schema", {"properties": {"data": {"type": 123}}}),
    ("input_schema", {"properties": {"delay": {"$ref": "https://example.org/schema"}}}),
    ("output_schema", {"anyOf": [{"$dynamicRef": "other.json#foo"}]}),
    ("input_schema", {"$ref": "#/$defs/missing"}),
])
def test_bad_schema_is_not_saved(api, agent, field, schema):
    response = api.post("/tools", json={**slow(agent), field: schema})
    assert_error(response, 422, "schema_validation_failure")
    assert field in response.json()["error"]["message"]
    assert "private-schema-value" not in response.text
    assert all(t["name"] != agent for t in api.get("/tools").json())


def test_unsupported_filter_is_not_saved(api, agent):
    response = api.post("/tools", json={**slow(agent), "filters": ["url_guard", "unknown"]})
    assert_error(response, 422, "schema_validation_failure")
    assert "filters" in response.json()["error"]["message"]
    assert all(t["name"] != agent for t in api.get("/tools").json())


def test_rejected_calls_never_execute(api, agent):
    assert api.post("/tools", json=slow(agent)).status_code == 201
    before = count()
    assert_error(invoke(api, agent, "missing-" + agent), 404, "tool_not_found")
    assert_error(invoke(api, agent, agent), 403, "permission_denied")
    assert permissions(api, agent, [agent]).status_code == 200
    invalid = invoke(api, agent, agent, "private-invocation-value")
    assert_error(invalid, 422, "schema_validation_failure")
    assert "private-invocation-value" not in invalid.text
    assert invalid.json()["error"]["message"] == "input.delay: type"
    missing = api.post(
        f"/tools/{agent}/invoke", json={"input": {}},
        headers={"X-Agent-ID": agent, "Idempotency-Key": str(uuid4())},
    )
    assert_error(missing, 422, "schema_validation_failure")
    assert missing.json()["error"]["message"] == "input.delay: required"
    assert count() == before
    assert db_value("SELECT count(*) FROM calls WHERE agent_id=$1", agent) == 0


def test_replace_permissions_and_execute(api, agent):
    other = agent + "-b"
    for name in (agent, other):
        assert api.post("/tools", json=slow(name)).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    assert_error(permissions(api, agent, [other, "missing-" + agent]), 404, "tool_not_found")
    before = count()
    assert_error(invoke(api, agent, other), 403, "permission_denied")
    response = invoke(api, agent, agent)
    assert response.status_code == 200, response.text
    data = response.json()
    assert UUID(data["call_id"])
    assert data["result"] == {"message": "completed"}
    assert data["status"] == "succeeded" and data["attempts"] == 1
    assert count() == before + 1
    assert permissions(api, agent, [other]).json() == {"agent_id": agent, "tools": [other]}
    assert_error(invoke(api, agent, agent), 403, "permission_denied")
    assert invoke(api, agent, other).status_code == 200
    assert permissions(api, agent, []).status_code == 200
    assert_error(invoke(api, agent, other), 403, "permission_denied")
    assert count() == before + 2


def test_concurrent_replacements_leave_one_complete_grant(api, agent):
    names = [agent, agent + "-b"]
    for name in names:
        assert api.post("/tools", json=slow(name)).status_code == 201
    assert permissions(api, agent, names).status_code == 200
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(permissions, api, agent, [name]) for name in names]
        assert all(f.result().status_code == 200 for f in futures)
    before = count()
    assert sorted(invoke(api, agent, name).status_code for name in names) == [200, 403]
    assert count() == before + 1


def test_required_headers_and_timeout(api, agent):
    assert api.post("/tools", json={**slow(agent), "timeout_seconds": 0.2}).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    before = count()
    for headers in ({"X-Agent-ID": agent}, {"Idempotency-Key": "test"}):
        response = api.post(
            f"/tools/{agent}/invoke", headers=headers, json={"input": {"delay": 0}}
        )
        assert_error(response, 400, "malformed_request")
    assert count() == before
    response = invoke(api, agent, agent, 1, "timeout")
    assert_error(response, 502, "unknown_outcome")
    assert response.json()["status"] == "unknown"
    assert response.json()["attempts"] == 1
    replay = invoke(api, agent, agent, 1, "timeout")
    assert replay.status_code == 502 and replay.content == response.content
    assert lookup(api, agent, response.json()["call_id"]).json() == {
        **response.json(), "http_status": 502
    }
    assert count() == before + 1


def test_downstream_failure_code(api, agent):
    tool = {**slow(agent), "url": "http://tools:8001/missing"}
    assert api.post("/tools", json=tool).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    assert_error(invoke(api, agent, agent), 502, "downstream_failure")


def db_value(sql, *args, database_url=None):
    async def query():
        conn = await asyncpg.connect(database_url or os.environ["DATABASE_URL"])
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(query())


def lookup(api, agent, call_id):
    return api.get(f"/calls/{call_id}", headers={"X-Agent-ID": agent})


def register(api, agent, *names, cap=5):
    for name in names:
        assert api.post("/tools", json={**slow(name), "max_concurrency": cap}).status_code == 201
    assert permissions(api, agent, list(names)).status_code == 200


def within_one_minute(seconds):
    remaining = 60 - float(db_value("SELECT extract(second FROM clock_timestamp())"))
    if remaining < seconds:
        time.sleep(remaining + 0.1)


def simultaneous(api, agent, keys, delay=0):
    barrier = Barrier(len(keys), timeout=10)

    def send(key):
        barrier.wait()
        return invoke(api, agent, agent, delay, key)

    with ThreadPoolExecutor(max_workers=len(keys)) as workers:
        return list(workers.map(send, keys))


def test_50_simultaneous_requests(api, agent):
    other = agent + "-b"
    register(api, agent, agent, other, cap=50)
    within_one_minute(5)
    before = count()
    responses = simultaneous(api, agent, [str(i) for i in range(50)])
    accepted = [i for i, r in enumerate(responses) if r.status_code == 200]
    rejected = [i for i, r in enumerate(responses) if r.status_code == 429]
    assert len(accepted) == 10 and len(rejected) == 40
    for i in rejected:
        assert_error(responses[i], 429, "rate_limit_exceeded")
    assert count() == before + 10
    assert db_value("SELECT count(*) FROM calls WHERE agent_id=$1", agent) == 10
    assert db_value("SELECT used FROM rate_limits WHERE agent_id=$1", agent) == 10

    # A full bucket still allows replay. A rejected key remains free for another tool.
    i = accepted[0]
    assert invoke(api, agent, agent, key=str(i)).content == responses[i].content
    assert invoke(api, agent, other, key=str(rejected[0])).status_code == 200
    assert count() == before + 11


def test_concurrent_duplicates_and_conflicts(api, agent):
    other = agent + "-b"
    register(api, agent, agent, other)
    before = count()
    responses = simultaneous(api, agent, ["same"] * 20, delay=0.5)
    first = responses[0]
    assert first.status_code == 200
    assert all(r.status_code == 200 and r.content == first.content for r in responses)
    assert invoke(api, agent, agent, 0.5, "same").content == first.content
    assert_error(invoke(api, agent, agent, 0, "same"), 409, "idempotency_conflict")
    assert_error(invoke(api, agent, other, 0.5, "same"), 409, "idempotency_conflict")
    assert count() == before + 1
    assert db_value("SELECT count(*) FROM calls WHERE agent_id=$1", agent) == 1
    assert db_value("SELECT sum(used) FROM rate_limits WHERE agent_id=$1", agent) == 1

    call_id = first.json()["call_id"]
    assert lookup(api, agent, call_id).json() == {**first.json(), "http_status": 200}
    assert_error(lookup(api, agent, uuid4()), 404, "call_not_found")
    second = agent + "-other"
    assert permissions(api, second, [agent]).status_code == 200
    assert_error(lookup(api, second, call_id), 403, "permission_denied")
    assert invoke(api, second, agent, 0, "same").status_code == 200
    assert count() == before + 2


def test_wait_deadline_and_poll(api, agent):
    register(api, agent, agent)
    before = count()
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(invoke, api, agent, agent, 3, "long") for _ in range(2)]
        results = as_completed(futures)
        waiting = next(results).result()
        assert waiting.status_code == 202
        call_id = waiting.json()["call_id"]
        assert waiting.json()["status"] == "running"
        assert lookup(api, agent, call_id).json() == {
            "call_id": call_id, "status": "running", "attempts": 1
        }
        assert_error(invoke(api, agent, agent, 0, "long"), 409, "idempotency_conflict")
        completed = next(results).result()
    assert completed.status_code == 200
    assert lookup(api, agent, call_id).json() == {**completed.json(), "http_status": 200}
    assert count() == before + 1


@pytest.fixture
def isolated_db():
    # No public fallback: a private gateway must never recover another process's calls.
    schema = "test_" + uuid4().hex
    db_value(f"CREATE SCHEMA {schema}")
    url = os.environ["DATABASE_URL"]
    try:
        yield url + ("&" if "?" in url else "?") + "search_path=" + schema
    finally:
        db_value(f"DROP SCHEMA {schema} CASCADE")


@contextmanager
def service_process(database_url, retries=2, service="gateway"):
    port = 8099 if service == "gateway" else 8098
    proc = subprocess.Popen(
        ["uvicorn", f"{service}:app", "--port", str(port), "--workers", "1"],
        env={**os.environ, "DATABASE_URL": database_url, "RETRY_COUNT": str(retries)},
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(100):
                if proc.poll() is not None:
                    pytest.fail(f"{service} exited during startup")
                try:
                    if client.get("/health").status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail(f"{service} did not become healthy")
            yield client, proc
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_restart_preserves_quota_and_replay(isolated_db):
    agent = "restart"
    with service_process(isolated_db) as (client, _):
        register(client, agent, agent)
        within_one_minute(10)
        before = count()
        original = invoke(client, agent, agent, key="first")
        assert original.status_code == 200
        for _ in range(9):
            assert invoke(client, agent, agent).status_code == 200
    with service_process(isolated_db) as (restarted, _):
        replay = invoke(restarted, agent, agent, key="first")
        assert replay.status_code == 200 and replay.content == original.content
        assert_error(invoke(restarted, agent, agent), 429, "rate_limit_exceeded")
        assert lookup(restarted, agent, original.json()["call_id"]).json()["http_status"] == 200
        assert count() == before + 10


def stats(call_id):
    response = httpx.get(f"http://tools:8001/stats/{call_id}")
    response.raise_for_status()
    return response.json()


@pytest.mark.parametrize("controls,expected_status,attempts", [
    ("fail_first=2", 200, 3),
    ("fail_first=9", 502, 3),
    ("fail_first=1&failure_status=400", 502, 1),
    ("fail_first=0&delay=1", 504, 3),
])
def test_retry_policy(api, agent, controls, expected_status, attempts):
    tool = {**slow(agent), "url": f"http://tools:8001/flaky?{controls}",
            "supports_idempotency": True, "timeout_seconds": 0.2}
    assert api.post("/tools", json=tool).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    response = invoke(api, agent, agent, key="retry")
    assert response.status_code == expected_status, response.text
    body = response.json()
    assert body["attempts"] == attempts
    assert body["status"] == ("succeeded" if expected_status == 200 else "failed")
    observed = stats(body["call_id"])
    times = observed["attempts"]
    assert len(times) == attempts
    if attempts == 3:
        assert times[1] - times[0] >= 0.09
        assert times[2] - times[1] >= 0.19
    assert observed["executions"] == int(expected_status in (200, 504))
    assert db_value("SELECT sum(used) FROM rate_limits WHERE agent_id=$1", agent) == 1
    assert invoke(api, agent, agent, key="retry").content == response.content
    assert stats(body["call_id"]) == observed


def test_non_idempotent_5xx_is_unknown_without_retry(api, agent):
    tool = {**slow(agent), "url": "http://tools:8001/flaky?fail_first=1",
            "supports_idempotency": False}
    assert api.post("/tools", json=tool).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    response = invoke(api, agent, agent, key="ambiguous")
    assert_error(response, 502, "unknown_outcome")
    body = response.json()
    assert body["status"] == "unknown" and body["attempts"] == 1
    assert lookup(api, agent, body["call_id"]).json() == {**body, "http_status": 502}
    replay = invoke(api, agent, agent, key="ambiguous")
    assert replay.status_code == 502 and replay.content == response.content
    assert len(stats(body["call_id"])["attempts"]) == 1


@pytest.mark.parametrize("safe,retries,expected,attempts", [
    (True, 1, "succeeded", 2),
    (False, 2, "unknown", 1),
    (True, 0, "unknown", 1),
])
def test_kill_during_dispatch(isolated_db, safe, retries, expected, attempts):
    agent = "crash"
    with (
        service_process(isolated_db, service="tools") as (stub, stub_proc),
        service_process(isolated_db, retries) as (client, proc),
    ):
        tool = {**slow(agent), "url": str(stub.base_url.join("/slow")),
                "supports_idempotency": safe}
        assert client.post("/tools", json=tool).status_code == 201
        assert permissions(client, agent, [agent]).status_code == 200
        with ThreadPoolExecutor(1) as worker:
            pending = worker.submit(invoke, client, agent, agent, 4, "crash")
            deadline = time.monotonic() + 3
            while stub.get("/slow/count").json()["count"] == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert stub.get("/slow/count").json()["count"] == 1 and not pending.done()
            proc.kill()
            stub_proc.kill()
            proc.wait(timeout=3)
            with pytest.raises(httpx.TransportError):
                pending.result()
    call_id = db_value(
        "SELECT call_id FROM calls WHERE status='running' AND attempts=1",
        database_url=isolated_db,
    )
    assert call_id
    # Change the process default in both directions to prove the saved budget wins.
    with (
        service_process(isolated_db, service="tools") as (stub, _),
        service_process(isolated_db, 0 if retries else 5) as (client, _),
    ):
        replay = invoke(client, agent, agent, 4, "crash")
        assert replay.status_code == (200 if expected == "succeeded" else 502)
        assert replay.json()["status"] == expected
        assert replay.json()["attempts"] == attempts
        assert replay.json()["call_id"] == str(call_id)
        assert lookup(client, agent, call_id).json()["status"] == expected
        observed = stub.get(f"/stats/{call_id}").json()
        assert len(observed["attempts"]) == attempts
        assert observed["executions"] == 1
        assert stub.get("/slow/count").json()["count"] == 0


def test_recover_pending(isolated_db):
    agent = "pending"
    with service_process(isolated_db) as (client, _):
        register(client, agent, agent)
    call_id = db_value(
        """INSERT INTO calls (agent_id, tool_id, idempotency_key, input, status)
           SELECT $1, id, 'pending', '{"delay":0}', 'pending' FROM tools RETURNING call_id""",
        agent, database_url=isolated_db,
    )
    before = count()
    with service_process(isolated_db) as (client, _):
        response = invoke(client, agent, agent, key="pending")
        assert response.status_code == 200
        assert response.json()["call_id"] == str(call_id)
        assert response.json()["attempts"] == 1
        assert count() == before + 1


def test_connection_refused_retries_without_dispatch(api, agent):
    # Loopback is the gateway container and has no listener on port 1.
    tool = {**slow(agent), "url": "http://127.0.0.1:1/slow"}
    assert api.post("/tools", json=tool).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    response = invoke(api, agent, agent)
    assert_error(response, 502, "downstream_failure")
    assert response.json()["attempts"] == 3
    assert response.json()["status"] == "failed"


def verify(client):
    response = client.get("/audit/verify")
    assert response.status_code == 200
    return response.json()


def test_concurrent_audit_writes_and_cleanup(isolated_db):
    with service_process(isolated_db) as (client, _):
        register(client, "writer", "writer", cap=50)
        assert verify(client) == {"ok": True, "checked": 0}
        within_one_minute(5)
        with ThreadPoolExecutor(1) as workers:
            batch = workers.submit(simultaneous, client, "writer", list(map(str, range(50))), 0.1)
            while not batch.done():
                assert verify(client)["ok"]
                time.sleep(0.02)
            responses = batch.result()
        assert sum(r.status_code == 200 for r in responses) == 10
        assert sum(r.status_code == 429 for r in responses) == 40
        assert verify(client) == {"ok": True, "checked": 50}
        assert db_value("SELECT count(DISTINCT previous_hash) FROM audit_events",
                        database_url=isolated_db) == 50
        assert db_value("SELECT count(*) FROM audit_events WHERE event_data->>'event'='rejected'",
                        database_url=isolated_db) == 40
        db_value("DELETE FROM calls", database_url=isolated_db)
        assert verify(client) == {"ok": True, "checked": 50}


@pytest.mark.parametrize("tamper,sequence,reason", [
    ("UPDATE audit_events SET event_data='{}' WHERE sequence=2", 2, "hash_mismatch"),
    ("UPDATE audit_events SET call_id=gen_random_uuid() WHERE sequence=3", 3, "hash_mismatch"),
    ("DELETE FROM audit_events WHERE sequence=2", 2, "sequence_gap"),
    ("DELETE FROM audit_events WHERE sequence>=3", 3, "sequence_gap"),
    ("UPDATE audit_head SET current_hash='changed'", 5, "head_mismatch"),
])
def test_audit_tampering(isolated_db, tamper, sequence, reason):
    with service_process(isolated_db) as (client, _):
        register(client, "audit", "audit")
        for _ in range(5):
            assert invoke(client, "audit", "audit").status_code == 200
        assert verify(client) == {"ok": True, "checked": 5}
        db_value(tamper, database_url=isolated_db)
        assert verify(client) == {"ok": False, "broken_sequence": sequence, "reason": reason}


def test_audit_privacy_and_outcomes(isolated_db):
    import json

    with service_process(isolated_db, retries=1) as (client, _):
        tool = {"name": "audit", "url": "http://tools:8001/flaky?fail_first=3",
                "supports_idempotency": True, "input_schema": {"type": "object"}}
        assert client.post("/tools", json=tool).status_code == 201
        agent = "fake@example.org"
        headers = {"X-Agent-ID": agent, "Idempotency-Key": "secret-key"}
        body = {"input": {"people": [{"name": "Fake Person", "email": agent,
                                      "phone": 1234567890}], "token": "test-secret",
                          "text": "Call +1 555 010 1234", "quantity": 3}}
        path = "/tools/audit/invoke"
        assert client.post(path, headers=headers, json=body).status_code == 403
        assert permissions(client, agent, ["audit"]).status_code == 200
        failed = client.post(path, headers=headers, json=body)
        assert failed.status_code == 502
        assert client.post(path, headers=headers, json=body).content == failed.content
        raw = db_value("SELECT json_agg(a ORDER BY sequence)::text FROM audit_events a",
                       database_url=isolated_db)
        for value in (agent, "Fake Person", "1234567890", "555 010", "test-secret", "secret-key"):
            assert value not in raw
        rows = json.loads(raw)
        events = [row["event_data"] for row in rows]
        assert [e["event"] for e in events] == ["rejected", "retry", "failed"]
        assert [e["attempts"] for e in events] == [0, 2, 2]
        assert events[0]["reason"] == "permission_denied"
        assert events[1]["reason"] == "http_503"
        assert events[2]["input"]["quantity"] == 3
        assert rows[1]["call_id"] == rows[2]["call_id"] == failed.json()["call_id"]
        assert verify(client) == {"ok": True, "checked": 3}


def test_terminal_state_rolls_back_if_audit_insert_fails(isolated_db):
    with service_process(isolated_db) as (client, _):
        register(client, "atomic", "atomic")
        db_value("ALTER TABLE audit_events ADD CHECK (false)", database_url=isolated_db)
        assert invoke(client, "atomic", "atomic").status_code == 500
        assert db_value(
            "SELECT status FROM calls WHERE http_status IS NULL AND response IS NULL",
            database_url=isolated_db,
        ) == "running"
        assert verify(client) == {"ok": True, "checked": 0}


def test_cap_measured_at_stub(isolated_db):
    with (
        service_process(isolated_db, service="tools") as (stub, _),
        service_process(isolated_db) as (client, _),
    ):
        tool = {**slow("cap"), "url": str(stub.base_url.join("/slow")), "max_concurrency": 5}
        assert client.post("/tools", json=tool).status_code == 201
        assert permissions(client, "cap", ["cap"]).status_code == 200
        responses = simultaneous(client, "cap", list(map(str, range(20))), delay=0.8)
        rejected = [i for i, r in enumerate(responses) if r.status_code != 200]
        assert len(rejected) == 15
        for i in rejected:
            assert_error(responses[i], 503, "tool_busy")
        assert stub.get("/slow/concurrency").json() == {"active": 0, "peak": 5}
        assert stub.get("/slow/count").json()["count"] == 5
        assert db_value("SELECT sum(used) FROM rate_limits", database_url=isolated_db) == 5
        assert db_value("SELECT count(*) FROM calls", database_url=isolated_db) == 5
        assert invoke(client, "cap", "cap", key=str(rejected[0])).status_code == 200


def test_busy_duplicates_wait_and_replay(api, agent):
    register(api, agent, agent, cap=1)
    saved = invoke(api, agent, agent, key="done")
    before = count()
    with ThreadPoolExecutor(1) as workers:
        first = workers.submit(invoke, api, agent, agent, 1, "running")
        deadline = time.monotonic() + 2
        while count() == before and time.monotonic() < deadline:
            time.sleep(0.01)
        assert_error(invoke(api, agent, agent, key="other"), 503, "tool_busy")
        assert invoke(api, agent, agent, key="done").content == saved.content
        assert_error(invoke(api, agent, agent, 0, "running"), 409, "idempotency_conflict")
        assert not first.done()
        duplicate = invoke(api, agent, agent, 1, "running")
        assert duplicate.status_code == 200 and duplicate.content == first.result().content
    assert count() == before + 1


def test_open_breaker_blocks_retry_and_allows_one_probe(isolated_db):
    with (
        service_process(isolated_db, service="tools") as (stub, _),
        service_process(isolated_db, retries=4) as (client, _),
    ):
        url = str(stub.base_url.join("/flaky?delay=0.6"))
        tool = {**slow("breaker"), "url": url, "supports_idempotency": True}
        assert client.post("/tools", json=tool).status_code == 201
        assert permissions(client, "breaker", ["breaker"]).status_code == 200
        assert stub.put("/flaky/failure-rate?rate=1").status_code == 200
        failed = invoke(client, "breaker", "breaker", key="fail")
        assert_error(failed, 503, "circuit_open")
        assert failed.json()["attempts"] == 3
        assert invoke(client, "breaker", "breaker", key="fail").content == failed.content
        assert stub.put("/flaky/failure-rate?rate=0").status_code == 200
        assert_error(invoke(client, "breaker", "breaker", key="next"), 503, "circuit_open")
        assert db_value("SELECT sum(cardinality(received_at)) FROM stub_calls",
                        database_url=isolated_db) == 3
        assert db_value("SELECT count(*) FROM calls", database_url=isolated_db) == 1
        time.sleep(5.1)
        probes = simultaneous(client, "breaker", list(map(str, range(10))))
        assert sum(r.status_code == 200 for r in probes) == 1
        for response in probes:
            if response.status_code != 200:
                assert_error(response, 503, "circuit_open")
        assert db_value("SELECT sum(cardinality(received_at)) FROM stub_calls",
                        database_url=isolated_db) == 4
        assert invoke(client, "breaker", "breaker", key="next").status_code == 200
        assert db_value("SELECT sum(used) FROM rate_limits", database_url=isolated_db) == 3


def test_recovery_respects_cap_without_inventing_attempts(isolated_db):
    with service_process(isolated_db) as (client, _):
        register(client, "recover", "recover", cap=1)
    db_value(
        """INSERT INTO calls (agent_id, tool_id, idempotency_key, input, status)
           SELECT 'recover', id, k::text, '{"delay":0.5}', 'pending'
           FROM tools CROSS JOIN generate_series(1, 3) k""",
        database_url=isolated_db,
    )
    with service_process(isolated_db) as (client, _):
        results = [invoke(client, "recover", "recover", 0.5, str(i)) for i in range(1, 4)]
        assert sorted(r.status_code for r in results) == [200, 503, 503]
        for response in results:
            if response.status_code == 503:
                assert_error(response, 503, "tool_busy")
                assert response.json()["attempts"] == 0
        assert invoke(client, "recover", "recover").status_code == 200
