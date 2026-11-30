from __future__ import annotations

import ipaddress
import re
import time
from urllib.parse import urlsplit

import frappe
from frappe import _

# After IP validation, restrict the whole URL to a conservative charset so the
# validated value can be embedded in JSON/HTML without injection risk. RouterOS
# login URLs only ever contain host, path, an urlencoded dst parameter (which
# may use + for spaces), and [ ] around IPv6 literals.
_SAFE_URL_RE = re.compile(r"^[A-Za-z0-9:/.?=&%_+\[\]-]+$")


def validate_hotspot_url(
	url: str | None,
	expected_url: str | None = None,
	return_prefix: str | None = None,
) -> str | None:
	"""Return the URL unchanged only if it points at a router: http(s) scheme
	and a private / loopback / link-local IP-literal host, with no userinfo and
	no unexpected characters. Anything else returns None so callers drop the
	parameter (prevents open redirects + injection from ?linklogin / ?linkorig).

	When ``expected_url`` is set (Radius Desk Settings > Hotspot Login URL in
	production), the URL must match it EXACTLY — otherwise a crafted checkout
	link could deliver the voucher fragment to any other host on the local
	network. The private-IP heuristic alone is only a development fallback.

	When ``return_prefix`` is set (Radius Desk Settings > Hotspot Portal Return
	Prefix), an https URL on that exact host whose path starts with the prefix
	path is also accepted, query string preserved. This is the captive-portal
	return leg: after payment the portal redirects to the portal login page
	(e.g. https://radius.giftmugweni.com/login/...) with the voucher code in a
	#rd-voucher fragment. The host allowlist stays a single pinned operator
	domain — anything else still returns None.
	"""
	if return_prefix:
		portal = _match_portal_return_url(url, return_prefix)
		if portal is not None:
			return portal
	cleaned = _sanitize_hotspot_url(url)
	if cleaned is None:
		return None
	if expected_url:
		expected = _sanitize_hotspot_url(expected_url)
		if not expected or cleaned != expected:
			return None
	return cleaned


def _match_portal_return_url(url: str | None, return_prefix: str | None) -> str | None:
	"""Match a captive-portal return URL against a pinned https prefix.

	Requires: https scheme, exact same host (and port) as the prefix, path
	starting with the prefix path, no userinfo, and the conservative charset.
	Returns the full URL (query preserved — the login page needs its params)
	or None.
	"""
	if not url or not return_prefix:
		return None
	try:
		u = urlsplit(url.strip())
		p = urlsplit(return_prefix.strip())
	except ValueError:
		return None
	if p.scheme != "https" or not p.hostname or not p.path:
		return None  # fail closed on a misconfigured prefix
	if u.scheme != "https":
		return None
	if u.username or u.password:
		return None
	if (u.hostname or "").lower() != p.hostname.lower():
		return None
	try:
		ports_match = (u.port or 443) == (p.port or 443)
	except ValueError:
		return None  # non-numeric (or out-of-range) port — drop, don't 500
	if not ports_match:
		return None
	if not (u.path or "/").startswith(p.path):
		return None
	if not _SAFE_URL_RE.fullmatch(url.strip()):
		return None
	return url.strip()


def _sanitize_hotspot_url(url: str | None) -> str | None:
	if not url:
		return None
	try:
		parts = urlsplit(url.strip())
	except ValueError:
		return None
	if parts.scheme not in ("http", "https"):
		return None
	if parts.username or parts.password:
		return None
	host = parts.hostname
	if not host:
		return None
	try:
		ip = ipaddress.ip_address(host)
	except ValueError:
		# No hostnames at all — not even single-label (http://evil/ resolves)
		return None
	if not (ip.is_private or ip.is_loopback or ip.is_link_local):
		return None
	if not _SAFE_URL_RE.fullmatch(url.strip()):
		return None
	return url.strip()


DEFAULT_PORTAL_RETURN_PREFIX = "https://radius.giftmugweni.com/login/"

_MAC_HEX_RE = re.compile(r"[0-9A-Fa-f]")


def normalize_mac(mac: str | None) -> str | None:
	"""Return ``AA:BB:CC:DD:EE:FF`` for any common MAC spelling (colons,
	dashes, dots, none, any case), or None if it isn't exactly 12 hex digits.

	The router passes the device MAC to the login page as ``mac=`` (from
	RouterOS ``$(mac-esc)``). The checkout page and the welcome-back lookup
	both go through this, so stored and queried values always compare equal,
	and only safe characters ever reach JSON/HTML."""
	if not mac:
		return None
	mac = mac.strip()
	if len(mac) > 32 or re.search(r"[^0-9A-Fa-f:.\-]", mac):
		return None
	digits = "".join(_MAC_HEX_RE.findall(mac)).upper()
	if len(digits) != 12:
		return None
	return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def portal_origin() -> str | None:
	"""``scheme://host[:port]`` of the captive-portal login page (Radius Desk
	Settings > Hotspot Portal Return Prefix), or None if it isn't https."""
	prefix = (
		frappe.db.get_single_value("Radius Desk Settings", "hotspot_portal_return_prefix")
		or DEFAULT_PORTAL_RETURN_PREFIX
	)
	try:
		parts = urlsplit(prefix.strip())
		port = parts.port
	except ValueError:
		return None  # unparseable URL or non-numeric port
	if parts.scheme != "https" or not parts.hostname:
		return None
	# Rebuild from hostname + port so userinfo (user:pass@) in a misconfigured
	# prefix can never end up in the CORS origin.
	return f"https://{parts.hostname}" + (f":{port}" if port and port != 443 else "")


def ensure_rate_limit(identifier: str, limit: int, window_seconds: int) -> None:
	"""Raise TooManyRequestsError once `identifier` is used more than `limit`
	times in the current fixed window. Cache-backed, best-effort; fails open if
	the cache is unavailable."""
	cache = frappe.cache()
	window_number = int(time.time() // window_seconds)
	key = cache.make_key(f"rd-rate-limit:{identifier}:{window_number}")
	try:
		count = cache.incr(key)
		if count == 1:
			cache.expire(key, window_seconds)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "radius_desk rate limit cache unavailable")
		return  # fail open: an abuse backstop must not block paying customers
	if count > limit:
		raise frappe.exceptions.TooManyRequestsError(
			_("Too many requests. Please wait a few minutes and try again.")
		)
