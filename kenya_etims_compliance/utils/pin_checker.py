"""KRA PIN Checker by PIN integration (developer.go.ke), on the shared GavaConnect client."""

import re

from kenya_etims_compliance.utils import gava_client


def check_pin(pin):
	"""Validate a KRA PIN via PIN Checker by PIN.

	Returns one of:
	    {"valid": True, "data": {KRAPIN, TypeOfTaxpayer, Name, StatusOfPIN}}
	    {"valid": False, "message": "..."}
	"""
	if not pin:
		return {"valid": False, "message": "No PIN provided"}
	if not re.match(r"^[AP]\d{9}[A-Z]$", pin):
		return {
			"valid": False,
			"message": "PIN format invalid. Expected: 'A' or 'P' + 9 digits + letter (e.g. P051234567T)",
		}

	try:
		resp = gava_client.post("/checker/v1/pinbypin", {"KRAPIN": pin}, timeout=20)
	except Exception as e:  # network errors, bad token response, or missing credentials (frappe.ValidationError)
		return {"valid": False, "message": f"Could not reach KRA: {e!s}"}

	try:
		body = resp.json()
	except ValueError:
		return {"valid": False, "message": f"KRA returned non-JSON (HTTP {resp.status_code}): {resp.text[:200]}"}

	if body.get("Status") == "OK" and body.get("PINDATA"):
		return {"valid": True, "data": body["PINDATA"], "code": body.get("ResponseCode")}

	# Detect KRA gateway 5xx errors (their backend is down, nothing we can do)
	fault = body.get("fault") or {}
	if resp.status_code >= 500 or fault:
		fault_reason = fault.get("detail", {}).get("reason") or fault.get("faultstring", "")
		mode = gava_client.mode()
		return {
			"valid": False,
			"message": (
				f"KRA {mode} backend is unreachable (HTTP {resp.status_code}). "
				f"This is a KRA-side outage, not a configuration problem. "
				f"Detail: {fault_reason or 'no reason given'}. "
				f"{'Try again in a few minutes, or switch to Production in eTIMS Settings if you have prod credentials.' if mode == 'Sandbox' else 'Try again shortly or contact KRA support.'}"
			),
			"code": resp.status_code,
		}

	return {
		"valid": False,
		"message": body.get("Message") or f"KRA error {body.get('ResponseCode', resp.status_code)}",
		"code": body.get("ResponseCode"),
	}
