import json
import traceback
from datetime import datetime, timedelta

import frappe
import requests
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime
from rq.timeouts import JobTimeoutException

from kenya_etims_compliance.custom_methods.notifications import (
	send_queue_failure_alert,
	send_unsigned_invoice_alert,
)
from kenya_etims_compliance.utils.etims_utils import eTIMS
from kenya_etims_compliance.utils.kra_client import KRAClient
from kenya_etims_compliance.utils.credit_notes import return_payload_problems

def should_use_queue():
	"""Return whether the queue should be used based on eTIMS settings."""
	from kenya_etims_compliance.kenya_etims_compliance.doctype.etims_settings.etims_settings import (
		get_etims_settings,
	)

	settings = get_etims_settings()
	return settings.get("enable_queue", 1)


# The shared `custom_etims_queue_status`/`custom_etims_queue_entry` fields on
# a source document belong to its PRIMARY fiscal submission only. A primary
# success handler may enqueue further auxiliary calls on its own (e.g. Sales
# Invoice's post-signing stock-master sync) — those get their own eTIMS
# Invoice Queue row for audit/retry, but must never drive the shared fields:
# a later auxiliary failure would mask an already-signed receipt behind an
# unrelated timeout, and a later auxiliary success would be fed through the
# wrong doctype response parser (guaranteed exception, silently swallowed).
PRIMARY_ENDPOINTS = {
	"Sales Invoice": {"save_sales"},
	"Purchase Invoice": {"insert_purchase"},
	"Stock Entry": {"insert_stock_io"},
}


def _is_primary_submission(reference_doctype, api_endpoint):
	return api_endpoint in PRIMARY_ENDPOINTS.get(reference_doctype, set())


def _blocked_credit_note(queue_entry, ref_doc):
	"""Park a queued sales return whose payload is not a valid credit note.

	Covers rows queued before the fix: they are marked Failed with the reason,
	with retries exhausted, so neither the scheduler nor a manual retry sends them.
	"""
	if queue_entry.api_endpoint != "save_sales" or ref_doc.doctype != "Sales Invoice":
		return False
	problems = return_payload_problems(ref_doc, json.loads(queue_entry.payload))
	if not problems:
		return False
	queue_entry.status = "Failed"
	queue_entry.retry_count = queue_entry.max_retries or 3
	queue_entry.next_retry_at = None
	queue_entry.last_error = "\n".join(problems)
	queue_entry.save(ignore_permissions=True)
	_update_source_status(queue_entry, "Failed", queue_entry.last_error)
	return True


def enqueue_invoice(doc, payload, api_endpoint, branch_id=None):
	"""Create queue entry and enqueue background job.

	Args:
	    doc: The source document (Sales Invoice, Purchase Invoice, Stock Entry)
	    payload: Dict payload to send to KRA API
	    api_endpoint: KRA endpoint method name on KRAClient
	    branch_id: Optional branch ID for KRAClient

	Returns:
	    The created eTIMS Invoice Queue doc name
	"""
	# A sales return that is not a valid credit note must never reach KRA: it
	# would be signed as a sale and cannot be taken back. Fail loudly instead.
	if doc.doctype == "Sales Invoice" and api_endpoint == "save_sales":
		problems = return_payload_problems(doc, payload)
		if problems:
			frappe.throw("<br>".join(problems), title=_("Credit note not sent to KRA"))

	queue_entry = frappe.get_doc(
		{
			"doctype": "eTIMS Invoice Queue",
			"reference_doctype": doc.doctype,
			"reference_name": doc.name,
			"status": "Queued",
			"api_endpoint": api_endpoint,
			"payload": json.dumps(payload, default=str),
			"branch_id": branch_id or "",
			"queued_at": now_datetime(),
		}
	)
	queue_entry.insert(ignore_permissions=True)

	# Set status on the source document — but only for the primary fiscal
	# submission; see PRIMARY_ENDPOINTS above.
	if _is_primary_submission(doc.doctype, api_endpoint):
		frappe.db.set_value(
			doc.doctype,
			doc.name,
			{
				"custom_etims_queue_status": "Queued",
				"custom_etims_queue_entry": queue_entry.name,
			},
			update_modified=False,
		)

	frappe.enqueue(
		"kenya_etims_compliance.custom_methods.queue_processor.process_queue_entry",
		queue="long",
		timeout=600,
		queue_entry_name=queue_entry.name,
		enqueue_after_commit=True,
	)
	return queue_entry.name


def process_queue_entry(queue_entry_name):
	"""Process a single queue entry - called by background worker.

	Locks the row with FOR UPDATE to prevent duplicate processing.
	Calls the KRA API and updates both the queue entry and source document.
	"""
	# Lock the queue entry to prevent concurrent processing
	locked = _lock_queue_row(queue_entry_name)
	if not locked or locked.status not in ("Queued", "Failed"):
		return  # Already processing or sent

	queue_entry = frappe.get_doc("eTIMS Invoice Queue", queue_entry_name)

	# Cancel-guard (CRITICAL 3): the source doc may have been cancelled or
	# amended away after the queue entry was written but before we get here.
	# Without this check, a cancelled invoice still gets signed as a valid
	# sale. The cancel hook (InvoiceLifecycle) marks the entry Cancelled;
	# this guard also catches "docstatus dropped" cases the hook missed.
	try:
		ref_doc = frappe.get_doc(
			queue_entry.reference_doctype, queue_entry.reference_name
		)
		if ref_doc.docstatus != 1:
			queue_entry.status = "Cancelled"
			queue_entry.last_error = (
				f"Reference {queue_entry.reference_doctype} {queue_entry.reference_name} "
				f"is no longer submitted (docstatus={ref_doc.docstatus}). Skipping KRA submission."
			)
			queue_entry.save(ignore_permissions=True)
			frappe.db.commit()
			_update_source_status(queue_entry, "Cancelled")
			return
	except frappe.DoesNotExistError:
		queue_entry.status = "Cancelled"
		queue_entry.last_error = (
			f"Reference {queue_entry.reference_doctype} {queue_entry.reference_name} no longer exists."
		)
		queue_entry.save(ignore_permissions=True)
		frappe.db.commit()
		_update_source_status(queue_entry, "Cancelled")
		return

	if _blocked_credit_note(queue_entry, ref_doc):
		return

	queue_entry.status = "Processing"
	queue_entry.processing_at = now_datetime()
	queue_entry.save(ignore_permissions=True)
	frappe.db.commit()

	# Update source doc status
	_update_source_status(queue_entry, "Processing")

	# Idempotency barrier: once KRA accepts the submission, the fiscal receipt
	# exists at KRA — a later failure must NEVER re-transmit (duplicate receipt).
	kra_accepted = False

	try:
		payload = json.loads(queue_entry.payload)
		client = KRAClient(branch_id=queue_entry.branch_id or None, defer_breaker=True)

		# Connection pre-flight check (Spec 6.7)
		# NOTE: Some physical OSCU devices do not support selectOrgUsrInfo
		# and return 404. In that case we still attempt the actual submission
		# because saveTrnsSalesOsdc may work fine (the original app behaviour).
		if client.headers:
			preflight = client.check_status()
			error_msg = preflight.get("error", "")
			is_404_preflight = "404" in error_msg or "invalid JSON" in error_msg.lower()

			if not preflight.get("connected") and not is_404_preflight:
				# OSCU/VSCU is genuinely down — leave in Queued state for retry later.
				# CRITICAL 5 fix: bump retry_count so the exhaustion guard can fire.
				queue_entry.reload()
				queue_entry.retry_count = (queue_entry.retry_count or 0) + 1
				exhausted = queue_entry.retry_count >= (queue_entry.max_retries or 3)
				queue_entry.status = "Failed" if exhausted else "Queued"
				queue_entry.last_error = f"Pre-flight check failed: {error_msg}"
				queue_entry.next_retry_at = None if exhausted else _calculate_next_retry(queue_entry.retry_count)
				queue_entry.save(ignore_permissions=True)
				frappe.db.commit()
				_update_source_status(queue_entry, queue_entry.status)
				if queue_entry.status == "Failed":
					_handle_exhausted(queue_entry)
				return

		# Fail fast if no authentication headers — prevents cryptic KRA error 900
		if not client.headers:
			raise ValueError(
				f"No active TIS Device Initialization found for branch '{queue_entry.branch_id or 'default'}'. "
				"Cannot send to KRA without authentication headers (tin, bhfId, cmcKey)."
			)

		# Call the appropriate KRA API method
		api_method = getattr(client, queue_entry.api_endpoint, None)
		if not api_method:
			raise ValueError(f"Unknown API endpoint: {queue_entry.api_endpoint}")

		# A retry may follow an attempt KRA recorded but never acknowledged: ask before re-sending.
		if queue_entry.api_endpoint == "save_sales" and (queue_entry.retry_count or 0) > 0:
			_, rows = _fetch_kra_sales(client, payload)
			known = _find_sale(rows, payload)
			if known and _adopt(
				queue_entry, known, "Found at KRA before re-sending; signature adopted, nothing re-sent."
			):
				return

		result = api_method(payload)

		if "Error" in result:
			if (
				result.get("OutcomeUnknown")
				and queue_entry.api_endpoint == "save_sales"
				and _verify_with_kra(queue_entry, client, payload, result)
			):
				return
			raise ValueError(result["Error"])

		# KRA accepted — past this point a failure must not downgrade to Failed.
		kra_accepted = True

		# Success
		queue_entry.status = "Sent"
		queue_entry.sent_at = now_datetime()
		queue_entry.response_data = json.dumps(result.get("Success", result), default=str)
		queue_entry.save(ignore_permissions=True)
		frappe.db.commit()

		# Update the source document with KRA response data
		_handle_success(queue_entry, result)

	except JobTimeoutException:
		# RQ timeout — let it propagate so the worker marks the job failed and
		# the scheduler can retry on the next tick. Do NOT swallow as Failed
		# (CRITICAL 5/timeout bug): the worker must NOT silently re-enqueue.
		frappe.db.rollback()
		raise
	except frappe.ValidationError:
		# Validation errors are deterministic and should bubble up to the user
		# (e.g. a stale branch_id after a credentials rotation). Retrying is
		# pointless and the original ValidationError is more informative than
		# a generic Failed retry path.
		frappe.db.rollback()
		raise
	except Exception as e:
		frappe.db.rollback()

		if kra_accepted:
			# KRA already accepted — only post-success processing (QR/receipt/
			# source-status) failed. Keep "Sent"; re-transmitting would create a
			# DUPLICATE fiscal receipt. The invoice may lack QR/signature until
			# reprocessed manually — this is logged loudly as a known residual.
			frappe.db.set_value(
				"eTIMS Invoice Queue",
				queue_entry_name,
				{"status": "Sent", "last_error": ("Post-success processing failed: " + str(e))[:2000]},
				update_modified=False,
			)
			frappe.db.commit()
			frappe.log_error(
				title=f"eTIMS post-success FAILED — kept Sent, NOT retried: {queue_entry.reference_name}"[:140],
				message=traceback.format_exc(),
			)
			return

		# KRA 924 = invcNo already used at KRA. The local allocator only sees this
		# site's numbers, so a shared SCU / other POS / restored DB puts KRA ahead.
		# Retrying the same frozen payload can never succeed — renumber instead.
		if (
			queue_entry.api_endpoint == "save_sales"
			and "(924)" in str(e)
			and (queue_entry.retry_count or 0) < (queue_entry.max_retries or 3)
			and _handle_duplicate_number(queue_entry)
		):
			return

		error_msg = str(e)[:2000]

		queue_entry.reload()
		queue_entry.retry_count = (queue_entry.retry_count or 0) + 1
		new_retry_count = queue_entry.retry_count
		queue_entry.status = "Failed"
		if new_retry_count >= (queue_entry.max_retries or 3):
			queue_entry.last_error = (
				f"Exhausted after {new_retry_count} attempts: {error_msg}"
			)
			queue_entry.next_retry_at = None
		else:
			queue_entry.last_error = error_msg
			queue_entry.next_retry_at = _calculate_next_retry(new_retry_count)
		queue_entry.save(ignore_permissions=True)
		frappe.db.commit()

		_update_source_status(queue_entry, "Failed", error_msg)

		frappe.log_error(
			title=f"eTIMS Queue Error: {queue_entry.reference_name}",
			message=traceback.format_exc(),
		)

		if queue_entry.status == "Failed" and new_retry_count >= (queue_entry.max_retries or 3):
			_handle_exhausted(queue_entry)


# --- Settling an outcome we cannot see ----------------------------------------
# A timeout, reset or unreadable reply on saveTrnsSalesOsdc says nothing about whether
# KRA recorded the invoice (Nuruwatt ACC-SINV-2026-00969: KRA signed it, we saw a
# timeout). So "outcome unknown" is settled by asking KRA, never by re-sending: a record
# that is ours is adopted (its receipt goes through the normal success handler), an
# unreachable KRA parks the row as NEEDS_VERIFICATION, and only a verified absence falls
# back to a retry. A retry reuses the same invcNo, so KRA's 924 stops a duplicate.
NEEDS_VERIFICATION = "Needs Verification"


def _lock_queue_row(name):
	"""FOR UPDATE on a queue row; its status and processing_at, or None if it is gone."""
	queue = frappe.qb.DocType("eTIMS Invoice Queue")
	rows = (
		frappe.qb.from_(queue)
		.where(queue.name == name)
		.for_update()
		.select(queue.status, queue.processing_at)
	).run(as_dict=True)
	return rows[0] if rows else None


def _fetch_kra_sales(client, payload, days=1):
	"""(reached, rows): KRA's sales list from `days` before the invoice's salesDt.

	A short window keeps the lookup itself from timing out (the old 400-day one did).
	"""
	try:
		since = datetime.strptime(str(payload.get("salesDt")), "%Y%m%d") - timedelta(days=days)
	except ValueError:
		since = now_datetime() - timedelta(days=days + 1)
	res = client.search_trns("selectTrnsSalesList", {"lastReqDt": since.strftime("%Y%m%d%H%M%S")})
	if "Success" not in res:
		return False, []
	return True, (res["Success"] or {}).get("salesList") or []


def _same_sale(row, payload):
	"""Does a KRA sales-list row describe this payload's invoice?"""
	try:
		same_no = int(row.get("invcNo")) == int(payload.get("invcNo"))
		same_amt = abs(float(row.get("totAmt") or 0) - float(payload.get("totAmt") or 0)) < 0.005
	except (TypeError, ValueError):
		return False
	same_type = not (row.get("rcptTyCd") and payload.get("rcptTyCd")) or row["rcptTyCd"] == payload["rcptTyCd"]
	return (
		same_no
		and same_amt
		and same_type
		and str(row.get("salesDt")) == str(payload.get("salesDt"))
		and (row.get("custNm") or "") == (payload.get("custNm") or "")
	)


def _find_sale(rows, payload):
	return next((r for r in rows if _same_sale(r, payload)), None)


def _receipt_block(row):
	"""The SCU receipt fields of a KRA sales-list row, shaped like a save_sales response.

	None when the row lacks a signature or a 14-digit sdcDateTime: nothing to adopt.
	"""
	nested = row.get("receipt") if isinstance(row.get("receipt"), dict) else {}
	keys = ("curRcptNo", "totRcptNo", "intrlData", "rcptSign", "sdcDateTime")
	data = {k: nested.get(k) or row.get(k) for k in keys}
	stamp = "".join(ch for ch in str(data["sdcDateTime"] or "") if ch.isdigit())
	if not data["rcptSign"] or len(stamp) != 14:
		return None
	data["sdcDateTime"] = stamp
	return data


def _adopt(queue_entry, row, note):
	"""KRA already holds this invoice: finish it from KRA's receipt. False if the row has none."""
	data = _receipt_block(row)
	if not data:
		return False
	queue_entry.reload()
	queue_entry.status = "Sent"
	queue_entry.sent_at = now_datetime()
	queue_entry.next_retry_at = None
	queue_entry.response_data = json.dumps(data)
	queue_entry.last_error = note[:2000]
	queue_entry.save(ignore_permissions=True)
	frappe.db.set_value(
		queue_entry.reference_doctype,
		queue_entry.reference_name,
		"custom_etims_last_error",
		"",
		update_modified=False,
	)
	frappe.db.commit()
	# Signature, QR, receipt record and the stock leg run here, once.
	_handle_success(queue_entry, {"Success": data})
	return True


def _hold_for_verification(queue_entry, reason):
	"""Park the row: KRA may hold this invoice and cannot be asked. Never auto-retried or re-sent."""
	queue_entry.reload()
	queue_entry.status = NEEDS_VERIFICATION
	queue_entry.next_retry_at = None
	queue_entry.last_error = reason[:2000]
	queue_entry.save(ignore_permissions=True)
	frappe.db.commit()
	_update_source_status(queue_entry, NEEDS_VERIFICATION, reason)
	return True


def _verify_with_kra(queue_entry, client, payload, result):
	"""Settle a save_sales whose outcome is unknown. True = settled (adopted or parked);
	False = KRA answered and has no such invoice, so the normal retry path applies.

	The circuit breaker counts the timeout only now: a record found means KRA was up
	and slow, not down; an unreachable or empty answer is a real failure.
	"""
	reached, rows = _fetch_kra_sales(client, payload)
	known = _find_sale(rows, payload)
	if known:
		note = (
			f"{result['Error']} -- KRA already holds invoice {payload.get('invcNo')}; "
			"signature adopted from KRA, not re-sent."
		)
		return _adopt(queue_entry, known, note) or _hold_for_verification(
			queue_entry, note + " KRA's record has no receipt signature: verify manually."
		)
	if result.get("BreakerDeferred"):
		client.trip_breaker()
	if not reached:
		return _hold_for_verification(
			queue_entry,
			f"{result['Error']} -- KRA could not be reached to check whether invoice "
			f"{payload.get('invcNo')} was recorded; not re-sent.",
		)
	return False


def _handle_duplicate_number(queue_entry):
	"""KRA 924 (invcNo already used). Look up whose record it is before anything else.

	Ours (lost acknowledgement): adopt it. Someone else's: renumber. Cannot tell: park.
	"""
	queue_entry.reload()
	payload = json.loads(queue_entry.payload)
	client = KRAClient(branch_id=queue_entry.branch_id or None)
	reached, rows = _fetch_kra_sales(client, payload)
	if reached and not rows:
		reached, rows = _fetch_kra_sales(client, payload, days=30)  # quiet site: widen once
	known = _find_sale(rows, payload)
	if known:
		note = (
			f"KRA 924: invoice {payload.get('invcNo')} is already ours at KRA; "
			"signature adopted, not re-sent."
		)
		return _adopt(queue_entry, known, note) or _hold_for_verification(
			queue_entry, note + " KRA's record has no receipt signature: verify manually."
		)
	if not rows:
		return _hold_for_verification(
			queue_entry,
			f"KRA 924 on invoice {payload.get('invcNo')}, but KRA's list could not be read "
			"to see whose it is; not re-sent.",
		)
	return _renumber_duplicate_invoice(queue_entry, payload, rows)


def _renumber_duplicate_invoice(queue_entry, payload, rows):
	"""Move a 924-rejected Sales Invoice (KRA's record at that number is not ours) to the
	next free eTIMS number and re-queue. New number = max(KRA's highest, local highest) + 1.
	"""
	from kenya_etims_compliance.custom_methods.sales_invoice import (
		get_last_inv_number,
		sync_kra_invoice_floor,
	)

	old = payload.get("invcNo")
	doc = frappe.get_doc(queue_entry.reference_doctype, queue_entry.reference_name)
	branch_id = doc.custom_tax_branch_office
	sync_kra_invoice_floor(branch_id, rows=rows)
	new = get_last_inv_number(doc, branch_id)  # max(device floor, local max) + 1

	payload["invcNo"] = new
	frappe.db.set_value(doc.doctype, doc.name, "custom_invoice_number", new, update_modified=False)
	queue_entry.payload = json.dumps(payload)
	queue_entry.status = "Queued"
	queue_entry.retry_count = (queue_entry.retry_count or 0) + 1
	queue_entry.next_retry_at = None
	queue_entry.last_error = f"KRA 924: invoice number {old} already used at KRA; renumbered to {new}"
	queue_entry.save(ignore_permissions=True)
	frappe.db.commit()
	_update_source_status(queue_entry, "Queued")
	frappe.enqueue(
		"kenya_etims_compliance.custom_methods.queue_processor.process_queue_entry",
		queue="short",
		queue_entry_name=queue_entry.name,
	)
	return True


# A fresh enqueue is processed by its enqueue_after_commit job within seconds;
# only treat a still-"Queued" entry as orphaned once it is older than this.
ORPHAN_QUEUED_MINUTES = 15

# A real process_queue_entry run finishes in well under a minute (API timeout is
# ~30s). Anything in "Processing" longer than this means the worker died mid-run.
PROCESSING_STALE_MINUTES = 30


def _reset_stuck_processing(now):
	"""Reset entries stuck in "Processing" (worker crashed mid-run) back to Queued.

	Safe to re-drive: if the crash happened AFTER KRA accepted, re-sending the same
	invcNo is rejected by KRA as a duplicate (error_codes "already submitted"), so
	no duplicate fiscal receipt is created — the entry lands Failed/incomplete and
	can be recovered via "Search Sales Transaction". The threshold is far beyond the
	API timeout so only dead workers are affected.
	"""
	stuck = frappe.get_all(
		"eTIMS Invoice Queue",
		filters={
			"status": "Processing",
			"processing_at": ["<", add_to_date(now, minutes=-PROCESSING_STALE_MINUTES)],
		},
		pluck="name",
	)
	for name in stuck:
		frappe.db.set_value(
			"eTIMS Invoice Queue",
			name,
			{"status": "Queued", "next_retry_at": now},
			update_modified=False,
		)
		frappe.log_error(
			title=f"eTIMS: reset stale Processing -> Queued: {name}"[:140],
			message="Worker likely crashed mid-run; re-queued. KRA rejects duplicate "
			"invcNo, so no duplicate receipt risk.",
		)
	if stuck:
		frappe.db.commit()
	return stuck


def retry_failed_invoices():
	"""Scheduled job (every 5 min): re-drive queue entries that are stuck.

	Rescues three classes, deduped:
	  1. "Failed" entries whose backoff (next_retry_at) has elapsed.
	  2. "Queued" entries reset by the pre-flight-down path (have next_retry_at).
	  3. Orphaned fresh enqueues whose enqueue_after_commit job was lost (worker
	     crash / redis flush): next_retry_at is null but queued_at is old.

	Double-picking a fresh entry is harmless — process_queue_entry's FOR UPDATE
	lock + status guard ("Queued"/"Failed" only) absorbs the race.
	"""
	now = now_datetime()
	cols = ["name", "retry_count", "max_retries"]

	# Reset dead-worker "Processing" entries to Queued first so they are rescued
	# by the Queued bucket below in this same run.
	_reset_stuck_processing(now)

	entries = frappe.get_all(
		"eTIMS Invoice Queue",
		filters={"status": "Failed", "next_retry_at": ["<=", now]},
		fields=cols, order_by="queued_at asc", limit=50,
	)
	entries += frappe.get_all(
		"eTIMS Invoice Queue",
		filters={"status": "Queued", "next_retry_at": ["<=", now]},
		fields=cols, order_by="queued_at asc", limit=50,
	)
	entries += frappe.get_all(
		"eTIMS Invoice Queue",
		filters={
			"status": "Queued",
			"next_retry_at": ["is", "not set"],
			"queued_at": ["<", add_to_date(now, minutes=-ORPHAN_QUEUED_MINUTES)],
		},
		fields=cols, order_by="queued_at asc", limit=50,
	)

	seen = set()
	for entry in entries:
		if entry.name in seen:
			continue
		seen.add(entry.name)
		if (entry.retry_count or 0) >= (entry.max_retries or 3):
			continue

		frappe.enqueue(
			"kenya_etims_compliance.custom_methods.queue_processor.process_queue_entry",
			queue="long",
			timeout=600,
			queue_entry_name=entry.name,
		)


# --- Reconcile unsigned sales against KRA ---------------------------------------


def _reconcilable(row, now):
	"""Failed / Needs Verification rows, and Processing rows whose worker died."""
	if row.status in ("Failed", NEEDS_VERIFICATION):
		return True
	stale = add_to_date(now, minutes=-PROCESSING_STALE_MINUTES)
	return row.status == "Processing" and bool(row.processing_at) and row.processing_at < stale


def _decide(entry, known, reached):
	if not reached:
		return "kra_unreachable"
	if known:
		return "adopt" if _receipt_block(known) else "hold_no_signature"
	return "release_for_retry" if entry.status == NEEDS_VERIFICATION else "no_record"


def _apply_decision(entry, known, decision):
	"""Carry out one decision under the queue row lock. False if nothing changed."""
	locked = _lock_queue_row(entry.name)
	if not locked or not _reconcilable(locked, now_datetime()):
		return False  # settled by someone else since we looked
	queue_entry = frappe.get_doc("eTIMS Invoice Queue", entry.name)
	if decision == "adopt":
		note = "Reconciled with KRA: invoice already recorded there; signature adopted, nothing re-sent."
		return _adopt(queue_entry, known, note)
	if decision == "hold_no_signature":
		return _hold_for_verification(
			queue_entry, "KRA holds this invoice but its record has no receipt signature: verify manually."
		)
	if decision == "release_for_retry":
		queue_entry.retry_count = (queue_entry.retry_count or 0) + 1
		queue_entry.status = "Failed"
		queue_entry.next_retry_at = _calculate_next_retry(queue_entry.retry_count)
		queue_entry.last_error = "Verified with KRA: no record of this invoice there; retry scheduled."
		queue_entry.save(ignore_permissions=True)
		frappe.db.commit()
		_update_source_status(queue_entry, "Failed", queue_entry.last_error)
		return True
	return False


def _reconcile(invoice_name=None, dry_run=True, limit=50):
	"""Settle unsigned sales submissions against what KRA actually recorded.

	One KRA lookup per branch covers every candidate. Returns one report row per candidate:
	{invoice, queue_entry, status, decision, applied}. A dry run never writes anything.
	"""
	now = now_datetime()
	filters = {
		"reference_doctype": "Sales Invoice",
		"api_endpoint": "save_sales",
		"status": ["in", ["Failed", NEEDS_VERIFICATION, "Processing"]],
	}
	if invoice_name:
		filters["reference_name"] = invoice_name
	entries = frappe.get_all(
		"eTIMS Invoice Queue",
		filters=filters,
		fields=["name", "reference_name", "branch_id", "status", "processing_at", "payload"],
		order_by="queued_at asc",
		limit=limit,
	)

	by_branch = {}
	for entry in entries:
		if not _reconcilable(entry, now):
			continue
		docstatus, signature = frappe.db.get_value(
			"Sales Invoice", entry.reference_name, ["docstatus", "custom_receipt_signature"]
		) or (None, None)
		if docstatus == 1 and not signature:
			by_branch.setdefault(entry.branch_id or None, []).append(entry)

	report = []
	for branch, group in by_branch.items():
		payloads = {e.name: json.loads(e.payload) for e in group}
		client = KRAClient(branch_id=branch)
		earliest = min(str(p.get("salesDt")) for p in payloads.values())
		reached, rows = _fetch_kra_sales(client, {"salesDt": earliest})
		for entry in group:
			known = _find_sale(rows, payloads[entry.name]) if reached else None
			decision = _decide(entry, known, reached)
			applied = False if dry_run else _apply_decision(entry, known, decision)
			report.append(
				{
					"invoice": entry.reference_name,
					"queue_entry": entry.name,
					"status": entry.status,
					"decision": decision,
					"applied": applied,
				}
			)
	return report


@frappe.whitelist()
def reconcile_failed_sales(invoice_name=None, dry_run=1):
	"""Settle Failed / Needs Verification / stuck sales submissions against KRA's records.

	A record KRA holds for the invoice is adopted (signature, QR, receipt, stock leg run once,
	nothing is re-sent). Dry run (the default) only reports what would happen. Safe to re-run.
	"""
	frappe.only_for("eTIMS Administrator")
	return _reconcile(invoice_name, dry_run=cint(dry_run))


def reconcile_unsigned_sales():
	"""Scheduled job (every 10 min): reconcile unsigned sales against KRA."""
	done = [r for r in _reconcile(dry_run=False) if r["applied"]]
	if done:
		frappe.logger().info(f"eTIMS reconcile settled {len(done)} sales: {done}")
	return done


# A submitted invoice with signing on that KRA has not signed after this long needs a person.
UNSIGNED_ALERT_MINUTES = 10
UNSIGNED_ALERT_REPEAT_SECONDS = 6 * 3600


def alert_unsigned_invoices():
	"""Scheduled job (every 10 min): notify eTIMS administrators of unsigned invoices.

	Covers Failed, Needs Verification, stuck and never-queued alike: the test is the
	absent signature, not the queue state. Each invoice re-alerts every 6 hours.
	"""
	now = now_datetime()
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={
			"docstatus": 1,
			"custom_update_invoice_in_tims": 1,
			"custom_update_sales_to_etims": 0,
			"creation": [
				"between",
				[
					add_to_date(now, days=-REPAIR_LOOKBACK_DAYS),
					add_to_date(now, minutes=-UNSIGNED_ALERT_MINUTES),
				],
			],
		},
		fields=["name", "custom_etims_queue_status"],
		order_by="creation asc",
		limit=100,
	)
	fresh = [i for i in invoices if not frappe.cache.get_value(f"etims_unsigned_alerted:{i.name}")]
	if not fresh:
		return []
	send_unsigned_invoice_alert(fresh)
	for invoice in fresh:
		frappe.cache.set_value(
			f"etims_unsigned_alerted:{invoice.name}", 1, expires_in_sec=UNSIGNED_ALERT_REPEAT_SECONDS
		)
	return [i.name for i in fresh]


@frappe.whitelist()
def get_queue_status():
	"""Return queue statistics for the dashboard."""
	frappe.has_permission("eTIMS Invoice Queue", "read", throw=True)
	stats = {}
	for status in ("Queued", "Processing", "Sent", "Failed", "Cancelled"):
		stats[status] = frappe.db.count("eTIMS Invoice Queue", filters={"status": status})
	stats["total"] = sum(stats.values())
	return stats


@frappe.whitelist()
def retry_single_entry(queue_entry_name):
	"""Manually retry a single queue entry stuck in Failed or Queued.

	"Queued" is included because the pre-flight-down path in
	``process_queue_entry`` deliberately leaves a not-yet-exhausted entry
	"Queued" rather than "Failed" (see its CRITICAL 5 comment) — that state
	is just as retry-eligible as "Failed", and both ``process_queue_entry``'s
	own lock guard and ``retry_failed_invoices`` already treat it that way.
	"""
	frappe.has_permission("eTIMS Invoice Queue", "write", throw=True)
	entry = frappe.get_doc("eTIMS Invoice Queue", queue_entry_name)
	if entry.status not in ("Failed", "Queued"):
		frappe.throw(_("Only failed or queued entries can be retried"))

	frappe.enqueue(
		"kenya_etims_compliance.custom_methods.queue_processor.process_queue_entry",
		queue="long",
		timeout=600,
		queue_entry_name=entry.name,
	)
	return {"status": "enqueued"}


@frappe.whitelist()
def bulk_retry_failed():
	"""Retry all failed entries that haven't exceeded max retries.

	HIGH (Jobs/scheduler): bound the batch (was unbounded — `get_all` defaults
	to unlimited and could enqueue thousands in a single HTTP request) and
	schedule the dispatch as a background job so the user request returns
	immediately instead of holding a transaction open across every enqueue.
	"""
	frappe.has_permission("eTIMS Invoice Queue", "write", throw=True)
	frappe.enqueue(
		"kenya_etims_compliance.custom_methods.queue_processor._bulk_retry_failed_job",
		queue="long",
		timeout=600,
	)
	return {"scheduled": True}


def _bulk_retry_failed_job():
	"""Background worker half of `bulk_retry_failed`.

	Processes at most 200 entries per tick — a runaway retry storm should not
	hammer KRA all at once. The next manual click resumes from where this left
	off (queue entries have stable ``name`` autoincrements).
	"""
	failed = frappe.get_all(
		"eTIMS Invoice Queue",
		filters={"status": "Failed"},
		fields=["name", "retry_count", "max_retries"],
		limit=200,
	)
	count = 0
	for entry in failed:
		if (entry.retry_count or 0) < (entry.max_retries or 3):
			frappe.enqueue(
				"kenya_etims_compliance.custom_methods.queue_processor.process_queue_entry",
				queue="long",
				timeout=600,
				queue_entry_name=entry.name,
			)
			count += 1
	return {"enqueued": count}


def _calculate_next_retry(retry_count):
	"""Exponential backoff: 1m, 2m, 4m, 8m, 16m, 30m (cap).

	HIGH (Jobs/scheduler): with retry_count=0 the old `2 ** (retry_count - 1)`
	produced 2**-1 = 0.5 — pinned at the floor — combined with the CRITICAL 5
	pre-flight path that pinned every retry at 30s forever. Clamp the minimum
	at 1 minute and cap at 30 minutes.
	"""
	delay_minutes = min(max(2 ** (retry_count - 1), 1), 30)
	return add_to_date(now_datetime(), minutes=delay_minutes)



def _handle_exhausted(queue_entry):
	"""Mark an exhausted queue entry and notify the eTIMS administrators.

	CRITICAL 6: the old path left exhausted entries on Failed with no alert —
	a 10-minute outage would silently abandon every invoice queued in that
	window. The DocType status options are
	``Queued / Processing / Sent / Failed / Cancelled``; per the project
	contract we use ``Failed`` as the terminal status (no dedicated
	``Exhausted`` option exists in the JSON) and rely on the explicit
	"Exhausted after N attempts" prefix on ``last_error`` plus this alert to
	flag the entry for operator attention. Re-running this helper is a no-op:
	the entry is already Failed and the alert is re-fireable, so a manual
	retry + re-exhaustion sends a fresh alert.
	"""
	try:
		send_queue_failure_alert(queue_entry.name)
	except Exception:
		frappe.log_error(
			title=f"eTIMS exhausted alert FAILED: {queue_entry.reference_name}"[:140],
			message=traceback.format_exc(),
		)


# HIGH (Jobs/scheduler): bounded retention for terminal entries. Without this
# the queue grows one row per invoice forever and is polled four times per
# scheduler tick on unindexed columns. Sent + Failed entries older than this
# are deleted (their KRA fiscal receipt is already in the eTIMS Notice /
# register tables; the queue row is just a transient audit pointer).
# Cancelled entries are kept for 30 days to give operators time to investigate
# a cancellation that fired after the queue was already populated.
TERMINAL_RETENTION_DAYS = 90
CANCELLED_RETENTION_DAYS = 30
FAILED_RETENTION_DAYS = 180


def cleanup_terminal_queue_entries():
	"""Daily scheduler: prune terminal eTIMS Invoice Queue entries.

	HIGH (Jobs/scheduler): without this the table grows one row per invoice
	forever and is polled four times per scheduler tick on unindexed columns.
	Retention windows:
	  - Sent:   90 days (KRA fiscal receipt lives in the register tables; the
	            queue row is just a transient audit pointer).
	  - Cancelled: 30 days (give operators time to investigate a cancellation
	               that fired after the queue was already populated).
	  - Failed: 180 days (long — Failed entries are the ones that triggered
	            an operator alert; we keep the trail through audit cycles).
	"""
	now = now_datetime()
	sent_cutoff = add_to_date(now, days=-TERMINAL_RETENTION_DAYS)
	cancelled_cutoff = add_to_date(now, days=-CANCELLED_RETENTION_DAYS)
	failed_cutoff = add_to_date(now, days=-FAILED_RETENTION_DAYS)

	sent_deleted = frappe.db.delete(
		"eTIMS Invoice Queue",
		{"status": "Sent", "sent_at": ["<", sent_cutoff]},
	)
	cancelled_deleted = frappe.db.delete(
		"eTIMS Invoice Queue",
		{"status": "Cancelled", "modified": ["<", cancelled_cutoff]},
	)
	failed_deleted = frappe.db.delete(
		"eTIMS Invoice Queue",
		{"status": "Failed", "modified": ["<", failed_cutoff]},
	)

	if sent_deleted or cancelled_deleted or failed_deleted:
		frappe.db.commit()
		frappe.logger().info(
			"eTIMS queue retention: deleted Sent=%s Cancelled=%s Failed=%s",
			sent_deleted,
			cancelled_deleted,
			failed_deleted,
		)
	return {
		"sent_deleted": sent_deleted,
		"cancelled_deleted": cancelled_deleted,
		"failed_deleted": failed_deleted,
	}


def _update_source_status(queue_entry, status, error_msg=None, commit=True):
	"""Update the source document's eTIMS queue status fields.

	Only the primary fiscal submission for ``reference_doctype`` may drive
	this shared field — see PRIMARY_ENDPOINTS. An auxiliary entry's own
	eTIMS Invoice Queue row still gets updated by the caller; it just never
	touches the document everyone else reads "is this invoice fiscalised"
	from.

	``commit=False`` leaves the write in the caller's transaction so it can be
	made atomic with related work.
	"""
	if _is_primary_submission(queue_entry.reference_doctype, queue_entry.api_endpoint):
		update_dict = {"custom_etims_queue_status": status}
		if error_msg:
			update_dict["custom_etims_last_error"] = error_msg[:2000]
			update_dict["custom_etims_retry_count"] = queue_entry.retry_count or 0
		frappe.db.set_value(
			queue_entry.reference_doctype,
			queue_entry.reference_name,
			update_dict,
			update_modified=False,
		)
	if commit:
		frappe.db.commit()


def _handle_success(queue_entry, result):
	"""Update the source document with KRA response data after successful API call.

	KRA has already accepted the submission, so "Sent" must survive whatever
	happens below — re-transmitting would create a duplicate fiscal receipt.

	The status write is deliberately left uncommitted so it lands in the SAME
	transaction as the signature/QR its sub-handler writes. Committing "Sent"
	first opened a window in which a poller could read a Sent row whose invoice
	still had no signature. If the supplementary work fails we roll its partial
	writes back, persist "Sent" alone, and leave the rest to
	``repair_sent_without_signature``.

	An auxiliary endpoint (e.g. Sales Invoice's post-signing stock-master
	sync) has nothing to hand off here: its response shape matches no
	sub-handler's, and the shared source-document fields belong solely to
	the primary submission. Its own eTIMS Invoice Queue row — already "Sent"
	by the caller — is the complete record.
	"""
	doctype = queue_entry.reference_doctype
	docname = queue_entry.reference_name

	if not _is_primary_submission(doctype, queue_entry.api_endpoint):
		frappe.db.commit()
		return

	data = result.get("Success") or {}
	_update_source_status(queue_entry, "Sent", commit=False)

	try:
		if doctype == "Sales Invoice":
			_handle_sales_invoice_success(docname, data, queue_entry)
		elif doctype == "Purchase Invoice":
			_handle_purchase_invoice_success(docname, data, queue_entry)
		elif doctype == "Stock Entry":
			_handle_stock_entry_success(docname, data, queue_entry)
		else:
			# No sub-handler for this doctype — nothing else will commit.
			frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		_update_source_status(queue_entry, "Sent")
		frappe.log_error(
			title=f"eTIMS post-success processing failed: {docname}"[:140],
			message=traceback.format_exc(),
		)


def _handle_sales_invoice_success(docname, data, queue_entry):
	"""Update Sales Invoice with SCU response data, QR code, and sales receipt."""
	from kenya_etims_compliance.custom_methods.sales_invoice import (
		create_attachment,
		create_qr_code,
		create_sales_receipt,
		stockIOSaveReq,
	)

	doc = frappe.get_doc("Sales Invoice", docname)

	control_unit_date_time = eTIMS.strp_datetime_object(data.get("sdcDateTime"))
	control_unit_date = eTIMS.strp_date_object(data.get("sdcDateTime")[0:8])
	control_unit_time = eTIMS.strp_time_object(data.get("sdcDateTime")[8:14])

	doc.custom_current_receipt_number = data.get("curRcptNo")
	doc.custom_total_receipt_number = data.get("totRcptNo")
	doc.custom_internal_data = data.get("intrlData")
	doc.custom_receipt_signature = data.get("rcptSign")
	doc.custom_control_unit_date_time = control_unit_date_time
	doc.custom_control_unit_date = control_unit_date
	doc.custom_control_unit_time = control_unit_time

	client = KRAClient(branch_id=queue_entry.branch_id or None)
	file_name, qr_url = create_qr_code(
		client.headers.get("tin"),
		client.headers.get("bhfId"),
		data.get("rcptSign"),
	)
	attachment_url = create_attachment(file_name, doc.name)

	doc.custom_receipt_qr_code = attachment_url
	doc.custom_receipt_qr_url = qr_url
	doc.custom_update_sales_to_etims = 1

	doc.flags.ignore_validate_update_after_submit = True
	doc.save(ignore_permissions=True)
	frappe.db.commit()

	# Notify any waiting POS terminal that this invoice is now signed.
	# Site-wide broadcast (no room/user args) — frontend filters by `invoice`.
	frappe.publish_realtime(
		"etims_invoice_signed",
		{
			"invoice": doc.name,
			"status": "Sent",
			"qr_url": doc.custom_receipt_qr_url,
		},
		after_commit=True,
	)

	create_sales_receipt(data, doc.name)

	# Trigger stock IO (synchronous, local branch operation)
	date_str = eTIMS.strf_date_object(doc.posting_date)
	try:
		stockIOSaveReq(doc, date_str)
	except Exception:
		frappe.log_error(
			title=f"eTIMS Stock IO Error (post-queue): {doc.name}",
			message=traceback.format_exc(),
		)


def _handle_purchase_invoice_success(docname, data, queue_entry):
	"""Update Purchase Invoice after successful KRA submission."""
	from kenya_etims_compliance.custom_methods.purchase_invoice import stockIOSaveReq
	from kenya_etims_compliance.utils.etims_utils import eTIMS

	doc = frappe.get_doc("Purchase Invoice", docname)
	doc.custom_item_updated_in_tims = 1
	doc.flags.ignore_validate_update_after_submit = True
	doc.save(ignore_permissions=True)
	frappe.db.commit()

	date_str = eTIMS.strf_date_object(doc.posting_date)
	try:
		stockIOSaveReq(doc, date_str)
	except Exception:
		frappe.log_error(
			title=f"eTIMS Stock IO Error (post-queue): {doc.name}",
			message=traceback.format_exc(),
		)


def _handle_stock_entry_success(docname, data, queue_entry):
	"""Update Stock Entry after successful KRA submission."""
	frappe.db.set_value(
		"Stock Entry",
		docname,
		{"custom_updated_in_etims": 1},
		update_modified=False,
	)
	frappe.db.commit()


# A Sales Invoice is only fully fiscalised once the SCU signature landed on the
# document. `_handle_success` deliberately swallows a post-success failure so a
# QR/attachment error cannot bounce an already-accepted entry back to Failed and
# re-POST it (that would mint a DUPLICATE fiscal receipt at KRA). The cost is a
# durable split-brain: the queue row says Sent, the invoice has no signature, no
# QR and no receipt, and nothing ever retries it. This window also opens on a
# hard worker kill between the Sent commit and `_handle_success`.
REPAIR_LOOKBACK_DAYS = 7


def repair_sent_without_signature():
	"""Hourly scheduler: replay post-success work for Sent-but-unsigned entries.

	Replays from the queue row's stored `response_data`, so KRA is never
	contacted and no second fiscal receipt can be created. Idempotent: an entry
	whose invoice already carries the signature is skipped, and each replay is
	the same code path the worker would have run.
	"""
	cutoff = add_to_date(now_datetime(), days=-REPAIR_LOOKBACK_DAYS)
	candidates = frappe.get_all(
		"eTIMS Invoice Queue",
		filters={
			"status": "Sent",
			"reference_doctype": "Sales Invoice",
			"sent_at": [">", cutoff],
		},
		fields=["name", "reference_name", "response_data"],
		limit=200,
	)

	repaired = 0
	for entry in candidates:
		if not entry.response_data:
			continue
		if frappe.db.get_value(
			"Sales Invoice", entry.reference_name, "custom_receipt_signature"
		):
			continue

		try:
			data = json.loads(entry.response_data)
		except (ValueError, TypeError):
			continue
		if not data.get("sdcDateTime"):
			# Not a signing response (e.g. a stock-master ack) — nothing to replay.
			continue

		queue_entry = frappe.get_doc("eTIMS Invoice Queue", entry.name)
		try:
			_handle_sales_invoice_success(entry.reference_name, data, queue_entry)
			frappe.db.commit()
			repaired += 1
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title=f"eTIMS repair replay failed: {entry.reference_name}"[:140],
				message=traceback.format_exc(),
			)

	if repaired:
		frappe.logger().info(f"eTIMS: repaired {repaired} Sent-but-unsigned invoice(s)")
	return repaired
