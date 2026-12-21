"""Phone-origin marking on the turn contract: ``TurnRequest.client_source``."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from deeptutor.api.contracts.turn_protocol import StartTurnCommand
from deeptutor.core.turn_request import TurnRequest


def test_turn_request_accepts_phone_client_source() -> None:
    request = TurnRequest.model_validate({"content": "你好", "client_source": "phone"})

    assert request.client_source == "phone"
    assert request.to_payload()["client_source"] == "phone"


def test_turn_request_omits_absent_client_source() -> None:
    request = TurnRequest.model_validate({"content": "你好"})

    assert request.client_source is None
    assert "client_source" not in request.to_payload()


def test_turn_request_rejects_unknown_client_source() -> None:
    with pytest.raises(ValidationError, match="client_source"):
        TurnRequest.model_validate({"content": "你好", "client_source": "desktop"})


def test_start_turn_command_carries_client_source_through_the_protocol() -> None:
    command = StartTurnCommand.model_validate(
        {
            "type": "start_turn",
            "protocol_version": "2.0",
            "content": "你好",
            "client_source": "phone",
        }
    )

    payload = command.to_payload()
    assert payload["client_source"] == "phone"
    assert payload["type"] == "start_turn"
    assert payload["protocol_version"] == "2.0"


def test_start_turn_command_still_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        StartTurnCommand.model_validate(
            {
                "type": "start_turn",
                "protocol_version": "2.0",
                "content": "你好",
                "from_phone": True,
            }
        )
