# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Inspection of a returned Shopify order and the booking of its damaged or missing goods (#571,
services/order_return_inspection.py, api/order_return_inspection.py).

The documents are real (a synced Shopify order, a submitted Delivery Note, a return made by ERPNext's own
``make_sales_return``). The warehouse keeper is a Stock User without any accounts role: the loss Journal Entry is made
by the service on that user's own submit. ``frappe.db.commit`` is held back around the service calls (the service
commits before it locks), so everything is rolled back with the class and nothing is left on the site."""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.utils import get_stock_balance
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from marketplace_integrations.api import order_return_inspection as api
from marketplace_integrations.services import (
	order_list_status,
	order_return_inspection,
	order_returned,
	test_sales_order_sync,
)
from marketplace_integrations.services.sales_order_sync import sync_sales_order

UNIT_COST = 40


@contextmanager
def as_user(email):
	previous = frappe.session.user
	frappe.set_user(email)
	try:
		yield
	finally:
		frappe.set_user(previous)


@contextmanager
def commits_held_back():
	with patch.object(frappe.db, "commit"):
		yield


class IntegrationTestOrderReturnInspection(IntegrationTestCase):
	def setUp(self):
		self.fixtures = test_sales_order_sync.IntegrationTestSalesOrderSync()
		self.fixtures.setUp()
		self.company = self.fixtures.company
		self.warehouse = self.fixtures.warehouse
		self.income = self.fixtures._income_account()
		# Not the cost of goods sold account the original rows use, so a debit/credit swap or a wrong account fails a test.
		cogs = frappe.get_cached_value("Company", self.company, "default_expense_account")
		self.expense = frappe.get_all(
			"Account",
			filters={
				"company": self.company,
				"is_group": 0,
				"disabled": 0,
				"root_type": "Expense",
				"name": ["!=", cogs or ""],
			},
			pluck="name",
			limit=1,
		)[0]
		frappe.db.set_value(
			"Item", self.fixtures.item.name, {"is_stock_item": 1, "valuation_rate": UNIT_COST}
		)
		self.keeper = f"keeper-{frappe.generate_hash(length=8)}@example.com"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": self.keeper,
				"first_name": "Return Keeper",
				"send_welcome_email": 0,
				"roles": [{"role": "Stock User"}, {"role": "Sales User"}],
			}
		).insert()

	def _delivered(self, qty=5, shipping=0, damaged_account=True):
		"""A synced, submitted Shopify order of ``qty`` units and its submitted Delivery Note (stock bought first)."""
		make_stock_entry(
			item_code=self.fixtures.item.name,
			target=self.warehouse,
			qty=20,
			basic_rate=UNIT_COST,
			company=self.company,
		)
		self.fixtures.suffix = frappe.generate_hash(length=8)
		account = self.fixtures._make_shopify_account(self.income)
		if damaged_account:
			account.erpnext_damaged_goods_account = self.expense
			account.save()
		order, _mapping = self.fixtures._make_shopify_order(
			account, transaction_amount=17 * qty, current_quantity=qty, shipping_total=shipping
		)
		with patch(
			"marketplace_integrations.services.sales_order_sync._mirror_shopify_payments_independently"
		):
			self.assertTrue(sync_sales_order(order.name)["ok"])
		order.reload()
		self.account = account
		self.sales_order = order.erpnext_sales_order
		dn = make_delivery_note(self.sales_order)
		for tax in dn.taxes:
			if tax.charge_type == "Actual" and shipping and not flt(tax.tax_amount):
				tax.tax_amount = shipping
		dn.calculate_taxes_and_totals()
		dn.insert()
		dn.submit()
		self.original = dn.name
		return dn

	def _return_note(self, sound, damaged):
		"""A draft return of the delivered note: ``sound`` units back in stock, ``damaged`` typed as damaged."""
		note = make_sales_return(self.original)
		note.items[0].qty = -sound
		note.set(
			"custom_damaged_goods",
			[{"item_code": self.fixtures.item.name, "damaged_qty": damaged}] if damaged else [],
		)
		with as_user(self.keeper):
			note.insert()
		return note

	def _submit(self, note):
		with as_user(self.keeper):
			frappe.get_doc("Delivery Note", note.name).submit()
		return frappe.get_doc("Delivery Note", note.name)

	def _journal_lines(self, note):
		name = order_return_inspection.journal_of(note.name)
		return name, frappe.get_all(
			"Journal Entry Account",
			filters={"parent": name},
			fields=["account", "debit_in_account_currency as debit", "credit_in_account_currency as credit"],
			parent_doctype="Journal Entry",
		)

	def _stock(self):
		return get_stock_balance(self.fixtures.item.name, self.warehouse)

	def test_three_sound_and_two_damaged_put_three_back_and_book_the_two_as_a_loss(self):
		self._delivered(5)
		before = self._stock()
		note = self._return_note(3, 2)
		self.assertEqual(
			note.custom_damaged_goods[0].dn_detail,
			frappe.get_doc("Delivery Note", self.original).items[0].name,
		)
		self.assertEqual(flt(note.custom_damaged_goods[0].unit_cost), UNIT_COST)

		self._submit(note)

		self.assertEqual(self._stock(), before + 3)
		name, lines = self._journal_lines(note)
		self.assertTrue(name)
		self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 1)
		self.assertEqual(
			sum(flt(line.debit) for line in lines if line.account == self.expense), 2 * UNIT_COST
		)
		self.assertEqual(sum(flt(line.credit) for line in lines), 2 * UNIT_COST)
		# the credit is the cost of goods sold account of the original row, the debit the damaged goods account
		cogs = frappe.get_doc("Delivery Note", self.original).items[0].expense_account
		self.assertNotEqual(cogs, self.expense)
		self.assertEqual(
			[(line.account, flt(line.credit)) for line in lines if flt(line.credit)], [(cogs, 2 * UNIT_COST)]
		)
		self.assertEqual(
			[(line.account, flt(line.debit)) for line in lines if flt(line.debit)],
			[(self.expense, 2 * UNIT_COST)],
		)
		# no reference to the Sales Order: the refund check refuses an order a Journal Entry points at
		self.assertFalse(
			frappe.get_all(
				"Journal Entry Account",
				filters={"parent": name, "reference_name": self.sales_order},
				parent_doctype="Journal Entry",
			)
		)

	def test_the_damaged_quantity_counts_as_back_on_the_order(self):
		self._delivered(5)
		self._submit(self._return_note(3, 2))
		self.assertEqual(order_returned.recompute(self.sales_order), 1)
		self.assertEqual(order_list_status._returned_quantities([self.sales_order]), {self.sales_order: 5})
		self.assertEqual(
			order_list_status.get_states([self.sales_order])[self.sales_order]["stage"], "returned"
		)

	def test_a_sound_only_partial_return_is_not_fully_returned(self):
		self._delivered(5)
		self._submit(self._return_note(3, 0))
		self.assertEqual(order_returned.recompute(self.sales_order), 0)
		self.assertEqual(order_list_status._returned_quantities([self.sales_order]), {self.sales_order: 3})

	def test_no_damaged_rows_posts_nothing_extra(self):
		self._delivered(5)
		note = self._return_note(5, 0)
		self._submit(note)
		self.assertIsNone(order_return_inspection.journal_of(note.name))

	def test_more_damaged_than_was_delivered_is_refused_when_saved(self):
		self._delivered(5)
		with self.assertRaises(frappe.ValidationError):
			self._return_note(0 + 1, 6)

	def test_sound_plus_damaged_over_the_delivered_quantity_is_refused_at_submit_and_posts_nothing(self):
		self._delivered(5)
		note = self._return_note(3, 3)
		with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Delivery Note", note.name).submit()
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "docstatus"), 0)
		self.assertIsNone(order_return_inspection.journal_of(note.name))

	def test_a_damaged_item_that_is_not_on_the_delivery_note_is_refused(self):
		self._delivered(5)
		other = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": f"TEST-OTHER-{frappe.generate_hash(length=6)}",
				"item_group": "Products",
				"stock_uom": "Nos",
				"is_stock_item": 0,
			}
		).insert()
		note = make_sales_return(self.original)
		note.items[0].qty = -3
		note.append("custom_damaged_goods", {"item_code": other.name, "damaged_qty": 1})
		with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			note.insert()

	def test_a_missing_damaged_goods_account_refuses_the_submit_and_posts_nothing(self):
		self._delivered(5, damaged_account=False)
		note = self._return_note(3, 2)
		with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Delivery Note", note.name).submit()
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "docstatus"), 0)
		self.assertIsNone(order_return_inspection.journal_of(note.name))

	def test_a_second_booking_makes_no_second_journal_entry(self):
		self._delivered(5)
		note = self._submit(self._return_note(3, 2))
		first = order_return_inspection.journal_of(note.name)
		self.assertEqual(order_return_inspection.book_damaged_goods(note), first)
		self.assertEqual(
			len(
				frappe.get_all(
					"Journal Entry", filters={"custom_return_delivery_note": note.name, "docstatus": ["<", 2]}
				)
			),
			1,
		)

	def test_cancelling_the_return_cancels_the_loss(self):
		self._delivered(5)
		note = self._submit(self._return_note(3, 2))
		name = order_return_inspection.journal_of(note.name)
		with as_user(self.keeper):
			frappe.get_doc("Delivery Note", note.name).cancel()
		self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 2)

	def test_everything_damaged_closes_the_draft_books_the_loss_and_reopens(self):
		self._delivered(5)
		before = self._stock()
		note = self._return_note(5, 5)

		with commits_held_back(), as_user(self.keeper):
			name = api.finish_inspection(note.name)

		self.assertTrue(name)
		self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 1)
		row = frappe.db.get_value(
			"Delivery Note", note.name, ["docstatus", "custom_inspection_closed"], as_dict=True
		)
		self.assertEqual((row.docstatus, row.custom_inspection_closed), (0, 1))
		self.assertEqual(self._stock(), before)
		self.assertEqual(order_returned.recompute(self.sales_order), 1)
		# a closed draft is not submitted, and an edit of it is refused
		with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Delivery Note", note.name).submit()
		# finishing twice books nothing more
		with commits_held_back(), as_user(self.keeper):
			self.assertEqual(api.finish_inspection(note.name), name)

		with commits_held_back(), as_user(self.keeper):
			api.reopen_inspection(note.name)

		self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_inspection_closed"), 0)
		self.assertEqual(order_returned.recompute(self.sales_order), 0)

	def test_finishing_is_refused_while_a_sound_quantity_is_left(self):
		self._delivered(5)
		note = self._return_note(3, 2)
		with commits_held_back(), as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			api.finish_inspection(note.name)
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_inspection_closed"), 0)
		self.assertIsNone(order_return_inspection.journal_of(note.name))

	def test_a_closed_draft_counts_as_damaged_only(self):
		self._delivered(5)
		note = self._return_note(5, 5)
		with commits_held_back(), as_user(self.keeper):
			api.finish_inspection(note.name)
		row = frappe.get_doc("Delivery Note", self.original).items[0].name
		self.assertEqual(order_return_inspection._used_by_others(self.original, ""), {row: (0, 5)})

	def test_a_note_without_damaged_rows_is_checked_when_another_note_has_damaged_goods(self):
		self._delivered(5)
		self._submit(self._return_note(1, 3))
		second = self._return_note(3, 0)  # ERPNext alone allows 4 sound units back
		with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Delivery Note", second.name).submit()
		self.assertEqual(frappe.db.get_value("Delivery Note", second.name, "docstatus"), 0)

	def test_a_note_without_damaged_rows_is_checked_when_another_note_is_a_closed_draft(self):
		self._delivered(5)
		closed = self._return_note(5, 5)
		with commits_held_back(), as_user(self.keeper):
			api.finish_inspection(closed.name)
		second = self._return_note(1, 0)
		with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Delivery Note", second.name).submit()

	def test_a_sound_note_alone_is_not_refused_by_the_extra_check(self):
		self._delivered(5)
		self._submit(self._return_note(2, 0))
		self._submit(self._return_note(3, 0))

	def test_the_damaged_cost_is_the_stock_rate_times_the_conversion_factor(self):
		self._delivered(5)
		for row in frappe.get_all(
			"Delivery Note Item",
			filters={"parent": self.original},
			pluck="name",
			parent_doctype="Delivery Note",
		):
			frappe.db.set_value("Delivery Note Item", row, "conversion_factor", 12)
		note = self._return_note(3, 2)
		self.assertEqual(flt(note.custom_damaged_goods[0].unit_cost), UNIT_COST * 12)
		# ERPNext's own rate check refuses to submit a note with a faked factor, so book the loss from the draft.
		order_return_inspection.book_damaged_goods(frappe.get_doc("Delivery Note", note.name))
		_name, lines = self._journal_lines(note)
		self.assertEqual(sum(flt(line.debit) for line in lines), 2 * UNIT_COST * 12)

	def test_a_user_who_cannot_submit_cannot_finish(self):
		self._delivered(5)
		note = self._return_note(5, 5)
		reader = f"reader-{frappe.generate_hash(length=8)}@example.com"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": reader,
				"first_name": "Reader",
				"send_welcome_email": 0,
				"roles": [{"role": "Accounts User"}],
			}
		).insert()
		with commits_held_back(), as_user(reader), self.assertRaises(frappe.PermissionError):
			api.finish_inspection(note.name)

	def test_a_return_of_an_order_outside_shopify_cannot_carry_damaged_goods(self):
		self._delivered(5)
		with patch.object(order_return_inspection, "scope_of", return_value=None):
			with as_user(self.keeper), self.assertRaises(frappe.ValidationError):
				self._return_note(3, 2)

	def test_the_shipping_charge_is_not_returned_on_a_partial_return(self):
		dn = self._delivered(5, shipping=100)
		self.assertTrue(
			[
				t
				for t in dn.taxes
				if t.charge_type == "Actual" and t.account_head == self.income and flt(t.tax_amount)
			]
		)
		note = self._return_note(3, 2)
		self.assertFalse(
			[t for t in note.taxes if t.charge_type == "Actual" and t.account_head == self.income]
		)
		self.assertEqual(flt(note.grand_total), flt(note.total))
