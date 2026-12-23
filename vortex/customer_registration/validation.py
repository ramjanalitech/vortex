"""Format checks for Indian business identifiers used on the registration form."""

import re

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
PINCODE_RE = re.compile(r"^[1-9][0-9]{5}$")
MOBILE_RE = re.compile(r"^[6-9][0-9]{9}$")
GST_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def clean_upper(value):
	return re.sub(r"\s+", "", (value or "")).upper()


def normalize_mobile(value):
	"""Return a 10-digit Indian mobile number, or the digits as given if it isn't one."""
	digits = re.sub(r"\D", "", value or "")
	if len(digits) == 12 and digits.startswith("91"):
		digits = digits[2:]
	elif len(digits) == 11 and digits.startswith("0"):
		digits = digits[1:]
	return digits


def is_valid_mobile(value):
	return bool(MOBILE_RE.match(normalize_mobile(value)))


def gstin_checksum_ok(gstin):
	total = 0
	for i, ch in enumerate(gstin[:14]):
		product = GST_CHARS.index(ch) * (2 if i % 2 else 1)
		total += product // 36 + product % 36
	return GST_CHARS[(36 - total % 36) % 36] == gstin[14]


def is_valid_gstin(gstin):
	return bool(GSTIN_RE.match(gstin or "")) and gstin_checksum_ok(gstin)


def is_valid_pan(pan):
	return bool(PAN_RE.match(pan or ""))


def is_valid_ifsc(ifsc):
	return bool(IFSC_RE.match(ifsc or ""))


def is_valid_pincode(pincode):
	return bool(PINCODE_RE.match((pincode or "").strip()))
