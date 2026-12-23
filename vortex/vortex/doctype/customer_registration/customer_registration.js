// Copyright (c) 2026, RamjanAli and contributors
// For license information, please see license.txt

const OPEN = ["Draft", "Link Sent", "In Progress"];

frappe.ui.form.on("Customer Registration", {
	refresh(frm) {
		if (frm.is_new()) {
			frm.set_intro(__("Enter the company name and mobile number, save, then send the registration link."), "blue");
			return;
		}

		const status = frm.doc.status;
		const indicator = { Draft: "gray", "Link Sent": "blue", "In Progress": "orange", Submitted: "purple", Approved: "green", Rejected: "red" }[status];
		frm.page.set_indicator(__(status), indicator);

		if (OPEN.includes(status)) {
			frm.add_custom_button(status === "Draft" ? __("Send Link on WhatsApp") : __("Resend Link"), () => send_link(frm, 0), __("Link"));
			frm.add_custom_button(__("Copy Link"), () => copy_link(frm), __("Link"));
			frm.add_custom_button(__("New Link (invalidate old)"), () =>
				frappe.confirm(__("The old link will stop working. Continue?"), () => send_link(frm, 1)), __("Link"));
		}

		if (status === "Submitted") {
			frm.add_custom_button(__("Approve & Create Customer"), () => approve(frm)).addClass("btn-primary");
		}
		if (["Link Sent", "In Progress", "Submitted"].includes(status)) {
			frm.add_custom_button(__("Reject"), () => reject(frm));
		}

		if (frm.doc.customer) {
			frm.add_custom_button(__("Open Customer"), () => frappe.set_route("Form", "Customer", frm.doc.customer));
		}

		show_kyc_summary(frm);
	},
});

function send_link(frm, regenerate) {
	frm.call({ doc: frm.doc, method: "send_link", args: { regenerate }, freeze: true, freeze_message: __("Sending link…") }).then((r) => {
		const res = r.message || {};
		frm.reload_doc();
		const wa = res.whatsapp || {};
		if (wa.status === "Sent") {
			frappe.show_alert({ message: __("Link sent on WhatsApp to {0}", [frm.doc.mobile_no]), indicator: "green" });
		} else {
			frappe.msgprint({
				title: __("Link ready — WhatsApp not sent"),
				indicator: "orange",
				message: `<p>${frappe.utils.escape_html(wa.message || "")}</p><p>${__("Share this link with the customer:")}</p>
					<p><code style="word-break:break-all">${frappe.utils.escape_html(res.link)}</code></p>`,
			});
		}
	});
}

function copy_link(frm) {
	if (!frm.doc.token) return;
	const link = `${window.location.origin}/customer-registration?token=${frm.doc.token}`;
	frappe.utils.copy_to_clipboard(link);
}

function approve(frm) {
	const kyc_ok = (frm.doc.kyc_status || "").startsWith("Verified");
	const name_note =
		frm.doc.kyc_name && frm.doc.signatory_name && !names_match(frm.doc.kyc_name, frm.doc.signatory_name)
			? `<p class="text-warning">${__("Name on Aadhaar ({0}) differs from the signatory name ({1}).", [
					frappe.utils.escape_html(frm.doc.kyc_name),
					frappe.utils.escape_html(frm.doc.signatory_name),
			  ])}</p>`
			: "";
	if (!kyc_ok) {
		frappe.msgprint(__("The signatory's Aadhaar KYC is not verified."));
		return;
	}
	frappe.confirm(
		`${name_note}<p>${__("Create Customer, Address and Contact for {0}?", [frappe.utils.escape_html(frm.doc.company_name)])}</p>
		<p class="text-muted small">${__("Set Customer Group, Territory and approved credit in 'For Internal Office Use' first if needed.")}</p>`,
		() => {
			frm.save().then(() =>
				frm.call({ doc: frm.doc, method: "approve", freeze: true, freeze_message: __("Creating customer…") }).then((r) => {
					frm.reload_doc();
					frappe.show_alert({ message: __("Customer {0} created", [r.message]), indicator: "green" });
				})
			);
		}
	);
}

function reject(frm) {
	frappe.prompt(
		{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
		(v) => frm.call({ doc: frm.doc, method: "reject", args: { reason: v.reason } }).then(() => frm.reload_doc()),
		__("Reject Registration"),
		__("Reject")
	);
}

function names_match(a, b) {
	const norm = (s) => s.toLowerCase().replace(/[^a-z ]/g, "").split(/\s+/).filter(Boolean).sort().join(" ");
	return norm(a) === norm(b);
}

function show_kyc_summary(frm) {
	const rows = [];
	const badge = (s) => ((s || "").startsWith("Verified") ? `<span class="indicator-pill green">${s}</span>` : `<span class="indicator-pill orange">${s || "Pending"}</span>`);
	rows.push(`<tr><td>${__("Signatory")}: ${frappe.utils.escape_html(frm.doc.signatory_name || "-")}</td><td>${frappe.utils.escape_html(frm.doc.kyc_name || "")}</td><td>${badge(frm.doc.kyc_status)}</td></tr>`);
	(frm.doc.partners || []).forEach((p) =>
		rows.push(`<tr><td>${frappe.utils.escape_html(p.full_name || "")}</td><td>${frappe.utils.escape_html(p.kyc_name || "")}</td><td>${badge(p.kyc_status)}</td></tr>`)
	);
	frm.dashboard.add_section(
		`<table class="table table-sm" style="margin:0"><thead><tr><th>${__("Person")}</th><th>${__("Name as per Aadhaar")}</th><th>${__("Aadhaar KYC")}</th></tr></thead><tbody>${rows.join("")}</tbody></table>`,
		__("KYC")
	);
}
