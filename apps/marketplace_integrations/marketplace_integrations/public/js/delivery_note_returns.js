// Copyright (c) 2026, Tamwenat El Zekrayat and contributors
// For license information, please see license.txt

// Inspection of a returned Shopify order on the return Delivery Note (#571). A return note lists what came back
// sound (its item rows) and what is damaged or missing (the "Damaged or missing goods" table). When nothing came
// back sound ERPNext cannot submit the note (it needs one negative-quantity row), so "Finish inspection" closes the
// draft instead and books the loss. "Reopen inspection" undoes that. The server decides and re-checks everything;
// the buttons only save the user a failed click.
//
// Wrapped in a function: doctype_js files share one scope with ERPNext's own Delivery Note script.
(function () {
	const API = "marketplace_integrations.api.order_return_inspection.";
	const EPSILON = 0.000001;

	function escape(text) {
		return frappe.utils.escape_html(text || "");
	}

	function number(value) {
		return Number(value) || 0;
	}

	// True when, for every item of the note, the damaged quantity is at least the quantity of its rows.
	function covered_by_damaged(doc) {
		const need = {};
		for (const row of doc.items || []) need[row.item_code] = (need[row.item_code] || 0) + Math.abs(number(row.qty));
		const have = {};
		for (const row of doc.custom_damaged_goods || []) have[row.item_code] = (have[row.item_code] || 0) + number(row.damaged_qty);
		const items = Object.keys(need);
		return items.length > 0 && items.every((item) => (have[item] || 0) >= need[item] - EPSILON);
	}

	function is_open_return_draft(frm) {
		return Boolean(frm.doc && frm.doc.docstatus === 0 && frm.doc.is_return && !frm.is_new() && !Number(frm.doc.custom_inspection_closed));
	}

	function message_of(error) {
		const shipping = frappe.marketplace_integrations && frappe.marketplace_integrations.shipping;
		return (shipping && shipping.server_message && shipping.server_message(error)) || "";
	}

	function show_error(error) {
		const message = message_of(error);
		frappe.msgprint({
			title: __("Error"),
			message: message ? escape(message) : __("The request failed. Try again."),
			indicator: "red",
		});
	}

	function run(frm, method, freeze_message, done_message) {
		return frappe
			.call({ method: API + method, type: "POST", args: { return_note: frm.doc.name }, freeze: true, freeze_message })
			.then(() => {
				frappe.show_alert({ message: done_message, indicator: "green" });
				return frm.reload_doc();
			})
			.catch(show_error);
	}

	function finish_inspection(frm) {
		frappe.confirm(
			__("Close this return as fully damaged or missing? Nothing goes back to stock and the loss is booked."),
			() => run(frm, "finish_inspection", __("Finishing the inspection..."), __("Inspection finished."))
		);
	}

	function reopen_inspection(frm) {
		frappe.confirm(
			__("Reopen this return? The loss entry is cancelled."),
			() => run(frm, "reopen_inspection", __("Reopening the inspection..."), __("Inspection reopened."))
		);
	}

	function refresh(frm) {
		if (!frm.doc || !frm.doc.is_return) return;
		if (frm.doc.docstatus === 0 && Number(frm.doc.custom_inspection_closed)) {
			frm.dashboard && frm.dashboard.add_indicator && frm.dashboard.add_indicator(__("Inspection finished"), "green");
			if (frm.perm && frm.perm[0] && frm.perm[0].submit) {
				frm.add_custom_button(__("Reopen inspection"), () => reopen_inspection(frm));
			}
			return;
		}
		// Only a saved, unchanged draft: the server reads the saved rows.
		if (is_open_return_draft(frm) && !frm.is_dirty() && covered_by_damaged(frm.doc) && frm.perm && frm.perm[0] && frm.perm[0].submit) {
			frm.add_custom_button(__("Finish inspection (nothing sound)"), () => finish_inspection(frm));
		}
	}

	if (typeof frappe !== "undefined" && frappe.ui && frappe.ui.form) {
		frappe.ui.form.on("Delivery Note", { refresh });
	}

	if (typeof module !== "undefined") {
		module.exports = { refresh, covered_by_damaged, finish_inspection, reopen_inspection, is_open_return_draft };
	}
})();
