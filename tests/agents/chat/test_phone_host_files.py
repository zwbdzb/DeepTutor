"""Phone-remote turns mount the host directory tools and prompt block.

The desktop/web surface must stay untouched: only ``client_source="phone"``
contexts get ``host_list`` / ``host_read`` / ``host_send_file`` and the
``host_files`` block.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from deeptutor.agents.chat.agentic_pipeline import AgenticChatPipeline
from deeptutor.agents.loop.prompt_blocks import RUNTIME_BLOCK_NAMES, LoopPromptAssembler
from deeptutor.core.context import (
    TurnRuntimeContext,
    UnifiedContext,
    WorkspaceRuntimeContext,
)
from deeptutor.services.host_access import DESKTOP_ROOT_ENV, ROOTS_ENV

HOST_TOOLS = ("host_list", "host_read", "host_send_file")


@pytest.fixture
def authorized_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    first = tmp_path / "authorized-one"
    second = tmp_path / "authorized-two"
    first.mkdir()
    second.mkdir()
    desktop_root = tmp_path / "desktop-root"
    desktop_root.mkdir()
    monkeypatch.delenv(ROOTS_ENV, raising=False)
    monkeypatch.setenv(DESKTOP_ROOT_ENV, str(desktop_root))
    monkeypatch.setenv(ROOTS_ENV, os.pathsep.join([str(first), str(second)]))
    return [str(first), str(second)]


def _chat_pipeline(monkeypatch: pytest.MonkeyPatch, language: str = "zh") -> AgenticChatPipeline:
    monkeypatch.setattr(
        "deeptutor.services.memory.get_memory_store",
        lambda: SimpleNamespace(read_raw=lambda *_a, **_k: ""),
    )
    monkeypatch.setattr(
        "deeptutor.services.notebook.get_notebook_manager",
        lambda: SimpleNamespace(list_notebooks=lambda: []),
    )
    pipeline = AgenticChatPipeline.__new__(AgenticChatPipeline)
    pipeline._deferred_loader = None
    pipeline._exec_enabled = False
    pipeline.language = language
    pipeline._prompts = {}
    available = {"workspace_export", *HOST_TOOLS}
    pipeline.registry = SimpleNamespace(
        get_enabled=lambda selected: [SimpleNamespace(name=n) for n in selected],
        get=lambda name: SimpleNamespace(name=name) if name in available else None,
    )
    return pipeline


def _phone_context() -> UnifiedContext:
    return UnifiedContext(user_message="帮我看看此电脑 C盘跟D盘都有什么文件", metadata={"client_source": "phone"})


def test_phone_turn_mounts_host_tools_and_prompt_block(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str]
) -> None:
    pipeline = _chat_pipeline(monkeypatch)
    context = _phone_context()

    tools = pipeline._compose_enabled_tools(context)
    assert set(HOST_TOOLS) <= set(tools)

    blocks = pipeline._capability_system_blocks(context, tools)
    host_block = next((block for block in blocks if block.name == "host_files"), None)
    assert host_block is not None
    for root in authorized_roots:
        assert root in host_block.content
    assert "host_list" in host_block.content and "host_read" in host_block.content
    assert "host_send_file" in host_block.content
    assert "compress=true" in host_block.content
    assert "too_large" in host_block.content and "too_large_after_compress" in host_block.content
    assert "200 MB" in host_block.content and "1 GiB" in host_block.content
    assert "「文件」页" in host_block.content
    assert "可访问目录…" in host_block.content
    assert "该目录未授权" in host_block.content
    assert "只能看到工作区" in host_block.content


@pytest.mark.parametrize("metadata", [{}, {"client_source": None}])
def test_non_phone_turn_gets_neither_tools_nor_block(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str], metadata: dict
) -> None:
    pipeline = _chat_pipeline(monkeypatch)
    context = UnifiedContext(user_message="你好", metadata=metadata)

    tools = pipeline._compose_enabled_tools(context)
    assert not set(HOST_TOOLS) & set(tools)
    assert "workspace_export" in tools

    blocks = pipeline._capability_system_blocks(context, tools)
    assert all(block.name != "host_files" for block in blocks)


def test_phone_turn_without_authorized_roots_instructs_unconfigured_wording(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ROOTS_ENV, raising=False)
    desktop_root = tmp_path / "empty-desktop-root"
    desktop_root.mkdir()
    monkeypatch.setenv(DESKTOP_ROOT_ENV, str(desktop_root))
    pipeline = _chat_pipeline(monkeypatch)
    context = _phone_context()

    tools = pipeline._compose_enabled_tools(context)
    assert set(HOST_TOOLS) <= set(tools)

    blocks = pipeline._capability_system_blocks(context, tools)
    host_block = next(block for block in blocks if block.name == "host_files")
    assert "电脑还没有配置可访问目录" in host_block.content
    assert "可访问目录…" in host_block.content
    assert "当前已授权的目录" not in host_block.content
    # Sending files needs the same authorization: the copy says so.
    assert "host_send_file" in host_block.content
    assert "发送文件都需要先授权" in host_block.content


def test_english_phone_block(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str]
) -> None:
    pipeline = _chat_pipeline(monkeypatch, language="en")
    context = _phone_context()
    tools = pipeline._compose_enabled_tools(context)

    block = next(
        block for block in pipeline._capability_system_blocks(context, tools) if block.name == "host_files"
    )
    assert "Currently authorized directories" in block.content
    assert authorized_roots[0] in block.content
    assert "Accessible folders" in block.content
    assert "host_list" in block.content
    assert "host_send_file" in block.content
    assert "compress=true" in block.content
    assert "too_large_after_compress" in block.content
    assert 'the "Files" page' in block.content


def test_host_files_block_is_a_runtime_snapshot_not_stable_prefix(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str]
) -> None:
    pipeline = _chat_pipeline(monkeypatch)
    context = _phone_context()
    tools = pipeline._compose_enabled_tools(context)
    capability_blocks = pipeline._capability_system_blocks(context, tools)

    assembler = LoopPromptAssembler(prompts={}, language="zh")
    blocks = assembler.blocks(
        context=context,
        tool_manifest="- none",
        capability_blocks=capability_blocks,
    )
    stable, snapshots = assembler.split_for_replay(blocks)

    assert "host_files" in RUNTIME_BLOCK_NAMES
    assert "host_files" in snapshots
    assert "host_files" not in {block.name for block in stable}
    # The authorized-root list is stable within unchanged configuration.
    first = next(block.content for block in blocks if block.name == "host_files")
    second = next(
        block.content
        for block in assembler.blocks(
            context=_phone_context(),
            tool_manifest="- none",
            capability_blocks=pipeline._capability_system_blocks(context, tools),
        )
        if block.name == "host_files"
    )
    assert first == second


def test_host_files_block_absent_from_non_phone_snapshots(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str]
) -> None:
    pipeline = _chat_pipeline(monkeypatch)
    context = UnifiedContext(user_message="你好", metadata={})
    tools = pipeline._compose_enabled_tools(context)
    assembler = LoopPromptAssembler(prompts={}, language="zh")
    blocks = assembler.blocks(
        context=context,
        tool_manifest="- none",
        capability_blocks=pipeline._capability_system_blocks(context, tools),
    )
    _, snapshots = assembler.split_for_replay(blocks)
    assert "host_files" not in snapshots
    assert all("手机遥控：访问电脑本机文件" not in block.content for block in blocks)


def test_augment_tool_kwargs_injects_server_owned_language(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str]
) -> None:
    pipeline = _chat_pipeline(monkeypatch, language="zh")
    context = _phone_context()

    kwargs = pipeline._augment_tool_kwargs("host_list", {"limit": 5}, context)
    assert kwargs == {"limit": 5, "_language": "zh"}

    read_kwargs = pipeline._augment_tool_kwargs("host_read", {"path": "/x"}, context)
    assert read_kwargs == {"path": "/x", "_language": "zh"}

    send_kwargs = pipeline._augment_tool_kwargs(
        "host_send_file", {"path": "/x", "compress": True}, context
    )
    assert send_kwargs == {"path": "/x", "compress": True, "_language": "zh"}

    other = pipeline._augment_tool_kwargs("host_list", {}, UnifiedContext(metadata={}))
    assert other == {"_language": "zh"}


def test_augment_tool_kwargs_binds_send_target_to_the_turn_workspace(
    monkeypatch: pytest.MonkeyPatch, authorized_roots: list[str]
) -> None:
    pipeline = _chat_pipeline(monkeypatch, language="zh")
    workspace_id = "ws_" + "a" * 32
    context = UnifiedContext(
        metadata={"client_source": "phone"},
        runtime=TurnRuntimeContext(
            workspace=WorkspaceRuntimeContext(
                workspace_id=workspace_id,
                root=str(Path(authorized_roots[0])),
                output_dir=str(Path(authorized_roots[0]) / "outputs" / "chat" / "s" / "t"),
            )
        ),
    )

    kwargs = pipeline._augment_tool_kwargs("host_send_file", {"path": "/x"}, context)
    assert kwargs == {"path": "/x", "_language": "zh", "_workspace_id": workspace_id}
    # The read-only tools stay independent of the workspace binding.
    assert pipeline._augment_tool_kwargs("host_read", {"path": "/x"}, context) == {
        "path": "/x",
        "_language": "zh",
    }
