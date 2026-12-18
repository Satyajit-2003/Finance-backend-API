"""Authorize Gmail using the configured desktop OAuth client and update .env."""

import argparse
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import set_key
from google.auth.transport.requests import AuthorizedSession
from google_auth_oauthlib.flow import InstalledAppFlow

from .config.settings import ENV_FILE, GmailSettings, OAuthSettings, READONLY_SCOPE, TOKEN_URI, read_environment
from .gmail.client import GmailClient


def _save_env_values(path: Path, values: dict[str, str]) -> None:
    """Replace the local dotenv file atomically with owner-only permissions."""
    with NamedTemporaryFile(dir=path.parent, prefix=".env.", delete=False) as output:
        staged_path = Path(output.name)
    try:
        if path.is_file():
            staged_path.write_bytes(path.read_bytes())
        for name, value in values.items():
            set_key(staged_path, name, value)
        staged_path.chmod(0o600)
        os.replace(staged_path, path)
    finally:
        staged_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        env = read_environment()
        gmail = GmailSettings(account=env.get("GMAIL_ACCOUNT", ""))
        client_id = env["GMAIL_CLIENT_ID"]
        client_secret = env["GMAIL_CLIENT_SECRET"]
        if not client_id or not client_secret:
            raise ValueError
        client = {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_uri": TOKEN_URI,
        }
        flow = InstalledAppFlow.from_client_config(
            {"installed": client}, [READONLY_SCOPE], autogenerate_code_verifier=True
        )
        credentials = flow.run_local_server(
            host="127.0.0.1",
            port=0,
            authorization_prompt_message=None,
            timeout_seconds=180,
            prompt="consent",
            login_hint=gmail.account,
        )
        granted = credentials.granted_scopes
        if granted is not None and set(granted) != {READONLY_SCOPE}:
            raise ValueError
        oauth = OAuthSettings(
            client_id=credentials.client_id,
            client_secret=credentials.client_secret,
            refresh_token=credentials.refresh_token,
        )
        with AuthorizedSession(credentials, refresh_timeout=15) as session:
            session.trust_env = False
            GmailClient(session, gmail).verify_account()
        _save_env_values(ENV_FILE, {
            "GMAIL_ACCOUNT": gmail.account,
            "GMAIL_CLIENT_ID": oauth.client_id.get_secret_value(),
            "GMAIL_CLIENT_SECRET": oauth.client_secret.get_secret_value(),
            "GMAIL_REFRESH_TOKEN": oauth.refresh_token.get_secret_value(),
        })
    except Exception:
        print("Authorization failed. Check GMAIL_ACCOUNT, GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET and consent.", file=sys.stderr)
        return 1
    print("Saved Gmail refresh credentials in .env with owner-only file permissions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
