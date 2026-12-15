# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""The bulk "Delivery Note" action of the Sales Order list (``services/bulk_delivery_notes.py``).

Real database; the carrier is mocked: only the Bosta HTTP layer is faked (``tests/bosta_fixtures.py``) and
``frappe.enqueue`` is patched, so the create job never runs by itself. Tests that need the job call
``carrier_shipments.run_create`` with the kwargs ``request_create`` queued. Never contacts Bosta, Noon or
Shopify."""

from unittest.mock import patch

import frappe
from frappe import _
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate, strip_html_tags

from marketplace_integrations.integrations.bosta import delivery_note_shipment as shipment
from marketplace_integrations.services import bulk_delivery_notes as bulk
from marketplace_integrations.services import carrier_log, carrier_shipments
from marketplace_integrations.services import order_shipment as shipping
from marketplace_integrations.tests.bosta_fixtures import BostaFixtureMixin, created
from marketplace_integrations.tests.utils import make_role_user

STAFF_PERMISSIONS = {
	"Sales Order": ["read"],
	"Delivery Note": ["create", "submit", "write"],
	"Sales Invoice": ["create", "submit", "write"],
	"Customer": ["read"],
	"Address": ["read"],
	"Item": ["read"],
	"Account": ["read"],
}


class IntegrationTestBulkDeliveryNotes(BostaFixtureMixin, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self._stock_items = []
		self._stock_entries = []
		self._pin_stock_settings()

		def fill_city(doc):
			values = {"custom_bosta_city": "EG-01", "custom_bosta_city_name": "Cairo"}
			frappe.db.set_value("Delivery Note", doc.name, values, update_modified=False)
			doc.update(values)
			return True

		patcher = patch.object(shipment, "autofill_city", side_effect=fill_city)
		patcher.start()
		self.addCleanup(patcher.stop)

		# Cancelling an invoice that a Payment Entry paid must unlink the entry, or the teardown could not
		# remove the fixtures (the mixin purges newest first, but links go both ways).
		previous = frappe.db.get_single_value(
			"Accounts Settings", "unlink_payment_on_cancellation_of_invoice"
		)
		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 1)
		frappe.db.commit()

		def restore():
			frappe.db.set_single_value(
				"Accounts Settings", "unlink_payment_on_cancellation_of_invoice", previous
			)
			frappe.db.commit()

		self.addCleanup(restore)

	# -- helpers ----------------------------------------------------------------------------

	def _order(self, rate=555.5, qty=1, platform="Shopify", phone="01000000000"):
		"""A submitted marketplace Sales Order that has a receiver, ready to ship."""
		order = self.make_order(rate=rate, qty=qty)
		frappe.db.set_value(
			"Sales Order",
			order.name,
			{
				"custom_marketplace_platform": platform,
				"shipping_address_name": self.address.name,
				"contact_mobile": phone,
			},
		)
		frappe.db.commit()
		return frappe.get_doc("Sales Order", order.name)

	def _pay(self, order, amount=None):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		entry = get_payment_entry("Sales Order", order.name)
		if amount is not None:
			entry.paid_amount = entry.received_amount = amount
			entry.references[0].allocated_amount = amount
		if not entry.paid_to:
			entry.paid_to = frappe.db.get_value(
				"Company", self.company, "default_cash_account"
			) or frappe.db.get_value("Company", self.company, "default_bank_account")
		entry.reference_no = f"BULK-{self.suffix}"
		entry.reference_date = nowdate()
		entry.insert()
		entry.submit()
		self._track(entry)
		frappe.db.commit()

	def _paid_invoice(self, order):
		"""A submitted invoice of a paid order with its Payment Entry applied, made by someone else (the service
		itself never makes one): the 'already invoiced' situations."""
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		invoice = make_sales_invoice(order.name)
		invoice.update_stock = 0
		invoice.allocate_advances_automatically = 1
		invoice.only_include_allocated_payments = 1
		invoice.insert()
		invoice.submit()
		return invoice.name

	def _keep_invoices(self, order):
		"""Register the invoices a run made so ``tearDown`` removes them (after the entries, before the order)."""
		for name in bulk._invoices(order.name, 1) + bulk._invoices(order.name, 0):
			if not any(doc.doctype == "Sales Invoice" and doc.name == name for doc in self._created):
				self._track(frappe.get_doc("Sales Invoice", name))

	def _note_of(self, order):
		return bulk.live_note(order.name)

	def _queue_bosta_answer(self):
		self.http.queue["create"].append(
			created(tracking=f"TRK-{self.suffix}", delivery_id=f"D-{self.suffix}")
		)

	@staticmethod
	def job_kwargs(call):
		"""The job's own arguments: ``frappe.enqueue`` consumes its options before calling the method."""
		options = ("queue", "timeout", "job_id", "deduplicate", "enqueue_after_commit")
		return {key: value for key, value in call.kwargs.items() if key not in options}

	def _run_job(self, which=-1):
		"""The create job ``request_create`` queued (the ``which``-th), as the worker would run it."""
		jobs = [
			call for call in self.enqueue.call_args_list if call.args and call.args[0].endswith("run_create")
		]
		self._queue_bosta_answer()
		carrier_shipments.run_create(**self.job_kwargs(jobs[which]))

	def _events(self, publish):
		return [call.args[1] for call in publish.call_args_list if call.args[0] == bulk.EVENT]

	def _shipper(self):
		"""A job that runs every queued create job once when the bulk run waits (the Bosta worker)."""
		done = set()

		def sleep(_seconds):
			for call in self.enqueue.call_args_list:
				if not (call.args and call.args[0].endswith("run_create")) or id(call) in done:
					continue
				done.add(id(call))
				self._queue_bosta_answer()
				carrier_shipments.run_create(**self.job_kwargs(call))

		return sleep

	# -- COD rule: the Sales Order grand total ------------------------------------------------

	def test_an_unpaid_order_ships_with_the_grand_total_as_a_confirmed_cod_and_the_note_is_submitted_by_bosta(
		self,
	):
		order = self._order(rate=555.5)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		note = frappe.get_doc("Delivery Note", result["delivery_note"])
		self.assertEqual(note.transporter, self.supplier)
		# Shopify's total (grand_total), not the rounded one.
		self.assertEqual(note.custom_cod_amount, order.grand_total)
		self.assertEqual(note.custom_cod_amount, 555.5)
		self.assertEqual(note.custom_cod_confirmed, 1)
		self.assertEqual(note.custom_integration_status, "Creating")
		self.assertIsNone(result["sales_invoice"])
		# Still a draft: Bosta's pickup event submits it (#500), never the create job.
		self.assertEqual(note.docstatus, 0)
		self.assertEqual(self.enqueue.call_args.kwargs["submit_as"], frappe.session.user)
		self._run_job()
		created_note = frappe.db.get_value(
			"Delivery Note", note.name, ["docstatus", "custom_integration_status"], as_dict=True
		)
		self.assertEqual(created_note.docstatus, 0)
		self.assertEqual(created_note.custom_integration_status, "Created")
		self.assertEqual(len(self.http.calls_of("create")), 1)
		# and nobody can submit it by hand before the pickup
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Delivery Note", note.name).submit()

	def test_a_fully_paid_order_ships_with_cod_zero_and_no_invoice_is_made_at_creation(self):
		order = self._order(rate=555.5)
		self._pay(order)

		result = bulk.process_order(order.name)
		self._keep_invoices(order)

		self.assertEqual(result["status"], bulk.SENT, result)
		# Decided 2026-11-09: a Bosta order is invoiced when the shipment is Delivered, never at creation.
		self.assertIsNone(result["sales_invoice"])
		self.assertEqual(bulk._invoices(order.name, 1) + bulk._invoices(order.name, 0), [])
		note = frappe.get_doc("Delivery Note", result["delivery_note"])
		self.assertEqual(note.custom_cod_amount, 0)
		self.assertEqual(note.custom_cod_confirmed, 1)
		self.assertEqual(result["cod"], 0)

	def test_a_partly_paid_order_ships_with_the_rest_as_cod_and_no_invoice(self):
		order = self._order(rate=555.5)
		self._pay(order, amount=200)

		result = bulk.process_order(order.name)
		self._keep_invoices(order)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertIsNone(result["sales_invoice"])
		self.assertEqual(bulk._invoices(order.name, 1), [])
		self.assertEqual(
			frappe.db.get_value("Delivery Note", result["delivery_note"], "custom_cod_amount"), 355.5
		)

	def test_the_payment_plan_basis_is_the_grand_total(self):
		order = self._order(rate=100)

		def plan(**values):
			frappe.db.set_value("Sales Order", order.name, values)
			return bulk.payment_plan(frappe.get_doc("Sales Order", order.name))

		unpaid = plan(advance_paid=0)
		self.assertEqual((unpaid["cod"], unpaid["paid_in_full"]), (100, False))
		self.assertNotIn("needs_invoice", unpaid)
		exact = plan(advance_paid=100)
		self.assertEqual((exact["cod"], exact["paid_in_full"]), (0, True))
		# More recorded than the total: still paid in full.
		more = plan(advance_paid=120)
		self.assertEqual((more["cod"], more["paid_in_full"]), (0, True))

	def test_fully_paid_is_judged_by_erpnexts_rounded_measure(self):
		order = self._order(rate=100)

		def plan(**values):
			frappe.db.set_value("Sales Order", order.name, values)
			return bulk.payment_plan(frappe.get_doc("Sales Order", order.name))

		# Rounds DOWN: grand 494.21, rounded 494; ERPNext caps the payment at 494, which is fully paid.
		down = {"grand_total": 494.21, "rounded_total": 494}
		paid = plan(**down, advance_paid=494)
		self.assertEqual((paid["cod"], paid["paid_in_full"]), (0, True))
		partial = plan(**down, advance_paid=200)
		self.assertEqual((partial["cod"], partial["paid_in_full"]), (294.21, False))
		self.assertEqual(plan(**down, advance_paid=0)["cod"], 494.21)
		# Rounds UP: grand 555.5, rounded 556.
		up = {"grand_total": 555.5, "rounded_total": 556}
		self.assertEqual(plan(**up, advance_paid=556)["paid_in_full"], True)
		self.assertEqual(plan(**up, advance_paid=200)["cod"], 355.5)
		self.assertEqual(plan(**up, advance_paid=0)["cod"], 555.5)
		# Paid to the grand total only: just a rounding difference is left, and COD 0 for it is never shipped.
		with self.assertRaises(bulk.Refused):
			plan(**up, advance_paid=555.5)

	def test_a_paid_order_that_rounds_down_ships_with_cod_zero_and_no_invoice(self):
		order = self._order(rate=494.21)
		order.reload()
		if not order.rounded_total or order.rounded_total == order.grand_total:
			self.skipTest("Rounded totals are disabled on this site.")
		self._pay(order)

		result = bulk.process_order(order.name)
		self._keep_invoices(order)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertIsNone(result["sales_invoice"])
		self.assertEqual(
			frappe.db.get_value("Delivery Note", result["delivery_note"], "custom_cod_amount"), 0
		)

	def test_a_zero_total_order_is_refused(self):
		with self.assertRaises(bulk.Refused):
			bulk.payment_plan(frappe._dict(name="SO-ZERO", grand_total=0))

	# -- existing invoices ----------------------------------------------------------------------

	def test_an_existing_paid_invoice_is_reused_not_duplicated(self):
		order = self._order(rate=555.5)
		self._pay(order)
		first = self._paid_invoice(order)
		frappe.db.commit()
		self._keep_invoices(order)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(result["sales_invoice"], first)
		self.assertEqual(bulk._invoices(order.name, 1), [first])
		self.assertEqual(
			frappe.db.get_value("Delivery Note", result["delivery_note"], "custom_cod_amount"), 0
		)

	def test_more_than_one_submitted_invoice_blocks_the_order_with_a_reason(self):
		order = self._order()
		with patch.object(
			shipping,
			"_invoices",
			side_effect=lambda name, docstatus: ["SINV-A", "SINV-B"] if docstatus == 1 else [],
		):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED)
		self.assertIn("more than one submitted Sales Invoice", result["message"])
		self.assertIsNone(self._note_of(order))

	def test_an_invoice_that_covers_only_part_of_the_order_blocks_it(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		order = self._order(rate=100, qty=2)
		partial = make_sales_invoice(order.name)
		partial.items[0].qty = 1
		partial.insert()
		partial.submit()
		frappe.db.commit()
		self._keep_invoices(order)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("does not cover the whole Sales Order", result["message"])
		self.assertIsNone(self._note_of(order))

	def test_an_invoice_with_a_credit_note_blocks_the_order(self):
		order = self._order(rate=555.5)
		self._pay(order)
		self._paid_invoice(order)
		frappe.db.commit()
		self._keep_invoices(order)
		real = frappe.db.exists

		def exists(doctype, filters=None, *args, **kwargs):
			if doctype == "Sales Invoice" and isinstance(filters, dict) and "return_against" in filters:
				return "SINV-CREDIT-NOTE"
			return real(doctype, filters, *args, **kwargs)

		with patch.object(frappe.db, "exists", side_effect=exists):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("has a credit note", result["message"])
		self.assertIsNone(self._note_of(order))

	def test_an_outstanding_invoice_with_a_payment_still_on_the_order_is_ambiguous_and_refused(self):
		order = self._order(rate=555.5)
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		invoice = make_sales_invoice(order.name)
		invoice.insert()
		invoice.submit()
		frappe.db.set_value("Sales Order", order.name, "advance_paid", 100)
		frappe.db.commit()
		self._keep_invoices(order)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("Apply the payment to the invoice first", result["message"])

	def test_an_unpaid_invoice_that_covers_the_order_ships_with_the_grand_total_as_cod(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		order = self._order(rate=555.5)
		invoice = make_sales_invoice(order.name)
		invoice.insert()
		invoice.submit()
		frappe.db.commit()
		self._keep_invoices(order)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(result["sales_invoice"], invoice.name)
		self.assertEqual(
			frappe.db.get_value("Delivery Note", result["delivery_note"], "custom_cod_amount"), 555.5
		)

	# -- eligibility ------------------------------------------------------------------------

	def _skipped(self, order, expected):
		result = bulk.process_order(order.name)
		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn(expected, result["message"])
		self.assertIsNone(result["delivery_note"])
		self.assertIsNone(self._note_of(order))
		return result

	def test_ineligible_orders_are_skipped_with_a_reason_and_never_raise(self):
		self._skipped(self._order(platform=None), "is not a marketplace order")

		closed = self._order()
		frappe.db.set_value("Sales Order", closed.name, "status", "Closed")
		self._skipped(closed, "only To Deliver and To Deliver and Bill orders")

		self._skipped(self.make_order(submit=False), "is not submitted")
		self._skipped(frappe._dict(name=f"SO-MISSING-{self.suffix}"), "was not found")

	def test_noon_and_talabat_orders_are_refused_with_the_same_text_as_the_single_form(self):
		for platform in ("Noon", "Talabat"):
			order = self._order(platform=platform)
			expected = _(
				"Bosta shipments cannot be created for {0} orders: {0} fulfils its own orders."
			).format(platform)
			result = self._skipped(order, expected)
			self.assertEqual(result["message"], expected)
			# The single form refuses a Bosta note for such an order with this very text.
			with patch.object(shipment, "excluded_platform", return_value=platform):
				with self.assertRaises(frappe.ValidationError) as single:
					self.make_note(self.make_order())
			self.assertIn(expected, strip_html_tags(str(single.exception)))

	def test_an_order_with_a_shipment_note_is_skipped_with_a_link_to_it(self):
		order = self._order()
		note = self.make_note(order)
		frappe.db.set_value("Delivery Note", note.name, "custom_integration_status", "Created")

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED)
		self.assertIn(note.name, result["message"])
		self.assertEqual(result["delivery_note"], note.name)
		self.assertEqual(self._note_of(order), note.name)
		self.assertFalse(self.enqueue.called)

	def test_a_submitted_note_also_refuses_with_a_link(self):
		order = self._order()
		note = self.make_note(order)
		frappe.db.set_value("Delivery Note", note.name, "custom_integration_status", "Created")
		frappe.db.commit()
		self.submit_note(note.name)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED)
		self.assertEqual(result["delivery_note"], note.name)

	def test_a_live_draft_without_a_shipment_is_reused_not_duplicated(self):
		order = self._order()
		note = self.make_note(order)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(result["delivery_note"], note.name)
		self.assertEqual(
			frappe.get_all("Delivery Note Item", filters={"against_sales_order": order.name}, pluck="parent", distinct=True),
			[note.name],
		)
		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_integration_status"), "Creating")
		self.assertEqual(len(self._create_jobs()), 1)

	def test_a_second_run_after_the_first_made_the_shipment_makes_nothing_new(self):
		order = self._order()
		first = bulk.process_order(order.name)
		self.assertEqual(first["status"], bulk.SENT, first)

		second = bulk.process_order(order.name)

		self.assertEqual(second["status"], bulk.SKIPPED, second)
		self.assertEqual(second["delivery_note"], first["delivery_note"])
		self.assertEqual(len(self._create_jobs()), 1)

	def test_a_draft_that_is_not_a_whole_order_bosta_note_is_not_reused(self):
		order = self._order(qty=2)
		note = self.make_note(order)
		frappe.db.set_value("Delivery Note Item", {"parent": note.name}, "qty", 1)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("not a Bosta note for the whole order", result["message"])
		self.assertEqual(result["delivery_note"], note.name)

	def _create_jobs(self):
		return [call for call in self.enqueue.call_args_list if call.args and call.args[0].endswith("run_create")]

	def test_a_missing_bosta_supplier_skips_the_order(self):
		order = self._order()
		with patch.object(shipment, "bosta_supplier", return_value=None):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SKIPPED)
		self.assertIn("no Supplier named Bosta", result["message"])

	# -- nothing half-done ------------------------------------------------------------------

	def test_a_note_failure_leaves_no_note_and_no_invoice(self):
		order = self._order()
		self._pay(order)
		with patch.object(shipping, "_make_note", side_effect=frappe.ValidationError("No address")):
			result = bulk.process_order(order.name)
		self._keep_invoices(order)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertEqual(bulk._invoices(order.name, 1) + bulk._invoices(order.name, 0), [])
		self.assertIsNone(self._note_of(order))
		self.assertFalse(self.enqueue.called)

	def test_a_cod_above_the_bosta_limit_fails_the_order_without_a_note(self):
		order = self._order(rate=30001)

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertIn("exceeds Bosta's limit", result["message"])
		self.assertIsNone(self._note_of(order))

	# -- guards: the bulk path never submits and never bypasses the Submit flow ----------------

	def test_the_bulk_run_never_submits_a_delivery_note_itself(self):
		order = self._order()
		with patch(
			"erpnext.stock.doctype.delivery_note.delivery_note.DeliveryNote.submit", autospec=True
		) as submit:
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		submit.assert_not_called()
		self.assertEqual(frappe.db.get_value("Delivery Note", result["delivery_note"], "docstatus"), 0)

	def test_a_definite_bosta_refusal_deletes_the_draft_and_an_unknown_answer_keeps_it(self):
		for answer, kept in ((carrier_log.Failed("Bosta refused the city"), False), (carrier_log.Unknown("no answer"), True)):
			order = self._order(rate=555.5)
			self._pay(order)
			result = bulk.process_order(order.name)
			self._keep_invoices(order)
			self.assertEqual(result["status"], bulk.SENT, result)
			# the create job was queued with the discard flag: this action made the note
			self.assertTrue(self._create_jobs()[-1].kwargs.get("discard_on_failure"))

			with patch.object(shipment, "create_remote", side_effect=answer):
				self._run_job()

			self.assertEqual(bool(frappe.db.exists("Delivery Note", result["delivery_note"])), kept, answer)
			if kept:
				values = frappe.db.get_value(
					"Delivery Note", result["delivery_note"], ["docstatus", "custom_integration_status"], as_dict=True
				)
				self.assertEqual((values.docstatus, values.custom_integration_status), (0, "Creation Unknown"))
			else:
				notice = carrier_shipments.discarded_notice(result["delivery_note"])
				self.assertIn("Bosta refused the city", notice["reason"])
				self.assertEqual(notice["orders"], [order.name])
				comments = frappe.get_all(
					"Comment",
					filters={"reference_doctype": "Sales Order", "reference_name": order.name, "comment_type": "Comment"},
					pluck="content",
				)
				self.assertTrue(any("was deleted because the Bosta shipment" in text for text in comments))
			self.assertIsNone(result["sales_invoice"])

	def test_a_reused_draft_is_kept_after_a_definite_refusal(self):
		order = self._order()
		note = self.make_note(order)
		result = bulk.process_order(order.name)
		self.assertEqual((result["status"], result["delivery_note"]), (bulk.SENT, note.name), result)
		self.assertNotIn("discard_on_failure", self._create_jobs()[-1].kwargs)

		with patch.object(shipment, "create_remote", side_effect=carrier_log.Failed("Bosta refused the city")):
			self._run_job()

		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_integration_status"), "Creation Failed")

	def test_a_manual_run_create_without_the_flag_keeps_the_note(self):
		order = self._order()
		note = self.make_note(order)
		carrier_shipments.request_create(note.name)
		with patch.object(shipment, "create_remote", side_effect=carrier_log.Failed("Bosta refused the city")):
			self._run_job()

		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_integration_status"), "Creation Failed")

	def test_when_bosta_cannot_be_started_the_note_this_run_made_is_deleted_with_the_reason(self):
		order = self._order()
		with patch.object(
			carrier_shipments,
			"request_create",
			side_effect=frappe.ValidationError("The receiver phone is missing."),
		):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertIsNone(result["delivery_note"])
		self.assertIsNone(self._note_of(order))
		self.assertIn("was deleted", result["message"])
		self.assertIn("The receiver phone is missing.", result["message"])

	def test_an_unexpected_error_while_starting_keeps_the_draft(self):
		order = self._order()
		with patch.object(carrier_shipments, "request_create", side_effect=RuntimeError("boom")):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertEqual(result["delivery_note"], self._note_of(order))

	def test_a_missing_phone_is_refused_with_the_single_forms_text_and_the_note_is_deleted(self):
		order = self._order(phone="")
		self._pay(order)

		result = bulk.process_order(order.name)
		self._keep_invoices(order)

		self.assertEqual(result["status"], bulk.FAILED, result)
		self.assertIsNone(result["delivery_note"])
		self.assertIsNone(self._note_of(order))
		self.assertIn("phone", result["message"].lower())
		self.assertIn("was deleted", result["message"])
		# no invoice was made
		self.assertIsNone(result["sales_invoice"])
		self.assertEqual(bulk._invoices(order.name, 1), [])

	def test_a_missing_city_deletes_the_note_and_asks_for_the_address(self):
		order = self._order()
		with patch.object(shipment, "autofill_city", return_value=False):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertIn("Correct the address", result["message"])
		self.assertIsNone(result["delivery_note"])
		self.assertIsNone(self._note_of(order))

	# -- the insert trigger (native Create > Delivery Note) and the Workflow's Create Shipment ---------

	def test_the_insert_trigger_keeps_its_note_when_the_checks_refuse(self):
		order = self._order()
		note = self.make_note(order, auto_request=True)
		trigger = [c for c in self.enqueue.call_args_list if c.args and c.args[0].endswith("run_request_on_insert")]
		self.assertEqual(len(trigger), 1)

		with patch.object(shipment, "validate_ready", side_effect=frappe.ValidationError("The receiver phone is missing.")):
			carrier_shipments.run_request_on_insert(**self.job_kwargs(trigger[0]))

		self.assertTrue(frappe.db.exists("Delivery Note", note.name))
		self.assertIn(
			"The receiver phone is missing.", frappe.db.get_value("Delivery Note", note.name, "custom_last_integration_error")
		)

	def test_the_insert_trigger_job_has_no_discard_flags_and_a_bosta_refusal_keeps_the_note(self):
		order = self._order()
		note = self.make_note(order, auto_request=True)
		trigger = [c for c in self.enqueue.call_args_list if c.args and c.args[0].endswith("run_request_on_insert")]
		carrier_shipments.run_request_on_insert(**self.job_kwargs(trigger[0]))
		kwargs =self._create_jobs()[-1].kwargs
		self.assertNotIn("discard_on_failure", kwargs)
		self.assertNotIn("notify_discard", kwargs)

		with patch.object(shipment, "create_remote", side_effect=carrier_log.Failed("Bosta refused the address")):
			self._run_job()

		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_integration_status"), "Creation Failed")

	def test_a_one_step_note_gets_exactly_one_shipment_request(self):
		order = self._order()

		result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(len(self._create_jobs()), 1)
		self.assertEqual(
			[c for c in self.enqueue.call_args_list if c.args and c.args[0].endswith("run_request_on_insert")], []
		)

	def test_a_timestamp_mismatch_while_starting_keeps_the_note(self):
		order = self._order()
		with patch.object(carrier_shipments, "request_create", side_effect=frappe.TimestampMismatchError("changed")):
			result = bulk.process_order(order.name)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertTrue(frappe.db.exists("Delivery Note", result["delivery_note"]))
		self.assertNotIn("was deleted", result["message"])

	def test_a_user_without_delete_permission_keeps_the_note_after_a_refusal(self):
		email, _role = make_role_user(self, "Bulk No Delete", STAFF_PERMISSIONS)
		order = self._order()
		with patch.object(
			carrier_shipments, "request_create", side_effect=frappe.ValidationError("The receiver phone is missing.")
		):
			result = self._as(email, bulk.process_order, order.name)

		self.assertEqual(result["status"], bulk.FAILED)
		self.assertEqual(result["delivery_note"], self._note_of(order))
		self.assertIsNotNone(result["delivery_note"])
		self.assertIn("The receiver phone is missing.", result["message"])

	def test_a_bosta_refusal_keeps_the_note_when_the_requester_cannot_delete_it(self):
		email, _role = make_role_user(self, "Bulk No Delete Job", STAFF_PERMISSIONS)
		order = self._order()
		result = self._as(email, bulk.process_order, order.name)
		self.assertEqual(result["status"], bulk.SENT, result)

		with patch.object(shipment, "create_remote", side_effect=carrier_log.Failed("Bosta refused the city")):
			self._run_job()

		values = frappe.db.get_value(
			"Delivery Note", result["delivery_note"], ["custom_integration_status", "custom_last_integration_error"], as_dict=True
		)
		self.assertEqual(values.custom_integration_status, "Creation Failed")
		self.assertIn("Bosta refused the city", values.custom_last_integration_error)
		self.assertIn("could not be removed", values.custom_last_integration_error)

	def test_the_insert_trigger_keeps_the_note_on_an_unknown_answer(self):
		order = self._order()
		note = self.make_note(order, auto_request=True)
		trigger = [c for c in self.enqueue.call_args_list if c.args and c.args[0].endswith("run_request_on_insert")]
		carrier_shipments.run_request_on_insert(**self.job_kwargs(trigger[0]))

		with patch.object(shipment, "create_remote", side_effect=carrier_log.Unknown("no answer")):
			self._run_job()

		self.assertEqual(frappe.db.get_value("Delivery Note", note.name, "custom_integration_status"), "Creation Unknown")

	def test_the_workflows_create_shipment_never_deletes_a_note_a_person_made(self):
		from marketplace_integrations.services import delivery_note_workflow as workflow

		order = self._order()
		note = self.make_note(order)
		with patch.object(shipment, "validate_ready", side_effect=frappe.ValidationError("The receiver phone is missing.")):
			workflow.start_shipment(frappe._dict(name=note.name))

		self.assertTrue(frappe.db.exists("Delivery Note", note.name))
		self.assertIn(
			"The receiver phone is missing.", frappe.db.get_value("Delivery Note", note.name, "custom_last_integration_error")
		)

	def test_a_submitted_or_started_note_is_never_discarded(self):
		order = self._order()
		note = self.make_note(order)
		frappe.db.set_value("Delivery Note", note.name, "custom_integration_status", "Creation Unknown")
		frappe.db.commit()

		self.assertFalse(carrier_shipments.discard_draft(note.name, "x"))
		self.assertTrue(frappe.db.exists("Delivery Note", note.name))

	def test_the_outcome_of_a_deleted_note_is_answered_only_to_the_user_who_asked(self):
		from marketplace_integrations.api import order_shipment as api

		order = self._order()
		note = self.make_note(order)
		name = note.name
		self.assertTrue(carrier_shipments.discard_draft(name, "Bosta refused", requested_by="Administrator"))

		answer = api.shipment_state(name)
		self.assertEqual((answer["state"], answer["reason"]), ("discarded", "Bosta refused"))
		email = self.make_user("Stock User")
		frappe.set_user(email)
		try:
			other = api.shipment_state(name)
			self.assertEqual((other["state"], other["reason"]), ("missing", ""))
			self.assertEqual(other, api.shipment_state("MI-NEVER-EXISTED"))
		finally:
			frappe.set_user("Administrator")

	def test_the_wait_reports_a_deleted_note_as_failed_with_its_reason_and_no_link(self):
		order = self._order()
		result = bulk.process_order(order.name)
		with patch.object(shipment, "create_remote", side_effect=carrier_log.Failed("Bosta refused the address")):
			self._run_job()
		rows = [result]

		with patch.object(bulk, "WAIT_SECONDS", 0):
			bulk.wait_for_bosta(rows, lambda: None)

		self.assertEqual(rows[0]["status"], bulk.FAILED)
		self.assertIsNone(rows[0]["delivery_note"])
		self.assertIn("Bosta refused the address", rows[0]["message"])
		self.assertIn("was deleted", rows[0]["message"])

	# -- the job: progress, wait, summary -----------------------------------------------------

	def test_one_failing_order_does_not_stop_the_others(self):
		bad = self._order(platform=None)
		good = self._order()
		missing = f"SO-MISSING-{self.suffix}"

		with (
			patch("frappe.publish_realtime") as publish,
			patch.object(bulk, "WAIT_SECONDS", 0),
			patch.object(bulk, "enqueue_create_notification"),
		):
			results = bulk.run_bulk([missing, bad.name, good.name], "Bosta", "Administrator", run_id="r1")

		self.assertEqual(
			[row["status"] for row in results], [bulk.SKIPPED, bulk.SKIPPED, bulk.STILL_CREATING]
		)
		self.assertEqual([row["sales_order"] for row in results], [missing, bad.name, good.name])
		events = self._events(publish)
		self.assertEqual(events[-1]["stage"], "done")
		self.assertEqual(events[-1]["rows"], results)
		# The patch also catches Frappe's own realtime events (doc_update of each save): only the bulk events
		# are checked here.
		bulk_calls = [call for call in publish.call_args_list if call.args and call.args[0] == bulk.EVENT]
		self.assertTrue(bulk_calls)
		for call in bulk_calls:
			self.assertEqual(call.kwargs["user"], "Administrator")

	def test_progress_goes_from_creating_to_waiting_to_the_summary(self):
		first = self._order(rate=100)
		bad = self._order(platform=None)
		second = self._order(rate=200)

		with (
			patch("frappe.publish_realtime") as publish,
			patch.object(bulk.time, "sleep", side_effect=self._shipper()),
			patch.object(bulk, "enqueue_create_notification") as notify,
		):
			results = bulk.run_bulk(
				[first.name, bad.name, second.name], "Bosta", "Administrator", run_id="run-7"
			)

		self.assertEqual([row["status"] for row in results], [bulk.ACCEPTED, bulk.SKIPPED, bulk.ACCEPTED])
		events = self._events(publish)
		stages = [event["stage"] for event in events]
		self.assertEqual(stages[0], "creating")
		self.assertEqual(stages[-1], "done")
		self.assertLess(stages.index("waiting"), len(stages) - 1)
		self.assertTrue(all(event["run_id"] == "run-7" and event["total"] == 3 for event in events))
		processed = [event["processed"] for event in events if event["stage"] == "creating"]
		self.assertEqual(processed, sorted(processed))
		self.assertEqual(processed[0], 0)
		self.assertEqual(processed[-1], 3)
		# While an order is being handled it shows as creating
		self.assertTrue(any(row["status"] == bulk.CREATING for event in events for row in event["rows"]))
		waiting = [event for event in events if event["stage"] == "waiting"]
		self.assertEqual(waiting[0]["sent_total"], 2)
		self.assertEqual(waiting[0]["accepted"], 0)
		self.assertEqual(waiting[-1]["accepted"], 2)
		self.assertEqual(
			events[-1]["summary"], {"total": 3, "accepted": 2, "failed": 0, "skipped": 1, "still_creating": 0}
		)
		# Bosta confirmed: the notes stay drafts until the pickup event (#500)
		for row in results:
			if row["delivery_note"]:
				self.assertEqual(frappe.db.get_value("Delivery Note", row["delivery_note"], "docstatus"), 0)
		# The summary is kept as a native notification
		users, doc = notify.call_args.args
		self.assertEqual(users, ["Administrator"])
		self.assertIn("2 accepted, 0 failed, 1 skipped, 0 still creating", doc["subject"])
		self.assertIn("is not a marketplace order", doc["email_content"])
		self.assertEqual(doc["document_type"], "Delivery Note")

	def test_a_shipment_bosta_refuses_is_a_failure_with_its_reason_and_the_draft_deleted(self):
		order = self._order(rate=555.5)
		self._pay(order)

		with (
			patch("frappe.publish_realtime") as publish,
			patch.object(bulk.time, "sleep", side_effect=self._shipper()),
			patch.object(
				shipment, "create_remote", side_effect=carrier_log.Failed("Bosta refused the address")
			),
			patch.object(bulk, "enqueue_create_notification") as notify,
		):
			results = bulk.run_bulk([order.name], "Bosta", "Administrator", run_id="r")
		self._keep_invoices(order)

		self.assertEqual(results[0]["status"], bulk.FAILED)
		self.assertIn("Bosta did not accept the shipment: Bosta refused the address", results[0]["message"])
		self.assertIn("was deleted", results[0]["message"])
		self.assertIsNone(results[0]["delivery_note"])
		self.assertIsNone(self._note_of(order))
		self.assertIsNone(results[0]["sales_invoice"])
		summary = self._events(publish)[-1]["summary"]
		self.assertEqual((summary["accepted"], summary["failed"]), (0, 1))
		content = notify.call_args.args[1]["email_content"]
		self.assertIn("Bosta refused the address", content)

	def test_an_order_bosta_has_not_answered_yet_is_reported_still_creating(self):
		order = self._order()

		with (
			patch("frappe.publish_realtime") as publish,
			patch.object(bulk, "WAIT_SECONDS", 0),
			patch.object(bulk.time, "sleep") as sleep,
			patch.object(bulk, "enqueue_create_notification") as notify,
		):
			results = bulk.run_bulk([order.name], "Bosta", "Administrator", run_id="r")

		self.assertEqual(results[0]["status"], bulk.STILL_CREATING)
		self.assertIn("Check the Delivery Note list later", results[0]["message"])
		self.assertEqual(self._events(publish)[-1]["summary"]["still_creating"], 1)
		self.assertIn("1 still creating", notify.call_args.args[1]["subject"])
		sleep.assert_not_called()

	def test_created_at_bosta_and_still_a_draft_is_accepted_not_failed(self):
		order = self._order()
		result = bulk.process_order(order.name)
		frappe.db.set_value("Delivery Note", result["delivery_note"], "custom_integration_status", "Created")
		frappe.db.commit()
		rows = [result]

		with patch.object(bulk, "WAIT_SECONDS", 0):
			bulk.wait_for_bosta(rows, lambda: None)

		# #500: the draft is the end state until Bosta's pickup event
		self.assertEqual(rows[0]["status"], bulk.ACCEPTED)
		self.assertEqual(rows[0]["message"], "Accepted by Bosta")

	# -- pre-flight stock check (#476) ---------------------------------------------------------

	def _pin_stock_settings(self):
		"""The pre-flight depends on two Stock Settings: pin them so a site's own values cannot change a result."""
		fields = ("allow_negative_stock", "role_allowed_to_over_deliver_receive")
		previous = {field: frappe.db.get_single_value("Stock Settings", field) for field in fields}
		frappe.db.set_single_value("Stock Settings", {"allow_negative_stock": 0, "role_allowed_to_over_deliver_receive": ""})
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		frappe.db.commit()

		def restore():
			frappe.db.set_single_value("Stock Settings", previous)
			frappe.clear_document_cache("Stock Settings", "Stock Settings")
			frappe.db.commit()

		self.addCleanup(restore)

	def _staff(self, with_item_read=False):
		"""An ordinary user who can create and submit the documents. Without Item read by default: the pre-flight
		reads the warehouse stock for them without it."""
		perms = {k: v for k, v in STAFF_PERMISSIONS.items() if with_item_read or k != "Item"}
		email, _role = make_role_user(self, "Stock Staff", perms)
		self.enqueue.reset_mock()  # the User insert reaches the patched frappe.enqueue
		return email

	def _stock_order(self, qty=3, in_stock=0):
		"""A marketplace order for a stock item with ``in_stock`` units in its warehouse (a real Material Receipt)."""
		item = self._track(
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": f"TEST-STOCK-{frappe.generate_hash(length=6)}",
					"item_group": "Products",
					"stock_uom": "Nos",
					"is_stock_item": 1,
				}
			).insert()
		)
		plain_item, self.item = self.item, item  # make_order sells self.item
		try:
			order = self._order(qty=qty)
		finally:
			self.item = plain_item
		warehouse = order.items[0].warehouse
		self._stock_items.append(item.name)
		if in_stock:
			from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

			entry = make_stock_entry(
				item_code=item.name, qty=in_stock, to_warehouse=warehouse, company=self.company, rate=10
			)
			self._stock_entries.append(entry.name)
		frappe.db.commit()
		return order, warehouse

	def _stock_item(self):
		item = self._track(
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": f"TEST-PART-{frappe.generate_hash(length=6)}",
					"item_group": "Products",
					"stock_uom": "Nos",
					"is_stock_item": 1,
				}
			).insert()
		)
		self._stock_items.append(item.name)
		return item.name

	def _bundle_order(self, bundle_qty, components, extra_rows=(), in_stock=None):
		"""A marketplace order selling ``bundle_qty`` of a new Product Bundle (a non-stock parent) made of
		``components`` (``{item_code: qty per bundle}``), plus ``extra_rows`` (``[(item_code, qty)]``, plain rows
		of the same order). ``in_stock`` is ``{item_code: units}`` really received (Material Receipt) in the row
		warehouse."""
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		parent = self._track(
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": f"TEST-BUNDLE-{frappe.generate_hash(length=6)}",
					"item_group": "Products",
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			).insert()
		)
		self._track(
			frappe.get_doc(
				{
					"doctype": "Product Bundle",
					"new_item_code": parent.name,
					"items": [{"item_code": code, "qty": qty} for code, qty in components.items()],
				}
			).insert()
		)
		order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer.name,
				"company": self.company,
				"delivery_date": add_days(nowdate(), 3),
				"custom_marketplace_platform": "Shopify",
				"shipping_address_name": self.address.name,
				"contact_mobile": "01000000000",
				"items": [
					{"item_code": code, "qty": qty, "rate": 100, "delivery_date": add_days(nowdate(), 3)}
					for code, qty in [(parent.name, bundle_qty), *extra_rows]
				],
			}
		).insert()
		order.submit()
		self._track(order)
		warehouse = order.items[0].warehouse
		for code, qty in (in_stock or {}).items():
			entry = make_stock_entry(item_code=code, qty=qty, to_warehouse=warehouse, company=self.company, rate=10)
			self._stock_entries.append(entry.name)
		frappe.db.commit()
		return frappe.get_doc("Sales Order", order.name), warehouse

	def _short_note(self, order):
		"""A saved draft note of an order that is short of stock. A NEW Bosta note is refused at insert by the stock
		check (``validate_delivery_note``), so the check is switched off for the insert only: the tests then judge the
		stock of a draft that already exists (the form's Submit, a retry, an edit made after the draft was saved)."""
		with patch.object(carrier_shipments, "check_deliverable"):
			return self.make_note(order)

	def test_a_new_bosta_note_short_of_stock_is_refused_at_insert(self):
		order, _warehouse = self._stock_order(qty=3, in_stock=2)

		with self.assertRaises(carrier_shipments.NotDeliverable):
			self.make_note(order)
		frappe.clear_messages()

		self.assertIsNone(bulk.live_note(order.name))

	def tearDown(self):
		super().tearDown()
		# Posted stock rows cannot be removed through the ORM (the Material Receipt and the ledger rows of the
		# Delivery Notes the base class cancelled): delete what these tests posted, on the test site only.
		for entry in self._stock_entries:
			frappe.db.delete("GL Entry", {"voucher_no": entry})
			frappe.db.delete("Stock Entry Detail", {"parent": entry})
			frappe.db.delete("Stock Entry", {"name": entry})
			frappe.db.delete("Version", {"ref_doctype": "Stock Entry", "docname": entry})
		for item in self._stock_items:
			frappe.db.delete("Stock Ledger Entry", {"item_code": item})
			frappe.db.delete("Repost Item Valuation", {"item_code": item})
			frappe.db.delete("Bin", {"item_code": item})
		# The cancelled stock notes are purged but their GL rows stay; the naming series then reuses the name, and a
		# later test that deletes its own note fails with "linked with GL Entry". Drop the rows of vanished notes.
		if self._stock_entries or self._stock_items:
			notes = frappe.get_all("Delivery Note", pluck="name", limit_page_length=0)
			frappe.db.delete(
				"GL Entry", {"voucher_type": "Delivery Note", "voucher_no": ("not in", notes or [""])}
			)
		frappe.db.commit()

	def test_a_bulk_order_short_of_stock_is_skipped_with_no_draft_no_invoice_and_no_bosta_call(self):
		short, _warehouse = self._stock_order(qty=3, in_stock=2)
		self._pay(short)
		ok = self._order()

		email = self._staff(with_item_read=True)  # the bulk mapper needs Item read
		results = [self._as(email, bulk.process_order, name) for name in (short.name, ok.name)]
		self._keep_invoices(short)

		self.assertEqual(results[0]["status"], bulk.SKIPPED, results[0])
		self.assertIn("3 to deliver but only 2 in stock", results[0]["message"])
		self.assertIsNone(results[0]["delivery_note"])
		self.assertIsNone(bulk.live_note(short.name))
		self.assertEqual(bulk._invoices(short.name, 0) + bulk._invoices(short.name, 1), [])
		# The other order proceeds, and Bosta was only asked for it.
		self.assertEqual(results[1]["status"], bulk.SENT, results[1])
		self.assertEqual(self.http.sent(), [])
		self.assertEqual(
			[c.kwargs["delivery_note"] for c in self.enqueue.call_args_list if c.args[0].endswith("run_create")],
			[results[1]["delivery_note"]],
		)

	def test_a_bulk_order_with_enough_stock_creates_at_bosta_and_the_pickup_submits_it_as_the_requester(self):
		order, warehouse = self._stock_order(qty=3, in_stock=5)
		email = self._staff(with_item_read=True)  # the bulk mapper needs Item read

		result = self._as(email, bulk.process_order, order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(self.enqueue.call_args.kwargs["submit_as"], email)
		self._run_job()
		created_note = frappe.db.get_value(
			"Delivery Note", result["delivery_note"], ["docstatus", "custom_integration_status"], as_dict=True
		)
		# #500: the create job leaves a Created draft; the stock has not moved yet
		self.assertEqual((created_note.docstatus, created_note.custom_integration_status), (0, "Created"))
		self.assertEqual(
			frappe.db.get_value("Delivery Note", result["delivery_note"], "custom_shipment_requested_by"), email
		)
		# Bosta's pickup event queues this job, which submits the note as the requester
		frappe.db.set_value(
			"Delivery Note", result["delivery_note"], "custom_shipping_status", "Picked up from business"
		)
		carrier_shipments.run_submit_at_pickup(result["delivery_note"])
		submitted = frappe.db.get_value(
			"Delivery Note", result["delivery_note"], ["docstatus", "custom_integration_status", "modified_by"], as_dict=True
		)
		self.assertEqual((submitted.docstatus, submitted.custom_integration_status), (1, "Created"))
		self.assertEqual(len(self.http.calls_of("create")), 1)
		# The real stock moved: 5 received, 3 delivered.
		self.assertEqual(frappe.db.get_value("Bin", {"item_code": self._stock_items[-1], "warehouse": warehouse}, "actual_qty"), 2)

	def test_the_form_submit_of_a_note_short_of_stock_is_refused_with_the_same_text_and_no_request_row(self):
		order, _warehouse = self._stock_order(qty=3, in_stock=2)
		note = self._short_note(order)
		email = self._staff()

		with self.assertRaises(frappe.ValidationError):
			self._as(email, carrier_shipments.request_create, note.name)
		bulk_message = strip_html_tags(frappe.message_log[-1].get("message") or "") if frappe.message_log else ""
		frappe.clear_messages()

		self.assertIn("3 to deliver but only 2 in stock", bulk_message)
		self.assertFalse(
			frappe.db.exists(
				"Integration Request", {"reference_doctype": "Delivery Note", "reference_docname": note.name}
			)
		)
		self.assertEqual(self.http.sent(), [])
		self.assertIn(
			frappe.db.get_value("Delivery Note", note.name, "custom_integration_status") or "", ("", "Not Created")
		)
		# The bulk path raises the same text before anything is committed.
		doc = frappe.get_doc("Delivery Note", note.name)
		with self.assertRaises(frappe.ValidationError) as caught:
			carrier_shipments.check_deliverable(doc)
		self.assertEqual(strip_html_tags(str(caught.exception)).strip(), bulk_message.strip())

	def test_a_note_with_enough_stock_is_queued(self):
		order, _warehouse = self._stock_order(qty=3, in_stock=3)
		note = self.make_note(order)

		self.assertTrue(carrier_shipments.request_create(note.name)["queued"])

	def test_the_one_step_action_refuses_a_product_bundle_order_and_the_form_judges_the_components(self):
		part, other = self._stock_item(), self._stock_item()
		# 3 bundles need 6 of `part` (2 each) and 3 of `other`; only 5 of `part` are in stock.
		order, warehouse = self._bundle_order(3, {part: 2, other: 1}, in_stock={part: 5, other: 10})
		self._pay(order)

		email = self._staff(with_item_read=True)  # the bulk mapper needs Item read
		result = self._as(email, bulk.process_order, order.name)
		self._keep_invoices(order)

		# The one-step action skips any order with a Product Bundle item, whatever the stock.
		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("Product Bundle", result["message"])
		self.assertIsNone(result["delivery_note"])
		self.assertIsNone(bulk.live_note(order.name))
		self.assertEqual(bulk._invoices(order.name, 0) + bulk._invoices(order.name, 1), [])
		self.assertEqual(self.http.sent(), [])
		self.assertEqual([c for c in self.enqueue.call_args_list if c.args[0].endswith("run_create")], [])

		# The form: a draft saved earlier carries the packed items; the components are judged, no request row, no Bosta call.
		note = self._short_note(order)
		self.assertEqual(len(note.packed_items), 2)
		with self.assertRaises(frappe.ValidationError) as caught:
			self._as(self._staff(), carrier_shipments.request_create, note.name)
		frappe.clear_messages()
		self.assertIn(
			f"Item {part}: 6 to deliver but only 5 in stock in warehouse {warehouse}",
			strip_html_tags(str(caught.exception)),
		)
		self.assertNotIn(other, strip_html_tags(str(caught.exception)))
		self.assertFalse(
			frappe.db.exists(
				"Integration Request", {"reference_doctype": "Delivery Note", "reference_docname": note.name}
			)
		)
		self.assertEqual(self.http.sent(), [])

	def test_a_bundle_with_enough_component_stock_is_queued_by_the_form_and_still_skipped_by_the_one_step_action(self):
		part, other = self._stock_item(), self._stock_item()
		order, _warehouse = self._bundle_order(3, {part: 2, other: 1}, in_stock={part: 6, other: 3})
		note = self.make_note(order)
		self.assertTrue(carrier_shipments.request_create(note.name)["queued"])

		second, _warehouse = self._bundle_order(3, {part: 2, other: 1}, in_stock={part: 6, other: 3})
		email = self._staff(with_item_read=True)
		result = self._as(email, bulk.process_order, second.name)
		self._keep_invoices(second)

		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("Product Bundle", result["message"])

	def test_a_component_used_by_a_bundle_and_a_plain_row_is_checked_together(self):
		part = self._stock_item()
		# 2 bundles use 2 `part`, the plain row asks for 2 more: 4 in all, 3 in stock (each alone would pass).
		order, warehouse = self._bundle_order(2, {part: 1}, extra_rows=[(part, 2)], in_stock={part: 3})
		note = self._short_note(order)

		with self.assertRaises(frappe.ValidationError) as caught:
			carrier_shipments.check_deliverable(frappe.get_doc("Delivery Note", note.name))
		frappe.clear_messages()

		self.assertIn(f"Item {part}: 4 to deliver but only 3 in stock in warehouse {warehouse}", str(caught.exception))

	def test_a_negative_bin_reads_as_zero_in_the_message(self):
		order, warehouse = self._stock_order(qty=3, in_stock=0)
		note = self._short_note(order)
		from erpnext.stock.utils import get_bin

		frappe.db.set_value("Bin", get_bin(self._stock_items[-1], warehouse).name, "actual_qty", -2)

		with self.assertRaises(frappe.ValidationError) as caught:
			carrier_shipments.check_deliverable(frappe.get_doc("Delivery Note", note.name))
		frappe.clear_messages()

		self.assertIn("3 to deliver but only 0 in stock", str(caught.exception))

	def test_a_retry_with_a_stored_carrier_reference_skips_the_stock_check(self):
		# Creation Unknown: the shipment may exist at the carrier, so the lookup-first retry must reach it.
		order, _warehouse = self._stock_order(qty=3, in_stock=0)
		note = self._short_note(order)
		frappe.db.set_value(
			"Delivery Note",
			note.name,
			{"custom_carrier_reference": note.name, "custom_integration_status": carrier_log.UNKNOWN},
		)
		frappe.db.commit()

		result = carrier_shipments.request_create(note.name)

		self.assertTrue(result["queued"], result)
		self.assertTrue(self.enqueue.call_args.kwargs["lookup_first"])

	def test_an_item_that_allows_negative_stock_is_not_refused(self):
		order, _warehouse = self._stock_order(qty=3, in_stock=0)
		item = self._stock_items[-1]
		frappe.db.set_value("Item", item, "allow_negative_stock", 1)
		frappe.clear_document_cache("Item", item)
		self.addCleanup(frappe.clear_document_cache, "Item", item)
		note = self.make_note(order)  # accepted at insert: the item allows negative stock

		carrier_shipments.check_deliverable(frappe.get_doc("Delivery Note", note.name))

	def test_a_note_over_the_quantity_left_on_the_sales_order_is_refused(self):
		order, _warehouse = self._stock_order(qty=3, in_stock=10)
		note = self.make_note(order)
		frappe.db.set_value("Delivery Note Item", note.items[0].name, {"qty": 5, "stock_qty": 5})
		doc = frappe.get_doc("Delivery Note", note.name)

		with self.assertRaises(frappe.ValidationError) as caught:
			carrier_shipments.check_deliverable(doc)
		frappe.clear_messages()

		self.assertIn("5 to deliver but only 3 left on Sales Order", str(caught.exception))

	def test_a_created_draft_is_accepted_even_when_an_earlier_submit_error_is_stored(self):
		# #500: nothing submits a Bosta note after Created, so a stored submit error does not turn the run into a failure
		order = self._order()
		result = bulk.process_order(order.name)
		frappe.db.set_value(
			"Delivery Note",
			result["delivery_note"],
			{
				"custom_integration_status": "Created",
				"custom_last_integration_error": "Bosta picked the shipment up; the Delivery Note could not be confirmed: credit limit",
			},
		)
		frappe.db.commit()
		rows = [result]
		changes = []

		bulk.wait_for_bosta(rows, lambda: changes.append(True))

		self.assertEqual(rows[0]["status"], bulk.ACCEPTED)
		self.assertEqual(len(changes), 1)

	def test_the_bulk_note_is_one_whole_order_draft_so_edit_order_accepts_it(self):
		from marketplace_integrations.services import order_edit

		order = self._order(rate=100)
		result = bulk.process_order(order.name)
		self.assertIsNone(order_edit.draft_note_problem(order.name), result)

	def test_a_crash_outside_an_order_still_ends_with_a_done_event_and_a_notification(self):
		order = self._order()
		with (
			patch("frappe.publish_realtime") as publish,
			patch.object(bulk, "wait_for_bosta", side_effect=RuntimeError("worker lost")),
			patch.object(bulk, "enqueue_create_notification") as notify,
			patch("frappe.log_error") as log_error,
		):
			results = bulk.run_bulk([order.name], "Bosta", "Administrator", run_id="r")

		self.assertEqual(results[0]["status"], bulk.FAILED)
		self.assertIn("worker lost", results[0]["message"])
		last = self._events(publish)[-1]
		self.assertEqual(last["stage"], "done")
		self.assertEqual(last["summary"]["failed"], 1)
		notify.assert_called_once()
		log_error.assert_called_once()

	def test_a_failing_notification_never_breaks_the_run(self):
		order = self._order(platform=None)
		with (
			patch("frappe.publish_realtime"),
			patch.object(bulk, "enqueue_create_notification", side_effect=RuntimeError("down")),
			patch("frappe.log_error") as log_error,
		):
			results = bulk.run_bulk([order.name], "Bosta", "Administrator")

		self.assertEqual(results[0]["status"], bulk.SKIPPED)
		log_error.assert_called_once()

	def test_an_unexpected_error_in_one_order_is_a_failed_row_not_a_crash(self):
		first = self._order(platform=None)
		second = self._order(platform=None)
		real = shipping.ship_order

		def flaky(name, method, add_customer_note=1):
			if name == first.name:
				raise RuntimeError("boom")
			return real(name, method, add_customer_note)

		with (
			patch.object(shipping, "ship_order", side_effect=flaky),
			patch("frappe.publish_realtime"),
			patch("frappe.log_error") as log_error,
			patch.object(bulk, "enqueue_create_notification"),
		):
			results = bulk.run_bulk([first.name, second.name], "Bosta", "Administrator")

		self.assertEqual([row["status"] for row in results], [bulk.FAILED, bulk.SKIPPED])
		self.assertEqual(results[0]["message"], "boom")
		log_error.assert_called_once()

	# -- request and permissions ------------------------------------------------------------

	def test_the_request_queues_one_job_with_the_clean_names(self):
		order = self._order()

		answer = bulk.queue_bulk([order.name, order.name, " "], "Bosta")

		self.assertTrue(answer["queued"])
		self.assertEqual(answer["count"], 1)
		self.assertEqual(answer["orders"], [order.name])
		call = self.enqueue.call_args
		self.assertEqual(call.args[0], "marketplace_integrations.services.bulk_delivery_notes.run_bulk")
		self.assertEqual(call.kwargs["sales_orders"], [order.name])
		self.assertEqual(call.kwargs["shipping_method"], "Bosta")
		self.assertEqual(call.kwargs["requested_by"], frappe.session.user)
		self.assertEqual(call.kwargs["run_id"], answer["run_id"])
		self.assertTrue(call.kwargs["deduplicate"])

	def test_a_run_that_is_already_queued_is_answered_not_queued(self):
		self.enqueue.return_value = None  # frappe.enqueue(deduplicate=True) answers None for a live job id

		answer = bulk.queue_bulk(["SO-1"], "Bosta")

		self.assertFalse(answer["queued"])
		self.assertIn("still in progress", answer["message"])

	def test_the_batch_is_validated(self):
		self.assertEqual(bulk.parse_orders('["SO-1", "SO-2"]'), ["SO-1", "SO-2"])
		for bad in ([f"SO-{i}" for i in range(bulk.MAX_ORDERS + 1)], [], "not json", "{", None, 5):
			with self.assertRaises(frappe.ValidationError, msg=str(bad)[:20]):
				bulk.parse_orders(bad)
		with self.assertRaises(frappe.ValidationError):
			bulk.queue_bulk(["SO-1"], "Noon")

	def test_a_user_who_cannot_create_and_submit_the_documents_is_refused_up_front(self):
		email, _role = make_role_user(self, "Bulk Reader", {"Sales Order": ["read"]})
		# make_role_user's User/Role inserts reach the patched frappe.enqueue; only the request is checked.
		self.enqueue.reset_mock()
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				bulk.queue_bulk(["SO-1"], "Bosta")
		finally:
			frappe.set_user("Administrator")
		self.assertFalse(self.enqueue.called)

	def test_a_user_with_only_note_rights_is_accepted_because_no_invoice_is_made(self):
		# 2026-11-09: the one-step flow makes no Sales Invoice, so only the Delivery Note rights are asked for.
		email, _role = make_role_user(
			self, "Bulk Notes", {"Delivery Note": ["create", "submit"], "Sales Order": ["read"]}
		)
		frappe.set_user(email)
		try:
			bulk.check_permissions()
		finally:
			frappe.set_user("Administrator")

	def test_the_api_delegates(self):
		from marketplace_integrations.api import bulk_delivery_notes as api

		with patch.object(bulk, "queue_bulk", return_value={"queued": True, "count": 1}) as queue:
			self.assertEqual(api.create_delivery_notes(["SO-1"], "Bosta"), {"queued": True, "count": 1})
		# a missing value is 1, so an old cached script still adds the note (#567)
		queue.assert_called_once_with(["SO-1"], "Bosta", 1)

		with patch.object(bulk, "queue_bulk", return_value={"queued": True}) as queue:
			api.create_delivery_notes(["SO-1"], "Bosta", "0")
		queue.assert_called_once_with(["SO-1"], "Bosta", 0)

	def test_the_choice_is_carried_into_the_job_and_every_order(self):
		order = self._order()
		bulk.queue_bulk([order.name], "Bosta", 0)
		self.assertEqual(self.enqueue.call_args.kwargs["add_customer_note"], 0)

		with (
			patch.object(bulk, "process_order", return_value=shipping._result(order.name, bulk.SKIPPED, "x")) as one,
			patch("frappe.publish_realtime"),
			patch.object(bulk, "enqueue_create_notification"),
		):
			bulk.run_bulk([order.name], "Bosta", "Administrator", add_customer_note=0)
		one.assert_called_once_with(order.name, "Bosta", 0)

	# -- a staff user, not Administrator ----------------------------------------------------------

	def _as(self, email, function, *args):
		frappe.set_user(email)
		try:
			return function(*args)
		finally:
			frappe.set_user("Administrator")

	def test_a_staff_user_with_the_rights_can_ship_an_unpaid_order(self):
		email, _role = make_role_user(self, "Bulk Staff", STAFF_PERMISSIONS)
		order = self._order()

		result = self._as(email, bulk.process_order, order.name)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(self.enqueue.call_args.kwargs["submit_as"], email)

	def test_a_paid_order_ships_for_a_user_without_invoice_rights_and_makes_no_invoice(self):
		perms = {k: v for k, v in STAFF_PERMISSIONS.items() if k != "Sales Invoice"}
		email, _role = make_role_user(self, "Bulk No Invoice", perms)
		order = self._order(rate=555.5)
		self._pay(order)

		result = self._as(email, bulk.process_order, order.name)
		self._keep_invoices(order)

		self.assertEqual(result["status"], bulk.SENT, result)
		self.assertEqual(result["cod"], 0)
		self.assertIsNone(result["sales_invoice"])
		self.assertEqual(bulk._invoices(order.name, 1) + bulk._invoices(order.name, 0), [])
		self.assertEqual(self._note_of(order), result["delivery_note"])

	def test_a_document_level_user_permission_hides_the_order(self):
		email, _role = make_role_user(self, "Bulk Restricted", STAFF_PERMISSIONS)
		other = self._track(
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": f"Bulk Other {self.suffix}",
					"customer_group": self.customer.customer_group,
					"territory": self.customer.territory,
				}
			).insert()
		)
		restriction = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": email,
				"allow": "Customer",
				"for_value": other.name,
				"apply_to_all_doctypes": 1,
			}
		).insert()
		self.addCleanup(
			lambda: (frappe.delete_doc("User Permission", restriction.name, force=True), frappe.db.commit())
		)
		frappe.db.commit()
		order = self._order()

		result = self._as(email, bulk.process_order, order.name)

		self.assertEqual(result["status"], bulk.SKIPPED, result)
		self.assertIn("do not have permission to read", result["message"])
		self.assertIsNone(self._note_of(order))


class IntegrationTestCustomerNoteOnDeliveryNote(BostaFixtureMixin, IntegrationTestCase):
	"""#567: the Shopify customer note as a comment on a new Delivery Note."""

	NOTE = "Call me <img src=x onerror=alert(1)> before arriving"

	def setUp(self):
		super().setUp()
		from marketplace_integrations.integrations.shopify.test_products import make_shopify_account

		self.account = make_shopify_account(f"Note DN {self.suffix}")
		self.marketplace_order = frappe.get_doc(
			{
				"doctype": "Marketplace Order",
				"marketplace_account": self.account.name,
				"platform": "Shopify",
				"external_order_id": f"note-dn-{self.suffix}",
				"customer_note": self.NOTE,
			}
		).insert()
		frappe.db.commit()
		self.addCleanup(self._remove_marketplace_fixtures)

		def fill_city(doc):
			values = {"custom_bosta_city": "EG-01", "custom_bosta_city_name": "Cairo"}
			frappe.db.set_value("Delivery Note", doc.name, values, update_modified=False)
			doc.update(values)
			return True

		patcher = patch.object(shipment, "autofill_city", side_effect=fill_city)
		patcher.start()
		self.addCleanup(patcher.stop)

	def _remove_marketplace_fixtures(self):
		frappe.set_user("Administrator")
		frappe.delete_doc("Marketplace Order", self.marketplace_order.name, ignore_permissions=True, force=True)
		frappe.delete_doc("Marketplace Account", self.account.name, ignore_permissions=True, force=True)
		frappe.delete_doc("Shopify Connection", self.account.connection, ignore_permissions=True, force=True)
		frappe.db.commit()

	def _order(self, note=True):
		order = self.make_order(rate=100)
		values = {
			"custom_marketplace_platform": "Shopify",
			"shipping_address_name": self.address.name,
			"contact_mobile": "01000000000",
		}
		if note:
			values["custom_marketplace_order"] = self.marketplace_order.name
		frappe.db.set_value("Sales Order", order.name, values)
		frappe.db.commit()
		return frappe.get_doc("Sales Order", order.name)

	def _comments(self, note_name):
		return frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Delivery Note",
				"reference_name": note_name,
				"comment_type": "Comment",
				"comment_by": "Shopify",
			},
			pluck="content",
		)

	def test_the_field_is_ticked_by_default_and_is_in_the_field_order(self):
		meta = frappe.get_meta("Delivery Note")
		field = meta.get_field("custom_add_customer_note")
		self.assertEqual(field.fieldtype, "Check")
		self.assertEqual(str(field.default), "1")
		self.assertTrue(field.no_copy)
		self.assertEqual(field.depends_on, "eval:doc.__islocal && !doc.is_return")
		setter = frappe.db.get_value(
			"Property Setter", {"doc_type": "Delivery Note", "property": "field_order"}, "value"
		)
		order = frappe.parse_json(setter)
		self.assertEqual(len(order), len(meta.fields))
		self.assertEqual(len(order), len(set(order)))

	def test_a_new_note_with_the_box_ticked_gets_one_escaped_comment_and_unticked_none(self):
		order = self._order()
		ticked = self.make_note(order, custom_add_customer_note=1)
		comments = self._comments(ticked.name)
		self.assertEqual(len(comments), 1)
		self.assertTrue(comments[0].startswith("Customer note from Shopify: "))
		self.assertNotIn("<img", comments[0])
		self.assertIn("&lt;img", comments[0])

		other = self._order()
		unticked = self.make_note(other, custom_add_customer_note=0)
		self.assertEqual(self._comments(unticked.name), [])

	def test_an_order_without_a_note_or_a_return_note_gets_no_comment(self):
		order = self._order(note=False)
		note = self.make_note(order, custom_add_customer_note=1)
		self.assertEqual(self._comments(note.name), [])

		from marketplace_integrations.services import customer_note

		returned = frappe._dict(
			name="DN-RETURN",
			is_return=1,
			custom_add_customer_note=1,
			items=[frappe._dict(against_sales_order=self._order().name)],
		)
		returned.add_comment = lambda *a, **k: self.fail("a return note must get no comment")
		customer_note.add_to_delivery_note(returned)

	def test_a_failure_is_logged_and_never_raised(self):
		from marketplace_integrations.services import customer_note

		order = self._order()
		note = self.make_note(order, custom_add_customer_note=0)
		note.custom_add_customer_note = 1
		with (
			patch("frappe.model.document.Document.add_comment", side_effect=RuntimeError("boom")),
			patch("frappe.log_error") as log_error,
		):
			customer_note.add_to_delivery_note(note)
		log_error.assert_called_once()
		self.assertEqual(self._comments(note.name), [])

	def test_the_one_step_action_carries_the_choice_and_a_reused_draft_gets_no_second_comment(self):
		order = self._order()
		result = shipping.process_order(order.name, add_customer_note=1)
		self.assertEqual(result["status"], shipping.SENT, result)
		self.assertEqual(len(self._comments(result["delivery_note"])), 1)

		other = self._order()
		result = shipping.process_order(other.name, add_customer_note=0)
		self.assertEqual(result["status"], shipping.SENT, result)
		self.assertEqual(self._comments(result["delivery_note"]), [])

		# a draft the person made (comment from its own insert) is reused: still one comment
		third = self._order()
		draft = self.make_note(third, custom_add_customer_note=1)
		self.assertEqual(len(self._comments(draft.name)), 1)
		result = shipping.process_order(third.name, add_customer_note=1)
		self.assertEqual(result["delivery_note"], draft.name)
		self.assertEqual(len(self._comments(draft.name)), 1)

	def test_a_refused_shipment_deletes_the_note_and_its_comment(self):
		order = self._order()
		started = frappe.utils.now_datetime()
		with patch.object(
			carrier_shipments, "request_create", side_effect=frappe.ValidationError("The receiver phone is missing.")
		):
			result = shipping.process_order(order.name, add_customer_note=1)
		self.assertEqual(result["status"], shipping.FAILED)
		self.assertIsNone(result["delivery_note"])
		# delete_doc removes a document's Comments in a job queued after the commit; this class patches
		# frappe.enqueue, so run that job here, as a worker would.
		from frappe.model.delete_doc import delete_dynamic_links

		for call in self.enqueue.call_args_list:
			if call.args and call.args[0] == "frappe.model.delete_doc.delete_dynamic_links":
				if call.kwargs["doctype"] == "Delivery Note":
					delete_dynamic_links(call.kwargs["doctype"], call.kwargs["name"])
		frappe.db.commit()  # tearDown rolls back first
		left = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Delivery Note",
				"comment_by": "Shopify",
				"creation": [">=", started],
			},
			fields=["name", "reference_name", "content", "creation"],
		)
		self.assertEqual(left, [], left)

	def test_a_staff_user_without_marketplace_order_read_gets_the_comment(self):
		email, _role = make_role_user(self, "Note Staff", STAFF_PERMISSIONS)
		order = self._order()
		frappe.set_user(email)
		try:
			self.assertFalse(frappe.has_permission("Marketplace Order", "read"))
			result = shipping.process_order(order.name, add_customer_note=1)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(result["status"], shipping.SENT, result)
		self.assertEqual(
			len(self._comments(result["delivery_note"])),
			1,
			frappe.get_all(
				"Comment",
				filters={"reference_doctype": "Delivery Note", "reference_name": result["delivery_note"]},
				fields=["name", "creation", "comment_by", "comment_type", "owner"],
			),
		)

	def test_customer_note_state_needs_read_on_the_sales_order(self):
		from marketplace_integrations.api import order_shipment as api

		email, _role = make_role_user(self, "Note Reader", {"Sales Order": ["read"]})
		blind, _blind_role = make_role_user(self, "Note Blind", {"Customer": ["read"]})
		order = self._order()
		noteless = self._order(note=False)

		frappe.set_user(email)
		try:
			state = api.customer_note_state(order.name)
			self.assertEqual(state, {"has_note": True, "note": self.NOTE})
			self.assertEqual(api.customer_note_state(noteless.name), {"has_note": False, "note": ""})
		finally:
			frappe.set_user("Administrator")

		frappe.set_user(blind)
		try:
			with self.assertRaises(frappe.PermissionError):
				api.customer_note_state(order.name)
		finally:
			frappe.set_user("Administrator")

	def test_the_api_passes_the_choice_with_cint(self):
		from marketplace_integrations.api import order_shipment as api

		with (
			patch.object(shipping, "check_permissions"),
			patch.object(shipping, "process_order", return_value={"status": "sent"}) as one,
		):
			api.create_shipment("SO-1")
			api.create_shipment("SO-1", "0")
		self.assertEqual(one.call_args_list[0].kwargs, {"add_customer_note": 1})
		self.assertEqual(one.call_args_list[1].kwargs, {"add_customer_note": 0})
