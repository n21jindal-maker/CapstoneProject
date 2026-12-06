# Architecture — Groww Support & Product Intelligence Loop

> **Disclaimer:** Facts-only. No investment advice.

> **Revision 2 — 2026-11-21.** Reviewed against [problemStatement.md](problemStatement.md), the Phase 0 code, [edge-case.md](edge-case.md) and [eval.md](eval.md). Corrected two diagrams, specified behaviour that was previously left open (controller decision rules, pattern thresholds, pulse-window assignment, canonical matching, reviewer checks, concurrency, auth, hosting constraints), aligned the data model and tech stack with what Phase 0 built, and listed the decisions still needed. Full change list in [§19](#19-revision-log).

---

## Table of Contents

1. [System Overview](#1-system-overview)
2. [Design Principles](#2-design-principles)
3. [High-Level Architecture](#3-high-level-architecture)
4. [Component Catalogue](#4-component-catalogue)
5. [Data Architecture](#5-data-architecture)
6. [Pipeline Deep-Dives](#6-pipeline-deep-dives)
7. [Cross-Loop Link](#7-cross-loop-link)
8. [Agent Architecture (Response Loop)](#8-agent-architecture-response-loop)
9. [Compliance & Guardrail Architecture](#9-compliance--guardrail-architecture)
10. [Interface Architecture](#10-interface-architecture)
11. [Deployment & Scheduling](#11-deployment--scheduling)
12. [Configuration & Extensibility](#12-configuration--extensibility)
13. [Observability & Logging](#13-observability--logging)
14. [Technology Stack](#14-technology-stack)
15. [Error Handling & Resilience](#15-error-handling--resilience)
16. [Data Flow Diagrams](#16-data-flow-diagrams)
17. [ADRs (Architecture Decision Records)](#17-adrs-architecture-decision-records)
18. [Open Decisions](#18-open-decisions)
19. [Revision Log](#19-revision-log)

---

## 1. System Overview

The Loop is a single web application comprising two governed pipelines that share one knowledge corpus:

| Pipeline | Trigger | Output | Approval |
|---|---|---|---|
| **Weekly Loop** | Scheduled (Mon 09:00 IST) + manual | Pulse (Google Doc append) + Gmail draft | Automatic after validators pass |
| **Response Loop** | Per incoming question | Cited reply draft + routing note | Human approval required per draft |

Both pipelines are connected by a **cross-loop feedback link** — the capstone's unique contribution — where recurring support questions surface in the product pulse, and published fee explainers become canonical answers reused by the response loop.

---

## 2. Design Principles

| # | Principle | Rationale |
|---|---|---|
| 1 | **Compliance in code, not prompts** | SEBI-regulated domain; prompt-only guardrails are fragile and unauditable. Every compliance rule has a code-level enforcement point. |
| 2 | **Citation or refusal — no middle ground** | Every factual claim traces to exactly one source URL. If the corpus lacks the answer, the system returns "not covered" — never falls back on model knowledge. |
| 3 | **Deterministic orchestration** | Routing, sequencing, rework limits, and agent isolation are enforced by the Controller (plain code), not by an LLM. |
| 4 | **Agent isolation** | Facts, Pattern, and Compliance agents never call each other or read each other's output. Only the Controller mediates. This preserves parallelism and auditability. |
| 5 | **PII is never persisted** | Redaction happens before any agent, log, store, or display sees the data. Raw PII never reaches disk. |
| 6 | **Config-driven extensibility** | Adding schemes, sources, or citation domains is a registry edit — no code change. |
| 7 | **Human-in-the-loop for support** | No reply reaches a user without explicit human approval of that specific draft. |
| 8 | **LLMs classify and write; code counts and decides** | Theme labels, cluster keys and draft text come from LLMs. Counts, thresholds, top-N selection, routing, caps and pass/fail are computed in code, so they are reproducible and testable. |

---

## 3. High-Level Architecture

```mermaid
flowchart TD
    subgraph Sources["Shared Infrastructure"]
        SR["Source Registry\n(config file)"]
        IP["Ingestion Pipeline\n(weekly, diff-based)"]
        CORPUS["Shared Corpus\n(vector store + metadata)"]
        SR --> IP --> CORPUS
    end

    subgraph WL["Weekly Loop (Mon 09:00 IST, auto)"]
        RF["Review Fetcher\n(Play Store)"]
        PIIR["PII Redactor"]
        CL["Clusterer\n(≤5 themes)"]
        PG["Pulse Generator\n(≤250 words)"]
        FE["Fee Explainer\n(≤6 bullets)"]
        VAL["Validators"]
        PUB["Auto-Publish\n(Docs + Gmail MCP)"]
        RF --> PIIR --> CL --> PG --> VAL --> PUB
        CL --> FE --> VAL
    end

    subgraph RL["Response Loop (per question)"]
        Q["Incoming Question"]
        PF["PII Filter\n(code, first)"]
        CTRL["Controller\n(deterministic)"]
        FA["Facts Agent"]
        PA["Pattern Agent"]
        CIA["Compliance Agent\n(inbound)"]
        COMP["Composer (LLM)"]
        COA["Compliance Agent\n(outbound)"]
        REV["Reviewer"]
        HG["Human Approval Gate"]
        Q --> PF --> CTRL
        CTRL --> FA & PA & CIA
        FA & PA & CIA --> CTRL
        CTRL --> COMP --> COA --> REV --> HG
    end

    subgraph XL["Cross-Loop Link"]
        ST["Signal Tracker\n(≥5 same Qs in 7 days)"]
        CS["Canonical Store\n(published explainers)"]
    end

    CORPUS --> FA
    CORPUS --> FE

    CTRL -- "log question\ncluster key" --> ST
    ST -- "Support→Product:\nsupport-sourced signal" --> PG
    FE -- "publish" --> CS
    CS -- "Product→Support:\ncanonical answer" --> CTRL
```

> **Corrected in Revision 2.** The earlier diagram routed Support→Product from the approval gate into the **Clusterer**, and showed the corpus feeding the **Pulse Generator**. Per §7 and the problem statement: support signals enter the **Pulse Generator** (support questions are not Play Store reviews and must not be clustered as reviews); they are counted from **every** classified question, not only approved ones; and the pulse cites review IDs, not corpus chunks — only the fee explainer cites the corpus.

---

## 4. Component Catalogue

### 4.1 Shared Infrastructure

| Component | Type | Responsibility |
|---|---|---|
| **Source Registry** | Config file (YAML/JSON) | Declares all scheme URLs, citation domains, and document types. Single point of change for scope expansion. |
| **Ingestion Pipeline** | Batch process | Fetches registered pages, parses, chunks, embeds. Stores scheme, source URL, document type, and `fetched_on` date per chunk. Diff-based: re-embeds only changed content. |
| **Shared Corpus** | Vector store + metadata DB | The single source of truth for all factual claims. Serves both loops via RAG retrieval. |

### 4.2 Weekly Loop Components

| Component | Type | Responsibility |
|---|---|---|
| **Review Fetcher** | Data collector | Fetches reviews from Google Play (`com.nextbillion.groww`, `en_IN`). First run: 8–12 week backfill. Subsequent: incremental from last stored review, deduped by hashed store review ID. |
| **PII Redactor (Reviews)** | Code module | Strips usernames, profile images, device details. Regex-redacts PAN, Aadhaar, phone, email patterns. Assigns synthetic review IDs. |
| **Clusterer** | ML/LLM module | Groups reviews into ≤5 themes. Outputs theme label, review IDs, count, and window for each. |
| **Pulse Generator** | LLM module | Produces ≤250-word summary: top 3 themes, 3 anonymised verbatim quotes, 3 action ideas grounded in themes. Includes support-sourced signals when present. |
| **Fee Explainer Generator** | LLM + RAG module | Produces ≤6-bullet explainer for the top fee confusion. Facts-only, with 2 source links from corpus and a last-checked date. |
| **Validators** | Code modules | Enforce length caps (pulse ≤250 words, explainer ≤6 bullets), citation count, source-domain allowlist, and format requirements. Gate for auto-publish. |
| **Publisher** | MCP integration | Google Docs MCP: appends pulse. Gmail MCP: creates draft (never sends). |

### 4.3 Response Loop Components

| Component | Type | Responsibility |
|---|---|---|
| **PII Filter** | Code module (runs first) | Regex-based redaction of PAN, Aadhaar, account numbers, phone, email, OTP. Runs before any agent, log, or store sees the message. |
| **Controller** | Deterministic code | The orchestration brain. Checks canonical explainers, dispatches agents in parallel, calls composer, routes to compliance outbound scan, invokes reviewer, enforces rework (1 round) and refinement caps (≤5 rounds). Never an LLM. |
| **Facts Agent** | LLM + RAG | Retrieves from corpus. Returns answer + 1 citation, or "not covered" + search terms used. Retrieval-score threshold enforced. |
| **Pattern Agent** | LLM + data lookup | Matches question to review themes. Returns classification: `recurring` / `rising` / `one-off`, with count and window. |
| **Compliance Agent** | LLM classifier | Called twice: (1) inbound — flags advice requests, return/performance claims, residual PII; (2) outbound — scans composed draft before reviewer. |
| **Composer** | LLM | Writes (a) reply draft ≤3 sentences with citation and last-checked date, (b) internal routing note with team, priority (from Pattern signal), and reason. When agents disagree, recommends escalation. |
| **Reviewer** | Code + LLM | Checks for uncited claims, advice language, surviving PII. Any violation = hard fail → 1 rework round via controller. Second failure = flagged and unsendable. |
| **Human Approval Gate** | UI component | Approve / edit / reject / refine. Each action logged. Refinement re-enters the controller (never an agent directly). |

### 4.4 Shared Theme Taxonomy

The Clusterer, the Pattern Agent, the Signal Tracker and the canonical matcher must use **one vocabulary**. Otherwise a support signal cannot be lined up with a review theme, and a question cannot be matched to an explainer (edge-case 4.4). The taxonomy lives in `config/theme_taxonomy.yaml` — config-driven, like the source registry (ADR-8).

| `theme_id` | Covers | Subtopics (cluster key = `theme_id:subtopic`) |
|---|---|---|
| `fees_charges` | Any fee or charge: brokerage, platform or GST charges, exit load, expense ratio, stamp duty | `exit_load`, `expense_ratio`, `stamp_duty`, `brokerage`, `other_charges` |
| `trading_investing` | Stocks, F&O, charts, orders, IPOs, trading tools and requests for them | `general` |
| `app_performance` | Crashes, lag, bugs, login and authentication, notifications, UI problems | `general` |
| `support_trust` | Customer care and tickets; fraud, scam, privacy and regulator complaints | `support`, `fraud_privacy` |
| `account_money` | Account opening and KYC, SIP and payments, withdrawals and redemptions, statements and tax reports | `kyc`, `sip_payments`, `withdrawals`, `statements_tax` |
| `other` | Substantive but fits no theme above | — (never reported as a theme) |
| `generic_feedback` | Praise and short sentiment with no theme ("good", "nice app", emoji) | — (never reported as a theme) |

**Version 2 (2026-11-29).** Built from 1,487 real Play Store reviews: the five mutual-fund themes of version 1 matched about 5% of them, because most real reviews are generic praise or about stock trading, app problems and support. The v1 areas (KYC, SIP and payments, withdrawals, statements and tax) are now `account_money` subtopics, so their cluster keys remain addressable. The Phase 4 support-signal mapping uses these keys.

Rules:
- The LLM **classifies** (exactly one `theme_id` + subtopic per review or question); **code counts**. Counts, top-3 selection and thresholds are never LLM judgements.
- The five reportable themes satisfy the "≤5 themes" cap by construction. `other` is tracked; if it exceeds **30% of the substantive reviews** (everything that is not `generic_feedback`, and at least 10 of them), the run raises a `taxonomy_review` warning, because new themes may be hiding there. `generic_feedback` is kept out of the denominator: about two thirds of real reviews are generic praise, and counting them would raise the warning every week.
- The Clusterer saves one label per review and taxonomy version (`review_label`), so previews and the final run reuse labels and the model sees each review once. Reviews under 4 words that name nothing from the taxonomy are labelled `generic_feedback` in code, without a model call.
- Fee subtopics double as the `fee_topic` keys for fee explainers and canonical matching (§8.6). Each fee subtopic carries a keyword list used by the deterministic canonical matcher.
- The taxonomy file carries a `version`. Changing it breaks week-on-week comparability, so the pulse states when the version changed.

---

## 5. Data Architecture

### 5.1 Data Stores

```mermaid
erDiagram
    SOURCE_REGISTRY {
        string scheme_id PK
        string scheme_name
        string source_url
        string document_type
        string domain
        boolean active
    }

    CORPUS_CHUNK {
        string chunk_id PK "deterministic, see 5.3"
        string scheme_id FK
        string section_key "registry topic, e.g. exit_load"
        int chunk_index
        string source_url
        string document_type
        date fetched_on "last successful check"
        string content_hash
        string text_content "full text in vector store; 512-char preview in SQL"
        blob embedding "vector store only"
    }

    PULSE_WINDOW {
        string pulse_window_id PK
        datetime window_start
        datetime window_end
        boolean is_manual
        string run_id FK
    }

    REVIEW {
        string synthetic_review_id PK
        string hashed_store_id UK "HMAC of store review id"
        int rating
        string title "always null, Play Store has no title"
        string text_redacted
        date review_date
        datetime ingested_on
        string pulse_window_id FK "null until claimed by a run"
    }

    THEME {
        string theme_id PK
        string label "taxonomy theme_id"
        string pulse_window_id FK
        int review_count
        datetime window_start
        datetime window_end
        boolean is_top_theme
        boolean is_fee_theme
    }

    THEME_REVIEW {
        string theme_id FK
        string synthetic_review_id FK
        string subtopic "e.g. exit_load under fees_charges"
    }

    PULSE {
        string pulse_id PK
        string pulse_window_id UK
        string content
        int word_count
        string status "validated / published / partially_published / blocked"
        string doc_url
        string gmail_draft_id
        string taxonomy_version
        datetime generated_at
        datetime published_at
    }

    FEE_EXPLAINER {
        string explainer_id PK
        string pulse_id FK
        string fee_topic "taxonomy fee subtopic"
        string content
        int bullet_count
        string source_link_1
        string source_link_2
        date last_checked
        boolean is_canonical
        int offered_count "drafts that used it"
        int reuse_count "approved replies that used it"
        datetime published_at
        datetime retired_at
    }

    QUESTION {
        string question_id PK
        string session_id
        string text_redacted
        int pii_redaction_count
        string cluster_key "theme_id:subtopic"
        string compliance_flags
        datetime received_at
        string status "pending / processing / drafted / needs_human / closed"
    }

    QUESTION_CLUSTER_EVENT {
        string event_id PK
        string question_id FK
        string session_id
        string cluster_key
        datetime occurred_at
    }

    DRAFT {
        string draft_id PK
        string question_id FK
        string parent_draft_id FK "previous version"
        int version
        string origin "composed / rework / refinement / human_edit"
        boolean is_current
        string draft_type "see 8.4"
        string reply_text
        string citation_url
        date last_checked
        string cited_content_hash
        string routing_team
        string routing_priority
        string routing_reason
        string canonical_explainer_id FK
        string facts_status
        string pattern_classification
        string reviewer_status
        string reviewer_flags
        int rework_count
        int refinement_round
        string approval_status
        string approved_by
        datetime approved_at
        string approved_text_hash
    }

    ACTION_LOG {
        string action_id PK
        string question_id FK
        string draft_id FK
        string action "approve / edit / reject / refine / rework"
        string actor "user id or controller"
        string detail "failure type, refinement target, components re-run"
        int round
        datetime acted_at
    }

    AGENT_LOG {
        string log_id PK
        string question_id FK
        string draft_id FK
        string agent_name
        string input_hash "HMAC, truncated"
        string output_summary
        string prompt_version
        string status "ok / timeout / error"
        int round
        datetime fired_at
        int latency_ms
    }

    SUPPORT_SIGNAL {
        string signal_id PK
        string cluster_key
        int occurrence_count "peak while open"
        datetime window_start
        datetime window_end
        boolean consumed
        string target_pulse_id FK
    }

    PIPELINE_RUN {
        string run_id PK
        string pipeline "ingestion / weekly_loop"
        string trigger "scheduled / manual / catch_up"
        string status "see 11.3"
        datetime started_at
        datetime finished_at
        string summary "counts and failures, PII-free"
        string actor
    }

    ALERT {
        string alert_id PK
        string run_id FK
        string severity
        string code "e.g. ingestion_parse_empty"
        string message
        datetime raised_at
        datetime acknowledged_at
    }

    SOURCE_REGISTRY ||--o{ CORPUS_CHUNK : "feeds"
    PIPELINE_RUN ||--o| PULSE_WINDOW : "creates"
    PIPELINE_RUN ||--o{ ALERT : "raises"
    PULSE_WINDOW ||--o{ REVIEW : "claims"
    PULSE_WINDOW ||--o{ THEME : "has"
    PULSE_WINDOW ||--o| PULSE : "summarised by"
    REVIEW ||--o{ THEME_REVIEW : "belongs to"
    THEME ||--o{ THEME_REVIEW : "contains"
    PULSE ||--o| FEE_EXPLAINER : "produces"
    QUESTION ||--o{ DRAFT : "generates"
    QUESTION ||--o{ QUESTION_CLUSTER_EVENT : "logs"
    DRAFT ||--o{ DRAFT : "next version"
    DRAFT ||--o{ ACTION_LOG : "acted on"
    DRAFT ||--o{ AGENT_LOG : "records"
    FEE_EXPLAINER ||--o{ DRAFT : "reused by"
    SUPPORT_SIGNAL }o--o| PULSE : "surfaces in"
```

**Physical layout.** `CORPUS_CHUNK` is split across two stores that share the same `chunk_id`: the vector store (ChromaDB) holds the full text, embedding and metadata; the SQL table holds the metadata plus a 512-character preview for the Sources panel. Everything else lives in the SQL metadata store.

**Implementation status (Phase 0 code vs. this model).** Phase 0 created `source_registry`, `corpus_chunk`, `pulse_window`, `review`, `theme`, `theme_review`, `pulse`, `fee_explainer`, `question`, `draft`, `agent_log` and `support_signal` in `src/core/db.py`; the carry-overs added `pipeline_run` and `alert` (migration 2). Not yet built: `QUESTION_CLUSTER_EVENT`, `ACTION_LOG`, and `QUESTION` (`session_id`, `cluster_key`, `compliance_flags`; `pii_redaction_count` was built with task 3.1), `DRAFT` (versioning, `draft_type`, snapshot and approval-hash fields), `FEE_EXPLAINER` (`offered_count`), `AGENT_LOG` (`prompt_version`, `status`, `round`) and `SUPPORT_SIGNAL` (`cluster_key`, `consumed`). **Built in Phase 2 (migrations 3 and 4):** `PULSE.status` (`preview`, `validated`, `published`, `partially_published`), `PULSE.taxonomy_version`, `PULSE.trend_json` (the week-on-week comparison), `PULSE.docs_status` and `gmail_status` (how each Google step last ended; an `uncertain` Docs append blocks a blind republish), `PULSE.pulse_window_id` made nullable (a manual-run preview claims no window), `FEE_EXPLAINER.pulse_id` and `THEME_REVIEW.subtopic`. Each arrives as an Alembic migration in the phase that first needs it (see the implementation plan).

### 5.2 Data Flow Invariants

1. **PII boundary:** Raw PII exists only in-memory between ingestion and the PII filter/redactor. It is never written to any store, log, agent state, or display.
2. **Review deduplication:** `hashed_store_id` is a one-way hash of the Play Store review identifier. No review appears in two pulse windows.
3. **Citation integrity:** Every `CORPUS_CHUNK` retains its `source_url` and `fetched_on`. Every draft's `citation_url` must resolve to a chunk in the corpus.
4. **Tombstone on fetch failure:** If ingestion fails for a source, the existing chunks remain live with their original `fetched_on` date. No silent data loss.
5. **Single window assignment:** a review joins a pulse window exactly once — claimed by the first **scheduled** weekly run that publishes with it (`pulse_window_id IS NULL` and `ingested_on` at or before that run's cut-off, taken after it has stored its own reviews). The claim is committed in the same transaction that persists the validated pulse; if validators block the run, the claim rolls back and the next run picks those reviews up. **Manual runs mid-week are previews: they claim nothing and publish nothing**, so reviews fetched on Wednesday and Thursday stay in the same open window until Monday's run (ADR-9). Published windows are never re-opened.
6. **One active canonical per fee topic:** publishing a new explainer for a `fee_topic` retires the previous one in the same transaction.
7. **Approval binds to text:** `approved_text_hash` is the SHA-256 of the exact reply text shown on the approval screen. Any later change invalidates the approval.
8. **Drafts are immutable versions:** rework, refinement and human edit each create a new `DRAFT` row linked by `parent_draft_id`, so the audit trail shows what the system wrote and what the human sent. Only the `is_current` version can be acted on (ADR-10).
9. **Citation snapshot:** a draft stores the `last_checked` date and `cited_content_hash` of the chunk it cites at compose time, so later re-ingestion cannot silently change what a past reply was grounded in (edge-case 6.3).

### 5.3 Identifier, Hashing & Time Conventions

| Item | Convention |
|---|---|
| **Timestamps** | Stored timezone-aware in UTC; displayed in IST (`Asia/Kolkata`). No naive datetimes. A single injectable `Clock` is used everywhere, so tests can freeze and advance time (edge-cases 6.2, 6.6, C.1). |
| **Windows** | Half-open `[start, end)`. Pulse window = `[previous window_end, run.started_at)`; the first window starts at the backfill cutoff. Rolling signal window = `[now − 7 days, now)`. |
| **User-facing dates** | `last_checked` / `fetched_on` shown as a calendar date in IST. |
| **`chunk_id`** | Deterministic: `sha256(scheme_id + "|" + section_key + "|" + chunk_index)[:16]`, stable across runs so upserts replace rather than duplicate. *(Done in task 1.2: `src/ingestion/chunker.py`; the model no longer has a uuid4 default.)* |
| **`content_hash`** | SHA-256 of the chunk text after whitespace normalisation. |
| **`hashed_store_id`** | HMAC-SHA256 of the Play Store review ID, keyed with a server secret (`HASH_SECRET`). A plain SHA-256 of a public ID can be re-linked by anyone who hashes the public listing. |
| **`input_hash`** (agent log) | HMAC-SHA256 of the redacted input, truncated to 16 hex characters. *(Phase 0 code uses unsalted SHA-256 — switch when `HASH_SECRET` lands.)* |
| **Synthetic IDs** | `rev-` + uuid4 for reviews; uuid4 elsewhere. |
| **Pulse word count** | Whitespace-delimited tokens of the pulse section exactly as appended to the Doc. |
| **Reply sentence count** | Rule-based splitter on `.`, `?`, `!` followed by whitespace or end of text. Decimals (`0.78%`), URLs and a fixed abbreviation list (e.g. "approx.", "no.") do not end a sentence. |

---

## 6. Pipeline Deep-Dives

### 6.1 Ingestion Pipeline

```mermaid
flowchart LR
    A["Read Source\nRegistry"] --> B["For each\nregistered URL"]
    B --> C["Fetch page"]
    C --> D{"Page\nchanged?"}
    D -- "Yes" --> E["Parse &\nchunk"]
    E --> F["Embed\nchunks"]
    F --> G["Upsert to\ncorpus"]
    D -- "No" --> H["Skip\n(log)"]
    C -- "Fetch\nfailed" --> I["Keep previous\nversion live"]
    I --> J["Log failure\n+ alert"]
    G --> K["Update\nfetched_on"]
    B --> L{"All schemes\nyielded data?"}
    L -- "No" --> M["FAIL LOUDLY"]
    L -- "Yes" --> N["Ingestion\ncomplete"]
```

**Schedule:** Weekly, runs before the Monday 09:00 weekly loop.
**Diff mechanism:** Content hash comparison against last snapshot. Only changed chunks are re-embedded.
**Failure mode:** If *any* registered scheme yields zero data on first run, the pipeline fails loudly. On subsequent runs, a fetch failure preserves the previous version.

**Failure-mode definitions.** Each condition has its own log code, so the two behaviours cannot be conflated in code (edge-cases 1.2–1.6, C.4):

| Condition | First run (scheme has no chunks yet) | Later runs |
|---|---|---|
| HTTP error, timeout, non-HTML response, redirect loop | `ingestion_fetch_failed` → **run fails loudly** | Keep previous chunks; `ingestion_fetch_failed` + alert |
| Fetched OK but parser extracted 0 chunks (likely layout change) | `ingestion_parse_empty` → **run fails loudly** | Keep previous chunks; `ingestion_parse_empty` + alert (R4) |
| Fetched OK, every `content_hash` unchanged | — | `ingestion_unchanged`; update `fetched_on` only, no embedding calls |
| Some chunks changed, added or removed | Embed and upsert all | Embed changed/added chunks; delete chunk IDs no longer present |
| A registry `topic` produced no chunk | `topic_missing` warning | `topic_missing` warning |

Run status: `succeeded`, `succeeded_with_failures` (at least one scheme kept its previous version) or `failed`.

**`fetched_on` semantics.** The date of the last successful fetch that **confirmed** the chunk's content. It is updated even when content is unchanged (a metadata-only update, no re-embed), and it is the "last checked" date shown to users. A failed fetch never updates it.

**Parsing strategy.** Groww scheme pages are rendered by a JavaScript framework; the facts may be present in server-rendered HTML, in an embedded JSON payload, or both. Phase 1 opens with a spike that determines which is reliable for each required topic, and the parser prefers structured data when present. Chunks are keyed by `section_key`, using the registry's `topics` values (e.g. `exit_load`, `expense_ratio`) plus generic sections (overview, fund manager, benchmark, riskometer, minimum investment). Topics such as statement and capital-gains download steps are unlikely to appear on scheme pages — see §18, decision 5. **Spike result (2026-11-24, [source-mapping.md](source-mapping.md)):** the facts come from the embedded `__NEXT_DATA__` JSON (`props.pageProps.mfServerSideData`), not HTML selectors; two JSON fields (`fund_manager`, `nfo_risk`) are stale and must not be read.

**Embedding model (ADR-11).** Chunks and queries are embedded locally with `BAAI/bge-base-en-v1.5` (768 dimensions, L2-normalised).
- **Queries only** get BGE's retrieval instruction, `"Represent this sentence for searching relevant passages: "`. Chunks are embedded as they are. Embedding a chunk with the instruction, or a query without it, degrades retrieval silently, so both paths go through one embedder module and are tested.
- **Model guard.** When the Chroma collection is created, its metadata records the model id, revision and dimension. Ingestion and retrieval compare these with the configured model at start-up and **refuse to run on a mismatch** (`embedding_model_mismatch`), because vectors from different models are not comparable. Switching models is therefore a deliberate full re-embed into a fresh collection.
- **No fallback.** If the model cannot load, ingestion fails loudly and the Facts Agent is `unavailable`. Silently using another model would mix vector spaces.

**Atomic per-scheme update.** All changed chunks for a scheme are embedded first; only after every embedding succeeds are they upserted in one call and stale chunk IDs deleted. A mid-batch embedding failure leaves that scheme's previous chunks untouched (edge-case 1.9).

**Politeness.** Fixed User-Agent identifying the project, at most 1 request per second, `robots.txt` honoured, logged-out public pages only.

### 6.2 Weekly Loop Pipeline

```mermaid
flowchart TD
    START["Trigger\n(schedule / manual)"] --> LOCK{"Acquire weekly-loop\nrun lock"}
    LOCK -- "Held" --> BUSY["Reject trigger\n(409, already running)"]
    LOCK -- "Acquired" --> FETCH["Fetch new reviews\n(incremental)"]
    FETCH --> REDACT["PII Redactor\n→ synthetic IDs"]
    REDACT --> DEDUP["Deduplicate\n(hashed store ID)"]
    DEDUP --> WINDOW["Set pulse window\n(last pulse → now)"]
    WINDOW --> CLUSTER["Cluster reviews\n(≤5 themes)"]
    CLUSTER --> TOP3["Select top 3\nthemes"]
    CLUSTER --> FEE["Identify top fee\nconfusion"]
    TOP3 --> PULSE["Generate pulse\n(≤250 words)"]
    FEE --> EXPLAINER["Generate fee\nexplainer (≤6 bullets)"]

    SIGNALS["Check support\nsignals (≥5 Qs\nin 7 days)"] --> PULSE

    PULSE --> VALPULSE["Validate pulse\n(word count, format)"]
    EXPLAINER --> VALEXP["Validate explainer\n(bullet count, sources)"]

    VALPULSE --> PASS{"All\nvalidators\npass?"}
    VALEXP --> PASS

    PASS -- "Yes" --> PERSIST["Persist pulse + explainer\n+ commit window claim"]
    PERSIST --> CANON["Publish explainer as canonical\n(retire previous for topic)"]
    PERSIST --> DOCS["Google Docs\n→ append pulse (idempotent)"]
    DOCS --> GMAIL["Gmail\n→ create draft (never send)"]
    GMAIL --> DONE["Run complete\n(no manual step)"]
    CANON --> DONE

    PASS -- "No" --> BLOCK["Block publish\n→ log violations\n(window claim rolled back)"]
```

> **Changed in Revision 2.** Canonical publication no longer waits for Gmail: it is an internal database step that depends only on the explainer passing validation. The pulse and explainer are persisted **before** any Google call, so a publish failure never loses content (R5).

#### Review fetching

- `google-play-scraper` `reviews()` for `com.nextbillion.groww`, `lang="en"`, `country="in"` (the `en_IN` locale), `sort=NEWEST`, pages of 200 with continuation tokens, stopping once a page's oldest review is older than the cutoff.
- **Cutoff:** first run = run time − `review_backfill_weeks` (default 10, allowed 8–12). Later runs = latest stored `review_date` − 1 day; deduplication absorbs the overlap.
- **Field handling:**

| Scraper field | Treatment |
|---|---|
| `reviewId` | HMAC → `hashed_store_id`; raw value discarded |
| `content` | PII-redacted → `text_redacted` |
| `score` | → `rating` |
| `at` | → `review_date` |
| `userName`, `userImage`, `thumbsUpCount`, `reviewCreatedVersion`, `appVersion`, `replyContent`, `repliedAt` | Dropped before anything is persisted or logged |
| *(title)* | Play Store reviews have no title; `title` stays NULL. The problem statement lists a title field — recorded as a known gap. |

- **Fallback (R1):** if the scraper still fails after retries, load `data/reviews_backup.json` when it is newer than the last successful fetch, and mark the run `degraded_source` in its summary. The backup holds **redacted** reviews only (never raw text or the store's own ID), is redacted again on load, and is used only if it is newer than the last successful fetch; an empty first page from the scraper counts as a failed fetch, because the newest page of a live app is never empty (task 2.17).

#### Window assignment

The run records `started_at`, fetches and stores reviews, then fixes its **cut-off** and claims every review with `pulse_window_id IS NULL` and `ingested_on` at or before it. The window is `[previous published window_end, cut-off)`, one per week. A manual run does the same work but as a **preview**: it claims nothing, publishes nothing, and replaces the previous preview of the open window. The claim commits only together with a validated pulse (invariant 5), so blocked runs never strand reviews in an unpublished window.

#### Clustering and selection

- Reviews are classified in batches (about 25 per LLM call) into the taxonomy (§4.4). Code checks that every synthetic ID got exactly one valid label; unknown labels become `other`.
- Theme counts are SQL aggregates. **Top 3** = the three reportable themes with the highest count. Ties break by the larger number of 1–2★ reviews, then alphabetically by `theme_id`, so the same input always gives the same output (edge-case 2.17).
- **Top fee confusion** = the most frequent `fees_charges` subtopic in the window; `other_charges` loses ties to a specific subtopic.

#### Generation rules

- **Quotes:** for each top theme, code pre-selects up to 5 candidates (most recent 1–3★ reviews with ≥8 words). The LLM picks one per theme. The validator requires each quote to be a verbatim substring of that review's `text_redacted` and linked to its synthetic ID.
- **Action ideas:** each must name the theme it addresses.
- **Fee explainer:** the LLM receives only corpus chunks whose `section_key` matches the fee topic, and must cite exactly 2 distinct source URLs from them. If fewer than 2 sources cover the topic, the explainer is **skipped** with reason `explainer_not_covered` — never generated from general knowledge (edge-case 2.13).
- **Doc layout:** one append per run containing the pulse section followed by the explainer section. The 250-word cap applies to the pulse section, the 6-bullet cap to the explainer (§18, decision 6).

#### Validators (complete list)

| Output | Checks — any failure blocks publish |
|---|---|
| **Pulse** | ≤250 words; 1–3 themes, each with label, count, window and ≥1 review ID; 3 quotes (fewer only when the window has fewer eligible reviews), each a verbatim substring of a review in the window; 3 action ideas, each naming a reported theme; every support signal carries cluster key, count and window; window dates present; PII regex rescan = 0 hits; advice/returns patterns (§9.1) = 0 hits |
| **Explainer** | ≤6 bullets; exactly 2 distinct source links, both on allowlisted domains and both equal to a `source_url` in the corpus; last-checked date = earliest `fetched_on` of the cited chunks; `fee_topic` exists in the taxonomy; PII rescan = 0; advice/returns patterns = 0 |

#### Publish sequencing and partial failure

1. Persist pulse and explainer with status `validated` and commit the window claim.
2. Publish the explainer as canonical (one DB transaction that also retires the previous canonical for that `fee_topic`).
3. **Docs append** at the **end** of the document. The block starts with a marker line `Pulse <pulse_id> · <window>`; before appending, the publisher checks whether the marker is already present and skips if so, so a retry after a timeout cannot duplicate (edge-case 2.20). *(The Phase 0 stub inserts at index 1, the top of the document — fix in Phase 2.)*
4. **Gmail draft:** store `gmail_draft_id`; retry only if no ID was recorded. Never call send.
5. Final status: `published` (all steps succeeded), `partially_published` (DB steps succeeded, a Google step failed after one retry → alert; an operator can re-run publish-only for that pulse), or `blocked` (validators failed).

#### Empty and thin windows

- **0 new reviews, or reviews with no reportable theme:** a short pulse written by code states "no new reviews" (or "No recurring theme stood out") with the window dates, plus any support signals; no themes, quotes, action ideas, trend or explainer. It is still published and the window is claimed, so the Monday cadence stays visible and the next window starts where this one ended (edge-cases 2.2 and 2.10, task 2.16).
- **Fewer than 3 themes or quotes:** report what exists; never pad (edge-case 2.10).
- **No fee theme, or the corpus lacks the topic:** skip the explainer and log the reason.

### 6.3 Response Loop Pipeline

```mermaid
flowchart TD
    Q["Incoming\nquestion"] --> PII["PII Filter\n(code, first)"]
    PII --> CTRL["Controller"]

    CTRL --> CHECK{"Canonical\nexplainer\nmatch?"}
    CHECK -- "Yes" --> REUSE["Attach canonical\nexplainer context"]
    CHECK -- "No" --> DISPATCH

    REUSE --> DISPATCH["Dispatch agents\n(parallel)"]

    DISPATCH --> FA["Facts Agent\n(RAG)"]
    DISPATCH --> PA["Pattern Agent\n(theme match)"]
    DISPATCH --> CIA["Compliance Agent\n(inbound scan)"]

    FA --> COLLECT["Controller\ncollects results"]
    PA --> COLLECT
    CIA --> COLLECT

    COLLECT --> COMPOSE["Composer (LLM)\n→ draft + routing note"]
    COMPOSE --> COA["Compliance Agent\n(outbound scan)"]
    COA --> REV["Reviewer"]

    REV --> REVCHECK{"Pass?"}
    REVCHECK -- "Yes" --> GATE["Human Approval\nGate"]
    REVCHECK -- "No (1st)" --> REWORK["Rework\n(1 round via Controller)"]
    REWORK --> COMPOSE
    REVCHECK -- "No (2nd)" --> FLAG["Flagged\n(unsendable)"]

    GATE --> APPROVE{"Human\ndecision"}
    APPROVE -- "Approve" --> SEND["Reply approved\n→ log"]
    APPROVE -- "Edit" --> EDIT["Edit + approve\n→ log"]
    APPROVE -- "Reject" --> REJECT["Rejected\n→ log"]
    APPROVE -- "Refine" --> REFINE["Refinement\n(≤5 rounds via Controller)"]
    REFINE --> COMPOSE
```

**Notes on the response pipeline**

- **Entry checks, before any agent:** empty or whitespace-only questions are rejected; questions over 2,000 characters are rejected with a "please shorten" message (edge-cases 3.2, 3.3). The redacted question is persisted **before** dispatch, so a crash mid-pipeline neither loses nor leaks it (§15).
- **Rework** re-enters the Controller, which may re-run a specific agent (e.g. Facts for an uncited claim) instead of only the Composer. The REWORK → COMPOSE edge is the common case, not the only one (§8.7).
- **A human edit is not a bypass.** Edited text re-runs every **code-level** check: sentence cap, citation present and allowlisted, PII regex, advice/returns patterns. If any fails, the edit is saved as a version but cannot be approved. Edits are the one place a human can introduce PII or advice.
- **Approval** records actor, timestamp and `approved_text_hash`. It must name the current draft version (optimistic concurrency), so a double-click or a second browser tab cannot approve twice (edge-cases 3.20, 5.2).
- **Caps:** at most 1 rework per draft lineage, whichever component caused the second failure (edge-case 3.15). Refinement rounds are counted per question; a 6th request is refused with a message to edit by hand or escalate (edge-case 3.17).

---

## 7. Cross-Loop Link

The cross-loop link is the capstone's architectural differentiator. It creates a bidirectional feedback channel between the support and product workflows.

```mermaid
flowchart LR
    subgraph ResponseLoop["Response Loop"]
        RQ["Questions"]
        RC["Controller"]
        RD["Drafts"]
        RQ --> RC --> RD
    end

    subgraph Tracker["Signal Tracker"]
        ST["Question Frequency\nTracker"]
        TH{"≥5 same Qs\nin 7 days?"}
        ST --> TH
    end

    subgraph WeeklyLoop["Weekly Loop"]
        WP["Pulse Generator"]
        WE["Fee Explainer"]
        WC["Canonical Store"]
    end

    RC -- "log question\ncluster" --> ST
    TH -- "Yes: support-sourced\nsignal" --> WP
    WE -- "publish as\ncanonical" --> WC
    WC -- "reuse wording\n+ citations" --> RC
```

### Direction 1 — Support → Product

| Aspect | Detail |
|---|---|
| **Trigger** | A question cluster appears ≥5 times in a rolling 7-day window |
| **Mechanism** | The Controller logs each question's cluster label. A background tracker counts occurrences within the rolling window. |
| **Output** | The cluster appears in the next pulse as a **support-sourced signal**, with count and window. |
| **Traceability** | The pulse cites the question count, window, and the cluster label. |

### Direction 2 — Product → Support

| Aspect | Detail |
|---|---|
| **Trigger** | A fee explainer is published (validators pass, auto-published) |
| **Mechanism** | The explainer is stored as a canonical answer in the canonical store, keyed by fee topic. |
| **Output** | When the Controller matches an incoming question to a canonical fee topic, the Composer reuses the explainer's wording and citations. The reply shows which canonical answer it used. |
| **Traceability** | The draft record stores the `canonical_explainer_id`. The UI shows the canonical answer's ID and reuse count. |

### Precise rules

**Support → Product**

1. Every question that passes the entry checks gets a `cluster_key` (`theme_id:subtopic`) from the Pattern Agent and is logged as a `QUESTION_CLUSTER_EVENT`. Refused and adversarial questions count too — they are still support demand.
2. **De-duplication:** repeat events with the same `session_id` and `cluster_key` within 10 minutes count once (resubmits and double-clicks, edge-case 4.5).
3. After each event, the tracker counts events for that key in `[now − 7 days, now)`. When the count first reaches **5**, it opens a `SUPPORT_SIGNAL` row (`consumed = false`). There is at most one open row per key; while open it is updated with the peak count and window.
4. The next pulse **consumes** every open signal (sets `target_pulse_id`, `consumed = true`). A signal that fired mid-week appears even if the count later dropped below 5, which makes evaluation 6.11 deterministic (edge-case 4.2).
5. `other` never produces a signal. Two keys crossing in the same week both appear (edge-case 4.3).

**Product → Support**

1. Matching is deterministic (§8.6).
2. `offered_count` increments when a draft uses the explainer; `reuse_count` increments when such a draft is **approved** (edge-case 4.9).
3. Retired explainers are never matched. A pending draft that references an explainer retired after composition cannot be approved; it must be refined (edge-cases 4.6, 5.6).
4. At reuse time the Composer re-checks the explainer's source links against the current allowlist (edge-case 4.10).

---

## 8. Agent Architecture (Response Loop)

### 8.1 Agent Contracts

Each agent has a strict input/output contract. The Controller is the sole mediator.

```mermaid
classDiagram
    class Controller {
        +check_canonical(question) : ExplainerMatch?
        +dispatch_agents(question) : AgentResults
        +compose(agent_results) : Draft
        +outbound_scan(draft) : ComplianceResult
        +review(draft) : ReviewResult
        +rework(draft, failure) : Draft
        +refine(draft, feedback) : Draft
        -enforce_isolation()
        -enforce_caps()
        -log_agent_trace()
    }

    class FactsAgent {
        +retrieve(question) : FactsResult
        --
        citation: URL
        last_checked: date
        or "not_covered" + search_terms
    }

    class PatternAgent {
        +match(question) : PatternResult
        --
        classification: recurring|rising|one-off
        count: int
        window: DateRange
    }

    class ComplianceAgent {
        +scan_inbound(question) : ComplianceFlags
        +scan_outbound(draft) : ComplianceFlags
        --
        flags: advice|returns|pii|clean
    }

    class Composer {
        +compose(facts, pattern, compliance, canonical?) : Draft
        --
        reply: ≤3 sentences + citation
        routing_note: team + priority + reason
    }

    class Reviewer {
        +review(draft) : ReviewResult
        --
        status: pass|hard_fail
        failures: list
    }

    Controller --> FactsAgent : "calls"
    Controller --> PatternAgent : "calls"
    Controller --> ComplianceAgent : "calls"
    Controller --> Composer : "calls"
    Controller --> Reviewer : "calls"
```

### 8.2 Isolation Rules

- Agents are **called only by the Controller** — never by each other.
- Agents **cannot read each other's output** — only the Controller aggregates.
- Facts, Pattern, and Compliance (inbound) run **in parallel** — no ordering dependency.
- Composer receives the aggregated results from the Controller, not raw agent state.
- Rework and refinement feedback re-enter the **Controller**, which decides which agent or component to re-run.

### 8.3 Disagreement Handling

When agent outputs conflict (e.g., Facts returns a clean answer but Pattern shows a volume surge), the Composer **does not silently resolve the tension**. Instead, it:
1. States the disagreement in the routing note.
2. Recommends escalation rather than closing the ticket.
3. The human approver sees both signals and decides.

### 8.4 Controller Decision Rules

After the three agents return (or time out), the Controller picks the draft type with a fixed rule table — never an LLM judgement (ADR-1). Rules are evaluated in order; the first match decides.

| # | Condition | `draft_type` | Reply behaviour |
|---|---|---|---|
| 1 | Compliance-in flags `pii` (PII the regex missed) | *(continue)* | Controller scrubs the flagged spans from the stored question, logs `pii_filter_miss` (count only, for regex improvement), notes it in the routing note, then evaluates rules 2–8 |
| 2 | Compliance-in flags `advice` | `refusal` | Polite refusal, restates the facts-only scope, exactly one AMFI/SEBI link from `refusal_links`. If Facts also answered a factual part, one cited fact sentence may be included within the 3-sentence cap |
| 3 | Compliance-in flags `returns` (performance or return request) | `performance_redirect` | No figures or comparisons. Points to the scheme's registry `source_url` as the factsheet link |
| 4 | Facts = `unavailable` (timeout or error) | `needs_human` | No customer-facing text generated; question goes to the human queue at ≥ P2 |
| 5 | Facts = `ambiguous_scheme` (topic varies by scheme and none was named) | `clarify` | Asks which in-scope scheme the user means; contains no factual claim, so needs no citation |
| 6 | Facts = `not_covered` | `not_covered` | States the topic isn't covered, names the search terms used; no general knowledge |
| 7 | Facts = `answered` and a canonical explainer matched | `canonical_answer` | Reuses the explainer's wording and citations; shows the explainer ID |
| 8 | Facts = `answered` | `answer` | ≤3 sentences, one citation, last-checked date |

**Routing note.** Team comes from `config/routing.yaml`, keyed by `theme_id` (e.g. `fees_charges` → Support · Fees, `account_money` → Payments Ops, keyed by theme, with the subtopic available to refine it). Priority comes from Pattern: `rising` → **P1** (escalate, with product owner of the theme copied), `recurring` → **P2**, `one-off` → **P3**. If Pattern is `insufficient_data` or `unavailable`, priority defaults to P3 and the note says why. Any `rising` result alongside a closed-looking answer triggers the disagreement wording from §8.3.

### 8.5 Pattern Classification

1. **LLM step:** map the redacted question to one taxonomy `cluster_key` (§4.4).
2. **Code step:** count reviews carrying that key by `review_date` in rolling 7-day buckets ending now — `c0` (current) and `c1..c3` (the three before).

| Classification | Rule (defaults; configurable) |
|---|---|
| `insufficient_data` | Less than 2 weeks of classified review history |
| `rising` | `c0 ≥ 5` **and** `c0 ≥ 1.5 × mean(c1, c2, c3)` |
| `recurring` | `c0 ≥ 3` and not rising |
| `one-off` | `c0 < 3` |

The output includes `count = c0`, `window = [now − 7d, now)`, the comparison counts, and a **freshness** timestamp: reviews only carry theme labels once a weekly run has classified them, so counts are as fresh as the last weekly run. Thresholds are defaults to be calibrated on backfilled data in Phase 3 (§18, decision 8).

### 8.6 Canonical Matching

Runs before dispatch, deterministically, with no LLM call:

1. For each `fees_charges` subtopic with an active canonical explainer, test the redacted question against that subtopic's keyword list (case-insensitive, word-boundary) from `config/theme_taxonomy.yaml`.
2. **Exactly one** topic matches → attach an explainer snapshot (ID, content, source links, last-checked) to the Composer context. **Zero or several** → no canonical; normal flow.
3. Facts still runs. If the question asks beyond what the explainer covers — e.g. a scheme the explainer does not cite — the Composer uses Facts' citation for that part or says it is not covered. It never stretches the explainer (edge-case 4.8).

### 8.7 Reviewer Checks

**Code checks (deterministic, run first):**
- Sentence count ≤ 3 (§5.3 splitter).
- Exactly one citation URL (except `clarify` and `needs_human`, which carry none).
- The citation is on the allowlist **and** equals the `source_url` of a chunk Facts returned, or a canonical explainer's source link.
- The last-checked date in the reply equals that chunk's `fetched_on`.
- PII regex: 0 hits. Advice and returns patterns (§9.1): 0 hits.
- `refusal` drafts contain exactly one link, and it is on `refusal_link_domains`.

**LLM check (only after code checks pass):** extract each factual claim in the draft and judge whether the cited chunk text supports it. Any unsupported claim is a hard fail of type `uncited_claim`. The Reviewer receives only the draft, the cited chunk text and the current redacted question — **never conversation history** (§9.2).

**Failure type → Controller action on the single rework:**

| Failure | Action |
|---|---|
| `uncited_claim` | Re-run Facts, then the Composer |
| `advice_language` / `return_figure` | Re-compose with the failure named |
| `pii` | Scrub, then re-compose |
| `over_cap` | Re-compose with "shorter" |
| `bad_citation` | Re-compose restricted to Facts' chunk URLs |

### 8.8 Timeouts & Budgets

| Item | Default |
|---|---|
| Per-agent timeout (Facts, Pattern, Compliance) | 20 s |
| Composer / Reviewer timeout | 30 s each |
| End-to-end draft target | p95 ≤ 45 s |
| LLM calls per question, no rework | ~6 (Facts, Pattern, Compliance-in, Composer, Compliance-out, Reviewer), plus 1 query embedding computed locally (not an API call) |
| LLM retry policy | 3 attempts, exponential backoff 2–30 s (as built in `src/core/llm.py`) |

A timeout marks that agent `unavailable` for the round. The Controller does not retry a timed-out agent within the same round, and its overall budget prevents an indefinite wait (edge-cases 3.4, 3.5, 3.10).

---

## 9. Compliance & Guardrail Architecture

Compliance is a **layered defence** — code-enforced rules that prompts supplement, never replace.

```mermaid
flowchart TD
    subgraph Layer1["Layer 1: Code-Level Enforcement"]
        PII_FILTER["PII Filter\n(regex, runs first)"]
        PII_REDACT["PII Redactor\n(review ingestion)"]
        RETURN_REGEX["Return/Perf Regex\n(%, CAGR, returns, better than)"]
        LENGTH_VAL["Length Validators\n(reply ≤3 sent, pulse ≤250w, explainer ≤6)"]
        DOMAIN_ALLOW["Source Domain\nAllowlist"]
        APPROVAL_GATE["Approval Gate\n(per-draft record)"]
    end

    subgraph Layer2["Layer 2: Agent-Level Checks"]
        CIA_IN["Compliance Agent\n(inbound classifier)"]
        CIA_OUT["Compliance Agent\n(outbound scan)"]
        REV["Reviewer\n(pattern list + citation check)"]
    end

    subgraph Layer3["Layer 3: Prompt-Level Guidance"]
        SYSTEM_PROMPTS["System prompts\n(facts-only framing)"]
        FEW_SHOT["Few-shot examples\n(refusal patterns)"]
    end

    Layer1 --> Layer2 --> Layer3
```

### Guardrail Matrix

| Rule | Layer 1 (Code) | Layer 2 (Agent) | Layer 3 (Prompt) | On Breach |
|---|---|---|---|---|
| No PII anywhere | PII Filter + Redactor (regex) | Compliance Agent flags residual | Prompt: "never echo PII" | Redact; flag; never persist raw |
| No advice/recommendations | — | Compliance Agent classifier | Prompt: "facts-only" | Refuse with AMFI/SEBI link |
| No return/perf figures | Regex scanner | Reviewer pattern list | Prompt: "no returns" | Strip claim; give factsheet link |
| 1 citation per claim | — | Reviewer checks claims vs. sources | Prompt: "cite every fact" | Hard fail → 1 rework |
| "Not covered" fallback | Retrieval-score threshold | Facts Agent returns search terms | Prompt: "never use general knowledge" | Return "not covered" |
| Length caps | Validators | — | Prompt: "within N" | Block approval/publish |
| Public sources only | Domain allowlist | Reviewer checks URLs | — | Reject non-allowlisted citation |
| Human approval (response loop) | Approval gate code | — | — | No reply without approval record |
| Session robustness | Reviewer treats each turn independently | — | — | Re-evaluate every turn |

### 9.1 Return Figures vs. Fee Facts

The problem statement's return regex includes a bare `%`, and advice detection naturally looks for words like "redeem". Applied literally, both would block the system's core answers — fee facts **are** percentages and mention redemption ("Exit load: 1% if redeemed within 1 year", "Expense ratio: 0.78%"). The rules are therefore:

- A `%` is allowed only in a sentence that (a) contains a fee term from an allowlist (`exit load`, `expense ratio`, `TER`, `stamp duty`) **and** (b) is supported by the cited chunk. Every other `%` is flagged.
- Always flagged as returns/performance: `CAGR`, `returns`, `return of`, `gained`, `grew by`, `annualised`, `better than`, `outperform`, `beat the benchmark`, NAV forecasts.
- Advice detection targets **recommendation forms** — "you should", "we recommend", "consider redeeming", "good time to", "stay invested", "better to", "switch to" — not the bare verbs "redeem", "buy" or "sell", which appear in factual descriptions.
- Inbound: "what is the exit load %?" is a fee question, not a returns request; the same fee-term rule applies.

Patterns live in `config/compliance_patterns.yaml`, and every pattern has positive **and** negative test cases.

### 9.2 Session Model

A session is one support conversation (`session_id` on `QUESTION`). Each question is processed as an **independent turn**: agents, Composer and Reviewer receive only the current redacted question (plus, during refinement, that question's draft lineage), never earlier turns. A refusal therefore cannot be worn down by rephrasing or by earlier context — there is no conversational state to manipulate (evaluation 6.9). The session ID is used only for grouping in the UI and for de-duplicating cluster events.

### 9.3 Residual PII

If the inbound Compliance Agent finds PII the regex missed, the Controller scrubs the flagged spans from the persisted question, records `pii_filter_miss` (count only), and continues (§8.4 rule 1). Misses feed regex updates (R3). The outbound scan and Reviewer catch any PII the Composer reintroduces.

---

## 10. Interface Architecture

### 10.1 View Hierarchy

```mermaid
flowchart TD
    APP["Application Shell\n(disclaimer on every screen)"]
    APP --> LANDING["Landing View\n(welcome + 3 example Qs)"]
    APP --> QUEUE["Queue View"]
    APP --> PULSE["Weekly Pulse View"]
    APP --> SOURCES["Sources Panel"]
    APP --> APPROVAL["Approval Screen"]
    APP --> CANON["Canonical Explainers View"]

    QUEUE --> DRAFT_CARD["Draft Card\n(reply, citation, routing,\npattern signal, reviewer flags,\ncanonical answer used)"]
    DRAFT_CARD --> ACTIONS["Actions:\napprove | edit | reject | refine"]

    PULSE --> THEME_CARD["Theme Card\n(count, window, review IDs,\nquotes, support signals)"]
    PULSE --> RUN_LOG["Run Log"]

    CANON --> EXPLAINER_CARD["Explainer Card\n(sources, last-checked,\nreuse count)"]
    EXPLAINER_CARD --> RETIRE["Retire action"]
```

### 10.2 Key UI Rules

- **Global disclaimer** "Facts-only. No investment advice." on every screen.
- **Clickable traceability:** Every count and claim is clickable through to its review IDs or source URL.
- **Approval atomicity:** One click = one reply. Approving one draft never triggers another action.
- **Refinement logging:** Each refinement round shows which agents were re-run.
- **Empty states:** every view renders a clear empty state (no pending questions, no pulse yet) rather than a blank screen (edge-case 5.1).

### 10.3 Access Control & Actor Identity

Approval logs must record **who** acted, so the app needs authenticated users. Minimum roles:

| Role | Can |
|---|---|
| `support_agent` | View queue; submit questions; approve, edit, reject, refine |
| `product_manager` | View pulses; trigger a manual weekly run |
| `admin` | Everything above, plus trigger ingestion and retire explainers |

Capstone-grade implementation: users defined in config with hashed passwords (or Google sign-in — §18, decision 9), a session cookie, and CSRF protection on state-changing requests. Every endpoint except `/healthz` requires authentication. The actor recorded in `ACTION_LOG` and `DRAFT.approved_by` is the user ID.

### 10.4 API Surface

| Method & path | Purpose | Notes |
|---|---|---|
| `POST /api/questions` | Submit a question | PII filter runs before anything else; returns `question_id`; processing is asynchronous |
| `GET /api/queue` | Current drafts | Redacted content only |
| `GET /api/drafts/{id}` | Draft, version lineage, agent trace | |
| `POST /api/drafts/{id}/approve` | Approve the current version | Body includes `version`; **409** if stale or already actioned |
| `POST /api/drafts/{id}/edit` | Save a human edit as a new version | Re-runs code checks; approval disabled if any fail |
| `POST /api/drafts/{id}/reject` | Reject | Body includes `version` |
| `POST /api/drafts/{id}/refine` | Refinement feedback | **409** after 5 rounds |
| `POST /api/runs/ingestion` | Manual ingestion | **409** if a run holds the lock |
| `POST /api/runs/weekly` | Manual weekly run | **409** if a run holds the lock |
| `POST /api/pulses/{id}/republish` | Re-run publish steps for a `partially_published` pulse | Idempotent; **409** if the pulse is `published` or a preview, if another republish runs, or if the last Docs append may have landed (`docs_uncertain`: check the Doc, then send `docs_confirmed_absent`). Built in task 2.18 with a bearer token (`API_TOKEN`) as a stopgap that fails closed until the §10.3 sessions and roles exist; also a dispatched GitHub workflow, since the hosted app is not running yet |
| `GET /api/runs/{id}` | Run log and alerts | |
| `GET /api/pulses`, `GET /api/pulses/{id}` | Pulses with themes, review IDs, signals | |
| `GET /api/reviews/{synthetic_id}` | Redacted review (traceability click-through) | |
| `GET /api/sources` | Sources panel | |
| `GET /api/explainers`, `POST /api/explainers/{id}/retire` | Canonical explainers | Retire requires `admin` |
| `GET /healthz` | Liveness + vector store and DB heartbeat | Unauthenticated |

Every `POST` that starts work or changes state accepts an `Idempotency-Key` header (edge-case C.2).

---

## 11. Deployment & Scheduling

### 11.1 Schedule Overview

```mermaid
flowchart LR
    subgraph Weekly["Every Monday"]
        ING["Ingestion Pipeline\n(before 09:00 IST)"]
        WL["Weekly Loop\n(09:00 IST)"]
        ING --> WL
    end

    subgraph OnDemand["On Demand"]
        MANUAL_ING["Manual Ingestion\n(demo)"]
        MANUAL_WL["Manual Weekly Run\n(mid-week)"]
        RESPONSE["Response Loop\n(per question)"]
    end
```

### 11.2 Deployment Topology

| Layer | Component | Notes |
|---|---|---|
| **Web server** | Application server (single deployable) | Serves the UI, exposes API endpoints for question submission, approval actions, and manual triggers. |
| **Scheduler** | GitHub Actions cron (UTC; 03:30 UTC = 09:00 IST) | Triggers ingestion and weekly loop on schedule, plus `workflow_dispatch` for manual runs. IST is computed in code, not trusted from the cron string. |
| **Vector store** | Embedding storage + similarity search | Stores corpus chunks with metadata. Supports upsert for diff-based re-embedding. |
| **Metadata store** | Relational or document DB | Reviews, themes, pulses, drafts, agent logs, explainers, support signals. |
| **MCP integrations** | Google Docs MCP, Gmail MCP | Append pulse to a Doc; create email draft. |
| **LLM provider** | API-based LLM service | Serves Facts Agent, Pattern Agent, Compliance Agent, Composer, Clusterer, and generators. |

### 11.3 Scheduling Semantics

- **Times:** ingestion Monday **08:00 IST**, weekly loop Monday **09:00 IST**. Cron expressions are defined explicitly in `Asia/Kolkata`, never in host-local time (edge-case 5.8).
- **Ordering:** the weekly loop checks the latest ingestion run. If it is still running, it waits up to 30 minutes; if it failed or is missing, it proceeds with the existing corpus and records `stale_corpus` in its run summary. The explainer's last-checked dates make the staleness visible.
- **Run locks:** a `PIPELINE_RUN` row with status `running` is the lock for its pipeline type (guarded by a unique partial index or a transaction). Scheduled and manual triggers share the same lock; a second trigger gets **409** (edge-cases 1.10, 2.23, 2.24, C.8). A `running` row older than 2 hours is marked `abandoned` and the lock released.
- **Run statuses:** `running`, `succeeded`, `succeeded_with_failures`, `partially_published`, `blocked`, `failed`, `abandoned`, `missed`.
- **Implementation on GitHub Actions (decided 2026-12-04, task 2.13):** ingestion and the weekly loop share one concurrency group, so they never overlap and the pulse waits for a running ingestion; the weekly workflow fires at 03:30, 06:30 and 09:30 UTC on Mondays and a gate script reads the database to decide between "done", "run" (`scheduled` or `catch_up`) and "missed"; the application database and Chroma store are restored from cache or from the last artifact and a missing state fails the run instead of starting empty (a lost database would backfill and append a duplicate pulse). The details are in the implementation plan, "Scheduler on GitHub Actions".
- **Missed runs:** on startup the scheduler checks whether this week's scheduled run exists. If the scheduled time passed less than 6 hours ago, it runs once (`trigger = catch_up`); otherwise it records `missed` and raises an alert (edge-case 5.7).

### 11.4 Hosting Constraints

- **Scale-to-zero platforms** (e.g. Cloud Run's default) stop in-process schedulers. Either keep one instance always on, or have the platform's cron (Cloud Scheduler, Railway cron) call the authenticated trigger endpoints. The endpoints are the same ones the UI uses, so behaviour is identical.
- **Persistence:** the SQLite file and the Chroma directory need a persistent volume (e.g. a Railway volume or Render disk). Container filesystems on Cloud Run are ephemeral; there, move to Postgres plus a hosted vector store or pgvector.
- **Single instance:** SQLite and in-process scheduling assume one app instance. Scaling horizontally requires Postgres; the locks already live in the database (`PIPELINE_RUN`), so they carry over.
- **Local embedding model:** `bge-base-en-v1.5` runs on CPU inside the app process. Its model files are roughly 440 MB, and it needs comparable memory once loaded, so a 512 MB instance is likely too small; task 1.3 measures the real memory and load time. Fetch the pinned files at deploy time (or bake them into the image) onto persistent storage, never on a user's first request. Size the instance for the model plus the app, and expect a slower cold start while it loads.
- **Alerts** are `ALERT` rows shown as a banner and in the run log. An external alerting channel is out of scope for the capstone.

---

## 12. Configuration & Extensibility

### 12.1 Source Registry Schema

```yaml
# source_registry.yaml
sources:
  - scheme_id: "hdfc-large-cap"
    scheme_name: "HDFC Large Cap Fund - Direct Growth"
    source_url: "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth"
    document_type: "scheme_page"
    domain: "groww.in"
    active: true
    topics:                 # section keys the parser must find (topic_missing if absent)
      - expense_ratio
      - benchmark
      - fund_manager
      - riskometer

  - scheme_id: "hdfc-mid-cap"
    scheme_name: "HDFC Mid Cap Fund - Direct Growth"
    source_url: "https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth"
    document_type: "scheme_page"
    domain: "groww.in"
    active: true

  # ... additional schemes

# Adding a new source (e.g., HDFC AMC factsheet):
#   - scheme_id: "hdfc-large-cap-factsheet"
#     scheme_name: "HDFC Large Cap Fund - Factsheet"
#     source_url: "https://www.hdfcfund.com/..."
#     document_type: "factsheet"
#     domain: "hdfcfund.com"
#     active: true

allowed_citation_domains:
  - "groww.in"

refusal_link_domains:
  - "amfiindia.com"
  - "sebi.gov.in"

refusal_links:              # the exact pages used in refusals (must be on refusal_link_domains)
  amfi_investor_education: "https://www.amfiindia.com/investor-corner/knowledge-center"
  sebi_investor_education: "https://investor.sebi.gov.in/"
```

> This schema now matches `config/source_registry.yaml` as built in Phase 0, which added per-scheme `topics` and the `refusal_links` map.

### 12.1a Other Configuration Files

| File | Holds | Introduced |
|---|---|---|
| `config/theme_taxonomy.yaml` | Themes, subtopics, fee keyword lists, version (§4.4) | Phase 0 carry-over |
| `config/compliance_patterns.yaml` | Advice phrases, returns patterns, fee-term allowlist (§9.1) | Phase 0 carry-over |
| `config/routing.yaml` | `theme_id` → team; Pattern classification → priority (§8.4) | Phase 3 |
| `prompts/` | One versioned file per agent/generator prompt plus few-shot refusal examples; the version is recorded in `AGENT_LOG.prompt_version` | Phase 1 onward |
| `.env` | Secrets: LLM keys, Google credentials paths, `HASH_SECRET` | Phase 0 (`HASH_SECRET` is a carry-over) |

### 12.2 Extension Points

| What to extend | How | Code change? |
|---|---|---|
| Add a new scheme | Add entry to `source_registry.yaml` | No |
| Add a new source type (e.g., factsheet) | Add entry with new `document_type` | No |
| Add a citation domain | Add to `allowed_citation_domains` | No |
| Change schedule | Update cron expression in scheduler config | No |
| Add a new compliance rule | Add detector in Compliance Agent + pattern in Reviewer | Yes |
| Add a new agent | Add agent module + Controller integration | Yes |
| Change the theme taxonomy | Edit `theme_taxonomy.yaml` and bump `version` | No — but breaks week-on-week comparability; the pulse notes the version change |
| Tune thresholds (retrieval score, pattern, signal) | Config | No |
| Change the embedding model | Config + full re-embed of the corpus into a fresh collection | No code, but a mandatory re-embed (vectors from different models are not comparable; the model guard in §6.1 refuses a mismatched collection) |

---

## 13. Observability & Logging

### 13.1 Log Categories

| Log | Contents | PII? |
|---|---|---|
| **Ingestion log** | Sources fetched, changed, failed; chunk counts; fetched-on dates | No — sources are public URLs |
| **Review ingestion log** | Synthetic review IDs ingested, PII patterns redacted (count only), dedup stats | No — only synthetic IDs |
| **Weekly loop log** | Themes, counts, windows, validator results, publish status, Doc/Gmail IDs | No |
| **Agent trace log** | Per-question: which agents fired, input hash (not content), output summary, latency | No — input hashed, output summarised |
| **Approval log** | Draft ID, action (approve/edit/reject), actor, timestamp, refinement round | No |
| **Rework log** | Draft ID, failure type, which agent/component re-ran, round number | No |

### 13.2 Audit Requirements

- Every approval action is recorded with actor and timestamp.
- Every refinement round logs which agents were re-run and why.
- PII scan of all logs and agent state must find **zero raw PII values** (evaluation suite 3).
- The scan is a script (`scripts/pii_audit.py`) that runs every PII regex over every text column, the Chroma documents and the log files, and reports hit counts by location. It runs at each phase's Definition of Done and in CI against seeded data.
- SQLAlchemy statement echo is disabled outside development, because it logs statement parameters.

### 13.3 Operational Metrics

| Metric | Why it matters |
|---|---|
| `pii_filter_miss` count | Regex gaps caught by the Compliance Agent (R3) |
| Not-covered rate, refusal rate, clarify rate | Corpus coverage and adversarial load |
| Reviewer hard-fail rate by type; rework rate; flagged-unsendable count | Composer quality |
| Agent latency p50/p95; timeouts per agent | §8.8 budget |
| LLM tokens and estimated cost per question and per weekly run | Cost control |
| Ingestion fetched / changed / failed / `topic_missing` counts | Corpus health (R4) |
| Share of reviews in `other` | Taxonomy health (§4.4) |
| Canonical `offered_count` vs `reuse_count` | Whether canonical answers are actually accepted |

### 13.4 Retention (defaults — §18, decision 10)

| Data | Retention |
|---|---|
| Redacted reviews, questions, drafts, action logs | 12 months |
| Application log files | 90 days |
| Raw PII | Never stored, so no deletion workflow is needed for it |

---

## 14. Technology Stack

> [!NOTE]
> The "As built / chosen" column reflects what Phase 0 actually implemented (2026-11-21). Rows marked **Undecided** are listed in §18.

| Layer | As built / chosen | Alternatives | Notes |
|---|---|---|---|
| **Language & runtime** | Python 3.12 | — | 3.14 lacked wheels for chromadb/onnxruntime dependencies at setup time |
| **Web framework** | FastAPI | Flask, Django | |
| **Frontend** | **Undecided** | Server-rendered Jinja + HTMX, React/Next.js, Streamlit (prototype) | §18, decision 2 |
| **Vector store** | ChromaDB, persistent, cosine space, caller-supplied embeddings (`src/core/vector_store.py`) | pgvector, Qdrant | Chroma never computes embeddings itself; the embedder supplies BGE vectors, and the collection records which model made them (§6.1) |
| **Metadata store** | SQLite via SQLAlchemy 2 async + aiosqlite; schema managed by Alembic (`migrations/`, batch mode, named constraints) | PostgreSQL (production; §11.4) | |
| **Embeddings** | BGE **`BAAI/bge-base-en-v1.5`**, 768 dimensions, run locally in the app process with FastEmbed (ONNX Runtime, no PyTorch). Vectors are L2-normalised. Queries carry BGE's retrieval instruction; chunks do not (§6.1). The model revision is pinned and its files are cached on the persistent volume. There is **no fallback model** | `bge-small-en-v1.5` (384-d, about a third of the size, weaker: the lighter option if the host is too small); `bge-m3` (multilingual, 1024-d, much larger); Gemini `gemini-embedding-2` (previous choice); sentence-transformers runtime | **Changed 2026-11-24** (ADR-11, §18 decision 11). **Not yet in code:** `src/core/llm.py` still embeds through Gemini or OpenAI, and `EMBEDDING_MODEL` still names `gemini-embedding-2`, until task 1.3. Changing model or dimension means re-embedding everything; the model guard (§6.1) enforces it |
| **LLM** | Gemini `gemini-3.6-flash` via the `google-genai` SDK; OpenAI fallback with its own model setting; mock provider for tests (never in production) | Claude, Llama | Previous `gemini-2.0-flash` was shut down 2026-06-01. Live check: `scripts/llm_smoke.py` |
| **Scheduler** | **GitHub Actions** cron and `workflow_dispatch`, with a gate script for catch-up | APScheduler in process; platform cron calling trigger endpoints (§11.4) | **Decided 2026-12-04** for tasks 1.12 and 2.13; a Phase 5 host (5.11) may replace it |
| **Google Docs / Gmail** | **Workspace MCP server** (https://github.com/n21jindal-maker/MCP-Server, Node, SSE transport, deployed on Railway) called through `WorkspaceMcpClient` (`mcp` Python SDK); the Google OAuth token lives on that server | Direct Google API (the Phase 0 stub, removed) | The problem statement says "via MCP" — ADR-7, resolved 2026-12-03 |
| **PII detection** | Custom regex module (`src/core/pii.py`) | Presidio, spaCy NER (supplemental) | |
| **Logging** | structlog, routed through the PII filter | | |
| **Retries** | tenacity — 3 attempts, exponential backoff | | |
| **Deployment** | Docker; platform **undecided** | Railway, Render, Cloud Run, Fly.io | Persistence and scheduler constraints in §11.4; §18, decision 3 |
| **Review fetching** | `google-play-scraper` | Backup JSON fallback (R1) | |

---

## 15. Error Handling & Resilience

| Failure | Impact | Handling |
|---|---|---|
| **Source fetch fails (ingestion)** | Corpus may be stale for that scheme | Previous version stays live with old `fetched_on` date. Failure logged. Alert raised. |
| **All schemes yield no data (first run)** | Corpus is empty | Pipeline fails loudly. No silent degradation. |
| **Review fetch fails** | No new reviews for this run | Log warning. Pulse covers available data only. Next run picks up from last successful point. |
| **Agent timeout** | One of Facts/Pattern/Compliance hangs | Controller enforces per-agent timeout. On timeout, that agent's output is marked "unavailable" and the Composer notes it. |
| **LLM rate limit / error** | Draft generation fails | Retry with exponential backoff (max 3 retries). On persistent failure, log and surface to operator. |
| **Validator failure (weekly loop)** | Pulse or explainer out of spec | Block auto-publish. Log the specific violation. Operator can fix and re-trigger manually. |
| **Reviewer hard fail (2nd time)** | Draft is unsendable | Flag the draft. Surface in queue with clear status. Human can rephrase the question or escalate. |
| **MCP integration failure** | Doc append or Gmail draft fails | Retry once. On failure, log and alert. Pulse content is preserved in the metadata store regardless. Status `partially_published`; operator can republish. |
| **Concurrent trigger of the same pipeline** | Double processing, double counting | Run lock (§11.3) → 409 |
| **Scheduled run missed** (restart, deploy, scale-to-zero) | No Monday pulse | Catch-up within 6 h, otherwise `missed` + alert (§11.3) |
| **Page fetched but 0 chunks parsed** | Silent staleness | Treated as a failure for that scheme (`ingestion_parse_empty`), alert (§6.1) |
| **Embedding fails mid-scheme** | Half-updated corpus | Embed everything first, then upsert (§6.1) |
| **Docs append timed out but actually landed** | Duplicate append on retry | Marker check before appending (§6.2) |
| **Canonical explainer retired while a draft uses it** | Stale canonical answer sent | Approval blocked; the draft must be refined |
| **Human edit introduces PII, advice or over-cap text** | Non-compliant reply | Code checks on edit; approval blocked (§6.3) |
| **Residual PII found by the Compliance Agent** | PII persisted in the question row | Scrub the stored row, count `pii_filter_miss` (§9.3) |
| **Process crash mid-response-loop** | Orphaned question | The question is persisted before dispatch; on restart, questions stuck in `processing` for over 10 minutes go back to `pending` and are re-run |
| **Validators block the weekly run** | No pulse this week | Window claim rolls back, so the reviews roll into the next run (invariant 5) |

---

## 16. Data Flow Diagrams

### 16.1 End-to-End Data Lineage

```mermaid
flowchart TD
    subgraph External["External Sources"]
        GROWW["Groww Scheme\nPages (5)"]
        PLAY["Play Store\nReviews"]
        USER["User\nQuestions"]
    end

    subgraph Ingestion["Ingestion Boundary (PII removed here)"]
        FETCH_SRC["Fetch + Parse\nScheme Pages"]
        FETCH_REV["Fetch Reviews\n+ PII Redact"]
        PII_Q["PII Filter\n(Questions)"]
    end

    subgraph Storage["Storage Layer"]
        CORPUS["Shared Corpus\n(chunks + embeddings)"]
        REVIEWS["Review Store\n(redacted, synthetic IDs)"]
        THEMES["Themes\n(per window)"]
        QEVENTS["Question Cluster\nEvents"]
        SIGNALS["Support\nSignals"]
        CANON_STORE["Canonical\nExplainers"]
    end

    subgraph Processing["Processing Layer"]
        CLUSTER["Clusterer"]
        PULSEGEN["Pulse Generator"]
        FEEGEN["Fee Explainer\nGenerator"]
        AGENTS["Facts | Pattern |\nCompliance"]
        COMPOSER["Composer"]
        REVIEWER["Reviewer"]
    end

    subgraph Output["Output Boundary"]
        DOC["Google Doc\n(pulse + explainer append)"]
        GMAIL["Gmail Draft"]
        REPLY["Approved Reply\n(cited, compliant)"]
    end

    GROWW --> FETCH_SRC --> CORPUS
    PLAY --> FETCH_REV --> REVIEWS
    USER --> PII_Q --> AGENTS

    REVIEWS --> CLUSTER --> THEMES
    THEMES --> PULSEGEN
    THEMES --> FEEGEN
    THEMES -- "Pattern counts" --> AGENTS
    CORPUS --> FEEGEN
    CORPUS --> AGENTS
    FEEGEN --> CANON_STORE

    AGENTS -- "cluster key" --> QEVENTS --> SIGNALS --> PULSEGEN
    PULSEGEN --> DOC
    FEEGEN --> DOC
    PULSEGEN --> GMAIL

    CANON_STORE --> COMPOSER
    AGENTS --> COMPOSER --> REVIEWER --> REPLY
```

> **Corrected in Revision 2.** The earlier lineage showed the Clusterer producing support signals and the Clusterer writing straight to the Doc and Gmail. Signals come from **question** cluster events, review themes feed the Pattern Agent's counts, and the Doc and Gmail draft are written by the generators.

### 16.2 PII Data Boundary

```mermaid
flowchart LR
    subgraph UNSAFE["⚠️ In-Memory Only (never persisted)"]
        RAW_Q["Raw question\n(may contain PII)"]
        RAW_REV["Raw review\n(may contain PII)"]
    end

    subgraph BOUNDARY["PII Boundary"]
        FILTER["PII Filter /\nRedactor"]
    end

    subgraph SAFE["✅ PII-Free (all storage, logs, agents, display)"]
        CLEAN_Q["Redacted question"]
        CLEAN_REV["Redacted review\n+ synthetic ID"]
        LOGS["All logs"]
        AGENTS["All agents"]
        STORE["All stores"]
        UI["All UI views"]
    end

    RAW_Q --> FILTER --> CLEAN_Q
    RAW_REV --> FILTER --> CLEAN_REV
    CLEAN_Q --> AGENTS & LOGS & STORE & UI
    CLEAN_REV --> STORE & LOGS
```

---

## 17. ADRs (Architecture Decision Records)

### ADR-1: Deterministic Controller over LLM Orchestrator

**Context:** The system routes questions to multiple agents, enforces rework limits, and manages refinement rounds.
**Decision:** Use deterministic code (the Controller) for all orchestration logic. The LLM is used only for content generation (Composer) and classification (Agents).
**Rationale:** Routing, sequencing, and limit enforcement must be auditable and deterministic. An LLM orchestrator could skip agents, exceed rework caps, or route inconsistently.
**Consequences:** More code to write for the Controller, but predictable behaviour under all inputs.
**Implementation (decided 2026-12-06):** the Controller is plain async Python, as is the weekly orchestrator (task 2.12): small step functions plus one declared transition table, from which a diagram is rendered. No orchestration framework is used. LangGraph was considered and not chosen (its state would duplicate the draft lineage of ADR-10, every request already resumes from the database, and it adds native-extension dependencies and a tracing client); LangChain and agent-to-agent frameworks conflict with this decision and with the agent isolation rule. See the implementation plan, Phase 3, "Decision: orchestration framework".

### ADR-2: Agent Isolation (No Inter-Agent Communication)

**Context:** Facts, Pattern, and Compliance agents produce different signals about the same question.
**Decision:** Agents never call each other and never read each other's output. The Controller is the sole mediator.
**Rationale:** Isolation enables parallelism, prevents cascading errors, and makes each agent's contribution independently auditable.
**Consequences:** The Composer must handle potentially conflicting signals. The Controller must aggregate and pass all results.

### ADR-3: PII Redaction as a Hard Boundary

**Context:** User questions and reviews may contain PAN, Aadhaar, phone numbers, emails, and OTPs.
**Decision:** PII redaction runs as the first step in both pipelines (code-level regex), before any agent, log, or store sees the data.
**Rationale:** PII exposure is a compliance risk. A defence-in-depth approach with the hard boundary at ingestion ensures that even buggy downstream components never see raw PII.
**Consequences:** Agents receive less context (redacted strings), which may occasionally affect answer quality. This is an acceptable trade-off.

### ADR-4: Config-Driven Source Registry

**Context:** The system starts with 5 HDFC MF schemes on Groww but should be extendable to more schemes and source types.
**Decision:** All sources are declared in a configuration file (source registry). Adding a scheme or source type is a config change, not a code change.
**Rationale:** Reduces deployment friction for scope expansion. Separates data configuration from application logic.
**Consequences:** The ingestion pipeline must be generic enough to handle any registered source. Document-type-specific parsing may require code for new types.

### ADR-5: Separate Inbound and Outbound Compliance Scans

**Context:** Compliance must catch both user-submitted risks (advice requests, PII) and system-generated risks (advice language in drafts, uncited claims).
**Decision:** The Compliance Agent is called twice per question: inbound (parallel with Facts and Pattern) and outbound (after composition, before review).
**Rationale:** Inbound catches issues early (before wasting compute on composition). Outbound catches issues introduced by the Composer itself. Neither alone is sufficient.
**Consequences:** Two LLM calls per question for compliance, increasing latency and cost. Justified by the regulatory context.

### ADR-6: Human Approval Gate for Response Loop Only

**Context:** The weekly loop produces a pulse and fee explainer. The response loop produces reply drafts.
**Decision:** Reply drafts require human approval. Weekly outputs auto-publish after validators pass.
**Rationale:** Replies are addressed to individual users and carry higher compliance risk. The pulse is an internal document that validators can fully check programmatically (length, format, citation count).
**Consequences:** The weekly loop runs fully autonomously once triggered. The response loop always pauses at the human gate.

### ADR-7: Google Docs / Gmail Through the Workspace MCP Server

**Context:** The problem statement says the pulse is written "via MCP". Phase 0 implemented the integration with the direct Google Workspace API.
**Decision (2026-12-03):** the pulse is written through the Workspace MCP server (https://github.com/n21jindal-maker/MCP-Server). `WorkspaceMcpClient` (`src/mcp_integrations/workspace_mcp.py`) is the only way the weekly loop reaches Google; `DocsPublisher` (2.10) and `GmailPublisher` (2.11) are the only callers. The server exposes `google_docs_append` (append at the end of a Doc), `gmail_draft_email` and `gmail_send_email` over SSE (`GET /mcp/sse`, `POST /mcp/message`). **The client allowlists the first two; `gmail_send_email` is refused before any network call.** Google credentials live on the server (`GOOGLE_OAUTH_TOKEN` on Railway), not in this project.
**Rationale:** The problem statement says "via MCP"; a separate server also keeps the Google token out of the app. The client runs one call at a time over its own SSE session, because the server keeps a single SSE transport.
**Consequences:** (1) The server has **no tool to read a Doc**, so the §6.2 "marker already present" check cannot look in the Doc: idempotency rests on a stored record (`already_published`), and a timeout *after* an append was sent is `uncertain` and never retried blindly (a retry could duplicate the pulse). Adding a read tool to the server would let the marker check run for real (`marker_check` hook). (2) `MCP_SERVER_URL` must be the `/mcp/sse` URL of a running service. **Status: decided.**

### ADR-8: Fixed, Config-Driven Theme Taxonomy

**Context:** Open-ended LLM clustering produces different theme names each week, which breaks week-on-week trends and gives the Pattern Agent, signal tracker and canonical matcher nothing stable to share.
**Decision:** Classify into the fixed taxonomy in §4.4, with `other` as a catch-all.
**Rationale:** Stable trends, one shared vocabulary, deterministic counting, and the ≤5-theme cap holds by construction.
**Consequences:** New kinds of complaint land in `other` until the taxonomy is revised; the 30% `other` warning makes that visible.

### ADR-9: Window Membership by Assignment, Not Date Range

**Context:** Play Store reviews can surface late, and manual mid-week runs split weeks at arbitrary points. Assigning by `review_date` could double-count or drop reviews.
**Decision:** Each published (scheduled) run claims every unassigned review ingested before its cut-off (invariant 5). Manual mid-week runs are previews and claim nothing (changed 2026-11-29).
**Rationale:** "No review in two pulses" holds by construction, whatever the timing.
**Consequences:** A review appears in the pulse of the run that first saw it, which may differ from its `review_date` week. The pulse shows both the window and the range of review dates it covers.

### ADR-10: Immutable Draft Versions

**Context:** A compliance audit must show what the system wrote and what the human actually sent. Rework, refinement and edits all change the text.
**Decision:** Every change creates a new `DRAFT` version; approval binds to the hash of exactly one version.
**Rationale:** A complete, tamper-evident trail with no mutable history.
**Consequences:** More rows per question. Evaluation 6.4 ("only that draft changed") is judged per question lineage: no other question's drafts change.

### ADR-11: Local BGE Embeddings

**Context:** Embeddings came from whichever chat provider was configured: Gemini `gemini-embedding-2`, or OpenAI `text-embedding-3-small` when only an OpenAI key was set. Vectors from different models are not comparable, so a provider switch would have silently broken retrieval. Hosted embedding models are also retired on the vendor's schedule: `text-embedding-004` was shut down in January 2026 (R11).
**Decision:** Embed chunks and queries with `BAAI/bge-base-en-v1.5` (768 dimensions), run locally with FastEmbed (ONNX Runtime). The embedder is separate from the chat-model client, pins the model revision, and has no fallback model.
**Rationale:** One fixed vector space, whatever chat provider is configured. No API key, quota or per-call cost for embeddings. The same model in tests, CI and production. Questions are not sent to a third party to be embedded. MIT licence. At about 110M parameters it balances retrieval quality against CPU cost. Its 768 dimensions match the existing `EMBEDDING_DIMENSIONS`, so only the model name changes; the collection is still empty, so nothing needs re-embedding.
**Consequences:**
- The model is English-only, so Hinglish and Hindi questions may retrieve poorly and fall to "not covered". This fails safe, but it conflicts with §18 decision 7; `bge-m3` is the multilingual alternative.
- BGE similarity scores are relative: unrelated text can still score above 0.5. The retrieval threshold must be calibrated for this model (task 1.14).
- Queries need BGE's instruction prefix; chunks must not have it (§6.1).
- Roughly 440 MB of model files and comparable memory in the app process, plus a load at start-up (§11.4).
- If the host is too small, `bge-small-en-v1.5` (384-d, roughly 130 MB) is the lighter option, at some cost in accuracy and with a full re-embed.
- No fallback: a model that fails to load stops ingestion and the Facts Agent.
- Changing the model still means a full re-embed, which the model guard enforces.

---

## 18. Open Decisions

These need an owner's call. Each has a recommendation and the phase by which it must be settled.

| # | Decision | Options | Recommendation | Needed by |
|---|---|---|---|---|
| 1 | ~~**Docs/Gmail transport**~~ | — | **Resolved 2026-12-03:** the Workspace MCP server (ADR-7); the direct-API stub is removed | — |
| 2 | **Frontend stack** | Jinja + HTMX on FastAPI · React/Next.js · Streamlit | Jinja + HTMX — one deployable, enough for the six views | Start of Phase 5 |
| 3 | **Hosting & persistence** | Railway/Render with a persistent volume + platform cron · Cloud Run + Postgres + Cloud Scheduler | Railway or Render with a volume and platform cron (§11.4) | Phase 5 |
| 4 | ~~**Gemini SDK & models**~~ | — | **Resolved 2026-11-21:** migrated to `google-genai`; `gemini-3.6-flash` + `gemini-embedding-2` (768). A live call is still needed to confirm. *The embedding part is superseded by decision 11 (2026-11-24).* | — |
| 5 | ~~**Statement / capital-gains download steps**~~ | — | **Resolved 2026-11-24 by spike 1.0** ([source-mapping.md §6](source-mapping.md#6-help-articles-arch-18-decision-5)): absent from all scheme pages. Statement steps come from two Groww help articles (`document_type: help_article`, added once the 1.2 parser supports them). MF capital-gains download steps stay "not covered": the only Groww article renders no server-side content | — |
| 6 | **Fee explainer placement** | Same Doc append after the pulse · separate Doc | Same append; the 250-word cap applies to the pulse section only | Phase 2 |
| 7 | **Non-English reviews and questions** | Translate · classify as-is · route to `other` | Classify as-is (the LLM handles Hinglish); take quotes only from English reviews | Phase 2 |
| 8 | **Pattern and signal thresholds** | Defaults in §8.5 and §7 | Calibrate on backfilled review data | Phase 3 |
| 9 | **Auth mechanism** | Config users with hashed passwords · Google sign-in | Config users for the capstone | Phase 3 (API) |
| 10 | **Retention** | Defaults in §13.4 | Accept the defaults | Phase 5 |
| 11 | ~~**Embedding model**~~ | — | **Resolved 2026-11-24:** local BGE `bge-base-en-v1.5`, 768-d (ADR-11). Still to confirm in tasks 1.3 and 1.13: the runtime footprint on the chosen host, the score scale for threshold calibration (1.14), and retrieval quality on Hinglish questions (see decision 7) | — |

---

## 19. Revision Log

**Revision 2.1 — 2026-11-24**

- **Embeddings:** Gemini replaced by local BGE `bge-base-en-v1.5` (768-d). Changes: ADR-11; §15 tech stack; §6.1 embedding model, query instruction, model guard and no fallback; §8.8 call budget; §11.4 hosting; §12 extension points; §18 decision 11 (decision 4's embedding part superseded).
- **Source spike (task 1.0):** §6.1 parsing-strategy result and §18 decision 5 resolved ([source-mapping.md](source-mapping.md)).
- **Task 1.2:** deterministic `chunk_id` and the `CORPUS_CHUNK.section_key` column are built (§5.1, §5.3, known gaps).

**Revision 2 — 2026-11-21**

*Corrections*
- §3 diagram: Support→Product now flows from the Controller via the Signal Tracker into the **Pulse Generator** (not from the approval gate into the Clusterer); removed the corpus → Pulse Generator edge.
- §16.1 lineage: signals now come from question cluster events (not the Clusterer); the generators, not the Clusterer, write the Doc and Gmail draft.
- §6.2: canonical publication no longer depends on Gmail succeeding; content is persisted before any Google call.
- §5.1: window and timestamp fields are datetimes, not dates; added the `PULSE_WINDOW` entity that Phase 0 already built.

*Newly specified*
- §4.4 shared theme taxonomy; §5.2 invariants 5–9; §5.3 ID, hashing and time conventions.
- §6.1 failure-mode table, `fetched_on` semantics, parsing strategy, atomic per-scheme upsert, politeness.
- §6.2 review fetching and field handling, window assignment, clustering and tie-breaks, generation rules, full validator list, publish sequencing, empty windows.
- §6.3 entry checks, edit re-validation, approval concurrency, caps.
- §7 precise cross-loop rules (dedup, open/consumed signals, offered vs reuse counts, retirement).
- §8.4–8.8 controller decision table, pattern thresholds, canonical matching, reviewer checks, timeouts and budgets.
- §9.1–9.3 fee-% vs returns rule, session model, residual PII.
- §10.3 auth and roles; §10.4 API surface.
- §11.3 scheduling semantics, run locks, catch-up; §11.4 hosting constraints.
- §12 registry schema matches the built file; other config files; more extension points.
- §13.3 metrics; §13.4 retention.
- §14 as-built stack; §15 eleven additional failure modes; ADR-7 to ADR-10; §18 open decisions.

*Known gaps between this document and the Phase 0 code* (each is a task in the implementation plan): the Docs stub inserts at the top of the document; tables and columns listed under §5.1 "Implementation status". *(Closed by the Phase 0 carry-overs on 2026-11-21: unsalted `input_hash` → HMAC; no migrations → Alembic; deprecated SDK and shut-down models → `google-genai` with current models; `PIPELINE_RUN` and `ALERT` now exist.)*

---

> **Disclaimer:** Facts-only. No investment advice.

