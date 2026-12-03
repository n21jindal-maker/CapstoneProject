"""
llm.py — LLM client wrapper with retry and rate-limit handling.

Chat generation only. Supports Gemini (default) with an OpenAI fallback.  The active provider is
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


Embeddings are not here: they run locally through ``src.core.embedder``.
"""

from __future__ import annotations

import hashlib
import time

from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from src.core.config import settings
from src.core.logging import get_logger
from src.core.rate_limit import (
    LLMBudgetExceeded,
    estimate_tokens,
    get_limiter,
)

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
        finish_reason: str | None = None,
    ) -> None:
        self.finish_reason = finish_reason  # "length" = cut off (a reasoning model can run out)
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


def _retry_after_seconds(exc: BaseException) -> float | None:
    """Seconds the server asked us to wait (HTTP 429), or None if this is not a rate-limit error."""
    if getattr(exc, "status_code", None) != 429:
        return None
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return float(headers.get("retry-after", 10))
    except (TypeError, ValueError):
        return 10.0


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
    name = "gemini"

    def __init__(self, model: str | None = None) -> None:
        if not _GEMINI_AVAILABLE:
            raise ImportError("google-genai is not installed.")
        self._client = genai.Client(api_key=settings.gemini_api_key)
        self._model_name = model or settings.llm_model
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


# ── OpenAI provider ───────────────────────────────────────────────────────────


class _OpenAIProvider:
    """OpenAI-compatible chat endpoint (openai/gpt-oss-120b on Groq by default), rate-limited."""

    name = "openai"

    def __init__(self) -> None:
        if not _OPENAI_AVAILABLE:
            raise ImportError("openai is not installed.")
        self._client = AsyncOpenAI(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url or None,
            max_retries=0,  # retries are ours (tenacity), so each attempt is counted by the limiter
        )
        self._model_name = settings.openai_llm_model
        log.info(
            "llm_provider_init",
            provider="openai",
            model=self._model_name,
            base_url=settings.openai_base_url or "default",
        )

    @_retry
    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        # Reserve the worst case (prompt estimate + the full completion allowance) before the call.
        # Inside the retried function, so every attempt is counted against the limits.
        limiter = get_limiter()
        estimate = estimate_tokens(system_prompt, prompt) + max_tokens
        reservation = await limiter.acquire(estimate)

        kwargs: dict = {}
        if settings.llm_reasoning_effort:
            kwargs["extra_body"] = {"reasoning_effort": settings.llm_reasoning_effort}
        t0 = time.perf_counter()
        try:
            response = await self._client.chat.completions.create(
                model=self._model_name,
                messages=messages,
                temperature=temperature,
                max_completion_tokens=max_tokens,
                **kwargs,
            )
        except Exception as exc:
            retry_after = _retry_after_seconds(exc)
            if retry_after is not None:  # the server says we are over its limit
                limiter.penalize(retry_after)
            raise  # reservation stays at the worst case: a failed call may still have counted
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = response.usage
        reservation.settle((usage.prompt_tokens + usage.completion_tokens) if usage else estimate)
        choice = response.choices[0]
        return LLMResponse(
            text=choice.message.content or "",
            model=self._model_name,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
            latency_ms=latency_ms,
            finish_reason=getattr(choice, "finish_reason", None),
        )


# ── Mock provider (for tests) ─────────────────────────────────────────────────


class _MockProvider:
    """Deterministic mock used in unit tests — never makes network calls."""

    name = "mock"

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


# ── Client factory ────────────────────────────────────────────────────────────


def _build_provider(
    provider: str | None = None, model: str | None = None
) -> _GeminiProvider | _OpenAIProvider | _MockProvider:
    """The provider for the app, or for one task: ``provider`` overrides ``LLM_PROVIDER``."""
    choice = provider or settings.llm_provider
    if provider:  # an explicit choice for one task never falls back to another vendor or the mock
        if provider == "gemini":
            if not (settings.gemini_api_key and _GEMINI_AVAILABLE):
                raise RuntimeError("provider 'gemini' needs GEMINI_API_KEY and google-genai")
            return _GeminiProvider(model)
        if not (settings.openai_api_key and _OPENAI_AVAILABLE):
            raise RuntimeError("provider 'openai' needs OPENAI_API_KEY and the openai package")
        return _OpenAIProvider()
    if choice == "openai":
        if not (settings.openai_api_key and _OPENAI_AVAILABLE):
            raise RuntimeError("LLM_PROVIDER=openai needs OPENAI_API_KEY and the openai package")
        return _OpenAIProvider()
    if choice == "gemini":
        if not (settings.gemini_api_key and _GEMINI_AVAILABLE):
            raise RuntimeError("LLM_PROVIDER=gemini needs GEMINI_API_KEY and google-genai")
        return _GeminiProvider()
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

    def __init__(self, provider: str | None = None, model: str | None = None) -> None:
        self._provider = _build_provider(provider, model)

    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """
        Generate text from the LLM.

        Raises ``LLMBudgetExceeded`` when a rate limit blocks the call: ours (see
        ``src/core/rate_limit.py``) or the server's 429 after the retries.
        """
        try:
            return await self._provider.generate(
                prompt=prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        except LLMBudgetExceeded:
            raise
        except Exception as exc:
            retry_after = _retry_after_seconds(exc)
            if retry_after is not None:
                raise LLMBudgetExceeded(
                    "server_429", "the provider kept answering 429", retry_after
                ) from exc
            raise

    @property
    def provider_name(self) -> str:
        """``gemini``, ``openai`` or ``mock``: callers use it to skip the model when it is a mock."""
        return getattr(self._provider, "name", "mock")

    def use_mock(self) -> None:
        """Switch to the mock provider — useful in tests."""
        self._provider = _MockProvider()


#: Module-level singleton — import and use this everywhere.
llm_client = LLMClient()

_task_clients: dict[str, LLMClient] = {}


def llm_client_for(task: str) -> LLMClient:
    """
    The chat client for one task. ``pulse`` (task 2.7) can use its own provider through
    ``PULSE_LLM_PROVIDER`` (and ``PULSE_LLM_MODEL`` for Gemini), for example to give the weekly pulse
    its own rate-limit budget; with it unset, every task shares ``llm_client``.
    """
    provider = {"pulse": settings.pulse_llm_provider}.get(task, "")
    if not provider:
        return llm_client
    if task not in _task_clients:
        _task_clients[task] = LLMClient(provider, settings.pulse_llm_model or None)
    return _task_clients[task]
