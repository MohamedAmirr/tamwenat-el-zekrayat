# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Fill ``custom_returned`` of existing Sales Orders that have a submitted return Delivery Note (#562).

The flag is set by a queued job when a return note is submitted or cancelled, so an order returned before it existed
has none. Every submitted Sales Order with a submitted return note is recomputed with the same function the job uses
(``services/order_returned.recompute``), which writes only when the value changes and keeps ``modified``, so a second
run changes nothing.

Patches in ``post_model_sync`` run before the fixtures are imported, so the Custom Field does not exist yet: the
patch creates it itself from ``fixtures/custom_field.json`` (the same entry the fixture import applies later).
"""

import json
import os

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from marketplace_integrations.services.order_returned import FLAG_FIELD, recompute

BATCH_SIZE = 500


def execute():
	_ensure_custom_field()
	return_notes = frappe.get_all("Delivery Note", filters={"is_return": 1, "docstatus": 1}, pluck="name")
	sales_orders = set()
	for start in range(0, len(return_notes), BATCH_SIZE):
		sales_orders.update(
			frappe.get_all(
				"Delivery Note Item",
				filters={
					"parent": ["in", return_notes[start : start + BATCH_SIZE]],
					"parenttype": "Delivery Note",
					"against_sales_order": ["is", "set"],
				},
				pluck="against_sales_order",
			)
		)
	for name in sorted(sales_orders):
		recompute(name)


def _ensure_custom_field():
	path = os.path.join(os.path.dirname(__file__), "..", "..", "fixtures", "custom_field.json")
	with open(path) as handle:
		entries = json.load(handle)
	fields = [
		{k: v for k, v in entry.items() if k not in ("doctype", "name", "modified", "module")}
		for entry in entries
		if entry["dt"] == "Sales Order" and entry["fieldname"] == FLAG_FIELD
	]
	create_custom_fields({"Sales Order": fields}, ignore_validate=True)
