#!/usr/bin/env python
"""
setup_db.py — Initialise or migrate the metadata store.

Run this once before first use:
    python scripts/setup_db.py

It applies all Alembic migrations (alembic upgrade head), syncs the source
registry YAML into the SourceRegistry table, and verifies both stores.
Safe to re-run: migrations and the registry sync are idempotent.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Ensure the project root is on the path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from src.core.config import settings
from src.core.db import AsyncSessionLocal, SourceRegistry, engine
from src.core.logging import configure_logging, get_logger
from src.core.registry import source_registry as reg
from src.core.vector_store import vector_store

configure_logging(settings.log_level)
log = get_logger("scripts.setup_db")


ROOT = Path(__file__).resolve().parent.parent


def run_migrations() -> None:
    """alembic upgrade head. Sync: Alembic's async env runs its own event loop."""
    log.info("setup_db_start", database_url=settings.database_url)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")
    log.info("setup_db_migrated")


async def sync_registry_to_db() -> None:
    """Upsert all active schemes from the YAML registry into the DB."""
    async with AsyncSessionLocal() as session:
        for scheme in reg.all_schemes():
            existing = await session.get(SourceRegistry, scheme.scheme_id)
            if existing is None:
                entry = SourceRegistry(
                    scheme_id=scheme.scheme_id,
                    scheme_name=scheme.scheme_name,
                    source_url=scheme.source_url,
                    document_type=scheme.document_type,
                    domain=scheme.domain,
                    active=scheme.active,
                )
                session.add(entry)
                log.info("registry_synced_new", scheme_id=scheme.scheme_id)
            else:
                existing.scheme_name = scheme.scheme_name
                existing.source_url = scheme.source_url
                existing.active = scheme.active
                log.info("registry_synced_updated", scheme_id=scheme.scheme_id)
        await session.commit()
    log.info("registry_sync_complete", scheme_count=len(reg.all_schemes()))


async def verify_db() -> None:
    """Quick sanity check — query each table."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(text("SELECT COUNT(*) FROM source_registry"))
        count = result.scalar()
        log.info("db_verify", source_registry_rows=count)


def verify_vector_store() -> None:
    """Create the (empty) corpus collection and confirm it is queryable."""
    if not vector_store.heartbeat():
        raise RuntimeError("Vector store is not reachable")
    log.info(
        "vector_store_verify",
        collection=settings.chroma_collection_name,
        chunk_count=vector_store.count(),
    )


async def main() -> None:
    await sync_registry_to_db()
    await verify_db()
    verify_vector_store()
    log.info("setup_db_complete", msg="Metadata store and vector store are ready.")
    await engine.dispose()


if __name__ == "__main__":
    run_migrations()
    asyncio.run(main())
