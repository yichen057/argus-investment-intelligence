from unittest.mock import Mock

import pytest

from scripts import robinhood_agent as agent


CONFIG = {
    "ARGUS_ENABLE_EXTERNAL_MARKET_DATA": "true",
    "ARGUS_ENABLE_ROBINHOOD": "true",
    "ARGUS_ROBINHOOD_SIDECAR_TOKEN": "test",
    "ARGUS_ROBINHOOD_APPROVED_MANIFEST": "reviewed",
    "ARGUS_ROBINHOOD_MCP_URL": "https://example.invalid",
    "ARGUS_OPENAI_API_KEY": "unrelated",
}


@pytest.mark.parametrize(
    "override",
    [
        {"ARGUS_ENABLE_EXTERNAL_MARKET_DATA": "false"},
        {"ARGUS_ENABLE_ROBINHOOD": "false"},
        {"ARGUS_MARKET_DATA_PROVIDER": "02"},
        {"ARGUS_ROBINHOOD_SIDECAR_URL": "http://example.invalid"},
        {"ARGUS_ROBINHOOD_SIDECAR_TOKEN": ""},
        {"ARGUS_ROBINHOOD_APPROVED_MANIFEST": ""},
    ],
)
def test_disabled_or_unconfigured(override):
    assert agent.sidecar_settings(CONFIG | override) is None


def test_follow_backend_without_duplicate_processes(monkeypatch):
    shutdown = Mock()
    shutdown.is_set.side_effect = [False] * 5 + [True]
    backend = Mock(side_effect=[False, True, True, False, True])
    monkeypatch.setattr(agent, "backend_running", backend)
    monkeypatch.setattr(agent, "dotenv_values", Mock(return_value=CONFIG))
    first, second = Mock(), Mock()
    first.poll.return_value = second.poll.return_value = None
    start = Mock(side_effect=[first, second])
    monkeypatch.setattr(agent, "start", start)
    agent.watch("docker", shutdown)
    assert start.call_count == 2
    assert start.call_args.args[0] == {
        "ARGUS_ROBINHOOD_SIDECAR_TOKEN": "test",
        "ARGUS_ROBINHOOD_APPROVED_MANIFEST": "reviewed",
        "ARGUS_ROBINHOOD_ENABLE_HISTORICALS": "false",
    }
    first.terminate.assert_called_once()
    second.terminate.assert_called_once()
