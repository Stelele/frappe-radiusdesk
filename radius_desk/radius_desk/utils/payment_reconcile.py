from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_to_date, escape_html, now_datetime

# Give the checkout page and the callback the first chance to settle a sale.
PENDING_MINUTES = 10
BATCH_LIMIT = 20
# A sale waiting for a person is emailed about once a day, not on every run.
NOTIFY_AGAIN_SECONDS = 86400


def reconcile_pending_sales():
	"""Scheduled: settle Payment Pending sales whose Pesepay payment is over.

	Pesepay's callback and poller record an unpaid result only on the Integration
	Request, so once the customer closes the checkout page nothing else would move
	the sale on.

	- Not paid: the sale becomes Payment Failed, with the reason.
	- Underpaid or wrong currency: also Payment Failed, and operators are emailed
	  because money may have moved.
	- Paid, but never fulfilled: left alone and emailed. The customer may be long
	  gone or already helped, so a person decides.
	"""
	from radius_desk.radius_desk.doctype.voucher_sale.voucher_sale import (
		VoucherSaleBusyError,
		mark_payment_failed,
	)

	attention = []
	for row in _finished_requests(("Failed", "Cancelled")):
		try:
			reason = row.error or ""
			if not reason:
				# Failed before pesepay recorded reasons: ask Pesepay, which also
				# catches a payment that went through after all.
				result = _ask_pesepay(row)
				if result.get("transactionStatus") == "SUCCESS":
					attention.append((row.name, _("Paid, but the sale was not completed.")))
					continue
				reason = _reason(result)
			if mark_payment_failed(frappe.get_doc("Voucher Sale", row.name), reason):
				# Prefix written by pesepay's settle_from_status, not by the gateway.
				if reason.startswith("Amount mismatch"):
					attention.append((row.name, reason))
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- release each sale's lock before the next
		except VoucherSaleBusyError:
			frappe.db.rollback()  # being confirmed right now; the next run looks again
		except Exception:
			frappe.db.rollback()
			frappe.log_error(frappe.get_traceback(), f"radius_desk payment reconcile failed: {row.name}")

	for row in _finished_requests(("Completed",)):
		attention.append((row.name, _("Paid, but the sale was not completed.")))

	_notify_operator(attention)


def _finished_requests(statuses: tuple[str, ...]) -> list[frappe._dict]:
	"""Stale Payment Pending sales whose own Integration Request is in *statuses*."""
	sale = frappe.qb.DocType("Voucher Sale")
	request = frappe.qb.DocType("Integration Request")
	return (
		frappe.qb.from_(sale)
		.join(request)
		.on(
			(request.name == sale.merchant_reference)
			& (request.reference_doctype == "Voucher Sale")
			& (request.reference_docname == sale.name)
		)
		.select(sale.name, sale.poll_url, sale.payment_gateway, request.error)
		.where(sale.status == "Payment Pending")
		.where(sale.modified < add_to_date(now_datetime(), minutes=-PENDING_MINUTES))
		.where(request.integration_request_service == "Pesepay")
		.where(request.status.isin(statuses))
		.orderby(sale.modified)
		.limit(BATCH_LIMIT)
		.run(as_dict=True)
	)


def _ask_pesepay(row) -> dict:
	if not row.poll_url:
		return {}
	from pesepay.pesepay.doctype.pesepay_settings.pesepay_settings import poll_payment_status

	return poll_payment_status(row.poll_url, row.payment_gateway) or {}


def _reason(result: dict) -> str:
	from pesepay.overrides.invoice import TERMINAL_NOT_PAID_STATUSES

	from radius_desk.radius_desk.doctype.voucher_sale.voucher_sale import not_paid_reason

	if result.get("transactionStatus") in TERMINAL_NOT_PAID_STATUSES:
		return not_paid_reason(result)
	return _("Payment not completed (Pesepay's reason was not recorded).")


def _notify_operator(attention: list[tuple[str, str]]) -> None:
	cache = frappe.cache()
	keys = {row[0]: cache.make_key(f"rd-payment-attention:{row[0]}") for row in attention}
	attention = [row for row in attention if not cache.get(keys[row[0]])]
	if not attention:
		return

	from frappe.email import get_system_managers

	recipients = get_system_managers()
	if not recipients:
		return

	try:
		frappe.sendmail(
			recipients=recipients,
			subject=_("RadiusDesk: voucher payments need checking"),
			message="<p>"
			+ _(
				"Pesepay took, or may have taken, money for these voucher sales, but they were not completed:"
			)
			+ "</p><ul>"
			+ "".join(f"<li>{escape_html(name)}: {escape_html(reason)}</li>" for name, reason in attention)
			+ "</ul><p>"
			+ _(
				"Check each one in Pesepay. A voucher may already exist in RadiusDesk: look for the sale name in its Extra Value. To complete a sale, set its status to Fulfillment Failed; within about 20 minutes it gets its voucher, reusing one that already exists. If the customer was already helped or refunded, set it to Payment Failed."
			)
			+ "</p>",
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "radius_desk payment attention email failed")
		return
	for row in attention:
		cache.set(keys[row[0]], 1, ex=NOTIFY_AGAIN_SECONDS)
