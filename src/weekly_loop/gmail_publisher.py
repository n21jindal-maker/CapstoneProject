"""
gmail_publisher.py — create a Gmail DRAFT with the pulse (plan task 2.11). It never sends.

    result = await GmailPublisher().create_draft(pulse_id, label, pulse_text, explainer_text, report=report)
    store result.draft_id as pulse.gmail_draft_id

Goes through the Workspace MCP server's ``gmail_draft_email``. The client refuses ``gmail_send_email``
before any network call, so sending is impossible from here by construction.

* **One draft per pulse.** If a draft ID is already recorded (``existing_draft_id``), nothing is called:
  retry only when none was recorded.
* **One retry.** A server-side error a second try can fix, or a failure of the connection. A draft is
  never sent, so in the worst case (the first call did create it and the connection dropped) the retry
  leaves a second draft in the drafts folder: harmless, and the recorded ID is the one the pulse uses.
* **A draft without an ID is not a draft.** A success answer with no ``draftId`` counts as failed, so
  nothing is recorded that cannot be found again.
* **Nothing unvalidated.** A blocked ``ValidationReport`` raises ``PublishBlocked`` before any call.

Recipients come from ``GMAIL_DRAFT_TO`` (comma or semicolon separated), the subject from
``GMAIL_DRAFT_SUBJECT`` plus the window. Failures are returned, not raised: the orchestrator (2.12)
records ``partially_published`` and an alert. Logs carry the pulse id and counts, never content.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from src.core.config import settings
from src.core.logging import get_logger
from src.mcp_integrations.workspace_mcp import (
    TOOL_GMAIL_DRAFT,
    McpTransportError,
    ToolResult,
    WorkspaceMcpClient,
)
from src.weekly_loop.publishing import content_block, require_valid
from src.weekly_loop.validators import ValidationReport

log = get_logger(__name__)

Status = Literal["created", "skipped", "failed"]
Sleeper = Callable[[float], Awaitable[None]]
_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


class GmailNotConfigured(RuntimeError):
    """No valid recipient is set (``GMAIL_DRAFT_TO``)."""


@dataclass(frozen=True)
class GmailDraftResult:
    status: Status
    draft_id: str | None = None
    attempts: int = 0
    error_code: str | None = None
    error_message: str | None = None

    @property
    def has_draft(self) -> bool:
        return self.status in ("created", "skipped") and bool(self.draft_id)


def parse_recipients(raw: str) -> list[str]:
    """The valid addresses of a comma or semicolon separated list, in order, without duplicates."""
    found = [p.strip() for p in re.split(r"[;,]", raw or "") if p.strip()]
    return list(dict.fromkeys(a for a in found if _EMAIL.match(a)))


class GmailPublisher:
    def __init__(
        self,
        client: WorkspaceMcpClient | None = None,
        *,
        recipients: str | None = None,
        subject: str | None = None,
        retry_delay: float = 2.0,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        self._client = client or WorkspaceMcpClient()
        self._recipients = parse_recipients(
            recipients if recipients is not None else settings.gmail_draft_to
        )
        self._subject = subject or settings.gmail_draft_subject
        self._retry_delay = retry_delay
        self._sleep = sleep

    def subject_for(self, label: str) -> str:
        return f"{self._subject}: {label}"

    async def create_draft(
        self,
        pulse_id: str,
        label: str,
        pulse_text: str,
        explainer_text: str | None = None,
        *,
        report: ValidationReport,
        existing_draft_id: str | None = None,
    ) -> GmailDraftResult:
        require_valid(report)
        if existing_draft_id:
            log.info("gmail_draft_skipped", category="publish", pulse_id=pulse_id)
            return GmailDraftResult("skipped", existing_draft_id)
        if not self._recipients:
            raise GmailNotConfigured("GMAIL_DRAFT_TO has no valid recipient")

        args = {
            "to": self._recipients,
            "subject": self.subject_for(label),
            "body": content_block(pulse_text, explainer_text),
        }
        last = GmailDraftResult("failed")
        for attempt in (1, 2):
            try:
                result = await self._client.call_tool(TOOL_GMAIL_DRAFT, args)
            except McpTransportError as exc:
                last = GmailDraftResult("failed", None, attempt, "TRANSPORT_ERROR", str(exc))
                retry_ok = True
            else:
                draft_id = str(result.data.get("draftId") or "") if result.ok else ""
                if result.ok and draft_id:
                    log.info(
                        "gmail_draft_created",
                        category="publish",
                        pulse_id=pulse_id,
                        attempts=attempt,
                    )
                    return GmailDraftResult("created", draft_id, attempt)
                last = self._failure(result, attempt)
                retry_ok = result.retryable or (result.ok and not draft_id)
            if attempt == 2 or not retry_ok:
                break
            await self._sleep(self._retry_delay)
        log.warning(
            "gmail_draft_failed",
            category="publish",
            pulse_id=pulse_id,
            error_code=last.error_code,
            attempts=last.attempts,
        )
        return last

    @staticmethod
    def _failure(result: ToolResult, attempt: int) -> GmailDraftResult:
        if result.ok:
            return GmailDraftResult(
                "failed", None, attempt, "NO_DRAFT_ID", "the server returned no draftId"
            )
        return GmailDraftResult("failed", None, attempt, result.error_code, result.error_message)
