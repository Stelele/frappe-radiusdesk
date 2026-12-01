from __future__ import annotations

import threading
import time
import uuid
from unittest.mock import patch

import frappe
from erpnext.accounts.test.accounts_mixin import AccountsTestMixin
from erpnext.stock.doctype.item.test_item import create_item
from frappe.tests import IntegrationTestCase

from radius_desk.radius_desk.doctype.voucher_sale import voucher_sale as vs
from radius_desk.radius_desk.utils.pos_infra import ensure_today_open_pos_entry
from radius_desk.radius_desk.utils.radiusdesk import RadiusDeskException
from radius_desk.tests.settings_guard import guard_shared_configuration


class TestVoucherSale(AccountsTestMixin, IntegrationTestCase):
	def setUp(self):
		guard_shared_configuration(self)
		self.create_company("_Test Company", "_TC")
		create_item("WiFi Voucher", is_stock_item=0, company="_Test Company")
		self.create_customer("Walk-in Customer")
		# Drop any WiFi Voucher item price left over from a prior (committed)
		# test run so get_voucher_price falls back to the plan price.
		self._clear_wifi_item_prices()
		self._setup_pesepay_gateway()
		self._setup_settings()
		self.plan = self._make_plan()
		frappe.cache().delete_keys("rd-rate-limit:*")

	def _setup_pesepay_gateway(self):
		gateway_name = "Test Gateway"
		if not frappe.db.exists("Pesepay Settings", gateway_name):
			frappe.get_doc(
				{
					"doctype": "Pesepay Settings",
					"gateway_name": gateway_name,
					"integration_key": "test-key",
					"encryption_key": "0123456789abcdef0123456789abcdef",
					"use_sandbox": 1,
				}
			).insert(ignore_permissions=True)
		gateway = f"Pesepay-{gateway_name}"
		if not frappe.db.exists("Payment Gateway", gateway):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": gateway,
					"gateway_settings": "Pesepay Settings",
					"gateway_controller": gateway_name,
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Mode of Payment", gateway):
			frappe.get_doc(
				{
					"doctype": "Mode of Payment",
					"mode_of_payment": gateway,
					"enabled": 1,
					"type": "Bank",
				}
			).insert(ignore_permissions=True)
		from erpnext.accounts.doctype.mode_of_payment.test_mode_of_payment import (
			set_default_account_for_mode_of_payment,
		)

		set_default_account_for_mode_of_payment(
			frappe.get_doc("Mode of Payment", gateway), "_Test Company", self.cash
		)
		if not frappe.db.exists(
			"Payment Gateway Account", {"payment_gateway": gateway, "company": "_Test Company"}
		):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway Account",
					"payment_gateway": gateway,
					"payment_account": self.cash,
					"company": "_Test Company",
					"payment_channel": "Email",
				}
			).insert(ignore_permissions=True)

	def _setup_settings(self):
		settings = frappe.get_single("Radius Desk Settings")
		settings.update(
			{
				"server_url": "https://radius.example.com",
				"username": "admin",
				"password": "secret",
				"cloud_id": "1",
				"default_company": "_Test Company",
				"default_walkin_customer": "Walk-in Customer",
				"pesepay_gateway": "Pesepay-Test Gateway",
			}
		)
		settings.save(ignore_permissions=True)

	def _make_plan(self):
		if frappe.db.exists("Voucher Plan", "1 Hour"):
			return frappe.get_doc("Voucher Plan", "1 Hour")
		return frappe.get_doc(
			{
				"doctype": "Voucher Plan",
				"plan_name": "1 Hour",
				"item": "WiFi Voucher",
				"company": "_Test Company",
				"radius_realm_id": "1",
				"radius_profile_id": "2",
				"price": 10,
				"currency": "INR",
				"enabled": 1,
			}
		).insert(ignore_permissions=True)

	def _clear_wifi_item_prices(self):
		"""Remove any WiFi Voucher item prices so get_voucher_price falls back
		to the plan price. A committed Item Price bleeds across tests/runs and
		flips the effective currency, so every price test starts clean."""
		for name in frappe.get_all(
			"Item Price", {"item_code": "WiFi Voucher", "price_list": "Standard Selling"}, pluck="name"
		):
			frappe.delete_doc("Item Price", name, force=True)

	def _make_sale(self, status="Draft"):
		return frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": self.plan.name,
				"amount": 10,
				"currency": "INR",
				"sale_source": "Web",
				"checkout_token": "tok0001",
				"status": status,
			}
		).insert(ignore_permissions=True)

	def test_web_fulfillment_creates_pos_invoice(self):
		sale = self._make_sale()
		sale.db_set("status", "Payment Confirmed")

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 42, "name": "HOME-1234"}
			result = vs.fulfill_voucher_sale(sale.name)

		self.assertEqual(result["voucher_code"], "HOME-1234")
		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.invoice_doctype, "POS Invoice")
		self.assertTrue(sale.invoice_name)
		inv = frappe.get_doc("POS Invoice", sale.invoice_name)
		self.assertEqual(inv.docstatus, 1)
		self.assertTrue(inv.pos_profile)
		self.assertEqual(inv.radius_voucher_code, "HOME-1234")
		self.assertEqual(inv.radius_voucher_plan, self.plan.name)
		self.assertEqual(inv.payments[0].mode_of_payment, "Pesepay-Test Gateway")

	def test_invoice_step_failure_marks_sale_fulfillment_failed(self):
		"""If the POS invoice step fails after the voucher was created, the sale
		must become Fulfillment Failed (retryable) rather than stranded at
		Voucher Created, so the web page/admin can surface a terminal state."""
		sale = self._make_sale()
		sale.db_set("status", "Payment Confirmed")

		with (
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn,
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._create_pos_invoice",
				side_effect=Exception("invoice boom"),
			),
		):
			mock_conn.return_value.create_voucher.return_value = {"id": 44, "name": "HOME-5678"}
			with self.assertRaises(Exception):
				vs.fulfill_voucher_sale(sale.name)

		sale.reload()
		self.assertEqual(sale.status, "Fulfillment Failed")
		self.assertEqual(sale.voucher_code, "HOME-5678")
		self.assertIn("invoice boom", sale.radius_error)

	def test_guest_fulfillment_uses_system_user_not_admin(self):
		"""The webhook path runs as Guest; fulfillment must work via the app's
		system user with minimal permissions, not by elevating to Administrator."""
		sale = self._make_sale()
		sale.db_set("status", "Payment Confirmed")

		original_user = frappe.session.user
		frappe.set_user("Guest")
		try:
			with patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector"
			) as mock_conn:
				mock_conn.return_value.create_voucher.return_value = {"id": 43, "name": "WEB-1234"}
				result = vs.fulfill_voucher_sale(sale.name)
		finally:
			frappe.set_user(original_user)

		self.assertEqual(result["voucher_code"], "WEB-1234")
		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertTrue(sale.invoice_name)
		inv = frappe.get_doc("POS Invoice", sale.invoice_name)
		self.assertEqual(inv.docstatus, 1)
		self.assertEqual(inv.radius_voucher_code, "WEB-1234")
		# Owner is re-stamped to the app-owned cashier (Guest), not the system user
		self.assertEqual(inv.owner, "Guest")

	def test_fulfillment_is_idempotent(self):
		sale = self._make_sale()
		sale.db_set("status", "Payment Confirmed")

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 42, "name": "HOME-1234"}
			vs.fulfill_voucher_sale(sale.name)
			vs.fulfill_voucher_sale(sale.name)

		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(mock_conn.return_value.create_voucher.call_count, 1)

	def test_fulfillment_failure_sets_retryable_status(self):
		sale = self._make_sale()
		sale.db_set("status", "Payment Confirmed")

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.side_effect = RadiusDeskException("boom")
			with self.assertRaises(frappe.ValidationError):
				vs.fulfill_voucher_sale(sale.name)

		sale.reload()
		self.assertEqual(sale.status, "Fulfillment Failed")
		self.assertIn("boom", sale.radius_error)

	def test_on_payment_authorized_fulfills(self):
		sale = self._make_sale(status="Payment Pending")
		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 1, "name": "WEB-77"}
			sale.run_method("on_payment_authorized", "Completed")

		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.voucher_code, "WEB-77")

	def test_reset_voucher_sale_reenables_declined_retry(self):
		sale = self._make_sale(status="Payment Pending")
		sale.db_set("merchant_reference", "PES-DEC")
		sale.db_set("poll_url", "https://poll.example.com")
		sale.db_set("payment_gateway", "Pesepay-Test Gateway")

		res = vs.reset_voucher_sale(sale.name)
		self.assertTrue(res["ok"])
		sale.reload()
		self.assertEqual(sale.status, "Draft")
		self.assertEqual(sale.merchant_reference, "")
		self.assertEqual(sale.poll_url, "")
		self.assertEqual(sale.payment_gateway, "")

	def test_reset_voucher_sale_rejects_non_pending(self):
		sale = self._make_sale()
		with self.assertRaises(frappe.ValidationError):
			vs.reset_voucher_sale(sale.name)

	def test_create_voucher_sale_is_idempotent_per_invoice(self):
		"""Re-opening the Buy Voucher dialog after a failed submit must never
		create a second sale for the same invoice."""
		inv = self._make_pos_invoice()
		first = vs.create_voucher_sale(self.plan.name, "POS Invoice", inv.name, phone_number="+263770000001")
		second = vs.create_voucher_sale(self.plan.name, "POS Invoice", inv.name, phone_number="+263770000001")
		self.assertEqual(first["voucher_sale"], second["voucher_sale"])
		count = frappe.db.count("Voucher Sale", {"invoice_doctype": "POS Invoice", "invoice_name": inv.name})
		self.assertEqual(count, 1)

	def test_create_voucher_sale_idempotent_for_completed_sale(self):
		"""A terminal (Completed) sale for the same invoice must still be
		returned, not duplicated — this is the exact no-status-filter behavior
		that closes the double-charge path after a failed invoice submit."""
		inv = self._make_pos_invoice()
		first = vs.create_voucher_sale(self.plan.name, "POS Invoice", inv.name, phone_number="+263770000002")
		frappe.db.set_value(
			"Voucher Sale", first["voucher_sale"], {"status": "Completed", "voucher_code": "DONE-2"}
		)
		second = vs.create_voucher_sale(self.plan.name, "POS Invoice", inv.name, phone_number="+263770000002")
		self.assertEqual(second["voucher_sale"], first["voucher_sale"])
		count = frappe.db.count("Voucher Sale", {"invoice_doctype": "POS Invoice", "invoice_name": inv.name})
		self.assertEqual(count, 1)

	def test_create_voucher_sale_blocks_when_invoice_already_has_voucher(self):
		"""Once a voucher code is stamped on the invoice, a new sale is refused
		even if the earlier sale is in a terminal state (Completed)."""
		inv = self._make_pos_invoice()
		frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": self.plan.name,
				"amount": 10,
				"currency": "INR",
				"sale_source": "POS",
				"invoice_doctype": "POS Invoice",
				"invoice_name": inv.name,
				"status": "Completed",
				"voucher_code": "DONE-1",
			}
		).insert(ignore_permissions=True)
		inv.db_set("radius_voucher_code", "DONE-1")

		with self.assertRaises(frappe.ValidationError):
			vs.create_voucher_sale(self.plan.name, "POS Invoice", inv.name, phone_number="+263770000001")

	def _make_pos_invoice(self):
		entry = ensure_today_open_pos_entry("_Test Company", "Pesepay-Test Gateway")
		pos_profile = frappe.db.get_value("POS Opening Entry", entry, "pos_profile")
		return frappe.get_doc(
			{
				"doctype": "POS Invoice",
				"pos_profile": pos_profile,
				"customer": "Walk-in Customer",
				"company": "_Test Company",
				"currency": "INR",
				"items": [{"item_code": "WiFi Voucher", "qty": 1, "rate": 10}],
				"payments": [{"mode_of_payment": "Pesepay-Test Gateway", "amount": 10}],
			}
		).insert(ignore_permissions=True)

	def test_create_web_checkout_initiates_payment(self):
		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
			) as mock_ms,
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._validate_pesepay_combo"),
		):
			mock_ms.return_value = None
			frappe.response["message"] = {
				"success": True,
				"merchant_reference": "PES-1",
				"poll_url": "https://poll.example.com",
				"reference_number": "REF-1",
			}
			result = vs.create_web_checkout(self.plan.name, "0771112222", "EcoCash")

		self.assertTrue(result["success"])
		self.assertTrue(result["checkout_token"])
		sale = frappe.get_doc("Voucher Sale", {"checkout_token": result["checkout_token"]})
		self.assertEqual(sale.status, "Payment Pending")
		self.assertEqual(sale.merchant_reference, "PES-1")
		self.assertEqual(sale.sale_source, "Web")

	def test_create_web_checkout_rejects_methods_that_leave_the_page(self):
		"""InnBucks and Omari can't finish inside the hotspot sign-in window;
		an old cached page that still offers them must not start a sale."""
		for method in ("InnBucks", "Omari"):
			with self.subTest(method=method):
				before = frappe.db.count("Voucher Sale", {"sale_source": "Web"})
				with patch(
					"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.initiate_voucher_payment"
				) as init:
					with self.assertRaises(frappe.ValidationError):
						vs.create_web_checkout(self.plan.name, "0771239876", method)
				init.assert_not_called()
				self.assertEqual(frappe.db.count("Voucher Sale", {"sale_source": "Web"}), before)

	def test_create_web_checkout_works_as_guest(self):
		"""The public checkout runs as Guest; initiation must not require read
		permission on Voucher Sale (the sale is created by the same request)."""
		original_user = frappe.session.user
		frappe.set_user("Guest")
		try:
			with (
				patch(
					"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
				) as mock_ms,
				patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._validate_pesepay_combo"),
			):
				mock_ms.return_value = None
				frappe.response["message"] = {
					"success": True,
					"merchant_reference": "PES-2",
					"poll_url": "https://poll.example.com",
					"reference_number": "REF-2",
				}
				result = vs.create_web_checkout(self.plan.name, "0773334444", "EcoCash")
		finally:
			frappe.set_user(original_user)

		self.assertTrue(result["success"])
		sale = frappe.get_doc("Voucher Sale", {"checkout_token": result["checkout_token"]})
		self.assertEqual(sale.status, "Payment Pending")
		self.assertEqual(sale.sale_source, "Web")

	def test_create_web_checkout_marks_payment_failed_on_initiate_error(self):
		"""If PesaPay initiation fails, the sale must persist as Payment Failed
		(even though the request raises) so admin can see what happened."""
		with patch(
			"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment",
			side_effect=frappe.ValidationError("boom"),
		):
			with self.assertRaises(frappe.ValidationError):
				vs.create_web_checkout(self.plan.name, "0775556666", "EcoCash")

		sale = frappe.get_doc("Voucher Sale", {"phone_number": "0775556666"})
		self.assertEqual(sale.status, "Payment Failed")

	def test_create_web_checkout_stores_normalized_client_mac(self):
		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
			) as mock_ms,
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._validate_pesepay_combo"),
		):
			mock_ms.return_value = None
			frappe.response["message"] = {"success": True, "merchant_reference": "PES-M1"}
			ok = vs.create_web_checkout(
				self.plan.name, "0771230001", "EcoCash", client_mac="3e-37-08-80-94-3c"
			)
			frappe.response["message"] = {"success": True, "merchant_reference": "PES-M2"}
			bad = vs.create_web_checkout(self.plan.name, "0771230002", "EcoCash", client_mac="not-a-mac")

		self.assertEqual(
			frappe.db.get_value("Voucher Sale", {"checkout_token": ok["checkout_token"]}, "client_mac"),
			"3E:37:08:80:94:3C",
		)
		self.assertFalse(
			frappe.db.get_value("Voucher Sale", {"checkout_token": bad["checkout_token"]}, "client_mac")
		)

	@staticmethod
	def _random_mac():
		# Unique per run: some code paths commit, so the test DB keeps sales
		# from earlier runs.
		h = uuid.uuid4().hex[:10].upper()
		return "02:" + ":".join(h[i : i + 2] for i in range(0, 10, 2))

	def _make_completed_web_sale(self, mac, code, days_ago=0, status="Completed", source="Web"):
		sale = frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": self.plan.name,
				"amount": 10,
				"currency": "INR",
				"sale_source": source,
				"checkout_token": uuid.uuid4().hex,
				"client_mac": mac,
				"status": status,
				"voucher_code": code,
			}
		).insert(ignore_permissions=True)
		if days_ago:
			frappe.db.set_value(
				"Voucher Sale",
				sale.name,
				"creation",
				frappe.utils.add_days(frappe.utils.now_datetime(), -days_ago),
				update_modified=False,
			)
		return sale

	def _welcome_back(self, mac, usage=None, usage_error=None):
		frappe.cache().delete_keys("rd-rate-limit:*")
		with (
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_settings"),
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn,
		):
			if usage_error:
				mock_conn.return_value.get_voucher_usage.side_effect = usage_error
			else:
				# Unlisted sales are live vouchers with time left.
				live = {"status": "used", "perc_time_used": 10, "perc_data_used": None}
				mock_conn.return_value.get_voucher_usage.side_effect = lambda name: (usage or {}).get(
					name, live
				)
			original_user = frappe.session.user
			frappe.set_user("Guest")
			try:
				return vs.get_welcome_back_voucher(mac)
			finally:
				frappe.set_user(original_user)

	def test_welcome_back_returns_newest_live_voucher_for_device(self):
		mac = self._random_mac()
		self._make_completed_web_sale(mac, "OLDER-1", days_ago=2)
		self._make_completed_web_sale(mac, "NEWER-1", days_ago=1)
		self._make_completed_web_sale(self._random_mac(), "OTHER-DEVICE")

		res = self._welcome_back(mac.lower().replace(":", "-"))

		self.assertEqual(res["found"], True)
		self.assertEqual(res["voucher_code"], "NEWER-1")
		self.assertEqual(res["plan"], self.plan.plan_name)

	def test_welcome_back_skips_exhausted_vouchers(self):
		mac = self._random_mac()
		older = self._make_completed_web_sale(mac, "STILL-GOOD", days_ago=2)
		newer = self._make_completed_web_sale(mac, "USED-UP", days_ago=1)

		res = self._welcome_back(
			mac,
			usage={
				newer.name: {"status": "used", "perc_time_used": 100, "perc_data_used": None},
				older.name: {"status": "used", "perc_time_used": 40, "perc_data_used": None},
			},
		)
		self.assertEqual(res["voucher_code"], "STILL-GOOD")

		for status in ("depleted", "expired"):
			res = self._welcome_back(
				mac,
				usage={
					newer.name: {"status": status},
					older.name: {"status": "used", "perc_data_used": 100},
				},
			)
			self.assertEqual(res, {"found": False}, status)

	def test_welcome_back_offers_an_old_voucher_while_it_has_time_or_data_left(self):
		mac = self._random_mac()
		self._make_completed_web_sale(mac, "MONTH-OLD", days_ago=30)
		self.assertEqual(self._welcome_back(mac)["voucher_code"], "MONTH-OLD")

	def test_welcome_back_finds_a_live_voucher_behind_used_up_ones(self):
		mac = self._random_mac()
		self._make_completed_web_sale(mac, "LIVE-OLD", days_ago=9)
		newer = [self._make_completed_web_sale(mac, f"DONE-{i}", days_ago=8 - i) for i in range(6)]

		res = self._welcome_back(mac, usage={s.name: {"status": "depleted"} for s in newer})
		self.assertEqual(res["voucher_code"], "LIVE-OLD")

	def test_welcome_back_skips_vouchers_missing_from_radiusdesk(self):
		mac = self._random_mac()
		sale = self._make_completed_web_sale(mac, "DELETED-IN-RD")
		self.assertEqual(self._welcome_back(mac, usage={sale.name: None}), {"found": False})

	def test_welcome_back_ignores_unpaid_and_pos_sales(self):
		mac = self._random_mac()
		self._make_completed_web_sale(mac, "", status="Payment Pending")
		self._make_completed_web_sale(mac, "FAILED-1", status="Fulfillment Failed")
		self._make_completed_web_sale(mac, "POS-1", source="POS")

		self.assertEqual(self._welcome_back(mac), {"found": False})

	def test_welcome_back_offers_code_when_radiusdesk_unreachable(self):
		mac = self._random_mac()
		self._make_completed_web_sale(mac, "BEST-EFFORT")

		res = self._welcome_back(mac, usage_error=RadiusDeskException("down"))
		self.assertEqual(res["voucher_code"], "BEST-EFFORT")

	def test_welcome_back_rejects_bad_mac_and_rate_limits(self):
		self.assertEqual(self._welcome_back("<script>"), {"found": False})

		frappe.cache().delete_keys("rd-rate-limit:*")
		mac = self._random_mac()
		for _ in range(vs.WELCOME_BACK_MAC_LIMIT):
			vs.get_welcome_back_voucher(mac)
		with self.assertRaises(frappe.exceptions.TooManyRequestsError):
			vs.get_welcome_back_voucher(mac)

	def test_status_endpoint_returns_code_only_when_completed(self):
		sale = self._make_sale()
		res = vs.get_voucher_sale_status("tok0001")
		self.assertEqual(res["status"], "Draft")
		self.assertNotIn("voucher_code", res)

		sale.db_set("status", "Completed")
		sale.db_set("voucher_code", "DONE-99")
		res = vs.get_voucher_sale_status("tok0001")
		self.assertEqual(res["voucher_code"], "DONE-99")

		res = vs.get_voucher_sale_status("wrong-token")
		self.assertEqual(res["status"], "Not Found")

	def test_confirm_voucher_sale_direct_fulfills_draft_sale(self):
		"""Cashier path for a non-PesaPay mode (e.g. cash): a Draft sale linked
		to the POS invoice is confirmed directly (no PesaPay initiation) and
		fulfilled, stamping the voucher code on the invoice."""
		inv = self._make_pos_invoice()
		sale = frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": self.plan.name,
				"amount": 10,
				"currency": "INR",
				"sale_source": "POS",
				"invoice_doctype": "POS Invoice",
				"invoice_name": inv.name,
				"status": "Draft",
			}
		).insert(ignore_permissions=True)

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 50, "name": "POS-9000"}
			result = vs.confirm_voucher_sale(sale.name, payment_method="Cash")

		self.assertTrue(result["ok"])
		self.assertEqual(result["voucher_code"], "POS-9000")
		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.payment_method, "Cash")
		inv.reload()
		self.assertEqual(inv.radius_voucher_code, "POS-9000")

	def test_confirm_voucher_sale_rejects_non_draft(self):
		sale = self._make_sale(status="Payment Confirmed")
		with self.assertRaises(frappe.ValidationError):
			vs.confirm_voucher_sale(sale.name)

	def test_confirm_voucher_payment_fulfills_pending_sale(self):
		"""POS client path once PesaPay reports SUCCESS: a Payment Pending sale
		with a matching merchant reference is confirmed and fulfilled. Guards a
		regression where the result was double-wrapped through
		_fulfillment_result(fulfill_voucher_sale(...)) and crashed."""
		inv = self._make_pos_invoice()
		sale = frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": self.plan.name,
				"amount": 10,
				"currency": "INR",
				"sale_source": "POS",
				"invoice_doctype": "POS Invoice",
				"invoice_name": inv.name,
				"status": "Payment Pending",
				"merchant_reference": "PES-TEST-REF-1",
			}
		).insert(ignore_permissions=True)
		ir = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Pesepay",
				"reference_doctype": "Voucher Sale",
				"reference_docname": sale.name,
			}
		)
		ir.flags._name = "PES-TEST-REF-1"
		if frappe.db.exists("Integration Request", "PES-TEST-REF-1"):
			frappe.delete_doc("Integration Request", "PES-TEST-REF-1", force=True)
		ir.insert(ignore_permissions=True)

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 51, "name": "POS-9001"}
			result = vs.confirm_voucher_payment("PES-TEST-REF-1")

		self.assertTrue(result["ok"])
		self.assertEqual(result["voucher_code"], "POS-9001")
		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.voucher_code, "POS-9001")

	def test_initiate_rejects_unsupported_method_currency(self):
		"""PesaPay settles only specific combos (EcoCash: USD/ZiG). An
		unsupported pair must fail fast before any gateway call."""
		sale = self._make_sale()
		self.assertEqual(sale.currency, "INR")

		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
			) as mock_pay,
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.get_pesepay_mode_of_payment"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, "does not support"):
				vs.initiate_voucher_payment(sale.name, "0777777777", "EcoCash")

		mock_pay.assert_not_called()

	def test_validate_pesepay_combo_accepts_supported_pairs(self):
		vs._validate_pesepay_combo("EcoCash", "USD")
		vs._validate_pesepay_combo("EcoCash", "ZiG")

	def test_create_web_checkout_rejects_unknown_method(self):
		"""The card selector must not smuggle unvalidated values: an unknown
		payment_method is rejected (by the web checkout's method allow-list,
		ahead of the DocType's Select options) before any gateway call."""
		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
			) as mock_pay,
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.get_pesepay_mode_of_payment"),
		):
			with self.assertRaises(frappe.ValidationError):
				vs.create_web_checkout(self.plan.name, "0777777777", "FakePay")

		mock_pay.assert_not_called()

	def test_ensure_system_user_grants_warehouse_read(self):
		"""The system user needs Warehouse read as insurance for stock-item
		sales (warehouse lookup paths), so it is granted explicitly."""
		from radius_desk.radius_desk.utils.system_user import SYSTEM_ROLE, ensure_system_user

		ensure_system_user()
		perm = frappe.get_value(
			"Custom DocPerm",
			{"parent": "Warehouse", "role": SYSTEM_ROLE, "permlevel": 0},
			"read",
		)
		self.assertEqual(perm, 1)

	def _make_sales_invoice(self, qty=1):
		return frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": "Walk-in Customer",
				"company": "_Test Company",
				"currency": "INR",
				"items": [{"item_code": "WiFi Voucher", "qty": qty, "rate": 10}],
				"payments": [{"mode_of_payment": "Pesepay-Test Gateway", "amount": 10 * qty}],
			}
		).insert(ignore_permissions=True)

	def test_get_voucher_price_falls_back_to_plan_price(self):
		self._clear_wifi_item_prices()
		price, _ = vs.get_voucher_price("WiFi Voucher", "_Test Company", 10, "INR")
		self.assertEqual(price, 10)

	def test_get_voucher_price_uses_item_price(self):
		if not frappe.db.exists("Price List", "Standard Selling"):
			self.skipTest("Standard Selling price list not present")
		self._clear_wifi_item_prices()
		ip = frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": "WiFi Voucher",
				"price_list": "Standard Selling",
				"price_list_rate": 7,
				"currency": "INR",
				"selling": 1,
			}
		).insert(ignore_permissions=True)
		try:
			price, _ = vs.get_voucher_price("WiFi Voucher", "_Test Company", 10, "INR")
			self.assertEqual(price, 7)
		finally:
			# Self-clean: a committed Item Price flips the effective currency in
			# every later reader of get_voucher_price, so never leave it behind.
			frappe.delete_doc("Item Price", ip.name, force=True)

	def test_auto_voucher_on_invoice_submit(self):
		"""Submitting a Sales Invoice containing the voucher item must
		auto-create (and fulfill) a Voucher Sale and stamp the code back."""
		self._clear_wifi_item_prices()
		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 9, "name": "AUTO-1"}
			inv = self._make_sales_invoice()
			inv.submit()

		sale = frappe.get_doc("Voucher Sale", {"invoice_doctype": "Sales Invoice", "invoice_name": inv.name})
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.amount, 10)
		self.assertEqual(sale.sale_source, "Sales")
		inv.reload()
		self.assertEqual(inv.radius_voucher_code, "AUTO-1")
		self.assertEqual(inv.radius_voucher_plan, self.plan.name)

	def test_multi_voucher_invoice_shows_every_code(self):
		"""A qty-3 sale makes three vouchers; the invoice field and the receipt
		print must carry all three, not just the last one fulfilled."""
		self._clear_wifi_item_prices()
		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.side_effect = [
				{"id": 11, "name": "MULTI-1"},
				{"id": 12, "name": "MULTI-2"},
				{"id": 13, "name": "MULTI-3"},
			]
			inv = self._make_sales_invoice(qty=3)
			inv.submit()

		inv.reload()
		self.assertEqual(inv.radius_voucher_code, "MULTI-1, MULTI-2, MULTI-3")
		self.assertEqual(
			[v.voucher_code for v in vs.get_invoice_vouchers("Sales Invoice", inv.name)],
			["MULTI-1", "MULTI-2", "MULTI-3"],
		)
		html = frappe.get_print("Sales Invoice", inv.name, print_format="Voucher Receipt - Sales")
		for code in ("MULTI-1", "MULTI-2", "MULTI-3"):
			self.assertIn(code, html)
		self.assertIn("Voucher Codes", html)

	def test_mixed_plan_invoice_has_no_single_plan(self):
		"""Two vouchers on different plans: the invoice keeps both codes but no
		single plan, rather than whichever sale was stamped last."""
		self._clear_wifi_item_prices()
		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.side_effect = [
				{"id": 31, "name": "MIX-1"},
				{"id": 32, "name": "MIX-2"},
			]
			inv = self._make_sales_invoice(qty=2)
			inv.submit()
		sales = frappe.get_all(
			"Voucher Sale",
			filters={"invoice_doctype": "Sales Invoice", "invoice_name": inv.name},
			pluck="name",
			order_by="creation asc",
		)
		self.assertEqual(
			vs.invoice_voucher_fields("Sales Invoice", inv.name)["radius_voucher_plan"], self.plan.name
		)

		# Disabled so it never becomes the plan other tests' invoices resolve to.
		other_plan = frappe.copy_doc(self.plan)
		other_plan.plan_name = "Mixed Plan " + frappe.generate_hash(length=5)
		other_plan.enabled = 0
		other_plan.insert(ignore_permissions=True)
		try:
			frappe.db.set_value("Voucher Sale", sales[1], "plan", other_plan.name)
			fields = vs.invoice_voucher_fields("Sales Invoice", inv.name)
		finally:
			frappe.db.set_value("Voucher Sale", sales[1], "plan", self.plan.name)
			frappe.delete_doc("Voucher Plan", other_plan.name, force=True)

		self.assertEqual(fields["radius_voucher_code"], "MIX-1, MIX-2")
		self.assertIsNone(fields["radius_voucher_plan"])

	def test_restamp_patch_fixes_invoices_stamped_with_one_code(self):
		"""Invoices fulfilled before the fix kept only the last code; the patch
		writes all of them back."""
		from radius_desk.patches.v16 import restamp_multi_voucher_invoices

		self._clear_wifi_item_prices()
		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.side_effect = [
				{"id": 21, "name": "OLD-1"},
				{"id": 22, "name": "OLD-2"},
			]
			inv = self._make_sales_invoice(qty=2)
			inv.submit()
		inv.db_set("radius_voucher_code", "OLD-2")  # what the old stamping left

		restamp_multi_voucher_invoices.execute()

		self.assertEqual(
			frappe.db.get_value("Sales Invoice", inv.name, "radius_voucher_code"), "OLD-1, OLD-2"
		)

	def test_auto_voucher_draft_exists_before_background_job(self):
		"""The POS receipt polls right after submit, but the worker can start
		10+ seconds later -- the Draft sale must exist at submit time, and the
		job (enqueued after commit) only fulfills it."""
		self._clear_wifi_item_prices()
		with patch("radius_desk.radius_desk.utils.voucher_automation.frappe.enqueue") as mock_enqueue:
			inv = self._make_sales_invoice()
			inv.submit()

		key = {"invoice_doctype": "Sales Invoice", "invoice_name": inv.name}
		sale = frappe.get_doc("Voucher Sale", key)
		self.assertEqual(sale.status, "Draft")
		self.assertFalse(sale.voucher_code)
		self.assertTrue(mock_enqueue.call_args.kwargs["enqueue_after_commit"])
		codes = vs.get_voucher_codes_for_invoice("Sales Invoice", inv.name)
		self.assertEqual([c["status"] for c in codes], ["Draft"])

		from radius_desk.radius_desk.utils.voucher_automation import process_invoice_vouchers

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 92, "name": "AUTO-LATE"}
			process_invoice_vouchers("Sales Invoice", inv.name)

		self.assertEqual(frappe.db.count("Voucher Sale", key), 1)
		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.voucher_code, "AUTO-LATE")

	def test_auto_voucher_is_idempotent(self):
		"""Re-submitting (or any second pass) must not create a second sale."""
		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			mock_conn.return_value.create_voucher.return_value = {"id": 91, "name": "AUTO-2"}
			inv = self._make_sales_invoice()
			inv.submit()
		count = frappe.db.count(
			"Voucher Sale", {"invoice_doctype": "Sales Invoice", "invoice_name": inv.name}
		)
		self.assertEqual(count, 1)

	def test_pos_opening_entry_rollover_closes_prior_entry(self):
		mode = "Pesepay-Test Gateway"
		entry_name = ensure_today_open_pos_entry("_Test Company", mode)
		frappe.db.set_value("POS Opening Entry", entry_name, "period_start_date", "2020-01-01 00:00:00")

		next_name = ensure_today_open_pos_entry("_Test Company", mode)

		self.assertNotEqual(entry_name, next_name)
		open_entries = frappe.get_all(
			"POS Opening Entry",
			filters={"pos_profile": "RD Web - _TC", "status": "Open"},
			pluck="name",
		)
		self.assertEqual(open_entries, [next_name])

	def test_create_web_checkout_rejects_pesepay_redirect_url(self):
		"""PesaPay seamless must never return a redirect for embed buyers —
		pre-auth hotspot clients can't reach PesaPay (outside the walled garden)."""
		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
			) as mock_ms,
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._validate_pesepay_combo"),
		):
			mock_ms.return_value = None
			frappe.response["message"] = {
				"success": True,
				"merchant_reference": "PES-R",
				"poll_url": "",
				"reference_number": "REF-R",
				"redirect_url": "https://pay.pesepay.com/x",
			}
			with self.assertRaises(frappe.ValidationError):
				vs.create_web_checkout(self.plan.name, "0778889900", "EcoCash")

		sale = frappe.get_doc("Voucher Sale", {"phone_number": "0778889900"})
		self.assertEqual(sale.status, "Payment Failed")

	def test_voucher_sale_registered_as_pesepay_reference(self):
		# pesepay's guest checkout rejects unregistered reference doctypes, so
		# without this hook every web checkout fails at payment initiation.
		self.assertIn("Voucher Sale", frappe.get_hooks("pesepay_reference_doctypes"))

	def test_create_web_checkout_requires_phone_digits_before_rate_limit(self):
		for phone in ("", None, "+-- ()"):
			with patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.ensure_rate_limit"
			) as mock_rl:
				with self.assertRaises(frappe.ValidationError):
					vs.create_web_checkout(self.plan.name, phone, "EcoCash")
				mock_rl.assert_not_called()

	def test_create_web_checkout_rate_limits_per_phone(self):
		suffix = uuid.uuid4().hex[:6]
		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.make_seamless_payment"
			) as mock_ms,
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._validate_pesepay_combo"),
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._client_ip",
				return_value="10.99.99.99",
			),
		):
			mock_ms.return_value = None
			frappe.response["message"] = {
				"success": True,
				"merchant_reference": "PES-RL",
				"poll_url": "https://poll.example.com",
				"reference_number": "REF-RL",
			}
			phone = f"0771{suffix}"
			with patch("radius_desk.radius_desk.utils.hotspot_embed.time") as clock:
				clock.time.return_value = 1_000_000_000
				for _ in range(5):
					vs.create_web_checkout(self.plan.name, phone, "EcoCash")
				with self.assertRaises(frappe.exceptions.TooManyRequestsError):
					vs.create_web_checkout(self.plan.name, phone, "EcoCash")
				# a different phone is unaffected
				vs.create_web_checkout(self.plan.name, f"0772{suffix}", "EcoCash")
			# the next 10-minute window lets the same phone try again
			with patch("radius_desk.radius_desk.utils.hotspot_embed.time") as clock:
				clock.time.return_value = 1_000_000_000 + 600
				vs.create_web_checkout(self.plan.name, phone, "EcoCash")

	def test_guest_web_checkout_confirm_success_completes_sale(self):
		"""A Guest poll that observes PesaPay SUCCESS must complete the sale.

		The guest endpoint resolves the sale through its unguessable
		checkout_token, but the shared confirmation core is also exposed to
		the POS client with strict permission checks — the guest path must use
		the non-permission-checked core without weakening the public endpoint.
		"""
		suffix = uuid.uuid4().hex[:8]
		token = f"tok-guest-{suffix}"
		ref = f"PES-GUEST-{suffix.upper()}"
		sale = self._make_sale()
		sale.db_set("status", "Payment Pending", update_modified=True)
		sale.db_set("merchant_reference", ref, update_modified=True)
		sale.db_set("poll_url", "https://poll.example.com", update_modified=True)
		sale.db_set("payment_gateway", "Pesepay-Test Gateway", update_modified=True)
		sale.db_set("checkout_token", token, update_modified=True)
		frappe.cache().delete(frappe.cache().make_key(f"rd-pesepay-poll:{token}"))
		if frappe.db.exists("Integration Request", ref):
			frappe.delete_doc("Integration Request", ref, force=True)
		# Production shape: the IR references the Voucher Sale. (Without the
		# reference, pesepay's submit-permission gate was never reached and this
		# test passed while every real guest payment failed to fulfil.)
		ir = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Pesepay",
				"reference_doctype": "Voucher Sale",
				"reference_docname": sale.name,
			}
		)
		ir.flags._name = ref
		ir.insert(ignore_permissions=True)

		original_user = frappe.session.user
		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				vs.confirm_voucher_payment(ref)
			with (
				patch(
					"pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status",
					return_value={"transactionStatus": "SUCCESS"},
				),
				patch(
					"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector"
				) as mock_conn,
			):
				mock_conn.return_value.create_voucher.return_value = {
					"id": 77,
					"name": f"GUEST-{suffix}",
				}
				result = vs.confirm_voucher_web_checkout(token)
		finally:
			frappe.set_user(original_user)

		self.assertEqual(result["status"], "Completed")
		self.assertEqual(result["voucher_code"], f"GUEST-{suffix}")
		sale.reload()
		self.assertEqual(sale.status, "Completed")
		self.assertEqual(sale.voucher_code, f"GUEST-{suffix}")
		self.assertEqual(frappe.db.get_value("Integration Request", ref, "status"), "Completed")

	def test_overlapping_guest_polls_create_one_invoice(self):
		"""Two checkout polls that both see PesaPay SUCCESS for the same sale
		must fulfil it once.

		Production 2026-11-30: RD-VS-20261130-00060 got two POS invoices created
		0.6 ms apart, because two overlapping guest polls both passed the
		"Payment Confirmed" check. Runs both polls on their own DB connections at
		the same moment, with MariaDB snapshot isolation off (older servers, where
		the duplicate happened) and on (11.6+ default)."""
		for snapshot_isolation in ("OFF", "ON"):
			with self.subTest(innodb_snapshot_isolation=snapshot_isolation):
				self._race_two_guest_polls(snapshot_isolation)

	def _race_two_guest_polls(self, snapshot_isolation):
		suffix = uuid.uuid4().hex[:8]
		token = f"tok-race-{suffix}"
		sale = frappe.get_doc(
			{
				"doctype": "Voucher Sale",
				"plan": self.plan.name,
				"amount": 10,
				"currency": "INR",
				"sale_source": "Web",
				"status": "Payment Pending",
				"merchant_reference": f"PES-RACE-{suffix.upper()}",
				"poll_url": "https://poll.example.com",
				"payment_gateway": "Pesepay-Test Gateway",
				"checkout_token": token,
			}
		).insert(ignore_permissions=True)
		# The polls run on their own connections, so fixtures must be committed.
		frappe.db.commit()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.delete_doc, "Voucher Sale", sale.name, force=True)

		site = frappe.local.site
		start = threading.Barrier(2)
		results = []
		invoice_calls = []

		def slow_invoice(sale_doc, plan, settings):
			# The real invoice step calls ensure_system_user() first; it used to
			# COMMIT, which released the sale lock mid-fulfillment in production.
			from radius_desk.radius_desk.utils.system_user import ensure_system_user

			ensure_system_user()
			invoice_calls.append(sale_doc.name)
			time.sleep(0.5)  # widen the window, like a real invoice submit
			return f"INV-RACE-{suffix}-{len(invoice_calls)}", "POS Invoice"

		def poll():
			frappe.init(site=site)
			frappe.connect()
			try:
				has_setting = frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'")
				if has_setting:
					frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {snapshot_isolation}")
				elif snapshot_isolation == "ON":
					results.append("skip")
					return
				frappe.set_user("Guest")
				# Like a real poll, read the sale before the race window opens.
				frappe.get_doc("Voucher Sale", sale.name, ignore_permissions=True)
				start.wait()
				results.append(vs.confirm_voucher_web_checkout(token))
				frappe.db.commit()
			except Exception as exc:
				frappe.db.rollback()
				results.append(exc)
			finally:
				frappe.destroy()

		with (
			patch(
				"pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status",
				return_value={"transactionStatus": "SUCCESS"},
			),
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._should_poll_pesepay",
				return_value=True,
			),
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._mark_integration_request_completed"
			),
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._create_pos_invoice",
				side_effect=slow_invoice,
			),
			patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn,
		):
			mock_conn.return_value.find_voucher_by_extra_value.return_value = None
			mock_conn.return_value.create_voucher.return_value = {"id": 99, "name": f"RACE-{suffix}"}
			threads = [threading.Thread(target=poll) for _ in range(2)]
			for t in threads:
				t.start()
			for t in threads:
				t.join(timeout=60)

		if "skip" in results:
			return  # this MariaDB has no snapshot-isolation setting
		errors = [r for r in results if isinstance(r, Exception)]
		self.assertEqual(errors, [], "a poll raised instead of backing off")
		self.assertEqual(len(invoice_calls), 1, "both polls created an invoice")
		# The winner completes the sale. The loser backs off without waiting
		# (NOWAIT) and reports whatever was committed at that moment; the page
		# simply polls again.
		statuses = sorted(r["status"] for r in results)
		self.assertIn("Completed", statuses)
		self.assertTrue(
			set(statuses) <= {"Completed", "Payment Pending", "Payment Confirmed", "Voucher Created"},
			statuses,
		)
		frappe.db.rollback()  # fresh snapshot to see the threads' commits
		self.assertEqual(
			frappe.db.get_value("Voucher Sale", sale.name, ["status", "invoice_name"]),
			("Completed", f"INV-RACE-{suffix}-1"),
		)

	def _hold_sale_row(self, sale_name):
		"""Lock the sale row from another connection until the returned release()
		is called, like an in-flight fulfillment in another request."""
		site = frappe.local.site
		locked, release = threading.Event(), threading.Event()

		def holder():
			frappe.init(site=site)
			frappe.connect()
			try:
				frappe.db.sql("SELECT name FROM `tabVoucher Sale` WHERE name=%s FOR UPDATE", sale_name)
				locked.set()
				release.wait(30)
				frappe.db.rollback()
			finally:
				frappe.destroy()

		thread = threading.Thread(target=holder)
		thread.start()
		self.assertTrue(locked.wait(10), "holder never took the lock")

		def done():
			release.set()
			thread.join(30)

		self.addCleanup(done)
		return done

	def test_busy_sale_backs_off_without_waiting(self):
		"""A sale locked by another request must make fulfillment back off
		immediately (NOWAIT), not hold a connection and worker for MariaDB's 50 s
		lock wait (the pos_expenses 2026-11-19 connection pile-up)."""
		sale = self._make_sale()
		sale.db_set("status", "Payment Confirmed")
		frappe.db.commit()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.delete_doc, "Voucher Sale", sale.name, force=True)
		release = self._hold_sale_row(sale.name)

		with patch("radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._get_connector") as mock_conn:
			started = time.monotonic()
			with self.assertRaises(vs.VoucherSaleBusyError):
				vs.fulfill_voucher_sale(sale.name)
			waited = time.monotonic() - started
		release()

		self.assertLess(waited, 2, "fulfillment waited on the lock instead of backing off")
		mock_conn.return_value.create_voucher.assert_not_called()

	def test_guest_poll_reports_status_when_sale_is_busy(self):
		suffix = uuid.uuid4().hex[:8]
		token = f"tok-busy-{suffix}"
		sale = self._make_sale()
		sale.db_set(
			{
				"status": "Payment Pending",
				"merchant_reference": f"PES-BUSY-{suffix.upper()}",
				"poll_url": "https://poll.example.com",
				"checkout_token": token,
			}
		)
		frappe.db.commit()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.delete_doc, "Voucher Sale", sale.name, force=True)
		release = self._hold_sale_row(sale.name)
		errors_before = frappe.db.count("Error Log")

		with (
			patch(
				"pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status",
				return_value={"transactionStatus": "SUCCESS"},
			),
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._should_poll_pesepay",
				return_value=True,
			),
		):
			result = vs.confirm_voucher_web_checkout(token)
		release()

		self.assertEqual(result, {"status": "Payment Pending"})
		self.assertEqual(frappe.db.count("Error Log"), errors_before, "a busy sale is not an error")

	def test_lock_refuses_a_deleted_sale(self):
		sale = self._make_sale()
		frappe.db.delete("Voucher Sale", sale.name)
		with self.assertRaises(frappe.DoesNotExistError):
			vs._lock_sale(sale)

	def test_webhook_skip_on_busy_sale_is_logged(self):
		sale = self._make_sale()
		with (
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale._lock_sale",
				side_effect=vs.VoucherSaleBusyError("busy"),
			),
			patch(
				"radius_desk.radius_desk.doctype.voucher_sale.voucher_sale.fulfill_voucher_sale"
			) as fulfill,
			patch("frappe.logger") as logger,
		):
			sale.on_payment_authorized("Completed")
		fulfill.assert_not_called()
		self.assertEqual(
			logger.return_value.info.call_args.args,
			("Voucher Sale %s busy; skipped on_payment_authorized", sale.name),
		)

	def test_ensure_system_user_does_not_commit(self):
		"""It runs mid-fulfillment; a commit there releases the sale lock."""
		from radius_desk.radius_desk.utils.system_user import ensure_system_user

		with patch.object(frappe.db, "commit") as commit:
			ensure_system_user()
		commit.assert_not_called()

	def test_confirm_rejects_integration_request_of_another_sale(self):
		"""The confirmation only completes the Pesepay IR that belongs to the
		sale being confirmed."""
		suffix = uuid.uuid4().hex[:8]
		ref = f"PES-OTHER-{suffix.upper()}"
		sale = self._make_sale()
		other = self._make_sale()
		sale.db_set("status", "Payment Pending", update_modified=True)
		sale.db_set("merchant_reference", ref, update_modified=True)
		ir = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Pesepay",
				"reference_doctype": "Voucher Sale",
				"reference_docname": other.name,
			}
		)
		ir.flags._name = ref
		ir.insert(ignore_permissions=True)

		logs_before = frappe.db.count("Error Log", {"method": "RadiusDesk mark IR confirmed"})
		with self.assertRaises(frappe.ValidationError) as ctx:
			vs._confirm_voucher_payment(ref, check_permission=False)
		# One clear message, not logged as a failure or wrapped a second time.
		self.assertIn("No Pesepay payment found", str(ctx.exception))
		self.assertNotIn("could not be confirmed", str(ctx.exception))
		self.assertEqual(
			frappe.db.count("Error Log", {"method": "RadiusDesk mark IR confirmed"}), logs_before
		)
		self.assertNotEqual(frappe.db.get_value("Integration Request", ref, "status"), "Completed")
		self.assertEqual(frappe.db.get_value("Voucher Sale", sale.name, "status"), "Payment Pending")

	def test_system_user_passes_erpnext_invoice_permission_checks(self):
		"""Every explicit has_permission check in ERPNext's invoice path must
		pass for the service user that creates the voucher invoice. Production
		failed on POS Profile read (2026-11-29) after the voucher was created."""
		from radius_desk.radius_desk.utils.system_user import SYSTEM_USER, ensure_system_user

		ensure_system_user()
		profile = frappe.get_all("POS Profile", pluck="name", limit=1)
		checks = [
			("POS Profile", "read"),
			("Customer", "read"),
			("Company", "select"),
			("Item", "read"),
			("Item", "select"),
			("Account", "read"),
			("Payment Terms Template", "read"),
			("Payment Term", "select"),
			("Batch", "select"),
			("POS Invoice", "submit"),
			("Sales Invoice", "submit"),
		]
		original_user = frappe.session.user
		frappe.set_user(SYSTEM_USER)
		try:
			denied = [f"{d}:{p}" for d, p in checks if not frappe.has_permission(d, p)]
			if profile:
				self.assertTrue(frappe.has_permission("POS Profile", "read", doc=profile[0]))
		finally:
			frappe.set_user(original_user)
		self.assertEqual(denied, [])

	def test_confirm_poll_backs_off_outbound_pesepay_calls(self):
		"""confirm_voucher_web_checkout must not hammer PesaPay outbound —
		at most one real poll per 3s per checkout_token."""
		sale = self._make_sale()
		sale.db_set("status", "Payment Pending")
		sale.db_set("poll_url", "https://poll.example.com")
		token = sale.checkout_token
		frappe.cache().delete(frappe.cache().make_key(f"rd-pesepay-poll:{token}"))
		with patch(
			"pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status",
			return_value={},
		) as mock_poll:
			vs.confirm_voucher_web_checkout(token)
			vs.confirm_voucher_web_checkout(token)
		self.assertEqual(mock_poll.call_count, 1)
		# The backoff marker must expire (~3s), else sales would never confirm
		key = frappe.cache().make_key(f"rd-pesepay-poll:{token}")
		self.assertGreater(frappe.cache().ttl(key), 0)
