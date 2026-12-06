"""
config.py — Application settings loaded from environment variables / .env file.

All settings are validated by Pydantic. Import `settings` from this module
everywhere in the codebase:

    from src.core.config import settings
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_HASH_SECRET = "dev-only-insecure-hash-secret"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── LLM ───────────────────────────────────────────────────────────────
    gemini_api_key: str = Field(default="", description="Gemini API key")
    openai_api_key: str = Field(default="", description="OpenAI API key (fallback)")
    # Pinned 2026-11-21 from the Gemini API models/deprecations pages; confirm with a live call.
    llm_model: str = Field(default="gemini-3.6-flash", description="Gemini chat model")
    # Which chat provider to use. "auto" keeps the old behaviour (Gemini if its key is set, else
    # the OpenAI-compatible one); set "openai" to use the OpenAI-compatible endpoint below.
    llm_provider: Literal["auto", "gemini", "openai"] = Field(default="auto")

    # Weekly pulse generator (task 2.7). Empty = use LLM_PROVIDER like every other task. Set "gemini"
    # (needs GEMINI_API_KEY; PULSE_LLM_MODEL overrides LLM_MODEL) or "openai" to give the pulse its own client.
    pulse_llm_provider: Literal["", "gemini", "openai"] = Field(default="")
    pulse_llm_model: str = Field(default="")
    pulse_max_completion_tokens: int = Field(default=700, ge=100, le=4000)
    # Fee explainer (task 2.8): room for at most 6 one-sentence bullets, reasoning models included.
    fee_explainer_max_completion_tokens: int = Field(default=700, ge=100, le=4000)

    # ── OpenAI-compatible chat endpoint (task 1.8) ────────────────────────
    # Default: openai/gpt-oss-120b served by Groq, which is where the rate limits below come from.
    # For OpenAI itself set OPENAI_BASE_URL empty, OPENAI_LLM_MODEL=gpt-4o-mini and
    # LLM_REASONING_EFFORT empty (gpt-4o-mini rejects reasoning_effort).
    openai_llm_model: str = Field(default="openai/gpt-oss-120b", description="Chat model id")
    openai_base_url: str = Field(default="https://api.groq.com/openai/v1")
    # gpt-oss is a reasoning model: reasoning tokens count against max_tokens and the token budget.
    llm_reasoning_effort: str = Field(default="low", description="low | medium | high, or empty")

    # ── Chat-model rate limits (account limits for gpt-oss-120b; src/core/rate_limit.py) ──
    llm_rpm: int = Field(default=30, ge=1, description="requests per minute")
    llm_tpm: int = Field(default=8_000, ge=1, description="tokens per minute")
    llm_rpd: int = Field(default=1_000, ge=1, description="requests per day")
    llm_tpd: int = Field(default=200_000, ge=1, description="tokens per day")
    # Use only this share of each limit: token counts are estimated before the call.
    llm_limit_headroom: float = Field(default=0.9, gt=0.0, le=1.0)
    # Longest the client will wait for a per-minute window to free before refusing the call.
    llm_max_wait_seconds: float = Field(default=10.0, ge=0.0)
    llm_daily_reset_timezone: str = Field(default="UTC")
    llm_usage_file: str = Field(default="./data/llm_usage.json")

    # ── Facts answer generator (task 1.8) ─────────────────────────────────
    facts_max_completion_tokens: int = Field(default=400, ge=50, le=2000)
    # Review clusterer (task 2.5): reviews per model call, and the reply budget (the reply is one short line per review).
    cluster_batch_size: int = Field(default=25, ge=1, le=100)
    cluster_max_completion_tokens: int = Field(default=800, ge=100, le=4000)
    facts_timeout_seconds: float = Field(default=20.0, gt=0)  # arch §8.8 per-agent timeout
    facts_cache_size: int = Field(default=256, ge=0)

    # ── Embeddings (local BGE via FastEmbed; arch ADR-11) ─────────────────
    # Changing the model, revision or dimension requires re-embedding into a fresh collection.
    embedding_model: str = Field(default="BAAI/bge-base-en-v1.5")
    # Snapshot commit of the files FastEmbed loads (spike 2026-11-24, Docs/embedding-spike.md).
    embedding_model_revision: str = Field(default="199291fdd1aa89faf9c20b722dc72ad5e17aa0d0")
    embedding_dimensions: int = Field(default=768)
    embedding_cache_dir: str = Field(default="./.model_cache")
    # True on a deployed host: never download on a user's request (arch §11.4).
    embedding_local_files_only: bool = Field(default=False)

    # ── Security ──────────────────────────────────────────────────────────
    hash_secret: str = Field(
        default=DEV_HASH_SECRET,
        description="HMAC key for hashed_store_id and agent-log input hashes",
    )

    # ── Vector Store ──────────────────────────────────────────────────────
    chroma_persist_dir: str = Field(default="./chroma_db")
    chroma_collection_name: str = Field(default="groww_corpus")

    # ── Metadata Store ────────────────────────────────────────────────────
    database_url: str = Field(
        default="sqlite+aiosqlite:///./data/groww_loop.db",
        description="SQLAlchemy async database URL",
    )

    # ── Google Workspace (through the MCP server, tasks 2.10 and 2.11) ────
    # The Google credentials live on the MCP server, not here. The URL is the SSE endpoint of
    # https://github.com/n21jindal-maker/MCP-Server, for example https://<app>.up.railway.app/mcp/sse
    mcp_server_url: str = Field(default="", description="SSE endpoint of the Workspace MCP server")
    mcp_connect_timeout_seconds: float = Field(default=20.0, gt=0)
    # Bearer token for the operator API (task 2.18). Empty = the state-changing endpoints refuse everything.
    # A stopgap until the Phase 5 sessions and roles (arch §10.3).
    api_token: str = Field(default="")
    mcp_call_timeout_seconds: float = Field(default=45.0, gt=0)
    google_docs_document_id: str = Field(default="", description="Target Google Doc ID")
    gmail_draft_to: str = Field(default="", description="Recipient for Gmail draft")
    gmail_draft_subject: str = Field(default="Weekly Groww Support & Product Pulse")

    # ── Scheduler ─────────────────────────────────────────────────────────
    weekly_loop_timezone: str = Field(default="Asia/Kolkata")
    weekly_loop_day: str = Field(default="monday")
    weekly_loop_hour: int = Field(default=9)
    weekly_loop_minute: int = Field(default=0)

    # ── Application ───────────────────────────────────────────────────────
    app_env: Literal["development", "production"] = Field(default="development")
    app_host: str = Field(default="0.0.0.0")
    app_port: int = Field(default=8000)
    log_level: str = Field(default="INFO")

    # ── Source Registry ───────────────────────────────────────────────────
    source_registry_path: str = Field(default="./config/source_registry.yaml")

    # ── Ingestion fetcher (arch §6.1 "Politeness") ────────────────────────
    # The first token (before "/") is the robots.txt agent name.
    fetch_user_agent: str = Field(
        default="GrowwLoopBot/0.1 (+facts-only mutual fund FAQ; student capstone project)"
    )
    fetch_timeout_seconds: float = Field(default=20.0, gt=0)
    fetch_min_interval_seconds: float = Field(default=1.0, ge=1.0, description="≤1 request/s")
    fetch_max_attempts: int = Field(default=2, ge=1, le=5)
    fetch_max_bytes: int = Field(default=10_000_000, gt=0)

    # ── RAG ───────────────────────────────────────────────────────────────
    rag_top_k: int = Field(default=5, ge=1, le=20)
    # Sanity floor on the best chunk's cosine score. It does NOT decide in/out of scope: the raw
    # score does not separate the two (plan, Retrieval Strategy). Calibrated in task 1.14 (0.55):
    # 0.05 below the lowest correct dev answer. See Docs/calibration-1.14.md.
    rag_score_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    # Topic router (task 1.7): minimum similarity between the question and a section descriptor.
    # Calibrated in task 1.14 on the golden set: 0.57, the middle of the 0.54-0.59 plateau that
    # answers no out-of-corpus dev question. Re-run scripts/calibrate_thresholds.py if the model,
    # the descriptors or the golden set change.
    rag_topic_threshold: float = Field(default=0.57, ge=0.0, le=1.0)
    # A second section is also a candidate when it is within this margin of the best one.
    rag_topic_margin: float = Field(default=0.03, ge=0.0, le=1.0)
    rag_candidate_limit: int = Field(default=50, ge=1, le=500)
    topic_descriptors_path: str = Field(default="./config/topic_descriptors.yaml")

    # ── Play Store ────────────────────────────────────────────────────────
    play_store_app_id: str = Field(default="com.nextbillion.groww")
    play_store_locale: str = Field(default="en_IN")
    review_backfill_weeks: int = Field(default=10, ge=8, le=12)  # plan 2.1: allowed 8-12
    # Backup source for when the Play Store fetch fails (task 2.17): redacted reviews, newer than the last fetch.
    reviews_backup_path: str = Field(default="./data/reviews_backup.json")

    # ── Derived helpers ───────────────────────────────────────────────────
    @property
    def source_registry_path_obj(self) -> Path:
        return Path(self.source_registry_path)

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @model_validator(mode="after")
    def require_real_hash_secret_in_production(self) -> Settings:
        if self.is_production and self.hash_secret == DEV_HASH_SECRET:
            raise ValueError("HASH_SECRET must be set in production")
        return self

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = v.upper()
        if upper not in allowed:
            raise ValueError(f"log_level must be one of {allowed}, got {v!r}")
        return upper


# Singleton — import this everywhere
settings = Settings()
