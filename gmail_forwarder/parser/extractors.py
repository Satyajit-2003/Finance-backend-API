"""Extractor interface and a bounded, sender-specific rule implementation."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Protocol

import regex

from ..config.settings import ConfigError, ParserSettings, RuleSettings
from ..gmail.client import Metadata, PlainMessage
from .generic import EvidenceExtractor, clean_detail
from .models import Instrument, ParsedTransaction

AMOUNT = re.compile(
    r"(?:[0-9]{1,13}|[0-9]{1,3}(?:,[0-9]{3}){1,4}|[0-9]{1,2}(?:,[0-9]{2}){1,4},[0-9]{3})"
    r"(?:\.[0-9]{1,6})?"
)
GROUPS = {"amount", "currency", "direction", "date", "merchant", "instrument_suffix"}


class Extractor(Protocol):
    """A trusted local implementation that returns fields only for its matched template."""

    def extract(self, metadata: Metadata, message: PlainMessage) -> ParsedTransaction | None: ...


def _compile(rule: RuleSettings) -> regex.Pattern:
    try:
        pattern = regex.compile(rule.pattern, regex.IGNORECASE | regex.MULTILINE | regex.VERSION1)
    except regex.error:
        raise ConfigError("A parser rule has an invalid regex.") from None
    groups = pattern.groupindex.keys()
    if "amount" not in groups or groups - GROUPS or ("date" in groups) != bool(rule.date_format):
        raise ConfigError("A parser rule has invalid capture groups or a missing date format.")
    if "instrument_suffix" in groups and rule.instrument is None:
        raise ConfigError("A rule with an instrument_suffix must specify CARD or ACCOUNT.")
    if rule.date_format:
        try:
            probe = datetime(2003, 10, 24)
            if datetime.strptime(probe.strftime(rule.date_format), rule.date_format).date() != probe.date():
                raise ValueError
        except ValueError:
            raise ConfigError("A parser date_format must include the year, month and day.") from None
    return pattern


def _compile_detail(rule: RuleSettings) -> regex.Pattern | None:
    if rule.detail_pattern is None:
        return None
    try:
        pattern = regex.compile(rule.detail_pattern, regex.IGNORECASE | regex.MULTILINE | regex.VERSION1)
    except regex.error:
        raise ConfigError("A parser rule has an invalid detail regex.") from None
    if pattern.groupindex.keys() != {"merchant"}:
        raise ConfigError("A detail regex must capture a merchant group.")
    return pattern


class RegexExtractor:
    """Try configured templates in order within the selected sender's rules."""

    def __init__(self, settings: ParserSettings):
        self.default_currency = settings.default_currency
        self.currencies = {alias.strip().casefold(): code for alias, code in settings.currency_aliases.items()}
        self.rules = [(rule, _compile(rule), _compile_detail(rule)) for rule in settings.rules]

    def extract(self, metadata: Metadata, message: PlainMessage) -> ParsedTransaction | None:
        for rule, pattern, detail_pattern in self.rules:
            if rule.sender not in (metadata.sender, metadata.sender.rpartition("@")[2]):
                continue
            if message.is_snippet and not rule.allow_snippet:
                continue
            try:
                subject_match = pattern.search(metadata.subject, timeout=0.05) if rule.include_subject else None
                matches = pattern.finditer(message.text, timeout=0.05)
                if subject_match is not None:
                    matches = iter((subject_match,))
                match = next(matches, None)
                if match is None:
                    continue
                if next(matches, None) is not None:
                    return None
            except TimeoutError:
                return None
            fields = match.groupdict()
            if not fields.get("merchant") and detail_pattern is not None:
                try:
                    detail = detail_pattern.search(message.text, timeout=0.05)
                except TimeoutError:
                    detail = None
                if detail is not None:
                    fields["merchant"] = detail.group("merchant")
            return self._transaction(rule, fields, message.received_at)
        return None

    def _transaction(
        self, rule: RuleSettings, fields: dict[str, str | None], received_at: datetime | None
    ) -> ParsedTransaction | None:
        amount = (fields["amount"] or "").strip()
        if not AMOUNT.fullmatch(amount):
            return None
        currency_token = (fields.get("currency") or "").strip()
        currency = self.default_currency
        if currency_token:
            currency = self.currencies.get(currency_token.casefold(), currency_token.upper())
        direction = (fields.get("direction") or "").strip().casefold()
        directions = {alias.strip().casefold(): kind for alias, kind in rule.direction_map.items()}
        merchant_text = (fields.get("merchant") or "").strip()
        merchant_token = merchant_text.casefold()
        merchants = {alias.strip().casefold(): name for alias, name in rule.merchant_aliases.items()}
        date_token = fields.get("date")
        try:
            if date_token is not None and rule.date_format:
                transaction_date = datetime.strptime(date_token.strip(), rule.date_format).date().isoformat()
            elif received_at is not None:
                transaction_date = received_at.isoformat()
            else:
                return None
            return ParsedTransaction(
                amount=Decimal(amount.replace(",", "")),
                currency=currency,
                tx_type=directions.get(direction, "unknown") if direction else rule.tx_type,
                merchant=merchants.get(merchant_token),
                date=transaction_date,
                instrument=Instrument(kind=rule.instrument, suffix=fields.get("instrument_suffix")) if rule.instrument else None,
                review_detail=clean_detail(merchant_text),
            )
        except ValueError:
            return None


class TransactionExtractor:
    """Use explicit overrides when configured, then read the alert's own evidence."""

    def __init__(self, settings: ParserSettings):
        self.overrides = RegexExtractor(settings)
        self.generic = EvidenceExtractor(settings)

    def extract(self, metadata: Metadata, message: PlainMessage) -> ParsedTransaction | None:
        return self.overrides.extract(metadata, message) or self.generic.extract(metadata, message)
