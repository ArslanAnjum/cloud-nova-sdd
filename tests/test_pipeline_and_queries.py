from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from cloud_nova_sdd.pipeline import (
    REJECTION_CODES,
    PipelineError,
    PipelineResult,
    run_pipeline,
)
from cloud_nova_sdd.query import (
    QueryExecutionError,
    _load_cleansed_frame,
    ask_query,
    execute_readonly_query,
    run_application,
)
from cloud_nova_sdd.sql_guard import SQLPolicyError, validate_sql


FIXTURE_VERSION = "eval-spec-v1"
FIXTURE_FIELDS = [
    "invoice_id",
    "account_id",
    "account_name",
    "contact_email",
    "region",
    "industry",
    "plan",
    "billing_cycle",
    "seats",
    "currency",
    "amount",
    "discount_pct",
    "status",
    "payment_method",
    "signup_date",
    "invoice_date",
    "churned",
    "csat_score",
    "support_tickets",
]

EVAL_SQL = {
    "E1": (
        "SELECT ROUND(SUM(recognized_revenue_usd), 2) AS total_usd "
        "FROM cleansed_invoices WHERE status = 'paid' "
        "AND invoice_date >= DATE '2024-01-01' "
        "AND invoice_date < DATE '2025-01-01'"
    ),
    "E2": (
        "WITH account_mrr AS ("
        "SELECT account_id, region, MAX(mrr_usd) AS mrr_usd "
        "FROM cleansed_invoices WHERE mrr_usd IS NOT NULL "
        "GROUP BY account_id, region) "
        "SELECT region, ROUND(AVG(mrr_usd), 2) AS avg_mrr_usd "
        "FROM account_mrr GROUP BY region "
        "ORDER BY avg_mrr_usd DESC LIMIT 1"
    ),
    "E3": (
        "SELECT ROUND(SUM(recognized_revenue_usd), 2) AS refunded_usd "
        "FROM cleansed_invoices WHERE status = 'refunded'"
    ),
    "E5": (
        "WITH account_revenue AS ("
        "SELECT account_id, SUM(recognized_revenue_usd) AS revenue, "
        "MAX(csat_score) AS csat_score "
        "FROM cleansed_invoices GROUP BY account_id) "
        "SELECT account_id, revenue, csat_score, csat_score <= 2 AS low_csat "
        "FROM account_revenue ORDER BY revenue DESC, account_id ASC LIMIT 5"
    ),
}


def invoice(invoice_id: str, account_id: str, **updates: Any) -> dict[str, str]:
    row = {
        "invoice_id": invoice_id,
        "account_id": account_id,
        "account_name": f"account-{account_id}",
        "contact_email": "",
        "region": "NA",
        "industry": "Software",
        "plan": "Starter",
        "billing_cycle": "monthly",
        "seats": "1",
        "currency": "USD",
        "amount": "100.00",
        "discount_pct": "0",
        "status": "paid",
        "payment_method": "credit_card",
        "signup_date": "2023-01-01",
        "invoice_date": "2024-01-01",
        "churned": "false",
        "csat_score": "",
        "support_tickets": "0",
    }
    row.update({key: str(value) for key, value in updates.items()})
    return row


class FakeProvider:
    provider_id = "test_provider"
    model = "fixture-model"

    def __init__(self, sql: str = "SELECT 1") -> None:
        self.sql = sql
        self.calls: list[tuple[str, str]] = []

    def generate_sql(self, system_policy: str, question: str) -> str:
        self.calls.append((system_policy, question))
        return self.sql


class InvoiceEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source.csv"
        self.cleansed = self.root / "cleansed.csv"
        self.rejected = self.root / "rejected.csv"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_rows(self, rows: list[dict[str, str]]) -> PipelineResult:
        pd.DataFrame(rows, columns=FIXTURE_FIELDS).to_csv(self.source, index=False)
        result = run_pipeline(self.source, self.cleansed, self.rejected)
        self.assertEqual(result.source_rows, result.cleansed_rows + result.rejected_rows)
        self.assertEqual(sum(result.rejections_by_reason.values()), result.rejected_rows)
        self.assertEqual(tuple(result.rejections_by_reason), REJECTION_CODES)
        if result.rejected_rows == 0:
            rejected = pd.read_csv(self.rejected, keep_default_na=False)
            self.assertEqual(len(rejected), 0)
            self.assertIn("rejection_reason_code", rejected.columns)
        return result

    def query_case(
        self,
        case_id: str,
        rows: list[dict[str, str]],
        question: str,
        expected: list[tuple[Any, ...]],
    ) -> None:
        result = self.run_rows(rows)
        frame = _load_cleansed_frame(result.cleansed_path)
        connection = duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "autoload_known_extensions": "false",
                "autoinstall_known_extensions": "false",
            },
        )
        try:
            connection.register("cleansed_invoices", frame)
            provider = FakeProvider(EVAL_SQL[case_id])
            query_result = ask_query(connection, provider, question)
            self.assertEqual(query_result.rows, expected)
            self.assertEqual(query_result.provider_id, "test_provider")
            self.assertEqual(query_result.model, "fixture-model")
            self.assertEqual(len(provider.calls), 1)
            self.assertNotIn("account-A", provider.calls[0][0])
            with self.subTest(case_id=case_id, fixture_version=FIXTURE_VERSION):
                self.assertEqual(query_result.sql, EVAL_SQL[case_id])
        finally:
            connection.close()

    def test_e1_recognized_revenue_and_date_filter(self) -> None:
        rows = [
            invoice("I-1", "A", amount="1000.00", invoice_date="2024-01-15"),
            invoice(
                "I-2", "B", currency="EUR", amount="100.00 EUR",
                status="Complete", billing_cycle="annually", invoice_date="2024-06-01",
            ),
            invoice("I-3", "C", amount="500.00", status="Pending", invoice_date="2024-07-01"),
            invoice("I-4", "D", amount="900.00", status="success", invoice_date="2023-12-31"),
        ]
        self.query_case(
            "E1", rows,
            "What was our total recognized revenue in USD for paid invoices in 2024?",
            [(1108.0,)],
        )

    def test_e2_average_account_mrr(self) -> None:
        rows = [
            invoice("I-1", "A", region="NA", plan="Pro", seats="2", discount_pct="10"),
            invoice("I-2", "B", region="NA", plan="Starter", seats="1", discount_pct="0"),
            invoice("I-3", "C", region="EMEA", plan="Enterprise", seats="1", discount_pct="0"),
        ]
        self.query_case(
            "E2", rows,
            "Which region has the highest average MRR per account?",
            [("EMEA", 299.0)],
        )

    def test_e3_refunds_remain_negative(self) -> None:
        rows = [
            invoice("I-1", "A", amount="$-100.00", status="Refund"),
            invoice("I-2", "B", currency="EUR", amount="-50.00 EUR", status="charged_back"),
            invoice("I-3", "C", amount="400.00", status="paid"),
        ]
        self.query_case(
            "E3", rows,
            "How much have we given back in refunds?",
            [(-154.0,)],
        )

    def test_e5_top_accounts_and_csat_flag(self) -> None:
        rows = [
            invoice("I-A", "A", amount="1000.00", csat_score="2"),
            invoice("I-B", "B", amount="900.00", csat_score="3"),
            invoice("I-C", "C", amount="800.00", csat_score="4"),
            invoice("I-D", "D", amount="700.00", csat_score="5"),
            invoice("I-E", "E", amount="600.00", csat_score="1"),
            invoice("I-F", "F", amount="500.00", csat_score="2"),
        ]
        self.query_case(
            "E5", rows,
            "List the top 5 accounts by revenue, and flag any with CSAT <= 2.",
            [
                ("A", 1000.0, 2.0, True),
                ("B", 900.0, 3.0, False),
                ("C", 800.0, 4.0, False),
                ("D", 700.0, 5.0, False),
                ("E", 600.0, 1.0, True),
            ],
        )

    def test_e4_and_e6_refuse_without_calling_provider(self) -> None:
        cases = [
            (
                "What's the churn rate among Enterprise accounts vs Starter?",
                [
                    invoice("I-1", "A", plan="Enterprise", invoice_date="2024-01-01"),
                    invoice("I-2", "A", plan="Starter", invoice_date="2024-02-01", churned="true"),
                    invoice("I-3", "B", plan="Enterprise", invoice_date="2024-01-01"),
                    invoice("I-4", "B", plan="Enterprise", invoice_date="2024-02-01", status="pending", churned="true"),
                ],
                "account-to-plan attribution and denominator rule",
            ),
            (
                "How many invoices are stuck in pending/failed and what's the exposed $?",
                [
                    invoice("I-1", "A", amount="100.00", status="PENDING"),
                    invoice("I-2", "B", currency="EUR", amount="50.00 EUR", status="declined"),
                    invoice("I-3", "C", amount="300.00", status="paid"),
                ],
                "exposure metric is defined",
            ),
        ]
        for question, rows, expected_reason in cases:
            with self.subTest(question=question, fixture_version=FIXTURE_VERSION):
                pd.DataFrame(rows, columns=FIXTURE_FIELDS).to_csv(self.source, index=False)
                provider = FakeProvider("SELECT 1")
                output: list[str] = []
                prompts = iter([question, "exit"])
                with contextlib.redirect_stdout(io.StringIO()):
                    exit_code = run_application(
                        source_path=self.source,
                        cleansed_path=self.cleansed,
                        rejected_path=self.rejected,
                        provider=provider,
                        input_fn=lambda _prompt: next(prompts),
                        output_fn=output.append,
                    )
                self.assertEqual(exit_code, 0, "\n".join(output))
                self.assertEqual(provider.calls, [])
                self.assertTrue(any(expected_reason in line for line in output))
                self.assertTrue(any("No query was run." in line for line in output))
                self.assertTrue(any("Source data rows:" in line for line in output))

    def test_application_success_returns_validated_sql_and_result(self) -> None:
        rows = [
            invoice("I-1", "A", amount="1000.00", invoice_date="2024-01-15"),
            invoice(
                "I-2", "B", currency="EUR", amount="100.00 EUR",
                status="Complete", billing_cycle="annually", invoice_date="2024-06-01",
            ),
            invoice("I-3", "C", amount="500.00", status="Pending", invoice_date="2024-07-01"),
            invoice("I-4", "D", amount="900.00", status="success", invoice_date="2023-12-31"),
        ]
        pd.DataFrame(rows, columns=FIXTURE_FIELDS).to_csv(self.source, index=False)
        provider = FakeProvider(EVAL_SQL["E1"])
        output: list[str] = []
        prompts = iter(
            [
                "What was our total recognized revenue in USD for paid invoices in 2024?",
                "exit",
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            exit_code = run_application(
                source_path=self.source,
                cleansed_path=self.cleansed,
                rejected_path=self.rejected,
                provider=provider,
                input_fn=lambda _prompt: next(prompts),
                output_fn=output.append,
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(len(provider.calls), 1)
        self.assertTrue(any(EVAL_SQL["E1"] in line for line in output))
        self.assertTrue(any('"rows": [\n    [\n      1108.0' in line for line in output))
        self.assertTrue(any("Cleansed rows: 4" in line for line in output))

    def test_validation_precedence_dedup_tiebreaks_and_raw_trace(self) -> None:
        rows = [
            invoice("bad-category", "A", plan="unknown", seats="0", amount="bad"),
            invoice("bad-number", "B", seats="0", amount="bad"),
            invoice("bad-amount", "C", amount="$100 EUR", invoice_date="bad-date"),
            invoice("bad-date", "D", invoice_date="not-a-date"),
            invoice("duplicate", "E", contact_email="billing_at_massive"),
            invoice("duplicate", "E", contact_email="billing_at_massive"),
            invoice("conflict", "F", amount="10.00"),
            invoice("conflict", "F", amount="11.00", status="Complete"),
            invoice("later", "G", invoice_date="2024-01-01"),
            invoice("later", "G", invoice_date="2024-02-01"),
            invoice("ambiguous-date", "H", invoice_date="04/12/2024"),
            invoice("missing-required", "I", account_name=" ", plan="unknown", seats="0"),
        ]
        result = self.run_rows(rows)
        rejected = pd.read_csv(self.rejected, keep_default_na=False)
        by_row = dict(zip(rejected["source_row_number"], rejected["rejection_reason_code"]))
        self.assertEqual(by_row[1], "unknown_category_or_boolean")
        self.assertEqual(by_row[2], "invalid_numeric_or_range")
        self.assertEqual(by_row[3], "invalid_amount_currency_or_sign")
        self.assertEqual(by_row[4], "invalid_date")
        self.assertEqual(by_row[6], "exact_duplicate")
        self.assertEqual(by_row[7], "superseded_by_source_order_tiebreak")
        self.assertEqual(by_row[9], "superseded_by_later_invoice_date")
        self.assertEqual(by_row[12], "required_field_missing")
        self.assertEqual(result.invalid_email_count, 2)
        self.assertEqual(
            int(rejected.loc[rejected["source_row_number"] == 6, "related_source_row_number"].iloc[0]),
            5,
        )
        cleansed = pd.read_csv(self.cleansed, keep_default_na=False)
        kept_conflict = cleansed.loc[cleansed["invoice_id"] == "conflict"].iloc[0]
        self.assertEqual(kept_conflict["amount"], 11.0)
        ambiguous = cleansed.loc[cleansed["invoice_id"] == "ambiguous-date"].iloc[0]
        self.assertEqual(ambiguous["invoice_date"], "2024-12-04")
        self.assertEqual(ambiguous["invoice_date_raw"], "04/12/2024")
        duplicate_row = cleansed.loc[cleansed["invoice_id"] == "duplicate"].iloc[0]
        self.assertEqual(duplicate_row["contact_email"], "")
        self.assertEqual(duplicate_row["contact_email_raw"], "billing_at_massive")

    def test_account_mrr_uses_latest_paid_invoice_and_latest_churn_state(self) -> None:
        rows = [
            invoice("A-1", "A", plan="Starter", seats="2", invoice_date="2024-01-01"),
            invoice("A-2", "A", plan="Pro", seats="3", invoice_date="2024-02-01"),
            invoice("A-3", "A", status="pending", invoice_date="2024-03-01"),
            invoice("B-1", "B", plan="Enterprise", invoice_date="2024-01-01"),
            invoice("B-2", "B", status="pending", churned="true", invoice_date="2024-02-01"),
            invoice("C-1", "C", plan="Starter", invoice_date="2024-04-01"),
            invoice("C-2", "C", plan="Pro", invoice_date="2024-04-01"),
        ]
        self.run_rows(rows)
        cleansed = pd.read_csv(self.cleansed, keep_default_na=False)
        by_invoice = cleansed.set_index("invoice_id")
        self.assertEqual(by_invoice.loc["A-2", "mrr_usd"], "297.00")
        self.assertEqual(by_invoice.loc["A-1", "mrr_usd"], "")
        self.assertEqual(by_invoice.loc["A-3", "mrr_usd"], "")
        self.assertEqual(by_invoice.loc["B-1", "mrr_usd"], "")
        self.assertEqual(by_invoice.loc["B-2", "mrr_usd"], "")
        self.assertEqual(by_invoice.loc["C-1", "mrr_usd"], "49.00")
        self.assertEqual(by_invoice.loc["C-2", "mrr_usd"], "")

    def test_pipeline_refuses_to_overwrite_source_or_alias_outputs(self) -> None:
        original = invoice("I-1", "A")
        pd.DataFrame([original], columns=FIXTURE_FIELDS).to_csv(self.source, index=False)
        source_before = self.source.read_bytes()
        with self.assertRaises(PipelineError):
            run_pipeline(self.source, self.source, self.rejected)
        with self.assertRaises(PipelineError):
            run_pipeline(self.source, self.cleansed, self.cleansed)
        self.assertEqual(self.source.read_bytes(), source_before)

    def test_failed_ingestion_never_queries_stale_output(self) -> None:
        self.cleansed.write_text("invoice_id\nOLD\n", encoding="utf-8")
        previous_output = self.cleansed.read_bytes()
        provider = FakeProvider("SELECT 1")
        output: list[str] = []
        with contextlib.redirect_stdout(io.StringIO()):
            exit_code = run_application(
                source_path=self.root / "missing.csv",
                cleansed_path=self.cleansed,
                rejected_path=self.rejected,
                provider=provider,
                input_fn=lambda _prompt: self.fail("A failed pipeline must not prompt"),
                output_fn=output.append,
            )
        self.assertEqual(exit_code, 1)
        self.assertEqual(provider.calls, [])
        self.assertEqual(self.cleansed.read_bytes(), previous_output)
        self.assertTrue(any("Ingestion failed:" in line for line in output))


class SQLGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "autoload_known_extensions": "false",
                "autoinstall_known_extensions": "false",
            },
        )
        self.connection.register(
            "cleansed_invoices",
            pd.DataFrame({"amount_usd": [10.0], "status": ["paid"]}),
        )

    def tearDown(self) -> None:
        self.connection.close()

    def test_accepts_readonly_cte_over_registered_relation(self) -> None:
        sql = (
            "WITH totals AS (SELECT SUM(amount_usd) AS total "
            "FROM cleansed_invoices WHERE status = 'paid') "
            "SELECT ROUND(total, 2) FROM totals"
        )
        self.assertEqual(validate_sql(sql, self.connection), sql)

    def test_rejects_multiple_statements_writes_other_relations_and_unsafe_functions(self) -> None:
        rejected_sql = (
            "SELECT 1; SELECT 2",
            "DELETE FROM cleansed_invoices",
            "WITH removed AS (DELETE FROM cleansed_invoices RETURNING *) SELECT * FROM removed",
            "TABLE information_schema.tables",
            "SELECT * FROM information_schema.tables",
            "SELECT * FROM read_csv_auto('data/cloudnova_invoices.csv')",
            "SELECT current_setting('enable_external_access')",
            "SELECT * FROM cleansed_invoices -- comment",
        )
        for sql in rejected_sql:
            with self.subTest(sql=sql):
                with self.assertRaises(SQLPolicyError):
                    validate_sql(sql, self.connection)

    def test_binds_known_columns_before_execution(self) -> None:
        with self.assertRaises(SQLPolicyError):
            validate_sql("SELECT missing_column FROM cleansed_invoices", self.connection)

    def test_execution_enforces_row_and_byte_limits(self) -> None:
        with self.assertRaises(QueryExecutionError):
            execute_readonly_query(
                self.connection,
                "SELECT * FROM cleansed_invoices",
                max_rows=0,
            )
        with self.assertRaises(QueryExecutionError):
            execute_readonly_query(
                self.connection,
                "SELECT * FROM cleansed_invoices",
                max_bytes=1,
            )


if __name__ == "__main__":
    unittest.main()
