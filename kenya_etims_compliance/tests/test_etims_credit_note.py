"""A Sales Invoice return must reach KRA as a credit note (rcptTyCd "R"), whatever
created it. Before this fix only the Desk form script set the credit-note fields,
so Coale POS / API returns were signed as plain sales.

The KRA client is always mocked: nothing here talks to KRA.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from kenya_etims_compliance.custom_methods import queue_processor as qp
from kenya_etims_compliance.custom_methods import sales_invoice as si
from kenya_etims_compliance.utils import credit_notes as cn

SETTINGS = "kenya_etims_compliance.kenya_etims_compliance.doctype.etims_settings.etims_settings.get_etims_settings"


class TestRefundReasonCode(FrappeTestCase):
	def test_unmapped_text_falls_back_to_refund(self):
		for text in ("Smoke test", "", None, "Changed Mind", "Size/Fit Issue", "Better Price Elsewhere"):
			self.assertEqual(cn.refund_reason_code(text), "06", text)

	def test_coale_pos_default_reasons(self):
		self.assertEqual(cn.refund_reason_code("Defective/Damaged"), "03")
		self.assertEqual(cn.refund_reason_code("Wrong Item"), "11")
		self.assertEqual(cn.refund_reason_code("Other"), "13")

	def test_code_and_kra_name_are_accepted(self):
		self.assertEqual(cn.refund_reason_code("09"), "09")
		self.assertEqual(cn.refund_reason_code("10 - Wrong Quantity"), "10")
		self.assertEqual(cn.refund_reason_code("Wrong Customer PIN"), "07")
		# 14 is not a KRA code, and a quantity is not a code
		self.assertEqual(cn.refund_reason_code("14"), "06")
		self.assertEqual(cn.refund_reason_code("10 pieces returned"), "06")

	def test_every_mapped_code_is_a_kra_code(self):
		for code, _words in cn._KEYWORDS:
			self.assertIn(code, cn.REFUND_REASONS)


def _doc(**kw):
	d = SimpleNamespace(
		is_return=1,
		return_against="SINV-1",
		custom_receipt_type_code="S",
		custom_invoice_status_code="02",
		custom_credit_note_reason_code="",
		custom_original_invoice_number=0,
		custom_return_reason=None,
	)
	d.__dict__.update(kw)
	d.get = lambda k, default=None: getattr(d, k, default)
	return d


class TestApplyReceiptCodes(FrappeTestCase):
	@patch.object(cn.frappe.db, "get_value", return_value=3)
	def test_return_becomes_credit_note_without_any_form_script(self, get_value):
		doc = _doc(custom_return_reason="Smoke test")
		cn.apply_receipt_codes(doc)
		self.assertEqual(
			(doc.custom_receipt_type_code, doc.custom_invoice_status_code), ("R", "05")
		)
		self.assertEqual(doc.custom_credit_note_reason_code, "06")
		self.assertEqual(doc.custom_original_invoice_number, 3)
		get_value.assert_called_once_with("Sales Invoice", "SINV-1", "custom_invoice_number")

	def test_valid_user_choice_is_kept_invalid_is_replaced(self):
		doc = _doc(custom_credit_note_reason_code="03", custom_original_invoice_number=3)
		cn.apply_receipt_codes(doc)
		self.assertEqual(doc.custom_credit_note_reason_code, "03")

		doc = _doc(
			custom_credit_note_reason_code="99",
			custom_original_invoice_number=3,
			custom_return_reason="Wrong Item",
		)
		cn.apply_receipt_codes(doc)
		self.assertEqual(doc.custom_credit_note_reason_code, "11")

	def test_sale_is_forced_back_to_invoice_values(self):
		doc = _doc(
			is_return=0,
			return_against=None,
			custom_receipt_type_code="R",
			custom_invoice_status_code="05",
			custom_credit_note_reason_code="06",
		)
		cn.apply_receipt_codes(doc)
		self.assertEqual(
			(doc.custom_receipt_type_code, doc.custom_invoice_status_code, doc.custom_credit_note_reason_code),
			("S", "02", ""),
		)


def _return_payload(**kw):
	p = {"rcptTyCd": "R", "salesSttsCd": "05", "rfdRsnCd": "06", "orgInvcNo": 3}
	p.update(kw)
	return p


class TestReturnPayloadProblems(FrappeTestCase):
	def problems(self, payload, training=0, is_return=1):
		with patch(SETTINGS, return_value={"training_mode": training}):
			return cn.return_payload_problems(SimpleNamespace(is_return=is_return), payload)

	def test_valid_credit_note_has_no_problems(self):
		self.assertEqual(self.problems(_return_payload()), [])

	def test_the_nuruwatt_payload_is_rejected(self):
		bad = _return_payload(rcptTyCd="S", salesSttsCd="02", rfdRsnCd="")
		self.assertEqual(len(self.problems(bad)), 3)

	def test_missing_original_invoice_number_and_unknown_reason(self):
		self.assertEqual(len(self.problems(_return_payload(orgInvcNo=0))), 1)
		self.assertEqual(len(self.problems(_return_payload(rfdRsnCd="14"))), 1)

	def test_training_mode_expects_t(self):
		self.assertEqual(self.problems(_return_payload(rcptTyCd="T"), training=1), [])
		self.assertEqual(len(self.problems(_return_payload(rcptTyCd="T"), training=0)), 1)

	def test_sales_are_never_checked(self):
		self.assertEqual(self.problems({"rcptTyCd": "S"}, is_return=0), [])


def _payload_doc(**kw):
	"""MagicMock Sales Invoice carrying what build_sales_payload reads."""
	doc = MagicMock()
	doc.modified = "2026-08-11 16:00:00.000000"
	doc.posting_date = "2026-08-11"
	doc.custom_item_count = 1
	doc.items = []
	doc.name = "ACC-SINV-2026-00968"
	doc.docstatus = 0
	doc.custom_invoice_number = 4
	doc.custom_original_invoice_number = 3
	doc.return_against = "ACC-SINV-2026-00967"
	doc.tax_id = "P000000000A"
	doc.customer = "Walk In"
	doc.custom_sales_type_code = "N"
	doc.custom_receipt_type_code = "S"  # what the stored default is
	doc.custom_payment_type_code = "01"
	doc.custom_invoice_status_code = "02"
	doc.custom_credit_note_reason_code = ""
	doc.custom_return_reason = "Smoke test"
	doc.custom_total_taxable_amount = 0
	doc.custom_total_nontaxable_amount = 70.0
	doc.base_total_taxes_and_charges = 0
	doc.base_grand_total = -70.0
	doc.remarks = ""
	doc.owner = "Administrator"
	doc.modified_by = "Administrator"
	doc.is_return = 1
	doc.taxes = []
	for k, v in kw.items():
		setattr(doc, k, v)
	doc.get.side_effect = lambda k, default=None: getattr(doc, k, default)
	return doc


def _build(doc, *, status="full", settings=None):
	settings = {"vat_obligation": "Registered", "training_mode": 0, **(settings or {})}
	with (
		patch.object(si.frappe.db, "set_value"),
		patch.object(si, "get_receipt_label", return_value="CN-1"),
		patch.object(si, "get_etims_settings", return_value=settings),
		patch.object(si, "apply_tax_bands"),
		patch.object(si, "etims_sale_item_list_sales", return_value=[{"itemSeq": 1}]),
		patch.object(si, "sales_return_information", return_value=status),
	):
		return si.build_sales_payload(doc)


class TestBuildSalesPayload(FrappeTestCase):
	def test_full_return_is_a_credit_note(self):
		p = _build(_payload_doc())
		self.assertEqual((p["rcptTyCd"], p["salesSttsCd"], p["rfdRsnCd"], p["orgInvcNo"]), ("R", "05", "06", 3))
		for key in ("cnclReqDt", "cnclDt", "rfdDt"):
			self.assertTrue(p[key], key)

	def test_partial_return_carries_refund_date_only(self):
		p = _build(_payload_doc(custom_return_reason="Defective/Damaged"), status="partial")
		self.assertEqual((p["rcptTyCd"], p["salesSttsCd"], p["rfdRsnCd"]), ("R", "05", "03"))
		self.assertTrue(p["rfdDt"])
		self.assertNotIn("cnclReqDt", p)

	def test_sale_is_unchanged(self):
		p = _build(_payload_doc(is_return=0, return_against=None, custom_original_invoice_number=0))
		self.assertEqual((p["rcptTyCd"], p["salesSttsCd"]), ("S", "02"))
		self.assertNotIn("rfdRsnCd", p)

	def test_training_mode_still_sends_t(self):
		p = _build(_payload_doc(), settings={"training_mode": 1})
		self.assertEqual(p["rcptTyCd"], "T")
		self.assertEqual(p["salesSttsCd"], "05")

	def test_non_vat_company_stays_band_d(self):
		p = _build(_payload_doc(), settings={"vat_obligation": "Not Registered"})
		self.assertEqual(p["rcptTyCd"], "R")
		self.assertEqual((p["taxAmtB"], p["taxRtB"], p["totTaxAmt"]), (0, 0, 0))

	def test_submitted_invoice_gets_derived_fields_persisted(self):
		doc = _payload_doc(docstatus=1)
		settings = {"vat_obligation": "Registered", "training_mode": 0}
		with (
			patch.object(si.frappe.db, "set_value") as set_value,
			patch.object(si, "get_receipt_label", return_value="CN-1"),
			patch.object(si, "get_etims_settings", return_value=settings),
			patch.object(si, "apply_tax_bands"),
			patch.object(si, "etims_sale_item_list_sales", return_value=[{"itemSeq": 1}]),
			patch.object(si, "sales_return_information", return_value="full"),
		):
			si.build_sales_payload(doc)
		fields = set_value.call_args_list[0].args[2]
		self.assertEqual((fields["custom_receipt_type_code"], fields["custom_invoice_status_code"]), ("R", "05"))


class TestGuardBlocksBadCreditNote(FrappeTestCase):
	def test_before_submit_hold_back_marks_failed_and_never_queues(self):
		doc = MagicMock()
		doc.name = "ACC-SINV-2026-00968"
		doc.custom_update_invoice_in_tims = 1
		doc.is_return = 1
		bad = _return_payload(rcptTyCd="S", salesSttsCd="02", rfdRsnCd="")
		with (
			patch.object(si, "kra_transmission_problems", return_value=[]),
			patch.object(si, "insert_tax_amounts"),
			patch.object(si, "fetch_total_vat", return_value=0),
			patch.object(si, "fetch_total_non_vat", return_value=70),
			patch.object(si, "build_sales_payload", return_value=bad),
			patch.object(si, "_payload_consistency_problems", return_value=[]),
			patch.object(si, "enqueue_invoice") as enqueue,
			patch.object(si, "KRAClient") as client,
			patch.object(si.frappe, "log_error"),
			patch.object(si.frappe, "msgprint"),
			patch(SETTINGS, return_value={"training_mode": 0}),
		):
			si.trnsSalesSaveWrReq(doc, "before_submit")
		self.assertEqual(doc.custom_etims_queue_status, "Failed")
		self.assertIn("receipt type R", doc.custom_etims_last_error)
		enqueue.assert_not_called()
		client.assert_not_called()

	def test_enqueue_refuses_a_bad_return_before_creating_a_row(self):
		doc = SimpleNamespace(doctype="Sales Invoice", name="X", is_return=1)
		bad = _return_payload(rcptTyCd="S")
		with (
			patch(SETTINGS, return_value={"training_mode": 0}),
			patch.object(qp.frappe, "get_doc") as get_doc,
			patch.object(qp.frappe, "enqueue") as enqueue,
		):
			with self.assertRaises(frappe.ValidationError):
				qp.enqueue_invoice(doc, bad, "save_sales")
		get_doc.assert_not_called()
		enqueue.assert_not_called()

	def test_stale_queue_row_is_parked_and_not_retryable(self):
		entry = MagicMock(api_endpoint="save_sales", max_retries=3)
		entry.payload = json.dumps(_return_payload(rcptTyCd="S", rfdRsnCd=""))
		ref = SimpleNamespace(doctype="Sales Invoice", is_return=1)
		with (
			patch(SETTINGS, return_value={"training_mode": 0}),
			patch.object(qp, "_update_source_status") as source,
		):
			self.assertTrue(qp._blocked_credit_note(entry, ref))
		self.assertEqual(entry.status, "Failed")
		self.assertEqual(entry.retry_count, 3)
		self.assertIsNone(entry.next_retry_at)  # retry_failed_invoices skips a null next_retry_at
		source.assert_called_once_with(entry, "Failed", entry.last_error)

	def test_valid_credit_note_and_plain_sale_pass_the_queue_guard(self):
		entry = MagicMock(api_endpoint="save_sales", max_retries=3)
		entry.payload = json.dumps(_return_payload())
		with patch(SETTINGS, return_value={"training_mode": 0}):
			self.assertFalse(qp._blocked_credit_note(entry, SimpleNamespace(doctype="Sales Invoice", is_return=1)))
			entry.payload = json.dumps({"rcptTyCd": "S"})
			self.assertFalse(qp._blocked_credit_note(entry, SimpleNamespace(doctype="Sales Invoice", is_return=0)))


class TestReturnCreatedWithoutDeskScript(FrappeTestCase):
	"""Real documents on a dev site: make_sales_return + insert + submit, KRA mocked.

	Uses a sale KRA already signed (so its items are registered); skipped when the
	site has none. Nothing is committed: FrappeTestCase rolls the site back.
	"""

	def tearDown(self):
		frappe.db.rollback()  # a second full return of the same sale would be refused

	def _signed_sale(self):
		return frappe.db.get_value(
			"Sales Invoice",
			{
				"docstatus": 1,
				"is_return": 0,
				"is_pos": 0,
				"custom_update_invoice_in_tims": 1,
				"custom_update_sales_to_etims": 1,
				"custom_invoice_number": [">", 0],
			},
			["name", "custom_invoice_number"],
		)

	def _submit_return(self, sale, reason):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		ret = make_sales_return(sale)
		ret.custom_return_reason = reason  # what Coale POS fills in; no eTIMS field is touched
		ret.insert(ignore_permissions=True)
		real = si.get_etims_settings
		queued = []
		with (
			patch.object(si, "get_etims_settings", side_effect=lambda: {**real(), "enable_queue": 1, "training_mode": 0}),
			patch.object(si, "KRAClient"),
			patch.object(si, "enqueue_invoice", side_effect=lambda **kw: queued.append(kw)),
			patch("kenya_etims_compliance.custom_methods.bin.enqueue_invoice"),
			patch.object(si.frappe, "msgprint"),
		):
			ret.submit()
		return ret, queued

	def _check(self, reason, expected_reason):
		sale = self._signed_sale()
		if not sale:
			self.skipTest("no KRA-signed sale on this site")
		ret, queued = self._submit_return(sale[0], reason)
		self.assertEqual(len(queued), 1)
		self.assertEqual(queued[0]["api_endpoint"], "save_sales")
		p = queued[0]["payload"]
		self.assertEqual((p["rcptTyCd"], p["salesSttsCd"]), ("R", "05"))
		self.assertEqual(p["rfdRsnCd"], expected_reason)
		self.assertEqual(p["orgInvcNo"], sale[1])
		self.assertTrue(p["cnclReqDt"] and p["cnclDt"] and p["rfdDt"])  # full return
		self.assertEqual(
			frappe.db.get_value(
				"Sales Invoice",
				ret.name,
				["custom_receipt_type_code", "custom_invoice_status_code", "custom_credit_note_reason_code"],
			),
			("R", "05", expected_reason),
		)

		# Stock leg (runs after KRA signs the receipt): a return is a stock-in with sarTyCd 03
		# that points back at the original sale's stock release number.
		kra = MagicMock()
		with patch.object(si, "KRAClient", return_value=kra), patch.object(si.frappe, "msgprint"):
			si.stockIOSaveReq(ret, "20260101")
		self.assertTrue(kra.insert_stock_io.called, "stock leg sent nothing")
		stock = kra.insert_stock_io.call_args.args[0]
		self.assertEqual(stock["sarTyCd"], "03")
		original_sar = frappe.db.get_value("eTIMS Stock Release Number", {"reference": sale[0]}, "sr_number")
		self.assertEqual(stock["orgSarNo"], original_sar or 0)

	def test_free_text_reason_that_does_not_map_defaults_to_refund(self):
		self._check("Smoke test", "06")

	def test_free_text_reason_is_mapped(self):
		self._check("Defective/Damaged", "03")
