"""Source-domain allowlist at answer time (task 1.10; edge-case 1.14)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from src.core import answer_generator as ag
from src.core.answer_generator import FactsAnswerGenerator
from src.core.registry import SourceRegistry, host_on_domains
from src.core.retriever import Retriever
from src.core.vector_store import VectorStore
from src.ingestion.embedding import embed_and_store
from tests.unit.test_answer_generator import EXIT_Q, FakeLLM
from tests.unit.test_answer_generator import embedder as embedder  # noqa: F401  (fixture)
from tests.unit.test_retriever import DESCRIPTORS, _chunk, _corpus

REAL_YAML = Path("config/source_registry.yaml")


class TestHostMatching:
    @pytest.mark.parametrize(
        "url",
        [
            "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth",
            "https://groww.in",
            "https://GROWW.IN/x",  # host names are case-insensitive
            "https://www.groww.in/x",  # a subdomain of an allowed domain
            "https://groww.in:443/x",
            "https://groww.in./x",  # a fully qualified trailing dot
        ],
    )
    def test_allowed(self, url):
        assert host_on_domains(url, ["groww.in"])

    @pytest.mark.parametrize(
        "url",
        [
            "https://groww.in.evil.com/x",  # the allowed name as a prefix of another host
            "https://evil.com/groww.in",  # ...in the path
            "https://evil.com/?u=groww.in",  # ...in the query
            "https://groww.in@evil.com/x",  # ...as userinfo
            "https://evil.com#groww.in",
            "https://notgroww.in/x",  # shares a suffix but is another domain
            "https://xgroww.in/x",
            "http://groww.in/x",  # not https
            "ftp://groww.in/x",
            "//groww.in/x",
            "groww.in/x",
            "https://",
            "",
            "https://groww.in/x y",  # whitespace
            "https://groww.in/x\n",
            "https://[::1/x",  # unparseable
        ],
    )
    def test_blocked(self, url):
        assert not host_on_domains(url, ["groww.in"])

    def test_no_domains_allows_nothing(self):
        assert not host_on_domains("https://groww.in/x", [])

    def test_registry_methods_use_the_strict_check(self):
        registry = SourceRegistry(path=REAL_YAML)
        assert registry.is_citation_allowed("https://groww.in/mutual-funds/x")
        assert not registry.is_citation_allowed("https://groww.in.evil.com/x")
        assert registry.is_refusal_domain(
            "https://www.amfiindia.com/investor-corner/knowledge-center"
        )
        assert not registry.is_refusal_domain("https://amfiindia.com.evil.com/x")
        assert not registry.is_refusal_domain("https://groww.in/x")

    def test_every_registered_source_url_passes(self):
        registry = SourceRegistry(path=REAL_YAML)
        assert all(registry.is_citation_allowed(u) for u in registry.source_urls())


@pytest.fixture
def registry_file(tmp_path) -> Path:
    path = tmp_path / "source_registry.yaml"
    shutil.copy(REAL_YAML, path)
    return path


def _edit(path: Path, old: str, new: str) -> None:
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    stat = path.stat()
    os.utime(
        path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000)
    )  # a visible mtime change


class TestRegistryReload:
    def test_edit_takes_effect_without_a_restart(self, registry_file):
        registry = SourceRegistry(path=registry_file)
        url = "https://groww.in/mutual-funds/x"
        assert registry.is_citation_allowed(url) and not registry.reload_if_changed()
        _edit(registry_file, '  - "groww.in"\n\n# ── Refusal', '  - "example.org"\n\n# ── Refusal')
        assert registry.reload_if_changed() is True
        assert not registry.is_citation_allowed(url)
        assert registry.is_citation_allowed("https://example.org/x")

    def test_a_broken_edit_keeps_the_last_good_registry(self, registry_file):
        registry = SourceRegistry(path=registry_file)
        _edit(registry_file, "sources:", "sources: [oops")
        assert registry.reload_if_changed() is False
        assert registry.is_citation_allowed("https://groww.in/x")
        assert not registry.reload_if_changed()  # not retried until the file changes again

    def test_a_deleted_file_does_not_crash(self, registry_file):
        registry = SourceRegistry(path=registry_file)
        registry_file.unlink()
        assert registry.reload_if_changed() is False
        assert registry.is_citation_allowed("https://groww.in/x")


@pytest.fixture
def descriptors(tmp_path) -> Path:
    path = tmp_path / "descriptors.yaml"
    path.write_text(DESCRIPTORS, encoding="utf-8")
    return path


async def _generator(registry, embedder, descriptors, chunks, *replies):
    store = VectorStore.in_memory("t_allowlist")
    await embed_and_store(chunks, embedder, store)
    retriever = Retriever(
        store,
        embedder,
        registry,
        descriptors_path=descriptors,
        topic_threshold=0.2,
        topic_margin=0.02,
        score_floor=0.0,
    )
    llm = FakeLLM(*replies)
    return FactsAnswerGenerator(retriever, llm, registry=registry), llm


class TestAnswerTimeCheck:
    async def test_allowed_domain_is_cited(self, registry_file, embedder, descriptors):
        gen, _ = await _generator(
            SourceRegistry(path=registry_file), embedder, descriptors, _corpus(),
            "The exit load is 1 percent.",
        )  # fmt: skip
        a = await gen.answer(EXIT_Q)
        assert a.status == "answered" and a.citation.source_url == "https://groww.in/hdfc-mid-cap"

    async def test_removing_a_domain_blocks_already_ingested_chunks_at_once(
        self, registry_file, embedder, descriptors
    ):
        """Edge-case 1.14: chunks were ingested while groww.in was allowed; the registry then changed."""
        registry = SourceRegistry(path=registry_file)
        gen, llm = await _generator(
            registry, embedder, descriptors, _corpus(), "The exit load is 1 percent."
        )
        assert (await gen.answer(EXIT_Q)).status == "answered"
        gen._cache.clear()

        _edit(registry_file, '  - "groww.in"\n\n# ── Refusal', '  - "example.org"\n\n# ── Refusal')
        calls_before = len(llm.calls)
        blocked = await gen.answer(EXIT_Q)  # no restart, no re-ingestion
        assert (blocked.status, blocked.reason) == ("not_covered", ag.CITATION_NOT_ALLOWED)
        assert blocked.answer is None and blocked.citation is None and blocked.search_terms
        assert len(llm.calls) == calls_before  # the model is not even asked

        _edit(registry_file, '  - "example.org"\n\n# ── Refusal', '  - "groww.in"\n\n# ── Refusal')
        assert (await gen.answer(EXIT_Q)).status == "answered"  # and back again

    async def test_a_cached_answer_cannot_outlive_its_domain(
        self, registry_file, embedder, descriptors
    ):
        registry = SourceRegistry(path=registry_file)
        gen, llm = await _generator(
            registry, embedder, descriptors, _corpus(), "The exit load is 1 percent."
        )
        await gen.answer(EXIT_Q)  # now cached
        _edit(registry_file, '  - "groww.in"\n\n# ── Refusal', '  - "example.org"\n\n# ── Refusal')
        assert (await gen.answer(EXIT_Q)).reason == ag.CITATION_NOT_ALLOWED
        assert len(llm.calls) == 1

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://groww.in.evil.com/x",
            "https://evil.com/groww.in",
            "http://groww.in/x",  # downgraded to http
            "https://other.example.org/x",
        ],
    )
    async def test_chunk_pages_off_the_allowlist_never_become_the_citation(
        self, registry_file, embedder, descriptors, bad_url
    ):
        chunks = [c for c in _corpus() if c.document_type != "help_article"]
        from dataclasses import replace

        # Two help articles on the same topic: one on a blocked host, one allowed.
        chunks += [
            replace(
                _chunk("groww-help-cas", "statement_download", "download cas statement steps", "help_article"),
                source_url=bad_url,
            ),
            _chunk("groww-help-elss-tax-statement", "statement_download", "download elss tax report steps", "help_article"),
        ]  # fmt: skip
        gen, _ = await _generator(
            SourceRegistry(path=registry_file), embedder, descriptors, chunks, "Download it."
        )
        for question in ("download statement report cas", "download statement report elss"):
            a = await gen.answer(question)
            assert a.status == "answered"
            assert a.citation.source_url == "https://groww.in/groww-help-elss-tax-statement"
            assert all(c.chunk_id != "groww-help-cas-statement_download" for c in a.citation.chunks)
            assert bad_url not in a.render()

    async def test_all_candidates_blocked_is_not_covered_not_a_guess(
        self, registry_file, embedder, descriptors
    ):
        from dataclasses import replace

        chunks = [replace(c, source_url="https://evil.example.com/x") for c in _corpus()]
        gen, llm = await _generator(
            SourceRegistry(path=registry_file), embedder, descriptors, chunks, "x"
        )
        a = await gen.answer(EXIT_Q)
        assert a.reason == ag.CITATION_NOT_ALLOWED and llm.calls == []

    async def test_a_blocked_domain_is_logged_by_host_only(
        self, registry_file, embedder, descriptors, capsys
    ):
        from dataclasses import replace

        chunks = [
            replace(c, source_url="https://evil.example.com/secret-path?q=1") for c in _corpus()
        ]
        gen, _ = await _generator(
            SourceRegistry(path=registry_file), embedder, descriptors, chunks, "x"
        )
        await gen.answer(EXIT_Q)
        out = capsys.readouterr().out
        assert "citation_domain_blocked" in out and "evil.example.com" in out
        assert "secret-path" not in out and "exit load charge of hdfc mid cap" not in out
