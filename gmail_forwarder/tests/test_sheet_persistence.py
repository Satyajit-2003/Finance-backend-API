import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from sheet_manager import SheetManager

DATE = datetime(2026, 12, 17, 13, 47, tzinfo=timezone.utc)
KEY = "0" * 64
ITEM = {"Merchant": '=HYPERLINK("https://example.test")', "Amount": 26.61, "Account": "CARD - 9255"}


class SheetPersistenceTests(unittest.TestCase):
    def setUp(self):
        with patch.object(SheetManager, "_initialize_services"):
            self.manager = SheetManager()
        self.manager.shared_workbook_id = "fixture-workbook"
        self.manager.service = Mock()
        self.manager.get_or_create_monthly_sheet = Mock()
        self.manager._get_sheet_id_by_name = Mock(return_value=73)
        self.sheet_api = self.manager.service.spreadsheets.return_value

    def test_gmail_row_uses_literal_text_and_atomic_dedup_marker(self):
        self.assertTrue(self.manager.insert_gmail_transaction(ITEM, DATE, KEY))
        append, add_marker = self.sheet_api.batchUpdate.call_args.kwargs["body"]["requests"]
        values = append["appendCells"]["rows"][0]["values"]
        self.assertEqual(values[0]["userEnteredValue"], {"stringValue": "2026-12-17:13:47"})
        self.assertEqual(values[1]["userEnteredValue"], {"stringValue": ITEM["Merchant"]})
        self.assertEqual(values[2]["userEnteredValue"], {"numberValue": 26.61})
        self.assertEqual(values[4]["userEnteredValue"], {"stringValue": "CARD - 9255"})
        self.assertIn("formulaValue", values[6]["userEnteredValue"])
        self.assertEqual(add_marker["addNamedRange"]["namedRange"]["namedRangeId"], f"gmail_{KEY}")

    def test_uncertain_response_is_reconciled_by_its_exact_marker(self):
        self.sheet_api.batchUpdate.return_value.execute.side_effect = OSError("connection interrupted")
        marker = {"namedRangeId": f"gmail_{KEY}", "name": f"gmail_{KEY}"}
        self.sheet_api.get.return_value.execute.return_value = {"namedRanges": [marker]}
        self.assertFalse(self.manager.insert_gmail_transaction(ITEM, DATE, KEY))

        self.sheet_api.get.return_value.execute.return_value = {}
        with self.assertRaises(OSError):
            self.manager.insert_gmail_transaction(ITEM, DATE, KEY)

    def test_gmail_writer_delegates_append_and_dedup_marker_as_one_batch(self):
        write_batch = Mock()
        self.assertTrue(self.manager.insert_gmail_transaction(ITEM, DATE, KEY, write_batch=write_batch))
        write_batch.assert_called_once()
        append, add_marker = write_batch.call_args.args[0]
        self.assertEqual(append["appendCells"]["sheetId"], 73)
        self.assertEqual(add_marker["addNamedRange"]["namedRange"]["namedRangeId"], f"gmail_{KEY}")
        self.sheet_api.batchUpdate.assert_not_called()

    def test_transaction_writes_cannot_edit_the_sync_tab(self):
        self.assertFalse(self.manager.update_transaction_fields("Gmail Sync", 2, {"Date": "fixture"}))
        self.assertFalse(self.manager.delete_transaction_row("Gmail Sync", 2))
        self.manager.service.spreadsheets.assert_not_called()

    def test_existing_insert_contract_returns_the_actual_row(self):
        self.sheet_api.values.return_value.append.return_value.execute.return_value = {
            "updates": {"updatedRange": "'December-2026'!A42:H42"},
        }
        self.assertEqual(self.manager.insert_transaction_data(ITEM, DATE, from_sms=False), (True, 42))
        params = self.sheet_api.values.return_value.append.call_args.kwargs
        self.assertEqual(params["insertDataOption"], "INSERT_ROWS")
        self.assertEqual(params["body"]["values"][0][1], ITEM["Merchant"])
