"""Aadhaar Paperless Offline e-KYC verification.

The resident downloads a password-protected ZIP from myaadhaar.uidai.gov.in
(the password is a 4-digit "share code" they choose). Inside is an XML file
digitally signed by UIDAI. We:

1. decrypt the ZIP with the share code,
2. verify UIDAI's XML signature against UIDAI's published certificate
   (configured in Customer Registration Settings) — never against a
   certificate embedded in the file itself,
3. read name / DOB / gender / address / photo,
4. optionally confirm a mobile number via the hashed mobile in the file.

No Aadhaar number is ever received: the file only carries the last 4 digits
(in the reference ID), which is all we store.
"""

import base64
import copy
import hashlib
import io
import zipfile
from datetime import datetime

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from lxml import etree

DS_NS = "http://www.w3.org/2000/09/xmldsig#"
NS = {"ds": DS_NS}
MAX_XML_BYTES = 5 * 1024 * 1024

C14N = {
	"http://www.w3.org/TR/2001/REC-xml-c14n-20010315": dict(exclusive=False, with_comments=False),
	"http://www.w3.org/TR/2001/REC-xml-c14n-20010315#WithComments": dict(exclusive=False, with_comments=True),
	"http://www.w3.org/2001/10/xml-exc-c14n#": dict(exclusive=True, with_comments=False),
	"http://www.w3.org/2001/10/xml-exc-c14n#WithComments": dict(exclusive=True, with_comments=True),
}
DIGESTS = {
	"http://www.w3.org/2000/09/xmldsig#sha1": "sha1",
	"http://www.w3.org/2001/04/xmlenc#sha256": "sha256",
	"http://www.w3.org/2001/04/xmldsig-more#sha384": "sha384",
	"http://www.w3.org/2001/04/xmlenc#sha512": "sha512",
}
SIGNATURES = {
	"http://www.w3.org/2000/09/xmldsig#rsa-sha1": hashes.SHA1,
	"http://www.w3.org/2001/04/xmldsig-more#rsa-sha256": hashes.SHA256,
	"http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": hashes.SHA384,
	"http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": hashes.SHA512,
}
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"


class EKYCError(Exception):
	"""A problem the customer can act on; the message is shown to them."""


# ----------------------------------------------------------------------
# File handling
# ----------------------------------------------------------------------
def extract_xml(file_bytes, share_code):
	"""Return the XML bytes from the UIDAI ZIP (or the XML itself if one was uploaded)."""
	if not file_bytes.startswith(b"PK"):
		if file_bytes.lstrip().startswith(b"<"):
			return file_bytes
		raise EKYCError("Please upload the ZIP file downloaded from the UIDAI website.")

	try:
		import pyzipper

		archive = pyzipper.AESZipFile(io.BytesIO(file_bytes))
	except ImportError:
		archive = zipfile.ZipFile(io.BytesIO(file_bytes))
	except zipfile.BadZipFile:
		raise EKYCError("The ZIP file is damaged. Please download it again.")

	with archive:
		xml_names = [n for n in archive.namelist() if n.lower().endswith(".xml")]
		if len(xml_names) != 1:
			raise EKYCError("This does not look like an Aadhaar Offline e-KYC ZIP file.")
		if archive.getinfo(xml_names[0]).file_size > MAX_XML_BYTES:
			raise EKYCError("The file inside the ZIP is too large.")
		try:
			return archive.read(xml_names[0], pwd=(share_code or "").encode())
		except RuntimeError:
			raise EKYCError("Wrong share code. Use the 4-digit code you set while downloading.")
		except (zipfile.BadZipFile, NotImplementedError) as e:
			raise EKYCError(f"Could not open the ZIP file: {e}")


def parse_xml(xml_bytes):
	parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, remove_blank_text=False)
	try:
		return etree.fromstring(xml_bytes, parser)
	except etree.XMLSyntaxError:
		raise EKYCError("The Aadhaar XML could not be read.")


# ----------------------------------------------------------------------
# Signature
# ----------------------------------------------------------------------
def load_certificates(cert_bytes):
	if b"-----BEGIN" in cert_bytes:
		return x509.load_pem_x509_certificates(cert_bytes)
	return [x509.load_der_x509_certificate(cert_bytes)]


def _canonicalize(node, algorithm):
	options = C14N.get(algorithm)
	if options is None:
		raise EKYCError(f"Unsupported canonicalization: {algorithm}")
	return etree.tostring(node, method="c14n", **options)


def _remove_keeping_tail(element):
	"""Remove an element but keep the text that follows it (XPath data model)."""
	parent = element.getparent()
	if element.tail:
		previous = element.getprevious()
		if previous is not None:
			previous.tail = (previous.tail or "") + element.tail
		else:
			parent.text = (parent.text or "") + element.tail
	parent.remove(element)


def verify_signature(root, certificates):
	signatures = root.xpath("//ds:Signature", namespaces=NS)
	if len(signatures) != 1:
		raise EKYCError("The Aadhaar file is not signed by UIDAI.")
	signature = signatures[0]
	signed_info = signature.find("ds:SignedInfo", NS)
	reference = signed_info.find("ds:Reference", NS)
	if reference is None or reference.get("URI") not in ("", None):
		raise EKYCError("Unsupported signature reference in the Aadhaar file.")

	# 1. Digest of the whole document minus the Signature (enveloped signature).
	transforms = [t.get("Algorithm") for t in reference.findall("ds:Transforms/ds:Transform", NS)]
	unknown = [t for t in transforms if t != ENVELOPED and t not in C14N]
	if unknown:
		raise EKYCError(f"Unsupported signature transform: {unknown[0]}")
	c14n_transform = next((t for t in transforms if t in C14N), "http://www.w3.org/TR/2001/REC-xml-c14n-20010315")

	document = copy.deepcopy(root)
	_remove_keeping_tail(document.xpath("//ds:Signature", namespaces=NS)[0])
	digest_name = DIGESTS.get(reference.find("ds:DigestMethod", NS).get("Algorithm"))
	if not digest_name:
		raise EKYCError("Unsupported digest algorithm in the Aadhaar file.")
	digest = hashlib.new(digest_name, _canonicalize(document.getroottree(), c14n_transform)).digest()
	expected = base64.b64decode("".join(reference.find("ds:DigestValue", NS).text.split()))
	if digest != expected:
		raise EKYCError("The Aadhaar file has been modified after UIDAI signed it.")

	# 2. RSA signature over the canonical SignedInfo.
	c14n_method = signed_info.find("ds:CanonicalizationMethod", NS).get("Algorithm")
	hash_cls = SIGNATURES.get(signed_info.find("ds:SignatureMethod", NS).get("Algorithm"))
	if not hash_cls:
		raise EKYCError("Unsupported signature algorithm in the Aadhaar file.")
	signed_bytes = _canonicalize(signed_info, c14n_method)
	signature_value = base64.b64decode("".join(signature.find("ds:SignatureValue", NS).text.split()))

	for cert in certificates:
		try:
			cert.public_key().verify(signature_value, signed_bytes, padding.PKCS1v15(), hash_cls())
			return cert
		except InvalidSignature:
			continue
	raise EKYCError(
		"UIDAI's signature could not be verified. Download a fresh file from UIDAI; "
		"if this keeps happening, the UIDAI certificate in settings may be out of date."
	)


# ----------------------------------------------------------------------
# Data
# ----------------------------------------------------------------------
def _first(root, local_name):
	found = root.xpath(f"//*[local-name()='{local_name}']")
	return found[0] if found else None


def mobile_hash_matches(mobile, share_code, last4, mobile_hash):
	"""UIDAI: SHA-256 of (mobile + share code), applied N times, N = last digit of Aadhaar (0/1 → once)."""
	if not (mobile and share_code and last4 and mobile_hash):
		return None
	rounds = max(int(last4[-1]), 1)
	value = (mobile + share_code).encode()
	for _ in range(rounds):
		value = hashlib.sha256(value).hexdigest().encode()
	return value.decode() == mobile_hash.strip().lower()


def read_kyc(root):
	reference_id = root.get("referenceId") or ""
	poi, poa, pht = _first(root, "Poi"), _first(root, "Poa"), _first(root, "Pht")
	if poi is None or len(reference_id) < 18:
		raise EKYCError("This does not look like an Aadhaar Offline e-KYC file.")

	address_parts = [
		(poa.get(k) or "").strip()
		for k in ("careof", "house", "street", "landmark", "loc", "vtc", "po", "subdist", "dist", "state", "pc")
	] if poa is not None else []

	generated_on = None
	try:
		generated_on = datetime.strptime(reference_id[4:18], "%Y%m%d%H%M%S")
	except ValueError:
		pass

	return {
		"name": (poi.get("name") or "").strip(),
		"dob": poi.get("dob") or "",
		"gender": {"M": "Male", "F": "Female", "T": "Transgender"}.get(poi.get("gender"), poi.get("gender") or ""),
		"address": ", ".join(p for p in address_parts if p),
		"state": (poa.get("state") or "") if poa is not None else "",
		"pincode": (poa.get("pc") or "") if poa is not None else "",
		"last4": reference_id[:4],
		"reference_id": reference_id,
		"generated_on": generated_on,
		"photo_b64": (pht.text or "").strip() if pht is not None else "",
		"mobile_hash": poi.get("m") or "",
	}


def verify_offline_ekyc(file_bytes, share_code, certificate_bytes, mobile=None, max_age_days=None):
	"""Verify an Offline e-KYC file and return the KYC data.

	Raises EKYCError with a customer-facing message on any failure.
	"""
	if not certificate_bytes:
		raise EKYCError("Aadhaar verification is not set up yet. Please contact us.")
	share_code = (share_code or "").strip()
	if not share_code.isdigit() or len(share_code) != 4:
		raise EKYCError("The share code is the 4-digit number you chose while downloading.")

	root = parse_xml(extract_xml(file_bytes, share_code))
	verify_signature(root, load_certificates(certificate_bytes))
	kyc = read_kyc(root)

	if max_age_days and kyc["generated_on"]:
		age = (datetime.now() - kyc["generated_on"]).days
		if age > max_age_days:
			raise EKYCError(
				f"This Aadhaar file was downloaded {age} days ago. Please download a fresh one "
				f"(files must be less than {max_age_days} days old)."
			)

	kyc["mobile_matched"] = mobile_hash_matches(mobile, share_code, kyc["last4"], kyc.pop("mobile_hash"))
	return kyc
