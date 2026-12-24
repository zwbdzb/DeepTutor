"""Access to the computer directories the user authorized for the phone remote.

A phone-remote turn (``client_source == "phone"``) may inspect the files the
user explicitly made available from the ThinkBuddy desktop tray's
"可访问目录…" menu, and send one of them to the phone as a chat attachment
(``host_send_file``; the packing/copying side lives in
:mod:`deeptutor.services.host_send`). The authorization list is the one the
desktop relay file tunnel already writes
(``desktop-shell/desktop/relay/config.py``):

1. the ``RELAY_ALLOWED_ROOTS`` environment variable (``os.pathsep`` separated);
2. otherwise ``<desktop root>/relay_config.json``'s ``roots`` entries whose
   ``enabled`` flag is not false, or the legacy ``allowed_roots`` list;
3. otherwise **nothing** — never fall back to the home directory or a drive.

The desktop shell and this backend ship as separate packages, so this module
re-implements the resolution rules over the shared on-disk format instead of
importing ``desktop-shell``. The containment check mirrors the relay tunnel:
``realpath`` + ``commonpath`` + ``normcase``, so ``..``, symlinks pointing
outside, and sibling paths sharing a name prefix are all rejected.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOTS_ENV = "RELAY_ALLOWED_ROOTS"
RELAY_CONFIG_FILE = "relay_config.json"
_ROOTS_KEY = "roots"
_LEGACY_ROOTS_KEY = "allowed_roots"

DESKTOP_ROOT_ENV = "DEEPTUTOR_DESKTOP_ROOT"
_APP_DIR_NAME = "ThinkBuddy"

#: ``UnifiedContext.metadata["client_source"]`` value stamped by the desktop
#: relay bridge for turns that came from the phone remote.
PHONE_CLIENT_SOURCE = "phone"

#: The tools that may access authorized host directories. They only inspect
#: the host (list/read) or copy one authorized file/folder into the turn's
#: workspace for the phone to download; they never modify the host itself.
HOST_FILE_TOOL_NAMES: tuple[str, ...] = ("host_list", "host_read", "host_send_file")

DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 1000
#: Upper bound on directory entries inspected per listing, so one call on a
#: huge folder (``C:\Windows``) stays fast.
MAX_LIST_SCAN = 5000
DEFAULT_READ_LIMIT = 20_000
MAX_READ_LIMIT = 100_000
#: Larger files are refused rather than pulled into memory for the phone turn.
MAX_READ_BYTES = 5 * 1024 * 1024

#: Workspace-relative folder where ``host_send_file`` drops copies of host
#: files for the phone's attachment card (served by the file tunnel).
PHONE_SHARED_DIR = "outputs/phone-shared"
#: Largest single file / packed archive ``host_send_file`` will put into the
#: workspace (the phone's attachment card download path).
MAX_SEND_BYTES = 200 * 1024 * 1024
#: Folder packing guards so one call on a huge tree cannot run away: raw bytes
#: read from the folder and the number of archive entries.
MAX_SEND_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_SEND_ARCHIVE_ENTRIES = 2000

_WIN_DEVICE_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)
_WINDOWS_ABS_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/]")


# --------------------------------------------------------------------------- #
# Authorized-root resolution (semantics of desktop/relay/config.py)
# --------------------------------------------------------------------------- #


def desktop_root() -> Path:
    """Directory holding ``relay_config.json``.

    Matches the desktop shell's ``runtime.ROOT``: ``DEEPTUTOR_DESKTOP_ROOT``
    when set (tests / portable installs), otherwise the per-user ThinkBuddy
    data directory (``%LOCALAPPDATA%\\ThinkBuddy`` on Windows,
    ``~/Library/Application Support/ThinkBuddy`` on macOS).
    """
    override = (os.environ.get(DESKTOP_ROOT_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / _APP_DIR_NAME
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / _APP_DIR_NAME


def relay_config_path(root: object | None = None) -> Path:
    """``<root>/relay_config.json``; ``root`` is a test injection."""
    base = Path(root) if root is not None else desktop_root()  # type: ignore[arg-type]
    return base / RELAY_CONFIG_FILE


def _read_roots_config(root: object | None = None) -> dict[str, Any]:
    path = relay_config_path(root)
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_roots(values: Any) -> list[str]:
    """Trim blanks, drop non-strings, de-duplicate (normcase+abspath), keep order."""
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(values, (list, tuple)):
        return out
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        # Only absolute roots are usable: a relative entry would resolve
        # against whatever cwd a later request happens to run in. Drive-letter
        # paths stay accepted even when the host is not Windows so the shared
        # config format and its tests behave the same everywhere.
        if not os.path.isabs(text) and not _WINDOWS_ABS_ROOT_RE.match(text):
            continue
        try:
            key = os.path.normcase(os.path.abspath(text))
        except (OSError, ValueError):
            key = text
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def env_allowed_roots() -> list[str] | None:
    """Environment override; ``None`` when unset (an empty value still overrides)."""
    raw = os.environ.get(ROOTS_ENV)
    if raw is None:
        return None
    return _clean_roots(raw.split(os.pathsep))


def resolve_allowed_roots(root: object | None = None) -> list[str]:
    """Currently effective authorized directories; empty list = nothing allowed."""
    env = env_allowed_roots()
    if env is not None:
        return env
    cfg = _read_roots_config(root)
    entries = cfg.get(_ROOTS_KEY)
    if isinstance(entries, list):
        paths: list[str] = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                if bool(entry.get("enabled", True)):
                    paths.append(entry["path"])
        return _clean_roots(paths)
    legacy = cfg.get(_LEGACY_ROOTS_KEY)
    if isinstance(legacy, list):
        return _clean_roots(legacy)
    return []


def is_phone_turn(context: Any) -> bool:
    """Whether ``context`` is a turn that originated from the phone remote."""
    metadata = getattr(context, "metadata", None)
    return isinstance(metadata, dict) and metadata.get("client_source") == PHONE_CLIENT_SOURCE


# --------------------------------------------------------------------------- #
# Errors and model-facing copy
# --------------------------------------------------------------------------- #


class HostAccessError(Exception):
    """A refused or failed host-directory operation, with model-facing copy."""

    def __init__(self, code: str, message: str, *, roots: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.roots = list(roots or [])


def _is_zh(language: str | None) -> bool:
    return (language or "").lower().startswith("zh")


def _join_roots(roots: list[str], language: str | None) -> str:
    if not roots:
        return "（无）" if _is_zh(language) else "(none)"
    return "、".join(roots) if _is_zh(language) else ", ".join(roots)


def _no_roots_message(language: str | None) -> str:
    if _is_zh(language):
        return (
            "电脑还没有配置可访问目录，无法访问本机文件。\n"
            "请让用户在电脑 ThinkBuddy 桌面端的系统托盘里打开「可访问目录…」，"
            "添加并勾选允许访问的目录后再试。"
        )
    return (
        "No accessible directories have been configured on this computer yet, so local files "
        "cannot be accessed.\n"
        'Ask the user to open "Accessible folders…" (可访问目录…) from the ThinkBuddy desktop '
        "tray, add and tick the folders to allow, then try again."
    )


def _not_allowed_message(path: str, roots: list[str], language: str | None) -> str:
    joined = _join_roots(roots, language)
    if _is_zh(language):
        return (
            f"该目录未授权：{path} 不在电脑当前已授权的目录内，无法访问。\n"
            f"当前已授权目录：{joined}\n"
            "如需访问，请在电脑 ThinkBuddy 桌面端的系统托盘里打开「可访问目录…」，"
            "添加或勾选对应目录后再试。"
        )
    return (
        f"That directory is not authorized: {path} is outside the directories currently "
        "authorized on this computer, so it cannot be accessed.\n"
        f"Currently authorized directories: {joined}\n"
        'To allow it, open "Accessible folders…" (可访问目录…) from the ThinkBuddy desktop '
        "tray, add or tick the directory, then try again."
    )


def _not_absolute_message(path: str, roots: list[str], language: str | None) -> str:
    joined = _join_roots(roots, language)
    if _is_zh(language):
        return (
            f"path 必须是绝对路径（收到：{path}）。请传入已授权目录内的完整路径，"
            f"例如 {joined.split('、')[0]} 下的某个文件或文件夹。"
        )
    return (
        f"path must be an absolute path (got: {path}). Pass a full path inside an authorized "
        f"directory, such as one under {joined.split(', ')[0]}."
    )


def _invalid_path_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return f"路径无效：{path!r} 为空或包含控制字符。"
    return f"Invalid path: {path!r} is empty or contains control characters."


def _not_found_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return f"路径不存在：{path}"
    return f"Path does not exist: {path}"


def _not_dir_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return f"这不是一个目录（它是文件）：{path}；查看文本内容请用 host_read。"
    return f"Not a directory (it is a file): {path}. Use host_read to read a text file."


def _not_file_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return f"这是一个目录，不能用 host_read 读取：{path}；请用 host_list 查看其中内容。"
    return f"This is a directory, not a file: {path}. Use host_list to see its contents."


def _permission_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return f"系统拒绝访问该位置（权限不足）：{path}"
    return f"The system denied access to this location (permission denied): {path}"


def _list_failed_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return f"无法读取该目录：{path}"
    return f"Could not read the directory: {path}"


def _binary_message(path: str, language: str | None) -> str:
    if _is_zh(language):
        return (
            f"该文件不是可读取的文本文件（可能是二进制或无法识别的编码）：{path}。"
            "host_read 只支持 UTF-8 / GB18030 文本。"
        )
    return (
        f"This is not readable as text (binary content or an unrecognized encoding): {path}. "
        "host_read only supports UTF-8 / GB18030 text."
    )


def _too_large_message(path: str, size: int, language: str | None) -> str:
    mb = size / (1024 * 1024)
    if _is_zh(language):
        return (
            f"文件过大（{mb:.1f} MB，上限 {MAX_READ_BYTES // (1024 * 1024)} MB），"
            f"host_read 无法读取：{path}"
        )
    limit_mb = MAX_READ_BYTES // (1024 * 1024)
    return f"File is too large ({mb:.1f} MB, limit {limit_mb} MB) for host_read: {path}"


# --------------------------------------------------------------------------- #
# Containment and filesystem reads
# --------------------------------------------------------------------------- #


def _require_roots(language: str | None) -> list[str]:
    roots = resolve_allowed_roots()
    if not roots:
        raise HostAccessError("no_authorized_roots", _no_roots_message(language), roots=[])
    return roots


def _has_unsafe_win_segments(raw: str) -> bool:
    """Reject Windows spellings that Win32 rewrites behind ``normpath``'s back.

    ``.. `` / ``...`` segments and reserved device names are reinterpreted by
    the OS when the file is opened, which could escape a directory the lexical
    realpath check believed was contained.
    """
    if os.name != "nt":
        return False
    for segment in re.split(r"[\\/]+", raw):
        if not segment or segment in {".", ".."}:
            continue
        if segment.endswith(".") or segment.endswith(" "):
            return True
        if _WIN_DEVICE_RE.match(segment.split(".", 1)[0].rstrip(" ")):
            return True
    return False


def resolve_allowed_path(target: object, roots: list[str], *, language: str | None = "en") -> str:
    """Resolve ``target`` to its real path, refusing anything outside ``roots``."""
    raw = str(target or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}:
        raw = raw[1:-1].strip()
    if not raw or any(ord(ch) < 0x20 for ch in raw):
        raise HostAccessError("invalid_path", _invalid_path_message(raw, language), roots=roots)
    if not os.path.isabs(raw):
        raise HostAccessError(
            "path_not_absolute", _not_absolute_message(raw, roots, language), roots=roots
        )
    if _has_unsafe_win_segments(raw):
        raise HostAccessError(
            "path_not_allowed", _not_allowed_message(raw, roots, language), roots=roots
        )
    try:
        real = os.path.realpath(raw)
    except (OSError, ValueError):
        raise HostAccessError(
            "invalid_path", _invalid_path_message(raw, language), roots=roots
        ) from None
    for root in roots:
        try:
            real_root = os.path.realpath(root)
            if not os.path.isabs(real_root):
                continue
            common = os.path.commonpath([real, real_root])
        except (OSError, ValueError):
            # Different drives (Windows) or a relative root: not this root.
            continue
        if os.path.normcase(common) == os.path.normcase(real_root):
            return real
    raise HostAccessError("path_not_allowed", _not_allowed_message(raw, roots, language), roots=roots)


def _is_dir_entry(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=True)
    except OSError:
        return False


def _collect_entries(real_dir: str, language: str | None) -> tuple[list[tuple[str, bool]], bool]:
    """Return ``[(name, is_dir)]`` (bounded scan) and whether the scan was capped."""
    items: list[tuple[str, bool]] = []
    truncated = False
    try:
        with os.scandir(real_dir) as iterator:
            for entry in iterator:
                if len(items) >= MAX_LIST_SCAN:
                    truncated = True
                    break
                items.append((entry.name, _is_dir_entry(entry)))
    except PermissionError:
        raise HostAccessError(
            "permission_denied", _permission_message(real_dir, language)
        ) from None
    except OSError:
        raise HostAccessError("list_failed", _list_failed_message(real_dir, language)) from None
    return items, truncated


def _sort_entries(items: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    # Directories first, then case-insensitive name.
    return sorted(items, key=lambda item: (not item[1], item[0].casefold(), item[0]))


def _entry_row(real_dir: str, name: str, is_dir: bool) -> dict[str, Any]:
    path = os.path.join(real_dir, name)
    row: dict[str, Any] = {
        "name": name,
        "path": path,
        "type": "directory" if is_dir else "file",
        "size": None,
        "modified": None,
    }
    try:
        stat = os.stat(path) if is_dir else os.stat(path, follow_symlinks=True)
    except OSError:
        return row
    if not is_dir:
        row["size"] = int(stat.st_size)
    try:
        row["modified"] = (
            datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds")
        )
    except (OSError, OverflowError, ValueError):
        row["modified"] = None
    return row


def _bounded_int(value: object, default: int, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _root_overview(root: str, language: str | None, limit: int) -> dict[str, Any]:
    overview: dict[str, Any] = {
        "root": root,
        "exists": False,
        "entries": [],
        "total_entries": 0,
        "has_more": False,
    }
    try:
        real = os.path.realpath(root)
    except (OSError, ValueError):
        overview["error"] = _list_failed_message(root, language)
        return overview
    if not os.path.exists(real):
        overview["error"] = _not_found_message(root, language)
        return overview
    overview["exists"] = True
    if not os.path.isdir(real):
        overview["error"] = _not_dir_message(root, language)
        return overview
    try:
        items, scan_truncated = _collect_entries(real, language)
    except HostAccessError as exc:
        overview["error"] = exc.message
        return overview
    ordered = _sort_entries(items)
    page = ordered[:limit]
    overview["total_entries"] = len(ordered)
    overview["has_more"] = scan_truncated or len(ordered) > len(page)
    overview["entries"] = [_entry_row(real, name, is_dir) for name, is_dir in page]
    return overview


def list_authorized_path(
    target: object = None,
    *,
    language: str = "en",
    offset: object = 0,
    limit: object = DEFAULT_LIST_LIMIT,
) -> dict[str, Any]:
    """List authorized roots (no ``target``) or one directory inside them."""
    roots = _require_roots(language)
    start = _bounded_int(offset, 0, minimum=0, maximum=MAX_LIST_SCAN)
    size = _bounded_int(limit, DEFAULT_LIST_LIMIT, minimum=1, maximum=MAX_LIST_LIMIT)
    raw = target.strip() if isinstance(target, str) else ""
    if not raw or raw in {".", "./"}:
        return {
            "mode": "roots",
            "authorized_roots": roots,
            "roots": [_root_overview(root, language, min(size, DEFAULT_LIST_LIMIT)) for root in roots],
        }
    real = resolve_allowed_path(raw, roots, language=language)
    if not os.path.exists(real):
        raise HostAccessError("not_found", _not_found_message(raw, language), roots=roots)
    if not os.path.isdir(real):
        raise HostAccessError("not_a_directory", _not_dir_message(raw, language), roots=roots)
    items, scan_truncated = _collect_entries(real, language)
    ordered = _sort_entries(items)
    page = ordered[start : start + size]
    has_more = scan_truncated or (start + len(page)) < len(ordered)
    next_offset = start + len(page) if has_more and page else None
    return {
        "mode": "directory",
        "authorized_roots": roots,
        "path": real,
        "offset": start,
        "limit": size,
        "returned": len(page),
        "total_entries": len(ordered),
        "has_more": has_more,
        "next_offset": next_offset,
        "entries": [_entry_row(real, name, is_dir) for name, is_dir in page],
    }


def _decode_text(data: bytes, path: str, language: str | None) -> str:
    if b"\x00" in data[:8192]:
        raise HostAccessError("binary_file", _binary_message(path, language))
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HostAccessError("binary_file", _binary_message(path, language))


def read_authorized_file(
    target: object,
    *,
    language: str = "en",
    offset: object = 0,
    limit: object = DEFAULT_READ_LIMIT,
) -> dict[str, Any]:
    """Read a text file inside the authorized roots, with character pagination."""
    roots = _require_roots(language)
    raw = str(target or "").strip()
    real = resolve_allowed_path(raw, roots, language=language)
    if not os.path.exists(real):
        raise HostAccessError("not_found", _not_found_message(raw, language), roots=roots)
    if os.path.isdir(real):
        raise HostAccessError("not_a_file", _not_file_message(raw, language), roots=roots)
    try:
        size = os.path.getsize(real)
    except OSError:
        raise HostAccessError("read_failed", _list_failed_message(raw, language), roots=roots) from None
    if size > MAX_READ_BYTES:
        raise HostAccessError("file_too_large", _too_large_message(raw, size, language), roots=roots)
    try:
        data = Path(real).read_bytes()
    except PermissionError:
        raise HostAccessError("permission_denied", _permission_message(raw, language), roots=roots) from None
    except OSError:
        raise HostAccessError("read_failed", _list_failed_message(raw, language), roots=roots) from None
    text = _decode_text(data, raw, language)
    start = _bounded_int(offset, 0, minimum=0, maximum=len(text))
    size_limit = _bounded_int(limit, DEFAULT_READ_LIMIT, minimum=1, maximum=MAX_READ_LIMIT)
    chunk = text[start : start + size_limit]
    next_offset = start + len(chunk)
    truncated = next_offset < len(text)
    return {
        "authorized_roots": roots,
        "path": real,
        "offset": start,
        "limit": size_limit,
        "total_chars": len(text),
        "returned_chars": len(chunk),
        "truncated": truncated,
        "next_offset": next_offset if truncated else None,
        "content": chunk,
    }


__all__ = [
    "DEFAULT_LIST_LIMIT",
    "DEFAULT_READ_LIMIT",
    "DESKTOP_ROOT_ENV",
    "HOST_FILE_TOOL_NAMES",
    "HostAccessError",
    "MAX_LIST_LIMIT",
    "MAX_READ_BYTES",
    "MAX_READ_LIMIT",
    "MAX_SEND_ARCHIVE_BYTES",
    "MAX_SEND_ARCHIVE_ENTRIES",
    "MAX_SEND_BYTES",
    "PHONE_CLIENT_SOURCE",
    "PHONE_SHARED_DIR",
    "RELAY_CONFIG_FILE",
    "ROOTS_ENV",
    "desktop_root",
    "env_allowed_roots",
    "is_phone_turn",
    "list_authorized_path",
    "read_authorized_file",
    "relay_config_path",
    "resolve_allowed_path",
    "resolve_allowed_roots",
]
