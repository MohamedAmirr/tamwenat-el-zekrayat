# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Authorized API boundary for outbound order actions (#181).

Thin: authorizes the caller, then delegates to ``services/marketplace_outbound.py``,
which owns eligibility, the platform call and the echo-guard marker.
"""

import frappe
from frappe import _
from frappe.utils import flt

from marketplace_integrations.services import (
	marketplace_outbound,
	order_cancel,
	order_cancel_cascade,
	order_edit,
	order_refund,
	order_return_refund,
)


@frappe.whitelist(methods=["POST"])
def get_platform_cancel_option(sales_order: str):
	"""Whether the marketplace order behind this Sales Order can be cancelled from ERPNext."""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("read")
	marketplace_order = sales_order_doc.get("custom_marketplace_order")
	if marketplace_order:
		frappe.get_doc("Marketplace Order", marketplace_order).check_permission("read")
	return marketplace_outbound.get_platform_cancel_option(sales_order_doc)


@frappe.whitelist(methods=["POST"])
def get_shopify_cancel_choice(sales_order: str):
	"""Whether the Sales Order form asks before cancelling if Shopify is cancelled too. Needs cancel permission on the
	Sales Order only (no Marketplace Order permission: the answer is a yes or no)."""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("cancel")
	return order_cancel_cascade.shopify_push_choice(sales_order_doc.name)


@frappe.whitelist(methods=["POST"])
def skip_shopify_cancel_push(sales_order: str):
	"""The user chose "Cancel in ERPNext only": their next cancel of this order does not cancel it on Shopify."""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("cancel")
	order_cancel_cascade.skip_push_on_next_cancel(sales_order_doc.name)
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
def request_platform_cancel(sales_order: str, cancellation_reason: str = ""):
	"""Ask the marketplace to cancel the order behind this Sales Order.

	Needs submit permission on the Sales Order (it is the Sales Order that is being
	closed or cancelled) and write permission on the Marketplace Order (it is changed).
	"""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("submit")
	marketplace_order = sales_order_doc.get("custom_marketplace_order")
	if not marketplace_order:
		frappe.throw(_("Sales Order {0} is not linked to a marketplace order.").format(sales_order_doc.name))
	frappe.get_doc("Marketplace Order", marketplace_order).check_permission("write")
	return marketplace_outbound.request_platform_cancel(sales_order_doc.name, cancellation_reason)


@frappe.whitelist(methods=["POST"])
def get_order_edit_preview(sales_order: str, items: str | list | None = None):
	"""Edit Order (#500): the editable rows, or what changing them would do, without any network call.

	Anyone who may edit the Sales Order may ask. ``items`` is ``[{"docname", "qty"}]``.
	"""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("write")
	return order_edit.get_edit_preview(sales_order_doc, items)


@frappe.whitelist(methods=["POST"])
def edit_order(sales_order: str, items: str | list, fingerprint: str = ""):
	"""Edit Order (#500): send the reviewed quantities to Shopify, then change ERPNext in one transaction.

	Same permission as ERPNext's own Update Items (write and submit on the Sales Order, which
	``update_child_qty_rate`` checks on the session user); the Marketplace Order marker is a system write,
	so no Marketplace Order permission is needed. After the pickup nobody may edit (no override role).
	"""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("write")
	sales_order_doc.check_permission("submit")
	return order_edit.edit_order(sales_order_doc, items, fingerprint)


def _authorize_cancel(sales_order: str):
	"""Cancel permission on the Sales Order and document-level write on the Marketplace Order (the platform row
	filter applies). Returns the Sales Order doc."""
	sales_order_doc = frappe.get_doc("Sales Order", sales_order)
	sales_order_doc.check_permission("cancel")
	marketplace_order = sales_order_doc.get("custom_marketplace_order")
	if not marketplace_order:
		frappe.throw(_("Sales Order {0} is not linked to a marketplace order.").format(sales_order_doc.name))
	frappe.get_doc("Marketplace Order", marketplace_order).check_permission("write")
	return sales_order_doc


@frappe.whitelist(methods=["POST"])
def get_cancel_refund_plan(sales_order: str):
	"""What Cancel Order would pay back for a paid order (#563): ``{"returned", "paid", "modes", "company",
	"refund_draft"}`` (the company is named in the dialog when no Mode of Payment has an account for it;
	``refund_draft`` is the draft already waiting for Accounts, or None). Same
	authorization as ``cancel_order``; the amounts are computed on the server (Payment Entry, Account and Mode of
	Payment reads skip only the permission check, the caller being authorized above)."""
	sales_order_doc = _authorize_cancel(sales_order)
	returned = order_cancel.is_returned(sales_order_doc)
	if sales_order_doc.docstatus != 1 or not flt(sales_order_doc.advance_paid) > 0:
		return {
			"returned": returned,
			"paid": 0,
			"modes": [],
			"company": sales_order_doc.company,
			"refund_draft": None,
		}
	plan = order_refund.refund_plan(sales_order_doc.name)
	return {
		"returned": returned,
		"paid": plan["paid"],
		"modes": plan["modes"],
		"company": plan["company"],
		"refund_draft": order_refund.refund_draft(sales_order_doc.name),
	}


@frappe.whitelist(methods=["POST"])
def cancel_order(
	sales_order: str,
	cancellation_reason: str = "",
	refund_mode_of_payment: str = "",
	return_fee: str | float = 0,
):
	"""Cancel a Shopify order before the carrier picked it up (#501): carrier shipment, draft Delivery Note, refund
	of a paid order (#563), Sales Order, then Shopify, stopping at the first failure (call again to continue). A
	returned order is refunded, cancelled on Shopify and closed instead. Needs cancel permission on the Sales Order
	and write on the Marketplace Order (the platform cancel marks it); each step checks its own document's
	permission as the session user, except the refund's Payment Entry, Account and Mode of Payment access (see
	``services/order_refund.py``). ``refund_mode_of_payment`` and ``return_fee`` are checked on the server."""
	sales_order_doc = _authorize_cancel(sales_order)
	return order_cancel.cancel_order(
		sales_order_doc.name, cancellation_reason, refund_mode_of_payment, return_fee
	)


@frappe.whitelist(methods=["POST"])
def retry_shopify_refund(payment_entry: str):
	"""Needs Attention "Retry" of a refund of returned goods that Shopify was not told about (#572, #573): queue the
	idempotent Shopify record again. Needs read permission on the Payment Entry and write permission on the Marketplace
	Order it belongs to (the call logs on it). Nothing is sent here: the job runs in the background."""
	frappe.get_doc("Payment Entry", payment_entry).check_permission("read")
	refund = frappe.db.get_value("Payment Entry", payment_entry, [order_return_refund.MARKER], as_dict=True)
	sales_order = refund and order_return_refund.order_of_refund(refund)
	marketplace_order = sales_order and frappe.db.get_value(
		"Sales Order", sales_order, "custom_marketplace_order"
	)
	if not marketplace_order:
		frappe.throw(_("Payment Entry {0} does not belong to a Shopify order.").format(payment_entry))
	frappe.get_doc("Marketplace Order", marketplace_order).check_permission("write")
	order_return_refund.queue_refund_retry(payment_entry)
	return {"ok": True, "queued": True}


@frappe.whitelist(methods=["POST"])
def clear_shopify_edit_marker(marketplace_order: str):
	"""Clear a Marketplace Order's Shopify item edit marker (recovery action, System Manager only)."""
	frappe.only_for("System Manager")
	return marketplace_outbound.clear_edit_marker_manually(marketplace_order)
