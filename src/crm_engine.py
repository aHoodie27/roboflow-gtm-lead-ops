"""Salesforce-style SQLite CRM data model, deduplication, routing, and idempotent upsert engine."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.governance import evaluate_governance
from src.normalizer import company_match_key, detect_email_typo, normalize_us_phone


class CrmEngine:
    """Manages local Salesforce-modeled CRM tables, routing, review state, and exports."""

    def __init__(self, db_path: Path, seed_path: Path) -> None:
        self.db_path = db_path
        self.seed_path = seed_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.seed_data = json.loads(seed_path.read_text(encoding="utf-8"))
        self.sla_by_segment: Dict[str, int] = self.seed_data["org_metadata"]["sla_minutes_by_segment"]
        self.default_campaign_id: str = self.seed_data["org_metadata"]["default_campaign_id"]
        self._init_schema()
        self._seed_if_empty()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reps (
                    rep_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    territory TEXT NOT NULL,
                    role TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS campaigns (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    start_date TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    domain TEXT NOT NULL UNIQUE,
                    company_key TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    territory TEXT NOT NULL,
                    account_type TEXT NOT NULL,
                    annual_revenue INTEGER NOT NULL,
                    owner_id TEXT NOT NULL,
                    owner_name TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS contacts (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    first_name TEXT NOT NULL,
                    last_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    phone TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES accounts(id)
                );

                CREATE TABLE IF NOT EXISTS leads (
                    id TEXT PRIMARY KEY,
                    first_name TEXT NOT NULL,
                    last_name TEXT NOT NULL,
                    company TEXT NOT NULL,
                    company_domain TEXT NOT NULL,
                    title TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    phone TEXT NOT NULL,
                    status TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    owner_name TEXT NOT NULL,
                    source TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS campaign_members (
                    id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    contact_id TEXT,
                    lead_id TEXT,
                    status TEXT NOT NULL,
                    capture_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS round_robin_state (
                    bucket_key TEXT PRIMARY KEY,
                    next_index INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS ingestion_audit (
                    capture_id TEXT PRIMARY KEY,
                    capture_hash TEXT NOT NULL UNIQUE,
                    captured_at TEXT NOT NULL,
                    captured_by TEXT NOT NULL,
                    campaign_id TEXT NOT NULL,
                    campaign_name TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    image_file TEXT NOT NULL,
                    booth_notes TEXT NOT NULL,
                    raw_payload_json TEXT NOT NULL,
                    normalized_json TEXT NOT NULL,
                    routing_plan_json TEXT NOT NULL,
                    governance_json TEXT NOT NULL,
                    review_status TEXT NOT NULL,
                    commit_status TEXT NOT NULL DEFAULT 'DRY_RUN_ONLY',
                    committed_record_type TEXT,
                    committed_record_id TEXT,
                    committed_campaign_member_id TEXT,
                    reviewer_actor TEXT,
                    reviewer_notes TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _seed_if_empty(self) -> None:
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            if count > 0:
                return

            for rep in self.seed_data["reps"]:
                conn.execute(
                    "INSERT OR IGNORE INTO reps (rep_id, name, email, segment, territory, role, active) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (rep["rep_id"], rep["name"], rep["email"], rep["segment"], rep["territory"], rep["role"], 1 if rep["active"] else 0),
                )
            for camp in self.seed_data["campaigns"]:
                conn.execute(
                    "INSERT OR IGNORE INTO campaigns (id, name, type, status, start_date) VALUES (?, ?, ?, ?, ?)",
                    (camp["id"], camp["name"], camp["type"], camp["status"], camp["start_date"]),
                )
            for acct in self.seed_data["accounts"]:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO accounts
                    (id, name, domain, company_key, segment, territory, account_type, annual_revenue, owner_id, owner_name)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        acct["id"],
                        acct["name"],
                        acct["domain"].lower(),
                        company_match_key(acct["name"]),
                        acct["segment"],
                        acct["territory"],
                        acct["account_type"],
                        acct["annual_revenue"],
                        acct["owner_id"],
                        acct["owner_name"],
                    ),
                )
            for contact in self.seed_data["contacts"]:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO contacts
                    (id, account_id, first_name, last_name, title, email, phone, owner_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        contact["id"],
                        contact["account_id"],
                        contact["first_name"],
                        contact["last_name"],
                        contact["title"],
                        contact["email"].lower(),
                        contact["phone"],
                        contact["owner_id"],
                    ),
                )
            for lead in self.seed_data["leads"]:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO leads
                    (id, first_name, last_name, company, company_domain, title, email, phone, status, owner_id, owner_name, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lead["id"],
                        lead["first_name"],
                        lead["last_name"],
                        lead["company"],
                        lead["company_domain"].lower(),
                        lead["title"],
                        lead["email"].lower(),
                        lead["phone"],
                        lead["status"],
                        lead["owner_id"],
                        lead["owner_name"],
                        lead["source"],
                    ),
                )

    def reset_for_fresh_run(self) -> None:
        """Reset CRM tables and re-seed from fixture for clean deterministic demo runs."""
        with self._connect() as conn:
            conn.executescript(
                """
                DELETE FROM ingestion_audit;
                DELETE FROM campaign_members;
                DELETE FROM round_robin_state;
                DELETE FROM contacts;
                DELETE FROM leads;
                DELETE FROM accounts;
                DELETE FROM campaigns;
                DELETE FROM reps;
                """
            )
        self._seed_if_empty()

    def stage_capture(self, normalized_capture: Dict[str, Any]) -> Dict[str, Any]:
        """Run deduplication, territory routing, and governance evaluation, then persist in dry-run staging."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM ingestion_audit WHERE capture_hash = ?",
                (normalized_capture["capture_hash"],),
            ).fetchone()
            if existing is not None:
                return self._row_to_record(existing)

            routing_plan = self._plan_crm_action(conn, normalized_capture)
            governance = evaluate_governance(normalized_capture, routing_plan)
            campaign_id = self._resolve_campaign_id(conn, normalized_capture.get("campaign_name", ""))
            now = _utc_now_iso()

            conn.execute(
                """
                INSERT INTO ingestion_audit (
                    capture_id, capture_hash, captured_at, captured_by,
                    campaign_id, campaign_name, execution_mode, image_file, booth_notes,
                    raw_payload_json, normalized_json, routing_plan_json, governance_json,
                    review_status, commit_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DRY_RUN_ONLY', ?)
                """,
                (
                    normalized_capture["capture_id"],
                    normalized_capture["capture_hash"],
                    normalized_capture["captured_at"],
                    normalized_capture["captured_by"],
                    campaign_id,
                    normalized_capture["campaign_name"],
                    normalized_capture["execution_mode"],
                    normalized_capture["image_file"],
                    normalized_capture["booth_notes"],
                    json.dumps(
                        {
                            "raw_ocr_text": normalized_capture["raw_ocr_text"],
                            "ocr_predictions": normalized_capture["ocr_predictions"],
                            "extraction_notes": normalized_capture["extraction_notes"],
                            "is_vendor_or_non_lead": normalized_capture["is_vendor_or_non_lead"],
                            "quality_metrics": normalized_capture["quality_metrics"],
                        }
                    ),
                    json.dumps(normalized_capture["normalized"]),
                    json.dumps(routing_plan),
                    json.dumps(governance),
                    governance["status"],
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM ingestion_audit WHERE capture_id = ?",
                (normalized_capture["capture_id"],),
            ).fetchone()
            return self._row_to_record(row)

    def _plan_crm_action(self, conn: sqlite3.Connection, capture: Dict[str, Any]) -> Dict[str, Any]:
        norm = capture["normalized"]
        email = norm["email"]
        company_domain = norm["company_domain"]

        if capture.get("is_vendor_or_non_lead") or (not norm["last_name"] and not email):
            return {
                "action": "NO_OP_REJECTED",
                "target_object": "None",
                "dedup_path": "NON_LEAD_OR_EMPTY",
                "matched_record_type": None,
                "matched_record_id": None,
                "matched_account_id": None,
                "matched_account_name": None,
                "owner_id": None,
                "owner_name": "Unassigned (Blocked)",
                "segment": "N/A",
                "territory": "N/A",
                "sla_minutes": None,
                "routing_reason": "Blocked by intake filter; no CRM write planned.",
                "field_diffs": {},
                "fuzzy_account_hint": None,
            }

        # Path 1: Exact Contact email match -> attach CampaignMember only
        if email:
            contact = conn.execute(
                """
                SELECT c.*, a.name AS account_name, a.segment, a.territory, a.owner_name AS account_owner_name
                FROM contacts c
                JOIN accounts a ON a.id = c.account_id
                WHERE LOWER(c.email) = ?
                """,
                (email.lower(),),
            ).fetchone()
            if contact:
                return {
                    "action": "ATTACH_CAMPAIGN_MEMBER",
                    "target_object": "CampaignMember",
                    "dedup_path": "EXACT_CONTACT_EMAIL",
                    "matched_record_type": "Contact",
                    "matched_record_id": contact["id"],
                    "matched_account_id": contact["account_id"],
                    "matched_account_name": contact["account_name"],
                    "owner_id": contact["owner_id"],
                    "owner_name": contact["account_owner_name"],
                    "segment": contact["segment"],
                    "territory": contact["territory"],
                    "sla_minutes": self.sla_by_segment.get(contact["segment"], 60),
                    "routing_reason": (
                        f"Matched existing Contact {contact['id']} at customer Account '{contact['account_name']}'. "
                        f"Prevented duplicate Lead; routing booth touchpoint to existing Account Owner {contact['account_owner_name']}."
                    ),
                    "field_diffs": {},
                    "fuzzy_account_hint": None,
                }

        # Path 2: Exact Open Lead email match -> non-destructive enrichment / merge check
        if email:
            lead = conn.execute(
                "SELECT * FROM leads WHERE LOWER(email) = ?",
                (email.lower(),),
            ).fetchone()
            if lead:
                diffs: Dict[str, Dict[str, str]] = {}
                if norm["title"] and norm["title"] != lead["title"]:
                    diffs["title"] = {"existing": lead["title"], "captured": norm["title"]}
                if norm["phone_e164"] and norm["phone_e164"] != lead["phone"]:
                    diffs["phone"] = {"existing": lead["phone"] or "(blank)", "captured": norm["phone_e164"]}

                return {
                    "action": "MERGE_OR_ENRICH_LEAD",
                    "target_object": "Lead",
                    "dedup_path": "EXACT_LEAD_EMAIL",
                    "matched_record_type": "Lead",
                    "matched_record_id": lead["id"],
                    "matched_account_id": None,
                    "matched_account_name": lead["company"],
                    "owner_id": lead["owner_id"],
                    "owner_name": lead["owner_name"],
                    "segment": "Mid-Market",
                    "territory": norm["territory"],
                    "sla_minutes": self.sla_by_segment.get("Mid-Market", 60),
                    "routing_reason": (
                        f"Matched active open Lead {lead['id']} ({lead['status']}) owned by {lead['owner_name']}. "
                        f"Preserved owner and staged field-level enrichment diff for RevOps approval."
                    ),
                    "field_diffs": diffs,
                    "fuzzy_account_hint": None,
                }

        # Path 3: Existing Account corporate domain match -> Create Contact under Account
        if company_domain and not norm["is_free_email"]:
            acct = conn.execute(
                "SELECT * FROM accounts WHERE LOWER(domain) = ?",
                (company_domain.lower(),),
            ).fetchone()
            if acct:
                return {
                    "action": "CREATE_CONTACT_UNDER_ACCOUNT",
                    "target_object": "Contact",
                    "dedup_path": "EXISTING_ACCOUNT_DOMAIN",
                    "matched_record_type": "Account",
                    "matched_record_id": acct["id"],
                    "matched_account_id": acct["id"],
                    "matched_account_name": acct["name"],
                    "owner_id": acct["owner_id"],
                    "owner_name": acct["owner_name"],
                    "segment": acct["segment"],
                    "territory": acct["territory"],
                    "sla_minutes": self.sla_by_segment.get(acct["segment"], 60),
                    "routing_reason": (
                        f"Email domain '{company_domain}' matched existing {acct['account_type']} Account '{acct['name']}' ({acct['id']}). "
                        f"Creating Contact directly under Account and routing to Account Owner {acct['owner_name']} instead of SDR queue."
                    ),
                    "field_diffs": {},
                    "fuzzy_account_hint": None,
                }

        # Path 4: Net-new Lead -> Segment + Territory + Round-Robin routing
        fuzzy_hint = self._find_fuzzy_account_hint(conn, norm["company_key"])
        segment = self._infer_segment(norm["seniority_tier"])
        territory = norm["territory"]
        rep = self._pick_round_robin_rep(conn, segment, territory)

        return {
            "action": "CREATE_LEAD",
            "target_object": "Lead",
            "dedup_path": "NET_NEW_PROSPECT",
            "matched_record_type": None,
            "matched_record_id": None,
            "matched_account_id": None,
            "matched_account_name": None,
            "owner_id": rep["rep_id"],
            "owner_name": rep["name"],
            "segment": segment,
            "territory": territory,
            "sla_minutes": self.sla_by_segment.get(segment, 60),
            "routing_reason": (
                f"Net-new prospect ({norm['seniority_tier']} title -> {segment}, territory {territory}). "
                f"Assigned to {rep['name']} ({rep['role']}) with {self.sla_by_segment.get(segment, 60)}-min speed-to-lead SLA."
            ),
            "field_diffs": {},
            "fuzzy_account_hint": fuzzy_hint,
        }

    def _find_fuzzy_account_hint(self, conn: sqlite3.Connection, company_key: str) -> Optional[Dict[str, Any]]:
        if not company_key or len(company_key) < 4:
            return None
        row = conn.execute(
            "SELECT * FROM accounts WHERE company_key = ?",
            (company_key,),
        ).fetchone()
        if not row:
            return None
        return {
            "account_id": row["id"],
            "account_name": row["name"],
            "domain": row["domain"],
            "owner_id": row["owner_id"],
            "owner_name": row["owner_name"],
        }

    def _infer_segment(self, seniority_tier: str) -> str:
        if seniority_tier in {"Executive", "Director"}:
            return "Enterprise"
        if seniority_tier == "Manager":
            return "Mid-Market"
        return "SMB"

    def _pick_round_robin_rep(self, conn: sqlite3.Connection, segment: str, territory: str) -> sqlite3.Row:
        reps = conn.execute(
            "SELECT * FROM reps WHERE active = 1 AND segment = ? AND territory = ? ORDER BY rep_id",
            (segment, territory),
        ).fetchall()
        if not reps:
            reps = conn.execute(
                "SELECT * FROM reps WHERE active = 1 AND segment = ? ORDER BY rep_id",
                (segment,),
            ).fetchall()
        if not reps:
            reps = conn.execute("SELECT * FROM reps WHERE active = 1 ORDER BY rep_id").fetchall()

        bucket_key = f"{segment}:{territory}"
        state = conn.execute(
            "SELECT next_index FROM round_robin_state WHERE bucket_key = ?",
            (bucket_key,),
        ).fetchone()
        idx = state["next_index"] if state else 0
        chosen = reps[idx % len(reps)]
        conn.execute(
            "INSERT INTO round_robin_state (bucket_key, next_index) VALUES (?, ?) "
            "ON CONFLICT(bucket_key) DO UPDATE SET next_index = excluded.next_index",
            (bucket_key, (idx + 1) % len(reps)),
        )
        return chosen

    def _resolve_campaign_id(self, conn: sqlite3.Connection, campaign_name: str) -> str:
        row = conn.execute("SELECT id FROM campaigns WHERE name = ?", (campaign_name,)).fetchone()
        if row:
            return row["id"]
        return self.default_campaign_id

    def apply_human_decision(
        self,
        capture_id: str,
        decision: str,
        actor: str = "RevOps Reviewer",
        notes: str = "",
        field_overrides: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Record an operator review decision (APPROVE or REJECT) and optional field corrections."""
        decision_upper = decision.upper().strip()
        if decision_upper not in {"APPROVE", "REJECT"}:
            raise ValueError("Decision must be 'APPROVE' or 'REJECT'.")

        with self._connect() as conn:
            row = conn.execute("SELECT * FROM ingestion_audit WHERE capture_id = ?", (capture_id,)).fetchone()
            if not row:
                raise KeyError(f"Capture '{capture_id}' not found.")

            norm = json.loads(row["normalized_json"])
            raw_payload = json.loads(row["raw_payload_json"])
            routing_plan = json.loads(row["routing_plan_json"])
            governance = json.loads(row["governance_json"])

            if field_overrides:
                for key in ("first_name", "last_name", "title", "company", "email", "phone_e164", "territory"):
                    if key in field_overrides and field_overrides[key] is not None:
                        val = field_overrides[key].strip()
                        if key == "email":
                            norm["email"] = val.lower()
                            norm["email_domain"] = val.lower().split("@", 1)[1] if "@" in val else ""
                            typo, suggested = detect_email_typo(norm["email"])
                            norm["suspected_email_typo"] = typo
                            norm["suggested_email"] = suggested
                            norm["email_valid"] = ("@" in norm["email"]) and not typo
                            norm["is_free_email"] = norm["email_domain"] in {
                                "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com"
                            }
                            if norm["email_domain"] and not norm["is_free_email"]:
                                norm["company_domain"] = norm["email_domain"]
                        elif key == "phone_e164":
                            e164, valid = normalize_us_phone(val)
                            norm["phone_raw"] = val
                            norm["phone_e164"] = e164 or val
                            norm["phone_valid"] = valid
                        elif key == "company":
                            norm["company"] = val
                            norm["company_key"] = company_match_key(val)
                        else:
                            norm[key] = val
                norm["full_name"] = f"{norm['first_name']} {norm['last_name']}".strip()

                synthetic_capture = {
                    "normalized": norm,
                    "is_vendor_or_non_lead": raw_payload.get("is_vendor_or_non_lead", False),
                    "quality_metrics": raw_payload.get("quality_metrics", {}),
                }
                routing_plan = self._plan_crm_action(conn, synthetic_capture)

            new_status = "APPROVED_HUMAN" if decision_upper == "APPROVE" else "REJECTED_HUMAN"
            governance["human_override"] = {
                "decision": decision_upper,
                "actor": actor,
                "notes": notes,
                "decided_at": _utc_now_iso(),
                "field_overrides": field_overrides or {},
            }

            conn.execute(
                """
                UPDATE ingestion_audit
                SET normalized_json = ?,
                    routing_plan_json = ?,
                    governance_json = ?,
                    review_status = ?,
                    reviewer_actor = ?,
                    reviewer_notes = ?,
                    updated_at = ?
                WHERE capture_id = ?
                """,
                (
                    json.dumps(norm),
                    json.dumps(routing_plan),
                    json.dumps(governance),
                    new_status,
                    actor,
                    notes,
                    _utc_now_iso(),
                    capture_id,
                ),
            )
            updated = conn.execute("SELECT * FROM ingestion_audit WHERE capture_id = ?", (capture_id,)).fetchone()
            return self._row_to_record(updated)

    def commit_capture(self, capture_id: str, actor: str = "CLI Pipeline") -> Dict[str, Any]:
        """Idempotently execute an approved capture against the local Salesforce SQLite tables."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM ingestion_audit WHERE capture_id = ?", (capture_id,)).fetchone()
            if not row:
                raise KeyError(f"Capture '{capture_id}' not found.")

            if row["commit_status"] == "COMMITTED":
                return {
                    "capture_id": capture_id,
                    "result": "ALREADY_COMMITTED",
                    "record_type": row["committed_record_type"],
                    "record_id": row["committed_record_id"],
                    "campaign_member_id": row["committed_campaign_member_id"],
                }

            if row["review_status"] not in {"APPROVED_DRY_RUN", "APPROVED_HUMAN"}:
                return {
                    "capture_id": capture_id,
                    "result": "SKIPPED_NOT_APPROVED",
                    "review_status": row["review_status"],
                }

            norm = json.loads(row["normalized_json"])
            plan = json.loads(row["routing_plan_json"])
            action = plan["action"]
            capture_hash = row["capture_hash"]
            campaign_id = row["campaign_id"]
            now = _utc_now_iso()

            record_type: Optional[str] = None
            record_id: Optional[str] = None
            cm_id: Optional[str] = None

            if action == "ATTACH_CAMPAIGN_MEMBER":
                record_type = "Contact"
                record_id = plan["matched_record_id"]
                cm_id = self._insert_campaign_member(conn, campaign_id, contact_id=record_id, lead_id=None, capture_hash=capture_hash)

            elif action == "MERGE_OR_ENRICH_LEAD":
                record_type = "Lead"
                record_id = plan["matched_record_id"]
                conn.execute(
                    """
                    UPDATE leads
                    SET title = CASE WHEN ? != '' THEN ? ELSE title END,
                        phone = CASE WHEN ? != '' THEN ? ELSE phone END
                    WHERE id = ?
                    """,
                    (norm["title"], norm["title"], norm["phone_e164"], norm["phone_e164"], record_id),
                )
                cm_id = self._insert_campaign_member(conn, campaign_id, contact_id=None, lead_id=record_id, capture_hash=capture_hash)

            elif action == "CREATE_CONTACT_UNDER_ACCOUNT":
                record_type = "Contact"
                record_id = _sf_id("003", capture_hash)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO contacts
                    (id, account_id, first_name, last_name, title, email, phone, owner_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_id,
                        plan["matched_account_id"],
                        norm["first_name"],
                        norm["last_name"],
                        norm["title"],
                        norm["email"],
                        norm["phone_e164"],
                        plan["owner_id"],
                    ),
                )
                cm_id = self._insert_campaign_member(conn, campaign_id, contact_id=record_id, lead_id=None, capture_hash=capture_hash)

            elif action == "CREATE_LEAD":
                record_type = "Lead"
                record_id = _sf_id("00Q", capture_hash)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO leads
                    (id, first_name, last_name, company, company_domain, title, email, phone, status, owner_id, owner_name, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Open - Not Contacted', ?, ?, ?)
                    """,
                    (
                        record_id,
                        norm["first_name"],
                        norm["last_name"],
                        norm["company"],
                        norm["company_domain"],
                        norm["title"],
                        norm["email"],
                        norm["phone_e164"],
                        plan["owner_id"],
                        plan["owner_name"],
                        f"Event Booth - {row['campaign_name']}",
                    ),
                )
                cm_id = self._insert_campaign_member(conn, campaign_id, contact_id=None, lead_id=record_id, capture_hash=capture_hash)
            else:
                return {"capture_id": capture_id, "result": "SKIPPED_NO_OP"}

            conn.execute(
                """
                UPDATE ingestion_audit
                SET commit_status = 'COMMITTED',
                    committed_record_type = ?,
                    committed_record_id = ?,
                    committed_campaign_member_id = ?,
                    reviewer_actor = COALESCE(reviewer_actor, ?),
                    updated_at = ?
                WHERE capture_id = ?
                """,
                (record_type, record_id, cm_id, actor, now, capture_id),
            )

            return {
                "capture_id": capture_id,
                "result": "COMMITTED",
                "action": action,
                "record_type": record_type,
                "record_id": record_id,
                "campaign_member_id": cm_id,
            }

    def commit_all_approved(self, actor: str = "CLI Pipeline") -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for rec in self.list_captures():
            if rec["review_status"] in {"APPROVED_DRY_RUN", "APPROVED_HUMAN"}:
                results.append(self.commit_capture(rec["capture_id"], actor=actor))
        return results

    def _insert_campaign_member(
        self,
        conn: sqlite3.Connection,
        campaign_id: str,
        contact_id: Optional[str],
        lead_id: Optional[str],
        capture_hash: str,
    ) -> str:
        existing = conn.execute(
            "SELECT id FROM campaign_members WHERE capture_hash = ?",
            (capture_hash,),
        ).fetchone()
        if existing:
            return existing["id"]
        cm_id = _sf_id("00v", f"{campaign_id}:{capture_hash}")
        conn.execute(
            """
            INSERT INTO campaign_members (id, campaign_id, contact_id, lead_id, status, capture_hash, created_at)
            VALUES (?, ?, ?, ?, 'Booth Scanned', ?, ?)
            """,
            (cm_id, campaign_id, contact_id, lead_id, capture_hash, _utc_now_iso()),
        )
        return cm_id

    def list_captures(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM ingestion_audit ORDER BY capture_id").fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_summary(self) -> Dict[str, Any]:
        records = self.list_captures()
        counts = {
            "total": len(records),
            "approved": 0,
            "needs_review": 0,
            "rejected": 0,
            "committed": 0,
            "duplicates_prevented": 0,
        }
        action_breakdown: Dict[str, int] = {}
        for r in records:
            st = r["review_status"]
            if st in {"APPROVED_DRY_RUN", "APPROVED_HUMAN"}:
                counts["approved"] += 1
            elif st == "NEEDS_HUMAN_REVIEW":
                counts["needs_review"] += 1
            else:
                counts["rejected"] += 1
            if r["commit_status"] == "COMMITTED":
                counts["committed"] += 1
            act = r["routing_plan"]["action"]
            action_breakdown[act] = action_breakdown.get(act, 0) + 1
            if act in {"ATTACH_CAMPAIGN_MEMBER", "MERGE_OR_ENRICH_LEAD", "CREATE_CONTACT_UNDER_ACCOUNT"}:
                counts["duplicates_prevented"] += 1

        with self._connect() as conn:
            crm_totals = {
                "accounts": conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
                "contacts": conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
                "leads": conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0],
                "campaign_members": conn.execute("SELECT COUNT(*) FROM campaign_members").fetchone()[0],
            }

        return {
            "org_name": self.seed_data["org_metadata"]["org_name"],
            "counts": counts,
            "action_breakdown": action_breakdown,
            "crm_totals": crm_totals,
        }

    def build_salesforce_upsert_plan(self) -> Dict[str, Any]:
        """Build an idempotent Salesforce-ready upsert payload for approved captures."""
        records = self.list_captures()
        operations: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []

        for r in records:
            norm = r["normalized"]
            plan = r["routing_plan"]
            if r["review_status"] not in {"APPROVED_DRY_RUN", "APPROVED_HUMAN"}:
                skipped.append(
                    {
                        "capture_id": r["capture_id"],
                        "review_status": r["review_status"],
                        "reason_codes": r["governance"]["reason_codes"],
                    }
                )
                continue

            operations.append(
                {
                    "capture_id": r["capture_id"],
                    "external_id_field": "Capture_Hash__c",
                    "external_id": r["capture_hash"],
                    "operation": plan["action"],
                    "sobject": plan["target_object"],
                    "matched_record_id": plan["matched_record_id"],
                    "matched_account_id": plan["matched_account_id"],
                    "owner_id": plan["owner_id"],
                    "owner_name": plan["owner_name"],
                    "sla_minutes": plan["sla_minutes"],
                    "campaign_id": r["campaign_id"],
                    "commit_status": r["commit_status"],
                    "fields": {
                        "FirstName": norm["first_name"],
                        "LastName": norm["last_name"],
                        "Title": norm["title"],
                        "Company": norm["company"],
                        "Email": norm["email"],
                        "Phone": norm["phone_e164"],
                        "LeadSource": f"Event Booth - {r['campaign_name']}",
                        "Territory__c": plan["territory"],
                        "Segment__c": plan["segment"],
                        "Booth_Notes__c": r["booth_notes"],
                    },
                }
            )

        return {
            "generated_at": _utc_now_iso(),
            "dry_run_default": True,
            "idempotency_key": "Capture_Hash__c",
            "approved_operations": operations,
            "held_or_rejected": skipped,
        }

    def export_leads_csv(self, csv_path: Path) -> Path:
        """Write Salesforce Data Loader compatible CSV for approved records."""
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        plan = self.build_salesforce_upsert_plan()
        fieldnames = [
            "Capture_ID",
            "Capture_Hash__c",
            "Operation",
            "SObject",
            "Matched_Record_Id",
            "Matched_Account_Id",
            "OwnerId",
            "OwnerName",
            "FirstName",
            "LastName",
            "Title",
            "Company",
            "Email",
            "Phone",
            "Segment__c",
            "Territory__c",
            "SLA_Minutes__c",
            "CampaignId",
            "CommitStatus",
        ]
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for op in plan["approved_operations"]:
                f = op["fields"]
                writer.writerow(
                    {
                        "Capture_ID": op["capture_id"],
                        "Capture_Hash__c": op["external_id"],
                        "Operation": op["operation"],
                        "SObject": op["sobject"],
                        "Matched_Record_Id": op["matched_record_id"] or "",
                        "Matched_Account_Id": op["matched_account_id"] or "",
                        "OwnerId": op["owner_id"] or "",
                        "OwnerName": op["owner_name"] or "",
                        "FirstName": f["FirstName"],
                        "LastName": f["LastName"],
                        "Title": f["Title"],
                        "Company": f["Company"],
                        "Email": f["Email"],
                        "Phone": f["Phone"],
                        "Segment__c": f["Segment__c"],
                        "Territory__c": f["Territory__c"],
                        "SLA_Minutes__c": op["sla_minutes"] or "",
                        "CampaignId": op["campaign_id"],
                        "CommitStatus": op["commit_status"],
                    }
                )
        return csv_path

    def _row_to_record(self, row: sqlite3.Row) -> Dict[str, Any]:
        raw_payload = json.loads(row["raw_payload_json"])
        return {
            "capture_id": row["capture_id"],
            "capture_hash": row["capture_hash"],
            "captured_at": row["captured_at"],
            "captured_by": row["captured_by"],
            "campaign_id": row["campaign_id"],
            "campaign_name": row["campaign_name"],
            "execution_mode": row["execution_mode"],
            "image_file": row["image_file"],
            "booth_notes": row["booth_notes"],
            "raw_ocr_text": raw_payload.get("raw_ocr_text", ""),
            "ocr_predictions": raw_payload.get("ocr_predictions", []),
            "extraction_notes": raw_payload.get("extraction_notes", ""),
            "is_vendor_or_non_lead": raw_payload.get("is_vendor_or_non_lead", False),
            "quality_metrics": raw_payload.get("quality_metrics", {}),
            "normalized": json.loads(row["normalized_json"]),
            "routing_plan": json.loads(row["routing_plan_json"]),
            "governance": json.loads(row["governance_json"]),
            "review_status": row["review_status"],
            "commit_status": row["commit_status"],
            "committed_record_type": row["committed_record_type"],
            "committed_record_id": row["committed_record_id"],
            "committed_campaign_member_id": row["committed_campaign_member_id"],
            "reviewer_actor": row["reviewer_actor"],
            "reviewer_notes": row["reviewer_notes"],
            "updated_at": row["updated_at"],
        }


def _sf_id(prefix: str, seed: str) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest().upper()[:12]
    return f"{prefix}RF{digest}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
