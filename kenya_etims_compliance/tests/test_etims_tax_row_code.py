"""POS invoices arrive with an uncoded VAT row; the row must inherit the items' KRA code.

Regression for ACC-SINV-2026-00028/-00029: header taxable 0.0 vs 258.62 on the lines.
"""

import unittest
from unittest.mock import MagicMock, patch

from kenya_etims_compliance.custom_methods import sales_invoice as si

MODULE = "kenya_etims_compliance.custom_methods.sales_invoice"


class Row:
	def __init__(self, **kw):
		self.__dict__.update(kw)

	def get(self, key, default=None):
		return getattr(self, key, default)


class Doc:
	def __init__(self, sign):
		self.is_return = 1 if sign < 0 else 0
		self.items = [
			Row(
				custom_tax_code="A",
				base_amount=300 * sign,
				base_net_amount=258.62 * sign,
				item_tax_template="Kenya Tax - TA",
			)
		]
		self.taxes = [
			Row(
				name="TAX-1",
				charge_type="On Net Total",
				account_head="VAT - TA",
				custom_code=None,
				custom_code_name=None,
				custom_total_taxable_amount=0,
				base_tax_amount_after_discount_amount=41.38 * sign,
			)
		]
		self.modified = "2026-12-14 10:00:00.000000"
		self.posting_date = "2026-12-14"
		self.custom_item_count = 1
		self.name = "ACC-SINV-TEST"
		self.docstatus = 0
		self.custom_invoice_number = 1
		self.custom_original_invoice_number = 0
		self.tax_id = "P000000000A"
		self.customer = "Walk-in"
		self.custom_sales_type_code = "N"
		self.custom_receipt_type_code = "R" if sign < 0 else "S"
		self.custom_payment_type_code = "01"
		self.custom_invoice_status_code = "02"
		self.base_total_taxes_and_charges = 41.38 * sign
		self.base_grand_total = 300 * sign
		self.remarks = ""
		self.owner = self.modified_by = "Administrator"
		self.return_against = "ACC-SINV-ORIG" if sign < 0 else None
		self.custom_credit_note_reason_code = "01"
		self.custom_total_taxable_amount = 0
		self.custom_total_nontaxable_amount = 0

	def get(self, key, default=None):
		return getattr(self, key, default)


def _item_lines(doc):
	return [
		{
			"taxblAmt": abs(round(i.base_net_amount, 2)),
			"taxAmt": abs(round(i.base_amount - i.base_net_amount, 2)),
		}
		for i in doc.items
	]


class TestFillTaxRowCode(unittest.TestCase):
	def _payload(self, doc):
		si.insert_tax_amounts(doc)
		doc.custom_total_taxable_amount = si.fetch_total_vat(doc)
		doc.custom_total_nontaxable_amount = si.fetch_total_non_vat(doc)
		with (
			patch(f"{MODULE}.etims_sale_item_list_sales", return_value=_item_lines(doc)),
			patch(f"{MODULE}.get_etims_settings", return_value={"vat_obligation": "Registered"}),
			patch(f"{MODULE}.get_tax_account_rate", return_value=16),
			patch(f"{MODULE}.sales_return_information", return_value="full"),
			patch(f"{MODULE}.get_receipt_label", return_value="RCPT"),
		):
			return si.build_sales_payload(doc)

	def _run(self, sign):
		doc = Doc(sign)
		db = MagicMock()
		db.get_value.return_value = "VAT 16%"
		db.get_all.return_value = [{"custom_code_name": "VAT 16%"}]
		with patch.object(si.frappe, "db", db):
			payload = self._payload(doc)
		row = doc.taxes[0]
		self.assertEqual(row.custom_code, "A")
		self.assertEqual(row.custom_code_name, "VAT 16%")
		self.assertEqual(row.custom_total_taxable_amount, 258.62 * sign)
		self.assertEqual(si._payload_consistency_problems(payload), [])
		self.assertEqual(payload["taxblAmtA"], 258.62)
		self.assertEqual(payload["taxAmtA"], 41.38)

	def test_pos_sale_row_gets_code_a(self):
		self._run(1)

	def test_pos_return_row_gets_code_a_with_sign_preserved(self):
		self._run(-1)

	def test_existing_row_code_is_left_alone(self):
		doc = Doc(1)
		doc.taxes[0].custom_code = "B"
		db = MagicMock()
		with patch.object(si.frappe, "db", db):
			si.fill_tax_row_code(doc)
		self.assertEqual(doc.taxes[0].custom_code, "B")
		db.get_value.assert_not_called()

	def test_mixed_item_codes_are_not_guessed(self):
		doc = Doc(1)
		doc.items.append(Row(custom_tax_code="E"))
		si.fill_tax_row_code(doc)
		self.assertIsNone(doc.taxes[0].custom_code)
