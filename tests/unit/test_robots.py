"""
test_robots.py — RFC 9309 robots.txt parsing and matching.

Examples follow RFC 9309 §2.2 and §5 where the RFC gives one.
"""

from __future__ import annotations

import pytest

from src.ingestion.robots import MAX_ROBOTS_BYTES, RobotsRules

AGENT = "GrowwLoopBot"


def allowed(robots: str, path: str, agent: str = AGENT) -> bool:
    return RobotsRules.parse(robots).is_allowed(agent, f"https://example.com{path}")


# ── Rule matching (RFC 9309 §2.2.2) ──────────────────────────────────────────


def test_no_rules_allows_everything():
    assert allowed("", "/anything")


def test_disallow_prefix_blocks_matching_paths_only():
    robots = "User-agent: *\nDisallow: /private\n"
    assert not allowed(robots, "/private")
    assert not allowed(robots, "/private/page")
    assert not allowed(robots, "/privateer")  # prefix match, as the RFC specifies
    assert allowed(robots, "/public")


def test_longest_match_wins_regardless_of_order():
    # Disallow comes first; the stdlib's first-match parser would block /page.
    robots = "User-agent: *\nDisallow: /\nAllow: /p\n"
    assert allowed(robots, "/page")
    assert not allowed(robots, "/other")


def test_longer_disallow_beats_shorter_allow():
    robots = "User-agent: *\nAllow: /folder\nDisallow: /folder/secret\n"
    assert allowed(robots, "/folder/page")
    assert not allowed(robots, "/folder/secret/x")


def test_equal_length_allow_and_disallow_resolves_to_allow():
    robots = "User-agent: *\nDisallow: /folder\nAllow: /folder\n"
    assert allowed(robots, "/folder/page")


def test_empty_disallow_matches_nothing():
    assert allowed("User-agent: *\nDisallow:\n", "/anything")


def test_robots_txt_itself_is_always_allowed():
    assert allowed("User-agent: *\nDisallow: /\n", "/robots.txt")


def test_rules_match_against_path_and_query():
    robots = "User-agent: *\nDisallow: /search?q=\n"
    assert not allowed(robots, "/search?q=fund")
    assert allowed(robots, "/search")


# ── Special characters (RFC 9309 §2.2.3) ─────────────────────────────────────


def test_star_matches_any_sequence():
    robots = "User-agent: *\nDisallow: /mutual-funds/*-regular\n"
    assert not allowed(robots, "/mutual-funds/hdfc-large-cap-regular")
    assert not allowed(robots, "/mutual-funds/x/y-regular-plan")
    assert allowed(robots, "/mutual-funds/hdfc-large-cap-direct-growth")


def test_dollar_anchors_the_end_of_the_path():
    robots = "User-agent: *\nDisallow: /*.gif$\n"
    assert not allowed(robots, "/images/a.gif")
    assert allowed(robots, "/images/a.gif?size=2")
    assert allowed(robots, "/images/a.gifs")


def test_dollar_on_root_blocks_only_the_root():
    robots = "User-agent: *\nDisallow: /$\n"
    assert not allowed(robots, "/")
    assert allowed(robots, "/page")


def test_trailing_star_is_the_same_as_a_prefix():
    robots = "User-agent: *\nDisallow: /fish*\n"
    assert not allowed(robots, "/fish")
    assert not allowed(robots, "/fishheads")
    assert allowed(robots, "/Fish")  # paths are case-sensitive


def test_wildcard_rule_length_counts_pattern_octets():
    # "/*/x" (4) is longer than "/a" (2), so the disallow wins for /a/x.
    robots = "User-agent: *\nAllow: /a\nDisallow: /*/x\n"
    assert not allowed(robots, "/a/x")
    assert allowed(robots, "/a/y")


# ── Percent-encoding (RFC 9309 §2.2.2) ───────────────────────────────────────


def test_non_ascii_in_rule_matches_its_percent_encoded_form_in_url():
    robots = "User-agent: *\nDisallow: /foo/bar/ツ\n"
    assert not allowed(robots, "/foo/bar/%E3%83%84")


def test_percent_encoded_rule_matches_non_ascii_url():
    robots = "User-agent: *\nDisallow: /foo/bar/%E3%83%84\n"
    assert not allowed(robots, "/foo/bar/ツ")


def test_encoded_unreserved_character_matches_its_literal_form():
    robots = "User-agent: *\nDisallow: /path/%7Euser\n"
    assert not allowed(robots, "/path/~user")
    robots = "User-agent: *\nDisallow: /path/~user\n"
    assert not allowed(robots, "/path/%7euser")


def test_encoded_reserved_character_stays_distinct_from_its_literal():
    robots = "User-agent: *\nDisallow: /a%2Fb\n"
    assert not allowed(robots, "/a%2fb")
    assert allowed(robots, "/a/b")


# ── Groups and user agents (RFC 9309 §2.2.1) ─────────────────────────────────


def test_specific_group_overrides_the_star_group():
    robots = "User-agent: *\nDisallow: /\n\nUser-agent: GrowwLoopBot\nAllow: /\n"
    assert allowed(robots, "/page")
    assert not allowed(robots, "/page", agent="OtherBot")


def test_star_group_rules_are_ignored_when_a_specific_group_matches():
    # Combining would let the longer "*" disallow win; the RFC says obey one group.
    robots = "User-agent: *\nDisallow: /page\n\nUser-agent: GrowwLoopBot\nDisallow: /other\n"
    assert allowed(robots, "/page")
    assert not allowed(robots, "/other")


def test_user_agent_matching_is_case_insensitive():
    robots = "User-agent: growwloopbot\nDisallow: /\n"
    assert not allowed(robots, "/page")


def test_user_agent_line_with_version_matches_product_token():
    robots = "User-agent: GrowwLoopBot/0.1\nDisallow: /\n"
    assert not allowed(robots, "/page")


def test_full_user_agent_string_is_reduced_to_its_product_token():
    robots = "User-agent: GrowwLoopBot\nDisallow: /\n"
    assert not allowed(robots, "/page", agent="GrowwLoopBot/0.1 (+capstone)")


def test_agent_name_must_match_whole_token_not_substring():
    robots = "User-agent: Groww\nDisallow: /\n"
    assert allowed(robots, "/page")


def test_consecutive_user_agent_lines_share_one_group():
    robots = "User-agent: OtherBot\nUser-agent: GrowwLoopBot\nDisallow: /x\n"
    assert not allowed(robots, "/x")


def test_groups_for_the_same_agent_are_combined():
    robots = (
        "User-agent: GrowwLoopBot\nDisallow: /a\n\n"
        "User-agent: OtherBot\nDisallow: /\n\n"
        "User-agent: GrowwLoopBot\nDisallow: /b\n"
    )
    assert not allowed(robots, "/a")
    assert not allowed(robots, "/b")
    assert allowed(robots, "/c")


def test_star_groups_are_combined_too():
    robots = "User-agent: *\nDisallow: /a\n\nUser-agent: *\nDisallow: /b\n"
    assert not allowed(robots, "/a")
    assert not allowed(robots, "/b")


def test_no_matching_group_and_no_star_group_allows_everything():
    assert allowed("User-agent: OtherBot\nDisallow: /\n", "/page")


def test_rules_before_any_user_agent_are_ignored():
    assert allowed("Disallow: /\nUser-agent: OtherBot\nDisallow: /\n", "/page")


def test_other_records_do_not_end_a_group():
    robots = (
        "User-agent: GrowwLoopBot\nDisallow: /a\n"
        "Sitemap: https://example.com/sitemap.xml\n"
        "Crawl-delay: 5\n"
        "Disallow: /b\n"
    )
    assert not allowed(robots, "/b")


# ── Syntax tolerance (RFC 9309 §2.2) ─────────────────────────────────────────


def test_comments_whitespace_and_key_case_are_tolerated():
    robots = "﻿# header comment\n  USER-AGENT :  *   # trailing\n  disallow:/x # why\n"
    assert not allowed(robots, "/x")
    assert allowed(robots, "/y")


def test_lines_without_a_colon_are_ignored():
    robots = "User-agent: *\nthis is junk\nDisallow: /x\n"
    assert not allowed(robots, "/x")


def test_crlf_line_endings_are_handled():
    assert not allowed("User-agent: *\r\nDisallow: /x\r\n", "/x")


def test_content_beyond_the_parse_limit_is_ignored():
    padding = "# " + "x" * (MAX_ROBOTS_BYTES + 10) + "\n"
    robots = "User-agent: *\nDisallow: /early\n" + padding + "Disallow: /late\n"
    assert not allowed(robots, "/early")
    assert allowed(robots, "/late")


def test_parse_limit_is_at_least_500_kibibytes():
    assert MAX_ROBOTS_BYTES >= 500 * 1024


# ── Fetch outcomes (RFC 9309 §2.3.1) ─────────────────────────────────────────


def test_allow_all_permits_everything():
    assert RobotsRules.allow_all().is_allowed(AGENT, "https://example.com/x")


def test_disallow_all_blocks_everything_but_robots_txt():
    rules = RobotsRules.disallow_all()
    assert not rules.is_allowed(AGENT, "https://example.com/x")
    assert rules.is_allowed(AGENT, "https://example.com/robots.txt")


@pytest.mark.parametrize("bad", ["", "   ", "Groww Loop Bot"])
def test_agent_token_must_be_a_valid_product_token(bad: str):
    with pytest.raises(ValueError):
        RobotsRules.allow_all().is_allowed(bad, "https://example.com/x")
