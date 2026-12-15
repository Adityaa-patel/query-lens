"""Turn sqlite's EXPLAIN QUERY PLAN output into a tree with rough weights.

SQLite does not expose per-node timings, so the widths in the report are a
heuristic based on the plan shape (a full scan costs more than a seek). The
wall-clock number next to the plan is the real measurement.
"""

from __future__ import annotations

import re
import sqlite3

TABLE_RE = re.compile(r"(?:SCAN|SEARCH)\s+([A-Za-z_][\w]*)", re.IGNORECASE)

WEIGHTS = {
    "scan": 8.0,
    "scan_index": 3.0,
    "search": 1.5,
    "sort": 3.0,
    "temp": 2.0,
    "subquery": 1.5,
    "step": 1.0,
}


def classify(detail: str) -> tuple[str, list[str]]:
    lowered = detail.lower()
    warnings: list[str] = []

    if "constant row" in lowered:
        # `SCAN CONSTANT ROW` is sqlite fabricating one row (SELECT 1),
        # not a table scan.
        return "step", warnings

    if lowered.startswith("scan"):
        if "using index" in lowered or "using covering index" in lowered:
            return "scan_index", warnings
        warnings.append("full table scan")
        return "scan", warnings

    if lowered.startswith("search"):
        return "search", warnings

    if "use temp b-tree" in lowered:
        warnings.append("sorts with a temporary b-tree")
        return "sort", warnings

    if "materialize" in lowered or "co-routine" in lowered:
        return "temp", warnings

    if "subquery" in lowered:
        return "subquery", warnings

    return "step", warnings


def build_plan(conn: sqlite3.Connection, sql: str) -> dict:
    statement = sql.strip().rstrip(";")
    rows = conn.execute("EXPLAIN QUERY PLAN " + statement).fetchall()

    nodes: dict[int, dict] = {}
    for row in rows:
        kind, warnings = classify(row["detail"])
        nodes[row["id"]] = {
            "id": row["id"],
            "parent": row["parent"],
            "detail": row["detail"],
            "kind": kind,
            "warnings": warnings,
            "table": (TABLE_RE.search(row["detail"]).group(1) if TABLE_RE.search(row["detail"]) else None),
            "children": [],
        }

    roots: list[dict] = []
    for node in nodes.values():
        parent = nodes.get(node["parent"])
        if parent is not None:
            parent["children"].append(node)
        else:
            roots.append(node)

    def annotate(node: dict, depth: int) -> dict:
        weight = WEIGHTS.get(node["kind"], 1.0)
        return {
            "id": node["id"],
            "depth": depth,
            "detail": node["detail"],
            "kind": node["kind"],
            "table": node["table"],
            "warnings": node["warnings"],
            "weight": weight,
            "children": [annotate(child, depth + 1) for child in node["children"]],
        }

    tree = [annotate(root, 0) for root in roots]

    flat: list[dict] = []

    def flatten(node: dict) -> None:
        flat.append(node)
        for child in node["children"]:
            flatten(child)

    for root in tree:
        flatten(root)

    total = sum(node["weight"] for node in flat) or 1.0
    for node in flat:
        node["share"] = round(node["weight"] / total * 100, 1)

    full_scans = sum(1 for node in flat if node["kind"] == "scan")
    uses_index = any(node["kind"] in ("search", "scan_index") for node in flat)

    return {
        "tree": tree,
        "flat": flat,
        "summary": {
            "steps": len(flat),
            "full_scans": full_scans,
            "uses_index": uses_index,
            "has_temp_btree": any("sorts with" in w for node in flat for w in node["warnings"]),
        },
    }
