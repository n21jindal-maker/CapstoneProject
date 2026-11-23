"""Tests for the Google Docs / Gmail MCP stubs (Phase 0, task 0.6)."""

from __future__ import annotations

import pytest

from src.core.config import settings
from src.mcp_integrations import google_workspace
from src.mcp_integrations.google_workspace import GoogleWorkspaceClient


@pytest.fixture
def client() -> GoogleWorkspaceClient:
    return GoogleWorkspaceClient()


class TestStubMode:
    """Unauthenticated client must be callable and write nothing."""

    def test_starts_unauthenticated(self, client):
        assert client.is_authenticated is False

    async def test_append_to_doc_returns_doc_url_without_writing(self, client, monkeypatch):
        def boom(*_a, **_k):
            raise AssertionError("Docs API must not be called in stub mode")

        monkeypatch.setattr(client, "_append_to_doc_sync", boom)
        url = await client.append_to_doc("pulse text", document_id="doc123")
        assert url == "https://docs.google.com/document/d/doc123/edit"

    async def test_append_to_doc_defaults_to_configured_document(self, client, monkeypatch):
        monkeypatch.setattr(settings, "google_docs_document_id", "configured-doc")
        url = await client.append_to_doc("pulse text")
        assert "configured-doc" in url

    async def test_create_gmail_draft_returns_stub_id_without_creating(self, client, monkeypatch):
        def boom(*_a, **_k):
            raise AssertionError("Gmail API must not be called in stub mode")

        monkeypatch.setattr(client, "_create_draft_sync", boom)
        draft_id = await client.create_gmail_draft("body", subject="s", to="a@example.com")
        assert draft_id == "stub-draft-id-000"


class TestAuthenticate:
    def test_returns_false_when_no_credentials_present(self, client, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "google_token_file", str(tmp_path / "missing-token.json"))
        monkeypatch.setattr(settings, "google_credentials_file", str(tmp_path / "missing.json"))
        assert client.authenticate() is False
        assert client.is_authenticated is False

    def test_returns_false_when_google_libs_unavailable(self, client, monkeypatch):
        monkeypatch.setattr(google_workspace, "_GOOGLE_AVAILABLE", False)
        assert client.authenticate() is False

    def test_corrupt_token_file_does_not_crash(self, client, monkeypatch, tmp_path):
        token = tmp_path / "token.json"
        token.write_text("not valid json", encoding="utf-8")
        monkeypatch.setattr(settings, "google_token_file", str(token))
        monkeypatch.setattr(settings, "google_credentials_file", str(tmp_path / "missing.json"))
        assert client.authenticate() is False


class TestNeverSends:
    def test_no_send_api_is_used(self):
        """Drafts only — the module must never call the Gmail send endpoint."""
        import inspect

        source = inspect.getsource(google_workspace)
        assert ".send(" not in source
