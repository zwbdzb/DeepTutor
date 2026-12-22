"""Read-only tools for listing and reading the computer's authorized directories.

These tools are only mounted on phone-remote turns (``client_source="phone"``,
see ``AgenticLoopPipeline._compose_enabled_tools``). Authorization comes from
the desktop tray's "可访问目录…" configuration — see
:mod:`deeptutor.services.host_access` for the resolution and containment rules.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from deeptutor.core.tool_protocol import BaseTool, ToolDefinition, ToolParameter, ToolResult
from deeptutor.services.host_access import (
    DEFAULT_LIST_LIMIT,
    DEFAULT_READ_LIMIT,
    MAX_LIST_LIMIT,
    MAX_READ_LIMIT,
    HostAccessError,
    list_authorized_path,
    read_authorized_file,
)
from deeptutor.tools.prompting import load_prompt_hints


def _normalize_language(value: object) -> str:
    return "zh" if str(value or "").strip().lower().startswith("zh") else "en"


def _failure(exc: HostAccessError) -> ToolResult:
    return ToolResult(
        content=exc.message,
        success=False,
        metadata={"host_error": exc.code, "authorized_roots": exc.roots},
    )


def _truncation_note(result: dict[str, Any], language: str) -> str:
    start = result["offset"]
    end = start + result["returned_chars"]
    total = result["total_chars"]
    next_offset = result["next_offset"]
    if language == "zh":
        if result["returned_chars"] == 0:
            return f"[offset {start} 超出文件长度（共 {total} 个字符）。]"
        return (
            f"[已显示第 {start}–{end} 个字符，共 {total} 个字符。"
            f"如需继续，请再次调用 host_read 并传入 offset={next_offset}。]"
        )
    if result["returned_chars"] == 0:
        return f"[offset {start} is past the end of the file ({total} characters).]"
    return (
        f"[Showing characters {start}–{end} of {total}. "
        f"Call host_read again with offset={next_offset} to continue.]"
    )


class _PromptHintsMixin:
    def get_prompt_hints(self, language: str = "en"):
        return load_prompt_hints(self.name, language=language)


class HostListTool(_PromptHintsMixin, BaseTool):
    """List the user-authorized directories and what is inside them."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="host_list",
            description=(
                "List the directories the user has authorized on this computer (desktop tray "
                "'Accessible folders…') and the files inside them. Read-only; available on phone "
                "remote turns only. Call without path to see every authorized directory with its "
                "top-level entries; pass an absolute path inside an authorized directory to list "
                "its entries."
            ),
            parameters=[
                ToolParameter(
                    name="path",
                    type="string",
                    description=(
                        "Absolute path of a directory inside an authorized directory. Omit to "
                        "list all authorized directories and their top-level entries."
                    ),
                    required=False,
                ),
                ToolParameter(
                    name="offset",
                    type="integer",
                    description="Entry offset for pagination (default 0).",
                    required=False,
                    minimum=0,
                ),
                ToolParameter(
                    name="limit",
                    type="integer",
                    description=(
                        f"Maximum entries to return (default {DEFAULT_LIST_LIMIT}, "
                        f"up to {MAX_LIST_LIMIT})."
                    ),
                    required=False,
                    minimum=1,
                    maximum=MAX_LIST_LIMIT,
                ),
            ],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        language = _normalize_language(kwargs.get("_language"))
        try:
            payload = await asyncio.to_thread(
                list_authorized_path,
                kwargs.get("path"),
                language=language,
                offset=kwargs.get("offset") or 0,
                limit=kwargs.get("limit") or DEFAULT_LIST_LIMIT,
            )
        except HostAccessError as exc:
            return _failure(exc)
        return ToolResult(
            content=json.dumps(payload, ensure_ascii=False, indent=2),
            metadata={
                "authorized_roots": payload.get("authorized_roots", []),
                "host_list": {
                    key: value
                    for key, value in payload.items()
                    if key not in {"entries", "roots", "authorized_roots"}
                },
            },
        )


class HostReadTool(_PromptHintsMixin, BaseTool):
    """Read a text file inside the user-authorized directories."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="host_read",
            description=(
                "Read a text file inside a directory the user has authorized on this computer "
                "(desktop tray 'Accessible folders…'). Read-only; available on phone remote turns "
                "only. The path must be absolute and inside an authorized directory; use "
                "host_list first to discover files. Large files can be read in pages with "
                "offset/limit. Binary files and files over 5 MB are refused."
            ),
            parameters=[
                ToolParameter(
                    name="path",
                    type="string",
                    description="Absolute path of a file inside an authorized directory.",
                ),
                ToolParameter(
                    name="offset",
                    type="integer",
                    description="Character offset for paginated reads (default 0).",
                    required=False,
                    minimum=0,
                ),
                ToolParameter(
                    name="limit",
                    type="integer",
                    description=(
                        f"Maximum characters to return (default {DEFAULT_READ_LIMIT}, "
                        f"up to {MAX_READ_LIMIT})."
                    ),
                    required=False,
                    minimum=1,
                    maximum=MAX_READ_LIMIT,
                ),
            ],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        language = _normalize_language(kwargs.get("_language"))
        try:
            result = await asyncio.to_thread(
                read_authorized_file,
                kwargs.get("path"),
                language=language,
                offset=kwargs.get("offset") or 0,
                limit=kwargs.get("limit") or DEFAULT_READ_LIMIT,
            )
        except HostAccessError as exc:
            return _failure(exc)
        chunk = result["content"]
        if chunk:
            content = chunk
            if result["truncated"]:
                content = f"{chunk}\n\n{_truncation_note(result, language)}"
        else:
            content = "(文件为空)" if language == "zh" else "(empty file)"
            if result["truncated"] is False and result["offset"] > 0:
                content = f"{content}\n\n{_truncation_note(result, language)}"
        metadata = {
            "authorized_roots": result["authorized_roots"],
            "host_read": {key: value for key, value in result.items() if key != "content"},
        }
        return ToolResult(content=content, metadata=metadata)


__all__ = ["HostListTool", "HostReadTool"]
