# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Parameters written in as T-SQL literals. Each was read back from SQL Server
2022 through both clients as the value it stands for."""

from __future__ import annotations

import datetime
from decimal import Decimal
from uuid import UUID

import pytest

from ob_mssql.exceptions import NotSupportedError, ProgrammingError
from ob_mssql.parameters import literal, render


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "NULL"),
        (True, "CAST(1 AS BIT)"),
        (5, "5"),
        (-5, "(-5)"),
        (2**31, "CAST(2147483648 AS BIGINT)"),
        (2**63, "9223372036854775808"),
        (0.1, "0.1e0"),
        (1e22, "1e+22"),
        (Decimal("1.50"), "1.50"),
        (Decimal("1"), "1."),
        (Decimal("-1E+3"), "(-1000.)"),
        ("O'Brien 日", "N'O''Brien 日'"),
        ("a\\b\nc", "N'a\\b\nc'"),
        (b"\x00\xff", "0x00ff"),
        (b"", "0x"),
        (datetime.date(2026, 1, 2), "CAST('2026-01-02' AS DATE)"),
        (datetime.time(1, 2, 3), "CAST('01:02:03' AS TIME(6))"),
        (datetime.datetime(2026, 1, 2, 3, 4, 5), "CAST('2026-01-02T03:04:05' AS DATETIME2(6))"),
        (
            datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC),
            "CAST('2026-01-02T00:00:00+00:00' AS DATETIMEOFFSET(6))",
        ),
        (
            UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff"),
            "CAST('6f9619ff-8b86-d011-b42d-00c04fc964ff' AS UNIQUEIDENTIFIER)",
        ),
        ([1, "a"], "(1, N'a')"),
    ],
)
def test_literal(value, expected):
    assert literal(value) == expected


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_a_backslash_before_a_line_break_is_kept(newline):
    """T-SQL reads the pair as a continued line and drops both."""
    text = literal(f"a\\{newline}b'c")
    assert text == f"(CAST(N'' AS NVARCHAR(MAX)) + N'a\\' + N'{newline}b''c')"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "a\x00b", object()])
def test_a_value_sql_server_cannot_hold_is_refused(value):
    with pytest.raises(NotSupportedError):
        literal(value)


def test_render():
    assert render("SELECT 'a%'", None) == "SELECT 'a%'"
    assert render("SELECT %s, 5 %% 3", ["x"]) == "SELECT N'x', 5 % 3"
    assert render("SELECT %(b)s, %(a)s", {"a": 1, "b": 2}) == "SELECT 2, 1"


@pytest.mark.parametrize("sql,values", [("SELECT %s", ()), ("SELECT 1", (1,)), ("%(a)s", {})])
def test_parameters_that_do_not_fit_are_refused(sql, values):
    with pytest.raises(ProgrammingError, match="do not fit"):
        render(sql, values)
