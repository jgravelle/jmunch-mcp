"""Content sniffer: classify an upstream payload so the dispatcher can route
it to the right backend. Heuristic, cheap, and deliberately conservative —
ambiguous shapes fall through to `UNKNOWN` (passthrough).

Inputs are already-parsed JSON values, except `table_row_count`, which also
reads MUNCH text (the jcodemunch suite's compact wire format) as given.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from enum import Enum
from typing import Any, Iterator

log = logging.getLogger("jmunch.sniffer")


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

# Everything outside the rows (a wrapper dict's other fields, MUNCH scalars)
# must stay under this, or the payload is not "a short table": ten rows beside
# a 500 KB sibling field are a 500 KB payload (L-390 review).
_INLINE_MAX_SIDE_BYTES = 2048

_MUNCH_HEADER = "#MUNCH/"


def table_row_count(payload: Any) -> int | None:
    """Rows in a tabular payload, or None when it is not a table.

    Reads a JSON value (an array of row objects, or one wrapped in a dict) and
    jcodemunch-suite MUNCH text, whose tables are CSV records tagged by the
    one-character tags its `__tables=` scalar declares. A MUNCH payload that
    declares no table, or whose tables hold no rows, is not a table, and
    neither is one whose content outside the rows is over
    `_INLINE_MAX_SIDE_BYTES`.
    """
    if isinstance(payload, str):
        return _munch_row_count(payload)
    rows = extract_rows(payload)
    if rows is None:
        return None
    if isinstance(payload, dict):
        side = {k: v for k, v in payload.items() if v is not rows}
        if len(json.dumps(side, default=str)) > _INLINE_MAX_SIDE_BYTES:
            return None
    return len(rows)


def inline_by_rows(payload: Any, kind: Kind) -> bool:
    """True when a payload over the byte threshold is a table short enough to
    pass through inline. The one rule both handle-ifying routes ask.

    Never raises: a payload it cannot read is not exempt, so the byte rule
    applies as it did before L-390.
    """
    if kind not in (Kind.TABULAR, Kind.TEXT):
        return False
    try:
        rows = table_row_count(payload)
    except Exception:
        log.debug("row count failed; the byte rule applies", exc_info=True)
        return False
    return rows is not None and rows <= INLINE_MAX_ROWS


def _munch_row_count(text: str) -> int | None:
    if not text.startswith(_MUNCH_HEADER):
        return None
    sections = text.split("\n\n")[1:]
    # Legends (`@N=`, `$N=`) come first, then the one scalar line, then tables.
    scalars_at = None
    for i, section in enumerate(sections):
        lines = [ln for ln in section.split("\n") if ln]
        if lines and not all(ln[0] in "@$" for ln in lines):
            scalars_at = i
            break
    if scalars_at is None:
        return None
    scalar_line = sections[scalars_at]
    if len(scalar_line) > _INLINE_MAX_SIDE_BYTES:
        return None
    specs = dict(_iter_kv_tokens(scalar_line)).get("__tables")
    if not specs:
        return None
    tags: set[str] = set()
    for spec in specs.split(","):
        tag = spec.split(":", 1)[0]
        if len(tag) != 1:
            return None  # a spec we cannot read: not a table we can count
        tags.add(tag)
    count = 0
    try:
        for row in csv.reader(io.StringIO("\n\n".join(sections[scalars_at + 1:]))):
            if row and row[0] in tags:
                count += 1
    except csv.Error:
        return None  # e.g. a cell over the csv field limit
    return count or None


def _iter_kv_tokens(line: str) -> Iterator[tuple[str, str]]:
    """`key=value` pairs from a MUNCH scalar line, quoted values unescaped.

    The same rule as jcodemunch's `encoding.format._iter_kv_tokens` (copied,
    since jmunch-mcp does not depend on jcodemunch): a value is quoted when it
    holds a comma, space or quote, with `""` for a quote and `\\n`, `\\r`,
    `\\\\` escapes. Two or more tables make `__tables` quoted.
    """
    i, n = 0, len(line)
    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            break
        j = line.find("=", i)
        if j < 0:
            break
        key = line[i:j]
        i = j + 1
        if i < n and line[i] == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                ch = line[i]
                if ch == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                if ch == "\\" and i + 1 < n and line[i + 1] in "nr\\":
                    buf.append({"n": "\n", "r": "\r", "\\": "\\"}[line[i + 1]])
                    i += 2
                    continue
                buf.append(ch)
                i += 1
            yield key, "".join(buf)
        else:
            start = i
            while i < n and not line[i].isspace():
                i += 1
            yield key, line[start:i]


def extract_rows(payload: Any) -> list[dict[str, Any]] | None:
    """Return the row array for a payload classified as TABULAR, else None."""
    if isinstance(payload, list) and _is_tabular_array(payload):
        return payload
    if isinstance(payload, dict):
        arr = _unwrap_array(payload)
        if arr is not None and _is_tabular_array(arr):
            return arr
    return None
