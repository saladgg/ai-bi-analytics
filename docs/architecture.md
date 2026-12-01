# Architecture

How a request flows through the service, where each piece lives, and the
decisions behind the shape. The audit backlog in
[`todos/01_general_audit_todos.md`](todos/01_general_audit_todos.md) has
the history.

## Request path

```
POST /api/v1/query
  │
  ├─ verify_api_key        api/deps.py         401 on a missing/unknown key
  ├─ rate_limited_client   api/deps.py         429 when the client's window is full
  ├─ SecurityHeaders, RequestId, CORS, BodySizeLimit   core/http_hygiene.py, main.py
  ├─ get_db                api/deps.py         one session per request
  ├─ audited(...)          services/audit.py   one audit row per request, however it ends
  └─ QueryPipeline.run     services/pipeline.py
       ├─ query.scope         SchemaProvider       in-process, TTL'd (SCHEMA_CACHE_TTL_SECONDS),
       │                      AccessPolicy         narrowed to the client (ACCESS_POLICY_FILE)
       ├─ query.cache_lookup  ResultCache          Redis; fails open; hits skip the budget
       ├─ budget check        SpendBudget          daily token caps (before the first LLM call)
       ├─ query.generate_sql  LLMClient            structured output: sql, tables_used, assumptions
       ├─ query.validate      SQLGuard             AST guard; returns the SQL that will run
       ├─ query.execute       QueryExecutor        READ ONLY transaction, EXPLAIN cost gate, page-size cap
       │    └─ rejected by the guard or failed in the database:
       │       back to generate_sql with the error (SELF_CORRECTION_ATTEMPTS)
       └─ query.explain       LLMClient            skipped when the request sets explain=false
```

Each stage is an OpenTelemetry span under the FastAPI request span.
Typed errors (`core/errors.py`) and database/Redis exceptions bubble up to
the handlers in `main.py`, which map them to client-safe JSON.

## Wiring

- **Settings** (`core/config.py`): every tunable is a field on `Settings`,
  read from the environment once. `get_settings()` caches the instance;
  `create_app(cfg)` stores the one it uses on `app.state.settings`, and
  request code reads it from there. Nothing reads `os.environ` directly.
- **Process-wide clients** (`resources.py`): the SQLAlchemy engine, the
  Redis client and the LLM client (each with its own connection pool) and
  the schema cache are built in the lifespan, not at import, and closed on
  shutdown. A failed startup step still closes them.
- **Dependencies** (`api/deps.py`): the route asks for a `QueryPipeline`,
  assembled per request from `get_llm`, `get_schema_provider`,
  `get_result_cache` and the settings. Assembly is a handful of attribute
  reads; the pools behind them are shared.
- **Tests** build the app with `create_app(settings, resources_factory=…)`
  to get SQLite, fakeredis and a fake LLM provider, and swap single pieces
  with `app.dependency_overrides`. Nothing patches import paths.

## LLM layer

`services/llm_client.py` has two levels:

- `ChatProvider`: one chat completion against a vendor. Providers register
  by name (`@register_provider("openai")`) and `LLM_PROVIDER` picks one.
  The OpenAI provider keeps a single SDK client per process, with
  `LLM_TIMEOUT_SECONDS` per attempt and `LLM_MAX_RETRIES` retries (the SDK
  retries connection errors, 408/409/429 and 5xx with backoff).
- `LLMClient`: the tasks. `generate_sql()` asks for JSON against a strict
  schema and parses it (`services/nl_to_sql.py`); a provider without
  structured output can answer with bare SQL, which the parser accepts
  because the guard validates either way. `explain()` sends a bounded
  sample of rows (`services/explanation.py`). Each task has its own model
  and token cap (`LLM_SQL_*`, `LLM_EXPLAIN_*`), and both return token
  usage, which the pipeline logs per query.

To add a provider, implement `complete()` and `close()` and register it:

```python
@register_provider("acme")
class AcmeProvider:
    name = "acme"

    def __init__(self, cfg: Settings) -> None: ...
    def complete(self, *, system, prompt, model, max_tokens, response_format=None) -> Completion: ...
    def close(self) -> None: ...
```

`POST /api/v1/query/next` takes a `next_cursor` instead: `QueryPipeline.page`
verifies it (signature, expiry, client, scope fingerprint), re-checks the
SQL it carries with the guard, and runs the next page as
`SELECT * FROM (<canonical SQL>) AS aibi_page LIMIT n+1 OFFSET m`. There
is no LLM call and no cache. Pages are consistent only when the query
orders its rows, as most paged questions (top-N, lists) do.

## Controls

| Control | Where | Fails |
|---|---|---|
| Audit log | `services/audit.py`; separate engine, INSERT-only role | open: a failed write is logged and counted (`aibi.audit.failures`), and the request still succeeds |
| Token budgets | `services/budget.py`; Redis counters per UTC day | closed when Redis is down, unless `RATE_LIMIT_FAIL_OPEN=true`; recording never fails a request |
| Cost gate | `services/query_executor.py`; `EXPLAIN (FORMAT JSON)` in the READ ONLY transaction | closed: `422 query_too_expensive`, fed back to self-correction |
| Cursors | `services/cursors.py`; HMAC-SHA256 | closed: `422 invalid_cursor` |
| Client scope | `services/access_policy.py`; row filters via `apply_row_filters` | closed: the guard enforces the client's tables and columns; row filters wrap every table reference after the guard |

A request's tokens are recorded even when it fails (they are spent), from
the `RunRecord` the pipeline fills in as it goes. The audit row is
written from the same record.

## Per-client scoping

`AccessPolicy.scope_for` narrows the global scope per client (cached per
client and global fingerprint): tables, extra redactions, and row
filters. The model sees the narrowed description, the guard checks the
narrowed allowlist, and `apply_row_filters` then rewrites every reference
to a filtered table in the checked SQL into
`(SELECT * FROM t WHERE <filter>) AS <alias>`. That covers joins,
subqueries, CTE bodies and set operations. Whether a name refers to a CTE
or a table follows Postgres's scoping (`visible_cte_names`), so a CTE
named like a table can't hide a read of the real one. The guard uses the
same rule for its allowlist.

Values sampled for the schema description are dropped for row-filtered
tables (they were read across all rows). Views are not rewritten, so keep
views over filtered tables out of that client's `tables`.

## What the model sees

The SQL prompt is built from untrusted-data blocks (`services/nl_to_sql.py`):

| Block | From |
|---|---|
| `<schema>` | The query scope: `table(col TYPE, ...)` lines, each followed by `--` notes with the table comment, column comments, the values of low-cardinality text columns, and foreign keys to other in-scope tables |
| `<glossary>`, `<examples>` | `SEMANTIC_CONTEXT_FILE` (loaded at startup; every example must pass the guard) |
| `<previous_sql>`, `<error>` | Only on a self-correction retry: the failed query and the guard's message or the database's own error text |
| `<question>` | The user's question, always last |

Sample values are read on a short-lived read-only connection when the
scope is (re)built, one `SELECT DISTINCT ... LIMIT n+1` per text column;
a column that can't be read (privileges, timeout) is skipped. Database
error text goes to the model on a retry but never to the client, which
still gets the generic message.

## Self-correction

`QueryPipeline._answer` retries when the guard raises `UnsafeSQLError`
or the database raises an error that maps to `query_failed` (an error in
the query). It does not retry timeouts, outages or the database's
read-only refusals: those are not the model's to fix, and a read-only
refusal means the guard was bypassed. `aibi.query.corrections{outcome}`
counts fixed and failed retries, and each query's log line records its
`attempts`.

## Measuring accuracy

[`evals/`](../evals/README.md) scores golden questions on their results.
CI runs it with recorded answers on every PR; the nightly workflow runs it
against the real model. Compare runs with `--self-correction-attempts 0`
or `--no-semantic-context` to see what each feature is worth.

## Caching

| Cache | Where | Key | Invalidation |
|---|---|---|---|
| Query scope | in process | (one per process) | `SCHEMA_CACHE_TTL_SECONDS` (default 300 s) |
| Responses | Redis | normalised question + scope fingerprint + semantic-context fingerprint + SQL model + row cap | `CACHE_TTL_SECONDS` (default 300 s) |

The scope fingerprint hashes everything that changes an answer (schema,
visible columns and types, redactions, comments, foreign keys, sampled
values), so a schema change produces new
keys rather than stale hits. A schema change reaches the prompt and the
guard within one scope TTL.

The scope is **not** shared through Redis on purpose. It is the SQL
guard's table allowlist, and the guard must not depend on anything a Redis
client could write. Introspection costs a few catalog queries once per
TTL per process, so there is little to gain.

A cached answer stored without an explanation (`explain: false`) is
explained on the next request that wants one, and the entry is upgraded:
one LLM call instead of two.

## Decision: a synchronous pipeline on a sized threadpool (PERF-2)

**Context.** A query makes up to two LLM calls (seconds each) plus a
database round trip. The route is a plain `def`, so Starlette runs it in
AnyIO's worker threadpool; the event loop itself never blocks.

**Options.**

1. Fully async: `AsyncOpenAI`, an async route, `redis.asyncio`, and
   `asyncpg` or psycopg 3 async through SQLAlchemy's asyncio extension.
2. Keep the synchronous stack and size the threadpool deliberately.

**Decision: option 2.** Every blocking call releases the GIL while it
waits on I/O, so threads give real concurrency here. Going async would mean
rewriting the executor (`SET TRANSACTION READ ONLY`, `fetchmany`
truncation), the guard's Postgres integration tests, the rate limiter and
the cache, for no change in what one process can serve: throughput is
bounded by the LLM provider's latency and rate limits, not by thread
overhead, and the per-client rate limit (5 requests per minute by default)
keeps concurrency low.

**Sizing.**

- `WORKER_THREADS` (default 40, AnyIO's default) caps concurrent requests
  per process; extra requests queue.
- `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` (default 5 + 10) caps concurrent
  database work. A request checks a connection out only while its query
  runs (the executor rolls back, which returns it), not during the LLM
  calls, so a pool much smaller than the threadpool is normal. When every
  connection is busy, a query waits up to SQLAlchemy's 30 s pool timeout.
- Scale out with more containers (`WEB_CONCURRENCY=1` each) rather than
  more threads; each container has its own pools.
- The worst case for one request is about
  `2 × LLM_TIMEOUT_SECONDS × (LLM_MAX_RETRIES + 1)` plus backoff; lower
  either setting for tighter latency bounds.

**Revisit when** a single process must hold hundreds of concurrent slow
requests (long-polling, streaming answers), or the provider SDK drops
synchronous support.

**Also added:** `explain: false` on the request skips the second LLM call,
for callers that only need the rows.
