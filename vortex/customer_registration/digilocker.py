"""DigiLocker (MeriPehchaan) OAuth 2.0 + PKCE: fetch the user's e-Aadhaar.

Needs an approved DigiLocker Partner / Requester account. The endpoint URLs
are configurable in Customer Registration Settings because DigiLocker has
moved them before.
"""

import base64
import hashlib
import secrets
from urllib.parse import urlencode

import frappe
import requests
from lxml import etree

from vortex.customer_registration.offline_ekyc import EKYCError

STATE_TTL = 15 * 60


def _settings():
	settings = frappe.get_single("Customer Registration Settings")
	if not settings.digilocker_enabled:
		raise EKYCError("DigiLocker verification is not available yet. Please use the Aadhaar file option.")
	return settings


def is_enabled():
	return bool(frappe.db.get_single_value("Customer Registration Settings", "digilocker_enabled"))


def authorize_url(registration_token, target):
	settings = _settings()
	verifier = secrets.token_urlsafe(64)[:96]
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
	state = secrets.token_urlsafe(24)
	frappe.cache.set_value(
		f"creg_digilocker:{state}",
		{"token": registration_token, "target": target, "verifier": verifier},
		expires_in_sec=STATE_TTL,
	)
	params = {
		"response_type": "code",
		"client_id": settings.digilocker_client_id,
		"redirect_uri": settings.digilocker_redirect_uri,
		"state": state,
		"code_challenge": challenge,
		"code_challenge_method": "S256",
	}
	return f"{settings.digilocker_authorize_url}?{urlencode(params)}"


def pop_state(state):
	key = f"creg_digilocker:{state}"
	context = frappe.cache.get_value(key)
	frappe.cache.delete_value(key)
	return context


def fetch_kyc(code, verifier):
	"""Exchange the code and read the e-Aadhaar. Returns the same shape as offline e-KYC."""
	settings = _settings()
	response = requests.post(
		settings.digilocker_token_url,
		data={
			"code": code,
			"grant_type": "authorization_code",
			"client_id": settings.digilocker_client_id,
			"client_secret": settings.get_password("digilocker_client_secret"),
			"redirect_uri": settings.digilocker_redirect_uri,
			"code_verifier": verifier,
		},
		timeout=20,
	)
	if response.status_code != 200:
		frappe.log_error(response.text[:2000], "DigiLocker token exchange failed")
		raise EKYCError("DigiLocker sign-in failed. Please try again.")
	token = response.json()
	access_token = token.get("access_token")
	if not access_token:
		raise EKYCError("DigiLocker did not return an access token.")

	kyc = {
		"name": token.get("name") or "",
		"dob": token.get("dob") or "",
		"gender": {"M": "Male", "F": "Female", "T": "Transgender"}.get(token.get("gender"), token.get("gender") or ""),
		"address": "",
		"last4": "",
		"reference_id": f"DigiLocker:{token.get('digilockerid') or ''}",
		"photo_b64": "",
		"mobile_matched": None,
	}

	if str(token.get("eaadhaar", "Y")).upper() == "Y":
		xml = requests.get(
			settings.digilocker_eaadhaar_url,
			headers={"Authorization": f"Bearer {access_token}"},
			timeout=20,
		)
		if xml.status_code == 200 and xml.content.strip().startswith(b"<"):
			kyc.update({k: v for k, v in parse_eaadhaar(xml.content).items() if v})
		else:
			frappe.log_error(xml.text[:2000], "DigiLocker e-Aadhaar fetch failed")

	if not kyc["name"]:
		raise EKYCError("DigiLocker did not share your Aadhaar details. Please allow access to Aadhaar when asked.")
	return kyc


def parse_eaadhaar(xml_bytes):
	parser = etree.XMLParser(resolve_entities=False, no_network=True)
	root = etree.fromstring(xml_bytes, parser)

	def first(name):
		found = root.xpath(f"//*[local-name()='{name}']")
		return found[0] if found else None

	uid, poi, poa, pht = first("UidData"), first("Poi"), first("Poa"), first("Pht")
	masked_uid = (uid.get("uid") if uid is not None else "") or ""
	parts = []
	if poa is not None:
		parts = [(poa.get(k) or "").strip() for k in ("co", "house", "street", "lm", "loc", "vtc", "po", "subdist", "dist", "state", "pc")]
	return {
		"name": (poi.get("name") if poi is not None else "") or "",
		"dob": (poi.get("dob") if poi is not None else "") or "",
		"gender": {"M": "Male", "F": "Female", "T": "Transgender"}.get(poi.get("gender") if poi is not None else "", ""),
		"address": ", ".join(p for p in parts if p),
		"last4": masked_uid[-4:] if masked_uid[-4:].isdigit() else "",
		"photo_b64": (pht.text or "").strip() if pht is not None else "",
	}
