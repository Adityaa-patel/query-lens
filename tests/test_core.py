import sqlite3

import pytest
from fastapi import HTTPException

import advisor
import app
import db
import plans
import schemadiff


def test_normalize_allows_semicolons_inside_literals() -> None:
    sql = "SELECT id FROM events WHERE payload LIKE '%;%' LIMIT 1"
    assert app.normalize(sql) == sql
    assert app.normalize("SELECT 1 -- ; still one statement") == "SELECT 1 -- ; still one statement"


def test_normalize_blocks_writes_and_multiple_statements() -> None:
    with pytest.raises(HTTPException):
        app.normalize("DELETE FROM orders")
    with pytest.raises(HTTPException):
        app.normalize("SELECT 1; SELECT 2")
    with pytest.raises(HTTPException):
        app.normalize("PRAGMA journal_mode=delete")


def test_plan_building() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, value TEXT)")
    plan = plans.build_plan(conn, "SELECT * FROM t WHERE value = 'x'")
    assert plan["summary"]["steps"] >= 1
    assert plan["flat"][0]["share"] > 0
    conn.close()


def test_schema_script_guard() -> None:
    with pytest.raises(ValueError):
        schemadiff.introspect_sql("ATTACH DATABASE 'escape.db' AS escape;")


def test_schema_diff_warns_about_hidden_table_changes() -> None:
    left = schemadiff.introspect_sql("CREATE TABLE t (id INTEGER);")
    right = schemadiff.introspect_sql("CREATE TABLE t (id INTEGER UNIQUE);")
    result = schemadiff.diff(left, right)
    assert any("table definition changed" in warning for warning in result["warnings"])


def test_advisor_considers_both_sides_of_a_join(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "advisor.db")
    db.init()
    suggestions = advisor.suggest(
        "SELECT u.country, COUNT(*) FROM orders o "
        "JOIN users u ON u.id = o.user_id "
        "WHERE o.status = 'paid' GROUP BY u.country"
    )
    by_table = {suggestion["table"]: suggestion["columns"] for suggestion in suggestions}
    assert "orders" in by_table
    assert "user_id" in by_table["orders"]
