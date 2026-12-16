import base64
import hashlib
import logging
import re
import socket
import threading
import time
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from slack_sdk.socket_mode.builtin.client import SocketModeClient
from slack_sdk.socket_mode.builtin.connection import Connection
from slack_sdk.web import WebClient

from firetower.slack_app.management.commands import run_slack_bot
from firetower.slack_app.management.commands.run_slack_bot import (
    STALE_AFTER_SECONDS,
    _socket_is_fresh,
    _watchdog,
)

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def reset_module_state() -> Iterator[None]:
    run_slack_bot._state.clear()
    run_slack_bot._first_seen = None
    run_slack_bot._shutdown.clear()
    yield
    run_slack_bot._state.clear()
    run_slack_bot._first_seen = None
    run_slack_bot._shutdown.clear()


@pytest.fixture
def now() -> Iterator[MagicMock | AsyncMock]:
    with patch.object(run_slack_bot.time, "time", return_value=NOW) as mock_time:
        yield mock_time


def _handler(
    last_ping_pong_time: float | None = None,
    active: bool = True,
    session_id: str = "s1",
) -> MagicMock:
    session = MagicMock()
    session.session_id = session_id
    session.is_active.return_value = active
    session.last_ping_pong_time = last_ping_pong_time
    handler = MagicMock()
    handler.client.current_session = session
    return handler


def test_connection_exposes_the_fields_we_read() -> None:
    connection = Connection(url="wss://example.invalid", logger=logging.getLogger())
    assert connection.last_ping_pong_time is None
    assert hasattr(connection, "session_id")


class TestSocketIsFresh:
    def test_recent_pong_is_fresh(self, now: MagicMock) -> None:
        assert _socket_is_fresh(_handler(last_ping_pong_time=NOW - 9))

    def test_old_pong_is_stale(self, now: MagicMock) -> None:
        handler = _handler(last_ping_pong_time=NOW - STALE_AFTER_SECONDS)
        assert not _socket_is_fresh(handler)

    def test_missing_session_is_stale(self, now: MagicMock) -> None:
        handler = _handler()
        handler.client.current_session = None
        assert not _socket_is_fresh(handler)

    def test_inactive_session_is_stale(self, now: MagicMock) -> None:
        assert not _socket_is_fresh(_handler(last_ping_pong_time=NOW, active=False))

    def test_new_session_is_fresh_until_it_misses_its_first_pong(
        self, now: MagicMock
    ) -> None:
        handler = _handler()
        assert _socket_is_fresh(handler)

        now.return_value = NOW + STALE_AFTER_SECONDS
        assert not _socket_is_fresh(handler)

    def test_new_session_gets_its_own_grace_period(self, now: MagicMock) -> None:
        assert _socket_is_fresh(_handler(session_id="s1"))

        now.return_value = NOW + STALE_AFTER_SECONDS
        assert _socket_is_fresh(_handler(session_id="s2"))


class TestWatchdog:
    def _run_one_tick(self) -> None:
        checks = iter([False, True])
        with patch.object(
            run_slack_bot._shutdown, "wait", side_effect=lambda _: next(checks)
        ):
            _watchdog()

    def test_reconnects_stale_socket(self, now: MagicMock) -> None:
        handler = _handler(last_ping_pong_time=NOW - 60)
        run_slack_bot._state["handler"] = handler

        self._run_one_tick()

        handler.client.connect_to_new_endpoint.assert_called_once_with(force=True)

    def test_leaves_fresh_socket_alone(self, now: MagicMock) -> None:
        handler = _handler(last_ping_pong_time=NOW - 1)
        run_slack_bot._state["handler"] = handler

        self._run_one_tick()

        handler.client.connect_to_new_endpoint.assert_not_called()

    def test_survives_a_failed_reconnect(self, now: MagicMock) -> None:
        handler = _handler(last_ping_pong_time=NOW - 60)
        handler.client.connect_to_new_endpoint.side_effect = RuntimeError("boom")
        run_slack_bot._state["handler"] = handler

        checks = iter([False, False, True])
        with patch.object(
            run_slack_bot._shutdown, "wait", side_effect=lambda _: next(checks)
        ):
            _watchdog()

        assert handler.client.connect_to_new_endpoint.call_count == 2

    def test_stops_on_shutdown(self) -> None:
        run_slack_bot._shutdown.set()
        thread = threading.Thread(target=_watchdog)
        thread.start()
        thread.join(timeout=1)
        assert not thread.is_alive()


class FakeSlackSocketServer:
    """Minimal WebSocket server that answers pings and can drop a connection.

    Speaks just enough of RFC 6455 for slack-sdk's builtin Socket Mode client:
    the upgrade handshake, and a pong for every ping it receives.
    """

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self._listener.getsockname()[1]}/"
        self.connections: list[socket.socket] = []
        self.connected = threading.Condition()
        self._dropped: set[socket.socket] = set()
        threading.Thread(target=self._accept_forever, daemon=True).start()

    def wait_for_connections(self, count: int, timeout: float) -> bool:
        with self.connected:
            return self.connected.wait_for(
                lambda: len(self.connections) >= count, timeout
            )

    def drop(self, index: int) -> None:
        """Drop a connection the way prod sees it.

        The client's reads just return EOF and its pings go unanswered, so
        nothing raises on the client's receive path.
        """
        conn = self.connections[index]
        self._dropped.add(conn)
        conn.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        self._listener.close()
        for conn in self.connections:
            conn.close()

    def _accept_forever(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self._handshake(conn)
            with self.connected:
                self.connections.append(conn)
                self.connected.notify_all()
            threading.Thread(
                target=self._answer_pings, args=(conn,), daemon=True
            ).start()

    def _handshake(self, conn: socket.socket) -> None:
        request = b""
        while b"\r\n\r\n" not in request:
            request += conn.recv(4096)
        key = re.search(rb"Sec-WebSocket-Key: (\S+)", request, re.I)
        assert key is not None
        accept = base64.b64encode(
            hashlib.sha1(
                key.group(1) + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            ).digest()
        )
        conn.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
        )

    def _answer_pings(self, conn: socket.socket) -> None:
        try:
            while True:
                opcode, length = conn.recv(1)[0] & 0x0F, conn.recv(1)[0] & 0x7F
                mask = conn.recv(4)
                payload = bytes(
                    b ^ mask[i % 4] for i, b in enumerate(conn.recv(length))
                )
                if opcode == 0x9 and conn not in self._dropped:
                    conn.sendall(bytes([0x8A, len(payload)]) + payload)
        except (OSError, IndexError):
            return


@pytest.fixture
def slack_server() -> Iterator[FakeSlackSocketServer]:
    server = FakeSlackSocketServer()
    yield server
    server.close()


def test_watchdog_reconnects_after_slack_drops_the_socket(
    slack_server: FakeSlackSocketServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Prod timing scaled down 5x; the SDK alone takes 8s+ to notice the drop."""
    client = SocketModeClient(
        app_token="xapp-test", web_client=WebClient(token="xoxb-test"), ping_interval=2
    )
    handler = MagicMock()
    handler.client = client
    watchdog = threading.Thread(target=_watchdog, daemon=True)

    with (
        patch.object(client, "issue_new_wss_url", return_value=slack_server.url),
        patch.object(run_slack_bot, "STALE_AFTER_SECONDS", 3),
        patch.object(run_slack_bot, "WATCHDOG_INTERVAL_SECONDS", 0.5),
        caplog.at_level(logging.WARNING, logger=run_slack_bot.__name__),
    ):
        try:
            client.connect()
            assert slack_server.wait_for_connections(1, timeout=5)
            run_slack_bot._state["handler"] = handler
            watchdog.start()
            time.sleep(2.5)
            assert _socket_is_fresh(handler)

            slack_server.drop(0)

            assert slack_server.wait_for_connections(2, timeout=6)
            assert "Slack WebSocket is stale, reconnecting" in caplog.text
        finally:
            run_slack_bot._shutdown.set()
            watchdog.join(timeout=2)
            client.close()
