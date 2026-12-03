"""Single LLM transport for the entire backend.

Previously, three services each hand-rolled their own HTTP call to an LLM
provider (``ai_engine_service`` -> OpenAI/OpenRouter, ``ai_service`` -> Groq).
That meant three copies of retry logic, timeout handling, JSON-mode plumbing,
and error semantics. This module collapses all of that into one async-first,
type-hinted transport using a small Strategy pattern over providers.

Callers supply messages; the transport handles provider selection, JSON mode,
exponential backoff with jitter, and raising a single typed error
(:class:`LLMTransportError`) on definitive failure.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeVar

import httpx

logger = logging.getLogger("ofertix.llm")

# httpx logs the full request URL at INFO. Gemini used to put the API key in
# that URL, and the process runs with uvicorn --log-level debug, so the key
# was written to Render logs. Keep client libraries quiet.
def configure_http_logging() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


configure_http_logging()

# Safe defaults. Groq's free/developer tier stopped serving the Llama 3.1 and
# 3.3 ids on 2026-08-16; llama-3.1-8b-instant is still the acceptable fast
# override. Gemini 1.5 Flash is shut down. gemini-2.5-flash is the default,
# but generateContent returns 404 for projects that never used a 2.5 model.
SAFE_DEFAULT_MODELS: dict[str, str] = {
    "groq": "llama-3.3-70b-versatile",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
    "openrouter": "openai/gpt-4o-mini",
}

# One retry target when the safe default itself returns 404 / model_not_found.
# These are the ids those vendors currently serve to a free/new project.
LIVE_FALLBACK_MODELS: dict[str, str] = {
    "groq": "openai/gpt-oss-120b",
    "gemini": "gemini-3.5-flash-lite",
}
LIVE_FAST_FALLBACK_MODELS: dict[str, str] = {
    "groq": "openai/gpt-oss-20b",
}

# Retired together on Groq's free/developer tier (2026-08-16). Retrying one
# with the other still returns 404, so the single retry uses the replacement.
GROQ_RETIRED_REPLACEMENTS: dict[str, str] = {
    "llama-3.3-70b-versatile": "openai/gpt-oss-120b",
    "llama-3.1-70b-versatile": "openai/gpt-oss-120b",
    "llama3-70b-8192": "openai/gpt-oss-120b",
    "llama-3.1-8b-instant": "openai/gpt-oss-20b",
    "llama3-8b-8192": "openai/gpt-oss-20b",
}
# generateContent 404s for projects that never used a Gemini 2.5 model.
GEMINI_RESTRICTED_MODELS = frozenset(
    {"gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro"}
)

_ROLE_ENV_SUFFIX = {
    "fast": "FAST",
    "premium": "PREMIUM",
    "vision": "VISION",
}

_SECRET_PATTERNS = (
    re.compile(r"(?i)([?&]key=)[^&\s\"']+"),
    re.compile(r"(?i)(x-goog-api-key[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(bearer\s+)\S+"),
    re.compile(r"(?i)((?:api[_-]?key|token)[\"']?\s*[:=]\s*[\"']?)[^\"'\s,}]+"),
    re.compile(r'(?i)("(api[_-]?key|key|token|access_token)"\s*:\s*")[^"]+'),
)


def clean_env_value(value: str | None) -> str:
    """Strip whitespace, a BOM, and surrounding quotes from an env value."""
    if value is None:
        return ""
    text = value.replace("\ufeff", "").strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text.strip("'\"").strip()


def canonical_role(role: str | None) -> str:
    name = (role or "fast").lower().strip()
    if name in {"premium", "deep", "analysis", "ask_before_buying"}:
        return "premium"
    if name in {"vision", "image", "multimodal", "visual_search", "scan"}:
        return "vision"
    return "fast"


def resolve_model(provider: str, role: str | None = None) -> str:
    """Model id for one provider.

    Role overrides are optional and win over the provider model:
    ``GROQ_FAST_MODEL``, ``GROQ_PREMIUM_MODEL``, ``GROQ_VISION_MODEL``, and the
    same shape for ``GEMINI``, ``OPENAI``, and ``OPENROUTER``. Otherwise the
    provider model env is used (``GROQ_MODEL``, ``GEMINI_MODEL``, ...).
    There is no older model env name in this repo; keys and models are the
    names above plus the ``*_API_KEY`` values.
    """
    provider_name = (provider or "").lower().strip()
    prefix = provider_name.upper()
    names: list[str] = []
    if role:
        suffix = _ROLE_ENV_SUFFIX[canonical_role(role)]
        names.append(f"{prefix}_{suffix}_MODEL")
    names.append(f"{prefix}_MODEL")
    for env_name in names:
        cleaned = clean_env_value(os.getenv(env_name))
        if cleaned:
            return cleaned
    return SAFE_DEFAULT_MODELS.get(provider_name, SAFE_DEFAULT_MODELS["groq"])


def fallback_model(provider: str, role: str | None, failed_model: str) -> str | None:
    """One replacement model after 404 / model_not_found.

    A configured id that is not the provider's safe default retries that
    default (Groq ``llama-3.3-70b-versatile``, Gemini ``gemini-2.5-flash``).
    If the id that failed is already that default, or it is a Groq Llama id
    retired on the same day, retry the model the vendor still serves. Fast
    Groq uses ``openai/gpt-oss-20b``; other Groq roles use ``openai/gpt-oss-120b``.
    """
    provider_name = (provider or "").lower().strip()
    failed = (failed_model or "").strip()
    role_name = canonical_role(role)
    if provider_name == "groq" and failed in GROQ_RETIRED_REPLACEMENTS:
        if role_name == "fast":
            return LIVE_FAST_FALLBACK_MODELS["groq"]
        return GROQ_RETIRED_REPLACEMENTS[failed]
    if provider_name == "gemini" and failed in GEMINI_RESTRICTED_MODELS:
        return LIVE_FALLBACK_MODELS["gemini"]
    safe = SAFE_DEFAULT_MODELS.get(provider_name)
    if safe and failed != safe:
        return safe
    if role_name == "fast":
        live = LIVE_FAST_FALLBACK_MODELS.get(provider_name) or LIVE_FALLBACK_MODELS.get(provider_name)
    else:
        live = LIVE_FALLBACK_MODELS.get(provider_name)
    if live and live != failed:
        return live
    return None


def _with_provider_prefix(provider: str, message: str) -> str:
    prefix = f"{provider}: "
    if message.startswith(prefix):
        return message
    return f"{prefix}{message}"


def redact_secrets(text: str, secrets: tuple[str, ...] = ()) -> str:
    redacted = text or ""
    for secret in secrets:
        if secret and len(secret) >= 6:
            redacted = redacted.replace(secret, "[redacted]")
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(lambda match: f"{match.group(1)}[redacted]", redacted)
    return redacted


def truncate_provider_error(text: str, *, secrets: tuple[str, ...] = (), limit: int = 300) -> str:
    flattened = redact_secrets(text, secrets).replace("\r", " ").replace("\n", " ").strip()
    return flattened[:limit]


# GPT-OSS counts reasoning against max_tokens. A 700-1600 budget often
# returns a JSON object whose summary is empty because the answer never
# left the reasoning trace.
_REASONING_TOKEN_FLOOR = 4096
_USER_FACING_JSON_KEYS = (
    "summary",
    "brutalTruth",
    "answer",
    "recommendation",
    "message",
    "title",
    "oneLine",
    "explanation",
    "reasons",
    "risks",
    "suggestions",
    "buyingTips",
)


def uses_reasoning_budget(model: str) -> bool:
    return "gpt-oss" in (model or "").lower()


def completion_token_budget(model: str, max_tokens: int | None) -> int | None:
    if not uses_reasoning_budget(model):
        return max_tokens
    if max_tokens is None:
        return _REASONING_TOKEN_FLOOR
    return max(int(max_tokens), _REASONING_TOKEN_FLOOR)


def _coerce_content(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                coerced = _coerce_content(text)
                if coerced.strip():
                    parts.append(coerced)
        return "\n".join(parts)
    if isinstance(value, dict):
        text = value.get("text") or value.get("content")
        if text is not None:
            return _coerce_content(text)
    return ""


def _user_facing_json_is_blank(text: str) -> bool:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return False
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False

    def _filled(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, list):
            return any(_filled(item) for item in value)
        if isinstance(value, dict):
            return any(_filled(item) for item in value.values())
        return False

    return not any(_filled(data.get(key)) for key in _USER_FACING_JSON_KEYS)


def assistant_visible_text(message: Any) -> str:
    """Text the user should see.

    Reasoning models sometimes leave ``content`` empty, or fill the JSON
    skeleton with blank strings, while the answer sits in ``reasoning``.
    """
    if not isinstance(message, dict):
        return ""
    content = _coerce_content(message.get("content"))
    reasoning = ""
    for key in ("reasoning", "reasoning_content", "reasoning_text"):
        reasoning = _coerce_content(message.get(key))
        if reasoning.strip():
            break
    if not content.strip():
        return reasoning
    if (
        reasoning.strip()
        and _user_facing_json_is_blank(content)
        and not _user_facing_json_is_blank(reasoning)
    ):
        return reasoning
    return content


def gemini_candidate_text(data: dict[str, Any]) -> str:
    parts = data["candidates"][0]["content"]["parts"]
    visible: list[str] = []
    thoughts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = str(part.get("text") or "").strip()
        if not text:
            continue
        if part.get("thought") is True:
            thoughts.append(text)
        else:
            visible.append(text)
    chosen = visible or thoughts
    if not chosen:
        raise KeyError("text")
    return "\n".join(chosen)


def is_missing_model(status_code: int, body: str) -> bool:
    if status_code == 404:
        return True
    lowered = (body or "").lower()
    return "model_not_found" in lowered or "model not found" in lowered


T = TypeVar("T")

Message = dict[str, str]


@dataclass(frozen=True)
class LLMCompletion:
    content: str
    provider: str
    model: str


class LLMTransportError(RuntimeError):
    """Raised when the configured provider cannot return a usable completion."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "LLM_TRANSPORT_ERROR",
        providers: list[str] | None = None,
        role: str | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.providers = providers or []
        self.role = role
        self.retryable = retryable


class LLMProvider(ABC):
    """A chat-completions provider strategy."""

    name: str = "base"

    def __init__(self, *, model: str, timeout_seconds: float, role: str = "fast") -> None:
        cleaned = clean_env_value(model)
        self.model = cleaned or SAFE_DEFAULT_MODELS.get(self.name, cleaned)
        self.role = canonical_role(role)
        self.timeout = httpx.Timeout(timeout_seconds)
        self._model_fallback_used = False

    @property
    @abstractmethod
    def api_key(self) -> str:
        """The provider API key (empty string when unconfigured)."""

    def _payload_for_model(self, body: dict[str, Any]) -> dict[str, Any]:
        """OpenAI-compatible bodies carry the model. Gemini puts it in the URL."""
        if self.name == "gemini":
            return body
        payload = {**body, "model": self.model}
        if self.name == "groq" and uses_reasoning_budget(self.model):
            # Recomputed on the model actually sent, including a 404 retry
            # that switches a small Llama budget onto GPT-OSS.
            requested = payload.get("max_tokens")
            payload["max_tokens"] = completion_token_budget(
                self.model,
                requested if isinstance(requested, int) else None,
            )
            payload.setdefault("reasoning_effort", "low")
        return payload

    def _log_http_failure(self, response: httpx.Response) -> str:
        detail = truncate_provider_error(response.text, secrets=(self.api_key,))
        logger.warning(
            "LLM provider %s failed status=%s model=%s body=%s",
            self.name,
            response.status_code,
            self.model,
            detail,
        )
        return detail

    async def _post_json(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST one completion. On 404 / model_not_found, retry once with a fallback model."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self._endpoint(),
                    headers=self._headers(),
                    json=self._payload_for_model(body),
                )
        except httpx.HTTPError as exc:
            logger.warning(
                "LLM provider %s request error model=%s error=%s",
                self.name,
                self.model,
                type(exc).__name__,
            )
            raise LLMTransportError(f"{self.name}: request failed", retryable=True) from exc

        if response.status_code < 400:
            return response.json()

        self._log_http_failure(response)
        missing = is_missing_model(response.status_code, response.text)
        if missing and not self._model_fallback_used:
            replacement = fallback_model(self.name, self.role, self.model)
            if replacement and replacement != self.model:
                logger.warning(
                    "LLM provider %s model %s was not found; retrying once with %s",
                    self.name,
                    self.model,
                    replacement,
                )
                self.model = replacement
                self._model_fallback_used = True
                return await self._post_json(body)

        raise LLMTransportError(
            f"{self.name}: request failed ({response.status_code})",
            retryable=response.status_code == 429 or response.status_code >= 500,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @abstractmethod
    def _endpoint(self) -> str: ...

    @abstractmethod
    def _headers(self) -> dict[str, str]: ...

    def supports_vision(self) -> bool:
        """True when this provider's configured model can read a product photo."""
        return False

    async def complete_image(
        self,
        *,
        prompt: str,
        image_base64: str,
        mime_type: str,
    ) -> str:
        """Identify a product photo. OpenAI-compatible providers share this request."""
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Identify the product in this photo."},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime_type};base64,{image_base64}"
                            },
                        },
                    ],
                },
            ],
        }
        data = await self._post_json(body)

        try:
            text = assistant_visible_text(data["choices"][0]["message"])
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMTransportError(f"{self.name}: malformed visual payload") from exc
        if not text.strip():
            raise LLMTransportError(f"{self.name}: malformed visual payload")
        return text

    async def complete(
        self,
        *,
        messages: list[Message],
        temperature: float,
        json_mode: bool,
        max_tokens: int | None,
    ) -> str:
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "messages": messages,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        budget = completion_token_budget(self.model, max_tokens)
        if budget is not None:
            body["max_tokens"] = budget

        data = await self._post_json(body)

        try:
            text = assistant_visible_text(data["choices"][0]["message"])
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMTransportError(
                f"{self.name}: malformed completion payload"
            ) from exc
        if not text.strip():
            raise LLMTransportError(f"{self.name}: malformed completion payload")
        return text


class OpenAIProvider(LLMProvider):
    name = "openai"

    def supports_vision(self) -> bool:
        model = self.model.lower()
        return any(token in model for token in ("gpt-4o", "gpt-4.1", "gpt-4-turbo", "vision"))

    @property
    def api_key(self) -> str:
        return clean_env_value(os.getenv("OPENAI_API_KEY"))

    def _endpoint(self) -> str:
        return "https://api.openai.com/v1/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }


class OpenRouterProvider(LLMProvider):
    name = "openrouter"

    def supports_vision(self) -> bool:
        model = self.model.lower()
        return any(
            token in model
            for token in ("gpt-4o", "gpt-4.1", "gemini", "vision", "claude-3", "pixtral")
        )

    @property
    def api_key(self) -> str:
        return clean_env_value(os.getenv("OPENROUTER_API_KEY"))

    def _endpoint(self) -> str:
        return "https://openrouter.ai/api/v1/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": os.getenv("OPENROUTER_SITE_URL", "https://ofertix.app"),
            "X-Title": os.getenv("OPENROUTER_APP_NAME", "Ofertix"),
        }


class GroqProvider(LLMProvider):
    name = "groq"

    def supports_vision(self) -> bool:
        return "vision" in self.model.lower()

    @property
    def api_key(self) -> str:
        return clean_env_value(os.getenv("GROQ_API_KEY"))

    def _endpoint(self) -> str:
        return "https://api.groq.com/openai/v1/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }


class GeminiProvider(LLMProvider):
    name = "gemini"

    def supports_vision(self) -> bool:
        return True

    async def complete_image(
        self,
        *,
        prompt: str,
        image_base64: str,
        mime_type: str,
    ) -> str:
        body = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": f"{prompt}\n\nIdentify the product in this photo."},
                        {"inline_data": {"mime_type": mime_type, "data": image_base64}},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        data = await self._post_json(body)

        try:
            return gemini_candidate_text(data)
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMTransportError(f"{self.name}: malformed visual payload") from exc

    @property
    def api_key(self) -> str:
        return clean_env_value(os.getenv("GEMINI_API_KEY"))

    def _endpoint(self) -> str:
        # The key stays in the header. A query param is copied into httpx logs.
        return (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

    async def complete(
        self,
        *,
        messages: list[Message],
        temperature: float,
        json_mode: bool,
        max_tokens: int | None,
    ) -> str:
        prompt = "\n\n".join(
            f"{item.get('role', 'user').upper()}: {item.get('content', '')}"
            for item in messages
            if item.get("content")
        )
        generation_config: dict[str, Any] = {"temperature": temperature}
        if max_tokens is not None:
            generation_config["maxOutputTokens"] = max_tokens
        if json_mode:
            generation_config["responseMimeType"] = "application/json"

        body = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": prompt}],
                }
            ],
            "generationConfig": generation_config,
        }

        data = await self._post_json(body)

        try:
            return gemini_candidate_text(data)
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMTransportError(
                f"{self.name}: malformed completion payload"
            ) from exc


class LLMTransport:
    """Provider-agnostic completion transport with retry/backoff."""

    _SUPPORTED_PROVIDERS = ("groq", "openai", "gemini", "openrouter")

    def __init__(self) -> None:
        self._timeout = float(os.getenv("AI_HTTP_TIMEOUT_SECONDS", "40"))
        self._max_retries = int(os.getenv("AI_MAX_RETRIES", "2"))

    # --- provider resolution ---------------------------------------------

    def _provider(self, provider_name: str | None = None, *, role: str | None = None) -> LLMProvider:
        """Build a provider strategy for a normalized provider name and role."""
        choice = self._normalize_provider(provider_name or self.default_provider_name)
        model = resolve_model(choice, role)
        kwargs = {
            "model": model,
            "timeout_seconds": self._timeout,
            "role": canonical_role(role) if role else "fast",
        }

        if choice == "openrouter":
            return OpenRouterProvider(**kwargs)
        if choice == "groq":
            return GroqProvider(**kwargs)
        if choice == "gemini":
            return GeminiProvider(**kwargs)
        return OpenAIProvider(**kwargs)

    @property
    def default_provider_name(self) -> str:
        return self._normalize_provider(os.getenv("AI_PROVIDER", "groq"))

    @property
    def fallback_provider_name(self) -> str:
        return self._normalize_provider(os.getenv("AI_FALLBACK_PROVIDER", "openai"))

    @property
    def premium_provider_name(self) -> str:
        return self._normalize_provider(os.getenv("AI_PREMIUM_PROVIDER", self.fallback_provider_name))

    @property
    def vision_provider_name(self) -> str:
        return self._normalize_provider(os.getenv("AI_VISION_PROVIDER", "gemini"))

    def provider_names_for_role(
        self,
        *,
        preferred_provider: str | None = None,
        provider_role: str | None = None,
    ) -> list[str]:
        names: list[str] = []
        if preferred_provider:
            names.append(self._normalize_provider(preferred_provider))
        else:
            role = (provider_role or "fast").lower().strip()
            if role in {"premium", "deep", "analysis", "ask_before_buying"}:
                names.extend(
                    [
                        self.premium_provider_name,
                        self.fallback_provider_name,
                        self.default_provider_name,
                    ]
                )
            elif role in {"vision", "image", "multimodal", "visual_search", "scan"}:
                names.extend(
                    [
                        self.vision_provider_name,
                        self.fallback_provider_name,
                        self.default_provider_name,
                    ]
                )
            else:
                names.extend([self.default_provider_name, self.fallback_provider_name])

        for provider in self._SUPPORTED_PROVIDERS:
            if self._provider(provider).is_configured:
                names.append(provider)

        return self._unique_supported(names)

    def provider_status(self) -> dict[str, Any]:
        providers = {
            name: {
                "configured": self._provider(name).is_configured,
                "model": self._provider(name).model,
            }
            for name in self._SUPPORTED_PROVIDERS
        }
        return {
            "default": self.default_provider_name,
            "fallback": self.fallback_provider_name,
            "premium": self.premium_provider_name,
            "vision": self.vision_provider_name,
            "providers": providers,
        }

    def vision_providers(self) -> list[LLMProvider]:
        """Configured providers whose model can read a product photo."""
        ordered = [self.vision_provider_name, "gemini", "openai", "openrouter", "groq"]
        providers: list[LLMProvider] = []
        seen: set[str] = set()
        for name in ordered:
            normalized = self._normalize_provider(name)
            if normalized in seen or normalized not in self._SUPPORTED_PROVIDERS:
                continue
            seen.add(normalized)
            provider = self._provider(normalized, role="vision")
            if provider.is_configured and provider.supports_vision():
                providers.append(provider)
        return providers

    def vision_ready(self) -> bool:
        return bool(self.vision_providers())

    async def complete_vision_json(
        self,
        *,
        prompt: str,
        image_base64: str,
        mime_type: str,
    ) -> LLMCompletion:
        """Ask a vision model for JSON. Raises AI_PROVIDER_NOT_CONFIGURED when none can see images."""
        providers = self.vision_providers()
        if not providers:
            raise LLMTransportError(
                "No vision-capable AI provider is configured",
                code="AI_PROVIDER_NOT_CONFIGURED",
                providers=[],
                role="vision",
            )
        errors: list[str] = []
        for provider in providers:
            try:
                content = await provider.complete_image(
                    prompt=prompt,
                    image_base64=image_base64,
                    mime_type=mime_type,
                )
                return LLMCompletion(content=content, provider=provider.name, model=provider.model)
            except LLMTransportError as exc:
                safe_error = redact_secrets(str(exc), (provider.api_key,))
                errors.append(_with_provider_prefix(provider.name, safe_error))
                logger.warning("Vision provider %s failed: %s", provider.name, safe_error)
        raise LLMTransportError(
            "All vision providers failed",
            code="AI_PROVIDER_FAILED",
            providers=[provider.name for provider in providers],
            role="vision",
        )

    def is_configured(
        self,
        preferred: str | None = None,
        *,
        provider_role: str | None = None,
    ) -> bool:
        return any(
            self._provider(name).is_configured
            for name in self.provider_names_for_role(
                preferred_provider=preferred,
                provider_role=provider_role,
            )
        )

    # --- public API -------------------------------------------------------

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_content: str,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        preferred_provider: str | None = None,
        provider_role: str | None = None,
        history: list[Message] | None = None,
    ) -> str:
        """Return raw JSON text from the model (JSON mode enabled)."""
        completion = await self.complete_json_with_metadata(
            system_prompt=system_prompt,
            user_content=user_content,
            temperature=temperature,
            max_tokens=max_tokens,
            preferred_provider=preferred_provider,
            provider_role=provider_role,
            history=history,
        )
        return completion.content

    async def complete_json_with_metadata(
        self,
        *,
        system_prompt: str,
        user_content: str,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        preferred_provider: str | None = None,
        provider_role: str | None = None,
        history: list[Message] | None = None,
    ) -> LLMCompletion:
        """Return raw JSON text plus the provider/model that actually answered."""
        messages = self._assemble(system_prompt, user_content, history)
        return await self._run_completion(
            preferred_provider,
            provider_role=provider_role,
            messages=messages,
            temperature=temperature,
            json_mode=True,
            max_tokens=max_tokens,
        )

    async def complete_text(
        self,
        *,
        system_prompt: str,
        user_content: str,
        temperature: float = 0.35,
        max_tokens: int | None = None,
        preferred_provider: str | None = None,
        provider_role: str | None = None,
    ) -> str:
        """Return free-form text from the model (JSON mode disabled)."""
        completion = await self.complete_text_with_metadata(
            system_prompt=system_prompt,
            user_content=user_content,
            temperature=temperature,
            max_tokens=max_tokens,
            preferred_provider=preferred_provider,
            provider_role=provider_role,
        )
        return completion.content

    async def complete_text_with_metadata(
        self,
        *,
        system_prompt: str,
        user_content: str,
        temperature: float = 0.35,
        max_tokens: int | None = None,
        preferred_provider: str | None = None,
        provider_role: str | None = None,
    ) -> LLMCompletion:
        """Return free-form text plus the provider/model that actually answered."""
        messages = self._assemble(system_prompt, user_content, None)
        return await self._run_completion(
            preferred_provider,
            provider_role=provider_role,
            messages=messages,
            temperature=temperature,
            json_mode=False,
            max_tokens=max_tokens,
        )

    # --- internals --------------------------------------------------------

    @staticmethod
    def _assemble(
        system_prompt: str,
        user_content: str,
        history: list[Message] | None,
    ) -> list[Message]:
        messages: list[Message] = [{"role": "system", "content": system_prompt}]
        for item in (history or [])[-10:]:
            role = str(item.get("role", "")).strip()
            content = str(item.get("content", "")).strip()
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": user_content})
        return messages

    async def _run(
        self,
        preferred_provider: str | None,
        *,
        provider_role: str | None,
        messages: list[Message],
        temperature: float,
        json_mode: bool,
        max_tokens: int | None,
    ) -> str:
        completion = await self._run_completion(
            preferred_provider,
            provider_role=provider_role,
            messages=messages,
            temperature=temperature,
            json_mode=json_mode,
            max_tokens=max_tokens,
        )
        return completion.content

    async def _run_completion(
        self,
        preferred_provider: str | None,
        *,
        provider_role: str | None,
        messages: list[Message],
        temperature: float,
        json_mode: bool,
        max_tokens: int | None,
    ) -> LLMCompletion:
        provider_names = self.provider_names_for_role(
            preferred_provider=preferred_provider,
            provider_role=provider_role,
        )
        errors: list[str] = []
        configured_seen = False

        for provider_name in provider_names:
            provider = self._provider(provider_name, role=provider_role)
            if not provider.is_configured:
                errors.append(f"{provider.name}: API key is not configured")
                continue

            configured_seen = True

            async def operation(current_provider: LLMProvider = provider) -> str:
                return await current_provider.complete(
                    messages=messages,
                    temperature=temperature,
                    json_mode=json_mode,
                    max_tokens=max_tokens,
                )

            try:
                content = await self._retry(operation, attempts=self._max_retries)
                return LLMCompletion(
                    content=content,
                    provider=provider.name,
                    model=provider.model,
                )
            except LLMTransportError as exc:
                safe_error = redact_secrets(str(exc), (provider.api_key,))
                errors.append(_with_provider_prefix(provider.name, safe_error))
                logger.warning(
                    "LLM provider %s failed for role %s; trying fallback if any: %s",
                    provider.name,
                    provider_role or "fast",
                    safe_error,
                )

        role = provider_role or "fast"
        detail = "; ".join(errors) or "No supported providers were selected"
        if not configured_seen:
            raise LLMTransportError(
                f"No configured AI provider for role '{role}'. Tried: {', '.join(provider_names)}",
                code="AI_PROVIDER_NOT_CONFIGURED",
                providers=provider_names,
                role=role,
            )
        raise LLMTransportError(
            f"All configured AI providers failed for role '{role}': {detail}",
            code="AI_PROVIDER_FAILED",
            providers=provider_names,
            role=role,
        )

    def _normalize_provider(self, value: str | None) -> str:
        provider = (value or "groq").lower().strip().replace("-", "_")
        aliases = {
            "default": "groq",
            "fast": "groq",
            "premium": "openai",
            "deep": "openai",
            "vision": "gemini",
            "google": "gemini",
            "google_gemini": "gemini",
            "open_ai": "openai",
            "open_router": "openrouter",
        }
        return aliases.get(provider, provider)

    def _unique_supported(self, names: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for name in names:
            normalized = self._normalize_provider(name)
            if normalized not in self._SUPPORTED_PROVIDERS:
                logger.warning("Unsupported AI provider ignored: %s", name)
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            result.append(normalized)
        return result

    async def _retry(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        attempts: int = 2,
        base_delay: float = 0.55,
    ) -> T:
        last_error: Exception | None = None
        for attempt in range(max(1, attempts)):
            try:
                return await operation()
            except LLMTransportError as exc:
                last_error = exc
                if not exc.retryable or attempt == attempts - 1:
                    break
                await asyncio.sleep(base_delay * (2**attempt) + random.uniform(0, 0.25))
            except Exception as exc:  # noqa: BLE001 - re-raised as typed error below
                last_error = exc
                if attempt == attempts - 1:
                    break
                await asyncio.sleep(base_delay * (2**attempt) + random.uniform(0, 0.25))
        if isinstance(last_error, LLMTransportError):
            raise last_error
        raise LLMTransportError(redact_secrets(str(last_error))) from last_error


# Process-wide singleton.
llm_transport = LLMTransport()
