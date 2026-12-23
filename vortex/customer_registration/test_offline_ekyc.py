"""Round-trip tests for the Offline e-KYC verifier.

Run without a site:  env/bin/python -m pytest apps/vortex/vortex/customer_registration/test_offline_ekyc.py
These sign a sample file with a throwaway certificate in the same XML-DSig
shape UIDAI uses (enveloped, inclusive C14N, RSA-SHA256). They prove the
verifier is internally consistent; a real UIDAI file is still the final test.
"""

import base64
import hashlib
import io
import unittest
from datetime import datetime, timedelta

import pyzipper
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from lxml import etree

from vortex.customer_registration.offline_ekyc import EKYCError, verify_offline_ekyc

C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
SHARE_CODE = "1234"
MOBILE = "9876543210"
LAST4 = "4567"


def make_cert():
	key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
	name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test UIDAI")])
	cert = (
		x509.CertificateBuilder()
		.subject_name(name)
		.issuer_name(name)
		.public_key(key.public_key())
		.serial_number(1)
		.not_valid_before(datetime(2020, 1, 1))
		.not_valid_after(datetime(2040, 1, 1))
		.sign(key, hashes.SHA256())
	)
	return key, cert.public_bytes(serialization.Encoding.PEM)


def mobile_hash(mobile, code, last4):
	value = (mobile + code).encode()
	for _ in range(max(int(last4[-1]), 1)):
		value = hashlib.sha256(value).hexdigest().encode()
	return value.decode()


def make_signed_xml(key, generated=None):
	generated = generated or datetime.now()
	ref = LAST4 + generated.strftime("%Y%m%d%H%M%S") + "123"
	xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<OfflinePaperlessKyc referenceId="{ref}">
  <UidData>
    <Poi dob="01-01-1990" e="" gender="M" m="{mobile_hash(MOBILE, SHARE_CODE, LAST4)}" name="Ravi Kumar"/>
    <Poa careof="S/O Test" country="India" dist="Pune" house="12" landmark="" loc="Sadashiv Peth" pc="411030" po="" state="Maharashtra" street="" subdist="" vtc="Pune"/>
    <Pht>{base64.b64encode(b"fake-jpeg").decode()}</Pht>
  </UidData>
</OfflinePaperlessKyc>"""
	root = etree.fromstring(xml.encode())
	digest = base64.b64encode(hashlib.sha256(etree.tostring(root.getroottree(), method="c14n")).digest()).decode()
	signature = etree.SubElement(root, "{http://www.w3.org/2000/09/xmldsig#}Signature", nsmap={None: "http://www.w3.org/2000/09/xmldsig#"})
	signature.text = "\n"
	ds = "{http://www.w3.org/2000/09/xmldsig#}"
	signed_info = etree.SubElement(signature, ds + "SignedInfo")
	etree.SubElement(signed_info, ds + "CanonicalizationMethod", Algorithm=C14N)
	etree.SubElement(signed_info, ds + "SignatureMethod", Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256")
	reference = etree.SubElement(signed_info, ds + "Reference", URI="")
	transforms = etree.SubElement(reference, ds + "Transforms")
	etree.SubElement(transforms, ds + "Transform", Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature")
	etree.SubElement(reference, ds + "DigestMethod", Algorithm="http://www.w3.org/2001/04/xmlenc#sha256")
	etree.SubElement(reference, ds + "DigestValue").text = digest
	signed_bytes = etree.tostring(signed_info, method="c14n")
	sig = key.sign(signed_bytes, padding.PKCS1v15(), hashes.SHA256())
	etree.SubElement(signature, ds + "SignatureValue").text = base64.b64encode(sig).decode()
	return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


def make_zip(xml_bytes, code=SHARE_CODE):
	buffer = io.BytesIO()
	with pyzipper.AESZipFile(buffer, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as zf:
		zf.setpassword(code.encode())
		zf.writestr("offlineaadhaar20261218.xml", xml_bytes)
	return buffer.getvalue()


class TestOfflineEKYC(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.key, cls.cert = make_cert()

	def test_valid_file(self):
		kyc = verify_offline_ekyc(make_zip(make_signed_xml(self.key)), SHARE_CODE, self.cert, mobile=MOBILE, max_age_days=3)
		self.assertEqual(kyc["name"], "Ravi Kumar")
		self.assertEqual(kyc["last4"], LAST4)
		self.assertEqual(kyc["gender"], "Male")
		self.assertIn("411030", kyc["address"])
		self.assertTrue(kyc["mobile_matched"])

	def test_other_mobile_does_not_match(self):
		kyc = verify_offline_ekyc(make_zip(make_signed_xml(self.key)), SHARE_CODE, self.cert, mobile="9000000000")
		self.assertFalse(kyc["mobile_matched"])

	def test_tampered_name_rejected(self):
		xml = make_signed_xml(self.key).replace(b"Ravi Kumar", b"Someone Else")
		with self.assertRaisesRegex(EKYCError, "modified"):
			verify_offline_ekyc(make_zip(xml), SHARE_CODE, self.cert)

	def test_wrong_share_code(self):
		with self.assertRaisesRegex(EKYCError, "share code"):
			verify_offline_ekyc(make_zip(make_signed_xml(self.key)), "9999", self.cert)

	def test_signed_by_someone_else(self):
		other_key, _ = make_cert()
		with self.assertRaisesRegex(EKYCError, "could not be verified"):
			verify_offline_ekyc(make_zip(make_signed_xml(other_key)), SHARE_CODE, self.cert)

	def test_old_file_rejected(self):
		old = make_signed_xml(self.key, generated=datetime.now() - timedelta(days=10))
		with self.assertRaisesRegex(EKYCError, "fresh"):
			verify_offline_ekyc(make_zip(old), SHARE_CODE, self.cert, max_age_days=3)

	def test_plain_xml_upload(self):
		kyc = verify_offline_ekyc(make_signed_xml(self.key), SHARE_CODE, self.cert)
		self.assertEqual(kyc["last4"], LAST4)

	def test_no_certificate_configured(self):
		with self.assertRaisesRegex(EKYCError, "not set up"):
			verify_offline_ekyc(make_signed_xml(self.key), SHARE_CODE, b"")

if __name__ == "__main__":
	unittest.main()
