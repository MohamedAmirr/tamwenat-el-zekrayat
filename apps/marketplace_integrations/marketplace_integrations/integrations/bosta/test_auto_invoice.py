# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Auto invoice on Bosta Delivered (#506). No Bosta call is made."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import nowdate

from marketplace_integrations.integrations.bosta import auto_invoice
from marketplace_integrations.tests.bosta_fixtures import BostaFixtureMixin


class IntegrationTestAutoInvoice(BostaFixtureMixin, IntegrationTestCase):
	def _delivered_note(self, qty=1, rate=100):
		"""A submitted Bosta note that Bosta reports Delivered and nothing bills yet."""
		note = self.make_note(order=self.make_order(qty=qty, rate=rate))
		frappe.db.set_value(
			"Delivery Note",
			note.name,
			{"custom_integration_status": "Created", "custom_carrier_delivery_id": "AI-1", "lr_no": "TRK-AI"},
		)
		note = self.submit_note(note.name)
		frappe.db.set_value("Delivery Note", note.name, "custom_shipping_status", "Delivered")
		self._clear_failure_rows(note.name)
		self.addCleanup(self._clear_failure_rows, note.name)
		return note

	def _clear_failure_rows(self, note_name):
		"""The failure report commits its ToDo and Error Log; the fixture does not remove them."""
		frappe.db.delete("ToDo", {"reference_type": "Delivery Note", "reference_name": note_name})
		frappe.db.delete("Error Log", {"method": ["like", f"%Auto invoice%{note_name}%"]})
		frappe.db.commit()

	def test_no_bosta_supplier_means_no_query_and_no_invoice(self):
		with (
			patch.object(auto_invoice, "bosta_supplier", return_value=None),
			patch.object(auto_invoice, "_candidate_notes") as candidates,
		):
			auto_invoice.run_invoice_delivered_notes()
		candidates.assert_not_called()

	def test_candidates_are_filtered_by_the_bosta_supplier(self):
		note = self._delivered_note()
		names = [row.name for row in auto_invoice._candidate_notes(self.supplier, nowdate())]
		self.assertIn(note.name, names)
		self.assertEqual(auto_invoice._candidate_notes("No Such Supplier", nowdate()), [])

	def test_a_note_with_an_invoice_line_does_not_take_a_slot(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

		note = self._delivered_note()
		invoice = make_sales_invoice(source_name=note.name)
		invoice.insert(ignore_permissions=True)  # a draft line counts: docstatus < 2
		names = [row.name for row in auto_invoice._candidate_notes(self.supplier, nowdate())]
		self.assertNotIn(note.name, names)

		# force: the test site may hold stale ledger rows under a reused invoice name
		frappe.delete_doc("Sales Invoice", invoice.name, force=True, ignore_permissions=True)
		names = [row.name for row in auto_invoice._candidate_notes(self.supplier, nowdate())]
		self.assertIn(note.name, names)

	def test_a_delivered_note_gets_one_submitted_invoice_and_no_second(self):
		note = self._delivered_note()
		row = frappe._dict(
			name=note.name,
			posting_date=note.posting_date,
			custom_bosta_last_event_at=None,
			custom_last_sync_at=None,
		)

		def invoices():
			return set(
				frappe.get_all(
					"Sales Invoice Item", filters={"delivery_note": note.name, "docstatus": 1}, pluck="parent"
				)
			)

		try:
			auto_invoice._invoice_note(row, nowdate())
			self.assertEqual(len(invoices()), 1)
			self.assertNotIn(
				note.name, [r.name for r in auto_invoice._candidate_notes(self.supplier, nowdate())]
			)
			auto_invoice._invoice_note(row, nowdate())  # already billed: no second invoice
			self.assertEqual(len(invoices()), 1)
		finally:
			# The job commits, so the invoice must go before the fixture can cancel the note.
			for name in invoices():
				frappe.get_doc("Sales Invoice", name).cancel()
				frappe.delete_doc("Sales Invoice", name, force=True, ignore_permissions=True)
			frappe.db.commit()

	def test_a_sub_cent_rate_keeps_the_order_amount_on_the_note_and_the_invoice(self):
		"""#582: Shopify sends rates like 18.376667. The note and the invoice must keep that rate (Sales Order
		Item.rate has precision 6, the Delivery Note and Sales Invoice rows had 2), so the amount is the order's."""
		note = self._delivered_note(qty=3, rate=18.376667)
		order_name = note.items[0].against_sales_order
		order_amount = frappe.db.get_value("Sales Order Item", note.items[0].so_detail, "amount")
		self.assertEqual(order_amount, 55.13)
		saved = frappe.get_doc("Delivery Note", note.name)
		self.assertEqual(saved.items[0].amount, order_amount)
		self.assertEqual(saved.items[0].rate, 18.376667)
		row = frappe._dict(
			name=note.name,
			posting_date=note.posting_date,
			custom_bosta_last_event_at=None,
			custom_last_sync_at=None,
		)
		invoices = []
		try:
			auto_invoice._invoice_note(row, nowdate())
			invoices = frappe.get_all(
				"Sales Invoice Item",
				filters={"delivery_note": note.name, "docstatus": 1},
				fields=["parent", "rate", "amount"],
			)
			self.assertEqual(len(invoices), 1)
			self.assertEqual(invoices[0].amount, order_amount)
			self.assertEqual(invoices[0].rate, 18.376667)
			self.assertEqual(frappe.db.get_value("Sales Order", order_name, "per_billed"), 100)
		finally:
			for name in {line.parent for line in invoices}:
				frappe.get_doc("Sales Invoice", name).cancel()
				frappe.delete_doc("Sales Invoice", name, force=True, ignore_permissions=True)
			frappe.db.commit()

	def test_a_failed_invoice_tells_the_accounts_managers_once(self):
		"""#582 safety net: one translated Comment and one ToDo per enabled Accounts Manager, nothing on a repeat
		with the same reason, a new Comment (and no second ToDo) when the reason changes."""
		note = self._delivered_note()
		managers = ["accounts.one@example.com", "accounts.two@example.com"]
		for email in managers:
			frappe.get_doc({"doctype": "User", "email": email, "first_name": email.split("@")[0]}).insert(
				ignore_permissions=True, ignore_if_duplicate=True
			)
			self.addCleanup(frappe.delete_doc, "User", email, force=True, ignore_permissions=True)
		frappe.db.commit()
		comments = {"reference_doctype": "Delivery Note", "reference_name": note.name, "comment_type": "Comment"}

		def todos():
			return frappe.get_all(
				"ToDo",
				filters={"reference_type": "Delivery Note", "reference_name": note.name, "status": "Open"},
				pluck="allocated_to",
			)

		try:
			with patch(
				"marketplace_integrations.services.order_refund.accounts_users", return_value=managers
			):
				reason = "over limit by Amount 0.01 for item X <b>Over Billing Allowance</b>"
				auto_invoice._report_failure(note.name, reason)
				self.assertEqual(frappe.db.count("Comment", comments), 1)
				self.assertEqual(sorted(todos()), managers)
				self.assertIn("Over Billing Allowance", frappe.get_all("Comment", filters=comments, pluck="content")[0])
				auto_invoice._report_failure(note.name, reason)
				self.assertEqual(frappe.db.count("Comment", comments), 1)
				self.assertEqual(sorted(todos()), managers)
				auto_invoice._report_failure(note.name, "something else broke")
				self.assertEqual(frappe.db.count("Comment", comments), 2)
				self.assertEqual(sorted(todos()), managers)
			# the note stays a candidate, so the next run retries it
			self.assertIn(note.name, [r.name for r in auto_invoice._candidate_notes(self.supplier, nowdate())])
		finally:
			frappe.db.delete("Comment", comments)
			frappe.db.commit()

	def test_no_accounts_manager_still_comments_and_logs_and_never_raises(self):
		note = self._delivered_note()
		with patch("marketplace_integrations.services.order_refund.accounts_users", return_value=[]):
			auto_invoice._report_failure(note.name, "boom <b>bold</b>")
		self.assertFalse(
			frappe.db.exists("ToDo", {"reference_type": "Delivery Note", "reference_name": note.name})
		)
		comment = frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Delivery Note", "reference_name": note.name, "comment_type": "Comment"},
			pluck="content",
		)
		self.assertEqual(len(comment), 1)
		self.assertTrue(comment[0].startswith(auto_invoice.FAILURE_MARKER))
		self.assertIn("boom bold", comment[0])
		self.assertTrue(
			frappe.db.exists("Error Log", {"method": ["like", f"%Auto invoice failed: {note.name}%"]})
		)
		frappe.db.delete("Comment", {"reference_doctype": "Delivery Note", "reference_name": note.name})
		frappe.db.commit()

	def test_a_failing_assignment_is_logged_and_the_batch_continues(self):
		note = self._delivered_note()
		with (
			patch("marketplace_integrations.services.order_refund.accounts_users", return_value=["Administrator"]),
			patch("frappe.desk.form.assign_to._add", side_effect=RuntimeError("insert failed")),
		):
			auto_invoice._report_failure(note.name, "boom")  # must not raise
		self.assertFalse(
			frappe.db.exists("Comment", {"reference_doctype": "Delivery Note", "reference_name": note.name, "comment_type": "Comment"})
		)

	def test_one_failing_note_does_not_stop_the_next(self):
		rows = [
			frappe._dict(
				name="A", posting_date=nowdate(), custom_bosta_last_event_at=None, custom_last_sync_at=None
			),
			frappe._dict(
				name="B", posting_date=nowdate(), custom_bosta_last_event_at=None, custom_last_sync_at=None
			),
		]
		seen = []

		def fake_invoice(note, today):
			seen.append(note.name)
			if note.name == "A":
				raise frappe.ValidationError("bad")

		with (
			patch.object(auto_invoice, "bosta_supplier", return_value="Bosta"),
			patch.object(auto_invoice, "_candidate_notes", return_value=rows),
			patch.object(auto_invoice, "_invoice_note", side_effect=fake_invoice),
			patch.object(auto_invoice, "_report_failure") as report,
		):
			auto_invoice.run_invoice_delivered_notes()
		self.assertEqual(seen, ["A", "B"])
		report.assert_called_once()
