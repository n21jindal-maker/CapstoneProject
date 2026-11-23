"""
logging.py — Structured, PII-free logging for the Groww Loop.

All log records are routed through the PII filter before emission so that
raw sensitive values can never appear in logs, even due to programmer error.

Usage
-----
    from src.core.logging import get_logger

    log = get_logger(__name__)
    log.info("question_received", question_id="q-123", char_count=42)
    log.warning("pii_detected", pii_types=["pan"], question_id="q-123")

Log categories (per architecture §13):
  - ingestion   : sources fetched/changed/failed, chunk counts
  - review      : synthetic review IDs, PII redaction counts, dedup stats
  - weekly_loop : themes, counts, windows, validator results, publish status
  - agent_trace : which agents fired, input hash, output summary, latency
  - approval    : draft ID, action, actor, timestamp, refinement round
  - rework      : draft ID, failure type, agent re-run, round number
"""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from src.core.hashing import input_hash
from src.core.pii import pii_redactor


def _pii_sanitise_processor(logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """
    structlog processor that scans all string values in the event dict for PII
    and replaces them with redacted versions before the record is emitted.

    This is a safety net — callers should not log raw PII in the first place.
    """
    for key, value in list(event_dict.items()):
        if isinstance(value, str) and pii_redactor.contains_pii(value):
            result = pii_redactor.redact(value)
            event_dict[key] = result.text
            # Add a flag so we know redaction happened
            event_dict.setdefault("_pii_redacted_keys", []).append(key)
    return event_dict


def _hash_sensitive_input(text: str) -> str:
    """Return a short keyed hash of *text* (for input_hash in agent logs)."""
    return input_hash(text)


def configure_logging(log_level: str = "INFO") -> None:
    """
    Configure structlog for the application.  Call once at startup.

    In development: pretty console output with colours.
    In production:  JSON output for log aggregation pipelines.
    """
    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        _pii_sanitise_processor,
    ]

    structlog.configure(
        processors=shared_processors
        + [
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.dev.ConsoleRenderer(colors=True),
        foreign_pre_chain=shared_processors,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a named structlog logger.  Call at module level."""
    return structlog.get_logger(name)


# ── Convenience helpers for specific log categories ───────────────────────────


def log_ingestion_run(
    logger: structlog.stdlib.BoundLogger,
    *,
    sources_fetched: int,
    sources_changed: int,
    sources_failed: int,
    chunks_total: int,
    chunks_new: int,
    chunks_updated: int,
    run_id: str,
) -> None:
    logger.info(
        "ingestion_run_complete",
        category="ingestion",
        run_id=run_id,
        sources_fetched=sources_fetched,
        sources_changed=sources_changed,
        sources_failed=sources_failed,
        chunks_total=chunks_total,
        chunks_new=chunks_new,
        chunks_updated=chunks_updated,
    )


def log_agent_trace(
    logger: structlog.stdlib.BoundLogger,
    *,
    question_id: str,
    draft_id: str,
    agent_name: str,
    input_text: str,  # will be hashed — never stored raw
    output_summary: str,
    latency_ms: int,
) -> None:
    logger.info(
        "agent_trace",
        category="agent_trace",
        question_id=question_id,
        draft_id=draft_id,
        agent_name=agent_name,
        input_hash=_hash_sensitive_input(input_text),  # hash, not content
        output_summary=output_summary,
        latency_ms=latency_ms,
    )


def log_approval_action(
    logger: structlog.stdlib.BoundLogger,
    *,
    draft_id: str,
    action: str,  # approve | edit | reject | refine
    actor: str,
    refinement_round: int | None = None,
    agents_rerun: list[str] | None = None,
) -> None:
    logger.info(
        "approval_action",
        category="approval",
        draft_id=draft_id,
        action=action,
        actor=actor,
        refinement_round=refinement_round,
        agents_rerun=agents_rerun or [],
    )
