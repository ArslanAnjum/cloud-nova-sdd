from __future__ import annotations

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from cloud_nova_sdd.providers import (
    ProviderConfig,
    ProviderError,
    _RestProvider,
    create_provider,
    load_provider_config,
)


class _Response:
    def __init__(self, value: dict[str, object]) -> None:
        self.payload = json.dumps(value).encode("utf-8")

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self.payload if size < 0 else self.payload[:size]


def openai_response() -> dict[str, object]:
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": "SELECT 1", "tool_calls": None},
            }
        ]
    }


class ProviderAdapterTests(unittest.TestCase):
    def test_provider_specific_request_shapes_return_only_plain_sql(self) -> None:
        provider_cases = [
            (
                "openai",
                {"OPENAI_API_KEY": "test-key"},
                openai_response(),
                "https://api.openai.com/v1/chat/completions",
            ),
            (
                "anthropic",
                {"ANTHROPIC_API_KEY": "test-key"},
                {
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "SELECT 1"}],
                },
                "https://api.anthropic.com/v1/messages",
            ),
            (
                "azure_openai",
                {
                    "AZURE_OPENAI_ENDPOINT": "https://resource.openai.azure.com",
                    "AZURE_OPENAI_API_KEY": "test-key",
                    "AZURE_OPENAI_API_VERSION": "2024-10-21",
                    "AZURE_OPENAI_DEPLOYMENT": "sql-model",
                },
                openai_response(),
                "https://resource.openai.azure.com/openai/deployments/sql-model/chat/completions?api-version=2024-10-21",
            ),
            (
                "google_gemini",
                {"GOOGLE_API_KEY": "test-key"},
                {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": "SELECT 1"}]},
                        }
                    ]
                },
                "https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent?key=test-key",
            ),
            (
                "mistral",
                {"MISTRAL_API_KEY": "test-key"},
                openai_response(),
                "https://api.mistral.ai/v1/chat/completions",
            ),
            (
                "groq",
                {"GROQ_API_KEY": "test-key"},
                openai_response(),
                "https://api.groq.com/openai/v1/chat/completions",
            ),
            (
                "cohere",
                {"COHERE_API_KEY": "test-key"},
                {
                    "finish_reason": "COMPLETE",
                    "message": {
                        "tool_calls": [],
                        "content": [{"type": "text", "text": "SELECT 1"}],
                    },
                },
                "https://api.cohere.com/v2/chat",
            ),
            (
                "openai_compatible",
                {
                    "OPENAI_COMPATIBLE_BASE_URL": "https://example.test/v1",
                    "OPENAI_COMPATIBLE_API_KEY": "test-key",
                },
                openai_response(),
                "https://example.test/v1/chat/completions",
            ),
        ]
        for provider_id, settings, response, expected_url in provider_cases:
            with self.subTest(provider=provider_id):
                adapter = _RestProvider(
                    ProviderConfig(provider_id, "test-model", settings)
                )
                calls: list[object] = []

                def fake_urlopen(request: object, timeout: int) -> _Response:
                    calls.append((request, timeout))
                    return _Response(response)

                with patch("cloud_nova_sdd.providers.urlopen", fake_urlopen):
                    sql = adapter.generate_sql("SYSTEM POLICY", "USER QUESTION")
                request, timeout = calls[0]
                self.assertEqual(sql, "SELECT 1")
                self.assertEqual(request.full_url, expected_url)
                self.assertEqual(timeout, 60)
                body = json.loads(request.data.decode("utf-8"))
                self.assertIn("SYSTEM POLICY", json.dumps(body))
                self.assertIn("USER QUESTION", json.dumps(body))
                if provider_id in {"openai", "mistral", "groq", "openai_compatible", "azure_openai"}:
                    messages = body["messages"]
                    self.assertEqual(messages[0], {"role": "system", "content": "SYSTEM POLICY"})
                    self.assertEqual(messages[1], {"role": "user", "content": "USER QUESTION"})

    def test_missing_credentials_report_names_without_values(self) -> None:
        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "openai", "LLM_MODEL": "test-model"},
            clear=True,
        ):
            with self.assertRaises(ProviderError) as context:
                load_provider_config("missing.env")
        self.assertIn("OPENAI_API_KEY", str(context.exception))
        self.assertNotIn("secret", str(context.exception))

    def test_copilot_config_does_not_require_an_api_key(self) -> None:
        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "github_copilot", "LLM_MODEL": "test-model"},
            clear=True,
        ):
            config = load_provider_config("missing.env")
        self.assertEqual(config.provider_id, "github_copilot")
        self.assertEqual(config.settings, {})
        self.assertEqual(create_provider(config).provider_id, "github_copilot")

    def test_copilot_uses_sdk_session_with_system_policy_and_no_tools(self) -> None:
        captured: dict[str, object] = {}

        class FakeSession:
            async def send_and_wait(self, question: str) -> SimpleNamespace:
                captured["question"] = question
                return SimpleNamespace(data=SimpleNamespace(content="SELECT 1"))

            async def disconnect(self) -> None:
                captured["disconnected"] = True

        class FakeClient:
            def __init__(self, *, mode: str, github: dict[str, bool]) -> None:
                captured["mode"] = mode
                captured["github"] = github

            async def start(self) -> None:
                captured["started"] = True

            async def create_session(self, **options: object) -> FakeSession:
                captured["options"] = options
                return FakeSession()

            async def stop(self) -> None:
                captured["stopped"] = True

        import copilot

        with patch.object(copilot, "CopilotClient", FakeClient):
            provider = create_provider(
                ProviderConfig("github_copilot", "test-model", {})
            )
            result = provider.generate_sql("SYSTEM POLICY", "USER QUESTION")
        self.assertEqual(result, "SELECT 1")
        self.assertEqual(captured["mode"], "empty")
        self.assertEqual(captured["github"], {"use_logged_in_user": True})
        self.assertEqual(captured["question"], "USER QUESTION")
        options = captured["options"]
        self.assertEqual(options["system_message"], {"mode": "replace", "content": "SYSTEM POLICY"})
        self.assertEqual(options["tools"], {"available_tools": []})
        self.assertTrue(captured["disconnected"])
        self.assertTrue(captured["stopped"])

    def test_http_errors_do_not_expose_provider_url_or_credentials(self) -> None:
        error = HTTPError(
            "https://provider.test/?key=secret",
            400,
            "bad request",
            {},
            None,
        )
        adapter = _RestProvider(
            ProviderConfig("openai", "invalid-model", {"OPENAI_API_KEY": "secret"})
        )
        with patch("cloud_nova_sdd.providers.urlopen", side_effect=error):
            with self.assertRaises(ProviderError) as context:
                adapter.generate_sql("policy", "question")
        message = str(context.exception)
        self.assertIn("HTTP 400", message)
        self.assertNotIn("secret", message)
        self.assertNotIn("provider.test", message)


if __name__ == "__main__":
    unittest.main()
