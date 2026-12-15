# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Persistence for normalized marketplace orders.

Platform adapters own HTTP and schema normalization. This service owns only
the shared Marketplace Order write model and deliberately never resolves a
product mapping or creates ERPNext commercial documents.
"""

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, get_datetime, getdate, now_datetime

from marketplace_integrations.marketplace_integrations.doctype.marketplace_order.marketplace_order import (
	compute_order_identity_key,
)
from marketplace_integrations.services.sync_status import CANCELLED

ORDER_FIELDS = (
	"platform_order_reference",
	"order_code",
	"external_status",
	"external_financial_status",
	"external_fulfillment_status",
	"order_type",
	"transport_type",
	"promotion_status",
	"is_preorder",
	"accepted_for",
	"promised_for",
	"received_on",
	"processed_on",
	"cancelled_at",
	"last_platform_update_on",
	"cancelled_by",
	"cancellation_reason",
	"post_picked_up",
	"customer_external_id",
	"customer_first_name",
	"customer_last_name",
	"customer_phone_number",
	"customer_formatted_address",
	"customer_note",
	"customer_city",
	"customer_latitude",
	"customer_longitude",
	"customer_email",
	"payment_type",
	"sub_total",
	"discount",
	"order_total",
	"total_taxes",
	"delivery_fee",
	"service_fee",
	"container_charge",
	"difference_to_minimum",
	"collect_at_pickup",
	"shop_currency",
	"presentment_currency",
	"shipping_total",
	"duties_total",
)
JSON_ORDER_FIELDS = (
	"discounts",
	"additional_fees",
	"latest_payload",
	"billing_address",
	"shipping_address",
	"shipping_lines",
	"payment_transactions",
	"refunds",
)
ITEM_FIELDS = (
	"external_sku",
	"external_variant_id",
	"product_name",
	"instructions",
	"external_status",
	"integration_status",
	"replaced_external_item_id",
	"pricing_type",
	"original_quantity",
	"original_weight",
	"original_weighted_pieces",
	"original_unit_price",
	"original_list_price",
	"original_total_price",
	"fulfilled_quantity",
	"fulfilled_weight",
	"fulfilled_weighted_pieces",
	"fulfilled_unit_price",
	"fulfilled_total_price",
	"fulfilled_total_price_missing",
	"current_quantity",
	"unfulfilled_quantity",
	"non_fulfillable_quantity",
	"fulfillment_quantities_known",
	"net_amount",
	"transaction_amount",
	"transaction_amount_missing",
	"container_deposit",
)
JSON_ITEM_FIELDS = ("barcodes", "promotions")


def upsert_marketplace_order(
	marketplace_account, normalized_order, is_stale=None, skip_status_replan=False
):
	"""Create or update one Marketplace Order and its Talabat line rows.

	``normalized_order`` is the platform adapter's canonical result. It must
	include an opaque ``external_order_id``, a full ``latest_payload``, and a
	list of normalized ``items``. Existing lines are found only by Talabat's
	``external_item_id``; SKU stays a product-mapping input, never an identity.
	Rows absent from a later payload are retained so a partial/recovery import
	cannot erase operational replacement history.

	The returned document has ``flags.marketplace_order_inserted`` set when this call created the row.

	``skip_status_replan`` saves without the ``before_save`` re-plan of the sync status; the
	echo guard (``services/echo_guard.py``) uses it for the echo of our own outbound call.
	"""
	if not isinstance(normalized_order, dict):
		frappe.throw(_("Normalized marketplace order must be an object."))
	if "latest_payload" not in normalized_order:
		frappe.throw(_("Normalized marketplace order must include the latest payload."))

	marketplace_account = cstr(marketplace_account).strip()
	external_order_id = cstr(normalized_order.get("external_order_id")).strip()
	identity_key = compute_order_identity_key(marketplace_account, external_order_id)
	name = frappe.db.get_value(
		"Marketplace Order",
		{"order_identity_key": identity_key},
		"name",
		for_update=bool(is_stale),
	)
	if name:
		# The locking lookup above is a current read and can see a row another worker committed
		# after this transaction's read view began (Shopify sends ORDERS_CREATE/UPDATED/PAID for
		# a new order within milliseconds). A plain get_doc is a consistent read and would not
		# find it. Frappe's ``for_update`` load locks the parent and its child rows with current
		# reads too, so the document and its items match the row just locked.
		doc = frappe.get_doc("Marketplace Order", name, for_update=bool(is_stale))
	else:
		doc = frappe.new_doc("Marketplace Order")
	if name and is_stale and is_stale(doc):
		return doc
	stored_values = _comparable_values(doc) if name else None
	# A Shopify cancellation resolved before any ERPNext order exists is terminal
	# across later imports. A linked order remains governed by normal sync.
	keep_shopify_cancelled = bool(
		name
		and doc.platform == "Shopify"
		and doc.erpnext_sync_status == CANCELLED
		and not doc.erpnext_sales_order
	)
	doc.marketplace_account = marketplace_account
	doc.external_order_id = external_order_id
	if skip_status_replan:
		doc.flags.skip_sync_status_update = True
	_apply_order_fields(doc, normalized_order)
	_upsert_order_items(doc, normalized_order.get("items") or [])
	if keep_shopify_cancelled:
		from marketplace_integrations.integrations.shopify.order_reconciliation import build_evidence

		if doc.cancelled_at or build_evidence(doc).get("cancellation") == "full":
			doc.erpnext_sync_status = CANCELLED
			doc.last_sync_error = None

	imported_on = now_datetime()
	doc.last_imported_on = imported_on
	if doc.is_new():
		try:
			doc.insert()
			# Lets an import path tell a row it just created from one it updated: a new row starts
			# as Syncing (field default) and needs its first sync scheduled.
			doc.flags.marketplace_order_inserted = True
		except frappe.UniqueValidationError:
			# The unique identity key is the atomic backstop for two workers
			# receiving the same order concurrently. Reload the winner and
			# apply this normalized payload to it rather than creating a second.
			# Lock the winner before comparing the incoming platform timestamp;
			# otherwise an older concurrent fetch could overwrite it immediately
			# after the first insert commits. The lookup is the locking (current)
			# read itself: a plain read here could miss a row committed after this
			# transaction's read view began.
			name = frappe.db.get_value(
				"Marketplace Order", {"order_identity_key": identity_key}, "name", for_update=True
			)
			if not name:
				raise
			doc = frappe.get_doc("Marketplace Order", name, for_update=True)
			if is_stale and is_stale(doc):
				return doc
			if skip_status_replan:
				doc.flags.skip_sync_status_update = True
			_apply_order_fields(doc, normalized_order)
			_upsert_order_items(doc, normalized_order.get("items") or [])
			doc.last_imported_on = imported_on
			doc.save()
	else:
		replanned = not doc.flags.skip_sync_status_update
		if replanned:
			# The re-plan ``before_save`` would run, in memory only: a pull that moves the
			# planned status (a fixed mapping, say) still has to save.
			from marketplace_integrations.services.sales_order_sync import (
				set_sync_status_from_current_snapshot,
			)

			set_sync_status_from_current_snapshot(doc)
		if _comparable_values(doc) != stored_values:
			# The re-plan already ran: running it again in ``before_save`` is not idempotent (it
			# would drop the Resolved state a prepared return note just produced) and doubles the cost.
			doc.flags.skip_sync_status_update = True
			try:
				doc.save()
			finally:
				# The caller reuses this document, so give back the flag it had.
				doc.flags.skip_sync_status_update = not replanned
		else:
			# Nothing changed, so no save (it would only move ``modified``, and every pull would
			# show the order as just updated, without a Version row). The import time is still
			# recorded: it is how a clean re-import resolves an earlier Order Import failure.
			frappe.db.set_value(
				"Marketplace Order", doc.name, "last_imported_on", imported_on, update_modified=False
			)
	return doc


# Not in ORDER_FIELDS: written by the Shopify cancelled-before-sync branch above, or by the
# in-memory status re-plan (``set_sync_status_from_current_snapshot`` and what it calls).
_COMPARED_EXTRA_FIELDS = (
	"marketplace_account",
	"external_order_id",
	"erpnext_sync_status",
	"last_sync_error",
	"last_synced_hash",
	"last_synced_snapshot",
	"last_erpnext_sync_on",
	"sync_reason_code",
	"sync_action_state",
	"sync_action_type",
	"sync_remediation_mode",
	"sync_debounce_until",
	"sync_blocking_doctype",
	"sync_blocking_document",
	"sync_prepared_doctype",
	"sync_prepared_document",
	"pending_sync_trigger_source",
	"sync_retry_count",
	"receipt_confirmed_by",
	"receipt_confirmed_on",
	"outbound_edit_fingerprint",
	"outbound_edit_state",
)


def _comparable_values(doc):
	"""The payload-driven values of an order and its lines in a type-normalized shape, so a stored
	``403.0`` or datetime equals the freshly assigned ``403`` or ISO string. Anything that cannot be
	shown equal compares as different, which only costs a save."""
	meta = frappe.get_meta("Marketplace Order")
	item_meta = frappe.get_meta("Marketplace Order Item")
	order_values = (
		*(
			_normalize(meta.get_field(fieldname), doc.get(fieldname))
			for fieldname in (*ORDER_FIELDS, *JSON_ORDER_FIELDS, *_COMPARED_EXTRA_FIELDS)
			if fieldname != "platform_order_reference"
		),
		# ``before_save`` fills an empty reference with the External Order ID (#324), so an empty
		# payload value is the same as that fallback.
		cstr(doc.platform_order_reference).strip() or cstr(doc.external_order_id).strip(),
	)
	rows = sorted(
		(
			cstr(row.external_item_id).strip(),
			tuple(
				_normalize(item_meta.get_field(fieldname), row.get(fieldname))
				for fieldname in (*ITEM_FIELDS, *JSON_ITEM_FIELDS)
			),
		)
		for row in doc.items or []
	)
	return order_values, rows


def _normalize(field, value):
	fieldtype = field.fieldtype if field else None
	if fieldtype in ("Float", "Currency", "Percent"):
		return flt(value, 9)
	if fieldtype in ("Int", "Check"):
		return cint(value)
	if fieldtype == "Datetime":
		return cstr(get_datetime(value)) if value else ""
	if fieldtype == "Date":
		return cstr(getdate(value)) if value else ""
	return cstr(value)


def _apply_order_fields(doc, normalized_order):
	meta = frappe.get_meta("Marketplace Order")
	for fieldname in ORDER_FIELDS:
		value = normalized_order.get(fieldname)
		if value is None:
			value = _unset_value(meta.get_field(fieldname))
		doc.set(fieldname, value)
	for fieldname in JSON_ORDER_FIELDS:
		doc.set(fieldname, _as_json(normalized_order.get(fieldname)))


def _upsert_order_items(doc, items):
	if not isinstance(items, list):
		frappe.throw(_("Normalized marketplace order items must be a list."))

	item_meta = frappe.get_meta("Marketplace Order Item")
	by_external_item_id = {cstr(row.external_item_id).strip(): row for row in doc.items or []}
	seen_external_item_ids = set()
	for values in items:
		if not isinstance(values, dict):
			frappe.throw(_("Normalized marketplace order item must be an object."))
		external_item_id = cstr(values.get("external_item_id")).strip()
		if not external_item_id:
			frappe.throw(_("Normalized marketplace order item requires an External Item ID."))
		if external_item_id in seen_external_item_ids:
			frappe.throw(_("Normalized marketplace order contains duplicate External Item IDs."))
		seen_external_item_ids.add(external_item_id)

		row = by_external_item_id.get(external_item_id)
		if not row:
			row = doc.append("items", {})
			by_external_item_id[external_item_id] = row
		row.external_item_id = external_item_id
		for fieldname in ITEM_FIELDS:
			value = values.get(fieldname)
			if value is None:
				value = _unset_value(item_meta.get_field(fieldname))
			row.set(fieldname, value)
		for fieldname in JSON_ITEM_FIELDS:
			row.set(fieldname, _as_json(values.get(fieldname)))


def _unset_value(field):
	"""The value Frappe stores on insert for a field the payload leaves unset.

	On insert Frappe fills an unset Select with its first option (e.g. a Shopify
	row's external_status "NOT_PROCESSED", pricing_type "UNIT") and the NOT NULL
	numeric/Check columns with 0, but not on update, so assigning ``None`` on a
	re-import blanks the field. That looks like a change to the evidence
	fingerprint and logs a "0 to null" entry in the Version timeline on every
	refresh. Use the same value both times."""
	if field.fieldtype in ("Float", "Currency", "Percent"):
		return flt(field.default)
	if field.fieldtype in ("Int", "Check"):
		return cint(field.default)
	value = field.default
	if value is None and field.fieldtype == "Select" and field.options:
		value = field.options.split("\n")[0]
	return value


def _as_json(value):
	if value is None or isinstance(value, str):
		return value
	return frappe.as_json(value)


def rollback_to_savepoint(savepoint, log_title):
	"""Roll back to ``savepoint``; if that itself fails (a deadlock or lock
	wait timeout already rolled the whole transaction back, so the savepoint
	no longer exists) fall back to a full rollback. Never raises, so it can't
	mask the exception being handled. ``log_title`` titles the Error Log entry
	written if even the full rollback fails."""
	try:
		frappe.db.rollback(save_point=savepoint)
	except Exception:
		try:
			frappe.db.rollback()
		except Exception:
			frappe.log_error(title=log_title, message=frappe.get_traceback())
