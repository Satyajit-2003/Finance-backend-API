import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from dotenv import dotenv_values

from gmail_forwarder.config.settings import ConfigError, PACKAGE_DIR, READONLY_SCOPE, TOKEN_URI, RuleSettings
from gmail_forwarder.config.settings import load_oauth, load_settings, read_environment
from gmail_forwarder.gmail.client import oauth_credentials
from gmail_forwarder.oauth_setup import main as authorize
from gmail_forwarder.parser.extractors import TransactionExtractor

EXAMPLE_CONFIG = PACKAGE_DIR / "config.example.json"
TOKEN = {
    "client_id": "fixture-client",
    "client_secret": "fixture-client-secret",
    "refresh_token": "fixture-refresh-token",
}
TEST_ENV = {
    "GMAIL_FORWARDER_CONFIG": str(EXAMPLE_CONFIG),
    "GMAIL_ACCOUNT": "test-mailbox@gmail.com",
    "GMAIL_CLIENT_ID": TOKEN["client_id"],
    "GMAIL_CLIENT_SECRET": TOKEN["client_secret"],
    "GMAIL_REFRESH_TOKEN": TOKEN["refresh_token"],
}
TEST_RULE = RuleSettings(
    name="Synthetic template override",
    sender="alerts@example-bank.example",
    pattern=(
        r"^Example Bank alert: (?P<currency>INR|₹) (?P<amount>[0-9][0-9,]*(?:\.[0-9]{1,2})?) "
        r"(?P<direction>debited|credited) (?:at|from) (?P<merchant>[^\r\n]{1,80}?) on "
        r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})\.[ \t]*$"
    ),
    date_format="%Y-%m-%d",
    direction_map={"debited": "debit", "credited": "credit"},
    merchant_aliases={"COFFEE SHOP": "Coffee Shop", "EXAMPLE BOOKS": "Example Books"},
)


class ConfigTests(unittest.TestCase):
    def test_example_configs_are_valid(self):
        for path in (EXAMPLE_CONFIG, PACKAGE_DIR / "config.example.yaml"):
            settings = load_settings({**TEST_ENV, "GMAIL_FORWARDER_CONFIG": str(path)})
            self.assertEqual(settings.gmail.account, TEST_ENV["GMAIL_ACCOUNT"])
            self.assertIsNone(settings.sync.fallback_scan_hours)
            TransactionExtractor(settings.parser)

    def test_token_is_loaded_in_memory_and_only_readonly_is_requested(self):
        with patch.object(Path, "open", side_effect=AssertionError("Unexpected credential file read")):
            settings = load_oauth(TEST_ENV)
        credentials = oauth_credentials(settings)
        self.assertEqual(credentials.refresh_token, TOKEN["refresh_token"])
        self.assertEqual(credentials.token_uri, TOKEN_URI)
        self.assertEqual(credentials.scopes, [READONLY_SCOPE])
        self.assertIsNone(credentials.token)

    def test_root_dotenv_and_process_override(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("GMAIL_ACCOUNT=fixture@gmail.com\nGMAIL_REFRESH_TOKEN=fixture-local-token\n")
            with (
                patch("gmail_forwarder.config.settings.ENV_FILE", env_file),
                patch.dict(os.environ, {"GMAIL_REFRESH_TOKEN": "fixture-environment-token"}, clear=True),
            ):
                env = read_environment()
            self.assertEqual(env["GMAIL_ACCOUNT"], "fixture@gmail.com")
            self.assertEqual(env["GMAIL_REFRESH_TOKEN"], "fixture-environment-token")

    def test_invalid_oauth_does_not_echo_secret_values(self):
        with self.assertRaises(ConfigError) as error:
            load_oauth({**TEST_ENV, "GMAIL_CLIENT_SECRET": "private-fixture\ntext"})
        self.assertNotIn("private-fixture", str(error.exception))

    def test_invalid_rules_are_rejected_and_old_rule_files_remain_usable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            env = {**TEST_ENV, "GMAIL_FORWARDER_CONFIG": str(path)}
            document = json.loads(EXAMPLE_CONFIG.read_text())
            document.update({"webhook": {}, "state": {}, "sync": {
                "mailbox_collection": "legacy", "bootstrap_fallback_scan": True,
            }})
            path.write_text(json.dumps(document))
            self.assertEqual(load_settings(env).gmail.account, env["GMAIL_ACCOUNT"])
            document["filter"]["allowed_senders"] = ["not an address"]
            path.write_text(json.dumps(document))
            with self.assertRaises(ConfigError):
                load_settings(env)

    def test_oauth_helper_updates_dotenv_after_mailbox_check(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("API_KEY=fixture-api-key\n")
            with (
                patch("sys.argv", ["oauth_setup"]),
                patch("gmail_forwarder.oauth_setup.ENV_FILE", env_file),
                patch("gmail_forwarder.oauth_setup.read_environment", return_value=TEST_ENV),
                patch("gmail_forwarder.oauth_setup.InstalledAppFlow.from_client_config") as flow,
                patch("gmail_forwarder.oauth_setup.AuthorizedSession"),
                patch("gmail_forwarder.oauth_setup.GmailClient") as gmail,
                patch("builtins.print"),
            ):
                flow.return_value.run_local_server.return_value = Mock(
                    **TOKEN, granted_scopes=[READONLY_SCOPE], token="fixture-access-token",
                )
                self.assertEqual(authorize(), 0)
                gmail.return_value.verify_account.assert_called_once()
                self.assertEqual(flow.call_args.args[0]["installed"]["token_uri"], TOKEN_URI)
                self.assertEqual(flow.call_args.args[1], [READONLY_SCOPE])
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
            env = dotenv_values(env_file, interpolate=False)
            self.assertEqual(env["API_KEY"], "fixture-api-key")
            self.assertEqual(env["GMAIL_REFRESH_TOKEN"], TOKEN["refresh_token"])
            self.assertNotIn("fixture-access-token", env_file.read_text())
