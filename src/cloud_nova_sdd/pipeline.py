from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

import pandas as pd


REQUIRED_FIELDS = (
    "invoice_id",
    "account_id",
    "account_name",
    "plan",
    "billing_cycle",
    "seats",
    "currency",
    "amount",
    "discount_pct",
    "status",
    "signup_date",
    "invoice_date",
    "churned",
)

REJECTION_CODES = (
    "required_field_missing",
    "unknown_category_or_boolean",
    "invalid_numeric_or_range",
    "invalid_amount_currency_or_sign",
    "invalid_date",
    "exact_duplicate",
    "superseded_by_later_invoice_date",
    "superseded_by_source_order_tiebreak",
)

FX_RATES = {
    "USD": Decimal("1.00"),
    "EUR": Decimal("1.08"),
    "GBP": Decimal("1.27"),
}
LIST_PRICES = {
    "Starter": Decimal("49"),
    "Pro": Decimal("99"),
    "Enterprise": Decimal("299"),
}
CENT = Decimal("0.01")

PLAN_MAP = {
    "starter": "Starter",
    "start": "Starter",
    "tier 1": "Starter",
    "pro": "Pro",
    "professional": "Pro",
    "tier 2": "Pro",
    "enterprise": "Enterprise",
    "ent": "Enterprise",
    "tier 3": "Enterprise",
}
BILLING_CYCLE_MAP = {
    "monthly": "monthly",
    "annual": "annual",
    "annually": "annual",
    "yearly": "annual",
}
STATUS_MAP = {
    "paid": "paid",
    "complete": "paid",
    "completed": "paid",
    "success": "paid",
    "pending": "pending",
    "in_review": "pending",
    "awaiting": "pending",
    "failed": "failed",
    "declined": "failed",
    "error": "failed",
    "refunded": "refunded",
    "refund": "refunded",
    "charged_back": "refunded",
    "void": "void",
    "cancelled": "void",
    "canceled": "void",
}
PAYMENT_METHOD_MAP = {
    "credit card": "credit_card",
    "credit_card": "credit_card",
    "ach": "ACH",
    "wire": "wire",
    "wire transfer": "wire",
    "invoice": "invoice",
}
BOOLEAN_MAP = {
    "true": True,
    "yes": True,
    "y": True,
    "1": True,
    "false": False,
    "no": False,
    "n": False,
    "0": False,
}
CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP"}


class PipelineError(RuntimeError):
    """Raised when the invoice pipeline cannot complete safely."""


@dataclass(frozen=True)
class PipelineResult:
    source_rows: int
    cleansed_rows: int
    rejected_rows: int
    rejections_by_reason: dict[str, int]
    invalid_email_count: int
    cleansed_path: Path
    rejected_path: Path


def _blank_to_none(value: str) -> str | None:
    return None if value.strip() == "" else value


def _parse_integer(value: str | None, field: str, *, minimum: int | None = None) -> int | None:
    if value is None:
        return None
    if not re.fullmatch(r"[+-]?\d+", value.strip()):
        raise ValueError(f"{field} must be an integer")
    parsed = int(value)
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    return parsed


def _parse_decimal(
    value: str | None,
    field: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field} must be finite")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{field} must be at most {maximum}")
    return parsed


def _parse_amount(value: str, currency: str) -> Decimal:
    text = value.strip()
    negative = False
    if text.startswith("-"):
        negative = True
        text = text[1:].strip()

    marker: str | None = None
    if text[:1] in CURRENCY_SYMBOLS:
        marker = CURRENCY_SYMBOLS[text[0]]
        text = text[1:].strip()
    if text.startswith("-"):
        if negative:
            raise ValueError("amount cannot contain multiple leading minus signs")
        negative = True
        text = text[1:].strip()

    code_match = re.search(r"\s*(USD|EUR|GBP)$", text, flags=re.IGNORECASE)
    if code_match:
        if marker is not None:
            raise ValueError("amount cannot contain both a symbol and currency code")
        marker = code_match.group(1).upper()
        text = text[: code_match.start()].strip()

    if marker is not None and marker != currency:
        raise ValueError(f"amount marker {marker} disagrees with currency {currency}")

    numeric_pattern = r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?"
    if not re.fullmatch(numeric_pattern, text):
        numeric_pattern = r"(?:\d*\.\d+)"
    if not re.fullmatch(numeric_pattern, text):
        raise ValueError("amount must be plain numeric text with valid thousands separators")
    try:
        amount = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError("amount is not a valid decimal") from exc
    if negative:
        amount = -amount
    return amount


def _parse_date(value: str) -> date:
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            pass
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", text):
        try:
            return datetime.strptime(text, "%Y/%m/%d").date()
        except ValueError:
            pass
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass

    match = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", text)
    if not match:
        raise ValueError("date format is unsupported")
    first, second, year = (int(part) for part in match.groups())
    if first > 12:
        day, month = first, second
    elif second > 12:
        month, day = first, second
    else:
        day, month = first, second
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise ValueError("date is not a valid calendar date") from exc


def _normalize_email(value: str | None) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    email = re.sub(r"_at_", "@", value.strip(), count=1, flags=re.IGNORECASE)
    if (
        email.count("@") != 1
        or any(character.isspace() for character in email)
        or email.startswith("@")
        or email.endswith("@")
    ):
        return None, True
    local, domain = email.split("@")
    if not local or not domain or "." not in domain or domain.startswith(".") or domain.endswith("."):
        return None, True
    return email, False


def _reject(
    original: dict[str, str],
    source_row_number: int,
    reason: str,
    detail: str,
    related_source_row_number: int | None = None,
) -> dict[str, Any]:
    rejected: dict[str, Any] = dict(original)
    rejected["source_row_number"] = source_row_number
    rejected["rejection_reason_code"] = reason
    rejected["rejection_detail"] = detail
    if related_source_row_number is not None:
        rejected["related_source_row_number"] = related_source_row_number
    return rejected


def _normalize_row(
    original: dict[str, str],
    source_row_number: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    values = {key: _blank_to_none(value) for key, value in original.items()}
    invalid_email = False

    missing = [field for field in REQUIRED_FIELDS if values.get(field) is None]
    if missing:
        return None, _reject(original, source_row_number, "required_field_missing", ", ".join(missing)), False

    normalized: dict[str, Any] = {
        key: value for key, value in values.items()
    }

    for field, mapping in (
        ("plan", PLAN_MAP),
        ("billing_cycle", BILLING_CYCLE_MAP),
        ("status", STATUS_MAP),
    ):
        value = values[field]
        assert value is not None
        normalized[f"{field}_raw"] = original[field]
        canonical = mapping.get(value.strip().casefold())
        if canonical is None:
            return None, _reject(
                original, source_row_number, "unknown_category_or_boolean", f"unknown {field}: {value!r}"
            ), False
        normalized[field] = canonical

    payment_method = values.get("payment_method")
    if payment_method is not None:
        normalized["payment_method"] = PAYMENT_METHOD_MAP.get(payment_method.strip().casefold())
        if normalized["payment_method"] is None:
            return None, _reject(
                original, source_row_number, "unknown_category_or_boolean",
                f"unknown payment_method: {payment_method!r}",
            ), False
    churned_value = values["churned"]
    assert churned_value is not None
    normalized["churned_raw"] = original["churned"]
    churned = BOOLEAN_MAP.get(churned_value.strip().casefold())
    if churned is None:
        return None, _reject(
            original, source_row_number, "unknown_category_or_boolean",
            f"unknown churned value: {churned_value!r}",
        ), False
    normalized["churned"] = churned

    currency_value = values["currency"]
    assert currency_value is not None
    currency = currency_value.strip().upper()
    normalized["currency"] = currency
    normalized["region"] = (
        values["region"].strip().upper()
        if values.get("region") is not None
        else None
    )
    if values.get("industry") is not None:
        normalized["industry"] = values["industry"].strip()
    try:
        normalized["seats"] = _parse_integer(values["seats"], "seats", minimum=1)
        if "support_tickets" in values:
            normalized["support_tickets"] = _parse_integer(
                values.get("support_tickets"), "support_tickets", minimum=0
            )
        normalized["discount_pct"] = _parse_decimal(
            values["discount_pct"], "discount_pct",
            minimum=Decimal("0"), maximum=Decimal("100"),
        )
        if "csat_score" in values:
            normalized["csat_score"] = _parse_decimal(
                values.get("csat_score"), "csat_score",
                minimum=Decimal("1"), maximum=Decimal("5"),
            )
    except ValueError as exc:
        return None, _reject(
            original, source_row_number, "invalid_numeric_or_range", str(exc)
        ), False

    amount_value = values["amount"]
    assert amount_value is not None
    if currency not in FX_RATES:
        return None, _reject(
            original, source_row_number, "invalid_amount_currency_or_sign",
            f"unsupported currency: {currency!r}",
        ), False
    try:
        amount_local = _parse_amount(amount_value, currency)
    except ValueError as exc:
        return None, _reject(
            original, source_row_number, "invalid_amount_currency_or_sign", str(exc)
        ), False
    if normalized["status"] == "refunded" and amount_local >= 0:
        return None, _reject(
            original, source_row_number, "invalid_amount_currency_or_sign",
            "refunded invoices must have a negative amount",
        ), False
    if normalized["status"] != "refunded" and amount_local < 0:
        return None, _reject(
            original, source_row_number, "invalid_amount_currency_or_sign",
            "negative amounts are only valid for refunded invoices",
        ), False

    normalized["amount_raw"] = original["amount"]
    normalized["amount"] = amount_local
    normalized["amount_local"] = amount_local
    normalized["amount_usd"] = (amount_local * FX_RATES[currency]).quantize(
        CENT, rounding=ROUND_HALF_UP
    )

    try:
        for field in ("signup_date", "invoice_date"):
            normalized[f"{field}_raw"] = original[field]
            normalized[field] = _parse_date(values[field])  # type: ignore[arg-type]
    except ValueError as exc:
        return None, _reject(original, source_row_number, "invalid_date", str(exc)), False

    normalized["contact_email_raw"] = original.get("contact_email", "")
    email, invalid_email = _normalize_email(values.get("contact_email"))
    normalized["contact_email"] = email
    if values.get("payment_method") is None:
        normalized["payment_method"] = None
    normalized["source_row_number"] = source_row_number
    normalized["mrr_usd"] = None
    normalized["recognized_revenue_usd"] = (
        normalized["amount_usd"]
        if normalized["status"] in ("paid", "refunded")
        else Decimal("0.00")
    )
    return normalized, None, invalid_email


def _raw_duplicate_key(record: dict[str, Any], source_fields: list[str]) -> tuple[str, ...]:
    return tuple(str(record.get(field, "")) for field in source_fields)


def _deduplicate(
    valid_rows: list[dict[str, Any]],
    source_fields: list[str],
    rejections: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    unique_rows: list[dict[str, Any]] = []
    seen: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in valid_rows:
        key = _raw_duplicate_key(row["_original"], source_fields)
        if key in seen:
            first = seen[key]
            rejections.append(
                _reject(
                    row["_original"], row["source_row_number"], "exact_duplicate",
                    "identical to an earlier source row",
                    first["source_row_number"],
                )
            )
            continue
        seen[key] = row
        unique_rows.append(row)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in unique_rows:
        grouped[str(row["invoice_id"]).strip()].append(row)

    kept_rows: list[dict[str, Any]] = []
    for group in grouped.values():
        latest_date = max(row["invoice_date"] for row in group)
        latest = [row for row in group if row["invoice_date"] == latest_date]
        winner = max(latest, key=lambda row: row["source_row_number"])
        kept_rows.append(winner)
        for row in group:
            if row is winner:
                continue
            if row["invoice_date"] < latest_date:
                reason = "superseded_by_later_invoice_date"
                detail = f"superseded by later invoice date {latest_date.isoformat()}"
            else:
                reason = "superseded_by_source_order_tiebreak"
                detail = "same invoice date; later source row selected by specified tie-break"
            rejections.append(
                _reject(
                    row["_original"], row["source_row_number"], reason, detail,
                    winner["source_row_number"],
                )
            )
    return kept_rows


def _calculate_mrr(rows: list[dict[str, Any]]) -> None:
    by_account: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_account[str(row["account_id"])].append(row)

    for account_rows in by_account.values():
        latest_record_date = max(row["invoice_date"] for row in account_rows)
        latest_records = [
            row for row in account_rows if row["invoice_date"] == latest_record_date
        ]
        latest_account_record = min(
            latest_records, key=lambda row: row["source_row_number"]
        )
        if latest_account_record["churned"]:
            continue

        paid_rows = [row for row in account_rows if row["status"] == "paid"]
        if not paid_rows:
            continue
        latest_paid_date = max(row["invoice_date"] for row in paid_rows)
        same_date_paid = [row for row in paid_rows if row["invoice_date"] == latest_paid_date]
        current_paid_invoice = min(
            same_date_paid, key=lambda row: row["source_row_number"]
        )
        discount = current_paid_invoice["discount_pct"]
        mrr = (
            LIST_PRICES[current_paid_invoice["plan"]]
            * current_paid_invoice["seats"]
            * (Decimal("1") - discount / Decimal("100"))
        )
        current_paid_invoice["mrr_usd"] = mrr.quantize(CENT, rounding=ROUND_HALF_UP)


def _stage_csv(frame: pd.DataFrame, destination: Path) -> Path:
    handle, name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    os.close(handle)
    staged = Path(name)
    try:
        frame.to_csv(staged, index=False, encoding="utf-8")
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    return staged


def _replace_outputs(staged_outputs: list[tuple[Path, Path]]) -> None:
    backups: dict[Path, Path] = {}
    installed: list[Path] = []
    try:
        for staged, destination in staged_outputs:
            if destination.exists():
                handle, name = tempfile.mkstemp(
                    prefix=f".{destination.name}.", suffix=".bak", dir=destination.parent
                )
                os.close(handle)
                backup = Path(name)
                backup.unlink()
                os.replace(destination, backup)
                backups[destination] = backup
            os.replace(staged, destination)
            installed.append(destination)
    except OSError:
        for destination in installed:
            destination.unlink(missing_ok=True)
        for destination, backup in backups.items():
            if backup.exists():
                os.replace(backup, destination)
        raise
    finally:
        for staged, _ in staged_outputs:
            staged.unlink(missing_ok=True)
        for backup in backups.values():
            backup.unlink(missing_ok=True)


def run_pipeline(
    source_path: Path,
    cleansed_path: Path,
    rejected_path: Path,
) -> PipelineResult:
    if source_path.resolve() in {cleansed_path.resolve(), rejected_path.resolve()}:
        raise PipelineError("Invoice outputs must not overwrite the source CSV")
    if cleansed_path.resolve() == rejected_path.resolve():
        raise PipelineError("Cleansed and rejected output paths must be different")

    try:
        source = pd.read_csv(
            source_path,
            dtype=str,
            keep_default_na=False,
            na_filter=False,
            encoding="utf-8-sig",
        )
    except (
        OSError,
        UnicodeError,
        pd.errors.ParserError,
        pd.errors.EmptyDataError,
    ) as exc:
        raise PipelineError(f"Could not read invoice source: {exc}") from exc

    missing_columns = sorted(set(REQUIRED_FIELDS) - set(source.columns))
    if missing_columns:
        raise PipelineError(
            "Invoice source is missing required columns: " + ", ".join(missing_columns)
        )

    source_fields = list(source.columns)
    valid_rows: list[dict[str, Any]] = []
    rejections: list[dict[str, Any]] = []
    invalid_email_count = 0
    for index, values in enumerate(source.to_dict(orient="records"), start=1):
        original = {key: str(value) for key, value in values.items()}
        _, invalid_email = _normalize_email(
            _blank_to_none(original.get("contact_email", ""))
        )
        invalid_email_count += int(invalid_email)
        normalized, rejection, _ = _normalize_row(original, index)
        if rejection is not None:
            rejections.append(rejection)
            continue
        assert normalized is not None
        normalized["_original"] = original
        valid_rows.append(normalized)

    deduplicated = _deduplicate(valid_rows, source_fields, rejections)
    _calculate_mrr(deduplicated)

    raw_columns = [
        "plan_raw",
        "billing_cycle_raw",
        "status_raw",
        "churned_raw",
        "contact_email_raw",
        "signup_date_raw",
        "invoice_date_raw",
        "amount_raw",
    ]
    added_columns = [
        "amount_local",
        "amount_usd",
        "mrr_usd",
        "recognized_revenue_usd",
        "source_row_number",
    ]
    cleansed_columns = [*source_fields, *raw_columns, *added_columns]
    cleansed_records = [
        {key: row.get(key) for key in cleansed_columns}
        for row in deduplicated
    ]
    cleansed = pd.DataFrame.from_records(cleansed_records, columns=cleansed_columns)
    rejected_columns = [
        *source_fields,
        "source_row_number",
        "rejection_reason_code",
        "rejection_detail",
        "related_source_row_number",
    ]
    rejected = pd.DataFrame.from_records(rejections, columns=rejected_columns)
    rejected["related_source_row_number"] = rejected["related_source_row_number"].astype("Int64")
    reason_counts = Counter(
        item["rejection_reason_code"] for item in rejections
    )
    complete_reason_counts = {
        reason: reason_counts.get(reason, 0) for reason in REJECTION_CODES
    }

    if cleansed_path.parent != rejected_path.parent:
        raise PipelineError("Cleansed and rejected outputs must share a directory for staged replacement")

    staged_outputs: list[tuple[Path, Path]] = []
    try:
        cleansed_path.parent.mkdir(parents=True, exist_ok=True)
        rejected_path.parent.mkdir(parents=True, exist_ok=True)
        staged_cleansed = _stage_csv(cleansed, cleansed_path)
        staged_outputs.append((staged_cleansed, cleansed_path))
        staged_rejected = _stage_csv(rejected, rejected_path)
        staged_outputs.append((staged_rejected, rejected_path))
        _replace_outputs(staged_outputs)
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        for staged, _ in staged_outputs:
            staged.unlink(missing_ok=True)
        raise PipelineError(f"Could not write invoice outputs: {exc}") from exc

    return PipelineResult(
        source_rows=len(source),
        cleansed_rows=len(cleansed),
        rejected_rows=len(rejected),
        rejections_by_reason=complete_reason_counts,
        invalid_email_count=invalid_email_count,
        cleansed_path=cleansed_path,
        rejected_path=rejected_path,
    )


def print_ingestion_summary(
    result: PipelineResult,
    output_fn: Callable[[str], None] = print,
) -> None:
    output_fn("Ingestion complete; cleansed invoice data is ready.")
    output_fn(f"Source data rows: {result.source_rows}")
    output_fn(f"Cleansed rows: {result.cleansed_rows}")
    output_fn(f"Rejected rows: {result.rejected_rows}")
    output_fn("Rejected rows by reason code:")
    for reason, count in result.rejections_by_reason.items():
        output_fn(f"  {reason}: {count}")
    output_fn(f"Invalid email values set to null: {result.invalid_email_count}")
    if result.cleansed_rows + result.rejected_rows != result.source_rows:
        raise PipelineError("Ingestion summary counts do not reconcile")
