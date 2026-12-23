# Copyright (c) 2026, RamjanAli and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import get_url

CALLBACK_PATH = "/api/method/vortex.customer_registration.api.digilocker_callback"


class CustomerRegistrationSettings(Document):
	def validate(self):
		self.digilocker_redirect_uri = get_url(CALLBACK_PATH)
		if self.digilocker_enabled and not (self.digilocker_client_id and self.get_password("digilocker_client_secret", raise_exception=False)):
			frappe.throw("Enter the DigiLocker Client ID and Client Secret, or untick Enable DigiLocker.")

	def onload(self):
		self.digilocker_redirect_uri = get_url(CALLBACK_PATH)
