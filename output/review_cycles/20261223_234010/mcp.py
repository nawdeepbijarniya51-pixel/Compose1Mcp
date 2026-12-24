"""FastMCP tools for reading and enriching the Compose1 Business Graph.

Run this file with the project environment and its endpoint_registry.json.
Enrichment writes are explicit tool calls; search/read tools never write.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
from pathlib import Path
from typing import Any, Literal

# The script and project root both contain an ``mcp.py`` file. Keep those
# directories behind site-packages while importing the MCP SDK to avoid
# shadowing the installed ``mcp`` package.
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_LOCAL_PATHS = {_SCRIPT_DIR.resolve(), _PROJECT_ROOT.resolve()}
sys.path[:] = [
    entry
    for entry in sys.path
    if Path(entry or ".").resolve() not in _LOCAL_PATHS
] + [
    entry
    for entry in sys.path
    if Path(entry or ".").resolve() in _LOCAL_PATHS
]

try:
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError as exc:
    if exc.name != "mcp.server.fastmcp":
        raise
    from mcp.server.mcpserver import MCPServer as FastMCP

from pydantic import BaseModel, Field

sys.path.insert(0, str(_PROJECT_ROOT))

from enrichment.config import Settings
from enrichment.graph_client import GraphAPIError, GraphClient


_ENDPOINT_REGISTRY = json.loads(
    (_PROJECT_ROOT / "config" / "endpoint_registry.json").read_text(
        encoding="utf-8"
    )
)
_ENRICHMENT_FIELDS = set(_ENDPOINT_REGISTRY["batch_fields"])
_CSV_COLUMNS = [
    "proposal_id",
    "business_id",
    "business_name",
    "field_name",
    "proposed_value",
    "source_url",
    "source_type",
    "confidence",
    "evidence_note",
    "review_status",
    "reviewer_note",
]

mcp = FastMCP(
    "business-graph",
    instructions=(
        "Read from the Compose1 Business Graph using retrieve_graph_data. "
        "Write sourced enrichment values only when explicitly requested, using "
        "submit_business_enrichment (preferred batch endpoint) or "
        "submit_single_business_field. Every write requires a source. "
        "The Graph API validates and records the submitted values; inspect the "
        "per-item statuses and do not treat rejected, duplicate, unverified, "
        "or retry_later items as accepted. prepare_enrichment_handoff remains "
        "available when a CSV review workflow is preferred. Never write merely "
        "because a business was searched or read."
    ),
)

_CLIENT: GraphClient | None = None


def _client() -> GraphClient:
    global _CLIENT
    if _CLIENT is None:
        settings = Settings(_env_file=_PROJECT_ROOT / ".env")
        _CLIENT = GraphClient(
            settings.business_graph_base_url,
            settings.x_api_key,
            settings.call_interval_seconds,
            settings.graph_guide_refresh_hours,
        )
    return _CLIENT


def _checked_parameters(
    parameters: dict[str, Any], allowed: set[str], operation: str
) -> dict[str, Any]:
    unexpected = sorted(set(parameters) - allowed)
    if unexpected:
        raise ValueError(
            f"Unsupported parameters for {operation}: {', '.join(unexpected)}"
        )
    return {
        key: value
        for key, value in parameters.items()
        if value is not None and value != ""
    }


@mcp.tool()
async def retrieve_graph_data(
    operation: Literal[
        "business",
        "search",
        "free_text_search",
        "match",
        "match_batch",
        "lookup",
        "lookup_batch",
        "categories",
        "random_pincodes",
        "guide",
    ],
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch Business Graph data for a documented read or lookup operation.

    Pass operation-specific query fields in ``parameters``. Supported
    operations: business (business_id), search (name/pincode/category/service,
    yes/no filters, listed, page), free_text_search (q plus filters), match
    (name/pincode), match_batch (items), lookup (one of phone/email/website/
    pan/cin/gstin), lookup_batch (cins and/or gstins), categories,
    random_pincodes (count), and guide.
    """
    params = parameters or {}
    client = _client()

    if operation == "business":
        args = _checked_parameters(params, {"business_id"}, operation)
        business_id = args.get("business_id")
        if not isinstance(business_id, str) or not business_id.strip():
            raise ValueError("business_id is required for operation 'business'")
        status, data = await client.get_business(business_id.strip())
        return {"operation": operation, "status": status, "data": data}

    if operation == "search":
        allowed = {
            "name", "pincode", "category", "service", "website", "gstin",
            "phone", "email", "location", "listed", "page",
        }
        args = _checked_parameters(params, allowed, operation)
        if not {"name", "pincode", "category", "service", "listed"}.intersection(args):
            raise ValueError(
                "search requires at least one of name, pincode, category, "
                "service, or listed"
            )
        status, data = await client.search(**args)
        return {"operation": operation, "parameters": args, "status": status, "data": data}

    if operation == "free_text_search":
        allowed = {
            "q", "website", "gstin", "phone", "email", "listed", "page",
        }
        args = _checked_parameters(params, allowed, operation)
        query = args.pop("q", None)
        if not isinstance(query, str) or not query.strip():
            raise ValueError("q is required for operation 'free_text_search'")
        status, data = await client.free_text_search(query.strip(), **args)
        return {
            "operation": operation,
            "parameters": {"q": query.strip(), **args},
            "status": status,
            "data": data,
        }

    if operation == "match":
        args = _checked_parameters(params, {"name", "pincode"}, operation)
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name is required for operation 'match'")
        status, data = await client.match(name.strip(), args.get("pincode"))
        return {"operation": operation, "status": status, "data": data}

    if operation == "match_batch":
        args = _checked_parameters(params, {"items"}, operation)
        items = args.get("items")
        if not isinstance(items, list):
            raise ValueError("items must be a list for operation 'match_batch'")
        status, data = await client.match_batch(items)
        return {"operation": operation, "status": status, "data": data}

    if operation == "lookup":
        args = _checked_parameters(
            params, {"phone", "email", "website", "pan", "cin", "gstin"}, operation
        )
        if len(args) != 1 or not isinstance(next(iter(args.values())), str):
            raise ValueError(
                "lookup requires exactly one string identifier: phone, email, "
                "website, pan, cin, or gstin"
            )
        status, data = await client.lookup(**args)
        return {"operation": operation, "status": status, "data": data}

    if operation == "lookup_batch":
        args = _checked_parameters(params, {"cins", "gstins"}, operation)
        cins = args.get("cins", [])
        gstins = args.get("gstins", [])
        if not isinstance(cins, list) or not isinstance(gstins, list):
            raise ValueError("cins and gstins must be lists")
        status, data = await client.lookup_batch(cins=cins, gstins=gstins)
        return {"operation": operation, "status": status, "data": data}

    if operation == "categories":
        _checked_parameters(params, set(), operation)
        status, data = await client.categories()
        return {"operation": operation, "status": status, "data": data}

    if operation == "random_pincodes":
        args = _checked_parameters(params, {"count"}, operation)
        count = args.get("count", 20)
        if not isinstance(count, int) or isinstance(count, bool):
            raise ValueError("count must be an integer from 1 to 500")
        status, data = await client.random_pincodes(count=count)
        return {"operation": operation, "status": status, "data": data}

    _checked_parameters(params, set(), operation)
    guide_response, version = await client.get_guide(force=True)
    return {
        "operation": operation,
        "guide_version": version,
        "guide": guide_response.text if guide_response is not None else "",
    }


@mcp.tool()
async def submit_business_enrichment(
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Submit 1-100 sourced enrichment items to the Business Graph batch API.

    Each item must contain business_id, field, value, and source. The field
    must be present in endpoint_registry.json's batch_fields. Field-specific
    optional parameters (for example fy, gstin, role, person_id, nic_code,
    din, kyc_type, holder_name, accuracy, place_id, or plus_code) may be
    included in the same item where the API documentation requires them.

    This performs a persistent Graph write. Call it only when the user has
    explicitly requested submission, not during research or retrieval.
    """
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("items must be a list containing between 1 and 100 items")

    validated_items: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"items[{index - 1}] must be an object")

        missing = [key for key in ("business_id", "field", "value", "source") if key not in item]
        if missing:
            raise ValueError(
                f"items[{index - 1}] is missing required key(s): {', '.join(missing)}"
            )

        for key in ("business_id", "field", "source"):
            if not isinstance(item[key], str) or not item[key].strip():
                raise ValueError(f"items[{index - 1}].{key} must be a non-empty string")
        if len(item["source"].strip()) < 3:
            raise ValueError(f"items[{index - 1}].source must contain at least 3 characters")
        if item["field"] not in _ENRICHMENT_FIELDS:
            raise ValueError(
                f"items[{index - 1}] uses unsupported batch field '{item['field']}'"
            )
        if item["value"] is None or item["value"] == "":
            raise ValueError(f"items[{index - 1}].value cannot be empty")

        # Preserve field-specific optional keys for server-side validation.
        cleaned = dict(item)
        cleaned["business_id"] = cleaned["business_id"].strip()
        cleaned["field"] = cleaned["field"].strip()
        cleaned["source"] = cleaned["source"].strip()
        validated_items.append(cleaned)

    http_status, result = await _client().enrich_batch(validated_items)
    return {
        "operation": "submit_business_enrichment",
        "http_status": http_status,
        "submitted_items": len(validated_items),
        "result": result,
        "note": (
            "The API response is authoritative for each item. Only items "
            "reported as accepted should be considered written; duplicate, "
            "rejected, unverified, retry_later, skipped, and error statuses "
            "are not successful writes."
        ),
    }


@mcp.tool()
async def submit_single_business_field(
    business_id: str,
    field: str,
    value: Any,
    source: str,
    extra_parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write one sourced field to one business using its field-specific API.

    Use submit_business_enrichment for multiple fields or businesses. This
    tool performs a persistent Graph write and requires explicit user intent.
    Put documented field-specific parameters in extra_parameters.
    """
    if not business_id or not business_id.strip():
        raise ValueError("business_id is required")
    if not field or not field.strip():
        raise ValueError("field is required")
    if value is None or value == "":
        raise ValueError("value cannot be empty")
    if not source or len(source.strip()) < 3:
        raise ValueError("source is required and must contain at least 3 characters")

    payload = dict(extra_parameters or {})
    reserved = {"business_id", "field", "value", "source"}
    collisions = reserved.intersection(payload)
    if collisions:
        raise ValueError(
            "Do not repeat reserved arguments in extra_parameters: "
            + ", ".join(sorted(collisions))
        )
    payload.update({"value": value, "source": source.strip()})
    http_status, result = await _client().post_field(
        business_id.strip(), field.strip(), payload
    )
    return {
        "operation": "submit_single_business_field",
        "business_id": business_id.strip(),
        "field": field.strip(),
        "http_status": http_status,
        "result": result,
    }


class EnrichmentCandidate(BaseModel):
    business_id: str = Field(min_length=1)
    business_name: str = Field(min_length=1)
    field_name: str = Field(min_length=1)
    proposed_value: str = Field(min_length=1)
    source_url: str = Field(min_length=3)
    source_type: str = Field(min_length=1)
    confidence: str = Field(min_length=1)
    evidence_note: str = Field(min_length=1)


@mcp.tool()
def prepare_enrichment_handoff(
    candidates: list[EnrichmentCandidate],
) -> dict[str, Any]:
    """Format sourced candidate values as a pending-review CSV handoff.

    This returns CSV text only and does not write to the Graph. Use the
    submit_* tools separately when the user explicitly requests a Graph write.
    """
    if not candidates:
        raise ValueError("Provide at least one enrichment candidate")

    seen: set[tuple[str, str]] = set()
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=_CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()

    for index, candidate in enumerate(candidates, start=1):
        if candidate.field_name not in _ENRICHMENT_FIELDS:
            raise ValueError(
                f"Unsupported field_name '{candidate.field_name}'. "
                "Use a field from the documented batch enrichment fields."
            )
        key = (candidate.business_id, candidate.field_name)
        if key in seen:
            raise ValueError(
                "Duplicate business_id + field_name pair: "
                f"{candidate.business_id} + {candidate.field_name}"
            )
        seen.add(key)
        writer.writerow(
            {
                "proposal_id": f"MCP-{index:04d}",
                "business_id": candidate.business_id,
                "business_name": candidate.business_name,
                "field_name": candidate.field_name,
                "proposed_value": candidate.proposed_value,
                "source_url": candidate.source_url,
                "source_type": candidate.source_type,
                "confidence": candidate.confidence,
                "evidence_note": candidate.evidence_note,
                "review_status": "pending",
                "reviewer_note": "",
            }
        )

    return {
        "status": "pending_review",
        "rows": len(candidates),
        "csv_content": output.getvalue(),
        "note": (
            "CSV handoff only. No Business Graph write was performed."
        ),
    }


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "streamable-http":
        port = int(os.environ.get("PORT", "8000"))
        mcp.run(transport="streamable-http", host="0.0.0.0", port=port)
    else:
        raise ValueError(
            "MCP_TRANSPORT must be 'stdio' or 'streamable-http'"
        )


if __name__ == "__main__":
    main()
