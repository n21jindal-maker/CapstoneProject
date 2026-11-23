"""
llm.py — LLM client wrapper with retry and rate-limit handling.

Supports Gemini (default) with an OpenAI fallback.  The active provider is
determined by which API key is configured in settings.

Usage
-----
    from src.core.llm import llm_client

    # Simple text generation
    response = await llm_client.generate("Explain exit load in one sentence.")

    # With system prompt
    response = await llm_client.generate(
        prompt="What is the expense ratio?",
        system_prompt="You are a facts-only assistant for mutual fund queries.",
    )

    # Embedding
    vector = await llm_client.embed("expense ratio")
"""

from __future__ import annotations

import hashlib
import time
from typing import Literal

from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)

# ── Provider selection ────────────────────────────────────────────────────────

_GEMINI_AVAILABLE = False
_OPENAI_AVAILABLE = False

try:
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types as genai_types

    _GEMINI_AVAILABLE = True
except ImportError:
    pass

EmbedKind = Literal["document", "query"]

try:
    from openai import AsyncOpenAI  # type: ignore[import-untyped]

    _OPENAI_AVAILABLE = True
except ImportError:
    pass


# ── Response dataclass ────────────────────────────────────────────────────────


class LLMResponse:
    """Uniform response object regardless of provider."""

    def __init__(
        self,
        text: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        latency_ms: int = 0,
    ) -> None:
        self.text = text
        self.model = model
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.latency_ms = latency_ms

    def __repr__(self) -> str:
        return (
            f"LLMResponse(model={self.model!r}, "
            f"tokens={self.prompt_tokens}+{self.completion_tokens}, "
            f"latency_ms={self.latency_ms})"
        )


# ── Retry decorator (applied to network calls) ────────────────────────────────


def _is_retryable(exc: BaseException) -> bool:
    """Retry network errors, rate limits (429) and server errors (5xx) only."""
    if isinstance(exc, ConnectionError | TimeoutError | OSError):
        return True
    if _GEMINI_AVAILABLE:
        if isinstance(exc, genai_errors.ServerError):
            return True
        if isinstance(exc, genai_errors.ClientError) and exc.code == 429:
            return True
    try:
        from openai import APIConnectionError, InternalServerError, RateLimitError

        if isinstance(exc, APIConnectionError | RateLimitError | InternalServerError):
            return True
    except ImportError:
        pass
    return False


def _make_retry():
    """Create a tenacity retry decorator for LLM/network calls."""
    return retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        reraise=True,
    )


_retry = _make_retry()


# ── Gemini provider ───────────────────────────────────────────────────────────


class _GeminiProvider:
    def __init__(self) -> None:
        if not _GEMINI_AVAILABLE:
            raise ImportError("google-genai is not installed.")
        self._client = genai.Client(api_key=settings.gemini_api_key)
        self._model_name = settings.llm_model
        self._embed_model = settings.embedding_model
        log.info("llm_provider_init", provider="gemini", model=self._model_name)

    @_retry
    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        response = await self._client.aio.models.generate_content(
            model=self._model_name,
            contents=prompt,
            config=genai_types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=temperature,
                max_output_tokens=max_tokens,
            ),
        )
        usage = response.usage_metadata
        return LLMResponse(
            text=response.text or "",
            model=self._model_name,
            prompt_tokens=(usage.prompt_token_count or 0) if usage else 0,
            completion_tokens=(usage.candidates_token_count or 0) if usage else 0,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    @_retry
    async def embed(self, text: str, kind: EmbedKind = "document") -> list[float]:
        # gemini-embedding-2 ignores task_type; the task goes into the text instead.
        if kind == "query":
            text = f"task: search result | query: {text}"
        result = await self._client.aio.models.embed_content(
            model=self._embed_model,
            contents=text,
            config=genai_types.EmbedContentConfig(
                output_dimensionality=settings.embedding_dimensions
            ),
        )
        return list(result.embeddings[0].values)


# ── OpenAI provider ───────────────────────────────────────────────────────────


class _OpenAIProvider:
    def __init__(self) -> None:
        if not _OPENAI_AVAILABLE:
            raise ImportError("openai is not installed.")
        self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        self._model_name = settings.openai_llm_model
        log.info("llm_provider_init", provider="openai", model=self._model_name)

    @_retry
    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        response = await self._client.chat.completions.create(
            model=self._model_name,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        choice = response.choices[0].message.content or ""
        usage = response.usage
        return LLMResponse(
            text=choice,
            model=self._model_name,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
            latency_ms=latency_ms,
        )

    @_retry
    async def embed(self, text: str, kind: EmbedKind = "document") -> list[float]:
        response = await self._client.embeddings.create(
            model=settings.openai_embedding_model,
            input=text,
            dimensions=settings.embedding_dimensions,
        )
        return response.data[0].embedding


# ── Mock provider (for tests) ─────────────────────────────────────────────────


class _MockProvider:
    """Deterministic mock used in unit tests — never makes network calls."""

    def __init__(self) -> None:
        log.info("llm_provider_init", provider="mock")

    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        # Return a stable mock answer keyed by a hash of the prompt
        h = hashlib.md5(prompt.encode()).hexdigest()[:8]
        return LLMResponse(
            text=f"[MOCK_RESPONSE:{h}] Facts-only placeholder answer.",
            model="mock",
            latency_ms=1,
        )

    async def embed(self, text: str, kind: EmbedKind = "document") -> list[float]:
        h = int(hashlib.md5(text.encode()).hexdigest(), 16)
        import math

        vec = [math.sin(h + i) for i in range(settings.embedding_dimensions)]
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec]


# ── Client factory ────────────────────────────────────────────────────────────


def _build_provider() -> _GeminiProvider | _OpenAIProvider | _MockProvider:
    if (
        settings.app_env == "development"
        and not settings.gemini_api_key
        and not settings.openai_api_key
    ):
        log.warning("llm_no_api_key", msg="No LLM API key found — using mock provider")
        return _MockProvider()
    if settings.gemini_api_key and _GEMINI_AVAILABLE:
        return _GeminiProvider()
    if settings.openai_api_key and _OPENAI_AVAILABLE:
        return _OpenAIProvider()
    if settings.is_production:
        raise RuntimeError("No usable LLM provider configured; refusing to serve mock answers")
    log.warning("llm_fallback_mock", msg="No configured provider available — using mock")
    return _MockProvider()


class LLMClient:
    """
    Thin façade over the active provider.  Import the singleton ``llm_client``
    rather than constructing this class directly.
    """

    def __init__(self) -> None:
        self._provider = _build_provider()

    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """Generate text from the LLM."""
        return await self._provider.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def embed(self, text: str, kind: EmbedKind = "document") -> list[float]:
        """Embed *text*; use ``kind="query"`` for search queries, "document" for corpus chunks."""
        return await self._provider.embed(text, kind=kind)

    def use_mock(self) -> None:
        """Switch to the mock provider — useful in tests."""
        self._provider = _MockProvider()


#: Module-level singleton — import and use this everywhere.
llm_client = LLMClient()
