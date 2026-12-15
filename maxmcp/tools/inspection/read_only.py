"""Read-only helpers for learning the mx API and class parameters."""

from __future__ import annotations

from typing import Any

from ... import mx
from ...server import mcp
from ._class_kinds import ClassKind
from .parameters import parameters


@mcp.tool()
def mx_help(name: str = "", query: str = "", limit: int = 3) -> str:
    """List mx tools by group, show a manual, or search by keyword without contacting 3ds Max.

    Leave name and query empty for the group list. Pass name for a group or tool manual,
    or pass query to search by keyword or task. Limit controls the number of search manuals.
    """
    name, query = name.strip(), query.strip()
    if name and query:
        raise ValueError("Pass either name or query, not both.")
    if query:
        return mx.find_tools(query, limit=limit)
    return mx.help(name)


@mcp.tool()
def describe_class(
    class_name: str,
    kind: ClassKind | None = None,
    query: str = "",
    offset: int = 0,
    limit: int = 400,
) -> dict[str, Any]:
    """Describe a 3ds Max class's parameters without adding an object to the scene.

    Pass the MAXScript class name (for example Helix) and its category (shape).
    To look up a class by name alone, omit kind. Do not pass an empty string.
    Use query to filter by parameter name or label, and follow next_offset when a page is full.
    """
    class_name = class_name.strip()
    if not class_name:
        raise ValueError("class_name is required.")
    return parameters(action="describe", class_name=class_name, kind=kind or "", query=query, offset=offset, limit=limit)
