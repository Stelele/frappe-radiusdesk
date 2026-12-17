"""Pending sales whose Pesepay payment is over must not stay Payment Pending."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import frappe
from erpnext.accounts.test.accounts_mixin import AccountsTestMixin
from erpnext.stock.doctype.item.test_item import create_item
from frappe.tests import IntegrationTestCase
from pesepay.overrides.invoice import TERMINAL_NOT_PAID_STATUSES

from radius_desk.radius_desk.doctype.voucher_sale import voucher_sale as vs
from radius_desk.radius_desk.utils import payment_reconcile as pr
from radius_desk.tests.settings_guard import guard_shared_configuration

POLL = "pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status"
PLAN = "_Test Reconcile Plan"


class TestPaymentReconcile(AccountsTestMixin, IntegrationTestCase):
	def setUp(self):
		guard_shared_configuration(self)
		self.create_company("_Test Company", "_TC")
		create_item("WiFi Voucher", is_stock_item=0, company="_Test Company")
		if not frappe.db.exists("Voucher Plan", PLAN):
			frappe.get_doc(
				{
					"doctype": "Voucher Plan",
					"plan_name": PLAN,
					"item": "WiFi Voucher",
					"company": "_Test Company",
					"radius_realm_id": "1",
					"radius_profile_id": "1",
					"price": 10,
					"currency": "INR",
					"enabled": 1,
				}
			).insert(ignore_permissions=True)

	def _pending(self, request_status="Failed", error=None, modified="2000-01-01 00:00:00"):
		"""A Payment Pending web sale and its Integration Request. Backdated past
		any row left by other tests, so it is always in the batch."""
		ref = f"PES-REC-{uuid.uuid4().hex[:10].upper()}"
		sale = frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": PLAN,
				"amount": 10,
				"currency": "INR",
				"sale_source": "Web",
				"status": "Payment Pending",
				"merchant_reference": ref,
				"poll_url": "https://api.pesepay.com/poll",
				"checkout_token": uuid.uuid4().hex,
			}
		).insert(ignore_permissions=True)
		request = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Pesepay",
				"reference_doctype": "Voucher Sale",
				"reference_docname": sale.name,
				"status": request_status,
				"error": error,
			}
		)
		request.flags._name = ref
		request.insert(ignore_permissions=True)
		frappe.db.set_value("Voucher Sale", sale.name, "modified", modified, update_modified=False)
		frappe.db.commit()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.delete_doc, "Voucher Sale", sale.name, force=True)
		self.addCleanup(frappe.db.delete, "Integration Request", ref)
		return sale

	def _run(self, pesepay_says=None):
		with patch(POLL, return_value=pesepay_says or {}) as poll, patch("frappe.sendmail") as mail:
			pr.reconcile_pending_sales()
		return poll, mail

	def _mailed(self, mail, sale):
		return any(sale.name in call.kwargs["message"] for call in mail.call_args_list)

	def test_unpaid_sale_becomes_failed_with_the_reason(self):
		sale = self._pending(error="TIME_OUT: Customer did not respond")
		_, mail = self._run()
		sale.reload()
		self.assertEqual(sale.status, "Payment Failed")
		self.assertEqual(sale.payment_error, "TIME_OUT: Customer did not respond")
		self.assertFalse(self._mailed(mail, sale))

	def test_old_failure_without_a_reason_asks_pesepay(self):
		sale = self._pending()
		self._run({"transactionStatus": "CANCELLED", "transactionStatusDescription": "Cancelled by user"})
		sale.reload()
		self.assertEqual(sale.status, "Payment Failed")
		self.assertEqual(sale.payment_error, "CANCELLED: Cancelled by user")

	def test_old_failure_settles_when_pesepay_no_longer_answers(self):
		sale = self._pending()
		self._run({})
		sale.reload()
		self.assertEqual(sale.status, "Payment Failed")
		self.assertIn("not recorded", sale.payment_error)

	def test_payment_that_went_through_after_all_is_flagged_not_failed(self):
		sale = self._pending()
		_, mail = self._run({"transactionStatus": "SUCCESS"})
		sale.reload()
		self.assertEqual(sale.status, "Payment Pending")
		self.assertTrue(self._mailed(mail, sale))

	def test_paid_but_unfulfilled_sale_is_flagged_once_a_day(self):
		sale = self._pending("Completed")
		_, first = self._run()
		_, second = self._run()
		sale.reload()
		self.assertEqual(sale.status, "Payment Pending")
		self.assertFalse(sale.voucher_code)
		self.assertTrue(self._mailed(first, sale))
		self.assertFalse(self._mailed(second, sale))

	def test_amount_mismatch_is_failed_and_flagged(self):
		sale = self._pending(error="Amount mismatch: paid 1.00, expected 10.00")
		_, mail = self._run()
		sale.reload()
		self.assertEqual(sale.status, "Payment Failed")
		self.assertIn("Amount mismatch", sale.payment_error)
		self.assertTrue(self._mailed(mail, sale))

	def test_payment_still_in_flight_is_left_alone(self):
		sale = self._pending("Queued")
		self._run()
		sale.reload()
		self.assertEqual(sale.status, "Payment Pending")

	def test_fresh_sale_is_left_to_the_checkout_page(self):
		sale = self._pending(error="CANCELLED", modified=frappe.utils.now())
		self._run()
		sale.reload()
		self.assertEqual(sale.status, "Payment Pending")

	def test_checkout_page_fails_on_every_unpaid_status(self):
		for status in TERMINAL_NOT_PAID_STATUSES:
			with self.subTest(status=status):
				sale = self._pending("Queued")
				with (
					patch(POLL, return_value={"transactionStatus": status}),
					patch.object(vs, "_should_poll_pesepay", return_value=True),
				):
					result = vs.confirm_voucher_web_checkout(sale.checkout_token)
				self.assertEqual(result, {"status": "Payment Failed"})
				sale.reload()
				self.assertEqual((sale.status, sale.payment_error), ("Payment Failed", status))

	def test_checkout_page_keeps_waiting_while_in_flight(self):
		sale = self._pending("Queued")
		with (
			patch(POLL, return_value={"transactionStatus": "PROCESSING"}),
			patch.object(vs, "_should_poll_pesepay", return_value=True),
		):
			result = vs.confirm_voucher_web_checkout(sale.checkout_token)
		self.assertEqual(result["status"], "Payment Pending")

	def test_failure_never_overrides_a_settled_sale(self):
		sale = self._pending()
		frappe.db.set_value("Voucher Sale", sale.name, "status", "Completed")
		self.assertFalse(vs.mark_payment_failed(sale, "CANCELLED"))
		self.assertEqual(frappe.db.get_value("Voucher Sale", sale.name, "status"), "Completed")

	def test_confirming_a_payment_keeps_pesepays_response(self):
		sale = self._pending("Queued")
		response = {"transactionStatus": "SUCCESS", "referenceNumber": "R-1"}
		vs._mark_integration_request_completed(sale.merchant_reference, sale.name, response)
		row = frappe.db.get_value(
			"Integration Request", sale.merchant_reference, ["status", "output"], as_dict=True
		)
		self.assertEqual(row.status, "Completed")
		self.assertEqual(frappe.parse_json(row.output), response)
