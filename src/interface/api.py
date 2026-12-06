"""
api.py — the HTTP surface for operator actions (plan task 2.18, arch §10.4).

Today it holds one endpoint, ``POST /api/pulses/{id}/republish``, plus ``GET /healthz``. The rest of the API
(questions, drafts, runs, views) arrives with Phase 3 to 5.

    app = create_app()                       # uvicorn src.interface.api:app
    POST /api/pulses/<id>/republish          Authorization: Bearer <API_TOKEN>
         {"docs_confirmed_absent": false}    optional body

Responses (never the pulse content, only identifiers and statuses):

* **200** the Google steps ran: ``{"pulse_id", "status", "docs", "gmail", "run_id"}``. ``status`` is
  ``published`` or, if a step failed again, ``partially_published``.
* **404** no such pulse. **409** the pulse is already published or is a preview (``not_republishable``),
  another republish is running (``busy``), or the last Docs append may have landed (``docs_uncertain``:
  check the Doc for the pulse marker, then send ``docs_confirmed_absent: true``).
* **401** wrong or missing token. **503** ``API_TOKEN`` is not set: the endpoint fails closed.

Authentication is a deliberate stopgap. The architecture asks for sessions, roles and CSRF (§10.3); until
the Phase 5 user layer exists, one bearer token (``API_TOKEN``) guards the state-changing endpoint, and an
unset token refuses everything. ``require_operator`` is the single dependency to replace. The republish is
idempotent by design, so an ``Idempotency-Key`` header is accepted and changes nothing.
"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import settings
from src.core.logging import get_logger
from src.core.runs import PipelineBusy
from src.weekly_loop.republish import (
    DocsUncertain,
    NotRepublishable,
    PulseNotFound,
    Republisher,
)

log = get_logger(__name__)


class RepublishBody(BaseModel):
    docs_confirmed_absent: bool = False


def _bearer(authorization: str | None) -> str:
    scheme, _, value = (authorization or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def create_app(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    republisher: Republisher | None = None,
    token: str | None = None,
) -> FastAPI:
    """Build the app. Arguments are for tests; the defaults read the real database and settings."""
    app = FastAPI(title="Groww pulse operator API", docs_url=None, redoc_url=None)
    expected = settings.api_token if token is None else token

    def sessions() -> async_sessionmaker[AsyncSession]:
        if session_factory is not None:
            return session_factory
        from src.core.db import AsyncSessionLocal

        return AsyncSessionLocal

    async def require_operator(authorization: str | None = Header(default=None)) -> str:
        if not expected:
            raise HTTPException(503, detail={"error": "api_not_configured"})
        if not secrets.compare_digest(_bearer(authorization).encode(), expected.encode()):
            raise HTTPException(
                401, detail={"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"}
            )
        return "api-token"

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        async with sessions()() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ok"}

    @app.post("/api/pulses/{pulse_id}/republish")
    async def republish(
        pulse_id: str,
        body: RepublishBody | None = None,
        actor: str = Depends(require_operator),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        body = body or RepublishBody()
        publisher = republisher or Republisher()
        try:
            async with sessions()() as session:
                result = await publisher.republish(
                    session,
                    pulse_id,
                    docs_confirmed_absent=body.docs_confirmed_absent,
                    actor=actor,
                )
        except PulseNotFound:
            return JSONResponse({"error": "pulse_not_found"}, status_code=404)
        except NotRepublishable as exc:
            return JSONResponse({"error": exc.code, "status": exc.status}, status_code=409)
        except DocsUncertain as exc:
            return JSONResponse({"error": exc.code, "hint": str(exc)}, status_code=409)
        except PipelineBusy:
            return JSONResponse({"error": "busy"}, status_code=409)
        log.info(
            "api_republish",
            category="api",
            pulse_id=pulse_id,
            status=result.status,
            idempotency_key=bool(idempotency_key),
        )
        return JSONResponse(result.summary())

    return app


#: ``uvicorn src.interface.api:app``. Built lazily so importing the module needs no database.
def __getattr__(name: str) -> Any:
    if name == "app":
        return create_app()
    raise AttributeError(name)
