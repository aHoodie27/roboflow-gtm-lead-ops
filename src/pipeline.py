"""CLI pipeline runner for Roboflow GTM Lead Ops."""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from typing import Any, Dict, List

from src.crm_engine import CrmEngine
from src.normalizer import normalize_capture
from src.roboflow_client import RoboflowWorkflowClient


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKFLOW = PROJECT_ROOT / "workflows" / "badge_capture_workflow.json"
DEFAULT_SEED = PROJECT_ROOT / "data" / "crm_seed.json"
DEFAULT_DEMO_FIXTURE = PROJECT_ROOT / "data" / "demo_captures.json"
DEFAULT_OUT_DIR = PROJECT_ROOT / "out"
DEFAULT_WEB_DIR = PROJECT_ROOT / "web"


def run_pipeline(
    mode: str = "demo",
    image_path: str | None = None,
    out_dir: Path = DEFAULT_OUT_DIR,
    commit_approved: bool = False,
    export_html: bool = True,
    fresh: bool = True,
    workflow_spec_path: Path = DEFAULT_WORKFLOW,
    seed_path: Path = DEFAULT_SEED,
    demo_fixture_path: Path = DEFAULT_DEMO_FIXTURE,
) -> Dict[str, Any]:
    """Execute the full capture -> normalize -> dedup/route -> governance -> export pipeline."""
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "gtm_crm.db"

    client = RoboflowWorkflowClient(
        workflow_spec_path=workflow_spec_path,
        artifact_dir=out_dir / "artifacts",
    )
    crm = CrmEngine(db_path=db_path, seed_path=seed_path)
    if fresh and mode == "demo":
        crm.reset_for_fresh_run()

    if mode == "demo":
        raw_captures = client.run_demo_batch(demo_fixture_path)
    elif mode == "live":
        if not image_path:
            raise ValueError("--image is required when running with --mode live.")
        raw_captures = [client.run_live_image(image_source=image_path)]
    else:
        raise ValueError(f"Unsupported mode '{mode}'. Use 'demo' or 'live'.")

    staged_records: List[Dict[str, Any]] = []
    for raw in raw_captures:
        normalized = normalize_capture(raw)
        staged = crm.stage_capture(normalized)
        staged_records.append(staged)

    commit_results: List[Dict[str, Any]] = []
    if commit_approved:
        commit_results = crm.commit_all_approved(actor="CLI Pipeline (--commit-approved)")

    upsert_plan = crm.build_salesforce_upsert_plan()
    upsert_plan_path = out_dir / "salesforce_upsert_plan.json"
    upsert_plan_path.write_text(json.dumps(upsert_plan, indent=2), encoding="utf-8")

    csv_path = crm.export_leads_csv(out_dir / "salesforce_leads_import.csv")

    html_path: Path | None = None
    if export_html:
        html_path = render_static_dashboard(crm, out_dir / "review_dashboard.html")

    return {
        "mode": mode,
        "db_path": str(db_path),
        "upsert_plan_path": str(upsert_plan_path),
        "csv_path": str(csv_path),
        "html_path": str(html_path) if html_path else None,
        "summary": crm.get_summary(),
        "commit_results": commit_results,
        "captures": crm.list_captures(),
    }


def render_static_dashboard(crm: CrmEngine, destination: Path) -> Path:
    """Render a self-contained static HTML RevOps review report with embedded SVG previews."""
    template = (DEFAULT_WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (DEFAULT_WEB_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DEFAULT_WEB_DIR / "app.js").read_text(encoding="utf-8")

    captures = crm.list_captures()
    enriched_captures: List[Dict[str, Any]] = []
    for cap in captures:
        item = dict(cap)
        item["image_data_uri"] = _load_image_as_data_uri(PROJECT_ROOT / cap["image_file"])
        enriched_captures.append(item)

    snapshot = {
        "static_mode": True,
        "summary": crm.get_summary(),
        "captures": enriched_captures,
        "upsert_plan": crm.build_salesforce_upsert_plan(),
    }

    html = template.replace(
        '<link rel="stylesheet" href="/styles.css">',
        f"<style>\n{css}\n</style>",
    ).replace(
        '<script src="/app.js"></script>',
        f"<script>\nwindow.__STATIC_SNAPSHOT__ = {json.dumps(snapshot)};\n</script>\n<script>\n{js}\n</script>",
    )
    destination.write_text(html, encoding="utf-8")
    return destination


def _load_image_as_data_uri(img_path: Path) -> str:
    if not img_path.exists():
        return ""
    suffix = img_path.suffix.lower()
    mime = {
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }.get(suffix, "application/octet-stream")
    encoded = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Roboflow GTM Lead Ops: Conference badge capture to governed Salesforce-ready lead pipeline."
    )
    parser.add_argument("--mode", choices=["demo", "live"], default="demo", help="Execution mode (default: demo).")
    parser.add_argument("--image", default=None, help="Path or https:// URL to badge/card image (required for --mode live).")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="Directory for SQLite DB, exports, and HTML report.")
    parser.add_argument("--commit-approved", action="store_true", help="Commit policy-approved captures into local CRM tables.")
    parser.add_argument("--no-html", action="store_true", help="Skip static HTML dashboard generation.")
    parser.add_argument("--keep-existing", action="store_true", help="Preserve existing SQLite DB state instead of resetting demo seed.")
    args = parser.parse_args()

    result = run_pipeline(
        mode=args.mode,
        image_path=args.image,
        out_dir=Path(args.out_dir),
        commit_approved=args.commit_approved,
        export_html=not args.no_html,
        fresh=not args.keep_existing,
    )

    summary = result["summary"]
    counts = summary["counts"]
    print(f"Roboflow GTM Lead Ops ({result['mode']} mode)")
    print(f"Processed: {counts['total']} captures | Approved: {counts['approved']} | Needs Review: {counts['needs_review']} | Rejected: {counts['rejected']} | Committed: {counts['committed']}")
    print(f"Duplicates prevented: {counts['duplicates_prevented']} | CRM Totals: {summary['crm_totals']}")
    print(f"Upsert Plan JSON: {result['upsert_plan_path']}")
    print(f"Salesforce CSV:   {result['csv_path']}")
    if result["html_path"]:
        print(f"Review Dashboard: {result['html_path']}")


if __name__ == "__main__":
    main()
