# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Refund of returned goods and closing of a returned Shopify order (#572, case A: nothing invoiced).

Runs on test.localhost only. The queued jobs are not run by a worker here: the tests call ``process_returned_note`` and
``settle_returned_order`` directly, with the commits held back, as the job does. The keeper (Stock User + Sales User)
submits the return note; an Accounts Manager submits or deletes the refund.
"""

from contextlib import contextmanager
from unittest.mock import ANY, patch

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice, make_sales_return
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from frappe.tests import IntegrationTestCase
from frappe.utils import flt, now_datetime

from marketplace_integrations.api import order_return_inspection as api
from marketplace_integrations.services import (
	marketplace_attention,
	order_cancel,
	order_list_status,
	order_refund,
	order_return_inspection,
	order_return_refund,
	test_sales_order_sync,
)
from marketplace_integrations.services import marketplace_outbound as outbound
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
	# The rollback is held back too: the seam rolls back after a Shopify failure, which would also undo the Error row
	# that the (held back) commit was to keep.
	with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
		yield


class IntegrationTestOrderReturnRefund(IntegrationTestCase):
	def setUp(self):
		self.fixtures = test_sales_order_sync.IntegrationTestSalesOrderSync()
		self.fixtures.setUp()
		# Nothing here may reach Shopify: the HTTP call of the refund record and the Shopify cancel step are mocked.
		self.real_cancel_on_platform = order_cancel._cancel_on_platform
		for target, name in (
			("marketplace_integrations.integrations.shopify.orders.record_refund", "record_refund"),
			("marketplace_integrations.services.order_cancel._cancel_on_platform", "cancel_on_platform"),
		):
			patcher = patch(target)
			setattr(self, name, patcher.start())
			self.addCleanup(patcher.stop)
		self.record_refund.return_value = {"refund_id": "gid://shopify/Refund/1"}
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
		# Not the cost of goods sold account of the original rows, so a debit/credit swap fails a test.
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
		# Frappe refuses more than 60 new Users an hour (user.py `throttle_user_creation`); two per test pass that in one class.
		frappe.local.conf.throttle_user_limit = 100000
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
		statuses = order_list_status._refund_docstatuses_by_order([self.sales_order]).get(
			self.sales_order, ()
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

	def test_the_loss_debits_the_damaged_goods_account_and_credits_the_cost_of_goods_sold(self):
		self._delivered(5)
		note = self._submit(self._return_note(3, 2))
		cogs = frappe.get_doc("Delivery Note", self.original).items[0].expense_account
		self.assertNotEqual(cogs, self.expense)
		lines = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": order_return_inspection.journal_of(note.name)},
			fields=["account", "debit_in_account_currency as debit", "credit_in_account_currency as credit"],
			parent_doctype="Journal Entry",
		)
		self.assertEqual(
			[(line.account, flt(line.debit)) for line in lines if flt(line.debit)],
			[(self.expense, 2 * UNIT_COST)],
		)
		self.assertEqual(
			[(line.account, flt(line.credit)) for line in lines if flt(line.credit)],
			[(cogs, 2 * UNIT_COST)],
		)

	def test_a_second_note_owed_by_hand_is_not_booked_or_closed_until_refunded_or_declined(self):
		self._delivered(5)
		self._set_treatment("Income", self.income)
		first = self._submit(self._return_note(2))
		self._process(first)
		with commits_held_back():
			self._submit_refund(self._draft_of(first))
		second = self._submit(self._return_note(3))
		self._process(second)  # "Refund return {0} by hand": no draft for the second note
		self.assertIsNone(self._draft_of(second))
		self.assertFalse(self._settle())
		self.assertNotEqual(self._status(), "Closed")
		self.assertIsNone(order_return_refund.journal_of_order(self.sales_order))
		# once the second note is declined (or refunded) settle goes on: the 300 left is booked and the order closes
		frappe.db.set_value("Delivery Note", second.name, "custom_refund_declined", 1)
		self.assertTrue(self._settle())
		self.assertEqual(self._status(), "Closed")
		journal = order_return_refund.journal_of_order(self.sales_order)
		self.assertEqual(flt(frappe.db.get_value("Journal Entry", journal, "total_debit")), 300)

	def test_reopening_is_refused_once_the_order_is_closed_or_the_unrefunded_amount_is_booked(self):
		self._delivered(5)
		self._receives = order_refund.refund_entries(self.sales_order)
		self._set_treatment("Income", self.income)
		note = self._all_damaged_settled()
		self.assertEqual(self._status(), "Closed")
		journal = order_return_refund.journal_of_order(self.sales_order)
		self.assertTrue(journal)
		draft = frappe.get_doc("Delivery Note", note.name)
		self.assertIn(journal, order_return_inspection.refund_blocker(draft))
		with commits_held_back(), as_user(self.keeper), self.assertRaises(frappe.ValidationError):
			api.reopen_inspection(note.name)
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_inspection_closed"), 1)
		# Closed alone is enough
		frappe.db.set_value("Journal Entry", journal, "custom_return_sales_order", None)
		self.assertIn(self.sales_order, order_return_inspection.refund_blocker(draft))

	def test_editing_the_reference_no_of_a_case_a_draft_does_not_break_the_link(self):
		self._delivered(5)
		note = self._submit(self._return_note(3))
		self._process(note)
		name = self._draft_of(note)
		frappe.db.set_value("Payment Entry", name, "reference_no", "CHEQUE-77")
		with commits_held_back():
			self._submit_refund(name)
		linked = frappe.db.get_value("Payment Entry", name, "custom_linked_payments")
		self.assertTrue(linked and linked != "[]")
		self.assertEqual(order_refund.refund_entries(self.sales_order), [])
		self.assertEqual(flt(frappe.db.get_value("Sales Order", self.sales_order, "advance_paid")), 0)
		self.assertEqual(
			order_return_refund.order_of_refund(frappe.get_doc("Payment Entry", name)), self.sales_order
		)

	def test_a_submitted_refund_that_was_not_linked_is_not_booked_against(self):
		self._delivered(5)
		self._set_treatment("Income", self.income)
		note = self._submit(self._return_note(5))
		self._process(note)
		name = self._draft_of(note)
		with commits_held_back():
			self._submit_refund(name)
		frappe.db.set_value("Payment Entry", name, "custom_linked_payments", None)
		self.assertFalse(self._settle())
		self.assertNotEqual(self._status(), "Closed")

	# -- case B (#573): the order was invoiced, delivered, then returned ---------------------------------------------

	def _invoiced(self, qty=5, paid=True):
		"""A delivered order that is invoiced like the auto invoice does: the advance moves to the invoice. With
		``paid=False`` the payment is cancelled first (cash on delivery: the invoice is outstanding)."""
		self._delivered(qty)
		if not paid:
			for entry in order_refund.refund_entries(self.sales_order):
				doc = frappe.get_doc("Payment Entry", entry)
				doc.flags.ignore_permissions = True
				doc.cancel()
		invoice = make_sales_invoice(self.original)
		invoice.set_advances()
		invoice.insert()
		invoice.submit()
		self.invoice = invoice.name
		return invoice

	def _credit_note(self, note):
		"""The Credit Note as the prod Server Script "Auto Invoice - On Delivery Note Submit" makes it: ERPNext's
		``make_sales_invoice`` of the submitted return note, with ``return_against`` set to the original invoice."""
		credit = make_sales_invoice(note.name)
		credit.return_against = self.invoice
		credit.insert()
		credit.submit()
		return credit

	def _outstanding(self, invoice):
		return flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"))

	def test_b_paid_invoice_drafts_a_refund_against_the_credit_note_and_accounts_submits_it(self):
		self._invoiced(5)
		note = self._submit(self._return_note(3))
		credit = self._credit_note(note)
		self.assertEqual((self._outstanding(credit.name), self._outstanding(self.invoice)), (-300, 0))
		self._process(note)

		name = self._draft_of(note)
		self.assertTrue(name)
		pay = frappe.get_doc("Payment Entry", name)
		self.assertEqual((pay.docstatus, pay.payment_type, flt(pay.paid_amount)), (0, "Pay", 300))
		self.assertFalse(pay.reference_no)
		self.assertEqual(pay.mode_of_payment, self.mode.name)
		self.assertEqual(pay.paid_from, self.cash)
		self.assertEqual(pay.get("custom_return_delivery_note"), note.name)
		self.assertEqual(
			[(r.reference_name, flt(r.allocated_amount)) for r in pay.references], [(credit.name, -300)]
		)
		self.assertIn(note.name, pay.remarks)
		self.assertTrue(frappe.db.exists("ToDo", {"reference_type": "Payment Entry", "reference_name": name}))
		self.assertFalse(order_refund.is_refund_entry(pay))
		self.assertEqual(order_return_refund.order_of_refund(pay), self.sales_order)
		self.assertEqual([r.name for r in order_return_refund.marker_refunds(self.sales_order)], [name])
		self.assertEqual(self._pill_b(), "refund_waiting")
		# a second run makes no second draft and no Comment
		self._process(note)
		self.assertEqual(len(order_return_refund.marker_refunds(self.sales_order)), 1)

		with commits_held_back():
			self._submit_refund(name)
		self.assertEqual(self._outstanding(credit.name), 0)
		self.assertEqual(self._pill_b(), "refunded")

	def _pill_b(self):
		order = frappe.get_doc("Sales Order", self.sales_order)
		statuses = order_list_status._refund_docstatuses_by_order([self.sales_order]).get(
			self.sales_order, ()
		)
		return order_list_status.payment_kind(order, 0, statuses)

	def test_b_an_invoice_that_is_not_paid_makes_no_draft_and_no_comment(self):
		self._invoiced(5, paid=False)
		self.assertEqual(self._outstanding(self.invoice), 500)
		note = self._submit(self._return_note(3))
		credit = self._credit_note(note)
		self.assertEqual(self._outstanding(credit.name), -300)
		self._process(note)
		self.assertIsNone(self._draft_of(note))
		self.assertFalse(
			frappe.db.exists("Comment", {"reference_name": self.sales_order, "comment_type": "Comment"})
		)

	def test_b_no_credit_note_comments_asks_accounts_and_keeps_the_order_open(self):
		self._invoiced(5)
		note = self._submit(self._return_note(5))
		self._process(note)
		self.assertIsNone(self._draft_of(note))
		text = f"No Credit Note was made for return {note.name}. Make it, then refund by hand."
		self.assertTrue(
			frappe.db.exists(
				"Comment", {"reference_name": self.sales_order, "comment_type": "Comment", "content": text}
			)
		)
		self.assertTrue(
			frappe.db.exists(
				"ToDo",
				{
					"reference_type": "Sales Order",
					"reference_name": self.sales_order,
					"allocated_to": self.accountant,
				},
			)
		)
		self.assertNotEqual(self._status(), "Closed")
		self.assertFalse(self._settle())
		self._process(note)  # a second run adds no second Comment
		self.assertEqual(
			frappe.db.count("Comment", {"reference_name": self.sales_order, "comment_type": "Comment"}), 1
		)

	def test_b_a_payment_without_a_mode_still_gets_a_draft(self):
		self._delivered(5)
		for entry in order_refund.refund_entries(self.sales_order):
			frappe.db.set_value("Payment Entry", entry, "mode_of_payment", None)
		invoice = make_sales_invoice(self.original)
		invoice.set_advances()
		invoice.insert()
		invoice.submit()
		self.invoice = invoice.name
		note = self._submit(self._return_note(3))
		self._credit_note(note)
		self._process(note)
		name = self._draft_of(note)
		self.assertTrue(name)
		pay = frappe.get_doc("Payment Entry", name)
		self.assertFalse(pay.mode_of_payment)
		self.assertEqual(flt(pay.paid_amount), 300)

	def test_b_a_bank_account_gets_the_credit_note_as_reference_so_the_draft_is_valid(self):
		bank = frappe.get_all(
			"Account",
			filters={"company": self.company, "is_group": 0, "disabled": 0, "account_type": "Bank"},
			pluck="name",
			limit=1,
		)
		if not bank:
			self.skipTest("the test company has no Bank account")
		self.mode.reload()
		self.mode.accounts[0].default_account = bank[0]
		self.mode.save()
		self._invoiced(5)
		note = self._submit(self._return_note(3))
		credit = self._credit_note(note)
		self._process(note)
		pay = frappe.get_doc("Payment Entry", self._draft_of(note))
		self.assertEqual((pay.paid_from, pay.reference_no), (bank[0], credit.name))
		self.assertFalse(order_refund.is_refund_entry(pay))

	def test_b_two_returns_make_two_drafts_each_capped_by_its_credit_note(self):
		self._invoiced(5)
		first = self._submit(self._return_note(2))
		self._credit_note(first)
		second = self._submit(self._return_note(1))
		self._credit_note(second)
		self._process(first)
		self._process(second)
		amounts = sorted(
			flt(frappe.db.get_value("Payment Entry", self._draft_of(note), "paid_amount"))
			for note in (first, second)
		)
		self.assertEqual(amounts, [100, 200])
		self.assertEqual(len(order_return_refund.marker_refunds(self.sales_order)), 2)
		self.assertFalse(self._settle())  # drafts wait

	def test_b_the_refund_is_capped_by_what_was_paid(self):
		self._invoiced(5)
		note = self._submit(self._return_note(3))
		credit = self._credit_note(note)
		# the customer paid 100 only: the invoice is 400 outstanding
		frappe.db.set_value("Sales Invoice", self.invoice, "outstanding_amount", 400)
		self._process(note)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", self._draft_of(note), "paid_amount")), 100)
		self.assertEqual(self._outstanding(credit.name), -300)

	def test_b_the_second_refund_is_capped_by_what_the_first_already_gives_back(self):
		self._invoiced(5)
		# the customer paid 200 only: the invoice is 300 outstanding
		frappe.db.set_value("Sales Invoice", self.invoice, "outstanding_amount", 300)
		first = self._submit(self._return_note(3))
		self._credit_note(first)
		second = self._submit(self._return_note(2))
		self._credit_note(second)
		self._process(first)
		self._process(second)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", self._draft_of(first), "paid_amount")), 200)
		self.assertIsNone(self._draft_of(second))

	def test_b_the_pills_follow_the_refund_of_a_case_b_order(self):
		self._invoiced(5)
		note = self._submit(self._return_note(3))
		self._credit_note(note)
		self.assertNotIn(self._pill(), ("refund_waiting", "refunded"))
		self._process(note)
		self.assertEqual(self._pill(), "refund_waiting")
		with commits_held_back():
			self._submit_refund(self._draft_of(note))
		self.assertEqual(self._pill(), "refunded")

	def test_b_everything_back_and_refunded_closes_the_order_and_calls_the_shopify_seam(self):
		self._invoiced(5)
		note = self._submit(self._return_note(5))
		self._credit_note(note)
		self._process(note)
		name = self._draft_of(note)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", name, "paid_amount")), 500)
		self.assertNotEqual(self._status(), "Closed")
		with commits_held_back():
			self._submit_refund(name)
		with commits_held_back(), patch.object(order_return_refund, "h2_shopify_seam") as seam:
			order_return_refund.run_refund_submitted_job(name, self.sales_order)
		self.assertEqual(seam.call_args_list[0].args, (self.sales_order,))
		self.assertEqual(seam.call_args_list[0].kwargs, {"payment_entry": name})
		self.assertEqual(seam.call_args_list[1].kwargs, {"closing": True})
		self.assertEqual(self._status(), "Closed")
		self.assertIsNone(order_return_refund.journal_of_order(self.sales_order))
		self.assertFalse(self._settle())

	def test_b_deleting_the_draft_declines_it_and_settle_closes_without_a_journal(self):
		self._invoiced(5)
		self._set_treatment("Income", self.income)
		note = self._submit(self._return_note(5))
		self._credit_note(note)
		self._process(note)
		with commits_held_back(), as_user(self.accountant):
			frappe.delete_doc("Payment Entry", self._draft_of(note))
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_refund_declined"), 1)
		self._process(note)
		self.assertIsNone(self._draft_of(note))
		self.assertTrue(self._settle() or self._status() == "Closed")
		self.assertEqual(self._status(), "Closed")
		self.assertIsNone(order_return_refund.journal_of_order(self.sales_order))

	def test_b_the_submit_hook_queues_the_settle_job_for_the_order_of_the_note(self):
		self._invoiced(5)
		note = self._submit(self._return_note(3))
		self._credit_note(note)
		self._process(note)
		name = self._draft_of(note)
		with commits_held_back(), patch("frappe.enqueue") as enqueue:
			self._submit_refund(name)
		jobs = [call for call in enqueue.call_args_list if "run_refund_submitted_job" in str(call.args)]
		self.assertEqual(len(jobs), 1)
		self.assertEqual(jobs[0].kwargs["sales_order"], self.sales_order)

	def test_b_cancelling_the_note_deletes_its_draft_refund(self):
		self._invoiced(5)
		note = self._submit(self._return_note(2))
		credit = self._credit_note(note)
		self._process(note)
		name = self._draft_of(note)
		self.assertTrue(name)
		credit.reload()
		credit.flags.ignore_permissions = True
		credit.cancel()
		with commits_held_back(), as_user(self.keeper):
			frappe.get_doc("Delivery Note", note.name).cancel()
		self.assertFalse(frappe.db.exists("Payment Entry", name))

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

	# -- Telling Shopify (#572 h2, #573 f) --------------------------------------------------------------------------

	def _refund_submitted(self, sound=5):
		"""A delivered order, a return note of ``sound`` units and its refund submitted by Accounts. Returns
		(marketplace order, refund name)."""
		order = self._delivered(5)
		note = self._submit(self._return_note(sound))
		self._process(note)
		name = self._draft_of(note)
		with commits_held_back():
			self._submit_refund(name)
		return order, name

	def _tell(self, name):
		with commits_held_back():
			order_return_refund.h2_shopify_seam(self.sales_order, payment_entry=name)

	def _action_logs(self, order, action, status):
		return [
			log
			for log in frappe.get_all(
				"Marketplace Sync Log",
				filters={"marketplace_order": order.name, "sync_type": "Order Action", "status": status},
				fields=["request_data", "name"],
			)
			if frappe.parse_json(log.request_data).get("action") == action
		]

	def _attention(self, order):
		return [
			item
			for item in marketplace_attention.get_attention_items(
				{"problem_type": marketplace_attention.SHOPIFY_RETURN_UPDATE}
			)
			if item["reference_name"] == order.name
		]

	def test_the_submitted_refund_is_recorded_on_shopify_once_with_the_payment_entry_as_the_key(self):
		order, name = self._refund_submitted(3)
		self._tell(name)
		self._tell(name)  # a retry or a second job
		self.record_refund.assert_called_once()
		account, gid, key, note = self.record_refund.call_args.args
		self.assertEqual(
			(account, gid, key),
			(order.marketplace_account, order.external_order_id, f"{order.external_order_id}:{name}"),
		)
		self.assertIn(name, note)
		self.assertIsNotNone(frappe.db.get_value("Payment Entry", name, outbound.REFUND_RECORDED_MARKER))
		self.assertEqual(len(self._action_logs(order, outbound.ORDER_ACTION_REFUND, "Success")), 1)
		self.assertEqual(self._attention(order), [])

	def test_a_refund_nobody_submitted_is_not_recorded(self):
		self._delivered(5)
		note = self._submit(self._return_note(3))
		self._process(note)
		with self.assertRaises(frappe.ValidationError), commits_held_back():
			outbound.record_shopify_refund(self.sales_order, self._draft_of(note))
		self.record_refund.assert_not_called()

	def test_a_failed_shopify_refund_does_not_stop_the_settle_and_shows_in_needs_attention(self):
		order, name = self._refund_submitted(5)
		self.record_refund.side_effect = frappe.ValidationError("Shopify said no")
		with commits_held_back():
			order_return_refund.run_refund_submitted_job(name, self.sales_order)
		self.assertEqual(self._status(), "Closed")
		self.assertIsNone(frappe.db.get_value("Payment Entry", name, outbound.REFUND_RECORDED_MARKER))
		self.assertEqual(len(self._action_logs(order, outbound.ORDER_ACTION_REFUND, "Error")), 1)
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "Sales Order",
					"reference_name": self.sales_order,
					"content": ["like", f"Shopify was not told about refund {name}%Shopify said no%"],
				},
			)
		)
		rows = self._attention(order)
		self.assertEqual(len(rows), 1)
		self.assertIn(name, rows[0]["explanation"])
		# a later success for the same Payment Entry clears the row
		self.record_refund.side_effect = None
		self._tell(name)
		self.assertEqual(self._attention(order), [])
		self.assertIsNotNone(frappe.db.get_value("Payment Entry", name, outbound.REFUND_RECORDED_MARKER))

	def test_a_fully_returned_order_is_cancelled_on_shopify_before_the_erpnext_close(self):
		self._refund_submitted(5)
		statuses = []
		self.cancel_on_platform.side_effect = lambda *args, **kwargs: statuses.append(self._status())
		with commits_held_back():
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
		self.cancel_on_platform.assert_called_once_with(
			self.sales_order,
			order_return_refund.SHOPIFY_RETURN_CANCEL_REASON,
			require_confirmed=True,
			pending_message=ANY,
		)
		self.assertNotEqual(statuses, ["Closed"])
		self.assertEqual(self._status(), "Closed")

	def test_when_shopify_refuses_the_cancel_the_order_is_still_closed_with_a_comment_and_a_row(self):
		order, _name = self._refund_submitted(5)
		self.cancel_on_platform.side_effect = order_cancel.Stopped("Shopify fulfillment has started.")
		with commits_held_back():
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
		self.assertEqual(self._status(), "Closed")
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "Sales Order",
					"reference_name": self.sales_order,
					"content": [
						"like",
						"%Shopify did not cancel this returned order%fulfillment has started%",
					],
				},
			)
		)
		rows = self._attention(order)
		self.assertEqual(len(rows), 1)
		self.assertIn("fulfillment has started", rows[0]["explanation"])
		# the row clears once Shopify reports the order cancelled
		frappe.db.set_value("Marketplace Order", order.name, "cancelled_at", frappe.utils.now_datetime())
		self.assertEqual(self._attention(order), [])

	def test_an_order_that_is_not_a_shopify_order_is_not_told_anything(self):
		order, name = self._refund_submitted(5)
		frappe.db.set_value("Sales Order", self.sales_order, "custom_marketplace_order", None)
		self._tell(name)
		with commits_held_back():
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
		self.record_refund.assert_not_called()
		self.cancel_on_platform.assert_not_called()
		self.assertEqual(self._attention(order), [])

	# -- Review fixes: own refund evidence, skip rules, guards after the re-lock, Retry ----------------------------------

	def _marketplace_order(self):
		return frappe.get_doc("Marketplace Order", frappe.db.get_value("Sales Order", self.sales_order, "custom_marketplace_order"))

	def _own_refund_is_not_new_evidence(self):
		"""``name`` was recorded on Shopify: the order then lists our refund (as the next import does) and nothing
		replans; another refund id still does."""
		from marketplace_integrations.integrations.shopify import order_reconciliation

		mo = self._marketplace_order().name
		frappe.db.set_value("Marketplace Order", mo, "refunds", frappe.as_json([{"id": "gid://shopify/Refund/1"}]))
		self.assertTrue(order_reconciliation.build_evidence(self._marketplace_order()).get("refund"))  # not ours yet
		return mo, order_reconciliation

	def test_the_refund_we_record_is_not_new_refund_evidence_case_a_partial_return(self):
		_order, name = self._refund_submitted(3)
		mo, order_reconciliation = self._own_refund_is_not_new_evidence()
		self._tell(name)
		self.assertNotIn("refund", order_reconciliation.build_evidence(self._marketplace_order()))
		frappe.db.set_value(
			"Marketplace Order",
			mo,
			"refunds",
			frappe.as_json([{"id": "gid://shopify/Refund/1"}, {"id": "gid://shopify/Refund/2"}]),
		)
		self.assertTrue(order_reconciliation.build_evidence(self._marketplace_order()).get("refund"))

	def test_the_refund_we_record_is_not_new_refund_evidence_case_b_partial_return(self):
		self._invoiced(5)
		note = self._submit(self._return_note(3))
		self._credit_note(note)
		self._process(note)
		name = self._draft_of(note)
		with commits_held_back():
			self._submit_refund(name)
		_mo, order_reconciliation = self._own_refund_is_not_new_evidence()
		self._tell(name)
		self.assertNotIn("refund", order_reconciliation.build_evidence(self._marketplace_order()))

	def test_the_refund_detected_notification_ignores_only_our_own_refund(self):
		_order, name = self._refund_submitted(3)
		self._tell(name)
		doc = self._marketplace_order()
		doc.refunds = frappe.as_json([{"id": "gid://shopify/Refund/1"}])
		self.assertFalse(doc.has_new_foreign_refund)  # no earlier refunds, only ours is new
		doc.refunds = frappe.as_json([{"id": "gid://shopify/Refund/1"}, {"id": "gid://shopify/Refund/7"}])
		self.assertTrue(doc.has_new_foreign_refund)
		notification = frappe.get_cached_doc("Notification", "Refund Detected on Marketplace Order")
		self.assertIn("has_new_foreign_refund", notification.condition)

	def _fulfilled_on_shopify(self, fulfilled):
		mo = self._marketplace_order().name
		for row in frappe.get_all(
			"Marketplace Order Item", filters={"parent": mo}, fields=["name", "current_quantity"]
		):
			frappe.db.set_value(
				"Marketplace Order Item",
				row.name,
				{
					"fulfillment_quantities_known": 1,
					"unfulfilled_quantity": 0 if fulfilled else row.current_quantity,
				},
			)

	@contextmanager
	def _real_cancel_step(self):
		"""The real eligibility check and cancel step; only the Shopify HTTP calls and the refresh are mocked."""
		self.cancel_on_platform.side_effect = self.real_cancel_on_platform
		with (
			patch(
				"marketplace_integrations.integrations.shopify.orders.cancel_order",
				return_value={"job_id": "gid://shopify/OrderCancelJobResult/1"},
			) as cancel,
			patch(
				"marketplace_integrations.integrations.shopify.orders.poll_order_cancel_job",
				return_value={"status": "SUCCEEDED"},
			),
			patch.object(outbound, "_upsert_returned_order", return_value=True),
		):
			yield cancel

	def _skip_comment(self):
		return frappe.db.exists(
			"Comment",
			{
				"reference_doctype": "Sales Order",
				"reference_name": self.sales_order,
				"content": ["like", "%Shopify was not asked to cancel it because%"],
			},
		)

	def test_a_returned_order_fulfilled_on_shopify_is_not_asked_to_cancel_and_has_no_attention_row(self):
		order, _name = self._refund_submitted(5)
		self._fulfilled_on_shopify(True)
		with self._real_cancel_step() as cancel, commits_held_back():
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
			order_return_refund.settle_returned_order(self.sales_order)
		cancel.assert_not_called()
		self.assertEqual(self._status(), "Closed")
		self.assertEqual(
			frappe.db.count(
				"Comment",
				{
					"reference_doctype": "Sales Order",
					"reference_name": self.sales_order,
					"content": ["like", "%Shopify was not asked to cancel it because%fulfilled on Shopify%"],
				},
			),
			1,
		)
		self.assertEqual(self._attention(order), [])

	def test_a_billed_order_is_not_asked_to_cancel(self):
		self._invoiced(5)
		note = self._submit(self._return_note(5))
		self._credit_note(note)
		self._process(note)
		with commits_held_back():
			self._submit_refund(self._draft_of(note))
		self._fulfilled_on_shopify(False)
		with self._real_cancel_step() as cancel, commits_held_back():
			order_return_refund.settle_returned_order(self.sales_order)
		cancel.assert_not_called()
		self.assertTrue(self._skip_comment())
		self.assertEqual(self._status(), "Closed")

	def test_an_unfulfilled_unbilled_returned_order_is_asked_to_cancel(self):
		self._refund_submitted(5)
		self._fulfilled_on_shopify(False)
		with self._real_cancel_step() as cancel, commits_held_back():
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
		cancel.assert_called_once()
		self.assertFalse(self._skip_comment())

	def test_settle_is_false_when_the_cancel_refresh_already_closed_the_order(self):
		self._refund_submitted(5)

		def close(*args, **kwargs):
			frappe.get_doc("Sales Order", self.sales_order).update_status("Closed")

		self.cancel_on_platform.side_effect = close
		with commits_held_back():
			self.assertFalse(order_return_refund.settle_returned_order(self.sales_order))
		self.assertEqual(self._status(), "Closed")

	def test_the_guards_are_checked_again_after_the_shopify_cancel_and_the_order_is_not_closed(self):
		self._refund_submitted(5)
		with (
			commits_held_back(),
			patch.object(order_return_refund, "_blocked_from_closing", side_effect=[False, True]) as blocked,
			patch.object(order_return_refund, "book_unrefunded") as book,
		):
			self.assertFalse(order_return_refund.settle_returned_order(self.sales_order))
		self.assertEqual(blocked.call_count, 2)
		book.assert_called_once()  # the bookings come first, before the Shopify cancel
		self.cancel_on_platform.assert_called_once()
		self.assertNotEqual(self._status(), "Closed")

	def test_the_bookings_are_made_and_committed_before_the_shopify_cancel(self):
		self._refund_submitted(5)
		order_of_calls = []
		with (
			patch.object(frappe.db, "commit", side_effect=lambda: order_of_calls.append("commit")),
			patch.object(frappe.db, "rollback"),
			patch.object(
				order_return_refund, "book_unrefunded", side_effect=lambda *a, **k: order_of_calls.append("book")
			),
		):
			self.cancel_on_platform.side_effect = lambda *a, **k: order_of_calls.append("cancel")
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
		self.assertEqual(order_of_calls[:3], ["book", "commit", "cancel"])
		self.assertEqual(self._status(), "Closed")

	def test_a_failed_booking_never_leaves_the_order_cancelled_on_shopify(self):
		self._refund_submitted(5)
		with (
			commits_held_back(),
			patch.object(order_return_refund, "book_unrefunded", side_effect=frappe.ValidationError("no books")),
			self.assertRaises(frappe.ValidationError),
		):
			order_return_refund.settle_returned_order(self.sales_order)
		self.cancel_on_platform.assert_not_called()
		self.assertNotEqual(self._status(), "Closed")

	def test_a_refund_draft_after_the_shopify_cancel_keeps_the_order_open_and_a_later_settle_closes_it(self):
		from marketplace_integrations.services import sales_order_reconciliation as reconciliation

		self._refund_submitted(5)
		with (
			commits_held_back(),
			patch.object(order_return_refund, "_blocked_from_closing", side_effect=[False, True]),
		):
			self.assertFalse(order_return_refund.settle_returned_order(self.sales_order))
		self.assertNotEqual(self._status(), "Closed")
		# the inbound sync (Shopify now says cancelled) must not close it while settle may not
		plan = {"outcome": reconciliation.CLOSE_REMAINDER, "changes": [], "message": "x"}
		with patch.object(order_return_refund, "_blocked_from_closing", return_value=True):
			held = reconciliation.hold_cancel_for_draft_documents(plan, self.sales_order)
		self.assertEqual(held["outcome"], reconciliation.NEEDS_ATTENTION)
		# once settle may close it, the planner's close is not held and a later settle closes the order
		self.assertIs(reconciliation.hold_cancel_for_draft_documents(plan, self.sales_order), plan)
		self.assertTrue(self._settle())
		self.assertEqual(self._status(), "Closed")

	def test_the_planner_close_is_not_held_for_an_order_that_is_not_returned(self):
		from marketplace_integrations.services import sales_order_reconciliation as reconciliation

		self._refund_submitted(5)
		frappe.db.set_value("Sales Order", self.sales_order, "custom_returned", 0)
		plan = {"outcome": reconciliation.CLOSE_REMAINDER, "changes": [], "message": "x"}
		with patch.object(order_return_refund, "_blocked_from_closing", return_value=True):
			self.assertIs(reconciliation.hold_cancel_for_draft_documents(plan, self.sales_order), plan)

	def test_a_settle_without_a_shopify_call_makes_no_extra_commit(self):
		self._refund_submitted(5)
		frappe.db.set_value("Sales Order", self.sales_order, "custom_marketplace_order", None)
		with patch.object(frappe.db, "commit") as commit, patch.object(frappe.db, "rollback"):
			self.assertTrue(order_return_refund.settle_returned_order(self.sales_order))
		commit.assert_not_called()

	def test_the_closing_cancel_that_shopify_has_not_confirmed_says_so_in_its_own_words(self):
		order, _name = self._refund_submitted(5)
		self._fulfilled_on_shopify(False)
		with self._real_cancel_step(), commits_held_back():
			with patch(
				"marketplace_integrations.integrations.shopify.orders.poll_order_cancel_job", return_value=None
			):
				order_return_refund.settle_returned_order(self.sales_order)
		rows = self._attention(order)
		self.assertEqual(len(rows), 1)
		self.assertNotIn("Press Cancel Order again", rows[0]["explanation"])
		self.assertIn("until Shopify reports", rows[0]["explanation"])

	def test_a_failed_refund_row_is_dropped_once_the_payment_entry_is_marked_recorded_or_cancelled(self):
		order, name = self._refund_submitted(5)
		self.record_refund.side_effect = frappe.ValidationError("Shopify said no")
		with commits_held_back():
			order_return_refund.run_refund_submitted_job(name, self.sales_order)
		self.assertEqual(len(self._attention(order)), 1)
		# recorded by another path (no Success row): the marker alone clears the row
		frappe.db.set_value("Payment Entry", name, outbound.REFUND_RECORDED_MARKER, now_datetime())
		self.assertEqual(self._attention(order), [])
		frappe.db.set_value("Payment Entry", name, outbound.REFUND_RECORDED_MARKER, None)
		self.assertEqual(len(self._attention(order)), 1)
		# a cancelled refund has nothing left to tell Shopify
		frappe.db.set_value("Payment Entry", name, "docstatus", 2)
		self.assertEqual(self._attention(order), [])

	def test_retry_queues_the_record_again_only_for_an_unrecorded_refund_of_returned_goods(self):
		_order, name = self._refund_submitted(3)
		with patch("frappe.enqueue") as enqueue:
			self.assertEqual(order_return_refund.queue_refund_retry(name), self.sales_order)
		self.assertIn("run_refund_submitted_job", str(enqueue.call_args))
		self.assertEqual(enqueue.call_args.kwargs["payment_entry"], name)
		# the same job id as on_refund_submit, so a Retry and the submit job never run twice at once
		self.assertEqual(enqueue.call_args.kwargs["job_id"], f"order-return-settle|{name}")
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
		self._tell(name)
		with self.assertRaises(frappe.ValidationError):
			order_return_refund.queue_refund_retry(name)
		with self.assertRaises(frappe.ValidationError):
			order_return_refund.queue_refund_retry("ACC-PAY-DOES-NOT-EXIST")

	def test_the_retry_api_is_post_only_and_checks_permissions(self):
		from marketplace_integrations.api import marketplace_outbound as api_outbound

		_order, name = self._refund_submitted(3)
		with patch("frappe.enqueue") as enqueue:
			with as_user(self.keeper), self.assertRaises(frappe.PermissionError):
				api_outbound.retry_shopify_refund(name)
			enqueue.assert_not_called()
			self.assertEqual(api_outbound.retry_shopify_refund(name), {"ok": True, "queued": True})
			enqueue.assert_called_once()
		self.assertIn(
			"POST", tuple(frappe.allowed_http_methods_for_whitelisted_func[api_outbound.retry_shopify_refund])
		)
