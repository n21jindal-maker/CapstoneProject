"""
fetcher.py — Polite page fetcher for the ingestion pipeline (plan task 1.1).

Downloads each registered source page and returns either a ``FetchedPage`` or a
``FetchFailure``. It never raises for a per-source problem, so one failing page
cannot stop the other schemes from ingesting (edge case 1.1). Every failure
carries the log code ``ingestion_fetch_failed`` and a ``FetchFailureReason``;
a page that downloads fine but parses to nothing is the parser's
``ingestion_parse_empty``, a separate code (arch §6.1, edge cases 1.6, C.4).

Politeness (arch §6.1): a fixed User-Agent, at most one request per
``min_interval`` seconds across all hosts (robots.txt, retries and redirect hops
included), robots.txt honoured per RFC 9309 (see robots.py), per-request
timeouts, a body-size cap.

Redirects are followed by hand so that every hop is rate limited, checked
against robots.txt, and kept on the scheme's registered domain.

Usage
-----
    from src.ingestion.fetcher import PageFetcher

    async with PageFetcher() as fetcher:
        results = await fetcher.fetch_all(source_registry.active_sources())
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import TracebackType
from urllib.parse import urljoin, urlsplit

import httpx

from src.core.clock import Clock, system_clock
from src.core.config import settings
from src.core.logging import get_logger
from src.core.registry import SchemeSource
from src.ingestion.robots import MAX_ROBOTS_BYTES, RobotsRules

log = get_logger(__name__)

FETCH_FAILED_CODE = "ingestion_fetch_failed"

_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5


class FetchFailureReason(StrEnum):
    HTTP_ERROR = "http_error"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    NON_HTML = "non_html"
    REDIRECT_LOOP = "redirect_loop"
    OFF_DOMAIN_REDIRECT = "off_domain_redirect"
    EMPTY_BODY = "empty_body"
    TOO_LARGE = "too_large"
    ROBOTS_DISALLOWED = "robots_disallowed"
    ROBOTS_UNREACHABLE = "robots_unreachable"


@dataclass(frozen=True)
class FetchedPage:
    scheme_id: str
    source_url: str
    final_url: str
    status_code: int
    content_type: str
    html: str
    fetched_at: datetime


@dataclass(frozen=True)
class FetchFailure:
    scheme_id: str
    source_url: str
    reason: FetchFailureReason
    detail: str
    attempted_at: datetime
    status_code: int | None = None
    final_url: str | None = None

    @property
    def code(self) -> str:
        return FETCH_FAILED_CODE


FetchResult = FetchedPage | FetchFailure


# ── Internals ──────────────────────────────────────────────────────────────────


class _Failure(Exception):
    def __init__(
        self,
        reason: FetchFailureReason,
        detail: str,
        *,
        transient: bool = False,
        status_code: int | None = None,
        final_url: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.transient = transient
        self.status_code = status_code
        self.final_url = final_url


@dataclass(frozen=True)
class _Raw:
    url: str
    status_code: int
    content_type: str
    location: str | None
    text: str


def _host_allowed(url: str, domain: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    domain = domain.lower()
    return host == domain or host.endswith("." + domain)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _is_transient_status(status: int) -> bool:
    return status == 429 or status >= 500


# ── Fetcher ────────────────────────────────────────────────────────────────────


class PageFetcher:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Clock = system_clock,
        user_agent: str | None = None,
        timeout: float | None = None,
        min_interval: float | None = None,
        max_attempts: int | None = None,
        max_bytes: int | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.user_agent = user_agent or settings.fetch_user_agent
        self._timeout = timeout if timeout is not None else settings.fetch_timeout_seconds
        self._min_interval = (
            min_interval if min_interval is not None else settings.fetch_min_interval_seconds
        )
        self._max_attempts = max_attempts or settings.fetch_max_attempts
        self._max_bytes = max_bytes or settings.fetch_max_bytes
        self._clock = clock
        self._sleep = sleep
        self._monotonic = monotonic
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        self._throttle_lock = asyncio.Lock()
        self._last_request: float | None = None
        # None = robots.txt unreachable this run (RFC 9309 §2.3.1.4: disallow all).
        self._robots: dict[str, RobotsRules | None] = {}

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def __aenter__(self) -> PageFetcher:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @property
    def closed(self) -> bool:
        return self._client.is_closed

    # ── Public API ─────────────────────────────────────────────────────────────

    async def fetch_all(self, sources: Iterable[SchemeSource]) -> list[FetchResult]:
        """Fetch sources one at a time, in order. Never raises for a single source."""
        return [await self.fetch(source) for source in sources]

    async def fetch(self, source: SchemeSource) -> FetchResult:
        attempted_at = self._clock.now()
        try:
            raw = await self._fetch_with_retries(source)
        except _Failure as f:
            failure = FetchFailure(
                scheme_id=source.scheme_id,
                source_url=source.source_url,
                reason=f.reason,
                detail=f.detail,
                attempted_at=attempted_at,
                status_code=f.status_code,
                final_url=f.final_url,
            )
            log.warning(
                FETCH_FAILED_CODE,
                category="ingestion",
                scheme_id=source.scheme_id,
                url=source.source_url,
                reason=f.reason.value,
                status_code=f.status_code,
                detail=f.detail,
            )
            return failure

        log.info(
            "ingestion_fetch_ok",
            category="ingestion",
            scheme_id=source.scheme_id,
            url=source.source_url,
            final_url=raw.url,
            status_code=raw.status_code,
            chars=len(raw.text),
        )
        return FetchedPage(
            scheme_id=source.scheme_id,
            source_url=source.source_url,
            final_url=raw.url,
            status_code=raw.status_code,
            content_type=raw.content_type,
            html=raw.text,
            fetched_at=attempted_at,
        )

    # ── Page fetch ─────────────────────────────────────────────────────────────

    async def _fetch_with_retries(self, source: SchemeSource) -> _Raw:
        for attempt in range(1, self._max_attempts + 1):
            try:
                return await self._fetch_page(source)
            except _Failure as f:
                if not f.transient or attempt == self._max_attempts:
                    raise
                log.info(
                    "ingestion_fetch_retry",
                    category="ingestion",
                    scheme_id=source.scheme_id,
                    attempt=attempt,
                    reason=f.reason.value,
                    status_code=f.status_code,
                )
        raise AssertionError("unreachable")  # pragma: no cover

    async def _fetch_page(self, source: SchemeSource) -> _Raw:
        async def check_hop(url: str) -> None:
            if not _host_allowed(url, source.domain):
                raise _Failure(
                    FetchFailureReason.OFF_DOMAIN_REDIRECT,
                    f"redirected off {source.domain} to {url}",
                    final_url=url,
                )
            await self._check_robots(url)

        raw = await self._get_following(source.source_url, check_hop)

        if not 200 <= raw.status_code < 300:
            raise _Failure(
                FetchFailureReason.HTTP_ERROR,
                f"HTTP {raw.status_code} from {raw.url}",
                transient=_is_transient_status(raw.status_code),
                status_code=raw.status_code,
                final_url=raw.url,
            )
        media_type = raw.content_type.split(";")[0].strip().lower()
        if media_type not in _HTML_CONTENT_TYPES:
            raise _Failure(
                FetchFailureReason.NON_HTML,
                f"expected HTML, got {media_type or 'no content-type'}",
                status_code=raw.status_code,
                final_url=raw.url,
            )
        if not raw.text.strip():
            raise _Failure(
                FetchFailureReason.EMPTY_BODY,
                "response body is empty",
                status_code=raw.status_code,
                final_url=raw.url,
            )
        return raw

    # ── robots.txt ─────────────────────────────────────────────────────────────

    async def _check_robots(self, url: str) -> None:
        origin = _origin(url)
        if origin not in self._robots:
            self._robots[origin] = await self._load_robots(origin)
        rules = self._robots[origin]

        if rules is None:
            raise _Failure(
                FetchFailureReason.ROBOTS_UNREACHABLE,
                f"{origin}/robots.txt is unreachable; RFC 9309 requires assuming complete disallow",
                final_url=url,
            )
        if not rules.is_allowed(self.user_agent, url):
            raise _Failure(
                FetchFailureReason.ROBOTS_DISALLOWED,
                f"robots.txt disallows {url}",
                final_url=url,
            )

    async def _load_robots(self, origin: str) -> RobotsRules | None:
        """
        Fetch outcomes per RFC 9309 §2.3.1:
          - 2xx → parse the rules (first 500 KiB).
          - redirects → followed, across hosts too; more than five, or a loop,
            counts as "unavailable" (§2.3.1.2).
          - 4xx, including 401/403 → "unavailable": no restrictions (§2.3.1.3).
          - 5xx or network failure → "unreachable": complete disallow (§2.3.1.4).
            Retried first. 429 is handled as unreachable too: the RFC lets a
            crawler access everything after a 4xx, but carrying on after being
            told to slow down would not be polite.
        Returns None for unreachable.
        """
        url = f"{origin}/robots.txt"
        for attempt in range(1, self._max_attempts + 1):
            try:
                raw = await self._get_following(
                    url, None, max_bytes=MAX_ROBOTS_BYTES, truncate=True
                )
            except _Failure as f:
                if f.reason is FetchFailureReason.REDIRECT_LOOP:
                    return self._robots_unavailable(origin, f.detail)
                if f.transient and attempt < self._max_attempts:
                    continue
                return self._robots_unreachable(origin, f"{f.reason.value}: {f.detail}")

            status = raw.status_code
            if 200 <= status < 300:
                return RobotsRules.parse(raw.text)
            if _is_transient_status(status):
                if attempt < self._max_attempts:
                    continue
                return self._robots_unreachable(origin, f"HTTP {status}")
            return self._robots_unavailable(origin, f"HTTP {status}")
        raise AssertionError("unreachable")  # pragma: no cover

    def _robots_unavailable(self, origin: str, why: str) -> RobotsRules:
        log.info("ingestion_robots_unavailable", category="ingestion", origin=origin, detail=why)
        return RobotsRules.allow_all()

    def _robots_unreachable(self, origin: str, why: str) -> None:
        log.warning("ingestion_robots_unreachable", category="ingestion", origin=origin, detail=why)
        return None

    # ── HTTP ───────────────────────────────────────────────────────────────────

    async def _get_following(
        self,
        url: str,
        check_hop: Callable[[str], Awaitable[None]] | None,
        *,
        max_bytes: int | None = None,
        truncate: bool = False,
    ) -> _Raw:
        """GET *url*, following up to five redirects; *check_hop* vets each URL first."""
        seen = {url}
        for _ in range(_MAX_REDIRECTS + 1):
            if check_hop is not None:
                await check_hop(url)
            raw = await self._get(url, max_bytes=max_bytes, truncate=truncate)
            if raw.status_code not in _REDIRECT_STATUSES or not raw.location:
                return raw
            url = urljoin(raw.url, raw.location)
            if url in seen:
                break
            seen.add(url)
        raise _Failure(
            FetchFailureReason.REDIRECT_LOOP,
            f"redirect loop or more than {_MAX_REDIRECTS} redirects, last at {url}",
            final_url=url,
        )

    async def _get(self, url: str, *, max_bytes: int | None = None, truncate: bool = False) -> _Raw:
        """
        One rate-limited GET, no redirects. A body over *max_bytes* (default:
        the page cap) fails as TOO_LARGE, or with *truncate* is cut at the limit.
        """
        limit = max_bytes or self._max_bytes
        await self._throttle()
        try:
            async with self._client.stream(
                "GET",
                url,
                headers={"User-Agent": self.user_agent, "Accept": "text/html,*/*;q=0.5"},
                timeout=self._timeout,
                follow_redirects=False,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > limit:
                        if truncate:
                            del body[limit:]
                            break
                        raise _Failure(
                            FetchFailureReason.TOO_LARGE,
                            f"body exceeds {limit} bytes",
                            status_code=response.status_code,
                            final_url=url,
                        )
                return _Raw(
                    url=str(response.url),
                    status_code=response.status_code,
                    content_type=response.headers.get("content-type", ""),
                    location=response.headers.get("location"),
                    text=body.decode(response.encoding or "utf-8", errors="replace"),
                )
        except httpx.TimeoutException as e:
            raise _Failure(
                FetchFailureReason.TIMEOUT,
                f"timed out after {self._timeout}s ({type(e).__name__})",
                transient=True,
                final_url=url,
            ) from e
        except httpx.RequestError as e:
            raise _Failure(
                FetchFailureReason.NETWORK_ERROR,
                f"{type(e).__name__}: {e}",
                transient=True,
                final_url=url,
            ) from e

    async def _throttle(self) -> None:
        """Hold every request until min_interval has passed since the previous one."""
        async with self._throttle_lock:
            if self._last_request is not None:
                wait = self._min_interval - (self._monotonic() - self._last_request)
                if wait > 0:
                    await self._sleep(wait)
            self._last_request = self._monotonic()
