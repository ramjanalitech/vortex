"""Guest endpoints used by the public /customer-registration page.

Every call is authorised only by the secret token in the link. Only the
fields listed below can be written from the page; status, KYC results and
internal fields are set exclusively on the server.
"""

import base64
import json

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, get_datetime, get_url, now_datetime

from vortex.customer_registration import digilocker
from vortex.customer_registration.offline_ekyc import EKYCError, verify_offline_ekyc

DOCTYPE = "Customer Registration"
EDITABLE_FIELDS = (
	"company_name", "email_id", "billing_address", "city", "district", "state", "pincode",
	"contact_person", "designation", "alternate_phone", "website",
	"gstin", "pan", "cin_llpin", "msme_no", "legal_structure", "established_year", "premises",
	"business_role", "primary_products",
	"account_name", "bank_name", "bank_branch", "account_no", "ifsc", "account_type",
	"account_mode", "credit_limit_requested", "credit_days_requested",
	"trade_reference_1", "trade_reference_2",
	"signatory_name", "signatory_designation", "place",
)
PARTNER_FIELDS = ("full_name", "designation", "mobile", "pan", "residential_address", "pincode")
CHEQUE_FIELDS = ("cheque_no", "bank_name", "branch_city")
UPLOAD_FIELDS = ("gst_certificate", "pan_card", "cancelled_cheque", "security_cheques_scan")
UPLOAD_EXTENSIONS = ("pdf", "jpg", "jpeg", "png")
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
VERIFIED = ("Verified - Offline e-KYC", "Verified - DigiLocker")
EDITABLE_STATUSES = ("Link Sent", "In Progress")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def get_registration(token, for_update=True):
	"""Load the registration for a link token, or raise a customer-facing error."""
	name = frappe.db.get_value(DOCTYPE, {"token": token}, "name") if token and len(token) >= 32 else None
	if not name:
		frappe.throw(_("This registration link is not valid."), frappe.PermissionError)
	doc = frappe.get_doc(DOCTYPE, name)
	if for_update:
		if doc.status not in EDITABLE_STATUSES:
			frappe.throw(_("This registration has already been {0}.").format(_(doc.status).lower()))
		if doc.link_expires_on and get_datetime(doc.link_expires_on) < now_datetime():
			frappe.throw(_("This registration link has expired. Please ask us for a new link."))
	return doc


def public_data(doc):
	"""What the page is allowed to see."""
	data = {f: doc.get(f) for f in EDITABLE_FIELDS}
	data.update(
		{
			"mobile_no": doc.mobile_no,
			"status": doc.status,
			"kyc": {
				"status": doc.kyc_status,
				"name": doc.kyc_name,
				"last4": doc.aadhaar_last4,
				"mobile_matched": cint(doc.kyc_mobile_matched),
			},
			"partners": [
				dict(
					{f: row.get(f) for f in PARTNER_FIELDS},
					row=row.name,
					kyc_status=row.kyc_status,
					kyc_name=row.kyc_name,
					last4=row.aadhaar_last4,
				)
				for row in doc.partners
			],
			"security_cheques": [{f: row.get(f) for f in CHEQUE_FIELDS} for row in doc.security_cheques],
			"uploads": {f: (doc.get(f) or "").rsplit("/", 1)[-1] for f in UPLOAD_FIELDS if doc.get(f)},
			"declaration_accepted": cint(doc.declaration_accepted),
		}
	)
	return data


def _as_dict(value):
	if isinstance(value, str):
		value = json.loads(value or "{}")
	return value or {}


def _clean(value, limit=500):
	if value is None:
		return None
	if isinstance(value, (int, float)):
		return value
	return str(value).strip()[:limit]


def _mark_in_progress(doc):
	if doc.status == "Link Sent":
		doc.status = "In Progress"


def _save(doc):
	doc.flags.ignore_permissions = True
	doc.save(ignore_permissions=True)
	frappe.db.commit()


# ----------------------------------------------------------------------
# Form data
# ----------------------------------------------------------------------
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=300, seconds=60 * 60)
def save(token, data):
	doc = get_registration(token)
	data = _as_dict(data)

	for field in EDITABLE_FIELDS:
		if field in data:
			doc.set(field, _clean(data[field], 1000 if field in ("billing_address", "primary_products") else 200))

	if "partners" in data:
		existing = {row.name: row for row in doc.partners}
		rows = []
		for item in (data.get("partners") or [])[:10]:
			if not any((item.get(f) or "").strip() for f in PARTNER_FIELDS if isinstance(item.get(f), str)):
				continue
			row = existing.get(item.get("row"))  # keep KYC results of existing rows
			values = {f: _clean(item.get(f)) for f in PARTNER_FIELDS}
			if row:
				row.update(values)
				rows.append(row)
			else:
				rows.append(frappe._dict(values))
		doc.set("partners", [])
		for row in rows:
			doc.append("partners", row if isinstance(row, dict) else row.as_dict())

	if "security_cheques" in data:
		doc.set("security_cheques", [])
		for item in (data.get("security_cheques") or [])[:5]:
			if (item.get("cheque_no") or "").strip():
				doc.append("security_cheques", {f: _clean(item.get(f)) for f in CHEQUE_FIELDS})

	_mark_in_progress(doc)
	_save(doc)
	return public_data(doc)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=60, seconds=60 * 60)
def upload(token, fieldname, filename, filedata):
	doc = get_registration(token)
	if fieldname not in UPLOAD_FIELDS:
		frappe.throw(_("Unknown document."))
	extension = (filename or "").rsplit(".", 1)[-1].lower()
	if extension not in UPLOAD_EXTENSIONS:
		frappe.throw(_("Please upload a PDF, JPG or PNG file."))
	try:
		content = base64.b64decode(filedata.split(",", 1)[-1], validate=True)
	except Exception:
		frappe.throw(_("The file could not be read."))
	if len(content) > MAX_UPLOAD_BYTES:
		frappe.throw(_("The file is larger than 5 MB."))

	_replace_attachment(doc, fieldname, f"{fieldname}.{extension}", content)
	_mark_in_progress(doc)
	_save(doc)
	return public_data(doc)


def _replace_attachment(doc, fieldname, filename, content):
	old_url = doc.get(fieldname)
	if old_url:
		for old in frappe.get_all(
			"File",
			filters={
				"file_url": old_url,
				"attached_to_doctype": DOCTYPE,
				"attached_to_name": doc.name,
				"attached_to_field": fieldname,
			},
			pluck="name",
		):
			frappe.delete_doc("File", old, ignore_permissions=True)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{doc.name}-{filename}",
			"attached_to_doctype": DOCTYPE,
			"attached_to_name": doc.name,
			"attached_to_field": fieldname,
			"is_private": 1,
			"content": content,
		}
	)
	try:
		file_doc.save(ignore_permissions=True)
	except frappe.ValidationError:
		raise
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Registration upload failed for {doc.name}")
		frappe.throw(_("This file could not be read. Please upload a clear PDF or photo."))
	doc.set(fieldname, file_doc.file_url)


# ----------------------------------------------------------------------
# Aadhaar KYC
# ----------------------------------------------------------------------
def _target_row(doc, target):
	if target in (None, "", "signatory"):
		return None
	for row in doc.partners:
		if row.name == target:
			return row
	frappe.throw(_("Please save the partner details before verifying their Aadhaar."))


def _apply_kyc(doc, target, kyc, method):
	status = "Verified - DigiLocker" if method == "digilocker" else "Verified - Offline e-KYC"
	row = _target_row(doc, target)
	if row is not None:
		row.kyc_status = status
		row.kyc_name = kyc["name"]
		row.aadhaar_last4 = kyc["last4"]
		row.kyc_reference = kyc["reference_id"]
		row.kyc_verified_on = now_datetime()
		return

	doc.kyc_status = status
	doc.kyc_name = kyc["name"]
	doc.kyc_dob = kyc["dob"]
	doc.kyc_gender = kyc["gender"]
	doc.kyc_address = kyc["address"]
	doc.aadhaar_last4 = kyc["last4"]
	doc.kyc_reference = kyc["reference_id"]
	doc.kyc_verified_on = now_datetime()
	doc.kyc_mobile_matched = 1 if kyc.get("mobile_matched") else 0
	if kyc.get("photo_b64"):
		try:
			_replace_attachment(doc, "kyc_photo", "aadhaar-photo.jpg", base64.b64decode(kyc["photo_b64"]))
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Could not store Aadhaar photo for {doc.name}")


def _require_consent(consent):
	if not cint(consent):
		frappe.throw(_("Please give your consent to verify Aadhaar."))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=60 * 60)
def verify_aadhaar_file(token, target, filedata, share_code, consent=0):
	doc = get_registration(token)
	_require_consent(consent)
	_target_row(doc, target)

	settings = frappe.get_single("Customer Registration Settings")
	certificate = b""
	if settings.uidai_certificate:
		certificate = frappe.get_doc("File", {"file_url": settings.uidai_certificate}).get_content()
		if isinstance(certificate, str):
			certificate = certificate.encode()

	try:
		file_bytes = base64.b64decode(filedata.split(",", 1)[-1], validate=True)
	except Exception:
		frappe.throw(_("The file could not be read."))
	if len(file_bytes) > MAX_UPLOAD_BYTES:
		frappe.throw(_("The file is larger than 5 MB."))

	row = _target_row(doc, target)
	mobile = (row.mobile if row is not None else doc.mobile_no) or None
	try:
		kyc = verify_offline_ekyc(
			file_bytes, share_code, certificate, mobile=mobile, max_age_days=cint(settings.max_ekyc_age_days) or None
		)
	except EKYCError as e:
		frappe.throw(str(e), title=_("Aadhaar not verified"))

	if target in (None, "", "signatory"):
		doc.kyc_consent_on = now_datetime()
	_apply_kyc(doc, target, kyc, "offline")
	_mark_in_progress(doc)
	_save(doc)
	return public_data(doc)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=60 * 60)
def start_digilocker(token, target, consent=0):
	doc = get_registration(token)
	_require_consent(consent)
	_target_row(doc, target)
	try:
		url = digilocker.authorize_url(token, target or "signatory")
	except EKYCError as e:
		frappe.throw(str(e))
	if target in (None, "", "signatory"):
		doc.kyc_consent_on = now_datetime()
		_save(doc)
	return {"url": url}


@frappe.whitelist(allow_guest=True, methods=["GET"])
def digilocker_callback(code=None, state=None, error=None, error_description=None, **kwargs):
	context = digilocker.pop_state(state) if state else None
	if not context:
		return _redirect("/customer-registration?expired=1")

	page = f"/customer-registration?token={context['token']}"
	if error or not code:
		return _redirect(f"{page}&dl=cancelled")
	try:
		doc = get_registration(context["token"])
		kyc = digilocker.fetch_kyc(code, context["verifier"])
		_apply_kyc(doc, context["target"], kyc, "digilocker")
		_mark_in_progress(doc)
		_save(doc)
		return _redirect(f"{page}&dl=ok")
	except Exception:
		frappe.log_error(frappe.get_traceback(), "DigiLocker callback failed")
		return _redirect(f"{page}&dl=failed")


def _redirect(path):
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = get_url(path)


# ----------------------------------------------------------------------
# Submit
# ----------------------------------------------------------------------
REQUIRED = {
	"company_name": "Legal Company Name",
	"billing_address": "Registered / Billing Address",
	"city": "City",
	"state": "State",
	"pincode": "Pincode",
	"contact_person": "Primary Contact Person",
	"designation": "Designation",
	"email_id": "Official Email ID",
	"pan": "PAN",
	"legal_structure": "Legal Structure",
	"business_role": "Business Role",
	"account_name": "Beneficiary / Account Name",
	"bank_name": "Bank Name",
	"account_no": "Account No.",
	"ifsc": "IFSC",
	"account_type": "Account Type",
	"account_mode": "Account / Credit Mode",
	"pan_card": "PAN document",
	"cancelled_cheque": "Cancelled cheque",
	"signatory_name": "Authorized Signatory Name",
	"signatory_designation": "Signatory Designation",
	"place": "Place",
}


def missing_items(doc):
	missing = [label for field, label in REQUIRED.items() if not doc.get(field)]
	if doc.gstin and not doc.gst_certificate:
		missing.append("GST certificate")
	needed_partners = 1 if doc.legal_structure == "Proprietorship" else 2
	if len(doc.partners) < needed_partners:
		missing.append(f"At least {needed_partners} proprietor / partner / director details")
	if doc.account_mode == "Credit":
		if len(doc.security_cheques) < 2:
			missing.append("2 security cheque details")
		if not doc.security_cheques_scan:
			missing.append("Security cheques scan")
	if doc.kyc_status not in VERIFIED:
		missing.append("Aadhaar verification of the authorized signatory")
	return missing


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=30, seconds=60 * 60)
def submit(token, declaration=0, cheque_undertaking=0):
	doc = get_registration(token)
	missing = missing_items(doc)
	if missing:
		frappe.throw(
			_("Please complete:") + "<ul>" + "".join(f"<li>{_(m)}</li>" for m in missing) + "</ul>",
			title=_("Form incomplete"),
		)
	if not cint(declaration):
		frappe.throw(_("Please accept the declaration."))
	if doc.account_mode == "Credit" and not cint(cheque_undertaking):
		frappe.throw(_("Please accept the security cheque undertaking."))

	doc.declaration_accepted = 1
	doc.cheque_undertaking_accepted = 1 if doc.account_mode == "Credit" else 0
	doc.submitted_on = now_datetime()
	doc.submitted_ip = frappe.local.request_ip
	doc.status = "Submitted"
	_save(doc)
	_notify_staff(doc)
	return public_data(doc)


def _notify_staff(doc):
	emails = [e.strip() for e in (frappe.db.get_single_value("Customer Registration Settings", "notify_email") or "").split(",") if e.strip()]
	if not emails:
		return
	try:
		frappe.sendmail(
			recipients=emails,
			subject=_("Customer registration submitted: {0}").format(doc.company_name),
			message=_("{0} has submitted their registration. Review it here: {1}").format(
				frappe.utils.escape_html(doc.company_name),
				get_url(f"/app/customer-registration/{doc.name}"),
			),
			reference_doctype=DOCTYPE,
			reference_name=doc.name,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Registration notification failed for {doc.name}")
