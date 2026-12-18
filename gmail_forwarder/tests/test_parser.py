import unittest
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from gmail_forwarder.config.settings import ConfigError, FilterSettings, ParserSettings, RuleSettings, load_settings
from gmail_forwarder.filter.prefilter import Decision, Prefilter
from gmail_forwarder.gmail.client import Metadata, PlainMessage
from gmail_forwarder.parser.extractors import RegexExtractor, TransactionExtractor
from gmail_forwarder.pipeline.report import DebitReport

from test_config import TEST_ENV, TEST_RULE


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings(TEST_ENV).parser.model_copy(update={"rules": [TEST_RULE]})
        self.extractor = RegexExtractor(self.settings)
        self.meta = Metadata("alerts@example-bank.example", "", "")
        self.received = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)

    def test_maps_currency_direction_date_and_merchant(self):
        text = "Example Bank alert: ₹ 1,25,000.75 credited from EXAMPLE BOOKS on 2026-12-17."
        parsed = self.extractor.extract(self.meta, PlainMessage(text, self.received))
        self.assertEqual(parsed.amount, Decimal("125000.75"))
        self.assertEqual(parsed.currency, "INR")
        self.assertEqual(parsed.tx_type, "credit")
        self.assertEqual(parsed.date, "2026-12-17")
        self.assertEqual(parsed.merchant, "Example Books")

    def test_unmapped_merchant_is_omitted(self):
        text = "Example Bank alert: INR 42.99 debited at SYNTHETIC ACCOUNT 0000 on 2026-12-17."
        parsed = self.extractor.extract(self.meta, PlainMessage(text, self.received))
        self.assertIsNone(parsed.merchant)

    def test_invalid_or_ambiguous_alerts_do_not_match(self):
        valid = "Example Bank alert: INR 44.99 debited at COFFEE SHOP on 2026-12-17."
        for text in [valid.replace("44.99", "4,4.99"), valid.replace("12-17", "02-31"), valid + "\n" + valid]:
            with self.subTest(text=text):
                self.assertIsNone(self.extractor.extract(self.meta, PlainMessage(text, self.received)))

    def test_optional_fields_use_configured_defaults_and_received_timestamp(self):
        rule = RuleSettings(
            name="synthetic", sender=self.meta.sender, pattern=r"^Received (?P<amount>[0-9]+)$"
        )
        extractor = RegexExtractor(self.settings.model_copy(update={"rules": [rule]}))
        parsed = extractor.extract(self.meta, PlainMessage("Received 20", self.received))
        self.assertEqual((parsed.currency, parsed.tx_type, parsed.date), ("INR", "unknown", self.received.isoformat()))
        self.assertIsNone(extractor.extract(self.meta, PlainMessage("Received 20", None)))

    def test_invalid_template_fails_at_startup(self):
        rule = RuleSettings(name="invalid", sender=self.meta.sender, pattern="no amount capture")
        with self.assertRaises(ConfigError):
            RegexExtractor(self.settings.model_copy(update={"rules": [rule]}))


class DebitReportTests(unittest.TestCase):
    def setUp(self):
        self.extractor = TransactionExtractor(ParserSettings(default_currency="INR"))
        self.received = datetime(2026, 12, 16, 8, 17, 59, tzinfo=timezone.utc)

    def test_axis_uses_subject_and_snippet_for_a_masked_card_report(self):
        meta = Metadata("alerts@new-financial-institution.example", "INR 2661 spent on Credit Card No. XX9255", None)
        message = PlainMessage(
            "Credit Card transaction: Transaction Amount: INR 2661 "
            "Merchant Name: EXAMPLE CAFE Cedar Bank Credit Card No. XX9255",
            self.received,
            is_snippet=True,
        )
        entry = self.extractor.extract(meta, message)
        self.assertEqual(entry.amount, Decimal("2661"))
        self.assertEqual(entry.instrument.model_dump(), {"kind": "CARD", "suffix": "9255"})
        self.assertEqual(entry.merchant, "EXAMPLE CAFE")
        report = DebitReport(ZoneInfo("Asia/Kolkata"), "INR")
        report.add(entry, self.received)
        row = report.markdown().splitlines()[2].strip("|").split("|")
        self.assertEqual(len(row), 23)
        self.assertEqual([cell.strip() for cell in row[:5]], [
            "2026-12-16:13:47", "EXAMPLE CAFE", "2661", "", "CARD - 9255",
        ])

    def test_multiple_card_formats_preserve_visible_digits(self):
        meta = Metadata("cards@issuer-in-another-country.example", "Card transaction alert", None)
        for body in (
            "A transaction of INR 800.00 has been made on your credit card ending in 123.",
            "You have used your credit card ending in 123 for a purchase of INR 800.00 at EXAMPLE STORE.",
        ):
            with self.subTest(body=body):
                entry = self.extractor.extract(meta, PlainMessage(body, self.received, is_snippet=True))
                self.assertEqual(entry.instrument.model_dump(), {"kind": "CARD", "suffix": "123"})
                self.assertEqual(entry.amount, Decimal("800.00"))
        declined = "Transaction of INR 800.00 made on your credit card ending in 123 was declined."
        self.assertIsNone(self.extractor.extract(meta, PlainMessage(declined, self.received)))
        unmasked = "INR 800.00 spent on your credit card ending in 1234567812341234."
        entry = self.extractor.extract(meta, PlainMessage(unmasked, self.received))
        self.assertEqual(entry.instrument.kind, "CARD")
        self.assertIsNone(entry.instrument.suffix)

    def test_account_alert_uses_receipt_time_and_omits_payment_address(self):
        meta = Metadata("transfer@unfamiliar.example", "UPI debit alert", None)
        msg = PlainMessage(
            "Dear reader, INR 55 debited from your savings account XX407 via UPI. "
            "Transaction on 15-12-2026 to store@example RRN 001234567890.",
            self.received,
            is_snippet=True,
        )
        entry = self.extractor.extract(meta, msg)
        self.assertEqual(entry.instrument.model_dump(), {"kind": "ACCOUNT", "suffix": "407"})
        self.assertIsNone(entry.review_detail)
        self.assertEqual(entry.date, self.received.isoformat())

    def test_account_payee_can_appear_on_a_separate_html_text_line(self):
        meta = Metadata("transfer@unfamiliar.example", "UPI debit alert", None)
        entry = self.extractor.extract(meta, PlainMessage(
            "INR 55 debited from your savings account XX407 via UPI.\n"
            "Transaction date 15-Dec-26\nTo EXAMPLE BOOKS\nRRN 001234567890.",
            self.received,
        ))
        self.assertEqual(entry.review_detail, "EXAMPLE BOOKS")
        self.assertIsNone(entry.merchant)

    def test_credits_and_european_amounts(self):
        meta = Metadata("notify@another-issuer.example", "Account credit notification", None)
        entry = self.extractor.extract(meta, PlainMessage(
            "1.234,56 EUR was credited to your account ending in 0123. Available balance: EUR 1500.00.",
            self.received,
        ))
        self.assertEqual((entry.amount, entry.currency, entry.tx_type), (Decimal("1234.56"), "EUR", "credit"))

    def test_prefers_original_currency_over_converted_amount(self):
        meta = Metadata("notice@another-issuer.example", "Card purchase", None)
        entry = self.extractor.extract(meta, PlainMessage(
            "We charged USD 15.25 (equivalent to INR 1,234.00) on card ending 1200 at OLD BOOKS.",
            self.received,
        ))
        self.assertEqual((entry.amount, entry.currency), (Decimal("15.25"), "USD"))
        self.assertEqual(entry.merchant, "OLD BOOKS")

    def test_recognizes_approval_after_the_card_transaction_and_excludes_available_limit(self):
        meta = Metadata("alerts@new-issuer.example", "Transaction alert - credit card", None)
        prefix = (
            "The transaction on your credit card ending 3142 for INR 125.70 "
            "on 04-12-2026 17:34:10 at EXAMPLE STORE"
        )
        body = (
            f"{prefix} is approved. Available limit: INR 42,999.00. "
            "In case you have not authorized this transaction, please contact support."
        )
        visible = Metadata(meta.sender, meta.subject, body)
        self.assertIs(Prefilter(FilterSettings()).check(visible), Decision.MATCH)
        entry = self.extractor.extract(visible, PlainMessage(body, self.received))
        self.assertEqual((entry.amount, entry.currency, entry.tx_type), (Decimal("125.70"), "INR", "debit"))
        self.assertEqual(entry.instrument.suffix, "3142")
        self.assertEqual(entry.merchant, "EXAMPLE STORE")
        self.assertEqual(entry.date, self.received.isoformat())
        for ending in (
            "is not approved. Available limit: INR 42,999.00.",
            "is pending. Available limit: INR 42,999.00.",
            "will be reviewed. The card renewal is approved.",
        ):
            with self.subTest(ending=ending):
                self.assertIsNone(self.extractor.extract(meta, PlainMessage(f"{prefix} {ending}", self.received)))

    def test_rejects_ambiguous_amounts_pending_payments_and_otp(self):
        meta = Metadata("notice@another-issuer.example", "Card activity", None)
        for body in (
            "Your card ending 1200 was charged $30.00. You were also charged $23.00 at MARKET.",
            "Tracking a card payment of USD 500. Status: pending.",
            "Your OTP for a card purchase of USD 50 is 123456.",
            "Your card was not charged USD 40.00.",
            "Monthly spending summary. You spent USD 420.00 using your card.",
            "USD 100.00 is your available balance. Minimum amount due USD 12.00.",
        ):
            with self.subTest(body=body):
                self.assertIsNone(self.extractor.extract(meta, PlainMessage(body, self.received)))

    def test_merchant_payment_receipt_without_bank_evidence_is_not_a_debit_alert(self):
        meta = Metadata("receipts@shop.example", "Payment confirmation", None)
        body = "Payment received: INR 706.82. Your UPI payment was successful. Thank you for your order."
        self.assertIsNone(self.extractor.extract(meta, PlainMessage(body, self.received)))
