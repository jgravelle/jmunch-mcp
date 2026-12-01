"""Content sniffer: classify an upstream payload so the dispatcher can route
it to the right backend. Heuristic, cheap, and deliberately conservative —
ambiguous shapes fall through to `UNKNOWN` (passthrough).

Inputs are already-parsed JSON values, except `table_row_count`, which also
reads MUNCH text (the jcodemunch suite's compact wire format) as given.
"""
from __future__ import annotations

import csv
import io
from enum import Enum
from typing import Any


class Kind(str, Enum):
    TABULAR = "tabular"
    TEXT = "text"
    JSON = "json"
    UNKNOWN = "unknown"


# Minimum array length that qualifies as "tabular" (below this, it's just a
# small list and not worth handle-ifying).
_TABULAR_MIN_ROWS = 5

# Minimum text length (in characters) to classify as a text corpus; below this,
# strings pass through as normal.
_TEXT_MIN_CHARS = 1000


def classify(payload: Any) -> Kind:
    if isinstance(payload, list):
        if _is_tabular_array(payload):
            return Kind.TABULAR
        if len(payload) >= _TABULAR_MIN_ROWS:
            # Homogeneous scalar or mixed — treat as JSON tree.
            return Kind.JSON
        return Kind.UNKNOWN

    if isinstance(payload, dict):
        # Common MCP wrapper: {"items": [...]} or {"results": [...]} etc.
        inner = _unwrap_array(payload)
        if inner is not None and _is_tabular_array(inner):
            return Kind.TABULAR
        return Kind.JSON

    if isinstance(payload, str):
        return Kind.TEXT if len(payload) >= _TEXT_MIN_CHARS else Kind.UNKNOWN

    return Kind.UNKNOWN


def _is_tabular_array(arr: list[Any]) -> bool:
    if len(arr) < _TABULAR_MIN_ROWS:
        return False
    if not all(isinstance(row, dict) for row in arr):
        return False
    # Require at least some shared keys across rows (homogeneous-ish).
    first_keys = set(arr[0].keys())
    if not first_keys:
        return False
    shared = first_keys.copy()
    for row in arr[1:20]:  # sample
        shared &= set(row.keys())
        if not shared:
            return False
    return True


def _unwrap_array(obj: dict[str, Any]) -> list[Any] | None:
    """If a dict has exactly one array-valued field (or a conventional name),
    return it so we can test for tabularity."""
    for key in ("items", "results", "rows", "data", "records"):
        val = obj.get(key)
        if isinstance(val, list):
            return val
    array_fields = [v for v in obj.values() if isinstance(v, list)]
    if len(array_fields) == 1:
        return array_fields[0]
    return None


# (L-390) A table this short passes through inline whatever its byte size: a
# handle saves only the rows the agent would otherwise skip, and a short table
# is read whole either way. A 34-row jcodemunch `list_repos` (8,130 bytes of
# MUNCH text) cost two extra calls to read through a handle.
INLINE_MAX_ROWS = 50

_MUNCH_HEADER = "#MUNCH/"


def table_row_count(payload: Any) -> int | None:
    """Rows in a tabular payload, or None when it is not a table.

    Reads a JSON value (an array of row objects, or one wrapped in a dict) and
    jcodemunch-suite MUNCH text, whose tables are CSV records tagged by the
    one-character tags its `__tables=` scalar declares. A MUNCH payload that
    declares no table, or whose tables hold no rows, is not a table.
    """
    if isinstance(payload, str):
        return _munch_row_count(payload)
    rows = extract_rows(payload)
    return None if rows is None else len(rows)


def inline_by_rows(payload: Any, kind: Kind) -> bool:
    """True when a payload over the byte threshold is a table short enough to
    pass through inline. The one rule both handle-ifying routes ask."""
    if kind not in (Kind.TABULAR, Kind.TEXT):
        return False
    rows = table_row_count(payload)
    return rows is not None and rows <= INLINE_MAX_ROWS


def _munch_row_count(text: str) -> int | None:
    if not text.startswith(_MUNCH_HEADER):
        return None
    sections = text.split("\n\n")
    tags: set[str] = set()
    body_start = None
    for i, section in enumerate(sections[1:], start=1):
        for token in section.split():
            if token.startswith("__tables="):
                for spec in token[len("__tables="):].split(","):
                    tag = spec.split(":", 1)[0]
                    if len(tag) == 1:
                        tags.add(tag)
                body_start = i + 1
                break
        if body_start is not None:
            break
    if not tags or body_start is None:
        return None
    count = 0
    reader = csv.reader(io.StringIO("\n\n".join(sections[body_start:])))
    for row in reader:
        if row and row[0] in tags:
            count += 1
    return count or None


def extract_rows(payload: Any) -> list[dict[str, Any]] | None:
    """Return the row array for a payload classified as TABULAR, else None."""
    if isinstance(payload, list) and _is_tabular_array(payload):
        return payload
    if isinstance(payload, dict):
        arr = _unwrap_array(payload)
        if arr is not None and _is_tabular_array(arr):
            return arr
    return None
