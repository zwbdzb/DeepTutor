"""Send one user-authorized host file/folder to the phone as a chat attachment.

``host_send_file`` backs the phone remote's "发给我 / 压缩后发我" requests.
The host is never modified: the file (or a zip of a file/folder) is copied
into the turn workspace at ``outputs/phone-shared/<name>``, published through
the content-workspace service and returned as ``workspace_items`` metadata —
the exact shape ``workspace_present`` already returns, so the phone renders
its download card and fetches the bytes through the file tunnel
(``/__tb_workspace/<ws>/outputs/...``).

Authorization and containment come from :mod:`deeptutor.services.host_access`
(``resolve_allowed_path``), so symlink/junction escapes, ``..`` traversal and
Windows device spellings are refused the same way as ``host_list`` /
``host_read``. Packing uses only the standard library (:mod:`zipfile`).
"""

from __future__ import annotations

import os
import re
import stat
import time
import zipfile
from pathlib import Path
from typing import Any

from deeptutor.services import host_access
from deeptutor.services.host_access import (
    _WIN_DEVICE_RE,
    HostAccessError,
    _not_found_message,
    _permission_message,
    _require_roots,
    resolve_allowed_path,
)
from deeptutor.services.workspace.models import WorkspaceError

#: 1 MiB reads while copying or packing, so a large file never sits in memory.
_COPY_CHUNK = 1024 * 1024
#: Longest name ``host_send_file`` writes into ``outputs/phone-shared``.
_MAX_FILENAME_CHARS = 120
#: How many ``name (n).ext`` variants to try before giving up.
_MAX_NAME_ATTEMPTS = 10_000

_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')

#: Formats that are already compressed: storing them in the zip avoids burning
#: CPU on data deflate cannot shrink. Everything else uses ``ZIP_DEFLATED``.
_ALREADY_COMPRESSED_EXTS = frozenset(
    {
        ".zip",
        ".rar",
        ".7z",
        ".gz",
        ".tgz",
        ".bz2",
        ".xz",
        ".zst",
        ".mp4",
        ".mov",
        ".mkv",
        ".avi",
        ".webm",
        ".m4v",
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".gif",
        ".heic",
        ".mp3",
        ".aac",
        ".flac",
        ".ogg",
        ".m4a",
        ".apk",
        ".iso",
        ".docx",
        ".xlsx",
        ".pptx",
    }
)


class _ArchiveExceeded(Exception):
    """The zip written so far already passed the send limit."""


def _is_zh(language: str | None) -> bool:
    return (language or "").lower().startswith("zh")


def _fmt_number(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _format_size(size: int) -> str:
    if size >= 1024 * 1024 * 1024:
        return f"{_fmt_number(size / (1024 * 1024 * 1024))} GB"
    if size >= 1024 * 1024:
        return f"{_fmt_number(size / (1024 * 1024))} MB"
    if size >= 1024:
        return f"{_fmt_number(size / 1024)} KB"
    return f"{size} B"


# --------------------------------------------------------------------------- #
# Model-facing copy
# --------------------------------------------------------------------------- #


def _send_too_large_message(
    raw: str, size: int, max_bytes: int, language: str | None
) -> str:
    size_text = _format_size(size)
    limit_text = _format_size(max_bytes)
    if _is_zh(language):
        return (
            f"文件「{raw}」大小为 {size_text}，超过单次发送上限 {limit_text}，没有发送。\n"
            "如果压缩后有可能变小，可以带上 compress=true 再次调用 host_send_file；"
            "如果压缩后仍然超限，或者这是视频等本身已压缩的格式，请告诉用户可以在手机"
            "「文件」页直接下载该文件（文件页支持到 1 GiB）。"
        )
    return (
        f'The file "{raw}" is {size_text}, over the {limit_text} send limit, so it was not '
        "sent.\nIf compressing could make it smaller, call host_send_file again with "
        "compress=true; if it is still too large after compression, or it is already a "
        'compressed format such as video, tell the user they can download it directly from '
        'the "Files" page on the phone (the Files page supports up to 1 GiB).'
    )


def _too_large_after_compress_message(
    raw: str,
    *,
    source_size: int,
    zip_size: int | None,
    max_bytes: int,
    language: str | None,
    already_compressed: bool = False,
) -> str:
    limit_text = _format_size(max_bytes)
    if already_compressed:
        if _is_zh(language):
            return (
                f"文件「{raw}」大小为 {_format_size(source_size)}，超过单次发送上限 {limit_text}；"
                "它是已压缩格式（视频、图片、压缩包等），再压缩也不会明显变小，所以没有发送。\n"
                "请告诉用户：可以在手机「文件」页直接下载该文件（文件页支持到 1 GiB）；"
                "不要再用 compress=true 重试。"
            )
        return (
            f'The file "{raw}" is {_format_size(source_size)}, over the {limit_text} send '
            "limit, and it is already a compressed format (video, image, archive, …) that "
            "compression cannot meaningfully shrink, so it was not sent.\nTell the user they "
            'can download it directly from the "Files" page on the phone (supports up to '
            "1 GiB); do not retry with compress=true."
        )
    zip_text = _format_size(zip_size or 0)
    if _is_zh(language):
        return (
            f"文件「{raw}」压缩后仍有 {zip_text}，超过单次发送上限 {limit_text}；"
            "已删除压缩包，没有发送，工作区里也没有留下文件。\n"
            "请告诉用户：可以在手机「文件」页直接下载该文件（文件页支持到 1 GiB）；"
            "不要再用 compress=true 重试。"
        )
    return (
        f'The file "{raw}" is still {zip_text} after compression, over the {limit_text} send '
        "limit; the archive was deleted and nothing was sent or left in the workspace.\n"
        'Tell the user they can download it directly from the "Files" page on the phone '
        "(supports up to 1 GiB); do not retry with compress=true."
    )


def _archive_too_large_message(
    raw: str, size: int, limit_bytes: int, language: str | None
) -> str:
    if _is_zh(language):
        return (
            f"文件夹「{raw}」打包前的总大小已超过 {_format_size(size)}，超过文件夹打包上限 "
            f"{_format_size(limit_bytes)}，无法打包发送，已删除半成品。\n"
            "请告诉用户：可以改为发送其中的个别文件，或在手机「文件」页下载。"
        )
    return (
        f'The folder "{raw}" exceeds the {_format_size(limit_bytes)} folder packing limit '
        f"(over {_format_size(size)} of files so far), so it cannot be packed and sent; the "
        "partial archive was deleted.\nTell the user they can send individual files instead "
        'or download from the "Files" page on the phone.'
    )


def _too_many_entries_message(raw: str, max_entries: int, language: str | None) -> str:
    if _is_zh(language):
        return (
            f"文件夹「{raw}」包含的文件/文件夹超过 {max_entries} 个，无法打包发送，已删除半成品。\n"
            "请告诉用户：可以改为发送其中的个别文件。"
        )
    return (
        f'The folder "{raw}" contains more than {max_entries} items, so it cannot be packed '
        "and sent; the partial archive was deleted.\nTell the user they can send individual "
        "files instead."
    )


def _send_failed_message(raw: str, language: str | None) -> str:
    if _is_zh(language):
        return f"发送文件时出错：{raw}"
    return f"Failed to send the file: {raw}"


def _unsupported_source_message(raw: str, language: str | None) -> str:
    if _is_zh(language):
        return f"无法发送该路径：{raw} 不是普通文件或文件夹。"
    return f"Cannot send this path: {raw} is not a regular file or folder."


def workspace_unavailable_message(detail: str, language: str | None) -> str:
    """Copy for a failed workspace binding/lookup or a refused write."""
    if _is_zh(language):
        return f"无法写入当前工作区，文件没有发送：{detail}"
    return f"Could not write to the current workspace; the file was not sent: {detail}"


def sent_note(result: dict[str, Any], language: str) -> str:
    """Model-facing confirmation after the attachment card was published."""
    filename = result["filename"]
    original_name = result["original_name"]
    size_text = _format_size(int(result["size_bytes"]))
    raw_size_text = _format_size(int(result["original_size_bytes"]))
    if _is_zh(language):
        if result["compressed"]:
            if result["source_kind"] == "directory":
                what = (
                    f"已把文件夹「{original_name}」（共 {result['archive_entries']} 个条目，"
                    f"原始大小 {raw_size_text}）打包为「{filename}」（zip，压缩后 {size_text}）"
                    "并发送给用户：附件卡片已经出现在对话中。"
                )
            else:
                what = (
                    f"已把文件「{original_name}」压缩为「{filename}」（zip，原始大小 "
                    f"{raw_size_text}，压缩后 {size_text}）并发送给用户：附件卡片已经出现在对话中。"
                )
            how = (
                "请用一句简短的话告诉用户可以直接点击附件卡片下载这个压缩包；"
                "不要在回复里粘贴电脑上的绝对路径或内部 URL。"
            )
        else:
            what = (
                f"已把文件「{original_name}」发送给用户：附件卡片已经出现在对话中"
                f"（文件名：{filename}，大小：{size_text}）。"
            )
            how = (
                "请用一句简短的话告诉用户可以直接点击附件卡片下载；"
                "不要在回复里粘贴电脑上的绝对路径或内部 URL。"
            )
        return f"{what}\n{how}"
    if result["compressed"]:
        if result["source_kind"] == "directory":
            what = (
                f'Sent the folder "{original_name}" ({result["archive_entries"]} items, '
                f'{raw_size_text} raw) to the user as the zip archive "{filename}" '
                f"({size_text}): the attachment card is now in the conversation."
            )
        else:
            what = (
                f'Sent "{original_name}" to the user compressed as "{filename}" (zip, '
                f"{raw_size_text} raw, {size_text} compressed): the attachment card is now in "
                "the conversation."
            )
        how = (
            "In one short sentence tell the user they can tap the attachment card to download "
            "the archive; do not paste host absolute paths or internal URLs into the reply."
        )
    else:
        what = (
            f'Sent "{original_name}" to the user as "{filename}" ({size_text}): the '
            "attachment card is now in the conversation."
        )
        how = (
            "In one short sentence tell the user they can tap the attachment card to download "
            "it; do not paste host absolute paths or internal URLs into the reply."
        )
    return f"{what}\n{how}"


# --------------------------------------------------------------------------- #
# Destination names inside ``outputs/phone-shared``
# --------------------------------------------------------------------------- #


def sanitize_shared_filename(name: object, *, fallback: str = "file") -> str:
    """Make one safe path component for ``outputs/phone-shared``.

    Drops characters Windows/POSIX or the relay tunnel reject (``\\ / : * ?
    " < > |`` and control characters), removes ``..`` so a name can never
    traverse, keeps CJK and spaces, strips trailing dots/spaces and prefixes
    reserved device names (``CON``, ``NUL``…) that the relay tunnel refuses.
    """
    text = _UNSAFE_FILENAME_RE.sub("_", str(name or ""))
    while ".." in text:
        text = text.replace("..", "_")
    text = text.strip()
    while text and text[-1] in ". ":
        text = text[:-1]
    if not text or set(text) <= {"_", ".", " "}:
        text = fallback
    if len(text) > _MAX_FILENAME_CHARS:
        stem, ext = os.path.splitext(text)
        if not stem:
            text = text[:_MAX_FILENAME_CHARS]
        else:
            ext = ext[:16]
            text = stem[: max(1, _MAX_FILENAME_CHARS - len(ext))] + ext
        while text and text[-1] in ". ":
            text = text[:-1]
    if _WIN_DEVICE_RE.match(text.split(".", 1)[0].rstrip(" ")):
        text = f"_{text}"
    return text or fallback


def _numbered_filename(name: str, index: int) -> str:
    """``name`` for index 0, then ``stem (1).ext``, ``stem (2).ext`` …"""
    if index <= 0:
        return name
    stem, ext = os.path.splitext(name)
    if not stem:
        stem, ext = name, ""
    suffix = f" ({index})"
    budget = max(1, _MAX_FILENAME_CHARS - len(suffix) - len(ext))
    stem = stem[:budget].rstrip(". ") or "file"
    return f"{stem}{suffix}{ext}"


def _reserve_destination(
    shared_dir: Path, name: str, *, raw: str, language: str | None, roots: list[str]
) -> tuple[str, Path, int]:
    """Create a fresh, never-overwriting file; returns ``(name, path, fd)``."""
    for index in range(_MAX_NAME_ATTEMPTS):
        candidate = _numbered_filename(name, index)
        path = shared_dir / candidate
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            # Existing file or directory with that name: try the next number.
            if isinstance(exc, (FileExistsError, IsADirectoryError)) or path.exists():
                continue
            raise HostAccessError(
                "send_failed", _send_failed_message(raw, language), roots=roots
            ) from exc
        return candidate, path, fd
    raise HostAccessError("send_failed", _send_failed_message(raw, language), roots=roots)


def _is_link_or_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    try:
        if os.path.islink(path):
            return True
        return bool(isjunction(path)) if callable(isjunction) else False
    except OSError:
        return True


def _source_leaf(real: str) -> str:
    norm = os.path.normpath(real)
    leaf = os.path.basename(norm)
    if not leaf or leaf in {".", ".."} or os.path.dirname(norm) == norm:
        # Drive root (D:\) or POSIX root (/): no basename of its own.
        return "files"
    return leaf


# --------------------------------------------------------------------------- #
# Copy / zip
# --------------------------------------------------------------------------- #


def _zip_compression(arcname: str) -> int:
    ext = os.path.splitext(arcname)[1].lower()
    return zipfile.ZIP_STORED if ext in _ALREADY_COMPRESSED_EXTS else zipfile.ZIP_DEFLATED


def _is_already_compressed(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in _ALREADY_COMPRESSED_EXTS


def _zip_date_time(mtime: float) -> tuple[int, int, int, int, int, int]:
    try:
        value = time.localtime(mtime)[:6]
    except (OSError, OverflowError, ValueError):
        return (1980, 1, 1, 0, 0, 0)
    if value[0] < 1980:
        return (1980, 1, 1, 0, 0, 0)
    if value[0] > 2107:
        return (2107, 12, 31, 23, 59, 59)
    return value


def _check_zip_size(fh: Any, max_bytes: int) -> None:
    if fh.tell() > max_bytes:
        raise _ArchiveExceeded()


def _zip_write_entry(
    archive: zipfile.ZipFile,
    fh: Any,
    src_path: str,
    arcname: str,
    st: os.stat_result,
    max_bytes: int,
) -> None:
    info = zipfile.ZipInfo(arcname, _zip_date_time(st.st_mtime))
    info.compress_type = _zip_compression(arcname)
    info.external_attr = (st.st_mode & 0xFFFF) << 16
    with archive.open(info, "w", force_zip64=True) as dst, open(src_path, "rb") as src:
        while chunk := src.read(_COPY_CHUNK):
            dst.write(chunk)
            _check_zip_size(fh, max_bytes)
    _check_zip_size(fh, max_bytes)


def _dir_info(arcname: str, dirpath: str) -> zipfile.ZipInfo:
    try:
        st = os.stat(dirpath)
        date_time = _zip_date_time(st.st_mtime)
        mode = st.st_mode
    except OSError:
        date_time = (1980, 1, 1, 0, 0, 0)
        mode = stat.S_IFDIR | 0o755
    info = zipfile.ZipInfo(arcname, date_time)
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = ((mode & 0xFFFF) << 16) | 0x10
    return info


def _write_zip_archive(
    dest_path: Path,
    fd: int,
    *,
    source_real: str,
    is_dir: bool,
    safe_leaf: str,
    max_bytes: int,
    archive_max_bytes: int,
    archive_max_entries: int,
    raw: str,
    language: str | None,
    roots: list[str],
) -> dict[str, Any]:
    """Write the zip to an already-reserved destination; raises on failure."""
    entries = 0
    raw_size = 0
    try:
        with os.fdopen(fd, "wb") as fh, zipfile.ZipFile(
            fh, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            if is_dir:
                for dirpath, dirnames, filenames in os.walk(source_real, followlinks=False):
                    # os.walk(followlinks=False) lists symlinked directories in
                    # ``dirnames`` without descending; drop them so nothing
                    # linked is archived or counted.
                    dirnames[:] = sorted(
                        name
                        for name in dirnames
                        if not _is_link_or_junction(os.path.join(dirpath, name))
                    )
                    files = sorted(
                        name
                        for name in filenames
                        if not _is_link_or_junction(os.path.join(dirpath, name))
                    )
                    rel_dir = os.path.relpath(dirpath, source_real)
                    if rel_dir == ".":
                        arc_dir = safe_leaf
                    else:
                        parts = [
                            sanitize_shared_filename(part, fallback="dir")
                            for part in Path(rel_dir).parts
                        ]
                        arc_dir = "/".join([safe_leaf, *parts])
                    if not dirnames and not files and rel_dir != ".":
                        # Keep empty subfolders in the archive tree.
                        entries += 1
                        if entries > archive_max_entries:
                            raise HostAccessError(
                                "too_many_entries",
                                _too_many_entries_message(raw, archive_max_entries, language),
                                roots=roots,
                            )
                        archive.writestr(_dir_info(f"{arc_dir}/", dirpath), b"")
                        _check_zip_size(fh, max_bytes)
                        continue
                    for name in files:
                        file_path = os.path.join(dirpath, name)
                        try:
                            st = os.stat(file_path, follow_symlinks=False)
                        except OSError as exc:
                            raise HostAccessError(
                                "send_failed", _send_failed_message(raw, language), roots=roots
                            ) from exc
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        entries += 1
                        if entries > archive_max_entries:
                            raise HostAccessError(
                                "too_many_entries",
                                _too_many_entries_message(raw, archive_max_entries, language),
                                roots=roots,
                            )
                        raw_size += int(st.st_size)
                        if raw_size > archive_max_bytes:
                            raise HostAccessError(
                                "archive_too_large",
                                _archive_too_large_message(
                                    raw, raw_size, archive_max_bytes, language
                                ),
                                roots=roots,
                            )
                        entry_name = f"{arc_dir}/{sanitize_shared_filename(name)}"
                        _zip_write_entry(archive, fh, file_path, entry_name, st, max_bytes)
            else:
                try:
                    st = os.stat(source_real, follow_symlinks=False)
                except OSError as exc:
                    raise HostAccessError(
                        "send_failed", _send_failed_message(raw, language), roots=roots
                    ) from exc
                if not stat.S_ISREG(st.st_mode):
                    raise HostAccessError(
                        "unsupported_path",
                        _unsupported_source_message(raw, language),
                        roots=roots,
                    )
                entries = 1
                raw_size = int(st.st_size)
                _zip_write_entry(archive, fh, source_real, safe_leaf, st, max_bytes)
        zip_size = _size_quietly(dest_path)
        if zip_size > max_bytes:
            raise _ArchiveExceeded()
    except PermissionError as exc:
        raise HostAccessError(
            "permission_denied", _permission_message(raw, language), roots=roots
        ) from exc
    return {"zip_size": zip_size, "entries": entries, "raw_size": raw_size}


def _copy_regular_file(
    fd: int,
    source_real: str,
    *,
    max_bytes: int,
    raw: str,
    language: str | None,
    roots: list[str],
) -> None:
    try:
        src = open(source_real, "rb")
    except PermissionError as exc:
        raise HostAccessError(
            "permission_denied", _permission_message(raw, language), roots=roots
        ) from exc
    except OSError as exc:
        raise HostAccessError(
            "send_failed", _send_failed_message(raw, language), roots=roots
        ) from exc
    copied = 0
    try:
        with os.fdopen(fd, "wb") as dst:
            while True:
                try:
                    chunk = src.read(_COPY_CHUNK)
                except PermissionError as exc:
                    raise HostAccessError(
                        "permission_denied", _permission_message(raw, language), roots=roots
                    ) from exc
                if not chunk:
                    break
                copied += len(chunk)
                if copied > max_bytes:
                    raise HostAccessError(
                        "too_large",
                        _send_too_large_message(raw, copied, max_bytes, language),
                        roots=roots,
                    )
                dst.write(chunk)
            dst.flush()
    finally:
        src.close()


def _prepare_shared_dir(service: Any, binding: Any) -> Path:
    """Resolve and create ``outputs/phone-shared`` inside the bound workspace."""
    root = Path(binding.root)
    outputs_dir = root / "outputs"
    shared_guess = outputs_dir / "phone-shared"
    for candidate in (outputs_dir, shared_guess):
        if _is_link_or_junction(str(candidate)):
            raise WorkspaceError("The workspace outputs folder cannot contain symbolic links.")
    shared_dir = service.resolve(binding, host_access.PHONE_SHARED_DIR, write=True)
    shared_dir.mkdir(parents=True, exist_ok=True)
    for candidate in (outputs_dir, shared_dir):
        if _is_link_or_junction(str(candidate)):
            raise WorkspaceError("The workspace outputs folder cannot contain symbolic links.")
    resolved = service.resolve(binding, host_access.PHONE_SHARED_DIR, write=True)
    if not resolved.is_dir():
        raise WorkspaceError("The phone-shared output folder is not a directory.")
    return resolved


def _size_quietly(path: Path) -> int:
    try:
        return int(os.path.getsize(path))
    except OSError:
        return 0


def _remove_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Public operation behind ``host_send_file``
# --------------------------------------------------------------------------- #


def send_authorized_path(
    target: object,
    *,
    service: Any,
    binding: Any,
    compress: bool = False,
    title: object = None,
    caption: object = None,
    language: str = "en",
) -> dict[str, Any]:
    """Copy one authorized host file/folder into ``outputs/phone-shared``.

    Raises :class:`HostAccessError` for every refusal/failure (with
    model-facing copy); any partial file in ``outputs/phone-shared`` is
    removed before the error propagates.
    """
    roots = _require_roots(language)
    raw = str(target or "").strip()
    real = resolve_allowed_path(raw, roots, language=language)
    if not os.path.exists(real):
        raise HostAccessError("not_found", _not_found_message(raw, language), roots=roots)
    max_bytes = int(host_access.MAX_SEND_BYTES)
    archive_max_bytes = int(host_access.MAX_SEND_ARCHIVE_BYTES)
    archive_max_entries = int(host_access.MAX_SEND_ARCHIVE_ENTRIES)
    is_dir = os.path.isdir(real)
    if not is_dir and not os.path.isfile(real):
        raise HostAccessError(
            "unsupported_path", _unsupported_source_message(raw, language), roots=roots
        )
    leaf = _source_leaf(real)
    safe_leaf = sanitize_shared_filename(leaf)
    source_size = 0
    if not is_dir:
        try:
            source_size = int(os.path.getsize(real))
        except OSError as exc:
            raise HostAccessError(
                "send_failed", _send_failed_message(raw, language), roots=roots
            ) from exc
        if source_size > max_bytes:
            if not compress:
                raise HostAccessError(
                    "too_large",
                    _send_too_large_message(raw, source_size, max_bytes, language),
                    roots=roots,
                )
            if _is_already_compressed(leaf):
                # Storing an already-compressed file in a zip can only make it
                # bigger; refuse before writing a doomed archive.
                raise HostAccessError(
                    "too_large_after_compress",
                    _too_large_after_compress_message(
                        raw,
                        source_size=source_size,
                        zip_size=None,
                        max_bytes=max_bytes,
                        language=language,
                        already_compressed=True,
                    ),
                    roots=roots,
                )
    if is_dir:
        dest_base = f"{sanitize_shared_filename(leaf)}.zip"
    elif compress:
        stem = os.path.splitext(leaf)[0] or leaf
        dest_base = f"{sanitize_shared_filename(stem)}.zip"
    else:
        dest_base = safe_leaf
    produce_zip = is_dir or bool(compress)

    try:
        shared_dir = _prepare_shared_dir(service, binding)
    except (WorkspaceError, OSError) as exc:
        raise HostAccessError(
            "workspace_unavailable",
            workspace_unavailable_message(str(exc), language),
            roots=roots,
        ) from exc

    dest_name, dest_path, fd = _reserve_destination(
        shared_dir, dest_base, raw=raw, language=language, roots=roots
    )
    try:
        archive_info: dict[str, Any] | None = None
        if produce_zip:
            try:
                archive_info = _write_zip_archive(
                    dest_path,
                    fd,
                    source_real=real,
                    is_dir=is_dir,
                    safe_leaf=safe_leaf,
                    max_bytes=max_bytes,
                    archive_max_bytes=archive_max_bytes,
                    archive_max_entries=archive_max_entries,
                    raw=raw,
                    language=language,
                    roots=roots,
                )
            except _ArchiveExceeded:
                raise HostAccessError(
                    "too_large_after_compress",
                    _too_large_after_compress_message(
                        raw,
                        source_size=source_size,
                        zip_size=_size_quietly(dest_path),
                        max_bytes=max_bytes,
                        language=language,
                    ),
                    roots=roots,
                ) from None
        else:
            _copy_regular_file(
                fd, real, max_bytes=max_bytes, raw=raw, language=language, roots=roots
            )
        relative_path = f"{host_access.PHONE_SHARED_DIR}/{dest_name}"
        display_title = str(title).strip()[:200] if title is not None else ""
        if not display_title:
            display_title = leaf[:200]
        display_caption = str(caption).strip()[:1000] if caption is not None else ""
        try:
            items = service.publish(
                binding,
                [{"path": relative_path, "title": display_title, "caption": display_caption}],
            )
        except WorkspaceError as exc:
            raise HostAccessError(
                "workspace_unavailable",
                workspace_unavailable_message(str(exc), language),
                roots=roots,
            ) from exc
        rows = [item.to_dict() for item in items]
    except HostAccessError:
        _remove_quietly(dest_path)
        raise
    except OSError as exc:
        _remove_quietly(dest_path)
        raise HostAccessError(
            "send_failed", _send_failed_message(raw, language), roots=roots
        ) from exc
    except BaseException:
        _remove_quietly(dest_path)
        raise

    row = rows[0]
    result: dict[str, Any] = {
        "authorized_roots": roots,
        "workspace_items": rows,
        "relative_path": row["relative_path"],
        "filename": row["filename"],
        "size_bytes": int(row["size_bytes"]),
        "original_name": leaf,
        "original_size_bytes": archive_info["raw_size"] if archive_info else source_size,
        "compressed": bool(produce_zip),
        "source_kind": "directory" if is_dir else "file",
        "archive_entries": archive_info["entries"] if archive_info else None,
    }
    result["content"] = sent_note(result, language)
    return result


__all__ = [
    "sanitize_shared_filename",
    "send_authorized_path",
    "sent_note",
    "workspace_unavailable_message",
]
