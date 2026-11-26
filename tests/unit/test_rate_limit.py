"""Chat-model rate limiter (task 1.8): 30 RPM, 8K TPM, 1K RPD, 200K TPD."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.core import llm
from src.core.clock import FrozenClock
from src.core.config import settings
from src.core.rate_limit import (
    Limits,
    LLMBudgetExceeded,
    LLMRateLimiter,
    estimate_tokens,
    set_limiter,
)

START = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)


class FakeTime:
    """One clock for the wall date, the monotonic timer and sleep."""

    def __init__(self) -> None:
        self.wall = FrozenClock(START)
        self.t = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds
        self.wall.advance(timedelta(seconds=seconds))

    def advance(self, seconds: float) -> None:
        self.t += seconds
        self.wall.advance(timedelta(seconds=seconds))


def make(tmp_path, ft=None, **limits) -> tuple[LLMRateLimiter, FakeTime]:
    ft = ft or FakeTime()
    base = {
        "rpm": 30,
        "tpm": 8000,
        "rpd": 1000,
        "tpd": 200_000,
        "headroom": 1.0,
        "max_wait_seconds": 10,
    }
    lim = LLMRateLimiter(
        Limits(**{**base, **limits}),
        usage_file=tmp_path / "usage.json",
        clock=ft.wall,
        monotonic=ft.monotonic,
        sleep=ft.sleep,
    )
    return lim, ft


class TestEstimate:
    def test_estimate_overcounts_a_little(self):
        text = "x" * 320
        assert estimate_tokens(text) >= 100  # 320 chars is about 80 real tokens

    def test_none_and_empty_cost_nothing(self):
        assert estimate_tokens(None, "") == 0


class TestPerMinute:
    async def test_wait_longer_than_the_cap_is_refused_not_slept(self, tmp_path):
        lim, ft = make(tmp_path, rpm=3, max_wait_seconds=10)
        for _ in range(3):
            await lim.acquire(10)
        with pytest.raises(LLMBudgetExceeded) as err:
            await lim.acquire(10)
        assert err.value.kind == "rpm" and err.value.retry_after == pytest.approx(60.0)
        assert not err.value.daily and ft.slept == []

    async def test_short_wait_is_slept(self, tmp_path):
        lim, ft = make(tmp_path, rpm=2, max_wait_seconds=30)
        await lim.acquire(10)
        ft.advance(45)
        await lim.acquire(10)
        await lim.acquire(10)  # window full: oldest frees in 15 s
        assert ft.slept == [pytest.approx(15.0)]

    async def test_tokens_per_minute_wait_until_enough_frees(self, tmp_path):
        lim, ft = make(tmp_path, tpm=1000, max_wait_seconds=60)
        await lim.acquire(600)
        ft.advance(20)
        await lim.acquire(300)
        await lim.acquire(500)  # needs the 600 to leave: 40 s after the first call
        assert ft.slept == [pytest.approx(40.0)]

    async def test_tpm_refusal_names_the_binding_limit(self, tmp_path):
        lim, _ = make(tmp_path, tpm=1000, max_wait_seconds=5)
        await lim.acquire(900)
        with pytest.raises(LLMBudgetExceeded) as err:
            await lim.acquire(200)
        assert err.value.kind == "tpm"

    async def test_window_slides_after_60_seconds(self, tmp_path):
        lim, ft = make(tmp_path, rpm=1)
        await lim.acquire(10)
        ft.advance(60)
        await lim.acquire(10)  # no wait needed
        assert ft.slept == []

    async def test_one_request_bigger_than_the_minute_budget_can_never_fit(self, tmp_path):
        lim, _ = make(tmp_path, tpm=1000)
        with pytest.raises(LLMBudgetExceeded) as err:
            await lim.acquire(1001)
        assert err.value.kind == "request_too_large"


class TestDaily:
    async def test_daily_request_budget_refuses_immediately(self, tmp_path):
        lim, ft = make(tmp_path, rpd=2)
        await lim.acquire(10)
        ft.advance(61)
        await lim.acquire(10)
        ft.advance(61)
        with pytest.raises(LLMBudgetExceeded) as err:
            await lim.acquire(10)
        assert err.value.kind == "rpd" and err.value.daily and ft.slept == []

    async def test_daily_token_budget_refuses_immediately(self, tmp_path):
        lim, ft = make(tmp_path, tpd=1000)
        await lim.acquire(700)
        ft.advance(61)
        with pytest.raises(LLMBudgetExceeded) as err:
            await lim.acquire(400)
        assert err.value.kind == "tpd" and err.value.daily

    async def test_budget_resets_at_the_next_day(self, tmp_path):
        lim, ft = make(tmp_path, rpd=1)
        await lim.acquire(10)
        with pytest.raises(LLMBudgetExceeded):
            await lim.acquire(10)
        ft.advance(24 * 3600)
        await lim.acquire(10)
        assert lim.usage_today == {"requests": 1, "tokens": 10}

    async def test_usage_survives_a_restart(self, tmp_path):
        lim, ft = make(tmp_path, rpd=3)
        await lim.acquire(100)
        await lim.acquire(100)
        restarted, _ = make(tmp_path, ft=ft, rpd=3)  # new process, same file
        assert restarted.usage_today == {"requests": 2, "tokens": 200}
        await restarted.acquire(100)
        with pytest.raises(LLMBudgetExceeded):
            await restarted.acquire(100)

    async def test_yesterdays_file_is_ignored(self, tmp_path):
        (tmp_path / "usage.json").write_text(
            json.dumps({"date": "2026-11-24", "requests": 999, "tokens": 199_999})
        )
        lim, _ = make(tmp_path)
        assert lim.usage_today == {"requests": 0, "tokens": 0}

    async def test_corrupt_usage_file_starts_fresh_without_crashing(self, tmp_path):
        (tmp_path / "usage.json").write_text("{not json")
        lim, _ = make(tmp_path)
        await lim.acquire(10)
        assert lim.usage_today["requests"] == 1


class TestHeadroomAndSettle:
    async def test_headroom_leaves_a_margin(self, tmp_path):
        lim, ft = make(tmp_path, rpm=10, headroom=0.5, max_wait_seconds=0)
        for _ in range(5):
            await lim.acquire(1)
        with pytest.raises(LLMBudgetExceeded):
            await lim.acquire(1)  # the 6th is over 50% of 10

    async def test_settle_replaces_the_worst_case_with_real_usage(self, tmp_path):
        lim, _ = make(tmp_path, tpm=1000)
        r = await lim.acquire(900)  # worst case
        r.settle(300)  # the call really used 300
        assert lim.usage_today["tokens"] == 300
        await lim.acquire(600)  # fits now: 300 + 600 <= 1000

    async def test_settle_is_idempotent(self, tmp_path):
        lim, _ = make(tmp_path)
        r = await lim.acquire(500)
        r.settle(100)
        r.settle(9999)
        assert lim.usage_today["tokens"] == 100

    async def test_unsettled_reservation_stays_at_the_worst_case(self, tmp_path):
        lim, _ = make(tmp_path)
        await lim.acquire(500)  # a failed call is never settled
        assert lim.usage_today["tokens"] == 500


class TestServerRateLimit:
    async def test_server_429_holds_everyone_back(self, tmp_path):
        lim, ft = make(tmp_path, max_wait_seconds=30)
        lim.penalize(8)
        await lim.acquire(10)
        assert ft.slept == [pytest.approx(8.0)]

    async def test_long_server_429_is_refused(self, tmp_path):
        lim, _ = make(tmp_path, max_wait_seconds=10)
        lim.penalize(45)
        with pytest.raises(LLMBudgetExceeded) as err:
            await lim.acquire(10)
        assert err.value.kind == "server_429"


class TestConcurrency:
    async def test_parallel_callers_never_exceed_the_minute_budget(self, tmp_path):
        lim, ft = make(tmp_path, rpm=5, max_wait_seconds=100)
        await asyncio.gather(*(lim.acquire(10) for _ in range(12)))
        # 12 calls through a 5/minute window: they had to span at least two full minutes
        assert sum(ft.slept) >= 120 - 1e-6
        assert lim.usage_today["requests"] == 12


class _FakeCompletions:
    def __init__(self, behaviour):
        self.calls: list[dict] = []
        self._behaviour = behaviour

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._behaviour(len(self.calls))


def _ok(usage=(120, 30), text="answer"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1]),
    )


class _RateLimited(Exception):
    status_code = 429

    def __init__(self, retry_after="7"):
        super().__init__("429")
        self.response = SimpleNamespace(headers={"retry-after": retry_after})


@pytest.fixture
def provider(tmp_path, monkeypatch):
    lim, ft = make(tmp_path, max_wait_seconds=30)
    set_limiter(lim)
    monkeypatch.setattr(settings, "openai_api_key", "k")
    monkeypatch.setattr(settings, "llm_reasoning_effort", "low")
    monkeypatch.setattr(
        llm,
        "AsyncOpenAI",
        lambda **kw: SimpleNamespace(kw=kw, chat=SimpleNamespace(completions=None)),
    )
    p = llm._OpenAIProvider()
    yield p, lim, ft
    set_limiter(None)


async def test_provider_counts_real_usage_and_sends_gpt_oss_parameters(provider):
    p, lim, _ = provider
    comps = _FakeCompletions(lambda n: _ok((120, 30)))
    p._client.chat.completions = comps
    resp = await p.generate("hello", system_prompt="be brief", max_tokens=400)
    sent = comps.calls[0]
    assert sent["model"] == settings.openai_llm_model == "openai/gpt-oss-120b"
    assert sent["max_completion_tokens"] == 400 and "max_tokens" not in sent
    assert sent["extra_body"] == {"reasoning_effort": "low"}
    assert (resp.text, resp.finish_reason) == ("answer", "stop")
    assert lim.usage_today == {"requests": 1, "tokens": 150}  # settled to the real 120 + 30


async def test_provider_points_at_the_configured_base_url(monkeypatch):
    seen = {}
    monkeypatch.setattr(settings, "openai_api_key", "k")
    monkeypatch.setattr(llm, "AsyncOpenAI", lambda **kw: seen.update(kw) or SimpleNamespace())
    llm._OpenAIProvider()
    assert seen["base_url"] == "https://api.groq.com/openai/v1" and seen["max_retries"] == 0


async def test_every_retry_attempt_is_counted_and_a_429_pauses_the_limiter(provider):
    p, lim, ft = provider

    def behaviour(n):
        if n == 1:
            raise _RateLimited("7")
        return _ok()

    comps = _FakeCompletions(behaviour)
    p._client.chat.completions = comps

    # The tenacity wait is real time; call the undecorated method twice instead, as the retry would.
    with pytest.raises(_RateLimited):
        await p.generate.__wrapped__(p, "q", max_tokens=100)
    assert lim.usage_today["requests"] == 1
    await p.generate.__wrapped__(p, "q", max_tokens=100)  # second attempt waits out the 7 s hold
    assert ft.slept and ft.slept[0] == pytest.approx(7.0)
    assert lim.usage_today["requests"] == 2


async def test_budget_exhaustion_surfaces_from_the_client(tmp_path, monkeypatch):
    lim, _ = make(tmp_path, tpd=10)  # a 10-token day: nothing fits
    set_limiter(lim)
    try:
        monkeypatch.setattr(settings, "openai_api_key", "k")
        monkeypatch.setattr(llm, "AsyncOpenAI", lambda **kw: SimpleNamespace())
        client = llm.LLMClient.__new__(llm.LLMClient)
        client._provider = llm._OpenAIProvider()
        with pytest.raises(LLMBudgetExceeded) as err:
            await client.generate("x" * 50, max_tokens=400)
        assert err.value.kind == "tpd"
    finally:
        set_limiter(None)


async def test_a_server_429_after_the_retries_becomes_a_budget_error(provider):
    p, _, _ = provider
    p._client.chat.completions = _FakeCompletions(
        lambda n: (_ for _ in ()).throw(_RateLimited("3"))
    )
    client = llm.LLMClient.__new__(llm.LLMClient)
    client._provider = SimpleNamespace(generate=p.generate.__wrapped__.__get__(p))
    with pytest.raises(LLMBudgetExceeded) as err:
        await client.generate("q", max_tokens=100)
    assert err.value.kind == "server_429" and err.value.retry_after == 3.0
