"""``POST /weight``: logging a weigh-in over plain HTTP, for home automation."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from lose_it.core._http import LoseItError
from starlette.testclient import TestClient

from loseit_mcp.config import Settings
from loseit_mcp.sealed import UrlSealer
from loseit_mcp.server import build_server
from loseit_mcp.service import LoseItService
from loseit_mcp.tenancy import SessionResolver
from loseit_mcp.webapp import PathTokenMiddleware

SECRET = b"kJ8x2mQ7vN4pL9wR3tY6uZ1aS5dF0gH8cV7bN2mX"
EMAIL = "user@example.com"
PASSWORD = "correct horse battery staple"


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch, settings: Settings, session: Any) -> list[Any]:
    """Record weigh-ins instead of sending them; resolve any credentials."""
    calls: list[Any] = []

    def fake_log(self: LoseItService, weight: float, when: Any = None, dry_run: bool = False) -> dict[str, Any]:
        calls.append((weight, when, self._settings.email))
        if when == "bad":
            raise ValueError("Dates must look like 'YYYY-MM-DD'.")
        if weight == 999:
            raise LoseItError("GWT error: something went wrong")
        return {"action": "weigh_in", "dry_run": False, "date": when or "today", "weight": weight}

    def fake_resolve(self: SessionResolver, creds: Any) -> LoseItService:
        svc = LoseItService(Settings(email=creds.email, password=creds.password))
        svc._session = session
        return svc

    monkeypatch.setattr(LoseItService, "log_weight", fake_log)
    monkeypatch.setattr(SessionResolver, "resolve", fake_resolve)
    return calls


def _hosted() -> tuple[TestClient, str]:
    sealer = UrlSealer(SECRET)
    mcp = build_server(Settings(), multi_tenant=True, sealer=sealer)
    app = PathTokenMiddleware(mcp.streamable_http_app(streamable_http_path="/mcp"))
    return TestClient(app), f"/u/{sealer.seal(EMAIL, PASSWORD)}/weight"


class TestHosted:
    def test_sealed_url_logs_for_that_account(self, logged: list[Any]) -> None:
        client, url = _hosted()
        with client:
            response = client.post(url, json={"weight": 180.78, "date": "2026-12-01"})
        assert response.status_code == 200, response.text
        assert response.json()["weight"] == 180.78
        assert logged == [(180.78, "2026-12-01", EMAIL)]

    def test_date_is_optional(self, logged: list[Any]) -> None:
        client, url = _hosted()
        with client:
            assert client.post(url, json={"weight": "181.4"}).status_code == 200
        assert logged == [(181.4, None, EMAIL)]

    def test_no_credentials_is_401(self, logged: list[Any]) -> None:
        client, _ = _hosted()
        with client:
            response = client.post("/weight", json={"weight": 180})
        assert response.status_code == 401
        assert logged == []

    @pytest.mark.parametrize(
        "body",
        [
            {"weight": "heavy"},
            {"weight": True},
            {"weight": 0},
            {"weight": 1e9},
            {},
            {"weight": 180, "date": 20261201},
            [180],
        ],
    )
    def test_bad_bodies_are_400(self, logged: list[Any], body: Any) -> None:
        client, url = _hosted()
        with client:
            assert client.post(url, json=body).status_code == 400
        assert logged == []

    def test_not_json_is_400(self, logged: list[Any]) -> None:
        client, url = _hosted()
        with client:
            assert client.post(url, content=b"weight=180").status_code == 400

    def test_bad_date_is_400(self, logged: list[Any]) -> None:
        client, url = _hosted()
        with client:
            response = client.post(url, json={"weight": 180, "date": "bad"})
        assert response.status_code == 400
        assert "YYYY-MM-DD" in response.json()["error"]

    def test_upstream_failure_is_502(self, logged: list[Any]) -> None:
        client, url = _hosted()
        with client:
            response = client.post(url, json={"weight": 999})
        assert response.status_code == 502
        assert "Lose It" in response.json()["error"]


def test_single_account_mode_uses_the_configured_account(
    logged: list[Any], settings: Settings, session: Any
) -> None:
    mcp = build_server(settings)
    with TestClient(mcp.streamable_http_app()) as client:
        response = client.post("/weight", json={"weight": 179.02, "date": date(2026, 11, 18).isoformat()})
    assert response.status_code == 200
    assert logged == [(179.02, "2026-11-18", settings.email)]
