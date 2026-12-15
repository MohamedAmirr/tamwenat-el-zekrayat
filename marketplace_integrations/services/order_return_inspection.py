# Copyright (c) 2026, Tamwenat El Zekrayat and contributors
# For license information, please see license.txt

"""Inspection of a returned Shopify order and the booking of its damaged goods (#571, epic #574).

Scope: a return Delivery Note (``is_return`` = 1) whose rows come from ONE Shopify Sales Order, whatever its
``custom_return_source``. The keeper types the units that came back broken, or did not come back at all, in the
"Damaged or missing goods" table (``custom_damaged_goods``, child ``Returned Damaged Item``); the note's own rows are
the SOUND goods that return to stock when it is submitted.

* ``validate`` (Delivery Note): resolves each damaged row to a row of the original note by item, in row order, filling
  each original row's free capacity (qty less the sound and damaged quantities of the OTHER non-cancelled return notes),
  and fills the read-only unit cost, expense account and cost center. A Shopify return note also loses its shipping
  charge rows: shipping is not refunded, and ERPNext negates an "Actual" charge in full on a partial return (Step 0
  of #571). A note closed by ``finish_inspection`` is locked.
* ``check_before_submit`` (``before_submit``): the sound plus damaged quantity of an original row never passes what the
  original delivered, and a loss needs the Damaged Goods Expense Account.
* ``on_submit``: ``book_damaged_goods`` makes and submits ONE Journal Entry (debit the Damaged Goods Expense Account,
  credit the cost of goods sold account of each row) in the submit's own transaction, marked with
  ``Journal Entry.custom_return_delivery_note``. A second call finds the marker and makes nothing.
  ``on_cancel`` cancels it again.
* ``finish_inspection`` / ``reopen_inspection``: ERPNext refuses a return note with no sound row ("At least one item
  should be entered with negative quantity", Step 0 of #571), so a return whose every unit is damaged or missing is
  closed on the DRAFT instead: the same Journal Entry is booked, the note stays a draft and is locked
  (``custom_inspection_closed``). A closed draft counts as inspected for the Returned flag and the review row.
  ``after_inspection`` runs for both paths.

Permissions: the Journal Entry is made with ``ignore_permissions`` because the keeper (Stock User) has no accounts
role. It is authorized on the same path by the keeper's own right to submit (or cancel) the return Delivery Note:
``on_submit`` and ``on_cancel`` run only after that check, and ``finish_inspection`` / ``reopen_inspection`` check
``submit`` on the note themselves. No amount comes from the client; the cost is read from the original note.
The Journal Entry carries no reference to the Sales Order on purpose: ``order_refund`` refuses to refund an order that
a Journal Entry references.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from marketplace_integrations.integrations.bosta.delivery_note_shipment import sales_order_of
from marketplace_integrations.marketplace_integrations.doctype.marketplace_account.marketplace_account import (
	damaged_goods_account_problem,
)

TABLE = "custom_damaged_goods"
CLOSED = "custom_inspection_closed"
CLOSED_ON = "custom_inspection_closed_on"
MARKER = "custom_return_delivery_note"
_EPSILON = 0.000001


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


def shopify_account_of(sales_order):
	"""Name of the Marketplace Account of a Shopify Sales Order, else ``None``. Read from the Marketplace Order (the
	authority; ``custom_marketplace_platform`` is only fetched on save). A plain read: the callers authorize on the
	note."""
	marketplace_order = frappe.db.get_value("Sales Order", sales_order, "custom_marketplace_order")
	if not marketplace_order:
		return None
	values = frappe.db.get_value(
		"Marketplace Order", marketplace_order, ["platform", "marketplace_account"], as_dict=True
	)
	return values.marketplace_account if values and values.platform == "Shopify" else None


def scope_of(doc):
	"""``(sales_order, marketplace_account)`` when ``doc`` is a return note of ONE Shopify Sales Order, else ``None``."""
	if not cint(doc.get("is_return")) or not doc.get("return_against"):
		return None
	sales_order = sales_order_of(doc)
	account = shopify_account_of(sales_order) if sales_order else None
	return (sales_order, account) if account else None


def damaged_rows(doc):
	return list(doc.get(TABLE) or [])


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


def validate(doc, method=None):
	"""Delivery Note ``validate``: the locked closed draft, the stored inspection fields, the shipping charge, the
	damaged rows. A return note with no damaged rows is only touched by the shipping charge rule."""
	before = doc.get_doc_before_save()
	if before and cint(before.get(CLOSED)):
		frappe.throw(
			_(
				"Delivery Note {0} was closed as fully damaged and is locked. Press Reopen inspection first."
			).format(doc.name)
		)
	# Only finish_inspection writes these (with db_set); a form copy or an API save cannot.
	doc.set(CLOSED, 0)
	doc.set(CLOSED_ON, None)

	rows = damaged_rows(doc)
	scope = scope_of(doc)
	if not scope:
		if rows:
			frappe.throw(_("Damaged or missing goods can only be recorded on a return of a Shopify order."))
		return
	drop_shipping_charge(doc, scope[1])
	if rows:
		resolve(doc)


def drop_shipping_charge(doc, account):
	"""Remove the "Actual" charge rows of the account's shipping income account from a Shopify return note (shipping is
	not refunded by default; ERPNext would otherwise negate the whole charge on a partial return), then recalculate."""
	shipping_account = frappe.db.get_value("Marketplace Account", account, "erpnext_shipping_account")
	if not shipping_account:
		return
	rows = [
		row
		for row in doc.get("taxes") or []
		if row.charge_type == "Actual" and row.account_head == shipping_account
	]
	if not rows:
		return
	for row in rows:
		doc.remove(row)
	doc.calculate_taxes_and_totals()
	# The controller's own validate ran before this hook: its words belong to the old total.
	doc.set_total_in_words()


def _original_rows(original):
	return frappe.get_all(
		"Delivery Note Item",
		filters={"parent": original, "parenttype": "Delivery Note"},
		fields=[
			"name",
			"item_code",
			"qty",
			"incoming_rate",
			"conversion_factor",
			"expense_account",
			"cost_center",
		],
		order_by="idx asc",
		limit_page_length=0,
		parent_doctype="Delivery Note",
	)


def _used_by_others(original, own_name, with_flag=False):
	"""``{original row name: (sound, damaged)}`` of the non-cancelled return notes against ``original`` except
	``own_name`` (drafts count: they are claims on the same units). A draft closed by ``finish_inspection`` is damaged
	only: its item rows keep the full quantity but nothing of it is sound, so they are not counted as sound. With
	``with_flag`` it returns ``(used, flag)`` where ``flag`` is true when another note has damaged rows or is a closed
	draft (then a note with no damaged rows must be checked against the capacity too). A plain read: the user is saving
	a return of this very note."""
	rows = frappe.get_all(
		"Delivery Note",
		filters={
			"return_against": original,
			"is_return": 1,
			"docstatus": ["<", 2],
			"name": ["!=", own_name or ""],
		},
		fields=["name", "docstatus", CLOSED],
		limit_page_length=0,
	)
	notes = [row.name for row in rows]
	closed = {row.name for row in rows if row.docstatus == 0 and cint(row.get(CLOSED))}
	sound_notes = [name for name in notes if name not in closed]
	used = {}
	flag = bool(closed)
	if not notes:
		return (used, flag) if with_flag else used
	for row in frappe.get_all(
		"Delivery Note Item",
		filters={
			"parent": ["in", sound_notes or [""]],
			"parenttype": "Delivery Note",
			"dn_detail": ["is", "set"],
		},
		fields=["dn_detail", "qty"],
		limit_page_length=0,
		parent_doctype="Delivery Note",
	):
		sound, damaged = used.get(row.dn_detail, (0, 0))
		used[row.dn_detail] = (sound - flt(row.qty), damaged)
	for row in frappe.get_all(
		"Returned Damaged Item",
		filters={"parent": ["in", notes], "parenttype": "Delivery Note", "dn_detail": ["is", "set"]},
		fields=["dn_detail", "damaged_qty"],
		limit_page_length=0,
		parent_doctype="Delivery Note",
	):
		sound, damaged = used.get(row.dn_detail, (0, 0))
		used[row.dn_detail] = (sound, damaged + flt(row.damaged_qty))
		flag = True
	return (used, flag) if with_flag else used


def resolve(doc):
	"""Resolve each damaged row to the original note's rows by item, in row order, filling each row's free capacity; fill
	the unit cost, expense account and cost center. A row that does not fit one original row is split: the rest becomes
	new rows. Refuses an item that is not on the original note, a total over the capacity, and a row whose cost cannot
	be read. The note's OWN sound rows are not counted here (an all-damaged note keeps its full rows until it is closed);
	``check_before_submit`` counts them."""
	original = doc.get("return_against")
	original_rows = _original_rows(original)
	used = _used_by_others(original, doc.name)
	free = {row.name: flt(row.qty) - sum(used.get(row.name, (0, 0))) for row in original_rows}
	extra = []
	for row in damaged_rows(doc):
		if flt(row.damaged_qty) <= 0:
			frappe.throw(
				_("Row #{0}: The damaged or missing quantity must be greater than 0.").format(row.idx)
			)
		candidates = [source for source in original_rows if source.item_code == row.item_code]
		if not candidates:
			frappe.throw(
				_("Row #{0}: Item {1} is not on Delivery Note {2}.").format(row.idx, row.item_code, original)
			)
		remaining = flt(row.damaged_qty)
		allocations = []
		for source in candidates:
			take = min(remaining, max(free[source.name], 0))
			if take > _EPSILON:
				allocations.append((source, take))
				free[source.name] -= take
				remaining -= take
			if remaining <= _EPSILON:
				break
		if remaining > _EPSILON:
			frappe.throw(
				_(
					"Row #{0}: {1} of item {2} is damaged or missing, but only {3} can still be returned from Delivery Note {4}."
				).format(row.idx, row.damaged_qty, row.item_code, flt(row.damaged_qty) - remaining, original)
			)
		for index, (source, take) in enumerate(allocations):
			if flt(source.incoming_rate) > 0 and not source.expense_account:
				frappe.throw(
					_("Row #{0}: The cost account of item {1} cannot be read from Delivery Note {2}.").format(
						row.idx, row.item_code, original
					)
				)
			target = row if index == 0 else frappe._dict(item_code=row.item_code)
			target.damaged_qty = take
			target.dn_detail = source.name
			# ``incoming_rate`` is per stock unit; the damaged quantity is in the row's own unit (a Box of 12).
			target.unit_cost = flt(source.incoming_rate) * (flt(source.conversion_factor) or 1)
			target.expense_account = source.expense_account
			target.cost_center = source.cost_center
			if index:
				extra.append(target)
	for values in extra:
		doc.append(TABLE, values)


# ---------------------------------------------------------------------------
# before_submit
# ---------------------------------------------------------------------------


def check_before_submit(doc, method=None):
	"""Delivery Note ``before_submit``: the sound plus damaged quantity of an original row never passes what that row
	delivered (ERPNext only holds the sound quantity to it), and a loss needs a usable Damaged Goods Expense Account."""
	scope = scope_of(doc)
	rows = damaged_rows(doc)
	if not scope:
		return
	original = doc.get("return_against")
	used, others_matter = _used_by_others(original, doc.name, with_flag=True)
	# A note with no damaged rows is checked too when another note of the original has damaged rows or is a closed
	# draft: ERPNext holds only the sound quantity to the delivered one.
	if not rows and not others_matter:
		return
	own = {}
	for row in doc.get("items") or []:
		if row.get("dn_detail"):
			sound, damaged = own.get(row.dn_detail, (0, 0))
			own[row.dn_detail] = (sound - flt(row.qty), damaged)
	for row in rows:
		sound, damaged = own.get(row.dn_detail, (0, 0))
		own[row.dn_detail] = (sound, damaged + flt(row.damaged_qty))
	for source in _original_rows(original):
		sound, damaged = own.get(source.name, (0, 0))
		total = sound + damaged + sum(used.get(source.name, (0, 0)))
		if (damaged or (others_matter and sound)) and total > flt(source.qty) + _EPSILON:
			frappe.throw(
				_(
					"Item {0}: the returned, damaged and missing quantities add up to {1}, more than the {2} on Delivery Note {3}."
				).format(source.item_code, total, flt(source.qty), original)
			)
	if rows:
		damaged_account(doc, scope[1])


def damaged_account(doc, account):
	"""The usable Damaged Goods Expense Account of the Marketplace Account, or a refusal."""
	damaged = frappe.db.get_value("Marketplace Account", account, "erpnext_damaged_goods_account")
	if not damaged:
		frappe.throw(_("Set the Damaged Goods Expense Account on Marketplace Account {0}.").format(account))
	problem = damaged_goods_account_problem(damaged, doc.company)
	if problem:
		frappe.throw(problem)
	return damaged


# ---------------------------------------------------------------------------
# The loss
# ---------------------------------------------------------------------------


def journal_of(note):
	"""Name of the non-cancelled Journal Entry that books the loss of a return note, else ``None``."""
	names = frappe.get_all(
		"Journal Entry",
		filters={MARKER: note, "docstatus": ["<", 2]},
		pluck="name",
		limit_page_length=1,
	)
	return names[0] if names else None


def book_damaged_goods(doc):
	"""Make and submit the ONE Journal Entry of the note's damaged goods and return its name; ``None`` when there is
	nothing to move (no damaged row, or every unit cost is 0). Idempotent: a non-cancelled Journal Entry carrying the
	note's marker is returned instead of a second one. Does not commit: it stands or falls with the caller's
	transaction. See the module docstring for ``ignore_permissions``."""
	scope = scope_of(doc)
	rows = damaged_rows(doc)
	if not scope or not rows:
		return None
	existing = journal_of(doc.name)
	if existing:
		return existing
	sales_order, account = scope
	damaged = damaged_account(doc, account)
	precision = cint(frappe.get_precision("Journal Entry Account", "debit_in_account_currency")) or 2
	credits = {}
	debits = {}
	for row in rows:
		amount = flt(flt(row.damaged_qty) * flt(row.unit_cost), precision)
		if amount <= 0:
			continue
		key = (row.expense_account, row.cost_center)
		credits[key] = credits.get(key, 0) + amount
		debits[row.cost_center] = debits.get(row.cost_center, 0) + amount
	if not credits:
		return None
	journal = frappe.new_doc("Journal Entry")
	journal.company = doc.company
	journal.posting_date = doc.posting_date
	journal.voucher_type = "Journal Entry"
	journal.user_remark = _("Damaged or missing goods of return {0} (Sales Order {1})").format(
		doc.name, sales_order
	)
	journal.set(MARKER, doc.name)
	for cost_center, amount in debits.items():
		journal.append(
			"accounts",
			{
				"account": damaged,
				"cost_center": cost_center,
				"debit_in_account_currency": flt(amount, precision),
			},
		)
	for (expense_account, cost_center), amount in credits.items():
		journal.append(
			"accounts",
			{
				"account": expense_account,
				"cost_center": cost_center,
				"credit_in_account_currency": flt(amount, precision),
			},
		)
	journal.flags.ignore_permissions = True
	journal.insert()
	journal.submit()
	return journal.name


def cancel_journal(doc):
	"""Cancel the Journal Entry of the note's loss (see the module docstring for ``ignore_permissions``)."""
	name = journal_of(doc.name)
	if not name:
		return
	journal = frappe.get_doc("Journal Entry", name)
	journal.flags.ignore_permissions = True
	journal.cancel()


def on_submit(doc, method=None):
	"""Delivery Note ``on_submit``: book the loss, then ``after_inspection``. A failure stops the submit."""
	if not scope_of(doc):
		return
	book_damaged_goods(doc)
	after_inspection(doc)


def on_cancel(doc, method=None):
	"""Delivery Note ``on_cancel``: cancel the Journal Entry of the loss."""
	if doc.get("is_return"):
		cancel_journal(doc)


def guard_delete(doc, method=None):
	"""Delivery Note ``on_trash``: a closed draft is not deleted while its Journal Entry stands (Reopen inspection
	cancels it)."""
	journal = journal_of(doc.name) if doc.get("is_return") else None
	if journal:
		frappe.throw(
			_("Delivery Note {0} has Journal Entry {1}. Press Reopen inspection first.").format(
				doc.name, journal
			)
		)


def after_inspection(note):
	"""What follows once a return note is inspected, whether it was submitted or closed as fully damaged. A submitted
	note has already queued the Returned flag and its refund through their own Delivery Note hooks
	(``order_returned.queue_recompute``, ``order_return_refund.on_submit``); a closed draft queues both here (a draft
	that was just reopened queues only the flag: it is no longer inspected, so nothing is refunded)."""
	if note.docstatus != 1:
		from marketplace_integrations.services import order_return_refund, order_returned

		order_returned.queue_recompute(note)
		if cint(note.get(CLOSED)):
			order_return_refund.queue_note(note.name, frappe.session.user)


# ---------------------------------------------------------------------------
# Return notes that count as inspected
# ---------------------------------------------------------------------------


def counted_return_notes(sales_order):
	"""Names of the return notes against the order that count as inspected: submitted, or a draft closed by
	``finish_inspection``."""
	parents = frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": sales_order, "parenttype": "Delivery Note", "docstatus": ["<", 2]},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
		parent_doctype="Delivery Note",
	)
	if not parents:
		return []
	return [
		row.name
		for row in frappe.get_all(
			"Delivery Note",
			filters={"name": ["in", parents], "is_return": 1, "docstatus": ["<", 2]},
			fields=["name", "docstatus", CLOSED],
			limit_page_length=0,
		)
		if row.docstatus == 1 or cint(row.get(CLOSED))
	]


def damaged_by_order_item(sales_order):
	"""``{Sales Order Item name: damaged qty}`` of the order's inspected return notes (by ``dn_detail`` to the original
	row to its Sales Order Item)."""
	notes = counted_return_notes(sales_order)
	if not notes:
		return {}
	rows = frappe.get_all(
		"Returned Damaged Item",
		filters={"parent": ["in", notes], "parenttype": "Delivery Note"},
		fields=["dn_detail", "damaged_qty"],
		limit_page_length=0,
		parent_doctype="Delivery Note",
	)
	if not rows:
		return {}
	sales_order_item = {
		row.name: row.so_detail
		for row in frappe.get_all(
			"Delivery Note Item",
			filters={"name": ["in", list({row.dn_detail for row in rows if row.dn_detail})]},
			fields=["name", "so_detail"],
			limit_page_length=0,
			parent_doctype="Delivery Note",
		)
	}
	damaged = {}
	for row in rows:
		target = sales_order_item.get(row.dn_detail)
		if target:
			damaged[target] = damaged.get(target, 0) + flt(row.damaged_qty)
	return damaged


# ---------------------------------------------------------------------------
# Finish and reopen the inspection of a draft
# ---------------------------------------------------------------------------


def refund_blocker(doc):
	"""Why the inspection cannot be reopened (plain text), or ``None``: a refund Payment Entry (draft or submitted) that
	carries the note as its marker (``order_return_refund``), the Sales Order already Closed, or the Journal Entry of the
	amount not refunded booked for the order. Reopening would change what was refunded, closed or booked."""
	from marketplace_integrations.services import order_return_refund

	refund = order_return_refund.refund_of_note(doc.name)
	if refund:
		return _(
			"Payment Entry {0} refunds this return. Delete the draft, or ask Accounts to cancel the refund, before reopening the inspection."
		).format(refund)
	scope = scope_of(doc)
	if scope:
		journal = order_return_refund.journal_of_order(scope[0])
		if journal:
			return _(
				"Journal Entry {0} booked the amount of Sales Order {1} that was not refunded, so the inspection of its return cannot be reopened."
			).format(journal, scope[0])
		if frappe.db.get_value("Sales Order", scope[0], "status") == "Closed":
			return _("Sales Order {0} is Closed, so the inspection of its return cannot be reopened.").format(
				scope[0]
			)
	return None


def covered_by_damaged(doc):
	"""True when the damaged table covers every row of the note: for each item the damaged quantity is at least the
	quantity of the note's rows."""
	need = {}
	for row in doc.get("items") or []:
		need[row.item_code] = need.get(row.item_code, 0) + abs(flt(row.qty))
	have = {}
	for row in damaged_rows(doc):
		have[row.item_code] = have.get(row.item_code, 0) + flt(row.damaged_qty)
	return bool(need) and all(have.get(item, 0) >= quantity - _EPSILON for item, quantity in need.items())


def _lock(doc):
	"""Row-lock order: Sales Order first, then the Delivery Note. Commit, then lock as the next statement."""
	scope = scope_of(doc)
	frappe.db.commit()
	if scope:
		frappe.db.get_value("Sales Order", scope[0], "name", for_update=True)
	frappe.db.get_value("Delivery Note", doc.name, "name", for_update=True)


def finish_inspection(note):
	"""Close a DRAFT return note whose every unit is damaged or missing: book the loss, lock the note, run
	``after_inspection``. One transaction (the caller's request); the note stays a draft. Returns the Journal Entry
	name, or ``None`` when every unit cost is 0."""
	doc = frappe.get_doc("Delivery Note", note)
	doc.check_permission("submit")
	if doc.docstatus != 0 or not scope_of(doc):
		frappe.throw(_("Only a draft return of a Shopify order can be finished here."))
	_lock(doc)
	doc.reload()
	if cint(doc.get(CLOSED)):
		return journal_of(doc.name)
	if not covered_by_damaged(doc):
		frappe.throw(
			_(
				"Every row of this return must be covered by the damaged or missing goods before the inspection can be finished."
			)
		)
	# Resolve again against what other notes hold now, and keep the result.
	doc.save()
	journal = book_damaged_goods(doc)
	doc.db_set({CLOSED: 1, CLOSED_ON: now_datetime()})
	doc.reload()
	after_inspection(doc)
	return journal


def reopen_inspection(note):
	"""Undo ``finish_inspection``: cancel the Journal Entry and unlock the draft. Refused while a refund exists."""
	doc = frappe.get_doc("Delivery Note", note)
	doc.check_permission("submit")
	_lock(doc)
	doc.reload()
	if doc.docstatus != 0 or not cint(doc.get(CLOSED)):
		frappe.throw(_("Only a return closed as fully damaged can be reopened."))
	blocker = refund_blocker(doc)
	if blocker:
		frappe.throw(blocker)
	cancel_journal(doc)
	doc.db_set({CLOSED: 0, CLOSED_ON: None})
	doc.reload()
	after_inspection(doc)
