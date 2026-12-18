"""Currency markers, grouped decimal amounts and amount candidates."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal

CODES = frozenset("""
    AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BOV BRL BSD BTN BWP BYN BZD
    CAD CDF CHF CLF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD
    GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT
    LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR
    NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP
    STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XOF
    XPF YER ZAR ZMW ZWG
""".split())
SYMBOLS = {
    "rs.": "INR", "rs": "INR", "₹": "INR", "€": "EUR", "£": "GBP", "₩": "KRW", "₱": "PHP",
    "฿": "THB", "₫": "VND", "₦": "NGN", "₺": "TRY", "৳": "BDT", "₽": "RUB", "₴": "UAH",
    "us$": "USD", "c$": "CAD", "ca$": "CAD", "a$": "AUD", "au$": "AUD", "nz$": "NZD",
    "s$": "SGD", "hk$": "HKD", "r$": "BRL", "rm": "MYR", "rp": "IDR",
}
DOLLAR_CODES = {"USD", "AUD", "CAD", "NZD", "SGD", "HKD"}
GROUPED = r"[0-9]{1,3}(?:(?:[ ,.'’][0-9]{3}){1,5}|(?:,[0-9]{2}){1,4},[0-9]{3})"
NUMBER = rf"(?:{GROUPED}|[0-9]{{1,13}})(?:[.,][0-9]{{1,6}})?"
NUMBER_END = r"(?![0-9]|[.,][0-9])"
AMOUNT_LABEL = re.compile(
    r"\b(?:(?:transaction|purchase|debit(?:ed)?|credit(?:ed)?|payment|withdrawal|deposit|transfer)\s+amount|"
    r"amount\s+(?:debited|credited|charged|withdrawn|paid|spent)|amount)\b(?:[ \t]*[:=–-][ \t]*|[ \t]+)",
    re.I,
)
SECONDARY_AMOUNT = re.compile(
    r"\b(?:available\s+(?:credit\s+)?(?:balance|limit)|av[al]l?\.?\s*(?:balance|limit|bal\.?)|"
    r"bal(?:ance)?\s+(?:after|before)|(?:account|closing|opening|current|remaining)\s+balance|balance|"
    r"credit\s+limit|limit\s+(?:remaining|available)|(?:minimum|total)\s+(?:amount\s+)?due|"
    r"equivalent(?:\s+(?:amount|to|of))?|(?:converted|conversion)\s+(?:amount|to)|"
    r"exchange\s+rate|foreign\s+exchange\s+fee|(?:processing|transaction)\s+fee|"
    r"cashback|reward(?:s| points)?)\s*(?:[:=–-]|\bis\b)?\s*\(?\s*$",
    re.I,
)


@dataclass(frozen=True)
class Money:
    start: int
    end: int
    amount: Decimal
    currency: str
    labelled: bool
    secondary: bool


def _decimal(token: str, currency: str) -> Decimal | None:
    token = re.sub(r"[ '’]", "", token)
    if "," in token and "." in token:
        separator = "," if token.rfind(",") > token.rfind(".") else "."
    elif "," in token:
        tail = token.rsplit(",", 1)[1]
        separator = "," if token.count(",") == 1 and (len(tail) != 3 or currency in {"BHD", "KWD", "OMR", "JOD", "IQD"}) else ""
    elif "." in token:
        separator = "." if token.count(".") == 1 and (len(token.rsplit(".", 1)[1]) != 3 or currency not in {"EUR", "IDR", "VND", "CLP"}) else ""
    else:
        separator = ""
    integer, fraction = token.rsplit(separator, 1) if separator else (token, "")
    if not re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3}", integer):
        return None
    digits = integer.replace(",", "").replace(".", "")
    amount = Decimal(f"{digits}.{fraction}" if fraction else digits)
    return amount if amount > 0 and amount <= 10**12 and len(amount.normalize().as_tuple().digits) <= 15 else None


class Amounts:
    """Read explicit currencies or an amount field with the configured default."""

    def __init__(self, default_currency: str, aliases: Mapping[str, str]):
        self.default_currency = default_currency
        dollar = default_currency if default_currency in DOLLAR_CODES else "USD"
        yen = default_currency if default_currency in {"CNY", "JPY"} else "JPY"
        self.markers = {
            **{code.casefold(): code for code in CODES}, **SYMBOLS, "$": dollar, "¥": yen,
            **{alias.strip().casefold(): code for alias, code in aliases.items() if alias.strip()},
        }
        alternatives = "|".join(re.escape(marker) for marker in sorted(self.markers, key=lambda item: (-len(item), item)))
        marker = rf"(?:{alternatives})"
        self.pattern = re.compile(
            rf"(?<![\w@])(?:(?P<prefix>{marker})[ \t]*(?P<first>{NUMBER}){NUMBER_END}|"
            rf"(?P<last>{NUMBER})[ \t]*(?P<suffix>{marker})(?![\w@]))",
            re.I,
        )
        self.unmarked = re.compile(rf"{AMOUNT_LABEL.pattern}(?P<value>{NUMBER}){NUMBER_END}", re.I)

    def find(self, text: str) -> Iterator[Money]:
        marked_spans = []
        for match in self.pattern.finditer(text):
            marked_spans.append(match.span())
            marker = match["prefix"] or match["suffix"]
            currency = self.markers[marker.casefold()]
            amount = _decimal(match["first"] or match["last"], currency)
            if amount is not None:
                start, end = match.span()
                before = text[max(0, start - 65):start]
                label = AMOUNT_LABEL.search(before)
                yield Money(
                    start, end, amount, currency, label is not None and label.end() == len(before),
                    SECONDARY_AMOUNT.search(before) is not None,
                )
        for match in self.unmarked.finditer(text):
            start, end = match.span("value")
            if any(start < stop and end > begin for begin, stop in marked_spans):
                continue
            amount = _decimal(match["value"], self.default_currency)
            if amount is not None:
                yield Money(start, end, amount, self.default_currency, True, False)
