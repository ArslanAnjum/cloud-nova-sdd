# Architecture

## Overview

CloudNova is a command-line application with two stages: a deterministic pandas
invoice pipeline, followed by an interactive natural-language query loop. The
pipeline runs before provider configuration or user prompting. The canonical
and rejected CSVs are generated outputs; the source CSV is read-only.

```mermaid
flowchart LR
    U[User] --> A[app.py]
    A --> Q[query.run_application]
    Q --> P[pipeline.run_pipeline]
    S[(cloudnova_invoices.csv)] --> P
    P --> C[(cleansed_invoices.csv)]
    P --> R[(rejected_invoices.csv)]
    Q -->|question + system policy + schema| L[Provider adapter]
    E[.env configuration] --> L
    L -->|plain SQL| G[sql_guard]
    C -->|pandas DataFrame registration| D[(In-memory DuckDB)]
    G -->|parse, allowlist, bind| D
    D -->|validated result| Q
    Q --> U
```

## Components

| Component | Responsibility |
|---|---|
| [`app.py`](../app.py) | Repository-root module entry point for `uv run python -m app`. |
| [`src/cloud_nova_sdd/__init__.py`](../src/cloud_nova_sdd/__init__.py) | Exposes the package CLI entry point. |
| [`src/cloud_nova_sdd/pipeline.py`](../src/cloud_nova_sdd/pipeline.py) | Reads source fields as strings with pandas; normalizes, validates, rejects, deduplicates, calculates revenue/MRR, and writes both outputs. |
| [`src/cloud_nova_sdd/query.py`](../src/cloud_nova_sdd/query.py) | Coordinates ingestion, provider configuration, prompt construction, guarded execution, result display, and the interactive loop. |
| [`src/cloud_nova_sdd/providers.py`](../src/cloud_nova_sdd/providers.py) | Loads provider settings and implements the provider-neutral SQL interface and provider-specific request/response adapters. |
| [`src/cloud_nova_sdd/sql_guard.py`](../src/cloud_nova_sdd/sql_guard.py) | Enforces the SQL-only contract, relation/function restrictions, and DuckDB binding before execution. |

The pipeline and business rules are specified in
[`specs/pipeline-and-query-spec.md`](../specs/pipeline-and-query-spec.md).
Acceptance scenarios are in [`specs/eval-spec.md`](../specs/eval-spec.md).

## Ingestion and data flow

1. `run_application` invokes the pipeline against
   `data/cloudnova_invoices.csv`. The pipeline reads every column as text and
   retains source row numbers.
2. Row processing applies the specification's rejection precedence:
   required fields, categories/booleans, numeric ranges, amount/currency/sign,
   dates, then deduplication. Rejected rows keep their original input fields
   and include a reason code and details.
3. Accepted rows receive canonical values, raw trace columns, USD conversions,
   recognized revenue, and account-level MRR. Exact duplicates keep their
   first occurrence; repeated invoice IDs use the specified date and source
   order rules.
4. Both output CSVs are written to staging files in the destination directory.
   The outputs are replaced only after processing and staging succeed; backups
   allow restoration if replacement fails. The application does not proceed to
   querying when ingestion fails, so a previous output is never treated as
   current.
5. After successful replacement, the CLI prints source, cleansed, and rejected
   counts and rejection counts by reason. The counts must reconcile to the
   source row count. The rejected output is still written with headers when it
   has no rows.
6. The query stage reads the cleansed CSV through pandas, converts the typed
   columns, and registers the resulting DataFrame as the `cleansed_invoices`
   relation in an in-memory DuckDB connection.

Generated invoice outputs are excluded from version control. Neither pipeline
stage mutates the source CSV.

## Query lifecycle

1. The application loads `.env` settings after ingestion. `LLM_PROVIDER` and
   `LLM_MODEL` are required; only the selected provider's credentials and
   endpoint settings are checked. Configuration errors stop the application
   before the query prompt.
2. The system policy is built from business semantics and the actual
   `cleansed_invoices` schema (`DESCRIBE`). The provider receives the policy as
   system context and the user's question separately. It never receives invoice
   row contents.
3. The application refuses the specified plan-attributed churn and
   pending/failed exposure questions before contacting the provider, because
   their metric definitions are unresolved.
4. A provider adapter returns only a plain response string. The shared guard
   requires one DuckDB `SELECT` (optionally with read-only CTEs), rejects
   comments, writes, non-allowlisted functions/relations, and unsupported SQL
   forms, then asks DuckDB to bind the statement against the registered data.
   Unknown columns and invalid SQL fail binding and are not executed.
5. The in-memory connection disables external file/network access and extension
   autoloading/installation. Accepted queries run with a 10-second execution
   timeout, a 1,000-row cap, and a 1 MB serialized-result cap. The CLI displays
   the validated SQL and result; rejected SQL and model prose are not displayed
   as query results.

### SQL validation boundary

DuckDB's built-in parser exposes statement types and binding errors, but not a
full public SQL AST. The implementation therefore combines DuckDB statement
parsing/binding with a conservative tokenizer that checks functions, relation
references, and forbidden keywords. This is not a general-purpose SQL parser;
changes to supported SQL forms should be covered by guardrail tests. The
in-memory DuckDB connection cannot be opened with `read_only=True`; instead,
the application executes only statements accepted by the shared `SELECT`-only
guard, with external access and extension loading disabled. Do not treat this
as permission to add write-capable SQL or broaden the function/relation
allowlists without re-evaluating the boundary.

## Provider boundary and configuration

The provider interface is independent of the query policy and SQL guard. The
initial provider IDs are `openai`, `anthropic`, `github_copilot`,
`azure_openai`, `google_gemini`, `mistral`, `groq`, `cohere`, and
`openai_compatible`. The REST adapters use provider-specific payload and
response shapes; the GitHub Copilot adapter uses the official Copilot SDK and
its signed-in-user authentication path. A Copilot subscription is not an API
key and does not belong in `.env`.

Provider credentials are held only in environment configuration. They are not
included in prompts or logs. Provider failures, unsupported response shapes,
and missing settings stop the affected request without exposing secret values.
See [`.env.example`](../.env.example) and the [run/configuration guide](../README.md#run).

## Running and testing

From the repository root, configure `.env` and run:

```powershell
uv run python -m app
```

The deterministic tests use isolated CSV fixtures and a fake provider. Run
them with:

```powershell
uv run python -m unittest discover -v
```
