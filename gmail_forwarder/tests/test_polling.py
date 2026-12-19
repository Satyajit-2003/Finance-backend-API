import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from google.auth.exceptions import RefreshError

from gmail_forwarder.config.settings import PACKAGE_DIR, load_settings
from gmail_forwarder.gmail.client import GmailClient, GmailHistoryExpired, HistoryPage, Metadata, PlainMessage
from gmail_forwarder.parser.models import ParsedTransaction
from gmail_forwarder.pipeline.poll_state import Lease, PollState
from gmail_forwarder.poller import GmailPoller, _poll_forever, start_polling
from sheet_manager import SheetManager
from test_config import TEST_ENV

NOW = datetime(2026, 12, 17, 11, 32, tzinfo=timezone.utc)


class PollerTests(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings(TEST_ENV)
        self.gmail = Mock(spec=GmailClient)
        self.gmail.history_pages.return_value = iter([HistoryPage(("fixture-1",), "101")])
        self.gmail.profile_history_id.return_value = "110"
        self.gmail.message_ids.return_value = iter(["fixture-1"])
        self.gmail.metadata.return_value = Metadata("alert@bank.example", "Card transaction alert", None)
        self.gmail.plain_text.return_value = PlainMessage(
            "A purchase of USD 22.50 was charged to your card ending 611. Merchant: PAPER GOODS.", NOW,
        )
        self.sheets = Mock(spec=SheetManager, shared_workbook_id="fixture-workbook")
        self.sheets.insert_gmail_transaction.return_value = True
        self.state = Mock(spec=PollState)
        self.state.acquire.return_value = Lease("100", NOW - timedelta(minutes=10), NOW)
        self.poller = GmailPoller(self.settings, self.gmail, self.sheets, ZoneInfo("Asia/Kolkata"))

    def test_active_lease_skips_gmail_and_sheet_calls(self):
        self.state.acquire.return_value = None
        self.assertIsNone(self.poller.tick(self.state))
        self.gmail.verify_account.assert_not_called()
        self.gmail.metadata.assert_not_called()
        self.sheets.insert_gmail_transaction.assert_not_called()
        self.state.finish.assert_not_called()

    def test_history_pagination_and_deduplication(self):
        self.gmail.history_pages.return_value = iter([
            HistoryPage(("fixture-1",), "101"),
            HistoryPage(("fixture-1",), "102"),
        ])
        counts = self.poller.tick(self.state)
        self.assertEqual((counts.matched, counts.saved, counts.duplicates_skipped), (1, 1, 1))
        self.gmail.metadata.assert_called_once_with("fixture-1")
        item, date, key = self.sheets.insert_gmail_transaction.call_args.args
        self.assertEqual(item, {
            "Merchant": "PAPER GOODS - debit", "Amount": Decimal("22.50"), "Account": "CARD - 611",
            "Notes": "Currency USD",
        })
        self.assertEqual(date.strftime("%Y-%m-%d:%H:%M"), "2026-12-17:17:02")
        self.assertRegex(key, "^[0-9a-f]{64}$")
        write_batch = self.sheets.insert_gmail_transaction.call_args.kwargs["write_batch"]
        self.assertIs(write_batch.func, self.state.write)
        self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "102")

    def test_imports_credit_card_purchases_and_skips_incoming_credits(self):
        self.gmail.history_pages.return_value = iter([HistoryPage(("credit-alert", "purchase-alert"), "102")])
        self.gmail.plain_text.side_effect = [
            PlainMessage("INR 100.00 was credited to your account ending in 0123.", NOW),
            PlainMessage("A purchase of INR 1.00 was charged to your credit card ending 611. Merchant: PAPER GOODS.", NOW),
        ]
        counts = self.poller.tick(self.state)
        self.assertEqual((counts.matched, counts.non_debit_skipped, counts.saved), (2, 1, 1))
        self.sheets.insert_gmail_transaction.assert_called_once()
        item = self.sheets.insert_gmail_transaction.call_args.args[0]
        self.assertEqual(item["Amount"], Decimal("1.00"))
        self.assertEqual(item["Merchant"], "PAPER GOODS - debit")
        self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "102")

    def test_skips_transactions_with_unknown_direction(self):
        parsed = ParsedTransaction(
            amount=Decimal("1.00"), currency="INR", tx_type="unknown", merchant=None, date=NOW.isoformat(),
        )
        with patch.object(self.poller.extractor, "extract", return_value=parsed):
            counts = self.poller.tick(self.state)
        self.assertEqual((counts.matched, counts.non_debit_skipped, counts.saved), (1, 1, 0))
        self.sheets.insert_gmail_transaction.assert_not_called()
        self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "101")

    def test_skips_debits_without_account_or_card_digits(self):
        self.gmail.history_pages.return_value = iter([HistoryPage(("no-account", "no-digits", "masked-account"), "102")])
        self.gmail.metadata.return_value = Metadata("alert@bank.example", "Debit transaction alert", None)
        self.gmail.plain_text.side_effect = [
            PlainMessage("INR 10.00 was debited. Merchant: PAPER GOODS.", NOW),
            PlainMessage("INR 12.00 was debited from your savings account.", NOW),
            PlainMessage("INR 55.00 was debited from your savings account XX407 via UPI.", NOW),
        ]
        counts = self.poller.tick(self.state)
        self.assertEqual((counts.matched, counts.missing_account_number_skipped, counts.saved), (3, 2, 1))
        self.sheets.insert_gmail_transaction.assert_called_once()
        item = self.sheets.insert_gmail_transaction.call_args.args[0]
        self.assertEqual(item["Account"], "ACCOUNT - 407")
        self.assertEqual(item["Amount"], Decimal("55.00"))
        self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "102")

    def test_first_run_only_saves_the_cursor_and_next_run_imports_from_it(self):
        self.state.acquire.return_value = Lease(None, None, NOW)
        counts = self.poller.tick(self.state)
        self.assertEqual((counts.inspected, counts.saved), (0, 0))
        self.gmail.profile_history_id.assert_called_once_with()
        self.gmail.history_pages.assert_not_called()
        self.gmail.message_ids.assert_not_called()
        self.gmail.metadata.assert_not_called()
        self.sheets.insert_gmail_transaction.assert_not_called()
        checkpoint = self.state.finish.call_args.kwargs
        self.assertEqual(checkpoint["history_id"], "110")
        self.assertEqual(checkpoint["started_at"], NOW)

        self.state.acquire.return_value = Lease("110", NOW, NOW + timedelta(minutes=5))
        self.gmail.history_pages.return_value = iter([HistoryPage(("fixture-1",), "111")])
        self.assertEqual(self.poller.tick(self.state).saved, 1)
        self.assertEqual(self.gmail.history_pages.call_args.args, ("110",))
        self.gmail.message_ids.assert_not_called()
        self.sheets.insert_gmail_transaction.assert_called_once()
        self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "111")

    def test_expired_history_takes_profile_before_the_recovery_scan(self):
        for last_success in (NOW - timedelta(days=4), None):
            with self.subTest(last_success=last_success):
                self.state.acquire.return_value = Lease("100", last_success, NOW)
                self.gmail.reset_mock()
                self.gmail.history_pages.side_effect = GmailHistoryExpired()
                self.gmail.message_ids.side_effect = lambda **kwargs: iter(["fixture-1"])
                self.poller.tick(self.state)
                call_order = [call[0] for call in self.gmail.mock_calls]
                self.assertLess(call_order.index("profile_history_id"), call_order.index("message_ids"))
                cutoff = last_success - timedelta(minutes=5) if last_success else NOW - timedelta(hours=48)
                self.assertEqual(self.gmail.message_ids.call_args.kwargs["after"], int(cutoff.timestamp()))
                self.assertTrue(self.gmail.message_ids.call_args.kwargs["exhaustive"])
                self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "110")

    def test_failed_sheet_write_leaves_checkpoint_retryable(self):
        self.sheets.insert_gmail_transaction.side_effect = OSError("fixture write error")
        with self.assertRaises(OSError):
            self.poller.tick(self.state)
        self.assertIsNone(self.state.finish.call_args.kwargs["history_id"])

    def test_already_committed_sheet_write_counts_as_a_duplicate(self):
        self.sheets.insert_gmail_transaction.return_value = False
        counts = self.poller.tick(self.state)
        self.assertEqual((counts.saved, counts.duplicates_skipped), (0, 1))
        self.assertEqual(self.state.finish.call_args.kwargs["history_id"], "101")

    def test_invalid_grant_pauses_without_checkpointing_or_logging_oauth_details(self):
        session = Mock()
        session.get.side_effect = RefreshError("fixture private text", {"error": "invalid_grant"}, retryable=True)
        self.poller.gmail = GmailClient(session, self.settings.gmail)
        with self.assertLogs("gmail_forwarder.poller", level="INFO") as logs:
            self.poller.tick(self.state)
        kwargs = self.state.finish.call_args.kwargs
        self.assertIsNone(kwargs["history_id"])
        self.assertEqual(kwargs["reauth_digest"], self.poller.credential_digest)
        self.assertIn("gmail_poll_paused_reauth_required", " ".join(logs.output))
        self.assertNotIn("fixture private text", " ".join(logs.output))
        self.sheets.insert_gmail_transaction.assert_not_called()

    def test_start_is_opt_in_and_once_per_process(self):
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("gmail_forwarder.poller.Thread") as thread,
            patch("gmail_forwarder.poller._STARTED_IN", None),
        ):
            start_polling()
            thread.assert_not_called()
            with patch.dict("os.environ", {"GMAIL_POLL_ENABLED": "true"}):
                start_polling()
                start_polling()
            self.assertTrue(thread.call_args.kwargs["daemon"])
            thread.return_value.start.assert_called_once()

    def test_missing_render_settings_exit_the_worker_before_opening_clients(self):
        env = dict(TEST_ENV)
        env.pop("GMAIL_FORWARDER_CONFIG")
        with tempfile.TemporaryDirectory() as directory:
            config_dir = Path(directory)
            (config_dir / "config.example.yaml").write_bytes((PACKAGE_DIR / "config.example.yaml").read_bytes())
            for key in (
                "GMAIL_ACCOUNT", "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN",
            ):
                incomplete = {name: value for name, value in env.items() if name != key}
                with (
                    self.subTest(missing=key),
                    patch("gmail_forwarder.config.settings.PACKAGE_DIR", config_dir),
                    patch("gmail_forwarder.poller.read_environment", return_value=incomplete),
                    patch("gmail_forwarder.poller.AuthorizedSession") as gmail,
                    patch("gmail_forwarder.poller.SheetManager") as sheets,
                    self.assertLogs("gmail_forwarder.poller", level="ERROR") as logs,
                ):
                    _poll_forever()
                    self.assertIn("gmail_poll_config_error", logs.output[0])
                gmail.assert_not_called()
                sheets.assert_not_called()
