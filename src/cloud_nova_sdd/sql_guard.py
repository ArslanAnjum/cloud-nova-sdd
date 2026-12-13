from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import duckdb


class SQLPolicyError(ValueError):
    """Raised when generated SQL violates the query policy."""


@dataclass(frozen=True)
class _Token:
    text: str
    kind: str
    quoted: bool = False


_SAFE_FUNCTIONS = {
    "abs",
    "approx_count_distinct",
    "avg",
    "bool_and",
    "bool_or",
    "ceil",
    "ceiling",
    "char_length",
    "coalesce",
    "concat",
    "concat_ws",
    "contains",
    "count",
    "count_if",
    "date_part",
    "date_trunc",
    "day",
    "dense_rank",
    "ends_with",
    "extract",
    "first_value",
    "floor",
    "greatest",
    "last_value",
    "lag",
    "least",
    "lead",
    "length",
    "lower",
    "ltrim",
    "max",
    "median",
    "min",
    "month",
    "nullif",
    "power",
    "quantile_cont",
    "rank",
    "regexp_matches",
    "regexp_replace",
    "replace",
    "round",
    "row_number",
    "rtrim",
    "sqrt",
    "starts_with",
    "strftime",
    "substr",
    "substring",
    "sum",
    "trim",
    "trunc",
    "try_cast",
    "upper",
    "year",
}

_NON_FUNCTION_PARENS = {
    "all",
    "and",
    "any",
    "as",
    "between",
    "case",
    "cast",
    "else",
    "end",
    "exists",
    "filter",
    "from",
    "in",
    "join",
    "not",
    "on",
    "or",
    "over",
    "recursive",
    "select",
    "then",
    "using",
    "values",
    "when",
    "where",
    "with",
    "within",
}

_TYPE_NAMES = {
    "bigint",
    "boolean",
    "char",
    "date",
    "decimal",
    "double",
    "float",
    "integer",
    "numeric",
    "real",
    "smallint",
    "time",
    "timestamp",
    "varchar",
}

_FROM_TERMINATORS = {
    "except",
    "fetch",
    "group",
    "having",
    "intersect",
    "limit",
    "offset",
    "order",
    "qualify",
    "union",
    "where",
    "window",
}
_FORBIDDEN_KEYWORDS = {
    "analyze",
    "attach",
    "begin",
    "call",
    "commit",
    "copy",
    "create",
    "delete",
    "detach",
    "drop",
    "execute",
    "export",
    "import",
    "insert",
    "install",
    "into",
    "load",
    "merge",
    "pragma",
    "pivot",
    "replace",
    "reset",
    "rollback",
    "set",
    "transaction",
    "table",
    "truncate",
    "unload",
    "unpivot",
    "update",
    "upsert",
    "vacuum",
}


def _tokenize(sql: str) -> list[_Token]:
    tokens: list[_Token] = []
    index = 0
    while index < len(sql):
        character = sql[index]
        if character.isspace():
            index += 1
            continue
        if sql.startswith("--", index) or sql.startswith("/*", index):
            raise SQLPolicyError("SQL comments are not allowed")
        if character == "'":
            index += 1
            while index < len(sql):
                if sql[index] == "'":
                    if index + 1 < len(sql) and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            else:
                raise SQLPolicyError("Unterminated SQL string")
            tokens.append(_Token("", "string"))
            continue
        if character == '"':
            index += 1
            identifier: list[str] = []
            while index < len(sql):
                if sql[index] == '"':
                    if index + 1 < len(sql) and sql[index + 1] == '"':
                        identifier.append('"')
                        index += 2
                        continue
                    index += 1
                    break
                identifier.append(sql[index])
                index += 1
            else:
                raise SQLPolicyError("Unterminated quoted identifier")
            tokens.append(_Token("".join(identifier), "identifier", True))
            continue
        if character.isalpha() or character == "_":
            start = index
            index += 1
            while index < len(sql) and (sql[index].isalnum() or sql[index] in "_$"):
                index += 1
            tokens.append(_Token(sql[start:index], "identifier"))
            continue
        if character.isdigit():
            start = index
            index += 1
            while index < len(sql) and (sql[index].isalnum() or sql[index] in "._"):
                index += 1
            tokens.append(_Token(sql[start:index], "number"))
            continue
        if character == "$":
            raise SQLPolicyError("Dollar-quoted SQL strings are not allowed")
        tokens.append(_Token(character, "symbol"))
        index += 1
    return tokens


def _matching_paren(tokens: list[_Token], open_index: int) -> int:
    depth = 0
    for index in range(open_index, len(tokens)):
        if tokens[index].kind == "symbol" and tokens[index].text == "(":
            depth += 1
        elif tokens[index].kind == "symbol" and tokens[index].text == ")":
            depth -= 1
            if depth == 0:
                return index
    raise SQLPolicyError("Unbalanced parentheses")


def _cte_names(tokens: list[_Token]) -> set[str]:
    names: set[str] = set()
    for index, token in enumerate(tokens):
        if token.kind != "identifier" or token.quoted or token.text.casefold() != "with":
            continue
        cursor = index + 1
        if cursor < len(tokens) and tokens[cursor].text.casefold() == "recursive":
            cursor += 1
        while cursor < len(tokens):
            name = tokens[cursor]
            if name.kind != "identifier":
                break
            names.add(name.text.casefold())
            cursor += 1
            if cursor < len(tokens) and tokens[cursor].text == "(":
                cursor = _matching_paren(tokens, cursor) + 1
            if cursor >= len(tokens) or tokens[cursor].text.casefold() != "as":
                break
            cursor += 1
            if cursor < len(tokens) and tokens[cursor].text.casefold() == "not":
                cursor += 1
                if cursor < len(tokens) and tokens[cursor].text.casefold() == "materialized":
                    cursor += 1
            elif cursor < len(tokens) and tokens[cursor].text.casefold() == "materialized":
                cursor += 1
            if cursor >= len(tokens) or tokens[cursor].text != "(":
                break
            cursor = _matching_paren(tokens, cursor) + 1
            if cursor >= len(tokens) or tokens[cursor].text != ",":
                break
            cursor += 1
    return names


def _cte_column_list_indexes(tokens: list[_Token]) -> set[int]:
    indexes: set[int] = set()
    for index, token in enumerate(tokens):
        if token.kind != "identifier" or token.quoted or token.text.casefold() != "with":
            continue
        cursor = index + 1
        if cursor < len(tokens) and tokens[cursor].text.casefold() == "recursive":
            cursor += 1
        while cursor < len(tokens):
            name_index = cursor
            if tokens[cursor].kind != "identifier":
                break
            cursor += 1
            if cursor < len(tokens) and tokens[cursor].text == "(":
                cursor = _matching_paren(tokens, cursor) + 1
                if cursor < len(tokens) and tokens[cursor].text.casefold() == "as":
                    indexes.add(name_index)
            if cursor >= len(tokens) or tokens[cursor].text.casefold() != "as":
                break
            cursor += 1
            if cursor < len(tokens) and tokens[cursor].text.casefold() == "not":
                cursor += 1
                if cursor < len(tokens) and tokens[cursor].text.casefold() == "materialized":
                    cursor += 1
            elif cursor < len(tokens) and tokens[cursor].text.casefold() == "materialized":
                cursor += 1
            if cursor >= len(tokens) or tokens[cursor].text != "(":
                break
            cursor = _matching_paren(tokens, cursor) + 1
            if cursor >= len(tokens) or tokens[cursor].text != ",":
                break
            cursor += 1
    return indexes


def _check_functions(tokens: list[_Token]) -> None:
    cte_column_lists = _cte_column_list_indexes(tokens)
    for index, token in enumerate(tokens[:-1]):
        if token.kind != "identifier" or tokens[index + 1].text != "(":
            continue
        if index in cte_column_lists:
            continue
        name = token.text.casefold()
        if name in _NON_FUNCTION_PARENS:
            continue
        if index + 1 < len(tokens) and index > 0 and tokens[index - 1].text == ".":
            raise SQLPolicyError("Schema-qualified function calls are not allowed")
        previous = tokens[index - 1] if index > 0 else None
        if name in _TYPE_NAMES and previous is not None and previous.text.casefold() in {"as", "::"}:
            continue
        if name not in _SAFE_FUNCTIONS:
            raise SQLPolicyError(f"Function {token.text!r} is not allowed")


def _check_relations(tokens: list[_Token]) -> None:
    ctes = _cte_names(tokens)
    depths: list[int] = []
    depth = 0
    for token in tokens:
        depths.append(depth)
        if token.kind == "symbol" and token.text == "(":
            depth += 1
        elif token.kind == "symbol" and token.text == ")":
            depth -= 1

    for index, token in enumerate(tokens):
        if token.kind != "identifier" or token.quoted:
            continue
        keyword = token.text.casefold()
        if keyword not in {"from", "join"}:
            continue
        cursor = index + 1
        while cursor < len(tokens) and tokens[cursor].text.casefold() in {"lateral", "only"}:
            cursor += 1
        if cursor >= len(tokens):
            raise SQLPolicyError("Missing relation after FROM/JOIN")
        if tokens[cursor].text == "(":
            if cursor + 1 >= len(tokens) or tokens[cursor + 1].text.casefold() not in {"select", "with"}:
                raise SQLPolicyError("Only SELECT subqueries are allowed as derived relations")
            continue
        relation_token = tokens[cursor]
        if relation_token.kind != "identifier":
            raise SQLPolicyError("Relation names must be identifiers")
        parts = [relation_token.text.casefold()]
        cursor += 1
        while cursor + 1 < len(tokens) and tokens[cursor].text == ".":
            if tokens[cursor + 1].kind != "identifier":
                break
            parts.append(tokens[cursor + 1].text.casefold())
            cursor += 2
        if len(parts) == 1 and (parts[0] == "cleansed_invoices" or parts[0] in ctes):
            pass
        elif parts == ["main", "cleansed_invoices"]:
            pass
        else:
            raise SQLPolicyError(f"Relation {'.'.join(parts)!r} is not allowed")

        base_depth = depths[index]
        scan = cursor
        while scan < len(tokens):
            if depths[scan] < base_depth:
                break
            if depths[scan] == base_depth:
                if tokens[scan].kind == "identifier" and tokens[scan].text.casefold() in _FROM_TERMINATORS:
                    break
                if tokens[scan].text == ",":
                    raise SQLPolicyError("Comma-separated relation lists are not allowed")
            scan += 1


def validate_sql(sql: str, connection: Any) -> str:
    if not isinstance(sql, str) or not sql.strip():
        raise SQLPolicyError("The model returned no SQL statement")
    if len(sql) > 10_000:
        raise SQLPolicyError("SQL statements may not exceed 10,000 characters")
    try:
        statements = duckdb.extract_statements(sql)
    except duckdb.Error as exc:
        raise SQLPolicyError(f"SQL could not be parsed: {exc}") from exc
    if len(statements) != 1:
        raise SQLPolicyError("Exactly one SQL statement is required")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise SQLPolicyError("Only a SELECT statement, optionally with read-only CTEs, is allowed")

    tokens = _tokenize(sql)
    if not tokens:
        raise SQLPolicyError("The model returned no SQL statement")
    for token in tokens:
        if (
            token.kind == "identifier"
            and not token.quoted
            and token.text.casefold() in _FORBIDDEN_KEYWORDS
        ):
            raise SQLPolicyError(f"Keyword {token.text!r} is not allowed")
    _check_functions(tokens)
    _check_relations(tokens)
    try:
        connection.execute(f"EXPLAIN {sql}").fetchall()
    except duckdb.Error as exc:
        raise SQLPolicyError(f"SQL failed DuckDB validation: {exc}") from exc
    return sql.strip()
