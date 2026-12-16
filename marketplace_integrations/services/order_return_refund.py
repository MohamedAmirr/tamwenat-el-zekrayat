# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Refund of returned goods and closing of a returned Shopify order (#572, epic #574): case A, the customer never
received the order (no submitted Sales Invoice; the payment is still an advance on the Sales Order). Case B (#573): a
submitted non-return Sales Invoice bills the order (delivered, then returned): ``refund_invoiced_return`` drafts the
refund of the Credit Note that the auto invoice script makes, instead of the case A refund; ``settle_returned_order``
then runs the same conditions but no advance and no "amount not refunded" rule, and does not close the order while a
submitted return note has no Credit Note. A case B refund keeps ``reference_no`` empty, so ``order_of_refund`` (the
marker note's Sales Order) is the link every lookup uses for both cases.

``process_returned_note`` (one queued job per inspected return Delivery Note, queued after the commit by the Delivery
Note ``on_submit`` hook ``on_submit`` below or by ``order_return_inspection.after_inspection`` for a draft closed by
"Finish inspection") runs as Administrator, takes the Sales Order row lock first, never raises into the submit, and
ends with ``settle_returned_order``:

* ``refund_returned_goods``: ONE draft Pay Payment Entry for the value of the SOUND items of the note (the sum of the
  ``amount`` of its rows with a NEGATIVE quantity: a row with quantity 0 can carry an amount after a reload), never more
  than the customer paid, marked with ``Payment Entry.custom_return_delivery_note``, for Accounts to finish (Mode of
  Payment and the paying account are only defaults taken from the customer's payment). It is built by
  ``order_refund.insert_refund_draft``, the builder Cancel Order's refund uses too. Nothing is drafted for an order
  nobody paid, for a note whose refund was dismissed (``Delivery Note.custom_refund_declined``), for an order with a
  submitted Sales Invoice (case B), when the sound value is 0, or when a refund of ANOTHER note of the order exists (a
  Comment on the Sales Order says to refund that return by hand).
* Accounts submits the draft: ``order_refund.link_on_submit`` frees the order's Receive entries and reconciles them
  against the refund for its own amount only (``link_partial_on_submit``). The Payment Entry ``on_submit`` hook
  ``on_refund_submit`` then queues ``run_refund_submitted_job``, which calls ``settle_returned_order``.
* Accounts deletes the draft: ``on_refund_trash`` marks the return note ``custom_refund_declined`` and queues settle.
  A note cancelled by the keeper has its draft refund deleted by ``on_cancel`` (no decline then).
* ``settle_returned_order``: when the order is fully returned (the Returned flag), no refund draft waits: free the
  payments the order still holds as an advance (all goods damaged, or the draft was deleted), book the amount of the
  payment that was not refunded per the Marketplace Account setting, then close the Sales Order. Idempotent.

Telling Shopify (#572 point h2, #573 point f; decided 2026-12-16, "record only") goes through ``h2_shopify_seam``, the
one place that calls it: after a refund Payment Entry with the marker is submitted, ``marketplace_outbound.
record_shopify_refund`` records the refund on the Shopify order (``refundCreate`` with no transactions: no money moves
on Shopify), once per Payment Entry; and just before ``settle_returned_order`` closes a fully returned order, the Shopify
cancel step of Cancel Order (``order_cancel._cancel_on_platform``) runs. Neither failure stops settle or the close: each
adds a Comment on the Sales Order and an Error ``Order Action`` row that Needs Attention lists. Only Shopify orders.

Permissions and ``ignore_permissions``: the draft insert (``order_refund.insert_refund_draft``) and the ToDo are as in
Cancel Order (see ``order_refund``); the job acts on documents the keeper's own right to submit the return note (or
Accounts' to submit or delete the refund) set going, never on a client's request; every amount is read from the
database. The Journal Entry of the amount not refunded and the deletion of a refund draft of a cancelled note are made
with ``ignore_permissions`` for the same reason: the keeper (Stock User) and the job have no accounts role, and the
paths run only after the Delivery Note submit/cancel permission was checked.
"""

import json

import frappe
from frappe import _
from frappe.utils import cint, escape_html, flt, getdate

from marketplace_integrations.marketplace_integrations.doctype.marketplace_account.marketplace_account import (
	LEAVE_AS_CREDIT,
	unrefunded_account_problem,
)
from marketplace_integrations.services import marketplace_outbound as outbound
from marketplace_integrations.services import (
	order_cancel,
	order_edit,
	order_refund,
	order_return_inspection,
	order_returned,
)

# Shopify's OrderCancelReason for the cancel of a fully returned order (the owner has not chosen another).
SHOPIFY_RETURN_CANCEL_REASON = "OTHER"
MARKER = "custom_return_delivery_note"
LINKED = "custom_linked_payments"
DECLINED = "custom_refund_declined"
ORDER_MARKER = "custom_return_sales_order"
_NOTE_JOB = "order-return|{}"
_SETTLE_JOB = "order-return-settle|{}"
_TOLERANCE = 0.005


# ---------------------------------------------------------------------------
# Marker lookups
# ---------------------------------------------------------------------------


def order_of_refund(refund):
	"""The Sales Order of a refund Payment Entry of returned goods (a document or a row with the marker field), found
	through the marker return note's ``against_sales_order``. A case A refund has ``reference_no`` = the Sales Order but a
	case B refund (#573) has no ``reference_no`` (it must stay empty so ``order_refund.is_refund_entry`` is false), so the
	note is the one link both cases share. ``None`` when there is no marker."""
	note = refund.get(MARKER)
	if not note:
		return None
	return frappe.db.get_value(
		"Delivery Note Item",
		{"parent": note, "parenttype": "Delivery Note", "against_sales_order": ["is", "set"]},
		"against_sales_order",
	)


def notes_of_order(sales_order):
	"""Names of every Delivery Note (any docstatus, returns included) that has a row against the Sales Order."""
	return frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": sales_order, "parenttype": "Delivery Note"},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
		parent_doctype="Delivery Note",
	)


def marker_refunds(sales_order):
	"""The refund Payment Entries (draft or submitted) of returned goods of the order, case A and case B:
	``[{name, docstatus, note}]``. Found by the marker note (see ``order_of_refund``)."""
	notes = notes_of_order(sales_order)
	if not notes:
		return []
	return [
		frappe._dict(name=row.name, docstatus=row.docstatus, note=row.get(MARKER))
		for row in frappe.get_all(
			"Payment Entry",
			filters={
				"payment_type": "Pay",
				"docstatus": ["in", [0, 1]],
				MARKER: ["in", notes],
			},
			fields=["name", "docstatus", MARKER],
			order_by="creation asc",
		)
	]


def refund_of_note(note):
	"""Name of the non-cancelled refund Payment Entry that carries the return note as its marker, else ``None``."""
	names = frappe.get_all(
		"Payment Entry",
		filters={MARKER: note, "docstatus": ["<", 2]},
		pluck="name",
		order_by="creation asc",
		limit_page_length=1,
	)
	return names[0] if names else None


def _has_submitted_invoice(sales_order):
	"""True when a submitted, non-return Sales Invoice bills the order (case B, #573)."""
	parents = frappe.get_all(
		"Sales Invoice Item",
		filters={"sales_order": sales_order, "docstatus": 1, "parenttype": "Sales Invoice"},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
	)
	if not parents:
		return False
	return bool(
		frappe.get_all(
			"Sales Invoice",
			filters={"name": ["in", parents], "docstatus": 1, "is_return": 0},
			pluck="name",
			limit_page_length=1,
		)
	)


def _inspected(row):
	"""A return note that counts: submitted, or a draft closed by ``finish_inspection``."""
	return row.docstatus == 1 or (row.docstatus == 0 and cint(row.get(order_return_inspection.CLOSED)))


def sound_value(note_doc):
	"""The value of the sound goods of a return note: the sum of ``abs(amount)`` of its rows with a NEGATIVE quantity
	(items only, no charge rows). A row with quantity 0 can have an amount after a reload and is skipped. A DRAFT note
	(closed by "Finish inspection") keeps its full rows but every unit is damaged or missing: its sound value is 0."""
	if note_doc.get("docstatus") == 0:
		return 0.0
	precision = order_refund._precision()
	return flt(
		sum(abs(flt(row.amount)) for row in note_doc.get("items") or [] if flt(row.qty) < 0), precision
	)


def _comment_once(sales_order, text):
	"""Add a Comment to the Sales Order unless the same text is already there (a second run adds nothing)."""
	if frappe.db.exists(
		"Comment",
		{
			"reference_doctype": "Sales Order",
			"reference_name": sales_order,
			"comment_type": "Comment",
			"content": text,
		},
	):
		return
	frappe.get_doc("Sales Order", sales_order).add_comment("Comment", text)


# ---------------------------------------------------------------------------
# The queued job
# ---------------------------------------------------------------------------


def on_submit(doc, method=None):
	"""Delivery Note ``on_submit``: queue the refund and closing work of a return note of ONE Shopify order. Never raises."""
	try:
		if order_return_inspection.scope_of(doc):
			queue_note(doc.name, frappe.session.user)
	except Exception:
		frappe.log_error(
			title="Queueing the refund of a return failed", message=f"{doc.name}\n{frappe.get_traceback()}"
		)


def queue_note(note, requested_by):
	"""Queue ``run_note_job`` for the note, after the caller's commit, one at a time per note."""
	frappe.enqueue(
		"marketplace_integrations.services.order_return_refund.run_note_job",
		queue="short",
		timeout=300,
		job_id=_NOTE_JOB.format(note),
		deduplicate=True,
		enqueue_after_commit=True,
		return_note=note,
		requested_by=requested_by,
	)


def run_note_job(return_note, requested_by=None):
	"""The queued entry: act as Administrator (a system job on the evidence of a submitted note, as
	``integrations/bosta/returns.create_returned_draft``), then ``process_returned_note``."""
	frappe.set_user("Administrator")
	process_returned_note(return_note, requested_by)


def process_returned_note(return_note, requested_by=None):
	"""Draft the refund of the note's sound goods when due, then settle the order. Never raises: a failure is rolled back
	and logged. Commits (the job's own transaction); the Sales Order row lock is taken first."""
	try:
		doc = frappe.get_doc("Delivery Note", return_note)
		scope = order_return_inspection.scope_of(doc)
		if not scope:
			return
		sales_order = scope[0]
		# Commit, then lock as the next statement: a concurrent job waits here and then sees this one's work.
		frappe.db.commit()
		frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
		doc.reload()
		if not _inspected(doc):
			frappe.db.commit()
			return
		if _has_submitted_invoice(sales_order):
			refund_invoiced_return(return_note, requested_by or doc.modified_by)
		else:
			refund_returned_goods(return_note, requested_by or doc.modified_by)
		settle_returned_order(sales_order)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="Refund of a returned order failed", message=f"{return_note}\n{frappe.get_traceback()}"
		)


# ---------------------------------------------------------------------------
# The refund draft
# ---------------------------------------------------------------------------


def refund_returned_goods(note, requested_by):
	"""Make the DRAFT refund of the sound goods of the return note ``note`` (a name) and ask Accounts to submit it; return
	its name, or ``None`` when nothing is due or one exists. The caller holds the Sales Order row lock and has checked
	that the note is inspected. Does not commit."""
	doc = frappe.get_doc("Delivery Note", note)
	scope = order_return_inspection.scope_of(doc)
	if not scope or cint(doc.get(DECLINED)):
		return None
	sales_order = scope[0]
	if _has_submitted_invoice(sales_order):
		return None
	existing = marker_refunds(sales_order)
	if any(refund.note == note for refund in existing):
		return None
	if existing:
		_comment_once(sales_order, _("Refund return {0} by hand").format(note))
		return None
	plan = order_refund.refund_plan(sales_order)
	if not plan["entries"] or plan["paid"] <= 0:
		return None
	amount = min(sound_value(doc), plan["paid"])
	if amount <= 0:
		return None

	order = frappe.get_doc("Sales Order", sales_order)
	first = frappe.db.get_value(
		"Payment Entry", plan["entries"][0], ["mode_of_payment", "paid_to"], as_dict=True
	)
	mode = first.mode_of_payment or None
	# The mode's account when it has one for the company (in its currency); else where the payment was received.
	paid_from = order_refund.mode_account(mode, order.company) if mode in plan["modes"] else None
	pay = order_refund.insert_refund_draft(
		order,
		mode_of_payment=mode,
		paid_from=paid_from or first.paid_to,
		paid_to=frappe.db.get_value("Payment Entry", plan["entries"][0], "paid_from"),
		paid_amount=amount,
		remarks=_("Refund of returned goods of Sales Order {0} (return {1}), requested by {2}").format(
			sales_order, note, requested_by
		),
		return_note=note,
	)
	order_refund._ask_accounts(pay.name, sales_order, requested_by)
	frappe.clear_messages()
	return pay.name


# ---------------------------------------------------------------------------
# The refund draft of an invoiced order (case B, #573)
# ---------------------------------------------------------------------------


def credit_note_of(note):
	"""Name of the submitted return Sales Invoice (Credit Note) with an item row whose ``delivery_note`` is the return
	note, else ``None``."""
	parents = frappe.get_all(
		"Sales Invoice Item",
		filters={"delivery_note": note, "docstatus": 1, "parenttype": "Sales Invoice"},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
	)
	if not parents:
		return None
	names = frappe.get_all(
		"Sales Invoice",
		filters={"name": ["in", parents], "docstatus": 1, "is_return": 1},
		pluck="name",
		order_by="creation asc",
		limit_page_length=1,
	)
	return names[0] if names else None


def paying_receive_entry(invoice):
	"""``{mode_of_payment, paid_to}`` of the submitted Receive Payment Entry whose ``references`` hold the invoice (an
	advance moved from the Sales Order to the invoice included), the oldest one; ``None`` when there is none."""
	parents = frappe.get_all(
		"Payment Entry Reference",
		filters={
			"reference_doctype": "Sales Invoice",
			"reference_name": invoice,
			"docstatus": 1,
			"parenttype": "Payment Entry",
		},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
	)
	if not parents:
		return None
	rows = frappe.get_all(
		"Payment Entry",
		filters={"name": ["in", parents], "docstatus": 1, "payment_type": "Receive"},
		fields=["mode_of_payment", "paid_to"],
		order_by="creation asc",
		limit_page_length=1,
	)
	return rows[0] if rows else None


def _ask_accounts_about_order(sales_order, requested_by, text):
	"""One ToDo on the Sales Order per Accounts Manager (native assignment, as ``order_refund._ask_accounts``; the same
	``ignore_permissions`` justification: the job runs after the keeper's right to submit the note was checked)."""
	from frappe.desk.form import assign_to

	users = order_refund.accounts_users()
	if not users:
		return
	assign_to._add(
		{
			"assign_to": users,
			"doctype": "Sales Order",
			"name": sales_order,
			"description": text,
			"assigned_by": requested_by,
		},
		ignore_permissions=True,
	)


def refund_invoiced_return(note, requested_by):
	"""Case B: make the DRAFT refund of the Credit Note of the return note ``note`` (a name) and ask Accounts to submit it;
	return its name or ``None``. The caller holds the Sales Order row lock and has checked that the note is inspected.
	Does not commit.

	* Nothing when the note was declined, has no sound goods (a closed draft: no Credit Note exists), or already has a
	  refund (one draft per note).
	* No Credit Note: a Comment and a ToDo to Accounts on the Sales Order, no draft; the order stays open.
	* Refundable = ``min(abs(Credit Note outstanding), what the customer paid on the original invoice)`` where paid =
	  ``grand_total - outstanding_amount`` of ``return_against``. Nothing negative or nothing paid (cash on delivery not
	  yet remitted): no draft and no Comment.
	* The draft is ERPNext's own ``get_payment_entry("Sales Invoice", credit_note, party_amount=-refundable)``. The amount
	  is NEGATIVE on purpose: a Credit Note's outstanding is negative, and a positive amount makes a references row of
	  +refundable that fails "Allocated Amount cannot be greater than outstanding amount". ERPNext links the entry to the
	  Credit Note on submit (outstanding goes to 0). Mode of Payment and ``paid_from`` are defaults taken from the Receive
	  entry that paid the original invoice; ``reference_no`` stays empty (``order_refund.is_refund_entry`` is then false and
	  ``link_on_submit`` does nothing) except for a Bank account, which ERPNext refuses without one: then the Credit Note's
	  name is used (not a Sales Order, so ``is_refund_entry`` is still false)."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	doc = frappe.get_doc("Delivery Note", note)
	scope = order_return_inspection.scope_of(doc)
	if not scope or cint(doc.get(DECLINED)):
		return None
	sales_order = scope[0]
	if any(refund.note == note for refund in marker_refunds(sales_order)):
		return None
	if sound_value(doc) <= 0:
		return None
	credit_note = credit_note_of(note)
	if not credit_note:
		text = _("No Credit Note was made for return {0}. Make it, then refund by hand.").format(note)
		_comment_once(sales_order, text)
		_ask_accounts_about_order(sales_order, requested_by, text)
		return None
	credit = frappe.db.get_value(
		"Sales Invoice", credit_note, ["outstanding_amount", "return_against", "company"], as_dict=True
	)
	precision = order_refund._precision()
	owed = -flt(credit.outstanding_amount)
	if owed <= _TOLERANCE or not credit.return_against:
		return None
	original = frappe.db.get_value(
		"Sales Invoice", credit.return_against, ["grand_total", "outstanding_amount"], as_dict=True
	)
	paid = flt(flt(original.grand_total) - flt(original.outstanding_amount), precision)
	# What the order's other refunds (draft or submitted, of other notes) already give back is not paid any more.
	paid = flt(
		paid
		- sum(
			flt(frappe.db.get_value("Payment Entry", refund.name, "paid_amount"))
			for refund in marker_refunds(sales_order)
			if refund.note != note
		),
		precision,
	)
	refundable = flt(min(owed, paid), precision)
	if refundable <= 0:
		return None

	pay = get_payment_entry("Sales Invoice", credit_note, party_amount=-refundable)
	paying = paying_receive_entry(credit.return_against)
	mode = paying.mode_of_payment if paying else None
	if mode:
		pay.mode_of_payment = mode
		account = order_refund.mode_account(mode, credit.company) or (paying.paid_to if paying else None)
	else:
		account = paying.paid_to if paying else None
	if account:
		pay.paid_from = account
		currency, account_type = frappe.db.get_value("Account", account, ["account_currency", "account_type"])
		pay.paid_from_account_currency = currency
		pay.paid_from_account_type = account_type or ""
	if frappe.db.get_value("Account", pay.paid_from, "account_type") == "Bank":
		pay.reference_no = credit_note
	pay.set(MARKER, note)
	pay.custom_remarks = 1
	pay.remarks = _("Refund of returned goods of Credit Note {0} (return {1}), requested by {2}").format(
		credit_note, note, requested_by
	)
	pay.insert(ignore_permissions=True)
	order_refund._ask_accounts(pay.name, sales_order, requested_by)
	frappe.clear_messages()
	return pay.name


# ---------------------------------------------------------------------------
# Settle
# ---------------------------------------------------------------------------


def h2_shopify_seam(sales_order, payment_entry=None, closing=False):
	"""The one place where "tell Shopify" is called (#572 h2, #573 f). Does nothing for an order that is not a Shopify
	order (other platforms, no Marketplace Order). Never raises: a Shopify failure must not stop settle or the close.

	* ``payment_entry``: a refund of returned goods was submitted; record it on Shopify (once per Payment Entry, see
	  ``marketplace_outbound.record_shopify_refund``). COMMITS, and makes an HTTP call: run it with no row lock held.
	* ``closing``: ``settle_returned_order`` is about to close a fully returned order; run the Shopify cancel step of
	  Cancel Order (``order_cancel._cancel_on_platform``), which must be confirmed before the close, but only for an
	  order that is neither fulfilled on Shopify nor billed (otherwise a Comment explains and nothing is asked). When
	  Shopify refuses or has not confirmed it, the order is closed anyway (the ERPNext side is done), a Comment says why
	  and the order shows in Needs Attention until Shopify reports it cancelled. The cancel COMMITS
	  (``request_platform_cancel``).

	Returns True when it made a Shopify call or decided about one (so the caller must re-lock and re-check), False when it
	did nothing.
	"""
	if not order_edit.is_shopify_order(
		frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")
	):
		return False
	if payment_entry:
		_record_refund_on_shopify(sales_order, payment_entry)
	if closing:
		_cancel_returned_order_on_shopify(sales_order)
	return True


def _record_refund_on_shopify(sales_order, payment_entry):
	try:
		outbound.record_shopify_refund(sales_order, payment_entry)
	except Exception as exc:
		# ``record_shopify_refund`` committed before the call and committed its own Error row, so the rollback only
		# discards what it left uncommitted after that. The seam runs with nothing else pending (the caller committed).
		frappe.db.rollback()
		frappe.log_error(
			title="Recording a refund of returned goods on Shopify failed",
			message=f"{sales_order} {payment_entry}\n{frappe.get_traceback()}",
		)
		reason = order_cancel._plain(exc)
		frappe.clear_messages()
		_comment_once(
			sales_order,
			_("Shopify was not told about refund {0}: {1}").format(payment_entry, escape_html(reason)),
		)


def shopify_cancel_skip_reason(sales_order):
	"""Plain translated reason why Shopify is not asked to cancel the returned order, else ``None`` (worth trying): the
	order is fulfilled on Shopify (any line with fulfilled units), or it is billed (a Sales Invoice, or ``per_billed``)."""
	from marketplace_integrations.integrations.shopify.order_reconciliation import fulfillment_started

	order = frappe.get_doc(
		"Marketplace Order", frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")
	)
	if any(fulfillment_started(item) is True for item in order.items or []):
		return _("it is fulfilled on Shopify")
	if _has_submitted_invoice(sales_order) or flt(frappe.db.get_value("Sales Order", sales_order, "per_billed")) > 0:
		return _("it is already billed")
	return None


def _cancel_returned_order_on_shopify(sales_order):
	skip = shopify_cancel_skip_reason(sales_order)
	if skip:
		# Not a problem to chase: the merchant decides on Shopify. No Needs Attention row.
		_comment_once(
			sales_order,
			_(
				"This order was closed in ERPNext, but Shopify was not asked to cancel it because {0}. "
				"Cancel it on Shopify yourself or leave it as it is."
			).format(skip),
		)
		return
	try:
		order_cancel._cancel_on_platform(
			sales_order,
			SHOPIFY_RETURN_CANCEL_REASON,
			require_confirmed=True,
			pending_message=_(
				"Shopify has not confirmed the cancellation yet. It is listed in Needs Attention until Shopify "
				"reports the order cancelled."
			),
		)
	except Exception as exc:
		# The cancel commits what it did (request_platform_cancel), so this only discards what was left uncommitted
		# after that; the caller committed its bookings before the call. The Comment and Error row below come after.
		frappe.db.rollback()
		if not isinstance(exc, (order_cancel.Stopped, frappe.ValidationError, frappe.PermissionError)):
			frappe.log_error(
				title="Cancelling a returned order on Shopify failed",
				message=f"{sales_order}\n{frappe.get_traceback()}",
			)
		reason = order_cancel._plain(exc)
		frappe.clear_messages()
		_comment_once(
			sales_order,
			_(
				"Shopify did not cancel this returned order, so it still needs handling on Shopify: {0}"
			).format(escape_html(reason)),
		)
		outbound.log_returned_cancel_refused(sales_order, reason)


def queue_refund_retry(payment_entry):
	"""Queue the Shopify record of a submitted refund of returned goods again (the Needs Attention Retry). Safe to
	repeat: the call is idempotent and once-only. Returns the Sales Order. Raises when the Payment Entry is not such a
	refund, or was recorded already. The job runs as Administrator (``run_refund_submitted_job``)."""
	refund = frappe.db.get_value(
		"Payment Entry",
		payment_entry,
		["docstatus", "payment_type", MARKER, outbound.REFUND_RECORDED_MARKER],
		as_dict=True,
	)
	if not refund or refund.docstatus != 1 or refund.payment_type != "Pay" or not refund.get(MARKER):
		frappe.throw(_("Payment Entry {0} is not a submitted refund of returned goods.").format(payment_entry))
	if refund.get(outbound.REFUND_RECORDED_MARKER):
		frappe.throw(_("Refund {0} is already recorded on Shopify.").format(payment_entry))
	sales_order = order_of_refund(refund)
	if not sales_order or not order_edit.is_shopify_order(
		frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")
	):
		frappe.throw(_("Payment Entry {0} does not belong to a Shopify order.").format(payment_entry))
	frappe.enqueue(
		"marketplace_integrations.services.order_return_refund.run_refund_submitted_job",
		queue="short",
		timeout=300,
		job_id=_SETTLE_JOB.format(payment_entry),
		deduplicate=True,
		enqueue_after_commit=True,
		payment_entry=payment_entry,
		sales_order=sales_order,
	)
	return sales_order


def on_refund_submit(doc, method=None):
	"""Payment Entry ``on_submit``: after the commit, tell Shopify and settle the order of a refund of returned
	goods. Never raises."""
	if not doc.get(MARKER) or doc.payment_type != "Pay":
		return
	try:
		sales_order = order_of_refund(doc)
		if not sales_order:
			return
		frappe.enqueue(
			"marketplace_integrations.services.order_return_refund.run_refund_submitted_job",
			queue="short",
			timeout=300,
			job_id=_SETTLE_JOB.format(doc.name),
			deduplicate=True,
			enqueue_after_commit=True,
			payment_entry=doc.name,
			sales_order=sales_order,
		)
	except Exception:
		frappe.log_error(
			title="Queueing the settling of a returned order failed",
			message=f"{doc.name}\n{frappe.get_traceback()}",
		)


def on_refund_trash(doc, method=None):
	"""Payment Entry ``on_trash``: Accounts deleted the DRAFT refund of a return note. Mark the note
	``custom_refund_declined`` (direct write, no hooks) so no draft is made again, and queue settle after the commit (its
	"no draft waits" rule is now true). A draft deleted because its note was cancelled changes nothing. Never raises."""
	note = doc.get(MARKER)
	if not note or doc.docstatus != 0:
		return
	try:
		row = frappe.db.get_value(
			"Delivery Note", note, ["docstatus", order_return_inspection.CLOSED], as_dict=True
		)
		if not row or not _inspected(row):
			return
		frappe.db.set_value("Delivery Note", note, DECLINED, 1, update_modified=False)
		sales_order = order_of_refund(doc)
		if sales_order:
			queue_settle(sales_order)
	except Exception:
		frappe.log_error(
			title="Dismissing the refund of a return failed", message=f"{doc.name}\n{frappe.get_traceback()}"
		)


def queue_settle(sales_order):
	frappe.enqueue(
		"marketplace_integrations.services.order_return_refund.run_settle_job",
		queue="short",
		timeout=300,
		job_id=_SETTLE_JOB.format(sales_order),
		deduplicate=True,
		enqueue_after_commit=True,
		sales_order=sales_order,
	)


def run_refund_submitted_job(payment_entry, sales_order):
	"""The queued step after a refund of returned goods was submitted: the Shopify refund (h2), then settle."""
	frappe.set_user("Administrator")
	_settle_in_job(sales_order, payment_entry)


def run_settle_job(sales_order):
	frappe.set_user("Administrator")
	_settle_in_job(sales_order)


def _settle_in_job(sales_order, payment_entry=None):
	try:
		frappe.db.commit()
		if payment_entry:
			# Before the row lock: it makes an HTTP call and never raises.
			h2_shopify_seam(sales_order, payment_entry=payment_entry)
			frappe.db.commit()
		frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
		settle_returned_order(sales_order)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="Settling a returned order failed", message=f"{sales_order}\n{frappe.get_traceback()}"
		)


def linked_payments(sales_order):
	"""Names of the Receive entries that the SUBMITTED refunds of returned goods of the order freed
	(``custom_linked_payments``)."""
	names = []
	for refund in marker_refunds(sales_order):
		if refund.docstatus != 1:
			continue
		for entry in json.loads(frappe.db.get_value("Payment Entry", refund.name, LINKED) or "[]"):
			if entry not in names:
				names.append(entry)
	return names


def settle_returned_order(sales_order):
	"""Book the part of the payment that was not refunded, then close the Sales Order. Does nothing unless the order is
	submitted, not Closed, fully returned (the Returned flag) and without a waiting refund draft
	(``_blocked_from_closing``). When the order still holds a payment as an advance (nothing refunded, or a deleted
	draft) the payments are freed first (``free_remaining_advance``) and read as the amount not refunded. Returns True
	when it closed the order. Takes the row lock first.

	Order of work for a Shopify order: bookings, commit, Shopify cancel (``h2_shopify_seam(closing=True)``, which COMMITS
	and makes an HTTP call), lock again, every guard re-checked, close. The bookings come first and are committed, so a
	failed booking never leaves the order cancelled on Shopify, and an order that Shopify cancelled but that is not closed
	here (a guard no longer holds) already has its bookings; the inbound sync cannot close it without them
	(``hold_close_for_returned_settle``). Both bookings are idempotent, so a later settle repeats them harmlessly. Another
	platform's order has no commit in the middle: bookings and close are one transaction. False when a guard does not
	hold (before or after the cancel), or the cancel's refresh already closed the order."""
	frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
	if _blocked_from_closing(sales_order):
		return False
	if not _has_submitted_invoice(sales_order):
		advance = frappe.db.get_value("Sales Order", sales_order, "advance_paid")
		freed = free_remaining_advance(sales_order) if abs(flt(advance)) > _TOLERANCE else []
		book_unrefunded(sales_order, freed)
	if order_edit.is_shopify_order(frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")):
		frappe.db.commit()  # the bookings stand whatever the cancel does
		h2_shopify_seam(sales_order, closing=True)
		frappe.db.commit()
		frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
		if _blocked_from_closing(sales_order):
			return False
	frappe.get_doc("Sales Order", sales_order).update_status("Closed")
	return True


def close_held_by_settle(sales_order):
	"""True when the inbound sync must not close this returned order itself: it is submitted, not Closed, flagged
	Returned, and ``settle_returned_order`` is not allowed to close it yet (a refund draft waits, a refund is owed by hand
	or unlinked, a Credit Note is missing). Settle closes it once that is resolved; closing it earlier would skip the
	bookings."""
	row = frappe.db.get_value(
		"Sales Order", sales_order, ["docstatus", "status", "custom_returned"], as_dict=True
	)
	if not row or row.docstatus != 1 or row.status == "Closed" or not cint(row.custom_returned):
		return False
	return _blocked_from_closing(sales_order)


def _blocked_from_closing(sales_order):
	"""True when ``settle_returned_order`` must not book or close the order now: it is not submitted, already Closed, not
	fully returned (the Returned flag), a refund draft waits, or (case B) a submitted return note has no Credit Note, or
	(case A) a return note is owed a refund by hand or a submitted refund was not linked to the payments yet."""
	row = frappe.db.get_value("Sales Order", sales_order, ["docstatus", "status"], as_dict=True)
	if not row or row.docstatus != 1 or row.status == "Closed":
		return True
	if order_returned.recompute(sales_order) != 1:
		return True
	if any(refund.docstatus == 0 for refund in marker_refunds(sales_order)):
		return True
	# An invoiced order (case B) has no amount-not-refunded rule: the invoice already holds the revenue.
	if _has_submitted_invoice(sales_order):
		# A submitted return note without a Credit Note leaves the order open (the Comment on the order says why).
		return any(
			frappe.db.get_value("Delivery Note", note, "docstatus") == 1 and not credit_note_of(note)
			for note in order_return_inspection.counted_return_notes(sales_order)
		)
	# The money owed for a note that Accounts must still refund by hand (a second return note, "Refund return {0} by
	# hand") is not "not refunded": nothing is booked and the order is not closed until that note has a refund or was
	# declined. A submitted refund that was not linked to the payments yet is not booked against either.
	return _owed_by_hand(sales_order) or _unlinked_submitted_refund(sales_order)


def _owed_by_hand(sales_order):
	"""True when an inspected submitted return note of the order has sound goods, no refund and was not declined, while
	ANOTHER note of the order has a refund: that note is the "Refund return {0} by hand" one (``refund_returned_goods``
	drafts one refund per order). An order with no refund at all (nobody paid) has no such note."""
	refunds = marker_refunds(sales_order)
	if not refunds:
		return False
	refunded = {refund.note for refund in refunds}
	for name in order_return_inspection.counted_return_notes(sales_order):
		if name in refunded:
			continue
		note = frappe.get_doc("Delivery Note", name)
		if note.docstatus == 1 and not cint(note.get(DECLINED)) and sound_value(note) > 0:
			return True
	return False


def _unlinked_submitted_refund(sales_order):
	"""True when a submitted refund of the order has no ``custom_linked_payments`` (its link to the payments did not run)."""
	return any(
		refund.docstatus == 1
		and not json.loads(frappe.db.get_value("Payment Entry", refund.name, LINKED) or "[]")
		for refund in marker_refunds(sales_order)
	)


def free_remaining_advance(sales_order):
	"""The order is fully returned, no refund draft waits, and it still holds a payment as an advance (every unit was
	damaged so nothing was refunded, or Accounts deleted the draft): free its Receive entries from the Sales Order, whole
	entries as ``order_refund.link_partial_on_submit`` does (same conflict checks), so the customer's payment becomes an
	unallocated credit that ``book_unrefunded`` reads. Returns the names of the freed entries. A second call finds no
	advance and frees nothing. Does not commit."""
	entries = order_refund.refund_entries(sales_order)
	if not entries:
		return []
	order_refund._refuse_conflicting_documents(sales_order, entries)
	order_refund._free_payments(sales_order, entries)
	frappe.clear_messages()
	return entries


def journal_of_order(sales_order):
	"""Name of the non-cancelled Journal Entry that booked the amount not refunded of the order, else ``None``."""
	names = frappe.get_all(
		"Journal Entry",
		filters={ORDER_MARKER: sales_order, "docstatus": ["<", 2]},
		pluck="name",
		limit_page_length=1,
	)
	return names[0] if names else None


def book_unrefunded(sales_order, extra_entries=()):
	"""Book the unallocated part of the payments the order's submitted refunds freed, per the Marketplace Account
	setting: nothing for "Leave as customer credit"; otherwise ONE submitted Journal Entry (debit the customer, credit the
	chosen account) reconciled against those payments, marked with ``custom_return_sales_order`` (a second call finds the
	marker). Returns its name, or ``None`` when nothing was booked. See the module docstring for
	``ignore_permissions``."""
	account = order_return_inspection.shopify_account_of(sales_order)
	if not account:
		return None
	values = frappe.db.get_value(
		"Marketplace Account",
		account,
		["returned_unrefunded_treatment", "erpnext_unrefunded_account"],
		as_dict=True,
	)
	treatment = values.returned_unrefunded_treatment or LEAVE_AS_CREDIT
	if treatment == LEAVE_AS_CREDIT:
		return None
	existing = journal_of_order(sales_order)
	if existing:
		return existing
	precision = order_refund._precision()
	left = {}
	entries = linked_payments(sales_order)
	entries += [entry for entry in extra_entries if entry not in entries]
	for entry in entries:
		unallocated = flt(frappe.db.get_value("Payment Entry", entry, "unallocated_amount"), precision)
		if unallocated > _TOLERANCE:
			receivable = frappe.db.get_value("Payment Entry", entry, "paid_from")
			left.setdefault(receivable, []).append((entry, unallocated))
	if not left:
		return None
	order = frappe.db.get_value("Sales Order", sales_order, ["company", "customer"], as_dict=True)
	if not values.erpnext_unrefunded_account:
		frappe.throw(_("Set the account for the amount not refunded ({0}).").format(_(treatment)))
	problem = unrefunded_account_problem(values.erpnext_unrefunded_account, order.company, treatment)
	if problem:
		frappe.throw(problem)

	total = flt(sum(amount for entries in left.values() for _entry, amount in entries), precision)
	journal = frappe.new_doc("Journal Entry")
	journal.company = order.company
	journal.posting_date = getdate()
	journal.voucher_type = "Journal Entry"
	journal.user_remark = _("Amount of the payment of Sales Order {0} that was not refunded ({1})").format(
		sales_order, _(treatment)
	)
	journal.set(ORDER_MARKER, sales_order)
	for receivable, entries in left.items():
		journal.append(
			"accounts",
			{
				"account": receivable,
				"party_type": "Customer",
				"party": order.customer,
				"debit_in_account_currency": flt(sum(amount for _entry, amount in entries), precision),
			},
		)
	journal.append(
		"accounts",
		{
			"account": values.erpnext_unrefunded_account,
			"cost_center": frappe.get_cached_value("Company", order.company, "cost_center"),
			"credit_in_account_currency": total,
		},
	)
	journal.flags.ignore_permissions = True
	journal.insert()
	journal.submit()
	# Link the Journal Entry to the payments: the customer's debit and the unallocated payment net to 0.
	marker = frappe._dict(name=journal.name, party=order.customer)
	for receivable, entries in left.items():
		order_refund._link_to_payments(
			marker, [entry for entry, _amount in entries], receivable, order.company
		)
	frappe.clear_messages()
	return journal.name


# ---------------------------------------------------------------------------
# A cancelled return note
# ---------------------------------------------------------------------------


def on_cancel(doc, method=None):
	"""Delivery Note ``on_cancel``: delete the DRAFT refund of the cancelled return note; when the refund is already
	submitted, say so in a Comment on the Sales Order (Accounts handles it). See the module docstring for
	``ignore_permissions``."""
	scope = order_return_inspection.scope_of(doc) if doc.get("is_return") else None
	if not scope:
		return
	sales_order = scope[0]
	for refund in marker_refunds(sales_order):
		if refund.note != doc.name:
			continue
		if refund.docstatus == 0:
			frappe.delete_doc("Payment Entry", refund.name, ignore_permissions=True)
		else:
			_comment_once(
				sales_order,
				_(
					"Return {0} was cancelled but its refund {1} was already submitted. Accounts handles it."
				).format(doc.name, refund.name),
			)
