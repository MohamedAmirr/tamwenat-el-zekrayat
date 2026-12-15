# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

from decimal import Decimal

from frappe.tests import UnitTestCase

from marketplace_integrations.integrations.shopify.order_mapper import _decimal, normalize_order


class UnitTestShopifyOrderMapper(UnitTestCase):
	def order(self, **overrides):
		value = {
			"id": "gid://shopify/Order/100",
			"name": "#1001",
			"createdAt": "2026-09-27T10:00:00Z",
			"updatedAt": "2026-09-27T10:05:00Z",
			"displayFinancialStatus": "PAID",
			"displayFulfillmentStatus": "UNFULFILLED",
			"currencyCode": "EGP",
			"presentmentCurrencyCode": "EGP",
			"currentSubtotalPriceSet": {"shopMoney": {"amount": "100.00"}},
			"currentTotalDiscountsSet": {"shopMoney": {"amount": "10.00"}},
			"currentTotalTaxSet": {"shopMoney": {"amount": "14.00"}},
			"currentShippingPriceSet": {"shopMoney": {"amount": "5.00"}},
			"currentTotalDutiesSet": {"shopMoney": {"amount": "2.00"}},
			"currentTotalPriceSet": {"shopMoney": {"amount": "111.00"}},
			"transactions": [],
			"refunds": [],
			"lineItems": {
				"pageInfo": {"hasNextPage": False},
				"nodes": [
					{
						"id": "gid://shopify/LineItem/1",
						"name": "Coffee",
						"sku": "COFFEE-1",
						"quantity": 3,
						"currentQuantity": 2,
						"variant": {"id": "gid://shopify/ProductVariant/1"},
						"originalUnitPriceSet": {"shopMoney": {"amount": "20.00"}},
						"discountAllocations": [{"allocatedAmountSet": {"shopMoney": {"amount": "3.50"}}}],
						"priceAfterAllDiscountsBeforeTaxesSet": {"shopMoney": {"amount": "36.50"}},
					}
				],
			},
		}
		value.update(overrides)
		return value

	def test_maps_gid_status_totals_and_variant_identity(self):
		result = normalize_order(self.order())

		self.assertEqual(result["external_order_id"], "gid://shopify/Order/100")
		self.assertEqual(result["platform_order_reference"], "#1001")
		self.assertEqual(result["external_financial_status"], "PAID")
		self.assertIsNone(result["external_status"])
		self.assertEqual(result["shipping_total"], "5.00")
		self.assertEqual(result["duties_total"], "2.00")
		self.assertEqual(result["items"][0]["external_variant_id"], "gid://shopify/ProductVariant/1")
		self.assertEqual(result["items"][0]["current_quantity"], 2)
		self.assertEqual(result["items"][0]["net_amount"], Decimal("36.50"))

	def test_customer_note_is_stripped_and_blank_becomes_none(self):
		self.assertEqual(normalize_order(self.order(note="  Call me \n"))["customer_note"], "Call me")
		for blank in (None, "", "  \n\t "):
			with self.subTest(blank=blank):
				self.assertIsNone(normalize_order(self.order(note=blank))["customer_note"])
		self.assertIsNone(normalize_order(self.order())["customer_note"])

	def test_net_amount_ignores_discount_allocated_to_refunded_quantity(self):
		# 3 ordered, 2 left after a refund: allocations still hold the discount of all 3 units
		# (3.50 + 1.50), so the old formula gave 40.00 - 5.00 = 35.00; Shopify's line total is 36.50.
		order = self.order()
		item = order["lineItems"]["nodes"][0]
		item["discountAllocations"].append({"allocatedAmountSet": {"shopMoney": {"amount": "1.50"}}})

		result = normalize_order(order)["items"][0]

		self.assertEqual(result["net_amount"], Decimal("36.50"))
		self.assertEqual(result["net_amount"], Decimal(result["transaction_amount"]))

	def test_maps_fulfillment_quantities_and_marks_them_known(self):
		order = self.order()
		order["lineItems"]["nodes"][0].update({"unfulfilledQuantity": 1, "nonFulfillableQuantity": 0})

		item = normalize_order(order)["items"][0]

		self.assertEqual(item["unfulfilled_quantity"], 1)
		self.assertEqual(item["non_fulfillable_quantity"], 0)
		self.assertEqual(item["fulfillment_quantities_known"], 1)

	def test_absent_or_null_fulfillment_quantities_are_not_known(self):
		cases = ({}, {"unfulfilledQuantity": 1}, {"unfulfilledQuantity": None, "nonFulfillableQuantity": 0})
		for overrides in cases:
			with self.subTest(overrides=overrides):
				order = self.order()
				order["lineItems"]["nodes"][0].update(overrides)

				self.assertEqual(normalize_order(order)["items"][0]["fulfillment_quantities_known"], 0)

	def test_null_variant_is_supported(self):
		order = self.order()
		order["lineItems"]["nodes"][0]["variant"] = None
		result = normalize_order(order)
		self.assertIsNone(result["items"][0]["external_variant_id"])

	def test_maps_customer_and_both_addresses(self):
		shipping = {
			"address1": "10 Main St",
			"address2": "Apt 2",
			"city": "Cairo",
			"province": "Cairo",
			"country": "Egypt",
			"zip": "11511",
			"latitude": 30.0444,
			"longitude": 31.2357,
			"formatted": ["10 Main St", "Apt 2", "Cairo", "Egypt"],
		}
		billing = {"address1": "Billing Rd", "formatted": ["Billing Rd"]}
		order = self.order(
			customer={
				"id": "gid://shopify/Customer/7",
				"firstName": "Ada",
				"lastName": "Lovelace",
				"defaultEmailAddress": {"emailAddress": "ada@example.com"},
				"defaultPhoneNumber": {"phoneNumber": "+201000000000"},
			},
			shippingAddress=shipping,
			billingAddress=billing,
		)

		result = normalize_order(order)

		self.assertEqual(result["customer_external_id"], "gid://shopify/Customer/7")
		self.assertEqual(result["customer_first_name"], "Ada")
		self.assertEqual(result["customer_last_name"], "Lovelace")
		self.assertEqual(result["customer_email"], "ada@example.com")
		self.assertEqual(result["customer_phone_number"], "+201000000000")
		self.assertEqual(result["customer_formatted_address"], "10 Main St, Apt 2, Cairo, Egypt")
		self.assertEqual(result["customer_city"], "Cairo")
		self.assertEqual(result["customer_latitude"], 30.0444)
		self.assertEqual(result["customer_longitude"], 31.2357)
		self.assertEqual(result["shipping_address"], shipping)
		self.assertEqual(result["billing_address"], billing)

	def test_missing_addresses_leave_customer_address_fields_blank(self):
		result = normalize_order(self.order(customer={"id": "customer-1"}))

		self.assertEqual(result["customer_formatted_address"], "")
		self.assertIsNone(result["customer_city"])
		self.assertIsNone(result["customer_latitude"])
		self.assertIsNone(result["customer_longitude"])
		self.assertIsNone(result["billing_address"])
		self.assertIsNone(result["shipping_address"])

	def test_billing_address_is_used_when_shipping_address_is_absent(self):
		billing = {
			"city": "Alexandria",
			"latitude": 31.2,
			"longitude": 29.9,
			"formatted": ["Alexandria", "Egypt"],
		}
		result = normalize_order(self.order(billingAddress=billing))

		self.assertEqual(result["customer_formatted_address"], "Alexandria, Egypt")
		self.assertEqual(result["customer_city"], "Alexandria")
		self.assertEqual(result["customer_latitude"], 31.2)
		self.assertEqual(result["customer_longitude"], 29.9)
		self.assertEqual(result["billing_address"], billing)

	def test_null_customer_and_missing_or_null_contact_fields_are_safe(self):
		result = normalize_order(self.order(customer=None, shippingAddress=None, billingAddress=None))
		for fieldname in (
			"customer_external_id",
			"customer_first_name",
			"customer_last_name",
			"customer_email",
			"customer_phone_number",
		):
			self.assertIsNone(result[fieldname])

		order = self.order(
			customer={"defaultEmailAddress": None, "defaultPhoneNumber": None},
		)
		result = normalize_order(order)
		self.assertIsNone(result["customer_email"])
		self.assertIsNone(result["customer_phone_number"])

	def test_transaction_amount_distinguishes_missing_from_real_zero(self):
		order = self.order()
		line = order["lineItems"]["nodes"][0]
		line["priceAfterAllDiscountsBeforeTaxesSet"] = None
		missing = normalize_order(order)["items"][0]
		self.assertEqual(missing["transaction_amount_missing"], 1)

		line["priceAfterAllDiscountsBeforeTaxesSet"] = {"shopMoney": {"amount": "0.00"}}
		zero = normalize_order(order)["items"][0]
		self.assertEqual(zero["transaction_amount"], "0.00")
		self.assertEqual(zero["transaction_amount_missing"], 0)

	def test_rejects_unbounded_line_items(self):
		order = self.order()
		order["lineItems"]["pageInfo"]["hasNextPage"] = True
		with self.assertRaisesRegex(Exception, "exceeds the supported lineItems"):
			normalize_order(order)

	def test_shipping_lines_keep_raw_shipping_evidence(self):
		line = {"title": "Standard", "code": "std", "source": "shopify", "carrierIdentifier": None}
		order = self.order(
			requiresShipping=True,
			retailLocation=None,
			shippingLines={"pageInfo": {"hasNextPage": False}, "nodes": [line]},
		)
		self.assertEqual(
			normalize_order(order)["shipping_lines"],
			{"requiresShipping": True, "retailLocation": None, "shippingLines": [line]},
		)

	def test_shipping_lines_empty_without_shipping(self):
		self.assertIsNone(normalize_order(self.order())["shipping_lines"])
		order = self.order(
			requiresShipping=False, shippingLines={"pageInfo": {"hasNextPage": False}, "nodes": []}
		)
		self.assertIsNone(normalize_order(order)["shipping_lines"])

	def test_rejects_unbounded_shipping_lines(self):
		order = self.order(shippingLines={"pageInfo": {"hasNextPage": True}, "nodes": []})
		with self.assertRaisesRegex(Exception, "exceeds the supported shippingLines"):
			normalize_order(order)

	def test_customer_phone_number_falls_back_to_shipping_address_when_no_default_phone(self):
		"""Guest checkouts: no defaultPhoneNumber but shippingAddress has phone."""
		shipping = {"phone": "+201000000001", "formatted": ["Cairo"]}
		order = self.order(
			customer={"id": "customer-1"},  # No defaultPhoneNumber
			shippingAddress=shipping,
		)

		result = normalize_order(order)

		self.assertEqual(result["customer_phone_number"], "+201000000001")

	def test_customer_phone_number_falls_back_to_billing_address_when_no_shipping_phone(self):
		"""No defaultPhoneNumber, no shippingAddress phone, but billingAddress has phone."""
		billing = {"phone": "+201000000002", "formatted": ["Alexandria"]}
		order = self.order(
			customer={"id": "customer-1"},  # No defaultPhoneNumber
			shippingAddress={"formatted": ["Cairo"]},  # No phone
			billingAddress=billing,
		)

		result = normalize_order(order)

		self.assertEqual(result["customer_phone_number"], "+201000000002")

	def test_customer_name_falls_back_customer_then_shipping_then_billing(self):
		shipping = {"firstName": "Ship", "lastName": "Address"}
		billing = {"firstName": "Bill", "lastName": "Address"}

		result = normalize_order(
			self.order(
				customer={"id": "c", "firstName": "Cust", "lastName": "Omer"},
				shippingAddress=shipping,
				billingAddress=billing,
			)
		)
		self.assertEqual((result["customer_first_name"], result["customer_last_name"]), ("Cust", "Omer"))

		result = normalize_order(
			self.order(customer={"id": "c"}, shippingAddress=shipping, billingAddress=billing)
		)
		self.assertEqual((result["customer_first_name"], result["customer_last_name"]), ("Ship", "Address"))

		result = normalize_order(
			self.order(customer={"id": "c"}, shippingAddress={"city": "Cairo"}, billingAddress=billing)
		)
		self.assertEqual((result["customer_first_name"], result["customer_last_name"]), ("Bill", "Address"))

	def test_customer_name_address_only_fills_blank_parts(self):
		result = normalize_order(
			self.order(
				customer={"id": "c", "firstName": "Aya", "lastName": "  "},
				shippingAddress={"firstName": "Other", "lastName": "Yahia"},
			)
		)
		self.assertEqual((result["customer_first_name"], result["customer_last_name"]), ("Aya", "Yahia"))

	def test_customer_name_from_address_with_only_a_phone_or_odd_shapes_stays_empty(self):
		for shipping, billing in (
			({"phone": "01069452847"}, None),
			(None, None),
			({"firstName": None, "lastName": 5}, {"firstName": "  "}),
		):
			result = normalize_order(
				self.order(customer={"id": "c"}, shippingAddress=shipping, billingAddress=billing)
			)
			self.assertFalse(result["customer_first_name"])
			self.assertFalse(result["customer_last_name"])

	def test_customer_phone_number_prefers_default_phone_over_address_phones(self):
		"""defaultPhoneNumber wins even when both addresses also have a phone (precedence)."""
		order = self.order(
			customer={"id": "customer-1", "defaultPhoneNumber": {"phoneNumber": "+201000000000"}},
			shippingAddress={"phone": "+201000000001", "formatted": ["Cairo"]},
			billingAddress={"phone": "+201000000002", "formatted": ["Alexandria"]},
		)

		result = normalize_order(order)

		self.assertEqual(result["customer_phone_number"], "+201000000000")

	def test_customer_phone_number_skips_whitespace_only_shipping_phone(self):
		"""A whitespace-only shipping phone (buyer free text) does not shadow a real billing phone."""
		order = self.order(
			customer={"id": "customer-1"},  # No defaultPhoneNumber
			shippingAddress={"phone": "   ", "formatted": ["Cairo"]},
			billingAddress={"phone": "+201000000002", "formatted": ["Alexandria"]},
		)

		result = normalize_order(order)

		self.assertEqual(result["customer_phone_number"], "+201000000002")

	def test_customer_phone_number_is_none_when_none_provided(self):
		"""No phone in any of the three sources."""
		order = self.order(
			customer={"id": "customer-1"},  # No defaultPhoneNumber
			shippingAddress={"formatted": ["Cairo"]},  # No phone
			billingAddress={"formatted": ["Alexandria"]},  # No phone
		)

		result = normalize_order(order)

		self.assertIsNone(result["customer_phone_number"])

	def test_decimal_handles_invalid_input_gracefully(self):
		"""_decimal() catches InvalidOperation and ValueError without raising."""
		# Cases that should return Decimal(0)
		invalid_cases = [
			"not-a-number",
			"123abc",
		]
		for invalid_input in invalid_cases:
			with self.subTest(invalid_input=invalid_input):
				result = _decimal(invalid_input)
				self.assertEqual(result, Decimal(0), f"Expected Decimal(0) for input {invalid_input!r}")

		# Empty string and None convert to 0 without exception
		self.assertEqual(_decimal(""), Decimal(0))
		self.assertEqual(_decimal(None), Decimal(0))
