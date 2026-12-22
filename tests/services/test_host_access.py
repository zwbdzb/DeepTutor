"""Authorized-root resolution for phone-remote host directory access.

Semantics are shared with ``desktop-shell/desktop/relay/config.py``:
``RELAY_ALLOWED_ROOTS`` wins, otherwise enabled ``roots`` from
``<desktop root>/relay_config.json``, otherwise the legacy ``allowed_roots``
list, otherwise nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from deeptutor.services import host_access
from deeptutor.services.host_access import (
    DESKTOP_ROOT_ENV,
    RELAY_CONFIG_FILE,
    ROOTS_ENV,
    env_allowed_roots,
    is_phone_turn,
    relay_config_path,
    resolve_allowed_roots,
)


@pytest.fixture(autouse=True)
def _isolated_relay_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Never read the developer machine's real tray configuration.
    monkeypatch.delenv(ROOTS_ENV, raising=False)
    monkeypatch.setenv(DESKTOP_ROOT_ENV, str(tmp_path / "desktop-root"))


def _write_config(root: Path, payload: object) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / RELAY_CONFIG_FILE).write_text(json.dumps(payload), encoding="utf-8")


def test_relay_config_path_honours_explicit_root_and_desktop_root_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    injected = tmp_path / "injected"
    assert relay_config_path(injected) == injected / RELAY_CONFIG_FILE

    env_root = tmp_path / "from-env"
    monkeypatch.setenv(DESKTOP_ROOT_ENV, str(env_root))
    assert relay_config_path() == env_root / RELAY_CONFIG_FILE
    assert host_access.desktop_root() == env_root


def test_enabled_roots_from_relay_config(tmp_path: Path) -> None:
    root = tmp_path / "desktop-root"
    _write_config(
        root,
        {
            "roots": [
                {"path": "D:\\", "enabled": True},
                {"path": "C:\\Users\\70391", "enabled": True},
                {"path": "E:\\disabled", "enabled": False},
                {"path": "F:\\default-enabled"},
            ]
        },
    )

    assert resolve_allowed_roots(root) == ["D:\\", "C:\\Users\\70391", "F:\\default-enabled"]


def test_legacy_allowed_roots_list_is_supported(tmp_path: Path) -> None:
    root = tmp_path / "desktop-root"
    _write_config(root, {"allowed_roots": ["D:\\", " D:\\ ", "", "E:\\data", 7]})

    assert resolve_allowed_roots(root) == ["D:\\", "E:\\data"]


def test_environment_variable_overrides_relay_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "desktop-root"
    _write_config(root, {"roots": [{"path": "D:\\", "enabled": True}]})
    first, second = str(tmp_path / "a"), str(tmp_path / "b")
    monkeypatch.setenv(ROOTS_ENV, os.pathsep.join([first, second, first]))

    assert env_allowed_roots() == [first, second]
    assert resolve_allowed_roots(root) == [first, second]


def test_empty_environment_variable_overrides_to_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "desktop-root"
    _write_config(root, {"roots": [{"path": "D:\\", "enabled": True}]})
    monkeypatch.setenv(ROOTS_ENV, "")

    # Set-but-empty still wins: authorization is not silently restored from disk.
    assert env_allowed_roots() == []
    assert resolve_allowed_roots(root) == []


def test_missing_or_invalid_config_means_nothing_authorized(tmp_path: Path) -> None:
    missing_root = tmp_path / "missing"
    assert resolve_allowed_roots(missing_root) == []

    invalid = tmp_path / "invalid"
    invalid.mkdir()
    (invalid / RELAY_CONFIG_FILE).write_text("{not json", encoding="utf-8")
    assert resolve_allowed_roots(invalid) == []

    not_object = tmp_path / "list"
    _write_config(not_object, ["D:\\"])
    assert resolve_allowed_roots(not_object) == []

    empty = tmp_path / "empty"
    _write_config(empty, {})
    assert resolve_allowed_roots(empty) == []


def test_is_phone_turn_only_matches_phone_client_source() -> None:
    from deeptutor.core.context import UnifiedContext

    assert is_phone_turn(UnifiedContext(metadata={"client_source": "phone"})) is True
    assert is_phone_turn(UnifiedContext(metadata={"client_source": None})) is False
    assert is_phone_turn(UnifiedContext(metadata={})) is False
    assert is_phone_turn(UnifiedContext(metadata={"client_source": "desktop"})) is False
    assert is_phone_turn(object()) is False


def test_relative_roots_are_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "desktop-root"
    _write_config(root, {"roots": [{"path": ".", "enabled": True}, {"path": "D:\\"}]})
    assert resolve_allowed_roots(root) == ["D:\\"]

    monkeypatch.setenv(ROOTS_ENV, os.pathsep.join([".", "relative/dir", "D:\\"]))
    assert resolve_allowed_roots(root) == ["D:\\"]
