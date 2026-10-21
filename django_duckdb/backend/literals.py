"""
Render query parameters as DuckDB SQL literals.

TESTING ONLY — TEMPORARY.  DuckDB's Quack client/server protocol cannot yet
forward bound parameters (https://github.com/duckdb/duckdb-quack/issues/323):
every ``execute(sql, params)`` through ``CONNECT`` fails with "Values were not
provided for the following parameters".  Inlining the values lets the Quack
mode be built and exercised — unit tests, Django's test suite, local
experiments — until that is fixed.  It is not meant for production, is off
unless ``OPTIONS["inline_parameters_for_testing"]`` is set, and this module is
deleted once a DuckDB release ships the fix.  TODO(#323): remove.

Each value is rendered the way the Python client would bind it, so a query
types the same either way: ``typeof(<literal>)`` matches ``typeof(?)``.
Unknown types raise TypeError rather than guessing at a rendering.
"""

import datetime
import decimal
import re
import uuid

from django.db import ProgrammingError

# Matches %s (parameter placeholder) and %% (escaped percent) — the same
# pattern as base._PARAM_RE, repeated here so base can import this module.
_PARAM_RE = re.compile(r"%%|%s")

_INT64 = (-(2**63), 2**63 - 1)
_UINT64_MAX = 2**64 - 1
_INT128 = (-(2**127), 2**127 - 1)
# Decimals beyond DuckDB's 38-digit DECIMAL bind as DOUBLE.
_MAX_DECIMAL_WIDTH = 38


def _quote(text):
    return "'%s'" % text.replace("'", "''")


def _signed(text):
    # Parenthesise negatives so a leading '-' can never join a preceding '-'
    # into a '--' comment.
    return "(%s)" % text if text.startswith("-") else text


def _int_literal(value):
    if _INT64[0] <= value <= _INT64[1]:
        return _signed(str(value))
    if 0 < value <= _UINT64_MAX:
        return "CAST(%d AS UBIGINT)" % value
    if _INT128[0] <= value <= _INT128[1]:
        return "CAST(%s AS HUGEINT)" % _quote(str(value))
    return "CAST(%s AS UHUGEINT)" % _quote(str(value))


def _decimal_literal(value):
    if not value.is_finite():
        raise TypeError("Cannot render non-finite Decimal %r as SQL." % value)
    text = format(value, "f")
    _, digit_tuple, exponent = value.as_tuple()
    digits = len(digit_tuple)
    # The width and scale the Python client binds a Decimal with.
    if exponent >= 0:
        scale, width = 0, digits + exponent
    else:
        scale = -exponent
        width = digits if digits >= scale else scale + 1
    if width > _MAX_DECIMAL_WIDTH:
        return "CAST(%s AS DOUBLE)" % _quote(text)
    return "CAST(%s AS DECIMAL(%d,%d))" % (_quote(text), width, scale)


def sql_literal(value):
    """Return *value* as a DuckDB SQL literal."""
    if value is None:
        return "NULL"
    # bool before int: bool is an int subclass.
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return _int_literal(int(value))
    if isinstance(value, float):
        # repr() round-trips exactly, including 'nan', 'inf' and '-0.0'.
        return "CAST(%s AS DOUBLE)" % _quote(repr(value))
    if isinstance(value, decimal.Decimal):
        return _decimal_literal(value)
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "from_hex(%s)" % _quote(bytes(value).hex())
    # datetime before date: datetime is a date subclass.
    if isinstance(value, datetime.datetime):
        kind = "TIMESTAMPTZ" if value.utcoffset() is not None else "TIMESTAMP"
        return "%s %s" % (kind, _quote(value.isoformat(sep=" ")))
    if isinstance(value, datetime.date):
        return "DATE %s" % _quote(value.isoformat())
    if isinstance(value, datetime.time):
        kind = "TIMETZ" if value.utcoffset() is not None else "TIME"
        return "%s %s" % (kind, _quote(value.isoformat()))
    if isinstance(value, datetime.timedelta):
        # Keep days and microseconds as separate interval fields, as binding
        # does: equal either way, but EXTRACT(day ...) tells them apart.
        micros = value.seconds * 10**6 + value.microseconds
        return "(to_days(%s) + to_microseconds(%d))" % (
            _signed(str(value.days)),
            micros,
        )
    if isinstance(value, uuid.UUID):
        return "CAST(%s AS UUID)" % _quote(str(value))
    if isinstance(value, (list, tuple)):
        return "[%s]" % ", ".join(sql_literal(item) for item in value)
    raise TypeError(
        "Cannot render a %s parameter as SQL." % type(value).__name__
    )


_DOLLAR_QUOTE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")
_POSITIONAL_RE = re.compile(r"\$\d")


def _qmark_positions(query):
    """
    Return the offsets of every ``?`` placeholder in *query*, skipping string
    literals, quoted identifiers, comments and dollar-quoted strings.

    Raises ProgrammingError on ``$1``-style positional parameters, which are
    not supported, and on an unterminated literal or comment.
    """
    positions = []
    i, n = 0, len(query)
    while i < n:
        char = query[i]
        if char == "?":
            positions.append(i)
            i += 1
        elif char in "'\"":
            # E'...' strings take backslash escapes; others only doubling.
            backslash = char == "'" and i > 0 and query[i - 1] in "eE" and (
                i == 1 or not (query[i - 2].isalnum() or query[i - 2] == "_")
            )
            i += 1
            while True:
                if i >= n:
                    raise ProgrammingError("Unterminated quoted text in SQL.")
                if backslash and query[i] == "\\":
                    i += 2
                elif query[i] == char:
                    if i + 1 < n and query[i + 1] == char:
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
        elif query.startswith("--", i):
            end = query.find("\n", i)
            i = n if end < 0 else end + 1
        elif query.startswith("/*", i):
            depth, i = 1, i + 2
            while depth:
                if i >= n:
                    raise ProgrammingError("Unterminated comment in SQL.")
                if query.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif query.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        elif char == "$" and _POSITIONAL_RE.match(query, i):
            raise ProgrammingError(
                "$N positional parameters cannot be inlined; use %s or ?."
            )
        elif char == "$" and (match := _DOLLAR_QUOTE_RE.match(query, i)):
            end = query.find(match.group(), match.end())
            if end < 0:
                raise ProgrammingError("Unterminated dollar-quoted text in SQL.")
            i = end + len(match.group())
        else:
            i += 1
    return positions


def _check_count(used, params):
    if used != len(params):
        raise ProgrammingError(
            "The SQL statement has %d placeholders but %d parameters were "
            "supplied." % (used, len(params))
        )


def inline_params(query, params):
    """
    Substitute *params* into *query*, so substituted values are never
    rescanned for placeholders.

    Django's SQL uses ``%s`` placeholders (and ``%%`` for a literal percent);
    the backend's own catalog queries use DuckDB's ``?``.  Like the bound
    path — which turns ``%s`` into ``?`` and hands both to DuckDB — a query
    with any ``%s`` is taken as Django style, anything else as ``?`` style.
    """
    params = list(params)
    if not any(m.group() == "%s" for m in _PARAM_RE.finditer(query)):
        # base._convert_query() still unescapes %% on this path.
        query = query.replace("%%", "%")
        positions = _qmark_positions(query)
        _check_count(len(positions), params)
        parts, start = [], 0
        for pos, value in zip(positions, params):
            parts.append(query[start:pos])
            parts.append(sql_literal(value))
            start = pos + 1
        parts.append(query[start:])
        return "".join(parts)

    values = iter(params)
    used = 0

    def replace(match):
        nonlocal used
        if match.group() == "%%":
            return "%"
        try:
            value = next(values)
        except StopIteration:
            raise ProgrammingError(
                "Not enough parameters for the SQL statement: got %d."
                % len(params)
            ) from None
        used += 1
        return sql_literal(value)

    sql = _PARAM_RE.sub(replace, query)
    _check_count(used, params)
    return sql
