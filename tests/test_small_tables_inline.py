"""A table of 50 rows or fewer passes through inline, whatever its size (L-390).

A 34-row `list_repos` from jcodemunch came back as a handle: its compact
(MUNCH) text was 8,130 bytes against the 8,000-byte line, so reading 34 rows
took two more calls. A handle pays off only when the agent would otherwise
read rows it does not need; a table this short is read whole either way.

Both routes that handle-ify (the MCP proxy and the gateway) ask the sniffer
the same question, so the rule lives there once.
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from jmunch_mcp.config import Config, UpstreamConfig
from jmunch_mcp.gateway.handleify import maybe_handleify
from jmunch_mcp.meta import SavingsTracker
from jmunch_mcp.proxy import Proxy
from jmunch_mcp.registry import HandleRegistry
from jmunch_mcp.sniffer import INLINE_MAX_ROWS, table_row_count

THRESHOLD = 100  # tokens, so 400 bytes: every payload below is over it


def _proxy(tmp_path: Path) -> Proxy:
    p = Proxy(Config(upstream=UpstreamConfig(command="noop"), threshold_tokens=THRESHOLD))
    p.tracker = SavingsTracker(path=tmp_path / "_savings.json")
    return p


def _through_proxy(tmp_path: Path, text: str) -> bool:
    """True when the proxy passed `text` through unchanged."""
    p = _proxy(tmp_path)
    p._pending[2] = "tools/call"
    msg = {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": text}]}}
    return p._maybe_rewrite_response(msg) is msg


def _through_gateway(tmp_path: Path, text: str) -> bool:
    """True when the gateway passed `text` through unchanged."""
    out = maybe_handleify(
        text,
        registry=HandleRegistry(),
        tracker=SavingsTracker(path=tmp_path / "_g.json"),
        threshold_tokens=THRESHOLD,
    )
    return out is None


def _json_rows(n: int) -> str:
    return json.dumps(
        [{"repo": f"local/repo{i}", "path": "C:\\Users\\x\\proj\\" + "p" * 60, "files": i} for i in range(n)]
    )


def _munch(n: int, *, multiline_cell: bool = False) -> str:
    """A jcodemunch MUNCH payload: header, legends, scalars, one table."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for i in range(n):
        name = f"repo{i}\nsecond line" if multiline_cell and i == 0 else f"repo{i}"
        w.writerow(["t", f"@7repo{i}", name, 1200 + i, "@1", "@4"])
    return (
        "#MUNCH/1 tool=list_repos enc=gen1\n\n"
        "@1=" + "a" * 40 + "\n@4=2026-11-30T12:00:00\n@7=local/\n\n"
        f"count={n} visibility=all __tables=t:repos:repo|display_name|file_count|git_head|indexed_at\n\n"
        + buf.getvalue().rstrip("\n")
    )


def test_the_reported_shape_passes_inline():
    """The reported case: 34 MUNCH rows, over the byte line."""
    text = _munch(34)
    assert len(text) > THRESHOLD * 4
    assert table_row_count(text) == 34


def test_a_short_table_passes_inline_on_both_routes(tmp_path):
    for text in (_json_rows(INLINE_MAX_ROWS), _munch(INLINE_MAX_ROWS), _munch(34)):
        assert len(text) > THRESHOLD * 4
        assert _through_proxy(tmp_path, text)
        assert _through_gateway(tmp_path, text)


def test_a_wrapped_short_table_passes_inline(tmp_path):
    text = json.dumps({"results": json.loads(_json_rows(12)), "count": 12})
    assert _through_proxy(tmp_path, text)
    assert _through_gateway(tmp_path, text)


def test_one_row_over_the_line_still_becomes_a_handle(tmp_path):
    for text in (_json_rows(INLINE_MAX_ROWS + 1), _munch(INLINE_MAX_ROWS + 1)):
        assert not _through_proxy(tmp_path, text)
        assert not _through_gateway(tmp_path, text)


def test_a_quoted_newline_is_one_row():
    assert table_row_count(_munch(3, multiline_cell=True)) == 3


def _munch_two_tables(first: int, second: int, *, query: str = "q") -> str:
    """Two tables, as jcodemunch writes them: the joined `__tables` value holds
    a comma, so the encoder quotes it."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for i in range(first):
        w.writerow(["t", f"sym{i}", f"@1f{i}.py", i])
    for i in range(second):
        w.writerow(["u", f"@1f{i}.py", i])
    quoted_query = '"' + query.replace('"', '""') + '"' if " " in query else query
    return (
        "#MUNCH/1 tool=search_symbols enc=gen1\n\n@1=src/pkg/\n\n"
        f'query={quoted_query} count={first} __tables="t:symbols:name|file|line,u:files:file|n"\n\n'
        + buf.getvalue().rstrip("\n")
    )


def test_every_table_of_a_multi_table_payload_is_counted(tmp_path):
    """Review finding 1: a quoted `__tables` lost its first tag, so a
    1,000-row first table counted as the 3 rows of the second and went inline."""
    assert table_row_count(_munch_two_tables(30, 3)) == 33
    assert table_row_count(_munch_two_tables(1000, 3)) == 1003
    assert _through_proxy(tmp_path, _munch_two_tables(30, 3))
    big = _munch_two_tables(1000, 3)
    assert not _through_proxy(tmp_path, big)
    assert not _through_gateway(tmp_path, big)


def test_a_decoy_tables_key_inside_a_scalar_is_not_read():
    """Review finding 4: `__tables=` inside an earlier quoted value."""
    text = _munch_two_tables(30, 3, query="find __tables=z here")
    assert table_row_count(text) == 33


def test_a_cell_over_the_csv_limit_does_not_raise(tmp_path):
    """Review finding 2: a cell over csv's 131,072-character field limit
    raised out of the proxy and ended the session. It is not a table we can
    count, so the byte rule applies."""
    text = (
        "#MUNCH/1 tool=t enc=gen1\n\ncount=5 __tables=t:items:name|body\n\n"
        + "t,a," + "x" * 200_000 + "\n"
        + "\n".join(f"t,b{i},y" for i in range(4))
    )
    assert table_row_count(text) is None
    assert not _through_proxy(tmp_path, text)
    assert not _through_gateway(tmp_path, text)


def test_a_short_table_beside_a_large_field_is_not_exempt(tmp_path):
    """Review finding 3: ten rows beside a 500 KB field are a 500 KB payload."""
    text = json.dumps({"results": [{"a": i} for i in range(10)], "blob": "z" * 500_000})
    assert table_row_count(json.loads(text)) is None
    assert not _through_proxy(tmp_path, text)
    assert not _through_gateway(tmp_path, text)


def test_text_that_is_not_a_table_is_unchanged(tmp_path):
    """Only a table is exempt: a long MUNCH payload with no rows, and plain
    text whose lines happen to look like `t,...`, still become handles."""
    no_rows = "#MUNCH/1 tool=get_repo_outline enc=gen1\n\n" + "summary=" + "x" * 2000
    plain = "\n".join(f"t,line {i}" for i in range(10)) + "\n" + "y" * 2000
    for text in (no_rows, plain):
        assert table_row_count(text) is None
        assert not _through_proxy(tmp_path, text)
        assert not _through_gateway(tmp_path, text)
