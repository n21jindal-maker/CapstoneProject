"""Retriever (task 1.7): scheme resolution, topic routing, candidate ranking. No model download."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from src.core import retriever as rt
from src.core.config import settings
from src.core.embedder import QUERY_INSTRUCTION, FakeEmbedder, ModelIdentity
from src.core.registry import SourceRegistry
from src.core.retriever import Retriever, derive_aliases, normalise
from src.core.vector_store import Chunk, EmbeddingModelMismatch, VectorStore
from src.ingestion.embedding import embed_and_store

REGISTRY = SourceRegistry(path=Path("config/source_registry.yaml"))
L, M, S, E, G = "hdfc-large-cap", "hdfc-mid-cap", "hdfc-small-cap", "hdfc-elss", "hdfc-gold-etf-fof"
CAS, ELSS_STMT = "groww-help-cas", "groww-help-elss-tax-statement"

# Descriptors share words with the test questions so the bag-of-words fake embedder can route.
DESCRIPTORS = """
topics:
  exit_load: ["exit load charge penalty redeem"]
  expense_ratio: ["expense ratio fee annual"]
  minimum_sip: ["minimum sip monthly amount"]
  minimum_lumpsum: ["minimum lumpsum one time amount"]
  elss_lock_in: ["lock in period years"]
  statement_download: ["download statement report cas"]
unsupported_terms: [nav, ceo, portfolio turnover]
unknown_scheme_terms: [sbi, flexi cap, bluechip]
"""


def _chunk(scheme: str, section: str, text: str, doc: str = "scheme_page") -> Chunk:
    return Chunk(
        chunk_id=f"{scheme}-{section}",
        scheme_id=scheme,
        source_url=f"https://groww.in/{scheme}",
        document_type=doc,
        fetched_on=date(2026, 11, 25),
        content_hash=f"h-{scheme}-{section}",
        text=text,
        section_key=section,
    )


def _corpus() -> list[Chunk]:
    chunks = []
    for sid in (L, M, S, E, G):
        chunks.append(_chunk(sid, "exit_load", f"{sid} exit load charge penalty redeem 1 percent"))
        chunks.append(_chunk(sid, "expense_ratio", f"{sid} expense ratio fee annual 0.9"))
    for sid in (L, M, S, E):  # the Gold FoF has no SIP (topic_missing)
        chunks.append(_chunk(sid, "minimum_sip", f"{sid} minimum sip monthly amount 100"))
        chunks.append(_chunk(sid, "minimum_lumpsum", f"{sid} minimum lumpsum one time amount 500"))
    chunks.append(_chunk(E, "elss_lock_in", "hdfc elss lock in period 3 years"))
    chunks.append(_chunk(CAS, "statement_download", "download cas statement steps", "help_article"))
    chunks.append(
        _chunk(ELSS_STMT, "statement_download", "download elss tax report steps", "help_article")
    )
    return chunks


@pytest.fixture
async def embedder() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
async def store(embedder) -> VectorStore:
    store = VectorStore.in_memory("t_retriever")
    await embed_and_store(_corpus(), embedder, store)
    return store


@pytest.fixture
def descriptors(tmp_path) -> Path:
    path = tmp_path / "descriptors.yaml"
    path.write_text(DESCRIPTORS, encoding="utf-8")
    return path


@pytest.fixture
def retriever(store, embedder, descriptors) -> Retriever:
    return Retriever(
        store,
        embedder,
        REGISTRY,
        descriptors_path=descriptors,
        topic_threshold=0.2,
        topic_margin=0.02,
        score_floor=0.0,
    )


def ids(result) -> list[str]:
    return [h.chunk_id for h in result.hits]


class TestSchemeResolution:
    @pytest.mark.parametrize(
        ("question", "expected"),
        [
            ("exit load of HDFC Large Cap Fund Direct Growth", [L]),
            ("exit load large cap", [L]),
            ("exit load largecap", [L]),
            ("exit load of HDFC Mid-Cap", [M]),
            ("exit load midcap", [M]),
            ("exit load HDFC small cap fund", [S]),
            ("what is the lock in of elss", [E]),
            ("expense ratio of the tax saver fund", [E]),
            ("expense ratio of HDFC Gold ETF fund of fund", [G]),
            ("expense ratio of the gold fund", [G]),
            ("exit load of large cap and mid cap", [L, M]),
            ("exit load of HDFC", []),
            ("what is the exit load", []),
        ],
    )
    def test_alias_variants(self, retriever, question, expected):
        assert sorted(retriever.resolve_schemes(question)) == sorted(expected)

    def test_aliases_come_from_the_registry_name_and_extra_aliases(self):
        by_id = {s.scheme_id: s for s in REGISTRY.active_schemes()}
        large = derive_aliases(by_id[L])
        assert {"hdfc large cap", "large cap", "largecap"} <= set(large)
        assert {"elss", "tax saver"} <= set(derive_aliases(by_id[E]))
        assert "gold fund" in derive_aliases(by_id[G])

    def test_help_articles_are_never_scheme_aliases(self, retriever):
        retriever.resolve_schemes("x")
        assert CAS not in retriever._aliases and ELSS_STMT not in retriever._aliases


class TestRetrieval:
    def test_scheme_and_topic_pick_the_chunk(self, retriever):
        r = retriever.retrieve("exit load of hdfc mid cap")
        assert r.status == "answer" and r.topics == ("exit_load",) and r.scheme_ids == (M,)
        assert ids(r) == [f"{M}-exit_load"]  # other schemes' exit loads are not candidates

    def test_results_carry_scores_in_unit_range_best_first_within_a_topic(self, retriever):
        r = retriever.retrieve("exit load of large cap and mid cap", top_k=5)
        assert set(ids(r)) == {f"{L}-exit_load", f"{M}-exit_load"}
        scores = [h.score for h in r.hits]
        assert scores == sorted(scores, reverse=True)
        assert all(0.0 <= s <= 1.0 for s in scores)

    def test_top_k_limits_results(self, retriever):
        r = retriever.retrieve("exit load of large cap and mid cap", top_k=1)
        assert len(r.hits) == 1

    def test_help_article_stays_eligible_when_a_scheme_is_named(self, retriever):
        r = retriever.retrieve("download the statement report for elss")
        assert r.status == "answer" and r.scheme_ids == (E,)
        assert {f"{CAS}-statement_download", f"{ELSS_STMT}-statement_download"} == set(ids(r))

    def test_help_topic_needs_no_scheme(self, retriever):
        r = retriever.retrieve("download statement report cas")
        assert r.status == "answer"  # help articles are scheme-independent: no ambiguity
        assert ids(r)[0] == f"{CAS}-statement_download"

    def test_single_scheme_topic_resolves_without_a_scheme(self, retriever):
        r = retriever.retrieve("what is the lock in period years")
        assert r.status == "answer" and ids(r) == [f"{E}-elss_lock_in"]


class TestAmbiguity:
    def test_scheme_varying_topic_without_a_scheme_is_ambiguous(self, retriever):
        r = retriever.retrieve("what is the exit load charge")
        assert r.status == "ambiguous_scheme"
        assert set(r.candidate_scheme_ids) == {L, M, S, E, G}
        assert r.topics == ("exit_load",)

    def test_naming_a_scheme_resolves_it(self, retriever):
        assert retriever.retrieve("exit load charge of small cap").status == "answer"


class TestNotCovered:
    def test_topic_the_named_scheme_lacks(self, retriever):
        r = retriever.retrieve("minimum sip monthly amount for hdfc gold fund")
        assert (r.status, r.reason) == ("not_covered", rt.TOPIC_MISSING)

    def test_unplaced_question_has_no_fallback_and_carries_search_terms(self, retriever):
        r = retriever.retrieve("tell me about the weather in mumbai")
        assert (r.status, r.reason) == ("not_covered", rt.TOPIC_UNPLACED)
        assert r.hits == () and "weather" in r.search_terms and "mumbai" in r.search_terms
        assert "the" not in r.search_terms

    @pytest.mark.parametrize(
        "question",
        [
            "exit load of SBI Bluechip fund",
            "exit load of the HDFC Flexi Cap fund",
            "exit load of HDFC Balanced Advantage fund",  # an HDFC scheme we do not hold
        ],
    )
    def test_unknown_scheme_is_never_answered_with_the_nearest_chunk(self, retriever, question):
        r = retriever.retrieve(question)
        assert (r.status, r.reason) == ("not_covered", rt.UNKNOWN_SCHEME) and r.hits == ()

    def test_hdfc_mutual_fund_is_not_an_unknown_scheme(self, retriever):
        r = retriever.retrieve("what is the exit load charge of the HDFC mutual fund large cap")
        assert r.status == "answer"

    def test_empty_corpus_is_distinguishable(self, embedder, descriptors):
        r = Retriever(
            VectorStore.in_memory("t_retriever_empty"),
            embedder,
            REGISTRY,
            descriptors_path=descriptors,
        ).retrieve("exit load of large cap")
        assert (r.status, r.reason) == ("not_covered", rt.CORPUS_EMPTY)  # edge-case 1.16

    def test_blank_question(self, retriever):
        assert retriever.retrieve("   ").reason == rt.EMPTY_QUESTION

    def test_low_chunk_score_is_below_floor(self, store, embedder, descriptors):
        r = Retriever(
            store,
            embedder,
            REGISTRY,
            descriptors_path=descriptors,
            topic_threshold=0.2,
            score_floor=0.99,
        ).retrieve("exit load of mid cap")
        assert (r.status, r.reason) == ("not_covered", rt.BELOW_FLOOR)


class TestUnsupportedAttributes:
    def test_question_only_about_an_unsupported_attribute(self, retriever):
        r = retriever.retrieve("what is the nav of hdfc large cap")
        assert (r.status, r.reason) == ("not_covered", rt.UNSUPPORTED_ATTRIBUTE)
        assert r.unsupported_terms == ("nav",) and r.scheme_ids == (L,)

    def test_multiword_unsupported_term(self, retriever):
        r = retriever.retrieve("what is the portfolio turnover of hdfc large cap")
        assert r.reason == rt.UNSUPPORTED_ATTRIBUTE

    def test_supported_part_of_a_mixed_question_still_answers(self, retriever):
        r = retriever.retrieve("nav and exit load charge of hdfc mid cap")
        assert r.status == "answer" and ids(r) == [f"{M}-exit_load"]
        assert r.unsupported_terms == ("nav",)  # the answer must say NAV is not covered

    def test_matching_is_by_whole_word(self, retriever):
        # "navigate" and "ceo" inside other words must not trigger the filter
        r = retriever.retrieve("how to navigate the exit load charge of mid cap")
        assert r.status == "answer" and r.unsupported_terms == ()


class TestMultipleTopics:
    def test_close_second_topic_is_also_a_candidate_and_best_topic_comes_first(
        self, store, embedder, descriptors
    ):
        r = Retriever(
            store,
            embedder,
            REGISTRY,
            descriptors_path=descriptors,
            topic_threshold=0.2,
            topic_margin=1.0,  # everything above the floor counts
            score_floor=0.0,
        ).retrieve("minimum sip monthly amount of hdfc large cap")
        assert r.topics[0] == "minimum_sip" and len(r.topics) >= 2
        assert ids(r)[0] == f"{L}-minimum_sip"  # router's preferred section ranks first

    def test_far_second_topic_is_not_added(self, retriever):
        r = retriever.retrieve("exit load charge penalty redeem of hdfc large cap")
        assert r.topics == ("exit_load",)


class TestEmbeddingPaths:
    def test_questions_use_the_query_path_and_descriptors_the_passage_path(
        self, retriever, embedder
    ):
        embedder.passage_calls.clear()
        embedder.query_calls.clear()
        retriever.retrieve("exit load of mid cap")
        assert all(not q.startswith(QUERY_INSTRUCTION) for q in embedder.query_calls)
        assert embedder.query_calls  # the instruction is added inside the embedder, not here
        descriptor_texts = [t for batch in embedder.passage_calls for t in batch]
        assert "exit load charge penalty redeem" in descriptor_texts  # embedded as a passage
        assert not any("exit load of mid cap" in t for t in descriptor_texts)

    def test_descriptors_are_embedded_once(self, retriever, embedder):
        embedder.passage_calls.clear()  # drop the corpus embedding done by the fixture
        retriever.retrieve("exit load of mid cap")
        retriever.retrieve("expense ratio of mid cap")
        assert len(embedder.passage_calls) == 1

    def test_routing_text_has_scheme_words_removed(self, retriever):
        named = retriever.resolve_schemes("exit load of HDFC Mid Cap Fund")
        assert normalise(
            retriever._strip_scheme_words("exit load of HDFC Mid Cap Fund", named)
        ) == ("exit load of")


class TestModelGuard:
    async def test_collection_from_another_model_is_refused(self, descriptors):
        store = VectorStore.in_memory("t_retriever_guard")
        await embed_and_store(_corpus(), FakeEmbedder(), store)

        class Other(FakeEmbedder):
            @property
            def identity(self):
                return ModelIdentity("another-model", "x", settings.embedding_dimensions)

        with pytest.raises(EmbeddingModelMismatch):
            Retriever(store, Other(), REGISTRY, descriptors_path=descriptors).retrieve("exit load")


def test_shipped_descriptors_cover_every_section_key():
    import yaml

    from src.ingestion.sections import SECTION_KEYS

    raw = yaml.safe_load(Path(settings.topic_descriptors_path).read_text(encoding="utf-8"))
    assert set(raw["topics"]) == set(SECTION_KEYS)
    assert all(len(v) >= 1 for v in raw["topics"].values())
