# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Generic expression tokenizer and recursive descent parser.

Handles two expression syntaxes:
- Metric formulas: ``{[Measure Name]}`` references → ``ColumnRef(name=...)``
- Measure expressions: ``{[DataObject].[Column]}`` references → ``ColumnRef(name=..., table=...)``

Both share the same grammar:

    expr      → or_expr
    or_expr   → and_expr ('OR' and_expr)*
    and_expr  → not_expr ('AND' not_expr)*
    not_expr  → 'NOT' not_expr | predicate
    predicate → cmp_expr (postfix)?
    postfix   → 'IS' ['NOT'] 'NULL'
              | 'IS' ['NOT'] 'DISTINCT' 'FROM' cat_expr
              | ['NOT'] 'IN' '(' expr (',' expr)* ')'
              | ['NOT'] 'BETWEEN' cat_expr 'AND' cat_expr
              | ['NOT'] 'LIKE' cat_expr
              | ['NOT'] 'ILIKE' STRING
    cmp_expr  → cat_expr (('=' | '<>' | '!=' | '<' | '<=' | '>' | '>=') cat_expr)?
    cat_expr  → add_expr ('||' add_expr)*      -- concat(a, b, ...)
    add_expr  → mul_expr (('+' | '-') mul_expr)*
    mul_expr  → factor (('*' | '/' | '%') factor)*  -- a % b is mod(a, b)
    factor → '(' expr ')'
           | ('-' | '+') factor      -- unary sign
           | ('DATE' | 'TIMESTAMP' | 'TIME') STRING  -- typed literal
           | case_expr
           | NUMBER
           | STRING
           | REF
           | IDENT '(' arg_list? ')'  -- function call
           | IDENT                     -- bare keyword (TRUE/FALSE/NULL)
    case_expr → 'CASE' ('WHEN' expr 'THEN' expr)+ ('ELSE' expr)? 'END'
    arg_list → expr (',' expr)*
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import (
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InList,
    IsNull,
    LikeMatch,
    Literal,
    NestedField,
    RegexMatch,
    UnaryOp,
)

# ``BOOLEAN_KEYWORDS`` / ``SQL_KEYWORDS`` are the words this tokenizer emits as
# ``op`` tokens rather than identifiers, so the parser can treat them uniformly
# with the symbolic operators. They live in ``models.expressions`` because the
# validator's function-call scanner has to recognise exactly the same set:
# a word this tokenizer calls a keyword is a word the scanner must not read as
# a function name. ``CASE`` tokenizing as an ``ident`` is what made
# ``_parse_factor`` treat it as a bare string literal (the #77 bug); the
# scanner holding its own shorter copy was the mirror image of that.
from orionbelt.models.expressions import (
    BOOLEAN_KEYWORDS,
    QUALIFIED_COLUMN_REF,
    SQL_KEYWORDS,
    substitute_placeholders,
)
from orionbelt.models.semantic import DataType

if TYPE_CHECKING:
    from orionbelt.models.semantic import SemanticModel


@dataclass
class _Token:
    """A token from expression tokenization."""

    # Kinds:
    #   "ref" — metric-formula ``{[Name]}`` reference (unqualified)
    #   "colref" — measure-expression ``{[Obj].[Col]}`` reference (qualified),
    #       carrying ``table\\0source_code\\0abstract_type``
    #   "nestedref" — the same, on a ``nestedIn`` object: a field of an
    #       unnested element rather than a column of a table
    #   "asdate" — the inlined body of a computed column declaring a date
    #       follows, read as one (:func:`as_a_date`)
    #   "number" — numeric literal
    #   "string" — string literal ('...')
    #   "ident" — bare identifier (function name or keyword)
    #   "op" — operator (+ - * / = <> != < <= > >=) plus AND / OR / NOT
    #   "lparen" / "rparen" — grouping
    #   "comma" — argument separator
    kind: str
    value: str


# Comparison operators ordered longest-first so the tokenizer prefers
# ``<=`` and ``>=`` over ``<`` / ``>``. ``!=`` is accepted as an alias
# for ``<>``.
_COMPARISON_OPS: tuple[str, ...] = ("<=", ">=", "<>", "!=", "=", "<", ">")

#: Binary operators that make an expression a *condition* rather than a value. A
#: simple ``CASE`` compares its subject to a value, so one of these in that
#: position is a searched CASE written with a subject by mistake. ``NOT`` is
#: absent because it is unary; :func:`_when_value` checks it on its own.
_PREDICATE_OPS: frozenset[str] = frozenset(
    {*_COMPARISON_OPS, "AND", "OR", "LIKE", "NOT LIKE", "IS DISTINCT FROM", "IS NOT DISTINCT FROM"}
)

# Bare-identifier literals — emitted as their typed ``Literal`` node by
# the parser. Keep uppercase so case-insensitive matching is one lookup.
_LITERAL_KEYWORDS: dict[str, str | int | float | bool | None] = {
    "TRUE": True,
    "FALSE": False,
    "NULL": None,
}

# Typed-literal keywords: ``DATE '2026-08-15'`` and friends, rendered as a
# CAST so the escaping and the per-dialect type name are the ones the emitter
# already knows.
_TYPED_LITERAL_KEYWORDS: frozenset[str] = frozenset({"DATE", "TIMESTAMP", "TIME"})

# Keywords that follow an operand, optionally after ``NOT``.
_POSTFIX_OPS: tuple[str, ...] = ("IN", "BETWEEN", "LIKE", "ILIKE")

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")

# ``{ColumnName}`` placeholder handling lives in ``models.expressions`` so the
# validator and both compiler call sites share one rule. See that module.


# ---------------------------------------------------------------------------
# Tokenization
# ---------------------------------------------------------------------------


def _tokenize_common(formula: str, tokens: list[_Token], start: int) -> int:
    """Tokenize a common token at position *start*.

    Returns the new position after the consumed token, or *start + 1* if
    the character can't be classified (it's skipped). Recognised:
    numbers, strings, identifiers (function names + boolean keywords +
    bare literals like ``TRUE``/``FALSE``/``NULL``), arithmetic
    operators, comparison operators (``= <> != < <= > >=``), parens,
    commas, and whitespace.
    """
    ch = formula[start]
    if ch in " \t\n":
        return start + 1
    if ch in "0123456789" or (
        ch == "." and start + 1 < len(formula) and formula[start + 1].isdigit()
    ):
        j = start
        while j < len(formula) and (formula[j].isdigit() or formula[j] == "."):
            j += 1
        tokens.append(_Token(kind="number", value=formula[start:j]))
        return j
    if ch == "'":
        # Single-quoted string literal — support ``''`` as an escaped quote.
        j = start + 1
        buf: list[str] = []
        while j < len(formula):
            if formula[j] == "'":
                if j + 1 < len(formula) and formula[j + 1] == "'":
                    buf.append("'")
                    j += 2
                    continue
                tokens.append(_Token(kind="string", value="".join(buf)))
                return j + 1
            buf.append(formula[j])
            j += 1
        # Unclosed string — emit what we have so the parser surfaces a
        # later error rather than crashing the tokenizer.
        tokens.append(_Token(kind="string", value="".join(buf)))
        return j
    # Comparison operators (longest first).
    for sym in _COMPARISON_OPS:
        if formula.startswith(sym, start):
            tokens.append(_Token(kind="op", value=sym))
            return start + len(sym)
    if formula.startswith("||", start):
        tokens.append(_Token(kind="op", value="||"))
        return start + 2
    if ch in "+-*/%":
        tokens.append(_Token(kind="op", value=ch))
        return start + 1
    if ch == "(":
        tokens.append(_Token(kind="lparen", value="("))
        return start + 1
    if ch == ")":
        tokens.append(_Token(kind="rparen", value=")"))
        return start + 1
    if ch == ",":
        tokens.append(_Token(kind="comma", value=","))
        return start + 1
    # Bare identifier — function name, boolean keyword, or literal
    # (TRUE / FALSE / NULL). Match greedily on the standard word
    # character class.
    m = _IDENT_RE.match(formula, start)
    if m:
        ident = m.group(0)
        upper = ident.upper()
        if upper in BOOLEAN_KEYWORDS or upper in SQL_KEYWORDS:
            tokens.append(_Token(kind="op", value=upper))
        else:
            tokens.append(_Token(kind="ident", value=ident))
        return m.end()
    # Skip unrecognised characters so the outer tokenizers can handle
    # ``{[...]}`` reference syntax in their own scan loops. The parser
    # itself enforces strictness — any dangling tokens after parsing
    # raise (see ``parse_expression``).
    return start + 1


def tokenize_metric_formula(formula: str) -> list[_Token]:
    """Tokenize a metric formula with ``{[Measure Name]}`` references."""
    tokens: list[_Token] = []
    i = 0
    while i < len(formula):
        ch = formula[i]
        if ch == "{" and i + 1 < len(formula) and formula[i + 1] == "[":
            end = formula.find("]}", i + 2)
            if end == -1:
                raise ValueError("Unclosed {[...]} reference in metric formula")
            ref_name = formula[i + 2 : end]
            if "{[" in ref_name:
                raise ValueError("Unclosed {[...]} reference in metric formula")
            tokens.append(_Token(kind="ref", value=ref_name))
            i = end + 2
        else:
            i = _tokenize_common(formula, tokens, i)
    return tokens


#: The most tokens an expression may come to once the computed columns it names
#: are inlined. A column naming another twice doubles it, so a few dozen short
#: columns would otherwise expand past any memory.
MAX_EXPANDED_TOKENS = 100_000


def tokenize_measure_expression(
    formula: str,
    model: SemanticModel,
    _seen: frozenset[tuple[str, str]] = frozenset(),
    *,
    inlined: list[tuple[str, str]] | None = None,
) -> list[_Token]:
    """Tokenize a measure expression with ``{[DataObject].[Column]}`` references.

    Column references resolve as follows:

    * Base column (``code:`` present) — emit a single ``"colref"`` token
      carrying ``table\\0source_code\\0abstract_type`` in its value.
    * Computed column (``expression:`` set) — recursively tokenize the
      referenced column's expression body in-place, wrapped in
      ``( ... )`` so it composes correctly with surrounding operators.
      Cycle detection via the ``_seen`` set raises
      ``RecursionError`` if a chain of expression columns loops.
    * Unknown column / data object — emit a ``colref`` carrying the
      label as the source name (downstream renderer surfaces an
      empty-identifier error or treats the label as the column code,
      matching pre-v2.6.1 behaviour for that path).

    With *inlined* given, no computed column is expanded: each one stands as a
    single token and its ``(data object, column)`` is appended to the list, once
    per reference. The validator adds up sizes that way before it expands any.

    Raises ``ValueError`` past :data:`MAX_EXPANDED_TOKENS`, unless *inlined* is
    given.
    """
    tokens: list[_Token] = []
    i = 0
    # Where an opening is no reference, neither is one before the ``]`` its name
    # runs to. Reading each of them that far would take quadratic time.
    no_ref_before = 0
    while i < len(formula):
        ch = formula[i]
        if ch == "{" and i + 1 < len(formula) and formula[i + 1] == "[":
            m = QUALIFIED_COLUMN_REF.match(formula, i) if i >= no_ref_before else None
            if m:
                # Stripped, because the scanners that discover dependencies and
                # validate references strip too. Leaving the padding on here
                # made ``{[ Address ].[ Zip 5 ]}`` validate and join Address,
                # then render `" Address "." Zip 5 "` — names no database has.
                obj_name, col_name = m.group(1).strip(), m.group(2).strip()
                obj = model.data_objects.get(obj_name)
                column = obj.columns.get(col_name) if obj else None
                if column is not None and column.expression and inlined is not None:
                    inlined.append((obj_name, col_name))
                    tokens.append(_Token(kind="colref", value=f"{obj_name}\0{col_name}\0"))
                elif column is not None and column.expression:
                    key = (obj_name, col_name)
                    if key in _seen:
                        raise RecursionError(
                            f"Cyclic computed-column reference: {obj_name}.{col_name}"
                        )
                    # Rewrite ``{name}`` shorthand to ``{[obj].[name]}``
                    # the same way :func:`_build_computed_column_expr`
                    # does, so the nested tokenizer sees fully-qualified
                    # placeholders and resolves them against this model.
                    inner = column.expression or ""

                    def _sub(
                        match: re.Match[str],
                        _obj: object = obj,
                        _default_label: str = obj_name,
                    ) -> str:
                        name = match.group(1).strip()
                        cols = getattr(_obj, "columns", None) if _obj is not None else None
                        if cols is not None and name in cols:
                            label = getattr(_obj, "name", _default_label) or _default_label
                            return f"{{[{label}].[{name}]}}"
                        return match.group(0)

                    rewritten = substitute_placeholders(inner, _sub)
                    inner_tokens = tokenize_measure_expression(
                        rewritten, model, _seen=_seen | {key}
                    )
                    # Wrap the inlined token stream in parentheses so it
                    # binds as a single factor in the outer expression. A
                    # column declaring a date is read as one here too, as
                    # ``make_column_expr`` reads it: without that, ``max`` of a
                    # computed date over a timestamp returned the latest time,
                    # where the ``columns:`` form returns its day.
                    if column.abstract_type == DataType.DATE:
                        tokens.append(_Token(kind="asdate", value=""))
                    tokens.append(_Token(kind="lparen", value="("))
                    tokens.extend(inner_tokens)
                    tokens.append(_Token(kind="rparen", value=")"))
                elif obj is not None and obj.is_nested:
                    # A nested object's column is not a column reference at all
                    # on every engine - Snowflake reads a VARIANT path - and the
                    # parser has no model to ask, so the kind carries it.
                    source = column.code if column is not None and column.code else col_name
                    abstract = str(column.abstract_type) if column is not None else ""
                    tokens.append(
                        _Token(kind="nestedref", value=f"{obj_name}\0{source}\0{abstract}")
                    )
                else:
                    source = column.code if column is not None and column.code else col_name
                    # The declared abstractType rides along, the way it does on
                    # ``nestedref``: this is the expression form's counterpart of
                    # ``resolution.make_column_expr``, the other place a
                    # ``ColumnRef`` is built with the column in hand, and a
                    # dialect that has to know whether it is looking at a number
                    # cannot tell the two forms apart. Unknown column, no type.
                    abstract = str(column.abstract_type) if column is not None else ""
                    tokens.append(_Token(kind="colref", value=f"{obj_name}\0{source}\0{abstract}"))
                i = m.end()
            else:
                if i >= no_ref_before:
                    end = formula.find("]", i)
                    no_ref_before = len(formula) if end == -1 else end
                i += 1
        else:
            i = _tokenize_common(formula, tokens, i)
        # The validator, which passes *inlined*, compares the sizes itself.
        if inlined is None and len(tokens) > MAX_EXPANDED_TOKENS:
            raise ValueError(
                f"it comes to more than {MAX_EXPANDED_TOKENS:,} tokens "
                f"with the computed columns it names"
            )
    return tokens


# ---------------------------------------------------------------------------
# Parsing (recursive descent, shared by both expression types)
# ---------------------------------------------------------------------------


def _describe(token: _Token) -> str:
    """A token as an error message should show it.

    ``colref`` and ``nestedref`` carry a NUL-separated payload - object, source
    column, declared type - which is how the tokenizer hands the pieces to the
    parser and not something to show a reader. These messages reach the author
    of the model now (#359), so they read as the model spells things.
    """
    if token.kind in ("colref", "nestedref"):
        obj, _, rest = token.value.partition("\0")
        column = rest.split("\0", 1)[0]
        return f"{obj}.{column}"
    return token.value


def as_a_date(expr: Expr) -> Expr:
    """*expr* read as a date: cast to one, unless it already is one.

    What a computed column declaring ``abstractType: date`` stands for, in every
    form it is referenced in (see ``resolution._as_declared_date``). A date
    column needs no cast, and neither does a computed date another one names.
    """
    if isinstance(expr, ColumnRef | NestedField) and expr.abstract_type == DataType.DATE:
        return expr
    if isinstance(expr, Cast) and expr.type_name == DataType.DATE.value:
        return expr
    return Cast(expr=expr, type_name=DataType.DATE.value, obml_type=True)


def parse_expression(tokens: list[_Token]) -> Expr:
    """Parse tokens into an AST with correct operator precedence.

    Handles ``"ref"`` tokens (metric formula → unqualified ColumnRef) and
    ``"colref"`` tokens (measure expression → qualified ColumnRef)
    uniformly, plus arithmetic, comparison, logical, and function-call
    surface needed by computed-column expressions.
    """
    pos = [0]

    def _peek() -> _Token | None:
        return tokens[pos[0]] if pos[0] < len(tokens) else None

    def _advance() -> _Token:
        tok = tokens[pos[0]]
        pos[0] += 1
        return tok

    def _is_op(value: str) -> bool:
        t = _peek()
        return t is not None and t.kind == "op" and t.value == value

    def _parse_arg_list(closing: str) -> list[Expr]:
        """Parse a (possibly empty) comma-separated list of expressions
        up to the matching ``)``. Caller has already consumed the ``(``.

        Running out of tokens is a missing ``)``, not the end of the list. It
        used to end the list as if the author had written one, and that does
        not fail loudly: it moves what the call wraps. ``ROUND({x}, 2 * 100``
        became ``ROUND(x, 2 * 100)`` where ``ROUND({x}, 2) * 100`` was meant,
        and both are valid SQL that returns a different number (#364). The
        parenthesised *group* form has always raised here, in
        :func:`_parse_factor`, which is the inconsistency this removes.
        """
        args: list[Expr] = []
        if _peek() and _peek().kind == "rparen":  # type: ignore[union-attr]
            _advance()
            return args
        args.append(_parse_or())
        while _peek() and _peek().kind == "comma":  # type: ignore[union-attr]
            _advance()
            args.append(_parse_or())
        if _peek() is None or _peek().kind != "rparen":  # type: ignore[union-attr]
            raise ValueError(f"Missing closing ')' in {closing}")
        _advance()
        return args

    def _parse_factor() -> Expr:
        tok = _peek()
        if tok is None:
            raise ValueError("Unexpected end of expression")
        if tok.kind == "lparen":
            _advance()
            node = _parse_or()
            if _peek() and _peek().kind == "rparen":  # type: ignore[union-attr]
                _advance()
            else:
                raise ValueError("Missing closing ')' in expression")
            return node
        if tok.kind == "op" and tok.value == "CASE":
            return _parse_case()
        if tok.kind == "op" and tok.value in ("-", "+"):
            # Unary sign. Without this the grammar had no way to write a
            # negative number at all: ``round(-2.5)`` and ``{Amount} * -1``
            # both died on "Unexpected token '-'", since ``-`` was only ever
            # read as subtraction between two operands.
            _advance()
            operand = _parse_factor()
            if tok.value == "+":
                return operand
            # Fold the sign into a numeric literal rather than emitting
            # ``- 2.5``: the SQL is the same value and reads as the constant
            # the author wrote.
            if isinstance(operand, Literal) and type(operand.value) in (int, float):
                return Literal.number(-operand.value)  # type: ignore[operator]
            return UnaryOp(op="-", operand=operand)
        if tok.kind == "number":
            _advance()
            val = float(tok.value) if "." in tok.value else int(tok.value)
            return Literal.number(val)
        if tok.kind == "string":
            _advance()
            return Literal.string(tok.value)
        if tok.kind == "ident":
            _advance()
            upper = tok.value.upper()
            # Typed literal — DATE '2026-08-15', TIMESTAMP '2026-08-15 13:45:00'.
            # Without this the tokenizer read the keyword as a bare identifier
            # and the parser stopped at the string that followed, so a date
            # could not be written in an expression at all.
            if upper in _TYPED_LITERAL_KEYWORDS:
                following = _peek()
                if following is not None and following.kind == "string":
                    _advance()
                    # Lower-cased so the cast goes through each dialect's
                    # abstract-type map rather than naming a SQL type
                    # literally: MySQL has no TIMESTAMP to cast to, only
                    # DATETIME, and rejected the literal outright.
                    return Cast(expr=Literal.string(following.value), type_name=upper.lower())
            # Bare keyword literal — TRUE / FALSE / NULL.
            if upper in _LITERAL_KEYWORDS:
                lit_val = _LITERAL_KEYWORDS[upper]
                return Literal(value=lit_val)
            # Function call — IDENT must be followed by ``(``.
            if _peek() and _peek().kind == "lparen":  # type: ignore[union-attr]
                _advance()  # consume '('
                args = _parse_arg_list(f"call to '{tok.value}'")
                return FunctionCall(name=tok.value, args=args)
            # Bare identifier without a call — surface as a literal so
            # the SQL emitter renders it verbatim. Used for SQL keyword
            # operands we don't otherwise model (e.g. ``CURRENT_DATE``
            # in some dialects).
            return Literal.string(tok.value)
        if tok.kind == "ref":
            _advance()
            return ColumnRef(name=tok.value)
        if tok.kind == "colref":
            _advance()
            table, column, abstract = tok.value.split("\0", 2)
            return ColumnRef(name=column, table=table, abstract_type=abstract or None)
        if tok.kind == "nestedref":
            _advance()
            table, column, abstract = tok.value.split("\0", 2)
            return NestedField(alias=table, field=column, abstract_type=abstract or None)
        if tok.kind == "asdate":
            _advance()
            return as_a_date(_parse_factor())
        raise ValueError(f"Unexpected token {_describe(tok)!r} ({tok.kind}) in expression")

    def _parse_case() -> Expr:
        """Parse either CASE form; the simple one desugars into the searched one.

        * searched — ``CASE WHEN <condition> THEN <expr> ... END``
        * simple — ``CASE <subject> WHEN <value> THEN <expr> ... END``

        Both are standard SQL (SQL:1999 6.11) and both run unmodified on all
        eight engines; only the searched one could be written in an OBML
        expression before (#360). Mapping a code to a label is the most common
        thing a computed column does, and the simple form is how that is
        naturally written - one subject, a list of values - where the searched
        form repeats the subject on every branch.

        The rewrite is exact rather than close: ``CASE x WHEN a THEN r`` *is*
        ``CASE WHEN x = a THEN r``, by the standard's own definition, and the
        equality carries the NULL semantics with it. ``WHEN NULL`` matches
        nothing in either form, because ``x = NULL`` is unknown rather than
        false. So the simple form produces the same :class:`CaseExpr` the
        searched one does, and nothing downstream - no dialect, no test, no OSI
        round trip - has to know the difference.
        """
        _advance()  # consume CASE
        subject: Expr | None = None
        head = _peek()
        if head is None:
            raise ValueError("Unterminated CASE expression — expected WHEN / ELSE / END")
        if not (head.kind == "op" and head.value == "WHEN"):
            subject = _parse_or()
        when_clauses: list[tuple[Expr, Expr]] = []
        else_clause: Expr | None = None
        while True:
            t = _peek()
            if t is None:
                raise ValueError("Unterminated CASE expression — expected WHEN / ELSE / END")
            if t.kind == "op" and t.value == "WHEN":
                _advance()
                operand = _parse_or()
                cond = operand if subject is None else _when_value(subject, operand)
                nxt = _peek()
                if nxt is None or nxt.kind != "op" or nxt.value != "THEN":
                    raise ValueError("CASE WHEN clause missing THEN")
                _advance()
                value = _parse_or()
                when_clauses.append((cond, value))
                continue
            if t.kind == "op" and t.value == "ELSE":
                _advance()
                else_clause = _parse_or()
                continue
            if t.kind == "op" and t.value == "END":
                _advance()
                break
            raise ValueError(
                f"Unexpected token {_describe(t)!r} in CASE expression — expected WHEN / ELSE / END"
            )
        if not when_clauses:
            raise ValueError("CASE expression requires at least one WHEN clause")
        return CaseExpr(when_clauses=when_clauses, else_clause=else_clause)

    def _when_value(subject: Expr, operand: Expr) -> Expr:
        """``subject = operand``, for one branch of a simple CASE.

        A condition in that position is refused rather than compared against
        the subject. ``CASE x WHEN y > 5 THEN ...`` is legal SQL and means
        ``x = (y > 5)``, which is almost never what was meant and which the
        engines then disagree about - comparing a value to a boolean is a type
        error on most of them and a silent coercion on MySQL. Saying so beats
        either outcome.

        ``NOT`` is checked separately because it is the one predicate that
        arrives as a :class:`UnaryOp`. A unary *minus* is not one: ``WHEN -1``
        is an ordinary value, and a negative literal has already been folded
        into the literal by the time it reaches here.
        """
        is_negation = isinstance(operand, UnaryOp) and operand.op == "NOT"
        if (
            isinstance(operand, IsNull | InList | Between | RegexMatch | LikeMatch)
            or is_negation
            or (isinstance(operand, BinaryOp) and operand.op in _PREDICATE_OPS)
        ):
            raise ValueError(
                "CASE <subject> WHEN takes a value, not a condition — write the "
                "searched form 'CASE WHEN <condition> THEN ...' instead"
            )
        return BinaryOp(left=subject, op="=", right=operand)

    def _parse_term() -> Expr:
        left = _parse_factor()
        while _peek() and _peek().kind == "op" and _peek().value in ("*", "/", "%"):  # type: ignore[union-attr]
            op_tok = _advance()
            right = _parse_factor()
            # The catalog's ``mod``, which every dialect renders with the sign
            # of the dividend, as ``%`` has: BigQuery has no ``%`` operator.
            if op_tok.value == "%":
                left = FunctionCall(name="mod", args=[left, right])
            else:
                left = BinaryOp(left=left, op=op_tok.value, right=right)
        return left

    def _parse_add() -> Expr:
        left = _parse_term()
        while _peek() and _peek().kind == "op" and _peek().value in "+-":  # type: ignore[union-attr]
            op_tok = _advance()
            right = _parse_term()
            left = BinaryOp(left=left, op=op_tok.value, right=right)
        return left

    def _parse_concat() -> Expr:
        operands = [_parse_add()]
        while _is_op("||"):
            _advance()
            operands.append(_parse_add())
        # The catalog's ``concat``, which keeps ``||``'s rule that a NULL
        # operand makes the result NULL on every dialect: MySQL reads ``||``
        # as OR, and three engines' own CONCAT skips NULLs.
        if len(operands) == 1:
            return operands[0]
        return FunctionCall(name="concat", args=operands)

    def _parse_cmp() -> Expr:
        left = _parse_concat()
        t = _peek()
        if t is None or t.kind != "op":
            return left
        # Standard comparison: =, <>, !=, <, <=, >, >=
        if t.value in _COMPARISON_OPS:
            op_tok = _advance()
            op = "<>" if op_tok.value == "!=" else op_tok.value
            right = _parse_concat()
            return BinaryOp(left=left, op=op, right=right)
        # SQL postfix predicates: IS [NOT] NULL, IS [NOT] DISTINCT FROM ...,
        # [NOT] IN (...), [NOT] BETWEEN ... AND ..., [NOT] [I]LIKE 'pat'
        if t.value == "IS":
            _advance()
            negated = _is_op("NOT")
            if negated:
                _advance()
            if _is_op("DISTINCT"):
                return _parse_distinct_from(left, negated=negated)
            null_tok = _peek()
            if null_tok is None or null_tok.kind != "ident" or null_tok.value.upper() != "NULL":
                raise ValueError(
                    "IS predicate must be followed by NULL, NOT NULL or [NOT] DISTINCT FROM"
                )
            _advance()
            return IsNull(expr=left, negated=negated)
        if t.value == "NOT":
            # Look ahead for IN / BETWEEN / [I]LIKE; otherwise leave NOT
            # for the outer logical layer to consume.
            nxt = tokens[pos[0] + 1] if pos[0] + 1 < len(tokens) else None
            if nxt is not None and nxt.kind == "op" and nxt.value in _POSTFIX_OPS:
                _advance()  # consume NOT
                return _parse_postfix_predicate(left, negated=True)
            return left
        if t.value in _POSTFIX_OPS:
            return _parse_postfix_predicate(left, negated=False)
        return left

    def _parse_distinct_from(left: Expr, *, negated: bool) -> Expr:
        """``left IS [NOT] DISTINCT FROM right``: equality that holds two NULLs
        equal and is never NULL.

        Kept as one comparison, so each operand is evaluated once: spelled out
        with ``=`` and ``IS NULL`` it repeats both, and an operand such as
        ``CASE WHEN random() < 0.5 THEN 1 END`` then takes different values
        within one row. Each dialect renders it with its own NULL-safe
        comparison (MySQL's ``<=>``).
        """
        _advance()  # DISTINCT
        if not _is_op("FROM"):
            raise ValueError("IS DISTINCT must be followed by FROM")
        _advance()
        op = "IS NOT DISTINCT FROM" if negated else "IS DISTINCT FROM"
        return BinaryOp(left=left, op=op, right=_parse_concat())

    def _parse_postfix_predicate(left: Expr, *, negated: bool) -> Expr:
        op_tok = _advance()  # IN / BETWEEN / LIKE / ILIKE
        if op_tok.value == "IN":
            if _peek() is None or _peek().kind != "lparen":  # type: ignore[union-attr]
                raise ValueError("IN must be followed by '('")
            _advance()  # consume (
            values = _parse_arg_list("IN list")  # consumes the matching )
            return InList(expr=left, values=values, negated=negated)
        if op_tok.value == "BETWEEN":
            low = _parse_concat()
            t = _peek()
            if t is None or t.kind != "op" or t.value != "AND":
                raise ValueError("BETWEEN must use the form 'BETWEEN x AND y'")
            _advance()  # consume AND
            high = _parse_concat()
            return Between(expr=left, low=low, high=high, negated=negated)
        if op_tok.value == "LIKE":
            right = _parse_concat()
            return BinaryOp(left=left, op="NOT LIKE" if negated else "LIKE", right=right)
        if op_tok.value == "ILIKE":
            # The case-insensitive match query filters render: ``ILIKE`` where
            # the engine has it, ``LOWER`` of both sides on BigQuery and MySQL,
            # Dremio's ``ILIKE()`` function. A backslash escapes ``%``, ``_``
            # and itself, as in a filter's pattern.
            pattern = _peek()
            if pattern is None or pattern.kind != "string":
                raise ValueError("ILIKE must be followed by a string pattern")
            _advance()
            return LikeMatch(
                column=left, pattern=pattern.value, negated=negated, case_insensitive=True
            )
        raise ValueError(f"Unexpected postfix predicate {op_tok.value!r}")

    def _parse_not() -> Expr:
        if _is_op("NOT"):
            _advance()
            return UnaryOp(op="NOT", operand=_parse_not())
        return _parse_cmp()

    def _parse_and() -> Expr:
        left = _parse_not()
        while _is_op("AND"):
            _advance()
            right = _parse_not()
            left = BinaryOp(left=left, op="AND", right=right)
        return left

    def _parse_or() -> Expr:
        left = _parse_and()
        while _is_op("OR"):
            _advance()
            right = _parse_and()
            left = BinaryOp(left=left, op="OR", right=right)
        return left

    result = _parse_or()
    # Strict parse: any unconsumed token is a malformed expression. Pre
    # v2.7.3 the parser silently dropped the tail, so ``CASE WHEN x THEN
    # y END`` compiled to the literal string ``'CASE'`` with no error.
    if pos[0] < len(tokens):
        leftover = tokens[pos[0]]
        raise ValueError(
            f"Unexpected token {_describe(leftover)!r} ({leftover.kind}) after expression"
        )
    return result
