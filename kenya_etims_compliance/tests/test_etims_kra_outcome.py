"""A timeout / 924 on saveTrnsSalesOsdc must never leave a KRA-signed invoice unsigned.

Nuruwatt ACC-SINV-2026-00969: the first POST timed out, KRA recorded it anyway, the
retry got 924, and the invoice ended Failed with no signature. The queue now asks KRA
(selectTrnsSalesList) before it fails or resends, and adopts a record that is ours.

The KRA client is always mocked: nothing here talks to KRA. DB writes stay inside the
test transaction (commit/rollback are patched out and rolled back in tearDown).
"""

import json
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from kenya_etims_compliance.custom_methods import notifications as notif
from kenya_etims_compliance.custom_methods import queue_processor as qp
from kenya_etims_compliance.utils.kra_client import KRAClient

INVOICE = "ACC-SINV-2026-00033"  # KRA-signed, non-POS sale on the dev site
PAYLOAD = {
	"invcNo": 906,
	"totAmt": 70.0,
	"salesDt": "20261211",
	"custNm": "Walk-in Customer",
	"rcptTyCd": "S",
}
KRA_ROW = {
	"invcNo": 906,
	"totAmt": 70,
	"salesDt": "20261211",
	"custNm": "Walk-in Customer",
	"rcptTyCd": "S",
	"rcptSign": "SIGNEDBYKRA",
	"sdcDateTime": "20261211151826",
	"curRcptNo": 5,
	"totRcptNo": 5,
	"intrlData": "INTRL",
}
TIMEOUT = {
	"Error": "KRA API timed out after 30 seconds",
	"Retryable": True,
	"OutcomeUnknown": True,
	"BreakerDeferred": True,
}
DUPLICATE = {"Error": "KRA error (924): duplicate invoice number", "Retryable": False}


def kra_list(*rows):
	return {"Success": {"salesList": list(rows)}}


# Captured at import, before any test patches it: the end-to-end test runs the real handler.
_REAL_HANDLE_SUCCESS = qp._handle_success


class OutcomeTestCase(IntegrationTestCase):
	def setUp(self):
		# registered first = runs last: after the patches are stopped, so it is the real rollback
		self.addCleanup(frappe.db.rollback)
		self.client = MagicMock()
		self.client.headers = {"tin": "P000000000X", "bhfId": "00"}
		self.client.check_status.return_value = {"connected": True}
		self.client.search_trns.return_value = kra_list()
		patches = [
			patch.object(qp, "KRAClient", return_value=self.client),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
			patch.object(frappe, "enqueue"),
			patch.object(qp, "_handle_success"),
		]
		self.mocks = [p.start() for p in patches]
		self.success = self.mocks[-1]
		self.addCleanup(lambda: [p.stop() for p in patches])
		# the dev invoice is signed; make it look like the Nuruwatt one
		frappe.db.set_value("Sales Invoice", INVOICE, "custom_receipt_signature", "")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.cache.delete_value("etims_circuit_breaker")
		frappe.cache.delete_value(f"etims_unsigned_alerted:{INVOICE}")

	def queue(self, status="Queued", retry_count=0, payload=None):
		entry = frappe.get_doc(
			{
				"doctype": "eTIMS Invoice Queue",
				"reference_doctype": "Sales Invoice",
				"reference_name": INVOICE,
				"status": status,
				"api_endpoint": "save_sales",
				"payload": json.dumps(payload or PAYLOAD),
				"retry_count": retry_count,
				"max_retries": 3,
				"queued_at": frappe.utils.now_datetime(),
			}
		).insert(ignore_permissions=True)
		return entry.name

	def row(self, name):
		return frappe.get_doc("eTIMS Invoice Queue", name)


class TestTimeoutThenLookup(OutcomeTestCase):
	def test_timeout_with_record_at_kra_is_adopted_and_not_resent(self):
		self.client.save_sales.return_value = TIMEOUT
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue()

		qp.process_queue_entry(name)

		self.assertEqual(self.client.save_sales.call_count, 1)
		row = self.row(name)
		self.assertEqual(row.status, "Sent")
		self.assertIn("not re-sent", row.last_error)
		self.assertEqual(json.loads(row.response_data)["rcptSign"], "SIGNEDBYKRA")
		self.success.assert_called_once()
		sent = self.success.call_args.args[1]["Success"]
		self.assertEqual(sent["sdcDateTime"], "20261211151826")
		self.assertEqual(sent["rcptSign"], "SIGNEDBYKRA")
		# KRA answered, so this was slowness, not an outage
		self.client.trip_breaker.assert_not_called()

	def test_timeout_with_no_record_falls_back_to_retry_and_counts_the_failure(self):
		self.client.save_sales.return_value = TIMEOUT
		name = self.queue()

		qp.process_queue_entry(name)

		row = self.row(name)
		self.assertEqual(row.status, "Failed")
		self.assertEqual(row.retry_count, 1)
		self.assertTrue(row.next_retry_at)
		self.success.assert_not_called()
		self.client.trip_breaker.assert_called_once()

	def test_timeout_with_kra_unreachable_parks_the_row_and_never_resends(self):
		self.client.save_sales.return_value = TIMEOUT
		self.client.search_trns.return_value = {"Error": "KRA API timed out after 30 seconds"}
		name = self.queue()

		qp.process_queue_entry(name)

		row = self.row(name)
		self.assertEqual(row.status, qp.NEEDS_VERIFICATION)
		self.assertFalse(row.next_retry_at)
		self.assertEqual(row.retry_count, 0)
		self.client.trip_breaker.assert_called_once()
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", INVOICE, "custom_etims_queue_status"), qp.NEEDS_VERIFICATION
		)

		# neither the worker nor a manual retry may pick it up again
		qp.process_queue_entry(name)
		self.assertEqual(self.client.save_sales.call_count, 1)
		with self.assertRaises(frappe.ValidationError):
			qp.retry_single_entry(name)

	def test_record_without_signature_is_parked_not_adopted(self):
		self.client.save_sales.return_value = TIMEOUT
		self.client.search_trns.return_value = kra_list({**KRA_ROW, "rcptSign": None})
		name = self.queue()

		qp.process_queue_entry(name)

		self.assertEqual(self.row(name).status, qp.NEEDS_VERIFICATION)
		self.success.assert_not_called()
		self.assertEqual(self.client.save_sales.call_count, 1)

	def test_retry_asks_kra_before_resending(self):
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Failed", retry_count=1)

		qp.process_queue_entry(name)

		self.client.save_sales.assert_not_called()
		self.assertEqual(self.row(name).status, "Sent")
		self.success.assert_called_once()

	def test_retry_with_no_record_resends(self):
		self.client.save_sales.return_value = {"Success": KRA_ROW}
		name = self.queue(status="Failed", retry_count=1)

		qp.process_queue_entry(name)

		self.assertEqual(self.client.save_sales.call_count, 1)
		self.assertEqual(self.row(name).status, "Sent")

	def test_first_send_does_not_pay_for_a_lookup(self):
		self.client.save_sales.return_value = {"Success": KRA_ROW}
		qp.process_queue_entry(self.queue())
		self.client.search_trns.assert_not_called()


class TestDuplicateNumber(OutcomeTestCase):
	def test_924_with_our_record_is_adopted(self):
		self.client.save_sales.return_value = DUPLICATE
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Failed", retry_count=1)
		# the retry-time lookup already finds it; make that one miss to reach the 924 path
		self.client.search_trns.side_effect = [kra_list(), kra_list(KRA_ROW)]

		with patch.object(qp, "_renumber_duplicate_invoice") as renumber:
			qp.process_queue_entry(name)

		renumber.assert_not_called()
		self.assertEqual(self.row(name).status, "Sent")
		self.success.assert_called_once()

	def test_924_with_someone_elses_record_renumbers(self):
		self.client.save_sales.return_value = DUPLICATE
		other = {**KRA_ROW, "totAmt": 999, "custNm": "Someone Else"}
		self.client.search_trns.return_value = kra_list(other)
		name = self.queue()

		with patch.object(qp, "_renumber_duplicate_invoice", return_value=True) as renumber:
			qp.process_queue_entry(name)

		renumber.assert_called_once()
		self.assertEqual(renumber.call_args.args[2], [other])
		self.success.assert_not_called()

	def test_924_when_kra_list_is_unreadable_parks_the_row(self):
		self.client.save_sales.return_value = DUPLICATE
		self.client.search_trns.return_value = {"Error": "down"}
		name = self.queue()

		with patch.object(qp, "_renumber_duplicate_invoice") as renumber:
			qp.process_queue_entry(name)

		renumber.assert_not_called()
		self.assertEqual(self.row(name).status, qp.NEEDS_VERIFICATION)


class TestMatching(IntegrationTestCase):
	def test_same_sale_requires_number_amount_date_and_customer(self):
		self.assertTrue(qp._same_sale(KRA_ROW, PAYLOAD))
		self.assertTrue(qp._same_sale({**KRA_ROW, "invcNo": "906"}, PAYLOAD))
		for change in ({"invcNo": 907}, {"totAmt": 71}, {"salesDt": "20261210"}, {"custNm": "Other"}):
			self.assertFalse(qp._same_sale({**KRA_ROW, **change}, PAYLOAD), change)

	def test_receipt_type_is_compared_only_when_both_sides_have_one(self):
		self.assertFalse(qp._same_sale({**KRA_ROW, "rcptTyCd": "R"}, PAYLOAD))
		self.assertTrue(qp._same_sale({**KRA_ROW, "rcptTyCd": None}, PAYLOAD))

	def test_receipt_block_reads_top_level_and_nested_fields(self):
		nested = {k: v for k, v in KRA_ROW.items() if k not in ("rcptSign", "sdcDateTime", "intrlData")}
		nested["receipt"] = {"rcptSign": "S", "sdcDateTime": "2026-12-11 15:18:26", "intrlData": "I"}
		block = qp._receipt_block(nested)
		self.assertEqual(block["rcptSign"], "S")
		self.assertEqual(block["sdcDateTime"], "20261211151826")
		self.assertEqual(block["curRcptNo"], 5)

	def test_receipt_block_refuses_rows_without_a_usable_signature_or_timestamp(self):
		self.assertIsNone(qp._receipt_block({**KRA_ROW, "rcptSign": ""}))
		self.assertIsNone(qp._receipt_block({**KRA_ROW, "sdcDateTime": "20261211"}))
		self.assertIsNone(qp._receipt_block({k: v for k, v in KRA_ROW.items() if k != "sdcDateTime"}))


class TestReconcile(OutcomeTestCase):
	def test_dry_run_reports_and_changes_nothing(self):
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Failed", retry_count=3)

		report = qp.reconcile_failed_sales(INVOICE, dry_run=1)

		self.assertEqual(
			[(r["invoice"], r["decision"], r["applied"]) for r in report], [(INVOICE, "adopt", False)]
		)
		self.assertEqual(self.row(name).status, "Failed")
		self.success.assert_not_called()
		self.client.save_sales.assert_not_called()

	def test_dry_run_is_the_default(self):
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Failed", retry_count=3)
		qp.reconcile_failed_sales(INVOICE)
		self.assertEqual(self.row(name).status, "Failed")

	def test_real_run_adopts_once_and_is_idempotent(self):
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Failed", retry_count=3)

		first = qp.reconcile_failed_sales(INVOICE, dry_run=0)
		second = qp.reconcile_failed_sales(INVOICE, dry_run=0)

		self.assertEqual([(r["decision"], r["applied"]) for r in first], [("adopt", True)])
		self.assertEqual(second, [])
		self.assertEqual(self.row(name).status, "Sent")
		self.success.assert_called_once()
		self.client.save_sales.assert_not_called()

	def test_needs_verification_with_no_record_is_released_for_retry(self):
		name = self.queue(status=qp.NEEDS_VERIFICATION)

		report = qp.reconcile_failed_sales(INVOICE, dry_run=0)

		self.assertEqual(report[0]["decision"], "release_for_retry")
		row = self.row(name)
		self.assertEqual((row.status, row.retry_count), ("Failed", 1))
		self.assertTrue(row.next_retry_at)

	def test_failed_with_no_record_is_left_alone(self):
		name = self.queue(status="Failed", retry_count=1)
		report = qp.reconcile_failed_sales(INVOICE, dry_run=0)
		self.assertEqual((report[0]["decision"], report[0]["applied"]), ("no_record", False))
		self.assertEqual(self.row(name).status, "Failed")

	def test_kra_unreachable_changes_nothing(self):
		self.client.search_trns.return_value = {"Error": "down"}
		name = self.queue(status=qp.NEEDS_VERIFICATION)
		report = qp.reconcile_failed_sales(INVOICE, dry_run=0)
		self.assertEqual((report[0]["decision"], report[0]["applied"]), ("kra_unreachable", False))
		self.assertEqual(self.row(name).status, qp.NEEDS_VERIFICATION)

	def test_stale_processing_rows_are_candidates_fresh_ones_are_not(self):
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Processing")
		frappe.db.set_value("eTIMS Invoice Queue", name, "processing_at", frappe.utils.now_datetime())
		self.assertEqual(qp.reconcile_failed_sales(INVOICE, dry_run=1), [])

		old = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-45)
		frappe.db.set_value("eTIMS Invoice Queue", name, "processing_at", old)
		self.assertEqual(qp.reconcile_failed_sales(INVOICE, dry_run=1)[0]["decision"], "adopt")

	def test_already_signed_invoices_are_skipped(self):
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		self.queue(status="Failed", retry_count=3)
		frappe.db.set_value("Sales Invoice", INVOICE, "custom_receipt_signature", "ALREADY")
		self.assertEqual(qp.reconcile_failed_sales(INVOICE, dry_run=0), [])

	def test_only_etims_administrators_may_reconcile(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			qp.reconcile_failed_sales(INVOICE, dry_run=1)

	def test_adoption_signs_the_invoice_through_the_real_success_handler(self):
		"""No mocked handler: signature, receipt record and flag are written once."""
		self.success.side_effect = _REAL_HANDLE_SUCCESS
		self.client.search_trns.return_value = kra_list(KRA_ROW)
		name = self.queue(status="Failed", retry_count=3)
		before = frappe.db.count("eTIMS Sales Receipt", {"reference": INVOICE})

		with (
			patch(
				"kenya_etims_compliance.custom_methods.sales_invoice.create_qr_code",
				return_value=(None, "https://qr.example/x"),
			),
			patch("kenya_etims_compliance.custom_methods.sales_invoice.create_attachment", return_value=None),
			patch("kenya_etims_compliance.custom_methods.sales_invoice.stockIOSaveReq") as stock_leg,
		):
			qp.reconcile_failed_sales(INVOICE, dry_run=0)
			qp.reconcile_failed_sales(INVOICE, dry_run=0)

		inv = frappe.db.get_value(
			"Sales Invoice",
			INVOICE,
			["custom_receipt_signature", "custom_update_sales_to_etims", "custom_etims_queue_status"],
			as_dict=True,
		)
		self.assertEqual(inv.custom_receipt_signature, "SIGNEDBYKRA")
		self.assertEqual(inv.custom_update_sales_to_etims, 1)
		self.assertEqual(inv.custom_etims_queue_status, "Sent")
		self.assertEqual(self.row(name).status, "Sent")
		self.assertEqual(frappe.db.count("eTIMS Sales Receipt", {"reference": INVOICE}), before + 1)
		stock_leg.assert_called_once()


class TestKRAClientOutcome(IntegrationTestCase):
	def client(self, defer):
		with patch.object(KRAClient, "_load_headers", return_value={"tin": "P1", "bhfId": "00"}):
			kra = KRAClient(branch_id="00", defer_breaker=defer)
		kra._settings = {"api_timeout": 1, "enable_retry_logic": 1, "max_retry_attempts": 3, "retry_delay": 0}
		return kra

	def setUp(self):
		frappe.cache.delete_value("etims_circuit_breaker")
		self.addCleanup(frappe.cache.delete_value, "etims_circuit_breaker")

	def test_write_timeout_is_flagged_unknown_and_breaker_is_deferred(self):
		kra = self.client(defer=True)
		with patch("requests.post", side_effect=requests.Timeout()):
			res = kra.save_sales({"invcNo": 1})
		self.assertTrue(res["OutcomeUnknown"])
		self.assertTrue(res["BreakerDeferred"])
		self.assertFalse(frappe.cache.get_value("etims_circuit_breaker"))
		kra.trip_breaker()
		self.assertEqual(frappe.cache.get_value("etims_circuit_breaker"), 1)

	def test_write_timeout_trips_breaker_when_not_deferred(self):
		kra = self.client(defer=False)
		with patch("requests.post", side_effect=requests.Timeout()):
			res = kra.save_sales({"invcNo": 1})
		self.assertFalse(res["BreakerDeferred"])
		self.assertEqual(frappe.cache.get_value("etims_circuit_breaker"), 1)

	def test_write_is_never_reposted_after_a_connection_drop(self):
		kra = self.client(defer=True)
		with patch("requests.post", side_effect=requests.ConnectionError()) as post:
			res = kra.save_sales({"invcNo": 1})
		self.assertEqual(post.call_count, 1)
		self.assertTrue(res["OutcomeUnknown"])

	def test_reads_are_still_retried_and_never_flagged(self):
		kra = self.client(defer=True)
		with patch("requests.post", side_effect=requests.ConnectionError()) as post:
			res = kra.post("selectTrnsSalesList", {})
		self.assertEqual(post.call_count, 3)
		self.assertFalse(res["OutcomeUnknown"])


class TestUnsignedAlert(OutcomeTestCase):
	def setUp(self):
		super().setUp()
		frappe.db.set_value(
			"Sales Invoice",
			INVOICE,
			{
				"custom_update_invoice_in_tims": 1,
				"custom_update_sales_to_etims": 0,
				"creation": frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-30),
			},
			update_modified=False,
		)

	def test_alerts_once_per_invoice_until_the_repeat_window_ends(self):
		with patch.object(qp, "send_unsigned_invoice_alert") as alert:
			first = qp.alert_unsigned_invoices()
			second = qp.alert_unsigned_invoices()
		self.assertIn(INVOICE, first)
		self.assertNotIn(INVOICE, second)
		alert.assert_called_once()

	def test_invoices_younger_than_ten_minutes_are_not_alerted(self):
		frappe.db.set_value(
			"Sales Invoice", INVOICE, "creation", frappe.utils.now_datetime(), update_modified=False
		)
		with patch.object(qp, "send_unsigned_invoice_alert"):
			self.assertNotIn(INVOICE, qp.alert_unsigned_invoices())

	def test_signed_invoices_are_not_alerted(self):
		frappe.db.set_value("Sales Invoice", INVOICE, "custom_update_sales_to_etims", 1)
		with patch.object(qp, "send_unsigned_invoice_alert"):
			self.assertNotIn(INVOICE, qp.alert_unsigned_invoices())

	def test_admins_get_a_notification_log_pointing_at_the_invoice(self):
		with patch.object(notif, "_etims_admin_users", return_value=["Administrator"]):
			notif.send_unsigned_invoice_alert([frappe._dict(name=INVOICE), frappe._dict(name="X")])
		log = frappe.get_all(
			"Notification Log",
			filters={"document_type": "Sales Invoice", "document_name": INVOICE, "for_user": "Administrator"},
			fields=["subject", "type"],
			order_by="creation desc",
			limit=1,
		)
		self.assertEqual(log[0].type, "Alert")
		self.assertIn("2 invoice(s)", log[0].subject)
