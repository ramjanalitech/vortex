"""Send a customer's General Ledger (statement) on WhatsApp.

Used by the "Whatsapp Send" button on the General Ledger report
(vortex/public/js/general_ledger_whatsapp.js). The campaign comes from the
Whatsapp Setting "Whatsapp Campaign Report" row for the General Ledger report
with Enable ticked (or, as a fallback, a "GL Entry" row in the campaign table).
"""

import json
import re

import frappe
import requests
from frappe import _
from frappe.utils import cint, flt, fmt_money, formatdate, get_url
from frappe.utils.pdf import get_pdf

from vortex.custom.sales_invoice import get_enabled_campaign

REPORT_NAME = "General Ledger"
CAMPAIGN_DOCTYPE = "GL Entry"  # fallback row in the doctype campaign table
STATEMENT_TEMPLATE = "templates/general_ledger_statement.html"  # copy of ERPNext's GL print layout


@frappe.whitelist()
def send_ledger_whatsapp(filters):
	filters = frappe._dict(json.loads(filters) if isinstance(filters, str) else filters)

	if not frappe.get_doc("Report", "General Ledger").is_permitted():
		frappe.throw(_("You are not allowed to use the General Ledger report."), frappe.PermissionError)

	customer = get_single_customer(filters)
	frappe.has_permission("Customer", "read", customer, throw=True)

	settings = frappe.get_single("Whatsapp Setting")
	campaign = get_report_campaign(REPORT_NAME, settings) or get_enabled_campaign(
		CAMPAIGN_DOCTYPE, settings
	)
	if not campaign:
		frappe.throw(
			_(
				"No enabled WhatsApp campaign for the ledger. In Whatsapp Setting, under "
				"Whatsapp Campaign Report, add <b>General Ledger</b> with your AiSensy campaign "
				"name and tick Enable."
			)
		)

	if not settings.url or not settings.api_key:
		frappe.throw(_("Whatsapp Setting is missing the URL or API key."))

	customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	mobile = get_customer_mobile(customer)
	if not mobile:
		frappe.throw(
			_("Customer {0} has no mobile number. Add it on the Customer or its primary Contact.").format(
				customer_name
			)
		)

	pdf, closing_balance = build_ledger_pdf(filters, customer, customer_name)
	file_url = save_public_pdf(pdf, customer, filters)

	data = {
		"apiKey": settings.api_key,
		"campaignName": campaign,
		"destination": mobile,
		"userName": customer_name,
		"source": "General Ledger",
		"media": {"url": file_url, "filename": f"Ledger {customer_name}.pdf"},
		# "Dear {{1}}, ... statement for {{2}} to {{3}}. Closing Balance: ₹{{4}} ..."
		"templateParams": [
			customer_name,
			formatdate(filters.from_date, "dd-MM-yyyy"),
			formatdate(filters.to_date, "dd-MM-yyyy"),
			format_balance(closing_balance),
		],
		"tags": ["General Ledger"],
	}

	try:
		response = requests.post(settings.url, json=data, timeout=15)
		status = "Sent" if response.status_code == 200 else "Not Sent"
		response_text = response.text
	except requests.RequestException as e:
		status, response_text = "Not Sent", str(e)

	log_whatsapp(customer, mobile, file_url, status, response_text)

	if status == "Sent":
		return {"status": status, "mobile": mobile, "customer": customer_name}

	try:
		reason = json.loads(response_text).get("errorMessage") or response_text
	except Exception:
		reason = response_text
	frappe.throw(_("WhatsApp not sent to {0} ({1}): {2}").format(customer_name, mobile, reason))


def get_report_campaign(report, settings):
	for row in settings.get("whatsapp_campaign_report") or []:
		name = (row.get("campaign_name") or "").strip()
		if row.get("campaign_report") == report and cint(row.get("enable")) and name:
			return name
	return None


def get_single_customer(filters):
	if filters.get("party_type") != "Customer":
		frappe.throw(_("Set the filter Party Type = Customer first."))

	party = filters.get("party") or []
	if isinstance(party, str):
		party = [party]
	if len(party) != 1:
		frappe.throw(_("Select exactly one Customer in the Party filter."))
	if not frappe.db.exists("Customer", party[0]):
		frappe.throw(_("Customer {0} not found.").format(party[0]))
	return party[0]


def get_customer_mobile(customer):
	mobile = frappe.db.get_value("Customer", customer, "mobile_no")

	if not mobile:
		contact = frappe.db.get_value("Customer", customer, "customer_primary_contact")
		if contact:
			mobile = frappe.db.get_value("Contact", contact, "mobile_no")

	if not mobile:
		contacts = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": "Customer", "link_name": customer, "parenttype": "Contact"},
			pluck="parent",
		)
		for contact in contacts:
			mobile = frappe.db.get_value("Contact", contact, "mobile_no")
			if mobile:
				break

	return re.sub(r"[^\d]", "", mobile or "") or None


def build_ledger_pdf(filters, customer, customer_name):
	from erpnext import get_company_currency
	from erpnext.accounts.party import get_party_account_currency
	from erpnext.accounts.report.general_ledger.general_ledger import execute
	from frappe.www.printview import get_print_style

	if not filters.get("company") or not filters.get("from_date") or not filters.get("to_date"):
		frappe.throw(_("Company, From Date and To Date filters are required."))

	report_filters = frappe._dict(filters)
	report_filters.update(
		{
			"party_type": "Customer",
			"party": [customer],
			"party_name": [customer_name],
			"tax_id": frappe.db.get_value("Customer", customer, "tax_id") or None,
			"presentation_currency": filters.get("presentation_currency")
			or get_party_account_currency("Customer", customer, filters.company)
			or get_company_currency(filters.company),
		}
	)

	columns, data = execute(report_filters)[:2]
	if not data:
		frappe.throw(_("No ledger entries for {0} in this period.").format(customer_name))

	rows = [row for row in data if isinstance(row, dict)]
	for row in rows:
		if row.get("account"):
			row["account"] = row["account"].replace("'", "")

	currency = report_filters.presentation_currency
	body = frappe.render_template(
		STATEMENT_TEMPLATE,
		{
			"filters": report_filters,
			"filter_summary": get_filter_summary(report_filters, customer, customer_name),
			"data": rows,
			"currency": currency,
			"letter_head": get_company_letter_head(filters.company, customer_name),
		},
	)
	html = frappe.render_template(
		"frappe/www/printview.html",
		{
			"body": body,
			"print_style": get_print_style(),
			"title": f"Statement Of Accounts - {customer_name}",
			"no_action_banner": 1,
			"lang": frappe.local.lang,
			"layout_direction": "ltr",
		},
	)
	return get_pdf(html, {"orientation": "Landscape"}), get_closing_balance(rows)


def get_closing_balance(rows):
	"""Balance (Dr - Cr) of the report's last "Closing" row."""
	for row in reversed(rows):
		if "Closing" in (row.get("account") or ""):
			if row.get("balance") is not None:
				return flt(row.get("balance"))
			return flt(row.get("debit")) - flt(row.get("credit"))
	return flt(rows[-1].get("balance")) if rows else 0.0


def format_balance(balance):
	"""3,400.00 Dr (customer owes) / 3,400.00 Cr (advance / we owe), Indian grouping."""
	amount = fmt_money(abs(flt(balance)), precision=2)
	if not flt(balance, 2):
		return amount
	return f"{amount} {'Dr' if balance > 0 else 'Cr'}"


# Report filters shown in the strip under the title, in the report's order.
FILTER_LABELS = (
	("company", "Company"),
	("finance_book", "Finance Book"),
	("from_date", "From Date"),
	("to_date", "To Date"),
	("account", "Account"),
	("voucher_no", "Voucher No"),
	("party_type", "Party Type"),
	("party", "Party"),
	("party_name", "Party Name"),
	("categorize_by", "Categorize by"),
	("cost_center", "Cost Center"),
	("project", "Project"),
	("presentation_currency", "Currency"),
	("include_dimensions", "Consider Accounting Dimensions"),
	("include_default_book_entries", "Include Default FB Entries"),
	("show_opening_entries", "Show Opening Entries"),
	("show_cancelled_entries", "Show Cancelled Entries"),
)
CHECK_FILTERS = {
	"include_dimensions",
	"include_default_book_entries",
	"show_opening_entries",
	"show_cancelled_entries",
}


def get_filter_summary(filters, customer, customer_name):
	summary = []
	for fieldname, label in FILTER_LABELS:
		value = filters.get(fieldname)
		if fieldname == "party":
			value = customer
		elif fieldname == "party_name":
			value = customer_name
		elif fieldname == "presentation_currency" and value == frappe.get_cached_value(
			"Company", filters.company, "default_currency"
		):
			continue

		if fieldname in CHECK_FILTERS:
			if not cint(value):
				continue
			value = _("Yes")
		elif fieldname in ("from_date", "to_date"):
			value = formatdate(value)
		elif isinstance(value, (list, tuple)):
			value = ", ".join(str(v) for v in value if v)

		if value:
			summary.append((_(label), value))
	return summary


def get_company_letter_head(company, customer_name):
	"""Company's Default Letter Head, else the site default; rendered like a print."""
	from erpnext.setup.doctype.company.company import get_default_company_address
	from frappe.www.printview import get_letter_head

	name = frappe.db.get_value("Company", company, "default_letter_head")
	if not name or cint(frappe.db.get_value("Letter Head", name, "disabled")):
		name = frappe.db.get_value("Letter Head", {"is_default": 1, "disabled": 0}, "name")
	if not name:
		return None

	letter_head = frappe._dict(get_letter_head(frappe._dict(letter_head=name), 0) or {})
	# Letter heads are Jinja written for documents: give them a document-like context.
	doc = frappe._dict(
		doctype=_("Statement Of Accounts"),
		name=customer_name,
		company=company,
		company_address=get_default_company_address(company),
	)
	for key in ("content", "footer"):
		if letter_head.get(key):
			letter_head[key] = frappe.render_template(letter_head[key], {"doc": doc})
	return letter_head


def save_public_pdf(pdf, customer, filters):
	# Random part keeps the public URL from being guessed.
	file_name = "Ledger_{0}_{1}_{2}_{3}.pdf".format(
		re.sub(r"[^A-Za-z0-9]+", "_", customer).strip("_")[:40],
		formatdate(filters.from_date, "dd-MM-yyyy"),
		formatdate(filters.to_date, "dd-MM-yyyy"),
		frappe.generate_hash(length=8),
	)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": "Customer",
			"attached_to_name": customer,
			"is_private": 0,
			"content": pdf,
		}
	)
	file_doc.save(ignore_permissions=True)
	return get_url(file_doc.file_url)


def log_whatsapp(customer, mobile, file_url, status, response_text):
	try:
		frappe.get_doc(
			{
				"doctype": "Whatsapp Log",
				"doctype_name": "General Ledger",
				"document_name": customer,
				"customer": customer,
				"mobile_no": mobile,
				"url": file_url,
				"status": status,
				"response": (response_text or "")[:140],
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Failed to log ledger WhatsApp for {customer}")
