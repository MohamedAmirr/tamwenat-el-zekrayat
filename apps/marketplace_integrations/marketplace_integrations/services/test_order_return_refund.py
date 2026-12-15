# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Refund of returned goods and closing of a returned Shopify order (#572, case A: nothing invoiced).

Runs on test.localhost only. The queued jobs are not run by a worker here: the tests call ``process_returned_note`` and
``settle_returned_order`` directly, with the commits held back, as the job does. The keeper (Stock User + Sales User)
submits the return note; an Accounts Manager submits or deletes the refund.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from marketplace_integrations.api import order_return_inspection as api
from marketplace_integrations.services import (
	order_list_status,
	order_refund,
	order_return_inspection,
	order_return_refund,
	test_sales_order_sync,
)
from marketplace_integrations.services.sales_order_sync import sync_sales_order
from marketplace_integrations.services.shopify_payments import mirror_shopify_payments
from marketplace_integrations.services.test_shopify_payments import KASHIER, transaction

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


class IntegrationTestOrderReturnRefund(IntegrationTestCase):
	def setUp(self):
		self.fixtures = test_sales_order_sync.IntegrationTestSalesOrderSync()
		self.fixtures.setUp()
		self.company = self.fixtures.company
		self.cash = frappe.get_all(
			"Account",
			filters={
				"company": self.company,
				"is_group": 0,
				"disabled": 0,
				"account_type": ["in", ["Bank", "Cash"]],
			},
			pluck="name",
			limit=1,
		)[0]
		self.suffix = frappe.generate_hash(length=6)
		self.mode = frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": f"Refund Mode {self.suffix}",
				"type": "Cash",
				"accounts": [{"company": self.company, "default_account": self.cash}],
			}
		).insert()
		self.income = self.fixtures._income_account()
		self.expense = frappe.get_all(
			"Account",
			filters={"company": self.company, "is_group": 0, "disabled": 0, "root_type": "Expense"},
			pluck="name",
			limit=1,
		)[0]
		frappe.db.set_value(
			"Item", self.fixtures.item.name, {"is_stock_item": 1, "valuation_rate": UNIT_COST}
		)
		self.keeper = f"keeper-{self.suffix}@example.com"
		self.accountant = f"accountant-{self.suffix}@example.com"
		for email, name, roles in (
			(self.keeper, "Return Keeper", ["Stock User", "Sales User"]),
			(self.accountant, "Refund Accountant", ["Accounts Manager"]),
		):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": name,
					"send_welcome_email": 0,
					"roles": [{"role": role} for role in roles],
				}
			).insert()

	def _delivered(self, qty=5, paid=None):
		"""A synced, paid (one Receive entry) and delivered Shopify order of ``qty`` units."""
		paid = 100 * qty if paid is None else paid
		make_stock_entry(
			item_code=self.fixtures.item.name,
			target=self.fixtures.warehouse,
			qty=20,
			basic_rate=UNIT_COST,
			company=self.company,
		)
		self.fixtures.suffix = frappe.generate_hash(length=8)
		account = self.fixtures._make_shopify_account(self.income)
		account.append(
			"shopify_payment_gateways",
			{"shopify_gateway": KASHIER, "mode_of_payment": self.mode.name, "clearing_account": self.cash},
		)
		account.erpnext_damaged_goods_account = self.expense
		account.save()
		self.account = account
		order, _mapping = self.fixtures._make_shopify_order(
			account,
			transaction_amount=100 * qty,
			current_quantity=qty,
			payment_transactions=[
				transaction(f"gid://shopify/OrderTransaction/{self.suffix}-1", amount=paid)
			],
		)
		with patch(
			"marketplace_integrations.services.sales_order_sync._mirror_shopify_payments_independently"
		):
			self.assertTrue(sync_sales_order(order.name)["ok"])
		order.reload()
		mirror_shopify_payments(order.name, "Manual")
		self.sales_order = order.erpnext_sales_order
		dn = make_delivery_note(self.sales_order)
		dn.insert()
		dn.submit()
		self.original = dn.name
		return order

	def _return_note(self, sound, damaged=0):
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

	def _process(self, note):
		with commits_held_back():
			order_return_refund.process_returned_note(note.name, self.keeper)

	def _settle(self):
		with commits_held_back():
			return order_return_refund.settle_returned_order(self.sales_order)

	def _draft_of(self, note):
		return order_return_refund.refund_of_note(note.name)

	def _status(self):
		return frappe.db.get_value("Sales Order", self.sales_order, "status")

	def _submit_refund(self, name):
		with as_user(self.accountant):
			doc = frappe.get_doc("Payment Entry", name)
			doc.submit()
		return frappe.get_doc("Payment Entry", name)

	def _set_treatment(self, treatment, account=None):
		self.account.reload()
		self.account.returned_unrefunded_treatment = treatment
		self.account.erpnext_unrefunded_account = account
		self.account.save()

	def test_a_sound_partial_return_drafts_one_refund_for_the_sound_value_only(self):
		self._delivered(5)
		note = self._submit(self._return_note(3, 2))
		self._process(note)

		name = self._draft_of(note)
		self.assertTrue(name)
		pay = frappe.get_doc("Payment Entry", name)
		self.assertEqual((pay.docstatus, pay.payment_type, pay.reference_no), (0, "Pay", self.sales_order))
		self.assertEqual(pay.get("custom_return_delivery_note"), note.name)
		self.assertEqual(flt(pay.paid_amount), order_return_refund.sound_value(note))
		self.assertGreater(flt(pay.paid_amount), 0)
		self.assertLess(flt(pay.paid_amount), 500)
		# a second run makes no second draft
		self._process(note)
		self.assertEqual(len(order_return_refund.marker_refunds(self.sales_order)), 1)
		self.assertNotEqual(self._status(), "Closed")

	def test_sound_value_adds_only_rows_with_a_negative_quantity(self):
		rows = [
			frappe._dict(qty=-2, amount=-200),
			frappe._dict(qty=0, amount=-100),
			frappe._dict(qty=-1, amount=-100),
		]
		self.assertEqual(order_return_refund.sound_value(frappe._dict(items=rows)), 300)

	def test_a_fully_damaged_return_drafts_no_refund(self):
		self._delivered(5)
		note = self._return_note(5, 5)
		with commits_held_back(), as_user(self.keeper):
			api.finish_inspection(note.name)
		self._process(note)
		self.assertIsNone(self._draft_of(note))
		self.assertEqual(order_return_refund.marker_refunds(self.sales_order), [])

	def test_an_unpaid_order_drafts_no_refund(self):
		self._delivered(5)
		for entry in order_refund.refund_entries(self.sales_order):
			doc = frappe.get_doc("Payment Entry", entry)
			doc.flags.ignore_permissions = True
			doc.cancel()
		note = self._submit(self._return_note(2))
		self._process(note)
		self.assertIsNone(self._draft_of(note))

	def test_a_second_note_is_told_to_be_refunded_by_hand(self):
		self._delivered(5)
		first = self._submit(self._return_note(2))
		self._process(first)
		second = self._submit(self._return_note(1))
		self._process(second)
		self.assertIsNone(self._draft_of(second))
		self.assertTrue(self._draft_of(first))
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "Sales Order",
					"reference_name": self.sales_order,
					"content": f"Refund return {second.name} by hand",
				},
			)
		)
		self._process(second)
		self.assertEqual(
			frappe.db.count(
				"Comment",
				{
					"reference_doctype": "Sales Order",
					"reference_name": self.sales_order,
					"comment_type": "Comment",
				},
			),
			1,
		)

	def test_a_full_sound_return_refunded_by_accounts_closes_the_order(self):
		self._delivered(5)
		note = self._submit(self._return_note(5))
		self._process(note)
		name = self._draft_of(note)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", name, "paid_amount")), 500)
		self.assertFalse(self._settle())  # the draft waits

		with commits_held_back():
			self._submit_refund(name)
		self.assertEqual(frappe.db.get_value("Payment Entry", name, "docstatus"), 1)
		self.assertTrue(self._settle())
		self.assertEqual(self._status(), "Closed")
		self.assertEqual(flt(frappe.db.get_value("Sales Order", self.sales_order, "advance_paid")), 0)
		self.assertFalse(self._settle())  # idempotent

	def test_the_amount_not_refunded_is_left_as_credit_by_default(self):
		self._delivered(5)
		note = self._submit(self._return_note(3, 2))
		self._process(note)
		self.assertIsNone(order_return_refund.journal_of_order(self.sales_order))
		self.assertIsNone(order_return_refund.book_unrefunded(self.sales_order))

	def test_the_amount_not_refunded_is_booked_once_to_the_chosen_account(self):
		self._delivered(5)
		self._set_treatment("Income", self.income)
		note = self._submit(self._return_note(3, 2))
		self._process(note)
		with commits_held_back():
			self._submit_refund(self._draft_of(note))
		with commits_held_back():
			order_return_refund.book_unrefunded(self.sales_order)
		journal = order_return_refund.journal_of_order(self.sales_order)
		self.assertTrue(journal)
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 1)
		self.assertEqual(flt(frappe.db.get_value("Journal Entry", journal, "total_debit")), 200)
		with commits_held_back():
			self.assertEqual(order_return_refund.book_unrefunded(self.sales_order), journal)
		self.assertEqual(
			frappe.db.count("Journal Entry", {"custom_return_sales_order": self.sales_order, "docstatus": 1}),
			1,
		)

	def test_deleting_the_draft_declines_it_and_no_new_draft_is_made(self):
		self._delivered(5)
		note = self._submit(self._return_note(3, 2))
		self._process(note)
		name = self._draft_of(note)
		with commits_held_back(), as_user(self.accountant):
			frappe.delete_doc("Payment Entry", name)
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_refund_declined"), 1)
		self._process(note)
		self.assertIsNone(self._draft_of(note))

	def test_cancelling_the_note_deletes_its_draft_refund(self):
		self._delivered(5)
		note = self._submit(self._return_note(2))
		self._process(note)
		name = self._draft_of(note)
		self.assertTrue(name)
		with commits_held_back(), as_user(self.keeper):
			frappe.get_doc("Delivery Note", note.name).cancel()
		self.assertFalse(frappe.db.exists("Payment Entry", name))
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_refund_declined") or 0, 0)

	def test_reopening_is_blocked_while_a_refund_exists_for_the_note(self):
		self._delivered(5)
		note = self._submit(self._return_note(2))
		self._process(note)
		blocker = order_return_inspection.refund_blocker(note)
		self.assertIn(self._draft_of(note), blocker)
		with commits_held_back(), as_user(self.accountant):
			frappe.delete_doc("Payment Entry", self._draft_of(note))
		self.assertIsNone(order_return_inspection.refund_blocker(note))

	def test_the_list_shows_a_waiting_and_a_made_refund(self):
		self._delivered(5)
		note = self._submit(self._return_note(5))
		self._process(note)
		name = self._draft_of(note)
		self.assertEqual(self._pill(), "refund_waiting")
		with commits_held_back():
			self._submit_refund(name)
		self.assertEqual(self._pill(), "refunded")

	def _pill(self):
		order = frappe.get_doc("Sales Order", self.sales_order)
		statuses = frappe.get_all(
			"Payment Entry",
			filters={"payment_type": "Pay", "reference_no": self.sales_order, "docstatus": ["in", [0, 1]]},
			pluck="docstatus",
		)
		return order_list_status.payment_kind(order, 0, statuses)

	def _all_damaged_settled(self):
		"""An order whose every unit came back damaged: no refund draft, then settle."""
		note = self._return_note(5, 5)
		with commits_held_back(), as_user(self.keeper):
			api.finish_inspection(note.name)
		self._process(note)
		self.assertEqual(order_return_refund.marker_refunds(self.sales_order), [])
		return note

	def _receive_unallocated(self):
		return sum(
			flt(frappe.db.get_value("Payment Entry", name, "unallocated_amount")) for name in self._receives
		)

	def test_all_damaged_with_the_default_setting_leaves_the_credit_and_closes(self):
		self._delivered(5)
		self._receives = order_refund.refund_entries(self.sales_order)
		self._all_damaged_settled()  # the job already settled
		self.assertEqual(self._status(), "Closed")
		self.assertFalse(self._settle())
		self.assertEqual(flt(frappe.db.get_value("Sales Order", self.sales_order, "advance_paid")), 0)
		self.assertEqual(self._receive_unallocated(), 500)
		self.assertIsNone(order_return_refund.journal_of_order(self.sales_order))

	def _all_damaged_booked(self, treatment, account):
		self._delivered(5)
		self._receives = order_refund.refund_entries(self.sales_order)
		self._set_treatment(treatment, account)
		self._all_damaged_settled()  # the job already settled
		self.assertEqual(self._status(), "Closed")
		journal = order_return_refund.journal_of_order(self.sales_order)
		self.assertTrue(journal)
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 1)
		self.assertEqual(flt(frappe.db.get_value("Journal Entry", journal, "total_debit")), 500)
		self.assertEqual(self._receive_unallocated(), 0)
		return journal

	def test_all_damaged_booked_as_income_closes(self):
		self._all_damaged_booked("Income", self.income)

	def test_all_damaged_booked_as_a_carrier_receivable_closes(self):
		self._all_damaged_booked("Receivable from carrier", self.cash)

	def test_a_deleted_refund_draft_settles_books_the_leftover_and_closes(self):
		self._delivered(5)
		self._receives = order_refund.refund_entries(self.sales_order)
		self._set_treatment("Income", self.income)
		note = self._submit(self._return_note(5))
		self._process(note)
		with commits_held_back(), as_user(self.accountant):
			frappe.delete_doc("Payment Entry", self._draft_of(note))
		self.assertTrue(self._settle())
		self.assertEqual(self._status(), "Closed")
		journal = order_return_refund.journal_of_order(self.sales_order)
		self.assertEqual(flt(frappe.db.get_value("Journal Entry", journal, "total_debit")), 500)

	def test_settling_twice_books_and_closes_once(self):
		self._delivered(5)
		self._receives = order_refund.refund_entries(self.sales_order)
		self._set_treatment("Income", self.income)
		self._all_damaged_settled()
		self.assertFalse(self._settle())
		self.assertFalse(self._settle())
		self.assertEqual(
			frappe.db.count("Journal Entry", {"custom_return_sales_order": self.sales_order, "docstatus": 1}),
			1,
		)
		self.assertEqual(self._status(), "Closed")
