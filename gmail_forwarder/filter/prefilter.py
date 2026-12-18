"""Screen sender and transaction keywords before reading MIME content."""

import re
from enum import Enum, auto

from ..config.settings import FilterSettings
from ..gmail.client import Metadata
from ..parser.evidence import ACTION, ALERT, FINANCE, non_transaction, normalize

MONEY_HINT = re.compile(r"[₹$€£¥₩]|\b(?:[A-Z]{3}\s*[0-9]|[0-9][ \t]+[A-Z]{3}\b|Rs\.?\s*[0-9])", re.I)


class Decision(Enum):
    REJECT = auto()
    NEEDS_SNIPPET = auto()
    MATCH = auto()


def _keywords(terms: list[str]) -> re.Pattern[str] | None:
    if not terms:
        return None
    alternatives = "|".join(re.escape(term) for term in terms)
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)")


class Prefilter:
    """Apply exact sender/domain rules and case-insensitive keyword matching."""

    def __init__(self, settings: FilterSettings):
        self.senders = frozenset(settings.allowed_senders)
        self.domains = frozenset(settings.allowed_domains)
        self.includes = _keywords(settings.include_keywords)
        self.excludes = _keywords(settings.exclude_keywords)

    def allows_body(self, text: str) -> bool:
        """Apply exclusions to bounded text when they were outside the snippet."""
        return self.excludes is None or self.excludes.search(text.casefold()) is None

    def check(self, meta: Metadata) -> Decision:
        _, separator, domain = meta.sender.rpartition("@")
        if not separator or (
            (self.senders or self.domains) and meta.sender not in self.senders and domain not in self.domains
        ):
            return Decision.REJECT
        fields = (normalize(meta.subject), normalize(meta.snippet or ""))
        if not all(self.allows_body(field) for field in fields):
            return Decision.REJECT
        if any(non_transaction(field) for field in fields):
            return Decision.REJECT
        if self.includes and any(self.includes.search(field.casefold()) for field in fields):
            return Decision.MATCH
        text = "\n".join(fields)
        if ALERT.search(text) or (ACTION.search(text) and (FINANCE.search(text) or MONEY_HINT.search(text))):
            return Decision.MATCH
        if meta.snippet is None:
            return Decision.NEEDS_SNIPPET
        return Decision.REJECT
