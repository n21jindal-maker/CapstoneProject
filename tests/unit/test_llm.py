"""
test_llm.py — Unit tests for the LLM client wrapper.

Uses the mock provider so no network calls are made.
"""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
class TestLLMClient:
    async def test_mock_generate_returns_text(self, mock_llm) -> None:
        response = await mock_llm.generate("What is exit load?")
        assert isinstance(response.text, str)
        assert len(response.text) > 0

    async def test_mock_generate_is_deterministic(self, mock_llm) -> None:
        r1 = await mock_llm.generate("test prompt")
        r2 = await mock_llm.generate("test prompt")
        assert r1.text == r2.text

    async def test_mock_embed_returns_vector(self, mock_llm) -> None:
        vec = await mock_llm.embed("expense ratio")
        assert isinstance(vec, list)
        assert len(vec) == 768
        assert all(isinstance(x, float) for x in vec)

    async def test_mock_embed_is_normalized(self, mock_llm) -> None:
        import math

        vec = await mock_llm.embed("some text")
        norm = math.sqrt(sum(x * x for x in vec))
        assert abs(norm - 1.0) < 1e-6

    async def test_different_prompts_differ(self, mock_llm) -> None:
        r1 = await mock_llm.generate("prompt A")
        r2 = await mock_llm.generate("prompt B")
        # Different inputs → different mock hashes → different outputs
        assert r1.text != r2.text

    async def test_with_system_prompt(self, mock_llm) -> None:
        response = await mock_llm.generate(
            "What is the exit load?",
            system_prompt="You are a facts-only assistant.",
        )
        assert response.text

    async def test_llm_response_has_model_field(self, mock_llm) -> None:
        response = await mock_llm.generate("test")
        assert response.model == "mock"
        assert response.latency_ms >= 0
