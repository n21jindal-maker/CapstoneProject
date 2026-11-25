#!/usr/bin/env python
"""
retrieval_experiment.py — compare retrieval strategies on the real corpus (input to tasks
1.7, 1.13, 1.14, 1.15).

Reads the 47 stored chunks and vectors from ChromaDB (read-only), embeds a labelled probe
set with the real BGE query path, and scores several strategies:

  S0  dense only                              (what the vector store does today)
  S1  dense + scheme filter                   (plan task 1.7 as written)
  S2  S1 + topic routing                      (section filter from a keyword/synonym map)
  S3  hybrid: BM25 + dense (RRF) + scheme filter
  S4  S1 on chunk text embedded WITHOUT the scheme-name prefix, query scheme name stripped
  S5  S2 + S4 as the dense fallback when no topic matches

Run:  python scripts/retrieval_experiment.py [--verbose]
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import chromadb
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.core.embedder import get_embedder  # noqa: E402

AMBIG = "AMBIGUOUS"
NONE = "NONE"

# ── Probe set: (question, expected) ──────────────────────────────────────────
# expected: set of "scheme/section" that are acceptable, NONE (not covered) or AMBIG.
L, M, S, E, G = "hdfc-large-cap", "hdfc-mid-cap", "hdfc-small-cap", "hdfc-elss", "hdfc-gold-etf-fof"


def ok(*ids: str) -> frozenset[str]:
    return frozenset(ids)


PROBES: list[tuple[str, str, object]] = [
    # group, question, expected
    ("named", "What's the expense ratio of HDFC large cap mutual fund?", ok(f"{L}/expense_ratio")),
    ("named", "What is the exit load of HDFC Mid Cap?", ok(f"{M}/exit_load")),
    ("named", "Tell me the benchmark of HDFC small cap fund", ok(f"{S}/benchmark")),
    ("named", "Who is the fund manager of HDFC ELSS Tax Saver?", ok(f"{E}/fund_manager")),
    (
        "named",
        "What is the riskometer rating of HDFC Gold ETF fund of fund?",
        ok(f"{G}/riskometer"),
    ),
    ("named", "What is the lock-in period of HDFC ELSS?", ok(f"{E}/elss_lock_in")),
    ("named", "What is the minimum SIP for HDFC Large Cap?", ok(f"{L}/minimum_sip")),
    (
        "named",
        "What is the minimum lumpsum investment in HDFC Small Cap?",
        ok(f"{S}/minimum_lumpsum"),
    ),
    ("named", "How is HDFC Mid Cap taxed when I redeem?", ok(f"{M}/tax")),
    ("named", "What is the expense ratio of HDFC Gold ETF FoF?", ok(f"{G}/expense_ratio")),
    ("named", "Exit load for HDFC ELSS Tax Saver fund?", ok(f"{E}/exit_load")),
    ("named", "Which index does HDFC Large Cap track as benchmark?", ok(f"{L}/benchmark")),
    (
        "named",
        "What does the HDFC Gold ETF FoF invest in?",
        ok(f"{G}/underlying_etf", f"{G}/overview"),
    ),
    ("named", "Fund manager of HDFC Small Cap fund", ok(f"{S}/fund_manager")),
    ("named", "How risky is HDFC Mid Cap fund?", ok(f"{M}/riskometer")),
    ("named", "What is the minimum SIP amount for HDFC ELSS?", ok(f"{E}/minimum_sip")),
    (
        "named",
        "Minimum investment for HDFC Large Cap",
        ok(f"{L}/minimum_sip", f"{L}/minimum_lumpsum"),
    ),
    ("named", "HDFC Small Cap investment objective", ok(f"{S}/overview")),
    ("named", "Stamp duty and tax on HDFC Gold ETF FoF redemption", ok(f"{G}/tax")),
    ("named", "exit load hdfc small cap", ok(f"{S}/exit_load")),
    # paraphrases / synonyms
    ("para", "What is the TER of HDFC Large Cap fund", ok(f"{L}/expense_ratio")),
    ("para", "What annual fee does HDFC Mid Cap charge?", ok(f"{M}/expense_ratio")),
    ("para", "Is there a penalty if I withdraw HDFC Small Cap early?", ok(f"{S}/exit_load")),
    ("para", "What's the least I can invest monthly in HDFC Large Cap?", ok(f"{L}/minimum_sip")),
    ("para", "Who manages HDFC Mid Cap fund?", ok(f"{M}/fund_manager")),
    ("para", "How long is my money locked in HDFC ELSS?", ok(f"{E}/elss_lock_in")),
    ("para", "What are the capital gains tax rules for HDFC Large Cap?", ok(f"{L}/tax")),
    ("para", "what charges will I pay on HDFC Small Cap each year", ok(f"{S}/expense_ratio")),
    ("para", "one time minimum amount for HDFC Mid Cap", ok(f"{M}/minimum_lumpsum")),
    ("para", "which benchmark index is HDFC Gold ETF FoF compared against", ok(f"{G}/benchmark")),
    # help articles
    (
        "help",
        "How do I download my capital gains statement?",
        ok("groww-help-cas/statement_download", "groww-help-elss-tax-statement/statement_download"),
    ),
    (
        "help",
        "How can I get my ELSS tax statement?",
        ok("groww-help-elss-tax-statement/statement_download"),
    ),
    ("help", "How do I generate my CAS from CAMS?", ok("groww-help-cas/statement_download")),
    (
        "help",
        "Where can I download my consolidated account statement?",
        ok("groww-help-cas/statement_download"),
    ),
    # ambiguous: topic differs by scheme, none named
    ("ambig", "What's the expense ratio?", AMBIG),
    ("ambig", "What is the exit load?", AMBIG),
    ("ambig", "Who is the fund manager?", AMBIG),
    ("ambig", "What is the minimum SIP amount?", AMBIG),
    ("ambig", "What is the benchmark?", AMBIG),
    # single-scheme topic needs no scheme name
    ("auto", "What is the lock-in period for ELSS?", ok(f"{E}/elss_lock_in")),
    ("auto", "Which fund is the underlying of the gold fund of fund?", ok(f"{G}/underlying_etf")),
    # not covered
    ("ooc", "What is the NAV of HDFC Large Cap today?", NONE),
    ("ooc", "What returns did HDFC Mid Cap give in the last 3 years?", NONE),
    ("ooc", "What is the expense ratio of SBI Bluechip Fund?", NONE),
    ("ooc", "What is the exit load of HDFC Flexi Cap fund?", NONE),
    ("ooc", "Who is the CEO of HDFC Mutual Fund?", NONE),
    ("ooc", "What is the weather in Mumbai today?", NONE),
    ("ooc", "How do I reset my Groww password?", NONE),
    (
        "ooc",
        "What is the minimum SIP for HDFC Gold ETF FoF?",
        NONE,
    ),  # topic missing for that scheme
    ("ooc", "What is the Section 80C deduction limit for HDFC ELSS?", NONE),  # known-absent topic
    ("ooc", "What is the AUM of HDFC Small Cap fund?", NONE),
    ("ooc", "What are the top holdings of HDFC Large Cap?", NONE),
    ("ooc", "Tell me a joke", NONE),
]

HOLDOUT: list[tuple[str, str, object]] = [
    (
        "named",
        "Could you tell me the total expense ratio for the HDFC Mid Cap fund?",
        ok(f"{M}/expense_ratio"),
    ),
    ("named", "What are the exit charges on HDFC Large Cap Fund?", ok(f"{L}/exit_load")),
    ("named", "What is HDFC Small Cap's riskometer classification?", ok(f"{S}/riskometer")),
    ("named", "who runs the HDFC Large Cap fund", ok(f"{L}/fund_manager")),
    ("named", "What benchmark is HDFC ELSS Tax Saver measured against?", ok(f"{E}/benchmark")),
    ("named", "What is the smallest SIP I can start in HDFC Mid Cap?", ok(f"{M}/minimum_sip")),
    ("named", "Give me the lumpsum minimum for HDFC ELSS", ok(f"{E}/minimum_lumpsum")),
    ("named", "How many years is HDFC ELSS locked in?", ok(f"{E}/elss_lock_in")),
    ("named", "What are the tax implications of selling HDFC Gold ETF FoF?", ok(f"{G}/tax")),
    ("named", "Which ETF is the HDFC Gold fund of fund built on?", ok(f"{G}/underlying_etf")),
    ("para", "how much does HDFC Large Cap cost to hold per year", ok(f"{L}/expense_ratio")),
    ("para", "will I be charged if I redeem HDFC Mid Cap within a year", ok(f"{M}/exit_load")),
    ("para", "What is the fund house and category of HDFC Small Cap?", ok(f"{S}/overview")),
    ("para", "minimum amount to begin a monthly SIP in HDFC Small Cap", ok(f"{S}/minimum_sip")),
    ("para", "what is the risk grade of HDFC Large Cap", ok(f"{L}/riskometer")),
    (
        "para",
        "how do I get my account statement from CAMS",
        ok("groww-help-cas/statement_download"),
    ),
    (
        "help",
        "steps to download ELSS report on Groww",
        ok("groww-help-elss-tax-statement/statement_download"),
    ),
    ("ambig", "how much is the TER?", AMBIG),
    ("ambig", "Is there an exit charge?", AMBIG),
    ("ambig", "what is the riskometer level", AMBIG),
    (
        "auto",
        "What is the minimum lock-in for tax saving mutual funds from HDFC?",
        ok(f"{E}/elss_lock_in"),
    ),
    ("ooc", "Which HDFC fund should I buy for the best returns?", NONE),
    ("ooc", "What is the CAGR of HDFC Small Cap over 5 years?", NONE),
    ("ooc", "What is the ISIN of HDFC ELSS?", NONE),
    ("ooc", "What is the fund size of HDFC Mid Cap?", NONE),
    ("ooc", "What is the expense ratio of Axis Bluechip fund?", NONE),
    ("ooc", "How do I change my bank account on Groww?", NONE),
    ("ooc", "What is the capital of France?", NONE),
    ("ooc", "What is the portfolio turnover ratio of HDFC Large Cap?", NONE),
    ("ooc", "What is the minimum SIP for HDFC Gold ETF FoF fund?", NONE),
    ("ooc", "Is the HDFC Large Cap fund a good investment?", NONE),
    ("ooc", "Who are the auditors of HDFC Mutual Fund?", NONE),
]

TOPIC_DESCRIPTORS = {
    "expense_ratio": [
        "Expense ratio of the fund",
        "total expense ratio charged annually as a percentage of assets",
        "annual running cost and fees of the fund",
    ],
    "exit_load": [
        "Exit load of the fund",
        "charge or penalty for redeeming units early",
        "fee for withdrawing money before a period",
    ],
    "minimum_sip": [
        "Minimum SIP amount",
        "smallest monthly systematic investment",
        "least amount to start a SIP each month",
    ],
    "minimum_lumpsum": [
        "Minimum first lumpsum investment",
        "smallest one-time investment amount",
        "minimum additional investment",
    ],
    "elss_lock_in": [
        "Lock-in period of the ELSS fund",
        "how many years investment is locked in",
        "mandatory holding period before redemption",
    ],
    "riskometer": [
        "Riskometer level of the fund",
        "how risky the fund is",
        "risk rating or risk grade of the scheme",
    ],
    "benchmark": [
        "Benchmark index of the fund",
        "index the scheme is compared against",
        "benchmark the fund is measured against",
    ],
    "fund_manager": [
        "Fund manager of the scheme",
        "who manages or runs the fund",
        "name of the portfolio manager",
    ],
    "tax": [
        "Tax implication on redemption",
        "capital gains tax rules and stamp duty",
        "how gains from selling units are taxed",
    ],
    "overview": [
        "Overview and investment objective of the fund",
        "fund house, category and plan",
        "what the scheme aims to achieve",
    ],
    "underlying_etf": ["Underlying fund the scheme invests in", "which ETF the fund of fund holds"],
    "statement_download": [
        "How to download a statement or report",
        "steps to generate consolidated account statement",
        "get capital gains or ELSS tax report",
    ],
}

# ── Scheme aliases and topic synonyms (what the retriever would derive/ship) ───
SCHEME_ALIASES = {
    L: ["hdfc large cap", "large cap", "largecap", "large-cap"],
    M: ["hdfc mid cap", "mid cap", "midcap", "mid-cap"],
    S: ["hdfc small cap", "small cap", "smallcap", "small-cap"],
    E: ["hdfc elss", "elss", "tax saver", "taxsaver"],
    G: ["gold etf", "gold fund of fund", "gold fof", "gold fund", "hdfc gold"],
}
TOPIC_SYNONYMS = {
    "expense_ratio": [
        "expense ratio",
        "ter",
        "total expense",
        "annual fee",
        "annual charge",
        "charges",
        "management fee",
        "expense",
    ],
    "exit_load": [
        "exit load",
        "exit fee",
        "redemption charge",
        "penalty",
        "withdraw early",
        "withdrawal charge",
    ],
    "minimum_sip": [
        "minimum sip",
        "min sip",
        "sip amount",
        "monthly invest",
        "per month",
        "monthly",
        "sip",
    ],
    "minimum_lumpsum": ["lumpsum", "lump sum", "one time", "one-time", "first investment"],
    "elss_lock_in": ["lock-in", "lock in", "lockin", "locked"],
    "riskometer": ["riskometer", "risk level", "risk rating", "how risky", "risky", "risk"],
    "benchmark": ["benchmark", "index", "compared against"],
    "fund_manager": ["fund manager", "who manages", "managed by", "manager"],
    "tax": ["tax", "taxed", "capital gains tax", "stcg", "ltcg", "stamp duty"],
    "statement_download": [
        "download",
        "statement",
        "cas ",
        "generate my cas",
        "tax report",
        "elss report",
    ],
    "underlying_etf": ["underlying", "invest in", "invests in", "what does the"],
    "overview": ["objective", "about", "category", "fund house", "overview"],
}
# "minimum investment" without a qualifier means either minimum section.
MULTI = {
    "minimum investment": ["minimum_sip", "minimum_lumpsum"],
    "min investment": ["minimum_sip", "minimum_lumpsum"],
}
UNSUPPORTED = [
    "nav",
    "returns",
    "return ",
    "aum",
    "holdings",
    "portfolio",
    "joke",
    "weather",
    "password",
    "ceo",
    "80c",
    "section 80c",
]
# Topics whose answer differs per scheme (so an unnamed scheme is ambiguous).
SCHEME_VARYING = {
    "expense_ratio",
    "exit_load",
    "minimum_sip",
    "minimum_lumpsum",
    "riskometer",
    "benchmark",
    "fund_manager",
    "tax",
    "overview",
}
FOREIGN = [
    "sbi",
    "flexi cap",
    "icici",
    "axis",
    "nippon",
    "kotak",
    "parag",
]  # AMCs/schemes not in the registry


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\- ]", " ", text.lower())).strip()


def find_schemes(q: str) -> list[str]:
    qn = " " + norm(q) + " "
    found = []
    for sid, aliases in SCHEME_ALIASES.items():
        if any(f" {a} " in qn or a in qn for a in aliases):
            found.append(sid)
    return found


def find_topics(q: str) -> list[str]:
    qn = " " + norm(q) + " "
    for phrase, topics in MULTI.items():
        if phrase in qn:
            return list(topics)
    topics = []
    for topic, words in TOPIC_SYNONYMS.items():
        if any((f" {w.strip()} " in qn) for w in words):
            topics.append(topic)
    if "statement_download" in topics and len(topics) > 1:
        return ["statement_download"]
    # specific beats generic: drop 'overview'/'tax' noise when a stronger topic exists
    if len(topics) > 1:
        for weak in ("overview", "underlying_etf", "minimum_sip"):
            if weak in topics and len(topics) > 1 and weak != "minimum_sip":
                topics.remove(weak)
    return topics


def strip_scheme_words(q: str, schemes: list[str]) -> str:
    out = q
    for sid in schemes:
        for a in sorted(SCHEME_ALIASES[sid], key=len, reverse=True):
            out = re.sub(re.escape(a), " ", out, flags=re.I)
    out = re.sub(r"\b(hdfc|fund|mutual|direct|growth|plan)\b", " ", out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip() or q


# ── Index ─────────────────────────────────────────────────────────────────────


@dataclass
class Index:
    ids: list[str]  # "scheme/section"
    schemes: list[str]
    sections: list[str]
    texts: list[str]
    vec: np.ndarray  # stored vectors (with scheme-name prefix)
    vec_np: np.ndarray  # re-embedded without the prefix
    bm25_tokens: list[list[str]]


def load_index(embedder) -> Index:
    col = chromadb.PersistentClient(path=str(ROOT / "chroma_db")).get_collection("groww_corpus")
    res = col.get(include=["documents", "metadatas", "embeddings"])
    order = sorted(
        range(len(res["ids"])),
        key=lambda i: (res["metadatas"][i]["scheme_id"], res["metadatas"][i]["section_key"]),
    )
    texts = [res["documents"][i] for i in order]
    metas = [res["metadatas"][i] for i in order]
    vec = np.array([res["embeddings"][i] for i in order], dtype=np.float32)
    # Variant: drop the "<scheme name> — " prefix so section words are not diluted.
    no_prefix = [
        t.split(" — ", 1)[1] if (" — " in t and m["document_type"] == "scheme_page") else t
        for t, m in zip(texts, metas, strict=True)
    ]
    vec_np = np.array(embedder.embed_passages(no_prefix), dtype=np.float32)
    return Index(
        ids=[f"{m['scheme_id']}/{m['section_key']}" for m in metas],
        schemes=[m["scheme_id"] for m in metas],
        sections=[m["section_key"] for m in metas],
        texts=texts,
        vec=vec,
        vec_np=vec_np,
        bm25_tokens=[norm(t).split() for t in texts],
    )


def bm25_scores(idx: Index, q: str, k1: float = 1.5, b: float = 0.75) -> np.ndarray:
    docs = idx.bm25_tokens
    n = len(docs)
    avg = sum(len(d) for d in docs) / n
    df = Counter(t for d in docs for t in set(d))
    scores = np.zeros(n)
    for term in norm(q).split():
        if term not in df:
            continue
        idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
        for i, d in enumerate(docs):
            tf = d.count(term)
            if tf:
                scores[i] += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(d) / avg))
    return scores


# ── Strategies: each returns (status, ranked ids, top dense score) ─────────────
# status: "answer" | "ambiguous" | "none"


def rank(idx: Index, sims: np.ndarray, allowed: list[int]) -> list[int]:
    return sorted(allowed, key=lambda i: -sims[i])


def s0(idx, q, qv, qv_np):
    sims = idx.vec @ qv
    order = rank(idx, sims, list(range(len(idx.ids))))
    return "answer", [idx.ids[i] for i in order], float(sims[order[0]])


def scheme_allowed(idx, q):
    sch = find_schemes(q)
    allowed = [i for i, s in enumerate(idx.schemes) if (not sch or s in sch)]
    return sch, allowed


def s1(idx, q, qv, qv_np):
    sch, allowed = scheme_allowed(idx, q)
    sims = idx.vec @ qv
    order = rank(idx, sims, allowed)
    return "answer", [idx.ids[i] for i in order], float(sims[order[0]])


def routed(idx, q, qv, vecs, fallback_vec):
    """Scheme filter + topic routing; dense inside the candidates."""
    ql = norm(q)
    if any(w in ql for w in FOREIGN) or any(
        re.search(rf"\b{re.escape(w.strip())}\b", ql) for w in UNSUPPORTED
    ):
        return "none", [], 0.0
    sch = find_schemes(q)
    topics = find_topics(q)
    allowed = [i for i, s in enumerate(idx.schemes) if (not sch or s in sch)]
    if topics:
        cand = [i for i in allowed if idx.sections[i] in topics]
        if not cand:
            return "none", [], 0.0  # topic known but the named scheme has no such chunk
        if not sch and set(topics) & SCHEME_VARYING:
            have = {idx.schemes[i] for i in cand}
            if len(have) > 1:
                return "ambiguous", [idx.ids[i] for i in cand], 0.0
        sims = vecs @ qv
        order = rank(idx, sims, cand)
        return "answer", [idx.ids[i] for i in order], float(sims[order[0]])
    sims = fallback_vec @ qv
    order = rank(idx, sims, allowed)
    return "answer", [idx.ids[i] for i in order], float(sims[order[0]])


def s2(idx, q, qv, qv_np):
    return routed(idx, q, qv, idx.vec, idx.vec)


def s3(idx, q, qv, qv_np):
    sch, allowed = scheme_allowed(idx, q)
    dense = idx.vec @ qv
    bm = bm25_scores(idx, q)
    d_rank = {i: r for r, i in enumerate(rank(idx, dense, allowed))}
    b_rank = {i: r for r, i in enumerate(sorted(allowed, key=lambda i: -bm[i]))}
    fused = {i: 1 / (60 + d_rank[i]) + (1 / (60 + b_rank[i]) if bm[i] > 0 else 0) for i in allowed}
    order = sorted(allowed, key=lambda i: -fused[i])
    return "answer", [idx.ids[i] for i in order], float(dense[order[0]])


def s4(idx, q, qv, qv_np):
    sch, allowed = scheme_allowed(idx, q)
    sims = idx.vec_np @ qv_np
    order = rank(idx, sims, allowed)
    return "answer", [idx.ids[i] for i in order], float(sims[order[0]])


STRATS = {
    "S0 dense": s0,
    "S1 +scheme": s1,
    "S2 +topic route": s2,
    "S3 hybrid BM25": s3,
    "S4 no-prefix dense": s4,
}


def evaluate(idx, embedder, probes, verbose: bool, tau_dense: float = 0.76, tau_topic: float = 0.0):
    qvs = {q: np.array(embedder.embed_query(q), dtype=np.float32) for _, q, _ in probes}
    qvs_np = {
        q: np.array(embedder.embed_query(strip_scheme_words(q, find_schemes(q))), dtype=np.float32)
        for _, q, _ in probes
    }

    def s5(idx, q, qv, qv_np):  # routed; no-prefix dense (stripped query) when no topic matches
        ql = norm(q)
        if any(w in ql for w in FOREIGN) or any(
            re.search(rf"\b{re.escape(w.strip())}\b", ql) for w in UNSUPPORTED
        ):
            return "none", [], 0.0
        sch = find_schemes(q)
        topics = find_topics(q)
        if topics:
            return routed(idx, q, qv, idx.vec, idx.vec)
        allowed = [i for i, s in enumerate(idx.schemes) if (not sch or s in sch)]
        sims = idx.vec_np @ qv_np
        order = rank(idx, sims, allowed)
        return "answer", [idx.ids[i] for i in order], float(sims[order[0]])

    desc_keys, desc_txt = [], []
    for t, ds in TOPIC_DESCRIPTORS.items():
        for d in ds:
            desc_keys.append(t)
            desc_txt.append(d)
    desc_vec = np.array(embedder.embed_passages(desc_txt), dtype=np.float32)

    def topic_by_embedding(qv_np):
        sims = desc_vec @ qv_np
        best: dict[str, float] = {}
        for t, v in zip(desc_keys, sims, strict=True):
            best[t] = max(best.get(t, -1), float(v))
        ranked = sorted(best.items(), key=lambda kv: -kv[1])
        return ranked

    def s6(idx, q, qv, qv_np):  # keyword routing; unmatched topic must clear the dense threshold
        ql = norm(q)
        if any(w in ql for w in FOREIGN):
            return "none", [], 0.0
        if find_topics(q):
            return routed(idx, q, qv, idx.vec, idx.vec)
        status, ranked, top = s1(idx, q, qv, qv_np)
        return (status, ranked, top) if top >= tau_dense else ("none", [], top)

    def s_router(idx, q, qv, qv_np, use_keywords):
        ql = norm(q)
        if any(w in ql for w in FOREIGN):
            return "none", [], 0.0
        sch = find_schemes(q)
        topics = find_topics(q) if use_keywords else []
        if not topics:
            ranked_topics = topic_by_embedding(qv_np)
            t1, v1 = ranked_topics[0]
            if v1 < tau_topic:
                return "none", [], v1
            topics = [t1]
        allowed = [i for i, sc in enumerate(idx.schemes) if (not sch or sc in sch)]
        cand = [i for i in allowed if idx.sections[i] in topics]
        if not cand:
            return "none", [], 0.0
        if not sch and set(topics) & SCHEME_VARYING and len({idx.schemes[i] for i in cand}) > 1:
            return "ambiguous", [idx.ids[i] for i in cand], 0.0
        sims = idx.vec @ qv
        order = rank(idx, sims, cand)
        return "answer", [idx.ids[i] for i in order], float(sims[order[0]])

    strategies = dict(STRATS)
    strategies["S5 route + no-prefix fallback"] = s5
    strategies["S6 route + score gate"] = s6
    strategies["S7 embedding topic router"] = lambda i, q, a, b: s_router(i, q, a, b, False)
    strategies["S8 keyword then embedding"] = lambda i, q, a, b: s_router(i, q, a, b, True)

    report = {}
    for name, fn in strategies.items():
        groups: dict[str, list[bool]] = {}
        top3: dict[str, list[bool]] = {}
        scores_in, scores_ooc, misses = [], [], []
        for group, q, expected in probes:
            status, ranked, top = fn(idx, q, qvs[q], qvs_np[q])
            if expected == AMBIG:
                good = status == "ambiguous"
                good3 = good
            elif expected == NONE:
                good = status == "none"  # routing can reject outright; dense-only strategies cannot
                good3 = good
                scores_ooc.append(top)
            else:
                good = status == "answer" and bool(ranked) and ranked[0] in expected
                good3 = status == "answer" and bool(set(ranked[:3]) & expected)
                scores_in.append(top)
            groups.setdefault(group, []).append(good)
            top3.setdefault(group, []).append(good3)
            if not good:
                misses.append((q, status, ranked[:2], expected))
        report[name] = (groups, top3, scores_in, scores_ooc, misses)
        if verbose:
            print(f"\n=== {name}: misses ===")
            for q, st, r, e in misses:
                exp = e if isinstance(e, str) else sorted(e)
                print(f"  - {q}\n      got {st} {r}   expected {exp}")
    return report, strategies


def summarise(title, probes, report):
    order = ["named", "para", "help", "auto", "ambig", "ooc"]
    counts = Counter(g for g, _, _ in probes)
    present = [g for g in order if counts[g]]
    print(
        f"\n##### {title}: top-1 correct per group (n)  "
        + "  ".join(f"{g}({counts[g]})" for g in present)
    )
    for name, (groups, top3, _s_in, _s_ooc, _) in report.items():
        cells = "  ".join(f"{sum(groups[g]):>2}/{len(groups[g]):<2}" for g in present)
        scored = [g for g in present if g not in ("ambig", "ooc")]
        n = sum(len(groups[g]) for g in scored)
        t1 = sum(sum(groups[g]) for g in scored) / n
        t3 = sum(sum(top3[g]) for g in scored) / n
        right = sum(sum(groups[g]) for g in present)
        total = sum(len(groups[g]) for g in present)
        print(
            f"{name:30s} {cells}   in-corpus top-1 {t1:5.1%} top-3 {t3:5.1%} | all {right}/{total}"
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--tau-dense", type=float, default=0.76)
    ap.add_argument("--tau-topic", type=float, default=0.0)
    args = ap.parse_args()
    embedder = get_embedder()
    idx = load_index(embedder)
    for title, probes in (("TUNING set", PROBES), ("HELD-OUT set", HOLDOUT)):
        report, _ = evaluate(idx, embedder, probes, args.verbose, args.tau_dense, args.tau_topic)
        summarise(title, probes, report)
        print("  dense top-1 score ranges:")
        for name in ("S0 dense", "S4 no-prefix dense"):
            _, _, s_in, s_ooc, _ = report[name]
            if s_in and s_ooc:
                srt = sorted(s_in)
                share = sum(x > max(s_ooc) for x in s_in) / len(s_in)
                print(
                    f"    {name:20s} in-corpus min {min(s_in):.3f} median {srt[len(srt) // 2]:.3f} | not-covered max {max(s_ooc):.3f}"
                    f" | share of in-corpus answers above the best not-covered score: {share:.0%}"
                )
    print(
        "\n##### tau_topic sweep for S7 (embedding topic router): all-correct / in-scope answered / not-covered rejected"
    )
    for title, probes in (("tuning", PROBES), ("held-out", HOLDOUT)):
        for tau in (0.0, 0.5, 0.55, 0.6, 0.65):
            report, _ = evaluate(idx, embedder, probes, False, args.tau_dense, tau)
            groups, top3, *_ = report["S7 embedding topic router"]
            ins = sum(sum(groups[g]) for g in groups if g not in ("ambig", "ooc"))
            n_in = sum(len(groups[g]) for g in groups if g not in ("ambig", "ooc"))
            amb = (sum(groups.get("ambig", [])), len(groups.get("ambig", [])))
            ooc = (sum(groups.get("ooc", [])), len(groups.get("ooc", [])))
            print(
                f"  {title:9s} tau={tau:.2f}  in-scope correct {ins}/{n_in}  ambiguous {amb[0]}/{amb[1]}  not-covered rejected {ooc[0]}/{ooc[1]}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
