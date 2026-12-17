"""KRA rejects itemList.prc with more than 2 decimals (910, "numeric value out of
bounds (<16 digits>.<2 digits> expected)"). Offline: frappe/db/KRA are mocked.
"""

from decimal import Decimal
from unittest.mock import MagicMock, patch

from frappe import _dict
from frappe.tests import UnitTestCase

from kenya_etims_compliance.custom_methods import purchase_invoice as pi
from kenya_etims_compliance.custom_methods import sales_invoice as si
from kenya_etims_compliance.utils.etims_utils import kra_unit_price

ITEM_DETAIL = {
	"custom_item_code": "KE0VRU0000001",
	"custom_item_classification_code": "50110000",
	"custom_item_name": "Raw Meat",
	"custom_packaging_unit_code": "VR",
	"custom_quantity_unit_code": "U",
}


def _row(qty, amount, rate=None, item_code="Raw Meat", tax_template="VAT-A-Exempt - MBL"):
	return _dict(
		{
			"idx": 1,
			"item_code": item_code,
			"uom": "Nos",
			"qty": qty,
			"base_rate": rate if rate is not None else amount / qty,
			"rate": rate if rate is not None else amount / qty,
			"base_amount": amount,
			"amount": amount,
			"base_net_amount": amount,
			"net_amount": amount,
			"item_tax_template": tax_template,
			"custom_discount_amount_kes": 0,
			"discount_percentage": 0,
			"discount_amount": 0,
			"custom_maintain_stock": 1,
		}
	)


def decimals(value):
	return -Decimal(str(value)).as_tuple().exponent


@patch("kenya_etims_compliance.custom_methods.sales_invoice.split_item_tax")
@patch("kenya_etims_compliance.custom_methods.sales_invoice.get_tax_template_details")
@patch("kenya_etims_compliance.custom_methods.sales_invoice.frappe")
class TestSalesPrcPrecision(UnitTestCase):
	def _build(self, frappe_mock, tax_code_mock, split_mock, rows, builder=None):
		doc = MagicMock()
		doc.items = rows
		frappe_mock.db.get_all.return_value = [ITEM_DETAIL]
		tax_code_mock.return_value = "A"
		split_mock.side_effect = lambda gross, *_: (abs(gross), 0)
		return (builder or si.etims_sale_item_list_sales)(doc)

	def test_wholesale_one_third_price(self, *mocks):
		# 1000 / 3 = 333.3333...: the exact Alida Grills 910.
		(row,) = self._build(*mocks, rows=[_row(3, 1000)])
		self.assertEqual(row["prc"], 333.33)
		self.assertEqual(row["splyAmt"], 1000)  # authoritative amount untouched
		self.assertEqual(row["totAmt"], 1000)

	def test_one_seventh_price(self, *mocks):
		(row,) = self._build(*mocks, rows=[_row(7, 100)])
		self.assertEqual(row["prc"], 14.29)
		self.assertEqual(row["splyAmt"], 100)

	def test_merged_multi_rate_row_keeps_amounts(self, *mocks):
		# 276 @ 700 + 4 @ 900 -> one row, qty 280, splyAmt 196800 (ACC-SINV-2026-00031 shape).
		(row,) = self._build(*mocks, rows=[_row(276, 276 * 700), _row(4, 4 * 900)])
		self.assertEqual((row["qty"], row["splyAmt"]), (280, 196800))
		self.assertEqual(row["prc"], 702.86)
		# Documented tradeoff: drift is bounded by qty * 0.005.
		self.assertLessEqual(abs(row["qty"] * row["prc"] - row["splyAmt"]), row["qty"] * 0.005 + 1e-6)

	def test_credit_note_line_stays_positive(self, *mocks):
		(row,) = self._build(*mocks, rows=[_row(-3, -1000)])
		self.assertEqual((row["qty"], row["splyAmt"], row["prc"]), (3, 1000, 333.33))

	def test_whole_number_price_unchanged(self, *mocks):
		(row,) = self._build(*mocks, rows=[_row(10, 7000)])
		self.assertEqual(row["prc"], 700)
		self.assertEqual(row["qty"] * row["prc"], row["splyAmt"])

	def test_two_decimal_price_unchanged(self, *mocks):
		(row,) = self._build(*mocks, rows=[_row(4, 1000.04)])
		self.assertEqual(row["prc"], 250.01)

	def test_every_prc_has_at_most_two_decimals(self, *mocks):
		rows = [_row(q, a, item_code=f"I{i}") for i, (q, a) in enumerate([(3, 1000), (7, 100), (13, 99.99), (-9, -1234.57)])]
		# one distinct itemCd per row so none merge
		with patch.object(si.frappe.db, "get_all", side_effect=lambda *a, **k: [dict(ITEM_DETAIL, custom_item_code=k["filters"]["item_code"])]):
			sales = self._build(*mocks, rows=rows)
			stock = self._build(*mocks, rows=rows, builder=si.etims_sale_item_list_stock)
		self.assertEqual(len(sales), 4)
		self.assertEqual(len(stock), 4)
		for line in sales + stock:
			self.assertLessEqual(decimals(line["prc"]), 2, line)
			self.assertGreaterEqual(line["prc"], 0)


@patch("kenya_etims_compliance.custom_methods.purchase_invoice.eTIMS")
@patch("kenya_etims_compliance.custom_methods.purchase_invoice.split_item_tax", side_effect=lambda g, *_: (abs(g), 0))
@patch("kenya_etims_compliance.custom_methods.purchase_invoice.get_tax_template_details", return_value="A")
@patch("kenya_etims_compliance.custom_methods.purchase_invoice.frappe")
class TestPurchasePrcPrecision(UnitTestCase):
	def test_purchase_and_stock_lists_round_prc(self, frappe_mock, *_):
		frappe_mock.db.get_all.return_value = [ITEM_DETAIL]
		doc = MagicMock()
		doc.items = [_row(3, 1000, rate=333.3333)]
		for builder in (pi.etims_pur_item_list, pi.etims_stock_item_list):
			(line,) = builder(doc)
			self.assertEqual(line["prc"], 333.33)
			self.assertEqual(line["splyAmt"], 1000)


class TestKraUnitPrice(UnitTestCase):
	def test_rounding_and_guards(self):
		self.assertEqual(kra_unit_price(1000, 3), 333.33)
		self.assertEqual(kra_unit_price(-1000, -3), 333.33)
		self.assertEqual(kra_unit_price(2, 3), 0.67)
		self.assertEqual(kra_unit_price(700, 1), 700)
		self.assertEqual(kra_unit_price(500, 0), 0)
		self.assertEqual(kra_unit_price(None, None), 0)
