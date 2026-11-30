from __future__ import annotations

import frappe

CUSTOM_FIELDS = [
	{
		# One invoice can carry several vouchers (qty 3 of a plan), so this holds
		# every code, comma-separated. Small Text, not Data: Data caps at 140
		# characters, about nine codes.
		"fieldname": "radius_voucher_code",
		"label": "Radius Voucher Codes",
		"fieldtype": "Small Text",
		"module": "Radius Desk",
		"insert_after": "rounded_total",
	},
	{
		"fieldname": "radius_voucher_plan",
		"label": "Radius Voucher Plan",
		"fieldtype": "Link",
		"options": "Voucher Plan",
		"module": "Radius Desk",
		"insert_after": "radius_voucher_code",
	},
]

INVOICE_DOCTYPES = ["POS Invoice", "Sales Invoice"]


def after_migrate():
	"""Idempotently sync radius_desk custom fields on invoice doctypes, force POS
	Invoice mode so the app's POS invoices are accepted site-wide, and ensure the
	app-owned system user (used for privileged POS Invoice work) exists."""
	_ensure_pos_invoice_mode()
	sync_custom_fields()
	from radius_desk.radius_desk.utils.system_user import ensure_system_user

	ensure_system_user()
	frappe.db.commit()


def sync_custom_fields():
	"""Create the invoice custom fields, and bring existing ones in line with
	CUSTOM_FIELDS when their label or fieldtype changed (saving the Custom
	Field alters the column)."""
	for doctype in INVOICE_DOCTYPES:
		for cf in CUSTOM_FIELDS:
			name = f"{doctype}-{cf['fieldname']}"
			if frappe.db.exists("Custom Field", name):
				field = frappe.get_doc("Custom Field", name)
				if field.fieldtype != cf["fieldtype"] or field.label != cf["label"]:
					field.fieldtype = cf["fieldtype"]
					field.label = cf["label"]
					field.save(ignore_permissions=True)
				continue
			frappe.get_doc(
				{
					"doctype": "Custom Field",
					"dt": doctype,
					"fieldname": cf["fieldname"],
					"label": cf["label"],
					"fieldtype": cf["fieldtype"],
					"module": cf.get("module"),
					"options": cf.get("options"),
					"insert_after": cf["insert_after"],
				}
			).insert(ignore_permissions=True)


def _ensure_pos_invoice_mode():
	"""Force POS Invoice mode so the app's POS invoices are accepted site-wide.

	ERPNext only lets you create a ``POS Invoice`` when ``POS Settings.invoice_type``
	is ``POS Invoice``; in Sales Invoice mode the doctype is disabled and the app's
	till flows (and tests) fail. Honoring a manual admin change is still possible
	via ``get_invoice_type()`` — this just sets a sane default on install/migrate.
	"""
	if not frappe.db.exists("POS Settings", "POS Settings"):
		return
	frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice", update_modified=False)
