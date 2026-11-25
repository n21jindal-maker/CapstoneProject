# Groww Support & Product Intelligence Loop

> **Disclaimer:** Facts-only. No investment advice.

A governed web application that turns public Play Store reviews and incoming user questions about HDFC Mutual Fund schemes into two governed outputs:

1. **Support reply drafts** — cited, compliance-checked, human-approved before any reply reaches a user.
2. **Weekly product pulse** — published automatically (Google Doc append + Gmail draft) once it passes validators.

## Project Structure

```
.
├── config/
│   ├── source_registry.yaml   # All scheme URLs and citation domains (extend here, no code change)
│   ├── theme_taxonomy.yaml    # Shared themes / cluster keys / fee keywords (architecture §4.4)
│   └── compliance_patterns.yaml # Advice and return-figure patterns (architecture §9.1)
├── data/
│   ├── corpus/                 # Vector store persistence
│   └── reviews/                # Raw/processed review data
├── Docs/
│   ├── problemStatement.md
│   ├── architecture.md
│   └── implementation-plan.md
├── logs/                       # Structured application logs
├── migrations/                 # Alembic migrations (every schema change is one)
├── scripts/
│   ├── setup_db.py             # Apply migrations, sync registry, verify both stores
│   ├── validate_registry.py    # Validate source_registry.yaml
│   ├── seed_test_data.py       # Seed fixtures for dev/demo
│   ├── pii_audit.py            # Fail if any store or log holds raw PII
│   └── llm_smoke.py            # One live LLM + embedding call
├── src/
│   ├── core/                   # Shared modules: config, PII, logging, LLM client, DB
│   ├── ingestion/              # Phase 1: fetcher, parser, chunker, embedder
│   ├── weekly_loop/            # Phase 2: review fetcher, clusterer, pulse, explainer
│   ├── response_loop/          # Phase 3: controller, composer, reviewer, approval gate
│   ├── agents/                 # Phase 3: facts, pattern, compliance agents
│   ├── mcp_integrations/       # Google Docs + Gmail MCP wrappers
│   └── interface/              # Phase 5: FastAPI app and routes
├── tests/
│   ├── unit/                   # Per-module unit tests
│   ├── integration/            # Cross-module integration tests
│   └── fixtures/               # Shared pytest fixtures and mock data
├── .env.example                # Copy to .env and fill in secrets
├── pyproject.toml              # Dependency ranges and tooling config
├── requirements.lock           # Exact pinned versions (generated; install from this)
└── README.md
```

## Quick Start

### 1. Prerequisites

- **Python 3.12** (3.14 lacks wheels for some chromadb dependencies)
- A Gemini API key (or OpenAI key)
- Google Cloud project with Docs + Gmail APIs enabled (for weekly publish)

### 2. Install

```bash
# Clone and enter the project
cd "Capstone Project_AG"

# Create virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS/Linux

# Install the exact locked versions, then the project itself
pip install uv
uv pip install -r requirements.lock
pip install -e . --no-deps

# Lint/format hooks on every commit
pre-commit install
```

After changing dependencies in `pyproject.toml`, regenerate the lock (CI fails if it is stale):

```bash
uv pip compile pyproject.toml --extra dev --universal --python-version 3.12 -o requirements.lock
```

### 3. Configure

```bash
# Copy the template and fill in your secrets
copy .env.example .env
# Edit .env with GEMINI_API_KEY, HASH_SECRET, Google credentials, Doc ID, etc.

# Confirm the LLM answers and the local BGE embedding model loads (first run downloads ~210 MB)
python scripts/llm_smoke.py
```

### 4. Initialise the database

```bash
python scripts/setup_db.py      # runs `alembic upgrade head`; safe to re-run
```

Schema changes are always Alembic migrations, never `create_all`:

```bash
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

### 5. Validate the source registry

```bash
python scripts/validate_registry.py
```

### 6. Run tests and checks

```bash
pytest
ruff check . && ruff format --check .
python scripts/pii_audit.py     # exit 1 if any store or log contains raw PII
```

> **Windows: `DLL load failed while importing _row_cy: An Application Control policy has blocked this file`.**
> Smart App Control blocks SQLAlchemy's unsigned compiled extension. `pytest` already works around it (see `tests/conftest.py`). For scripts and `alembic`, set `DISABLE_SQLALCHEMY_CEXT_RUNTIME=1` in your shell first (PowerShell: `$env:DISABLE_SQLALCHEMY_CEXT_RUNTIME = "1"`). SQLAlchemy then uses its pure-Python code paths, which behave the same.

### 7. Start the development server (from Phase 3 — `src/interface/app.py` does not exist yet)

```bash
uvicorn src.interface.app:app --reload --host 0.0.0.0 --port 8000
```

## Key Configuration

All scheme sources are declared in `config/source_registry.yaml`. To add a new scheme or source:
1. Add an entry to `sources` in that file.
2. Run `python scripts/validate_registry.py` to verify.
3. Trigger an ingestion run — no code change required.

## Compliance

Every output is governed by layered enforcement:
- **Layer 1 (code):** PII redaction, return/performance regex, length validators, citation domain allowlist, approval gate.
- **Layer 2 (agents):** Compliance Agent (inbound + outbound scan), Reviewer (hard-fail on uncited claims, advice, PII).
- **Layer 3 (prompts):** Facts-only framing and refusal patterns.

No reply reaches a user without explicit human approval.

---

> **Disclaimer:** Facts-only. No investment advice.

