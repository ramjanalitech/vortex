"""Daily consolidated WhatsApp payment reminders for Sales Invoices.

Runs every day at 10:00 (site time zone) when "Enable Invoice Reminders" is
ticked in Whatsapp Setting.

Every unpaid invoice gets a reminder on each day of "Reminder Days" (relative
to its due date, default "-2, -1, 0, 1, 2"): 2 days before, 1 day before, on
the due date, 1 day after and 2 days after. Reminders stop as soon as the
invoice is paid (outstanding 0), cancelled or returned.

One message per customer and template each day:
* Days <= 0 use the "Before Due Date Campaign" (payment due) and list the
  invoices that reach one of those days today.
* Days > 0 use the "After Due Date (Overdue) Campaign" and list all the
  customer's overdue invoices with the total overdue.
* Invoices that were already past the last reminder day, and never reminded,
  get one overdue reminder (backlog).

Each invoice/day pair is recorded in Whatsapp Log, so a re-run on the same day
does not send twice; failed sends are retried by the next run that day.

Template variables, in order:
  {{1}} customer name, {{2}} invoice numbers (comma separated), {{3}} total amount.
The templates have a document header: one PDF with all the listed invoices
(Sales Invoice default print format) is attached.
"""

import re
from collections import OrderedDict

import frappe
import requests
from frappe.utils import add_days, cint, flt, fmt_money, get_url, today

DUE = "due"
OVERDUE = "overdue"
# Log name for invoices that were already overdue (one-time reminder).
AFTER = "Sales Invoice Overdue Reminder"
LOG_PREFIX = "Sales Invoice Reminder"
DEFAULT_DAYS = "-2, -1, 0, 1, 2"

# WhatsApp template variables cannot hold new lines and are length-limited.
MAX_INVOICE_LIST_CHARS = 700
# Invoices printed into the attached PDF (oldest first); keeps the file small.
MAX_INVOICES_IN_PDF = 25


def send_invoice_reminders():
	settings = frappe.get_single("Whatsapp Setting")
	if not cint(settings.get("overdue_reminder")):
		return
	if not settings.url or not settings.api_key:
		frappe.log_error("Whatsapp Setting has no URL or API key.", "Invoice WhatsApp Reminder")
		return

	for reminder in build_reminders(settings):
		try:
			send_reminder(reminder, settings)
		except Exception:
			frappe.log_error(
				frappe.get_traceback(), f"Invoice reminder failed for {reminder['customer']}"
			)
		frappe.db.commit()


def get_reminder_days(settings):
	days = []
	for part in re.split(r"[,\s]+", settings.get("reminder_offsets") or DEFAULT_DAYS):
		if re.fullmatch(r"[+-]?\d+", part or ""):
			days.append(int(part))
	return sorted(set(days)) or [-2, -1, 0, 1, 2]


def stage_name(day):
	"""Whatsapp Log name for an invoice reminder on `day` relative to the due date."""
	if day < 0:
		return f"{LOG_PREFIX} {-day} Day Before"
	if day == 0:
		return f"{LOG_PREFIX} Due Date"
	return f"{LOG_PREFIX} {day} Day After"


def build_reminders(settings):
	"""Reminders to send today: one dict per customer and template."""
	campaigns = {
		DUE: (settings.get("due_reminder_campaign") or "").strip(),
		OVERDUE: (settings.get("overdue_reminder_campaign") or "").strip(),
	}
	days = get_reminder_days(settings)

	# (kind, customer) -> list of (log name, invoice) reached today
	triggers = OrderedDict()
	due_today = {}
	for day in days:
		kind = DUE if day <= 0 else OVERDUE
		if not campaigns[kind]:
			continue
		for inv in get_unpaid_invoices(add_days(today(), -day)):
			stage = stage_name(day)
			if not already_sent(stage, inv.name):
				triggers.setdefault((kind, inv.customer), []).append((stage, inv.name))
				if kind == DUE:
					due_today[inv.name] = inv

	# One-time reminder for invoices already past the last reminder day.
	if campaigns[OVERDUE]:
		last_day = max(max(days), 0)
		for inv in get_unpaid_invoices(["<", add_days(today(), -last_day)]):
			if not ever_reminded(inv.name):
				triggers.setdefault((OVERDUE, inv.customer), []).append((AFTER, inv.name))

	overdue_by_customer = OrderedDict()
	if any(kind == OVERDUE for kind, _ in triggers):
		for inv in get_unpaid_invoices(["<", today()]):
			overdue_by_customer.setdefault(inv.customer, []).append(inv)

	reminders = []
	for (kind, customer), mark_sent in triggers.items():
		if kind == DUE:
			names = [name for _, name in mark_sent]
			invoices = [due_today[n] for n in dict.fromkeys(names)]
		else:
			invoices = overdue_by_customer.get(customer, [])
		invoices = [inv for inv in invoices if not is_replacement_invoice(inv.name)]
		if not invoices:
			continue
		reminders.append(
			{
				"kind": kind,
				"campaign": campaigns[kind],
				"customer": customer,
				"customer_name": invoices[0].customer_name or customer,
				"mobile": get_mobile(customer, invoices),
				"invoices": [inv.name for inv in invoices],
				"total": sum(flt(inv.outstanding_amount) for inv in invoices),
				"mark_sent": mark_sent,
			}
		)
	return reminders


def get_unpaid_invoices(due_date_filter):
	return frappe.get_all(
		"Sales Invoice",
		filters={
			"docstatus": 1,
			"is_return": 0,
			"outstanding_amount": [">", 0],
			"due_date": due_date_filter,
		},
		fields=["name", "customer", "customer_name", "contact_mobile", "due_date", "outstanding_amount"],
		order_by="due_date asc, name asc",
	)


def is_replacement_invoice(name):
	from vortex.custom.sales_invoice import is_replacement

	return is_replacement(frappe.get_cached_doc("Sales Invoice", name))


def ever_reminded(invoice):
	return frappe.db.exists(
		"Whatsapp Log",
		{
			"doctype_name": ["in", [AFTER, "Sales Invoice Due Reminder"]],
			"document_name": invoice,
			"status": "Sent",
		},
	) or frappe.db.exists(
		"Whatsapp Log",
		{"doctype_name": ["like", f"{LOG_PREFIX} %"], "document_name": invoice, "status": "Sent"},
	)


def get_mobile(customer, invoices):
	from vortex.custom.general_ledger import get_customer_mobile

	mobile = get_customer_mobile(customer)
	if not mobile:
		for inv in reversed(invoices):
			mobile = re.sub(r"[^\d]", "", inv.contact_mobile or "")
			if mobile:
				break
	return mobile or None


def format_invoice_list(names):
	text = ", ".join(names)
	if len(text) <= MAX_INVOICE_LIST_CHARS:
		return text
	shown = []
	for name in names:
		if len(", ".join(shown + [name])) > MAX_INVOICE_LIST_CHARS - 20:
			break
		shown.append(name)
	return ", ".join(shown) + f" and {len(names) - len(shown)} more"


def template_params(reminder):
	return [
		reminder["customer_name"],
		format_invoice_list(reminder["invoices"]),
		fmt_money(reminder["total"], precision=2),
	]


def already_sent(kind, invoice):
	return frappe.db.exists(
		"Whatsapp Log", {"doctype_name": kind, "document_name": invoice, "status": "Sent"}
	)


def send_reminder(reminder, settings):
	if not reminder["mobile"]:
		frappe.log_error(
			f"No mobile number for customer {reminder['customer']}; {reminder['kind']} reminder not sent.",
			"Invoice WhatsApp Reminder",
		)
		return {"status": "Skipped"}

	file_url = make_invoices_pdf(reminder)
	data = {
		"apiKey": settings.api_key,
		"media": {"url": file_url, "filename": pdf_display_name(reminder)},
		"campaignName": reminder["campaign"],
		"destination": reminder["mobile"],
		"userName": reminder["customer_name"],
		"source": f"Sales Invoice {reminder['kind'].title()} Reminder",
		"templateParams": template_params(reminder),
		"tags": ["Sales Invoice", "Reminder"],
	}

	try:
		response = requests.post(settings.url, json=data, timeout=15)
		status = "Sent" if response.status_code == 200 else "Not Sent"
		response_text = response.text
	except requests.RequestException as e:
		status, response_text = "Not Sent", str(e)

	# One log row per invoice and reminder day, so each is sent only once.
	for stage, invoice in reminder["mark_sent"]:
		frappe.get_doc(
			{
				"doctype": "Whatsapp Log",
				"doctype_name": stage,
				"document_name": invoice,
				"customer": reminder["customer"],
				"url": file_url,
				"status": status,
				"response": (response_text or "")[:140],
			}
		).insert(ignore_permissions=True)

	return {"status": status, "message": response_text}


def pdf_display_name(reminder):
	kind = "Overdue Invoices" if reminder["kind"] == OVERDUE else "Due Invoices"
	return f"{kind} - {reminder['customer_name']}.pdf"


def make_invoices_pdf(reminder):
	"""One public PDF with the print of every listed invoice."""
	from io import BytesIO

	from pypdf import PdfReader, PdfWriter

	print_format = (
		frappe.db.get_value(
			"Property Setter",
			{"doc_type": "Sales Invoice", "property": "default_print_format"},
			"value",
		)
		or None
	)

	writer = PdfWriter()
	for name in reminder["invoices"][:MAX_INVOICES_IN_PDF]:
		pdf = frappe.get_print("Sales Invoice", name, print_format=print_format, as_pdf=True)
		for page in PdfReader(BytesIO(pdf)).pages:
			writer.add_page(page)

	out = BytesIO()
	writer.write(out)

	safe_customer = re.sub(r"[^A-Za-z0-9]+", "_", reminder["customer"]).strip("_")[:40]
	prefix = "Overdue" if reminder["kind"] == OVERDUE else "Due"
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			# Random part keeps the public URL from being guessed.
			"file_name": f"{prefix}_Invoices_{safe_customer}_{frappe.generate_hash(length=8)}.pdf",
			"attached_to_doctype": "Customer",
			"attached_to_name": reminder["customer"],
			"is_private": 0,
			"content": out.getvalue(),
		}
	)
	file_doc.save(ignore_permissions=True)
	return get_url(file_doc.file_url)
