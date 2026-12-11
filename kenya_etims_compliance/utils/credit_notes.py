"""KRA credit-note values for Sales Invoice returns, derived on the server.

The Desk form script used to be the only place that set ``rcptTyCd`` "R",
``salesSttsCd`` "05" and the refund reason, so a return created any other way
(Coale POS, API, ``make_sales_return``) was signed at KRA as a plain sale.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint

# KRA code class 32 "Refund Reason" (selectCodeList).
REFUND_REASONS = {
	"01": "Missing Quantity",
	"02": "Missing Data",
	"03": "Damaged",
	"04": "Wasted",
	"05": "Raw Material Shortage",
	"06": "Refund",
	"07": "Wrong Customer PIN",
	"08": "Wrong Customer name",
	"09": "Wrong Amount/price",
	"10": "Wrong Quantity",
	"11": "Wrong Item(s)",
	"12": "Wrong tax type",
	"13": "Other reason",
}
DEFAULT_REFUND_REASON = "06"

# Cashier wording -> code, first match wins. Deliberately specific: a bare
# "price" would turn "Better Price Elsewhere" into "Wrong Amount/price".
_KEYWORDS = (
	("01", ("missing quantity", "missing qty", "short supplied", "short delivered")),
	("03", ("damage", "defect", "faulty", "broken", "cracked", "not working")),
	("04", ("waste", "expired", "spoil", "rotten")),
	("07", ("customer pin", "wrong pin", "kra pin")),
	("08", ("customer name", "wrong name")),
	("09", ("wrong price", "wrong amount", "price error", "pricing error", "overcharg", "undercharg")),
	("10", ("wrong quantity", "wrong qty", "quantity error")),
	("11", ("wrong item", "wrong product", "wrong goods", "incorrect item")),
	("12", ("wrong tax", "tax type", "vat error")),
)


def refund_reason_code(text):
	"""Map a free-text return reason (or a code / code name) to a KRA refund code.

	Anything that does not map is "06" Refund, the general-purpose code.
	"""
	t = " ".join((text or "").lower().split())
	m = re.match(r"(\d{2})(?:\s*[-:.)]|\s*$)", t)
	if m and m.group(1) in REFUND_REASONS:
		return m.group(1)
	for code, name in REFUND_REASONS.items():
		if t == name.lower():
			return code
	if t in ("other", "others"):
		return "13"
	for code, words in _KEYWORDS:
		if any(w in t for w in words):
			return code
	return DEFAULT_REFUND_REASON


def apply_receipt_codes(doc, method=None):
	"""Set the eTIMS receipt type, status and refund reason from ``is_return``.

	The server is authoritative: a return is always "R"/"05" with a valid KRA
	refund reason, a sale is always "S"/"02" with none. A valid reason already
	on the document (picked by the user) is kept.
	"""
	if doc.is_return:
		doc.custom_receipt_type_code = "R"
		doc.custom_invoice_status_code = "05"
		if doc.get("custom_credit_note_reason_code") not in REFUND_REASONS:
			doc.custom_credit_note_reason_code = refund_reason_code(doc.get("custom_return_reason"))
		if not cint(doc.get("custom_original_invoice_number")) and doc.get("return_against"):
			doc.custom_original_invoice_number = cint(
				frappe.db.get_value("Sales Invoice", doc.return_against, "custom_invoice_number")
			)
	else:
		doc.custom_receipt_type_code = "S"
		doc.custom_invoice_status_code = "02"
		doc.custom_credit_note_reason_code = ""


def return_payload_problems(doc, payload):
	"""Reasons a return's ``save_sales`` payload must not be sent to KRA.

	A wrong credit note is a wrong fiscal receipt: KRA signs it, and it cannot be
	taken back. Empty list when the document is not a return or the payload is fine.
	"""
	if not doc.is_return:
		return []

	from kenya_etims_compliance.kenya_etims_compliance.doctype.etims_settings.etims_settings import (
		get_etims_settings,
	)

	problems = []
	# Training mode deliberately overrides the receipt type to "T".
	allowed_type = "T" if get_etims_settings().get("training_mode") else "R"
	if payload.get("rcptTyCd") != allowed_type:
		problems.append(
			_("Credit note must be sent with receipt type {0}, not {1}.").format(
				allowed_type, payload.get("rcptTyCd") or _("(empty)")
			)
		)
	if payload.get("salesSttsCd") != "05":
		problems.append(
			_("Credit note must carry sale status 05 (Refunded), not {0}.").format(
				payload.get("salesSttsCd") or _("(empty)")
			)
		)
	if payload.get("rfdRsnCd") not in REFUND_REASONS:
		problems.append(
			_("Credit note has no valid KRA refund reason (got {0}). Return the invoice against its original sale.").format(
				payload.get("rfdRsnCd") or _("(empty)")
			)
		)
	if not cint(payload.get("orgInvcNo")):
		problems.append(
			_("Credit note has no original eTIMS invoice number. The original sale must be signed by KRA first.")
		)
	return problems
