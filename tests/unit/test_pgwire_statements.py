# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Splitting a simple-query message into statements.

Every case here is one a real client sends, and the ones that matter are the
semicolons that are *not* boundaries. A naive ``sql.split(";")`` passes the
first three tests below and corrupts the rest, which is the whole reason this
is a scanner.
"""

from __future__ import annotations

import pytest

from orionbelt.pgwire.statements import scan, split_statements, without_leading_comments


class TestTheOrdinaryCases:
    def test_a_single_statement_is_unchanged(self) -> None:
        assert split_statements("SELECT 1") == ["SELECT 1"]

    def test_a_trailing_semicolon_does_not_make_an_empty_statement(self) -> None:
        assert split_statements("SELECT 1;") == ["SELECT 1"]

    def test_two_statements(self) -> None:
        assert split_statements("SELECT 1; SELECT 2") == ["SELECT 1", "SELECT 2"]

    def test_empty_statements_are_dropped(self) -> None:
        assert split_statements("SELECT 1;;; SELECT 2;") == ["SELECT 1", "SELECT 2"]

    def test_an_empty_message(self) -> None:
        assert split_statements("") == []
        assert split_statements("   \n  ") == []

    def test_the_batch_duckdb_actually_sends(self) -> None:
        """Verbatim in shape from the `postgres` extension's catalog probe."""
        sql = (
            "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; "
            "SELECT oid, nspname FROM pg_namespace ORDER BY oid; "
            "SELECT pg_namespace.oid AS namespace_id, relname FROM pg_class"
        )
        parts = split_statements(sql)
        assert len(parts) == 3
        assert parts[0].startswith("BEGIN")
        assert parts[2].endswith("pg_class")


class TestSemicolonsThatAreNotBoundaries:
    """Where a naive split corrupts the SQL instead of dividing it."""

    def test_inside_a_string_literal(self) -> None:
        assert split_statements("SELECT ';' AS x") == ["SELECT ';' AS x"]

    def test_a_doubled_quote_inside_a_literal(self) -> None:
        sql = "SELECT 'it''s; fine' AS x"
        assert split_statements(sql) == [sql]

    def test_inside_a_quoted_identifier(self) -> None:
        sql = 'SELECT "a;b" FROM t'
        assert split_statements(sql) == [sql]

    def test_a_doubled_quote_inside_an_identifier(self) -> None:
        sql = 'SELECT "a""b;c" FROM t'
        assert split_statements(sql) == [sql]

    def test_inside_an_escape_string(self) -> None:
        r"""``E'...'`` lets a backslash escape the quote, unlike ``'...'``."""
        sql = "SELECT E'a\\';b' AS x"
        assert split_statements(sql) == [sql]

    def test_inside_a_line_comment(self) -> None:
        sql = "SELECT 1 -- ; not a boundary\n"
        assert split_statements(sql) == ["SELECT 1 -- ; not a boundary"]

    def test_inside_a_block_comment(self) -> None:
        sql = "SELECT /* ; */ 1"
        assert split_statements(sql) == [sql]

    def test_inside_a_nested_block_comment(self) -> None:
        """Postgres nests these; most splitters stop at the first ``*/``.

        The comment stays attached to the statement that follows it, which is
        where it belongs - stripping comments is the parser's business, not
        the splitter's. What matters here is that none of the three
        semicolons inside it divided anything.
        """
        parts = split_statements("SELECT 1; /* ; /* ; */ ; */ SELECT 2")
        assert len(parts) == 2
        assert parts[0] == "SELECT 1"
        assert parts[1].endswith("SELECT 2")

    def test_inside_a_dollar_quoted_body(self) -> None:
        sql = "SELECT $$a;b$$ AS x"
        assert split_statements(sql) == [sql]

    def test_inside_a_tagged_dollar_quoted_body(self) -> None:
        sql = "SELECT $tag$a;b$tag$ AS x"
        assert split_statements(sql) == [sql]

    def test_inside_a_dollar_quoted_body_with_a_non_ascii_tag(self) -> None:
        """Postgres takes any non-ASCII character of a tag for a letter."""
        assert split_statements("SELECT $é$a;b$é$; SELECT 2") == ["SELECT $é$a;b$é$", "SELECT 2"]

    def test_a_dollar_placeholder_is_not_a_quote(self) -> None:
        """``$1`` is a parameter, and treating it as a quote opener would
        swallow the rest of the batch."""
        parts = split_statements("SELECT $1; SELECT $2")
        assert parts == ["SELECT $1", "SELECT $2"]


class TestOpenersInsideAWord:
    """A ``$`` or an ``E`` inside a word is part of it, as Postgres reads it."""

    def test_a_dollar_inside_an_identifier_opens_no_quote(self) -> None:
        assert split_statements("SELECT 1 AS a$b$c; SELECT 2") == ["SELECT 1 AS a$b$c", "SELECT 2"]

    def test_an_e_ending_a_word_opens_no_escape_string(self) -> None:
        """The type ``name`` and the plain literal ``a\\``."""
        assert split_statements("SELECT name'a\\'; SELECT 2") == ["SELECT name'a\\'", "SELECT 2"]

    def test_a_dollar_quote_right_after_another_opens(self) -> None:
        sql = "SELECT $a$x;$a$$b$y;$b$"
        assert split_statements(sql) == [sql]


class TestUnterminatedInput:
    """Malformed SQL is the server's to reject, not this function's.

    Each of these returns the remainder as one statement so the error comes
    from the parser with a message about the actual problem, rather than from
    a splitter that silently divided a string in half.
    """

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 'unterminated; SELECT 2",
            'SELECT "unterminated; SELECT 2',
            "SELECT $$unterminated; SELECT 2",
            "SELECT /* unterminated; SELECT 2",
        ],
    )
    def test_the_remainder_stays_one_statement(self, sql: str) -> None:
        assert len(split_statements(sql)) == 1


class TestCommentOnlyFragments:
    """A trailing remark is not a statement.

    ``SELECT 1; -- done`` used to split into two, and the second was dispatched
    like any other statement: the client read a successful result and then an
    ErrorResponse for a fragment it never meant to send.
    """

    def test_a_trailing_line_comment_is_dropped(self) -> None:
        assert split_statements("SELECT 1; -- trailing comment") == ["SELECT 1"]

    def test_a_trailing_block_comment_is_dropped(self) -> None:
        assert split_statements("SELECT 1; /* tail */") == ["SELECT 1"]

    def test_a_trailing_nested_block_comment_is_dropped(self) -> None:
        assert split_statements("SELECT 1; /* /* nested */ */") == ["SELECT 1"]

    def test_a_semicolon_inside_the_trailing_comment_does_not_revive_it(self) -> None:
        assert split_statements("SELECT 1; -- a; b") == ["SELECT 1"]

    def test_a_message_of_nothing_but_comments(self) -> None:
        assert split_statements("-- just a note") == []
        assert split_statements("/* just a note */ ;") == []

    def test_a_leading_comment_stays_with_its_statement(self) -> None:
        """The other half of the rule: attached comments are not stripped."""
        parts = split_statements("SELECT 1;\n-- about the next one\nSELECT 2")
        assert len(parts) == 2
        assert parts[1].endswith("SELECT 2")
        assert "about the next one" in parts[1]

    def test_a_comment_marker_inside_a_literal_is_not_a_comment(self) -> None:
        sql = "SELECT '-- not a comment'"
        assert split_statements(sql) == [sql]


class TestScan:
    """The runs the splitter reads, which the catalog's name rewrites read too."""

    def test_each_run_has_its_kind(self) -> None:
        sql = "SELECT E'\\'' AS \"q\", $t$a$t$ -- c\n/* d /* e */ */ 'f'$1"
        runs = [(kind, sql[start:end]) for kind, start, end in scan(sql)]
        assert runs == [
            ("code", "SELECT "),
            ("literal", "E'\\''"),
            ("code", " AS "),
            ("identifier", '"q"'),
            ("code", ", "),
            ("literal", "$t$a$t$"),
            ("code", " "),
            ("comment", "-- c\n"),
            ("comment", "/* d /* e */ */"),
            ("code", " "),
            ("literal", "'f'"),
            ("code", "$1"),
        ]

    def test_an_unterminated_run_takes_the_rest(self) -> None:
        assert [kind for kind, _, _ in scan("SELECT 'a")] == ["code", "literal"]


class TestLeadingComments:
    """What the router reads a statement from: its first token."""

    @pytest.mark.parametrize(
        ("sql", "statement"),
        [
            ("/* ApplicationName=DBeaver 24.1.0 - Main */ SELECT 1", "SELECT 1"),
            ("-- c\nSELECT 1", "SELECT 1"),
            ("/*c*/SELECT 1", "SELECT 1"),
            ("/* a /* nested */ b */ SELECT 1", "SELECT 1"),
            ("/* a */ -- b\n /* c */\tSELECT 1", "SELECT 1"),
            ("/* it's */ SELECT 1", "SELECT 1"),
            ("  \n SELECT 1", "SELECT 1"),
        ],
        ids=["block", "line", "unspaced", "nested", "several", "apostrophe", "whitespace"],
    )
    def test_comments_before_the_first_token_go(self, sql: str, statement: str) -> None:
        assert without_leading_comments(sql) == statement

    def test_a_comment_after_it_stays(self) -> None:
        sql = "SELECT /* inline */ 1 -- trailing"
        assert without_leading_comments(sql) == sql

    def test_a_statement_of_comments_is_empty(self) -> None:
        """As :func:`split_statements` drops such a fragment."""
        assert without_leading_comments("/* only */ -- comments\n") == ""
        assert split_statements("/* only */ -- comments\n") == []
