"""The only LLM client in the product (Section 07).

Every inference call in KALO Engage goes through here, and this module can only
talk to Ollama. `packages.shared.config` rejects a base URL that points at a
hosted vendor, and `complete()` re-checks before each request — a paid AI API is
unreachable from application code by construction, not by policy.

Model choice is a task name, never a literal: `complete(task="content", ...)`
resolves through the settings registry so a model swap is a config change.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from packages.shared.config import PAID_AI_HOSTS, get_settings
from packages.shared.errors import ProviderError, ValidationFailed

logger = logging.getLogger("kalo.agents.ollama")

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


@dataclass
class Completion:
    text: str
    model: str
    task: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw: dict = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLM(Protocol):
    def complete(
        self,
        *,
        task: str,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> Completion: ...


class OllamaClient:
    """Thin wrapper over Ollama's /api/chat."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.timeout = timeout or settings.ollama_timeout_seconds
        self._assert_self_hosted(self.base_url)

    @staticmethod
    def _assert_self_hosted(url: str) -> None:
        lowered = url.lower()
        for host in PAID_AI_HOSTS:
            if host in lowered:
                raise ValidationFailed(
                    f"refusing to send inference to {host}; Section 07 requires "
                    "self-hosted Ollama"
                )

    def resolve_model(self, task: str) -> str:
        registry = get_settings().model_registry
        model = registry.get(task)
        if model is None:
            raise ValidationFailed(
                f"no model configured for task '{task}'", tasks=list(registry)
            )
        return model

    def complete(
        self,
        *,
        task: str,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> Completion:
        model = self.resolve_model(task)
        self._assert_self_hosted(self.base_url)

        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if json_mode:
            # Ollama constrains decoding to valid JSON, which removes most of the
            # parse failures that otherwise dominate structured-output agents.
            body["format"] = "json"

        try:
            response = httpx.post(
                f"{self.base_url}/api/chat", json=body, timeout=self.timeout
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderError(f"ollama request failed: {exc}") from exc

        data = response.json()
        return Completion(
            text=(data.get("message") or {}).get("content", ""),
            model=model,
            task=task,
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
            raw=data,
        )


class StubLLM:
    """Scripted responses for tests and offline development.

    Keeps the agent code under test without a GPU in the loop. Responses are
    matched by substring against the prompt, so a test states what the model
    "said" for a given ask.
    """

    def __init__(self, responses: dict[str, str] | None = None, default: str = "") -> None:
        self.responses = responses or {}
        self.default = default
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        *,
        task: str,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> Completion:
        self.calls.append({"task": task, "prompt": prompt, "system": system})
        text = self.default
        for needle, response in self.responses.items():
            if needle in prompt:
                text = response
                break
        return Completion(
            text=text,
            model=f"stub-{task}",
            task=task,
            prompt_tokens=len(prompt) // 4,
            completion_tokens=len(text) // 4,
        )


_client: LLM | None = None


def get_client() -> LLM:
    global _client
    if _client is None:
        _client = OllamaClient()
    return _client


def set_client(client: LLM | None) -> None:
    """Inject a client. Tests use this to install a `StubLLM`."""
    global _client
    _client = client


def parse_json(text: str, *, what: str = "response") -> dict:
    """Parse a model's JSON output, tolerating fences and surrounding prose."""
    if not text or not text.strip():
        raise ValidationFailed(f"model returned an empty {what}")

    cleaned = _FENCE.sub("", text).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise ValidationFailed(
                f"model {what} was not JSON", excerpt=cleaned[:200]
            ) from None
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ValidationFailed(
                f"model {what} was not valid JSON: {exc.msg}", excerpt=cleaned[:200]
            ) from exc

    if not isinstance(parsed, dict):
        raise ValidationFailed(f"model {what} must be a JSON object")
    return parsed
