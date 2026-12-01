"""
registry.py — Source registry loader and validator.

Loads config/source_registry.yaml, validates it with Pydantic, and exposes
convenience methods used by the ingestion pipeline and allowlist checks.

Usage
-----
    from src.core.registry import source_registry

    schemes = source_registry.active_schemes()
    is_ok = source_registry.is_citation_allowed("https://groww.in/mutual-funds/...")
    refusal_link = source_registry.amfi_education_link()
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, field_validator

from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)


def host_on_domains(url: str, domains: Iterable[str]) -> bool:
    """
    True if *url* is an https URL whose host is one of *domains* or a subdomain of one.

    Compared on the parsed host, never on a substring: ``https://groww.in.evil.com/x``,
    ``https://evil.com/groww.in`` and ``https://groww.in@evil.com`` all fail for ``groww.in``.
    Plain ``http`` is refused, because every citation and refusal link is https.
    """
    if not isinstance(url, str) or not url or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    return any(host == d or host.endswith("." + d) for d in (d.lower() for d in domains))


# ── Pydantic models ────────────────────────────────────────────────────────────


class SchemeSource(BaseModel):
    scheme_id: str
    scheme_name: str
    source_url: str  # validated as a URL string
    document_type: str
    domain: str
    active: bool = True
    topics: list[str] = []
    # Extra names users call this scheme by, on top of the ones derived from scheme_name.
    aliases: list[str] = []

    @property
    def is_scheme_independent(self) -> bool:
        """Help articles apply to every scheme: never counted or filtered as a scheme."""
        return self.document_type == "help_article"

    @field_validator("source_url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        if not v.startswith("http"):
            raise ValueError(f"source_url must start with http(s): {v!r}")
        return v


class RegistryConfig(BaseModel):
    sources: list[SchemeSource]
    allowed_citation_domains: list[str]
    refusal_link_domains: list[str]
    refusal_links: dict[str, str] = {}


# ── Registry class ─────────────────────────────────────────────────────────────


class SourceRegistry:
    """
    Loads and validates the YAML source registry.  Provides accessor methods
    used throughout the codebase.

    Thread-safe for reads (the config is immutable after load).
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or settings.source_registry_path_obj
        self._config = self._load()
        self._mtime = self._signature()
        log.info(
            "registry_loaded",
            path=str(self._path),
            scheme_count=len(self._config.sources),
            active_schemes=[s.scheme_id for s in self.active_schemes()],
        )

    def _load(self) -> RegistryConfig:
        if not self._path.exists():
            raise FileNotFoundError(
                f"Source registry not found at {self._path}. "
                "Ensure config/source_registry.yaml exists."
            )
        raw = yaml.safe_load(self._path.read_text(encoding="utf-8"))
        config = RegistryConfig.model_validate(raw)
        return config

    def _signature(self) -> tuple[int, int]:
        """Modification time and size. The time alone can stay the same for two writes made within one
        clock tick of the file system (coarse on Windows), and the second edit would be missed."""
        st = self._path.stat()
        return st.st_mtime_ns, st.st_size

    def reload_if_changed(self) -> bool:
        """
        Re-read the YAML if the file changed since it was loaded; True if it was reloaded.

        Called before every answer's citation check, so an edit to ``allowed_citation_domains``
        takes effect on the next answer without a restart (edge-case 1.14). A broken edit is
        logged and the last good registry stays in force: answering never crashes on a typo.
        """
        try:
            mtime = self._signature()
        except OSError:
            return False
        if mtime == self._mtime:
            return False
        try:
            config = self._load()
        except Exception as exc:  # noqa: BLE001 - keep serving with the last good config
            log.error("registry_reload_failed", path=str(self._path), error=str(exc))
            self._mtime = mtime  # do not retry (and re-log) until the file changes again
            return False
        self._config, self._mtime = config, mtime
        log.info("registry_reloaded", path=str(self._path))
        return True

    # ── Accessors ──────────────────────────────────────────────────────────────

    def active_schemes(self) -> list[SchemeSource]:
        """Active entries that describe a scheme (help articles excluded)."""
        return [s for s in self._config.sources if s.active and not s.is_scheme_independent]

    def active_sources(self) -> list[SchemeSource]:
        """Every active entry, help articles included: what ingestion fetches."""
        return [s for s in self._config.sources if s.active]

    def all_schemes(self) -> list[SchemeSource]:
        return list(self._config.sources)

    def get_scheme(self, scheme_id: str) -> SchemeSource | None:
        for s in self._config.sources:
            if s.scheme_id == scheme_id:
                return s
        return None

    def is_citation_allowed(self, url: str) -> bool:
        """
        Return True if *url* is an https URL on an allowed citation domain (or a subdomain).
        Every citation in a reply or explainer MUST pass this check.
        """
        return host_on_domains(url, self._config.allowed_citation_domains)

    def is_refusal_domain(self, url: str) -> bool:
        """Return True if *url* is an https URL on an allowed refusal-link domain."""
        return host_on_domains(url, self._config.refusal_link_domains)

    def amfi_education_link(self) -> str:
        return self._config.refusal_links.get(
            "amfi_investor_education",
            "https://www.amfiindia.com/investor-corner/knowledge-center",
        )

    def sebi_education_link(self) -> str:
        return self._config.refusal_links.get(
            "sebi_investor_education",
            "https://investor.sebi.gov.in/",
        )

    def allowed_citation_domains(self) -> list[str]:
        return list(self._config.allowed_citation_domains)

    def source_urls(self) -> list[str]:
        """Return URLs of all active sources."""
        return [s.source_url for s in self.active_sources()]


# ── Module-level singleton ────────────────────────────────────────────────────

#: Import and use this everywhere:
#:     from src.core.registry import source_registry
source_registry = SourceRegistry()
