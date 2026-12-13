# CloudNova invoice query application

The CLI validates and normalizes `data/cloudnova_invoices.csv`, writes the
canonical table to `data/cleansed_invoices.csv`, and writes rejected source
rows to `data/rejected_invoices.csv`. It then displays a reconciled ingestion
summary and starts an interactive natural-language query loop. The source CSV
is never modified.

See the [architecture overview](./docs/architecture.md) for component
responsibilities, data flow, and query safety boundaries.

## Run

Requires Python 3.12+ and `uv`.

```powershell
uv sync
Copy-Item .env.example .env
# Edit .env and set LLM_PROVIDER, LLM_MODEL, and the selected provider settings.
uv run python -m app
```

The application always runs ingestion before accepting a question. If ingestion
or provider configuration fails, it reports the error and does not run a query.
Type `exit` or `quit` to end the session.

## Providers

Supported `LLM_PROVIDER` values are `openai`, `anthropic`, `github_copilot`,
`azure_openai`, `google_gemini`, `mistral`, `groq`, `cohere`, and
`openai_compatible`. The required environment variables for each provider are
listed in `.env.example`; only credentials for the selected provider are
required.

For `github_copilot`, sign in using a supported GitHub Copilot SDK
authentication flow (for example, the signed-in Copilot CLI user). A Copilot
subscription is not an OpenAI API key; do not put a Copilot token in `.env`.
The other adapters use their provider's API credentials and request format.

Never commit `.env`. The application does not print or log credential values.
Do not place credentials in configured endpoint URLs.

## Data and query policy

CSV processing uses pandas. The pipeline applies the rules in
[`specs/pipeline-and-query-spec.md`](./specs/pipeline-and-query-spec.md),
preserves raw trace columns, writes outputs through staged replacements, and
reports counts by rejection reason. Invalid email shapes become null and are
counted in the summary.

The LLM receives the question, business rules, and the actual cleansed relation
schema, but never invoice rows. Its response is accepted only when DuckDB parses
one `SELECT` statement (optionally with read-only CTEs), relation and function
checks pass, and DuckDB successfully binds it against the cleansed data. The
in-memory DuckDB connection has external file/network access and extension
loading disabled. Execution also has a 10-second timeout, 1,000-row cap, and
1 MB result cap. The application returns the validated SQL with the result.
Questions about plan-attributed churn rates and pending/failed invoice exposure
are refused until the required business definitions are agreed.

## Tests

The deterministic evaluation tests use isolated CSV fixtures and a fake
provider; they do not call an external LLM service. The cases cover E1–E6 from
[`specs/eval-spec.md`](./specs/eval-spec.md), pipeline validation/deduplication,
provider request shapes, and SQL guardrails. Each evaluation identifies its
fixture version and asserts provider/model metadata.

```powershell
uv run python -m unittest discover -v
```