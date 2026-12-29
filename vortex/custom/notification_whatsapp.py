"""WhatsApp (AiSensy) channel for Frappe's Notification doctype.

Setup (run after every migrate, safe to repeat): adds "WhatsApp" to
Notification > Channel and the fields "AiSensy Campaign Name" and
"Template Parameters".

Sending: vortex.overrides.sms_settings.CustomNotification calls
send_whatsapp_notification() when the channel is WhatsApp. Recipients come from
the Notification's Recipients table (a Phone/Mobile field of the document, the
owner, or users of a role), exactly as for SMS. Every send goes to Whatsapp Log.

Template Parameters: one AiSensy template variable per line ({{1}}, {{2}}, ...),
each line rendered with Jinja, e.g.
    {{ doc.customer_name }}
    {{ doc.name }}
    {{ doc.get_formatted("grand_total") }}
"""

import re

import frappe
import requests
from frappe import _
from frappe.utils import get_url

CHANNEL = "WhatsApp"
SHOW_FOR_WHATSAPP = "eval:doc.channel==='WhatsApp'"


def setup_notification_channel():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	options = (frappe.get_meta("Notification").get_field("channel").options or "").split("\n")
	if CHANNEL not in options:
		make_property_setter(
			"Notification", "channel", "options", "\n".join(options + [CHANNEL]), "Text",
			validate_fields_for_doctype=False,
		)

	# The plain-text Message is not used by WhatsApp: the approved template is.
	make_property_setter(
		"Notification", "message", "depends_on",
		"eval: !doc.email_template && doc.channel !== 'WhatsApp'", "Data",
		validate_fields_for_doctype=False,
	)

	create_custom_fields(
		{
			"Notification": [
				{
					"fieldname": "whatsapp_campaign",
					"label": "AiSensy Campaign Name",
					"fieldtype": "Data",
					"insert_after": "message_sb",
					"depends_on": SHOW_FOR_WHATSAPP,
					"mandatory_depends_on": SHOW_FOR_WHATSAPP,
					"description": "Campaign name in AiSensy (its approved template is sent). "
					"API URL and key come from Whatsapp Setting.",
				},
				{
					"fieldname": "whatsapp_template_params",
					"label": "Template Parameters",
					"fieldtype": "Code",
					"options": "Jinja",
					"insert_after": "whatsapp_campaign",
					"depends_on": SHOW_FOR_WHATSAPP,
					"description": "One line per template variable, in order ({{1}}, {{2}}, ...). "
					"Jinja allowed, e.g. {{ doc.customer_name }}. Leave empty if the template has no "
					"variables. Tick Attach Print below to send the document PDF.",
				},
			]
		},
		update=True,
	)


def send_whatsapp_notification(notification, doc, context):
	settings = frappe.get_single("Whatsapp Setting")
	if not settings.url or not settings.api_key:
		frappe.throw(_("Whatsapp Setting has no URL or API key."))

	campaign = (notification.get("whatsapp_campaign") or "").strip()
	if not campaign:
		frappe.throw(_("Notification {0} has no AiSensy Campaign Name.").format(notification.name))

	receivers = []
	for number in notification.get_receiver_list(doc, context):
		digits = re.sub(r"[^\d]", "", str(number or ""))
		if digits and digits not in receivers:
			receivers.append(digits)
	if not receivers:
		return

	params = render_params(notification.get("whatsapp_template_params"), context)
	media = get_media(notification, doc)
	user_name = (
		doc.get("customer_name") or doc.get("party_name") or doc.get("supplier_name") or doc.get("title")
		or doc.name
	)

	for mobile in receivers:
		data = {
			"apiKey": settings.api_key,
			"campaignName": campaign,
			"destination": mobile,
			"userName": str(user_name),
			"source": f"Notification: {notification.name}",
			"templateParams": params,
			"tags": [doc.doctype, "Notification"],
		}
		if media:
			data["media"] = media

		try:
			response = requests.post(settings.url, json=data, timeout=15)
			status = "Sent" if response.status_code == 200 else "Not Sent"
			response_text = response.text
		except requests.RequestException as e:
			status, response_text = "Not Sent", str(e)

		log(doc, mobile, media, status, response_text)


def render_params(template, context):
	params = []
	for line in (template or "").splitlines():
		if not line.strip():
			continue
		value = frappe.render_template(line, context)
		# WhatsApp rejects new lines, tabs and long runs of spaces inside variables,
		# and AiSensy rejects empty ones.
		value = re.sub(r"\s+", " ", frappe.utils.strip_html_tags(str(value))).strip()
		params.append(value or "-")
	return params


def get_media(notification, doc):
	if notification.attach_print:
		attachment = frappe.attach_print(
			doc.doctype, doc.name, print_format=notification.print_format, doc=doc
		)
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				# Random part keeps the public URL from being guessed.
				"file_name": f"{re.sub(r'[^A-Za-z0-9-]+', '_', doc.name)}_{frappe.generate_hash(length=8)}.pdf",
				"attached_to_doctype": doc.doctype,
				"attached_to_name": doc.name,
				"is_private": 0,
				"content": attachment["fcontent"],
			}
		)
		file_doc.save(ignore_permissions=True)
		return {"url": get_url(file_doc.file_url), "filename": f"{doc.name}.pdf"}

	if notification.attach_files == "From Field" and notification.from_attach_field:
		file_url = doc.get(notification.from_attach_field)
		# Only public files can be fetched by WhatsApp.
		if file_url and file_url.startswith("/files/"):
			return {"url": get_url(file_url), "filename": file_url.rsplit("/", 1)[-1]}

	return None


def log(doc, mobile, media, status, response_text):
	customer = doc.get("customer") if doc.meta.get_field("customer") else None
	if customer and not frappe.db.exists("Customer", customer):
		customer = None
	try:
		frappe.get_doc(
			{
				"doctype": "Whatsapp Log",
				"doctype_name": doc.doctype,
				"document_name": f"{doc.name} -> {mobile}",
				"customer": customer,
				"url": (media or {}).get("url"),
				"status": status,
				"response": (response_text or "")[:140],
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Failed to log WhatsApp notification for {doc.name}")
