# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""#566: the Shopify customer note as a Sales Order comment.

``make_role_user`` commits, so ``tearDown`` deletes everything this class creates.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import escape_html

from marketplace_integrations.api.shopify_orders import refresh_order
from marketplace_integrations.integrations.shopify import orders
from marketplace_integrations.integrations.shopify.test_orders import EXECUTE_TARGET, make_order_payload
from marketplace_integrations.integrations.shopify.test_products import make_shopify_account
from marketplace_integrations.services.customer_note import comment_html, post_sales_order_comment
from marketplace_integrations.services.linked_sales_order_fixture import LinkedSalesOrderFixture
from marketplace_integrations.tests.utils import make_role_user

REAL_NOTE = (
	"Don't deliver on Monday as no one will be home... My apartment is 53 and building 53 as well... "
	"5th floor... Call me before you arrive "
)


class IntegrationTestCustomerNote(IntegrationTestCase):
	def setUp(self):
		self.account = make_shopify_account(f"Customer Note {frappe.generate_hash(length=8)}")
		self.fixtures = []

	def tearDown(self):
		frappe.set_user("Administrator")
		for name in frappe.get_all(
			"Marketplace Order", filters={"marketplace_account": self.account.name}, pluck="name"
		):
			frappe.delete_doc("Marketplace Order", name, ignore_permissions=True, force=True)
		for fixture in self.fixtures:
			fixture.cleanup()
		frappe.delete_doc("Marketplace Account", self.account.name, ignore_permissions=True, force=True)
		frappe.delete_doc("Shopify Connection", self.account.connection, ignore_permissions=True, force=True)
		frappe.db.commit()

	def _import(self, gid, note):
		payload = make_order_payload(gid)
		payload["note"] = note
		with patch(EXECUTE_TARGET, return_value={"order": payload}):
			return orders.import_order(self.account.name, gid)

	def _linked(self, gid, note):
		"""Import a first time (unlinked, so no comment), then link a real draft Sales Order."""
		order = self._import(gid, note)
		fixture = LinkedSalesOrderFixture()
		self.fixtures.append(fixture)
		fixture.link(order.name)
		return order.name, fixture

	def _comments(self, sales_order):
		return frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Sales Order",
				"reference_name": sales_order,
				"comment_type": "Comment",
				"comment_by": "Shopify",
			},
			order_by="creation asc, name asc",
			pluck="content",
		)

	def _gid(self):
		return f"gid://shopify/Order/{frappe.generate_hash(length=8)}"

	def test_real_note_is_stripped_stored_raw_and_shown_escaped(self):
		gid = self._gid()
		name, fixture = self._linked(gid, REAL_NOTE)

		stored = frappe.db.get_value("Marketplace Order", name, "customer_note")
		self.assertEqual(stored, REAL_NOTE.strip())
		self.assertIn("Don't", stored)
		self.assertFalse(stored.endswith(" "))

		# The linked order's next import posts it (the note was already stored, unposted).
		self._import(gid, REAL_NOTE)
		comments = self._comments(fixture.name)
		self.assertEqual(len(comments), 1)
		# escape_html writes the apostrophe as &apos;; Comment.validate's sanitizer turns it back into
		# a plain "'", which is harmless in element text. Every other character is unchanged.
		self.assertEqual(
			comments[0],
			f"Customer note from Shopify: {escape_html(REAL_NOTE.strip()).replace('&apos;', chr(39))}",
		)
		self.assertTrue(frappe.db.get_value("Marketplace Order", name, "customer_note_comment_hash"))

	def test_reimport_adds_no_second_comment_and_an_edit_adds_one_changed_comment(self):
		gid = self._gid()
		name, fixture = self._linked(gid, "First note")
		self._import(gid, "First note")
		self._import(gid, "First note")
		self.assertEqual(len(self._comments(fixture.name)), 1)

		self._import(gid, "Second note")
		comments = self._comments(fixture.name)
		self.assertEqual(len(comments), 2)
		self.assertEqual(comments[0], "Customer note from Shopify: First note")
		self.assertEqual(comments[1], "Customer note changed on Shopify: Second note")

		hash_before = frappe.db.get_value("Marketplace Order", name, "customer_note_comment_hash")
		self._import(gid, None)
		self.assertEqual(len(self._comments(fixture.name)), 2)
		self.assertEqual(frappe.db.get_value("Marketplace Order", name, "customer_note"), None)
		self.assertEqual(
			frappe.db.get_value("Marketplace Order", name, "customer_note_comment_hash"), hash_before
		)

	def test_markup_is_stored_raw_and_shown_escaped_with_line_breaks(self):
		note = "<script>alert(1)</script>\nsecond <img src=x onerror=alert(2)> line\r\nthird"
		gid = self._gid()
		name, fixture = self._linked(gid, note)
		self._import(gid, note)

		self.assertEqual(frappe.db.get_value("Marketplace Order", name, "customer_note"), note)
		comments = self._comments(fixture.name)
		self.assertEqual(len(comments), 1)
		self.assertNotIn("<script", comments[0])
		self.assertNotIn("<img", comments[0])
		self.assertIn("&lt;script&gt;", comments[0])
		self.assertEqual(comments[0].count("<br>"), 2)
		self.assertEqual(comment_html(note).count("<br>"), 2)

	# The note-only-change guarantee (no debounce bump, order stays Synced, hashes unchanged) is tested
	# on a really synced order in services/test_sales_order_sync.py.

	def test_other_platforms_and_cancelled_sales_orders_get_no_comment(self):
		gid = self._gid()
		name, fixture = self._linked(gid, "A note")
		frappe.db.set_value("Marketplace Order", name, "platform", "Talabat", update_modified=False)
		self.assertFalse(post_sales_order_comment(name))
		frappe.db.set_value("Marketplace Order", name, "platform", "Noon", update_modified=False)
		self.assertFalse(post_sales_order_comment(name))
		frappe.db.set_value("Marketplace Order", name, "platform", "Shopify", update_modified=False)
		self.assertEqual(self._comments(fixture.name), [])

		frappe.db.set_value("Sales Order", fixture.name, "docstatus", 2, update_modified=False)
		self.assertFalse(post_sales_order_comment(name))
		self.assertEqual(self._comments(fixture.name), [])
		self.assertFalse(frappe.db.get_value("Marketplace Order", name, "customer_note_comment_hash"))
		frappe.db.set_value("Sales Order", fixture.name, "docstatus", 0, update_modified=False)

	def test_unlinked_order_posts_nothing(self):
		order = self._import(self._gid(), "A note")
		self.assertFalse(post_sales_order_comment(order.name))
		self.assertFalse(frappe.db.get_value("Marketplace Order", order.name, "customer_note_comment_hash"))

	def test_staff_user_without_sales_order_write_still_posts_the_comment(self):
		gid = self._gid()
		name, fixture = self._linked(gid, "Staff note")
		email, _role = make_role_user(self, "Note Staff", {})
		frappe.get_doc("User", email).add_roles("Shopify User")
		frappe.clear_cache(user=email)
		payload = make_order_payload(gid)
		payload["note"] = "Staff note"
		frappe.set_user(email)
		try:
			self.assertFalse(frappe.has_permission("Sales Order", "write"))
			# The real entry point of "Refresh from Shopify": permission check, lock reads, upsert,
			# then the comment, all under the staff user.
			with patch(EXECUTE_TARGET, return_value={"order": payload}):
				refresh_order(name)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self._comments(fixture.name), ["Customer note from Shopify: Staff note"])
