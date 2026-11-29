#!/usr/bin/env python
"""
validate_registry.py — Validate config/source_registry.yaml.

Checks:
  1. YAML is well-formed.
  2. All 5 expected scheme IDs are present and active.
  3. All source URLs are from allowed citation domains.
  4. No duplicate scheme_ids.
  5. Required fields are non-empty.
  6. Every topic is in the section vocabulary (src/ingestion/sections.py);
     help articles may only list help-article sections.

Run before every ingestion cycle:
    python scripts/validate_registry.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.config import settings
from src.core.logging import configure_logging, get_logger
from src.core.registry import SourceRegistry
from src.ingestion.sections import DOCUMENT_TYPES, HELP_ARTICLE_SECTIONS, VALID_TOPICS

configure_logging("INFO")
log = get_logger("scripts.validate_registry")

EXPECTED_SCHEME_IDS = {
    "hdfc-large-cap",
    "hdfc-mid-cap",
    "hdfc-small-cap",
    "hdfc-elss",
    "hdfc-gold-etf-fof",
}


def validate(registry_path: Path | None = None) -> bool:
    errors: list[str] = []
    warnings: list[str] = []

    path = registry_path or settings.source_registry_path_obj
    log.info("validate_registry_start", path=str(path))

    # 1. Load and parse
    try:
        registry = SourceRegistry(path=path)
    except FileNotFoundError as exc:
        log.error("registry_not_found", error=str(exc))
        return False
    except Exception as exc:
        log.error("registry_parse_error", error=str(exc))
        return False

    all_schemes = registry.all_schemes()
    active_schemes = registry.active_schemes()

    # 2. Check expected scheme IDs
    actual_ids = {s.scheme_id for s in all_schemes}
    missing = EXPECTED_SCHEME_IDS - actual_ids
    if missing:
        errors.append(f"Missing expected scheme IDs: {sorted(missing)}")

    # 3. Check all expected schemes are active
    active_ids = {s.scheme_id for s in active_schemes}
    inactive_expected = EXPECTED_SCHEME_IDS - active_ids
    if inactive_expected:
        warnings.append(f"Expected schemes marked inactive: {sorted(inactive_expected)}")

    # 4. Check for duplicate scheme_ids
    seen_ids: set[str] = set()
    for s in all_schemes:
        if s.scheme_id in seen_ids:
            errors.append(f"Duplicate scheme_id: {s.scheme_id!r}")
        seen_ids.add(s.scheme_id)

    # 5. Validate each scheme entry
    for scheme in all_schemes:
        # Required fields non-empty
        for field in ("scheme_id", "scheme_name", "source_url", "document_type", "domain"):
            val = getattr(scheme, field, "")
            if not val or not str(val).strip():
                errors.append(f"[{scheme.scheme_id}] Empty required field: {field!r}")

        # Source URL in allowed citation domains
        if not registry.is_citation_allowed(scheme.source_url):
            errors.append(
                f"[{scheme.scheme_id}] source_url {scheme.source_url!r} "
                f"is not in allowed_citation_domains"
            )

        # Document type known
        if scheme.document_type not in DOCUMENT_TYPES:
            warnings.append(
                f"[{scheme.scheme_id}] Unknown document_type: {scheme.document_type!r} "
                f"(expected one of {sorted(DOCUMENT_TYPES)})"
            )

        # Topics from the section vocabulary
        unknown = sorted(set(scheme.topics) - VALID_TOPICS)
        if unknown:
            errors.append(
                f"[{scheme.scheme_id}] topics not in the section vocabulary: {unknown} "
                f"(see src/ingestion/sections.py)"
            )
        if scheme.is_scheme_independent:
            not_help = sorted(set(scheme.topics) - HELP_ARTICLE_SECTIONS)
            if not_help:
                errors.append(f"[{scheme.scheme_id}] help article lists scheme topics: {not_help}")

    # 6. Check refusal links are non-empty
    if not registry.amfi_education_link():
        errors.append("amfi_investor_education refusal link is empty")
    if not registry.sebi_education_link():
        errors.append("sebi_investor_education refusal link is empty")
    for name, link in (
        ("amfi_investor_education", registry.amfi_education_link()),
        ("sebi_investor_education", registry.sebi_education_link()),
    ):
        # A refusal link must be https on refusal_link_domains: a refusal carries nothing else.
        if link and not registry.is_refusal_domain(link):
            errors.append(
                f"refusal link {name} {link!r} is not an https URL on refusal_link_domains"
            )

    # ── Report ─────────────────────────────────────────────────────────────────
    for w in warnings:
        log.warning("registry_warning", message=w)

    if errors:
        for e in errors:
            log.error("registry_error", message=e)
        log.error(
            "validate_registry_failed",
            error_count=len(errors),
            warning_count=len(warnings),
        )
        return False

    log.info(
        "validate_registry_passed",
        active_schemes=len(active_schemes),
        total_schemes=len(all_schemes),
        warning_count=len(warnings),
    )
    return True


if __name__ == "__main__":
    path_arg = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    success = validate(path_arg)
    sys.exit(0 if success else 1)
