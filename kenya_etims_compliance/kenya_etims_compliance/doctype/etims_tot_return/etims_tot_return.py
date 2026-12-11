"""Monthly Turnover Tax return, filed through KRA GavaConnect "TOT Return Filing".

POST /filing/v1/tot/paymentregistration answers with a flat JSON: Status OK + ResponseCode 87000
on success (AckNumber, PRN, ComputedTax, UtilizedCredit, TaxPayable), otherwise Message or
ErrorCode/ErrorMessage (87002 = data validation, e.g. period already filed).
"""

import json
import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_first_day, get_last_day, now_datetime

from kenya_etims_compliance.utils import gava_client
from kenya_etims_compliance.utils.permissions import require

PATH = "/filing/v1/tot/paymentregistration"
PIN_RE = re.compile(r"^[AP]\d{9}[A-Z]$")
FILED_CODE = "87000"


class eTIMSTOTReturn(Document):
	def onload(self):
		self.set_onload("gava_mode", gava_client.mode())
		self.set_onload("vat_registered", frappe.get_cached_doc("eTIMS Settings").vat_obligation == "Registered")

	def validate(self):
		before = self.get_doc_before_save()
		if before and before.status == "Filed":
			frappe.throw(_("A filed return cannot be changed."))
		self.taxpayer_pin = (self.taxpayer_pin or "").strip().upper()
		if not PIN_RE.match(self.taxpayer_pin):
			frappe.throw(_("Taxpayer PIN format invalid. Expected 'A' or 'P' + 9 digits + letter."))
		if not 1000 <= self.year <= 9999:
			frappe.throw(_("Year must have four digits."))
		if flt(self.gross_turnover) < 0:
			frappe.throw(_("Gross Turnover cannot be negative."))
		if self.status != "Filed" and frappe.db.exists(
			"eTIMS TOT Return",
			{
				"company": self.company,
				"year": self.year,
				"month": self.month,
				"status": "Filed",
				"name": ("!=", self.name),
			},
		):
			frappe.throw(_("A TOT return for {0}/{1} is already filed for {2}.").format(self.month, self.year, self.company))

	def on_trash(self):
		if self.status == "Filed":
			frappe.throw(_("A filed return cannot be deleted."))


@frappe.whitelist()
def compute_turnover(company, month, year):
	"""Net sales (excl. VAT, returns netted off) of submitted Sales Invoices in the month."""
	require("eTIMS TOT Return", "write")
	start = get_first_day(f"{int(year)}-{int(month):02d}-01")
	total = frappe.get_all(
		"Sales Invoice",
		filters={"docstatus": 1, "company": company, "posting_date": ("between", [start, get_last_day(start)])},
		fields=[{"SUM": "base_net_total", "as": "total"}],
	)[0].total
	return flt(total)


@frappe.whitelist()
def file_return(name):
	"""Send the return to KRA. Irreversible once KRA answers OK, and never re-sent automatically."""
	frappe.db.get_value("eTIMS TOT Return", name, "name", for_update=True)  # row lock: a double click can't send twice
	doc = frappe.get_doc("eTIMS TOT Return", name)
	doc.check_permission("write")
	if doc.status == "Filed":
		frappe.throw(_("{0} is already filed.").format(doc.name))
	doc.validate()

	payload = {
		"TAXPAYERDETAILS": {
			"TaxpayerPIN": doc.taxpayer_pin,
			"Month": doc.month,
			"Year": str(doc.year),
			"GrossTurnover": flt(doc.gross_turnover),
		}
	}
	try:
		resp = gava_client.post(PATH, payload)
		body = resp.json()
	except frappe.ValidationError:
		raise  # missing credentials: nothing was sent, don't record a failed filing
	except Exception as e:
		doc.status = "Failed"
		doc.raw_response = None  # don't leave the previous attempt's body next to a timeout
		doc.response_message = _(
			"No usable response from KRA ({0}). The return may or may not have been filed: check iTax before filing again."
		).format(e)
		doc.save()
		return doc.status

	doc.raw_response = json.dumps(body, indent=1)
	if body.get("Status") == "OK" and str(body.get("ResponseCode")) == FILED_CODE:
		doc.update(
			{
				"status": "Filed",
				"ack_number": body.get("AckNumber"),
				"prn": body.get("PRN"),
				"computed_tax": flt(body.get("ComputedTax")),
				"utilized_credit": flt(body.get("UtilizedCredit")),
				"tax_payable": flt(body.get("TaxPayable")),
				"response_message": body.get("Message"),
				"filed_on": now_datetime(),
				"filed_by": frappe.session.user,
			}
		)
	else:
		doc.status = "Failed"
		doc.response_message = (
			body.get("Message") or body.get("ErrorMessage") or f"KRA HTTP {resp.status_code}"
		)
	doc.save()
	return doc.status
