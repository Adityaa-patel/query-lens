"""Schema diff and migration generation.

A "schema" here is whatever sqlite can introspect: an in-memory database built
from a DDL script, or the live demo database. Comparing the two produces a
list of changes plus an ordered UP/DOWN script.

SQLite cannot change a column type in place, so those changes are reported as
warnings with a rebuild note instead of pretending an ALTER would work.

Names are matched case-insensitively throughout: sqlite identifiers are
case-insensitive, so `Users` -> `users` is a rename of nothing, not a drop
plus a create (which would generate a migration that destroys the table).
"""

from __future__ import annotations

import re
import sqlite3
import time

import db

USER_TABLE = re.compile(r"^sqlite_", re.IGNORECASE)
BLOCKED_DDL = re.compile(
    r"\b(attach|detach|pragma|vacuum|load_extension|reindex|analyze)\b",
    re.IGNORECASE,
)
DDL_TIMEOUT_SECONDS = 5.0


def _safe_ddl(ddl: str) -> None:
    """The schema is built in memory, but ATTACH/VACUUM can still touch disk."""
    bare = db.strip_sql_noise(ddl)
    match = BLOCKED_DDL.search(bare)
    if match:
        raise ValueError(f"'{match.group(1)}' is not allowed in a schema script")


_DDL_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER,
    sqlite3.SQLITE_CREATE_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_DROP_TRIGGER,
    sqlite3.SQLITE_ALTER_TABLE,
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_SAVEPOINT,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _DDL_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)  # type: ignore[attr-defined]
if hasattr(sqlite3, "SQLITE_REINDEX"):
    # Fired internally by CREATE INDEX itself; without it every indexed
    # schema script is rejected as "not authorized".
    _DDL_ACTIONS.add(sqlite3.SQLITE_REINDEX)  # type: ignore[attr-defined]


def _ddl_authorizer(action, arg1, arg2, dbname, trigger):  # type: ignore[no-untyped-def]
    if db.function_blocked(action, arg2):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _DDL_ACTIONS else sqlite3.SQLITE_DENY


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _introspect(conn: sqlite3.Connection) -> dict:
    """Tables keyed by lower-cased name, plus view/trigger name lists."""
    tables: dict[str, dict] = {}

    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL"
    ).fetchall()
    for row in rows:
        name = row["name"]
        if USER_TABLE.match(name):
            continue

        columns = []
        for info in conn.execute(f"PRAGMA table_info({_quote(name)})"):
            columns.append({
                "name": info["name"],
                "type": (info["type"] or "").upper(),
                "notnull": bool(info["notnull"]),
                "default": info["dflt_value"],
                "pk": info["pk"],
            })

        indexes = []
        constraint_columns: set[str] = set()
        for index in conn.execute(f"PRAGMA index_list({_quote(name)})"):
            index_name = index["name"]
            columns_in_index = [
                info["name"] for info in conn.execute(f"PRAGMA index_info({_quote(index_name)})")
            ]
            origin = index["origin"] if "origin" in index.keys() else "c"
            if origin in ("u", "pk"):
                # UNIQUE / PRIMARY KEY autoindex: the constraint lives in the
                # CREATE TABLE text, but remember which columns carry it so
                # ADD COLUMN can warn (sqlite cannot add one in place).
                constraint_columns.update(col.lower() for col in columns_in_index if col)
            index_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
                (index_name,),
            ).fetchone()
            if index_sql is None or not index_sql["sql"]:
                # automatic index for a UNIQUE/PK constraint; its definition is
                # part of the table statement, so skip it here.
                continue
            xinfo = [
                (
                    (info["name"] or "").lower(),
                    int(info["desc"] or 0),
                    (info["coll"] or "").lower(),
                )
                for info in conn.execute(f"PRAGMA index_xinfo({_quote(index_name)})")
                if info["key"]
            ]
            partial = bool(index["partial"]) if "partial" in index.keys() else False
            indexes.append({
                "name": index_name,
                "columns": columns_in_index,
                "unique": bool(index["unique"]),
                "partial": partial,
                "xinfo": xinfo,
                "sql": index_sql["sql"],
            })

        tables[name.lower()] = {
            "name": name,
            "sql": row["sql"],
            "columns": columns,
            "indexes": indexes,
            "constraint_columns": sorted(constraint_columns),
        }

    def names(kind: str) -> list[str]:
        return [
            found["name"]
            for found in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%' ORDER BY name",
                (kind,),
            )
        ]

    return {"tables": tables, "views": names("view"), "triggers": names("trigger")}


def introspect_sql(ddl: str) -> dict:
    _safe_ddl(ddl)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.set_authorizer(_ddl_authorizer)
    deadline = time.perf_counter() + DDL_TIMEOUT_SECONDS

    def handler() -> int:
        return 1 if time.perf_counter() > deadline else 0

    conn.set_progress_handler(handler, 10_000)
    try:
        conn.executescript(ddl)
        conn.set_authorizer(None)
        return _introspect(conn)
    finally:
        conn.close()


def introspect_current() -> dict:
    with db.connect(readonly=True) as conn:
        return _introspect(conn)


def current_ddl() -> str:
    """Re-create script for the live database, minus sqlite internals."""
    with db.connect(readonly=True) as conn:
        rows = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY type = 'table' DESC, name"
        ).fetchall()
    return ";\n\n".join(row["sql"] for row in rows) + ";\n"


def _column_definition(column: dict) -> str:
    parts = [_quote(column["name"])]
    if column["type"]:
        parts.append(column["type"])
    if column["notnull"]:
        parts.append("NOT NULL")
    if column["default"] is not None:
        parts.append("DEFAULT " + column["default"])
    return " ".join(parts)


def _norm_type(declared: str) -> str:
    """Affinity-level comparison: VARCHAR(10) and VARCHAR(20) are the same
    type to sqlite, and so are `DOUBLE  PRECISION` and `DOUBLE PRECISION`."""
    without_size = re.sub(r"\(.*?\)", "", (declared or "").upper())
    return re.sub(r"\s+", " ", without_size).strip()


def _norm_default(value) -> str:  # type: ignore[no-untyped-def]
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    text = re.sub(r'"([^"]*)"', r"'\1'", text)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return text


def _signature(index: dict) -> tuple:
    """Full index identity: uniqueness, partial-ness, and per-column
    direction/collation. Two indexes that differ only in DESC or a WHERE
    clause used to compare equal and their diff silently vanished."""
    xinfo = index.get("xinfo")
    if xinfo:
        columns = tuple(xinfo)
    else:
        columns = tuple((str(name).lower(), 0, "") for name in index["columns"])
    return (bool(index.get("unique")), bool(index.get("partial")), columns)


def _index_lookup(table: dict) -> dict[tuple, list[dict]]:
    lookup: dict[tuple, list[dict]] = {}
    for index in table["indexes"]:
        lookup.setdefault(_signature(index), []).append(index)
    return lookup


def _unwrap(schema: dict) -> tuple[dict[str, dict], list[str], list[str]]:
    if "tables" in schema:
        return schema["tables"], schema.get("views", []), schema.get("triggers", [])
    return schema, [], []


def diff(left: dict, right: dict) -> dict:
    left_tables, left_views, left_triggers = _unwrap(left)
    right_tables, right_views, right_triggers = _unwrap(right)

    added_keys = [key for key in right_tables if key not in left_tables]
    removed_keys = [key for key in left_tables if key not in right_tables]
    shared_keys = [key for key in left_tables if key in right_tables]

    changes = {
        "added_tables": [right_tables[key]["name"] for key in added_keys],
        "removed_tables": [left_tables[key]["name"] for key in removed_keys],
        "tables": [],
    }
    up: list[dict] = []
    down: list[dict] = []
    warnings: list[str] = []
    rebuilds: list[str] = []

    for key in added_keys:
        table = right_tables[key]
        name = table["name"]
        create = table["sql"].strip().rstrip(";")
        if re.match(r"CREATE TABLE\s+IF NOT EXISTS", create, re.IGNORECASE):
            statement = create
        else:
            statement = re.sub(r"^CREATE TABLE", "CREATE TABLE IF NOT EXISTS", create, count=1, flags=re.IGNORECASE)
        up.append({"sql": statement + ";", "destructive": False, "note": "new table"})
        for index in table["indexes"]:
            up.append({"sql": index["sql"].strip().rstrip(";") + ";", "destructive": False, "note": "new index"})
        down.insert(0, {"sql": f"DROP TABLE IF EXISTS {_quote(name)};", "destructive": True, "note": "rollback new table"})

    for key in removed_keys:
        table = left_tables[key]
        name = table["name"]
        up.append({"sql": f"DROP TABLE IF EXISTS {_quote(name)};", "destructive": True, "note": "table removed"})
        warnings.append(f"table {name} is dropped; its data is lost")
        recreate = [{"sql": table["sql"].strip().rstrip(";") + ";", "destructive": False, "note": "recreate table"}]
        recreate += [
            {"sql": index["sql"].strip().rstrip(";") + ";", "destructive": False, "note": "recreate index"}
            for index in table["indexes"]
        ]
        down[0:0] = recreate

    for key in shared_keys:
        left_table = left_tables[key]
        right_table = right_tables[key]
        name = right_table["name"]
        left_columns = {column["name"].lower(): column for column in left_table["columns"]}
        right_columns = {column["name"].lower(): column for column in right_table["columns"]}

        added_columns = [
            column for column in right_table["columns"] if column["name"].lower() not in left_columns
        ]
        removed_columns = [
            column for column in left_table["columns"] if column["name"].lower() not in right_columns
        ]
        changed_columns = []

        for column in right_table["columns"]:
            before = left_columns.get(column["name"].lower())
            if before is None:
                continue
            differences = []
            if _norm_type(before["type"]) != _norm_type(column["type"]):
                differences.append(f"type {before['type'] or '?'} -> {column['type'] or '?'}")
            if before["notnull"] != column["notnull"]:
                differences.append("nullability changed")
            if _norm_default(before["default"]) != _norm_default(column["default"]):
                differences.append(f"default {before['default']} -> {column['default']}")
            if before["pk"] != column["pk"]:
                # pk is the 1-based position in the key: PRIMARY KEY(a,b)
                # becoming PRIMARY KEY(b,a) must show up here.
                differences.append("primary key changed")
            if differences:
                changed_columns.append({"name": column["name"], "differences": differences})

        left_indexes = _index_lookup(left_table)
        right_indexes = _index_lookup(right_table)
        added_indexes: list[dict] = []
        removed_indexes: list[dict] = []
        for signature, group in right_indexes.items():
            extra = group[len(left_indexes.get(signature, [])):]
            added_indexes.extend(extra)
        for signature, group in left_indexes.items():
            extra = group[len(right_indexes.get(signature, [])):]
            removed_indexes.extend(extra)

        def _norm_sql(sql: str | None) -> str:
            return re.sub(r"\s+", " ", (sql or "")).strip().rstrip(";").upper()

        definition_changed = _norm_sql(left_table["sql"]) != _norm_sql(right_table["sql"])
        if definition_changed and not (
            added_columns or removed_columns or changed_columns or added_indexes or removed_indexes
        ):
            warnings.append(
                f"{name}: table definition changed (constraints, collation or options) but "
                "columns and indexes look the same; review the CREATE TABLE by hand"
            )

        if added_columns or removed_columns or changed_columns or added_indexes or removed_indexes:
            changes["tables"].append({
                "name": name,
                "added_columns": [
                    {"name": column["name"], "type": column["type"], "notnull": column["notnull"]}
                    for column in added_columns
                ],
                "removed_columns": [column["name"] for column in removed_columns],
                "changed_columns": changed_columns,
                "added_indexes": [
                    {"name": index["name"], "columns": index["columns"]} for index in added_indexes
                ],
                "removed_indexes": [
                    {"name": index["name"], "columns": index["columns"]} for index in removed_indexes
                ],
            })

        table_up: list[dict] = []
        table_down: list[dict] = []

        # Drop indexes before columns, otherwise sqlite refuses the drop.
        for index in removed_indexes:
            table_up.append({
                "sql": f"DROP INDEX IF EXISTS {_quote(index['name'])};",
                "destructive": False,
                "note": f'drop index {index["name"]}',
            })

        for column in removed_columns:
            table_up.append({
                "sql": f"ALTER TABLE {_quote(name)} DROP COLUMN {_quote(column['name'])};",
                "destructive": True,
                "note": f'drop column {column["name"]}',
            })
            warnings.append(f'{name}.{column["name"]} is dropped; its data is lost')

        constraint_columns = {col.lower() for col in right_table.get("constraint_columns", [])}
        for column in added_columns:
            if column["notnull"] and column["default"] is None:
                warnings.append(
                    f'{name}.{column["name"]}: NOT NULL without a default cannot be added to a non-empty table'
                )
            if column["name"].lower() in constraint_columns:
                # ADD COLUMN cannot carry a UNIQUE/PK constraint, so the
                # generated script silently loses it. Say so.
                rebuilds.append(f'{name}.{column["name"]}: UNIQUE/PRIMARY KEY constraint')
            table_up.append({
                "sql": f"ALTER TABLE {_quote(name)} ADD COLUMN {_column_definition(column)};",
                "destructive": False,
                "note": f'add column {column["name"]}',
            })

        for index in added_indexes:
            table_up.append({
                "sql": index["sql"].strip().rstrip(";") + ";",
                "destructive": False,
                "note": f'add index {index["name"]}',
            })

        # DOWN is the reverse of UP, in the reverse order.
        for index in added_indexes:
            table_down.append({
                "sql": f"DROP INDEX IF EXISTS {_quote(index['name'])};",
                "destructive": False,
                "note": f'rollback index {index["name"]}',
            })
        for column in added_columns:
            table_down.append({
                "sql": f"ALTER TABLE {_quote(name)} DROP COLUMN {_quote(column['name'])};",
                "destructive": True,
                "note": f'rollback column {column["name"]}',
            })
        for column in removed_columns:
            table_down.append({
                "sql": f"ALTER TABLE {_quote(name)} ADD COLUMN {_column_definition(column)};",
                "destructive": False,
                "note": f'restore column {column["name"]}',
            })
        for index in removed_indexes:
            table_down.append({
                "sql": index["sql"].strip().rstrip(";") + ";",
                "destructive": False,
                "note": f'restore index {index["name"]}',
            })

        up.extend(table_up)
        down[0:0] = table_down

        for column in changed_columns:
            rebuilds.append(
                f'{name}.{column["name"]}: ' + ", ".join(column["differences"])
            )

    if set(left_views) != set(right_views):
        warnings.append(
            "views differ "
            f"(added: {sorted(set(right_views) - set(left_views)) or 'none'}; "
            f"removed: {sorted(set(left_views) - set(right_views)) or 'none'}); "
            "this diff covers tables only, review views by hand"
        )
    if set(left_triggers) != set(right_triggers):
        warnings.append(
            "triggers differ "
            f"(added: {sorted(set(right_triggers) - set(left_triggers)) or 'none'}; "
            f"removed: {sorted(set(left_triggers) - set(right_triggers)) or 'none'}); "
            "this diff covers tables only, review triggers by hand"
        )

    if rebuilds:
        warnings.append(
            "SQLite cannot change these in place; a table rebuild (create new table, copy rows, rename) is required: "
            + "; ".join(rebuilds)
        )

    return {
        "changes": changes,
        "migration": {"up": up, "down": down},
        "warnings": warnings,
        "destructive_count": sum(1 for statement in up if statement["destructive"]),
        "requires_rebuild": rebuilds,
    }


def compare(left_ddl: str | None, right_ddl: str | None) -> dict:
    left = introspect_current() if not left_ddl or not left_ddl.strip() else introspect_sql(left_ddl)
    right = introspect_current() if not right_ddl or not right_ddl.strip() else introspect_sql(right_ddl)
    result = diff(left, right)
    result["left_tables"] = sorted(table["name"] for table in _unwrap(left)[0].values())
    result["right_tables"] = sorted(table["name"] for table in _unwrap(right)[0].values())
    return result
