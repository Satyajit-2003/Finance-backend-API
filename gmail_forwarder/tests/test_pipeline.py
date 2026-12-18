import json
import unittest
from pathlib import Path
from unittest.mock import Mock

from gmail_forwarder.config.settings import FilterSettings, load_settings
from gmail_forwarder.filter.prefilter import Prefilter
from gmail_forwarder.gmail.client import GmailClient, Metadata, PlainMessage
from gmail_forwarder.parser.extractors import RegexExtractor
from gmail_forwarder.pipeline.runner import run

from test_config import TEST_ENV, TEST_RULE

FIXTURES = json.loads((Path(__file__).parent / "fixtures/messages.json").read_text())


class PipelineTests(unittest.TestCase):
    def setUp(self):
        settings = load_settings(TEST_ENV)
        self.gmail = Mock(spec=GmailClient)
        self.gmail.message_ids.side_effect = lambda: iter(["fixture-1"])
        self.prefilter = Prefilter(FilterSettings(
            allowed_senders=[TEST_RULE.sender], exclude_keywords=["OTP", "newsletter", "daily digest"]
        ))
        rule = TEST_RULE.model_copy(update={"allow_snippet": True, "instrument": "CARD"})
        self.extractor = RegexExtractor(settings.parser.model_copy(update={"rules": [rule]}))

    def message(self, name):
        fixture = FIXTURES[name]
        self.gmail.metadata.return_value = Metadata(fixture["sender"], fixture["subject"], fixture["snippet"])
        self.gmail.plain_text.return_value = PlainMessage(fixture["text"], None)

    def scan(self, **kwargs):
        return run(self.gmail, self.prefilter, self.extractor, **kwargs)

    def test_non_financial_emails_do_not_fetch_body(self):
        for name in ("newsletter", "otp", "outside_sender"):
            with self.subTest(name=name):
                self.message(name)
                self.assertEqual(self.scan().prefilter_rejected, 1)
        self.gmail.plain_text.assert_not_called()
        self.gmail.snippet.assert_not_called()

    def test_inconclusive_metadata_is_followed_by_snippet(self):
        self.gmail.metadata.return_value = Metadata(TEST_RULE.sender, "Account update", None)
        self.gmail.snippet.return_value = "Daily digest"
        self.assertEqual(self.scan().prefilter_rejected, 1)
        self.gmail.snippet.assert_called_once()
        self.gmail.plain_text.assert_not_called()

    def test_candidate_still_needs_successful_body_match(self):
        self.message("transaction")
        for body in ("Your statement is ready.", FIXTURES["transaction"]["text"] + "\nDaily digest"):
            with self.subTest():
                self.gmail.plain_text.return_value = PlainMessage(body, None)
                self.assertEqual(self.scan().unmatched, 1)

    def test_only_private_report_uses_the_snippet_fallback(self):
        self.message("transaction")
        self.gmail.plain_text.return_value = None
        self.gmail.snippet_message.return_value = PlainMessage(FIXTURES["transaction"]["text"], None, is_snippet=True)
        self.assertEqual(self.scan().unavailable, 1)
        self.gmail.snippet_message.assert_not_called()
        collect = Mock()
        self.assertEqual(self.scan(report=collect).matched, 1)
        self.assertEqual(collect.call_args.args[0].merchant, "Coffee Shop")
