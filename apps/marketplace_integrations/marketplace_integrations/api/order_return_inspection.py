# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Endpoints of the "Finish inspection" and "Reopen inspection" buttons of a return Delivery Note (#571). The work and the
permission checks (submit on the note) are in ``services/order_return_inspection.py``."""

import frappe

from marketplace_integrations.services import order_return_inspection


@frappe.whitelist(methods=["POST"])
def finish_inspection(return_note):
	"""Close a draft return whose every unit is damaged or missing. Returns the Journal Entry name or ``None``."""
	return order_return_inspection.finish_inspection(return_note)


@frappe.whitelist(methods=["POST"])
def reopen_inspection(return_note):
	"""Reopen a return closed by ``finish_inspection``."""
	order_return_inspection.reopen_inspection(return_note)
