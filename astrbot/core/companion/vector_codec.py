"""Decode numeric arrays without retaining authorization, text or coordinates."""

import base64
import hashlib
import json
import math
import struct
import sys
from array import array

from pydantic_core import from_json

try:
    from ._iris_vector import freeze as _freeze
    from ._iris_vector import valid as _valid
except (ImportError, OSError):
    _freeze = _valid = None


# Self-describing SQLite BLOBs. Legacy JSON remains the default writer
# until all readers (including rollback targets) can consume this version.
_F32 = b"IRISF32\x01"
_HEADER = struct.Struct("<8sI32s")


def exact_f32_blob(values):
    """Return a checked little-endian representation, or None on precision loss.

    Args:
        values: Finite numeric coordinates in their current scoring order.

    Returns:
        A versioned blob only when every coordinate round-trips exactly.
    """
    if not isinstance(values, (list, tuple)) or not values:
        return None
    try:
        packed = array("f", values)
    except (TypeError, OverflowError, ValueError):
        return None
    if packed.itemsize != 4 or not any(packed):
        return None
    for before, after in zip(values, packed, strict=True):
        if (
            type(before) not in (float, int)
            or before != after
            or not math.isfinite(after)
        ):
            return None
    if sys.byteorder != "little":
        packed.byteswap()
    body = packed.tobytes()
    return _HEADER.pack(_F32, len(values), hashlib.sha256(body).digest()) + body


def _decode_f32(raw):
    """Verify framing and integrity before allocating the coordinate array."""
    if len(raw) < _HEADER.size:
        return None
    version, count, checksum = _HEADER.unpack_from(raw)
    if version != _F32 or not count or len(raw) != _HEADER.size + count * 4:
        return None
    body = memoryview(raw)[_HEADER.size :]
    if hashlib.sha256(body).digest() != checksum:
        return None
    values = array("f")
    if values.itemsize != 4:
        return None
    values.frombytes(body)
    if sys.byteorder != "little":
        values.byteswap()
    if not any(values) or not all(map(math.isfinite, values)):
        return None
    return tuple(values)


def decode_vector(raw, *, validate_only=False):
    """Return an immutable finite nonzero vector, or a boolean for diagnostics.

    The native fast path accepts only exact float lists. Preserve stdlib
    handling of integer conversion, unusual encodings and parser limits.
    """
    try:
        if isinstance(raw, (bytearray, memoryview)):
            raw = bytes(raw)
        if isinstance(raw, bytes) and raw.startswith(_F32):
            decoded = _decode_f32(raw)
            return decoded is not None if validate_only else decoded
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


def compact_embedding_receipt(receipt):
    """Prepare an exact archive candidate without changing the live writer.

    Args:
        receipt: A parsed numeric embedding receipt from the action ledger.

    Returns:
        A smaller reversible receipt, or the original for all other outcomes.
    """
    if not isinstance(receipt, dict) or receipt.get("state") != "acknowledged":
        return receipt
    values = receipt.get("values")
    if (
        "pruned" in receipt
        or "values_f32" in receipt
        or not isinstance(values, list)
        or not all(type(value) is float for value in values)
    ):
        return receipt
    blob = exact_f32_blob(values)
    if blob is None:
        return receipt
    encoded = base64.b64encode(blob).decode("ascii")
    if len(encoded) + 6 >= len(json.dumps(values, separators=(",", ":"))):
        return receipt
    compact = dict(receipt)
    del compact["values"]
    compact["values_f32"] = encoded
    return compact


def expand_embedding_receipt(receipt):
    """Restore a compact acknowledged receipt after its ordinary authority checks.

    Args:
        receipt: JSON from the numeric embedding namespace only.

    Returns:
        The complete original numeric result, or an unchanged legacy receipt.

    Raises:
        ValueError: A compact receipt is ambiguous, corrupt or incomplete.
    """
    if not isinstance(receipt, dict) or "values_f32" not in receipt:
        return receipt
    if (
        receipt.get("state") != "acknowledged"
        or "values" in receipt
        or "pruned" in receipt
        or not isinstance(receipt["values_f32"], str)
    ):
        raise ValueError("Invalid compact embedding receipt")
    values = _decode_f32(base64.b64decode(receipt["values_f32"], validate=True))
    if values is None:
        raise ValueError("Invalid compact embedding coordinates")
    expanded = dict(receipt)
    del expanded["values_f32"]
    expanded["values"] = list(values)
    return expanded


def checked_embedding_receipt(receipt):
    """Validate a settled embedding before replay or irreversible pruning.

    Args:
        receipt: Parsed receipt from an acknowledged numeric embedding job.

    Returns:
        A verified pruning marker or the complete expanded receipt.

    Raises:
        ValueError: State, marker or numeric payload is ambiguous or invalid.
    """
    if not isinstance(receipt, dict) or receipt.get("state") != "acknowledged":
        raise ValueError("Invalid embedding receipt state")
    if "pruned" in receipt:
        if (
            receipt["pruned"] is not True
            or "values" in receipt
            or "values_f32" in receipt
            or type(receipt.get("dim")) is not int
            or receipt["dim"] < 1
        ):
            raise ValueError("Invalid pruned embedding receipt")
        return receipt
    if "values_f32" in receipt:
        return expand_embedding_receipt(receipt)
    values = receipt.get("values")
    try:
        valid = (
            isinstance(values, (list, tuple))
            and any(values)
            and all(type(x) in (int, float) and math.isfinite(x) for x in values)
        )
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("Invalid stored numeric vector")
    return receipt
