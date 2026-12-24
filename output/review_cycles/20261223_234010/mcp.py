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
