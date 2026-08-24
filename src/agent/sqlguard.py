"""Read-only enforcement for the SQL that reaches a dataset's DuckDB connection.

The agent writes its own SQL, and the "DO NOT make any DML statements" line in
its prompt is only a prompt -- a cell in an uploaded spreadsheet can talk the
model out of it. DuckDB has no read-only mode for an in-memory database, so the
guarantee has to be enforced here, on the statement text, before it runs.

Two rules, and both are needed:

* the statement must START with a read-only keyword, and
* there must be exactly ONE statement. ``SELECT 1; DROP TABLE t`` satisfies a
  naive prefix check but DuckDB executes both halves, so a prefix test alone is
  not a guard at all.
"""
import re

_READONLY_PREFIX = re.compile(
    r"^\s*(select|with|pragma|explain|describe|show|summarize)\b", re.IGNORECASE
)

# Blanked out before looking for a statement separator, so a semicolon inside a
# string literal ('a;b'), a quoted identifier, or a comment is never mistaken for
# the start of a second statement.
_LITERAL_OR_COMMENT = re.compile(
    r"'(?:[^']|'')*'"        # 'string literal', '' escapes an inner quote
    r'|"(?:[^"]|"")*"'       # "quoted identifier"
    r"|--[^\n]*"             # -- line comment
    r"|/\*.*?\*/",           # /* block comment */
    re.DOTALL,
)


def is_readonly(sql: str) -> bool:
    """Whether ``sql`` is exactly one read-only statement."""
    if not sql or not _READONLY_PREFIX.match(sql):
        return False
    _, _, trailing = _LITERAL_OR_COMMENT.sub(" ", sql).partition(";")
    return not trailing.strip()
