"""Poll Gmail in the Flask process and save matches directly to Google Sheets."""

import hashlib
import json
import logging
import os
from dataclasses import asdict
from datetime import datetime
from functools import partial
from threading import Lock, Thread
from time import sleep
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.auth.transport.requests import AuthorizedSession

from sheet_manager import SheetManager

from .config.settings import ConfigError, Settings, load_settings, read_environment
from .filter.prefilter import Prefilter
from .gmail.client import GmailClient, GmailError, GmailHistoryExpired, GmailReauthRequired, oauth_credentials
from .parser.extractors import TransactionExtractor
from .pipeline.poll_state import LeaseLost, PollState, StateError
from .pipeline.runner import RunCounts, parse_message, transaction_key

LOGGER = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 300
_START_LOCK = Lock()
_STARTED_IN: int | None = None


class GmailPoller:
    """Run one fenced poll for a mailbox and workbook."""

    def __init__(self, settings: Settings, gmail: GmailClient, sheets: SheetManager, zone: ZoneInfo):
        self.settings = settings
        self.gmail = gmail
        self.sheets = sheets
        self.zone = zone
        self.prefilter = Prefilter(settings.filter)
        self.extractor = TransactionExtractor(settings.parser)
        self.mailbox_id = transaction_key(sheets.shared_workbook_id, settings.gmail.account, "")
        oauth = settings.oauth
        credential = [oauth.client_id, oauth.client_secret, oauth.refresh_token]
        self.credential_digest = hashlib.sha256(
            json.dumps([value.get_secret_value() for value in credential]).encode()
        ).hexdigest()

    def tick(self, state: PollState) -> RunCounts | None:
        """Advance only after the complete batch succeeds. Retry from the prior cursor on failure."""
        owner = uuid4().hex
        lease = state.acquire(owner, self.credential_digest)
        if lease is None:
            return None
        counts = RunCounts()
        seen: set[str] = set()
        checkpoint = None
        reauth = None
        write_batch = partial(state.write, owner)

        def renew() -> None:
            state.renew(owner)

        def process(message_id: str) -> None:
            if message_id in seen:
                counts.duplicates_skipped += 1
                return
            seen.add(message_id)
            renew()
            result = parse_message(self.gmail, self.prefilter, self.extractor, message_id, counts)
            if result is None:
                return
            parsed, received = result
            if parsed.tx_type != "debit":
                counts.non_debit_skipped += 1
                return
            instrument = parsed.instrument
            if instrument is None or instrument.suffix is None:
                counts.missing_account_number_skipped += 1
                return
            timestamp = received or datetime.fromisoformat(parsed.date)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=self.zone)
            timestamp = timestamp.astimezone(self.zone)
            notes = f"Currency {parsed.currency}" if parsed.currency != self.settings.parser.default_currency else ""
            item = {
                "Merchant": f"{parsed.merchant or 'Gmail transaction'} - {parsed.tx_type}",
                "Amount": parsed.amount,
                "Account": f"{instrument.kind} - {instrument.suffix}",
                "Notes": notes,
            }
            key = transaction_key(self.sheets.shared_workbook_id, self.settings.gmail.account, message_id)
            inserted = self.sheets.insert_gmail_transaction(item, timestamp, key, write_batch=write_batch)
            if inserted:
                counts.saved += 1
            else:
                counts.duplicates_skipped += 1

        try:
            sync = self.settings.sync
            if lease.history_id is None:
                checkpoint = self.gmail.profile_history_id()
            else:
                next_history = lease.history_id
                self.gmail.verify_account()
                try:
                    for page in self.gmail.history_pages(lease.history_id, before_page=renew):
                        for message_id in page.message_ids:
                            process(message_id)
                        next_history = page.history_id
                except GmailHistoryExpired:
                    LOGGER.warning("gmail_poll_history_expired")
                    renew()
                    next_history = self.gmail.profile_history_id()
                    if lease.last_success_at is None:
                        hours = sync.fallback_scan_hours or self.settings.gmail.lookback_hours
                        cutoff = int(lease.started_at.timestamp()) - hours * 3600
                    else:
                        cutoff = int(lease.last_success_at.timestamp()) - sync.fallback_overlap_seconds
                    for message_id in self.gmail.message_ids(after=cutoff, exhaustive=True, before_page=renew):
                        process(message_id)
                checkpoint = next_history
        except GmailReauthRequired:
            reauth = self.credential_digest
            LOGGER.warning("gmail_poll_paused_reauth_required")
        finally:
            try:
                state.finish(
                    owner, history_id=checkpoint, started_at=lease.started_at if checkpoint else None,
                    reauth_digest=reauth,
                )
            finally:
                LOGGER.info("gmail_poll_counts %s", json.dumps(asdict(counts)))
        return counts


def _poll_forever() -> None:
    try:
        env = read_environment()
        settings = load_settings(env)
        zone = ZoneInfo(env.get("GMAIL_POLL_TIMEZONE", "UTC"))
        sheets = SheetManager(request_timeout=20)
        if not sheets.service or sheets.shared_workbook_id in (None, "", "your-shared-workbook-id-here"):
            raise ConfigError("Configure the existing Google Sheets service before enabling Gmail polling.")
    except ConfigError as error:
        LOGGER.error("gmail_poll_config_error %s", error)
        return
    except (ValueError, ZoneInfoNotFoundError):
        LOGGER.error("gmail_poll_config_error invalid parser settings or time zone")
        return
    with AuthorizedSession(oauth_credentials(settings.oauth), refresh_timeout=15) as session:
        session.trust_env = False
        try:
            poller = GmailPoller(settings, GmailClient(session, settings.gmail), sheets, zone)
        except ConfigError as error:
            LOGGER.error("gmail_poll_config_error %s", error)
            return
        state = PollState(sheets.service.spreadsheets(), sheets.shared_workbook_id, poller.mailbox_id,
                          settings.sync.lock_lease_seconds)
        while True:
            try:
                poller.tick(state)
            except LeaseLost:
                LOGGER.warning("gmail_poll_lease_lost")
            except StateError as error:
                LOGGER.warning("gmail_poll_state_error %s", error)
            except GmailError as error:
                LOGGER.warning("gmail_poll_gmail_error %s", error)
            except Exception:
                LOGGER.warning("gmail_poll_failed_retrying")
            sleep(POLL_INTERVAL_SECONDS)


def start_polling() -> None:
    """Start a single daemon in this server process when enabled explicitly."""
    global _STARTED_IN
    if os.environ.get("GMAIL_POLL_ENABLED", "").strip().lower() != "true":
        return
    with _START_LOCK:
        pid = os.getpid()
        if _STARTED_IN == pid:
            return
        Thread(target=_poll_forever, name="gmail-poller", daemon=True).start()
        _STARTED_IN = pid
