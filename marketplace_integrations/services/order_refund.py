# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Refund the payment of a paid Shopify order before it is cancelled or closed (#563).

The customer is paid back by hand; the system only records it. The person who presses Cancel Order (a sales user) only
causes a DRAFT refund to exist; Accounts (role ``Accounts Manager``) submits it, and that submit books the ledger:

1. ``refund_order`` (the chain's refund step) creates ONE draft Pay Payment Entry: party = the order's customer,
   ``paid_from`` = the Mode of Payment account, ``paid_amount`` = paid - fee, and ONE deduction row for the fee with a
   NEGATIVE amount (a Pay entry posts a deduction as a debit, so a negative one credits the Return Fee Income Account).
   ERPNext refuses a ``references`` row from a Pay entry to a Receive entry (``validate_reference_documents`` looks for a
   ``customer`` field on the Payment Entry), so there is none; ``reference_no`` + ``custom_marketplace_order`` mark it.
   A rounding difference between what the original entries paid and what the ledger holds (paid 494.21, credited 494:
   positive; paid 493.79, credited 494: negative) is a second deduction of that signed amount to the Company's Round Off
   Account. A gap bigger than the order's own rounding (grand total vs rounded total, plus 0.01) is refused. Only what
   belongs to THIS order is refunded, and a payment that also covers another document is refused (Accounts refunds it).
   A ToDo is assigned to every enabled user with the Accounts Manager role (native assignment: ToDo, share, notification).
2. When Accounts submits the draft, the Payment Entry ``on_submit`` hook (``link_on_submit``) runs as that user:
   ``erpnext.accounts.utils.unlink_ref_doc_from_payment_entries(sales_order)`` frees the original Receive entries (they
   stay submitted; it shows messages, cleared here, and does not update ``advance_paid``, so ``set_total_advance_paid``
   follows), then ERPNext's Payment Reconciliation (``allocate_entries`` + ``reconcile``, the native Payment-to-Payment
   link) allocates each Receive entry against the Pay entry: the original entry's unallocated amount goes to 0 and the
   party's payment ledger nets to 0. If anything fails the exception stops the submit (the draft stays a draft).

Permissions: the caller (``api/marketplace_outbound``) has checked ``cancel`` on the Sales Order and ``write`` on the
Marketplace Order; that is the authorization. Only the DRAFT insert skips the permission check
(``ignore_permissions``); the session user is never switched, so the draft is owned by the requester (also named in
the remarks). The currency and type of both accounts are set on the draft from the Account rows so ERPNext's
``get_account_details`` (which calls ``frappe.has_permission("Payment Entry", throw=True)``, not covered by
``ignore_permissions``) is never reached. Submitting is never elevated. The amounts are computed here from the database, never taken from the client except the
Mode of Payment and the fee, which are checked.
"""

import json
import math

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from marketplace_integrations.marketplace_integrations.doctype.marketplace_account.marketplace_account import (
	return_fee_account_problem,
)

ACCOUNTS_ROLE = "Accounts Manager"


def _precision():
	return cint(frappe.get_precision("Payment Entry", "paid_amount")) or 2


def accounts_users():
	"""Enabled users who hold the Accounts Manager role (the people asked to submit a refund draft)."""
	holders = frappe.get_all(
		"Has Role", filters={"role": ACCOUNTS_ROLE, "parenttype": "User"}, pluck="parent"
	)
	if not holders:
		return []
	return frappe.get_all(
		"User",
		filters={"name": ["in", holders], "enabled": 1, "user_type": "System User"},
		pluck="name",
		order_by="name asc",
	)


def refund_entries(sales_order):
	"""Names of the submitted Receive Payment Entries allocated to the Sales Order."""
	parents = frappe.get_all(
		"Payment Entry Reference",
		filters={
			"reference_doctype": "Sales Order",
			"reference_name": sales_order,
			"docstatus": 1,
			"parenttype": "Payment Entry",
		},
		pluck="parent",
	)
	if not parents:
		return []
	return frappe.get_all(
		"Payment Entry",
		filters={"name": ["in", list(set(parents))], "docstatus": 1, "payment_type": "Receive"},
		pluck="name",
		order_by="creation asc",
	)


def _allocations(entry, sales_order):
	"""``(to this order, to anything else)`` allocated by one entry."""
	rows = frappe.get_all(
		"Payment Entry Reference",
		filters={"parent": entry, "parenttype": "Payment Entry"},
		fields=["reference_doctype", "reference_name", "allocated_amount"],
	)
	mine = sum(
		flt(row.allocated_amount)
		for row in rows
		if row.reference_doctype == "Sales Order" and row.reference_name == sales_order
	)
	return mine, sum(flt(row.allocated_amount) for row in rows) - mine


def _entry_paid(entry, sales_order):
	"""What one entry paid for THIS order: its ``paid_amount`` less what it allocated to any other Sales Order or
	document (those allocations stay with their documents)."""
	return (
		flt(frappe.db.get_value("Payment Entry", entry, "paid_amount")) - _allocations(entry, sales_order)[1]
	)


def _entry_credit(entry, sales_order):
	"""What the customer's ledger holds for THIS order on one entry once it is unlinked: the entry's unallocated
	amount plus what it allocated to this order. It differs from ``_entry_paid`` by the entry's own rounding write-off
	(it paid 494.21, the party was credited 494)."""
	return (
		flt(frappe.db.get_value("Payment Entry", entry, "unallocated_amount"))
		+ _allocations(entry, sales_order)[0]
	)


def _company_and_account(sales_order):
	"""``(company, marketplace account doc)`` of the order."""
	company = frappe.db.get_value("Sales Order", sales_order, "company")
	marketplace_order = frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")
	account = frappe.db.get_value("Marketplace Order", marketplace_order, "marketplace_account")
	return company, frappe.get_doc("Marketplace Account", account)


def mode_account(mode_of_payment, company):
	"""The Mode of Payment's account for the company, or None."""
	return frappe.db.get_value(
		"Mode of Payment Account", {"parent": mode_of_payment, "company": company}, "default_account"
	)


def refund_plan(sales_order):
	"""What a refund of this order would pay back: ``{"paid", "entries", "company", "modes"}``. ``paid`` is the sum
	of what the customer paid on the order's submitted Receive entries (not the amount allocated to the order, so a
	494.21 payment is 494.21); ``modes`` are the enabled Modes of Payment with an account for the company."""
	company = frappe.db.get_value("Sales Order", sales_order, "company")
	entries = refund_entries(sales_order)
	paid = flt(sum(_entry_paid(entry, sales_order) for entry in entries), _precision())
	credit = flt(sum(_entry_credit(entry, sales_order) for entry in entries), _precision())
	# Only accounts in the party account's currency (the company currency): the refund is a single-currency entry.
	currency = frappe.get_cached_value("Company", company, "default_currency")
	modes = [
		row.parent
		for row in frappe.get_all(
			"Mode of Payment Account",
			filters={"company": company, "parenttype": "Mode of Payment"},
			fields=["parent", "default_account"],
			order_by="parent asc",
		)
		if row.default_account
		and frappe.db.get_value("Mode of Payment", row.parent, "enabled")
		and frappe.db.get_value("Account", row.default_account, "account_currency") == currency
	]
	return {
		"paid": paid,
		"credit": credit,
		"rounding": flt(paid - credit, _precision()),
		"entries": entries,
		"company": company,
		"modes": modes,
	}


def _linked_journal_entry(sales_order):
	"""Name of a (draft or submitted) Journal Entry that references the Sales Order, or None."""
	rows = frappe.get_all(
		"Journal Entry Account",
		filters={
			"reference_type": "Sales Order",
			"reference_name": sales_order,
			"docstatus": ["<", 2],
			"parenttype": "Journal Entry",
		},
		pluck="parent",
		limit=1,
	)
	return rows[0] if rows else None


def parse_fee(return_fee):
	"""The fee as a number; refuses anything that is not a finite number or is negative."""
	try:
		fee = float(return_fee if return_fee not in (None, "") else 0)
	except TypeError, ValueError:
		frappe.throw(_("The return fee must be a number."))
	if not math.isfinite(fee):
		frappe.throw(_("The return fee must be a number."))
	if fee < 0:
		frappe.throw(_("The return fee cannot be negative."))
	return flt(fee, _precision())


def validate_refund(sales_order, mode_of_payment, return_fee):
	"""Refuse, before any step, a refund that cannot be booked. Returns ``(plan, fee, account_doc)``."""
	fee = parse_fee(return_fee)
	plan = refund_plan(sales_order)
	if not plan["entries"] or plan["paid"] <= 0:
		frappe.throw(
			_(
				"Sales Order {0} has an advance that is not a submitted Payment Entry, so it cannot be refunded here."
			).format(sales_order)
		)
	if fee >= plan["paid"]:
		frappe.throw(_("The return fee must be less than the paid amount."))
	# A payment of another party (not the order's customer) is not refunded here.
	customer = frappe.db.get_value("Sales Order", sales_order, "customer")
	for entry in plan["entries"]:
		if frappe.db.get_value("Payment Entry", entry, "party") != customer:
			frappe.throw(
				_(
					"Payment Entry {0} was made by another party than the customer of this order. Nothing was done."
				).format(entry)
			)
	# A payment that also covers another document is refunded from Accounts, not here.
	if any(_allocations(entry, sales_order)[1] for entry in plan["entries"]):
		frappe.throw(_("This payment also covers another document. Refund it from Accounts."))
	if not accounts_users():
		frappe.throw(
			_(
				"No enabled user has the {0} role, so Accounts cannot be asked to submit the refund. Nothing was done."
			).format(ACCOUNTS_ROLE)
		)
	# unlink_ref_doc_from_payment_entries would silently unlink a Journal Entry that references the order too.
	journal = _linked_journal_entry(sales_order)
	if journal:
		frappe.throw(
			_(
				"Journal Entry {0} is linked to this order. Cancel or unlink it first. Nothing was done."
			).format(journal)
		)
	# The payments may differ from what the ledger holds only by the order's own rounding (Shopify 494.21 against a 494
	# order); a bigger gap is something a person must look at, so nothing is booked.
	totals = frappe.db.get_value("Sales Order", sales_order, ["grand_total", "rounded_total"], as_dict=True)
	allowed = abs(flt(totals.grand_total) - flt(totals.rounded_total)) if flt(totals.rounded_total) else 0
	if abs(plan["rounding"]) > allowed + 0.01:
		frappe.throw(
			_(
				"The payments of Sales Order {0} differ from what the customer's ledger holds by {1}, which is more than the order's rounding. Check them first. Nothing was done."
			).format(sales_order, abs(plan["rounding"]))
		)
	if not mode_of_payment or mode_of_payment not in plan["modes"]:
		frappe.throw(
			_("Mode of Payment {0} has no account for company {1}.").format(
				mode_of_payment or _("(blank)"), plan["company"]
			)
		)
	company, account = _company_and_account(sales_order)
	if fee:
		if not account.get("erpnext_return_fee_account"):
			frappe.throw(
				_("Set the Return Fee Income Account on Marketplace Account {0}.").format(account.name)
			)
		problem = return_fee_account_problem(account.erpnext_return_fee_account, company)
		if problem:
			frappe.throw(problem)
	return plan, fee, account


def existing_refund(sales_order):
	"""``{"submitted": name | None, "draft": name | None}``: the Pay entries already made for this order."""
	rows = frappe.get_all(
		"Payment Entry",
		filters={
			"payment_type": "Pay",
			"docstatus": ["in", [0, 1]],
			"reference_no": sales_order,
			"custom_marketplace_order": frappe.db.get_value(
				"Sales Order", sales_order, "custom_marketplace_order"
			),
		},
		fields=["name", "docstatus"],
		order_by="creation asc",
	)
	return {
		"submitted": next((row.name for row in rows if row.docstatus == 1), None),
		"draft": next((row.name for row in rows if row.docstatus == 0), None),
	}


def refund_draft(sales_order):
	"""Name of the draft refund entry waiting for Accounts, or None."""
	return existing_refund(sales_order)["draft"]


def refund_order(sales_order, mode_of_payment, return_fee):
	"""Create the DRAFT refund of a paid order and ask Accounts to submit it (the caller commits or rolls back).
	Returns the new draft Payment Entry's name, or None when a refund entry (draft or submitted) already exists, so a
	retry makes neither a second draft nor a second ToDo.

	The Sales Order row is locked first, so two presses of Cancel Order (or two workers) serialize: the second one waits
	for the first one's commit, then finds the draft and does nothing."""
	frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
	existing = existing_refund(sales_order)
	if existing["submitted"] or existing["draft"]:
		return None
	plan, fee, account = validate_refund(sales_order, mode_of_payment, return_fee)
	order = frappe.get_doc("Sales Order", sales_order)
	company = order.company
	entries = plan["entries"]
	requester = frappe.session.user

	party_account = frappe.db.get_value("Payment Entry", entries[0], "paid_from")
	precision = _precision()
	# Paid minus what the ledger holds: positive when the payment was credited less (494.21 against 494), negative when
	# more (493.79 against 494). Checked against the order's rounding by validate_refund.
	rounding = plan["rounding"]
	cost_center = frappe.get_cached_value("Company", company, "cost_center")

	deductions = []
	if fee:
		deductions.append(
			{
				"account": account.erpnext_return_fee_account,
				"cost_center": cost_center,
				# A Pay entry debits a deduction, so the negative amount credits the fee income account.
				"amount": -fee,
				"description": _("Return fee of Sales Order {0}").format(order.name),
			}
		)
	if rounding:
		round_off_account, round_off_cost_center = frappe.get_cached_value(
			"Company", company, ["round_off_account", "round_off_cost_center"]
		)
		if not round_off_account:
			frappe.throw(
				_(
					"Company {0} has no Round Off Account, which the refund needs to book the {1} rounding difference of the payment."
				).format(company, abs(rounding))
			)
		deductions.append(
			{
				"account": round_off_account,
				"cost_center": round_off_cost_center or cost_center,
				"amount": rounding,
				"description": _("Rounding difference of Sales Order {0}").format(order.name),
			}
		)
	pay = insert_refund_draft(
		order,
		mode_of_payment=mode_of_payment,
		paid_from=mode_account(mode_of_payment, company),
		paid_to=party_account,
		paid_amount=flt(plan["paid"] - fee, precision),
		remarks=_("Refund of Sales Order {0}, requested by {1}").format(order.name, requester),
		deductions=deductions,
	)
	_ask_accounts(pay.name, order.name, requester)
	frappe.clear_messages()
	return pay.name


def insert_refund_draft(
	order, *, mode_of_payment, paid_from, paid_to, paid_amount, remarks, deductions=(), return_note=None
):
	"""Insert the DRAFT Pay Payment Entry that refunds (part of) the payment of a Shopify order and return the document.
	The one builder behind Cancel Order's ``refund_order`` and the refund of returned goods
	(``order_return_refund.refund_returned_goods``, which passes ``return_note``, the marker of that refund). The caller
	has authorized the refund and computed every amount; only the insert skips the permission check (see the module
	docstring). ``mode_of_payment`` may be blank (Accounts picks one before submitting)."""
	today = getdate()
	pay = frappe.new_doc("Payment Entry")
	pay.payment_type = "Pay"
	pay.company = order.company
	pay.posting_date = today
	pay.reference_no = order.name
	pay.reference_date = today
	pay.party_type = "Customer"
	pay.party = order.customer
	pay.mode_of_payment = mode_of_payment
	pay.paid_from = paid_from
	pay.paid_to = paid_to
	pay.paid_amount = paid_amount
	pay.received_amount = pay.paid_amount
	pay.custom_marketplace_order = order.get("custom_marketplace_order")
	if return_note:
		pay.custom_return_delivery_note = return_note
	# custom_remarks keeps ERPNext's validate from replacing the text with its generated remarks.
	pay.custom_remarks = 1
	pay.remarks = remarks
	for row in deductions:
		pay.append("deductions", row)
	# ERPNext's set_missing_values calls get_account_details (which runs frappe.has_permission("Payment Entry",
	# throw=True), not covered by ignore_permissions) unless the currency and type of both accounts are already set, so
	# they are set here from the Account rows. No user switch: the session stays the requester's, who owns the draft.
	for side, account_name in (("paid_from", pay.paid_from), ("paid_to", pay.paid_to)):
		currency, account_type = frappe.db.get_value(
			"Account", account_name, ["account_currency", "account_type"]
		)
		pay.set(f"{side}_account_currency", currency)
		pay.set(f"{side}_account_type", account_type or "")
	pay.insert(ignore_permissions=True)
	return pay


def _ask_accounts(payment_entry, sales_order, requester):
	"""One ToDo per Accounts Manager user on the draft, through Frappe's native assignment (it also shares the draft
	with the user and sends the assignment notification). ``assign_to._add`` is the non-whitelisted form without the
	document permission check (the sales user has no right on a Payment Entry); it skips a user who already has an open
	ToDo for the draft."""
	from frappe.desk.form import assign_to

	assign_to._add(
		{
			"assign_to": accounts_users(),
			"doctype": "Payment Entry",
			"name": payment_entry,
			"description": _(
				"Submit the refund of Sales Order {0} (requested by {1}). Pay the customer by hand."
			).format(sales_order, requester),
			"assigned_by": requester,
		},
		ignore_permissions=True,
	)


def is_refund_entry(doc):
	"""A draft or submitted refund made by ``refund_order``: a Pay entry of a customer whose ``reference_no`` is the
	Sales Order of the same Marketplace Order (only ``refund_order`` sets that pair)."""
	if doc.payment_type != "Pay" or doc.party_type != "Customer":
		return False
	marketplace_order = doc.get("custom_marketplace_order")
	reference = doc.get("reference_no")
	if not marketplace_order or not reference:
		return False
	return frappe.db.get_value("Sales Order", reference, "custom_marketplace_order") == marketplace_order


def link_on_submit(doc, method=None):
	"""Payment Entry ``on_submit`` (hooks.py): when Accounts submits a refund draft, free the original Receive entries
	from the Sales Order and link them to the refund by Payment Reconciliation, as the submitting user (nothing is
	elevated). Any failure raises, which stops the submit and leaves the draft a draft (the safer choice: a submitted
	refund that is not linked would leave the order's advance unreleased and show as a Payment Excess)."""
	# A refund of returned goods is told by its marker, not by ``reference_no`` (Accounts may edit the "Cheque/Reference
	# No" field of the draft). Its linking is only for case A; a case B refund is linked to its Credit Note by ERPNext.
	if doc.get("custom_return_delivery_note"):
		if doc.payment_type == "Pay" and doc.party_type == "Customer":
			link_partial_on_submit(doc)
		return
	if not is_refund_entry(doc):
		return
	sales_order = doc.reference_no
	frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
	plan = refund_plan(sales_order)
	# What the refund debits the customer: its amount minus its deductions (a Pay entry debits them).
	debited = flt(
		flt(doc.paid_amount) - sum(flt(row.amount) for row in doc.get("deductions") or []), _precision()
	)
	if not plan["entries"] or abs(plan["credit"] - debited) > 0.01:
		frappe.throw(
			_(
				"The payments of Sales Order {0} changed after this refund was drafted. Delete this draft and press Cancel Order again."
			).format(sales_order)
		)
	_refuse_conflicting_documents(sales_order, plan["entries"])
	_free_payments(sales_order, plan["entries"])
	_link_to_payments(doc, plan["entries"], doc.paid_to, doc.company)
	frappe.clear_messages()
	close_assignments(doc.name)


def _refuse_conflicting_documents(sales_order, entries):
	"""Refuse when a payment of ``entries`` also covers another document, or a Journal Entry or another Payment Entry is
	linked to the order. Re-checked at submit: they may have been linked since the draft."""
	if any(_allocations(entry, sales_order)[1] for entry in entries):
		frappe.throw(_("This payment also covers another document. Refund it from Accounts."))
	journal = _linked_journal_entry(sales_order)
	if journal:
		frappe.throw(
			_(
				"Journal Entry {0} is linked to this order. Cancel or unlink it first. Nothing was done."
			).format(journal)
		)
	others = frappe.get_all(
		"Payment Entry Reference",
		filters={
			"reference_doctype": "Sales Order",
			"reference_name": sales_order,
			"docstatus": ["<", 2],
			"parenttype": "Payment Entry",
			"parent": ["not in", entries],
		},
		pluck="parent",
		limit=1,
	)
	if others:
		frappe.throw(
			_(
				"Payment Entry {0} is also linked to this order. Cancel or unlink it first. Nothing was done."
			).format(others[0])
		)


def _free_payments(sales_order, entries):
	"""Free the Receive entries from the Sales Order (they stay submitted) and refresh the order's advance."""
	from erpnext.accounts.utils import unlink_ref_doc_from_payment_entries

	order = frappe.get_doc("Sales Order", sales_order)
	# One entry at a time, so only the refunded payments are unlinked.
	for entry in entries:
		unlink_ref_doc_from_payment_entries(order, payment_name=entry)
	order.set_total_advance_paid()


def link_partial_on_submit(doc):
	"""``link_on_submit`` of a refund of returned goods (it carries ``custom_return_delivery_note``, #572): the refund
	pays back only part of what the customer paid. Same guards as the full version except that the credit need not equal
	the amount debited; it is refused only when it is MORE than the customer paid. Then the order's Receive entries are
	freed (whole entries, as in the full version), their names are written to ``custom_linked_payments``, and the refund
	is reconciled against them, in creation order, for exactly its own amount. What is left stays an unallocated payment
	of the customer (``order_return_refund.settle_returned_order`` books it). A failure raises: the draft stays a draft.
	The Sales Order is the marker note's (``order_of_refund``); an order with a submitted Sales Invoice (case B) is left
	to ERPNext's own link to the Credit Note."""
	from marketplace_integrations.services import order_return_refund

	sales_order = order_return_refund.order_of_refund(doc)
	if not sales_order or order_return_refund._has_submitted_invoice(sales_order):
		return
	frappe.db.get_value("Sales Order", sales_order, "name", for_update=True)
	plan = refund_plan(sales_order)
	debited = flt(
		flt(doc.paid_amount) - sum(flt(row.amount) for row in doc.get("deductions") or []), _precision()
	)
	if not plan["entries"] or debited > plan["paid"] + 0.01:
		frappe.throw(
			_(
				"The payments of Sales Order {0} changed after this refund was drafted, or the refund is more than the customer paid. Delete this draft or change its amount."
			).format(sales_order)
		)
	for entry in plan["entries"]:
		if frappe.db.get_value("Payment Entry", entry, "party") != doc.party:
			frappe.throw(
				_(
					"Payment Entry {0} was made by another party than the customer of this refund. Nothing was done."
				).format(entry)
			)
	_refuse_conflicting_documents(sales_order, plan["entries"])
	doc.db_set("custom_linked_payments", json.dumps(plan["entries"]), update_modified=False)
	_free_payments(sales_order, plan["entries"])
	_link_to_payments(doc, plan["entries"], doc.paid_to, doc.company, amount=debited)
	frappe.clear_messages()
	close_assignments(doc.name)


def close_assignments(payment_entry):
	"""Close the ToDos of a refund draft once it is submitted (a deleted draft's ToDos are deleted by Frappe's own
	dynamic-link cleanup)."""
	from frappe.desk.form.assign_to import close_all_assignments

	close_all_assignments("Payment Entry", payment_entry, ignore_permissions=True)


def _link_to_payments(pay, entries, party_account, company, amount=None):
	"""ERPNext's Payment Reconciliation, once per original entry (exact name filters, so the shared marketplace
	customer's other entries are never touched): each Receive entry is allocated against the refund entry.

	With ``amount`` (a refund that pays back only part of what was paid) the entries, in the order given, are allocated
	for exactly that amount in total: an entry is skipped once it is used up, and the allocation of the last one is cut
	to what is left, so the rest stays unallocated on the customer."""
	remaining = flt(amount, _precision()) if amount is not None else None
	for entry in entries:
		if remaining is not None and remaining <= 0:
			break
		reconciliation = frappe.new_doc("Payment Reconciliation")
		reconciliation.company = company
		reconciliation.party_type = "Customer"
		reconciliation.party = pay.party
		reconciliation.receivable_payable_account = party_account
		reconciliation.invoice_name = pay.name
		reconciliation.payment_name = entry
		reconciliation.get_unreconciled_entries()
		invoices = [row.as_dict() for row in reconciliation.invoices if row.invoice_number == pay.name]
		payments = [row.as_dict() for row in reconciliation.payments if row.reference_name == entry]
		if not invoices or not payments:
			frappe.throw(
				_("Payment Entry {0} could not be linked to the refund entry {1}.").format(entry, pay.name)
			)
		reconciliation.allocate_entries({"invoices": invoices, "payments": payments})
		if remaining is not None:
			for row in reconciliation.allocation:
				row.allocated_amount = flt(min(flt(row.allocated_amount), remaining), _precision())
				remaining = flt(remaining - flt(row.allocated_amount), _precision())
		reconciliation.reconcile()
