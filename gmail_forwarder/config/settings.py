"""Load account rules and Gmail OAuth credentials."""

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from pydantic import field_validator, model_validator

TOKEN_URI = "https://oauth2.googleapis.com/token"
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
PACKAGE_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = PACKAGE_DIR.parent / ".env"
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
ADDRESS = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[^@]+")
ShortText = Annotated[str, Field(min_length=1, max_length=128)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Direction = Literal["debit", "credit", "unknown"]
InstrumentKind = Literal["CARD", "ACCOUNT"]


class ConfigError(ValueError):
    """A startup error with a message safe to log."""


def is_address(value: str) -> bool:
    if len(value) > 254 or not ADDRESS.fullmatch(value):
        return False
    _, domain = value.rsplit("@", 1)
    return DOMAIN.fullmatch(domain) is not None


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class GmailSettings(Schema):
    account: str
    query: Annotated[str, Field(max_length=1024)] = ""
    label_ids: list[ShortText] = Field(default_factory=list, max_length=20)
    lookback_hours: int = Field(default=48, ge=1, le=24 * 365)
    max_messages: int = Field(default=250, ge=1, le=5000)
    max_message_bytes: int = Field(default=262144, ge=4096, le=1048576)
    max_plain_text_bytes: int = Field(default=32768, ge=256, le=131072)

    @field_validator("account")
    @classmethod
    def validate_account(cls, value: str) -> str:
        value = value.strip().casefold()
        if not is_address(value):
            raise ValueError("expected a mailbox address")
        return value

    @model_validator(mode="after")
    def validate_size_limits(self) -> "GmailSettings":
        if self.max_plain_text_bytes > self.max_message_bytes:
            raise ValueError("plain text limit exceeds message limit")
        return self


class FilterSettings(Schema):
    allowed_senders: list[str] = Field(default_factory=list, max_length=100)
    allowed_domains: list[str] = Field(default_factory=list, max_length=100)
    include_keywords: list[ShortText] = Field(default_factory=list, max_length=100)
    exclude_keywords: list[ShortText] = Field(default_factory=list, max_length=100)

    @field_validator("allowed_senders", "allowed_domains", "include_keywords", "exclude_keywords")
    @classmethod
    def normalize_terms(cls, values: list[str]) -> list[str]:
        terms = [value.strip().casefold() for value in values]
        if any(not term or not term.isprintable() for term in terms):
            raise ValueError("expected nonempty printable terms")
        return terms

    @model_validator(mode="after")
    def validate_allowlist(self) -> "FilterSettings":
        if any(not is_address(sender) for sender in self.allowed_senders):
            raise ValueError("invalid allowed sender")
        if any(not DOMAIN.fullmatch(domain) for domain in self.allowed_domains):
            raise ValueError("invalid allowed domain")
        return self


class RuleSettings(Schema):
    name: ShortText
    sender: str
    pattern: Annotated[str, Field(min_length=1, max_length=2048)]
    include_subject: bool = False
    allow_snippet: bool = False
    instrument: InstrumentKind | None = None
    detail_pattern: Annotated[str, Field(min_length=1, max_length=2048)] | None = None
    date_format: ShortText | None = None
    direction_map: dict[ShortText, Direction] = Field(default_factory=dict, max_length=20)
    tx_type: Direction = "unknown"
    merchant_aliases: dict[ShortText, ShortText] = Field(default_factory=dict, max_length=250)

    @field_validator("sender")
    @classmethod
    def validate_sender(cls, value: str) -> str:
        value = value.strip().casefold()
        if not (is_address(value) or DOMAIN.fullmatch(value)):
            raise ValueError("expected an exact sender or domain")
        return value

    @field_validator("merchant_aliases")
    @classmethod
    def validate_aliases(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not merchant.strip() or not merchant.isprintable() for merchant in value.values()):
            raise ValueError("invalid merchant value")
        return value


class ParserSettings(Schema):
    default_currency: Currency
    currency_aliases: dict[ShortText, Currency] = Field(default_factory=dict, max_length=40)
    rules: list[RuleSettings] = Field(default_factory=list, max_length=30)


class OAuthSettings(Schema):
    client_id: SecretStr
    client_secret: SecretStr
    refresh_token: SecretStr

    @field_validator("client_id", "client_secret", "refresh_token")
    @classmethod
    def validate_credential(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[!-~]{1,4096}", value.get_secret_value()):
            raise ValueError("invalid OAuth credential")
        return value



class SyncSettings(Schema):
    fallback_scan_hours: int | None = Field(default=None, ge=1, le=24 * 365)
    fallback_overlap_seconds: int = Field(default=300, ge=1, le=3600)
    lock_lease_seconds: int = Field(default=300, ge=180, le=3600)


class Settings(Schema):
    gmail: GmailSettings
    filter: FilterSettings
    parser: ParserSettings
    oauth: OAuthSettings
    sync: SyncSettings = Field(default_factory=SyncSettings)


def read_environment() -> dict[str, str]:
    """Load the app's .env with process environment taking precedence."""
    local = dotenv_values(ENV_FILE, interpolate=False)
    return {**{key: value for key, value in local.items() if value is not None}, **os.environ}


def load_oauth(env: Mapping[str, str]) -> OAuthSettings:
    """Validate the individual Gmail OAuth environment variables."""
    names = {
        "client_id": "GMAIL_CLIENT_ID",
        "client_secret": "GMAIL_CLIENT_SECRET",
        "refresh_token": "GMAIL_REFRESH_TOKEN",
    }
    missing = [name for name in names.values() if not env.get(name)]
    if missing:
        raise ConfigError(f"Missing Gmail OAuth settings: {', '.join(missing)}.")
    try:
        return OAuthSettings(**{field: env[name] for field, name in names.items()})
    except ValidationError:
        raise ConfigError("Invalid Gmail OAuth environment variables.") from None


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Load validated rules, allowing older rule files to retain retired sections."""
    env = read_environment() if env is None else env
    path = Path(env.get("GMAIL_FORWARDER_CONFIG", PACKAGE_DIR / "config.example.yaml"))
    try:
        with path.open(encoding="utf-8") as config_file:
            content = config_file.read(262145)
        if len(content) > 262144:
            raise ValueError
        if path.suffix.casefold() in {".yaml", ".yml"}:
            data = yaml.safe_load(content)
        else:
            data = json.loads(content)
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        raise ConfigError("Cannot read the Gmail rules configuration.") from None
    sections = {"gmail", "filter", "parser"}
    if (
        not isinstance(data, dict)
        or not sections <= data.keys() <= sections | {"sync", "webhook", "state"}
        or any(not isinstance(section, dict) for section in data.values())
    ):
        raise ConfigError("Configuration requires gmail, filter and parser objects.")
    data.pop("webhook", None)
    data.pop("state", None)
    if "sync" in data:
        for retired_key in ("mailbox_collection", "bootstrap_fallback_scan"):
            data["sync"].pop(retired_key, None)
    if "GMAIL_ACCOUNT" in env or "GMAIL_FORWARDER_CONFIG" not in env:
        data["gmail"]["account"] = env.get("GMAIL_ACCOUNT", "")
    data["oauth"] = load_oauth(env)
    try:
        return Settings.model_validate(data)
    except ValidationError:
        raise ConfigError("Invalid Gmail rules configuration.") from None
