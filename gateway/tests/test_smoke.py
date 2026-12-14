import httpx


def test_gateway_health():
    response = httpx.get("http://gateway:8000/health", headers={"X-Request-ID": "smoke"})
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
    assert response.headers["X-Request-ID"] == "smoke"


def test_tools_health():
    response = httpx.get("http://tools:8001/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"]
