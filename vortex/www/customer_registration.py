import json

import frappe
import frappe.sessions
from frappe.utils import get_datetime, now_datetime

from vortex.customer_registration import api, digilocker

no_cache = 1


def get_context(context):
	frappe.local.no_cache = 1
	token = frappe.form_dict.get("token")
	settings = frappe.get_single("Customer Registration Settings")
	context.company = (
		settings.company_display_name
		or frappe.defaults.get_global_default("company")
		or frappe.db.get_single_value("Global Defaults", "default_company")
		or "Customer Registration"
	)
	context.state = "invalid"
	context.data_json = "null"

	name = frappe.db.get_value(api.DOCTYPE, {"token": token}, "name") if token and len(token) >= 32 else None
	if not name:
		return context

	doc = frappe.get_doc(api.DOCTYPE, name)
	if doc.status in ("Submitted", "Approved"):
		context.state = "submitted"
	elif doc.status == "Rejected":
		context.state = "rejected"
	elif doc.status == "Draft":
		context.state = "invalid"
	elif doc.link_expires_on and get_datetime(doc.link_expires_on) < now_datetime():
		context.state = "expired"
	else:
		context.state = "open"
		payload = {
			"token": token,
			"data": api.public_data(doc),
			"digilocker": digilocker.is_enabled(),
			"dl": frappe.form_dict.get("dl"),
			# A logged-in browser session (e.g. staff testing the link) has a CSRF
			# token that every POST must echo; guests have none.
			"csrf_token": frappe.sessions.get_csrf_token() if frappe.session.user != "Guest" else None,
		}
		# Safe inside <script type="application/json">
		context.data_json = json.dumps(payload, default=str).replace("</", "<\\/")
	return context
