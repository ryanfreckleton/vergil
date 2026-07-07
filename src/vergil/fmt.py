"""Output formatting helpers, tuned for agent (token-efficient) consumption.

Follows the AXI (Agent eXperience Interface) approach: prefer the compact
TOON-style format over JSON for default output, keep schemas minimal,
truncate long values with explicit size hints and escape hatches, and end
state-changing commands with a `hint:` line suggesting plausible next steps.

JSON remains available behind `--json` as a stable, machine-parseable
escape hatch.
"""

from __future__ import annotations

from typing import Any

DEFAULT_TRUNCATE = 120


def kv(items: dict[str, Any]) -> str:
    """Render a flat object as `key: value` lines.

    None and empty-string values are dropped (definitive empty state belongs
    on its own dedicated line, not as a blank value). Multi-line strings are
    rendered as a `key:` header followed by indented lines.
    """
    lines: list[str] = []
    for k, v in items.items():
        if v is None or v == "":
            continue
        if isinstance(v, str) and "\n" in v:
            lines.append(f"{k}:")
            for line in v.splitlines():
                lines.append(f"  {line}")
        else:
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


def _csv_field(v: Any) -> str:
    s = "" if v is None else str(v)
    if any(c in s for c in (",", "\n", '"')):
        escaped = s.replace('"', '""').replace("\n", " ")
        return f'"{escaped}"'
    return s


def table(
    name: str,
    rows: list[dict[str, Any]],
    schema: list[str],
    current_idx: int | None = None,
) -> str:
    """TOON-style tabular block.

    `name[N]{f1,f2,...}:` header, indented CSV rows. Marks `current_idx`
    with a leading `*`. Empty rows yield `(0 items)` for an unambiguous
    empty state.
    """
    header = f"{name}[{len(rows)}]{{{','.join(schema)}}}:"
    if not rows:
        return f"{header}\n  (0 items)"
    lines = [header]
    for i, row in enumerate(rows):
        marker = "*" if current_idx == i else " "
        values = [_csv_field(row.get(field)) for field in schema]
        lines.append(f"  {marker}{i},{','.join(values)}")
    return "\n".join(lines)


def truncate(s: str, max_chars: int = DEFAULT_TRUNCATE) -> str:
    """Truncate `s` with an explicit `(+N more; --full)` suffix when cut."""
    if len(s) <= max_chars:
        return s
    return f"{s[:max_chars]}… (+{len(s) - max_chars} chars; --full)"


def summary(s: str, max_chars: int = DEFAULT_TRUNCATE) -> str:
    """First line of `s`, truncated. Used for table cells / one-line previews."""
    first = s.strip().split("\n", 1)[0]
    return truncate(first, max_chars)


def hint(*cmds: str) -> str:
    """Format a `hint:` line suggesting follow-up commands. Empty → ''."""
    cmds = tuple(c for c in cmds if c)
    if not cmds:
        return ""
    return "hint: " + "  ·  ".join(cmds)


def join(*blocks: str) -> str:
    """Join non-empty blocks with single newlines. Trailing newline omitted."""
    return "\n".join(b for b in blocks if b)
