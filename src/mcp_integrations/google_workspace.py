"""
google_workspace.py — Google Docs and Gmail MCP integration stubs.

Phase 0 deliverable: stubs that authenticate and expose callable interfaces.
Phase 2 will implement the full content logic (append pulse, create draft).

Authentication uses OAuth 2.0 with the credentials.json / token.json flow.
Scopes required:
  - https://www.googleapis.com/auth/documents
  - https://www.googleapis.com/auth/gmail.compose

Usage (Phase 2+)
----------------
    from src.mcp_integrations.google_workspace import workspace_client

    await workspace_client.append_to_doc("# Weekly Pulse\\n\\nContent here...")
    draft_id = await workspace_client.create_gmail_draft("Subject", "Body text")
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)

# Google API client imports — optional at this stage
_GOOGLE_AVAILABLE = False
try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    _GOOGLE_AVAILABLE = True
except ImportError:
    log.warning(
        "google_workspace_unavailable",
        msg="Google API libraries not installed. MCP stubs will be no-ops.",
    )

_SCOPES = [
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/gmail.compose",
]


class GoogleWorkspaceClient:
    """
    Wraps Google Docs and Gmail APIs.

    Phase 0: authentication check + callable stubs.
    Phase 2: full implementations of append_to_doc and create_gmail_draft.
    """

    def __init__(self) -> None:
        self._creds: object | None = None
        self._docs_service: object | None = None
        self._gmail_service: object | None = None
        self._authenticated = False

    def authenticate(self) -> bool:
        """
        Attempt to authenticate using stored credentials.
        Returns True if successful, False otherwise.

        In Phase 0 this is called at startup to verify the connection.
        """
        if not _GOOGLE_AVAILABLE:
            log.warning("google_auth_skipped", msg="Google libraries not available")
            return False

        token_path = Path(settings.google_token_file)
        creds_path = Path(settings.google_credentials_file)

        creds = None
        if token_path.exists():
            try:
                creds = Credentials.from_authorized_user_file(str(token_path), _SCOPES)
            except (ValueError, OSError) as exc:
                log.warning("google_token_unreadable", error=str(exc))

        if creds and creds.valid:
            self._creds = creds
            self._authenticated = True
            log.info("google_auth_success", source="token_file")
            return True

        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                token_path.write_text(creds.to_json(), encoding="utf-8")
                self._creds = creds
                self._authenticated = True
                log.info("google_auth_success", source="token_refresh")
                return True
            except Exception as exc:
                log.error("google_auth_refresh_failed", error=str(exc))
                return False

        if creds_path.exists():
            try:
                flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), _SCOPES)
                creds = flow.run_local_server(port=0)
                token_path.write_text(creds.to_json(), encoding="utf-8")
                self._creds = creds
                self._authenticated = True
                log.info("google_auth_success", source="oauth_flow")
                return True
            except Exception as exc:
                log.error("google_auth_flow_failed", error=str(exc))
                return False

        log.warning(
            "google_auth_no_credentials",
            msg=f"No credentials found at {creds_path}. Set GOOGLE_CREDENTIALS_FILE in .env.",
        )
        return False

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated

    # ── Google Docs ────────────────────────────────────────────────────────────

    async def append_to_doc(self, content: str, document_id: str | None = None) -> str:
        """
        Append *content* to the Google Doc.

        Phase 0 stub — logs the call and returns a placeholder.
        Phase 2 will implement the actual Docs API batchUpdate call.

        Returns the document URL on success.
        """
        doc_id = document_id or settings.google_docs_document_id
        log.info(
            "docs_append_called",
            document_id=doc_id,
            content_length=len(content),
            stub=not self._authenticated,
        )

        if not self._authenticated or not _GOOGLE_AVAILABLE:
            log.warning("docs_append_stub", msg="Running as stub — no content written")
            return f"https://docs.google.com/document/d/{doc_id}/edit"

        # Phase 2: implement full Docs API call here
        loop = asyncio.get_event_loop()
        url = await loop.run_in_executor(None, self._append_to_doc_sync, doc_id, content)
        return url

    def _append_to_doc_sync(self, document_id: str, content: str) -> str:
        """Synchronous Docs API batchUpdate (run in executor). Phase 2 impl."""
        service = build("docs", "v1", credentials=self._creds)
        requests = [
            {
                "insertText": {
                    "location": {"index": 1},
                    "text": f"\n\n{content}",
                }
            }
        ]
        service.documents().batchUpdate(
            documentId=document_id, body={"requests": requests}
        ).execute()
        return f"https://docs.google.com/document/d/{document_id}/edit"

    # ── Gmail ──────────────────────────────────────────────────────────────────

    async def create_gmail_draft(
        self,
        body: str,
        subject: str | None = None,
        to: str | None = None,
    ) -> str:
        """
        Create a Gmail draft (NEVER sends it).

        Phase 0 stub — logs the call and returns a placeholder draft ID.
        Phase 2 will implement the actual Gmail API drafts.create call.

        Returns the draft ID on success.
        """
        subject = subject or settings.gmail_draft_subject
        to = to or settings.gmail_draft_to
        log.info(
            "gmail_draft_called",
            to=to,
            subject=subject,
            body_length=len(body),
            stub=not self._authenticated,
        )

        if not self._authenticated or not _GOOGLE_AVAILABLE:
            log.warning("gmail_draft_stub", msg="Running as stub — no draft created")
            return "stub-draft-id-000"

        # Phase 2: implement full Gmail API call here
        loop = asyncio.get_event_loop()
        draft_id = await loop.run_in_executor(None, self._create_draft_sync, to, subject, body)
        return draft_id

    def _create_draft_sync(self, to: str, subject: str, body: str) -> str:
        """Synchronous Gmail API drafts.create (run in executor). Phase 2 impl."""
        import base64
        from email.mime.text import MIMEText

        service = build("gmail", "v1", credentials=self._creds)
        message = MIMEText(body)
        message["to"] = to
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        draft = (
            service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
        )
        return draft["id"]


#: Module-level singleton
workspace_client = GoogleWorkspaceClient()
