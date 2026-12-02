"""Roboflow Workflows validation, output decoding, and execution client.

Supports:
1. Deterministic local demo mode using bundled Roboflow-shaped fixtures.
2. Live Roboflow Serverless (https://serverless.roboflow.com) or Self-Hosted
   Inference (http://localhost:9001) via inference-sdk when installed, with a
   zero-dependency standard-library HTTP fallback.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_SERVERLESS_URL = "https://serverless.roboflow.com"
SELECTOR_PATTERN = re.compile(r"^\$(inputs|steps)\.([A-Za-z0-9_]+)(?:\.([A-Za-z0-9_*\.]+))?$")


class WorkflowValidationError(ValueError):
    """Raised when a Roboflow Workflow JSON specification is invalid."""


def load_workflow_spec(spec_path: Path) -> Dict[str, Any]:
    """Load and structurally validate a Roboflow Workflow JSON file."""
    raw = json.loads(spec_path.read_text(encoding="utf-8"))
    errors = validate_workflow_spec(raw)
    if errors:
        raise WorkflowValidationError("; ".join(errors))
    return raw


def validate_workflow_spec(spec: Dict[str, Any]) -> List[str]:
    """Validate core Roboflow Workflow v1.0 schema rules and selector references."""
    errors: List[str] = []
    if not isinstance(spec, dict):
        return ["Workflow specification must be a JSON object."]

    if spec.get("version") != "1.0":
        errors.append("Workflow 'version' must be '1.0'.")

    inputs = spec.get("inputs")
    steps = spec.get("steps")
    outputs = spec.get("outputs")

    if not isinstance(inputs, list) or not inputs:
        errors.append("Workflow must define a non-empty 'inputs' list.")
        inputs = []
    if not isinstance(steps, list) or not steps:
        errors.append("Workflow must define a non-empty 'steps' list.")
        steps = []
    if not isinstance(outputs, list) or not outputs:
        errors.append("Workflow must define a non-empty 'outputs' list.")
        outputs = []

    input_names: set[str] = set()
    for idx, item in enumerate(inputs):
        if not isinstance(item, dict):
            errors.append(f"Input at index {idx} must be an object.")
            continue
        name = item.get("name")
        item_type = item.get("type")
        if not name or not isinstance(name, str):
            errors.append(f"Input at index {idx} is missing a valid string 'name'.")
        else:
            input_names.add(name)
        if item_type not in {"InferenceImage", "WorkflowImage", "InferenceParameter", "WorkflowParameter"}:
            errors.append(f"Input '{name}' has unsupported type '{item_type}'.")

    step_names: set[str] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(f"Step at index {idx} must be an object.")
            continue
        name = step.get("name")
        step_type = step.get("type")
        if not name or not isinstance(name, str):
            errors.append(f"Step at index {idx} is missing a valid string 'name'.")
        elif name in step_names:
            errors.append(f"Duplicate step name '{name}'.")
        else:
            step_names.add(name)
        if not step_type or "@" not in str(step_type):
            errors.append(f"Step '{name}' must use a versioned block type (for example 'roboflow_core/ocr_model@v1').")

        for key, value in step.items():
            if isinstance(value, str) and value.startswith("$"):
                ref_err = _validate_selector(value, input_names, step_names - {name})
                if ref_err:
                    errors.append(f"Step '{name}.{key}': {ref_err}")

    for idx, out in enumerate(outputs):
        if not isinstance(out, dict):
            errors.append(f"Output at index {idx} must be an object.")
            continue
        name = out.get("name")
        selector = out.get("selector")
        if not name or not isinstance(name, str):
            errors.append(f"Output at index {idx} is missing a valid string 'name'.")
        if not selector or not isinstance(selector, str):
            errors.append(f"Output '{name}' is missing a selector.")
        else:
            ref_err = _validate_selector(selector, input_names, step_names)
            if ref_err:
                errors.append(f"Output '{name}': {ref_err}")

    return errors


def _validate_selector(selector: str, input_names: set[str], step_names: set[str]) -> Optional[str]:
    match = SELECTOR_PATTERN.match(selector)
    if not match:
        return f"Invalid selector syntax '{selector}'."
    scope, target, _field = match.groups()
    if scope == "inputs" and target not in input_names:
        return f"References unknown input '{target}'."
    if scope == "steps" and target not in step_names:
        return f"References unknown or later step '{target}'."
    return None


def decode_image_outputs(
    payload: Any,
    output_dir: Path,
    prefix: str = "artifact",
) -> Tuple[Any, List[str]]:
    """Decode Roboflow base64 image payloads to disk and replace blobs with paths.

    Follows Roboflow Workflows best practice so large base64 image frames are
    written to disk rather than carried through JSON audit logs or agent context.
    """
    saved_paths: List[str] = []
    counter = {"n": 0}

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            if node.get("type") == "base64" and isinstance(node.get("value"), str):
                raw_b64 = node["value"]
                if "," in raw_b64 and raw_b64.startswith("data:"):
                    raw_b64 = raw_b64.split(",", 1)[1]
                decoded = base64.b64decode(raw_b64)
                ext = _sniff_image_ext(decoded)
                counter["n"] += 1
                output_dir.mkdir(parents=True, exist_ok=True)
                dest = output_dir / f"{prefix}_{counter['n']}.{ext}"
                dest.write_bytes(decoded)
                saved_paths.append(str(dest))
                return {
                    "type": "file",
                    "path": str(dest),
                    "bytes": len(decoded),
                }
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(item) for item in node]
        return node

    cleaned = _walk(payload)
    return cleaned, saved_paths


def _sniff_image_ext(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.lstrip().startswith(b"<svg"):
        return "svg"
    return "bin"


class RoboflowWorkflowClient:
    """Client for running the badge capture workflow in demo or live mode."""

    def __init__(
        self,
        workflow_spec_path: Path,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        workspace_name: Optional[str] = None,
        workflow_id: Optional[str] = None,
        artifact_dir: Optional[Path] = None,
    ) -> None:
        self.workflow_spec_path = workflow_spec_path
        self.spec = load_workflow_spec(workflow_spec_path)
        self.api_url = (api_url or os.environ.get("ROBOFLOW_API_URL") or DEFAULT_SERVERLESS_URL).rstrip("/")
        self.api_key = api_key or os.environ.get("ROBOFLOW_API_KEY")
        self.workspace_name = workspace_name or os.environ.get("ROBOFLOW_WORKSPACE")
        self.workflow_id = workflow_id or os.environ.get("ROBOFLOW_WORKFLOW_ID")
        self.artifact_dir = artifact_dir or Path("out/artifacts")

    def run_demo_batch(self, demo_fixture_path: Path) -> List[Dict[str, Any]]:
        """Load deterministic Roboflow-shaped demo captures."""
        fixture = json.loads(demo_fixture_path.read_text(encoding="utf-8"))
        campaign_name = fixture.get("campaign_name", "Vision AI Summit 2026 - Booth")
        results: List[Dict[str, Any]] = []
        for item in fixture.get("captures", []):
            cleaned_response, saved_files = decode_image_outputs(
                item["roboflow_response"],
                self.artifact_dir,
                prefix=item["capture_id"].lower(),
            )
            results.append(
                {
                    "capture_id": item["capture_id"],
                    "captured_at": item["captured_at"],
                    "captured_by": item["captured_by"],
                    "campaign_name": campaign_name,
                    "image_file": item["image_file"],
                    "booth_notes": item.get("booth_notes", ""),
                    "execution_mode": "demo",
                    "decoded_artifacts": saved_files,
                    "roboflow_output": cleaned_response,
                }
            )
        return results

    def run_live_image(
        self,
        image_source: str,
        event_name: str = "Vision AI Summit 2026 - Booth",
        booth_owner: str = "Field Marketing Team",
        capture_id: str = "LIVE-001",
    ) -> Dict[str, Any]:
        """Execute the workflow against Roboflow Serverless or Self-Hosted Inference."""
        if not self.api_key:
            raise RuntimeError(
                "ROBOFLOW_API_KEY is required for live mode. Set ROBOFLOW_API_KEY or run with --mode demo."
            )

        raw_result = self._invoke_live_endpoint(
            image_source=image_source,
            parameters={"event_name": event_name, "booth_owner": booth_owner},
        )
        first_output = raw_result[0] if isinstance(raw_result, list) and raw_result else raw_result
        cleaned, saved_files = decode_image_outputs(
            first_output,
            self.artifact_dir,
            prefix=capture_id.lower(),
        )
        return {
            "capture_id": capture_id,
            "captured_at": _utc_now_iso(),
            "captured_by": booth_owner,
            "campaign_name": event_name,
            "image_file": image_source,
            "booth_notes": "Live Roboflow Workflow capture.",
            "execution_mode": "live",
            "decoded_artifacts": saved_files,
            "roboflow_output": _normalize_live_response_shape(cleaned),
        }

    def _invoke_live_endpoint(self, image_source: str, parameters: Dict[str, Any]) -> Any:
        """Prefer inference_sdk when installed; fall back to stdlib HTTP POST."""
        try:
            from inference_sdk import InferenceHTTPClient  # type: ignore
        except ImportError:
            InferenceHTTPClient = None

        if InferenceHTTPClient is not None:
            client = InferenceHTTPClient(api_url=self.api_url, api_key=self.api_key)
            if self.workspace_name and self.workflow_id:
                return client.run_workflow(
                    workspace_name=self.workspace_name,
                    workflow_id=self.workflow_id,
                    images={"image": image_source},
                    parameters=parameters,
                    use_cache=True,
                )
            return client.run_workflow(
                specification=self.spec,
                images={"image": image_source},
                parameters=parameters,
                use_cache=True,
            )

        image_payload = _encode_image_input(image_source)
        if self.workspace_name and self.workflow_id:
            endpoint = f"{self.api_url}/{self.workspace_name}/workflows/{self.workflow_id}"
            body: Dict[str, Any] = {
                "api_key": self.api_key,
                "inputs": {
                    "image": image_payload,
                    **parameters,
                },
            }
        else:
            endpoint = f"{self.api_url}/infer/workflows"
            body = {
                "api_key": self.api_key,
                "specification": self.spec,
                "inputs": {
                    "image": image_payload,
                    **parameters,
                },
            }

        req = urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Roboflow API HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Roboflow API connection error: {exc.reason}") from exc


def _encode_image_input(image_source: str) -> Dict[str, str]:
    if image_source.startswith("https://"):
        return {"type": "url", "value": image_source}
    if image_source.startswith("http://"):
        raise ValueError("Remote image URLs for Roboflow Workflows must use https://.")
    img_path = Path(image_source)
    if not img_path.exists():
        raise FileNotFoundError(f"Image file not found: {image_source}")
    encoded = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return {"type": "base64", "value": encoded}


def _normalize_live_response_shape(output: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure live workflow responses expose expected top-level keys."""
    if "outputs" in output and isinstance(output["outputs"], list) and output["outputs"]:
        output = output["outputs"][0]
    structured = output.get("structured_lead")
    if isinstance(structured, str):
        try:
            structured = json.loads(structured)
        except json.JSONDecodeError:
            structured = {}
    return {
        "raw_ocr_text": output.get("raw_ocr_text", ""),
        "ocr_predictions": output.get("ocr_predictions", []),
        "structured_lead": structured if isinstance(structured, dict) else {},
    }


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
