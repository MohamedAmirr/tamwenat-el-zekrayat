const assert = require("node:assert/strict");
const test = require("node:test");

global.__ = (message, args) => {
	if (!args) return message;
	return message.replace(/\{(\d+)\}/g, (_, index) => args[index]);
};

function load({ response = {} } = {}) {
	const calls = [];
	const msgprints = [];
	const alerts = [];
	const confirms = [];
	global.frappe = {
		marketplace_integrations: { shipping: { server_message: (error) => (error && error.message) || "" } },
		utils: { escape_html: (text) => String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;") },
		confirm: (message, yes) => {
			confirms.push(message);
			return yes();
		},
		msgprint: (opts) => msgprints.push(opts),
		show_alert: (opts) => alerts.push(opts),
		call: (opts) => {
			calls.push(opts);
			return response instanceof Error ? Promise.reject(response) : Promise.resolve({ message: response });
		},
	};
	const path = require.resolve("./delivery_note_returns.js");
	delete require.cache[path];
	return { mod: require(path), calls, msgprints, alerts, confirms };
}

function make_form(doc = {}, { submit = 1, dirty = false } = {}) {
	return {
		doc: {
			name: "MAT-DN-1",
			docstatus: 0,
			is_return: 1,
			items: [{ item_code: "A", qty: -5 }],
			custom_damaged_goods: [{ item_code: "A", damaged_qty: 5 }],
			...doc,
		},
		perm: [{ read: 1, write: 1, submit }],
		buttons: [],
		reloads: 0,
		is_new: () => false,
		is_dirty: () => dirty,
		add_custom_button(label, action) {
			this.buttons.push({ label, action });
		},
		reload_doc() {
			this.reloads++;
			return Promise.resolve();
		},
	};
}

test("a clean saved draft return with everything damaged gets the Finish inspection button", () => {
	const { mod } = load();
	const frm = make_form();
	mod.refresh(frm);
	assert.deepEqual(frm.buttons.map((b) => b.label), ["Finish inspection (nothing sound)"]);
});

test("no button when a sound quantity is left, the form is dirty, the note is not a return or the user cannot submit", () => {
	const { mod } = load();
	const cases = [
		make_form({ custom_damaged_goods: [{ item_code: "A", damaged_qty: 3 }] }),
		make_form({ custom_damaged_goods: [] }),
		make_form({}, { dirty: true }),
		make_form({ is_return: 0 }),
		make_form({}, { submit: 0 }),
		make_form({ docstatus: 1 }),
	];
	for (const frm of cases) {
		mod.refresh(frm);
		assert.deepEqual(frm.buttons, []);
	}
});

test("a closed draft shows Reopen inspection only", () => {
	const { mod } = load();
	const frm = make_form({ custom_inspection_closed: 1 });
	mod.refresh(frm);
	assert.deepEqual(frm.buttons.map((b) => b.label), ["Reopen inspection"]);
});

test("Finish inspection confirms, calls the endpoint with the note, then reloads", async () => {
	const { mod, calls, confirms, alerts } = load();
	const frm = make_form();
	mod.refresh(frm);
	await frm.buttons[0].action();
	await new Promise((resolve) => setImmediate(resolve));
	assert.equal(confirms.length, 1);
	assert.equal(calls.length, 1);
	assert.ok(calls[0].method.endsWith("order_return_inspection.finish_inspection"));
	assert.equal(calls[0].type, "POST");
	assert.deepEqual(calls[0].args, { return_note: "MAT-DN-1" });
	assert.equal(frm.reloads, 1);
	assert.equal(alerts[0].indicator, "green");
});

test("Reopen inspection calls its endpoint", async () => {
	const { mod, calls } = load();
	const frm = make_form({ custom_inspection_closed: 1 });
	mod.refresh(frm);
	await frm.buttons[0].action();
	await new Promise((resolve) => setImmediate(resolve));
	assert.ok(calls[0].method.endsWith("order_return_inspection.reopen_inspection"));
	assert.equal(frm.reloads, 1);
});

test("a server error is shown escaped and the form is not reloaded", async () => {
	const { mod, msgprints } = load({ response: new Error("<b>No</b>") });
	const frm = make_form();
	mod.refresh(frm);
	await frm.buttons[0].action();
	await new Promise((resolve) => setImmediate(resolve));
	assert.equal(frm.reloads, 0);
	assert.equal(msgprints.length, 1);
	assert.equal(msgprints[0].indicator, "red");
	assert.ok(!msgprints[0].message.includes("<b>"));
});
