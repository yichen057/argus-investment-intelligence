from __future__ import annotations

import asyncio
import secrets
import webbrowser
from urllib.parse import parse_qs, urlsplit

import h11

HOST = "127.0.0.1"
PORT = 8766
CALLBACK_URI = f"http://{HOST}:{PORT}/callback"


async def receive_callback(
    authorization_url: str, *, port: int = PORT, timeout: float = 300
) -> tuple[str, str]:
    """Listen only while the SDK is waiting for this browser authorization."""
    states = parse_qs(urlsplit(authorization_url).query, keep_blank_values=True).get(
        "state"
    )
    if not states or len(states) != 1 or not states[0] or not states[0].isascii():
        raise RuntimeError("Missing or invalid Robinhood authorization state.")
    state = states[0]
    result = asyncio.get_running_loop().create_future()
    connections: set[asyncio.StreamWriter] = set()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connections.add(writer)
        try:
            async with asyncio.timeout(5):
                request = await _read_request(reader)
                if result.done():
                    _reply(writer, 410, "This login has already completed.")
                    return
                if (
                    request.method != b"GET"
                    or (b"host", f"{HOST}:{port}".encode()) not in request.headers
                ):
                    _reply(writer, 400, "Invalid local request.")
                    return
                target = urlsplit(request.target.decode("ascii"))
                if target.path != "/callback" or target.scheme or target.netloc:
                    _reply(writer, 404, "Unknown callback path.")
                    return
                params = parse_qs(
                    target.query, keep_blank_values=True, max_num_fields=32
                )
                received = params.get("state", [])
                if (
                    len(received) != 1
                    or not received[0].isascii()
                    or not secrets.compare_digest(received[0], state)
                ):
                    _reply(writer, 400, "Please use the latest Argus login tab.")
                    return
                if "error" in params:
                    _reply(
                        writer, 400, "Authorization declined. Restart login in Argus."
                    )
                    result.set_exception(
                        RuntimeError("Robinhood authorization declined.")
                    )
                    return
                codes = params.get("code", [])
                if len(codes) != 1 or not codes[0].strip():
                    _reply(writer, 400, "Invalid authorization response.")
                    return
                _reply(
                    writer,
                    200,
                    "Argus received the Robinhood callback. You can close this tab.",
                )
                result.set_result((codes[0], state))
        except (
            OSError,
            ValueError,
            h11.RemoteProtocolError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            # Malformed requests must never log the URL or terminate a valid login.
            pass
        finally:
            writer.close()
            connections.discard(writer)

    try:
        server = await asyncio.start_server(handle, HOST, port, limit=16384)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot start Robinhood callback on {HOST}:{port}."
        ) from exc
    async with server:
        try:
            print(
                "Complete Robinhood authorization in your browser. Waiting for callback..."
            )
            if not await asyncio.to_thread(webbrowser.open, authorization_url):
                raise RuntimeError(
                    "Could not open the browser for Robinhood authorization."
                )
            return await asyncio.wait_for(result, timeout)
        except TimeoutError as exc:
            raise RuntimeError(
                "Robinhood authorization timed out. Run authorize again."
            ) from exc
        finally:
            for writer in connections:
                writer.close()


async def _read_request(reader: asyncio.StreamReader) -> h11.Request:
    connection = h11.Connection(h11.SERVER)
    connection.receive_data(await reader.readuntil(b"\r\n\r\n"))
    request = connection.next_event()
    if not isinstance(request, h11.Request):
        raise ValueError("Expected an HTTP request.")
    return request


def _reply(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    # All text is static. Remove the query from browser history after the redirect.
    body = (
        "<!doctype html><title>Argus | Robinhood</title>"
        "<script>history.replaceState(null, '', '/callback')</script>"
        f"<h1>Argus</h1><p>{message}</p>"
    ).encode()
    writer.write(
        f"HTTP/1.1 {status} {'OK' if status == 200 else 'Error'}\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
        "Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; frame-ancestors 'none'\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
