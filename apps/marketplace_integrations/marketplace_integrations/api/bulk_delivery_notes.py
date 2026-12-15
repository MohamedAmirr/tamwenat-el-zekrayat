# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Desk boundary of the bulk "Delivery Note" action on the Sales Order list. It only authorizes, validates
the batch and delegates to ``services/bulk_delivery_notes.py``; amounts and eligibility are never taken from
the client."""

import frappe
from frappe.utils import cint

from marketplace_integrations.services import bulk_delivery_notes


@frappe.whitelist(methods=["POST"])
def create_delivery_notes(sales_orders: str | list, shipping_method: str, add_customer_note: int | str = 1):
	"""Queue the bulk run for the given Sales Order names (at most ``MAX_ORDERS``). ``add_customer_note`` (default 1,
	so an older cached script still works) puts each order's Shopify note on its new Delivery Note as a comment (#567).
	Needs create and submit permission on Delivery Note. Progress and the final summary arrive on the
	``bulk_delivery_note_progress`` realtime event (sent at every stage: creating, waiting, done)."""
	return bulk_delivery_notes.queue_bulk(sales_orders, shipping_method, cint(add_customer_note))
