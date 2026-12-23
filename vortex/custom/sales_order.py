import frappe

from vortex.custom.sales_invoice import generate_pdf_and_send_whatsapp_on_submit


def sales_order(doc, method=None):
	"""Sales Order on_submit: send the PDF on WhatsApp.

	Runs only when Whatsapp Setting has an enabled campaign row for "Sales Order";
	never blocks the submit.
	"""
	generate_pdf_and_send_whatsapp_on_submit(doc, method)


@frappe.whitelist(allow_guest=True)
def search_serial_number(serial_number):
    if not serial_number:
        return []

    # Use exact match for serial number
    serial_numbers = frappe.get_all('Serial No', filters={'name': serial_number}, fields=['name', 'description', 'item_code', 'warranty_expiry_date'])

    results = []
    for sn in serial_numbers:
        item = frappe.get_doc('Item', sn['item_code'])
        results.append({
            'serial_number': sn['name'],
            'name': item.item_name,
            'description': item.description or '',
            'warranty_expiry_date': sn['warranty_expiry_date']
        })

    return results
