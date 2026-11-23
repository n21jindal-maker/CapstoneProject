"""
test_config.py — Unit tests for the application settings module.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError


class TestSettings:
    def test_settings_load(self) -> None:
        from src.core.config import settings

        assert settings is not None

    def test_default_llm_model(self) -> None:
        from src.core.config import settings

        assert settings.llm_model  # non-empty

    def test_default_rag_params(self) -> None:
        from src.core.config import settings

        assert 0.0 <= settings.rag_score_threshold <= 1.0
        assert 1 <= settings.rag_top_k <= 20

    def test_invalid_log_level_raises(self) -> None:
        from src.core.config import Settings

        with pytest.raises(ValidationError):
            Settings(log_level="INVALID")

    def test_source_registry_path_obj(self) -> None:
        from pathlib import Path

        from src.core.config import settings

        assert isinstance(settings.source_registry_path_obj, Path)

    def test_app_env_values(self) -> None:
        from src.core.config import Settings

        s = Settings(app_env="production", hash_secret="a-real-secret")
        assert s.is_production is True
        s2 = Settings(app_env="development")
        assert s2.is_production is False

    def test_production_requires_real_hash_secret(self) -> None:
        from src.core.config import DEV_HASH_SECRET, Settings

        with pytest.raises(ValidationError):
            Settings(app_env="production", hash_secret=DEV_HASH_SECRET)

    def test_invalid_app_env_raises(self) -> None:
        from src.core.config import Settings

        with pytest.raises(ValidationError):
            Settings(app_env="staging")  # not in Literal
