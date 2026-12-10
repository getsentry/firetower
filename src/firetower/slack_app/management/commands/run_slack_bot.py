import logging
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from datadog import statsd
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection, transaction
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.socket_mode.builtin.connection import Connection

from firetower.slack_app.bolt import get_bolt_app
from firetower.slack_app.handlers.backfill_incident import run_backfill_worker

logger = logging.getLogger(__name__)

# The SDK pings every 10s, so a healthy socket has a pong younger than that.
STALE_AFTER_SECONDS = 15
WATCHDOG_INTERVAL_SECONDS = 5

_shutdown = threading.Event()
_state: dict[str, SocketModeHandler] = {}
_first_seen: tuple[str, float] | None = None


def _on_close(close_status_code: int, close_msg: str | None) -> None:
    logger.warning(
        "Slack WebSocket connection closed (code=%s): %s", close_status_code, close_msg
    )


def _on_error(error: Exception) -> None:
    logger.error("Slack WebSocket error: %s", error)


def _last_sign_of_life(session: Connection) -> float:
    """Return when this session last proved it was alive.

    That is the send time of the last ping Slack answered, or, before the
    first pong, the time we first saw the session.
    """
    global _first_seen  # noqa: PLW0603
    if session.last_ping_pong_time is not None:
        return session.last_ping_pong_time
    seen = _first_seen
    if seen is None or seen[0] != session.session_id:
        seen = (session.session_id, time.time())
        _first_seen = seen
    return seen[1]


def _socket_is_fresh(handler: SocketModeHandler) -> bool:
    """Return whether the Socket Mode connection is actually talking to Slack.

    ``client.is_connected()`` only checks that a socket object exists, so it
    stays true after Slack drops the connection. Pong freshness does not.
    """
    session = handler.client.current_session
    if session is None or not session.is_active():
        return False
    return time.time() - _last_sign_of_life(session) < STALE_AFTER_SECONDS


def _watchdog() -> None:
    """Reconnect as soon as the socket goes stale.

    The SDK only reconnects after five consecutive failed pings, which leaves
    the bot deaf for 40-50s after Slack drops the connection.
    """
    while not _shutdown.wait(WATCHDOG_INTERVAL_SECONDS):
        handler = _state.get("handler")
        if handler is None or _socket_is_fresh(handler):
            continue
        logger.warning("Slack WebSocket is stale, reconnecting")
        try:
            handler.client.connect_to_new_endpoint(force=True)
        except Exception:
            logger.exception("Slack WebSocket reconnect failed")


def _handle_shutdown(signum: int, frame: Any) -> None:
    logger.info("Received signal %d, shutting down", signum)
    _shutdown.set()


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self, *args: Any) -> None:
        handler = _state.get("handler")
        ws_ok = handler is not None and _socket_is_fresh(handler)
        statsd.gauge("slack_app.websocket.connected", 1 if ws_ok else 0)

        close_old_connections()
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout = '2s'")
                    cursor.execute("SELECT 1")
            db_ok = True
        except Exception:
            db_ok = False
        statsd.gauge("slack_app.db.connected", 1 if db_ok else 0)

        self.send_response(200 if ws_ok else 503)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _start_health_server() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Health check server listening on port %d", port)


class Command(BaseCommand):
    help = "Start the Slack bot in Socket Mode"

    def handle(self, *args: Any, **options: Any) -> None:
        _shutdown.clear()
        _start_health_server()
        threading.Thread(target=_watchdog, daemon=True).start()
        threading.Thread(
            target=run_backfill_worker, args=(_shutdown,), daemon=True
        ).start()
        signal.signal(signal.SIGTERM, _handle_shutdown)
        signal.signal(signal.SIGINT, _handle_shutdown)
        app_token = settings.SLACK["APP_TOKEN"]
        while not _shutdown.is_set():
            try:
                handler = SocketModeHandler(app=get_bolt_app(), app_token=app_token)
                # Each SocketModeHandler creates a fresh SocketModeClient with
                # empty listener lists, so appending here won't accumulate.
                handler.client.on_close_listeners.append(_on_close)
                handler.client.on_error_listeners.append(_on_error)
                logger.info("Starting Slack bot in Socket Mode")
                # Use connect() instead of start() so the thread isn't blocked
                # forever — start() calls Event().wait() which prevents SIGTERM
                # from triggering a graceful shutdown.
                handler.connect()
                # Publish only after connect() so the watchdog never races it.
                _state["handler"] = handler
                _shutdown.wait()
                logger.info("Shutdown requested, disconnecting handler")
                handler.close()
            except Exception as e:
                if _shutdown.is_set():
                    break
                logger.error("Slack bot crashed: %s, restarting in 5s", e)
                _shutdown.wait(timeout=5)
