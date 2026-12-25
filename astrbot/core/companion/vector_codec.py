"""Decode numeric arrays without retaining authorization, text or coordinates."""

import json
import math

from pydantic_core import from_json

try:
    from ._iris_vector import freeze as _freeze
    from ._iris_vector import valid as _valid
except (ImportError, OSError):
    _freeze = _valid = None


def decode_vector(raw, *, validate_only=False):
    """Return an immutable finite nonzero vector, or a boolean for diagnostics.

    The native fast path accepts only exact float lists. Preserve stdlib
    handling of integer conversion, unusual encodings and parser limits.
    """
    try:
        try:
            values = from_json(raw, allow_inf_nan=False, cache_strings=False)
        except (ValueError, TypeError):
            values = json.loads(raw)
        if type(values) is not list or not values:
            return False if validate_only else None
        check = _valid if validate_only else _freeze
        if check is not None:
            result = check(values)
            if result is not NotImplemented:
                return result
        if not all(
            type(x) in (int, float) and math.isfinite(x) for x in values
        ) or not any(values):
            return False if validate_only else None
        return True if validate_only else tuple(map(float, values))
    except (ValueError, TypeError, RecursionError, OverflowError):
        return False if validate_only else None
