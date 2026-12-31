from __future__ import annotations

import http.client
import sys
import threading
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "desktop-shell"))

from desktop.auth.loopback import LoopbackServer


def _get(port: int, path: str) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read().decode("utf-8")
        headers = {key.lower(): value for key, value in response.getheaders()}
        return response.status, headers, body
    finally:
        conn.close()


def _in_background(
    fn: Callable[[], Any],
) -> tuple[threading.Thread, dict[str, Any]]:
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:  # pragma: no cover - asserted by the test
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


SUCCESS_URL = "https://tokengine.example/oauth/desktop-success"


def test_callback_waits_for_settle_then_redirects_to_brand_success_page() -> None:
    server = LoopbackServer("state-ok", success_url=SUCCESS_URL)
    port = server.start()
    try:
        thread, box = _in_background(
            lambda: _get(port, "/authorize?code=abc&state=state-ok")
        )
        result = server.wait(timeout=2)
        assert result["ok"] is True
        assert result["code"] == "abc"
        # The browser must still be waiting while credentials are being exchanged.
        assert "value" not in box

        server.settle({"ok": True})
        # AuthManager settles and stops the server back-to-back in real use.
        server.stop()
        thread.join(timeout=5)
        assert not thread.is_alive()
        status, headers, _body = box["value"]
        assert status == 302
        assert headers["location"] == SUCCESS_URL
        assert headers["cache-control"] == "no-store"
    finally:
        server.stop()


def test_failed_settle_keeps_browser_on_local_error_page() -> None:
    server = LoopbackServer("state-ok", success_url=SUCCESS_URL)
    port = server.start()
    try:
        thread, box = _in_background(
            lambda: _get(port, "/authorize?code=abc&state=state-ok")
        )
        assert server.wait(timeout=2)["ok"] is True
        server.settle(
            {
                "ok": False,
                "error": "exchange_failed",
                "detail": "invalid_grant",
            }
        )
        server.stop()
        thread.join(timeout=5)
        assert not thread.is_alive()
        status, headers, body = box["value"]
        assert status == 200
        assert "location" not in headers
        assert "exchange_failed" in body
        assert "invalid_grant" in body
    finally:
        server.stop()


def test_platform_error_callback_responds_immediately_with_failure_page() -> None:
    server = LoopbackServer("state-ok", success_url=SUCCESS_URL)
    port = server.start()
    try:
        status, headers, body = _get(
            port, "/authorize?error=access_denied&error_description=denied&state=state-ok"
        )
        assert status == 200
        assert "location" not in headers
        assert "access_denied" in body
        result = server.wait(timeout=1)
        assert result["ok"] is False
        assert result["error"] == "access_denied"
    finally:
        server.stop()


def test_duplicate_callback_before_settle_does_not_override_first_result() -> None:
    server = LoopbackServer("state-ok", success_url=SUCCESS_URL)
    port = server.start()
    try:
        first, first_box = _in_background(
            lambda: _get(port, "/authorize?code=first&state=state-ok")
        )
        assert server.wait(timeout=2)["code"] == "first"
        status, headers, _body = _get(
            port, "/authorize?code=second&state=state-ok"
        )
        assert status == 204
        assert "location" not in headers

        server.settle({"ok": True})
        first.join(timeout=5)
        status, headers, _body = first_box["value"]
        assert status == 302
        assert headers["location"] == SUCCESS_URL
    finally:
        server.stop()
