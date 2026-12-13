from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from dotenv import load_dotenv


PROVIDER_IDS = (
    "openai",
    "anthropic",
    "github_copilot",
    "azure_openai",
    "google_gemini",
    "mistral",
    "groq",
    "cohere",
    "openai_compatible",
)

_REQUIRED_SETTINGS = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "github_copilot": (),
    "azure_openai": (
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_API_VERSION",
        "AZURE_OPENAI_DEPLOYMENT",
    ),
    "google_gemini": ("GOOGLE_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "cohere": ("COHERE_API_KEY",),
    "openai_compatible": (
        "OPENAI_COMPATIBLE_BASE_URL",
        "OPENAI_COMPATIBLE_API_KEY",
    ),
}


class ProviderError(RuntimeError):
    """Raised when an LLM provider cannot return a plain SQL response."""


class SQLProvider(Protocol):
    provider_id: str
    model: str

    def generate_sql(self, system_policy: str, question: str) -> str: ...


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    model: str
    settings: dict[str, str] = field(repr=False)


def _is_placeholder(value: str) -> bool:
    normalized = value.strip().casefold()
    return (
        not normalized
        or normalized.startswith("replace-with-")
        or normalized.startswith("your-")
        or normalized in {"https://your-provider.example/v1"}
    )


def load_provider_config(env_file: str | None = None) -> ProviderConfig:
    if env_file is None:
        load_dotenv(override=False)
    else:
        load_dotenv(env_file, override=False)

    provider_id = os.getenv("LLM_PROVIDER", "").strip().casefold()
    model = os.getenv("LLM_MODEL", "").strip()
    if provider_id not in PROVIDER_IDS:
        supported = ", ".join(PROVIDER_IDS)
        raise ProviderError(f"Set LLM_PROVIDER to one of: {supported}")
    if _is_placeholder(model):
        raise ProviderError("Set LLM_MODEL to a supported model ID for the selected provider")

    required = _REQUIRED_SETTINGS[provider_id]
    missing = [
        name for name in required
        if _is_placeholder(os.getenv(name, ""))
    ]
    if missing:
        raise ProviderError(
            f"Missing required configuration for {provider_id}: {', '.join(missing)}"
        )
    settings = {name: os.environ[name].strip() for name in required}
    return ProviderConfig(provider_id=provider_id, model=model, settings=settings)


def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=60) as response:
            body = response.read(1_000_001)
    except HTTPError as exc:
        if exc.code in {401, 403}:
            raise ProviderError(
                f"Provider authentication failed with HTTP {exc.code}; verify the "
                "selected provider credentials"
            ) from None
        if exc.code in {400, 404, 422}:
            raise ProviderError(
                f"Provider rejected the request with HTTP {exc.code}; verify the "
                "configured model, deployment, and response capabilities"
            ) from None
        raise ProviderError(f"Provider request failed with HTTP {exc.code}") from None
    except (TimeoutError, URLError, OSError):
        raise ProviderError("Provider request failed due to a network or timeout error") from None
    if len(body) > 1_000_000:
        raise ProviderError("Provider response exceeded the 1 MB response limit")
    try:
        result = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ProviderError("Provider returned an invalid JSON response") from None
    if not isinstance(result, dict):
        raise ProviderError("Provider returned an unexpected response shape")
    return result


def _plain_openai_text(result: dict[str, Any]) -> str:
    choices = result.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise ProviderError("Provider did not return exactly one completion")
    choice = choices[0]
    if not isinstance(choice, dict) or choice.get("finish_reason") not in {"stop", "end_turn"}:
        raise ProviderError("Provider response did not complete normally")
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("tool_calls") or message.get("function_call"):
        raise ProviderError("Provider returned a tool call instead of plain SQL")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ProviderError("Provider returned no SQL text")
    return content


class _RestProvider:
    def __init__(self, config: ProviderConfig) -> None:
        self.provider_id = config.provider_id
        self.model = config.model
        self.settings = config.settings

    def _openai_request(
        self,
        endpoint: str,
        api_key: str,
        system_policy: str,
        question: str,
        *,
        token_field: str = "max_tokens",
        extra_headers: dict[str, str] | None = None,
    ) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_policy},
                {"role": "user", "content": question},
            ],
            token_field: 512,
        }
        headers = {"Authorization": f"Bearer {api_key}"}
        if extra_headers:
            headers.update(extra_headers)
        return _plain_openai_text(_post_json(endpoint, headers, payload))

    def generate_sql(self, system_policy: str, question: str) -> str:
        provider_id = self.provider_id
        settings = self.settings
        if provider_id == "openai":
            return self._openai_request(
                "https://api.openai.com/v1/chat/completions",
                settings["OPENAI_API_KEY"], system_policy, question,
                token_field="max_completion_tokens",
            )
        if provider_id == "anthropic":
            response = _post_json(
                "https://api.anthropic.com/v1/messages",
                {
                    "x-api-key": settings["ANTHROPIC_API_KEY"],
                    "anthropic-version": "2023-06-01",
                },
                {
                    "model": self.model,
                    "system": system_policy,
                    "messages": [{"role": "user", "content": question}],
                    "max_tokens": 512,
                    "temperature": 0,
                },
            )
            content = response.get("content")
            if (
                response.get("stop_reason") != "end_turn"
                or not isinstance(content, list)
                or len(content) != 1
                or not isinstance(content[0], dict)
                or content[0].get("type") != "text"
                or not isinstance(content[0].get("text"), str)
            ):
                raise ProviderError("Anthropic did not return one completed text response")
            return content[0]["text"]
        if provider_id == "azure_openai":
            endpoint = settings["AZURE_OPENAI_ENDPOINT"].rstrip("/")
            deployment = settings["AZURE_OPENAI_DEPLOYMENT"]
            api_version = settings["AZURE_OPENAI_API_VERSION"]
            url = (
                f"{endpoint}/openai/deployments/{deployment}/chat/completions?"
                f"{urlencode({'api-version': api_version})}"
            )
            payload = {
                "messages": [
                    {"role": "system", "content": system_policy},
                    {"role": "user", "content": question},
                ],
                "max_tokens": 512,
            }
            return _plain_openai_text(
                _post_json(url, {"api-key": settings["AZURE_OPENAI_API_KEY"]}, payload)
            )
        if provider_id == "google_gemini":
            model = self.model.removeprefix("models/")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?"
                f"{urlencode({'key': settings['GOOGLE_API_KEY']})}"
            )
            response = _post_json(
                url,
                {},
                {
                    "systemInstruction": {"parts": [{"text": system_policy}]},
                    "contents": [{"role": "user", "parts": [{"text": question}]}],
                    "generationConfig": {"temperature": 0, "maxOutputTokens": 512},
                },
            )
            candidates = response.get("candidates")
            if (
                not isinstance(candidates, list)
                or len(candidates) != 1
                or candidates[0].get("finishReason") != "STOP"
            ):
                raise ProviderError("Gemini did not return one completed response")
            parts = candidates[0].get("content", {}).get("parts")
            if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0].get("text"), str):
                raise ProviderError("Gemini returned a non-text response")
            return parts[0]["text"]
        if provider_id == "mistral":
            return self._openai_request(
                "https://api.mistral.ai/v1/chat/completions",
                settings["MISTRAL_API_KEY"], system_policy, question,
            )
        if provider_id == "groq":
            return self._openai_request(
                "https://api.groq.com/openai/v1/chat/completions",
                settings["GROQ_API_KEY"], system_policy, question,
            )
        if provider_id == "openai_compatible":
            base_url = settings["OPENAI_COMPATIBLE_BASE_URL"].rstrip("/")
            if base_url.endswith("/chat/completions"):
                endpoint = base_url
            else:
                endpoint = f"{base_url}/chat/completions"
            return self._openai_request(
                endpoint, settings["OPENAI_COMPATIBLE_API_KEY"], system_policy, question,
            )
        if provider_id == "cohere":
            response = _post_json(
                "https://api.cohere.com/v2/chat",
                {"Authorization": f"Bearer {settings['COHERE_API_KEY']}"},
                {
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system_policy},
                        {"role": "user", "content": question},
                    ],
                    "max_tokens": 512,
                    "temperature": 0,
                },
            )
            message = response.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if (
                response.get("finish_reason") != "COMPLETE"
                or not isinstance(message, dict)
                or message.get("tool_calls")
                or not isinstance(content, list)
                or len(content) != 1
            ):
                raise ProviderError("Cohere did not return one text response")
            text = content[0].get("text") if isinstance(content[0], dict) else None
            if not isinstance(text, str) or not text.strip():
                raise ProviderError("Cohere returned no SQL text")
            return text
        raise ProviderError(f"Provider {provider_id!r} is not supported")


class _CopilotProvider:
    def __init__(self, config: ProviderConfig) -> None:
        self.provider_id = config.provider_id
        self.model = config.model

    def generate_sql(self, system_policy: str, question: str) -> str:
        try:
            from copilot import CopilotClient
        except ImportError:
            raise ProviderError(
                "GitHub Copilot SDK is unavailable; install the project dependencies"
            ) from None

        async def request_sql() -> str:
            client = CopilotClient(
                mode="empty",
                github={"use_logged_in_user": True},
            )
            try:
                await client.start()
                session = await client.create_session(
                    model=self.model,
                    system_message={"mode": "replace", "content": system_policy},
                    tools={"available_tools": []},
                    enable_config_discovery=False,
                    extensions={"enabled": False},
                )
                try:
                    response = await session.send_and_wait(question)
                finally:
                    await session.disconnect()
                data = getattr(response, "data", None)
                content = getattr(data, "content", None)
                if not isinstance(content, str) or not content.strip():
                    raise ProviderError("GitHub Copilot returned no plain SQL text")
                return content
            finally:
                await client.stop()

        try:
            return asyncio.run(request_sql())
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"GitHub Copilot request failed ({type(exc).__name__}); verify the "
                "supported signed-in Copilot authentication flow and SDK runtime"
            ) from None


def create_provider(config: ProviderConfig) -> SQLProvider:
    if config.provider_id == "github_copilot":
        return _CopilotProvider(config)
    if config.provider_id not in PROVIDER_IDS:
        raise ProviderError(f"Provider {config.provider_id!r} is not supported")
    return _RestProvider(config)
