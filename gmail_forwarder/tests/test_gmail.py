import base64
import json
import unittest
from unittest.mock import MagicMock, Mock

from google.auth.exceptions import RefreshError

from gmail_forwarder.config.settings import GmailSettings
from gmail_forwarder.gmail.client import GmailClient, GmailError, GmailHistoryExpired, GmailReauthRequired, Metadata


def response(data, status=200):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = status
    result.iter_content.return_value = [json.dumps(data).encode("utf-8")]
    return result


def plain(text, **fields):
    content = text.encode("utf-8")
    return {
        "mimeType": "text/plain",
        "body": {"data": base64.urlsafe_b64encode(content).decode().rstrip("="), "size": len(content)},
        **fields,
    }


class GmailTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.settings = GmailSettings(account="test-mailbox@gmail.com", label_ids=["Label_123"])
        self.gmail = GmailClient(self.session, self.settings)

    def test_metadata_and_snippet_requests_do_not_select_mime_bodies(self):
        self.session.get.side_effect = [
            response({"payload": {"headers": [
                {"name": "From", "value": "Example Bank <alerts@example-bank.example>"},
                {"name": "Subject", "value": "An account update"},
            ]}}),
            response({"snippet": "amount debited"}),
        ]
        meta = self.gmail.metadata("id1")
        self.assertEqual(meta.sender, "alerts@example-bank.example")
        self.assertIsNone(meta.snippet)
        self.assertEqual(self.gmail.snippet("id1"), "amount debited")
        request_metadata, request_snippet = self.session.get.call_args_list
        self.assertEqual(request_metadata.kwargs["params"]["format"], "metadata")
        self.assertNotIn("body", request_metadata.kwargs["params"]["fields"])
        self.assertEqual(request_snippet.kwargs["params"]["fields"], "snippet")

    def test_only_inline_plain_text_is_read(self):
        text = "INR 100 debited\r\nExample"
        self.session.get.return_value = response({
            "internalDate": "1780000000000",
            "payload": {
                "mimeType": "multipart/mixed",
                "parts": [
                    {"mimeType": "message/rfc822", "parts": [plain("forwarded content")]},
                    plain("attachment text", filename="attachment.txt"),
                    plain("attachment text", headers=[{"name": "Content-Disposition", "value": "attachment"}]),
                    {"mimeType": "text/html", "body": {"data": "invalid unused HTML"}},
                    plain(text, headers=[{"name": "Content-Type", "value": "text/plain; charset=utf-8"}]),
                ],
            },
        })
        message = self.gmail.plain_text("id1", Metadata("alerts@example-bank.example", "", ""))
        self.assertEqual(message.text, text.replace("\r\n", "\n"))
        self.assertIsNotNone(message.received_at)
        self.session.get.assert_called_once()
        self.assertTrue(self.session.get.call_args.args[0].endswith("/messages/id1"))
        self.assertNotIn("raw", self.session.get.call_args.kwargs["params"]["fields"])

    def test_attachment_id_and_large_content_are_skipped(self):
        self.session.get.return_value = response({
            "payload": {"mimeType": "text/plain", "body": {"attachmentId": "external"}},
        })
        meta = Metadata("alerts@example-bank.example", "", "")
        self.assertIsNone(self.gmail.plain_text("id1", meta))
        self.assertIsNone(self.gmail.plain_text("id2", Metadata(meta.sender, "", "", size=10**6)))
        self.session.get.assert_called_once()

    def test_inline_html_uses_visible_text_without_fetching_resources(self):
        html = (
            '<head><title>Fake amount</title></head><table><tr><td>Transaction Amount</td><td>EUR 12,50</td>'
            '</tr><tr><td>Merchant Name</td><td>BOOK SHOP</td></tr></table>'
            '<img src="https://tracking.example/fixture"><script>other transaction</script>'
            '<div style="display: none">hidden transaction</div>'
        )
        part = {**plain(html), "mimeType": "text/html"}
        self.session.get.return_value = response({"internalDate": "1780000000000", "payload": part})
        message = self.gmail.plain_text("id1", Metadata("alerts@example.test", "", ""))
        self.assertEqual(message.text, "Transaction Amount EUR 12,50\nMerchant Name BOOK SHOP")
        self.session.get.assert_called_once()

    def test_list_respects_labels_pagination_and_limit(self):
        self.gmail = GmailClient(self.session, self.settings.model_copy(update={"max_messages": 2}))
        self.session.get.side_effect = [
            response({"messages": [{"id": "id1"}], "nextPageToken": "page2"}),
            response({"messages": [{"id": "id2"}], "nextPageToken": "page3"}),
        ]
        messages = self.gmail.message_ids()
        self.assertEqual(next(messages), "id1")
        self.assertEqual(next(messages), "id2")
        with self.assertRaisesRegex(GmailError, "reached"):
            next(messages)
        params = self.session.get.call_args.kwargs["params"]
        self.assertEqual(params["labelIds"], ["Label_123"])
        self.assertEqual(params["maxResults"], 1)
        self.assertTrue(params["q"].startswith("after:"))

    def test_no_content_message_list_is_empty(self):
        self.session.get.return_value = response({}, 204)
        self.assertEqual(list(self.gmail.message_ids()), [])

    def test_snippet_message_requests_receipt_time_without_mime_parts(self):
        self.session.get.return_value = response({"snippet": "Card alert", "internalDate": "1780000000000"})
        result = self.gmail.snippet_message("id1")
        self.assertTrue(result.is_snippet)
        self.assertEqual(result.received_at.timestamp(), 1780000000)
        self.assertEqual(self.session.get.call_args.kwargs["params"]["fields"], "snippet,internalDate")

    def test_wrong_account_rejected_before_scanning(self):
        self.session.get.return_value = response({"emailAddress": "other@gmail.com"})
        with self.assertRaisesRegex(GmailError, "does not match"):
            self.gmail.verify_account()
        self.session.get.assert_called_once()

    def test_http_error_does_not_include_response_body(self):
        self.session.get.return_value = response({"error": "synthetic sensitive data"}, 403)
        with self.assertRaisesRegex(GmailError, "^Gmail returned HTTP 403\\.$"):
            self.gmail.verify_account()

    def test_profile_checkpoint_verifies_the_mailbox(self):
        self.session.get.return_value = response({"emailAddress": self.settings.account, "historyId": "121"})
        self.assertEqual(self.gmail.profile_history_id(), "121")
        self.assertEqual(self.session.get.call_args.kwargs["params"]["fields"], "emailAddress,historyId")

    def test_history_reads_messages_added_through_all_pages(self):
        self.session.get.side_effect = [
            response({
                "history": [{"messagesAdded": [{"message": {"id": "new1"}}], "messages": [{"id": "old1"}]}],
                "historyId": "123", "nextPageToken": "next",
            }),
            response({"history": [{"messagesAdded": [{"message": {"id": "new2"}}]}], "historyId": "125"}),
        ]
        before_page = Mock()
        p1, p2 = list(self.gmail.history_pages("121", before_page=before_page))
        self.assertEqual((p1.message_ids, p2.message_ids, p2.history_id), (("new1",), ("new2",), "125"))
        for call in self.session.get.call_args_list:
            self.assertEqual(call.kwargs["params"]["startHistoryId"], "121")
            self.assertEqual(call.kwargs["params"]["historyTypes"], ["messageAdded"])
            self.assertNotIn("labelIds", call.kwargs["params"])
        self.assertEqual(self.session.get.call_args.kwargs["params"]["pageToken"], "next")
        self.assertEqual(before_page.call_count, 2)

    def test_history_404_has_a_distinct_reason(self):
        self.session.get.return_value = response({"error": "fixture details"}, 404)
        with self.assertRaises(GmailHistoryExpired):
            list(self.gmail.history_pages("121"))

    def test_exhaustive_fallback_uses_absolute_cutoff_and_paginates_past_cli_cap(self):
        self.gmail = GmailClient(self.session, self.settings.model_copy(update={"max_messages": 1}))
        self.session.get.side_effect = [
            response({"messages": [{"id": "id1"}], "nextPageToken": "page2"}),
            response({"messages": [{"id": "id2"}]}),
        ]
        self.assertEqual(list(self.gmail.message_ids(after=1780000123, exhaustive=True)), ["id1", "id2"])
        for call in self.session.get.call_args_list:
            self.assertEqual(call.kwargs["params"]["q"], "after:1780000123")

    def test_metadata_projects_system_labels(self):
        self.session.get.return_value = response({"labelIds": ["SENT", "Label_123"]})
        self.assertEqual(self.gmail.metadata("id1").labels, {"SENT", "Label_123"})
        self.assertIn("labelIds", self.session.get.call_args.kwargs["params"]["fields"])

    def test_rejected_oauth_refresh_is_sanitized(self):
        self.session.get.side_effect = RefreshError("invalid_grant synthetic credential details")
        with self.assertRaisesRegex(GmailReauthRequired, r"^Gmail OAuth refresh was rejected\."):
            self.gmail.profile_history_id()
        self.session.get.side_effect = RefreshError("temporary fixture failure", retryable=True)
        with self.assertRaisesRegex(GmailError, r"^Temporary Gmail OAuth refresh failure\.$"):
            self.gmail.profile_history_id()
