"""Re-stamp invoices that carry more than one voucher.

Before this fix each voucher overwrote the invoice's voucher code, so a qty-3
sale showed only the last code. Widen the field first (after_migrate does that
too, but it runs after patches), then write every code (and the plan, if they share one) onto those invoices.
"""

from __future__ import annotations

from collections import Counter

import frappe

from radius_desk.installer import sync_custom_fields
from radius_desk.radius_desk.doctype.voucher_sale.voucher_sale import invoice_voucher_fields


def execute():
	sync_custom_fields()
	vouchers_per_invoice = Counter(
		(s.invoice_doctype, s.invoice_name)
		for s in frappe.get_all(
			"Voucher Sale",
			filters={"invoice_name": ("is", "set"), "voucher_code": ("is", "set")},
			fields=["invoice_doctype", "invoice_name"],
			limit=0,
		)
	)
	for (doctype, name), count in vouchers_per_invoice.items():
		if count < 2 or not doctype or not frappe.db.exists(doctype, name):
			continue
		frappe.db.set_value(doctype, name, invoice_voucher_fields(doctype, name), update_modified=False)
