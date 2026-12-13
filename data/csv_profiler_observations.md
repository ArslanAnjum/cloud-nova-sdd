## Observed facts

Profiled all 5,125 rows in `cloudnova_invoices.csv` against the supplied `business context`. There are 19 columns and no duplicate headers. Blank means empty or whitespace-only; distinct counts exclude blanks.

| Column | Likely kind | Nonblank distinct | Blank | Checks / observations |
|---|---|---:|---:|---|
| `invoice_id` | Invoice identifier | 5,000 | 0 | 249 rows have a repeated ID |
| `account_id` | Account identifier | 3,815 | 0 | 2,359 rows have a repeated ID |
| `account_name` | Name/text | 200 | 0 | 976 account IDs have multiple raw names |
| `contact_email` | Email-like text | 40 | 292 | 142 fail a simple email-shape check |
| `region` | Category | 4 | 0 | No trim/case variants detected |
| `industry` | Category | 10 | 422 | Values: Travel 494, Manufacturing 490, Education 487, Healthcare 485, Retail 482, Gaming 478, Media 459, Energy 452, Logistics 442, Fintech 434 |
| `plan` | Category | 18 | 0 | 1,023 values have edge whitespace; 3 trim/case variant groups |
| `billing_cycle` | Category | 6 | 0 | Monthly 1,251; monthly 1,241; Annual 687; annual 684; annually 636; yearly 626 |
| `seats` | Integer-like count | 8 | 0 | Parsed range 1–250; all positive integers |
| `currency` | Category | 3 | 0 | USD 3,559; EUR 1,080; GBP 486 |
| `amount` | Amount string | 1,244 | 0 | See amount profile below |
| `discount_pct` | Percentage | 5 | 0 | Range 0–25; all within 0–100 |
| `status` | Category | 25 | 0 | 5 trim/case variant groups; 0 values outside the supplied status dictionary after case-folding |
| `payment_method` | Category | 7 | 637 | ACH 672; credit_card 662; Wire Transfer 649; ach 641; invoice 639; Credit Card 625; wire 600 |
| `signup_date` | Date | 3,147 | 0 | 596 ambiguous numeric values; no unparseable nonblank values under the checks below |
| `invoice_date` | Date | 3,528 | 0 | 575 ambiguous numeric values; no unparseable nonblank values under the checks below |
| `churned` | Boolean-like category | 10 | 0 | All 10 observed values match listed boolean variants |
| `csat_score` | Bounded score | 5 | 623 | Range 1–5; all in range |
| `support_tickets` | Integer-like count | 6 | 0 | Range 0–8; all nonnegative integers |

Categorical values are shown as raw values, not normalized. For example, `plan`’s most frequent values include `starter` (458), ` Starter ` (444), `Starter` (426), `Tier 1` (408), `STARTER` (406), `Start` (403), and `Professional` (282); eight additional raw values were omitted from the bounded display. `status` has 25 raw values; its most frequent include `completed` (600), `Complete` (590), `paid` (590), `Paid` (586), `PAID` (586), and `success` (564). `churned` values and counts: `0` 875, `N` 837, `FALSE` 818, `false` 817, `No` 788, `TRUE` 211, `Yes` 208, `1` 206, `Y` 187, `true` 178.

### Duplicates, dates, and amounts

- **Duplicates:** 163 rows belong to exact-duplicate groups (82 extra occurrences). There are 124 repeated `invoice_id`s, covering 249 rows (125 extra occurrences); 43 IDs have conflicting rows. A bounded example: `INV-100630` differs by `status` (`Complete` vs `void`). No precedence is inferred.
- **Dates:** Formats observed include ISO `YYYY-MM-DD`, `YYYY/MM/DD`, month names, numeric slash dates, and numeric hyphen dates. Examples such as `04/12/2024` and `02-03-2022` are ambiguous under day/month versus month/day interpretations. Ranges from only unambiguous parsed values: signup `2021-01-01`–`2024-11-01`; invoice `2021-01-19`–`2027-07-23`. No unambiguously parsed row had signup after invoice.
- **Amounts:** 3,341 plain numeric strings, 1,263 symbol-prefixed strings, and 521 currency-code-suffixed strings; examples include `52920.00`, `$4,900.00`, and `4,165.00 USD`. The diagnostic parse found no failures, 4,829 positive values, 296 negative, and no zero values. There were 3,341 amounts without a currency marker; no marker/currency-column disagreements were detected where a marker was present. Inferred range was `-747500.00` to `949325.00`. Integer-looking values such as `31432` were not scaled.
- **Status/sign:** No refunded status had a nonnegative inferred amount. Two non-refund statuses had negative amounts: `completed` / `-1960.00` and `success` / `-29900.00`.
- **Other checks:** No numeric parse failures or range violations for seats, discount, CSAT, or support tickets. The email check flags values such as `billing_at_massive.com`; it is a simple shape check, not full RFC validation.

## Possible interpretations and unresolved decisions

Observed variants may reflect casing, whitespace, alternate labels, or disagreements between sources; the data alone does not establish which values should be treated as equivalent. Resolve date interpretation rules, canonical plan/billing/status/payment/churn mappings, duplicate precedence, handling for malformed or blank fields and invalid amounts, integer-looking amount semantics, and whether account names can legitimately change. These are spec decisions, not conclusions from this profile.

**Validation:** `uv run python profile_csv.py` completed successfully using pandas in the existing `uv` environment. The temporary script was removed afterward. The source CSV was not modified; the worktree is clean.