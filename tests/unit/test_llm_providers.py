"""Gemini provider wiring and retry rules, tested with a fake client (no network)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from google.genai import errors as genai_errors

from src.core import llm
from src.core.config import settings


class _FakeModels:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def generate_content(self, **kwargs):
        self.calls.append(("generate", kwargs))
        return SimpleNamespace(
            text="answer",
            usage_metadata=SimpleNamespace(prompt_token_count=7, candidates_token_count=3),
        )

    async def embed_content(self, **kwargs):
        self.calls.append(("embed", kwargs))
        return SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1, 0.2])])


@pytest.fixture
def gemini(monkeypatch):
    models = _FakeModels()
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=models))
    monkeypatch.setattr(llm.genai, "Client", lambda api_key: fake_client)
    return llm._GeminiProvider(), models


async def test_generate_passes_model_and_system_prompt(gemini):
    provider, models = gemini
    resp = await provider.generate("q", system_prompt="facts only", temperature=0.0)
    kind, kwargs = models.calls[0]
    assert kind == "generate"
    assert kwargs["model"] == settings.llm_model
    assert kwargs["config"].system_instruction == "facts only"
    assert (resp.text, resp.prompt_tokens, resp.completion_tokens) == ("answer", 7, 3)


async def test_query_embedding_carries_task_prefix_and_dimension(gemini):
    provider, models = gemini
    await provider.embed("exit load", kind="query")
    _, kwargs = models.calls[0]
    assert kwargs["contents"].startswith("task: search result | query: ")
    assert kwargs["config"].output_dimensionality == settings.embedding_dimensions


async def test_document_embedding_is_unprefixed(gemini):
    provider, models = gemini
    vec = await provider.embed("Exit load: 1%")
    _, kwargs = models.calls[0]
    assert kwargs["contents"] == "Exit load: 1%"
    assert vec == [0.1, 0.2]


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (genai_errors.ClientError(429, {"error": {"message": "rate"}}), True),
        (genai_errors.ServerError(503, {"error": {"message": "down"}}), True),
        (genai_errors.ClientError(400, {"error": {"message": "bad"}}), False),
        (TimeoutError(), True),
        (ValueError(), False),
    ],
)
def test_retry_only_transient_errors(exc, expected):
    assert llm._is_retryable(exc) is expected


def test_production_without_provider_refuses_mock(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "openai_api_key", "")
    with pytest.raises(RuntimeError):
        llm._build_provider()
