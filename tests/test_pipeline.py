"""Automated test suite for Roboflow GTM Lead Ops."""

from __future__ import annotations

import base64
import csv
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from src.crm_engine import CrmEngine
from src.normalizer import detect_email_typo, normalize_capture, normalize_us_phone
from src.pipeline import DEFAULT_SEED, DEFAULT_WORKFLOW, run_pipeline
from src.roboflow_client import decode_image_outputs, load_workflow_spec, validate_workflow_spec
from src.server import create_server


class TestWorkflowSpecAndClient(unittest.TestCase):
    def test_bundled_workflow_spec_is_valid(self) -> None:
        spec = load_workflow_spec(DEFAULT_WORKFLOW)
        self.assertEqual(spec["version"], "1.0")
        self.assertEqual(validate_workflow_spec(spec), [])
        step_types = [s["type"] for s in spec["steps"]]
        self.assertIn("roboflow_core/ocr_model@v1", step_types)
        self.assertIn("roboflow_core/google_gemini@v6", step_types)
        self.assertIn("roboflow_core/json_parser@v1", step_types)

    def test_invalid_selector_is_rejected(self) -> None:
        bad_spec = {
            "version": "1.0",
            "inputs": [{"type": "InferenceImage", "name": "image"}],
            "steps": [
                {"type": "roboflow_core/ocr_model@v1", "name": "ocr", "image": "$inputs.missing_img"}
            ],
            "outputs": [
                {"type": "JsonField", "name": "text", "selector": "$steps.unknown_step.result"}
            ],
        }
        errors = validate_workflow_spec(bad_spec)
        self.assertEqual(len(errors), 2)

    def test_decode_base64_image_outputs_writes_files_to_disk(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        payload = {
            "ocr_text": "SIENNA BROOKS",
            "visualization": {
                "type": "base64",
                "value": base64.b64encode(png_bytes).decode("ascii"),
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            cleaned, saved = decode_image_outputs(payload, Path(tmp), prefix="cap001")
            self.assertEqual(len(saved), 1)
            saved_path = Path(saved[0])
            self.assertTrue(saved_path.exists())
            self.assertEqual(saved_path.suffix, ".png")
            self.assertEqual(saved_path.read_bytes(), png_bytes)
            self.assertEqual(cleaned["visualization"]["type"], "file")
            self.assertNotIn("value", cleaned["visualization"])


class TestNormalization(unittest.TestCase):
    def test_email_typo_and_phone_normalization(self) -> None:
        is_typo, fixed = detect_email_typo("liam.ops.kestrel@gmail.con")
        self.assertTrue(is_typo)
        self.assertEqual(fixed, "liam.ops.kestrel@gmail.com")

        e164, valid = normalize_us_phone("(312) 555-0184")
        self.assertTrue(valid)
        self.assertEqual(e164, "+13125550184")

        bad_e164, bad_valid = normalize_us_phone("(617) 555-019")
        self.assertFalse(bad_valid)
        self.assertEqual(bad_e164, "")

    def test_normalize_capture_computes_deterministic_hash(self) -> None:
        raw = {
            "capture_id": "CAP-TEST",
            "captured_at": "2026-12-02T10:00:00Z",
            "captured_by": "Booth Rep",
            "campaign_name": "Vision AI Summit 2026 - Booth",
            "image_file": "data/sample_badges/cap_001_sienna_brooks.svg",
            "roboflow_output": {
                "raw_ocr_text": "SIENNA BROOKS",
                "ocr_predictions": [{"text": "SIENNA BROOKS", "confidence": 0.95}],
                "structured_lead": {
                    "full_name": "Sienna Brooks",
                    "title": "VP of Manufacturing Systems",
                    "company": "AeroForge Automation",
                    "email": "Sienna.Brooks@AeroForge.io",
                    "phone": "312-555-0184",
                    "region_hint": "Chicago, IL",
                    "is_vendor_or_non_lead": False,
                },
            },
        }
        first = normalize_capture(raw)
        second = normalize_capture(raw)
        self.assertEqual(first["capture_hash"], second["capture_hash"])
        self.assertEqual(first["normalized"]["email"], "sienna.brooks@aeroforge.io")
        self.assertEqual(first["normalized"]["seniority_tier"], "Executive")
        self.assertEqual(first["normalized"]["territory"], "US-East")


class TestEndToEndPipelineAndCrm(unittest.TestCase):
    def test_demo_pipeline_covers_all_routing_and_governance_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            result = run_pipeline(mode="demo", out_dir=out_dir, commit_approved=False, export_html=True, fresh=True)
            by_id = {c["capture_id"]: c for c in result["captures"]}

            # 1. Clean net-new Enterprise VP
            self.assertEqual(by_id["CAP-001"]["review_status"], "APPROVED_DRY_RUN")
            self.assertEqual(by_id["CAP-001"]["routing_plan"]["action"], "CREATE_LEAD")
            self.assertEqual(by_id["CAP-001"]["routing_plan"]["segment"], "Enterprise")
            self.assertEqual(by_id["CAP-001"]["routing_plan"]["owner_name"], "Marcus Cole")

            # 2. Existing Contact email match -> attach CampaignMember only
            self.assertEqual(by_id["CAP-002"]["review_status"], "APPROVED_DRY_RUN")
            self.assertEqual(by_id["CAP-002"]["routing_plan"]["action"], "ATTACH_CAMPAIGN_MEMBER")
            self.assertEqual(by_id["CAP-002"]["routing_plan"]["matched_record_id"], "003RF0000001DCK")
            self.assertEqual(by_id["CAP-002"]["routing_plan"]["owner_name"], "Elena Vance")

            # 3. New person at existing Customer Account domain -> Create Contact under Account
            self.assertEqual(by_id["CAP-003"]["review_status"], "APPROVED_DRY_RUN")
            self.assertEqual(by_id["CAP-003"]["routing_plan"]["action"], "CREATE_CONTACT_UNDER_ACCOUNT")
            self.assertEqual(by_id["CAP-003"]["routing_plan"]["matched_account_id"], "001RF0000002VRT")
            self.assertEqual(by_id["CAP-003"]["routing_plan"]["owner_name"], "Marcus Cole")

            # 4. Existing Open Lead with updated title & phone -> Needs Human Review
            self.assertEqual(by_id["CAP-004"]["review_status"], "NEEDS_HUMAN_REVIEW")
            self.assertEqual(by_id["CAP-004"]["routing_plan"]["action"], "MERGE_OR_ENRICH_LEAD")
            self.assertIn("OPEN_LEAD_ENRICHMENT_CONFLICT", by_id["CAP-004"]["governance"]["reason_codes"])
            self.assertIn("title", by_id["CAP-004"]["routing_plan"]["field_diffs"])
            self.assertIn("phone", by_id["CAP-004"]["routing_plan"]["field_diffs"])

            # 5. Low OCR confidence + email typo + personal email + fuzzy account hint
            self.assertEqual(by_id["CAP-005"]["review_status"], "NEEDS_HUMAN_REVIEW")
            reasons_5 = by_id["CAP-005"]["governance"]["reason_codes"]
            self.assertIn("LOW_OCR_CONFIDENCE", reasons_5)
            self.assertIn("DOMAIN_TYPO_SUSPECTED", reasons_5)
            self.assertIn("PERSONAL_EMAIL_DOMAIN", reasons_5)
            self.assertIn("PHONE_FORMAT_INCOMPLETE", reasons_5)
            self.assertEqual(by_id["CAP-005"]["governance"]["suggested_fixes"]["email"], "liam.ops.kestrel@gmail.com")
            self.assertEqual(by_id["CAP-005"]["routing_plan"]["fuzzy_account_hint"]["account_id"], "001RF0000003KNT")

            # 6. Promo flyer -> Rejected
            self.assertEqual(by_id["CAP-006"]["review_status"], "REJECTED")
            self.assertEqual(by_id["CAP-006"]["routing_plan"]["action"], "NO_OP_REJECTED")
            self.assertIn("NON_LEAD_CAPTURE", by_id["CAP-006"]["governance"]["reason_codes"])

            # Dry-run default means 0 committed records yet
            self.assertEqual(result["summary"]["counts"]["committed"], 0)
            self.assertTrue((out_dir / "salesforce_upsert_plan.json").exists())
            self.assertTrue((out_dir / "salesforce_leads_import.csv").exists())
            self.assertTrue((out_dir / "review_dashboard.html").exists())

            with (out_dir / "salesforce_leads_import.csv").open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 3)

    def test_idempotent_commit_and_human_override_rerouting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            run_pipeline(mode="demo", out_dir=out_dir, commit_approved=True, export_html=False, fresh=True)
            crm = CrmEngine(db_path=out_dir / "gtm_crm.db", seed_path=DEFAULT_SEED)

            summary_after_first = crm.get_summary()
            self.assertEqual(summary_after_first["counts"]["committed"], 3)
            self.assertEqual(summary_after_first["crm_totals"]["leads"], 2)  # 1 seeded + CAP-001
            self.assertEqual(summary_after_first["crm_totals"]["contacts"], 3)  # 2 seeded + CAP-003
            self.assertEqual(summary_after_first["crm_totals"]["campaign_members"], 3)  # CAP-001, CAP-002, CAP-003

            # Re-running commit_all_approved must be 100% idempotent
            second_run = crm.commit_all_approved(actor="Repeat Run")
            self.assertTrue(all(r["result"] == "ALREADY_COMMITTED" for r in second_run))
            summary_after_second = crm.get_summary()
            self.assertEqual(summary_after_second["crm_totals"], summary_after_first["crm_totals"])

            # Human fixes CAP-005 corporate email to @kestrelmfg.com -> auto-reroutes to existing Account owner David Kim
            updated = crm.apply_human_decision(
                capture_id="CAP-005",
                decision="APPROVE",
                actor="Jean",
                notes="Verified corporate email on LinkedIn.",
                field_overrides={
                    "email": "liam.oconnor@kestrelmfg.com",
                    "phone_e164": "617-555-0194",
                },
            )
            self.assertEqual(updated["review_status"], "APPROVED_HUMAN")
            self.assertEqual(updated["routing_plan"]["action"], "CREATE_CONTACT_UNDER_ACCOUNT")
            self.assertEqual(updated["routing_plan"]["matched_account_id"], "001RF0000003KNT")
            self.assertEqual(updated["routing_plan"]["owner_name"], "David Kim")

            commit_5 = crm.commit_capture("CAP-005", actor="Jean")
            self.assertEqual(commit_5["result"], "COMMITTED")
            self.assertEqual(commit_5["record_type"], "Contact")


class TestReviewConsoleHttpApi(unittest.TestCase):
    def test_http_server_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, out_dir=Path(tmp))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("Roboflow GTM Lead Ops", html)

                with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["summary"]["counts"]["total"], 6)

                req = urllib.request.Request(
                    f"{base}/api/commit",
                    data=json.dumps({"actor": "Test Suite"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    commit_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(commit_data["summary"]["counts"]["committed"], 3)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
