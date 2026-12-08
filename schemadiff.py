"""Schema diff and migration generation.

A "schema" here is whatever sqlite can introspect: an in-memory database built
from a DDL script, or the live demo database. Comparing the two produces a
list of changes plus an ordered UP/DOWN script.

SQLite cannot change a column type in place, so those changes are reported as
warnings with a rebuild note instead of pretending an ALTER would work.
"""

from __future__ import annotations

import re
import sqlite3

import db

USER_TABLE = re.compile(r"^sqlite_", re.IGNORECASE)
BLOCKED_DDL = re.compile(
    r"\b(attach|detach|pragma|vacuum|load_extension|reindex|analyze)\b",
    re.IGNORECASE,
)
DDL_NOISE = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*|/\*.*?\*/", re.DOTALL)


def _safe_ddl(ddl: str) -> None:
    """The schema is built in memory, but ATTACH/VACUUM can still touch disk."""
    bare = DDL_NOISE.sub("", ddl)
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


def _ddl_authorizer(action, arg1, arg2, dbname, trigger):  # type: ignore[no-untyped-def]
    return sqlite3.SQLITE_OK if action in _DDL_ACTIONS else sqlite3.SQLITE_DENY


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _introspect(conn: sqlite3.Connection) -> dict[str, dict]:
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
        for index in conn.execute(f"PRAGMA index_list({_quote(name)})"):
            index_name = index["name"]
            index_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
                (index_name,),
            ).fetchone()
            if index_sql is None or not index_sql["sql"]:
                # automatic index for a UNIQUE/PK constraint; its definition is
                # part of the table statement, so skip it here.
                continue
            columns_in_index = [
                info["name"] for info in conn.execute(f"PRAGMA index_info({_quote(index_name)})")
            ]
            indexes.append({
                "name": index_name,
                "columns": columns_in_index,
                "unique": bool(index["unique"]),
                "sql": index_sql["sql"],
            })

        tables[name] = {"name": name, "sql": row["sql"], "columns": columns, "indexes": indexes}

    return tables


def introspect_sql(ddl: str) -> dict[str, dict]:
    _safe_ddl(ddl)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.set_authorizer(_ddl_authorizer)
    try:
        conn.executescript(ddl)
        conn.set_authorizer(None)
        return _introspect(conn)
    finally:
        conn.close()


def introspect_current() -> dict[str, dict]:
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


def _signature(index: dict) -> tuple:
    return (bool(index["unique"]), tuple(index["columns"]))


def _index_lookup(table: dict) -> dict[tuple, dict]:
    return {_signature(index): index for index in table["indexes"]}


def diff(left: dict[str, dict], right: dict[str, dict]) -> dict:
    added_tables = [name for name in right if name not in left]
    removed_tables = [name for name in left if name not in right]
    shared = [name for name in left if name in right]

    changes = {"added_tables": added_tables, "removed_tables": removed_tables, "tables": []}
    up: list[dict] = []
    down: list[dict] = []
    warnings: list[str] = []
    rebuilds: list[str] = []

    for name in added_tables:
        table = right[name]
        create = table["sql"].strip().rstrip(";")
        if re.match(r"CREATE TABLE\s+IF NOT EXISTS", create, re.IGNORECASE):
            statement = create
        else:
            statement = re.sub(r"^CREATE TABLE", "CREATE TABLE IF NOT EXISTS", create, count=1, flags=re.IGNORECASE)
        up.append({"sql": statement + ";", "destructive": False, "note": "new table"})
        for index in table["indexes"]:
            up.append({"sql": index["sql"].strip().rstrip(";") + ";", "destructive": False, "note": "new index"})
        down.insert(0, {"sql": f"DROP TABLE IF EXISTS {_quote(name)};", "destructive": True, "note": "rollback new table"})

    for name in removed_tables:
        table = left[name]
        up.append({"sql": f"DROP TABLE IF EXISTS {_quote(name)};", "destructive": True, "note": "table removed"})
        warnings.append(f"table {name} is dropped; its data is lost")
        recreate = [{"sql": table["sql"].strip().rstrip(";") + ";", "destructive": False, "note": "recreate table"}]
        recreate += [
            {"sql": index["sql"].strip().rstrip(";") + ";", "destructive": False, "note": "recreate index"}
            for index in table["indexes"]
        ]
        down[0:0] = recreate

    for name in shared:
        left_table = left[name]
        right_table = right[name]
        left_columns = {column["name"]: column for column in left_table["columns"]}
        right_columns = {column["name"]: column for column in right_table["columns"]}

        added_columns = [column for column in right_table["columns"] if column["name"] not in left_columns]
        removed_columns = [column for column in left_table["columns"] if column["name"] not in right_columns]
        changed_columns = []

        for column in right_table["columns"]:
            if column["name"] not in left_columns:
                continue
            before = left_columns[column["name"]]
            differences = []
            if before["type"] != column["type"]:
                differences.append(f"type {before['type'] or '?'} -> {column['type'] or '?'}")
            if before["notnull"] != column["notnull"]:
                differences.append("nullability changed")
            if (before["default"] or "") != (column["default"] or ""):
                differences.append(f"default {before['default']} -> {column['default']}")
            if bool(before["pk"]) != bool(column["pk"]):
                differences.append("primary key changed")
            if differences:
                changed_columns.append({"name": column["name"], "differences": differences})

        left_indexes = _index_lookup(left_table)
        right_indexes = _index_lookup(right_table)
        added_indexes = [index for signature, index in right_indexes.items() if signature not in left_indexes]
        removed_indexes = [index for signature, index in left_indexes.items() if signature not in right_indexes]

        definition_changed = (left_table["sql"] or "").strip() != (right_table["sql"] or "").strip()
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

        for column in added_columns:
            if column["notnull"] and column["default"] is None:
                warnings.append(
                    f'{name}.{column["name"]}: NOT NULL without a default cannot be added to a non-empty table'
                )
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
    result["left_tables"] = sorted(left)
    result["right_tables"] = sorted(right)
    return result
