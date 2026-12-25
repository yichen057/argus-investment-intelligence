import asyncio
import socket
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

import pytest

from investment_agent.integrations.robinhood import oauth_callback


@pytest.fixture
def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def visit(port, query):
    url = f"http://127.0.0.1:{port}/callback?{query}"
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()


def assert_closed(port):
    with socket.socket() as sock:
        assert sock.connect_ex(("127.0.0.1", port)) != 0


def test_callback_accepts_only_the_matching_browser_session(
    monkeypatch, port, capsys, caplog
):
    def browser(url):
        # Browsers may preconnect and close a socket without sending a request.
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
        for query in (
            "code=bad",
            "code=bad&state=old",
            "error=access_denied&state=old",
            "code=bad&state=test-state&state=old",
            "state=test-state&code=one&code=two",
            "state=test-state",
        ):
            assert visit(port, query)[0] == 400
        status, body = visit(port, "code=test%2Bcode&state=test-state")
        assert status == 200
        assert b"test-state" not in body and b"test+code" not in body
        return True

    monkeypatch.setattr(oauth_callback.webbrowser, "open", browser)
    result = asyncio.run(
        oauth_callback.receive_callback(
            "https://example.invalid/auth?state=test-state", port=port, timeout=2
        )
    )
    assert result == ("test+code", "test-state")
    assert_closed(port)
    captured = capsys.readouterr()
    assert "test-state" not in captured.out + captured.err
    assert "test+code" not in captured.out + captured.err
    assert not caplog.records


@pytest.mark.parametrize("outcome", ["declined", "timed out", "Could not open"])
def test_unsuccessful_login_releases_listener(monkeypatch, port, outcome):
    def browser(url):
        if outcome == "declined":
            assert visit(port, "error=access_denied&state=test-state")[0] == 400
        return outcome != "Could not open"

    monkeypatch.setattr(oauth_callback.webbrowser, "open", browser)
    with pytest.raises(RuntimeError, match=outcome):
        asyncio.run(
            oauth_callback.receive_callback(
                "https://example.invalid/auth?state=test-state", port=port, timeout=0.05
            )
        )
    assert_closed(port)


def test_port_conflict_prevents_browser_launch(monkeypatch):
    monkeypatch.setattr(oauth_callback.webbrowser, "open", lambda url: pytest.fail())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        with pytest.raises(RuntimeError, match="Cannot start"):
            asyncio.run(
                oauth_callback.receive_callback(
                    "https://example.invalid/auth?state=test-state",
                    port=sock.getsockname()[1],
                )
            )
