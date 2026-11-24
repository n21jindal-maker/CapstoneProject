"""Migrations build the same schema as the ORM models (DoD item 10)."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from src.core.db import Base

ROOT = Path(__file__).resolve().parents[2]


def _config(db_path: Path) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg.attributes["configure_logger"] = False
    return cfg


def test_upgrade_head_matches_models(tmp_path):
    db_path = tmp_path / "m.db"
    command.upgrade(_config(db_path), "head")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], f"models and migrations differ: {diff}"


def test_downgrade_to_base_and_back(tmp_path):
    cfg = _config(tmp_path / "m.db")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


def test_section_metadata_migration_keeps_existing_chunk_rows(tmp_path):
    db_path = tmp_path / "m.db"
    cfg = _config(db_path)
    command.upgrade(cfg, "5161d253bf8e")  # before 062780e697a1 added section_key
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO source_registry (scheme_id, scheme_name, source_url, document_type,"
                " domain, active) VALUES ('s', 'S', 'https://groww.in/s', 'scheme_page',"
                " 'groww.in', 1)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO corpus_chunk (chunk_id, scheme_id, source_url, document_type,"
                " fetched_on, content_hash, chunk_index, text_preview) VALUES"
                " ('old', 's', 'https://groww.in/s', 'scheme_page', '2026-11-20', 'h', 0, 't')"
            )
        )
    engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.connect() as conn:
        row = conn.execute(text("SELECT section_key, as_of FROM corpus_chunk")).one()
        with pytest.raises(IntegrityError):  # the default is gone: new rows must name a section
            conn.execute(
                text(
                    "INSERT INTO corpus_chunk (chunk_id, scheme_id, source_url, document_type,"
                    " fetched_on, content_hash, chunk_index, text_preview) VALUES"
                    " ('new', 's', 'https://groww.in/s', 'scheme_page', '2026-11-24', 'h', 0, 't')"
                )
            )
    engine.dispose()
    assert tuple(row) == ("", None)
