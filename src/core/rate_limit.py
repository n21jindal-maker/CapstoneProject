"""
rate_limit.py — client-side budget for the chat model's rate limits (task 1.8).

The hosted `openai/gpt-oss-120b` allows, per account:

    30 requests/minute   8,000 tokens/minute   1,000 requests/day   200,000 tokens/day

The token limits bind first: 8K tokens/minute is only about 8 calls of ~1K tokens, and the 200K/day
budget is shared by *every* LLM call in the system (the architecture has about 6 per question).
So the limiter reserves tokens *before* a call, using a worst case (prompt estimate + the full
``max_tokens``), then replaces the reservation with the real usage once the call returns.

    reservation = await limiter.acquire(estimated_tokens)   # may sleep, may raise
    ... call the model ...
    reservation.settle(actual_total_tokens)

Behaviour when a limit would be exceeded:

* **per-minute** (requests or tokens): wait for the window to free, up to ``max_wait_seconds``;
  a longer wait raises ``LLMBudgetExceeded`` so the caller can degrade instead of hanging.
* **per-day**: raise ``LLMBudgetExceeded`` straight away (waiting is pointless).
* a single request larger than the whole per-minute token budget can never fit: raise at once.

Limits are applied at ``headroom`` (default 90%) of the real values, because token counts are
estimated before the call. Daily usage is persisted to a small JSON file so a restart cannot reset
the count and overspend the day's budget. One process owns the file; run a single instance.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from src.core.clock import Clock, system_clock
from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)

WINDOW_SECONDS = 60.0
DAILY_WARNING_FRACTION = 0.8

# Estimating tokens without the model's tokenizer: roughly 4 characters per token for English,
# so 3.2 over-counts a little, which is the safe direction for a budget.
_CHARS_PER_TOKEN = 3.2
_MESSAGE_OVERHEAD_TOKENS = 12


def estimate_tokens(*texts: str | None) -> int:
    """Conservative token estimate for the given texts plus per-message overhead."""
    total = 0
    for text in texts:
        if text:
            total += math.ceil(len(text) / _CHARS_PER_TOKEN) + _MESSAGE_OVERHEAD_TOKENS
    return total


class LLMBudgetExceeded(RuntimeError):  # noqa: N818
    """A rate limit would be exceeded and waiting is not an option.

    ``kind`` is one of ``rpm``, ``tpm``, ``rpd``, ``tpd``, ``request_too_large`` or
    ``server_429``; ``retry_after`` is the seconds until the budget frees (``None`` if unknown).
    """

    def __init__(self, kind: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after

    @property
    def daily(self) -> bool:
        return self.kind in ("rpd", "tpd")


@dataclass(frozen=True)
class Limits:
    rpm: int
    tpm: int
    rpd: int
    tpd: int
    headroom: float = 0.9
    max_wait_seconds: float = 10.0

    @classmethod
    def from_settings(cls) -> Limits:
        return cls(
            rpm=settings.llm_rpm,
            tpm=settings.llm_tpm,
            rpd=settings.llm_rpd,
            tpd=settings.llm_tpd,
            headroom=settings.llm_limit_headroom,
            max_wait_seconds=settings.llm_max_wait_seconds,
        )

    def effective(self, value: int) -> int:
        return max(1, int(value * self.headroom))


class Reservation:
    """Tokens set aside for one call. Settle with the real usage, or leave as the worst case."""

    def __init__(self, limiter: LLMRateLimiter, entry: list, estimate: int, day: date) -> None:
        self._limiter = limiter
        self._entry = entry  # [monotonic_time, tokens] — shared with the minute window
        self.estimate = estimate
        self._day = day
        self._settled = False

    def settle(self, actual_tokens: int) -> None:
        """Replace the worst-case reservation with what the call really used."""
        if self._settled:
            return
        self._settled = True
        self._limiter._adjust(self._entry, self._day, self.estimate, max(0, actual_tokens))


class LLMRateLimiter:
    def __init__(
        self,
        limits: Limits | None = None,
        *,
        usage_file: Path | str | None = None,
        clock: Clock = system_clock,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timezone: str | None = None,
    ) -> None:
        self.limits = limits or Limits.from_settings()
        self._file = Path(usage_file) if usage_file else Path(settings.llm_usage_file)
        self._clock = clock
        self._mono = monotonic
        self._sleep = sleep
        self._tz = ZoneInfo(timezone or settings.llm_daily_reset_timezone)
        self._lock = asyncio.Lock()
        self._window: deque[list] = deque()  # [monotonic_time, tokens]
        self._blocked_until = 0.0
        self._day: date = self._today()
        self._requests = 0
        self._tokens = 0
        self._warned = False
        self._load()

    # ── Daily ledger (persisted) ───────────────────────────────────────────────

    def _today(self) -> date:
        return self._clock.now().astimezone(self._tz).date()

    def _load(self) -> None:
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            if date.fromisoformat(data["date"]) == self._day:
                self._requests = int(data["requests"])
                self._tokens = int(data["tokens"])
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, OSError) as exc:
            log.warning("llm_usage_file_unreadable", path=str(self._file), error=str(exc))

    def _save(self) -> None:
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._file.with_suffix(self._file.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "date": self._day.isoformat(),
                        "requests": self._requests,
                        "tokens": self._tokens,
                    }
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self._file)  # atomic: a crash never leaves half a file
        except OSError as exc:
            log.warning("llm_usage_file_unwritable", path=str(self._file), error=str(exc))

    def _roll_day(self) -> None:
        today = self._today()
        if today != self._day:
            self._day, self._requests, self._tokens, self._warned = today, 0, 0, False
            self._save()

    @property
    def usage_today(self) -> dict[str, int]:
        self._roll_day()
        return {"requests": self._requests, "tokens": self._tokens}

    # ── Acquire / settle ───────────────────────────────────────────────────────

    def _prune(self, now: float) -> None:
        while self._window and now - self._window[0][0] >= WINDOW_SECONDS:
            self._window.popleft()

    def _wait_needed(self, now: float, tokens: int) -> tuple[float, str]:
        """Seconds until a request of *tokens* fits the minute window, and which limit binds."""
        lim = self.limits
        wait, kind = max(0.0, self._blocked_until - now), "server_429"
        entries = list(self._window)
        used_tokens = sum(e[1] for e in entries)
        freed_tok = 0
        for freed_req, e in enumerate(entries):  # free the oldest entries one by one
            fits_req = len(entries) - freed_req + 1 <= lim.effective(lim.rpm)
            fits_tok = used_tokens - freed_tok + tokens <= lim.effective(lim.tpm)
            if fits_req and fits_tok:
                break
            freed_tok += e[1]
            needed = e[0] + WINDOW_SECONDS - now
            if needed > wait:
                wait, kind = needed, ("rpm" if not fits_req else "tpm")
        return wait, kind

    async def acquire(self, estimated_tokens: int) -> Reservation:
        lim = self.limits
        async with self._lock:  # FIFO: later callers queue behind a waiting one
            while True:
                self._roll_day()
                if self._requests + 1 > lim.effective(lim.rpd):
                    raise LLMBudgetExceeded("rpd", "daily request budget used up")
                if self._tokens + estimated_tokens > lim.effective(lim.tpd):
                    raise LLMBudgetExceeded("tpd", "daily token budget used up")
                if estimated_tokens > lim.effective(lim.tpm):
                    raise LLMBudgetExceeded(
                        "request_too_large",
                        f"{estimated_tokens} tokens can never fit the per-minute budget",
                    )
                now = self._mono()
                self._prune(now)
                wait, kind = self._wait_needed(now, estimated_tokens)
                if wait <= 0:
                    break
                if wait > lim.max_wait_seconds:
                    raise LLMBudgetExceeded(
                        kind, f"{kind} budget full for {wait:.0f}s", retry_after=wait
                    )
                log.info("llm_rate_wait", kind=kind, seconds=round(wait, 2))
                await self._sleep(wait)

            entry = [self._mono(), estimated_tokens]
            self._window.append(entry)
            self._requests += 1
            self._tokens += estimated_tokens
            self._save()
            self._warn_if_close()
            return Reservation(self, entry, estimated_tokens, self._day)

    def _adjust(self, entry: list, day: date, estimate: int, actual: int) -> None:
        entry[1] = actual
        if day == self._day:
            self._tokens = max(0, self._tokens + actual - estimate)
            self._save()

    def penalize(self, seconds: float) -> None:
        """The server said 429: hold every caller back for *seconds*, whatever our books say."""
        self._blocked_until = max(self._blocked_until, self._mono() + max(0.0, seconds))
        log.warning("llm_server_rate_limited", retry_after=round(seconds, 1))

    def _warn_if_close(self) -> None:
        lim = self.limits
        if self._warned:
            return
        if self._tokens >= DAILY_WARNING_FRACTION * lim.effective(
            lim.tpd
        ) or self._requests >= DAILY_WARNING_FRACTION * lim.effective(lim.rpd):
            self._warned = True
            log.warning(
                "llm_daily_budget_warning",
                requests=self._requests,
                tokens=self._tokens,
                tpd=lim.tpd,
                rpd=lim.rpd,
            )


_limiter: LLMRateLimiter | None = None


def get_limiter() -> LLMRateLimiter:
    """Process-wide limiter shared by every caller of the chat model."""
    global _limiter
    if _limiter is None:
        _limiter = LLMRateLimiter()
    return _limiter


def set_limiter(limiter: LLMRateLimiter | None) -> None:
    """Swap the process-wide limiter (tests); ``None`` rebuilds it from settings."""
    global _limiter
    _limiter = limiter
