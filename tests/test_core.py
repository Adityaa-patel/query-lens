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


def test_normalize_rejects_comment_glued_and_cte_writes() -> None:
    for sql in (
        "WITH t AS (SELECT 1) DELETE FROM orders",
        "WITH t AS (SELECT 1) REPLACE INTO orders VALUES (1, 1, 'x', 1, 'x')",
        "SELECT * FROM orders DELETE/**/FROM orders",
        "SELECT '--'; DELETE FROM orders; --'",
    ):
        with pytest.raises(HTTPException):
            app.normalize(sql)
    # Comments and literals are still fine when they are just noise.
    assert app.normalize("SELECT /* ; */ id FROM orders")


def test_strip_sql_noise_keeps_tokens_separate() -> None:
    bare = db.strip_sql_noise("DELETE/**/FROM orders WHERE x = '--'")
    assert "DELETEFROM" not in bare
    assert "DELETE FROM" in bare


def test_schema_script_with_create_index_is_accepted() -> None:
    schema = schemadiff.introspect_sql(
        "CREATE TABLE t (a INTEGER); CREATE INDEX idx_t_a ON t(a);"
    )
    assert schema["tables"]["t"]["indexes"][0]["name"] == "idx_t_a"


def test_case_only_rename_is_not_a_drop_and_create() -> None:
    left = schemadiff.introspect_sql("CREATE TABLE Users (Id INTEGER, Name TEXT);")
    right = schemadiff.introspect_sql("CREATE TABLE users (id INTEGER, name TEXT);")
    result = schemadiff.diff(left, right)
    assert result["changes"]["added_tables"] == []
    assert result["changes"]["removed_tables"] == []
    assert not any("DROP TABLE" in stmt["sql"] for stmt in result["migration"]["up"])


def test_pk_order_change_is_detected() -> None:
    left = schemadiff.introspect_sql(
        "CREATE TABLE t (a INTEGER, b INTEGER, PRIMARY KEY (a, b));"
    )
    right = schemadiff.introspect_sql(
        "CREATE TABLE t (a INTEGER, b INTEGER, PRIMARY KEY (b, a));"
    )
    result = schemadiff.diff(left, right)
    assert result["requires_rebuild"]


def test_index_direction_change_is_detected() -> None:
    left = schemadiff.introspect_sql(
        "CREATE TABLE t (a INTEGER); CREATE INDEX i ON t(a);"
    )
    right = schemadiff.introspect_sql(
        "CREATE TABLE t (a INTEGER); CREATE INDEX i ON t(a DESC);"
    )
    result = schemadiff.diff(left, right)
    assert result["changes"]["tables"]
    assert result["changes"]["tables"][0]["added_indexes"]
    assert result["changes"]["tables"][0]["removed_indexes"]


def test_view_difference_warns() -> None:
    left = schemadiff.introspect_sql("CREATE TABLE t (a INTEGER);")
    right = schemadiff.introspect_sql(
        "CREATE TABLE t (a INTEGER); CREATE VIEW v AS SELECT a FROM t;"
    )
    result = schemadiff.diff(left, right)
    assert any("views differ" in warning for warning in result["warnings"])


def test_advisor_ignores_select_aliases(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "alias.db")
    db.init()
    suggestions = advisor.suggest(
        "SELECT status, SUM(total_cents) / 100.0 AS revenue FROM orders "
        "WHERE created_at >= '2026-01-01' GROUP BY status ORDER BY revenue DESC"
    )
    for suggestion in suggestions:
        assert "revenue" not in suggestion["columns"]


def test_advisor_or_predicate_is_not_an_index_recommendation(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "or.db")
    db.init()
    suggestions = advisor.suggest(
        "SELECT * FROM orders WHERE status = 'paid' OR user_id = 1"
    )
    assert all(len(suggestion["columns"]) < 2 for suggestion in suggestions)


def test_advisor_prefix_index_does_not_cover_wider_suggestion(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "cover.db")
    db.init()
    with db.connect() as conn:
        conn.execute("CREATE INDEX idx_status ON orders (status)")
    suggestions = advisor.suggest(
        "SELECT * FROM orders WHERE status = 'paid' AND created_at >= '2020-01-01'"
    )
    orders = [s for s in suggestions if s["table"] == "orders"]
    assert orders
    assert orders[0]["columns"][:2] == ["status", "created_at"]


def test_constant_row_is_not_a_full_scan() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    plan = plans.build_plan(conn, "SELECT 1")
    assert plan["summary"]["full_scans"] == 0
    conn.close()


def test_format_keeps_all_statements() -> None:
    formatted = app._format_sql("SELECT 1; SELECT 2")["sql"]
    assert formatted.count("SELECT") == 2
    assert "1;" in formatted


def test_benchmark_bad_query_is_a_clean_400(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bench.db")
    db.init()
    with pytest.raises(HTTPException) as raised:
        app._execute_benchmark(
            app.BenchIn(sql="SELECT nope FROM orders", ddl="CREATE INDEX idx_x ON orders (status)")
        )
    assert raised.value.status_code == 400
