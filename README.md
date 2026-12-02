# Roboflow GTM Lead Ops

Conference badge and business card capture to a governed, Salesforce-ready lead pipeline powered by Roboflow Workflows.

**Live Demo Snapshot:** [Explore the RevOps Review Console](https://ahoodie27.github.io/roboflow-gtm-lead-ops/) (browse all 6 captures, toggle OCR bounding boxes, inspect Salesforce dedup/routing diffs, and download the upsert plan JSON with zero setup).

## Why This Exists

Event booth lead capture breaks down in the same four places at almost every B2B conference:

1. Reps snap photos of badges and business cards that sit in camera rolls or spreadsheets for days, breaking speed-to-lead SLAs.
2. OCR typos, glare, personal Gmail addresses, and accidental promo flyer uploads pollute Salesforce with garbage records.
3. Unchecked automation creates duplicate Leads for existing customers, splits Contacts off owned Accounts, or silently overwrites fields on active open Leads.
4. AI pipelines write directly into CRM without a dry-run stage, audit log, or human approval gate.

**Roboflow GTM Lead Ops** solves that end to end by pairing a versioned Roboflow Workflow (`OCR` + structured `VLM` extraction + `JSON Parser`) with a deterministic RevOps governance, deduplication, territory routing, and human-in-the-loop review layer.

## Architecture

```
Badge / Business Card Image
  |
  v
[1. Roboflow Workflow v1.0] (workflows/badge_capture_workflow.json)
    - roboflow_core/ocr_model@v1        (text + bounding boxes + confidence)
    - roboflow_core/google_gemini@v6    (strict structured field extraction)
    - roboflow_core/json_parser@v1      (schema enforcement)
    - Base64 visualization blobs decoded to disk, never left in JSON logs
  |
  v
[2. Data Quality & Normalization] (src/normalizer.py)
    - Name splitting, company cleanup, E.164 phone validation
    - Free-email detection & OCR domain typo detection (.con -> .com)
    - Seniority tiering, territory inference, SHA-256 Capture_Hash__c
  |
  v
[3. Salesforce-Modeled Dedup & Routing Engine] (src/crm_engine.py)
    - Path 1: Exact Contact email     -> ATTACH_CAMPAIGN_MEMBER (no duplicate Lead)
    - Path 2: Exact Open Lead email   -> MERGE_OR_ENRICH_LEAD (field-level diff)
    - Path 3: Existing Account domain -> CREATE_CONTACT_UNDER_ACCOUNT (Account Owner)
    - Path 4: Net-new prospect        -> CREATE_LEAD (Segment + Territory + Round-Robin + SLA)
  |
  v
[4. AI Governance & Approval Gate] (src/governance.py)
    - Dry-run staging by default (nothing writes to CRM automatically)
    - Explicit reason codes + suggested fixes for low OCR, typos, personal emails, or open-lead edits
    - Non-lead handouts/flyers blocked and audit-logged only
  |
  v
[5. RevOps Review Console & Exports] (src/server.py + web/ + out/)
    - Interactive local console with OCR bounding-box overlay & one-click edits
    - Idempotent commit keyed on Capture_Hash__c (safe to re-run)
    - Exports: salesforce_upsert_plan.json, salesforce_leads_import.csv, review_dashboard.html
```

## Quick Start (Zero Credentials Required)

Everything runs out of the box using Python 3 standard library only (no `pip install` or API key required for demo mode).

### 1. Run the automated test suite

```bash
python3 -m unittest discover -s tests -v
```

### 2. Run the deterministic demo pipeline

```bash
python3 -m src.pipeline --mode demo
```

This seeds a local SQLite Salesforce-style sandbox (`out/gtm_crm.db`), runs 6 realistic conference captures covering every deduplication and governance branch, and writes:

- `out/salesforce_upsert_plan.json` (idempotent Salesforce upsert payload keyed on `Capture_Hash__c`)
- `out/salesforce_leads_import.csv` (Data Loader compatible CSV)
- `out/review_dashboard.html` (self-contained static HTML review report)

To commit policy-approved records in one step:

```bash
python3 -m src.pipeline --mode demo --commit-approved
```

### 3. Launch the interactive RevOps Review Console

```bash
python3 -m src.server --port 8787
```

Open [http://127.0.0.1:8787](http://127.0.0.1:8787) to:
- Inspect each badge with toggleable Roboflow OCR bounding boxes and per-token confidence scores.
- Review exact Salesforce routing decisions, account matches, and field diffs.
- Fix OCR typos (for example, `CAP-005`), approve or reject records, and re-run routing live.
- Commit approved records idempotently and download the updated Salesforce upsert JSON.

## Running Live with Roboflow Serverless or Self-Hosted Inference

To run against real badge or business card photos using Roboflow:

1. Copy `.env.example` and export your Roboflow API key:

```bash
export ROBOFLOW_API_KEY="your_roboflow_api_key"
```

2. Optionally install the official Roboflow SDK (if omitted, `src/roboflow_client.py` automatically falls back to a standard-library HTTPS client):

```bash
pip install -r requirements.txt
```

3. Run a live capture against Roboflow Serverless (`https://serverless.roboflow.com`) using the inline workflow JSON:

```bash
python3 -m src.pipeline --mode live --image /path/to/badge.jpg --keep-existing
```

To execute a saved workflow in your Roboflow workspace instead of an inline specification, set `ROBOFLOW_WORKSPACE` and `ROBOFLOW_WORKFLOW_ID` (URL slugs). To run against local Docker Inference, set `ROBOFLOW_API_URL=http://localhost:9001`.

## What the 6 Bundled Demo Captures Demonstrate

| Capture ID | Scenario | Planned CRM Action | Governance Status | Why It Matters |
|---|---|---|---|---|
| `CAP-001` | Clean net-new Enterprise VP (AeroForge Automation) | `CREATE_LEAD` | `APPROVED_DRY_RUN` | Routes to US-East Enterprise AE (`Marcus Cole`) with 15-min SLA |
| `CAP-002` | Existing customer Contact (`hannah.cho@nexusrobotics.com`) | `ATTACH_CAMPAIGN_MEMBER` | `APPROVED_DRY_RUN` | Prevents duplicate Lead; routes touchpoint to Account Owner (`Elena Vance`) |
| `CAP-003` | New ops engineer at existing Customer Account (`vertexlogistics.io`) | `CREATE_CONTACT_UNDER_ACCOUNT` | `APPROVED_DRY_RUN` | Land-and-expand match attaches Contact directly to Account Owner (`Marcus Cole`) |
| `CAP-004` | Existing Open Lead (`j.patel@metricgrid.ai`) with promoted title + new phone | `MERGE_OR_ENRICH_LEAD` | `NEEDS_HUMAN_REVIEW` | Protects active rep ownership; stages field diff for RevOps approval |
| `CAP-005` | Handwritten card with glare, `.con` email typo, personal Gmail, clipped phone, fuzzy `Kestrel Mfg` match | `CREATE_LEAD` (re-routes to `CREATE_CONTACT_UNDER_ACCOUNT` once fixed) | `NEEDS_HUMAN_REVIEW` | Demonstrates OCR confidence gate, typo detection, and fuzzy Account hint |
| `CAP-006` | Accidental upload of expo booth raffle flyer | `NO_OP_REJECTED` | `REJECTED` | Blocks non-lead noise from entering CRM while preserving audit trail |

## Project Layout

```
roboflow-gtm-lead-ops/
├── workflows/
│   └── badge_capture_workflow.json   # Roboflow Workflow v1.0 spec (OCR + VLM + JSON Parser)
├── src/
│   ├── roboflow_client.py            # Spec validator, base64 output decoder, Serverless/Self-Hosted client
│   ├── normalizer.py                 # Field normalization, typo checks, E.164 phone, Capture_Hash__c
│   ├── crm_engine.py                 # SQLite Salesforce model, 4-path dedup/routing, idempotent commits, exports
│   ├── governance.py                 # Policy engine (dry-run default, confidence & conflict gates)
│   ├── pipeline.py                   # CLI entrypoint + static HTML report builder
│   └── server.py                     # Local interactive RevOps Review Console server
├── data/
│   ├── crm_seed.json                 # Mock Salesforce Accounts, Contacts, Leads, Campaigns, Reps
│   ├── demo_captures.json            # 6 Roboflow-shaped demo captures with OCR bounding boxes
│   └── sample_badges/                # 6 SVG badge/card fixtures aligned with OCR coordinates
├── web/                              # Zero-build RevOps Review Console (HTML/CSS/JS)
└── tests/
    └── test_pipeline.py              # Unit + end-to-end + HTTP API test suite
```

## Production Extension Notes

In a live Salesforce org, this architecture maps cleanly onto native platform primitives:

- **External ID Upserts:** `Capture_Hash__c` becomes a unique External ID field on `Lead`, `Contact`, and `CampaignMember` so retries from webhooks or mobile apps stay idempotent.
- **Salesforce Packaging:** Approval queues and field diffs can surface inside a Lightning Web Component (LWC) backed by a staging custom object (`Event_Lead_Staging__c`) and an Apex invocable service or Composite API worker.
- **BI & Funnel Telemetry:** `ingestion_audit` exports cleanly into BigQuery or Snowflake to measure scan-to-CRM latency, OCR exception rate by event, duplicate prevention rate, and speed-to-lead SLA adherence.
