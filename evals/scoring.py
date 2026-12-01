"""
Result comparison for the evaluation harness.

A case passes when the pipeline's rows match the reference query's rows,
regardless of how the SQL was written:

- values are normalised (numbers rounded to 2 decimals, dates as ISO
  strings, strings stripped), so ``1200``, ``1200.0`` and
  ``Decimal('1200.00')`` are equal;
- column names and column order don't matter;
- extra columns are tolerated (``SELECT id, name`` answers "which
  products?" as well as ``SELECT name``): some choice of the actual
  columns must reproduce the expected rows;
- row order matters only when the case says ``ordered = true``.
"""

import itertools
from datetime import date, datetime
from decimal import Decimal

Row = tuple[object, ...]

# Above this many actual columns, don't search column subsets.
MAX_COLUMNS_SEARCHED = 12


def normalise(value: object) -> object:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int | float | Decimal):
        return round(float(value), 2)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, str):
        return value.strip()
    return repr(value)


def _canonical_row(row: Row) -> tuple[str, ...]:
    # Column order doesn't matter: compare each row as a sorted bag of
    # values.
    return tuple(sorted(repr(v) for v in row))


def rows_match(expected: list[Row], actual: list[Row], *, ordered: bool) -> bool:
    if len(expected) != len(actual):
        return False
    if not expected:
        return True
    width = len(expected[0])
    actual_width = len(actual[0])
    if actual_width < width or actual_width > MAX_COLUMNS_SEARCHED:
        return False

    want = [_canonical_row(tuple(normalise(v) for v in row)) for row in expected]
    if not ordered:
        want.sort()
    for columns in itertools.combinations(range(actual_width), width):
        got = [
            _canonical_row(tuple(normalise(row[i]) for i in columns)) for row in actual
        ]
        if not ordered:
            got.sort()
        if got == want:
            return True
    return False
