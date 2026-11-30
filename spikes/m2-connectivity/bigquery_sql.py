"""Positive grammar for Release A's single-SELECT free analysis surface."""
import re

from tool_contracts import ToolFailure


# Keep this deliberately small: adding a production expands executable SQL.
# A table position always consumes a quoted three-part published view name.
_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,127}"
_COLUMN = rf"{_NAME}(?:\.{_NAME})?"
_TABLE = r"`([a-z][a-z0-9-]{4,28}[a-z0-9]\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+)`"
_VALUE = rf"(?:{_COLUMN}|[0-9]+(?:\.[0-9]+)?|'[A-Za-z0-9 _-]{{0,128}}')"
_ALIAS = rf"(?:\s+AS\s+{_NAME})?"
_PROJECTION = rf"(?:\*|{_COLUMN}|(?:COUNT|SUM|AVG|MIN|MAX)\s*\(\s*(?:\*|{_COLUMN})\s*\)){_ALIAS}"
_TABLE_ALIAS = rf"(?:\s+(?:AS\s+)?{_NAME})?"
_CONDITION = rf"{_COLUMN}\s*(?:<>|!=|<=|>=|=|<|>)\s*{_VALUE}"
_SELECT = re.compile(
    rf"SELECT\s+{_PROJECTION}(?:\s*,\s*{_PROJECTION})*"
    rf"\s+FROM\s+{_TABLE}{_TABLE_ALIAS}"
    rf"(?:\s+(?:(?:INNER|LEFT)\s+)?JOIN\s+{_TABLE}{_TABLE_ALIAS}\s+ON\s+{_COLUMN}\s*=\s*{_COLUMN})?"
    rf"(?:\s+WHERE\s+{_CONDITION}(?:\s+AND\s+{_CONDITION})*)?"
    rf"(?:\s+GROUP\s+BY\s+{_COLUMN}(?:\s*,\s*{_COLUMN})*)?"
    rf"(?:\s+ORDER\s+BY\s+{_COLUMN}(?:\s+(?:ASC|DESC))?)?"
    rf"(?:\s+LIMIT\s+[0-9]{{1,6}})?",
    re.IGNORECASE | re.ASCII,
)


def validate_read_query(sql, published_views):
    if not isinstance(sql, str) or len(sql) > 8192:
        raise ToolFailure("INVALID_ARGUMENT")
    match = _SELECT.fullmatch(sql.strip())
    if match is None:
        raise ToolFailure("INVALID_ARGUMENT")
    if any(view not in published_views for view in match.groups() if view is not None):
        raise ToolFailure("RESOURCE_NOT_ALLOWED")
