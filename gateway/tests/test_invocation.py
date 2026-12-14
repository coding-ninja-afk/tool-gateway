import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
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
            await conn.execute("DELETE FROM agents WHERE agent_id=$1", name)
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


def invoke(api, agent, tool, delay=0):
    return api.post(
        f"/tools/{tool}/invoke", json={"input": {"delay": delay}},
        headers={"X-Agent-ID": agent, "Idempotency-Key": str(uuid4())},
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
    response = invoke(api, agent, agent, 1)
    assert_error(response, 504, "downstream_timeout")
    assert response.json()["status"] == "failed"
    assert response.json()["attempts"] == 1
    assert count() == before + 1


def test_downstream_failure_code(api, agent):
    tool = {**slow(agent), "url": "http://tools:8001/missing"}
    assert api.post("/tools", json=tool).status_code == 201
    assert permissions(api, agent, [agent]).status_code == 200
    assert_error(invoke(api, agent, agent), 502, "downstream_failure")
