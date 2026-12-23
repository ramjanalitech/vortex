# Copyright (c) 2026, RamjanAli and contributors
# For license information, please see license.txt

import secrets

import frappe
import requests
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, get_url, now_datetime

from vortex.customer_registration.validation import (
	clean_upper,
	is_valid_gstin,
	is_valid_ifsc,
	is_valid_mobile,
	is_valid_pan,
	is_valid_pincode,
	normalize_mobile,
)

ATTACH_FIELDS = ("gst_certificate", "pan_card", "cancelled_cheque", "security_cheques_scan", "kyc_photo")
OPEN_STATUSES = ("Draft", "Link Sent", "In Progress")
VERIFIED = ("Verified - Offline e-KYC", "Verified - DigiLocker")


def get_settings():
	return frappe.get_cached_doc("Customer Registration Settings")


class CustomerRegistration(Document):
	def before_insert(self):
		self.token = secrets.token_urlsafe(32)

	def validate(self):
		self.normalize()
		self.validate_formats()

	def normalize(self):
		for field in ("gstin", "pan", "ifsc"):
			if self.get(field):
				self.set(field, clean_upper(self.get(field)))
		if self.mobile_no:
			self.mobile_no = normalize_mobile(self.mobile_no)
		for row in self.partners:
			if row.pan:
				row.pan = clean_upper(row.pan)
		if self.account_mode != "Credit":
			self.security_cheques = []

	def validate_formats(self):
		errors = []
		if self.mobile_no and not is_valid_mobile(self.mobile_no):
			errors.append(_("Mobile number must be a 10-digit Indian mobile number."))
		if self.gstin and not is_valid_gstin(self.gstin):
			errors.append(_("GSTIN {0} is not valid.").format(self.gstin))
		if self.pan and not is_valid_pan(self.pan):
			errors.append(_("PAN {0} is not valid.").format(self.pan))
		if self.gstin and self.pan and is_valid_gstin(self.gstin) and self.gstin[2:12] != self.pan:
			errors.append(_("PAN does not match the PAN inside the GSTIN ({0}).").format(self.gstin[2:12]))
		if self.ifsc and not is_valid_ifsc(self.ifsc):
			errors.append(_("IFSC {0} is not valid.").format(self.ifsc))
		if self.pincode and not is_valid_pincode(self.pincode):
			errors.append(_("Pincode must be 6 digits."))
		for row in self.partners:
			if row.pan and not is_valid_pan(row.pan):
				errors.append(_("Partner {0}: PAN {1} is not valid.").format(row.idx, row.pan))
			if row.mobile and not is_valid_mobile(row.mobile):
				errors.append(_("Partner {0}: mobile number is not valid.").format(row.idx))
		if errors:
			frappe.throw("<br>".join(errors), title=_("Please correct these fields"))

	# ------------------------------------------------------------------
	# Link
	# ------------------------------------------------------------------
	def get_link(self):
		return get_url(f"/customer-registration?token={self.token}")

	@frappe.whitelist()
	def send_link(self, regenerate=0):
		"""Send (or re-send) the registration link to the customer's WhatsApp."""
		self.check_permission("write")
		if self.status not in OPEN_STATUSES:
			frappe.throw(_("The link can only be sent while the registration is open (status: {0}).").format(self.status))
		if cint(regenerate) or not self.token:
			self.token = secrets.token_urlsafe(32)

		settings = get_settings()
		self.link_expires_on = add_days(now_datetime(), cint(settings.link_validity_days) or 7)
		if self.status == "Draft":
			self.status = "Link Sent"
		self.save()

		link = self.get_link()
		whatsapp = send_link_on_whatsapp(self, link, settings)
		return {"link": link, "whatsapp": whatsapp}

	# ------------------------------------------------------------------
	# Approval
	# ------------------------------------------------------------------
	@frappe.whitelist()
	def reject(self, reason):
		self.check_permission("write")
		if self.status in ("Approved", "Rejected"):
			frappe.throw(_("Registration is already {0}.").format(self.status))
		if not (reason or "").strip():
			frappe.throw(_("Please give a reason for rejection."))
		self.status = "Rejected"
		self.rejection_reason = reason.strip()
		self.save()

	@frappe.whitelist()
	def approve(self):
		self.check_permission("write")
		if self.status != "Submitted":
			frappe.throw(_("Only a submitted registration can be approved (status: {0}).").format(self.status))
		if self.kyc_status not in VERIFIED:
			frappe.throw(_("The authorized signatory's Aadhaar KYC is not verified."))
		if self.customer:
			frappe.throw(_("Customer {0} is already linked.").format(self.customer))

		customer = self.create_customer()
		self.customer = customer.name
		self.status = "Approved"
		self.approved_by = frappe.session.user
		self.approved_on = now_datetime()
		self.save()
		return customer.name

	def create_customer(self):
		settings = get_settings()
		customer = frappe.new_doc("Customer")
		customer.customer_name = self.company_name
		customer.customer_type = "Individual" if self.legal_structure == "Proprietorship" else "Company"
		customer.customer_group = (
			self.customer_group
			or settings.default_customer_group
			or frappe.db.get_single_value("Selling Settings", "customer_group")
		)
		customer.territory = (
			self.territory
			or settings.default_territory
			or frappe.db.get_single_value("Selling Settings", "territory")
		)
		if not customer.customer_group or not customer.territory:
			frappe.throw(
				_("Set Customer Group and Territory under 'For Internal Office Use' (or defaults in Customer Registration Settings) before approving.")
			)
		customer.tax_id = self.gstin or self.pan
		if customer.meta.has_field("pan") and self.pan:
			customer.pan = self.pan
		if customer.meta.has_field("gstin") and self.gstin:
			customer.gstin = self.gstin

		company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
		if flt(self.approved_credit_limit) and company:
			customer.append("credit_limits", {"company": company, "credit_limit": flt(self.approved_credit_limit)})
		if cint(self.approved_credit_days):
			customer.payment_terms = get_or_create_payment_terms(cint(self.approved_credit_days))
		customer.insert()

		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": self.company_name,
				"address_type": "Billing",
				"address_line1": (self.billing_address or self.city or "-")[:140],
				"address_line2": (self.billing_address or "")[140:280] or None,
				"city": self.city or self.district or "-",
				"county": self.district,
				"state": self.state,
				"pincode": self.pincode,
				"country": "India",
				"email_id": self.email_id,
				"phone": self.mobile_no,
				"is_primary_address": 1,
				"links": [{"link_doctype": "Customer", "link_name": customer.name}],
			}
		)
		if address.meta.has_field("gstin") and self.gstin:
			address.gstin = self.gstin
		address.insert()

		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": self.contact_person or self.signatory_name or self.company_name,
				"designation": self.designation,
				"is_primary_contact": 1,
				"links": [{"link_doctype": "Customer", "link_name": customer.name}],
			}
		)
		if self.email_id:
			contact.append("email_ids", {"email_id": self.email_id, "is_primary": 1})
		if self.mobile_no:
			contact.append("phone_nos", {"phone": self.mobile_no, "is_primary_mobile_no": 1})
		if self.alternate_phone:
			contact.append("phone_nos", {"phone": self.alternate_phone})
		contact.insert()

		customer.reload()
		customer.customer_primary_address = address.name
		customer.customer_primary_contact = contact.name
		customer.save()

		self.copy_attachments_to(customer)
		customer.add_comment(
			"Info",
			_("Created from Customer Registration {0}").format(
				f'<a href="/app/customer-registration/{self.name}">{self.name}</a>'
			),
		)
		return customer

	def copy_attachments_to(self, customer):
		for field in ("gst_certificate", "pan_card", "cancelled_cheque", "security_cheques_scan"):
			file_url = self.get(field)
			if not file_url:
				continue
			frappe.get_doc(
				{
					"doctype": "File",
					"file_url": file_url,
					"file_name": file_url.rsplit("/", 1)[-1],
					"attached_to_doctype": "Customer",
					"attached_to_name": customer.name,
					"is_private": 1,
				}
			).insert(ignore_permissions=True)


def get_or_create_payment_terms(days):
	name = f"Net {days} Days"
	if frappe.db.exists("Payment Terms Template", name):
		return name
	template = frappe.get_doc(
		{
			"doctype": "Payment Terms Template",
			"template_name": name,
			"terms": [
				{
					"invoice_portion": 100,
					"due_date_based_on": "Day(s) after invoice date",
					"credit_days": days,
				}
			],
		}
	)
	template.insert(ignore_permissions=True)
	return template.name


def send_link_on_whatsapp(doc, link, settings):
	"""Send the link through the AiSensy campaign configured in settings.

	Returns a short status dict; never raises, so staff can still copy the link.
	"""
	campaign = settings.whatsapp_campaign_name
	if not campaign:
		return {"status": "Skipped", "message": _("No WhatsApp campaign set in Customer Registration Settings.")}

	wa = frappe.get_single("Whatsapp Setting")
	if not wa.url or not wa.api_key:
		return {"status": "Skipped", "message": _("Whatsapp Setting has no URL / API key.")}

	data = {
		"apiKey": wa.api_key,
		"campaignName": campaign,
		"destination": doc.mobile_no,
		"userName": doc.contact_person or doc.company_name,
		"source": "Customer Registration",
		"templateParams": [doc.company_name, link],
		"tags": ["Customer Registration"],
	}
	try:
		response = requests.post(wa.url, json=data, timeout=10)
		status = "Sent" if response.status_code == 200 else "Not Sent"
		message = response.text
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), f"Registration link WhatsApp failed for {doc.name}")
		status, message = "Not Sent", str(e)

	try:
		frappe.get_doc(
			{
				"doctype": "Whatsapp Log",
				"doctype_name": "Customer Registration",
				"document_name": doc.name,
				"status": status,
				"response": (message or "")[:140],
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Failed to log WhatsApp for {doc.name}")

	return {"status": status, "message": message}
