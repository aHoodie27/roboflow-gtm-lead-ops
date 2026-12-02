"""Lightweight local HTTP server for the interactive RevOps Review Console."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import urlparse

from src.crm_engine import CrmEngine
from src.pipeline import (
    DEFAULT_DEMO_FIXTURE,
    DEFAULT_OUT_DIR,
    DEFAULT_SEED,
    DEFAULT_WEB_DIR,
    PROJECT_ROOT,
    run_pipeline,
)


def create_server(host: str = "127.0.0.1", port: int = 8787, out_dir: Path = DEFAULT_OUT_DIR) -> ThreadingHTTPServer:
    """Create and configure the RevOps Review Console HTTP server."""
    db_path = out_dir / "gtm_crm.db"
    if not db_path.exists():
        run_pipeline(mode="demo", out_dir=out_dir, commit_approved=False, export_html=False, fresh=True)

    crm = CrmEngine(db_path=db_path, seed_path=DEFAULT_SEED)

    class ReviewHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path in {"/", "/index.html"}:
                self._send_file(DEFAULT_WEB_DIR / "index.html", "text/html; charset=utf-8")
                return
            if path == "/styles.css":
                self._send_file(DEFAULT_WEB_DIR / "styles.css", "text/css; charset=utf-8")
                return
            if path == "/app.js":
                self._send_file(DEFAULT_WEB_DIR / "app.js", "application/javascript; charset=utf-8")
                return
            if path.startswith("/badges/"):
                filename = Path(path).name
                badge_path = PROJECT_ROOT / "data" / "sample_badges" / filename
                if badge_path.exists() and badge_path.is_file():
                    self._send_file(badge_path, "image/svg+xml")
                    return
                self._send_json({"error": "Badge asset not found."}, HTTPStatus.NOT_FOUND)
                return
            if path == "/api/state":
                self._send_json(
                    {
                        "static_mode": False,
                        "summary": crm.get_summary(),
                        "captures": crm.list_captures(),
                        "upsert_plan": crm.build_salesforce_upsert_plan(),
                    }
                )
                return
            if path == "/api/export/upsert-plan":
                self._send_json(crm.build_salesforce_upsert_plan())
                return

            self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            payload, err = self._read_json_body()
            if err:
                self._send_json({"error": err}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/decision":
                capture_id = str(payload.get("capture_id", "")).strip()
                decision = str(payload.get("decision", "")).strip()
                actor = str(payload.get("actor", "RevOps Reviewer")).strip() or "RevOps Reviewer"
                notes = str(payload.get("notes", "")).strip()
                overrides = payload.get("field_overrides") or {}
                try:
                    updated = crm.apply_human_decision(
                        capture_id=capture_id,
                        decision=decision,
                        actor=actor,
                        notes=notes,
                        field_overrides=overrides,
                    )
                except (KeyError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._sync_exports(crm, out_dir)
                self._send_json({"updated": updated, "summary": crm.get_summary(), "captures": crm.list_captures()})
                return

            if path == "/api/commit":
                capture_id = payload.get("capture_id")
                actor = str(payload.get("actor", "RevOps Console")).strip() or "RevOps Console"
                if capture_id:
                    try:
                        res = [crm.commit_capture(str(capture_id), actor=actor)]
                    except KeyError as exc:
                        self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                        return
                else:
                    res = crm.commit_all_approved(actor=actor)
                self._sync_exports(crm, out_dir)
                self._send_json(
                    {
                        "results": res,
                        "summary": crm.get_summary(),
                        "captures": crm.list_captures(),
                        "upsert_plan": crm.build_salesforce_upsert_plan(),
                    }
                )
                return

            if path == "/api/reset":
                run_pipeline(
                    mode="demo",
                    out_dir=out_dir,
                    commit_approved=False,
                    export_html=False,
                    fresh=True,
                    demo_fixture_path=DEFAULT_DEMO_FIXTURE,
                )
                self._send_json(
                    {
                        "summary": crm.get_summary(),
                        "captures": crm.list_captures(),
                        "upsert_plan": crm.build_salesforce_upsert_plan(),
                    }
                )
                return

            self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

        def _sync_exports(self, engine: CrmEngine, target_dir: Path) -> None:
            upsert = engine.build_salesforce_upsert_plan()
            (target_dir / "salesforce_upsert_plan.json").write_text(json.dumps(upsert, indent=2), encoding="utf-8")
            engine.export_leads_csv(target_dir / "salesforce_leads_import.csv")

        def _read_json_body(self) -> Tuple[Dict[str, Any], str | None]:
            length = int(self.headers.get("Content-Length", "0"))
            if length == 0:
                return {}, None
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return (data if isinstance(data, dict) else {}), None
            except json.JSONDecodeError as exc:
                return {}, f"Invalid JSON body: {exc}"

        def _send_file(self, file_path: Path, content_type: str) -> None:
            data = file_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, data: Dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((host, port), ReviewHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Start the Roboflow GTM Lead Ops RevOps Review Console.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = parser.parse_args()

    server = create_server(host=args.host, port=args.port, out_dir=Path(args.out_dir))
    print(f"Roboflow GTM Lead Ops Review Console running at http://{args.host}:{args.port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
