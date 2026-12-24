"""Compose1 Business Graph MCP server.

Uses the existing enrichment.config, enrichment.graph_client, and
config/endpoint_registry.json project modules.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
from pathlib import Path
from typing import Any, Literal

# This file is stored at output/review_cycles/<cycle>/mcp.py.
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Prevent local files named mcp.py from shadowing the installed MCP SDK.
_LOCAL_PATHS = {_SCRIPT_DIR.resolve(), _PROJECT_ROOT.resolve()}
sys.path[:] = [
    p for p in sys.path if Path(p or ".").resolve() not in _LOCAL_PATHS
] + [
    p for p in sys.path if Path(p or ".").resolve() in _LOCAL_PATHS
]

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

sys.path.insert(0, str(_PROJECT_ROOT))

from enrichment.config import Settings
from enrichment.graph_client import GraphClient


_REGISTRY_PATH = _PROJECT_ROOT / "config" / "endpoint_registry.json"
if not _REGISTRY_PATH.exists():
    raise FileNotFoundError(f"Endpoint registry not found: {_REGISTRY_PATH}")

_REGISTRY = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
_BATCH_FIELDS = set(_REGISTRY["batch_fields"])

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

# MCP SDK v1: HTTP host/port are constructor arguments, not run() arguments.
mcp = FastMCP(
    "business-graph",
    instructions=(
        "Read and search the Compose1 Business Graph with retrieve_graph_data. "
        "Create genuinely new records with add_new_business after its duplicate "
        "preflight. Add sourced facts to existing records with "
        "submit_enrichment_batch. Use prepare_enrichment_handoff when a "
        "pending-review CSV is preferred. Graph writes must only happen when "
        "explicitly requested by the user."
    ),
    host="0.0.0.0",
    port=int(os.environ.get("PORT", "8000")),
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


def _checked(
    params: dict[str, Any],
    allowed: set[str],
    operation: str,
) -> dict[str, Any]:
    extra = sorted(set(params) - allowed)
    if extra:
        raise ValueError(
            f"Unsupported parameters for {operation}: {', '.join(extra)}"
        )
    return {
        key: value
        for key, value in params.items()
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
    """Read/search Business Graph data using a documented operation.

    Pass operation-specific arguments in parameters.
    """
    params = parameters or {}
    client = _client()

    if operation == "business":
        args = _checked(params, {"business_id"}, operation)
        business_id = args.get("business_id")
        if not isinstance(business_id, str) or not business_id.strip():
            raise ValueError("business_id is required")
        status, data = await client.get_business(business_id.strip())

    elif operation == "search":
        allowed = {
            "name", "pincode", "category", "service", "website", "gstin",
            "phone", "email", "location", "listed", "page",
        }
        args = _checked(params, allowed, operation)
        if not {
            "name", "pincode", "category", "service", "listed"
        }.intersection(args):
            raise ValueError(
                "search requires at least one of name, pincode, category, "
                "service, or listed"
            )
        status, data = await client.search(**args)

    elif operation == "free_text_search":
        args = _checked(
            params,
            {"q", "website", "gstin", "phone", "email", "listed", "page"},
            operation,
        )
        query = args.pop("q", None)
        if not isinstance(query, str) or not query.strip():
            raise ValueError("q is required")
        status, data = await client.free_text_search(query.strip(), **args)

    elif operation == "match":
        args = _checked(params, {"name", "pincode"}, operation)
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name is required")
        status, data = await client.match(name.strip(), args.get("pincode"))

    elif operation == "match_batch":
        args = _checked(params, {"items"}, operation)
        items = args.get("items")
        if not isinstance(items, list):
            raise ValueError("items must be a list")
        status, data = await client.match_batch(items)

    elif operation == "lookup":
        args = _checked(
            params,
            {"phone", "email", "website", "pan", "cin", "gstin"},
            operation,
        )
        if len(args) != 1 or not isinstance(next(iter(args.values())), str):
            raise ValueError(
                "lookup requires exactly one string identifier: phone, email, "
                "website, pan, cin, or gstin"
            )
        status, data = await client.lookup(**args)

    elif operation == "lookup_batch":
        args = _checked(params, {"cins", "gstins"}, operation)
        cins = args.get("cins", [])
        gstins = args.get("gstins", [])
        if not isinstance(cins, list) or not isinstance(gstins, list):
            raise ValueError("cins and gstins must be lists")
        status, data = await client.lookup_batch(cins=cins, gstins=gstins)

    elif operation == "categories":
        _checked(params, set(), operation)
        status, data = await client.categories()

    elif operation == "random_pincodes":
        args = _checked(params, {"count"}, operation)
        count = args.get("count", 20)
        if not isinstance(count, int) or isinstance(count, bool):
            raise ValueError("count must be an integer")
        if not 1 <= count <= 500:
            raise ValueError("count must be between 1 and 500")
        status, data = await client.random_pincodes(count=count)

    else:
        _checked(params, set(), operation)
        response, version = await client.get_guide(force=True)
        return {
            "operation": operation,
            "guide_version": version,
            "guide": response.text if response is not None else "",
        }

    return {
        "operation": operation,
        "status": status,
        "data": data,
    }


class NewBusiness(BaseModel):
    """Payload for the documented POST /business/new endpoint."""

    company_name: str = Field(min_length=3, max_length=200)
    pincode: str = Field(pattern=r"^\d{6}$")
    source: str = Field(min_length=3)
    cin: str | None = None
    address: str | None = None
    gstin: str | None = None
    website: str | None = None
    email: str | None = None
    phone: str | None = None
    brand: str | None = None


def _lookup_ids(data: Any) -> list[str]:
    """Extract existing business IDs from a CIN/GSTIN batch lookup result."""
    found: set[str] = set()
    if isinstance(data, dict):
        for key in ("cins", "gstins"):
            mapping = data.get(key, {})
            if isinstance(mapping, dict):
                found.update(str(value) for value in mapping.values() if value)
    return sorted(found)


@mcp.tool()
async def add_new_business(business: NewBusiness) -> dict[str, Any]:
    """Create a new business after checking for likely duplicates.

    If CIN or GSTIN is supplied, checks those identifiers first. Otherwise,
    searches by company name and pincode. Possible matches are returned
    without creating a duplicate record.
    """
    client = _client()
    payload = business.model_dump(exclude_none=True, exclude_unset=True)
    payload = {
        key: value
        for key, value in payload.items()
        if value is not None and value != ""
    }

    cin = payload.get("cin")
    gstin = payload.get("gstin")

    if cin or gstin:
        _, lookup_result = await client.lookup_batch(
            cins=[cin] if cin else [],
            gstins=[gstin] if gstin else [],
        )
        existing_ids = _lookup_ids(lookup_result)
        if existing_ids:
            return {
                "created": False,
                "status": "possible_duplicate",
                "existing_business_ids": existing_ids,
                "preflight": "CIN/GSTIN lookup",
                "lookup_result": lookup_result,
                "next_step": (
                    "Inspect the existing business and enrich it instead "
                    "of creating another record."
                ),
            }
    else:
        _, search_result = await client.search(
            name=payload["company_name"],
            pincode=payload["pincode"],
        )
        matches = (
            search_result.get("results", [])
            if isinstance(search_result, dict)
            else []
        )
        if matches:
            return {
                "created": False,
                "status": "possible_duplicate",
                "existing_matches": matches,
                "preflight": "name + pincode search",
                "next_step": (
                    "Inspect the matches and enrich the existing business "
                    "if it is the same entity."
                ),
            }

    status, result = await client.new_business(payload)
    created = status == 201 or (
        isinstance(result, dict) and result.get("status") == "accepted"
    )
    return {
        "status_code": status,
        "created": created,
        "result": result,
        "preflight": "passed",
    }


@mcp.tool()
async def submit_enrichment_batch(
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Submit 1-100 sourced enrichment items via POST /enrich/batch.

    Each item requires business_id, field, value, and source. The field must
    exist in config/endpoint_registry.json under batch_fields. Include any
    documented field-specific parameters in the item.
    """
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("items must contain between 1 and 100 objects")

    required = {"business_id", "field", "value", "source"}
    cleaned_items: list[dict[str, Any]] = []

    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Item {index} must be an object")

        missing = required - set(item)
        if missing:
            raise ValueError(
                f"Item {index} missing required keys: "
                f"{', '.join(sorted(missing))}"
            )

        for key in ("business_id", "field", "source"):
            if not isinstance(item[key], str) or not item[key].strip():
                raise ValueError(
                    f"Item {index}: {key} must be a non-empty string"
                )

        if len(item["source"].strip()) < 3:
            raise ValueError(
                f"Item {index}: source must have at least 3 characters"
            )

        field = item["field"].strip()
        if field not in _BATCH_FIELDS:
            raise ValueError(
                f"Item {index}: unsupported batch field {field!r}"
            )

        if item["value"] is None or item["value"] == "":
            raise ValueError(f"Item {index}: value cannot be empty")

        cleaned = dict(item)
        cleaned["business_id"] = item["business_id"].strip()
        cleaned["field"] = field
        cleaned["source"] = item["source"].strip()
        cleaned_items.append(cleaned)

    status, result = await _client().enrich_batch(cleaned_items)
    return {
        "status_code": status,
        "submitted_items": len(cleaned_items),
        "result": result,
        "note": (
            "Inspect each item-level outcome. HTTP success does not mean "
            "every item was accepted."
        ),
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
    """Create a pending-review CSV from sourced candidates; does not write to Graph."""
    if not candidates:
        raise ValueError("Provide at least one enrichment candidate")

    seen: set[tuple[str, str]] = set()
    output = io.StringIO(newline="")
    writer = csv.DictWriter(
        output,
        fieldnames=_CSV_COLUMNS,
        lineterminator="\n",
    )
    writer.writeheader()

    for index, candidate in enumerate(candidates, start=1):
        if candidate.field_name not in _BATCH_FIELDS:
            raise ValueError(
                f"Unsupported field_name {candidate.field_name!r}. "
                "Use a documented batch enrichment field."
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
        "note": "CSV handoff only. No Business Graph write was performed.",
    }


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()

    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "streamable-http":
        # host and port were configured in FastMCP(...) above for SDK v1.
        mcp.run(transport="streamable-http")
    else:
        raise ValueError(
            "MCP_TRANSPORT must be 'stdio' or 'streamable-http'"
        )


if __name__ == "__main__":
    main()
