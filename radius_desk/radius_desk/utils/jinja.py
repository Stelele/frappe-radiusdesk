"""Jinja methods for print formats (registered in hooks.py)."""

from __future__ import annotations

from radius_desk.radius_desk.doctype.voucher_sale.voucher_sale import get_invoice_vouchers


def radius_invoice_vouchers(doctype, invoice_name):
	"""Every voucher issued for an invoice, for the Voucher Receipt formats."""
	return get_invoice_vouchers(doctype, invoice_name)
