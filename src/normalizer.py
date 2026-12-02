"""Data quality and lead normalization for GTM ingestion."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple


FREE_EMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "hotmail.com",
    "outlook.com",
    "icloud.com",
    "aol.com",
    "proton.me",
    "protonmail.com",
}

COMMON_TLD_TYPOS = {
    ".con": ".com",
    ".cmo": ".com",
    ".ocm": ".com",
    ".cm": ".com",
    ".ogr": ".org",
    ".nte": ".net",
    ".oi": ".io",
}

COMMON_DOMAIN_TYPOS = {
    "gmial.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gamil.com": "gmail.com",
    "outlok.com": "outlook.com",
    "yaho.com": "yahoo.com",
}

US_WEST_STATES = {
    "CA", "WA", "OR", "NV", "AZ", "UT", "CO", "ID", "MT", "WY", "NM", "AK", "HI",
    "SAN FRANCISCO", "SAN JOSE", "SEATTLE", "LOS ANGELES", "AUSTIN", "DENVER",
}

US_EAST_STATES = {
    "NY", "MA", "NJ", "PA", "CT", "IL", "GA", "FL", "NC", "VA", "MD", "DC", "OH", "MI", "TX",
    "NEW YORK", "BOSTON", "CHICAGO", "ATLANTA", "MIAMI", "WASHINGTON",
}

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def normalize_capture(raw_capture: Dict[str, Any]) -> Dict[str, Any]:
    """Transform a Roboflow workflow capture into standardized GTM fields."""
    rf_out = raw_capture.get("roboflow_output", {})
    lead = rf_out.get("structured_lead") or {}
    predictions = rf_out.get("ocr_predictions") or []

    full_name = _clean_str(lead.get("full_name"))
    first_name, last_name = split_full_name(full_name)
    title = _clean_str(lead.get("title"))
    company = normalize_company_name(_clean_str(lead.get("company")))
    email_raw = _clean_str(lead.get("email")).lower()
    phone_raw = _clean_str(lead.get("phone"))
    region_hint = _clean_str(lead.get("region_hint"))
    website = _clean_domain(_clean_str(lead.get("website")))
    is_non_lead = bool(lead.get("is_vendor_or_non_lead", False))

    email_domain = _extract_email_domain(email_raw)
    suspected_typo, suggested_email = detect_email_typo(email_raw)
    email_valid = bool(EMAIL_REGEX.match(email_raw)) and not suspected_typo
    effective_domain = _extract_email_domain(suggested_email) if suggested_email else email_domain
    is_free_email = effective_domain in FREE_EMAIL_DOMAINS if effective_domain else False

    company_domain = website or (email_domain if email_domain and not is_free_email and not suspected_typo else "")
    phone_e164, phone_valid = normalize_us_phone(phone_raw)
    seniority_tier = classify_seniority(title)
    territory = infer_territory(region_hint)

    confidences = [float(p.get("confidence", 0.0)) for p in predictions if "confidence" in p]
    avg_conf = round(sum(confidences) / len(confidences), 3) if confidences else 0.0
    min_conf = round(min(confidences), 3) if confidences else 0.0

    missing_required: List[str] = []
    if not last_name:
        missing_required.append("last_name")
    if not company:
        missing_required.append("company")
    if not email_raw:
        missing_required.append("email")

    capture_hash = compute_capture_hash(
        capture_id=raw_capture["capture_id"],
        campaign_name=raw_capture.get("campaign_name", ""),
        email=email_raw,
        full_name=full_name,
        company=company,
    )

    return {
        "capture_id": raw_capture["capture_id"],
        "capture_hash": capture_hash,
        "captured_at": raw_capture.get("captured_at", ""),
        "captured_by": raw_capture.get("captured_by", ""),
        "campaign_name": raw_capture.get("campaign_name", ""),
        "image_file": raw_capture.get("image_file", ""),
        "booth_notes": raw_capture.get("booth_notes", ""),
        "execution_mode": raw_capture.get("execution_mode", "demo"),
        "raw_ocr_text": rf_out.get("raw_ocr_text", ""),
        "ocr_predictions": predictions,
        "extraction_notes": _clean_str(lead.get("extraction_notes")),
        "is_vendor_or_non_lead": is_non_lead,
        "normalized": {
            "full_name": full_name,
            "first_name": first_name,
            "last_name": last_name,
            "title": title,
            "seniority_tier": seniority_tier,
            "company": company,
            "company_key": company_match_key(company),
            "email": email_raw,
            "email_domain": email_domain,
            "email_valid": email_valid,
            "is_free_email": is_free_email,
            "suspected_email_typo": suspected_typo,
            "suggested_email": suggested_email,
            "company_domain": company_domain,
            "phone_raw": phone_raw,
            "phone_e164": phone_e164,
            "phone_valid": phone_valid,
            "region_hint": region_hint,
            "territory": territory,
        },
        "quality_metrics": {
            "avg_ocr_confidence": avg_conf,
            "min_ocr_confidence": min_conf,
            "ocr_token_count": len(predictions),
            "missing_required_fields": missing_required,
        },
    }


def split_full_name(full_name: str) -> Tuple[str, str]:
    cleaned = " ".join(full_name.strip().split())
    if not cleaned:
        return "", ""
    parts = cleaned.split(" ")
    if len(parts) == 1:
        return "", _smart_title_token(parts[0])
    first = _smart_title_token(parts[0])
    last = " ".join(_smart_title_token(tok) for tok in parts[1:])
    return first, last


def _smart_title_token(token: str) -> str:
    if "'" in token:
        return "'".join(part.capitalize() for part in token.split("'"))
    if "-" in token:
        return "-".join(part.capitalize() for part in token.split("-"))
    return token.capitalize() if token.isupper() or token.islower() else token


def normalize_company_name(company: str) -> str:
    cleaned = " ".join(company.strip().split())
    if not cleaned:
        return ""
    if cleaned.isupper():
        return " ".join(w if w in {"AI", "LLC", "INC.", "USA"} else w.capitalize() for w in cleaned.split(" "))
    return cleaned


def company_match_key(company: str) -> str:
    """Return a stripped lowercase key for fuzzy account-name assistance."""
    lowered = company.lower()
    lowered = re.sub(r"\b(inc|incorporated|llc|ltd|corp|corporation|group|co|mfg|manufacturing)\b\.?", " ", lowered)
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    return " ".join(lowered.split())


def detect_email_typo(email: str) -> Tuple[bool, str]:
    if not email or "@" not in email:
        return False, ""
    local, domain = email.split("@", 1)
    if domain in COMMON_DOMAIN_TYPOS:
        return True, f"{local}@{COMMON_DOMAIN_TYPOS[domain]}"
    for bad_tld, fixed_tld in COMMON_TLD_TYPOS.items():
        if domain.endswith(bad_tld):
            return True, f"{local}@{domain[:-len(bad_tld)]}{fixed_tld}"
    return False, ""


def normalize_us_phone(phone_raw: str) -> Tuple[str, bool]:
    if not phone_raw:
        return "", True
    digits = re.sub(r"\D", "", phone_raw)
    if len(digits) == 10:
        return f"+1{digits}", True
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}", True
    return "", False


def classify_seniority(title: str) -> str:
    low = title.lower()
    if any(k in low for k in ("chief ", "ceo", "cto", "cio", "coo", "cfo", "vp", "vice president", "svp", "evp", "head of")):
        return "Executive"
    if "director" in low:
        return "Director"
    if any(k in low for k in ("manager", "lead", "principal")):
        return "Manager"
    return "IC"


def infer_territory(region_hint: str) -> str:
    if not region_hint:
        return "Global"
    upper = region_hint.upper()
    tokens = [tok.strip() for tok in re.split(r"[,|/]+", upper) if tok.strip()]
    for tok in tokens:
        if tok in US_WEST_STATES:
            return "US-West"
        if tok in US_EAST_STATES:
            return "US-East"
    return "Global"


def compute_capture_hash(
    capture_id: str,
    campaign_name: str,
    email: str,
    full_name: str,
    company: str,
) -> str:
    canonical = json.dumps(
        {
            "capture_id": capture_id,
            "campaign_name": campaign_name.strip().lower(),
            "email": email.strip().lower(),
            "full_name": full_name.strip().lower(),
            "company": company.strip().lower(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _extract_email_domain(email: str) -> str:
    if "@" not in email:
        return ""
    return email.split("@", 1)[1].strip().lower()


def _clean_domain(value: str) -> str:
    if not value:
        return ""
    cleaned = value.lower().strip()
    cleaned = re.sub(r"^https?://", "", cleaned)
    cleaned = re.sub(r"^www\.", "", cleaned)
    return cleaned.split("/", 1)[0]


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()
