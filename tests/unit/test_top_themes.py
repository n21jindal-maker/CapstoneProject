"""Top-theme selector and top fee confusion (task 2.6): deterministic tie-breaks, thin windows."""

from __future__ import annotations

import itertools
import random
from datetime import UTC, date, datetime

from src.core.db import Review
from src.core.llm import LLMResponse
from src.weekly_loop.clusterer import (
    FeeConfusion,
    ReviewClusterer,
    ThemeCluster,
    select_top_themes,
    top_fee_confusion,
)


def cluster(
    theme: str, count: int, low: int = 0, subs: dict[str, int] | None = None
) -> ThemeCluster:
    subs = subs or {"general": count}
    ids = {k: tuple(f"{theme}-{k}-{i}" for i in range(n)) for k, n in subs.items()}
    return ThemeCluster(
        theme_id=theme,
        label=theme,
        count=count,
        review_ids=tuple(i for v in ids.values() for i in v),
        subtopic_counts=subs,
        low_rated=low,
        subtopic_review_ids=ids,
    )


def fees(**subs: int) -> ThemeCluster:
    return cluster("fees_charges", sum(subs.values()), subs=subs)


def ids(selection) -> list[str]:
    return [c.theme_id for c in selection]


class TestTopThemes:
    def test_the_three_with_most_reviews_in_order(self):
        cs = [cluster("a", 5), cluster("b", 9), cluster("c", 2), cluster("d", 7), cluster("e", 1)]
        assert ids(select_top_themes(cs)) == ["b", "d", "a"]

    def test_a_tie_goes_to_the_theme_with_more_one_and_two_star_reviews(self):
        cs = [
            cluster("a", 6, low=1),
            cluster("b", 6, low=4),
            cluster("c", 6, low=2),
            cluster("d", 1),
        ]
        assert ids(select_top_themes(cs)) == ["b", "c", "a"]

    def test_a_full_tie_goes_to_the_smaller_theme_id(self):
        cs = [
            cluster("trading_investing", 4, 2),
            cluster("app_performance", 4, 2),
            cluster("fees_charges", 4, 2),
        ]
        assert ids(select_top_themes(cs)) == [
            "app_performance",
            "fees_charges",
            "trading_investing",
        ]

    def test_the_tie_break_decides_who_makes_the_cut(self):
        cs = [cluster("a", 9), cluster("b", 8), cluster("c", 5, low=0), cluster("d", 5, low=3)]
        assert ids(select_top_themes(cs)) == ["a", "b", "d"]

    def test_the_same_input_in_any_order_gives_the_same_top_three(self):
        cs = [
            cluster("a", 5, 1),
            cluster("b", 5, 1),
            cluster("c", 5, 1),
            cluster("d", 5, 2),
            cluster("e", 4, 9),
        ]
        expected = ids(select_top_themes(cs))
        for perm in itertools.islice(itertools.permutations(cs), 60):
            assert ids(select_top_themes(list(perm))) == expected
        shuffled = cs[:]
        random.Random(7).shuffle(shuffled)
        assert ids(select_top_themes(shuffled)) == expected == ["d", "a", "b"]

    def test_fewer_than_three_themes_are_returned_as_they_are(self):
        assert ids(select_top_themes([cluster("a", 2), cluster("b", 7)])) == ["b", "a"]
        assert ids(select_top_themes([cluster("a", 1)])) == ["a"]
        assert select_top_themes([]) == ()

    def test_n_can_be_changed(self):
        cs = [cluster("a", 3), cluster("b", 2), cluster("c", 1)]
        assert ids(select_top_themes(cs, n=2)) == ["a", "b"]


class TestTopFeeConfusion:
    def test_the_most_frequent_subtopic_wins(self):
        top = top_fee_confusion(
            [fees(brokerage=25, other_charges=19, exit_load=2, expense_ratio=1)]
        )
        assert (top.subtopic, top.count) == ("brokerage", 25)
        assert top.subtopic_counts == {
            "brokerage": 25,
            "other_charges": 19,
            "exit_load": 2,
            "expense_ratio": 1,
        }
        assert len(top.review_ids) == 25 and top.review_ids[0] == "fees_charges-brokerage-0"

    def test_other_charges_loses_a_tie_to_a_specific_subtopic(self):
        assert top_fee_confusion([fees(other_charges=5, exit_load=5)]).subtopic == "exit_load"
        assert (
            top_fee_confusion([fees(other_charges=5, brokerage=5, stamp_duty=5)]).subtopic
            == "brokerage"
        )

    def test_other_charges_wins_when_it_has_more(self):
        assert top_fee_confusion([fees(other_charges=6, exit_load=5)]).subtopic == "other_charges"

    def test_two_specific_subtopics_tie_alphabetically(self):
        assert (
            top_fee_confusion([fees(stamp_duty=3, expense_ratio=3, exit_load=3)]).subtopic
            == "exit_load"
        )

    def test_explainable_only_when_the_subtopic_has_keywords(self):
        for sub, expected in [("exit_load", True), ("expense_ratio", True), ("stamp_duty", True),
                              ("brokerage", False), ("other_charges", False)]:  # fmt: skip
            assert top_fee_confusion([fees(**{sub: 4})]).explainable is expected, sub

    def test_it_is_found_even_when_fees_are_not_a_top_three_theme(self):
        cs = [cluster("a", 50), cluster("b", 40), cluster("c", 30), fees(exit_load=2)]
        assert "fees_charges" not in ids(select_top_themes(cs))
        assert top_fee_confusion(cs).subtopic == "exit_load"

    def test_none_when_the_window_has_no_fee_reviews(self):
        assert top_fee_confusion([cluster("a", 3)]) is None
        assert top_fee_confusion([]) is None

    def test_it_is_deterministic_for_any_order_of_clusters(self):
        cs = [cluster("a", 3), fees(brokerage=4, exit_load=4, other_charges=4), cluster("z", 9)]
        results = {top_fee_confusion(list(p)).subtopic for p in itertools.permutations(cs)}
        assert results == {"brokerage"}


class _Model:
    provider_name = "openai"

    def __init__(self, labels: list[str]):
        self.labels = iter(labels)

    async def generate(self, prompt, system_prompt=None, temperature=0.1, max_tokens=1024):
        import re

        n = len(re.findall(r"^\[r\d+\]", prompt, re.M))
        return LLMResponse(
            "\n".join(f"r{i}|{next(self.labels)}" for i in range(1, n + 1)), "fake", 100, 20
        )


async def test_the_clusterer_result_carries_the_selection(db_session):
    plan = (
        ["fees_charges:brokerage"] * 4
        + ["fees_charges:exit_load"] * 2
        + ["trading_investing:general"] * 3
        + ["app_performance:general"] * 3
        + ["support_trust:support"] * 1
    )
    ratings = [1] * len(plan)
    reviews = [
        Review(
            synthetic_review_id=f"rev-{i:03d}",
            hashed_store_id=f"h{i}",
            rating=ratings[i],
            text_redacted=f"this is a long enough review text {i}",
            review_date=date(2026, 11, 28),
            ingested_on=datetime(2026, 11, 30, tzinfo=UTC),
        )
        for i in range(len(plan))
    ]
    db_session.add_all(reviews)
    await db_session.flush()
    result = await ReviewClusterer(_Model(plan)).cluster(db_session, reviews)

    assert ids(result.top_themes) == [
        "fees_charges",
        "app_performance",
        "trading_investing",
    ]  # 6, then 3 = 3 by id
    assert isinstance(result.top_fee_confusion, FeeConfusion)
    assert (result.top_fee_confusion.subtopic, result.top_fee_confusion.count) == ("brokerage", 4)
    assert result.top_fee_confusion.explainable is False
    assert set(result.top_fee_confusion.review_ids) <= set(
        next(c for c in result.clusters if c.theme_id == "fees_charges").review_ids
    )


async def test_an_empty_window_selects_nothing(db_session):
    result = await ReviewClusterer(_Model([])).cluster(db_session, [])
    assert result.top_themes == () and result.top_fee_confusion is None
