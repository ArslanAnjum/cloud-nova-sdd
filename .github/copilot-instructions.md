# Copilot instructions

- Treat repository specs as the source of truth. If a spec is missing or ambiguous, ask rather than inventing requirements.
- Use `uv` for project commands and dependency management; run the app with `uv run python -m app`.
- Use pandas for CSV input and output.
- Use DuckDB only for read-only SQL queries.
- Keep the solution minimal. Do not add a web frontend, Docker, unnecessary frameworks, or gold-plating.
- Validate changes with the relevant checks using `uv run`.
