"""TOT return filing: turnover computation, KRA response handling, and the never-twice guarantees.

KRA is mocked at gava_client.post, the single place the app talks to GavaConnect.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from kenya_etims_compliance.kenya_etims_compliance.doctype.etims_tot_return.etims_tot_return import (
	compute_turnover,
	file_return,
)

COMPANY = "Upande Limited"
OK = {
	"ResponseCode": "87000",
	"Message": "Successfully Filled TOT Return",
	"Status": "OK",
	"AckNumber": "KRA202659037337",
	"PRN": "1002",
	"ComputedTax": "15.0",
	"UtilizedCredit": "0.0",
	"TaxPayable": "15.0",
}
INVALID = {"ErrorCode": "87002", "ErrorMessage": "Data Validation Error", "RequestId": "x"}


def _resp(body, status=200):
	r = MagicMock(status_code=status)
	r.json.return_value = body
	return r


class TestTOTReturn(IntegrationTestCase):
	def _draft(self, month="09", year=2026, turnover=500):
		if not frappe.db.exists("Company", COMPANY):
			self.skipTest(f"{COMPANY} is required")
		return frappe.get_doc(
			{
				"doctype": "eTIMS TOT Return",
				"company": COMPANY,
				"taxpayer_pin": "a000052560a",  # KRA sandbox sample PIN, normalised to upper case
				"month": month,
				"year": year,
				"gross_turnover": turnover,
			}
		).insert()

	def test_turnover_is_net_sales_of_submitted_invoices_in_the_month(self):
		expected = frappe.db.sql(
			"""select sum(base_net_total) from `tabSales Invoice`
			where docstatus = 1 and company = %s and posting_date between '2026-09-01' and '2026-09-30'""",
			COMPANY,
		)[0][0]
		self.assertEqual(compute_turnover(COMPANY, "09", 2026), flt(expected))
		self.assertEqual(compute_turnover(COMPANY, "01", 1999), 0)

	def test_filing_sends_kra_payload_and_stores_acknowledgement(self):
		doc = self._draft()
		self.assertEqual(doc.taxpayer_pin, "A000052560A")
		with patch("kenya_etims_compliance.utils.gava_client.post", return_value=_resp(OK)) as post:
			self.assertEqual(file_return(doc.name), "Filed")
		self.assertEqual(post.call_args.args[0], "/filing/v1/tot/paymentregistration")
		self.assertEqual(
			post.call_args.args[1],
			{"TAXPAYERDETAILS": {"TaxpayerPIN": "A000052560A", "Month": "09", "Year": "2026", "GrossTurnover": 500.0}},
		)
		doc.reload()
		self.assertEqual((doc.ack_number, doc.prn, doc.tax_payable), ("KRA202659037337", "1002", 15))

		# a filed return is final: not re-sent, not editable, not duplicated, not deletable
		with patch("kenya_etims_compliance.utils.gava_client.post") as post:
			with self.assertRaises(frappe.ValidationError):
				file_return(doc.name)
			post.assert_not_called()
		doc.gross_turnover = 1
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		with self.assertRaises(frappe.ValidationError):
			self._draft()
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("eTIMS TOT Return", doc.name)

	def test_kra_rejection_marks_failed_and_can_be_refiled(self):
		doc = self._draft(month="08")
		with patch("kenya_etims_compliance.utils.gava_client.post", return_value=_resp(INVALID, 400)):
			self.assertEqual(file_return(doc.name), "Failed")
		self.assertEqual(frappe.db.get_value("eTIMS TOT Return", doc.name, "response_message"), "Data Validation Error")
		with patch("kenya_etims_compliance.utils.gava_client.post", return_value=_resp(OK)):
			self.assertEqual(file_return(doc.name), "Filed")

	def test_no_response_from_kra_is_failed_with_a_check_itax_warning(self):
		doc = self._draft(month="07")
		with patch("kenya_etims_compliance.utils.gava_client.post", side_effect=TimeoutError("read timed out")):
			self.assertEqual(file_return(doc.name), "Failed")
		self.assertIn("check iTax", frappe.db.get_value("eTIMS TOT Return", doc.name, "response_message"))

	def test_missing_credentials_send_nothing_and_leave_the_draft(self):
		doc = self._draft(month="06")
		with patch("kenya_etims_compliance.utils.gava_client._token", side_effect=frappe.ValidationError("no creds")):
			with patch("kenya_etims_compliance.utils.gava_client.requests.post") as send:
				with self.assertRaises(frappe.ValidationError):
					file_return(doc.name)
				send.assert_not_called()
		self.assertEqual(frappe.db.get_value("eTIMS TOT Return", doc.name, "status"), "Draft")
