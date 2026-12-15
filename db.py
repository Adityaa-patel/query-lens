"""sqlite plumbing for query-lens.

The demo database is intentionally under-indexed: only primary keys exist. That
is what makes the advisor and the before/after benchmark interesting.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.environ.get("QL_DB", Path(__file__).with_name("demo.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    email      TEXT NOT NULL,
    country    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    category    TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    status      TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    id         INTEGER PRIMARY KEY,
    order_id   INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    quantity   INTEGER NOT NULL,
    unit_cents INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

TABLES = ["users", "products", "orders", "order_items", "events"]


class Connection(sqlite3.Connection):
    """Close the handle when a `with` block ends, not just commit."""

    def __exit__(self, *exc_info):
        try:
            return super().__exit__(*exc_info)
        finally:
            self.close()


def connect(*, readonly: bool = False, autocommit: bool = False, guard: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(
        DB_PATH,
        timeout=10,
        isolation_level=None if autocommit else "",
        factory=Connection,
    )
    conn.row_factory = sqlite3.Row
    if readonly:
        conn.execute("PRAGMA query_only=1")
        if guard:
            conn.set_authorizer(_readonly_authorizer)
    return conn


_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)  # type: ignore[attr-defined]

# Functions that reach outside the database. They are unavailable in a stock
# CPython build today, but deny them by name so a different build cannot
# turn a read-only connection into filesystem access.
BLOCKED_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}


def function_blocked(action, arg2) -> bool:  # type: ignore[no-untyped-def]
    return action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in BLOCKED_FUNCTIONS


def _readonly_authorizer(action, arg1, arg2, dbname, trigger):  # type: ignore[no-untyped-def]
    """Second line of defence for user SQL: even if validation misses something,
    this connection cannot attach databases, write, or run pragmas."""
    if function_blocked(action, arg2):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def strip_sql_noise(sql: str) -> str:
    """Replace literals, quoted identifiers and comments with single spaces.

    One left-to-right pass, so a `--` inside a string stays a string and a
    `/**/` between keywords becomes a separator instead of gluing tokens
    together (`DELETE/**/FROM` must not become `DELETEFROM`).
    """
    out: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in ("'", '"', "`"):
            index += 1
            while index < length:
                if sql[index] == char:
                    if index + 1 < length and sql[index + 1] == char:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            out.append(" ")
        elif char == "[":
            end = sql.find("]", index + 1)
            index = length if end == -1 else end + 1
            out.append(" ")
        elif sql.startswith("--", index):
            end = sql.find("\n", index)
            index = length if end == -1 else end
            out.append(" ")
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = length if end == -1 else end + 2
            out.append(" ")
        else:
            out.append(char)
            index += 1
    return "".join(out)


def init() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


def is_seeded() -> bool:
    if not DB_PATH.exists():
        return False
    try:
        with connect(readonly=True) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()
            return row["n"] > 0
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "no such table" in message:
            return False
        # A locked or corrupt file is not "empty"; let startup fail loudly
        # instead of deleting whatever is there.
        raise


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def row_count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0]


def schema_snapshot() -> list[dict]:
    """Tables, columns and indexes for the sidebar."""
    with connect(readonly=True) as conn:
        tables = []
        for table in TABLES:
            columns = [
                {"name": row["name"], "type": row["type"], "pk": bool(row["pk"])}
                for row in conn.execute(f"PRAGMA table_info({_quote(table)})")
            ]
            indexes = []
            for index in conn.execute(f"PRAGMA index_list({_quote(table)})"):
                columns_in_index = [
                    info["name"] for info in conn.execute(f"PRAGMA index_info({_quote(index['name'])})")
                ]
                indexes.append({"name": index["name"], "columns": columns_in_index})
            tables.append({
                "name": table,
                "rows": row_count(conn, table),
                "columns": columns,
                "indexes": indexes,
            })
        return tables
