# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""The "Returned" flag of a Sales Order (#562).

``custom_returned`` (Check, read-only, ``allow_on_submit``) is 1 when the order is submitted, has at least one submitted
return Delivery Note (a "Returned by Bosta" return, a Customer Return Pickup or a manual Sales Return) and every Sales
Order Item has ``delivered_qty`` <= 0 and ``returned_qty`` >= ``qty`` (ERPNext's status updater keeps both in the row's
``qty`` unit: a return note lowers ``delivered_qty`` and raises ``returned_qty`` through ``so_detail``), that is,
everything ordered was delivered and came back. A partial return, or an order only partly delivered, stays 0. It exists so the Sales Order list can be
filtered by it (``in_standard_filter``); it changes no status and closes nothing.

``queue_recompute`` (Delivery Note ``on_submit`` / ``on_cancel``, EVERY note against a Sales Order: a re-delivery or a
cancelled delivery changes the answer too) queues ``recompute`` per order after the commit, so the submitter's
transaction takes no lock on the order row. No deduplication: ``recompute`` is idempotent. It never raises and makes
no HTTP call. ``recompute`` writes without hooks and keeps ``modified`` (the flag is a marker, not an
edit of the order), under a row lock.

``keep_stored_returned`` (Sales Order ``validate`` / ``before_update_after_submit``) puts the stored value back on every
document save, so a stale form or a server ``doc.save()`` cannot change the flag: only ``recompute`` writes it.
"""

import frappe
from frappe.utils import cint, flt

FLAG_FIELD = "custom_returned"


def keep_stored_returned(doc, method=None):
	"""Sales Order ``validate`` and ``before_update_after_submit``: restore the stored flag (0 on a new or copied
	order). Never raises."""
	before = doc.get_doc_before_save()
	doc.set(FLAG_FIELD, cint(before.get(FLAG_FIELD)) if before else 0)


def queue_recompute(doc, method=None):
	"""Delivery Note ``on_submit`` / ``on_cancel``: queue ``recompute`` for each Sales Order the note is against.

	Every note counts, not only a return: a new delivery after a return, or a cancelled delivery, changes the answer.
	Queued after the commit, so a rolled-back submit queues nothing. Not deduplicated: ``recompute`` is idempotent
	under the row lock and writes only on a change, so a second job is harmless and an old job cannot drop a newer
	one. Never raises."""
	try:
		for sales_order in sorted(
			{row.against_sales_order for row in doc.get("items") or [] if row.against_sales_order}
		):
			frappe.enqueue(
				"marketplace_integrations.services.order_returned.recompute",
				queue="short",
				enqueue_after_commit=True,
				sales_order=sales_order,
			)
	except Exception:
		frappe.log_error(
			title="Queueing the Returned flag failed", message=f"{doc.name}\n{frappe.get_traceback()}"
		)


def _is_fully_returned(sales_order):
	"""True when a submitted return Delivery Note is against the order and no item has a delivered quantity left."""
	note_names = frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": sales_order, "parenttype": "Delivery Note", "docstatus": 1},
		pluck="parent",
	)
	if not note_names or not frappe.db.exists(
		"Delivery Note", {"name": ["in", list(set(note_names))], "is_return": 1, "docstatus": 1}
	):
		return False
	items = frappe.get_all(
		"Sales Order Item",
		filters={"parent": sales_order, "parenttype": "Sales Order"},
		fields=["qty", "delivered_qty", "returned_qty"],
	)
	# Everything ordered was delivered and came back: no unit is with the customer and the returned quantity covers the
	# ordered quantity on every row. ERPNext keeps delivered_qty and returned_qty in the row's own `qty` unit (source
	# field `qty`, not `stock_qty`), so they compare with `qty` directly. A row never delivered, or only partly, fails.
	return bool(items) and all(
		flt(row.delivered_qty) <= 0 and flt(row.returned_qty) >= flt(row.qty) for row in items
	)


def recompute(sales_order):
	"""Set ``custom_returned`` of the order from its Delivery Notes. Returns the new value (0 or 1), or None when the
	order does not exist. Writes only when the value changes. Does not commit; the job or patch runner does."""
	row = _compute(sales_order)
	if row is None:
		return None
	value, stored = row
	if value == stored:
		return value  # nothing to change: no row lock taken
	# It differs: lock the row, then look again. Under MariaDB's REPEATABLE READ the plain reads of the second look may
	# still see the first read's snapshot; a note committed in between queues its own job, which recomputes again.
	frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
	row = _compute(sales_order)
	if row is None:
		return None
	value, stored = row
	if value != stored:
		_write(sales_order, value)
	return value


def _compute(sales_order):
	"""``(value it should have, stored value)``, or None when the order does not exist."""
	row = frappe.db.get_value("Sales Order", sales_order, ["docstatus", FLAG_FIELD], as_dict=True)
	if not row:
		return None
	value = 1 if cint(row.docstatus) == 1 and _is_fully_returned(sales_order) else 0
	return value, cint(row.get(FLAG_FIELD))


def _write(sales_order, value):
	frappe.db.set_value("Sales Order", sales_order, FLAG_FIELD, value, update_modified=False)
	# An open form shows the new value after its next refresh (the same message Frappe sends after a save).
	frappe.publish_realtime(
		"doc_update",
		{
			"modified": frappe.db.get_value("Sales Order", sales_order, "modified"),
			"doctype": "Sales Order",
			"name": sales_order,
		},
		doctype="Sales Order",
		docname=sales_order,
		after_commit=True,
	)
