"""Rule based index suggestions.

The query is parsed with sqlglot, so aliases and column ownership are handled
properly instead of regexing the SQL text. Suggestions are deliberately
conservative: one composite index per table, equality columns first, then range,
then sort/group columns.
"""

from __future__ import annotations

import re
import sqlite3

import sqlglot
from sqlglot import exp

import db

MAX_COLUMNS = 4
COMPARISONS = (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.In, exp.Between)
RANGE_TYPES = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)

IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _cte_names(tree) -> set[str]:
    return {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}


def _table_aliases(tree) -> dict[str, str]:
    ctes = _cte_names(tree)
    aliases: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        name = table.name
        if not name or name.lower() in ctes:
            continue
        aliases[name.lower()] = name
        if table.alias:
            aliases[table.alias.lower()] = name
    return aliases


def _predicate_columns(condition) -> list[tuple[exp.Column, str]]:
    """Columns from top-level AND conjuncts only.

    Predicates under OR/NOT/subqueries cannot drive a composite index the
    way a plain conjunction can (`status='paid' OR user_id=1` does not make
    (status, user_id) useful), so the walk stops at those nodes instead of
    collecting everything find_all can see.
    """
    found: list[tuple[exp.Column, str]] = []
    stack = [condition]
    while stack:
        node = stack.pop()
        if isinstance(node, exp.Paren):
            stack.append(node.this)
        elif isinstance(node, exp.And):
            stack.append(node.this)
            stack.append(node.expression)
        elif isinstance(node, exp.Between):
            if isinstance(node.this, exp.Column):
                found.append((node.this, "range"))
        elif isinstance(node, COMPARISONS):
            category = "range" if isinstance(node, RANGE_TYPES) else "eq"
            # Both sides can be columns in a join (`a.x = b.y`); both deserve
            # consideration, not just the left one.
            for side in (node.this, node.expression):
                if isinstance(side, exp.Column):
                    found.append((side, category))
        # Anything else (OR, NOT, functions, subqueries): stop descending.
    return found


def _select_aliases(tree) -> set[str]:
    aliases: set[str] = set()
    for projection in tree.expressions or []:
        alias = projection.args.get("alias")
        if alias:
            aliases.add((alias.name if hasattr(alias, "name") else str(alias)).lower())
    return aliases


def _collect(tree) -> tuple[dict[str, dict[str, list[str]]], dict[str, str]]:
    aliases = _table_aliases(tree)
    select_aliases = _select_aliases(tree)
    columns: dict[str, dict[str, list[str]]] = {}

    def bucket(table: str) -> dict[str, list[str]]:
        return columns.setdefault(table, {"eq": [], "range": [], "order": [], "group": []})

    def add(column: exp.Column, category: str) -> None:
        if not column.name or not IDENTIFIER.match(column.name):
            return
        if category in ("order", "group") and not column.table and column.name.lower() in select_aliases:
            # ORDER BY revenue refers to the SELECT alias, not a column;
            # sqlite cannot index it.
            return
        if column.table:
            table = aliases.get(column.table.lower())
            if not table:
                return
        else:
            distinct = set(aliases.values())
            if len(distinct) != 1:
                return
            table = next(iter(distinct))
        target = bucket(table)[category]
        if column.name not in target:
            target.append(column.name)

    where = tree.args.get("where")
    if where is not None:
        for column, category in _predicate_columns(where.this):
            add(column, category)

    for join in tree.args.get("joins") or []:
        on = join.args.get("on")
        if on is None:
            continue
        for column, category in _predicate_columns(on):
            add(column, "eq")

    order = tree.args.get("order")
    if order is not None:
        for ordered in order.expressions:
            column = ordered.this
            if isinstance(column, exp.Column):
                add(column, "order")

    group = tree.args.get("group")
    if group is not None:
        for expression in group.expressions:
            if isinstance(expression, exp.Column):
                add(expression, "group")

    return columns, aliases


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def existing_indexes(conn: sqlite3.Connection) -> dict[str, list[list[str]]]:
    result: dict[str, list[list[str]]] = {}
    for table in db.TABLES:
        indexes = []
        for row in conn.execute(f"PRAGMA index_list({_quote(table)})"):
            columns = [
                info["name"] for info in conn.execute(f"PRAGMA index_info({_quote(row['name'])})")
            ]
            indexes.append([name for name in columns if name])
        result[table] = indexes
    return result


def primary_keys(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """rowid / integer primary key columns never need their own index."""
    result: dict[str, set[str]] = {}
    for table in db.TABLES:
        result[table] = {
            row["name"] for row in conn.execute(f"PRAGMA table_info({_quote(table)})") if row["pk"]
        }
    return result


def _name_for(table: str, columns: list[str]) -> str:
    name = "idx_" + table + "_" + "_".join(columns)
    return name[:60]


def suggest(sql: str, plan: dict | None = None) -> list[dict]:
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(f"could not parse sql: {exc}") from exc

    columns, aliases = _collect(tree)
    if not columns:
        return []

    full_scan_tables = set()
    if plan:
        for node in plan.get("flat", []):
            if node.get("kind") == "scan" and node.get("table"):
                # plan details use the alias, map it back to the real table
                full_scan_tables.add(aliases.get(node["table"].lower(), node["table"]).lower())

    with db.connect(readonly=True) as conn:
        indexes = existing_indexes(conn)
        pks = primary_keys(conn)
        table_columns: dict[str, dict[str, str]] = {}
        for known_table in db.TABLES:
            table_columns[known_table] = {
                row["name"].lower(): row["name"]
                for row in conn.execute(f"PRAGMA table_info({_quote(known_table)})")
            }

    suggestions: list[dict] = []
    for table, groups in columns.items():
        ordered: list[str] = []
        # Equality first, then sort/group (so the index can also satisfy
        # ORDER BY), then the range column last.
        for key in ("eq", "order", "group", "range"):
            for column in groups[key]:
                if column.lower() not in {existing.lower() for existing in ordered}:
                    ordered.append(column)
        if not ordered:
            continue
        # An index whose first column is the rowid alias is redundant.
        pk_lower = {name.lower() for name in pks.get(table, set())}
        ordered = [column for column in ordered if column.lower() not in pk_lower]
        # Drop anything that is not a real column of this table (aliases,
        # expressions), and use the table's own casing for the DDL.
        valid = table_columns.get(table, {})
        ordered = [valid[column.lower()] for column in ordered if column.lower() in valid]
        if not ordered:
            continue
        ordered = ordered[:MAX_COLUMNS]

        # Covered only when an existing index starts with the whole
        # suggestion. An existing index that is merely a prefix of the
        # suggestion (idx(status) for a (status, created_at) suggestion)
        # does not cover it.
        ordered_lower = [column.lower() for column in ordered]
        already_covered = False
        for existing in indexes.get(table, []):
            existing_lower = [name.lower() for name in existing if name]
            if existing_lower[: len(ordered_lower)] == ordered_lower:
                already_covered = True
                break
        if already_covered:
            continue

        ddl = f"CREATE INDEX {_name_for(table, ordered)} ON {table} ({', '.join(ordered)});"

        chosen_lower = {column.lower() for column in ordered}
        eq = [column for column in groups["eq"] if column.lower() in chosen_lower]
        ranges = [column for column in groups["range"] if column.lower() in chosen_lower]
        sorts = [column for column in groups["order"] if column.lower() in chosen_lower]
        groups_used = [column for column in groups["group"] if column.lower() in chosen_lower]

        parts = []
        if eq:
            parts.append("point lookups on " + ", ".join(eq))
        if ranges:
            parts.append("a range filter on " + ", ".join(ranges))
        if sorts:
            parts.append("sorts by " + ", ".join(sorts))
        if groups_used:
            parts.append("houses " + ", ".join(groups_used) + " for grouping")
        reason = f"{table}: index on ({', '.join(ordered)}) covers " + "; ".join(parts) + "."

        if table.lower() in full_scan_tables:
            reason += " The current plan scans this table in full, so the index should be used."
            confidence = "high"
        else:
            confidence = "medium"

        suggestions.append({
            "table": table,
            "columns": ordered,
            "ddl": ddl,
            "reason": reason,
            "confidence": confidence,
            "full_scan": table.lower() in full_scan_tables,
        })

    suggestions.sort(key=lambda s: (not s["full_scan"], -len(s["columns"])))
    return suggestions
