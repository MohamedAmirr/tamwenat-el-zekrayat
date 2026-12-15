# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""The Returned flag of a Sales Order (#562): ``recompute``, the queueing hook and the hook that keeps the stored value.

The note tests use the Bosta fixture's orders and notes (cleaned up by its ``tearDown``); the notes have no carrier,
so a plain submit works, as for a manual Sales Return. ``frappe.enqueue`` is patched by the fixture, so a queued job
never runs: a test calls ``recompute`` itself."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from marketplace_integrations.services import order_returned as service
from marketplace_integrations.tests.bosta_fixtures import BostaFixtureMixin

JOB = "marketplace_integrations.services.order_returned.recompute"


def flag(order):
	return frappe.db.get_value("Sales Order", order.name, service.FLAG_FIELD)


class IntegrationTestOrderReturned(BostaFixtureMixin, IntegrationTestCase):
	def _delivered(self, qty=2):
		"""A submitted order with one submitted Delivery Note that delivered all of it."""
		order = self.make_order(qty=qty)
		note = self.make_note(order=order, transporter="")
		note.submit()
		return order, note

	def _return(self, note, qty=None):
		"""A submitted Sales Return of ``note``; ``qty`` returns only that many units (all when None)."""
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		draft = make_sales_return(note.name)
		if qty is not None:
			draft.items[0].qty = -qty
		draft.insert()
		# Reload: ERPNext builds ``status_updater`` (the returned_qty rules) in ``__init__``, before the mapped
		# document has ``is_return`` set, so submitting the in-memory copy would not update the order's returned_qty.
		draft = frappe.get_doc("Delivery Note", draft.name)
		draft.submit()
		return draft

	def _two_row_order_delivering_only_the_first(self):
		"""An order of two items; only the first is delivered (one note with one row)."""
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		second = self._track(
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": f"TEST-RET2-{self.suffix}",
					"item_group": "Products",
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			).insert()
		)
		order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer.name,
				"company": self.company,
				"delivery_date": add_days(nowdate(), 3),
				"items": [
					{"item_code": item, "qty": 1, "rate": 100, "delivery_date": add_days(nowdate(), 3)}
					for item in (self.item.name, second.name)
				],
			}
		).insert()
		order.submit()
		self._track(order)
		note = make_delivery_note(order.name)
		note.items = note.items[:1]
		note.insert()
		note.submit()
		return order, note

	def _queued(self):
		return [
			call.kwargs.get("sales_order") for call in self.enqueue.call_args_list if call.args[:1] == (JOB,)
		]

	# --- recompute ----------------------------------------------------------------------

	def test_a_full_return_sets_the_flag_and_cancelling_it_clears_it(self):
		order, note = self._delivered()
		self.assertEqual(service.recompute(order.name), 0)

		returned = self._return(note)
		self.assertEqual(service.recompute(order.name), 1)
		self.assertEqual(flag(order), 1)

		returned.cancel()
		self.assertEqual(service.recompute(order.name), 0)
		self.assertEqual(flag(order), 0)

	def test_a_partial_return_leaves_the_flag_at_zero(self):
		order, note = self._delivered(qty=2)
		self._return(note, qty=1)

		self.assertEqual(service.recompute(order.name), 0)
		self.assertEqual(flag(order), 0)

	def test_a_row_only_partly_delivered_is_not_flagged_when_that_part_comes_back(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		order = self.make_order(qty=2)
		note = make_delivery_note(order.name)
		note.items[0].qty = 1  # one of the two units is delivered
		note.insert()
		note.submit()
		self._return(note)

		# delivered_qty is back to 0, but returned_qty (1) does not cover the ordered qty (2).
		self.assertEqual(service.recompute(order.name), 0)
		self.assertEqual(flag(order), 0)

	def test_an_order_without_a_return_note_stays_at_zero(self):
		order, _ = self._delivered()

		self.assertEqual(service.recompute(order.name), 0)

	def test_a_delivery_after_the_return_clears_the_flag(self):
		order, note = self._delivered()
		self._return(note)
		self.assertEqual(service.recompute(order.name), 1)

		# Re-ship: a new note delivers the order again, so its goods are with the customer again.
		again = self.make_note(order=frappe.get_doc("Sales Order", order.name), transporter="")
		again.submit()

		self.assertEqual(service.recompute(order.name), 0)
		self.assertEqual(flag(order), 0)

	def test_a_cancelled_delivery_leaves_the_flag_at_zero(self):
		order, note = self._delivered()
		returned = self._return(note)
		service.recompute(order.name)
		self.assertEqual(flag(order), 1)

		# Everything is undone, newest first (an original note cannot be cancelled while its return stands).
		returned.cancel()
		frappe.get_doc(
			"Delivery Note", note.name
		).cancel()  # reload: the return updated the note's returned_qty

		self.assertEqual(service.recompute(order.name), 0)
		self.assertEqual(flag(order), 0)

	def test_a_partly_delivered_order_is_not_flagged_when_the_delivered_part_comes_back(self):
		order, note = self._two_row_order_delivering_only_the_first()
		self._return(note)

		# The delivered row is back, the other row was never delivered: not everything ordered came back.
		self.assertEqual(service.recompute(order.name), 0)
		self.assertEqual(flag(order), 0)

	def test_recompute_takes_the_row_lock_only_when_the_value_changes(self):
		order, note = self._delivered()

		with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as get_value:
			service.recompute(order.name)  # 0 stored, 0 computed
		self.assertFalse(any(call.kwargs.get("for_update") for call in get_value.call_args_list))

		self._return(note)
		with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as get_value:
			service.recompute(order.name)  # 0 stored, 1 computed
		self.assertTrue(any(call.kwargs.get("for_update") for call in get_value.call_args_list))
		self.assertEqual(flag(order), 1)

	def test_recompute_keeps_modified_and_ignores_a_missing_order(self):
		order, note = self._delivered()
		self._return(note)
		modified = frappe.db.get_value("Sales Order", order.name, "modified")

		service.recompute(order.name)

		self.assertEqual(frappe.db.get_value("Sales Order", order.name, "modified"), modified)
		self.assertIsNone(service.recompute("SO-DOES-NOT-EXIST"))

	# --- keep_stored_returned -----------------------------------------------------------

	def test_a_stale_copy_cannot_change_the_flag(self):
		order, note = self._delivered()
		self._return(note)
		# Loaded after the return and before the flag is written, so it holds the old value 0.
		stale = frappe.get_doc("Sales Order", order.name)
		service.recompute(order.name)
		self.assertEqual(flag(order), 1)

		stale.save()  # a form or API save of the stale copy

		self.assertEqual(flag(order), 1)

	def test_a_save_cannot_set_the_flag_by_hand(self):
		order, _ = self._delivered()
		doc = frappe.get_doc("Sales Order", order.name)

		doc.set(service.FLAG_FIELD, 1)
		doc.save()

		self.assertEqual(flag(order), 0)

	# --- queue_recompute ----------------------------------------------------------------

	def test_a_note_queues_one_job_per_order_after_commit_without_deduplication(self):
		note = frappe._dict(
			name="DN-1",
			items=[
				frappe._dict(against_sales_order="SO-B"),
				frappe._dict(against_sales_order="SO-A"),
				frappe._dict(against_sales_order="SO-A"),
				frappe._dict(against_sales_order=None),
			],
		)

		service.queue_recompute(note)

		self.assertEqual(self.enqueue.call_count, 2)
		jobs = {call.kwargs["sales_order"]: call for call in self.enqueue.call_args_list}
		self.assertEqual(set(jobs), {"SO-A", "SO-B"})
		call = jobs["SO-A"]
		self.assertEqual(call.args[0], JOB)
		self.assertTrue(call.kwargs["enqueue_after_commit"])
		self.assertNotIn("deduplicate", call.kwargs)
		self.assertNotIn("job_id", call.kwargs)

	def test_a_note_without_a_sales_order_queues_nothing(self):
		service.queue_recompute(frappe._dict(name="DN-1", items=[frappe._dict(against_sales_order=None)]))

		self.enqueue.assert_not_called()

	def test_a_failed_enqueue_is_logged_and_never_raised(self):
		self.enqueue.side_effect = RuntimeError("queue down")
		note = frappe._dict(name="DN-1", items=[frappe._dict(against_sales_order="SO-A")])
		filters = {"method": "Queueing the Returned flag failed", "creation": [">", self._error_log_floor]}

		service.queue_recompute(note)  # must not raise

		logged = frappe.get_all("Error Log", filters=filters, pluck="name")
		self.assertTrue(logged)
		self.enqueue.side_effect = None  # delete_doc enqueues too, and the fixture's mock would raise again
		for name in logged:
			frappe.delete_doc("Error Log", name, force=True, ignore_permissions=True, delete_permanently=True)

	def test_submitting_and_cancelling_notes_queue_their_order(self):
		"""The doc_events wiring: a real delivery submit, return submit and return cancel each queue the order."""
		self.enqueue.reset_mock()
		order, note = self._delivered()
		self.assertEqual(self._queued(), [order.name])  # the delivery's submit

		self.enqueue.reset_mock()
		returned = self._return(note)
		self.assertEqual(self._queued(), [order.name])  # the return's submit

		self.enqueue.reset_mock()
		returned.cancel()
		self.assertEqual(self._queued(), [order.name])  # the return's cancel
