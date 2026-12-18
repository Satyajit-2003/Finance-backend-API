"""Issuer-independent vocabulary for identifying completed financial activity."""

import re
import unicodedata

DEBIT = (
    r"debited|deducted|spent|charged|withdrawn|withdrew|paid|"
    r"(?:sent|transferred)\s+to|(?:made|completed)\s+(?:a\s+)?(?:purchase|payment|transaction)|"
    r"(?:payment|transfer|withdrawal|purchase|transaction)\s+(?:(?:was|is)\s+)?(?:successful|completed|posted|approved)|"
    r"(?:purchase|payment)\s+of|(?:used|made)\s+(?:your\s+)?(?:credit\s+|debit\s+)?(?:card|purchase)|"
    r"(?:used|paid)\s+(?:at|for)"
)
CREDIT = r"credited|deposited|refunded|(?:refund|deposit)\s+(?:was\s+)?(?:received|processed|issued|completed)|received"
ACTION = re.compile(rf"\b(?:(?P<debit>{DEBIT})|(?P<credit>{CREDIT}))\b", re.I)
FINANCE = re.compile(
    r"\b(?:bank|card|account|acct|a/c|upi|imps|neft|rtgs|ach|atm|"
    r"transaction|purchase|transfer|payment|merchant|balance|wallet|deposit|withdrawal|refund)\b",
    re.I,
)
ALERT = re.compile(
    r"\b(?:transaction|purchase|payment|spend|spending|debit|credit|withdrawal|transfer|deposit)\s+"
    r"(?:alert|notification|confirmation|receipt|update)\b|\b(?:transaction|purchase|payment)\s+amount\b",
    re.I,
)
NON_TRANSACTION = re.compile(
    r"\b(?:one[- ]time (?:password|code)|verification code|(?:your|use this)\s+otp|otp\s+(?:is|for|to)|"
    r"(?:minimum|total)\s+(?:amount\s+)?due|(?:payment|bill) reminder|statement\s+(?:is\s+)?(?:ready|available)|"
    r"(?:monthly|weekly)\s+(?:statement|spending summary)|(?:spending|transaction)\s+(?:summary|digest)|"
    r"payment\s+(?:request|link)|(?:payment|transfer|transaction)\s+(?:scheduled|pending|declined|failed|cancelled|"
    r"rejected|reversed)|(?:was|has been|is)\s+(?:declined|unsuccessful|reversed|not processed)|"
    r"(?:not|never)\s+(?:charged|debited|credited|completed|approved|authori[sz]ed)|"
    r"(?:could not|couldn't|unable to)\s+(?:complete|process|charge|debit)|"
    r"status\s*:\s*(?:pending|failed|declined|cancelled|canceled|rejected|reversed)|"
    r"(?:will|would|to be)\s+(?:be\s+)?(?:charged|debited|credited|deducted))\b",
    re.I,
)
CONDITIONAL_NOTICE = re.compile(r"\b(?:if|in\s+case|never|do\s+not|don't|exercise\s+caution)\b[^.!?\n]*$", re.I)


def normalize(text: str) -> str:
    """Unify presentation characters and horizontal whitespace while keeping lines."""
    text = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[^\S\n]+", " ", text)


def non_transaction(text: str) -> bool:
    """Distinguish declined, pending and security notices from alert boilerplate."""
    for match in NON_TRANSACTION.finditer(text):
        before = text[max(0, match.start() - 60):match.start()]
        if not CONDITIONAL_NOTICE.search(before):
            return True
    return False
