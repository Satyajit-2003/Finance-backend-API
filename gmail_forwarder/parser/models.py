"""Normalized local parse result for Gmail transactions."""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import Field, field_validator

from ..config.settings import Currency, Direction, InstrumentKind, Schema


class TransactionFields(Schema):
    """Normalized fields extracted from transaction alerts."""

    amount: Annotated[Decimal, Field(gt=0, le=1_000_000_000_000, decimal_places=6, max_digits=15)]
    currency: Currency
    tx_type: Direction
    merchant: Annotated[str, Field(min_length=1, max_length=128)] | None
    date: str

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("invalid currency code")
        return value

    @field_validator("merchant")
    @classmethod
    def validate_merchant(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or not value.isprintable() or any(c in value for c in "<>")):
            raise ValueError("invalid merchant")
        return value

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value)
        if "T" not in value or parsed.tzinfo is None:
            raise ValueError("expected an ISO date or timestamp with an offset")
        return parsed.isoformat()


class Instrument(Schema):
    """A card or account identified by its visible trailing digits."""

    kind: InstrumentKind
    suffix: Annotated[str, Field(pattern=r"^[0-9]{3,4}$")] | None = None


class ParsedTransaction(TransactionFields):
    """A transaction with optional fields for private dry-run review."""

    instrument: Instrument | None = None
    review_detail: Annotated[str, Field(min_length=1, max_length=128)] | None = None
