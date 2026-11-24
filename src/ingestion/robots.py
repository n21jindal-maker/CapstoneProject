"""
robots.py — RFC 9309 (Robots Exclusion Protocol) parsing and matching.

Replaces ``urllib.robotparser``, which differs from the standard where it
matters: it applies the first matching rule in file order instead of the
longest match, and it treats ``*`` and ``$`` in paths as literal characters.

Implemented from RFC 9309:
  - §2.2.1 groups: case-insensitive product-token match; groups naming the same
    agent are combined; the ``*`` group(s) apply only when none match.
  - §2.2.2 rules: the longest matching pattern wins; on a tie Allow wins; no
    match means allowed; ``/robots.txt`` is always allowed; patterns and URLs
    are compared after percent-encoding normalisation.
  - §2.2.3 ``*`` matches any sequence, a trailing ``$`` anchors the end.
  - §2.5 at least 500 KiB is parsed; content past the limit is ignored.

What to do when robots.txt cannot be fetched (§2.3.1) is the fetcher's job;
it uses ``RobotsRules.allow_all()`` and ``RobotsRules.disallow_all()``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MAX_ROBOTS_BYTES = 500 * 1024

_PRODUCT_TOKEN = re.compile(r"[A-Za-z_-]+")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_HEX = frozenset("0123456789abcdefABCDEF")


def _normalise(text: str) -> str:
    """
    Percent-encoding normalisation (RFC 9309 §2.2.2): encoded unreserved
    characters are decoded, other escapes are kept with upper-case hex, and
    non-ASCII characters are UTF-8 percent-encoded.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "%" and i + 2 < len(text) and text[i + 1] in _HEX and text[i + 2] in _HEX:
            decoded = chr(int(text[i + 1 : i + 3], 16))
            out.append(decoded if decoded in _UNRESERVED else "%" + text[i + 1 : i + 3].upper())
            i += 3
            continue
        if ord(ch) > 127:
            out.extend(f"%{b:02X}" for b in ch.encode("utf-8"))
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _product_token(agent: str) -> str:
    """'GrowwLoopBot/0.1 (+info)' → 'GrowwLoopBot'. Raises if not a valid token."""
    token = agent.split("/", 1)[0].strip()
    if not _PRODUCT_TOKEN.fullmatch(token):
        raise ValueError(f"not a robots.txt product token: {agent!r}")
    return token


def _group_agent(value: str) -> str:
    """A User-agent line's value, lower-cased; a trailing '/version' is dropped."""
    value = value.split("/", 1)[0].strip()
    return value.split()[0].lower() if value else ""


@dataclass(frozen=True)
class _Rule:
    allow: bool
    pattern: str  # normalised
    regex: re.Pattern[str]

    @classmethod
    def build(cls, allow: bool, raw: str) -> _Rule:
        pattern = _normalise(raw)
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = ".*".join(re.escape(part) for part in body.split("*"))
        return cls(allow, pattern, re.compile(regex + (r"\Z" if anchored else "")))

    def matches(self, path: str) -> bool:
        return self.regex.match(path) is not None


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[_Rule] = field(default_factory=list)


class RobotsRules:
    def __init__(self, groups: list[_Group]) -> None:
        self._groups = groups

    # ── Construction ───────────────────────────────────────────────────────────

    @classmethod
    def parse(cls, text: str) -> RobotsRules:
        data = text.encode("utf-8")[:MAX_ROBOTS_BYTES].decode("utf-8", errors="ignore")
        groups: list[_Group] = []
        current: _Group | None = None
        in_agent_lines = False

        for line in data.lstrip("﻿").splitlines():
            line = line.split("#", 1)[0].strip()
            key, sep, value = line.partition(":")
            if not sep:
                continue
            key, value = key.strip().lower(), value.strip()

            if key == "user-agent":
                if current is None or not in_agent_lines:
                    current = _Group()
                    groups.append(current)
                agent = _group_agent(value)
                if agent:
                    current.agents.append(agent)
                in_agent_lines = True
            elif key in ("allow", "disallow"):
                in_agent_lines = False
                if current is not None and value:  # empty value matches nothing
                    current.rules.append(_Rule.build(key == "allow", value))
            # Other records (sitemap, crawl-delay, …) neither end nor join a group.

        return cls(groups)

    @classmethod
    def allow_all(cls) -> RobotsRules:
        return cls([])

    @classmethod
    def disallow_all(cls) -> RobotsRules:
        return cls([_Group(agents=["*"], rules=[_Rule.build(False, "/")])])

    # ── Matching ───────────────────────────────────────────────────────────────

    def is_allowed(self, user_agent: str, url: str) -> bool:
        token = _product_token(user_agent).lower()
        parts = urlsplit(url)
        path = parts.path or "/"
        if path == "/robots.txt":
            return True
        target = _normalise(path + (f"?{parts.query}" if parts.query else ""))

        rules = self._rules_for(token)
        best: _Rule | None = None
        for rule in rules:
            if not rule.matches(target):
                continue
            if (
                best is None
                or len(rule.pattern) > len(best.pattern)
                or (len(rule.pattern) == len(best.pattern) and rule.allow)
            ):
                best = rule
        return best is None or best.allow

    def _rules_for(self, token: str) -> list[_Rule]:
        specific = [g for g in self._groups if token in g.agents]
        chosen = specific or [g for g in self._groups if "*" in g.agents]
        return [rule for group in chosen for rule in group.rules]
