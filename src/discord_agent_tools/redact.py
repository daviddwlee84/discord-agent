"""Redaction and the denylist tripwire.

Redaction masks values that must never reach a chat (configurable regex rules per
tier; ``ids`` masks long numeric ids). The tripwire is different: it detects private
strings (hostnames, IPs, internal paths, account ids) in text bound for a lower-tier
audience and *blocks* the message instead of silently editing it, so a leak is noticed
and fixed at the source. The denylist comes from the agent's packs (``denylist.txt``
files) or a knowledge provider.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from discord_agent_tools import tiers

LONG_ID = re.compile(r"(?<![\w.])\d{11,20}(?![\w.])")


def mask_ids(text: str) -> str:
    """Mask 11-20 digit standalone numbers (account, investor and trader ids)."""
    return LONG_ID.sub("<id>", text)


BUILTIN_RULES = {"ids": (LONG_ID.pattern, "<id>")}


@dataclass
class RedactionRule:
    pattern: str
    replacement: str = "<redacted>"
    below: str | None = None  # applies to tiers below this one; None: every tier

    def __post_init__(self) -> None:
        self._regex = re.compile(self.pattern)

    def applies(self, tier: str) -> bool:
        if self.below is None:
            return True
        try:
            return tiers.rank(tier) < tiers.rank(self.below)
        except ValueError:
            return True

    def apply(self, text: str) -> str:
        return self._regex.sub(self.replacement, text)


class Redactor:
    """Masks tool results by the caller's tier."""

    def __init__(self, rules: list[RedactionRule] | None = None):
        self.rules = rules or []

    @classmethod
    def from_env(cls) -> Redactor:
        """Default: mask long ids below the top tier (``DAGENT_REDACT=none`` disables)."""
        if os.environ.get("DAGENT_REDACT") == "none":
            return cls([])
        return cls([RedactionRule(LONG_ID.pattern, "<id>", below=tiers.top())])

    def apply(self, tier: str, text: str) -> str:
        for rule in self.rules:
            if rule.applies(tier):
                text = rule.apply(text)
        return text


def _pattern(token: str) -> re.Pattern[str]:
    escaped = re.escape(token)
    # Word-ish boundaries: do not match inside a longer identifier or number.
    return re.compile(rf"(?<![\w.-]){escaped}(?![\w-])", re.IGNORECASE)


@dataclass
class Denylist:
    tokens: list[str] = field(default_factory=list)
    source: str = ""

    def __post_init__(self) -> None:
        self._patterns = [(token, _pattern(token)) for token in self.tokens]

    @classmethod
    def load(cls, path: Path) -> Denylist:
        """A JSON file (``{"tokens": [...]}``) or plain text, one token per line."""
        text = path.read_text()
        if path.suffix == ".json":
            data = json.loads(text)
            return cls(tokens=list(data["tokens"]), source=data.get("source", ""))
        tokens = [line.strip() for line in text.splitlines()
                  if line.strip() and not line.lstrip().startswith("#")]
        return cls(tokens=tokens, source=str(path))

    @classmethod
    def merge(cls, lists: list[Denylist]) -> Denylist:
        tokens = sorted({t for d in lists for t in d.tokens})
        return cls(tokens=tokens, source=", ".join(d.source for d in lists if d.source))

    def hits(self, text: str) -> list[str]:
        return sorted({token for token, pattern in self._patterns if pattern.search(text)})
