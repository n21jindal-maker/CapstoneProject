"""Operator API (task 2.18): POST /api/pulses/{id}/republish, guarded by a token that fails closed."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.core.clock import FrozenClock
from src.core.db import Pulse
from src.core.runs import start_run
from src.interface.api import create_app
from tests.unit.test_publishers import FakeClient, appended, drafted, failed
from tests.unit.test_republish import NOW, republisher, stored

TOKEN = "a-long-random-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def client(db_session, docs=None, gmail=None, token=TOKEN):
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    app = create_app(
        session_factory=factory,
        republisher=republisher(
            docs or FakeClient(appended()), gmail or FakeClient(drafted("d-1"))
        ),
        token=token,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


class TestAuth:
    async def test_no_header(self, db_session):
        await stored(db_session)
        async with client(db_session) as c:
            r = await c.post("/api/pulses/p-1/republish")
        assert r.status_code == 401 and r.json()["detail"] == {"error": "unauthorized"}
        assert r.headers["www-authenticate"] == "Bearer"

    @pytest.mark.parametrize("header", ["Bearer wrong", "Basic abc", "Bearer", TOKEN, "bearer "])
    async def test_wrong_credentials(self, db_session, header):
        await stored(db_session)
        async with client(db_session) as c:
            r = await c.post("/api/pulses/p-1/republish", headers={"Authorization": header})
        assert r.status_code == 401

    async def test_a_wrong_token_does_nothing(self, db_session):
        await stored(db_session)
        docs = FakeClient(appended())
        async with client(db_session, docs=docs) as c:
            await c.post("/api/pulses/p-1/republish", headers={"Authorization": "Bearer nope"})
        assert (
            docs.calls == []
            and (await db_session.get(Pulse, "p-1")).status == "partially_published"
        )

    async def test_with_no_token_configured_everything_is_refused(self, db_session):
        await stored(db_session)
        docs = FakeClient(appended())
        async with client(db_session, docs=docs, token="") as c:
            for header in (AUTH, {"Authorization": "Bearer "}, {}):
                r = await c.post("/api/pulses/p-1/republish", headers=header)
                assert r.status_code == 503 and r.json()["detail"] == {
                    "error": "api_not_configured"
                }
        assert docs.calls == []

    async def test_the_token_is_case_insensitive_in_the_scheme_only(self, db_session):
        await stored(db_session)
        async with client(db_session) as c:
            ok = await c.post(
                "/api/pulses/p-1/republish", headers={"Authorization": f"bearer {TOKEN}"}
            )
        assert ok.status_code == 200


class TestRepublishEndpoint:
    async def test_republishes_and_returns_statuses_not_content(self, db_session):
        await stored(db_session)
        docs, gmail = FakeClient(appended()), FakeClient(drafted("d-1"))
        async with client(db_session, docs, gmail) as c:
            r = await c.post(
                "/api/pulses/p-1/republish", headers={**AUTH, "Idempotency-Key": "k-1"}
            )
        body = r.json()
        assert r.status_code == 200
        assert set(body) == {"pulse_id", "status", "docs", "gmail", "run_id"}
        assert (body["pulse_id"], body["status"], body["docs"], body["gmail"]) == (
            "p-1",
            "published",
            "published",
            "created",
        )
        assert "Top themes" not in r.text  # identifiers and statuses only
        assert len(docs.calls) == 1 and len(gmail.calls) == 1

    async def test_it_is_idempotent_a_second_call_is_refused_and_publishes_nothing(
        self, db_session
    ):
        await stored(db_session)
        docs, gmail = FakeClient(appended()), FakeClient(drafted())
        async with client(db_session, docs, gmail) as c:
            first = await c.post("/api/pulses/p-1/republish", headers=AUTH)
            second = await c.post("/api/pulses/p-1/republish", headers=AUTH)
        assert (first.status_code, second.status_code) == (200, 409)
        assert second.json() == {"error": "not_republishable", "status": "published"}
        assert len(docs.calls) == 1 and len(gmail.calls) == 1

    async def test_a_step_that_fails_again_is_a_200_with_the_pulse_still_partial(self, db_session):
        await stored(db_session)
        docs = FakeClient(failed("google_docs_append", "AUTHENTICATION_REQUIRED"))
        async with client(db_session, docs) as c:
            r = await c.post("/api/pulses/p-1/republish", headers=AUTH)
        assert (
            r.status_code == 200
            and r.json()["status"] == "partially_published"
            and r.json()["docs"] == "failed"
        )

    async def test_unknown_pulse(self, db_session):
        async with client(db_session) as c:
            r = await c.post("/api/pulses/nope/republish", headers=AUTH)
        assert (r.status_code, r.json()) == (404, {"error": "pulse_not_found"})

    async def test_a_preview_is_refused(self, db_session):
        await stored(db_session, status="preview", with_window=False)
        async with client(db_session) as c:
            r = await c.post("/api/pulses/p-1/republish", headers=AUTH)
        assert (r.status_code, r.json()) == (
            409,
            {"error": "not_republishable", "status": "preview"},
        )

    async def test_another_republish_running_is_a_409(self, db_session):
        await stored(db_session)
        await start_run(db_session, "republish", "manual", clock=FrozenClock(NOW))
        docs = FakeClient(appended())
        async with client(db_session, docs) as c:
            r = await c.post("/api/pulses/p-1/republish", headers=AUTH)
        assert (r.status_code, r.json()) == (409, {"error": "busy"}) and docs.calls == []


class TestUncertainDocs:
    async def test_an_uncertain_append_is_a_409_with_a_hint(self, db_session):
        await stored(db_session, docs_status="uncertain")
        docs = FakeClient(appended())
        async with client(db_session, docs) as c:
            r = await c.post("/api/pulses/p-1/republish", headers=AUTH)
        assert (
            r.status_code == 409
            and r.json()["error"] == "docs_uncertain"
            and "marker" in r.json()["hint"]
        )
        assert docs.calls == []

    async def test_the_confirmation_in_the_body_lets_it_through(self, db_session):
        await stored(db_session, docs_status="uncertain")
        docs = FakeClient(appended())
        async with client(db_session, docs) as c:
            r = await c.post(
                "/api/pulses/p-1/republish", headers=AUTH, json={"docs_confirmed_absent": True}
            )
        assert r.status_code == 200 and len(docs.calls) == 1

    async def test_a_bad_body_is_rejected_before_anything_runs(self, db_session):
        await stored(db_session, docs_status="uncertain")
        docs = FakeClient(appended())
        async with client(db_session, docs) as c:
            r = await c.post(
                "/api/pulses/p-1/republish", headers=AUTH, json={"docs_confirmed_absent": "maybe"}
            )
        assert r.status_code == 422 and docs.calls == []


class TestHealth:
    async def test_healthz_needs_no_token(self, db_session):
        async with client(db_session, token="") as c:
            r = await c.get("/healthz")
        assert (r.status_code, r.json()) == (200, {"status": "ok"})

    async def test_only_the_documented_routes_exist(self, db_session):
        app = create_app(session_factory=async_sessionmaker(db_session.bind), token=TOKEN)
        paths = {r.path for r in app.routes if r.path.startswith(("/api", "/healthz"))}
        assert paths == {"/healthz", "/api/pulses/{pulse_id}/republish"}
        assert app.docs_url is None  # no interactive docs page on an operator API
        assert (await db_session.execute(select(Pulse))).first() is None
