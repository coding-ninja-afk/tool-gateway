import asyncio

import httpx
import pytest

from controls import Rejected, ToolControl


def test_slot_released_after_exception_and_cancellation():
    control = ToolControl(1)
    with pytest.raises(RuntimeError):
        with control.slot():
            raise RuntimeError("dispatch error")

    async def cancel_in_flight():
        started = asyncio.Event()

        async def run():
            with control.slot():
                started.set()
                await asyncio.sleep(10)

        task = asyncio.create_task(run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_in_flight())
    assert control.active == 0
    with control.slot():
        assert control.active == 1


def test_failed_probe_reopens_and_stale_success_cannot_close(monkeypatch):
    now = 0
    monkeypatch.setattr("controls.monotonic", lambda: now)
    control = ToolControl(2, threshold=1, cooldown=5)
    with control.slot() as dispatch, dispatch:
        with pytest.raises(TimeoutError):
            with control.slot() as dispatch, dispatch:
                raise TimeoutError
    assert control.state == "open"
    now = 5
    with pytest.raises(TimeoutError):
        with control.slot() as dispatch, dispatch:
            assert control.state == "half_open"
            raise TimeoutError
    with pytest.raises(Rejected):
        with control.slot() as dispatch, dispatch:
            pytest.fail("cooldown was skipped")
    now = 10
    with control.slot() as dispatch, dispatch:
        assert control.state == "half_open"
    assert control.state == "closed" and control.active == 0


def test_client_error_does_not_trip_closed_circuit_or_end_cooldown(monkeypatch):
    now = 0
    monkeypatch.setattr("controls.monotonic", lambda: now)
    control = ToolControl(1, threshold=1, cooldown=5)
    response = httpx.Response(400, request=httpx.Request("POST", "http://tools/slow"))
    with pytest.raises(httpx.HTTPStatusError), control.slot() as dispatch, dispatch:
        response.raise_for_status()
    assert control.state == "closed"
    control.open()
    now = 5
    with pytest.raises(httpx.HTTPStatusError), control.slot() as dispatch, dispatch:
        response.raise_for_status()
    assert control.state == "open" and control.probe_after == 10


def test_admission_rollback_releases_slot_without_changing_breaker():
    control = ToolControl(1, cooldown=0)
    with pytest.raises(TimeoutError), control.slot() as dispatch, dispatch:
        raise TimeoutError("downstream")
    with control.slot():
        pass  # Cleanup without dispatch, such as ExitStack.close().
    assert control.failures == 1
    with pytest.raises(TimeoutError), control.slot():
        raise TimeoutError("database")
    assert control.failures == 1 and control.active == 0
    control.open()
    with control.slot():
        assert control.state == "half_open"
    assert control.state == "open" and control.failures == 1
    with control.slot() as dispatch, dispatch:
        pass
    assert control.state == "closed" and control.failures == 0
