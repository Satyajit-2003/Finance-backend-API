import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock
from unittest.mock import Mock
from uuid import uuid4

from googleapiclient.errors import HttpError
from httplib2 import Response

from gmail_forwarder.pipeline.poll_state import LeaseLost, PollState, StateError

NOW = datetime(2026, 12, 17, 11, 32, tzinfo=timezone.utc)


class SheetsFixture:
    """Apply Sheets batch requests in order and commit only if every request is valid."""

    def __init__(self):
        self.lock = Lock()
        self.sheets = {}
        self.ranges = {}
        self.appended = []

    def get(self, *, spreadsheetId, fields):
        with self.lock:
            return Mock(execute=Mock(return_value={
                "sheets": [{"properties": item["properties"]} for item in self.sheets.values()],
            }))

    def values(self):
        def get(*, spreadsheetId, range, valueRenderOption):
            title = range.removesuffix("!A1:A5").strip("'")
            with self.lock:
                sheet = next(item for item in self.sheets.values() if item["properties"]["title"] == title)
                return Mock(execute=Mock(return_value={"values": deepcopy(sheet["cells"])}))

        return Mock(get=get)

    def batchUpdate(self, *, spreadsheetId, body):
        return Mock(execute=Mock(side_effect=lambda: self._apply(body["requests"])))

    def _apply(self, requests):
        with self.lock:
            sheets, ranges, appended = deepcopy((self.sheets, self.ranges, self.appended))
            for request in requests:
                command, payload = next(iter(request.items()))
                if command == "addSheet":
                    properties = payload["properties"]
                    if any(item["properties"]["title"] == properties["title"] for item in sheets.values()):
                        self._reject()
                    sheets[properties["sheetId"]] = {"properties": properties, "cells": []}
                elif command == "updateCells":
                    sheet = sheets[payload["start"]["sheetId"]]
                    sheet["cells"] = [[cell["userEnteredValue"]["stringValue"] for cell in row["values"]]
                                      for row in payload["rows"]]
                elif command == "addNamedRange":
                    marker = payload["namedRange"]
                    if marker["namedRangeId"] in ranges:
                        self._reject()
                    ranges[marker["namedRangeId"]] = marker
                elif command == "updateNamedRange":
                    marker = payload["namedRange"]
                    if marker["namedRangeId"] not in ranges:
                        self._reject()
                    ranges[marker["namedRangeId"]]["range"] = marker["range"]
                elif command == "deleteNamedRange":
                    del ranges[payload["namedRangeId"]]
                elif command == "appendCells":
                    appended.append(payload)
                else:
                    raise AssertionError(f"Unsupported request {command}")
            self.sheets, self.ranges, self.appended = sheets, ranges, appended

    @staticmethod
    def _reject():
        raise HttpError(Response({"status": 400}), b'{"error":{"message":"Fixture rejected batch"}}')


class SheetsStateTests(unittest.TestCase):
    def setUp(self):
        self.sheets = SheetsFixture()
        self.now = NOW
        self.state = self.worker()
        self.overlap = self.worker()

    def worker(self, clock=None, mailbox="mailbox"):
        return PollState(self.sheets, "workbook", mailbox, 300, now=clock or (lambda: self.now))

    def test_overlapping_workers_acquire_from_the_same_snapshot(self):
        barrier = Barrier(2, timeout=5)

        def acquire(state, owner):
            read = state._read

            def read_first_snapshot():
                snapshot = read()
                state._read = read
                barrier.wait()
                return snapshot

            state._read = read_first_snapshot
            return state.acquire(owner, "credential")

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(acquire, state, owner) for state, owner in [
                (self.state, "first"), (self.overlap, "second"),
            ]]
            results = [task.result(timeout=10) for task in tasks]
        self.assertEqual(sum(lease is not None for lease in results), 1)
        self.assertEqual(len(self.sheets.ranges), 1)
        sheet = next(iter(self.sheets.sheets.values()))
        self.assertEqual(sheet["properties"]["gridProperties"], {"rowCount": 5, "columnCount": 1})
        self.assertEqual(len(sheet["cells"]), 5)

    def test_expiry_takeover_fences_stale_write_and_checkpoint(self):
        stale = self.worker(clock=lambda: NOW)
        self.assertIsNotNone(stale.acquire("old", "credential"))
        self.assertIsNone(self.overlap.acquire("new", "credential"))
        self.now += timedelta(seconds=301)
        self.assertIsNotNone(self.overlap.acquire("new", "credential"))
        with self.assertRaises(LeaseLost):
            stale.write("old", [{"appendCells": {"sheetId": 100}}])
        self.assertEqual(self.sheets.appended, [])
        stale.finish("old", history_id="999", started_at=NOW)
        self.assertIsNone(self.overlap._read().history_id)

        self.overlap.finish("new", history_id="9876543210123456789", started_at=self.now)
        lease = self.state.acquire("observer", "credential")
        self.assertEqual((lease.history_id, lease.last_success_at), ("9876543210123456789", self.now))

    def test_renewal_extends_active_lease_only_when_needed(self):
        self.state.acquire("owner", "credential")
        initial = self.overlap._read()
        self.now += timedelta(seconds=140)
        self.state.renew("owner")
        self.assertEqual(initial, self.overlap._read())
        self.now += timedelta(seconds=20)
        self.state.renew("owner")
        renewed = self.overlap._read()
        self.assertNotEqual(initial.marker_id, renewed.marker_id)
        self.assertGreater(renewed.expires_at, initial.expires_at)
        self.assertEqual(len(self.sheets.ranges), 1)

    def test_retry_uses_the_existing_dedup_marker_and_appends_only_once(self):
        self.state.acquire("owner", "credential")
        dedup = {
            "name": f"gmail_{'1' * 64}",
            "namedRangeId": f"gmail_{'1' * 64}",
        }
        requests = [{"appendCells": {"sheetId": 100}}, {"addNamedRange": {"namedRange": dedup}}]
        self.state.write("owner", requests)
        with self.assertRaises(HttpError):
            self.state.write("owner", requests)
        self.assertEqual(len(self.sheets.appended), 1)

    def test_reauth_blocks_rejected_credential_and_new_credentials_resume(self):
        self.state.acquire("initial", "credential")
        self.state.finish("initial", history_id="100", started_at=NOW)
        self.state.acquire("next", "credential")
        self.state.finish("next", reauth_digest="credential")
        self.assertIsNone(self.overlap.acquire("paused", "credential"))
        lease = self.overlap.acquire("reauthorized", "replacement")
        self.assertEqual((lease.history_id, lease.last_success_at), ("100", NOW))
        self.overlap.finish("reauthorized", history_id="101", started_at=NOW)
        self.assertIsNone(self.state.acquire("old-deployment", "credential"))

    def test_rejects_a_tab_for_another_mailbox(self):
        self.state.acquire("owner", "credential")
        with self.assertRaises(StateError):
            self.worker(mailbox=uuid4().hex).acquire("different", "credential")
