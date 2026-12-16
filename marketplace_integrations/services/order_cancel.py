# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Cancel a Shopify order before the carrier picked it up (epic #502, issue #501).

One chain, in this order, each step committed before the next:

1. ``carrier``: the draft Delivery Note's shipment is cancelled at the carrier (Bosta terminate,
   ``carrier_shipments.cancel``). Skipped when there is no draft note or its shipment never started / is cancelled.
2. ``delivery_note``: the draft Delivery Note (if any) is deleted, with a comment on the Sales Order that names it and
   its tracking number. The native delete is allowed only because step 1 left no live shipment.
3. ``refund``: only when the order has a paid advance (``advance_paid`` > 0): ``order_refund.refund_order`` makes ONE
   DRAFT refund Payment Entry (fee deducted) and a ToDo for the Accounts Manager users, then the chain goes on at once.
   Accounts submits the draft; that submit frees the original payments (``order_refund.link_on_submit``). The money
   itself is paid back by hand (#563).
4. ``sales_order``: the Sales Order is cancelled (ERPNext releases its stock reservation). While the refund draft is
   not submitted the advance is still allocated and ERPNext would refuse, so this step stops ("waiting for Accounts");
   pressing the button again after Accounts submitted continues.
5. ``platform``: ``marketplace_outbound.request_platform_cancel`` cancels the order at Shopify.

A RETURNED order (``custom_returned`` = 1: delivered and returned, #562) cannot be cancelled by ERPNext (its Delivery
Notes are submitted), so its chain is ``refund`` (only when paid), ``platform`` (cancel at Shopify) and ``close``
(the Sales Order is closed, not cancelled). Its ``platform`` step stops while Shopify has not confirmed the cancel
(``job_pending``), so the order is closed only after the confirmation; pressing again re-checks. Its preflight
replaces the "carrier already has this order" refusal.

Every step re-reads the real documents, so the chain is resumable: a failure STOPS it, leaves the earlier steps as
they are, and the answer names the failed step and the reason; calling it again continues with that step (a step
already done is skipped). Nothing is undone automatically. Before the first irreversible step (only while the Sales
Order is still submitted) the whole chain is checked: a submitted Delivery Note means the carrier has the parcel, so
the order follows the return flow instead (a Sales Return against the note); a submitted Sales Invoice, a draft
Payment Entry, or a submitted Payment Entry other than the refundable Receive entries is refused (ERPNext would
stop the Sales Order cancel only after the shipment was terminated and the note deleted); the permissions of every
step (cancel on the Sales Order, write and delete on each draft note) are checked; the refund arguments (Mode of
Payment account, fee account, 0 <= fee < paid) are checked; and Shopify's own cancel rules
(``get_platform_cancel_option``) are read so a cancel Shopify will refuse does not terminate the shipment first.

Every note is handled the same whether it was made on the Delivery Note form or by the bulk path (both make a draft
Delivery Note of the order); the chain reads the notes, not how they were made.
"""

import html

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, strip_html_tags

from marketplace_integrations.services import carrier_log, order_edit, order_refund
from marketplace_integrations.services import marketplace_outbound as outbound
from marketplace_integrations.services.order_cancel_cascade import SKIP_PUSH_FLAG

CARRIER = "carrier"
DELIVERY_NOTE = "delivery_note"
REFUND = "refund"
SALES_ORDER = "sales_order"
PLATFORM = "platform"
CLOSE = "close"


def step_labels():
	return {
		CARRIER: _("Cancel the shipment at the carrier"),
		DELIVERY_NOTE: _("Delete the draft Delivery Note"),
		REFUND: _("Send the refund to Accounts"),
		SALES_ORDER: _("Cancel the Sales Order"),
		PLATFORM: _("Cancel the order on Shopify"),
		CLOSE: _("Close the Sales Order"),
	}


class Stopped(Exception):
	"""A step cannot go on (a plain-text reason)."""


def _plain(exc):
	"""Plain text of a message (Frappe messages are HTML; the client escapes the text where it shows it)."""
	return html.unescape(strip_html_tags(cstr(exc))).strip()[:500] or exc.__class__.__name__


def is_returned(order):
	return bool(cint(order.get("custom_returned")))


def cancel_order(sales_order, cancellation_reason="", refund_mode_of_payment="", return_fee=0):
	"""Run the chain for a Shopify Sales Order (the API has checked the permissions). Returns ``{"ok", "completed":
	[step], "completed_labels", "stopped": None | {"step", "label", "message"}, "refund_draft": name | None}``
	(``refund_draft`` is the refund draft still waiting for Accounts); raises only for a refusal before
	any step ran. A step that had nothing to do counts as completed. ``refund_mode_of_payment`` and ``return_fee``
	are used only when the order has a paid advance."""
	order = frappe.get_doc("Sales Order", sales_order)
	if not order_edit.is_shopify_order(order.get("custom_marketplace_order")):
		frappe.throw(_("Sales Order {0} is not linked to a Shopify order.").format(order.name))
	returned = is_returned(order)
	if order.docstatus == 1:
		_preflight(order, refund_mode_of_payment, return_fee)
	refund = lambda name: _refund(name, refund_mode_of_payment, return_fee)  # noqa: E731
	platform = lambda name: _cancel_on_platform(name, cancellation_reason)  # noqa: E731
	if returned:
		# The order is closed for good afterwards, so Shopify must have confirmed the cancel first.
		confirmed = lambda name: _cancel_on_platform(name, cancellation_reason, require_confirmed=True)  # noqa: E731
		chain = ((REFUND, refund), (PLATFORM, confirmed), (CLOSE, _close_sales_order))
	else:
		chain = (
			(CARRIER, _cancel_shipment),
			(DELIVERY_NOTE, _delete_draft_note),
			(REFUND, refund),
			(SALES_ORDER, _cancel_sales_order),
			(PLATFORM, platform),
		)
	completed = []
	paid = flt(order.advance_paid) > 0
	for step, run in chain:
		frappe.db.commit()
		try:
			run(order.name)
		except Exception as exc:
			frappe.db.rollback()
			if not isinstance(exc, (Stopped, frappe.ValidationError, frappe.PermissionError)):
				frappe.log_error(
					title="Order cancel chain step failed",
					message=f"{order.name} {step}\n{frappe.get_traceback()}",
				)
			frappe.clear_messages()
			return {
				"ok": False,
				"completed": completed,
				"completed_labels": [step_labels()[done] for done in completed],
				"stopped": {"step": step, "label": step_labels()[step], "message": _plain(exc)},
				"refund_draft": _pending_refund(order.name, paid),
			}
		frappe.db.commit()
		completed.append(step)
	return {
		"ok": True,
		"completed": completed,
		"completed_labels": [step_labels()[done] for done in completed],
		"stopped": None,
		"refund_draft": _pending_refund(order.name, paid),
	}


def _pending_refund(sales_order, paid):
	"""The refund draft waiting for Accounts (paid orders only), shown in the answer."""
	return order_refund.refund_draft(sales_order) if paid else None


def _preflight(order, refund_mode_of_payment="", return_fee=0):
	"""Refuse, before step 1 (the first irreversible one), whatever would stop a later step: a submitted note, a
	submitted Sales Invoice or a Payment Entry linked to the order (ERPNext would refuse or leave them half done at
	the Sales Order cancel, after the shipment was terminated and the note deleted), a missing permission on any
	step's document, a refund that cannot be booked, and a cancel Shopify would refuse. A returned order has its own
	checks (no draft or live note, no Sales Invoice) instead of the "carrier already has this order" refusal."""
	returned = is_returned(order)
	if returned:
		_check_returned(order)
	else:
		submitted = order_edit.picked_up_note(order.name)
		if submitted:
			frappe.throw(
				_(
					"The carrier already has this order (Delivery Note {0}). It can no longer be cancelled here: "
					"create a Sales Return against the Delivery Note."
				).format(submitted)
			)
	refunding = flt(order.advance_paid) > 0
	_check_linked_documents(order.name, refunding=refunding, returned=returned)
	_check_permissions(order, returned=returned)
	if not returned:
		_check_draft_note_deletable(order)
	# A refund draft already waiting for Accounts (an earlier press) needs no new refund arguments.
	if refunding and not order_refund.existing_refund(order.name)["draft"]:
		order_refund.validate_refund(order.name, refund_mode_of_payment, return_fee)
	option = outbound.get_platform_cancel_option(order)
	if option["state"] != outbound.ELIGIBLE and not (
		option["already_requested"] or option["platform_cancelled"]
	):
		frappe.throw(
			_("The order cannot be cancelled on Shopify: {0} Nothing was cancelled.").format(
				" ".join(option["reasons"]) or option["instruction"]
			)
		)


def _check_returned(order):
	"""A returned order: refuse a draft Delivery Note (for example an unsubmitted "Returned by Bosta" return), a note
	whose shipment has no settled state, and, until invoiced returns get their own decision, any Sales Invoice."""
	for note in order_edit._notes(order.name):
		if note.docstatus == 0:
			frappe.throw(
				_("Return Delivery Note {0} is still a draft. Submit it first. Nothing was done.").format(
					note.name
				)
			)
		if cstr(note.custom_integration_status) in (
			carrier_log.CREATING,
			carrier_log.UNKNOWN,
			carrier_log.CANCELLATION_PENDING,
			carrier_log.CANCELLATION_UNKNOWN,
		):
			frappe.throw(
				_(
					"The shipment of Delivery Note {0} has no settled state. Check it with the carrier on the Delivery Note first. Nothing was done."
				).format(note.name)
			)
	invoices = frappe.get_all(
		"Sales Invoice Item",
		filters={"sales_order": order.name, "docstatus": ["<", 2], "parenttype": "Sales Invoice"},
		pluck="parent",
		distinct=True,
		limit=1,
	)
	if invoices:
		frappe.throw(
			_(
				"Sales Invoice {0} is linked to this order. A returned order with an invoice is not closed here. Nothing was done."
			).format(invoices[0])
		)


def _check_linked_documents(sales_order, refunding=False, returned=False):
	"""Refuse while a submitted Sales Invoice bills the order, a draft Payment Entry references it, or a submitted
	Payment Entry references it (the same documents ``carrier_shipments._cancel_linked_sales_invoices`` and
	``_check_native_cancel_not_blocked`` guard for a Delivery Note; here nothing is cancelled for the person, who
	handles them first). When a refund is going to be booked (``refunding``), the submitted Receive entries are the
	payments it frees, so they pass; any other submitted entry still refuses."""
	if not returned:
		invoices = frappe.get_all(
			"Sales Invoice Item",
			filters={"sales_order": sales_order, "docstatus": 1, "parenttype": "Sales Invoice"},
			pluck="parent",
			distinct=True,
			limit=1,
		)
		if invoices:
			frappe.throw(
				_(
					"Sales Invoice {0} is submitted for this order. Cancel the invoice first. Nothing was cancelled."
				).format(invoices[0])
			)
	drafts = frappe.get_all(
		"Payment Entry Reference",
		filters={
			"reference_doctype": "Sales Order",
			"reference_name": sales_order,
			"docstatus": 0,
			"parenttype": "Payment Entry",
		},
		pluck="parent",
		limit=1,
	)
	if drafts:
		frappe.throw(
			_(
				"Payment Entry {0} for this order is a draft. Submit or delete it first. Nothing was done."
			).format(drafts[0])
		)
	allowed = set(order_refund.refund_entries(sales_order)) if refunding else set()
	payments = [
		name
		for name in frappe.get_all(
			"Payment Entry Reference",
			filters={
				"reference_doctype": "Sales Order",
				"reference_name": sales_order,
				"docstatus": 1,
				"parenttype": "Payment Entry",
			},
			pluck="parent",
		)
		if name not in allowed
	]
	if payments:
		frappe.throw(
			_(
				"Payment Entry {0} is linked to this order. Cancel or unlink it first. Nothing was cancelled."
			).format(payments[0])
		)


def _check_permissions(order, returned=False):
	"""Every step's permission up front, so no step runs when a later one would be refused: cancel on the Sales
	Order (submit for a returned order, which is closed), write (the carrier cancel) and delete (step 2) on each draft
	Delivery Note."""
	frappe.has_permission("Sales Order", "submit" if returned else "cancel", doc=order, throw=True)
	if returned:
		return
	for note in _draft_notes(order.name):
		frappe.has_permission("Delivery Note", "write", doc=note.name, throw=True)
		frappe.has_permission("Delivery Note", "delete", doc=note.name, throw=True)


def _check_draft_note_deletable(order):
	"""Refuse, before the carrier is touched, a draft note that step 2 would not delete: one that holds items of
	another order, or one a draft document is linked to (the native delete refuses it, after the shipment was
	terminated)."""
	from frappe.model.delete_doc import get_linked_docs

	for note in _draft_notes(order.name):
		doc = frappe.get_doc("Delivery Note", note.name)
		if {row.against_sales_order for row in doc.items} - {order.name}:
			frappe.throw(
				_(
					"Delivery Note {0} also holds items of other orders, so it is not deleted. Nothing was cancelled."
				).format(doc.name)
			)
		links = get_linked_docs(doc, "Delete")
		if links:
			frappe.throw(
				_(
					"Delivery Note {0} is linked with {1} {2}, so it cannot be deleted. Nothing was cancelled."
				).format(doc.name, _(links[0]["reference_doctype"]), links[0]["reference_docname"])
			)


def _draft_notes(sales_order):
	return [note for note in order_edit._notes(sales_order) if note.docstatus == 0 and not note.is_return]


def _cancel_shipment(sales_order):
	"""Step 1."""
	from marketplace_integrations.services import carrier_shipments

	for note in _draft_notes(sales_order):
		status = cstr(note.custom_integration_status)
		if status in (carrier_log.CREATING, carrier_log.UNKNOWN):
			raise Stopped(
				_(
					"The shipment of Delivery Note {0} has an unknown result. Check it with the carrier on the Delivery Note first."
				).format(note.name)
			)
		if status not in (
			carrier_log.CREATED,
			carrier_log.CANCELLATION_PENDING,
			carrier_log.CANCELLATION_UNKNOWN,
		):
			continue
		frappe.has_permission("Delivery Note", "write", doc=note.name, throw=True)
		result = carrier_shipments.cancel(note.name)
		if result["outcome"] != "cancelled":
			message = _plain(result["message"]) if result.get("message") else ""
			raise Stopped(
				_("The carrier did not cancel the shipment of Delivery Note {0}: {1}").format(
					note.name, message or _("The carrier gave no reason.")
				)
			)


def _delete_draft_note(sales_order):
	"""Step 2: delete the draft note; the Sales Order keeps a comment as the record."""
	for note in _draft_notes(sales_order):
		doc = frappe.get_doc("Delivery Note", note.name)
		if {row.against_sales_order for row in doc.items} - {sales_order}:
			raise Stopped(
				_("Delivery Note {0} also holds items of other orders, so it is not deleted.").format(
					doc.name
				)
			)
		tracking = cstr(doc.lr_no).strip()
		frappe.has_permission("Delivery Note", "delete", doc=doc, throw=True)
		frappe.delete_doc("Delivery Note", doc.name)
		frappe.get_doc("Sales Order", sales_order).add_comment(
			"Comment",
			_(
				"Draft Delivery Note {0} was deleted when the order was cancelled. Carrier tracking number: {1}."
			).format(doc.name, tracking or "-"),
		)


def _refund(sales_order, mode_of_payment, return_fee):
	"""Refund step: only while the order is submitted and holds a paid advance. It makes a DRAFT refund for Accounts
	(and their ToDo) when none exists and goes on at once; it never waits for Accounts. The Sales Order row is locked
	first, so a double press waits for the first one and then finds the draft (nothing more is made)."""
	frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
	row = frappe.db.get_value("Sales Order", sales_order, ["docstatus", "advance_paid"], as_dict=True)
	if not row or row.docstatus != 1 or flt(row.advance_paid) <= 0:
		return
	order_refund.refund_order(sales_order, mode_of_payment, return_fee)


def _close_sales_order(sales_order):
	"""Last step of a returned order: close the Sales Order (``update_status`` checks no permission itself, so the
	submit permission is checked here). Skipped when it is already Closed."""
	doc = frappe.get_doc("Sales Order", sales_order)
	if doc.docstatus != 1:
		raise Stopped(_("Sales Order {0} is not submitted.").format(sales_order))
	if doc.status == "Closed":
		return
	doc.check_permission("submit")
	doc.update_status("Closed")


def _cancel_sales_order(sales_order):
	"""Step 4."""
	doc = frappe.get_doc("Sales Order", sales_order)
	if doc.docstatus == 2:
		return
	if doc.docstatus != 1:
		raise Stopped(_("Sales Order {0} is not submitted.").format(sales_order))
	# ERPNext refuses to cancel an order whose advance is still allocated. The refund draft frees it only when Accounts
	# submits it, so this step waits for that (the earlier steps stay done; press the button again afterwards).
	if flt(doc.advance_paid) > 0:
		raise Stopped(
			_(
				"The refund is waiting for Accounts to submit it. Press Cancel Order again after it is submitted."
			)
		)
	# Step 5 pushes the cancel to Shopify itself: the Sales Order on_cancel hook (order_cancel_cascade) must not.
	frappe.flags[SKIP_PUSH_FLAG] = True
	try:
		doc.cancel()
	finally:
		frappe.flags[SKIP_PUSH_FLAG] = False


def _cancel_on_platform(sales_order, cancellation_reason, require_confirmed=False, pending_message=None):
	"""Last step of the ordinary chain, second of a returned order's. ``request_platform_cancel`` commits (it must
	never run inside the Sales Order cancel transaction, which the earlier steps have committed). With
	``require_confirmed`` (the returned chain, whose next step closes the order for good) the step stops while Shopify
	has not confirmed the cancellation (``job_pending``, or a request already sent but not echoed back): the next press
	re-checks, and the order is closed only after Shopify confirms. ``pending_message`` replaces that stop text for a
	caller that has no Cancel Order button to press again (the automatic close of a returned order, #572)."""
	pending = pending_message or _(
		"Shopify has not confirmed the cancellation yet. Press Cancel Order again to check."
	)
	option = outbound.get_platform_cancel_option(sales_order)
	if option["platform_cancelled"]:
		return
	if option["already_requested"]:
		if require_confirmed:
			raise Stopped(pending)
		return
	if option["state"] != outbound.ELIGIBLE:
		raise Stopped(" ".join(option["reasons"]) or option["instruction"])
	result = outbound.request_platform_cancel(sales_order, cancellation_reason)
	if require_confirmed and (result or {}).get("job_pending"):
		raise Stopped(pending)
