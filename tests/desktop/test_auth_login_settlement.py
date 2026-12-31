from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "desktop-shell"))

from desktop.auth import AuthManager
from desktop.auth.client import OAuthError


def _login_manager(tmp_path: Path):
    order: list[Any] = []
    manager = AuthManager(root=tmp_path / "root", home=tmp_path / "home")
    manager._pending_verifier = "pkce-verifier"
    payload: dict[str, Any] = {}

    store = Mock()
    store.machine_id.return_value = "machine"
    store.load.side_effect = lambda: dict(payload)

    def save(data: dict[str, Any]) -> None:
        order.append("save")
        payload.clear()
        payload.update(data)

    store.save.side_effect = save
    manager._store = store

    client = Mock()
    client.userinfo_url = "https://tokengine.example/oauth/userinfo"
    client.exchange.return_value = {"access_token": "oauth-only", "expires_in": 3600}
    client.userinfo.return_value = {
        "sub": "u_1",
        "ai_token": "sk-business",
        "phone": "13800000000",
    }
    manager._client = client

    loopback = Mock()
    loopback.wait.return_value = {"ok": True, "code": "auth-code", "state": "state"}
    loopback.settle.side_effect = lambda result: order.append(
        ("settle", bool(result.get("ok")))
    )
    loopback.stop.side_effect = lambda: order.append("stop")
    return manager, loopback, order


def test_success_redirects_only_after_credentials_are_saved(tmp_path: Path) -> None:
    manager, loopback, order = _login_manager(tmp_path)
    with patch(
        "desktop.auth.manager.fetch_relay_models", return_value=([], {}, {})
    ), patch("desktop.auth.manager.ensure_tokengine_catalog"):
        manager._watchdog(
            loopback, "http://127.0.0.1:12345/authorize", "machine"
        )

    assert manager._result["ok"] is True
    assert order == ["save", ("settle", True), "stop"]
    assert loopback.settle.call_args.args[0]["ok"] is True


def test_exchange_failure_settles_as_failure_without_saving(tmp_path: Path) -> None:
    manager, loopback, order = _login_manager(tmp_path)
    manager._client.exchange.side_effect = OAuthError("exchange failed")

    manager._watchdog(loopback, "http://127.0.0.1:12345/authorize", "machine")

    assert manager._result["ok"] is False
    assert order == [("settle", False), "stop"]
    assert loopback.settle.call_args.args[0]["error"] == "exchange_failed"
    manager._store.save.assert_not_called()


def test_timeout_stops_loopback_without_redirecting(tmp_path: Path) -> None:
    manager, loopback, order = _login_manager(tmp_path)
    loopback.wait.side_effect = TimeoutError("timed out")

    manager._watchdog(loopback, "http://127.0.0.1:12345/authorize", "machine")

    assert manager._result["ok"] is False
    assert manager._result["error"] == "timeout"
    # A failure settle is harmless when no callback request is waiting.
    assert order == [("settle", False), "stop"]
