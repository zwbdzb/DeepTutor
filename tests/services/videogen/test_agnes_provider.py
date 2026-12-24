"""Agnes AI video-generation provider tests."""

from __future__ import annotations

import json

import httpx
import pytest

from deeptutor.services.config.provider_runtime import (
    VIDEOGEN_PROVIDERS,
    resolve_videogen_runtime_config,
)
from deeptutor.services.generation_http import GenerationProviderError
from deeptutor.services.videogen.adapters.agnes import AgnesVideogenAdapter
from deeptutor.services.videogen.config import VideogenConfig


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )


def test_agnes_videogen_spec() -> None:
    spec = VIDEOGEN_PROVIDERS["agnes"]

    assert spec.adapter == "agnes"
    assert spec.default_model == "agnes-video-2.5-flash"
    assert spec.default_api_base == ""


def test_resolve_agnes_for_tokengine_synced_openai_binding() -> None:
    catalog = {
        "version": 1,
        "services": {
            "videogen": {
                "active_profile_id": "p",
                "active_model_id": "m",
                "profiles": [
                    {
                        "id": "p",
                        "binding": "openai",
                        "base_url": "https://tokengine.example/v1",
                        "api_key": "sk-test",
                        "models": [
                            {
                                "id": "m",
                                "model": "agnes-video-2.5-flash",
                                "duration": "4",
                                "aspect_ratio": "16:9",
                                "resolution": "720P",
                            }
                        ],
                    }
                ],
            }
        },
    }

    cfg = resolve_videogen_runtime_config(catalog=catalog)

    assert cfg.provider_name == "agnes"
    assert cfg.adapter == "agnes"
    assert cfg.base_url == "https://tokengine.example/v1"
    assert cfg.model == "agnes-video-2.5-flash"
    assert cfg.duration == "4"
    assert cfg.aspect_ratio == "16:9"
    assert cfg.resolution == "720P"


@pytest.mark.asyncio
async def test_agnes_videogen_submit_poll_download(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    polls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/videos":
            assert json.loads(request.content) == {
                "model": "agnes-video-2.5-flash",
                "prompt": "A red ball rolling on a wooden table",
                "mode": "text",
                "seconds": "4",
                "size": "720P",
                "aspect_ratio": "16:9",
            }
            return httpx.Response(
                200,
                json={
                    "id": "task_pub_1",
                    "task_id": "task_pub_1",
                    "object": "video",
                    "model": "agnes-video-2.5-flash",
                    "status": "queued",
                    "progress": 0,
                    "seconds": "4",
                    "size": "720P",
                },
            )
        if request.url.path == "/v1/videos/task_pub_1":
            polls += 1
            if polls == 1:
                return httpx.Response(
                    200, json={"id": "task_pub_1", "status": "in_progress", "progress": 50}
                )
            return httpx.Response(
                200,
                json={
                    "id": "task_pub_1",
                    "status": "completed",
                    "progress": 100,
                    "url": "https://video.example/v.mp4",
                },
            )
        if request.url.host == "video.example":
            return httpx.Response(200, content=b"MP4", headers={"content-type": "video/mp4"})
        raise AssertionError(f"unexpected request: {request.url}")

    transport(monkeypatch, handle)
    config = VideogenConfig(
        model="agnes-video-2.5-flash",
        provider_name="agnes",
        adapter="agnes",
        api_key="sk-test",
        base_url="https://tokengine.example/v1",
        duration="4",
        resolution="720P",
        aspect_ratio="16:9",
        poll_interval=0,
        poll_timeout=5,
    )

    video, content_type = await AgnesVideogenAdapter().generate(
        "A red ball rolling on a wooden table", config
    )

    assert video == b"MP4"
    assert content_type == "video/mp4"
    assert calls == [
        ("POST", "/v1/videos"),
        ("GET", "/v1/videos/task_pub_1"),
        ("GET", "/v1/videos/task_pub_1"),
        ("GET", "/v.mp4"),
    ]


@pytest.mark.asyncio
async def test_agnes_videogen_failed_task_raises(monkeypatch) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "task_pub_2", "status": "queued"})
        return httpx.Response(
            200,
            json={
                "id": "task_pub_2",
                "status": "failed",
                "error": {"message": "content rejected"},
            },
        )

    transport(monkeypatch, handle)
    config = VideogenConfig(
        model="agnes-video-2.5-flash",
        provider_name="agnes",
        adapter="agnes",
        api_key="sk-test",
        base_url="https://tokengine.example/v1",
        poll_interval=0,
        poll_timeout=5,
    )

    with pytest.raises(GenerationProviderError, match="content rejected"):
        await AgnesVideogenAdapter().generate("x", config)
