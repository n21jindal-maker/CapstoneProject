"""
test_fetcher.py — Unit tests for the ingestion page fetcher (plan task 1.1).

Every HTTP exchange goes through httpx.MockTransport; time goes through a fake
monotonic clock whose sleep() advances it, so rate limiting is tested without
waiting. Covers edge cases 1.1 (one source failing doesn't stop the others) and
1.6 (non-HTML / redirect loop is a fetch failure, not an empty parse).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from src.core.clock import FrozenClock
from src.core.registry import SchemeSource
from src.ingestion.fetcher import (
    FETCH_FAILED_CODE,
    FetchedPage,
    FetchFailure,
    FetchFailureReason,
    PageFetcher,
)
from src.ingestion.robots import MAX_ROBOTS_BYTES

UA = "GrowwLoopBot/0.1 (+test)"
NOW = datetime(2026, 11, 23, 2, 30, tzinfo=UTC)
PAGE_HTML = "<html><body><h1>HDFC Large Cap</h1><p>Expense ratio 1.0%</p></body></html>"
ALLOW_ALL = "User-agent: *\nAllow: /\n"


def scheme(scheme_id: str = "hdfc-large-cap", path: str | None = None) -> SchemeSource:
    path = path or f"/mutual-funds/{scheme_id}"
    return SchemeSource(
        scheme_id=scheme_id,
        scheme_name=f"{scheme_id} fund",
        source_url=f"https://groww.in{path}",
        document_type="scheme_page",
        domain="groww.in",
    )


class FakeTime:
    """Monotonic clock whose sleep() advances time instantly."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


Handler = Callable[[httpx.Request], httpx.Response]


def html(body: str = PAGE_HTML, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(
        status, text=body, headers={"content-type": "text/html; charset=utf-8", **headers}
    )


def site(pages: dict[str, Handler | httpx.Response], robots: str | httpx.Response = ALLOW_ALL):
    """Build a handler serving robots.txt plus the given path → response map."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            if isinstance(robots, httpx.Response):
                return robots
            return httpx.Response(200, text=robots, headers={"content-type": "text/plain"})
        entry = pages.get(request.url.path)
        if entry is None:
            return html("<html>not found</html>", status=404)
        return entry(request) if callable(entry) else entry

    return handler


class Recorder:
    """Wraps a handler and records every request with the fake time it was made."""

    def __init__(self, handler: Handler, time: FakeTime) -> None:
        self.handler = handler
        self.time = time
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(self.time.now)
        return self.handler(request)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


def make_fetcher(handler: Handler, **kwargs) -> tuple[PageFetcher, Recorder, FakeTime]:
    time = FakeTime()
    recorder = Recorder(handler, time)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    fetcher = PageFetcher(
        client=client,
        clock=FrozenClock(NOW),
        user_agent=UA,
        sleep=time.sleep,
        monotonic=time.monotonic,
        **kwargs,
    )
    return fetcher, recorder, time


def assert_failure(result, reason: FetchFailureReason) -> FetchFailure:
    assert isinstance(result, FetchFailure), f"expected failure, got {result!r}"
    assert result.reason is reason
    assert result.code == FETCH_FAILED_CODE == "ingestion_fetch_failed"
    return result


# ── Success path ───────────────────────────────────────────────────────────────


async def test_fetch_returns_page_with_html_and_metadata():
    src = scheme()
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}))

    result = await fetcher.fetch(src)

    assert isinstance(result, FetchedPage)
    assert result.scheme_id == "hdfc-large-cap"
    assert result.source_url == src.source_url
    assert result.final_url == src.source_url
    assert result.status_code == 200
    assert result.html == PAGE_HTML
    assert result.fetched_at == NOW


async def test_every_request_sends_the_fixed_user_agent():
    fetcher, rec, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}))

    await fetcher.fetch(scheme())

    assert rec.paths() == ["/robots.txt", "/mutual-funds/hdfc-large-cap"]
    assert all(r.headers["user-agent"] == UA for r in rec.requests)


async def test_decodes_body_using_declared_charset():
    body = "<html><body>Fund manager: Rāhul</body></html>"
    response = httpx.Response(
        200, content=body.encode("utf-16"), headers={"content-type": "text/html; charset=utf-16"}
    )
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": response}))

    result = await fetcher.fetch(scheme())

    assert isinstance(result, FetchedPage)
    assert result.html == body


async def test_accepts_xhtml_content_type():
    response = httpx.Response(
        200, text=PAGE_HTML, headers={"content-type": "application/xhtml+xml"}
    )
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": response}))

    assert isinstance(await fetcher.fetch(scheme()), FetchedPage)


async def test_follows_same_domain_redirect_and_records_final_url():
    redirect = httpx.Response(301, headers={"location": "https://groww.in/mutual-funds/new-slug"})
    fetcher, _, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": redirect, "/mutual-funds/new-slug": html()})
    )

    result = await fetcher.fetch(scheme())

    assert isinstance(result, FetchedPage)
    assert result.final_url == "https://groww.in/mutual-funds/new-slug"


# ── HTTP errors and transport failures ───────────────────────────────────────


async def test_client_error_is_a_fetch_failure_without_retry():
    fetcher, rec, _ = make_fetcher(site({}))  # page path → 404

    failure = assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.HTTP_ERROR)

    assert failure.status_code == 404
    assert rec.paths().count("/mutual-funds/hdfc-large-cap") == 1


async def test_server_error_is_retried_then_succeeds():
    responses = iter([html("<html>oops</html>", status=503), html()])
    fetcher, rec, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": lambda _r: next(responses)})
    )

    result = await fetcher.fetch(scheme())

    assert isinstance(result, FetchedPage)
    assert rec.paths().count("/mutual-funds/hdfc-large-cap") == 2


async def test_server_error_on_every_attempt_is_a_fetch_failure():
    fetcher, rec, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": html("<html>down</html>", status=502)}),
        max_attempts=2,
    )

    failure = assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.HTTP_ERROR)

    assert failure.status_code == 502
    assert rec.paths().count("/mutual-funds/hdfc-large-cap") == 2


async def test_rate_limited_response_is_retried():
    responses = iter([html("", status=429), html()])
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": lambda _r: next(responses)}))

    assert isinstance(await fetcher.fetch(scheme()), FetchedPage)


async def test_timeout_is_a_fetch_failure():
    def hang(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    fetcher, rec, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": hang}))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.TIMEOUT)
    assert rec.paths().count("/mutual-funds/hdfc-large-cap") == 2  # transient: retried


async def test_connection_error_is_a_fetch_failure():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": refuse}))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.NETWORK_ERROR)


# ── Responses that aren't a usable page (edge case 1.6) ──────────────────────


async def test_non_html_response_is_a_fetch_failure_not_an_empty_page():
    json_body = httpx.Response(200, json={"error": "cdn"})
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": json_body}))

    failure = assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.NON_HTML)

    assert failure.status_code == 200


async def test_redirect_loop_is_a_fetch_failure():
    loop_a = httpx.Response(302, headers={"location": "https://groww.in/b"})
    loop_b = httpx.Response(
        302, headers={"location": "https://groww.in/mutual-funds/hdfc-large-cap"}
    )
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": loop_a, "/b": loop_b}))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.REDIRECT_LOOP)


async def test_redirect_off_the_registered_domain_is_a_fetch_failure():
    away = httpx.Response(302, headers={"location": "https://evil.example/landing"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "evil.example":
            return html()
        return site({"/mutual-funds/hdfc-large-cap": away})(request)

    fetcher, _, _ = make_fetcher(handler)

    failure = assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.OFF_DOMAIN_REDIRECT)

    assert failure.final_url == "https://evil.example/landing"


async def test_empty_body_is_a_fetch_failure():
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html("   \n")}))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.EMPTY_BODY)


async def test_oversized_body_is_a_fetch_failure():
    fetcher, _, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": html("<html>" + "x" * 5000 + "</html>")}),
        max_bytes=1024,
    )

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.TOO_LARGE)


# ── robots.txt ─────────────────────────────────────────────────────────────────


async def test_robots_disallow_blocks_the_page_without_requesting_it():
    robots = "User-agent: *\nDisallow: /mutual-funds/\n"
    fetcher, rec, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}, robots=robots))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_DISALLOWED)
    assert rec.paths() == ["/robots.txt"]


async def test_robots_rule_for_our_agent_token_applies():
    robots = "User-agent: GrowwLoopBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}, robots=robots))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_DISALLOWED)


async def test_robots_longest_match_is_applied():
    # RFC 9309 longest match: the Allow for /mutual-funds/ beats "Disallow: /".
    robots = "User-agent: *\nDisallow: /\nAllow: /mutual-funds/\n"
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}, robots=robots))

    assert isinstance(await fetcher.fetch(scheme()), FetchedPage)


# RFC 9309 §2.3.1.3: any 4xx means "unavailable" → crawler may access everything.
@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
async def test_robots_client_error_allows_fetching(status: int):
    fetcher, _, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": html()}, robots=html("", status=status))
    )

    assert isinstance(await fetcher.fetch(scheme()), FetchedPage)


# RFC 9309 §2.3.1.4: 5xx or network failure means "unreachable" → complete disallow.
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_robots_server_error_blocks_fetching_after_a_retry(status: int):
    fetcher, rec, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": html()}, robots=html("", status=status))
    )

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_UNREACHABLE)
    assert rec.paths() == ["/robots.txt", "/robots.txt"]


async def test_robots_rate_limited_is_treated_as_unreachable():
    fetcher, rec, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": html()}, robots=html("", status=429))
    )

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_UNREACHABLE)
    assert "/mutual-funds/hdfc-large-cap" not in rec.paths()


async def test_robots_transient_error_then_success_uses_the_rules():
    responses = iter([html("", status=503), httpx.Response(200, text=ALLOW_ALL)])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return next(responses)
        return html()

    fetcher, _, _ = make_fetcher(handler)

    assert isinstance(await fetcher.fetch(scheme()), FetchedPage)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
async def test_robots_network_failure_blocks_fetching(error: type[httpx.RequestError]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            raise error("unreachable", request=request)
        return html()

    fetcher, rec, _ = make_fetcher(handler)

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_UNREACHABLE)
    assert rec.paths() == ["/robots.txt", "/robots.txt"]  # retried once, page never requested


async def test_robots_redirect_to_another_host_is_followed():
    # RFC 9309 §2.3.1.2: follow at least five redirects, even across authorities.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.example":
            return httpx.Response(200, text="User-agent: *\nDisallow: /mutual-funds/\n")
        if request.url.path == "/robots.txt":
            return httpx.Response(301, headers={"location": "https://cdn.example/robots.txt"})
        return html()

    fetcher, _, _ = make_fetcher(handler)

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_DISALLOWED)


async def test_robots_redirect_loop_counts_as_unavailable_and_allows_fetching():
    loop = httpx.Response(302, headers={"location": "https://groww.in/robots.txt"})
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}, robots=loop))

    assert isinstance(await fetcher.fetch(scheme()), FetchedPage)


async def test_robots_file_has_its_own_size_limit():
    # Robots reading has its own 500 KiB limit, separate from the page size cap.
    robots = "User-agent: *\nDisallow: /mutual-funds/\n# " + "x" * 4000 + "\n"
    fetcher, _, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": html()}, robots=robots), max_bytes=1024
    )

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_DISALLOWED)


async def test_robots_file_is_fetched_once_per_host():
    pages = {f"/mutual-funds/{s}": html() for s in ("a", "b", "c")}
    fetcher, rec, _ = make_fetcher(site(pages))

    await fetcher.fetch_all([scheme("a"), scheme("b"), scheme("c")])

    assert rec.paths().count("/robots.txt") == 1


# ── Politeness: at most 1 request per second ─────────────────────────────────


async def test_requests_are_at_least_min_interval_apart():
    pages = {f"/mutual-funds/{s}": html() for s in ("a", "b", "c")}
    fetcher, rec, time = make_fetcher(site(pages), min_interval=1.0)

    await fetcher.fetch_all([scheme("a"), scheme("b"), scheme("c")])

    assert len(rec.times) == 4  # robots + 3 pages
    gaps = [later - earlier for earlier, later in zip(rec.times, rec.times[1:], strict=False)]
    assert all(gap >= 1.0 for gap in gaps), gaps
    assert time.sleeps, "fetcher should have waited between requests"


async def test_retries_also_respect_the_rate_limit():
    responses = iter([html("", status=503), html()])
    fetcher, rec, _ = make_fetcher(
        site({"/mutual-funds/hdfc-large-cap": lambda _r: next(responses)}), min_interval=1.0
    )

    await fetcher.fetch(scheme())

    gaps = [later - earlier for earlier, later in zip(rec.times, rec.times[1:], strict=False)]
    assert all(gap >= 1.0 for gap in gaps), gaps


# ── Batch behaviour (edge case 1.1) ──────────────────────────────────────────


async def test_fetch_all_keeps_going_after_one_source_fails():
    pages = {"/mutual-funds/a": html(), "/mutual-funds/c": html()}  # b → 404
    fetcher, _, _ = make_fetcher(site(pages))

    results = await fetcher.fetch_all([scheme("a"), scheme("b"), scheme("c")])

    assert [r.scheme_id for r in results] == ["a", "b", "c"]
    assert isinstance(results[0], FetchedPage)
    assert_failure(results[1], FetchFailureReason.HTTP_ERROR)
    assert isinstance(results[2], FetchedPage)


async def test_failure_records_scheme_url_and_time():
    fetcher, _, _ = make_fetcher(site({}))

    failure = assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.HTTP_ERROR)

    assert failure.scheme_id == "hdfc-large-cap"
    assert failure.source_url == "https://groww.in/mutual-funds/hdfc-large-cap"
    assert failure.attempted_at == NOW
    assert failure.detail  # human-readable explanation for the run summary


async def test_fetcher_owns_and_closes_its_default_client():
    async with PageFetcher(clock=FrozenClock(NOW), user_agent=UA) as fetcher:
        assert fetcher.user_agent == UA
    assert fetcher.closed


async def test_robots_file_over_500_kib_is_truncated_and_parsed():
    # RFC 9309 §2.5: parse at least 500 KiB; a bigger file is not an error.
    robots = "User-agent: *\nDisallow: /mutual-funds/\n# " + "x" * (MAX_ROBOTS_BYTES + 100) + "\n"
    fetcher, _, _ = make_fetcher(site({"/mutual-funds/hdfc-large-cap": html()}, robots=robots))

    assert_failure(await fetcher.fetch(scheme()), FetchFailureReason.ROBOTS_DISALLOWED)
