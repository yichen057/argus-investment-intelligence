import time
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from investment_agent.api import startup_sync
from investment_agent.app import create_app
from investment_agent.config import Settings
from investment_agent.integrations.robinhood import ProviderError, ProviderErrorCode
from investment_agent.storage import Base


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(startup_sync, "MARKER", tmp_path / "startup")
    settings = replace(
        Settings.from_env(),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        enable_external_market_data=True,
        enable_robinhood=True,
        robinhood_sidecar_url="http://example.invalid",
        robinhood_sidecar_token="dummy",
        robinhood_sync_on_startup=True,
    )
    app = create_app(settings)
    Base.metadata.create_all(app.state.engine)
    gateway = Mock()
    gateway.source_status.return_value = {
        "status": "ready",
        "business_reads_enabled": True,
    }
    gateway.read_positions.return_value = {
        "positions": [{"symbol": "AAPL", "quantity": "2", "last_price": "200"}]
    }
    app.state.robinhood_gateway = gateway
    return app, gateway


def outcome(client):
    for _ in range(200):
        state = client.get("/health").json()["robinhood_startup_sync"]
        if state != "pending":
            return state
        time.sleep(0.01)
    pytest.fail("Startup sync did not finish")


def test_one_refresh_per_boot_even_with_page_reads_and_reload(configured):
    app, gateway = configured
    ready = Event()

    def wait():
        assert ready.wait(3)
        return {"status": "ready", "business_reads_enabled": True}

    gateway.source_status.side_effect = wait
    with TestClient(app) as client:
        assert client.get("/health").json()["robinhood_startup_sync"] == "pending"
        assert client.post("/portfolio/sync-robinhood").status_code == 409
        ready.set()
        assert outcome(client) == "success"
        for _ in range(3):
            assert len(client.get("/portfolio/summary").json()["positions"]) == 1
    reloaded = create_app(app.state.settings)
    reloaded.state.robinhood_gateway = gateway
    with TestClient(reloaded) as client:
        assert outcome(client) == "success"
    gateway.read_positions.assert_called_once()
    # A fresh container boot clears the tmpfs. A failed import must not clear holdings.
    startup_sync.MARKER.unlink()
    gateway.read_positions.return_value = {"positions": []}
    with TestClient(app) as client:
        assert outcome(client) == "failed"
        assert gateway.read_positions.call_count == 2
        assert len(client.get("/portfolio/summary").json()["positions"]) == 1
        assert client.post("/portfolio/sync-robinhood").status_code == 422


@pytest.mark.parametrize(
    "override",
    [
        {"robinhood_sync_on_startup": False},
        {"enable_external_market_data": False},
        {"enable_robinhood": False},
        {"robinhood_sidecar_token": None},
        {"market_data_provider_key": "massive"},
    ],
)
def test_only_when_configured(configured, override):
    app, _ = configured
    disabled = create_app(replace(app.state.settings, **override))
    with TestClient(disabled) as client:
        assert outcome(client) == "disabled"


def test_no_read_if_capability_check_fails(configured):
    app, gateway = configured
    gateway.source_status.return_value = {
        "status": "ready",
        "business_reads_enabled": False,
    }
    with TestClient(app) as client:
        assert outcome(client) == "failed"
    gateway.read_positions.assert_not_called()


def test_retry_only_readiness(configured, monkeypatch):
    app, gateway = configured
    gateway.source_status.side_effect = [
        ProviderError(ProviderErrorCode.UNAVAILABLE, "starting"),
        gateway.source_status.return_value,
    ]

    async def no_delay(_):
        pass

    monkeypatch.setattr(
        startup_sync, "asyncio", Mock(wraps=startup_sync.asyncio, sleep=no_delay)
    )
    with TestClient(app) as client:
        assert outcome(client) == "success"
    assert gateway.source_status.call_count == 2
    gateway.read_positions.assert_called_once()
