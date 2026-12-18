"""Store the Gmail checkpoint and lease in five cells of the transaction workbook."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from googleapiclient.discovery import Resource
from googleapiclient.errors import HttpError

from config import SheetConfig


class LeaseLost(RuntimeError):
    """The current worker's lease expired or was taken over."""


class StateError(RuntimeError):
    """The Gmail Sync tab is missing or has invalid state."""


@dataclass(frozen=True)
class Lease:
    history_id: str | None
    last_success_at: datetime | None
    started_at: datetime


@dataclass(frozen=True)
class _Snapshot:
    marker_id: str
    history_id: str | None = None
    last_success_at: datetime | None = None
    owner: str | None = None
    expires_at: datetime | None = None
    reauth_digest: str | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: str) -> datetime | None:
    if not value:
        return None
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError
    return timestamp


class PollState:
    """Use a rotating Sheets named range to compare and replace the current lease."""

    tab_title = SheetConfig.GMAIL_SYNC_TAB_NAME

    def __init__(
        self, sheets: Resource, workbook: str, mailbox_id: str, lease_seconds: int,
        *, now: Callable[[], datetime] = _utc_now,
    ):
        self.sheets = sheets
        self.workbook = workbook
        self.marker_prefix = f"gmail_sync_{mailbox_id}_"
        self.lease_time = timedelta(seconds=lease_seconds)
        self.now = now
        self._held: _Snapshot | None = None
        self._sheet_id: int | None = None

    def _write(self, requests: list[dict]) -> None:
        self.sheets.batchUpdate(spreadsheetId=self.workbook, body={"requests": requests}).execute()

    def _find_tab(self) -> int | None:
        result = self.sheets.get(spreadsheetId=self.workbook, fields="sheets(properties(title,sheetId))").execute()
        return next((
            item["properties"]["sheetId"] for item in result.get("sheets", [])
            if item["properties"]["title"] == self.tab_title
        ), None)

    def _ensure_tab(self) -> int:
        if self._sheet_id is not None:
            return self._sheet_id
        sheet_id = self._find_tab()
        if sheet_id is None:
            sheet_id = (uuid4().int % (2**31 - 1)) + 1
            initial = _Snapshot(self._new_marker())
            try:
                self._write([
                    {"addSheet": {"properties": {
                        "sheetId": sheet_id, "title": self.tab_title, "hidden": True,
                        "gridProperties": {"rowCount": 5, "columnCount": 1},
                    }}},
                    self._add_marker(sheet_id, initial.marker_id),
                    self._store(sheet_id, initial),
                ])
            except HttpError as error:
                if error.resp.status != 400:
                    raise
                # Another deploy may have created the fixed-title tab.
                sheet_id = self._find_tab()
                if sheet_id is None:
                    raise
        self._sheet_id = sheet_id
        return sheet_id

    def _new_marker(self) -> str:
        return f"{self.marker_prefix}{uuid4().hex}"

    @staticmethod
    def _marker(sheet_id: int, marker_id: str) -> dict:
        return {
            "namedRangeId": marker_id,
            "range": {
                "sheetId": sheet_id, "startRowIndex": 2, "endRowIndex": 3,
                "startColumnIndex": 0, "endColumnIndex": 1,
            },
        }

    def _add_marker(self, sheet_id: int, marker_id: str) -> dict:
        return {"addNamedRange": {"namedRange": {**self._marker(sheet_id, marker_id), "name": marker_id}}}

    def _guard(self, sheet_id: int, marker_id: str) -> dict:
        # Updating the same range verifies that this generation still exists in the batch.
        return {"updateNamedRange": {"namedRange": self._marker(sheet_id, marker_id), "fields": "range"}}

    @staticmethod
    def _store(sheet_id: int, state: _Snapshot) -> dict:
        values = (
            state.history_id or "",
            state.last_success_at.isoformat() if state.last_success_at else "",
            f"{state.owner or ''}:{state.marker_id}",
            state.expires_at.isoformat() if state.expires_at else "",
            state.reauth_digest or "",
        )
        return {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
            "rows": [{"values": [{"userEnteredValue": {"stringValue": value}}]} for value in values],
            "fields": "userEnteredValue",
        }}

    def _read(self) -> _Snapshot:
        self._ensure_tab()
        result = self.sheets.values().get(
            spreadsheetId=self.workbook, range=f"'{self.tab_title}'!A1:A5", valueRenderOption="UNFORMATTED_VALUE",
        ).execute()
        rows = result.get("values", [])
        values = [row[0] if row else "" for row in rows]
        values.extend([""] * (5 - len(values)))
        try:
            history_id, last_success, lease, expires, reauth = values
            if any(not isinstance(value, str) for value in values):
                raise ValueError
            owner, marker_id = lease.split(":", 1)
            if not re.fullmatch(re.escape(self.marker_prefix) + r"[a-f0-9]{32}", marker_id):
                raise ValueError
            if bool(owner) != bool(expires) or (history_id and not re.fullmatch(r"[0-9]{1,20}", history_id)):
                raise ValueError
            return _Snapshot(
                marker_id, history_id or None, _timestamp(last_success), owner or None,
                _timestamp(expires), reauth or None,
            )
        except ValueError:
            raise StateError("Gmail Sync cells are invalid or belong to a different mailbox.") from None

    def _replace(self, current: _Snapshot, updated: _Snapshot) -> bool:
        sheet_id = self._ensure_tab()
        try:
            self._write([
                self._guard(sheet_id, current.marker_id),
                {"deleteNamedRange": {"namedRangeId": current.marker_id}},
                self._add_marker(sheet_id, updated.marker_id),
                self._store(sheet_id, updated),
            ])
        except HttpError as error:
            if error.resp.status == 400 and self._read().marker_id != current.marker_id:
                return False
            raise
        return True

    def acquire(self, owner: str, credential_digest: str) -> Lease | None:
        current = self._read()
        now = self.now()
        if (current.expires_at and current.expires_at > now) or current.reauth_digest == credential_digest:
            return None
        updated = replace(current, marker_id=self._new_marker(), owner=owner, expires_at=now + self.lease_time)
        if not self._replace(current, updated):
            return None
        self._held = updated
        return Lease(current.history_id, current.last_success_at, now)

    def _owned(self, owner: str, now: datetime) -> _Snapshot:
        current = self._held
        if current is None or current.owner != owner or current.expires_at is None or current.expires_at <= now:
            raise LeaseLost
        return current

    def renew(self, owner: str) -> None:
        now = self.now()
        current = self._owned(owner, now)
        if current.expires_at - now > self.lease_time / 2:
            return
        updated = replace(current, marker_id=self._new_marker(), expires_at=now + self.lease_time)
        if not self._replace(current, updated):
            self._held = None
            raise LeaseLost
        self._held = updated

    def write(self, owner: str, requests: list[dict]) -> None:
        """Append using the same atomic batch as the lease guard and existing duplicate marker."""
        self.renew(owner)
        current = self._owned(owner, self.now())
        try:
            self._write([self._guard(self._ensure_tab(), current.marker_id), *requests])
        except HttpError as error:
            if error.resp.status == 400 and self._read().marker_id != current.marker_id:
                self._held = None
                raise LeaseLost from None
            raise

    def finish(
        self, owner: str, *, history_id: str | None = None, started_at: datetime | None = None,
        reauth_digest: str | None = None,
    ) -> None:
        try:
            current = self._owned(owner, self.now())
        except LeaseLost:
            return
        updated = replace(
            current, marker_id=self._new_marker(), owner=None, expires_at=None,
            history_id=history_id or current.history_id, last_success_at=started_at or current.last_success_at,
            reauth_digest=reauth_digest or current.reauth_digest,
        )
        try:
            self._replace(current, updated)
        finally:
            self._held = None
