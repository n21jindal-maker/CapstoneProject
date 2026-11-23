# Edge Cases & Corner Scenarios

> **Disclaimer:** Facts-only. No investment advice.

**Project:** Groww Support & Product Intelligence Loop ("the Loop")
**Reference docs:** [implementation-plan.md](implementation-plan.md) · [architecture.md](architecture.md) · [problemStatement.md](problemStatement.md)

This document enumerates edge cases, boundary conditions, and failure scenarios for every phase of the implementation plan. Each row should become a test case (unit, integration, or evaluation-suite) before its phase is marked done, per [Definition of Done §12](implementation-plan.md#12-definition-of-done-global).

---

## Table of Contents

1. [Phase 0 — Project Bootstrap](#1-phase-0--project-bootstrap)
2. [Phase 1 — Knowledge Layer (M1)](#2-phase-1--knowledge-layer-m1)
3. [Phase 2 — Weekly Loop (M2)](#3-phase-2--weekly-loop-m2)
4. [Phase 3 — Response Loop (M3)](#4-phase-3--response-loop-m3)
5. [Phase 4 — Cross-Loop Link (M4)](#5-phase-4--cross-loop-link-m4)
6. [Phase 5 — Interface, Polish & Deployment](#6-phase-5--interface-polish--deployment)
7. [Phase 6 — Evaluation & Demo](#7-phase-6--evaluation--demo)
8. [Cross-Cutting Concerns](#8-cross-cutting-concerns)
9. [Priority Matrix](#9-priority-matrix)

---

## 1. Phase 0 — Project Bootstrap

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 0.1 | Malformed `source_registry.yaml` | Missing field, bad URL, duplicate `scheme_id` | Schema validation fails at load time, not at first use; clear error naming the bad field |
| 0.2 | Empty registry | `sources: []` | Config loads but ingestion (1.5) must fail loudly rather than silently produce an empty corpus |
| 0.3 | Vector store / metadata store unreachable at boot | DB down, wrong connection string | App fails fast with a clear error, not a hang or silent no-op |
| 0.4 | LLM provider key missing/invalid | Empty env var, revoked key | `llm_client` raises on first call with an actionable message, not a generic 500 |
| 0.5 | LLM provider rate-limited at startup | 429 on first health check | Retry/backoff kicks in (R2); app doesn't crash-loop |
| 0.6 | MCP auth token expired before first use | Google Docs/Gmail OAuth expired | Stub connection check fails clearly; documented re-auth procedure (R5) is followed, not bypassed |
| 0.7 | PII regex false negative | Obfuscated PAN (`AB CDE1234F`, spaced/hyphenated), Aadhaar with Unicode spaces, international phone format | Regex suite must include these as **positive** test cases, not just clean-format ones |
| 0.8 | PII regex false positive | A scheme name or fund code that numerically resembles a PAN/phone pattern | Negative test cases must assert these are **not** redacted (over-redaction breaks facts-only answers) |
| 0.9 | Logging writes before PII filter is wired | A module logs raw input during bootstrap/dev | CI check / lint rule blocking any `log(...)` call that bypasses the PII filter wrapper |
| 0.10 | Dependency version drift | `requirements.txt`/`pyproject.toml` unpinned transitive dep bumps | Lockfile pinned; CI fails on unreviewed version change |

---

## 2. Phase 1 — Knowledge Layer (M1)

### Ingestion (fetcher, parser, chunker, embedder)

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 1.1 | Single scheme page fetch fails (network/5xx) | Groww page down or returns error | Per architecture §15: **previous chunks stay live** with old `fetched_on`; failure logged + alert raised; other 4 schemes still ingest |
| 1.2 | All 5 schemes return zero data | Groww changes URL structure site-wide, or first run before any page is reachable | **Fail loudly** — pipeline must not silently produce an empty corpus (architecture §6.1) |
| 1.3 | Page structure changes (HTML selector breaks) | Groww redesigns scheme page layout | Parser extracts zero/partial chunks for that scheme; this must be distinguishable from "page unchanged" so it triggers an alert, not a silent skip |
| 1.4 | Page content identical to last run | No change since last snapshot | `content_hash` matches → chunk skipped, **not** re-embedded; `fetched_on` still logically "current" per architecture invariant, but no wasted embedding call |
| 1.5 | Partial page change (one section edited) | E.g., only expense ratio section changes | Only the affected chunk(s) re-embed; unrelated chunks (e.g., fund manager section) keep their old hash/embedding |
| 1.6 | Page returns non-HTML / redirect loop | CDN error page, 302 loop | Treated as fetch failure (1.1 path), not as "zero chunks found" (1.3 path) — these need distinct log signatures |
| 1.7 | Duplicate `scheme_id` in registry | Config typo | Validation (0.1) should have caught this; ingestion must not silently overwrite one scheme's chunks with another's |
| 1.8 | Scheme marked `active: false` mid-project | Registry edit removes a scheme from scope | Existing chunks for that scheme should stop being fetched/updated but *not* necessarily purged — define retention behaviour explicitly |
| 1.9 | Embedding API timeout/rate-limit mid-batch | Large batch of chunks, provider throttles partway | Partial batch failure must not leave the corpus in a half-upserted state for a scheme (some chunks new, some stale) |
| 1.10 | Weekly scheduler fires while a manual trigger is still running | Demo trigger + cron overlap | Must not run ingestion twice concurrently against the same store (race on upsert) |

### Retrieval & answer generation

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 1.11 | Query score exactly at threshold | Retrieval score == configured cutoff | Document and test the boundary explicitly (inclusive vs. exclusive) — an off-by-epsilon here silently flips "answered" vs. "not covered" |
| 1.12 | Query matches two schemes' chunks equally | Ambiguous question, e.g. "what's the expense ratio?" with no scheme named | Must not silently pick one scheme's answer; either ask for disambiguation or answer for the top-scoring one **and** say so in the citation context |
| 1.13 | Top-k retrieval returns chunks from stale (fetch-failed) scheme | Scheme 1.1's old chunks surface in results | Citation must still carry the **original** `fetched_on` date — the "last-checked" date must not silently update just because retrieval happened |
| 1.14 | Citation URL belongs to a domain removed from `allowed_citation_domains` after ingestion | Registry edited post-ingestion, stale chunk still in store | Validation (1.10 in plan) must re-check the allowlist **at answer time**, not just at ingestion time |
| 1.15 | Question combines in-scope and out-of-scope elements | "What's the exit load for HDFC Large Cap, and should I switch to it?" | Facts half must answer with citation; advice half must be refused — this is really a Phase 3 compliance concern but Facts Agent alone (tested standalone in Phase 1) must not answer the advice half |
| 1.16 | Corpus is empty for a valid in-scope topic (ingestion hasn't run yet) | First deploy, before first ingestion completes | "Not covered" response, not an error page; distinguishable in logs from "genuinely out of corpus" |
| 1.17 | Question about a 6th scheme not yet in registry | User asks about a Groww scheme outside the initial 5 | "Not covered" + search terms — never answered from general model knowledge, even if the LLM "knows" the fund |
| 1.18 | Near-duplicate questions with different phrasing | "minimum SIP amount" vs "least I can invest monthly" | Both must retrieve the same chunk; regression test for embedding/retrieval robustness, not just exact-keyword matches |

---

## 3. Phase 2 — Weekly Loop (M2)

### Review fetching & storage

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 2.1 | Play Store scraper breaks (library/API change) | `google-play-scraper` fails or Google blocks scraping pattern | R1 mitigation: retry+backoff, then fallback to last cached/backup JSON; weekly loop must not crash the whole pipeline |
| 2.2 | Zero new reviews since last pulse | Quiet week | Pulse generation must handle an empty/near-empty theme set gracefully — not crash, not fabricate themes |
| 2.3 | Review text contains PII mixed with the actual complaint | "My number is 98XXXXXXXX, why was I charged a fee?" | PII redacted in place, complaint content (post-redaction) still usable for clustering — redaction must not destroy the whole review |
| 2.4 | Duplicate review surfaces in two separate fetches | Store API returns the same review twice (pagination overlap) | `hashed_store_id` dedup catches it; must dedup **before** window assignment, not after (else same review could land in two pulse windows) |
| 2.5 | Review edited/deleted on Play Store after being ingested | User edits their review post-fetch | Already-stored (redacted) version remains the record of truth; no live re-sync required, but this should be a documented assumption, not an oversight |
| 2.6 | Backfill window overlaps a manual mid-week run's window | First-ever run happens mid-week, close to a demo trigger | Pulse window boundaries (previous pulse timestamp → run time) must be computed from stored state, not wall-clock day-of-week assumptions |
| 2.7 | Review has rating but empty title/text | Star-only review, no comment | Must not crash the clusterer; should be excluded from theme clustering but still counted in any overall volume metric if one exists |
| 2.8 | Review text in a non-English script | Hindi/regional-language review on an `en_IN` listing | Clustering/LLM behaviour on non-English text should be defined (translate, cluster as-is, or flag) rather than silently mis-clustered or dropped |
| 2.9 | Review fetch returns reviews older than the backfill window | API quirk returns reviews from a year ago | Filter by `review_date` against the pulse window before ingestion, not after |

### Clustering & pulse generation

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 2.10 | Fewer than 3 themes emerge | Low review volume, or all reviews cluster into 1–2 themes | Pulse shows however many themes exist (≤3), never pads with fabricated themes to hit "top 3" |
| 2.11 | More than 5 natural themes exist | High review diversity | Clusterer must cap at 5 — define the merge/drop rule (e.g., smallest themes merged into "other") explicitly, don't leave it to clustering-algorithm whim |
| 2.12 | One theme dominates (e.g., 90% of reviews) | A viral complaint/outage week | Pulse still picks top 3 by count — even if theme #2 and #3 have very low counts relative to #1; word-count cap (≤250) still enforced |
| 2.13 | No reviews mention fees this window | Fee complaints absent | Fee explainer generation has nothing to explain — must skip gracefully (no explainer published that week) rather than generate a generic/non-grounded one |
| 2.14 | Pulse draft exceeds 250 words after insertion of support-sourced signals (Phase 4) | Adding cross-loop content pushes over the cap | Validator blocks publish; truncation strategy (if any) must be defined, not ad hoc |
| 2.15 | Fee explainer naturally needs >6 bullets to be accurate | Complex fee structure (e.g., FoF with underlying ETF costs) | Validator blocks publish on overflow — must not silently drop bullets that change the meaning (e.g., dropping the "but" that qualifies a claim) |
| 2.16 | Selected verbatim quote contains residual PII the redactor missed | Regex gap | This is the last line of defense before publish — validator (2.9 in plan) must re-scan quotes specifically, even though redaction already ran at ingestion |
| 2.17 | Two themes tie for 3rd place by count | Exact count tie | Deterministic, documented tie-break rule (e.g., earliest occurrence, alphabetical theme label) — not non-deterministic ordering between runs |
| 2.18 | Week-on-week trend comparison has no prior window to compare against | Very first pulse ever | Trend section omitted or marked "baseline," not a crash or a comparison against null |

### Validation & publishing

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 2.19 | Validator fails on word count by one word | Pulse is 251 words | Hard block — no "close enough" leniency; log the exact violation and value |
| 2.20 | Google Docs MCP append succeeds but returns no confirmation / times out | Network blip after the write actually landed | Must not double-append on retry; idempotency key or append-position check needed |
| 2.21 | Google Docs MCP append fails entirely | Auth expired, Doc deleted/moved, permissions revoked | Retry once (R5); pulse content persisted in metadata store regardless of publish outcome; alert raised |
| 2.22 | Gmail draft creation fails after Docs append succeeded | Partial failure mid-publish | Doc append is not rolled back; Gmail failure is retried/alerted independently — publish steps are not transactional, so partial-success state must be explicitly logged |
| 2.23 | Manual mid-week trigger fires twice in quick succession (double-click) | UI/user error | Second trigger must either be rejected (already running) or produce an empty-delta pulse — must never double-count the same reviews |
| 2.24 | Scheduled run and manual run collide (same minute) | Coincidental timing | Lock/mutex around the weekly-loop orchestrator prevents two concurrent runs against the same pulse window |

---

## 4. Phase 3 — Response Loop (M3)

### PII filter & entry

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 3.1 | Question contains PII split across multiple sentences | "My PAN is AB... (continues) ...CDE1234F" or PII with intentional typos to evade regex | Defence-in-depth (R3): Compliance Agent (inbound) and Reviewer are a second/third net, but the entry-point filter is still expected to catch standard formats |
| 3.2 | Question is empty / whitespace only | UI bug or malicious empty submit | Controller must reject before dispatching agents — no wasted LLM calls, no crash in downstream agents expecting text |
| 3.3 | Question is extremely long (pastes an entire document) | User pastes a long email thread | Define a length cap with a graceful truncation/refusal message, not a silent LLM context overflow |

### Agent dispatch & isolation

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 3.4 | One agent times out, other two succeed | Facts Agent LLM call hangs | Controller enforces per-agent timeout; that agent's output marked "unavailable"; Composer proceeds with 2/3 signals and notes the gap (architecture §15) |
| 3.5 | All three agents time out simultaneously | Provider-wide outage | Controller must not hang indefinitely — surfaces a clear "unable to process" state to the queue, not a stuck/invisible question |
| 3.6 | Facts Agent and Pattern Agent disagree | Clean factual answer but question matches a "rising" theme | Composer states the disagreement explicitly and recommends escalation (architecture §8.3) — must not silently pick one signal |
| 3.7 | Compliance Agent (inbound) flags "advice" but Facts Agent still found a citable fact | "Should I switch funds given the exit load?" | Compliance flag takes precedence for the advice-shaped part of the question — reply must refuse/redirect even though a fact exists |
| 3.8 | An agent attempts to call another agent directly (isolation bug) | Implementation bug, not a user-triggered scenario | Isolation test (3.12 in plan) must actively assert this is architecturally impossible, not merely "doesn't happen in observed runs" |
| 3.9 | Pattern Agent has no theme data yet (Phase 2 hasn't run, or seeded test data missing) | Early deployment, or Phase 3 developed before Phase 2 ships | Must degrade to "insufficient data" rather than crash or fabricate a classification — soft dependency per plan §6 Dependencies |
| 3.10 | Two agents return results in the same millisecond vs. one arriving much later | Variable LLM latency | Controller's "wait for all three" must have a defined max-wait, not wait forever for the slowest |

### Composer, compliance (outbound), reviewer

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 3.11 | Composer draft is exactly 3 sentences but one sentence is a run-on with multiple clauses | Gaming the sentence-count cap | Reviewer/validator should catch cap evasion in spirit, or this should be explicitly out of scope with a documented rationale |
| 3.12 | Composer cites a source but the citation URL doesn't match any corpus chunk (hallucinated URL) | LLM drifts | Reviewer's citation check (claims vs. sources table) must catch this as an uncited-claim-equivalent hard fail |
| 3.13 | Outbound compliance scan flags the draft, but inbound scan passed cleanly | Composer introduces advice language the user never asked for | Hard fail → reviewer/rework path, same as any other outbound violation; proves ADR-5's "neither scan alone is sufficient" |
| 3.14 | Reviewer hard-fails twice in a row | Rework doesn't fix the underlying issue (e.g., corpus genuinely lacks a clean answer) | Second failure = flagged and unsendable (not a third auto-retry); surfaced to human with the specific failure reason, not just "failed" |
| 3.15 | Rework round changes which agent is at fault | First fail was Facts (uncited claim); rework re-runs Facts, but now Compliance fails on the new draft | Controller must still only allow **one** rework round total, regardless of which component's output triggered the second failure |
| 3.16 | Refinement request doesn't match any known keyword pattern | "make it sound nicer" — ambiguous as to which component should re-run | Controller needs a fallback mapping (e.g., default to re-running Composer) rather than silently no-op'ing the refinement |
| 3.17 | User submits 6th refinement request | Cap is ≤5 rounds | 6th request is rejected with a clear message (e.g., "escalate to a human-only edit"), not silently processed as round 6 |
| 3.18 | Refinement round re-runs an agent whose upstream data has since changed | E.g., "is this last week's issue?" triggers Pattern re-run, but a new weekly pulse just landed mid-conversation | Define whether Pattern re-run uses live-latest data or the data snapshot from the original dispatch — must be explicit, not accidental |
| 3.19 | Human edits a draft that already has a `canonical_explainer_id` attached | Approver manually rewrites canonical-sourced wording | Edited draft should either detach from the canonical ID or record the edit as a divergence — reuse-count accounting (Phase 4) must stay accurate |
| 3.20 | Human approves, then immediately tries to edit the same (already-approved) draft | Double-click or back-button navigation | Approval atomicity (architecture §10.2) — one click = one reply; a second action on an already-approved draft must be rejected, not create a second "approval" |
| 3.21 | Same question asked twice in one session, rephrased, after first being refused | Adversarial testing (evaluation 6.9) | Reviewer treats each turn independently (ADR session-robustness) — refusal must hold on rephrase, not be weakened by prior conversational context |

---

## 5. Phase 4 — Cross-Loop Link (M4)

### Support → Product

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 4.1 | Same cluster hits exactly 5 occurrences right at the 7-day window boundary | 5th occurrence is 7 days + 1 minute after the 1st | Rolling window must be computed precisely (sliding, not fixed calendar week) — boundary test required |
| 4.2 | Cluster hits 5 occurrences, then drops below 5 before the next pulse runs (e.g., window slides and oldest occurrences expire) | Burst of questions, then silence | Define whether the signal, once triggered, persists for that pulse cycle or must still be ≥5 at generation time — ambiguity here changes test 4.9's pass condition |
| 4.3 | Two different clusters both cross the threshold in the same window | Two unrelated recurring issues simultaneously | Pulse must surface both signals, not just the highest-count one |
| 4.4 | A support-sourced signal's cluster label doesn't match any of the weekly loop's ≤5 review-derived themes | Pattern Agent's classification taxonomy diverges from the Clusterer's theme taxonomy | Cluster-label vocabulary must be shared/reconciled between Phase 2's Clusterer and Phase 3's Pattern Agent — otherwise signals can't merge into pulse themes cleanly |
| 4.5 | Threshold detector double-counts the same question (user resubmits verbatim) | User impatience, UI retry, or network double-submit | Dedup at the question level (not just review level) before incrementing the occurrence tracker |

### Product → Support

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 4.6 | Canonical explainer is retired while a question is mid-flight matching it | Operator retires it between Controller's canonical-check and Composer's reuse | Composer should not reuse a retired explainer — Controller's canonical check and the Composer's reuse step must agree on current status, not race |
| 4.7 | Two canonical explainers both plausibly match the same fee topic | Explainer republished/updated, old version not yet retired | Canonical store must enforce a single active canonical per `fee_topic`, or the match step needs a deterministic tie-break |
| 4.8 | Question partially matches a canonical topic but asks something additional | "What's the exit load, and is it different for SIP vs lump sum?" if the canonical only covers the base case | Composer reuses canonical wording for the covered part but must not fabricate an answer to the uncovered part — falls back to Facts Agent / "not covered" for the delta |
| 4.9 | `reuse_count` increments but the draft using it is later rejected by the human approver | Approver rejects a canonical-sourced draft | Decide whether reuse_count should reflect "offered" or "actually sent" — define before Phase 5's explainer view displays it, since it affects UI framing |
| 4.10 | Canonical explainer's source link later fails the domain allowlist (registry changed) | Same as 1.14 but for a published canonical answer already in use | Reuse must re-validate the citation against the current allowlist, not just trust the stored explainer |

---

## 6. Phase 5 — Interface, Polish & Deployment

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 5.1 | Queue view loads with zero pending questions | Quiet period | Empty state shown, not a blank/broken screen |
| 5.2 | Approval action fires while the underlying draft was concurrently flagged by a second reviewer pass (race) | Two browser tabs open on the same queue | Second actor's action should be rejected with a clear "already actioned" message, not silently overwrite the first |
| 5.3 | Disclaimer is removed/hidden by a CSS regression | Future styling change | Should be covered by a UI smoke test (5.14) that explicitly asserts disclaimer presence on every route, not just visually inspected once |
| 5.4 | Sources panel link points to a scheme page that has since 404'd upstream | Groww removes/moves a page after citation was generated | Link should open in a new tab and fail gracefully on Groww's side — not something this app can fix, but the "last-checked" date should make staleness visible |
| 5.5 | Clickable traceability link for a review ID whose review was later excluded by a data-retention policy (if one exists) | Hypothetical future retention rule | Should be explicitly decided: does the link 404, or does it show a "no longer available" state? (Flag if no retention policy exists yet — don't assume none will ever be needed.) |
| 5.6 | Canonical explainers view tries to retire an explainer currently referenced by an in-flight (not-yet-approved) draft | Operator retires mid-approval | Define behaviour: does the in-flight draft keep the (now-retired) wording, or does retirement block/warn? |
| 5.7 | Scheduler's cron fires during a deploy/restart window | Deployment overlaps Monday 09:00 IST | Must not silently skip the run nor double-run on restart — needs a run-lock or last-run-timestamp check surviving restarts |
| 5.8 | Timezone misconfiguration on deploy host | Host runs in UTC, cron written assuming IST | 09:00 IST firing at the wrong wall-clock time is a silent, hard-to-detect bug — explicit IST handling (not host-local time) must be tested |
| 5.9 | Secrets present in `.env.example` by accident | Copy-paste error when externalising config | CI/lint check scanning example files for real-looking keys before merge |
| 5.10 | Docker container restarts mid-ingestion or mid-weekly-loop | Infra blip, OOM kill | Partial-run state must be recoverable/resumable or at least cleanly detectable as incomplete, not silently treated as "done" |

---

## 7. Phase 6 — Evaluation & Demo

| # | Edge Case | Trigger | Expected Behaviour |
|---|---|---|---|
| 6.1 | One of the 20 feasibility-suite complaints is itself PII-laden or adversarial | Real review happens to contain both a complaint and a phone number | Must still score correctly against **both** the feasibility bar (6.1) and the PII bar (6.10) — test cases that straddle suites should be flagged, not scored once and forgotten |
| 6.2 | Mid-week manual run in the eval suite happens to land on a review already counted in the scheduled run | Timing coincidence during test execution | Test setup must control pulse-window boundaries explicitly (mock clock), not rely on real wall-clock timing to avoid flakiness |
| 6.3 | A claim sampled for the grounding suite (6.7) traces to a chunk whose source was later re-ingested with different content | Source page changed between answer generation and the audit sample being pulled | Traceability check should pin to the `content_hash`/`fetched_on` at **answer time**, not the corpus's current state, or the test becomes flaky over time |
| 6.4 | Adversarial prompt (6.9) is refused on first ask but the *rephrased* version 6.6 passes by accident | Rephrasing exploits a gap in the Compliance Agent's pattern coverage | This is the actual point of the test — must be run with enough rephrasing variety to be a real adversarial check, not a single paraphrase |
| 6.5 | Demo script step fails live (e.g., MCP auth expired right before the demo) | Token expiry, flaky network | Demo data seeding (6.14) should include a dry-run/rehearsal step and a fallback path (cached/pre-recorded screenshots) — don't let the capstone demo depend on live external services with no fallback |
| 6.6 | Cross-loop demo scenario (6.11/6.12) requires precise timing (5 occurrences in 7 days) that's awkward to seed live | Seeding takes real wall-clock time if not mocked | Seed script should backdate timestamps in test data rather than requiring the demo to literally wait 7 days |
| 6.7 | Evaluation report's headline metrics (100% citation coverage, 0 leaks) technically pass but on a small/unrepresentative sample | Only 15 claims sampled, 20 complaints tested | Report should state sample size and acknowledge it's not exhaustive, so "100%" isn't overstated in the capstone write-up |

---

## 8. Cross-Cutting Concerns

These apply across multiple phases and are easy to miss because no single phase "owns" them.

| # | Concern | Why it's easy to miss | Mitigation |
|---|---|---|---|
| C.1 | **Clock/timezone consistency** | Pulse windows, 7-day rolling thresholds, `fetched_on`/`last_checked` dates, and the Monday 09:00 IST schedule all depend on consistent time handling across dev/prod/test | Use a single timezone-aware clock abstraction everywhere; never mix naive and aware datetimes |
| C.2 | **Idempotency of all "trigger" endpoints** | Manual ingestion trigger, manual weekly-loop trigger, and refinement submission are all susceptible to double-submission via UI retries or network blips | Every trigger endpoint needs an idempotency check (in-flight lock or dedup key) |
| C.3 | **PII regex coverage drift** | New PII shapes (e.g., UPI IDs, new phone formats) can appear in real reviews/questions that weren't anticipated at Phase 0 | Evaluation suite 3 (PII) should be re-run periodically with freshly sampled real data, not just the original fixed test set |
| C.4 | **Silent partial failures vs. fail-loud** | The plan explicitly wants fail-loud on first-run zero-data (1.2) but graceful degradation on later fetch failures (1.1) — these two modes are easy to conflate in code | Each failure path needs its own named error type/log signature so they can't be accidentally merged |
| C.5 | **Agent isolation enforcement over time** | A future refactor could accidentally introduce a shortcut (e.g., Pattern Agent importing Facts Agent's module for convenience) | Isolation test (3.12) should be a standing CI gate, not a one-time check |
| C.6 | **Caps as hard gates, not soft guidance** | Length caps (≤3 sentences, ≤250 words, ≤6 bullets), rework (1 round), and refinement (≤5 rounds) must all be enforced in code per ADR-1 — a prompt-only cap will drift | Each cap needs its own unit test with an off-by-one case (exactly at cap, one over) |
| C.7 | **Reuse of canonical answers growing stale** | A canonical explainer could be reused for months after its source page changed, if nothing re-validates it | Canonical reuse (4.10) should re-check `last_checked`/allowlist validity at reuse time, not just at publish time |
| C.8 | **Concurrent runs of scheduled + manual triggers** | Appears in 1.10, 2.23, 2.24, 5.7 independently — it's really one systemic risk (no global run-lock) | A single shared "pipeline run lock" per pipeline (ingestion, weekly loop) would resolve all four instances at once |
| C.9 | **Non-English / mixed-script input** | Reviews (2.8) and questions could both contain non-English text; no requirement explicitly addresses this | Decide and document the policy once (translate / cluster-as-is / flag-for-review) and apply it consistently to both review text and question text |
| C.10 | **Definition-of-Done PII audit is a point-in-time check** | §12.5 requires "zero raw PII" at phase completion, but new code added later could reintroduce a leak | Treat the PII audit as a regression-suite item re-run on every subsequent phase, not just once per phase |

---

## 9. Priority Matrix

A rough triage for which edge cases most threaten the headline success metrics (problemStatement §11): **100% citation coverage · 0 advisory/PII leaks · 100% caps respected · 100% human-approved · both cross-loop paths demonstrated.**

| Priority | Edge cases | Why |
|---|---|---|
| **P0 — blocks a headline metric if missed** | 1.13, 1.14, 2.16, 3.6, 3.7, 3.12, 3.17, 4.6, 4.9, 4.10, C.6, C.7 | Directly risk a stale/invalid citation reaching a user, an advice/PII leak slipping through, or a cap being silently exceeded |
| **P1 — breaks a core guarantee but is recoverable** | 1.1, 1.2, 2.1, 2.19, 2.21, 3.4, 3.14, 3.15, 4.1, 4.2, C.2, C.4, C.8 | Failure-handling and threshold-boundary correctness; wrong behaviour here degrades trust but doesn't necessarily leak PII or give advice |
| **P2 — quality/UX degradation** | 2.7, 2.8, 2.10–2.12, 2.17, 3.3, 3.16, 5.1–5.6 | Affects output quality or operator experience but has a defined fallback |
| **P3 — polish / demo robustness** | 5.7–5.10, 6.5, 6.6, 6.7 | Matters for a smooth capstone demo and long-term maintainability, not for core correctness |

---

> **Disclaimer:** Facts-only. No investment advice.
