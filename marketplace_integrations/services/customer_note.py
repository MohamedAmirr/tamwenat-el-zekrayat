# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Shopify customer note as a Sales Order comment (#566).

The note is stored raw on the Marketplace Order (``customer_note``) and shown, escaped, as one
Comment on the linked Sales Order. It is not part of the sync snapshot or the debounce
fingerprint: posting it must never move the order out of Synced. ``customer_note_comment_hash``
(sha256 of the note last posted) is the idempotency key.
"""

import hashlib

import frappe
from frappe import _
from frappe.utils import cint, cstr, escape_html

CANCELLED_DOCSTATUS = 2
COMMENT_BY = "Shopify"


def comment_html(note):
	"""The note as comment HTML: escaped once, line breaks kept as ``<br>``."""
	return escape_html(cstr(note)).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def note_hash(note):
	return hashlib.sha256(cstr(note).encode()).hexdigest()


def post_sales_order_comment(marketplace_order):
	"""Add the order's customer note to its Sales Order timeline when it is new or changed.

	``marketplace_order`` is a name or a Marketplace Order document. The row is read with a lock, so
	two imports cannot both post the same note; call this after the order's last save in the path
	(the hash is written with ``set_value``, which a later save of an older copy would overwrite).
	Does nothing unless the order is Shopify, linked to a Sales Order that is not cancelled, and has
	a note whose hash differs from the stored one. A note cleared on Shopify posts nothing and keeps
	the hash. Returns True when a comment was added.
	"""
	name = marketplace_order if isinstance(marketplace_order, str) else marketplace_order.name
	row = frappe.db.get_value(
		"Marketplace Order",
		name,
		["platform", "customer_note", "customer_note_comment_hash", "erpnext_sales_order"],
		as_dict=True,
		for_update=True,
	)
	if not row or row.platform != "Shopify" or not row.erpnext_sales_order:
		return False
	note = cstr(row.customer_note).strip()
	if not note:
		return False
	digest = note_hash(note)
	if digest == row.customer_note_comment_hash:
		return False
	if frappe.db.get_value("Sales Order", row.erpnext_sales_order, "docstatus") in (
		None,
		CANCELLED_DOCSTATUS,
	):
		return False

	html = comment_html(note)
	if row.customer_note_comment_hash:
		text = _("Customer note changed on Shopify: {0}").format(html)
	else:
		text = _("Customer note from Shopify: {0}").format(html)
	frappe.get_doc("Sales Order", row.erpnext_sales_order).add_comment("Comment", text, comment_by=COMMENT_BY)
	# An internal marker: a save would re-plan the sync status and write a Version row.
	frappe.db.set_value(
		"Marketplace Order", name, "customer_note_comment_hash", digest, update_modified=False
	)
	if not isinstance(marketplace_order, str):
		marketplace_order.customer_note_comment_hash = digest
	return True


def sales_order_note(sales_order):
	"""The stripped Shopify customer note of the Sales Order's Marketplace Order, else ``""``. A plain read with no
	permission check: the callers have already authorized the user on the Sales Order."""
	marketplace_order = frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")
	if not marketplace_order:
		return ""
	values = frappe.db.get_value(
		"Marketplace Order", marketplace_order, ["platform", "customer_note"], as_dict=True
	)
	if not values or values.platform != "Shopify":
		return ""
	return cstr(values.customer_note).strip()


def add_to_delivery_note(doc, method=None):
	"""``after_insert`` of a Delivery Note (#567): comment the Shopify customer note of each linked Sales Order.

	One Comment (author "Shopify", the same escaped text as the Sales Order comment) per distinct Sales Order of the
	rows. Does nothing for a return note, an unticked ``custom_add_customer_note`` or an order with no Shopify note.
	It never raises: the work runs in a savepoint and a failure is logged, so the note is still saved. The Marketplace
	Order is read without a permission check: the inserting user may already create the note against the Sales Order,
	and Marketplace Order read is not required to carry the note over. A comment follows its note (the note's delete
	removes it), and a rollback of the surrounding transaction removes it too.
	"""
	if doc.get("is_return") or not cint(doc.get("custom_add_customer_note")):
		return
	savepoint = "customer_note_on_delivery_note"
	try:
		orders = []
		for row in doc.get("items") or []:
			if row.get("against_sales_order") and row.against_sales_order not in orders:
				orders.append(row.against_sales_order)
		notes = [note for note in (sales_order_note(name) for name in orders) if note]
		if not notes:
			return
		frappe.db.savepoint(savepoint)
		try:
			for note in notes:
				text = _("Customer note from Shopify: {0}").format(comment_html(note))
				doc.add_comment("Comment", text, comment_by=COMMENT_BY)
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			raise
	except Exception:
		frappe.log_error(
			title="Customer note on Delivery Note failed", message=f"{doc.name}\n{frappe.get_traceback()}"
		)
