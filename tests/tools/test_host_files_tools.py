"""Behavior of the read-only phone-remote host directory tools."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from deeptutor.services.host_access import DESKTOP_ROOT_ENV, RELAY_CONFIG_FILE, ROOTS_ENV
from deeptutor.tools.host_files import HostListTool, HostReadTool


@pytest.fixture(autouse=True)
def _isolated_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the desktop root at a temp dir and start with no authorization."""
    desktop_root = tmp_path / "desktop-root"
    desktop_root.mkdir()
    monkeypatch.delenv(ROOTS_ENV, raising=False)
    monkeypatch.setenv(DESKTOP_ROOT_ENV, str(desktop_root))
    return desktop_root


def _authorize(monkeypatch: pytest.MonkeyPatch, *roots: Path | str) -> None:
    monkeypatch.setenv(ROOTS_ENV, os.pathsep.join(str(root) for root in roots))


@pytest.fixture
def allowed(tmp_path: Path) -> Path:
    root = tmp_path / "allowed"
    root.mkdir()
    return root


def _payload(result) -> dict:
    assert result.success is True, result.content
    return json.loads(result.content)


@pytest.mark.asyncio
async def test_host_list_without_path_returns_roots_and_top_level_entries(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, tmp_path: Path
) -> None:
    second = tmp_path / "second"
    second.mkdir()
    (allowed / "notes").mkdir()
    (allowed / "readme.txt").write_text("hello", encoding="utf-8")
    (second / "data.csv").write_text("a,b\n", encoding="utf-8")
    _authorize(monkeypatch, allowed, second)

    result = await HostListTool().execute(_language="zh")
    payload = _payload(result)

    assert payload["mode"] == "roots"
    assert payload["authorized_roots"] == [str(allowed), str(second)]
    by_root = {row["root"]: row for row in payload["roots"]}
    assert by_root[str(allowed)]["exists"] is True
    names = [entry["name"] for entry in by_root[str(allowed)]["entries"]]
    # Directories sort before files.
    assert names == ["notes", "readme.txt"]
    kinds = {entry["name"]: entry["type"] for entry in by_root[str(allowed)]["entries"]}
    assert kinds == {"notes": "directory", "readme.txt": "file"}
    assert [entry["name"] for entry in by_root[str(second)]["entries"]] == ["data.csv"]
    assert result.metadata["authorized_roots"] == [str(allowed), str(second)]


@pytest.mark.asyncio
async def test_host_list_reads_enabled_roots_from_tray_relay_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _isolated_roots: Path
) -> None:
    """The real desktop layout: relay_config.json written by the tray menu."""
    enabled = tmp_path / "enabled-dir"
    disabled = tmp_path / "disabled-dir"
    enabled.mkdir()
    disabled.mkdir()
    (enabled / "ok.txt").write_text("ok", encoding="utf-8")
    (_isolated_roots / RELAY_CONFIG_FILE).write_text(
        json.dumps(
            {
                "roots": [
                    {"path": str(enabled), "enabled": True},
                    {"path": str(disabled), "enabled": False},
                ]
            }
        ),
        encoding="utf-8",
    )

    payload = _payload(await HostListTool().execute(_language="zh"))
    assert payload["authorized_roots"] == [str(enabled)]
    assert [entry["name"] for entry in payload["roots"][0]["entries"]] == ["ok.txt"]

    # The unticked directory is still refused, and the copy says so accurately.
    refused = await HostReadTool().execute(
        path=str(disabled / "ok.txt"), _language="zh"
    )
    assert refused.success is False
    assert refused.metadata["host_error"] == "path_not_allowed"
    assert "该目录未授权" in refused.content
    assert str(enabled) in refused.content
    assert "可访问目录…" in refused.content


@pytest.mark.asyncio
async def test_host_list_directory_pagination(
    monkeypatch: pytest.MonkeyPatch, allowed: Path
) -> None:
    for index in range(7):
        (allowed / f"file_{index}.txt").write_text(str(index), encoding="utf-8")
    _authorize(monkeypatch, allowed)

    first = _payload(
        await HostListTool().execute(path=str(allowed), limit=3, _language="zh")
    )
    assert first["mode"] == "directory"
    assert first["returned"] == 3
    assert first["total_entries"] == 7
    assert first["has_more"] is True
    assert first["next_offset"] == 3
    assert [entry["name"] for entry in first["entries"]] == [
        "file_0.txt",
        "file_1.txt",
        "file_2.txt",
    ]

    second = _payload(
        await HostListTool().execute(path=str(allowed), offset=6, limit=3, _language="zh")
    )
    assert [entry["name"] for entry in second["entries"]] == ["file_6.txt"]
    assert second["has_more"] is False
    assert second["next_offset"] is None


@pytest.mark.asyncio
async def test_host_read_returns_text_and_paginates(
    monkeypatch: pytest.MonkeyPatch, allowed: Path
) -> None:
    text = "第一行\nsecond line\n第三行"
    target = allowed / "note.txt"
    target.write_bytes(text.encode("utf-8"))
    _authorize(monkeypatch, allowed)

    full = await HostReadTool().execute(path=str(target), _language="zh")
    assert full.success is True
    assert full.content == text
    assert full.metadata["host_read"]["total_chars"] == len(text)
    assert full.metadata["host_read"]["truncated"] is False

    page = await HostReadTool().execute(path=str(target), offset=4, limit=6, _language="zh")
    assert page.success is True
    assert page.metadata["host_read"]["truncated"] is True
    assert page.metadata["host_read"]["next_offset"] == 10
    assert page.content.startswith(text[4:10])
    assert "offset=10" in page.content


@pytest.mark.asyncio
async def test_host_read_offset_past_end_is_not_reported_as_empty_file(
    monkeypatch: pytest.MonkeyPatch, allowed: Path
) -> None:
    target = allowed / "note.txt"
    target.write_text("abcdef", encoding="utf-8")
    _authorize(monkeypatch, allowed)

    beyond = await HostReadTool().execute(path=str(target), offset=99, _language="zh")
    assert beyond.success is True
    assert "超出文件长度" in beyond.content
    assert "文件为空" not in beyond.content

    empty = allowed / "empty.txt"
    empty.write_text("", encoding="utf-8")
    empty_result = await HostReadTool().execute(path=str(empty), _language="zh")
    assert empty_result.success is True
    assert "文件为空" in empty_result.content


@pytest.mark.asyncio
async def test_host_read_rejects_path_outside_authorized_roots(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")
    _authorize(monkeypatch, allowed)

    result = await HostReadTool().execute(path=str(secret), _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "path_not_allowed"
    assert "该目录未授权" in result.content
    assert str(allowed) in result.content
    assert "可访问目录…" in result.content
    assert "top secret" not in result.content


@pytest.mark.asyncio
async def test_host_read_rejects_parent_traversal(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")
    _authorize(monkeypatch, allowed)

    traversal = os.path.join(str(allowed), "..", "secret.txt")
    result = await HostReadTool().execute(path=traversal, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "path_not_allowed"
    assert "该目录未授权" in result.content


@pytest.mark.asyncio
async def test_host_list_rejects_sibling_directory_sharing_name_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    allowed = tmp_path / "allowed"
    sibling = tmp_path / "allowed-evil"
    allowed.mkdir()
    sibling.mkdir()
    (sibling / "leak.txt").write_text("x", encoding="utf-8")
    _authorize(monkeypatch, allowed)

    result = await HostListTool().execute(path=str(sibling), _language="zh")
    assert result.success is False
    assert result.metadata["host_error"] == "path_not_allowed"

    read = await HostReadTool().execute(path=str(sibling / "leak.txt"), _language="zh")
    assert read.success is False
    assert read.metadata["host_error"] == "path_not_allowed"


@pytest.mark.asyncio
async def test_symlink_pointing_outside_authorized_root_is_rejected(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")
    link = allowed / "link.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform/user")
    _authorize(monkeypatch, allowed)

    result = await HostReadTool().execute(path=str(link), _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "path_not_allowed"
    assert "该目录未授权" in result.content


@pytest.mark.asyncio
async def test_unauthorized_message_lists_every_authorized_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    other = tmp_path / "other"
    for path in (first, second, other):
        path.mkdir()
    _authorize(monkeypatch, first, second)

    result = await HostListTool().execute(path=str(other), _language="zh")

    assert result.success is False
    assert "该目录未授权" in result.content
    assert str(first) in result.content
    assert str(second) in result.content
    assert "可访问目录…" in result.content
    assert result.metadata["authorized_roots"] == [str(first), str(second)]


@pytest.mark.asyncio
async def test_no_authorized_roots_is_reported_distinctly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = await HostListTool().execute(_language="zh")
    assert listed.success is False
    assert listed.metadata["host_error"] == "no_authorized_roots"
    assert "电脑还没有配置可访问目录" in listed.content
    assert "可访问目录…" in listed.content
    assert "该目录未授权" not in listed.content

    read = await HostReadTool().execute(path="/tmp/anything.txt", _language="zh")
    assert read.success is False
    assert read.metadata["host_error"] == "no_authorized_roots"
    assert "电脑还没有配置可访问目录" in read.content

    english = await HostListTool().execute(_language="en")
    assert english.success is False
    assert "No accessible directories have been configured" in english.content
    assert "Accessible folders" in english.content


@pytest.mark.asyncio
async def test_host_read_rejects_directory_and_binary_and_missing(
    monkeypatch: pytest.MonkeyPatch, allowed: Path
) -> None:
    binary = allowed / "image.bin"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    _authorize(monkeypatch, allowed)

    on_dir = await HostReadTool().execute(path=str(allowed), _language="zh")
    assert on_dir.success is False
    assert on_dir.metadata["host_error"] == "not_a_file"

    on_binary = await HostReadTool().execute(path=str(binary), _language="zh")
    assert on_binary.success is False
    assert on_binary.metadata["host_error"] == "binary_file"

    missing = await HostReadTool().execute(
        path=str(allowed / "nope.txt"), _language="zh"
    )
    assert missing.success is False
    assert missing.metadata["host_error"] == "not_found"

    list_missing = await HostListTool().execute(
        path=str(allowed / "nope"), _language="zh"
    )
    assert list_missing.success is False
    assert list_missing.metadata["host_error"] == "not_found"

    list_file = await HostListTool().execute(
        path=str(allowed / "image.bin"), _language="zh"
    )
    assert list_file.success is False
    assert list_file.metadata["host_error"] == "not_a_directory"


@pytest.mark.asyncio
async def test_relative_path_is_refused_with_guidance(
    monkeypatch: pytest.MonkeyPatch, allowed: Path
) -> None:
    _authorize(monkeypatch, allowed)

    result = await HostListTool().execute(path="relative/dir", _language="zh")
    assert result.success is False
    assert result.metadata["host_error"] == "path_not_absolute"
    assert str(allowed) in result.content


def test_tools_are_registered_with_prompt_hints() -> None:
    from deeptutor.tools.builtin_specs import BUILTIN_TOOL_NAMES

    assert "host_list" in BUILTIN_TOOL_NAMES
    assert "host_read" in BUILTIN_TOOL_NAMES
    for tool in (HostListTool(), HostReadTool()):
        definition = tool.get_definition()
        for language in ("zh", "en"):
            hints = tool.get_prompt_hints(language=language)
            assert hints.short_description
            assert hints.when_to_use
    assert {p.name for p in HostListTool().get_definition().parameters} >= {"path", "offset", "limit"}
    assert {p.name for p in HostReadTool().get_definition().parameters} >= {"path", "offset", "limit"}
