"""
docs_publisher.py — append the pulse and the fee explainer to the Google Doc (plan task 2.10).

    result = await DocsPublisher().publish(pulse_id, label, pulse_text, explainer_text, report=report)

Goes through the Workspace MCP server (``google_docs_append``; see ``src/mcp_integrations/workspace_mcp.py``).

* **At the end of the Doc.** The server appends at the end of the document body. This replaces the
  Phase 0 stub, which inserted at index 1 (the top).
* **One append per run.** The block starts with the marker line ``Pulse <pulse_id> · <window>``, then the
  pulse section, then the explainer section (the 250-word cap is for the pulse, the 6 bullets for the
  explainer).
* **Idempotent.** The server has **no tool to read a Doc**, so the marker cannot be looked up there.
  Idempotency therefore rests on a record: the caller passes ``already_published=True`` when the pulse is
  already stored as appended, and the publisher skips. If a read tool is added to the server later, pass
  ``marker_check`` (an async ``marker -> bool``) and the Doc itself is asked before every attempt.
* **One retry, only when it is safe.** The retry covers a server-side error that a second try can fix
  (``GOOGLE_API_ERROR``, ``INTERNAL_ERROR``) and a failure *before* the request was sent. After a timeout
  or a dropped connection *after* it was sent, the append may or may not have happened and nothing can
  tell, so the result is ``uncertain`` and nothing is retried: a blind retry could put the pulse in the
  Doc twice (edge-case 2.20). Without a marker check, an operator looks at the Doc and re-runs publish only.
* **Nothing unvalidated.** A blocked ``ValidationReport`` raises ``PublishBlocked`` before any call.

Failures are returned, not raised: the orchestrator (2.12) turns a ``failed`` or ``uncertain`` result into
``partially_published`` plus an alert. Logs carry the pulse id and counts, never content.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from src.core.config import settings
from src.core.logging import get_logger
from src.mcp_integrations.workspace_mcp import (
    TOOL_DOCS_APPEND,
    McpTransportError,
    ToolResult,
    WorkspaceMcpClient,
)
from src.weekly_loop.publishing import content_block, require_valid
from src.weekly_loop.validators import ValidationReport

log = get_logger(__name__)

Status = Literal["published", "skipped", "failed", "uncertain"]
MarkerCheck = Callable[[str], Awaitable[bool]]
Sleeper = Callable[[float], Awaitable[None]]


class DocsNotConfigured(RuntimeError):
    """No Google Doc ID is set (``GOOGLE_DOCS_DOCUMENT_ID``)."""


@dataclass(frozen=True)
class DocsPublishResult:
    status: Status
    marker: str
    doc_url: str | None = None
    attempts: int = 0
    error_code: str | None = None
    error_message: str | None = None

    @property
    def appended(self) -> bool:
        """True when the Doc now holds this pulse (appended now, or recorded as appended before)."""
        return self.status in ("published", "skipped")


def doc_url(document_id: str) -> str:
    return f"https://docs.google.com/document/d/{document_id}/edit"


def marker_line(pulse_id: str, label: str) -> str:
    return f"Pulse {pulse_id} · {label}"


class DocsPublisher:
    def __init__(
        self,
        client: WorkspaceMcpClient | None = None,
        *,
        document_id: str | None = None,
        marker_check: MarkerCheck | None = None,
        retry_delay: float = 2.0,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        self._client = client or WorkspaceMcpClient()
        self._document_id = document_id or settings.google_docs_document_id
        self._marker_check = marker_check
        self._retry_delay = retry_delay
        self._sleep = sleep

    @staticmethod
    def build_block(
        pulse_id: str, label: str, pulse_text: str, explainer_text: str | None = None
    ) -> str:
        """What is appended: a blank line, the marker, the pulse and the explainer."""
        return (
            "\n\n"
            + marker_line(pulse_id, label)
            + "\n"
            + content_block(pulse_text, explainer_text)
            + "\n"
        )

    async def publish(
        self,
        pulse_id: str,
        label: str,
        pulse_text: str,
        explainer_text: str | None = None,
        *,
        report: ValidationReport,
        already_published: bool = False,
    ) -> DocsPublishResult:
        require_valid(report)
        if not self._document_id:
            raise DocsNotConfigured("GOOGLE_DOCS_DOCUMENT_ID is not set")
        marker = marker_line(pulse_id, label)
        url = doc_url(self._document_id)
        if already_published or await self._marker_present(marker):
            log.info("docs_publish_skipped", category="publish", pulse_id=pulse_id)
            return DocsPublishResult("skipped", marker, url)

        block = self.build_block(pulse_id, label, pulse_text, explainer_text)
        args = {"documentId": self._document_id, "content": block}
        last: DocsPublishResult | None = None
        for attempt in (1, 2):
            outcome = await self._append(args)
            if isinstance(outcome, ToolResult) and outcome.ok:
                log.info("docs_published", category="publish", pulse_id=pulse_id, attempts=attempt)
                return DocsPublishResult("published", marker, url, attempt)

            retry_ok = False
            if isinstance(outcome, ToolResult):
                last = DocsPublishResult(
                    "failed", marker, url, attempt, outcome.error_code, outcome.error_message
                )
                retry_ok = outcome.retryable
            else:  # a transport error
                last = DocsPublishResult(
                    "uncertain" if outcome.maybe_applied else "failed",
                    marker,
                    url,
                    attempt,
                    "TRANSPORT_ERROR",
                    str(outcome),
                )
                retry_ok = not outcome.maybe_applied
                if outcome.maybe_applied and self._marker_check:
                    if await self._marker_present(marker):  # it did go through after all
                        return DocsPublishResult("published", marker, url, attempt)
                    retry_ok = True
            if attempt == 2 or not retry_ok:
                break
            await self._sleep(self._retry_delay)
        assert last is not None
        log.warning(
            "docs_publish_failed",
            category="publish",
            pulse_id=pulse_id,
            status=last.status,
            error_code=last.error_code,
            attempts=last.attempts,
        )
        return last

    async def _marker_present(self, marker: str) -> bool:
        if self._marker_check is None:
            return False
        try:
            return await self._marker_check(marker)
        except Exception:  # noqa: BLE001 - an unreadable Doc must not look like "not there"
            log.warning("docs_marker_check_failed", category="publish")
            return False

    async def _append(self, args: dict[str, str]) -> ToolResult | McpTransportError:
        try:
            return await self._client.call_tool(TOOL_DOCS_APPEND, args)
        except McpTransportError as exc:
            return exc
