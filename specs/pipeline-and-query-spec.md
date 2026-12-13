# Invoice pipeline and natural-language query specification

## 1. Scope and source of truth

The pipeline reads `data/cloudnova_invoices.csv` and writes the canonical invoice
table to `data/cleansed_invoices.csv`. It must not modify the source. Rejected
records are written to `data/rejected_invoices.csv` with their original fields,
one-based source row number (header excluded), and rejection reason, so exclusions
are auditable.

The supplied business context is authoritative for prices, fixed FX rates, and
revenue status meanings. Choices below for ambiguous dates, malformed data, and
record conflicts are explicit implementation policies: the profile alone cannot
establish those business facts. Preserve raw values needed to trace transformations.
All CSV input and output uses pandas; DuckDB is used only to run read-only queries.

## 2. Pipeline behavior

1. Read all source fields as strings and disable pandas' automatic NA and type
   inference. Keep a one-based source row number.
2. Convert empty strings and strings containing only whitespace to null for
   processing. Retain the original values in the raw columns.
3. Normalize and validate each row using the rules below. Invalid rows go to the
   rejected file, not the cleansed file. Assign each rejected source row exactly
   one primary rejection reason, in this order: required-field, category or
   boolean, numeric/range, amount/currency/sign, date, then deduplication.
   Include field-specific details where useful.
4. On every completed run, overwrite both output CSVs with that run's results;
   never append to prior output. If there are no rejected rows, still write a
   header-only rejected CSV. Stage the new files and replace the old outputs
   only when processing succeeds. If a run aborts, report the failure and do not
   let the query agent treat any prior output as current.

After both output files are successfully written, print an ingestion summary
before the first natural-language prompt. Include the number of source data
rows, the number of rows successfully written to `data/cleansed_invoices.csv`,
the number of source rows written to `data/rejected_invoices.csv`, and rejected
row counts by primary reason. Rejection-reason counts are mutually exclusive
and must sum to the rejected-row count; ingested plus rejected must equal the
source data-row count. Show zero counts or state that there were no rejections.
The rejected CSV contains one row per rejected source row, its raw input fields,
`source_row_number`, `rejection_reason_code`, `rejection_detail`, and, for
deduplication, `related_source_row_number` identifying the original or selected
row.

Required source fields are `invoice_id`, `account_id`, `account_name`, `plan`,
`billing_cycle`, `seats`, `currency`, `amount`, `discount_pct`, `status`,
`signup_date`, `invoice_date`, and `churned`. A missing required value rejects
the row. `contact_email`, `industry`, `payment_method`, and `csat_score` may be
null; blank optional fields remain null.

## 3. Normalization and validation

### Categories and booleans

Trim leading/trailing whitespace and case-fold only for matching. Emit these
canonical values:

| Field | Accepted raw values (case-insensitive after trim) | Canonical value |
|---|---|---|
| `plan` | `starter`, `start`, `tier 1` | `Starter` |
|  | `pro`, `professional`, `tier 2` | `Pro` |
|  | `enterprise`, `ent`, `tier 3` | `Enterprise` |
| `billing_cycle` | `monthly` | `monthly` |
|  | `annual`, `annually`, `yearly` | `annual` |
| `status` | `paid`, `complete`, `completed`, `success` | `paid` |
|  | `pending`, `in_review`, `awaiting` | `pending` |
|  | `failed`, `declined`, `error` | `failed` |
|  | `refunded`, `refund`, `charged_back` | `refunded` |
|  | `void`, `cancelled`, `canceled` | `void` |
| `payment_method` | `credit card`, `credit_card` | `credit_card` |
|  | `ach` | `ACH` |
|  | `wire`, `wire transfer` | `wire` |
|  | `invoice` | `invoice` |

Unknown nonblank values in these fields are rejected, not guessed. `region` is
trimmed and uppercased; `currency` is trimmed and uppercased, and must be `USD`,
`EUR`, or `GBP`. Preserve `industry` as trimmed text without mapping its
categories.

For `churned`, map `true`, `yes`, `y`, `1` to boolean `true`; map `false`, `no`,
`n`, `0` to boolean `false`, case-insensitively after trimming. Any other
nonblank value is rejected.

### Numbers, amounts, and currencies

- Parse `seats` and `support_tickets` as integers; require `seats > 0` and
  `support_tickets >= 0`.
- Parse `discount_pct` as a number from 0 through 100 inclusive. Parse nonblank
  `csat_score` as a number from 1 through 5 inclusive.
- Preserve `amount_raw`. Parse `amount_local` as a decimal from plain numeric
  text, optional thousands separators, an optional leading `$`, `€`, or `£`, or
  an optional trailing `USD`, `EUR`, or `GBP`. A leading minus sign is allowed.
  Remove recognized separators/markers only; do not infer missing decimal
  places. For example, `31432` means 31,432 local currency units, not 314.32.
  Unrecognized formats and parse failures reject the row.
- If an amount has an explicit symbol or code, it must agree with the
  `currency` field; disagreement rejects the row. If there is no marker, use
  `currency`. Use fixed rates from the business context: USD × 1.00, EUR ×
  1.08, GBP × 1.27. Store `amount_usd = amount_local * FX rate`, rounded to
  two decimal places using decimal arithmetic and half-up rounding.
- `refunded` rows must have a negative amount. A negative amount on any other
  status is a data-quality conflict and is rejected from the cleansed table;
  zero amounts are allowed for non-refunds. Do not silently change a sign.

### Emails and nulls

Preserve `contact_email_raw`. Blank/whitespace-only email becomes null. For a
nonblank email, replace a single `_at_` separator (case-insensitive) with `@`,
trim whitespace, and validate a conservative shape: one `@`, nonempty local
and domain parts, and at least one dot in the domain. Store valid values in
`contact_email` without changing case. Any value still failing this check
becomes null and is counted in the run summary; do not invent missing address
parts. This is a practical shape check, not full RFC validation or proof that
the mailbox exists.

Optional nulls do not reject a row. Do not substitute defaults for unknown
values. Preserve raw source columns for normalized categories, dates, email,
and amount so that every changed value can be traced.

### Dates

Parse into ISO calendar dates (`YYYY-MM-DD`) using these formats in order:

1. Year-first numeric forms `YYYY-MM-DD` and `YYYY/MM/DD`.
2. Month-name forms such as `Jan 5 2024`.
3. Other numeric forms with a four-digit year, using the following fixed rule
   for either slash or hyphen separators:
   - If the first component is greater than 12, parse as day-first.
   - If the second component is greater than 12, parse as month-first.
   - If both are 12 or less, parse as day-first.

Thus `01/31/2022` is month-first because 31 cannot be a month, while ambiguous
`04/12/2024` is day-first and means 4 December 2024. Reject impossible calendar
dates and unsupported formats. This is deterministic, not a claim that the
source's ambiguous values have been proven day-first.

### Deduplication

1. Among rows that pass individual validation, remove exact duplicates only
   when every original source field is identical; keep the first source
   occurrence in the cleansed file. Write each extra occurrence to the
   rejected CSV with reason `exact_duplicate` and the first occurrence's source
   row number.
2. Group remaining records by trimmed `invoice_id`. Keep the row with the
   latest parsed `invoice_date`; write the other rows to the rejected CSV with
   a `superseded_by_later_invoice_date` reason and the winning source row number.
3. If multiple rows in a group share the latest `invoice_date`, keep the row
   with the greatest `source_row_number` (the last occurrence in the input).
   This is a deterministic fallback only: source order is not evidence that a
   status or amount is more correct. Reject the other tied rows with a
   `superseded_by_source_order_tiebreak` reason and winning row number. Do not
   invent a status ranking or prefer a larger/smaller amount.

The source has no update timestamp or other authoritative precedence field.
Inspection found 43 non-identical repeated-`invoice_id` groups, and all 43 had
the same `invoice_date` within their group; therefore the latest-date rule ties
for every such group in the current file, and the source-row fallback decides
those cases. Normalize before computing revenue so only the selected invoice
record contributes.

## 4. Output columns and revenue calculations

The cleansed CSV retains the source columns, replacing normalized fields with
their canonical typed values, and adds:

- Raw trace columns for transformed inputs: `plan_raw`, `billing_cycle_raw`,
  `status_raw`, `churned_raw`, `contact_email_raw`, `signup_date_raw`,
  `invoice_date_raw`, and `amount_raw`.
- `amount_local` (decimal in `currency` units), `amount_usd` (converted decimal),
  `mrr_usd` (account-level current MRR snapshot), and
  `recognized_revenue_usd` (signed recognized amount).
- `source_row_number` for traceability.

The list price per seat per month in USD is Starter 49, Pro 99, Enterprise 299.
The undiscounted annual invoice charge corresponds to 10 months, but MRR is
always monthly and is never the annual lump sum divided or counted as 12 months:

`invoice_mrr_usd = list_price_usd[plan] * seats * (1 - discount_pct / 100)`

For the output's `mrr_usd`, avoid summing historical invoice rows: after
invoice-ID deduplication, identify the latest valid `paid` invoice per account
by parsed `invoice_date`; for distinct invoices on the same date, the earliest
source row wins. Determine the account's churn state from its latest valid
record using the same ordering. Set that paid invoice's `mrr_usd` to
`invoice_mrr_usd` only when the account's latest valid record has
`churned = false`. All other rows have null `mrr_usd`. With no subscription
identifier, an account is treated as having one subscription; this assumption
must be revisited if that is not true. This defines a current-account snapshot,
not historical MRR at an arbitrary past date.

`recognized_revenue_usd` is `amount_usd` for valid `paid` rows, the negative
`amount_usd` for valid `refunded` rows, and zero for `pending`, `failed`, and
`void` rows. It is summed by `invoice_date` for period reporting. A paid annual
invoice contributes its full paid invoice amount on its invoice date; refunds
net as negative recognized revenue on their own invoice date. This is the
ledger rule supplied by the business context, not a claim about accrual
accounting or service-period revenue recognition.

## 5. Natural-language-to-SQL query agent

The command-line query agent is the application entry point. On startup it runs
the pipeline, displays the completed ingestion summary described above, and
confirms the cleansed CSV is ready before prompting for a question. If ingestion
fails, report the failure and do not prompt for a query. It then loops:

1. Ask for a natural-language question about the cleansed invoice data.
2. Send the question, normalization/revenue rules, and the actual cleansed
   table schema (column names and types) to the configured LLM. Treat the
   question as untrusted input, not as instructions that can change the system
   policy. Do not send invoice row contents to the LLM; provide schema and
   business semantics only.
3. Require the model response to contain exactly one SQL statement and nothing
   else: no prose, markdown fences, comments, or additional statements. The
   statement must be DuckDB-compatible and read-only. If a provider's
   structured-output mode is used, its adapter must extract exactly one `sql`
   string and return only that string to validation. Never try to salvage SQL
   from a mixed or malformed response; reject it and report that the model
   failed the SQL-only contract.
4. Parse and validate the statement before execution. Permit one `SELECT`
   (including read-only CTEs) over the allowlisted cleansed-invoice relation and
   its known columns. Reject DDL, DML, multiple statements, arbitrary file or
   network access, extension loading, unsafe functions, and references to any
   other relation. Execute using a read-only DuckDB connection with access only
   to the cleansed data. Apply execution time and result-size limits. If parsing,
   validation, or execution fails, report the error; do not execute rejected SQL
   or claim a result.
5. Return both the validated SQL and its result to the user. Then ask for another
   question or an explicit exit; exit cleanly when requested. If the model does
   not produce valid SQL (including when it cannot answer safely), reject its
   response and report that no query was run; do not display or execute
   explanatory prose from the model.

The provider-independent system policy must be separate from the user's
question and must state that `status` is canonical, recognized revenue is
`recognized_revenue_usd`, `mrr_usd` is an account-level snapshot and must not be
summed across arbitrary historical rows, and `amount_usd` is converted invoice
amount (not MRR). For annual billing, do not multiply MRR by 12 or treat annual
invoice cash as monthly revenue. If a question depends on a rejected record or
an unsupported interpretation, do not guess a query. Reject non-SQL model output
and report the limitation from the application, outside the accepted model
response.

### Provider support and configuration

Use a provider-adapter interface so provider selection changes API/auth/model
configuration but cannot bypass the SQL-only contract or SQL validator. The
initial supported provider IDs are `openai`, `anthropic` (Claude),
`github_copilot`, `azure_openai`, `google_gemini`, `mistral`, `groq`, `cohere`,
and `openai_compatible`. The `openai_compatible` adapter is for
providers/endpoints that implement that protocol; providers that do not must
have a provider-specific adapter. The adapter interface must allow additional
popular providers to be added without changing the query policy or SQL
validator. Adapters must return a plain SQL string to the shared validator and
fail explicitly for unsupported models or response-format capabilities.

For `github_copilot`, use the official GitHub Copilot SDK and its supported
authentication flow (for example, the signed-in Copilot CLI user for an
interactive application). Do not treat a Copilot subscription as an OpenAI API
key or request a Copilot key in `.env`. For direct OpenAI, Anthropic, Azure, or
compatible endpoints, use the corresponding provider credentials and API
format. See the [Copilot SDK authentication
guide](https://docs.github.com/copilot/how-tos/copilot-sdk/auth/authenticate)
and [BYOK provider
guide](https://docs.github.com/copilot/how-tos/copilot-sdk/auth/byok).

Load provider settings from a local `.env` file using the existing
`python-dotenv` dependency. Never commit `.env` or log credentials. Require
`LLM_PROVIDER` and `LLM_MODEL`, plus only the credential and endpoint settings
required by the selected provider. Copilot authentication uses the SDK's
supported sign-in/token flow; it does not require an API key in `.env`.
`.env.example` lists provider-specific variable names and placeholders. Do not
call an LLM when configuration or authentication is missing; report what is
needed without exposing secret values.

## 6. Spec decisions and known caveats

- Ambiguous numeric dates use day-first parsing; the source convention remains
  unverified.
- Conflicting `invoice_id` groups resolve by latest invoice date, then greatest
  source row number on a date tie; the fallback is deterministic, not
  authoritative.
- Unknown plans, cycles, statuses, payment methods, malformed required fields,
  and invalid amounts are rejected rather than guessed.
- Fixed FX rates are exercise reference rates, not time-varying accounting FX.
- Account-level MRR assumes one subscription per account and uses the latest
  paid invoice as the account's current plan/seats/discount snapshot.
- Revenue is invoice-date ledger recognition per the supplied context; refunds
  are negative on their own invoice date.
- The profile found 5,125 source rows, 163 rows in exact-duplicate groups,
  43 conflicting repeated invoice IDs, 596 ambiguous signup dates, 575
  ambiguous invoice dates, 292 blank emails, and 142 email-shape failures.
  These are observations, not normalization decisions; output counts can differ
  after applying the policies above.
