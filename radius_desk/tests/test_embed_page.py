import importlib.util
import json
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase


def _load_page_module():
	path = Path(frappe.get_app_path("radius_desk")) / "www" / "voucher-checkout" / "index.py"
	spec = importlib.util.spec_from_file_location("rd_voucher_checkout_index", path)
	mod = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(mod)
	return mod


class TestEmbedContext(IntegrationTestCase):
	def setUp(self):
		self.mod = _load_page_module()
		self.original_form_dict = getattr(frappe.local, "form_dict", None)
		frappe.local.form_dict = frappe._dict({})

	def tearDown(self):
		frappe.local.form_dict = self.original_form_dict or frappe._dict({})

	def _get_context(self):
		context = frappe._dict()
		self.mod.get_context(context)
		return context

	def test_normal_mode_has_no_embed(self):
		context = self._get_context()
		self.assertNotIn("embed", context)
		self.assertTrue(context.plans is not None)

	def test_embed_mode_sets_flag_and_validates_params(self):
		frappe.local.form_dict = frappe._dict(
			{
				"embed": "1",
				"linklogin": "http://192.168.88.1/login",
				"linkorig": "http://192.168.88.1/",
			}
		)
		context = self._get_context()
		self.assertTrue(context.embed)
		self.assertEqual(context.linklogin, "http://192.168.88.1/login")
		self.assertEqual(context.linkorig, "http://192.168.88.1/")
		parsed = json.loads(context.embed_json)
		self.assertEqual(parsed["linklogin"], "http://192.168.88.1/login")

	def test_embed_mode_drops_invalid_params(self):
		frappe.local.form_dict = frappe._dict(
			{
				"embed": "1",
				"linklogin": "https://evil.com/login",
				"linkorig": "http://192.168.88.1/",
			}
		)
		context = self._get_context()
		self.assertTrue(context.embed)
		self.assertIsNone(context.linklogin)
		self.assertEqual(context.linkorig, "http://192.168.88.1/")
		parsed = json.loads(context.embed_json)
		self.assertIsNone(parsed["linklogin"])

	def test_configured_hotspot_login_url_pins_exact_match(self):
		"""With Hotspot Login URL set in settings, only that exact URL passes —
		any other private-IP linklogin is dropped (LAN redirect guard)."""
		frappe.db.set_single_value("Radius Desk Settings", "hotspot_login_url", "http://192.168.88.1/login")
		self.addCleanup(frappe.db.set_single_value, "Radius Desk Settings", "hotspot_login_url", None)

		frappe.local.form_dict = frappe._dict(
			{
				"embed": "1",
				"linklogin": "http://10.66.66.6/login",  # other private IP — must be dropped
			}
		)
		context = self._get_context()
		self.assertIsNone(context.linklogin)

		frappe.local.form_dict = frappe._dict(
			{
				"embed": "1",
				"linklogin": "http://192.168.88.1/login",
			}
		)
		context = self._get_context()
		self.assertEqual(context.linklogin, "http://192.168.88.1/login")

	def test_embed_mode_accepts_droplet_portal_return_url(self):
		"""Captive-portal return leg: a droplet login URL (with query) passes
		as linklogin so the portal can redirect #rd-voucher= back to it."""
		droplet_url = (
			"https://radius.giftmugweni.com/login/njeremoto/index.html?nasid=njeremoto-cafe-01&type=mikrotik"
		)
		frappe.local.form_dict = frappe._dict({"embed": "1", "linklogin": droplet_url})
		context = self._get_context()
		self.assertEqual(context.linklogin, droplet_url)
		parsed = json.loads(context.embed_json)
		self.assertEqual(parsed["linklogin"], droplet_url)

	def test_embed_mode_passes_normalized_mac(self):
		frappe.local.form_dict = frappe._dict(
			{"embed": "1", "linklogin": "http://192.168.88.1/login", "mac": "3e:37:08:80:94:3c"}
		)
		context = self._get_context()
		self.assertEqual(json.loads(context.embed_json)["mac"], "3E:37:08:80:94:3C")

	def test_embed_mode_drops_invalid_mac(self):
		frappe.local.form_dict = frappe._dict(
			{"embed": "1", "linklogin": "http://192.168.88.1/login", "mac": '"></script><script>x'}
		)
		context = self._get_context()
		self.assertIsNone(json.loads(context.embed_json)["mac"])
		self.assertNotIn("<script>", context.embed_json)


class TestEmbedPageRendering(IntegrationTestCase):
	def _get(self, path):
		client = frappe.utils.get_test_client()
		site = frappe.local.site
		result = {}

		def request_in_thread():
			# The WSGI app resolves the site from the request's Host header by
			# default and destroys the request-local context on close. Run it in
			# a worker thread with get_site_name pinned to this test site, like
			# frappe's own test_api.py does, so the test thread's context survives.
			with patch("frappe.app.get_site_name", return_value=site):
				result["response"] = client.get(path)

		thread = Thread(target=request_in_thread)
		thread.start()
		thread.join()
		response = result["response"]
		self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
		return response.get_data(as_text=True)

	def test_embed_page_renders_without_chrome(self):
		html = self._get("/voucher-checkout/?embed=1")
		self.assertIn("window.RD_EMBED", html)
		self.assertIn("rd-embed", html)
		self.assertNotIn('class="navbar', html)
		self.assertNotIn("web-footer", html.split("<style")[0])  # ignore CSS selectors
		# the colocated checkout JS must load in embed mode (frappe.ready guard)
		self.assertIn("plan-list", html)

	def test_checkout_js_explains_rate_limit(self):
		# Frappe Cloud swaps the 429 body for its own HTML page, so the page
		# must branch on the status code to tell the customer to wait.
		html = self._get("/voucher-checkout/")
		self.assertIn("xhr.status === 429", html)
		self.assertIn("Too many payment attempts for this number", html)

	def test_checkout_js_sends_client_mac(self):
		html = self._get("/voucher-checkout/")
		self.assertIn("client_mac: (window.RD_EMBED && window.RD_EMBED.mac)", html)

	def test_welcome_back_allows_cors_for_portal_origin_only(self):
		"""The droplet login page calls the lookup cross-origin; the response
		must carry CORS for that origin and nothing for any other."""
		client = frappe.utils.get_test_client()
		site = frappe.local.site
		path = (
			"/api/method/radius_desk.radius_desk.doctype.voucher_sale.voucher_sale"
			".get_welcome_back_voucher?mac=02:00:00:00:00:01"
		)
		results = {}

		def call(origin):
			with patch("frappe.app.get_site_name", return_value=site):
				results[origin] = client.get(path, headers={"Origin": origin})

		for origin in ("https://radius.giftmugweni.com", "https://evil.example.com"):
			frappe.cache().delete_keys("rd-rate-limit:*")
			thread = Thread(target=call, args=(origin,))
			thread.start()
			thread.join()

		good = results["https://radius.giftmugweni.com"]
		self.assertEqual(good.status_code, 200, good.get_data(as_text=True))
		self.assertEqual(good.headers.get("Access-Control-Allow-Origin"), "https://radius.giftmugweni.com")
		self.assertEqual(good.get_json()["message"], {"found": False})
		self.assertIsNone(results["https://evil.example.com"].headers.get("Access-Control-Allow-Origin"))

	def test_normal_page_still_has_chrome(self):
		html = self._get("/voucher-checkout/")
		# The colocated index.js *reads* window.RD_EMBED, so the bare string
		# appears in the inline script — only embed mode ever assigns it.
		self.assertNotIn("window.RD_EMBED = ", html)
		self.assertNotIn('class="rd-embed"', html)

	def test_footer_branded_bsmitech(self):
		html = self._get("/voucher-checkout/")
		self.assertIn("Bsmitech Solutions", html)
		self.assertIn("https://bsmtechsolutions.co.zw/", html)
		self.assertNotIn("frappe.io/erpnext?source=website_footer", html)

	def test_injection_in_link_params_cannot_break_out(self):
		html = self._get(
			'/voucher-checkout/?embed=1&linklogin=http://192.168.88.1/login"><script>alert(1)</script>'
		)
		self.assertIn('"linklogin": null', html)
		self.assertNotIn("alert(1)", html)

	def test_portal_brand_header_rendered(self):
		html = self._get("/voucher-checkout/?embed=1")
		self.assertIn("rd-brand", html)
		self.assertIn("/assets/radius_desk/img/njeremoto-logo.png", html)
		self.assertIn("Njeremoto Internet Cafe", html)

	def test_theme_stylesheet_linked_in_both_modes(self):
		for path in ("/voucher-checkout/", "/voucher-checkout/?embed=1"):
			html = self._get(path)
			self.assertIn("/assets/radius_desk/css/hotspot-theme.css", html)

	def test_payment_method_cards_rendered(self):
		html = self._get("/voucher-checkout/")
		# EcoCash only: InnBucks and Omari make the customer leave the page.
		self.assertEqual(html.count('class="rd-method-card'), 1)
		for method in ("InnBucks", "Omari"):
			self.assertNotIn(f'data-method="{method}"', html)
		self.assertIn(
			'<button type="button" class="rd-method-card selected" role="radio" '
			'aria-checked="true" data-method="EcoCash">EcoCash</button>',
			html,
		)
		self.assertIn('id="payment-method-fallback" value="EcoCash"', html)
		# NOTE: the quoted id below does NOT match id="payment-method-fallback".
		self.assertNotIn('id="payment-method"', html)

	def test_checkout_modal_structure(self):
		html = self._get("/voucher-checkout/")
		modal_at = html.index('id="checkout-modal"')
		# radiogroup, close button and all three panels live inside the modal
		self.assertIn('class="rd-method-row"', html[modal_at:])
		self.assertIn('id="modal-close"', html[modal_at:])
		for panel in ('id="checkout-panel"', 'id="status-panel"', 'id="result-panel"'):
			self.assertGreater(html.index(panel), modal_at, panel)
