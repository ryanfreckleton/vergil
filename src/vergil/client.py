"""Connect to a running Neovim and drive vergil's Lua runtime.

Every operation is one `exec_lua` call into `_G.vergil.*` (see
lua/vergil.lua). Python resolves paths, validates input, and shapes
arguments; nvim does the rest in a single round trip.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pynvim

_RUNTIME_LUA: str | None = None


def _runtime_lua() -> str:
    """Read and cache the Lua module that defines `_G.vergil.*`."""
    global _RUNTIME_LUA
    if _RUNTIME_LUA is None:
        _RUNTIME_LUA = importlib.resources.files("vergil").joinpath("lua/vergil.lua").read_text()
    return _RUNTIME_LUA


LEVEL_HL = {
    "info": "Normal",
    "warn": "WarningMsg",
    "error": "ErrorMsg",
}


class NvimNotFoundError(RuntimeError):
    """No running nvim instance was discoverable."""


class NvimBusyError(RuntimeError):
    """nvim waits for the user and cannot run a command now."""


def find_socket(explicit: str | None = None) -> str:
    """Resolve an nvim socket path.

    Order: explicit arg → $NVIM → $NVIM_LISTEN_ADDRESS → XDG runtime
    directory glob → /tmp glob.
    """
    if explicit:
        return explicit
    for env in ("NVIM", "NVIM_LISTEN_ADDRESS"):
        v = os.environ.get(env)
        if v:
            return v

    candidates: list[Path] = []
    runtime = Path(f"/run/user/{os.getuid()}")
    if runtime.exists():
        candidates.extend(sorted(runtime.glob("nvim.*.0")))
    candidates.extend(sorted(Path("/tmp").glob("nvim*.sock")))
    if not candidates:
        raise NvimNotFoundError(
            "No running nvim found. Start nvim with `--listen /tmp/nvim.sock` "
            "or set NVIM_LISTEN_ADDRESS, or pass --socket PATH."
        )
    return str(candidates[0])


def connect(socket_path: str | None = None) -> "pynvim.Nvim":
    """Attach to a running nvim and install the Lua runtime.

    The install is idempotent: one extra round trip per connect keeps
    vergil free of any state outside nvim.
    """
    import pynvim

    nvim = pynvim.attach("socket", path=find_socket(socket_path))
    # At a hit-enter or "-- More --" prompt nvim answers no request until
    # the user presses a key, so every command would hang with no timeout.
    # nvim_get_mode is one of the few calls that still answers there.
    mode = nvim.request("nvim_get_mode")
    if mode.get("blocking"):
        nvim.close()
        raise NvimBusyError(
            f"nvim waits for input (mode {mode.get('mode')!r}), most likely at a "
            "hit-enter prompt; press Enter in nvim, then retry"
        )
    nvim.exec_lua(_runtime_lua())
    return nvim


def call(nvim: "pynvim.Nvim", fn: str, *args: Any) -> Any:
    """Invoke `vergil.<fn>(...)` inside nvim and return its result.

    None values inside dict arguments are dropped: inside a table they
    would arrive as the truthy `vim.NIL`, not Lua `nil`.
    """
    args = tuple(
        {k: v for k, v in a.items() if v is not None} if isinstance(a, dict) else a for a in args
    )
    return nvim.exec_lua(f"return vergil.{fn}(...)", *args)


def snapshot(nvim: "pynvim.Nvim") -> dict:
    """Return a structured snapshot of the connected nvim's state."""
    return call(nvim, "snapshot")


def report(nvim: "pynvim.Nvim", win: int | None = None) -> dict:
    """Target window's buffer/cursor/mark count plus a snapshot, in one call."""
    return call(nvim, "report", win)


def get_buffer(nvim: "pynvim.Nvim", bufnr: int, start_line: int, end_line: int) -> str:
    """Return text for `bufnr` from `start_line`..`end_line` (1-indexed, inclusive)."""
    return call(nvim, "get_buffer", bufnr, start_line, end_line)


def evaluate(nvim: "pynvim.Nvim", expr: str):
    return nvim.eval(expr)


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------


@dataclass
class Location:
    file: str
    line: int = 1
    col: int = 1


def parse_location(spec: str) -> Location:
    """Parse `file`, `file:line`, or `file:line:col`.

    Trailing `:` separators with empty fields (e.g. `foo.py:`) are tolerated.
    Raises ValueError if line/col are not integers.
    """
    parts = spec.split(":")
    file = parts[0]
    line = int(parts[1]) if len(parts) > 1 and parts[1] else 1
    col = int(parts[2]) if len(parts) > 2 and parts[2] else 1
    return Location(file=file, line=line, col=col)


def resolve_file(file: str) -> str:
    """Absolute path of an existing file.

    Checked before any `:edit`: otherwise nvim silently creates an empty
    buffer at the resolved path, which hides typos and cwd surprises.
    """
    p = Path(file).expanduser()
    try:
        return str(p.resolve(strict=True))
    except FileNotFoundError as e:
        raise FileNotFoundError(
            f"file not found: {file} (resolved: {p.resolve()}, cwd: {Path.cwd()})"
        ) from e


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def open_file(
    nvim,
    file: str,
    line: int = 1,
    col: int = 1,
    *,
    split: str | None = None,
    win: int | None = None,
) -> int:
    """Show `file` at (line, col) in the target window; return its bufnr.

    `split` = "vsplit" | "split" adds a window instead of replacing the
    target's buffer. Lines past EOF clamp to the last line.
    """
    return int(
        call(
            nvim,
            "open",
            {"file": resolve_file(file), "line": line, "col": col, "split": split, "win": win},
        )
    )


def highlight_range(
    nvim,
    file: str,
    start: int,
    end: int,
    group: str = "Search",
    *,
    win: int | None = None,
) -> None:
    """Open `file` and band lines `start..end` (1-indexed, inclusive) with `group`."""
    if end < start:
        start, end = end, start
    call(
        nvim,
        "highlight",
        {"file": resolve_file(file), "line": start, "end": end, "group": group, "win": win},
    )


def scratch(
    nvim,
    content: str,
    title: str | None = None,
    filetype: str | None = None,
    vertical: bool = True,
    *,
    win: int | None = None,
) -> int:
    """Open a scratch buffer with `content` in a new split; return its bufnr."""
    return int(
        call(
            nvim,
            "scratch",
            {
                "content": content,
                "title": title or "",
                "filetype": filetype or "",
                "cmd": "vnew" if vertical else "new",
                "win": win,
            },
        )
    )


def show_float(
    nvim,
    msg: str,
    transient: bool = False,
    ttl: float | None = None,
    *,
    win: int | None = None,
) -> None:
    """Show `msg` in a float at the target window's cursor line.

    Persistent by default; `transient` dismisses on the next key press,
    `ttl` after N seconds. Either way the next vergil call that opens or
    clears floats replaces it.
    """
    call(
        nvim,
        "float",
        {
            "text": msg,
            "transient": bool(transient),
            "ttl_ms": int(ttl * 1000) if ttl else 0,
            "win": win,
        },
    )


def point(
    nvim,
    loc: Location,
    msg: str | None = None,
    transient: bool = False,
    ttl: float | None = None,
    *,
    win: int | None = None,
) -> None:
    open_file(nvim, loc.file, loc.line, loc.col, win=win)
    if msg:
        show_float(nvim, msg, transient=transient, ttl=ttl, win=win)


def message(nvim, msg: str, level: str = "info") -> None:
    call(nvim, "message", msg, LEVEL_HL.get(level, "Normal"))


def clear(nvim, file: str | None = None) -> None:
    """Clear vergil marks, floats, and tour state.

    With `file`, only that buffer's marks go and the tour's navigation
    (quickfix list) stays intact.
    """
    call(nvim, "clear", str(Path(file).expanduser().resolve()) if file else None)


# ---------------------------------------------------------------------------
# Tours
# ---------------------------------------------------------------------------


# Stop `type` -> highlight group, all default-linked to diff groups in the
# Lua runtime. No "delete" type: a tour visits code that exists. Untyped
# stops ("other change") use the -g/--group choice.
TYPE_GROUPS = {
    "new": "VergilTourNew",
    "refactor": "VergilTourRefactor",
    "bug": "VergilTourBug",
}


def _line_field(obj: dict, key: str, default: int | None = None) -> int:
    """Fetch a 1-based line-number field from a stop object.

    bool is an int subclass; `true` is not a line number.
    """
    v = obj.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool) or v < 1:
        raise ValueError(f"'{key}' (integer >= 1) is required")
    return v


def _parse_stop(obj: dict) -> dict:
    """Validate one stop object into canonical form.

    Raises ValueError with a bare reason (the caller prefixes the line
    number) or FileNotFoundError with full path detail.
    """
    file = obj.get("file")
    if not isinstance(file, str) or not file:
        raise ValueError("'file' (string) is required")
    line = _line_field(obj, "line")
    end = _line_field(obj, "end", default=line)
    text = obj.get("text", "")
    if not isinstance(text, str):
        raise ValueError("'text' must be a string")
    typ = obj.get("type", "")
    if not isinstance(typ, str) or (typ and typ not in TYPE_GROUPS):
        raise ValueError(f"'type' must be one of: {', '.join(TYPE_GROUPS)}")
    if end < line:
        line, end = end, line
    return {"file": resolve_file(file), "line": line, "end": end, "text": text, "type": typ}


def parse_stops(raw: str) -> list[dict]:
    """Parse and validate JSON-Lines tour stops from `raw` stdin text.

    Validation is atomic: any malformed line or missing file raises before
    the caller stages anything, so a bad tour leaves nvim untouched.
    """
    stops: list[dict] = []
    for n, ln in enumerate(raw.splitlines(), start=1):
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError as e:
            raise ValueError(f"stop line {n}: invalid JSON ({e})") from e
        if not isinstance(obj, dict):
            raise ValueError(f"stop line {n}: expected a JSON object")
        try:
            stops.append(_parse_stop(obj))
        except ValueError as e:
            raise ValueError(f"stop line {n}: {e}") from e
    if not stops:
        raise ValueError("no stops on stdin")
    return stops


_WRAP_WIDTH = 72  # rendered virtual-line width, gutter and header included


def _wrap_text(text: str, n: int, total: int) -> str:
    """Re-wrap stop commentary to _WRAP_WIDTH rendered columns.

    The Lua side prepends a two-cell `┃ ` gutter to every virtual line and
    `[n/total] ` to the first, so wrapping accounts for both. Source
    newlines are kept (blank lines stay paragraph breaks) and lines that
    already fit pass through verbatim.
    """
    if not text:
        return text
    width = _WRAP_WIDTH - 2  # the `┃ ` gutter
    lines: list[str] = []
    for i, src in enumerate(text.split("\n")):
        indent = " " * len(f"[{n}/{total}] ") if i == 0 else ""
        if not src.strip():
            lines.append("")
            continue
        if len(indent) + len(src) <= width:
            lines.append(src)
            continue
        pieces = textwrap.wrap(src, width=width, initial_indent=indent)
        pieces[0] = pieces[0][len(indent) :]
        lines.extend(pieces)
    return "\n".join(lines)


def tour(
    nvim,
    stops: list[dict],
    title: str = "vergil tour",
    group: str = "VergilTourStop",
) -> int:
    """Stage a guided tour (highlights, virt_lines commentary, quickfix).

    One round trip; `stops` must come from `parse_stops`. Staging only:
    buffers load hidden, focus and cursor stay with the user. Typed stops
    color-code via TYPE_GROUPS; `group` styles the untyped ones. Returns
    the number of stops staged.
    """
    total = len(stops)
    staged = [
        {
            **stop,
            "text": _wrap_text(stop["text"], i, total),
            "group": TYPE_GROUPS.get(stop.get("type", "")) or group,
        }
        for i, stop in enumerate(stops, start=1)
    ]
    call(nvim, "tour", staged, {"title": title})
    return total
