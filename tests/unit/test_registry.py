"""
test_registry.py — Unit tests for the source registry loader.

Verifies:
  - All 5 HDFC schemes load correctly from the YAML
  - Citation domain allowlist works
  - Refusal link domains work
  - Invalid URLs are rejected
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from src.core.registry import SourceRegistry

VALID_REGISTRY = {
    "sources": [
        {
            "scheme_id": "test-large-cap",
            "scheme_name": "Test Large Cap Fund",
            "source_url": "https://groww.in/mutual-funds/test-large-cap",
            "document_type": "scheme_page",
            "domain": "groww.in",
            "active": True,
            "topics": ["expense_ratio"],
        },
        {
            "scheme_id": "test-inactive",
            "scheme_name": "Inactive Fund",
            "source_url": "https://groww.in/mutual-funds/test-inactive",
            "document_type": "scheme_page",
            "domain": "groww.in",
            "active": False,
            "topics": [],
        },
    ],
    "allowed_citation_domains": ["groww.in"],
    "refusal_link_domains": ["amfiindia.com", "sebi.gov.in"],
    "refusal_links": {
        "amfi_investor_education": "https://www.amfiindia.com/investor-corner/knowledge-center",
        "sebi_investor_education": "https://investor.sebi.gov.in/",
    },
}


@pytest.fixture
def registry_from_yaml() -> SourceRegistry:
    """Write a temp YAML file and load a SourceRegistry from it."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False, encoding="utf-8") as f:
        yaml.dump(VALID_REGISTRY, f)
        tmp_path = Path(f.name)
    registry = SourceRegistry(path=tmp_path)
    tmp_path.unlink(missing_ok=True)
    return registry


class TestRegistryLoading:
    def test_loads_all_sources(self, registry_from_yaml: SourceRegistry) -> None:
        assert len(registry_from_yaml.all_schemes()) == 2

    def test_active_schemes_only(self, registry_from_yaml: SourceRegistry) -> None:
        active = registry_from_yaml.active_schemes()
        assert len(active) == 1
        assert active[0].scheme_id == "test-large-cap"

    def test_get_scheme_by_id(self, registry_from_yaml: SourceRegistry) -> None:
        scheme = registry_from_yaml.get_scheme("test-large-cap")
        assert scheme is not None
        assert scheme.scheme_name == "Test Large Cap Fund"

    def test_get_scheme_missing(self, registry_from_yaml: SourceRegistry) -> None:
        assert registry_from_yaml.get_scheme("non-existent") is None

    def test_source_urls(self, registry_from_yaml: SourceRegistry) -> None:
        urls = registry_from_yaml.source_urls()
        assert len(urls) == 1
        assert "groww.in" in urls[0]


class TestCitationAllowlist:
    def test_allowed_domain_passes(self, registry_from_yaml: SourceRegistry) -> None:
        assert registry_from_yaml.is_citation_allowed(
            "https://groww.in/mutual-funds/hdfc-large-cap"
        )

    def test_non_allowed_domain_blocked(self, registry_from_yaml: SourceRegistry) -> None:
        assert not registry_from_yaml.is_citation_allowed("https://example.com/page")
        assert not registry_from_yaml.is_citation_allowed("https://hdfcfund.com/factsheet")

    def test_allowed_citation_domains_list(self, registry_from_yaml: SourceRegistry) -> None:
        domains = registry_from_yaml.allowed_citation_domains()
        assert "groww.in" in domains


class TestRefusalLinks:
    def test_amfi_link(self, registry_from_yaml: SourceRegistry) -> None:
        link = registry_from_yaml.amfi_education_link()
        assert "amfiindia.com" in link

    def test_sebi_link(self, registry_from_yaml: SourceRegistry) -> None:
        link = registry_from_yaml.sebi_education_link()
        assert "sebi.gov.in" in link

    def test_refusal_domain_check(self, registry_from_yaml: SourceRegistry) -> None:
        assert registry_from_yaml.is_refusal_domain("https://www.amfiindia.com/page")
        assert not registry_from_yaml.is_refusal_domain("https://groww.in/page")


class TestProductionRegistry:
    """Load the actual source_registry.yaml and verify all 5 HDFC schemes."""

    def test_production_registry_loads(self) -> None:
        registry = SourceRegistry(path=Path("config/source_registry.yaml"))
        active = registry.active_schemes()
        assert len(active) == 5, f"Expected 5 active schemes, got {len(active)}"

    def test_all_expected_scheme_ids(self) -> None:
        registry = SourceRegistry(path=Path("config/source_registry.yaml"))
        ids = {s.scheme_id for s in registry.active_schemes()}
        expected = {
            "hdfc-large-cap",
            "hdfc-mid-cap",
            "hdfc-small-cap",
            "hdfc-elss",
            "hdfc-gold-etf-fof",
        }
        assert expected == ids

    def test_all_urls_are_groww(self) -> None:
        registry = SourceRegistry(path=Path("config/source_registry.yaml"))
        for scheme in registry.active_schemes():
            assert "groww.in" in scheme.source_url, (
                f"Scheme {scheme.scheme_id} has non-groww URL: {scheme.source_url}"
            )
            assert registry.is_citation_allowed(scheme.source_url)


class TestRegistryErrors:
    def test_missing_file_raises(self) -> None:
        with pytest.raises(FileNotFoundError):
            SourceRegistry(path=Path("/nonexistent/path.yaml"))

    def test_invalid_url_raises(self) -> None:
        bad_registry = dict(VALID_REGISTRY)
        bad_registry["sources"] = [
            {
                "scheme_id": "bad",
                "scheme_name": "Bad",
                "source_url": "not-a-url",
                "document_type": "scheme_page",
                "domain": "groww.in",
                "active": True,
            }
        ]
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as f:
            yaml.dump(bad_registry, f)
            tmp_path = Path(f.name)
        with pytest.raises(ValidationError):
            SourceRegistry(path=tmp_path)
        tmp_path.unlink(missing_ok=True)
