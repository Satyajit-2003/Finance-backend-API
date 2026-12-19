"""Share Gmail screening and extraction between the poller and the private preview."""

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime

from pydantic import ValidationError

from ..filter.prefilter import Decision, Prefilter
from ..gmail.client import GmailClient
from ..parser.extractors import Extractor
from ..parser.models import ParsedTransaction

LOGGER = logging.getLogger(__name__)
EXCLUDED_LABELS = frozenset({"SENT", "DRAFT", "SPAM", "TRASH"})


@dataclass
class RunCounts:
    inspected: int = 0
    prefilter_rejected: int = 0
    unavailable: int = 0
    candidates: int = 0
    unmatched: int = 0
    invalid_payload: int = 0
    matched: int = 0
    non_debit_skipped: int = 0
    missing_account_number_skipped: int = 0
    duplicates_skipped: int = 0
    saved: int = 0


def transaction_key(namespace: str, account: str, message_id: str) -> str:
    return hashlib.sha256(f"{namespace}\0{account}\0{message_id}".encode()).hexdigest()


def parse_message(
    gmail: GmailClient, prefilter: Prefilter, extractor: Extractor, message_id: str, counts: RunCounts,
    *, allow_snippet: bool = False,
) -> tuple[ParsedTransaction, datetime | None] | None:
    """Read only enough message data to decide whether it contains a transaction."""
    counts.inspected += 1
    metadata = gmail.metadata(message_id)
    if metadata is None:
        counts.unavailable += 1
        return None
    if metadata.labels & EXCLUDED_LABELS:
        counts.prefilter_rejected += 1
        return None
    decision = prefilter.check(metadata)
    if decision is Decision.NEEDS_SNIPPET:
        metadata = replace(metadata, snippet=gmail.snippet(message_id))
        decision = prefilter.check(metadata)
    if decision is not Decision.MATCH:
        counts.prefilter_rejected += 1
        return None
    counts.candidates += 1
    message = gmail.plain_text(message_id, metadata)
    if message is None and allow_snippet:
        message = gmail.snippet_message(message_id)
    if message is None:
        counts.unavailable += 1
        return None
    try:
        parsed = extractor.extract(metadata, message) if prefilter.allows_body(message.text) else None
    except ValidationError:
        counts.invalid_payload += 1
        return None
    if parsed is None:
        counts.unmatched += 1
        return None
    counts.matched += 1
    return parsed, message.received_at


def run(
    gmail: GmailClient, prefilter: Prefilter, extractor: Extractor,
    *, report: Callable[[ParsedTransaction, datetime | None], None] | None = None,
) -> RunCounts:
    """Scan the configured lookback period without sending or saving transactions."""
    counts = RunCounts()
    try:
        gmail.verify_account()
        for message_id in gmail.message_ids():
            result = parse_message(gmail, prefilter, extractor, message_id, counts, allow_snippet=report is not None)
            if result is not None and report is not None:
                report(*result)
    finally:
        LOGGER.info("gmail_preview_counts %s", json.dumps(asdict(counts)))
    return counts
