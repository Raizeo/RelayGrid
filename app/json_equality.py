"""Equality of JSON values that survives a PostgreSQL JSONB round trip."""

from decimal import Decimal
from typing import Any


def _is_number(value: Any) -> bool:
    # bool is a subclass of int in Python, but true and 1 are different in JSON.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _exact(value: int | float) -> Decimal:
    # repr() is what json.dumps() sends to the database, so 1e23 has to equal the
    # integer 10**23 that JSONB returns. Comparing 1e23 == 10**23 directly is False.
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(value)


def json_equal(left: Any, right: Any) -> bool:
    """Compare two parsed JSON values.

    Numbers are equal when their decimal values are: ``100``, ``100.0`` and ``1e2``
    are the same, and so are ``0`` and ``-0.0``. Nothing is rounded. Booleans never
    equal numbers, object keys may be in any order, and arrays must be in the same
    order. It uses a stack instead of recursion, so nesting can't exhaust it.
    """
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if _is_number(a) and _is_number(b):
            if _exact(a) != _exact(b):
                return False
        elif type(a) is not type(b):
            return False
        elif isinstance(a, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b))
        elif a != b:
            return False
    return True
