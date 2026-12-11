"""KRA GavaConnect (developer.go.ke) client shared by the PIN Checker and TOT Return Filing.

OAuth client_credentials -> bearer token (cached per mode) -> POST. Credentials and mode live
on eTIMS Settings (gava_mode, gava_consumer_key, gava_consumer_secret).
"""

import base64

import frappe
from frappe import _
import requests

TOKEN_TTL = 3300  # KRA token lives 3600s; refresh 5 min early
BASES = {"Sandbox": "https://sbx.kra.go.ke", "Production": "https://api.kra.go.ke"}


def mode():
	return (frappe.get_cached_doc("eTIMS Settings").get("gava_mode") or "Sandbox").strip()


def _token():
	# Sandbox and Production tokens are not interchangeable, so cache them separately.
	cache_key = f"kra_gava_token:{mode()}"
	if cached := frappe.cache.get_value(cache_key):
		return cached

	s = frappe.get_cached_doc("eTIMS Settings")
	key, secret = s.get("gava_consumer_key"), s.get_password("gava_consumer_secret", raise_exception=False)
	if not key or not secret:
		frappe.throw(
			_("KRA GavaConnect credentials are not set: fill Consumer Key and Consumer Secret in eTIMS Settings."),
			frappe.ValidationError,
		)

	resp = requests.get(
		f"{BASES[mode()]}/v1/token/generate",
		params={"grant_type": "client_credentials"},
		headers={"Authorization": "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()},
		timeout=15,
	)
	resp.raise_for_status()
	token = resp.json().get("access_token")
	if not token:
		raise ValueError(f"KRA token endpoint returned no access_token: {resp.text[:200]}")
	frappe.cache.set_value(cache_key, token, expires_in_sec=TOKEN_TTL)
	return token


def post(path, payload, timeout=60):
	"""POST to a GavaConnect API and return the raw response.

	Only a 401 is retried (with a fresh token): KRA rejected the token before processing, so nothing
	was filed. Any other outcome, including a timeout, is returned/raised as is, never re-sent.
	"""
	def send():
		return requests.post(
			f"{BASES[mode()]}{path}",
			json=payload,
			headers={"Content-Type": "application/json", "Authorization": f"Bearer {_token()}"},
			timeout=timeout,
		)

	resp = send()
	if resp.status_code == 401:
		frappe.cache.delete_value(f"kra_gava_token:{mode()}")
		resp = send()
	return resp
