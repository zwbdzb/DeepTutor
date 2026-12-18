"""Agnes AI video-generation adapter (OpenAI Videos style relay API).

Agnes video models are served through the relay's OpenAI-style video task
endpoints:

* ``POST {base}/videos`` → ``{"id": ..., "status": "queued", ...}``
* ``GET  {base}/videos/{id}`` → ``{"status": "...", "url": ...}``
* download ``url`` → video bytes

Only the submit payload and the two URLs differ from the generic async-task
adapter; polling, downloading and progress reporting are inherited.
"""

from __future__ import annotations

from typing import Any

from deeptutor.services.generation_http import join_api_path
from deeptutor.services.videogen.adapters.async_task import AsyncTaskVideogenAdapter
from deeptutor.services.videogen.config import VideogenConfig


class AgnesVideogenAdapter(AsyncTaskVideogenAdapter):
    """Submit an Agnes text-to-video task, poll it, and download the result."""

    @staticmethod
    def _submit_path() -> str:
        return "videos"

    @staticmethod
    def _status_url(config: VideogenConfig, task_id: str) -> str:
        return join_api_path(config.base_url, f"videos/{task_id}")

    @staticmethod
    def _build_submit_payload(prompt: str, config: VideogenConfig) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": config.model,
            "prompt": prompt,
            "mode": "text",
        }
        if config.duration:
            payload["seconds"] = config.duration
        if config.resolution:
            payload["size"] = config.resolution
        if config.aspect_ratio:
            payload["aspect_ratio"] = config.aspect_ratio
        return payload


__all__ = ["AgnesVideogenAdapter"]
