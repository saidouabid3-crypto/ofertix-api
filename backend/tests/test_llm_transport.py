"""Model resolution, 404 fallback, and secret handling for the LLM transport."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from services.llm_transport import (
    LLMTransport,
    LLMTransportError,
    SAFE_DEFAULT_MODELS,
    assistant_visible_text,
    canonical_role,
    clean_env_value,
    completion_token_budget,
    configure_http_logging,
    fallback_model,
    gemini_candidate_text,
    resolve_model,
    truncate_provider_error,
)

_ENV_NAMES = (
    "AI_PROVIDER",
    "AI_FALLBACK_PROVIDER",
    "AI_PREMIUM_PROVIDER",
    "AI_VISION_PROVIDER",
    "AI_MAX_RETRIES",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "GROQ_FAST_MODEL",
    "GROQ_PREMIUM_MODEL",
    "GROQ_VISION_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENAI_FAST_MODEL",
    "OPENAI_PREMIUM_MODEL",
    "OPENAI_VISION_MODEL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "OPENROUTER_FAST_MODEL",
    "OPENROUTER_PREMIUM_MODEL",
    "OPENROUTER_VISION_MODEL",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "GEMINI_FAST_MODEL",
    "GEMINI_PREMIUM_MODEL",
    "GEMINI_VISION_MODEL",
)


def _clear_ai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _scripted_client(monkeypatch: pytest.MonkeyPatch, handler):
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr("services.llm_transport.httpx.AsyncClient", factory)

    async def _no_sleep(*_args, **_kwargs):
        return None

    monkeypatch.setattr("services.llm_transport.asyncio.sleep", _no_sleep)


def _groq_ok(content: str = "{\"ok\": true}") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def _gemini_ok(content: str = "{\"ok\": true}") -> httpx.Response:
    return httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": content}]}}]},
    )


def test_clean_env_value_strips_whitespace_and_quotes():
    assert clean_env_value(None) == ""
    assert clean_env_value("  llama-3.3-70b-versatile\n") == "llama-3.3-70b-versatile"
    assert clean_env_value('  "gemini-2.5-flash"  ') == "gemini-2.5-flash"
    assert clean_env_value("  'gsk-test-key'  ") == "gsk-test-key"
    assert clean_env_value("'\"" + "llama-3.1-8b-instant" + "\"'") == "llama-3.1-8b-instant"
    assert clean_env_value('""') == ""


def test_model_resolution_defaults_and_role_overrides(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    assert resolve_model("groq") == "llama-3.3-70b-versatile"
    assert resolve_model("groq", "fast") == "llama-3.3-70b-versatile"
    assert resolve_model("gemini", "vision") == "gemini-2.5-flash"
    assert resolve_model("openai", "premium") == "gpt-4o-mini"
    assert SAFE_DEFAULT_MODELS["gemini"] == "gemini-2.5-flash"

    monkeypatch.setenv("GROQ_MODEL", ' "llama-3.3-70b-versatile" ')
    monkeypatch.setenv("GROQ_FAST_MODEL", " llama-3.1-8b-instant ")
    monkeypatch.setenv("GROQ_PREMIUM_MODEL", "custom-premium")
    monkeypatch.setenv("GEMINI_MODEL", '"gemini-2.5-flash"')
    monkeypatch.setenv("GEMINI_VISION_MODEL", "gemini-2.5-flash")

    assert resolve_model("groq", "fast") == "llama-3.1-8b-instant"
    assert resolve_model("groq", "premium") == "custom-premium"
    assert resolve_model("groq", "deep") == "custom-premium"
    assert resolve_model("groq") == "llama-3.3-70b-versatile"
    assert resolve_model("gemini", "vision") == "gemini-2.5-flash"
    assert canonical_role("scan") == "vision"
    assert fallback_model("groq", "fast", "not-a-model") == "llama-3.3-70b-versatile"
    assert fallback_model("gemini", "vision", "gemini-1.5-flash") == "gemini-2.5-flash"
    assert fallback_model("groq", "fast", "llama-3.3-70b-versatile") == "openai/gpt-oss-20b"
    assert fallback_model("groq", "fast", "llama-3.1-8b-instant") == "openai/gpt-oss-20b"
    assert fallback_model("groq", "premium", "llama-3.3-70b-versatile") == "openai/gpt-oss-120b"
    assert fallback_model("gemini", "fast", "gemini-2.5-flash") == "gemini-3.5-flash-lite"


def test_httpx_logger_is_warning():
    configure_http_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_provider_error_log_is_redacted_and_truncated():
    secret = "super-secret-provider-key"
    raw = "key=" + secret + " " + ("y" * 500)
    logged = truncate_provider_error(raw, secrets=(secret,))
    assert secret not in logged
    assert "key=[redacted]" in logged
    assert len(logged) <= 300


def test_quoted_groq_key_and_unknown_model_retries_safe_default(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("AI_MAX_RETRIES", "4")
    monkeypatch.setenv("GROQ_API_KEY", "  'gsk-quoted-key'  ")
    monkeypatch.setenv("GROQ_MODEL", ' "missing-model" ')
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "model": body.get("model"),
                "reasoning": body.get("reasoning_effort"),
            }
        )
        if body.get("model") == "missing-model":
            return httpx.Response(
                404,
                json={"error": {"code": "model_not_found", "message": "The model does not exist"}},
            )
        return _groq_ok("hello from groq")

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    completion = asyncio.run(
        transport.complete_text_with_metadata(
            system_prompt="sys",
            user_content="hi",
            provider_role="fast",
        )
    )

    assert [item["model"] for item in seen] == ["missing-model", "llama-3.3-70b-versatile"]
    assert seen[0]["auth"] == "Bearer gsk-quoted-key"
    assert completion.provider == "groq"
    assert completion.model == "llama-3.3-70b-versatile"
    assert completion.content == "hello from groq"


def test_retired_groq_default_retries_live_model_once(monkeypatch: pytest.MonkeyPatch, caplog):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("AI_MAX_RETRIES", "5")
    monkeypatch.setenv("GROQ_API_KEY", "gsk-live-key")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    secret_in_body = "gsk-live-key"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(body.get("model"))
        if body.get("model") == "llama-3.3-70b-versatile":
            return httpx.Response(
                404,
                text="model_not_found " + secret_in_body + (" pad" * 200),
            )
        assert body.get("reasoning_effort") == "low"
        return _groq_ok("recovered")

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    with caplog.at_level(logging.WARNING, logger="ofertix.llm"):
        completion = asyncio.run(
            transport.complete_text_with_metadata(
                system_prompt="sys",
                user_content="hi",
                provider_role="fast",
            )
        )

    assert seen == ["llama-3.3-70b-versatile", "openai/gpt-oss-20b"]
    assert completion.model == "openai/gpt-oss-20b"
    assert completion.content == "recovered"
    assert secret_in_body not in caplog.text
    assert "model_not_found" in caplog.text
    body_logs = [rec.getMessage() for rec in caplog.records if " body=" in rec.getMessage()]
    assert body_logs
    logged_body = body_logs[0].split(" body=", 1)[1]
    assert len(logged_body) <= 300


def test_premium_groq_fallback_uses_120b(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-premium")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("AI_MAX_RETRIES", "3")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(body["model"])
        if len(seen) == 1:
            return httpx.Response(400, json={"error": {"code": "model_not_found", "message": "no"}})
        return _groq_ok("premium-ok")

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    text = asyncio.run(
        transport.complete_text(
            system_prompt="sys",
            user_content="hi",
            provider_role="premium",
        )
    )
    assert seen == ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"]
    assert text == "premium-ok"


def test_gemini_sends_key_in_header_and_retries_shut_down_model(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("AI_FALLBACK_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", ' "test-gemini-key" ')
    monkeypatch.setenv("GEMINI_MODEL", "gemini-1.5-flash")
    monkeypatch.setenv("AI_MAX_RETRIES", "3")
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append((url, request.headers.get("x-goog-api-key")))
        assert "key=" not in url
        assert "test-gemini-key" not in url
        if "gemini-1.5-flash" in url:
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND", "message": "not found"}})
        return _gemini_ok("gemini-ok")

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    completion = asyncio.run(
        transport.complete_json_with_metadata(
            system_prompt="sys",
            user_content="hi",
            provider_role="fast",
        )
    )

    assert seen[0][1] == "test-gemini-key"
    assert seen[0][0].endswith("/v1beta/models/gemini-1.5-flash:generateContent")
    assert seen[1][0].endswith("/v1beta/models/gemini-2.5-flash:generateContent")
    assert completion.model == "gemini-2.5-flash"
    assert completion.content == "gemini-ok"


def test_gemini_default_404_retries_current_flash_lite_once(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("AI_MAX_RETRIES", "6")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if len(seen) == 1:
            return httpx.Response(404, text="NOT_FOUND")
        return _gemini_ok("lite-ok")

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    text = asyncio.run(
        transport.complete_text(
            system_prompt="sys",
            user_content="photo",
            provider_role="vision",
        )
    )
    assert len(seen) == 2
    assert seen[0].endswith("/models/gemini-2.5-flash:generateContent")
    assert seen[1].endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert "key=" not in seen[0]
    assert text == "lite-ok"


def test_fast_role_can_use_llama_8b_instant(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-fast")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("GROQ_FAST_MODEL", "llama-3.1-8b-instant")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(body["model"])
        return _groq_ok("fast-ok")

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    fast = asyncio.run(
        transport.complete_text(system_prompt="s", user_content="u", provider_role="fast")
    )
    premium = asyncio.run(
        transport.complete_text(system_prompt="s", user_content="u", provider_role="premium")
    )
    assert fast == "fast-ok"
    assert premium == "fast-ok"
    assert seen == ["llama-3.1-8b-instant", "llama-3.3-70b-versatile"]


def test_render_blueprint_uses_gemini_2_5_flash():
    blueprint = Path(__file__).resolve().parents[2] / "render.yaml"
    text = blueprint.read_text()
    assert "value: gemini-2.5-flash" in text
    assert "gemini-1.5-flash" not in text


def test_gpt_oss_raises_token_budget_and_reads_reasoning_when_content_is_blank(
    monkeypatch: pytest.MonkeyPatch,
):
    assert completion_token_budget("openai/gpt-oss-20b", 700) == 4096
    assert completion_token_budget("llama-3.3-70b-versatile", 700) == 700
    assert assistant_visible_text(
        {"content": '{"summary": ""}', "reasoning": '{"summary": "Hola"}'}
    ) == '{"summary": "Hola"}'
    assert assistant_visible_text({"content": [{"type": "text", "text": "hola"}]}) == "hola"
    assert gemini_candidate_text(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "thinking", "thought": True},
                            {"text": '{"summary": "مرحبا"}'},
                        ]
                    }
                }
            ]
        }
    ) == '{"summary": "مرحبا"}'

    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-oss")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("AI_PROVIDER", "groq")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "reasoning": '{"summary": "Bonjour"}',
                        }
                    }
                ]
            },
        )

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    text = asyncio.run(
        transport.complete_text(
            system_prompt="sys",
            user_content="bonjour",
            provider_role="fast",
            max_tokens=700,
        )
    )
    assert seen[0]["model"] == "openai/gpt-oss-20b"
    assert seen[0]["max_tokens"] == 4096
    assert seen[0]["reasoning_effort"] == "low"
    assert text == '{"summary": "Bonjour"}'


def test_unrelated_400_is_not_retried_with_another_model(monkeypatch: pytest.MonkeyPatch):
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-bad")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("AI_MAX_RETRIES", "4")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "invalid temperature"}})

    _scripted_client(monkeypatch, handler)
    transport = LLMTransport()
    with pytest.raises(LLMTransportError) as caught:
        asyncio.run(
            transport.complete_text(system_prompt="s", user_content="u", provider_role="fast")
        )
    assert calls["n"] == 1
    assert caught.value.code == "AI_PROVIDER_FAILED"
    assert "gsk-bad" not in str(caught.value)
