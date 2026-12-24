"""Compose1 Business Graph MCP server.

Uses the existing enrichment.config, enrichment.graph_client, and
config/endpoint_registry.json project modules.
"""
from __future__ import annotations
import csv, io, json, os, sys
from pathlib import Path
from typing import Any, Literal

_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_LOCAL_PATHS = {_SCRIPT_DIR.resolve(), _PROJECT_ROOT.resolve()}
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() not in _LOCAL_PATHS] + [p for p in sys.path if Path(p or ".").resolve() in _LOCAL_PATHS]
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field
sys.path.insert(0, str(_PROJECT_ROOT))
from enrichment.config import Settings
from enrichment.graph_client import GraphClient

_REGISTRY = json.loads((_PROJECT_ROOT / "config" / "endpoint_registry.json").read_text(encoding="utf-8"))
_BATCH_FIELDS = set(_REGISTRY["batch_fields"])
_CSV_COLUMNS = ["proposal_id", "business_id", "business_name", "field_name", "proposed_value", "source_url", "source_type", "confidence", "evidence_note", "review_status", "reviewer_note"]
mcp = FastMCP("business-graph", instructions=(
    "Read and search the Compose1 Business Graph with retrieve_graph_data. "
    "Create genuinely new records with add_new_business after its duplicate preflight. "
    "Add sourced facts to existing records with submit_enrichment_batch. "
    "Use prepare_enrichment_handoff when a pending-review CSV is preferred."
))
_CLIENT: GraphClient | None = None

def _client() -> GraphClient:
    global _CLIENT
    if _CLIENT is None:
        settings = Settings(_env_file=_PROJECT_ROOT / ".env")
        _CLIENT = GraphClient(settings.business_graph_base_url, settings.x_api_key, settings.call_interval_seconds, settings.graph_guide_refresh_hours)
    return _CLIENT

def _checked(params: dict[str, Any], allowed: set[str], operation: str) -> dict[str, Any]:
    extra = sorted(set(params) - allowed)
    if extra:
        raise ValueError(f"Unsupported parameters for {operation}: {', '.join(extra)}")
    return {k: v for k, v in params.items() if v is not None and v != ""}

@mcp.tool()
async def retrieve_graph_data(operation: Literal["business", "search", "free_text_search", "match", "match_batch", "lookup", "lookup_batch", "categories", "random_pincodes", "guide"], parameters: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read/search Graph data. Pass operation-specific fields in parameters."""
    p = parameters or {}; c = _client()
    if operation == "business":
        a = _checked(p, {"business_id"}, operation); bid = a.get("business_id")
        if not isinstance(bid, str) or not bid.strip(): raise ValueError("business_id is required")
        status, data = await c.get_business(bid.strip())
    elif operation == "search":
        allowed = {"name", "pincode", "category", "service", "website", "gstin", "phone", "email", "location", "listed", "page"}
        a = _checked(p, allowed, operation)
        if not {"name", "pincode", "category", "service", "listed"}.intersection(a): raise ValueError("search requires name, pincode, category, service, or listed")
        status, data = await c.search(**a)
    elif operation == "free_text_search":
        a = _checked(p, {"q", "website", "gstin", "phone", "email", "listed", "page"}, operation); q = a.pop("q", None)
        if not isinstance(q, str) or not q.strip(): raise ValueError("q is required")
        status, data = await c.free_text_search(q.strip(), **a)
    elif operation == "match":
        a = _checked(p, {"name", "pincode"}, operation); name = a.get("name")
        if not isinstance(name, str) or not name.strip(): raise ValueError("name is required")
        status, data = await c.match(name.strip(), a.get("pincode"))
    elif operation == "match_batch":
        a = _checked(p, {"items"}, operation); items = a.get("items")
        if not isinstance(items, list): raise ValueError("items must be a list")
        status, data = await c.match_batch(items)
    elif operation == "lookup":
        a = _checked(p, {"phone", "email", "website", "pan", "cin", "gstin"}, operation)
        if len(a) != 1 or not isinstance(next(iter(a.values())), str): raise ValueError("lookup requires exactly one string identifier")
        status, data = await c.lookup(**a)
    elif operation == "lookup_batch":
        a = _checked(p, {"cins", "gstins"}, operation); cins, gstins = a.get("cins", []), a.get("gstins", [])
        if not isinstance(cins, list) or not isinstance(gstins, list): raise ValueError("cins and gstins must be lists")
        status, data = await c.lookup_batch(cins=cins, gstins=gstins)
    elif operation == "categories":
        _checked(p, set(), operation); status, data = await c.categories()
    elif operation == "random_pincodes":
        a = _checked(p, {"count"}, operation); count = a.get("count", 20)
        if not isinstance(count, int) or isinstance(count, bool): raise ValueError("count must be an integer")
        status, data = await c.random_pincodes(count=count)
    else:
        _checked(p, set(), operation); response, version = await c.get_guide(force=True)
        return {"operation": operation, "guide_version": version, "guide": response.text if response is not None else ""}
    return {"operation": operation, "status": status, "data": data}

class NewBusiness(BaseModel):
    """Documented POST /business/new payload."""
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
    found: set[str] = set()
    if isinstance(data, dict):
        for key in ("cins", "gstins"):
            m = data.get(key, {})
            if isinstance(m, dict): found.update(str(v) for v in m.values() if v)
    return sorted(found)

@mcp.tool()
async def add_new_business(business: NewBusiness) -> dict[str, Any]:
    """Create a new Graph business using POST /business/new.

    Checks CIN/GSTIN with POST /lookup/batch when supplied. Without either,
    checks name + pincode using GET /search. Possible matches are returned
    without creating a second record.
    """
    c = _client(); payload = business.model_dump(exclude_none=True, exclude_unset=True)
    payload = {k: v for k, v in payload.items() if v is not None and v != ""}
    cin, gstin = payload.get("cin"), payload.get("gstin")
    if cin or gstin:
        _, lookup = await c.lookup_batch(cins=[cin] if cin else [], gstins=[gstin] if gstin else [])
        ids = _lookup_ids(lookup)
        if ids:
            return {"created": False, "status": "possible_duplicate", "existing_business_ids": ids, "preflight": "CIN/GSTIN lookup", "lookup_result": lookup, "next_step": "Read the existing business and enrich it instead."}
    else:
        _, search = await c.search(name=payload["company_name"], pincode=payload["pincode"])
        matches = search.get("results", []) if isinstance(search, dict) else []
        if matches:
            return {"created": False, "status": "possible_duplicate", "existing_matches": matches, "preflight": "name + pincode search", "next_step": "Inspect the matches and enrich the existing business if it is the same entity."}
    status, result = await c.new_business(payload)
    return {"status_code": status, "created": status == 201 or (isinstance(result, dict) and result.get("status") == "accepted"), "result": result, "preflight": "passed"}

@mcp.tool()
async def submit_enrichment_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Submit 1–100 sourced values for existing businesses via POST /enrich/batch."""
    if not isinstance(items, list) or not 1 <= len(items) <= 100: raise ValueError("items must contain 1–100 objects")
    required = {"business_id", "field", "value", "source"}
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict): raise ValueError(f"Item {i} must be an object")
        missing = required - set(item)
        if missing: raise ValueError(f"Item {i} missing required keys: {', '.join(sorted(missing))}")
        if item["field"] not in _BATCH_FIELDS: raise ValueError(f"Item {i}: unsupported batch field {item['field']!r}")
        if not isinstance(item["source"], str) or len(item["source"].strip()) < 3: raise ValueError(f"Item {i}: source must have at least 3 characters")
    status, result = await _client().enrich_batch(items)
    return {"status_code": status, "result": result, "note": "Check each item-level outcome; HTTP success does not mean every item was accepted."}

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
def prepare_enrichment_handoff(candidates: list[EnrichmentCandidate]) -> dict[str, Any]:
    """Format sourced enrichment candidates as a pending-review CSV; no Graph write."""
    if not candidates: raise ValueError("Provide at least one candidate")
    seen: set[tuple[str, str]] = set(); out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=_CSV_COLUMNS, lineterminator="\n"); writer.writeheader()
    for n, candidate in enumerate(candidates, 1):
        if candidate.field_name not in _BATCH_FIELDS: raise ValueError(f"Unsupported field: {candidate.field_name}")
        key = (candidate.business_id, candidate.field_name)
        if key in seen: raise ValueError(f"Duplicate business_id + field_name: {key}")
        seen.add(key)
        writer.writerow({"proposal_id": f"MCP-{n:04d}", "business_id": candidate.business_id, "business_name": candidate.business_name, "field_name": candidate.field_name, "proposed_value": candidate.proposed_value, "source_url": candidate.source_url, "source_type": candidate.source_type, "confidence": candidate.confidence, "evidence_note": candidate.evidence_note, "review_status": "pending", "reviewer_note": ""})
    return {"status": "pending_review", "rows": len(candidates), "csv_content": out.getvalue(), "note": "CSV handoff only. No Business Graph write was performed."}

def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "stdio": mcp.run(transport="stdio")
    elif transport == "streamable-http": mcp.run(transport="streamable-http", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
    else: raise ValueError("MCP_TRANSPORT must be 'stdio' or 'streamable-http'")

if __name__ == "__main__": main()
