from marketplace_integrations.integrations.noon.constants import (
	NOON_INVENTORY_SWEEP_CRON,
	NOON_ORDER_POLL_CRON,
)
from marketplace_integrations.integrations.shopify.constants import SHOPIFY_INVENTORY_SWEEP_CRON

app_name = "marketplace_integrations"
app_title = "Marketplace Integrations"
app_publisher = "Tamwenat El Zekrayat"
app_description = "ERPNext integration with multiple marketplace platforms (Talabat, Noon, Instashop, Shopify) for Tamwenat El Zekrayat"
app_email = "m7mdd.amirr@gmail.com"
app_license = "mit"

# Apps
# ------------------

required_apps = ["erpnext"]

# No add_to_apps_screen: the app has no apps-screen tile of its own. Its Marketplaces and Bosta
# entries are mounted on ERPNext's rail by dock/marketplace_integrations/ (#326).
app_logo_url = "/assets/marketplace_integrations/icons/desktop_icons/solid/tamwenat_marketplaces.svg"

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# boot: the carriers whose Delivery Note shows the Shipping section (services/carrier_shipments.py)
boot_session = "marketplace_integrations.services.carrier_shipments.boot_session"
# The bulk Delivery Note action's progress listener must work on every Desk page, not only the Sales Order list.
app_include_js = ["/assets/marketplace_integrations/js/sales_order_bulk_delivery.js"]

# include js, css files in header of web template
# web_include_css = "/assets/marketplace_integrations/css/marketplace_integrations.css"
# web_include_js = "/assets/marketplace_integrations/js/marketplace_integrations.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "marketplace_integrations/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	# #374: Marketplace Listings tab (and manual price/stock sync) on the Item form.
	"Item": "public/js/item.js",
	"Sales Order": ["public/js/noon_invoice.js", "public/js/sales_order.js"],
	"Delivery Note": [
		"public/js/delivery_note_shipping.js",
		"public/js/noon_invoice.js",
		"public/js/delivery_note_bosta.js",
		"public/js/delivery_note_noon.js",
		"public/js/delivery_note_returns.js",
	],
}
# carrier_status.js / platform_badge.js (shared colors and pills) come before the list script of
# the core doctypes. Marketplace Order and Marketplace Account have their own list scripts, which
# Frappe loads before hook files, so those look platform_badge up when a row renders.
doctype_list_js = {
	"Sales Order": [
		"public/js/platform_badge.js",
		"public/js/carrier_status.js",
		"public/js/sales_order_list.js",
	],
	"Delivery Note": [
		"public/js/carrier_status.js",
		"public/js/platform_badge.js",
		"public/js/delivery_note_list.js",
	],
	"Marketplace Order": ["public/js/platform_badge.js"],
	"Marketplace Account": ["public/js/platform_badge.js"],
}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "marketplace_integrations/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "marketplace_integrations.utils.jinja_methods",
# 	"filters": "marketplace_integrations.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "marketplace_integrations.install.before_install"
# after_install = "marketplace_integrations.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "marketplace_integrations.uninstall.before_uninstall"
# after_uninstall = "marketplace_integrations.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "marketplace_integrations.utils.before_app_install"
# after_app_install = "marketplace_integrations.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "marketplace_integrations.utils.before_app_uninstall"
# after_app_uninstall = "marketplace_integrations.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "marketplace_integrations.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "marketplace_integrations.notifications.get_notification_config"

# Awesome Bar
# -----------
# Extra search results: list of dicts with label, description, route, index.
# route: ["List", "ToDo"], "/desk/docs/some/page", or "https://example.com"
# awesomebar_search = ["marketplace_integrations.search.awesomebar_results"]

# Permissions
# -----------
# Permissions evaluated in scripted ways

# Platform row filtering (#322): see permissions.py. System Manager/Administrator bypass.
permission_query_conditions = {
	"Marketplace Account": "marketplace_integrations.permissions.marketplace_account_query_conditions",
	"Marketplace Order": "marketplace_integrations.permissions.marketplace_order_query_conditions",
	"Marketplace Product Mapping": "marketplace_integrations.permissions.marketplace_product_mapping_query_conditions",
	"Marketplace Sync Log": "marketplace_integrations.permissions.marketplace_sync_log_query_conditions",
}

has_permission = {
	"Marketplace Account": "marketplace_integrations.permissions.marketplace_account_has_permission",
	"Marketplace Order": "marketplace_integrations.permissions.marketplace_order_has_permission",
	"Marketplace Product Mapping": "marketplace_integrations.permissions.marketplace_product_mapping_has_permission",
	"Marketplace Sync Log": "marketplace_integrations.permissions.marketplace_sync_log_has_permission",
}

# Data Import (#373)
# ------------------
# Item Data Import and Export gain a "Marketplace Listing" table backed by Marketplace Product
# Mapping (services/item_listing_import.py). Frappe uses only the LAST provider registered for a
# doctype, and ERPNext registers none for Item (guarded in services/test_item_listing_import.py).
data_import_providers = {
	"Item": "marketplace_integrations.services.item_listing_import.ItemImportProvider",
}

# Document Events
# ---------------
# Hook on document methods and events

# #364: after a person fixes a blocker in ERPNext, the linked Marketplace Order is re-checked
# without a Retry Sync click.  The handler (services/sales_order_recheck.py) only bumps the
# order's sync debounce: it never raises, makes no HTTP call and skips an order whose sync is
# running.  Catalog doctypes (Stock Ledger Entry, Item Price, Item, Marketplace Product Mapping,
# Marketplace Account) still get no hook, see api/test_talabat_catalog.py.
_RECHECK_HANDLER = "marketplace_integrations.services.sales_order_recheck.bump_linked_orders"
_RECHECK_EVENTS = {
	"on_submit": _RECHECK_HANDLER,
	"on_cancel": _RECHECK_HANDLER,
	"on_trash": _RECHECK_HANDLER,
}
# #391/#415: Delivery Note-first carrier shipments (the neutral contract in services/carrier_shipments.py,
# one adapter per carrier). A NEW Bosta note starts its shipment on insert (after_insert below, a queued job); other
# carriers are started by the workflow's Create Shipment (api/carrier_shipments.py).
# validate, before_submit, before_cancel and on_trash (#393) are deliberate refusals, so they do raise:
# the carrier fields and items are locked once the shipment is started; no submit until it is Created; no
# cancel or delete while its shipment is live. The Sales Order before_cancel refuses while a draft note has
# a live shipment. Each only touches the Delivery Notes its carrier adapter claims.
_CARRIER_GUARD = "marketplace_integrations.services.carrier_shipments.guard_cancel_or_delete"
# on_trash: a DRAFT note with a live shipment is deleted only after the carrier cancelled it (guard_delete asks the
# carrier first and refuses the delete when it does not confirm); everything else is guard_cancel_or_delete.
_CARRIER_DELETE_GUARD = "marketplace_integrations.services.carrier_shipments.guard_delete"
# Platform naming series (services/platform_naming.py): a marketplace order, its Delivery Note and its Sales
# Invoice are named per platform (SO-SHP-, DN-NOON-, SI-TLB-...). Runs before the name is built; never raises.
_PLATFORM_NAMING = {"before_naming": "marketplace_integrations.services.platform_naming.set_naming_series"}
# #562: every submitted/cancelled Delivery Note against a Sales Order queues a recompute of the order's Returned
# flag (services/order_returned.py), after the commit. Never raises, no HTTP call.
_RETURNED_HANDLER = "marketplace_integrations.services.order_returned.queue_recompute"
doc_events = {
	"Delivery Note": {
		**_RECHECK_EVENTS,
		**_PLATFORM_NAMING,
		# Only when Noon cancelled the whole order (the carrier-initiated automatic cancel sets cancelled_by_carrier and the
		# stored Noon order shows no eligible unit) is its Sales Order cancelled, in a queued job. A person's cancel never is.
		"on_cancel": [
			_RECHECK_HANDLER,
			"marketplace_integrations.services.order_cancel_cascade.queue_noon_order_cancel",
			# #562: a note changes the Sales Order's Returned flag (a queued job, no HTTP).
			_RETURNED_HANDLER,
			# #571: cancels the Journal Entry that booked the damaged goods of a return note.
			"marketplace_integrations.services.order_return_inspection.on_cancel",
			# #572: deletes the draft refund of a cancelled return note (a Comment when it is already submitted).
			"marketplace_integrations.services.order_return_refund.on_cancel",
		],
		"on_submit": [
			_RECHECK_HANDLER,
			# #498: the stage of a note just submitted comes from its stored statuses (the native submit
			# would put every note in the first submitted state).
			"marketplace_integrations.services.delivery_note_workflow.fix_state_after_submit",
			"marketplace_integrations.services.carrier_shipments.after_submit",
			_RETURNED_HANDLER,
			# #571: books the damaged goods of a return note (a Journal Entry) in the submit's transaction.
			"marketplace_integrations.services.order_return_inspection.on_submit",
			# #572: queues the refund draft and the closing of the order of a return note (after the commit; never raises).
			"marketplace_integrations.services.order_return_refund.on_submit",
		],
		# The guard comes first: it cancels the shipment of a draft before the delete, or refuses when it cannot.
		# #571: the refusal to delete a return closed as fully damaged comes before it, so no carrier call is made first.
		"on_trash": [
			"marketplace_integrations.services.order_return_inspection.guard_delete",
			_CARRIER_DELETE_GUARD,
			_RECHECK_HANDLER,
		],
		"before_cancel": _CARRIER_GUARD,
		# #571: the damaged goods table and the shipping charge of a Shopify return note (after the carrier rules).
		"validate": [
			"marketplace_integrations.services.carrier_shipments.validate_delivery_note",
			"marketplace_integrations.services.order_return_inspection.validate",
		],
		# One-step shipment: a NEW draft note of a carrier with REQUEST_ON_INSERT (Bosta) starts its shipment
		# (a job queued after the commit). Other carriers and return notes are untouched.
		# #567: the Shopify customer note is commented on a new note when custom_add_customer_note is ticked (never raises).
		"after_insert": [
			"marketplace_integrations.services.carrier_shipments.request_shipment_on_insert",
			"marketplace_integrations.services.customer_note.add_to_delivery_note",
		],
		"before_submit": [
			"marketplace_integrations.services.carrier_shipments.require_shipment_created",
			# #571: sound plus damaged quantities within the original note, and a Damaged Goods Expense Account.
			"marketplace_integrations.services.order_return_inspection.check_before_submit",
		],
	},
	"Sales Invoice": {**_RECHECK_EVENTS, **_PLATFORM_NAMING},
	"Payment Entry": {
		# #563: a Cancel Order refund draft is made by a sales user; when Accounts submits it, the original Receive entries are
		# freed and linked to it (services/order_refund.py). Only entries it made (is_refund_entry) are touched; a failure
		# stops the submit.
		"on_submit": [
			_RECHECK_HANDLER,
			"marketplace_integrations.services.order_refund.link_on_submit",
			# #572: after a refund of returned goods is submitted, queue the closing of the order (after the commit).
			"marketplace_integrations.services.order_return_refund.on_refund_submit",
		],
		"on_cancel": _RECHECK_HANDLER,
		# #572: Accounts deleting the DRAFT refund of a return note marks the note and queues the closing of the order.
		"on_trash": [_RECHECK_HANDLER, "marketplace_integrations.services.order_return_refund.on_refund_trash"],
	},
	# #368: Noon has no order update, so item rows of a submitted Noon Sales Order are locked. The check
	# is on the rows because update_child_qty_rate changes them before it saves the parent.
	# #500: the same rows are locked for Shopify orders from the pickup on (a submitted Delivery Note exists), and
	# the Sales Order on_update_after_submit hook below refuses an edit that would leave the reservation partial.
	"Sales Order Item": {
		"before_update_after_submit": [
			"marketplace_integrations.services.noon_item_edit_guard.block_row_change",
			"marketplace_integrations.services.order_edit.guard_row_change",
		],
		"before_insert": [
			"marketplace_integrations.services.noon_item_edit_guard.block_row_add",
			"marketplace_integrations.services.order_edit.guard_row_add",
		],
		"on_trash": [
			"marketplace_integrations.services.noon_item_edit_guard.block_row_remove",
			"marketplace_integrations.services.order_edit.guard_row_remove",
		],
	},
	"Sales Order": {
		**_PLATFORM_NAMING,
		# #393: ERPNext only blocks on submitted links; a draft Delivery Note with a live Noon shipment must block too.
		# Then the cascade: its Sales Invoices, then its Delivery Notes are cancelled first (docs/marketplace-integrations/
		# delivery-note-first.md, "Cancelling a Sales Order"), blocked by payments and returns.
		"before_cancel": [
			"marketplace_integrations.services.carrier_shipments.refuse_sales_order_cancel",
			"marketplace_integrations.services.order_cancel_cascade.cascade_cancel",
		],
		"on_update_after_submit": [
			_RECHECK_HANDLER,
			"marketplace_integrations.services.order_edit.guard_reservation",
		],
		# A cancelled Shopify order is cancelled on Shopify too (a queued job; a failure is flagged, never raised).
		"on_cancel": [
			_RECHECK_HANDLER,
			"marketplace_integrations.services.order_cancel_cascade.queue_shopify_cancel",
		],
		# #413: the Bosta count summary is written by the app only; an older form copy must not overwrite it.
		"validate": [
			"marketplace_integrations.integrations.bosta.statuses.keep_stored_summary",
			"marketplace_integrations.services.order_attention.keep_stored_attention",
			"marketplace_integrations.services.order_returned.keep_stored_returned",
			"marketplace_integrations.services.sales_order_delivery.sync_earliest_delivery_date",
		],
		# The countdown date follows the item delivery dates (marketplace orders only), for staff and system edits.
		"before_update_after_submit": [
			"marketplace_integrations.integrations.bosta.statuses.keep_stored_summary",
			"marketplace_integrations.services.order_attention.keep_stored_attention",
			"marketplace_integrations.services.order_returned.keep_stored_returned",
			"marketplace_integrations.services.sales_order_delivery.sync_earliest_delivery_date",
		],
	},
}

# Workflow transition tasks of the "Delivery Note Lifecycle" Workflow (#498, shipped by
# patches/v0_0/create_delivery_note_lifecycle_workflow.py): the first runs inside the transition and may refuse it,
# the second is queued after it commits and starts the carrier shipment.
workflow_methods = [
	{
		"name": "Check Carrier Shipment Request",
		"method": "marketplace_integrations.services.delivery_note_workflow.check_shipment_request",
	},
	{
		"name": "Request Carrier Shipment",
		"method": "marketplace_integrations.services.delivery_note_workflow.start_shipment",
	},
]

# Scheduled Tasks
# ---------------

# Hourly: retry Shopify Webhook Delivery rows stuck at status="Error" that no
# Shopify-initiated redelivery would ever retrigger (webhook_event() already
# responded 200 before the later ASYNC failure) - see
# integrations/shopify/webhooks.py's retry_errored_webhook_deliveries()
# docstring. Bounded by MAX_WEBHOOK_DELIVERY_ATTEMPTS in that same module, not
# a cron-level concern.
#
# Every 2 minutes (cron, since there is no built-in "every_n_minutes" bucket):
# the Shopify inventory changed-Bin sweep (#107 decision 1) -
# integrations/shopify/inventory_sync.py's sweep_changed_bins(). Cheap by
# construction (no Shopify HTTP call, only Bin/mapping/watermark reads plus
# an enqueue) - see that function's own docstring.
#
# Nightly (cron 7 2 * * *): the Shopify inventory full reconciliation (#107 decision 2) -
# integrations/shopify/inventory_sync.py's reconcile_all_accounts(). Same
# no-Shopify-HTTP-call guarantee; recovers anything the sweep's watermark
# could miss.
#
# Neither of these two is a doc_events entry - both are cron/interval
# polling, never a document hook. api/test_talabat_catalog.py's
# test_no_catalog_document_events_are_registered depends on this app registering
# no doc_events for the catalog doctypes; do not add one for them here. The
# only doc_events are the #364 Marketplace Order re-check handlers, the #368 Noon Sales
# Order Item row check (and the #500 Shopify one), the #391/#393 Delivery Note and Sales Order carrier handlers, the Sales Order cancel
# cascade handlers (services/order_cancel_cascade.py), the #562 Returned flag handlers (services/order_returned.py), the #567 customer note comment on a new Delivery Note (services/customer_note.py), the #571 damaged goods handlers on a return Delivery Note (services/order_return_inspection.py) and the platform naming series before_naming hook above.
scheduler_events = {
	# #367: the hourly jobs run at staggered minutes instead of all at :00, where
	# Frappe's own hourly jobs also start; prod hit "(1040) Too many connections" there.
	# Each is still once an hour. :05/:15/:25/:35 are odd minutes, so none lands on the
	# every-2-minute inventory sweep tick either. #525: the Noon order poll left this
	# group (now about every 25 minutes, at :01, :27 and :53, registered below from
	# NOON_ORDER_POLL_CRON); the Noon 7-day order re-list is the 03:13 nightly catch-up.
	"cron": {
		"5 * * * *": [
			"marketplace_integrations.integrations.shopify.webhooks.retry_errored_webhook_deliveries",
		],
		"15 * * * *": [
			"marketplace_integrations.integrations.noon.sweep.sweep_all_accounts",
		],
		"25 * * * *": [
			# #516: hourly Shopify price push for accounts with "Push Prices to Shopify" on (off by default).
			"marketplace_integrations.integrations.shopify.catalog_push.sweep_price_pushes",
		],
		"35 * * * *": [
			"marketplace_integrations.services.sales_order_sync_debounce.sweep_stuck_sales_order_reconciliations",
		],
		# Nightly jobs run at 02:07-04:43 site time, not at 00:00 where Frappe's own Hourly and Daily jobs
		# start (prod hit "(1040) Too many connections" there, #367). Their minutes are odd and not
		# multiples of 5, so they also dodge the Frappe/ERPNext cron ticks (:05/:10/:15/:30) and our
		# own */2 and */10 sweep ticks. Cron times use the site's System Settings time zone.
		# Shopify inventory full reconciliation (#107 decision 2).
		"7 2 * * *": [
			"marketplace_integrations.integrations.shopify.inventory_sync.reconcile_all_accounts",
		],
		# #153 (experimental): scan of existing shipment AWBs against Noon's ListReturnReferences - see
		# integrations/noon/returns.py's module docstring for the unverified awb_nr assumption this relies on.
		"23 2 * * *": [
			"marketplace_integrations.integrations.noon.returns.scan_awbs_all_accounts",
		],
		"41 2 * * *": [
			"marketplace_integrations.marketplace_integrations.doctype.marketplace_sync_log.marketplace_sync_log.clear_old_logs",
		],
		# Nightly catch-up (#354) and carrier reconciliation.
		"13 3 * * *": [
			"marketplace_integrations.services.marketplace_order_reconciliation.enqueue_nightly_order_reconciliation",
			"marketplace_integrations.services.carrier_shipments.reconcile_open_notes",
		],
		# #501: read-only lifecycle reconciliation, 90 minutes after the 03:13 Shopify and carrier jobs
		# (longer than their 3600 s job timeouts), so it sees the data they store.
		"43 4 * * *": [
			"marketplace_integrations.services.order_lifecycle_reconciliation.enqueue_nightly",
		],
		SHOPIFY_INVENTORY_SWEEP_CRON: [
			"marketplace_integrations.integrations.shopify.inventory_sync.sweep_changed_bins",
		],
		"* * * * *": [
			"marketplace_integrations.services.sales_order_sync_debounce.sweep_due_sales_order_syncs",
		],
		# #506: invoice (and submit) delivered Bosta notes; moved from a prod Server Script.
		"*/10 * * * *": [
			"marketplace_integrations.integrations.bosta.auto_invoice.invoice_delivered_notes",
		],
	},
	# No "daily" key: every nightly job is a cron entry above (02:07-04:43), so none starts at
	# 00:00 with Frappe's own daily jobs. Shopify order reconciliation is part of the 03:13
	# enqueue_nightly_order_reconciliation job (per account, long queue, #478).
}

# Noon changed-stock sweep (integrations/noon/sweep.py::sweep_changed_bins). Appended
# with setdefault, not a dict literal key, so it merges into the Shopify sweep's
# cron entry if both constants ever share the same expression (as they do today)
# instead of silently overwriting it.
# #499: retry of Waiting for Stock Shopify orders on the same 2-minute tick (one deduplicated short job).
scheduler_events["cron"].setdefault(SHOPIFY_INVENTORY_SWEEP_CRON, []).append(
	"marketplace_integrations.services.order_reservation.sweep_changed_bins"
)
scheduler_events["cron"].setdefault(NOON_INVENTORY_SWEEP_CRON, []).append(
	"marketplace_integrations.integrations.noon.sweep.sweep_changed_bins"
)
# #525: Noon order reconciliation about every 25 minutes (:01, :27, :53; 2-hour window). The
# 7-day re-list is the existing 03:13 enqueue_nightly_order_reconciliation catch-up above.
scheduler_events["cron"].setdefault(NOON_ORDER_POLL_CRON, []).append(
	"marketplace_integrations.integrations.noon.orders.poll_all_accounts"
)

# Testing
# -------

# before_tests = "marketplace_integrations.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "marketplace_integrations.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "marketplace_integrations.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {
	# #374: adds a "Marketplace" group (Marketplace Product Mapping, linked by `item`) to Item's Connections.
	"Item": "marketplace_integrations.services.item_dashboard.get_data",
}

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Fixtures
# --------
# Sales Order Item.rate/price_list_rate need more than the site's 2-decimal
# currency_precision so `sales_order_sync.py`'s effective_rate (#85 fix A:
# fulfilled_total_price / fulfilled_quantity) survives ERPNext's own
# `round_floats_in()` inside `calculate_taxes_and_totals()` without being
# truncated back to 2dp before `amount = rate * qty` is computed - otherwise
# a fulfilled amount that does not divide evenly by quantity at 2dp (e.g.
# 9.99 / 2) can never reconstruct exactly, no matter what precision the
# Python-side division itself uses. See `services/sales_order_sync.py`'s
# module docstring and `docs/frappe-conventions.md` for the verified detail.
#
# #136: flags refund evidence (#109) in the UI without any new doc_events -
# a declarative Notification on Marketplace Order (event=Value Change,
# value_changed=refunds, condition=doc.refunds) that Frappe core's own
# Notification controller wires and fires on save; see
# test_no_catalog_document_events_are_registered in
# api/test_talabat_catalog.py, which this fixture does not affect.
#
# #135: opening a Sales Order created by `services/sales_order_sync.py` gave
# zero indication it came from Talabat/Shopify vs. being created manually -
# two Custom Fields on core Sales Order fix that: `custom_marketplace_order`
# (Link to Marketplace Order, set explicitly by
# `services/sales_order_sync.py::_apply_snapshot()` on every sync, both
# platforms) and `custom_marketplace_platform` (Data, `fetch_from:
# custom_marketplace_order.platform`, populated automatically once the first
# field is set and the document is saved/inserted - confirmed to fire on a
# purely server-side `.insert()`/`.save()`, so no separate assignment is
# needed for it).
fixtures = [
	# #322: the four platform roles (fixtures/role.json). The doctype permission rows that
	# use them ship in each doctype's JSON.
	{
		"dt": "Role",
		"filters": [["name", "in", ["Talabat User", "Noon User", "Shopify User"]]],
	},
	{
		"dt": "Property Setter",
		"filters": [
			[
				"name",
				"in",
				[
					"Sales Order Item-rate-precision",
					"Sales Order Item-price_list_rate-precision",
					# #582: the same precision on the rows a Sales Order is delivered and billed through, or the
					# mapper rounds 18.376667 to 18.38 and the note/invoice amount drifts a cent from the order.
					"Delivery Note Item-rate-precision",
					"Delivery Note Item-price_list_rate-precision",
					"Sales Invoice Item-rate-precision",
					"Sales Invoice Item-price_list_rate-precision",
					"Sales Order-contact_mobile-read_only",
					"Sales Order-contact_mobile-allow_on_submit",
					# AWB / Carrier on the Delivery Note: relabelled native lr_no / transporter, and
					# moved (field_order) into the Shipping section (Custom Field), not collapsed.
					# Form layout: field_order also moves six native sections into the collapsed
					# "More" section (Custom Field below); per_installed / per_returned lose their
					# "saved only" depends_on so a new note and a saved note show the same fields.
					"Delivery Note-lr_no-label",
					"Delivery Note-transporter-label",
					# Carrier as a list column (coloured pill, public/js/delivery_note_list.js)
					"Delivery Note-transporter-in_list_view",
					"Delivery Note-main-field_order",
					"Delivery Note-per_installed-depends_on",
					"Delivery Note-per_returned-depends_on",
					# #498: employees see the stage (Workflow State), never the native Draft/Submitted status.
					"Delivery Note-status-in_list_view",
					"Delivery Note-status-in_standard_filter",
					"Delivery Note-status-hidden",
					# A Noon note has no Shipping Rule (integrations/noon/delivery_note_shipment.py clears it).
					"Delivery Note-shipping_rule-depends_on",
					# Platform naming series (services/platform_naming.py). The options keep ERPNext's own
					# series FIRST (the first option is the default series). The Sales Order name equals the
					# setter prod already has, so migrate replaces its value instead of adding a second setter.
					"Sales Order-naming_series-options",
					"Delivery Note-naming_series-options",
					"Sales Invoice-naming_series-options",
				],
			]
		],
	},
	{
		"dt": "Notification",
		"filters": [["name", "in", ["Refund Detected on Marketplace Order"]]],
	},
	{
		"dt": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"Sales Order-custom_marketplace_order",
					"Sales Order-custom_marketplace_platform",
					"Sales Order-custom_marketplace_external_order_id",
					"Sales Order-custom_marketplace_order_tab",
					"Sales Order-custom_marketplace_order_html",
					"Sales Order-custom_shipping_status_summary",
					"Sales Order-custom_earliest_delivery_date",
					"Sales Order-custom_order_stage",
					"Sales Order-custom_payment_display",
					"Sales Order-custom_needs_attention",
					"Sales Order-custom_attention_reason",
					"Sales Order-custom_returned",
					"Payment Entry-custom_marketplace_order",
					"Payment Entry-custom_marketplace_transaction_id",
					# #374: the Item form's Marketplace Listings tab (stores nothing on Item)
					"Item-custom_marketplace_listings_tab",
					"Item-custom_marketplace_listings_html",
					"Delivery Note-workflow_state",
					"Delivery Note-custom_more_section",
					"Delivery Note-custom_shipping_section",
					"Delivery Note-custom_integration_status",
					"Delivery Note-custom_shipping_status",
					"Delivery Note-custom_carrier_delivery_id",
					"Delivery Note-custom_carrier_reference",
					"Delivery Note-custom_shipping_status_column",
					"Delivery Note-custom_shipping_column",
					"Delivery Note-custom_cod_amount",
					"Delivery Note-custom_cod_confirmed",
					"Delivery Note-custom_cod_typed",
					"Delivery Note-custom_bosta_city",
					"Delivery Note-custom_bosta_city_name",
					"Delivery Note-custom_shipping_label",
					"Delivery Note-custom_add_customer_note",
					"Delivery Note-custom_last_sync_at",
					"Delivery Note-custom_bosta_last_event_at",
					"Delivery Note-custom_shipment_requested_by",
					"Delivery Note-custom_actual_shipping_cost",
					"Delivery Note-custom_actual_cost_received_on",
					"Delivery Note-custom_return_source",
					"Delivery Note-custom_returned_cod",
					# #571: the damaged or missing goods of a return note, and its "inspection finished" lock
					"Delivery Note-custom_damaged_goods",
					"Delivery Note-custom_inspection_closed",
					"Delivery Note-custom_inspection_closed_on",
					"Journal Entry-custom_return_delivery_note",
					# #572: the refund of a return note (marker, freed payments), the amount not refunded, and a dismissed refund
					"Delivery Note-custom_refund_declined",
					"Payment Entry-custom_return_delivery_note",
					"Payment Entry-custom_linked_payments",
					"Journal Entry-custom_return_sales_order",
					"Delivery Note-custom_last_integration_error",
					"Delivery Note-custom_carrier_request_snapshot",
					"Delivery Note-custom_noon_generate_awb",
					"Delivery Note-custom_noon_invoice_uploaded_on",
					"Delivery Note Item-custom_noon_item_status",
					# #416: the row-form button of Mark as Out of Stock (hidden until sales_order.js shows it)
					"Sales Order Item-custom_noon_mark_out_of_stock",
					"Integration Request-custom_operation_type",
					"Integration Request-custom_result",
					"Integration Request-custom_external_reference",
					"Integration Request-custom_delivery_id",
					"Integration Request-custom_attempt_no",
					"Integration Request-custom_completed_at",
					"Integration Request-custom_http_status",
					"Integration Request-custom_error_code",
					"Integration Request-custom_correlation_id",
					"Integration Request-custom_dedupe_key",
				],
			]
		],
	},
	# #139: the Shopify Reconciliation dashboard's Script Reports (Order Import
	# failures, and the reconciliation summary that replaced the dashboard's
	# original 5 Number Cards with one date-filterable report) ship as native
	# Script Reports instead of a hand-built custom Page or Number Cards - see
	# marketplace_integrations/report/shopify_order_import_failures/ and
	# .../report/shopify_reconciliation_summary/, both of which call the same
	# services/shopify_reconciliation.py query functions this dashboard has
	# always used, so there is one source of truth for each query, not
	# multiple implementations that could drift. Section 1 (catalog sweeps)
	# is not reproduced here at all - the Workspace links straight to the
	# existing "Marketplace Shopify Catalog Mapping" page instead. The
	# dashboard's original "Shopify Refund Evidence Gaps" and general-purpose
	# "Shopify Refunded Orders" Script Reports were later removed as redundant
	# with the Reconciliation Summary's Total Refunded Amount metric, replaced
	# by a "Show Refunded Orders" quick filter button on the Marketplace Order
	# list view (marketplace_integrations/doctype/marketplace_order/
	# marketplace_order_list.js) instead of a Script Report. The dashboard's
	# "Shopify Reconciliation" Workspace itself ships as a module file
	# (marketplace_integrations/workspace/shopify_reconciliation/), not a
	# fixture - frappe's migrate-time orphan-entity sweep
	# (frappe.model.sync.remove_orphan_entities) deletes any public Workspace
	# with no matching on-disk .../workspace/<name>/<name>.json file, which a
	# fixtures/workspace.json entry can't satisfy. Script Reports follow the
	# same app-level-folder convention as doctype/ and page/ - every
	# report/<name>/<name>.json under the module is synced automatically by
	# bench migrate, no fixtures/hooks.py wiring needed. There is no longer a
	# "Number Card" fixtures entry: the 5 Number Cards this dashboard used to
	# ship (Shopify Catalog Push Errors, Shopify Inventory Sync Errors,
	# Shopify Webhook Deliveries: Error/Exhausted Retries, Marketplace
	# Orders: Sync Error) are superseded by the "Shopify Reconciliation
	# Summary" report above, which reproduces their exact filter logic as its
	# first 5 (date-filter-independent, current-state) metric rows.
]

# Request Events
# ----------------
before_request = [
	"marketplace_integrations.api.request.normalize_talabat_webhook_authorization",
]
# after_request = ["marketplace_integrations.utils.after_request"]

# Job Events
# ----------
# before_job = ["marketplace_integrations.utils.before_job"]
# after_job = ["marketplace_integrations.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"marketplace_integrations.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
