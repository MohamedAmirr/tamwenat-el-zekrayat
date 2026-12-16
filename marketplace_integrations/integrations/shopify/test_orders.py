# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Every test here mocks ShopifyClient.execute() directly - never a real
Shopify call - following the same pattern as test_products.py/
test_inventory_sync.py. This module lives outside any doctype/ folder, so
IntegrationTestCase's auto-test-record generation never runs for it (see
docs/frappe-conventions.md's "A test module that lives outside any doctype/
folder" note) - fixture documents (Marketplace Account, Item) are built
directly, same as always."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from rq.timeouts import BaseTimeoutException, JobTimeoutException

from marketplace_integrations.integrations.shopify import orders
from marketplace_integrations.integrations.shopify.constants import SHOPIFY_ORDER_IMPORT_LOCK_WAIT_ATTEMPTS
from marketplace_integrations.integrations.shopify.test_products import make_shopify_account
from marketplace_integrations.marketplace_integrations.doctype.marketplace_account.test_marketplace_account import (
	STAND_IN_CONNECTION,
	STAND_IN_CONNECTION_DOCTYPE,
)
from marketplace_integrations.services.linked_sales_order_fixture import LinkedSalesOrderFixture

EXECUTE_TARGET = "marketplace_integrations.integrations.shopify.client.ShopifyClient.execute"

# #109's own acceptance criterion: "Refund evidence produces no accounting or
# stock document." Every doctype the shared upsert must never touch, per this
# issue's "how enforced" section.
NO_SIDE_EFFECT_DOCTYPES = (
	"Stock Ledger Entry",
	"Stock Entry",
	"GL Entry",
	"Journal Entry",
	"Sales Order",
	"Sales Invoice",
	"Delivery Note",
	"Payment Entry",
)


def _order_gid(suffix):
	return f"gid://shopify/Order/{suffix}"


def _query_block(query, name):
	"""Return the text of the ``name { ... }`` selection (the blocks used here have no nesting)."""
	start = query.index(f"{name} {{")
	return query[start : query.index("}", start)]


def make_order_payload(order_gid, updated_at="2026-09-27T10:05:00Z", **overrides):
	"""Build one Shopify GraphQL Order node, including a refund with a
	refundLineItem carrying restockType - the exact fixture shape #109's own
	acceptance criterion requires a test for."""
	value = {
		"id": order_gid,
		"name": "#2001",
		"createdAt": "2026-09-27T10:00:00Z",
		"updatedAt": updated_at,
		"cancelledAt": None,
		"cancelReason": None,
		"closed": False,
		"closedAt": None,
		"displayFinancialStatus": "PARTIALLY_REFUNDED",
		"displayFulfillmentStatus": "FULFILLED",
		"currencyCode": "EGP",
		"presentmentCurrencyCode": "EGP",
		"currentSubtotalPriceSet": {"shopMoney": {"amount": "80.00", "currencyCode": "EGP"}},
		"currentTotalDiscountsSet": {"shopMoney": {"amount": "0.00", "currencyCode": "EGP"}},
		"currentTotalTaxSet": {"shopMoney": {"amount": "8.00", "currencyCode": "EGP"}},
		"currentShippingPriceSet": {"shopMoney": {"amount": "5.00", "currencyCode": "EGP"}},
		"currentTotalDutiesSet": {"shopMoney": {"amount": "0.00", "currencyCode": "EGP"}},
		"currentTotalPriceSet": {"shopMoney": {"amount": "93.00", "currencyCode": "EGP"}},
		"transactions": [
			{
				"id": "gid://shopify/OrderTransaction/1",
				"kind": "SALE",
				"status": "SUCCESS",
				"amountSet": {"shopMoney": {"amount": "111.00", "currencyCode": "EGP"}},
				"createdAt": "2026-09-27T10:00:05Z",
				"processedAt": "2026-09-27T10:00:05Z",
			}
		],
		"refunds": [
			{
				"id": "gid://shopify/Refund/1",
				"createdAt": "2026-09-27T10:04:00Z",
				"note": "Customer changed their mind",
				"totalRefundedSet": {"shopMoney": {"amount": "18.00", "currencyCode": "EGP"}},
				"refundLineItems": {
					"pageInfo": {"hasNextPage": False},
					"nodes": [
						{
							"id": "gid://shopify/RefundLineItem/1",
							"quantity": 1,
							"restockType": "RESTOCK",
							"lineItem": {"id": "gid://shopify/LineItem/1"},
							"subtotalSet": {"shopMoney": {"amount": "16.00", "currencyCode": "EGP"}},
							"totalTaxSet": {"shopMoney": {"amount": "2.00", "currencyCode": "EGP"}},
						}
					],
				},
			}
		],
		"lineItems": {
			"pageInfo": {"hasNextPage": False},
			"nodes": [
				{
					"id": "gid://shopify/LineItem/1",
					"name": "Coffee",
					"sku": "COFFEE-1",
					"quantity": 3,
					"currentQuantity": 2,
					"unfulfilledQuantity": 2,
					"nonFulfillableQuantity": 0,
					"variant": {"id": "gid://shopify/ProductVariant/1"},
					"originalUnitPriceSet": {"shopMoney": {"amount": "20.00", "currencyCode": "EGP"}},
					"discountAllocations": [],
				}
			],
		},
	}
	value.update(overrides)
	return value


class IntegrationTestImportOrderNoSideEffects(IntegrationTestCase):
	def test_order_query_requests_formatted_gateway_beside_exact_gateway(self):
		self.assertIn("gateway formattedGateway manualPaymentGateway", orders._ORDER_QUERY)

	def test_order_query_requests_the_note_and_not_custom_attributes(self):
		self.assertRegex(orders._ORDER_QUERY, r"\n\s+note\n")
		self.assertNotIn("customAttributes", orders._ORDER_QUERY)

	def setUp(self):
		self.account = make_shopify_account(f"Order Import {frappe.generate_hash(length=8)}")

	def test_refund_with_restock_line_item_creates_no_accounting_or_stock_documents(self):
		before = {doctype: frappe.db.count(doctype) for doctype in NO_SIDE_EFFECT_DOCTYPES}
		order_gid = _order_gid(frappe.generate_hash(length=8))
		payload = make_order_payload(order_gid)

		with patch(EXECUTE_TARGET, return_value={"order": payload}):
			result = orders.import_order(self.account.name, order_gid)

		self.assertTrue(result)
		self.assertEqual(result.doctype, "Marketplace Order")
		for doctype in NO_SIDE_EFFECT_DOCTYPES:
			self.assertEqual(frappe.db.count(doctype), before[doctype], f"{doctype} row count changed")

	def test_shipping_lines_are_persisted_and_query_asks_for_them(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		payload = make_order_payload(order_gid)
		payload["requiresShipping"] = True
		payload["shippingLines"] = {
			"pageInfo": {"hasNextPage": False},
			"nodes": [{"title": "Express", "code": "express", "carrierIdentifier": "gid://x/1"}],
		}

		with patch(EXECUTE_TARGET, return_value={"order": payload}) as execute:
			result = orders.import_order(self.account.name, order_gid)

		query, variables = execute.call_args.args[:2]
		for needle in (
			"shippingLines(first: $shippingLinesFirst)",
			"provinceCode",
			"countryCodeV2",
		):
			self.assertIn(needle, query)
		# firstName/lastName also exist in the customer block: assert on the address blocks only.
		for block in ("shippingAddress", "billingAddress"):
			text = _query_block(query, block)
			self.assertIn("firstName", text, block)
			self.assertIn("lastName", text, block)
		self.assertEqual(variables["shippingLinesFirst"], 10)
		result.reload()
		stored = frappe.parse_json(result.shipping_lines)
		self.assertTrue(stored["requiresShipping"])
		self.assertEqual(stored["shippingLines"][0]["code"], "express")

	def test_order_query_retries_without_address_names_when_shopify_rejects_them(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		payload = make_order_payload(order_gid)
		queries = []

		def fake_execute(_client, query, variables=None, *args, **kwargs):
			queries.append(query)
			if len(queries) == 1:
				frappe.throw("Shopify GraphQL request returned errors: Access denied for firstName field.")
			return {"order": payload}

		with patch(EXECUTE_TARGET, autospec=True, side_effect=fake_execute):
			result = orders.import_order(self.account.name, order_gid)

		self.assertTrue(result)
		self.assertEqual(len(queries), 2)
		for block in ("shippingAddress", "billingAddress"):
			self.assertIn("firstName", _query_block(queries[0], block))
			self.assertNotIn("firstName", _query_block(queries[1], block))
			self.assertNotIn("lastName", _query_block(queries[1], block))
			self.assertIn("provinceCode", _query_block(queries[1], block))
		# The customer block keeps its names, and the rest of the query is identical.
		self.assertIn("firstName", _query_block(queries[1], "customer"))
		self.assertEqual(len(queries[0]) - len(queries[1]), 2 * len("      firstName\n      lastName\n"))

	def test_order_query_does_not_retry_on_unrelated_errors(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		calls = []

		def fake_execute(_client, query, variables=None, *args, **kwargs):
			calls.append(query)
			frappe.throw("Shopify GraphQL request returned errors: Internal error.")

		with patch(EXECUTE_TARGET, autospec=True, side_effect=fake_execute):
			with self.assertRaises(frappe.ValidationError):
				orders.import_order(self.account.name, order_gid)

		self.assertEqual(len(calls), 1)

	def test_refund_evidence_is_persisted_without_interpretation(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		payload = make_order_payload(order_gid)

		with patch(EXECUTE_TARGET, return_value={"order": payload}):
			result = orders.import_order(self.account.name, order_gid)

		result.reload()
		refunds = frappe.parse_json(result.refunds)
		self.assertEqual(len(refunds), 1)
		restock_types = [node["restockType"] for node in refunds[0]["refundLineItems"]["nodes"]]
		self.assertEqual(restock_types, ["RESTOCK"])


class IntegrationTestShopifyOrderCancel(IntegrationTestCase):
	def setUp(self):
		self.account = make_shopify_account(f"Order Cancel {frappe.generate_hash(length=8)}")
		self.order_gid = _order_gid(frappe.generate_hash(length=8))

	def test_cancel_sends_only_approved_fixed_values_and_returns_job_id(self):
		response = {
			"orderCancel": {"jobResult": {"id": "gid://shopify/OrderCancelJobResult/1"}, "orderCancelUserErrors": []}
		}
		with patch(EXECUTE_TARGET, return_value=response) as execute:
			result = orders.cancel_order(self.account.name, self.order_gid, "CUSTOMER")

		query, variables = execute.call_args.args[:2]
		self.assertIn("orderCancel(", query)
		self.assertIn("orderCancelUserErrors", query)
		self.assertEqual(
			variables,
			{
				"orderId": self.order_gid,
				"reason": "CUSTOMER",
				"restock": False,
				"notifyCustomer": False,
			},
		)
		self.assertNotIn("refundMethod", query)
		self.assertEqual(result, {"job_id": "gid://shopify/OrderCancelJobResult/1"})

	def test_cancel_rejects_user_errors_and_a_missing_job(self):
		for response in (
			{"orderCancel": {"jobResult": {"id": "gid://shopify/OrderCancelJobResult/1"}, "orderCancelUserErrors": [{"message": "denied"}]}},
			{"orderCancel": {"jobResult": None, "orderCancelUserErrors": []}},
		):
			with self.subTest(response=response), patch(EXECUTE_TARGET, return_value=response):
				with self.assertRaises(frappe.ValidationError):
					orders.cancel_order(self.account.name, self.order_gid, "CUSTOMER")

	def test_cancel_job_poll_uses_node_fragment_and_returns_terminal_state(self):
		response = {
			"node": {
				"id": "gid://shopify/OrderCancelJobResult/1",
				"done": True,
				"status": "FAILED",
				"errors": [{"field": ["orderId"], "message": "Cannot cancel", "code": "NOT_CANCELLABLE"}],
			}
		}
		with patch(EXECUTE_TARGET, return_value=response) as execute:
			result = orders.poll_order_cancel_job(self.account.name, "gid://shopify/OrderCancelJobResult/1")

		query, variables = execute.call_args.args[:2]
		self.assertIn("node(id: $id)", query)
		self.assertIn("... on OrderCancelJobResult", query)
		self.assertIn("errors { field message code }", query)
		self.assertEqual(variables, {"id": "gid://shopify/OrderCancelJobResult/1"})
		self.assertEqual(result["status"], "FAILED")

	def test_cancel_job_poll_is_bounded_when_job_stays_started(self):
		with (
			patch(EXECUTE_TARGET, return_value={"node": {"done": False, "status": "STARTED"}}) as execute,
			patch("marketplace_integrations.integrations.shopify.orders.time.sleep"),
		):
			result = orders.poll_order_cancel_job(self.account.name, "gid://shopify/OrderCancelJobResult/1")

		self.assertIsNone(result)
		self.assertEqual(execute.call_count, orders.ORDER_CANCEL_JOB_POLL_ATTEMPTS)


class IntegrationTestShopifyRefundRecord(IntegrationTestCase):
	"""``record_refund`` (#572, #573): record only, no money, idempotent on the Payment Entry name."""

	def setUp(self):
		self.account = make_shopify_account(f"Refund Record {frappe.generate_hash(length=8)}")
		self.order_gid = _order_gid(frappe.generate_hash(length=8))

	def test_it_sends_no_transactions_no_notification_and_the_key_as_a_string_literal(self):
		response = {"refundCreate": {"refund": {"id": "gid://shopify/Refund/9"}, "userErrors": []}}
		with patch(EXECUTE_TARGET, return_value=response) as execute:
			result = orders.record_refund(self.account.name, self.order_gid, 'ACC-PAY-"1"', "a note")

		query, variables = execute.call_args.args[:2]
		self.assertIn('refundCreate(input: $input) @idempotent(key: "ACC-PAY-\\"1\\"")', query)
		self.assertIn("refund { id }", query)
		self.assertIn("userErrors { field message }", query)
		self.assertEqual(
			variables,
			{"input": {"orderId": self.order_gid, "note": "a note", "notify": False, "transactions": []}},
		)
		self.assertEqual(result, {"refund_id": "gid://shopify/Refund/9"})

	def test_it_rejects_user_errors_and_a_missing_refund(self):
		for response in (
			{"refundCreate": {"refund": None, "userErrors": [{"message": "denied"}]}},
			{"refundCreate": {"refund": None, "userErrors": []}},
			{"refundCreate": None},
		):
			with self.subTest(response=response), patch(EXECUTE_TARGET, return_value=response):
				with self.assertRaises(frappe.ValidationError):
					orders.record_refund(self.account.name, self.order_gid, "ACC-PAY-1", "a note")


class IntegrationTestImportOrderStaleGuard(IntegrationTestCase):
	def setUp(self):
		self.account = make_shopify_account(f"Order Stale {frappe.generate_hash(length=8)}")

	def test_older_updated_at_does_not_overwrite_a_newer_stored_record(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		newer_payload = make_order_payload(
			order_gid, updated_at="2026-09-27T12:00:00Z", displayFinancialStatus="PAID"
		)
		older_payload = make_order_payload(
			order_gid, updated_at="2026-09-27T09:00:00Z", displayFinancialStatus="PENDING"
		)

		with patch(EXECUTE_TARGET, return_value={"order": newer_payload}):
			orders.import_order(self.account.name, order_gid)
		with patch(EXECUTE_TARGET, return_value={"order": older_payload}):
			stale_result = orders.import_order(self.account.name, order_gid)

		stale_result.reload()
		self.assertEqual(stale_result.external_financial_status, "PAID")

	def test_equal_or_newer_updated_at_still_applies(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		first_payload = make_order_payload(
			order_gid, updated_at="2026-09-27T12:00:00Z", displayFinancialStatus="PENDING"
		)
		retried_payload = make_order_payload(
			order_gid, updated_at="2026-09-27T12:00:00Z", displayFinancialStatus="PAID"
		)

		with patch(EXECUTE_TARGET, return_value={"order": first_payload}):
			orders.import_order(self.account.name, order_gid)
		with patch(EXECUTE_TARGET, return_value={"order": retried_payload}):
			result = orders.import_order(self.account.name, order_gid)

		result.reload()
		self.assertEqual(result.external_financial_status, "PAID")


class IntegrationTestImportOrderNullOrder(IntegrationTestCase):
	"""#109 decision 5's third webhook edge case: order(id:) returns null for
	an order older than the 60-day read_orders window, or genuinely deleted.
	import_order() itself must return None and must not create any
	Marketplace Order - the caller (integrations/shopify/webhooks.py's
	_handle_topic()) is what turns this into a Processed-with-note outcome;
	see test_webhooks.py for that layer."""

	def setUp(self):
		self.account = make_shopify_account(f"Order Null {frappe.generate_hash(length=8)}")

	def test_null_order_returns_none_and_creates_nothing(self):
		order_gid = _order_gid(frappe.generate_hash(length=8))
		before = frappe.db.count("Marketplace Order")

		with patch(EXECUTE_TARGET, return_value={"order": None}):
			result = orders.import_order(self.account.name, order_gid)

		self.assertIsNone(result)
		self.assertEqual(frappe.db.count("Marketplace Order"), before)


class IntegrationTestImportOrdersUpdatedBetween(IntegrationTestCase):
	"""Review finding #2/#9: the shared "list then import" helper used by both
	run_order_import() and reconcile_all_accounts_orders()."""

	def setUp(self):
		self.account = make_shopify_account(f"Order Range {frappe.generate_hash(length=8)}")
		self._fixtures = []

	def tearDown(self):
		# _log_order_import_failure()'s frappe.db.commit() (review finding
		# #2a) is reachable from several tests in this class - per
		# docs/frappe-conventions.md's commit/test transaction gotcha, that
		# permanently persists this test's rows past IntegrationTestCase's
		# class-scoped rollback (same gotcha as
		# IntegrationTestRunCatalogSweep's tearDown in test_products.py).
		# Explicitly clean up here rather than relying on that rollback,
		# which a commit() already defeats for whatever was in the
		# transaction at that point.
		#
		# Marketplace Order rows (e.g. test_one_bad_order_does_not_stop_the_
		# rest's successfully-imported "good" order) must be deleted BEFORE
		# the account, not left dangling: deleting a doc named by a
		# `.#####`-style naming series reverts that series' counter when
		# it was the latest-issued name (frappe.model.naming), so the very
		# next test's make_shopify_account() call in this same class can be
		# handed back that exact same Account/Connection name. A leftover
		# order still carrying the old (reused) name then reads as if it
		# belongs to the new account, corrupting the next test's counts.
		# delete_doc (not frappe.db.delete) so child rows go too - this teardown commits.
		for order_name in frappe.get_all(
			"Marketplace Order", filters={"marketplace_account": self.account.name}, pluck="name"
		):
			frappe.delete_doc("Marketplace Order", order_name, ignore_permissions=True, force=True)
		# Linked Sales Orders (#178 tests) go after the orders that point at them and
		# before the commit below.
		for fixture in self._fixtures:
			fixture.cleanup()
		frappe.db.delete(
			"Marketplace Sync Log",
			filters={
				"sync_type": "Order Import",
				"status": "Error",
				"marketplace_account": self.account.name,
			},
		)
		frappe.delete_doc("Marketplace Account", self.account.name, ignore_permissions=True, force=True)
		frappe.delete_doc("Shopify Connection", self.account.connection, ignore_permissions=True, force=True)
		# The commit() above (if a test reached it) already made this test's
		# account/connection/log rows permanent - these deletes must be
		# committed too, in the SAME way, or they'd only land in a fresh
		# post-commit transaction that the class-level rollback then undoes
		# right back to "still present", silently defeating this cleanup.
		frappe.db.commit()

	def test_one_bad_order_does_not_stop_the_rest(self):
		good_gid = _order_gid(frappe.generate_hash(length=8))
		bad_gid = _order_gid(frappe.generate_hash(length=8))
		nodes = {
			"orders": {
				"pageInfo": {"hasNextPage": False},
				"nodes": [
					{"id": bad_gid, "updatedAt": "2026-09-27T10:00:00Z"},
					{"id": good_gid, "updatedAt": "2026-09-27T10:01:00Z"},
				],
			}
		}

		def fake_execute(query, variables=None):
			if "ShopifyOrderIds" in query:
				return nodes
			if variables.get("id") == bad_gid:
				frappe.throw("boom")
			return {"order": make_order_payload(good_gid)}

		with patch(EXECUTE_TARGET, side_effect=fake_execute):
			client = orders.ShopifyClient(self.account.connection)
			imported, errors = orders.import_orders_updated_between(
				self.account, client, "2026-09-01T00:00:00Z"
			)

		self.assertEqual(len(errors), 1)
		self.assertEqual(errors[0]["order_gid"], bad_gid)
		self.assertEqual(len(imported), 1)

	def test_per_order_failure_writes_a_marketplace_sync_log_row(self):
		# #139 section 4: a failed order import must ALSO write a Marketplace
		# Sync Log row (sync_type="Order Import", status="Error"), in addition
		# to the aggregated frappe.log_error() call its callers already make.
		bad_gid = _order_gid(frappe.generate_hash(length=8))
		nodes = {
			"orders": {
				"pageInfo": {"hasNextPage": False},
				"nodes": [{"id": bad_gid, "updatedAt": "2026-09-27T10:00:00Z"}],
			}
		}

		def fake_execute(query, variables=None):
			if "ShopifyOrderIds" in query:
				return nodes
			frappe.throw("boom")

		with patch(EXECUTE_TARGET, side_effect=fake_execute):
			client = orders.ShopifyClient(self.account.connection)
			orders.import_orders_updated_between(self.account, client, "2026-09-01T00:00:00Z")

		# Scoped by bad_gid (unique per test invocation) rather than just
		# sync_type/status: IntegrationTestCase rolls back at the class level
		# here, not per test method (see IntegrationTestRunCatalogSweep's
		# tearDown comment in test_products.py for the same gotcha), so a
		# loose sync_type/status-only filter would also match rows other test
		# methods in this class write.
		logs = frappe.get_all(
			"Marketplace Sync Log",
			filters={
				"sync_type": "Order Import",
				"status": "Error",
				"request_data": ["like", f"%{bad_gid}%"],
			},
			fields=["name", "trigger_source", "marketplace_order", "traceback"],
		)
		self.assertEqual(len(logs), 1)
		self.assertFalse(logs[0].marketplace_order)
		self.assertEqual(logs[0].trigger_source, "Manual")
		self.assertIn("boom", logs[0].traceback)

	def test_per_order_failure_uses_the_passed_in_trigger_source(self):
		bad_gid = _order_gid(frappe.generate_hash(length=8))
		nodes = {
			"orders": {
				"pageInfo": {"hasNextPage": False},
				"nodes": [{"id": bad_gid, "updatedAt": "2026-09-27T10:00:00Z"}],
			}
		}

		def fake_execute(query, variables=None):
			if "ShopifyOrderIds" in query:
				return nodes
			frappe.throw("boom")

		with patch(EXECUTE_TARGET, side_effect=fake_execute):
			client = orders.ShopifyClient(self.account.connection)
			orders.import_orders_updated_between(
				self.account, client, "2026-09-01T00:00:00Z", trigger_source="Scheduled Reconciliation"
			)

		# Scoped by bad_gid for the same class-level-rollback reason as
		# test_per_order_failure_writes_a_marketplace_sync_log_row above.
		logs = frappe.get_all(
			"Marketplace Sync Log",
			filters={
				"sync_type": "Order Import",
				"status": "Error",
				"request_data": ["like", f"%{bad_gid}%"],
			},
			fields=["trigger_source"],
		)
		self.assertEqual(len(logs), 1)
		self.assertEqual(logs[0].trigger_source, "Scheduled Reconciliation")

	# #178 part 3: only the SCHEDULED sweep (bump_linked_changes=True) bumps the sync
	# debounce, and only when a LINKED order's evidence changed.  A manual range
	# import never bumps.

	def _import_range(
		self,
		gid,
		payload_overrides=None,
		trigger_source="Scheduled Reconciliation",
		bump_linked_changes=True,
		extra_nodes=None,
		bump_unlinked=False,
	):
		nodes = {
			"orders": {
				"pageInfo": {"hasNextPage": False},
				"nodes": [{"id": gid, "updatedAt": "2026-09-27T10:01:00Z"}, *(extra_nodes or [])],
			}
		}

		def fake_execute(query, variables=None):
			if "ShopifyOrderIds" in query:
				return nodes
			order_gid = (variables or {}).get("id") or gid
			return {"order": make_order_payload(order_gid, **(payload_overrides or {}))}

		with patch(EXECUTE_TARGET, side_effect=fake_execute):
			client = orders.ShopifyClient(self.account.connection)
			return orders.import_orders_updated_between(
				self.account,
				client,
				"2026-09-01T00:00:00Z",
				trigger_source=trigger_source,
				bump_linked_changes=bump_linked_changes,
				bump_unlinked=bump_unlinked,
			)

	def _linked_order(self, gid):
		self._import_range(gid)
		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		fixture = LinkedSalesOrderFixture()
		self._fixtures.append(fixture)
		fixture.link(name)
		# The import that created the row scheduled its first sync; these tests start from a
		# linked order with nothing pending.
		self._clear_debounce(name)
		return name

	def _clear_debounce(self, name):
		frappe.db.set_value(
			"Marketplace Order",
			name,
			{"sync_debounce_until": None, "pending_sync_trigger_source": None},
			update_modified=False,
		)

	def _debounce(self, name):
		return frappe.db.get_value(
			"Marketplace Order", name, ["sync_debounce_until", "pending_sync_trigger_source"], as_dict=True
		)

	def test_scheduled_import_of_a_changed_linked_order_bumps_and_a_replay_does_not(self):
		gid = _order_gid(frappe.generate_hash(length=8))
		name = self._linked_order(gid)

		self._import_range(gid, {"cancelledAt": "2026-09-27T10:02:00Z"})

		state = self._debounce(name)
		self.assertIsNotNone(state.sync_debounce_until)
		self.assertEqual(state.pending_sync_trigger_source, "Scheduled Reconciliation")

		frappe.db.set_value("Marketplace Order", name, "sync_debounce_until", None)
		self._import_range(gid, {"cancelledAt": "2026-09-27T10:02:00Z"})
		self.assertIsNone(self._debounce(name).sync_debounce_until)

	def test_manual_import_of_a_changed_linked_order_does_not_bump(self):
		gid = _order_gid(frappe.generate_hash(length=8))
		name = self._linked_order(gid)

		# What run_order_import() does: "Manual" trigger, bump_linked_changes left at its default.
		self._import_range(
			gid,
			{"cancelledAt": "2026-09-27T10:02:00Z"},
			trigger_source="Manual",
			bump_linked_changes=False,
		)

		self.assertIsNone(self._debounce(name).sync_debounce_until)

	def test_manual_import_schedules_the_first_sync_of_a_new_order_and_a_cancelled_one(self):
		new_gid = _order_gid(frappe.generate_hash(length=8))
		cancelled_gid = _order_gid(frappe.generate_hash(length=8))

		self._import_range(
			new_gid, trigger_source="Manual", bump_linked_changes=False, bump_unlinked=True
		)
		self._import_range(
			cancelled_gid,
			{"cancelledAt": "2026-09-27T10:02:00Z"},
			trigger_source="Manual",
			bump_linked_changes=False,
			bump_unlinked=True,
		)

		for gid in (new_gid, cancelled_gid):
			name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
			state = self._debounce(name)
			self.assertIsNotNone(state.sync_debounce_until)
			self.assertEqual(state.pending_sync_trigger_source, "Manual")

	def test_every_inserted_order_is_scheduled_even_a_cancelled_one_without_the_catch_up_flag(self):
		# The nightly reconciliation (bump_unlinked False) inserted old cancelled orders as Syncing
		# and nothing ever scheduled them (47 stuck orders, 2026-11-05).
		gid = _order_gid(frappe.generate_hash(length=8))

		self._import_range(gid, {"cancelledAt": "2026-09-27T10:02:00Z"})

		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		self.assertEqual(frappe.db.get_value("Marketplace Order", name, "erpnext_sync_status"), "Syncing")
		state = self._debounce(name)
		self.assertIsNotNone(state.sync_debounce_until)
		self.assertEqual(state.pending_sync_trigger_source, "Scheduled Reconciliation")

	def test_a_repull_of_an_unchanged_cancelled_order_is_not_bumped_again(self):
		gid = _order_gid(frappe.generate_hash(length=8))
		overrides = {"cancelledAt": "2026-09-27T10:02:00Z"}
		self._import_range(gid, overrides)
		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		# What the sync does: it consumes the window and settles the order.
		self._clear_debounce(name)
		frappe.db.set_value("Marketplace Order", name, "erpnext_sync_status", "Cancelled")

		self._import_range(gid, overrides)

		self.assertIsNone(self._debounce(name).sync_debounce_until)

	def test_a_repull_reschedules_an_existing_order_left_syncing_without_a_window(self):
		gid = _order_gid(frappe.generate_hash(length=8))
		overrides = {"cancelledAt": "2026-09-27T10:02:00Z"}
		self._import_range(gid, overrides)
		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		self._clear_debounce(name)

		self._import_range(gid, overrides)

		self.assertIsNotNone(self._debounce(name).sync_debounce_until)

	def test_an_inserted_cancelled_order_ends_cancelled_after_the_sweep_ran(self):
		gid = _order_gid(frappe.generate_hash(length=8))
		# An unpaid cancellation ends Cancelled; the default payload is PARTIALLY_REFUNDED (a paid one).
		self._import_range(gid, {"cancelledAt": "2026-09-27T10:02:00Z", "displayFinancialStatus": "VOIDED"})
		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		# Make the window due, then run what the minute sweep's job does.
		due = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-1)
		frappe.db.set_value("Marketplace Order", name, "sync_debounce_until", due, update_modified=False)
		due = frappe.db.get_value("Marketplace Order", name, "sync_debounce_until")

		from marketplace_integrations.services.sales_order_sync_debounce import _run_debounced_sync

		_run_debounced_sync(name, due)

		values = frappe.db.get_value(
			"Marketplace Order", name, ["erpnext_sync_status", "sync_debounce_until"], as_dict=True
		)
		self.assertEqual(values.erpnext_sync_status, "Cancelled")
		self.assertIsNone(values.sync_debounce_until)
		self.assertTrue(
			frappe.db.exists(
				"Marketplace Sync Log", {"marketplace_order": name, "sync_type": "Sales Order Sync"}
			)
		)

	def test_unchanged_linked_order_does_not_bump(self):
		gid = _order_gid(frappe.generate_hash(length=8))
		name = self._linked_order(gid)

		self._import_range(gid)

		self.assertIsNone(self._debounce(name).sync_debounce_until)

	def test_unlinked_order_does_not_bump(self):
		# The import that created the row scheduled its first sync, and the sync settled it as
		# Sync Error or Needs Action; a later change to the unlinked, settled order must not re-bump.
		for settled in ("Sync Error", "Needs Action"):
			gid = _order_gid(frappe.generate_hash(length=8))
			self._import_range(gid)
			name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
			self._clear_debounce(name)
			frappe.db.set_value("Marketplace Order", name, "erpnext_sync_status", settled)

			self._import_range(gid, {"cancelledAt": "2026-09-27T10:02:00Z"})

			self.assertIsNone(self._debounce(name).sync_debounce_until, settled)

	def test_fingerprint_or_bump_failure_for_one_order_does_not_stop_the_others(self):
		bad_gid = _order_gid(frappe.generate_hash(length=8))
		good_gid = _order_gid(frappe.generate_hash(length=8))
		bad_name = self._linked_order(bad_gid)
		good_name = self._linked_order(good_gid)
		overrides = {"cancelledAt": "2026-09-27T10:02:00Z"}

		real_fingerprint = orders.linked_order_fingerprint

		def flaky_fingerprint(account_name, order_gid):
			if order_gid == bad_gid:
				raise frappe.ValidationError("boom: fingerprint read failed")
			return real_fingerprint(account_name, order_gid)

		with patch.object(orders, "linked_order_fingerprint", side_effect=flaky_fingerprint):
			imported, errors = self._import_range(
				bad_gid, overrides, extra_nodes=[{"id": good_gid, "updatedAt": "2026-09-27T10:01:30Z"}]
			)

		self.assertEqual([error["order_gid"] for error in errors], [bad_gid])
		self.assertEqual(len(imported), 1)
		self.assertIsNone(self._debounce(bad_name).sync_debounce_until)
		self.assertIsNotNone(self._debounce(good_name).sync_debounce_until)

	def test_run_order_import_does_not_ask_for_bumping(self):
		with patch.object(orders, "import_orders_updated_between", return_value=([], [])) as mocked:
			orders.run_order_import(
				f"job-{frappe.generate_hash(length=6)}", "Administrator", self.account.name, "s", "e"
			)

		self.assertFalse(mocked.call_args.kwargs.get("bump_linked_changes", False))


class IntegrationTestReconcileAllAccountsOrders(IntegrationTestCase):
	"""Review finding #3: reconcile_all_accounts_orders() must isolate one
	account's failure (an unresolvable/throwing connection) from every other
	account's run in the same scheduled sweep - account B's orders must still
	be imported and its watermark still advance despite account A's failure."""

	def setUp(self):
		self.account_a = make_shopify_account(f"Reconcile Fails {frappe.generate_hash(length=8)}")
		self.account_b = make_shopify_account(f"Reconcile Succeeds {frappe.generate_hash(length=8)}")

	def tearDown(self):
		# reconcile_all_accounts_orders()'s per-account frappe.db.commit()
		# on success (self.account_b's branch) permanently persists this
		# test's rows past IntegrationTestCase's class-scoped rollback -
		# same gotcha as IntegrationTestImportOrdersUpdatedBetween's
		# tearDown above. Orders must go before their account (naming-series
		# revert-on-delete gotcha, see that tearDown's comment).
		for account_name in (self.account_a.name, self.account_b.name):
			frappe.db.delete("Marketplace Order", filters={"marketplace_account": account_name})
			frappe.db.delete("Marketplace Sync Log", filters={"marketplace_account": account_name})
		frappe.delete_doc("Marketplace Account", self.account_a.name, ignore_permissions=True, force=True)
		frappe.delete_doc("Marketplace Account", self.account_b.name, ignore_permissions=True, force=True)
		frappe.delete_doc(
			"Shopify Connection", self.account_a.connection, ignore_permissions=True, force=True
		)
		frappe.delete_doc(
			"Shopify Connection", self.account_b.connection, ignore_permissions=True, force=True
		)
		frappe.db.commit()

	def test_one_accounts_failure_does_not_stop_another_accounts_import_or_watermark(self):
		order_gid_b = _order_gid(frappe.generate_hash(length=8))
		payload_b = make_order_payload(order_gid_b)

		def fake_execute(client_self, query, variables=None):
			if client_self.connection_name == self.account_a.connection:
				raise frappe.ValidationError("boom: account A connection unreachable")
			if client_self.connection_name == self.account_b.connection:
				if "ShopifyOrderIds" in query:
					return {
						"orders": {
							"pageInfo": {"hasNextPage": False},
							"nodes": [{"id": order_gid_b, "updatedAt": "2026-09-27T10:01:00Z"}],
						}
					}
				return {"order": payload_b}
			return {"orders": {"pageInfo": {"hasNextPage": False}, "nodes": []}}

		with patch(EXECUTE_TARGET, autospec=True, side_effect=fake_execute):
			orders.reconcile_all_accounts_orders()

		self.account_a.reload()
		self.account_b.reload()

		self.assertFalse(self.account_a.shopify_orders_reconciled_through)
		self.assertTrue(self.account_b.shopify_orders_reconciled_through)

		imported = frappe.get_all(
			"Marketplace Order",
			filters={"marketplace_account": self.account_b.name, "external_order_id": order_gid_b},
		)
		self.assertEqual(len(imported), 1)
		self.assertEqual(
			frappe.db.count("Marketplace Order", {"marketplace_account": self.account_a.name}), 0
		)

	def test_scheduled_sweep_is_the_only_caller_that_asks_for_bumping(self):
		with patch.object(orders, "import_orders_updated_between", return_value=([], [])) as mocked:
			orders.reconcile_all_accounts_orders()

		self.assertTrue(mocked.call_args_list)
		for call in mocked.call_args_list:
			self.assertIs(call.kwargs.get("bump_linked_changes"), True)
			self.assertIs(call.kwargs.get("bump_unlinked"), False)

	# Nightly catch-up (#354): catch_up_unlinked=True schedules the first sync of every
	# unlinked, non-terminal order of the account and re-checks cancelled-but-paid ones.

	def _order(self, account, **values):
		from marketplace_integrations.integrations.shopify.order_mapper import normalize_order
		from marketplace_integrations.services.marketplace_orders import upsert_marketplace_order

		gid = _order_gid(frappe.generate_hash(length=8))
		order = upsert_marketplace_order(account.name, normalize_order(make_order_payload(gid)))
		if values:
			frappe.db.set_value("Marketplace Order", order.name, values, update_modified=False)
		return order.name

	def _debounce(self, name):
		return frappe.db.get_value(
			"Marketplace Order", name, ["sync_debounce_until", "pending_sync_trigger_source"], as_dict=True
		)

	def _catch_up(self, side_effect=None):
		with patch.object(
			orders, "import_orders_updated_between", side_effect=side_effect or (lambda *a, **k: ([], []))
		):
			orders.reconcile_all_accounts_orders(catch_up_unlinked=True)

	def _summaries(self, account):
		return frappe.get_all(
			"Marketplace Sync Log",
			filters={"marketplace_account": account.name, "trigger_source": "Scheduled Reconciliation"},
			fields=["status", "response_data", "traceback"],
		)

	def test_catch_up_schedules_unlinked_and_rechecks_cancelled_but_paid_orders(self):
		unlinked = self._order(self.account_b)
		paid_cancel = self._order(
			self.account_b, cancelled_at="2026-09-27 10:00:00", erpnext_sync_status="Needs Action"
		)
		cancelled_not_paid = self._order(self.account_b, cancelled_at="2026-09-27 10:00:00")
		terminal = self._order(self.account_b, erpnext_sync_status="Cancelled")
		linked = self._order(self.account_b)
		fixture = LinkedSalesOrderFixture()
		self.addCleanup(fixture.cleanup)
		fixture.link(linked)

		self._catch_up()

		for name in (unlinked, paid_cancel):
			state = self._debounce(name)
			self.assertIsNotNone(state.sync_debounce_until, name)
			self.assertEqual(state.pending_sync_trigger_source, "Scheduled Reconciliation")
		for name in (cancelled_not_paid, terminal, linked):
			self.assertIsNone(self._debounce(name).sync_debounce_until, name)
		summaries = self._summaries(self.account_b)
		self.assertEqual(len(summaries), 1)
		self.assertEqual(summaries[0].status, "Success")
		self.assertEqual(
			frappe.parse_json(summaries[0].response_data),
			{"imported": 0, "first_syncs_scheduled": 2, "failures": 0},
		)

	def test_catch_up_run_twice_does_not_push_the_pending_window_forward(self):
		name = self._order(self.account_b)

		self._catch_up()
		first = self._debounce(name).sync_debounce_until
		self._catch_up()

		self.assertEqual(self._debounce(name).sync_debounce_until, first)

	def test_catch_up_failure_of_one_account_is_logged_and_does_not_stop_the_others(self):
		name = self._order(self.account_b)

		def flaky(account, *args, **kwargs):
			if account.name == self.account_a.name:
				raise frappe.ValidationError("boom: account A unreachable")
			return [], []

		self._catch_up(side_effect=flaky)

		self.assertIsNotNone(self._debounce(name).sync_debounce_until)
		(failed,) = self._summaries(self.account_a)
		self.assertEqual(failed.status, "Error")
		self.assertIn("boom: account A unreachable", failed.traceback)
		self.assertEqual(self._summaries(self.account_b)[0].status, "Success")

	def test_the_daily_sweep_without_catch_up_does_not_schedule_unlinked_orders(self):
		name = self._order(self.account_b)

		with patch.object(orders, "import_orders_updated_between", return_value=([], [])):
			orders.reconcile_all_accounts_orders()

		self.assertIsNone(self._debounce(name).sync_debounce_until)
		self.assertEqual(self._summaries(self.account_b), [])

	def test_catch_up_counts_a_new_cancelled_order_once_as_a_first_sync_scheduled(self):
		# The import inserts a cancelled order as Syncing and schedules its first sync itself; the
		# catch-up's own schedule_first_syncs() queries skip cancelled orders, so it is counted once.
		gid = _order_gid(frappe.generate_hash(length=8))
		payload = make_order_payload(gid, cancelledAt="2026-09-27T10:02:00Z", displayFinancialStatus="VOIDED")

		def fake_execute(client_self, query, variables=None):
			if client_self.connection_name != self.account_b.connection:
				return {"orders": {"pageInfo": {"hasNextPage": False}, "nodes": []}}
			if "ShopifyOrderIds" in query:
				return {
					"orders": {
						"pageInfo": {"hasNextPage": False},
						"nodes": [{"id": gid, "updatedAt": "2026-09-27T10:01:00Z"}],
					}
				}
			return {"order": payload}

		with patch(EXECUTE_TARGET, autospec=True, side_effect=fake_execute):
			orders.reconcile_all_accounts_orders(catch_up_unlinked=True)

		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		self.assertEqual(frappe.db.get_value("Marketplace Order", name, "erpnext_sync_status"), "Syncing")
		self.assertIsNotNone(self._debounce(name).sync_debounce_until)
		summaries = self._summaries(self.account_b)
		self.assertEqual(len(summaries), 1)
		self.assertEqual(summaries[0].status, "Success")
		self.assertEqual(
			frappe.parse_json(summaries[0].response_data),
			{"imported": 1, "first_syncs_scheduled": 1, "failures": 0},
		)

	def test_catch_up_counts_a_new_uncancelled_order_once_not_twice(self):
		# The import bumps the new uncancelled order; the catch-up queries match it again, but
		# exclude what the import already scheduled, so it is counted exactly once.
		gid = _order_gid(frappe.generate_hash(length=8))
		payload = make_order_payload(gid)

		def fake_execute(client_self, query, variables=None):
			if client_self.connection_name != self.account_b.connection:
				return {"orders": {"pageInfo": {"hasNextPage": False}, "nodes": []}}
			if "ShopifyOrderIds" in query:
				return {
					"orders": {
						"pageInfo": {"hasNextPage": False},
						"nodes": [{"id": gid, "updatedAt": "2026-09-27T10:01:00Z"}],
					}
				}
			return {"order": payload}

		with patch(EXECUTE_TARGET, autospec=True, side_effect=fake_execute):
			orders.reconcile_all_accounts_orders(catch_up_unlinked=True)

		name = frappe.db.get_value("Marketplace Order", {"external_order_id": gid}, "name")
		self.assertIsNotNone(self._debounce(name).sync_debounce_until)
		(summary,) = self._summaries(self.account_b)
		self.assertEqual(
			frappe.parse_json(summary.response_data),
			{"imported": 1, "first_syncs_scheduled": 1, "failures": 0},
		)


class IntegrationTestQueueOrderImportDateRange(IntegrationTestCase):
	"""The 60-day limit is measured between the two instants (`(end - start).days
	> 60`), so the dialog's start T00:00:00Z / end T23:59:59Z allows up to 61
	inclusive calendar days. frappe.enqueue and the status cache are patched, so
	nothing is queued."""

	def setUp(self):
		self.account = make_shopify_account(f"Import Range {frappe.generate_hash(length=8)}")
		self.addCleanup(frappe.delete_doc, "Shopify Connection", self.account.connection, force=True)
		self.addCleanup(frappe.delete_doc, "Marketplace Account", self.account.name, force=True)

	def queue(self, start, end, account=None, queued=True):
		with (
			patch.object(orders.frappe, "enqueue", return_value=object() if queued else None) as enqueue,
			patch.object(orders, "_set_import_status"),
		):
			result = orders.queue_order_import(account or self.account.name, start, end)
		return result, enqueue

	def test_exactly_sixty_days_is_accepted(self):
		result, enqueue = self.queue("2026-01-01T00:00:00Z", "2026-03-02T00:00:00Z")

		self.assertEqual(result["status"], "queued")
		enqueue.assert_called_once()

	def test_sixty_one_days_is_rejected(self):
		with self.assertRaisesRegex(frappe.ValidationError, "limited to 60 days"):
			self.queue("2026-01-01T00:00:00Z", "2026-03-03T00:00:00Z")

	def test_sixty_days_and_a_fraction_is_accepted_because_the_limit_floors_whole_days(self):
		result, _enqueue = self.queue("2026-01-01T00:00:00Z", "2026-03-02T23:59:59Z")

		self.assertEqual(result["status"], "queued")

	def test_dialog_range_allows_sixty_one_inclusive_calendar_days_but_not_sixty_two(self):
		# 2026-01-01 .. 2026-03-02 is 61 calendar days inclusive.
		result, _enqueue = self.queue("2026-01-01T00:00:00Z", "2026-03-02T23:59:59Z")
		self.assertEqual(result["status"], "queued")

		with self.assertRaisesRegex(frappe.ValidationError, "limited to 60 days"):
			self.queue("2026-01-01T00:00:00Z", "2026-03-03T23:59:59Z")

	def test_start_after_end_or_missing_dates_are_rejected(self):
		for start, end in (
			("2026-02-02T00:00:00Z", "2026-02-01T00:00:00Z"),
			(None, "2026-02-01T00:00:00Z"),
			("2026-02-01T00:00:00Z", None),
			("", ""),
		):
			with self.subTest(start=start, end=end), self.assertRaisesRegex(
				frappe.ValidationError, "valid Shopify order import date range"
			):
				self.queue(start, end)

	def test_equal_start_and_end_is_accepted(self):
		result, _enqueue = self.queue("2026-02-01T10:00:00Z", "2026-02-01T10:00:00Z")

		self.assertEqual(result["status"], "queued")

	def test_offset_input_is_normalized_to_utc_z(self):
		_result, enqueue = self.queue("2026-02-01T02:00:00+02:00", "2026-02-02T05:30:00+02:00")

		self.assertEqual(enqueue.call_args.kwargs["start"], "2026-02-01T00:00:00Z")
		self.assertEqual(enqueue.call_args.kwargs["end"], "2026-02-02T03:30:00Z")

	def test_non_shopify_account_is_rejected(self):
		account = frappe.get_doc(
			{
				"doctype": "Marketplace Account",
				"account_name": f"Import Range Talabat {frappe.generate_hash(length=8)}",
				"platform": "Talabat",
				"external_account_id": f"import-range-{frappe.generate_hash(length=8)}",
				"connection_doctype": STAND_IN_CONNECTION_DOCTYPE,
				"connection": STAND_IN_CONNECTION,
			}
		).insert()
		self.addCleanup(frappe.delete_doc, "Marketplace Account", account.name, force=True)

		with self.assertRaisesRegex(frappe.ValidationError, "is not a Shopify account"):
			self.queue("2026-02-01T00:00:00Z", "2026-02-02T00:00:00Z", account=account.name)

	def test_a_second_import_for_the_same_account_is_rejected(self):
		with self.assertRaisesRegex(frappe.ValidationError, "already running"):
			self.queue("2026-02-01T00:00:00Z", "2026-02-02T00:00:00Z", queued=False)


class IntegrationTestOrderImportLockWaitRetry(IntegrationTestCase):
	"""#478: a lock wait timeout (1205) on one order is retried in the same run, a job timeout is never
	logged as that order's error, and the scheduled reconcile is registered only once a night. Nothing
	is written: import_order() is mocked."""

	ACCOUNT = SimpleNamespace(name="Lock Wait Retry Account")
	GID = "gid://shopify/Order/478"

	def _import(self, side_effect):
		with (
			patch.object(orders, "import_order", side_effect=side_effect) as mocked,
			patch.object(orders.time, "sleep") as sleep,
		):
			result = orders._import_order_isolated(self.ACCOUNT, self.GID)
		return result, mocked, sleep

	def test_lock_wait_then_success_imports_without_a_manual_step(self):
		order = SimpleNamespace(
			name="MO-1",
			erpnext_sales_order=None,
			sync_debounce_until=None,
			erpnext_sync_status="Synced",
			flags=frappe._dict(),
		)
		result, mocked, sleep = self._import([frappe.QueryTimeoutError("1205"), order])
		self.assertEqual(result[1], None)
		self.assertIs(result[0], order)
		self.assertEqual(mocked.call_count, 2)
		sleep.assert_called_once()

	def test_retry_cap_is_respected_and_the_failure_is_returned(self):
		result, mocked, sleep = self._import(frappe.QueryTimeoutError("1205 lock wait"))
		self.assertIsNone(result[0])
		self.assertIn("1205 lock wait", result[1])
		self.assertEqual(mocked.call_count, SHOPIFY_ORDER_IMPORT_LOCK_WAIT_ATTEMPTS)
		self.assertEqual(sleep.call_count, SHOPIFY_ORDER_IMPORT_LOCK_WAIT_ATTEMPTS - 1)

	def test_other_errors_are_not_retried(self):
		result, mocked, _sleep = self._import(frappe.ValidationError("bad"))
		self.assertIsNone(result[0])
		self.assertEqual(mocked.call_count, 1)

	def test_job_timeout_propagates(self):
		for exc in (JobTimeoutException("timed out"), BaseTimeoutException("timed out")):
			with (
				patch.object(orders, "import_order", side_effect=exc) as mocked,
				patch.object(orders.time, "sleep") as sleep,
				self.assertRaises(BaseTimeoutException),
			):
				orders._import_order_isolated(self.ACCOUNT, self.GID)
			# A job timeout is never retried.
			self.assertEqual(mocked.call_count, 1)
			sleep.assert_not_called()

	def test_nightly_reconcile_cron_is_still_registered(self):
		cron = frappe.get_hooks("scheduler_events").get("cron", {})
		self.assertIn(
			"marketplace_integrations.services.marketplace_order_reconciliation.enqueue_nightly_order_reconciliation",
			cron.get("13 3 * * *", []),
		)

	def test_nightly_jobs_are_off_midnight_odd_minutes_and_lifecycle_runs_last(self):
		from marketplace_integrations.integrations.noon.constants import NOON_ORDER_POLL_CRON

		events = frappe.get_hooks("scheduler_events")
		daily = events.get("daily", [])
		expected = {
			"7 2 * * *": "marketplace_integrations.integrations.shopify.inventory_sync.reconcile_all_accounts",
			"23 2 * * *": "marketplace_integrations.integrations.noon.returns.scan_awbs_all_accounts",
			"41 2 * * *": "marketplace_integrations.marketplace_integrations.doctype.marketplace_sync_log.marketplace_sync_log.clear_old_logs",
			"13 3 * * *": "marketplace_integrations.services.carrier_shipments.reconcile_open_notes",
			"43 4 * * *": "marketplace_integrations.services.order_lifecycle_reconciliation.enqueue_nightly",
		}
		poll_minutes = {int(m) for m in NOON_ORDER_POLL_CRON.split()[0].split(",")}
		minute_of_day = {}
		for cron, path in expected.items():
			self.assertIn(path, events["cron"][cron])
			self.assertTrue(callable(frappe.get_attr(path)))
			minute, hour = (int(part) for part in cron.split()[:2])
			minute_of_day[path] = hour * 60 + minute
			# Odd, not a multiple of 5 (Frappe/ERPNext tick on :05/:10/:15/:30), not a Noon poll minute.
			self.assertEqual(minute % 2, 1, cron)
			self.assertNotEqual(minute % 5, 0, cron)
			self.assertNotIn(minute, poll_minutes, cron)
		# Shopify order reconciliation is part of the 03:13 coordinator, never a daily entry.
		for path in (
			*expected.values(),
			"marketplace_integrations.integrations.shopify.orders.reconcile_all_accounts_orders",
		):
			self.assertNotIn(path, daily)
		# No app cron starts at 00:00.
		for cron, paths in events["cron"].items():
			if any(path.startswith("marketplace_integrations.") for path in paths):
				self.assertNotEqual(cron.split()[:2], ["0", "0"], cron)
		# #501: the lifecycle check starts at least 60 minutes after every other nightly job.
		lifecycle = expected["43 4 * * *"]
		for path, minutes in minute_of_day.items():
			if path != lifecycle:
				self.assertGreaterEqual(minute_of_day[lifecycle], minutes + 60, path)

	def test_account_loop_does_not_swallow_a_job_timeout(self):
		account = SimpleNamespace(name="x", connection="y")
		with (
			patch.object(
				frappe,
				"get_all",
				return_value=[SimpleNamespace(name="x", shopify_orders_reconciled_through=None)],
			),
			patch.object(frappe, "get_doc", return_value=account),
			patch.object(orders, "clamp_listing_start", return_value=None),
			patch.object(orders, "_as_shopify_timestamp", return_value=""),
			patch.object(orders, "ShopifyClient"),
			patch.object(orders, "import_orders_updated_between", side_effect=JobTimeoutException("t")),
		):
			with self.assertRaises(BaseTimeoutException):
				orders.reconcile_all_accounts_orders()
