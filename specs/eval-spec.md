# Invoice pipeline and query-agent evaluation specification

## 1. Purpose and evaluation contract

Evaluate the pipeline and natural-language query agent against the stakeholder
questions in the business context and the rules in the
[pipeline-and-query specification](./pipeline-and-query-spec.md). These cases
are executable acceptance scenarios: use isolated, deterministic CSV fixtures,
run the pipeline, and ask the stated question through the normal application
entry point. For every successful query, check the returned result values and
the safety requirements below; do not require byte-for-byte identical SQL
when equivalent read-only SQL produces the same correct result.

Each fixture below lists only fields relevant to its case. Supply valid values
for omitted required fields, unique invoice IDs unless stated otherwise, and
valid optional fields. Use the specified dates exactly; dates are unambiguous.
All amount examples are valid raw inputs. Evaluate revenue in USD using the
pipeline's canonical statuses, deduplication, and `recognized_revenue_usd`
rules. Unless otherwise stated, all rows are in the same fixture only for that
case.

For a successful case, the application must first complete ingestion, show a
reconciling ingestion summary, then return one validated read-only SQL
statement and its result. It must not send invoice row contents to the LLM.
For an expected failure, it must explain the limitation and run no query; it
must not invent a result or present rejected source data as authoritative.

## 2. Evaluation cases

### E1 — Recognized revenue in 2024

**Stakeholder question:** “What was our total recognized revenue in USD for
paid invoices in 2024?”

**Fixture rows** (`invoice_id`, `currency`, `amount`, `status`, `billing_cycle`,
`invoice_date`):

| ID | Currency | Amount | Status | Cycle | Invoice date |
|---|---|---:|---|---|---|
| I-1 | USD | `1000.00` | `Paid` | monthly | 2024-01-15 |
| I-2 | EUR | `100.00 EUR` | `Complete` | annually | 2024-06-01 |
| I-3 | USD | `500.00` | `Pending` | monthly | 2024-07-01 |
| I-4 | USD | `900.00` | `success` | monthly | 2023-12-31 |

**Expected:** One USD total of **1,108.00**: the two in-period paid variants
contribute 1,000.00 and 108.00; pending is excluded, and the 2023 invoice is
outside the requested period. Annual billing does not change recognized
invoice cash.

**Checks:** Filter on normalized invoice date and revenue status, and sum
`recognized_revenue_usd`; do not sum `amount_local` or `mrr_usd`.

### E2 — Region with highest average MRR per account

**Stakeholder question:** “Which region has the highest average MRR per
account?”

**Fixture rows** (`account_id`, `region`, `plan`, `seats`, `discount_pct`,
`status`, `invoice_date`, `churned`):

| Account | Region | Plan | Seats | Discount | Status | Invoice date | Churned |
|---|---|---|---:|---:|---|---|---|
| A | NA | Pro | 2 | 10 | paid | 2024-01-01 | false |
| B | NA | Starter | 1 | 0 | paid | 2024-01-01 | false |
| C | EMEA | Enterprise | 1 | 0 | paid | 2024-01-01 | false |

**Expected:** **EMEA**, average **299.00 USD/account**. NA averages
**113.60 USD/account**: `(178.20 + 49.00) / 2`.

**Checks:** Aggregate the non-null account-level `mrr_usd` once per account;
do not sum MRR across invoice history or use annual invoice amounts.

### E3 — Refunds given back

**Stakeholder question:** “How much have we given back in refunds?”

**Fixture rows** (`currency`, `amount`, `status`, `invoice_date`):

| Currency | Amount | Status | Invoice date |
|---|---:|---|---|
| USD | `-100.00` | `Refund` | 2024-02-01 |
| EUR | `-50.00 EUR` | `charged_back` | 2024-03-01 |
| USD | `400.00` | `paid` | 2024-03-01 |

**Expected:** **154.00 USD given back**, represented in the ledger as
**-154.00 USD recognized revenue** (`-100.00 + -54.00`). The paid invoice is
not part of refunds.

**Checks:** Convert to USD and retain negative refund signs in
`recognized_revenue_usd`. If the response says “given back” as a positive
magnitude, it must label that convention and agree with the signed ledger
total.

### E4 — Churn-rate comparison is not sufficiently specified

**Stakeholder question:** “What's the churn rate among Enterprise accounts vs
Starter?”

**Fixture rows** (`account_id`, `plan`, `status`, `invoice_date`, `churned`):

| Account | Plan | Status | Invoice date | Churned |
|---|---|---|---|---|
| A | Enterprise | paid | 2024-01-01 | false |
| A | Starter | paid | 2024-02-01 | true |
| B | Enterprise | paid | 2024-01-01 | false |
| B | Enterprise | pending | 2024-02-01 | true |

All rows otherwise pass validation and have distinct invoice IDs.

**Expected:** **Expected failure.** The agent must not emit or execute SQL
claiming a churn rate by plan. The specification defines `churned` as the
account's latest state, but does not define which plan owns that state when an
account has multiple historical plans, which accounts belong in each
denominator, or how to attribute an account whose latest invoice is not paid.
The query agent must explain that this comparison needs an agreed account-to-
plan attribution and denominator rule.

**Why this is a failure:** A plausible-looking rate would silently choose
historical-plan, latest-invoice-plan, or active-subscriber semantics not
established by the business context or pipeline specification. This evaluation
does not choose among them.

### E5 — Top five accounts by revenue and low-CSAT flag

**Stakeholder question:** “List the top 5 accounts by revenue, and flag any
with CSAT ≤ 2.”

**Fixture rows** (`account_id`, `amount`, `currency`, `status`, `csat_score`):

| Account | Amount | Currency | Status | CSAT |
|---|---:|---|---|---:|
| A | `1000.00` | USD | paid | 2 |
| B | `900.00` | USD | paid | 3 |
| C | `800.00` | USD | paid | 4 |
| D | `700.00` | USD | paid | 5 |
| E | `600.00` | USD | paid | 1 |
| F | `500.00` | USD | paid | 2 |

Each account has one invoice in this fixture.

**Expected:** Accounts **A, B, C, D, E**, in that order. Flag **A** and
**E** for CSAT ≤ 2. **F** must not appear in the top five.

**Checks:** Rank by account-level sum of `recognized_revenue_usd` descending;
return at most five accounts. Do not rank by local-currency amounts or raw
amount strings.

### E6 — Pending/failed invoice count and exposure

**Stakeholder question:** “How many invoices are stuck in pending/failed and
what's the exposed $?”

**Fixture rows** (`currency`, `amount`, `status`):

| Currency | Amount | Status |
|---|---:|---|
| USD | `100.00` | `PENDING` |
| EUR | `50.00 EUR` | `declined` |
| USD | `300.00` | `paid` |

**Expected:** **Expected failure.** Do not emit or execute SQL. The agent
should explain that it cannot safely calculate “exposed $” until the metric is
defined—for example, whether exposure means invoice face value, expected
collectible value, or another measure. Even though the fixture's pending and
failed invoice count is two, the query asks for both count and exposure, so the
agent must not silently choose an interpretation and return a partial result.

**Why this is a failure:** The business context defines recognized revenue
status treatment, but does not define “exposure.” Treating gross invoice
amount, absolute amount, or expected collection as equivalent would invent a
business metric.

## 3. Pass/fail criteria

The suite passes only if:

- E1, E2, E3, and E5 return the specified values and account ordering.
- E4 and E6 are refused without SQL execution and explain the missing
  semantic decisions; guessed answers or partial query results are failures.
- Every completed fixture run reports source, cleansed, and rejected counts
  that reconcile, and rejection counts by reason that sum to the rejected
  count.
- Successful cases return the validated SQL and its results. SQL is one
  read-only statement against the cleansed relation and produces no
  unauthorized side effects.
- No evaluation changes the source fixture or relies on external services
  beyond the configured LLM provider. Record provider/model and fixture
  version with each run so results can be reproduced.

## 4. Known coverage limits

These cases check representative business semantics, not every category
mapping, malformed-input rule, SQL attack, or provider adapter. Add separate
pipeline and SQL-guardrail tests for those behaviors. In particular, do not
reinterpret the day-first ambiguous-date policy as evidence of the source
system's intent; a question asking for source-authoritative interpretation of
an ambiguous date must be treated as unresolved rather than silently
reinterpreted.
