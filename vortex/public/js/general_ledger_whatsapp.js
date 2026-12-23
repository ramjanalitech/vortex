// Adds a "Whatsapp Send" button to ERPNext's General Ledger report.
// ERPNext defines the report later (when it is opened), so wrap its onload
// when it is assigned instead of replacing the report definition.
(function () {
	frappe.provide("frappe.query_reports");
	const REPORT = "General Ledger";

	function add_button(report) {
		report.page.add_inner_button(__("Whatsapp Send"), () => {
			const filters = report.get_values();
			if (!filters) return;

			const party = filters.party || [];
			if (filters.party_type !== "Customer" || party.length !== 1) {
				frappe.msgprint(__("Set Party Type = Customer and select one Customer first."));
				return;
			}

			frappe.confirm(
				__("Send the ledger of {0} from {1} to {2} on WhatsApp?", [
					frappe.utils.escape_html(party[0]).bold(),
					frappe.datetime.str_to_user(filters.from_date),
					frappe.datetime.str_to_user(filters.to_date),
				]),
				() => {
					frappe.call({
						method: "vortex.custom.general_ledger.send_ledger_whatsapp",
						args: { filters },
						freeze: true,
						freeze_message: __("Creating ledger PDF and sending on WhatsApp..."),
						callback: (r) => {
							if (r.message && r.message.status === "Sent") {
								frappe.show_alert({
									message: __("Ledger sent to {0} on {1}", [
										r.message.customer,
										r.message.mobile,
									]),
									indicator: "green",
								});
							}
						},
					});
				}
			);
		});
	}

	function wrap(settings) {
		if (!settings || settings.__vortex_whatsapp) return settings;
		const original_onload = settings.onload;
		settings.onload = function (report) {
			const result = original_onload ? original_onload.apply(this, arguments) : undefined;
			add_button(report);
			return result;
		};
		settings.__vortex_whatsapp = true;
		return settings;
	}

	let current = wrap(frappe.query_reports[REPORT]);
	Object.defineProperty(frappe.query_reports, REPORT, {
		configurable: true,
		enumerable: true,
		get: () => current,
		set: (value) => {
			current = wrap(value);
		},
	});
})();
