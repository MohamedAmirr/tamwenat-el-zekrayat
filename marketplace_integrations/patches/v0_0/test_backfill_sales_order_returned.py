# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""The patch filling ``custom_returned`` (#562), on the real database: an order built like SO-SHP-2026-01225 (a delivered
note and a submitted return note) is flagged, a missing field is created, and a second run changes nothing. The
Bosta fixture's orders and notes are cleaned up by its ``tearDown``."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from marketplace_integrations.patches.v0_0 import backfill_sales_order_returned as backfill
from marketplace_integrations.tests.bosta_fixtures import BostaFixtureMixin

FIELD = "custom_returned"


def flag(name):
	return frappe.db.get_value("Sales Order", name, FIELD)


class IntegrationTestBackfillSalesOrderReturned(BostaFixtureMixin, IntegrationTestCase):
	def _returned_order(self, return_qty=None):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		order = self.make_order(qty=2)
		note = self.make_note(order=order, transporter="")
		note.submit()
		draft = make_sales_return(note.name)
		if return_qty is not None:
			draft.items[0].qty = -return_qty
		draft.insert()
		# Reload: ERPNext builds ``status_updater`` in ``__init__``, before ``is_return`` is set on the mapped copy.
		draft = frappe.get_doc("Delivery Note", draft.name)
		draft.submit()
		return order

	def test_it_flags_a_fully_returned_order_and_changes_nothing_on_a_second_run(self):
		order = self._returned_order()
		other = self.make_order()  # no note at all
		self.assertEqual(flag(order.name), 0)

		backfill.execute()

		self.assertEqual(flag(order.name), 1)
		self.assertEqual(flag(other.name), 0)
		modified = frappe.db.get_value("Sales Order", order.name, "modified")

		with patch("marketplace_integrations.services.order_returned._write") as write:
			backfill.execute()

		write.assert_not_called()
		self.assertEqual(flag(order.name), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", order.name, "modified"), modified)

	def test_a_partially_returned_order_is_not_flagged(self):
		order = self._returned_order(return_qty=1)

		backfill.execute()

		self.assertEqual(flag(order.name), 0)

	def test_it_hands_the_fixture_entry_to_create_custom_fields(self):
		# Only proves the fixture entry is parsed and passed on (create_custom_fields is mocked). That the field
		# really appears on a site without it is a manual check, listed in docs/user-actions.md.
		with patch.object(backfill, "create_custom_fields") as create_fields:
			backfill.execute()

		create_fields.assert_called_once()
		fields = create_fields.call_args.args[0]["Sales Order"]
		self.assertEqual([field["fieldname"] for field in fields], [FIELD])
		self.assertTrue(create_fields.call_args.kwargs["ignore_validate"])
