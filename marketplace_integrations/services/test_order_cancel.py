# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""The pre-flight of the cancel chain (epic #502, #501): everything that would stop a later step is refused BEFORE
step 1 (the carrier terminate), so a refused chain leaves the order untouched."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from marketplace_integrations.services import order_cancel


class IntegrationTestOrderCancelPreflight(IntegrationTestCase):
	def setUp(self):
		self.order = frappe._dict(name="SO-1", advance_paid=0, custom_returned=0)
		self.option = {
			"state": "eligible",
			"already_requested": False,
			"platform_cancelled": False,
			"reasons": [],
		}

	def _preflight(
		self,
		invoices=(),
		payments=(),
		drafts=(),
		permitted=True,
		picked_up=None,
		draft_payments=(),
		notes=None,
		**args,
	):
		def get_all(doctype, **kwargs):
			if doctype == "Payment Entry Reference":
				rows = draft_payments if (kwargs.get("filters") or {}).get("docstatus") == 0 else payments
				return list(rows)
			return {"Sales Invoice Item": list(invoices)}.get(doctype, [])

		def has_permission(doctype, ptype, doc=None, throw=False):
			if not permitted or (permitted != True and (doctype, ptype) == permitted):  # noqa: E712
				if throw:
					raise frappe.PermissionError
				return False
			return True

		draft_notes = [frappe._dict(name=name) for name in drafts]
		with (
			patch.object(order_cancel.order_edit, "picked_up_note", return_value=picked_up),
			patch.object(order_cancel.order_edit, "_notes", return_value=notes or []),
			patch.object(order_cancel.order_refund, "validate_refund") as validate_refund,
			patch.object(order_cancel.order_refund, "refund_entries", return_value=args.get("receive", [])),
			patch.object(
				order_cancel.order_refund,
				"existing_refund",
				return_value={"submitted": None, "draft": args.get("refund_draft")},
			),
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(frappe, "has_permission", side_effect=has_permission) as permission,
			patch.object(order_cancel, "_draft_notes", return_value=draft_notes),
			patch.object(order_cancel, "_check_draft_note_deletable"),
			patch.object(order_cancel.outbound, "get_platform_cancel_option", return_value=self.option),
		):
			order_cancel._preflight(self.order, args.get("mode", ""), args.get("fee", 0))
		self.validate_refund = validate_refund
		return permission

	def test_a_clean_order_passes_and_every_step_permission_is_checked(self):
		permission = self._preflight(drafts=["DN-1", "DN-2"])

		checked = {(call.args[0], call.args[1]) for call in permission.call_args_list}
		self.assertEqual(
			checked,
			{("Sales Order", "cancel"), ("Delivery Note", "write"), ("Delivery Note", "delete")},
		)

	def test_a_submitted_sales_invoice_is_refused_before_anything_is_cancelled(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(invoices=["SINV-1"])
		self.assertIn("SINV-1", str(caught.exception))
		self.assertIn("Nothing was cancelled", str(caught.exception))

	def test_a_linked_payment_entry_is_refused_before_anything_is_cancelled(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(payments=["PE-1"])
		self.assertIn("PE-1", str(caught.exception))
		self.assertIn("Nothing was cancelled", str(caught.exception))

	def test_missing_cancel_delete_or_write_permission_is_refused_up_front(self):
		for missing in (("Sales Order", "cancel"), ("Delivery Note", "write"), ("Delivery Note", "delete")):
			with self.subTest(missing=missing), self.assertRaises(frappe.PermissionError):
				self._preflight(drafts=["DN-1"], permitted=missing)

	def test_a_submitted_delivery_note_still_sends_the_order_to_the_return_flow(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(picked_up="DN-9")
		self.assertIn("DN-9", str(caught.exception))

	def test_a_draft_payment_entry_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(draft_payments=["PE-D"])
		self.assertIn("PE-D", str(caught.exception))
		self.assertIn("draft", str(caught.exception))
		self.assertIn("Nothing was done", str(caught.exception))

	def test_a_paid_order_lets_the_receive_entries_through_and_checks_the_refund_arguments(self):
		self.order.advance_paid = 500
		self._preflight(payments=["PE-1", "PE-2"], receive=["PE-1", "PE-2"], mode="Cash", fee=50)
		self.validate_refund.assert_called_once_with("SO-1", "Cash", 50)

	def test_a_refund_draft_already_waiting_for_accounts_needs_no_new_refund_arguments(self):
		self.order.advance_paid = 500
		self._preflight(payments=["PE-1"], receive=["PE-1"], refund_draft="PE-REFUND")
		self.validate_refund.assert_not_called()

	def test_a_paid_order_still_refuses_a_submitted_entry_that_is_not_a_receive_entry(self):
		self.order.advance_paid = 500
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(payments=["PE-1", "PE-X"], receive=["PE-1"], mode="Cash", fee=0)
		self.assertIn("PE-X", str(caught.exception))

	def test_a_paid_order_stays_refused_for_a_submitted_sales_invoice(self):
		self.order.advance_paid = 500
		with self.assertRaises(frappe.ValidationError):
			self._preflight(invoices=["SINV-1"], payments=["PE-1"], receive=["PE-1"], mode="Cash")

	def test_an_unpaid_order_checks_no_refund_arguments(self):
		self._preflight()
		self.validate_refund.assert_not_called()

	def test_a_returned_order_skips_the_carrier_refusal_and_the_delete_check(self):
		self.order.custom_returned = 1
		notes = [frappe._dict(name="DN-1", docstatus=1, is_return=0, custom_integration_status="Created")]
		permission = self._preflight(picked_up="DN-1", notes=notes)
		self.assertEqual(
			{(c.args[0], c.args[1]) for c in permission.call_args_list}, {("Sales Order", "submit")}
		)

	def test_a_returned_order_with_a_draft_return_note_is_refused(self):
		self.order.custom_returned = 1
		notes = [frappe._dict(name="DN-R", docstatus=0, is_return=1, custom_integration_status="")]
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(notes=notes)
		self.assertIn("DN-R", str(caught.exception))

	def test_a_returned_order_with_a_shipment_in_an_unsettled_state_is_refused(self):
		self.order.custom_returned = 1
		notes = [
			frappe._dict(
				name="DN-1", docstatus=1, is_return=0, custom_integration_status="Cancellation Pending"
			)
		]
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(notes=notes)
		self.assertIn("DN-1", str(caught.exception))

	def test_a_returned_order_with_any_sales_invoice_is_refused(self):
		self.order.custom_returned = 1
		with self.assertRaises(frappe.ValidationError) as caught:
			self._preflight(invoices=["SINV-D"])
		self.assertIn("SINV-D", str(caught.exception))

	def test_a_returned_order_still_needs_a_shopify_cancel_that_is_allowed(self):
		self.order.custom_returned = 1
		self.option = {
			"state": "blocked",
			"already_requested": False,
			"platform_cancelled": False,
			"reasons": ["No."],
		}
		with self.assertRaises(frappe.ValidationError):
			self._preflight()

	def test_a_refused_preflight_runs_no_step(self):
		steps = [MagicMock(), MagicMock(), MagicMock(), MagicMock()]
		sales_order = MagicMock(docstatus=1)
		sales_order.name = "SO-1"
		sales_order.get.return_value = "MKT-1"
		with (
			patch.object(frappe, "get_doc", return_value=sales_order),
			patch.object(order_cancel.order_edit, "is_shopify_order", return_value=True),
			patch.object(order_cancel, "_preflight", side_effect=frappe.ValidationError("no")),
			patch.object(order_cancel, "_cancel_shipment", steps[0]),
			patch.object(order_cancel, "_delete_draft_note", steps[1]),
			patch.object(order_cancel, "_cancel_sales_order", steps[2]),
			patch.object(order_cancel, "_cancel_on_platform", steps[3]),
			self.assertRaises(frappe.ValidationError),
		):
			order_cancel.cancel_order("SO-1")
		for step in steps:
			step.assert_not_called()


class IntegrationTestOrderCancelDraftNoteDeletable(IntegrationTestCase):
	"""Step 2 would refuse these notes, so the pre-flight refuses them before the carrier is terminated."""

	def _check(self, against=("SO-1",), links=()):
		note = SimpleNamespace(
			name="DN-1", items=[SimpleNamespace(against_sales_order=name) for name in against]
		)
		with (
			patch.object(order_cancel, "_draft_notes", return_value=[frappe._dict(name="DN-1")]),
			patch.object(frappe, "get_doc", return_value=note),
			patch("frappe.model.delete_doc.get_linked_docs", return_value=list(links)),
		):
			order_cancel._check_draft_note_deletable(SimpleNamespace(name="SO-1"))

	def test_a_note_of_this_order_alone_and_unlinked_passes(self):
		self._check()

	def test_a_note_holding_rows_of_another_order_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._check(against=("SO-1", "SO-2"))
		self.assertIn("DN-1", str(caught.exception))
		self.assertIn("Nothing was cancelled", str(caught.exception))

	def test_a_note_with_a_linked_draft_document_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._check(links=[{"reference_doctype": "Shipment", "reference_docname": "SHIP-1"}])
		self.assertIn("SHIP-1", str(caught.exception))
		self.assertIn("Nothing was cancelled", str(caught.exception))


class IntegrationTestOrderCancelChain(IntegrationTestCase):
	"""The order of the steps (#563): paid orders refund before the Sales Order cancel; returned orders refund, cancel on
	Shopify and close."""

	def _run(self, returned, fail=None, advance=0):
		calls = []

		def step(name):
			def run(*args, **kwargs):
				calls.append(name)
				if name == fail:
					raise order_cancel.Stopped("boom")

			return run

		order = MagicMock(docstatus=1, advance_paid=advance)
		order.name = "SO-1"
		order.get.side_effect = lambda key: {"custom_returned": 1 if returned else 0}.get(key, "MKT-1")
		with (
			patch.object(frappe, "get_doc", return_value=order),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
			patch.object(order_cancel.order_edit, "is_shopify_order", return_value=True),
			patch.object(order_cancel, "_preflight"),
			patch.object(order_cancel, "_cancel_shipment", step("carrier")),
			patch.object(order_cancel, "_delete_draft_note", step("delete_note")),
			patch.object(order_cancel, "_refund", step("refund")),
			patch.object(order_cancel, "_cancel_sales_order", step("cancel")),
			patch.object(order_cancel, "_cancel_on_platform", step("platform")),
			patch.object(order_cancel, "_close_sales_order", step("close")),
		):
			result = order_cancel.cancel_order("SO-1", "", "Cash", 5)
		return calls, result

	def test_a_normal_order_refunds_between_the_note_and_the_sales_order(self):
		calls, result = self._run(returned=False)
		self.assertEqual(calls, ["carrier", "delete_note", "refund", "cancel", "platform"])
		self.assertEqual(result["completed"][2], "refund")
		self.assertTrue(result["ok"])

	def test_a_returned_order_refunds_cancels_on_shopify_then_closes(self):
		calls, result = self._run(returned=True)
		self.assertEqual(calls, ["refund", "platform", "close"])
		self.assertEqual(result["completed"], ["refund", "platform", "close"])

	def test_a_shopify_failure_on_a_returned_order_stops_there_with_the_refund_kept(self):
		calls, result = self._run(returned=True, fail="platform")
		self.assertEqual(calls, ["refund", "platform"])
		self.assertEqual(result["completed"], ["refund"])
		self.assertEqual(result["stopped"]["step"], "platform")

	def test_a_returned_order_stopped_at_shopify_is_not_closed(self):
		calls, result = self._run(returned=True, fail="platform")
		self.assertNotIn("close", calls)
		self.assertFalse(result["ok"])

	def test_a_failed_refund_stops_at_the_refund_step_before_the_sales_order(self):
		calls, result = self._run(returned=False, fail="refund")
		self.assertEqual(calls, ["carrier", "delete_note", "refund"])
		self.assertEqual(result["stopped"]["label"], "Send the refund to Accounts")


class IntegrationTestOrderCancelRefundAndCloseSteps(IntegrationTestCase):
	def test_the_refund_step_is_skipped_when_nothing_is_paid(self):
		with (
			patch.object(frappe.db, "get_value", return_value=frappe._dict(docstatus=1, advance_paid=0)),
			patch.object(order_cancel.order_refund, "refund_order") as refund,
		):
			order_cancel._refund("SO-1", "Cash", 0)
		refund.assert_not_called()

	def test_the_refund_step_makes_the_draft_and_does_not_wait_for_accounts(self):
		# The first read is the row lock, then the order row; the advance stays allocated until Accounts submits.
		values = iter(["SO-1", frappe._dict(docstatus=1, advance_paid=500)])
		with (
			patch.object(frappe.db, "get_value", side_effect=lambda *a, **k: next(values)),
			patch.object(order_cancel.order_refund, "refund_order", return_value="PE-D") as refund,
		):
			order_cancel._refund("SO-1", "Cash", 0)
		refund.assert_called_once_with("SO-1", "Cash", 0)

	def test_the_sales_order_cancel_waits_while_the_advance_is_still_allocated(self):
		doc = MagicMock(docstatus=1, advance_paid=500)
		with (
			patch.object(frappe, "get_doc", return_value=doc),
			self.assertRaises(order_cancel.Stopped) as caught,
		):
			order_cancel._cancel_sales_order("SO-1")
		self.assertIn("waiting for Accounts", str(caught.exception))
		doc.cancel.assert_not_called()

	def test_the_refund_step_locks_the_sales_order_row_first(self):
		with (
			patch.object(
				frappe.db, "get_value", return_value=frappe._dict(docstatus=1, advance_paid=0)
			) as get_value,
			patch.object(order_cancel.order_refund, "refund_order"),
		):
			order_cancel._refund("SO-1", "Cash", 0)
		self.assertEqual(get_value.call_args_list[0].args[:3], ("Sales Order", "SO-1", "name"))
		self.assertTrue(get_value.call_args_list[0].kwargs["for_update"])

	def _platform(self, option, result=None, **kwargs):
		with (
			patch.object(order_cancel.outbound, "get_platform_cancel_option", return_value=option),
			patch.object(order_cancel.outbound, "request_platform_cancel", return_value=result) as request,
		):
			try:
				order_cancel._cancel_on_platform("SO-1", "OTHER", **kwargs)
			finally:
				self.request = request

	def _option(self, **extra):
		return {
			"state": "eligible",
			"already_requested": False,
			"platform_cancelled": False,
			"reasons": [],
			"instruction": "",
			**extra,
		}

	def test_a_returned_order_stops_while_shopify_has_not_confirmed_the_cancel(self):
		with self.assertRaises(order_cancel.Stopped) as caught:
			self._platform(self._option(), {"ok": True, "job_pending": True}, require_confirmed=True)
		self.assertIn("Shopify has not confirmed", str(caught.exception))
		self.request.assert_called_once()

	def test_a_returned_order_stops_on_a_request_already_sent_but_not_echoed_and_does_not_send_again(self):
		with self.assertRaises(order_cancel.Stopped):
			self._platform(self._option(already_requested=True), require_confirmed=True)
		self.request.assert_not_called()

	def test_a_returned_order_goes_on_once_shopify_confirmed(self):
		self._platform(self._option(already_requested=True, platform_cancelled=True), require_confirmed=True)
		self.request.assert_not_called()
		self._platform(self._option(), {"ok": True, "job_pending": False}, require_confirmed=True)
		self.request.assert_called_once()

	def test_an_ordinary_order_keeps_going_while_shopify_is_pending(self):
		self._platform(self._option(), {"ok": True, "job_pending": True})
		self._platform(self._option(already_requested=True))

	def test_the_close_step_checks_submit_permission_then_closes(self):
		doc = MagicMock(docstatus=1, status="To Deliver and Bill")
		with patch.object(frappe, "get_doc", return_value=doc):
			order_cancel._close_sales_order("SO-1")
		doc.check_permission.assert_called_once_with("submit")
		doc.update_status.assert_called_once_with("Closed")

	def test_the_close_step_is_skipped_for_an_order_that_is_already_closed(self):
		doc = MagicMock(docstatus=1, status="Closed")
		with patch.object(frappe, "get_doc", return_value=doc):
			order_cancel._close_sales_order("SO-1")
		doc.update_status.assert_not_called()
