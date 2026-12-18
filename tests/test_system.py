import httpx


async def test_health_reports_every_dependency(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"]["ok"] is True
    assert body["database"]["migration"] == "0001"
    assert body["realtime"]["listening"] is True
    assert body["ai"]["enabled"] is False
    assert body["embeddings"]["provider"] == "hash"


async def test_request_id_is_echoed_and_errors_use_one_envelope(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/tickets", headers={"X-Request-ID": "test-req-123"})
    assert response.status_code == 401
    assert response.headers["X-Request-ID"] == "test-req-123"
    error = response.json()["error"]
    assert set(error) >= {"code", "message", "details"}
    assert error["requestId"] == "test-req-123"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


async def test_validation_errors_list_fields(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/auth/login", json={"email": "not-an-email"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"]


async def test_metrics_and_openapi(client: httpx.AsyncClient) -> None:
    await client.get("/api/health")
    metrics = await client.get("/metrics")
    assert metrics.status_code == 200
    assert "binaya_http_requests_total" in metrics.text
    schema = (await client.get("/api/openapi.json")).json()
    assert "/api/tickets" in schema["paths"]
    assert "/api/gate/sync" in schema["paths"]
