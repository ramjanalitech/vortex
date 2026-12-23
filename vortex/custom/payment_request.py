import frappe
import requests
from frappe import _


def get_campaign_name(doctype, settings):
	from vortex.custom.sales_invoice import get_enabled_campaign
	return get_enabled_campaign(doctype, settings)


def payment_request(doc, method=None):
	"""Payment Request on_submit: send the payment link on WhatsApp.

	Runs only when Whatsapp Setting has an enabled campaign row for "Payment Request"
	and the request references a Sales Order with a contact mobile.
	Never blocks the submit.
	"""
	settings = frappe.get_single("Whatsapp Setting")
	campaign_name = get_campaign_name("Payment Request", settings)
	if not campaign_name or not settings.url or not settings.api_key:
		return

	if doc.reference_doctype != "Sales Order" or not doc.reference_name:
		return

	mobile = frappe.db.get_value("Sales Order", doc.reference_name, "contact_mobile")
	if not mobile:
		frappe.msgprint(_("WhatsApp not sent: Sales Order {0} has no contact mobile").format(doc.reference_name))
		return

	data = {
		"apiKey": settings.api_key,
		"campaignName": campaign_name,
		"destination": mobile,
		"userName": doc.party,
		"source": "Payment Request",
		"media": {"url": "", "filename": doc.party},
		"templateParams": [str(doc.reference_name), doc.payment_url or ""],
		"tags": ["Payment Request"],
	}

	try:
		response = requests.post(settings.url, json=data, timeout=10)
		status = "Sent" if response.status_code == 200 else "Not Sent"
		response_text = response.text
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), f"WhatsApp failed for Payment Request {doc.name}")
		status, response_text = "Not Sent", str(e)

	try:
		frappe.get_doc({
			"doctype": "Whatsapp Log",
			"doctype_name": "Payment Request",
			"document_name": doc.name,
			"mobile_no": mobile,
			"status": status,
			"response": (response_text or "")[:140],
		}).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Failed to log WhatsApp for {doc.name}")

	if status == "Sent":
		frappe.msgprint(_("WhatsApp message sent to {0}").format(mobile))
	else:
		frappe.msgprint(_("WhatsApp message not sent: {0}").format(response_text))
