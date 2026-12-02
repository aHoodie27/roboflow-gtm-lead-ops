"""AI governance and human-in-the-loop approval policy for GTM writes.

Default posture: dry-run staging only. Low-confidence OCR, free emails,
suspected typos, and edits to active open leads require explicit RevOps review
before Salesforce write execution.
"""

from __future__ import annotations

from typing import Any, Dict, List


MIN_OCR_TOKEN_CONFIDENCE = 0.70
MIN_AVG_OCR_CONFIDENCE = 0.80


def evaluate_governance(
    normalized_capture: Dict[str, Any],
    routing_plan: Dict[str, Any],
) -> Dict[str, Any]:
    """Evaluate a normalized capture and CRM routing plan against GTM policy."""
    norm = normalized_capture["normalized"]
    metrics = normalized_capture["quality_metrics"]

    checks: List[Dict[str, str]] = []
    reason_codes: List[str] = []
    suggested_fixes: Dict[str, str] = {}

    is_non_lead = bool(normalized_capture.get("is_vendor_or_non_lead"))
    if is_non_lead:
        checks.append(
            {
                "code": "NON_LEAD_CAPTURE",
                "status": "FAIL",
                "detail": "Vision classifier marked image as a vendor flyer or non-person handout.",
            }
        )
        reason_codes.append("NON_LEAD_CAPTURE")
    else:
        checks.append(
            {
                "code": "LEAD_CLASSIFICATION",
                "status": "PASS",
                "detail": "Confirmed conference attendee badge or business card.",
            }
        )

    missing = metrics.get("missing_required_fields", [])
    if "last_name" in missing and "email" in missing:
        checks.append(
            {
                "code": "INSUFFICIENT_CONTACT_DATA",
                "status": "FAIL",
                "detail": "Missing both contact name and email; cannot construct a valid Salesforce record.",
            }
        )
        reason_codes.append("INSUFFICIENT_CONTACT_DATA")
    elif missing:
        checks.append(
            {
                "code": "MISSING_REQUIRED_FIELDS",
                "status": "WARN",
                "detail": f"Missing required Salesforce field(s): {', '.join(missing)}.",
            }
        )
        reason_codes.append("MISSING_REQUIRED_FIELDS")
    else:
        checks.append(
            {
                "code": "REQUIRED_FIELDS",
                "status": "PASS",
                "detail": "Name, company, and email are all present.",
            }
        )

    min_conf = metrics.get("min_ocr_confidence", 0.0)
    avg_conf = metrics.get("avg_ocr_confidence", 0.0)
    if not is_non_lead and (min_conf < MIN_OCR_TOKEN_CONFIDENCE or avg_conf < MIN_AVG_OCR_CONFIDENCE):
        checks.append(
            {
                "code": "LOW_OCR_CONFIDENCE",
                "status": "WARN",
                "detail": f"OCR confidence below threshold (min {min_conf:.2f} < {MIN_OCR_TOKEN_CONFIDENCE:.2f}, avg {avg_conf:.2f}).",
            }
        )
        reason_codes.append("LOW_OCR_CONFIDENCE")
    elif not is_non_lead:
        checks.append(
            {
                "code": "OCR_CONFIDENCE",
                "status": "PASS",
                "detail": f"OCR confidence passed (min {min_conf:.2f}, avg {avg_conf:.2f}).",
            }
        )

    if norm.get("suspected_email_typo"):
        suggested = norm.get("suggested_email", "")
        checks.append(
            {
                "code": "DOMAIN_TYPO_SUSPECTED",
                "status": "WARN",
                "detail": f"Suspected email OCR typo '{norm['email']}'. Suggested fix: '{suggested}'.",
            }
        )
        reason_codes.append("DOMAIN_TYPO_SUSPECTED")
        if suggested:
            suggested_fixes["email"] = suggested

    if norm.get("is_free_email"):
        checks.append(
            {
                "code": "PERSONAL_EMAIL_DOMAIN",
                "status": "WARN",
                "detail": "Personal email domain detected; verify corporate domain before account assignment.",
            }
        )
        reason_codes.append("PERSONAL_EMAIL_DOMAIN")

    if norm.get("phone_raw") and not norm.get("phone_valid"):
        checks.append(
            {
                "code": "PHONE_FORMAT_INCOMPLETE",
                "status": "WARN",
                "detail": f"Phone '{norm['phone_raw']}' could not be normalized to E.164 (possible clipped digit).",
            }
        )
        reason_codes.append("PHONE_FORMAT_INCOMPLETE")

    if routing_plan.get("action") == "MERGE_OR_ENRICH_LEAD" and routing_plan.get("field_diffs"):
        changed_fields = ", ".join(sorted(routing_plan["field_diffs"].keys()))
        checks.append(
            {
                "code": "OPEN_LEAD_ENRICHMENT_CONFLICT",
                "status": "WARN",
                "detail": (
                    f"Matches active open Lead {routing_plan.get('matched_record_id')}. "
                    f"Human confirmation required before updating: {changed_fields}."
                ),
            }
        )
        reason_codes.append("OPEN_LEAD_ENRICHMENT_CONFLICT")

    if routing_plan.get("fuzzy_account_hint"):
        hint = routing_plan["fuzzy_account_hint"]
        checks.append(
            {
                "code": "FUZZY_ACCOUNT_MATCH_HINT",
                "status": "WARN",
                "detail": (
                    f"Company name closely matches existing Account '{hint['account_name']}' "
                    f"({hint['domain']}, owner {hint['owner_name']}). Confirm before routing."
                ),
            }
        )
        suggested_fixes["account_id"] = hint["account_id"]

    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)

    if has_fail:
        status = "REJECTED"
        auto_eligible = False
        summary = "Blocked from CRM ingestion by governance policy; retained in audit log only."
    elif has_warn:
        status = "NEEDS_HUMAN_REVIEW"
        auto_eligible = False
        summary = "Staged for RevOps approval before Salesforce write."
    else:
        status = "APPROVED_DRY_RUN"
        auto_eligible = True
        reason_codes.append("POLICY_PASSED")
        summary = "Passed all quality and dedup checks; ready for idempotent dry-run commit."

    return {
        "status": status,
        "auto_eligible": auto_eligible,
        "reason_codes": reason_codes,
        "summary": summary,
        "suggested_fixes": suggested_fixes,
        "checks": checks,
    }
