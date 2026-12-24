"""Behavior of the phone-remote host directory tools (list / read / send)."""

from __future__ import annotations

import hashlib
import json
import os
import random
import zipfile
from pathlib import Path

import pytest

from deeptutor.services import host_access
from deeptutor.services.host_access import (
    DESKTOP_ROOT_ENV,
    PHONE_SHARED_DIR,
    RELAY_CONFIG_FILE,
    ROOTS_ENV,
)
from deeptutor.services.host_send import sanitize_shared_filename
from deeptutor.tools.host_files import HostListTool, HostReadTool, HostSendFileTool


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


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A throwaway content workspace bound to ``tmp_path`` (no real user data)."""
    from deeptutor.services.path_service import PathService
    from deeptutor.services.workspace import ContentWorkspaceService
    from deeptutor.services.workspace import service as service_module

    paths = PathService(workspace_root=tmp_path / "runtime")
    paths.ensure_all_directories()
    monkeypatch.setattr(service_module, "get_path_service", lambda: paths)
    monkeypatch.delenv("DEEPTUTOR_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("DEEPTUTOR_WORKSPACE_ALLOWED_ROOTS", raising=False)
    service = ContentWorkspaceService()
    return service, service.current_binding()


def _phone_shared(binding) -> Path:
    return Path(binding.root) / "outputs" / "phone-shared"


def _shared_entries(binding) -> list[str]:
    shared = _phone_shared(binding)
    if not shared.exists():
        return []
    return sorted(path.name for path in shared.iterdir())


async def _send(path: object, **kwargs):
    return await HostSendFileTool().execute(path=str(path), **kwargs)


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
    assert "host_send_file" in BUILTIN_TOOL_NAMES
    for tool in (HostListTool(), HostReadTool(), HostSendFileTool()):
        definition = tool.get_definition()
        for language in ("zh", "en"):
            hints = tool.get_prompt_hints(language=language)
            assert hints.short_description
            assert hints.when_to_use
    assert {p.name for p in HostListTool().get_definition().parameters} >= {"path", "offset", "limit"}
    assert {p.name for p in HostReadTool().get_definition().parameters} >= {"path", "offset", "limit"}
    send_params = {p.name: p for p in HostSendFileTool().get_definition().parameters}
    assert set(send_params) == {"path", "compress", "title", "caption"}
    assert send_params["path"].required is True
    assert send_params["compress"].required is False
    assert send_params["compress"].type == "boolean"


# --------------------------------------------------------------------------- #
# host_send_file
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_host_send_file_sends_regular_file_as_attachment_card(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    service, binding = workspace
    data = "季度报告\nline two\n".encode("utf-8")
    source = allowed / "报告 2026.txt"
    source.write_bytes(data)

    result = await _send(source, _language="zh")

    assert result.success is True, result.content
    rows = result.metadata["workspace_items"]
    assert len(rows) == 1
    row = rows[0]
    assert {
        "workspace_id",
        "workspace_item_id",
        "relative_path",
        "filename",
        "mime_type",
        "size_bytes",
        "sha256",
        "url",
        "title",
        "caption",
        "generated",
    } <= set(row)
    assert row["workspace_id"] == binding.workspace_id
    assert row["relative_path"] == "outputs/phone-shared/报告 2026.txt"
    assert row["relative_path"].startswith(PHONE_SHARED_DIR + "/")
    assert row["filename"] == "报告 2026.txt"
    assert row["mime_type"].startswith("text/plain")
    assert row["size_bytes"] == len(data)
    assert row["sha256"] == hashlib.sha256(data).hexdigest()
    assert row["url"].startswith("/files/workspace-items/")
    assert row["title"] == "报告 2026.txt"
    assert row["caption"] == ""
    assert row["generated"] is True
    assert result.sources == [{"type": "workspace_item", **row}]

    shared_file = _phone_shared(binding) / "报告 2026.txt"
    assert shared_file.read_bytes() == data

    # The published card resolves back to the exact bytes the phone downloads.
    blob, item = service.resolve_published_item(row["workspace_id"], row["workspace_item_id"])
    assert blob.read_bytes() == data
    assert item.relative_path == "outputs/phone-shared/报告 2026.txt"

    host_send = result.metadata["host_send"]
    assert host_send["compressed"] is False
    assert host_send["source_kind"] == "file"
    assert host_send["filename"] == "报告 2026.txt"
    assert result.metadata["authorized_roots"] == [str(allowed)]

    assert "已把文件「报告 2026.txt」发送给用户" in result.content
    assert "附件卡片" in result.content
    assert "绝对路径" in result.content and "不要" in result.content
    assert str(allowed) not in result.content
    assert row["url"] not in result.content
    assert "/files/" not in result.content


@pytest.mark.asyncio
async def test_host_send_file_passes_title_and_caption_to_the_card(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    source = allowed / "draft.md"
    source.write_bytes(b"# hi\n")

    result = await _send(source, title="  草稿  ", caption="  请查收  ", _language="zh")

    assert result.success is True, result.content
    row = result.metadata["workspace_items"][0]
    assert row["title"] == "草稿"
    assert row["caption"] == "请查收"


@pytest.mark.asyncio
async def test_host_send_file_compress_true_packs_file_into_zip(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    data = "第一行\nsecond line\n" * 50
    source = allowed / "notes.txt"
    source.write_bytes(data.encode("utf-8"))

    result = await _send(source, compress=True, _language="zh")

    assert result.success is True, result.content
    row = result.metadata["workspace_items"][0]
    assert row["relative_path"] == "outputs/phone-shared/notes.zip"
    assert row["filename"] == "notes.zip"
    assert row["mime_type"] in {"application/zip", "application/x-zip-compressed"}
    assert row["generated"] is True
    zip_path = _phone_shared(binding) / "notes.zip"
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.namelist() == ["notes.txt"]
        assert archive.read("notes.txt").decode("utf-8") == data
    host_send = result.metadata["host_send"]
    assert host_send["compressed"] is True
    assert host_send["source_kind"] == "file"
    assert host_send["original_name"] == "notes.txt"
    assert host_send["original_size_bytes"] == len(data.encode("utf-8"))
    assert host_send["size_bytes"] == zip_path.stat().st_size
    assert "已把文件「notes.txt」压缩为「notes.zip」" in result.content
    assert "zip" in result.content
    assert "压缩包" in result.content


@pytest.mark.asyncio
async def test_host_send_file_packs_folder_as_zip_with_full_tree(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace, tmp_path: Path
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    folder = allowed / "项目资料"
    (folder / "sub" / "deep").mkdir(parents=True)
    (folder / "empty").mkdir()
    (folder / "a.txt").write_bytes(b"alpha")
    (folder / "sub" / "b.md").write_bytes(b"# beta\n")
    (folder / "sub" / "deep" / "c.bin").write_bytes(bytes(range(256)))
    secret = tmp_path / "outside-secret.txt"
    secret.write_bytes(b"top secret")
    try:
        os.symlink(secret, folder / "escape.txt")
    except (OSError, NotImplementedError):
        pass
    try:
        os.symlink(tmp_path, folder / "escape-dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pass

    result = await _send(folder, _language="zh")

    assert result.success is True, result.content
    row = result.metadata["workspace_items"][0]
    assert row["relative_path"] == "outputs/phone-shared/项目资料.zip"
    assert row["filename"] == "项目资料.zip"
    zip_path = _phone_shared(binding) / "项目资料.zip"
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
        assert "项目资料/a.txt" in names
        assert "项目资料/sub/b.md" in names
        assert "项目资料/sub/deep/c.bin" in names
        assert "项目资料/empty/" in names
        # Symlinks inside the folder (file and directory) are never archived.
        assert not any("escape" in name for name in names)
        assert archive.read("项目资料/a.txt") == b"alpha"
        assert archive.read("项目资料/sub/b.md") == b"# beta\n"
        assert archive.read("项目资料/sub/deep/c.bin") == bytes(range(256))
    host_send = result.metadata["host_send"]
    assert host_send["compressed"] is True
    assert host_send["source_kind"] == "directory"
    assert host_send["archive_entries"] == 4
    assert host_send["original_size_bytes"] == len(b"alpha") + len(b"# beta\n") + 256
    assert "已把文件夹「项目资料」" in result.content
    assert "打包为「项目资料.zip」" in result.content


@pytest.mark.asyncio
async def test_host_send_file_refuses_unauthorized_paths_without_workspace_residue(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, tmp_path: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top secret")

    direct = await _send(secret, _language="zh")
    assert direct.success is False
    assert direct.metadata["host_error"] == "path_not_allowed"
    assert "该目录未授权" in direct.content
    assert str(allowed) in direct.content
    assert "可访问目录…" in direct.content
    assert "top secret" not in direct.content
    assert "workspace_items" not in direct.metadata

    traversal = await _send(os.path.join(str(allowed), "..", "secret.txt"), _language="zh")
    assert traversal.success is False
    assert traversal.metadata["host_error"] == "path_not_allowed"

    sibling = tmp_path / "allowed-evil"
    sibling.mkdir()
    (sibling / "leak.txt").write_bytes(b"leak")
    shared_prefix = await _send(sibling / "leak.txt", _language="zh")
    assert shared_prefix.success is False
    assert shared_prefix.metadata["host_error"] == "path_not_allowed"

    link = allowed / "link.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        linked = await _send(link, _language="zh")
        assert linked.success is False
        assert linked.metadata["host_error"] == "path_not_allowed"
        assert "top secret" not in linked.content

    assert _shared_entries(binding) == []
    assert not _phone_shared(binding).exists()


@pytest.mark.asyncio
async def test_host_send_file_without_authorized_roots_reports_unconfigured(
    tmp_path: Path, workspace
) -> None:
    _, binding = workspace
    # No _authorize() call: the isolated desktop root has no relay_config.json.
    result = await _send(tmp_path / "whatever.txt", _language="zh")
    assert result.success is False
    assert result.metadata["host_error"] == "no_authorized_roots"
    assert "电脑还没有配置可访问目录" in result.content
    assert "可访问目录…" in result.content
    assert _shared_entries(binding) == []


@pytest.mark.asyncio
async def test_host_send_file_refuses_oversized_file_without_compress(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    monkeypatch.setattr(host_access, "MAX_SEND_BYTES", 1024)
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    big = allowed / "big.bin"
    big.write_bytes(random.Random(7).randbytes(4096))

    result = await _send(big, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "too_large"
    assert result.metadata["authorized_roots"] == [str(allowed)]
    assert "big.bin" in result.content
    assert "1 KB" in result.content
    assert "compress=true" in result.content
    assert "「文件」页" in result.content
    assert "1 GiB" in result.content
    assert "workspace_items" not in result.metadata
    assert result.sources == []
    # Nothing was copied or even reserved.
    assert _shared_entries(binding) == []
    assert not _phone_shared(binding).exists()

    english = await _send(big, _language="en")
    assert english.success is False
    assert english.metadata["host_error"] == "too_large"
    assert "compress=true" in english.content
    assert '"Files" page' in english.content


@pytest.mark.asyncio
async def test_host_send_file_compresses_oversized_compressible_file_when_zip_fits(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    monkeypatch.setattr(host_access, "MAX_SEND_BYTES", 2048)
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    data = ("重复的日志行 repeated log line\n" * 4000).encode("utf-8")
    assert len(data) > 2048
    source = allowed / "server.log"
    source.write_bytes(data)

    rejected = await _send(source, _language="zh")
    assert rejected.success is False
    assert rejected.metadata["host_error"] == "too_large"
    assert _shared_entries(binding) == []

    result = await _send(source, compress=True, _language="zh")

    assert result.success is True, result.content
    row = result.metadata["workspace_items"][0]
    assert row["filename"] == "server.zip"
    assert row["size_bytes"] <= 2048
    with zipfile.ZipFile(_phone_shared(binding) / "server.zip") as archive:
        assert archive.read("server.log") == data


@pytest.mark.asyncio
async def test_host_send_file_removes_zip_when_still_too_large_after_compress(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    monkeypatch.setattr(host_access, "MAX_SEND_BYTES", 64)
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    source = allowed / "random.bin"
    source.write_bytes(random.Random(20261224).randbytes(4096))

    result = await _send(source, compress=True, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "too_large_after_compress"
    assert "已删除压缩包" in result.content
    assert "compress=true" in result.content
    assert "「文件」页" in result.content
    assert "1 GiB" in result.content
    assert result.sources == []
    # The partial zip is gone; nothing remains to be picked up or downloaded.
    assert _shared_entries(binding) == []
    assert list(Path(binding.root).rglob("*.zip")) == []


@pytest.mark.asyncio
async def test_host_send_file_skips_compress_retry_for_already_compressed_file(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    monkeypatch.setattr(host_access, "MAX_SEND_BYTES", 1024)
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    source = allowed / "clip.mp4"
    source.write_bytes(b"\x00\x00\x00\x18ftypmp42" + random.Random(3).randbytes(4096))

    result = await _send(source, compress=True, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "too_large_after_compress"
    assert "已压缩格式" in result.content
    assert "「文件」页" in result.content
    assert "1 GiB" in result.content
    # Refused up front: no doomed zip was ever written.
    assert _shared_entries(binding) == []


@pytest.mark.asyncio
async def test_host_send_file_never_overwrites_existing_shared_files(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    source = allowed / "report.txt"
    source.write_bytes(b"first version")
    first = await _send(source, _language="zh")
    assert first.success is True, first.content
    source.write_bytes(b"second version")
    second = await _send(source, _language="zh")
    assert second.success is True, second.content
    source.write_bytes(b"third version")
    third = await _send(source, _language="zh")
    assert third.success is True, third.content

    names = [r.metadata["workspace_items"][0]["filename"] for r in (first, second, third)]
    assert names == ["report.txt", "report (1).txt", "report (2).txt"]
    shared = _phone_shared(binding)
    assert (shared / "report.txt").read_bytes() == b"first version"
    assert (shared / "report (1).txt").read_bytes() == b"second version"
    assert (shared / "report (2).txt").read_bytes() == b"third version"
    ids = [r.metadata["workspace_items"][0]["workspace_item_id"] for r in (first, second, third)]
    assert len(set(ids)) == 3

    # A pre-existing file that the tool did not create is protected too.
    (shared / "manual.txt").write_bytes(b"keep me")
    manual_source = allowed / "manual.txt"
    manual_source.write_bytes(b"new content")
    fourth = await _send(manual_source, _language="zh")
    assert fourth.success is True, fourth.content
    assert fourth.metadata["workspace_items"][0]["filename"] == "manual (1).txt"
    assert (shared / "manual.txt").read_bytes() == b"keep me"
    assert (shared / "manual (1).txt").read_bytes() == b"new content"

    # Zips follow the same rule.
    zip_source = allowed / "notes.txt"
    zip_source.write_bytes(b"zip me")
    z1 = await _send(zip_source, compress=True, _language="zh")
    z2 = await _send(zip_source, compress=True, _language="zh")
    assert [
        z1.metadata["workspace_items"][0]["filename"],
        z2.metadata["workspace_items"][0]["filename"],
    ] == ["notes.zip", "notes (1).zip"]


def test_sanitize_shared_filename_removes_unsafe_characters() -> None:
    # CJK, spaces, brackets and a single dot are preserved.
    assert sanitize_shared_filename("会议纪要（终稿）.docx") == "会议纪要（终稿）.docx"
    assert sanitize_shared_filename("报告 2026.txt") == "报告 2026.txt"

    assert sanitize_shared_filename("a/b:c*d?e\"f<g>h|i.txt") == "a_b_c_d_e_f_g_h_i.txt"
    assert sanitize_shared_filename("a\\b.txt") == "a_b.txt"
    assert sanitize_shared_filename("line\nbreak\x00.txt") == "line_break_.txt"
    assert sanitize_shared_filename("a..b.txt") == "a_b.txt"
    assert sanitize_shared_filename("..\\..\\evil.txt").endswith("evil.txt")
    assert sanitize_shared_filename("...") == "file"
    assert sanitize_shared_filename("  ..  ") == "file"
    assert sanitize_shared_filename("") == "file"
    assert sanitize_shared_filename("name. ") == "name"
    # Windows reserved device names are prefixed so Win32/tunnel keep treating
    # them as files, not devices.
    assert sanitize_shared_filename("CON") == "_CON"
    assert sanitize_shared_filename("nul.txt") == "_nul.txt"
    assert sanitize_shared_filename("COM1.log") == "_COM1.log"

    for raw in (
        "..\\..\\evil.txt",
        "a/b:c*d?e\"f<g>h|i.txt",
        "line\nbreak\x00.txt",
        "  ..  ",
        "CON",
        "nul.txt",
        "x" * 300 + ".txt",
    ):
        cleaned = sanitize_shared_filename(raw)
        assert cleaned not in {"", ".", ".."}
        assert ".." not in cleaned
        assert not any(ch in cleaned for ch in '\\/:*?"<>|\x00\n')
        assert not cleaned.endswith((".", " "))
        assert len(cleaned) <= 120
    long_name = sanitize_shared_filename("x" * 300 + ".txt")
    assert long_name.endswith(".txt") and len(long_name) <= 120


@pytest.mark.asyncio
async def test_host_send_file_cleans_unsafe_source_names_before_writing(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    # ".." is legal inside a Windows filename and must not survive into the
    # workspace-relative path the file tunnel validates.
    source = allowed / "备份..v2.txt"
    source.write_bytes(b"draft")

    result = await _send(source, _language="zh")

    assert result.success is True, result.content
    row = result.metadata["workspace_items"][0]
    assert row["filename"] == "备份_v2.txt"
    assert row["relative_path"] == "outputs/phone-shared/备份_v2.txt"
    assert ".." not in row["relative_path"]
    assert (_phone_shared(binding) / "备份_v2.txt").read_bytes() == b"draft"
    assert _shared_entries(binding) == ["备份_v2.txt"]


@pytest.mark.asyncio
async def test_host_send_file_refuses_folder_over_entry_limit_without_residue(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    monkeypatch.setattr(host_access, "MAX_SEND_ARCHIVE_ENTRIES", 3)
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    folder = allowed / "many"
    folder.mkdir()
    for index in range(4):
        (folder / f"f{index}.txt").write_bytes(b"x")

    result = await _send(folder, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "too_many_entries"
    assert "3" in result.content
    assert "打包" in result.content
    assert _shared_entries(binding) == []

    # Exactly at the limit is allowed.
    (folder / "f3.txt").unlink()
    ok = await _send(folder, _language="zh")
    assert ok.success is True, ok.content
    assert ok.metadata["host_send"]["archive_entries"] == 3


@pytest.mark.asyncio
async def test_host_send_file_refuses_folder_over_raw_size_limit_without_residue(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    monkeypatch.setattr(host_access, "MAX_SEND_ARCHIVE_BYTES", 10)
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    folder = allowed / "heavy"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"a" * 8)
    (folder / "sub" / "b.txt").write_bytes(b"b" * 8)

    result = await _send(folder, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "archive_too_large"
    assert "10 B" in result.content
    assert "已删除半成品" in result.content
    assert _shared_entries(binding) == []


@pytest.mark.asyncio
async def test_host_send_file_refuses_missing_and_relative_paths(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace

    missing = await _send(allowed / "nope.txt", _language="zh")
    assert missing.success is False
    assert missing.metadata["host_error"] == "not_found"

    relative = await _send("relative/file.txt", _language="zh")
    assert relative.success is False
    assert relative.metadata["host_error"] == "path_not_absolute"
    assert str(allowed) in relative.content

    assert _shared_entries(binding) == []


@pytest.mark.asyncio
async def test_host_send_file_fails_gracefully_when_workspace_binding_is_missing(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    source = allowed / "note.txt"
    source.write_bytes(b"hello")

    stale = await HostSendFileTool().execute(
        path=str(source), _workspace_id="ws_" + "0" * 32, _language="zh"
    )
    assert stale.success is False
    assert stale.metadata["host_error"] == "workspace_unavailable"
    assert stale.metadata["workspace_error"]
    assert "工作区" in stale.content and "没有发送" in stale.content
    assert "workspace_items" not in stale.metadata
    assert stale.sources == []

    english = await HostSendFileTool().execute(
        path=str(source), _workspace_id="ws_" + "0" * 32, _language="en"
    )
    assert english.success is False
    assert english.metadata["host_error"] == "workspace_unavailable"
    assert "current workspace" in english.content and "not sent" in english.content


@pytest.mark.asyncio
async def test_host_send_file_refuses_symlinked_phone_shared_folder(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace, tmp_path: Path
) -> None:
    _authorize(monkeypatch, allowed)
    _, binding = workspace
    outside = tmp_path / "outside-target"
    outside.mkdir()
    shared = _phone_shared(binding)
    shared.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(outside, shared, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform/user")
    source = allowed / "note.txt"
    source.write_bytes(b"hello")

    result = await _send(source, _language="zh")

    assert result.success is False
    assert result.metadata["host_error"] == "workspace_unavailable"
    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_host_send_file_treats_string_false_compress_as_false(
    monkeypatch: pytest.MonkeyPatch, allowed: Path, workspace
) -> None:
    _authorize(monkeypatch, allowed)
    source = allowed / "plain.txt"
    source.write_bytes(b"plain")

    result = await _send(source, compress="false", _language="zh")
    assert result.success is True, result.content
    assert result.metadata["workspace_items"][0]["filename"] == "plain.txt"
    assert result.metadata["host_send"]["compressed"] is False

    truthy = await _send(source, compress="true", _language="zh")
    assert truthy.success is True, truthy.content
    assert truthy.metadata["workspace_items"][0]["filename"] == "plain.zip"
    assert truthy.metadata["host_send"]["compressed"] is True
