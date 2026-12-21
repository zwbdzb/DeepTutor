"""Phone-origin marking persisted on the user message row metadata."""

from __future__ import annotations

from typing import Any

from deeptutor.services.session.turn_runtime import _request_snapshot_metadata


def _metadata(payload: dict[str, Any]) -> dict[str, Any]:
    return _request_snapshot_metadata(
        payload=payload,
        content="Explain this",
        capability="chat",
        config={},
        attachments=[],
        notebook_references=[],
        history_references=[],
        partner_group_references=[],
        question_notebook_references=[],
        book_references=[],
        persona="",
        memory_references=[],
        llm_selection=None,
    )


def test_phone_client_source_lands_beside_the_submission_id() -> None:
    metadata = _metadata({"client_source": "phone", "client_submission_id": "phone-sub-1"})

    assert metadata["client_source"] == "phone"
    assert metadata["client_submission_id"] == "phone-sub-1"
    # 不进可重放快照：编辑/重新生成是同一行消息，来源不该随重放被改写。
    assert "client_source" not in metadata["request_snapshot"]


def test_turns_without_a_client_source_keep_the_metadata_unchanged() -> None:
    for payload in ({}, {"client_source": None}, {"client_source": "unknown"}):
        metadata = _metadata(payload)
        assert "client_source" not in metadata
        assert "client_source" not in metadata["request_snapshot"]
