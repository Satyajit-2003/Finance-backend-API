"""Read-only, projected Gmail requests and bounded plain-text MIME extraction."""

import base64
import binascii
import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.errors import MessageError
from email.message import Message
from typing import Any

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from requests import RequestException

from ..config.settings import GmailSettings, OAuthSettings, READONLY_SCOPE, TOKEN_URI, is_address
from .html_text import html_to_text

GMAIL_ME = "https://gmail.googleapis.com/gmail/v1/users/me"
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
HISTORY_ID = re.compile(r"[0-9]{1,20}")
MIME_DEPTH = 5


class GmailError(RuntimeError):
    """A Gmail failure with no email data in the error message."""


class GmailResponseLimit(GmailError):
    """The response exceeds the amount this stage may read."""


class GmailHistoryExpired(GmailError):
    """Gmail no longer accepts the stored mailbox history cursor."""


class GmailReauthRequired(GmailError):
    """Gmail rejected the configured OAuth refresh credentials."""


@dataclass(frozen=True, repr=False)
class Metadata:
    """The email fields required by the prefilter and extractor."""

    sender: str
    subject: str
    snippet: str | None
    size: int | None = None
    labels: frozenset[str] = frozenset()


@dataclass(frozen=True)
class HistoryPage:
    message_ids: tuple[str, ...]
    history_id: str


@dataclass(frozen=True, repr=False)
class PlainMessage:
    text: str
    received_at: datetime | None
    is_snippet: bool = False


def _received_at(data: Mapping[str, Any]) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(data["internalDate"]) / 1000, tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _history_id(value: Any) -> str:
    if not isinstance(value, str) or not HISTORY_ID.fullmatch(value):
        raise GmailError("Gmail returned an invalid history cursor.")
    return value


def _message_id(value: Any) -> str:
    if not isinstance(value, str) or not MESSAGE_ID.fullmatch(value):
        raise GmailError("Gmail returned an invalid message reference.")
    return value


def oauth_credentials(settings: OAuthSettings) -> Credentials:
    return Credentials(
        token=None,
        token_uri=TOKEN_URI,
        scopes=[READONLY_SCOPE],
        client_id=settings.client_id.get_secret_value(),
        client_secret=settings.client_secret.get_secret_value(),
        refresh_token=settings.refresh_token.get_secret_value(),
    )


def _headers(part: Mapping[str, Any], name: str) -> list[str]:
    return [
        header["value"]
        for header in part.get("headers", [])
        if header["name"].casefold() == name
    ]


def _sender(part: Mapping[str, Any]) -> str:
    values = _headers(part, "from")
    if len(values) != 1 or len(values[0]) > 1024:
        return ""
    try:
        origin = policy.default.header_factory("From", values[0])
        if origin.defects or len(origin.addresses) != 1:
            return ""
        address = origin.addresses[0].addr_spec.casefold()
        return address if is_address(address) else ""
    except (ValueError, MessageError, IndexError):
        return ""


def _part_fields() -> str:
    node = "mimeType,filename,headers(name,value),body(size,attachmentId,data)"
    fields = node
    for _ in range(MIME_DEPTH):
        fields = f"{node},parts({fields})"
    return f"payload({fields})"


def _inline_text(part: Mapping[str, Any], limit: int, preferred_mime: str, depth: int = 0) -> str | None:
    headers = Message(policy=policy.default)
    for name in ("content-disposition", "content-type"):
        values = _headers(part, name)
        if len(values) > 1:
            return None
        if values:
            headers[name] = values[0]
    if part.get("filename") or headers.get_filename() is not None:
        return None
    if headers.get_content_disposition() not in (None, "inline"):
        return None

    mime_type = part.get("mimeType", "").casefold()
    if "content-type" in headers and headers.get_content_type() != mime_type:
        return None
    if mime_type.startswith("multipart/") and depth < MIME_DEPTH:
        children = part.get("parts", [])
        if mime_type == "multipart/related":
            children = children[:1]
        for child in children:
            text = _inline_text(child, limit, preferred_mime, depth + 1)
            if text is not None:
                return text
        return None
    if mime_type != preferred_mime:
        return None

    body = part.get("body", {})
    data = body.get("data", "")
    if body.get("attachmentId") or body.get("size", 0) > limit or len(data) > 4 * ((limit + 2) // 3):
        return None
    try:
        padding = "=" * (-len(data) % 4)
        decoded = base64.b64decode(data + padding, altchars=b"-_", validate=True)
        if len(decoded) > limit:
            return None
        text = decoded.decode(headers.get_content_charset() or "utf-8")
    except (ValueError, binascii.Error, LookupError):
        return None
    if mime_type == "text/html":
        text = html_to_text(text)
    return text.replace("\r\n", "\n").replace("\r", "\n") if text.strip() else None


class GmailClient:
    """Read mailbox data using OAuth and validate that the token opens the configured account."""

    def __init__(self, session: AuthorizedSession, settings: GmailSettings):
        self.session = session
        self.settings = settings

    def _get(self, resource: str, params: Mapping[str, Any], *, limit: int = 65536) -> dict[str, Any] | None:
        try:
            with self.session.get(
                f"{GMAIL_ME}/{resource}",
                params=params,
                timeout=15,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code == 404 and resource.startswith("messages/"):
                    return None
                if response.status_code == 404 and resource == "history":
                    raise GmailHistoryExpired("Gmail mailbox history has expired.")
                if response.status_code == 204 and resource == "messages":
                    return {}
                if response.status_code != 200:
                    raise GmailError(f"Gmail returned HTTP {response.status_code}.")
                content = bytearray()
                for chunk in response.iter_content(chunk_size=16384):
                    if len(content) + len(chunk) > limit:
                        raise GmailResponseLimit("Gmail response exceeded the configured read limit.")
                    content.extend(chunk)
                result = json.loads(content)
        except RefreshError as error:
            if error.retryable and not any(
                isinstance(arg, dict) and arg.get("error") == "invalid_grant" for arg in error.args
            ):
                raise GmailError("Temporary Gmail OAuth refresh failure.") from None
            raise GmailReauthRequired("Gmail OAuth refresh was rejected. Reauthorize the configured mailbox.") from None
        except (GoogleAuthError, RequestException, ValueError, RecursionError):
            raise GmailError("Unable to read Gmail data with the configured OAuth credentials.") from None
        if not isinstance(result, dict):
            raise GmailError("Gmail returned an unexpected response.")
        return result

    def account(self) -> str:
        """Return the address bound to the OAuth credential."""
        result = self._get("profile", {"fields": "emailAddress"})
        address = (result or {}).get("emailAddress", "").casefold()
        if not is_address(address):
            raise GmailError("Gmail did not return an account address.")
        return address

    def verify_account(self) -> None:
        if self.account() != self.settings.account:
            raise GmailError("Gmail OAuth account does not match GMAIL_ACCOUNT.")

    def profile_history_id(self) -> str:
        """Verify the mailbox identity and read its current history cursor."""
        result = self._get("profile", {"fields": "emailAddress,historyId"}) or {}
        if result.get("emailAddress", "").casefold() != self.settings.account:
            raise GmailError("Gmail OAuth account does not match GMAIL_ACCOUNT.")
        return _history_id(result.get("historyId"))

    def _pages(
        self, resource: str, params: dict[str, Any], *, limit: int, before_page: Callable[[], None] | None
    ) -> Iterator[dict[str, Any]]:
        seen_tokens = set()
        while True:
            if before_page:
                before_page()
            page = self._get(resource, dict(params), limit=limit) or {}
            yield page
            token = page.get("nextPageToken")
            if not token:
                return
            if token in seen_tokens:
                raise GmailError("Gmail repeated a page token.")
            seen_tokens.add(token)
            params["pageToken"] = token

    def history_pages(
        self, start_history_id: str, *, before_page: Callable[[], None] | None = None
    ) -> Iterator[HistoryPage]:
        """Yield newly added Gmail IDs and the server cursor for each history page."""
        params = {
            "startHistoryId": _history_id(start_history_id),
            "historyTypes": ["messageAdded"],
            "maxResults": 100,
            "fields": "nextPageToken,historyId,history(messagesAdded(message(id)))",
        }
        for page in self._pages("history", params, limit=1024 * 1024, before_page=before_page):
            ids = tuple(
                _message_id(added["message"]["id"])
                for record in page.get("history", [])
                for added in record.get("messagesAdded", [])
            )
            yield HistoryPage(ids, _history_id(page.get("historyId")))

    def message_ids(
        self, *, after: int | None = None, exhaustive: bool = False, before_page: Callable[[], None] | None = None
    ) -> Iterator[str]:
        """List IDs in a window. An exhaustive recovery cannot truncate at the CLI cap."""
        cutoff = int(time.time()) - self.settings.lookback_hours * 3600 if after is None else after
        query = f"after:{cutoff}"
        if self.settings.query.strip():
            query += f" ({self.settings.query})"
        params: dict[str, Any] = {
            "q": query,
            "labelIds": self.settings.label_ids,
            "fields": "messages(id),nextPageToken",
        }
        remaining = None if exhaustive else self.settings.max_messages
        params["maxResults"] = 100 if remaining is None else min(100, remaining)
        for page in self._pages("messages", params, limit=65536, before_page=before_page):
            messages = page.get("messages", [])
            for message in messages[:remaining]:
                if remaining is not None:
                    remaining -= 1
                yield _message_id(message.get("id"))
            if remaining is not None:
                if remaining == 0 and page.get("nextPageToken"):
                    raise GmailError("Scan reached the Gmail message limit. Narrow the query or raise max_messages.")
                params["maxResults"] = min(100, remaining)

    def metadata(self, message_id: str) -> Metadata | None:
        """Read only the sender, subject, and small screening fields."""
        data = self._message(
            message_id,
            format="metadata",
            metadataHeaders=["From", "Subject"],
            fields="snippet,sizeEstimate,labelIds,payload(headers(name,value))",
        )
        if data is None:
            return None
        part = data.get("payload", {})
        subject = _headers(part, "subject")
        snippet = data.get("snippet")
        return Metadata(
            sender=_sender(part),
            subject=subject[0][:2048] if len(subject) == 1 else "",
            snippet=snippet[:2048] if snippet else None,
            size=data.get("sizeEstimate"),
            labels=frozenset(data.get("labelIds", [])),
        )

    def snippet(self, message_id: str) -> str:
        """Request only the snippet when the metadata response omitted it."""
        data = self._message(message_id, format="full", fields="snippet")
        return (data or {}).get("snippet", "")[:2048]

    def snippet_message(self, message_id: str) -> PlainMessage | None:
        """Read a bounded Gmail snippet with the server's receipt timestamp."""
        data = self._message(message_id, format="full", fields="snippet,internalDate")
        if data is None or not data.get("snippet"):
            return None
        return PlainMessage(data["snippet"][:2048], _received_at(data), is_snippet=True)

    def plain_text(self, message_id: str, metadata: Metadata) -> PlainMessage | None:
        """Read bounded inline text after prefiltering, including HTML converted locally."""
        if metadata.size is not None and metadata.size > self.settings.max_message_bytes:
            return None
        try:
            data = self._message(
                message_id,
                format="full",
                fields=f"internalDate,{_part_fields()}",
                limit=2 * self.settings.max_message_bytes,
            )
            if data is None:
                return None
            payload = data.get("payload", {})
            limit = self.settings.max_plain_text_bytes
            text = _inline_text(payload, limit, "text/plain") or _inline_text(payload, limit, "text/html")
        except (ValueError, MessageError, IndexError, GmailResponseLimit):
            return None
        if text is None:
            return None
        return PlainMessage(text, _received_at(data))

    def _message(self, message_id: str, **params: Any) -> dict[str, Any] | None:
        if not MESSAGE_ID.fullmatch(message_id):
            raise GmailError("Invalid Gmail message reference.")
        limit = params.pop("limit", 65536)
        return self._get(f"messages/{message_id}", params, limit=limit)
