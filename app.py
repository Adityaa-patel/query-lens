"""query-lens - a small sqlite query profiler and index advisor.

Run:
    python run.py
    # or: uvicorn app:app --reload --port 8790
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import sqlglot
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import advisor
import db
import plans
import schemadiff
import seed

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum|truncate|reindex)\b",
    re.IGNORECASE,
)
LITERALS = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)

QUERY_TIMEOUT = float(os.environ.get("QL_QUERY_TIMEOUT", "5"))
BENCH_TIMEOUT = float(os.environ.get("QL_BENCH_TIMEOUT", "20"))

ALLOWED_DDL = re.compile(
    r"^CREATE\s+INDEX\s+[A-Za-z_][A-Za-z0-9_]*\s+ON\s+"
    r"(users|products|orders|order_items|events)\s*"
    r"\([A-Za-z_][A-Za-z0-9_]*(\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*\)$",
    re.IGNORECASE,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    await asyncio.to_thread(seed.ensure_seeded)
    yield


app = FastAPI(title="query-lens", version="0.1.0", lifespan=lifespan)


def _strip_noise(sql: str) -> str:
    """Remove literals and comments before keyword / separator checks."""
    return LITERALS.sub("", COMMENTS.sub("", sql))


def normalize(sql: str) -> str:
    statement = sql.strip().rstrip(";").strip()
    statement = re.sub(r"^explain\s+query\s+plan\s+", "", statement, flags=re.IGNORECASE)
    if not statement:
        raise HTTPException(400, "query is empty")

    bare = _strip_noise(statement).strip()
    if ";" in bare:
        raise HTTPException(400, "run one statement at a time")
    if not re.match(r"^(select|with)\b", bare, re.IGNORECASE):
        raise HTTPException(400, "only SELECT / WITH queries are allowed")
    match = WRITE_KEYWORDS.search(bare)
    if match:
        raise HTTPException(400, f"'{match.group(1)}' is not allowed here")
    return statement


def _arm_timeout(conn: sqlite3.Connection, seconds: float) -> None:
    deadline = time.perf_counter() + seconds

    def handler() -> int:
        return 1 if time.perf_counter() > deadline else 0

    conn.set_progress_handler(handler, 10_000)


def jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        return "base64:" + base64.b64encode(value).decode("ascii")
    return value


class RunIn(BaseModel):
    sql: str
    limit: int = Field(default=200, ge=1, le=1000)


@app.post("/api/run")
async def api_run(payload: RunIn) -> dict[str, Any]:
    statement = normalize(payload.sql)

    with db.connect(readonly=True) as conn:
        _arm_timeout(conn, QUERY_TIMEOUT)
        try:
            plan = plans.build_plan(conn, statement)
        except sqlite3.Error as exc:
            raise HTTPException(400, f"could not explain: {exc}") from exc

        started = time.perf_counter()
        try:
            cursor = conn.execute(statement)
            rows = cursor.fetchmany(payload.limit + 1)
        except sqlite3.Error as exc:
            raise HTTPException(400, str(exc)) from exc
        duration = (time.perf_counter() - started) * 1000
        columns = [description[0] for description in cursor.description or []]

    truncated = len(rows) > payload.limit
    rows = rows[: payload.limit]

    warnings: list[str] = []
    suggestions: list[dict] = []
    try:
        suggestions = advisor.suggest(statement, plan)
    except ValueError as exc:
        warnings.append(str(exc))

    return {
        "columns": columns,
        "rows": [[jsonable(value) for value in row] for row in rows],
        "row_count": len(rows),
        "truncated": truncated,
        "duration_ms": round(duration, 2),
        "plan": plan,
        "suggestions": suggestions,
        "warnings": warnings,
    }


class BenchIn(BaseModel):
    sql: str
    ddl: str


class DiffIn(BaseModel):
    left_sql: str = ""
    right_sql: str = ""


class FormatIn(BaseModel):
    sql: str


def _time_runs(conn: sqlite3.Connection, statement: str, runs: int = 3) -> float:
    conn.execute(statement).fetchmany(1000)  # warm the page cache
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        conn.execute(statement).fetchmany(1000)
        samples.append((time.perf_counter() - started) * 1000)
    samples.sort()
    return samples[len(samples) // 2]


@app.post("/api/benchmark")
async def api_benchmark(payload: BenchIn) -> dict[str, Any]:
    statement = normalize(payload.sql)
    ddl = payload.ddl.strip().rstrip(";").strip()
    if not ALLOWED_DDL.match(ddl):
        raise HTTPException(400, "only CREATE INDEX statements on demo tables are allowed")

    with db.connect(readonly=True) as conn:
        _arm_timeout(conn, BENCH_TIMEOUT)
        before_ms = _time_runs(conn, statement)
        before_plan = plans.build_plan(conn, statement)

    # DDL inside an explicit transaction, then rolled back, so nothing persists.
    conn = db.connect(autocommit=True)
    _arm_timeout(conn, BENCH_TIMEOUT)
    try:
        conn.execute("BEGIN")
        conn.execute(ddl)
        after_ms = _time_runs(conn, statement)
        after_plan = plans.build_plan(conn, statement)
    except sqlite3.Error as exc:
        raise HTTPException(400, f"index test failed: {exc}") from exc
    finally:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()

    speedup = (before_ms / after_ms) if after_ms > 0 else 0
    return {
        "before_ms": round(before_ms, 2),
        "after_ms": round(after_ms, 2),
        "speedup": round(speedup, 2),
        "before_plan": before_plan,
        "after_plan": after_plan,
    }


@app.post("/api/format")
async def api_format(payload: FormatIn) -> dict[str, Any]:
    try:
        statements = sqlglot.transpile(payload.sql, read="sqlite", write="sqlite", pretty=True)
    except sqlglot.errors.SqlglotError as exc:
        raise HTTPException(400, f"could not format: {exc}") from exc
    if not statements:
        raise HTTPException(400, "nothing to format")
    return {"sql": statements[0]}


@app.get("/api/schema")
async def api_schema() -> dict[str, Any]:
    tables = await asyncio.to_thread(db.schema_snapshot)
    with db.connect(readonly=True) as conn:
        version = conn.execute("SELECT sqlite_version()").fetchone()[0]
    return {
        "tables": tables,
        "sqlite": version,
        "database": db.DB_PATH.name,
        "size_bytes": db.DB_PATH.stat().st_size if db.DB_PATH.exists() else 0,
    }


@app.get("/api/schema/ddl")
async def api_schema_ddl() -> dict[str, Any]:
    return {"ddl": await asyncio.to_thread(schemadiff.current_ddl)}


@app.post("/api/schema/diff")
async def api_schema_diff(payload: DiffIn) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(schemadiff.compare, payload.left_sql, payload.right_sql)
    except (sqlite3.Error, ValueError) as exc:
        raise HTTPException(400, f"could not read that schema: {exc}") from exc


@app.post("/api/reset")
async def api_reset() -> dict[str, Any]:
    counts = await asyncio.to_thread(seed.reset)
    return {"ok": True, "counts": counts}


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    return {"ok": True, "seeded": db.is_seeded()}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
