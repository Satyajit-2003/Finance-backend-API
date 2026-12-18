"""Rank independent evidence for one completed transaction in an alert."""

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from decimal import Decimal

from pydantic import ValidationError

from ..config.settings import Direction, ParserSettings
from ..gmail.client import Metadata, PlainMessage
from .evidence import ACTION, ALERT, FINANCE, non_transaction, normalize
from .models import Instrument, ParsedTransaction
from .money import Amounts, Money

CARD = r"(?:credit[ \t-]+card|debit[ \t-]+card|prepaid[ \t-]+card|card)"
ACCOUNT = r"(?:account|acct\.?|a/c|a\.c\.|acnt)"
INSTRUMENT = re.compile(
    rf"\b(?:(?P<card>{CARD})|{ACCOUNT})[ \t]*"
    r"(?:(?:no\.?|number|#)[ \t]*[:.]?[ \t]*)?\(?[ \t]*"
    r"(?:(?:ending(?:[ \t]+(?:in|with))?|last[ \t]+(?:four|4|three|3)(?:[ \t]+digits)?)[ \t]*[:#-]?[ \t]*"
    r"(?:[x×*•●…\u2219.]{2,}[ \t]*)?|[x×*•●…\u2219.]{2,}[ \t]*)(?P<suffix>[0-9]{3,4})(?![0-9])",
    re.I,
)
INSTRUMENT_WORD = re.compile(rf"\b(?:(?P<card>{CARD})|{ACCOUNT})\b", re.I)
EXPLICIT_DIRECTION = re.compile(
    r"\b(?:transaction|entry)\s+(?:type|direction)\s*:\s*(?P<direction>debit|credit)\b", re.I
)
SUCCESS = re.compile(r"\b(?:status\s*:\s*(?:success(?:ful)?|approved|completed|posted)|card\s+purchase)\b", re.I)
CARD_COMPLETION = re.compile(r"\b(?:made|processed|authori[sz]ed|approved|posted)\s+(?:on|at|using|with)\b", re.I)
CARD_APPROVAL = re.compile(
    r"\b(?:(?:is|was|has\s+been)\s+(?:approved|authori[sz]ed)|"
    r"status\s*:\s*(?:approved|authori[sz]ed))\b",
    re.I,
)
CARD_TRANSACTION = re.compile(r"\b(?:transaction|purchase|payment|charge)\b", re.I)
CARD_WORD = re.compile(rf"\b{CARD}\b", re.I)
STRONG_ACTION = re.compile(r"\b(?:debited|charged|spent|credited|withdrawn|deposited|refunded)\b", re.I)
RAIL_ALERT = re.compile(r"\b(?:UPI|IMPS|NEFT|RTGS|ACH)\s+(?:transaction|transfer|payment)\s+(?:alert|successful)\b", re.I)
GAP_STOP = re.compile(r"[!?;]|\.\s+(?=[A-Z])")

DETAIL_END = (
    r"(?=[\r\n;|]|\.(?:\s|$)|[ \t]+(?:on[ \t]+\d|at[ \t]+\d{1,2}:|via[ \t]+UPI|"
    r"(?:transaction\s+)?(?:date|time|amount|status)\s*:|(?:reference|ref|RRN|VPA|UPI[ \t]+RRN|"
    r"auth(?:orization)?(?:[ \t]+code)?|avl|avbl|available|balance|limit)\b|"
    r"(?:is|was|has[ \t]+been)[ \t]+(?:approved|authori[sz]ed)\b|"
    r"(?:[A-Za-z][A-Za-z.-]*[ \t]+)?Bank[ \t]+(?:Credit[ \t]+|Debit[ \t]+)?Card\b)|$)"
)
DETAIL_VALUE = rf"(?P<value>[^\r\n;|]{{2,96}}?){DETAIL_END}"
LABELLED_DETAIL = re.compile(
    rf"\b(?P<label>merchant|payee|beneficiary|recipient)(?:[ \t]+name)?[ \t]*:[ \t\n]*{DETAIL_VALUE}", re.I
)
CARD_DETAIL = re.compile(rf"\bat[ \t]+{DETAIL_VALUE}", re.I)
UPI_DETAIL = re.compile(
    r"\bto[ \t]+(?P<value>[^\r\n;|@]{2,80}?)(?:[ \t]+(?:S/O|SO)[ \t]+LATE[ \t]+[^;|\r\n@]{1,40}?)?"
    r"\s*[,;.]?\s+(?=(?:UPI[ \t]+)?RRN\b)",
    re.I,
)
PAYEE_DETAIL = re.compile(rf"\b(?:paid|sent|transferred)[ \t]+to[ \t]+{DETAIL_VALUE}", re.I)
PRIVATE_DETAIL = re.compile(
    r"[@<>|\x00-\x1f]|(?:\d[ .*-]?){5}|"
    r"\b(?:RRN|VPA|OTP|IFSC|A/C|account|acct|credit card|debit card|reference|available balance)\b",
    re.I,
)


def clean_detail(value: str) -> str | None:
    """Only retain a bounded name with no payment addresses or identifiers."""
    value = value.strip(" .,:;-")
    if not value or len(value) > 96 or not value.isprintable() or PRIVATE_DETAIL.search(value):
        return None
    if not any(character.isalpha() for character in value):
        return None
    return " ".join(value.split())


@dataclass(frozen=True)
class Evidence:
    money: Money
    text: str
    direction: Direction
    score: int

    @property
    def identity(self) -> tuple[Decimal, str, Direction]:
        return self.money.amount, self.money.currency, self.direction


def _direction(text: str) -> Direction:
    found = {"debit" if match["debit"] else "credit" for match in ACTION.finditer(text)}
    found.update(match["direction"].casefold() for match in EXPLICIT_DIRECTION.finditer(text))
    if len(found) == 1:
        return "debit" if "debit" in found else "credit"
    return "unknown"


def _approved_card_amount(text: str, money: Money, left: int, right: int) -> bool:
    """Recognize an approval after the amount and its transaction details."""
    before = text[max(left, money.start - 160):money.start]
    after = text[money.end:min(right, money.end + 170)]
    approval = CARD_APPROVAL.search(after)
    if approval is None:
        return False
    # Keep the approval with its own amount, away from other sentences or charges.
    if GAP_STOP.search(after[:approval.start()]) or after[:approval.start()].count("\n") > 2:
        return False
    context = f"{before} {after[:approval.start()]}"
    return CARD_WORD.search(context) is not None and CARD_TRANSACTION.search(context) is not None


def _amount_evidence(text: str, amounts: list[Money], subject_direction: Direction) -> list[Evidence]:
    """Associate each amount with a nearby action rather than the whole message."""
    actions = list(ACTION.finditer(text))
    starts = [match.start() for match in actions]
    explicit = _direction(text) if EXPLICIT_DIRECTION.search(text) else "unknown"
    primary_count = sum(not amount.secondary for amount in amounts)
    result = []
    for index, money in enumerate(amounts):
        if money.secondary:
            continue
        left = amounts[index - 1].end if index else 0
        right = amounts[index + 1].start if index + 1 < len(amounts) else len(text)
        positions = {}
        lower = bisect_left(starts, max(left, money.start - 140))
        upper = bisect_right(starts, min(right, money.end + 90))
        for match in actions[lower:upper]:
            gap = text[match.end():money.start] if match.end() <= money.start else text[money.end:match.start()]
            if len(gap) > 90 or GAP_STOP.search(gap) or gap.count("\n") > 2:
                continue
            kind = "debit" if match["debit"] else "credit"
            positions[kind] = min(positions.get(kind, 91), len(gap))
        explicit_amount = money.labelled or primary_count == 1
        if positions:
            ordered = sorted(positions.items(), key=lambda item: item[1])
            direction, distance = ordered[0]
            if len(ordered) > 1 and ordered[1][1] - distance < 10:
                continue
            score = 6 if distance < 18 else 5 if distance < 50 else 4
        elif explicit_amount and explicit != "unknown":
            direction, score = explicit, 5
        elif explicit_amount and _approved_card_amount(text, money, left, right):
            direction, score = "debit", 6
        elif explicit_amount and subject_direction != "unknown":
            direction, score = subject_direction, 4
        elif money.labelled and SUCCESS.search(text) and LABELLED_DETAIL.search(text) and re.search(CARD, text, re.I):
            direction, score = "debit", 4
        elif (
            explicit_amount and CARD_COMPLETION.search(text) and re.search(CARD, text, re.I)
            and (ALERT.search(text) or re.search(r"\btransaction\s+of\b", text, re.I))
        ):
            direction, score = "debit", 5
        else:
            continue
        if explicit != "unknown" and explicit != direction:
            continue
        if money.labelled:
            score += 2
        if FINANCE.search(text):
            score += 1
        if score >= 5:
            result.append(Evidence(money, text, "debit" if direction == "debit" else "credit", score))
    return result


def _instrument(evidence: Evidence, sources: list[str]) -> Instrument | None:
    for text in (evidence.text, *(source for source in sources if source != evidence.text)):
        matches = list(INSTRUMENT.finditer(text))
        if not matches:
            continue
        if text == evidence.text:
            matches.sort(key=lambda match: abs(match.start() - evidence.money.start))
            near = abs(matches[0].start() - evidence.money.start)
            matches = [match for match in matches if abs(match.start() - evidence.money.start) <= near + 10]
        instruments = {("CARD" if match["card"] else "ACCOUNT", match["suffix"]) for match in matches}
        if len(instruments) == 1:
            kind, suffix = instruments.pop()
            return Instrument(kind=kind, suffix=suffix)
        return None
    kinds = {"CARD" if match["card"] else "ACCOUNT" for text in sources for match in INSTRUMENT_WORD.finditer(text)}
    if len(kinds) == 1:
        return Instrument(kind=kinds.pop())
    return None


def _details(evidence: Evidence, sources: list[str], instrument: Instrument | None) -> tuple[str | None, str | None]:
    ordered = [evidence.text, *(source for source in sources if source != evidence.text)]
    payee = None
    for text in ordered:
        for match in LABELLED_DETAIL.finditer(text):
            name = clean_detail(match["value"])
            if name and match["label"].casefold() == "merchant":
                return name, name
            payee = payee or name
    if instrument and instrument.kind == "CARD":
        text = evidence.text[evidence.money.end:evidence.money.end + 220]
        for match in CARD_DETAIL.finditer(text):
            value = match["value"].strip()
            if re.match(r"\d{1,2}[:/.-]\d|\d{1,2}\s*(?:am|pm)\b", value, re.I):
                continue
            name = clean_detail(value)
            if name:
                return name, name
    for text in ordered:
        if not re.search(r"\b(?:upi|sent|paid|transferred)\b", text, re.I):
            continue
        for pattern in (UPI_DETAIL, PAYEE_DETAIL):
            for match in pattern.finditer(text):
                value = clean_detail(match["value"])
                if value:
                    return None, payee or value
    return None, payee


class EvidenceExtractor:
    """Parse transaction alerts without assuming a sender or bank template."""

    def __init__(self, settings: ParserSettings):
        self.amounts = Amounts(settings.default_currency, settings.currency_aliases)

    def extract(self, metadata: Metadata, message: PlainMessage) -> ParsedTransaction | None:
        if message.received_at is None:
            return None
        subject = normalize(metadata.subject)
        body = normalize(message.text)
        if non_transaction(subject) or non_transaction(body):
            return None
        sources = list(dict.fromkeys(filter(None, (subject, body))))
        if not RAIL_ALERT.search(subject) and not any(
            INSTRUMENT_WORD.search(text) or STRONG_ACTION.search(text) for text in sources
        ):
            return None
        subject_direction = _direction(subject)
        candidates = {}
        for text in sources:
            amounts = sorted(self.amounts.find(text), key=lambda money: money.start)
            for candidate in _amount_evidence(text, amounts, subject_direction):
                previous = candidates.get(candidate.identity)
                if previous is None or candidate.score > previous.score:
                    candidates[candidate.identity] = candidate
        ranked = sorted(candidates.values(), key=lambda candidate: candidate.score, reverse=True)
        if not ranked or (len(ranked) > 1 and ranked[0].score - ranked[1].score < 3):
            return None
        selected = ranked[0]
        instrument = _instrument(selected, sources)
        merchant, review_detail = _details(selected, sources, instrument)
        try:
            return ParsedTransaction(
                amount=selected.money.amount,
                currency=selected.money.currency,
                tx_type=selected.direction,
                merchant=merchant,
                date=message.received_at.isoformat(),
                instrument=instrument,
                review_detail=review_detail,
            )
        except ValidationError:
            return None
