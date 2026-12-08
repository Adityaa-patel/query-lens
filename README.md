# query-lens

A local workbench for looking at how SQLite actually runs your query: the query
plan, the rows it scanned, and which index would have helped. There is a button
that creates a candidate index in a throwaway transaction and runs the query
again, so the before/after numbers are measured rather than guessed.

The fourth tab diffs two schemas and writes an ordered UP/DOWN migration script.

It comes with a demo database so there is something slow to look at on the first
launch.

Everything runs against one SQLite file, including the rolled-back index test
and the in-memory schema comparison.

## Run it

```bash
python -m venv .venv
.venv\Scripts\activate           # windows: .venv\Scripts\activate
pip install -r requirements.txt
python run.py
```

Open http://127.0.0.1:8790.

Queries are stopped after 5 seconds (`QL_QUERY_TIMEOUT`) and benchmark runs after
20 seconds (`QL_BENCH_TIMEOUT`), so a runaway recursive CTE returns an error
instead of pinning the server.

The first start builds `demo.db` (about 200k rows) and takes a few seconds.
Docker works too:

```bash
docker compose up --build
```

Compose publishes on localhost only; there is no auth, so widen the binding
deliberately if you need LAN access.

## The demo database

| table | rows | notes |
| --- | ---: | --- |
| users | 8,000 | country, signup date |
| products | 800 | category, price |
| orders | 40,000 | user_id, status, total, created_at |
| order_items | 90,000 | order_id, product_id, quantity |
| events | 60,000 | user_id, kind, json payload |

Only primary keys exist. Every foreign key, status and date column is
unindexed, which is what gives the planner something to complain about.

`reset demo db` in the header drops the rows and regenerates them with the same
seed.

## The tabs

**Results** runs the query (capped at 200 rows) and shows the wall-clock time.
The `CSV` button downloads whatever the last run returned, and double-clicking a
cell copies it.

**Plan** renders `EXPLAIN QUERY PLAN` as an indented tree with a weight bar per
step. SQLite does not expose per-node timings, so the bar widths are a heuristic
based on the plan shape; the millisecond number is real. `copy plan` writes the
tree as plain text.

**Advisor** parses the query with sqlglot and proposes one composite index per
table: equality columns first, then range, then sort/group columns. Primary key
columns are skipped. Each card has a `Test in sandbox` button.

The sandbox opens a connection, `BEGIN`, creates the index, runs the query three
times, takes the median, and rolls back. Nothing is persisted.

**Schema diff** takes two DDL scripts (or one script and the live database, if
you leave a side empty) and reports added, removed and changed tables, columns
and indexes. It then writes an UP script and a DOWN script in the right order:
indexes are dropped before their columns, and new tables are created before
their indexes.

SQLite cannot change a column type in place, so those differences show up as
warnings asking for a table rebuild rather than a fake `ALTER`. If a table
definition changed in a way the diff cannot see (a `UNIQUE`, `CHECK`, FK or
collation), it says so instead of claiming the schemas are identical. Schema
scripts are executed in memory with `ATTACH`, `PRAGMA`, `VACUUM` and similar
file-touching statements rejected.

## Measured examples

From a run on the demo database (times vary with the machine and page cache):

| query | before | after | result |
| --- | ---: | ---: | --- |
| `WHERE user_id = 1234 ORDER BY created_at DESC LIMIT 20` | 2.75 ms | 0.02 ms | 142× faster |
| `WHERE kind = 'checkout' AND created_at > '2026-05-01'` | 21.2 ms | 0.59 ms | 36× faster |
| `WHERE created_at >= '2026-01-01' GROUP BY status` | 13.0 ms | 110.3 ms | 8.5× slower |

The third one is not a bug in the benchmark. The advisor proposes
`(created_at, status)`, the planner uses it, and then has to chase rows in the
index to group them. A sequential scan was cheaper. The UI shows the regression
instead of hiding it. Treat the suggestions as a starting point, not an answer.

## API

| method | path | |
| --- | --- | --- |
| `POST` | `/api/run` | `{sql}` returns rows, timing, plan, suggestions |
| `POST` | `/api/format` | pretty-print a query with sqlglot |
| `POST` | `/api/benchmark` | `{sql, ddl}` runs the index-in-sandbox test |
| `GET` | `/api/schema` | tables, columns, indexes, sqlite version |
| `GET` | `/api/schema/ddl` | the live schema as a create script |
| `POST` | `/api/schema/diff` | `{left_sql, right_sql}` → changes + migration |
| `POST` | `/api/reset` | regenerate the demo database |

Only `SELECT` / `WITH` statements are accepted, and the query connection is
opened with `PRAGMA query_only`.

## Layout

```
app.py       routes and query validation
db.py        sqlite connection handling and schema snapshot
seed.py      demo data generator
plans.py     EXPLAIN QUERY PLAN -> tree with weights
advisor.py   sqlglot analysis -> CREATE INDEX suggestions
schemadiff.py introspect two schemas, diff, generate UP/DOWN
static/      the UI, no build step
```

## Security

There is no login. It binds localhost by default and compose publishes on
localhost only. If you expose it, put it behind a reverse proxy with TLS and
auth.

User SQL runs on a read-only connection with a keyword check, `PRAGMA
query_only`, and an authorizer that allows reads only. Queries stop after 5
seconds (`QL_QUERY_TIMEOUT`) and benchmarks after 20 (`QL_BENCH_TIMEOUT`).
Schema scripts reject `ATTACH`, `PRAGMA`, `VACUUM`, and similar statements, and
run with a DDL-only authorizer. Benchmark and reset share a lock so two writers
cannot hit the same SQLite file at once.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

## Not built yet

- PostgreSQL. The plan parser is SQLite-only; `EXPLAIN (ANALYZE, BUFFERS,
  FORMAT JSON)` returns a different shape and needs its own renderer.
- Execution stats per plan node. SQLite does not provide them, which is why the
  bars are estimated.
- Saved queries beyond the browser's localStorage history.
- Automatic table rebuilds for column type changes. The diff detects them but
  only prints instructions.
