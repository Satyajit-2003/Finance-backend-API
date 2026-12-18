"""Format a private debit review in the finance sheet's column order."""

from datetime import datetime
from zoneinfo import ZoneInfo

from ..parser.models import ParsedTransaction

REMAINING_COLUMNS = 18


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


class DebitReport:
    """Collect structured debit rows only when a user requests dry-run output."""

    def __init__(self, timezone: ZoneInfo, default_currency: str):
        self.timezone = timezone
        self.default_currency = default_currency
        self.rows: list[tuple[datetime | None, list[str]]] = []

    def add(self, entry: ParsedTransaction, received_at: datetime | None) -> None:
        if entry.tx_type != "debit":
            return
        received = received_at.astimezone(self.timezone).strftime("%Y-%m-%d:%H:%M") if received_at else ""
        detail = entry.merchant or entry.review_detail or ""
        instrument = ""
        if entry.instrument:
            instrument = entry.instrument.kind
            if entry.instrument.suffix:
                instrument += f" - {entry.instrument.suffix}"
        currency = "" if entry.currency == self.default_currency else entry.currency
        amount = format(entry.amount.normalize(), "f")
        self.rows.append((received_at, [received, detail, amount, currency, instrument]))

    def markdown(self) -> str:
        headers = ["Received", "Merchant / payee", f"Amount ({self.default_currency})", "", "Instrument"]
        lines = [
            _row(headers + [""] * REMAINING_COLUMNS),
            _row(["---", "---", "---:", "---", "---"] + ["---"] * REMAINING_COLUMNS),
        ]
        for _, cells in sorted(self.rows, key=lambda row: row[0].timestamp() if row[0] else 0, reverse=True):
            lines.append(_row(cells + [""] * REMAINING_COLUMNS))
        return "\n".join(lines)
