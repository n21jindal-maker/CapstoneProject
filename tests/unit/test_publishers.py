"""Docs publisher (2.10) and Gmail draft creator (2.11): append once, draft once, never send."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.core.config import settings
from src.mcp_integrations.workspace_mcp import (
    TOOL_DOCS_APPEND,
    TOOL_GMAIL_DRAFT,
    McpTransportError,
    ToolResult,
)
from src.weekly_loop.docs_publisher import DocsNotConfigured, DocsPublisher, marker_line
from src.weekly_loop.gmail_publisher import GmailNotConfigured, GmailPublisher, parse_recipients
from src.weekly_loop.publishing import PublishBlocked, content_block, window_label
from src.weekly_loop.validators import ValidationReport, Violation

OK = ValidationReport()
BAD = ValidationReport((Violation("pulse", "too_long"),))
PULSE = (
    "Weekly Pulse: 24 Nov 2026 to 1 Dec 2026 (IST), 4 new reviews\n\nTop themes\n1. Fees: 2 reviews"
)
EXPLAINER = "Fee explainer: Exit load\n- Exit load of 1% if redeemed within 1 year."
LABEL = "24 Nov 2026 to 1 Dec 2026"


class FakeClient:
    """Scripted MCP client: replies are ToolResult or an exception, consumed in order."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def appended(**kw) -> ToolResult:
    return ToolResult(TOOL_DOCS_APPEND, True, {"success": True, "documentId": "doc1", **kw})


def drafted(draft_id="d-1") -> ToolResult:
    data = {"success": True, "messageId": "m-1"}
    if draft_id is not None:
        data["draftId"] = draft_id
    return ToolResult(TOOL_GMAIL_DRAFT, True, data)


def failed(tool, code, message="x") -> ToolResult:
    return ToolResult(tool, False, error_code=code, error_message=message)


async def no_sleep(_s: float) -> None:
    return None


def docs(client, **kw) -> DocsPublisher:
    return DocsPublisher(client, document_id="doc1", sleep=no_sleep, **kw)


def gmail(client, to="team@example.com") -> GmailPublisher:
    return GmailPublisher(client, recipients=to, subject="Weekly Pulse", sleep=no_sleep)


class TestShared:
    def test_window_label(self):
        start = datetime(2026, 11, 24, 3, 30, tzinfo=UTC)
        end = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
        assert window_label(start, end) == LABEL

    def test_content_block_has_pulse_then_explainer(self):
        assert content_block(PULSE, EXPLAINER) == PULSE + "\n\n" + EXPLAINER
        assert content_block(PULSE, None) == PULSE

    def test_recipients_are_parsed_and_checked(self):
        assert parse_recipients("a@b.co; c@d.org,a@b.co, nope, ") == ["a@b.co", "c@d.org"]


class TestDocsPublisher:
    def test_block_is_marker_then_pulse_then_explainer(self):
        block = DocsPublisher.build_block("p-1", LABEL, PULSE, EXPLAINER)
        assert block.startswith("\n\n" + marker_line("p-1", LABEL) + "\n" + PULSE)
        assert block.index("Fee explainer") > block.index("Top themes") and block.endswith("\n")
        assert marker_line("p-1", LABEL) == "Pulse p-1 · 24 Nov 2026 to 1 Dec 2026"

    async def test_publishes_once(self):
        client = FakeClient(appended())
        r = await docs(client).publish("p-1", LABEL, PULSE, EXPLAINER, report=OK)
        assert r.status == "published" and r.appended and r.attempts == 1
        assert r.doc_url == "https://docs.google.com/document/d/doc1/edit"
        ((name, args),) = client.calls
        assert name == TOOL_DOCS_APPEND and args["documentId"] == "doc1"
        assert marker_line("p-1", LABEL) in args["content"] and "Fee explainer" in args["content"]

    async def test_blocked_report_publishes_nothing(self):
        client = FakeClient(appended())
        with pytest.raises(PublishBlocked):
            await docs(client).publish("p-1", LABEL, PULSE, report=BAD)
        assert client.calls == []

    async def test_no_document_id(self, monkeypatch):
        monkeypatch.setattr(settings, "google_docs_document_id", "")
        with pytest.raises(DocsNotConfigured):
            await DocsPublisher(FakeClient(appended()), document_id="").publish(
                "p-1", LABEL, PULSE, report=OK
            )

    async def test_already_recorded_is_skipped_without_a_call(self):
        client = FakeClient(appended())
        r = await docs(client).publish("p-1", LABEL, PULSE, report=OK, already_published=True)
        assert r.status == "skipped" and r.appended and client.calls == []

    async def test_marker_check_finds_it_in_the_doc(self):
        async def present(marker):
            assert marker == marker_line("p-1", LABEL)
            return True

        client = FakeClient(appended())
        r = await docs(client, marker_check=present).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "skipped" and client.calls == []

    async def test_server_error_is_retried_once(self):
        client = FakeClient(failed(TOOL_DOCS_APPEND, "GOOGLE_API_ERROR"), appended())
        r = await docs(client).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "published" and r.attempts == 2 and len(client.calls) == 2

    async def test_second_failure_is_final(self):
        client = FakeClient(failed(TOOL_DOCS_APPEND, "INTERNAL_ERROR"))
        r = await docs(client).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "failed" and r.attempts == 2 and not r.appended
        assert r.error_code == "INTERNAL_ERROR"

    @pytest.mark.parametrize(
        "code",
        [
            "AUTHENTICATION_REQUIRED",
            "DOCUMENT_NOT_FOUND",
            "INSUFFICIENT_PERMISSION",
            "VALIDATION_ERROR",
        ],
    )
    async def test_errors_a_retry_cannot_fix_are_not_retried(self, code):
        client = FakeClient(failed(TOOL_DOCS_APPEND, code))
        r = await docs(client).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "failed" and r.attempts == 1 and len(client.calls) == 1

    async def test_failure_before_the_request_was_sent_is_retried(self):
        client = FakeClient(McpTransportError("connect failed", maybe_applied=False), appended())
        r = await docs(client).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "published" and r.attempts == 2

    async def test_timeout_after_sending_is_never_blindly_retried(self):
        """The Doc may already hold the pulse: a second append would duplicate it (edge-case 2.20)."""
        client = FakeClient(McpTransportError("timeout", maybe_applied=True), appended())
        r = await docs(client).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "uncertain" and not r.appended and len(client.calls) == 1

    async def test_ambiguous_failure_with_marker_check_resolves(self):
        seen = {"n": 0}

        async def check(marker):
            seen["n"] += 1
            return seen["n"] > 1  # not there before the call, there afterwards

        client = FakeClient(McpTransportError("timeout", maybe_applied=True), appended())
        r = await docs(client, marker_check=check).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "published" and len(client.calls) == 1

    async def test_ambiguous_failure_with_marker_absent_retries(self):
        async def check(marker):
            return False

        client = FakeClient(McpTransportError("timeout", maybe_applied=True), appended())
        r = await docs(client, marker_check=check).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "published" and len(client.calls) == 2

    async def test_unreadable_doc_does_not_count_as_present(self):
        async def broken(marker):
            raise RuntimeError("cannot read")

        client = FakeClient(appended())
        r = await docs(client, marker_check=broken).publish("p-1", LABEL, PULSE, report=OK)
        assert r.status == "published" and len(client.calls) == 1


class TestGmailPublisher:
    async def test_creates_a_draft(self):
        client = FakeClient(drafted("d-9"))
        r = await gmail(client).create_draft("p-1", LABEL, PULSE, EXPLAINER, report=OK)
        assert r.status == "created" and r.draft_id == "d-9" and r.has_draft and r.attempts == 1
        ((name, args),) = client.calls
        assert name == TOOL_GMAIL_DRAFT and args["to"] == ["team@example.com"]
        assert args["subject"] == "Weekly Pulse: " + LABEL
        assert PULSE in args["body"] and EXPLAINER in args["body"]

    async def test_only_the_draft_tool_is_ever_called(self):
        client = FakeClient(drafted())
        await gmail(client).create_draft("p-1", LABEL, PULSE, report=OK)
        assert {name for name, _ in client.calls} == {TOOL_GMAIL_DRAFT}

    async def test_blocked_report_creates_nothing(self):
        client = FakeClient(drafted())
        with pytest.raises(PublishBlocked):
            await gmail(client).create_draft("p-1", LABEL, PULSE, report=BAD)
        assert client.calls == []

    async def test_existing_draft_id_means_no_call(self):
        client = FakeClient(drafted())
        r = await gmail(client).create_draft(
            "p-1", LABEL, PULSE, report=OK, existing_draft_id="old"
        )
        assert r.status == "skipped" and r.draft_id == "old" and client.calls == []

    async def test_no_recipient(self):
        with pytest.raises(GmailNotConfigured):
            await gmail(FakeClient(drafted()), to="not-an-address").create_draft(
                "p-1", LABEL, PULSE, report=OK
            )

    async def test_server_error_retried_once(self):
        client = FakeClient(failed(TOOL_GMAIL_DRAFT, "GOOGLE_API_ERROR"), drafted("d-2"))
        r = await gmail(client).create_draft("p-1", LABEL, PULSE, report=OK)
        assert r.status == "created" and r.draft_id == "d-2" and r.attempts == 2

    async def test_connection_failure_retried_once_then_failed(self):
        client = FakeClient(McpTransportError("down", maybe_applied=False))
        r = await gmail(client).create_draft("p-1", LABEL, PULSE, report=OK)
        assert r.status == "failed" and r.attempts == 2 and r.error_code == "TRANSPORT_ERROR"
        assert r.draft_id is None and not r.has_draft

    @pytest.mark.parametrize("code", ["AUTHENTICATION_REQUIRED", "INVALID_RECIPIENT"])
    async def test_errors_a_retry_cannot_fix_are_not_retried(self, code):
        client = FakeClient(failed(TOOL_GMAIL_DRAFT, code))
        r = await gmail(client).create_draft("p-1", LABEL, PULSE, report=OK)
        assert r.status == "failed" and r.attempts == 1 and r.error_code == code

    async def test_success_without_a_draft_id_is_not_a_draft(self):
        client = FakeClient(drafted(None))
        r = await gmail(client).create_draft("p-1", LABEL, PULSE, report=OK)
        assert r.status == "failed" and r.error_code == "NO_DRAFT_ID" and not r.has_draft
        assert len(client.calls) == 2  # retried once, nothing recorded
