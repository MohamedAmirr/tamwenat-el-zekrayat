# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Refund of a paid Shopify order (#563): a sales user only causes a DRAFT Pay Payment Entry (and a ToDo for the
Accounts Manager users); Accounts submits it and the on_submit hook links the original payments. Runs inside the class
transaction (the tests that need a commit patch it)."""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt, nowdate

from marketplace_integrations.api import marketplace_outbound as api
from marketplace_integrations.services import order_cancel, order_refund, test_sales_order_sync
from marketplace_integrations.services.marketplace_attention import _collect_payment_excess
from marketplace_integrations.services.sales_order_sync import sync_sales_order
from marketplace_integrations.services.shopify_payments import mirror_shopify_payments
from marketplace_integrations.services.test_shopify_payments import KASHIER, transaction
from marketplace_integrations.tests.utils import make_role_user


@contextmanager
def as_user(email):
	previous = frappe.session.user
	frappe.set_user(email)
	try:
		yield
	finally:
		frappe.set_user(previous)


class IntegrationTestOrderRefund(IntegrationTestCase):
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
		self.mode_without_account = frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": f"No Account Mode {self.suffix}",
				"type": "Cash",
			}
		).insert()
		self.income = self.fixtures._income_account()
		# The accountant who submits the refund drafts (a real Accounts Manager user, nothing elevated).
		self.accountant = f"accountant-{self.suffix}@example.com"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": self.accountant,
				"first_name": "Refund Accountant",
				"send_welcome_email": 0,
				"roles": [{"role": order_refund.ACCOUNTS_ROLE}],
			}
		).insert()

	def tid(self, number):
		return f"gid://shopify/OrderTransaction/{self.suffix}-{number}"

	def _paid_order(self, amounts=(495,), item_total=75):
		"""A synced Shopify order (items ``item_total`` plus 420 shipping) paid by one Receive entry per amount
		(mirrored from its transactions)."""
		self.fixtures.suffix = frappe.generate_hash(length=8)
		account = self.fixtures._make_shopify_account(self.income)
		account.append(
			"shopify_payment_gateways",
			{
				"shopify_gateway": KASHIER,
				"mode_of_payment": self.mode.name,
				"clearing_account": self.cash,
			},
		)
		account.erpnext_return_fee_account = self.income
		account.save()
		order, _mapping = self.fixtures._make_shopify_order(
			account,
			transaction_amount=item_total,
			current_quantity=1,
			shipping_total=420,
			payment_transactions=[
				transaction(self.tid(index + 1), amount=amount) for index, amount in enumerate(amounts)
			],
		)
		with patch(
			"marketplace_integrations.services.sales_order_sync._mirror_shopify_payments_independently"
		):
			self.assertTrue(sync_sales_order(order.name)["ok"])
		order.reload()
		results = mirror_shopify_payments(order.name, "Manual")
		self.assertEqual([row["status"] for row in results], ["Success"] * len(amounts))
		return account, order

	def _balance(self, customer, entries):
		rows = frappe.db.sql(
			"select coalesce(sum(debit - credit), 0) from `tabGL Entry` "
			"where party_type='Customer' and party=%s and voucher_type='Payment Entry' "
			"and voucher_no in %s and is_cancelled=0",
			(customer, tuple(entries)),
		)
		return flt(rows[0][0])

	def _refund(self, order, fee=0, mode=None):
		"""The draft refund (what the Cancel Order refund step makes)."""
		return order_refund.refund_order(order.erpnext_sales_order, mode or self.mode.name, fee)

	def _submit(self, name):
		"""Accounts submits the draft natively; the on_submit hook links the original payments."""
		with as_user(self.accountant):
			frappe.get_doc("Payment Entry", name).submit()

	def _todos(self, name):
		return frappe.get_all(
			"ToDo",
			filters={"reference_type": "Payment Entry", "reference_name": name},
			fields=["allocated_to", "status"],
		)

	def test_the_plan_is_what_the_customer_paid_with_the_modes_that_have_an_account(self):
		_account, order = self._paid_order()
		plan = order_refund.refund_plan(order.erpnext_sales_order)
		self.assertEqual(plan["paid"], 495)
		self.assertEqual(len(plan["entries"]), 1)
		self.assertIn(self.mode.name, plan["modes"])
		self.assertNotIn(self.mode_without_account.name, plan["modes"])

	def test_the_refund_step_makes_a_draft_and_a_todo_for_accounts_and_posts_nothing(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)

		name = self._refund(order, fee=50)

		pay = frappe.get_doc("Payment Entry", name)
		self.assertEqual((pay.docstatus, pay.payment_type), (0, "Pay"))
		self.assertEqual(pay.party, frappe.db.get_value("Sales Order", sales_order, "customer"))
		self.assertEqual(pay.paid_from, self.cash)
		self.assertEqual(pay.paid_amount, 445)
		self.assertEqual(pay.custom_marketplace_order, order.name)
		self.assertEqual(pay.reference_no, sales_order)
		self.assertIn(frappe.session.user, pay.remarks)
		self.assertEqual([(row.account, row.amount) for row in pay.deductions], [(self.income, -50)])
		self.assertEqual(pay.get("references"), [])
		# Nothing is posted or released yet.
		self.assertFalse(frappe.db.exists("GL Entry", {"voucher_type": "Payment Entry", "voucher_no": name}))
		self.assertEqual(order_refund.refund_entries(sales_order), original)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)
		self.assertIn(self.accountant, [row.allocated_to for row in self._todos(name)])
		self.assertEqual(order_refund.refund_draft(sales_order), name)

	def test_accounts_submitting_the_draft_links_it_to_the_original_payment(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		name = self._refund(order, fee=50)

		self._submit(name)

		pay = frappe.get_doc("Payment Entry", name)
		self.assertEqual(pay.docstatus, 1)
		original_doc = frappe.get_doc("Payment Entry", original[0])
		self.assertEqual(original_doc.docstatus, 1)
		self.assertEqual(flt(original_doc.unallocated_amount), 0)
		self.assertEqual(
			[(row.reference_doctype, row.reference_name) for row in original_doc.references],
			[("Payment Entry", name)],
		)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 0)
		# The 495 received, 445 paid out and 50 kept as the fee: the customer's balance from these entries is 0.
		self.assertEqual(self._balance(pay.party, [name, *original]), 0)
		self.assertTrue(all(row.status != "Open" for row in self._todos(name)))

	def test_a_split_payment_gives_one_draft_and_its_submit_links_both_payments(self):
		_account, order = self._paid_order(amounts=(300, 195))
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		self.assertEqual(len(original), 2)

		name = self._refund(order, fee=0)
		self._submit(name)

		self.assertEqual(frappe.db.get_value("Payment Entry", name, "paid_amount"), 495)
		for entry in original:
			self.assertEqual(frappe.db.get_value("Payment Entry", entry, "docstatus"), 1)
			self.assertEqual(flt(frappe.db.get_value("Payment Entry", entry, "unallocated_amount")), 0)
		self.assertEqual(
			len(
				frappe.get_all("Payment Entry", filters={"payment_type": "Pay", "reference_no": sales_order})
			),
			1,
		)

	def test_a_second_press_makes_no_second_draft_and_no_second_todo(self):
		_account, order = self._paid_order()
		name = self._refund(order, fee=10)
		self.assertIsNone(self._refund(order, fee=10))
		self.assertEqual(
			len(
				frappe.get_all(
					"Payment Entry",
					filters={"payment_type": "Pay", "reference_no": order.erpnext_sales_order},
				)
			),
			1,
		)
		self.assertEqual(len(self._todos(name)), len(order_refund.accounts_users()))

	def test_after_the_draft_is_deleted_a_new_press_makes_a_fresh_draft(self):
		_account, order = self._paid_order()
		first = self._refund(order, fee=10)
		with as_user(self.accountant):
			frappe.delete_doc("Payment Entry", first)
		self.assertFalse(frappe.db.exists("Payment Entry", first))

		second = self._refund(order, fee=10)

		self.assertTrue(second)
		self.assertEqual(frappe.db.get_value("Payment Entry", second, "docstatus"), 0)

	def test_a_submitted_refund_entry_stops_a_new_draft(self):
		_account, order = self._paid_order()
		self._submit(self._refund(order, fee=10))
		self.assertIsNone(self._refund(order, fee=10))

	def test_the_fee_is_refused_when_negative_not_a_number_or_not_below_the_paid_amount(self):
		_account, order = self._paid_order()
		for fee in (-1, "abc", "nan", float("inf"), 495, 600):
			with self.subTest(fee=fee), self.assertRaises(frappe.ValidationError):
				order_refund.validate_refund(order.erpnext_sales_order, self.mode.name, fee)
		self.assertEqual(
			flt(frappe.db.get_value("Sales Order", order.erpnext_sales_order, "advance_paid")), 495
		)

	def test_a_mode_of_payment_without_an_account_for_the_company_is_refused_and_nothing_is_written(self):
		_account, order = self._paid_order()
		with self.assertRaises(frappe.ValidationError) as caught:
			self._refund(order, mode=self.mode_without_account.name)
		self.assertIn(self.mode_without_account.name, str(caught.exception))
		self.assertEqual(
			flt(frappe.db.get_value("Sales Order", order.erpnext_sales_order, "advance_paid")), 495
		)
		self.assertFalse(
			frappe.db.exists(
				"Payment Entry", {"payment_type": "Pay", "reference_no": order.erpnext_sales_order}
			)
		)

	def test_a_fee_needs_the_return_fee_account_on_the_marketplace_account(self):
		account, order = self._paid_order()
		frappe.db.set_value("Marketplace Account", account.name, "erpnext_return_fee_account", None)
		with self.assertRaises(frappe.ValidationError) as caught:
			self._refund(order, fee=5)
		self.assertIn(account.name, str(caught.exception))
		# No fee, no fee account needed.
		self.assertTrue(self._refund(order, fee=0))

	def test_a_payment_that_also_covers_another_document_is_refused_and_nothing_is_written(self):
		_account, order = self._paid_order(amounts=(300,))
		sales_order = order.erpnext_sales_order
		self._split_entry(order, own=195, other=300)

		with self.assertRaises(frappe.ValidationError) as caught:
			self._refund(order)

		self.assertIn("also covers another document", str(caught.exception))
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)
		self.assertFalse(
			frappe.db.exists("Payment Entry", {"payment_type": "Pay", "reference_no": sales_order})
		)

	def test_no_enabled_accounts_manager_refuses_the_refund_before_anything_is_written(self):
		_account, order = self._paid_order()
		with (
			patch.object(order_refund, "accounts_users", return_value=[]),
			self.assertRaises(frappe.ValidationError),
		):
			self._refund(order)
		self.assertFalse(
			frappe.db.exists(
				"Payment Entry", {"payment_type": "Pay", "reference_no": order.erpnext_sales_order}
			)
		)

	def test_mirroring_again_after_the_refund_creates_nothing_and_no_attention_row(self):
		account, order = self._paid_order()
		self._submit(self._refund(order, fee=50))
		before = frappe.db.count("Payment Entry")

		self.assertEqual(mirror_shopify_payments(order.name, "Manual"), [])

		self.assertEqual(frappe.db.count("Payment Entry"), before)
		self.assertEqual(_collect_payment_excess({account.name: account}, {order.name: account.name}), [])

	def test_a_draft_refund_raises_no_attention_row(self):
		account, order = self._paid_order()
		self._refund(order, fee=50)
		self.assertEqual(_collect_payment_excess({account.name: account}, {order.name: account.name}), [])

	def test_a_sales_user_gets_a_draft_and_a_todo_but_cannot_submit_it_and_the_accountant_can(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		# make_role_user commits; keep the commit inside this test's transaction.
		self.enterContext(patch("frappe.db.commit"))
		email, _role = make_role_user(
			self,
			"Refund Sales User",
			{
				"Sales Order": ["read", "write", "submit", "cancel"],
				"Marketplace Order": ["read", "write"],
			},
		)
		with as_user(email):
			self.assertFalse(frappe.has_permission("Payment Entry", "create"))
			name = self._refund(order, fee=50)
			self.assertEqual(frappe.session.user, email)
			# The requester owns the draft: the session was never switched to another user.
			self.assertEqual(frappe.db.get_value("Payment Entry", name, "owner"), email)
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc("Payment Entry", name).submit()
		self.assertIn(email, frappe.get_doc("Payment Entry", name).remarks)
		self.assertEqual(frappe.db.get_value("Payment Entry", name, "docstatus"), 0)
		self.assertIn(self.accountant, [row.allocated_to for row in self._todos(name)])
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)

		self._submit(name)

		self.assertEqual(frappe.db.get_value("Payment Entry", name, "docstatus"), 1)
		for entry in original:
			self.assertEqual(flt(frappe.db.get_value("Payment Entry", entry, "unallocated_amount")), 0)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 0)

	def test_a_user_without_write_on_the_marketplace_order_is_refused_before_any_step(self):
		_account, order = self._paid_order()
		# make_role_user commits; keep the commit inside this test's transaction.
		self.enterContext(patch("frappe.db.commit"))
		email, _role = make_role_user(
			self,
			"Refund No Write",
			{"Sales Order": ["read", "cancel"], "Marketplace Order": ["read"]},
		)
		with (
			patch("marketplace_integrations.api.marketplace_outbound.order_cancel.cancel_order") as chain,
			as_user(email),
			self.assertRaises(frappe.PermissionError),
		):
			api.cancel_order(order.erpnext_sales_order, "", self.mode.name, 0)
		chain.assert_not_called()
		with as_user(email), self.assertRaises(frappe.PermissionError):
			api.get_cancel_refund_plan(order.erpnext_sales_order)

	def test_the_plan_endpoint_gives_the_paid_amount_modes_and_returned_flag(self):
		_account, order = self._paid_order()
		plan = api.get_cancel_refund_plan(order.erpnext_sales_order)
		self.assertEqual((plan["returned"], plan["paid"]), (False, 495))
		self.assertIn(self.mode.name, plan["modes"])
		self.assertEqual(plan["company"], self.company)

	def _split_entry(self, order, own, other):
		"""A second Receive entry of ``own + other`` that pays ``own`` to this order and ``other`` to another Sales Order
		(a copy of this one)."""
		sales_order = order.erpnext_sales_order
		original = frappe.get_doc("Sales Order", sales_order)
		second = frappe.copy_doc(original)
		second.custom_marketplace_order = None
		second.advance_paid = 0
		second.insert(ignore_permissions=True)
		second.submit()
		pay = frappe.new_doc("Payment Entry")
		pay.payment_type = "Receive"
		pay.company = self.company
		pay.posting_date = nowdate()
		pay.party_type = "Customer"
		pay.party = original.customer
		pay.paid_from = frappe.db.get_value(
			"Payment Entry", order_refund.refund_entries(sales_order)[0], "paid_from"
		)
		pay.paid_to = self.cash
		pay.paid_amount = pay.received_amount = own + other
		pay.reference_no = f"SPLIT-{self.suffix}"
		pay.reference_date = nowdate()
		pay.append(
			"references",
			{"reference_doctype": "Sales Order", "reference_name": sales_order, "allocated_amount": own},
		)
		pay.append(
			"references",
			{"reference_doctype": "Sales Order", "reference_name": second.name, "allocated_amount": other},
		)
		pay.insert(ignore_permissions=True)
		pay.submit()
		return pay.name, second.name

	def test_a_payment_of_494_21_against_a_494_order_refunds_494_21_and_books_the_difference_to_round_off(
		self,
	):
		_account, order = self._paid_order(amounts=(494.21,), item_total=74.21)
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		self.assertEqual(order_refund.refund_plan(sales_order)["rounding"], 0.21)

		name = self._refund(order)
		self._submit(name)

		pay = frappe.get_doc("Payment Entry", name)
		self.assertEqual(pay.paid_amount, 494.21)
		self.assertEqual([row.amount for row in pay.deductions], [0.21])
		self.assertEqual(self._balance(pay.party, [name, *original]), 0)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", original[0], "unallocated_amount")), 0)
		self.assertEqual(_collect_payment_excess({_account.name: _account}, {order.name: _account.name}), [])

	def test_a_payment_of_493_79_against_a_494_order_refunds_493_79_with_a_negative_round_off(self):
		_account, order = self._paid_order(amounts=(493.79,), item_total=73.79)
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		self.assertEqual(order_refund.refund_plan(sales_order)["rounding"], -0.21)

		name = self._refund(order)
		self._submit(name)

		pay = frappe.get_doc("Payment Entry", name)
		self.assertEqual(pay.paid_amount, 493.79)
		self.assertEqual([row.amount for row in pay.deductions], [-0.21])
		self.assertEqual(self._balance(pay.party, [name, *original]), 0)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", original[0], "unallocated_amount")), 0)

	def test_a_gap_bigger_than_the_orders_rounding_is_refused_and_nothing_is_written(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		real = order_refund.refund_plan
		with (
			patch.object(
				order_refund, "refund_plan", side_effect=lambda name: {**real(name), "rounding": 5.0}
			),
			self.assertRaises(frappe.ValidationError) as caught,
		):
			self._refund(order)
		self.assertIn("more than the order's rounding", str(caught.exception))
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)
		self.assertFalse(
			frappe.db.exists("Payment Entry", {"payment_type": "Pay", "reference_no": sales_order})
		)

	def test_a_journal_entry_that_references_the_order_is_refused_and_nothing_is_written(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		customer = frappe.db.get_value("Sales Order", sales_order, "customer")
		receivable = frappe.db.get_value(
			"Payment Entry", order_refund.refund_entries(sales_order)[0], "paid_from"
		)
		journal = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": nowdate(),
				"accounts": [
					{
						"account": receivable,
						"party_type": "Customer",
						"party": customer,
						"credit_in_account_currency": 10,
						"reference_type": "Sales Order",
						"reference_name": sales_order,
					},
					{"account": self.cash, "debit_in_account_currency": 10},
				],
			}
		)
		# Only the reference row matters here; skip ERPNext's own checks of an advance journal entry.
		journal.flags.ignore_validate = True
		journal.insert(ignore_permissions=True, ignore_mandatory=True, ignore_links=True)

		with self.assertRaises(frappe.ValidationError) as caught:
			self._refund(order)
		self.assertIn(journal.name, str(caught.exception))
		self.assertIn("Nothing was done", str(caught.exception))
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)

	def test_a_second_press_of_the_refund_step_makes_nothing_more(self):
		# The refund step locks the Sales Order row first (a concurrent press waits for the first commit); sequentially
		# the second press finds the draft already there.
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		order_cancel._refund(sales_order, self.mode.name, 0)
		order_cancel._refund(sales_order, self.mode.name, 0)
		self.assertEqual(
			len(
				frappe.get_all("Payment Entry", filters={"payment_type": "Pay", "reference_no": sales_order})
			),
			1,
		)

	def test_a_failure_while_linking_stops_the_submit_and_the_draft_stays_a_draft(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		name = self._refund(order)
		frappe.db.savepoint("refund_submit_test")
		with (
			patch.object(order_refund, "_link_to_payments", side_effect=RuntimeError("link failed")),
			self.assertRaises(RuntimeError),
		):
			self._submit(name)
		# A real request rolls the failed submit back; here that goes back to the savepoint.
		frappe.db.rollback(save_point="refund_submit_test")

		self.assertEqual(frappe.db.get_value("Payment Entry", name, "docstatus"), 0)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)
		self.assertEqual(order_refund.refund_entries(sales_order), original)
		self.assertEqual(
			[
				(row.reference_doctype, row.reference_name)
				for row in frappe.get_doc("Payment Entry", original[0]).references
			],
			[("Sales Order", sales_order)],
		)

	def test_the_chain_makes_the_draft_and_waits_at_the_sales_order_cancel_for_accounts(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		with (
			patch.object(order_cancel, "_preflight"),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			result = order_cancel.cancel_order(sales_order, "", self.mode.name, 0)

		self.assertFalse(result["ok"])
		self.assertEqual(result["stopped"]["step"], order_cancel.SALES_ORDER)
		self.assertIn(order_cancel.REFUND, result["completed"])
		self.assertTrue(result["refund_draft"])
		self.assertEqual(frappe.db.get_value("Payment Entry", result["refund_draft"], "docstatus"), 0)
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order, "docstatus"), 1)

	def test_the_draft_is_made_without_switching_the_session_user(self):
		_account, order = self._paid_order()
		user = frappe.session.user
		data = dict(frappe.local.session.data)
		with patch("frappe.set_user") as set_user:
			name = self._refund(order)
		set_user.assert_not_called()
		self.assertEqual(frappe.session.user, user)
		self.assertEqual(dict(frappe.local.session.data), data)
		self.assertEqual(frappe.db.get_value("Payment Entry", name, "owner"), user)
		# The account currency and type were set from the Account rows, so ERPNext never looked them up.
		pay = frappe.get_doc("Payment Entry", name)
		self.assertTrue(pay.paid_from_account_currency)
		self.assertEqual(
			pay.paid_from_account_type, frappe.db.get_value("Account", pay.paid_from, "account_type")
		)

	def _journal_entry_for(self, order):
		sales_order = order.erpnext_sales_order
		customer = frappe.db.get_value("Sales Order", sales_order, "customer")
		receivable = frappe.db.get_value(
			"Payment Entry", order_refund.refund_entries(sales_order)[0], "paid_from"
		)
		journal = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": nowdate(),
				"accounts": [
					{
						"account": receivable,
						"party_type": "Customer",
						"party": customer,
						"credit_in_account_currency": 10,
						"reference_type": "Sales Order",
						"reference_name": sales_order,
					},
					{"account": self.cash, "debit_in_account_currency": 10},
				],
			}
		)
		journal.flags.ignore_validate = True
		journal.insert(ignore_permissions=True, ignore_mandatory=True, ignore_links=True)
		return journal.name

	def _refused_at_submit(self, name):
		"""Accounts submits and the hook refuses; a real request rolls the failed submit back (here: the savepoint)."""
		frappe.db.savepoint("refund_submit_refused")
		with self.assertRaises(frappe.ValidationError) as caught:
			self._submit(name)
		frappe.db.rollback(save_point="refund_submit_refused")
		self.assertEqual(frappe.db.get_value("Payment Entry", name, "docstatus"), 0)
		return str(caught.exception)

	def test_a_journal_entry_linked_after_the_draft_is_refused_at_submit(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		name = self._refund(order)
		journal = self._journal_entry_for(order)

		message = self._refused_at_submit(name)

		self.assertIn(journal, message)
		self.assertIn("Nothing was done", message)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)

	def test_another_payment_entry_linked_after_the_draft_is_refused_at_submit(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		name = self._refund(order)
		original = frappe.get_doc("Payment Entry", order_refund.refund_entries(sales_order)[0])
		other = frappe.copy_doc(original)
		other.references = []
		other.reference_no = f"OTHER-{self.suffix}"
		other.custom_marketplace_order = None
		other.custom_marketplace_transaction_id = None
		other.docstatus = 0
		other.append(
			"references",
			{"reference_doctype": "Sales Order", "reference_name": sales_order, "allocated_amount": 1},
		)
		other.flags.ignore_validate = True
		other.insert(ignore_permissions=True, ignore_mandatory=True, ignore_links=True)

		message = self._refused_at_submit(name)

		self.assertIn(other.name, message)
		self.assertIn("also linked", message)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)

	def test_accounts_changing_the_draft_amount_is_refused_at_submit(self):
		_account, order = self._paid_order()
		name = self._refund(order, fee=50)
		with as_user(self.accountant):
			pay = frappe.get_doc("Payment Entry", name)
			pay.paid_amount = pay.received_amount = 400
			pay.save()

		message = self._refused_at_submit(name)

		self.assertIn("changed after this refund was drafted", message)

	def test_the_submit_hook_does_nothing_for_other_payment_entries(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		receive = frappe.get_doc("Payment Entry", order_refund.refund_entries(sales_order)[0])
		other_order = frappe.get_all(
			"Sales Order",
			filters={"docstatus": 1, "custom_marketplace_order": ["not in", ["", order.name]]},
			pluck="name",
			limit=1,
		)
		documents = [
			receive,
			frappe._dict(payment_type="Pay", party_type="Supplier", custom_marketplace_order=order.name),
			frappe._dict(
				payment_type="Pay",
				party_type="Customer",
				custom_marketplace_order=None,
				reference_no=sales_order,
			),
			frappe._dict(
				payment_type="Pay",
				party_type="Customer",
				custom_marketplace_order=order.name,
				reference_no="NOT-A-SALES-ORDER",
			),
		]
		if other_order:
			documents.append(
				frappe._dict(
					payment_type="Pay",
					party_type="Customer",
					custom_marketplace_order=order.name,
					reference_no=other_order[0],
				)
			)
		with (
			patch.object(order_refund, "refund_plan") as plan,
			patch.object(order_refund, "_link_to_payments") as link,
		):
			for document in documents:
				order_refund.link_on_submit(document)
		plan.assert_not_called()
		link.assert_not_called()
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)

	def test_a_payment_entry_of_another_party_is_refused_and_nothing_is_written(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		other = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"Other Customer {self.suffix}",
				"customer_group": frappe.db.get_value(
					"Customer", frappe.db.get_value("Sales Order", sales_order, "customer"), "customer_group"
				),
				"territory": frappe.db.get_value(
					"Customer", frappe.db.get_value("Sales Order", sales_order, "customer"), "territory"
				),
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("Payment Entry", order_refund.refund_entries(sales_order)[0], "party", other.name)

		with self.assertRaises(frappe.ValidationError) as caught:
			self._refund(order)

		self.assertIn("another party", str(caught.exception))
		self.assertFalse(
			frappe.db.exists("Payment Entry", {"payment_type": "Pay", "reference_no": sales_order})
		)

	def test_only_modes_of_payment_with_an_account_in_the_company_currency_are_offered(self):
		_account, order = self._paid_order()
		foreign = (
			"USD" if frappe.db.get_value("Company", self.company, "default_currency") != "USD" else "EGP"
		)
		account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"Foreign Bank {self.suffix}",
				"parent_account": frappe.db.get_value("Account", self.cash, "parent_account"),
				"company": self.company,
				"account_type": "Bank",
				"account_currency": foreign,
			}
		).insert(ignore_permissions=True)
		mode = frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": f"Foreign Mode {self.suffix}",
				"type": "Bank",
				"accounts": [{"company": self.company, "default_account": account.name}],
			}
		).insert()

		plan = order_refund.refund_plan(order.erpnext_sales_order)

		self.assertIn(self.mode.name, plan["modes"])
		self.assertNotIn(mode.name, plan["modes"])
		with self.assertRaises(frappe.ValidationError):
			self._refund(order, mode=mode.name)

	def _returned_chain(self, sales_order):
		"""The returned order's chain with Shopify already cancelled (so nothing is sent) and the commits held back."""
		option = {
			"state": "eligible",
			"already_requested": False,
			"platform_cancelled": True,
			"reasons": [],
			"instruction": "",
		}
		with (
			patch.object(order_cancel.outbound, "get_platform_cancel_option", return_value=option),
			patch.object(order_cancel.outbound, "request_platform_cancel") as request,
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			result = order_cancel.cancel_order(sales_order, "", self.mode.name, 0)
		return result, request

	def test_a_paid_returned_order_gets_a_refund_draft_then_is_closed_and_accounts_frees_the_payment(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		original = order_refund.refund_entries(sales_order)
		frappe.db.set_value("Sales Order", sales_order, "custom_returned", 1)

		result, request = self._returned_chain(sales_order)

		self.assertTrue(result["ok"], result)
		self.assertEqual(
			result["completed"], [order_cancel.REFUND, order_cancel.PLATFORM, order_cancel.CLOSE]
		)
		request.assert_not_called()
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order, "status"), "Closed")
		draft = result["refund_draft"]
		self.assertTrue(draft)
		self.assertEqual(frappe.db.get_value("Payment Entry", draft, "docstatus"), 0)
		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 495)

		self._submit(draft)

		self.assertEqual(flt(frappe.db.get_value("Sales Order", sales_order, "advance_paid")), 0)
		for entry in original:
			self.assertEqual(flt(frappe.db.get_value("Payment Entry", entry, "unallocated_amount")), 0)

	def test_a_closed_returned_order_with_its_draft_deleted_gets_a_fresh_draft_and_is_not_closed_again(self):
		_account, order = self._paid_order()
		sales_order = order.erpnext_sales_order
		frappe.db.set_value("Sales Order", sales_order, "custom_returned", 1)
		first, _request = self._returned_chain(sales_order)
		with as_user(self.accountant):
			frappe.delete_doc("Payment Entry", first["refund_draft"])
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order, "status"), "Closed")

		with patch.object(
			order_cancel.frappe.get_doc("Sales Order", sales_order).__class__, "update_status"
		) as close:
			second, request = self._returned_chain(sales_order)

		self.assertTrue(second["ok"], second)
		close.assert_not_called()
		request.assert_not_called()
		self.assertTrue(second["refund_draft"])
		self.assertEqual(frappe.db.get_value("Payment Entry", second["refund_draft"], "docstatus"), 0)
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order, "status"), "Closed")
		# A third press finds the draft and makes nothing more.
		third, _request = self._returned_chain(sales_order)
		self.assertEqual(third["refund_draft"], second["refund_draft"])
		self.assertEqual(
			len(
				frappe.get_all("Payment Entry", filters={"payment_type": "Pay", "reference_no": sales_order})
			),
			1,
		)
