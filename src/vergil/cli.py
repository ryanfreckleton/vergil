"""vergil — drive Neovim from agents.

Output is AXI-style by default: compact TOON-ish key/value blocks, an
optional `hint:` line suggesting next commands, and definitive empty
states. Pass `--json` on any command to get a stable JSON envelope
instead, or `--quiet` to suppress all stdout on success.

Vergil itself is stateless: each invocation connects, acts, and exits —
no daemon, nothing on disk. `vergil tour` does stage state *inside
Neovim* (a quickfix list, extmarks/virt_lines, and one announcer
augroup); `vergil clear` removes all of it.

Subcommands:
    status, where, open, split, scratch, qf, tour, goto, point,
    highlight, clear, message, eval, snapshot, get-buffer
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, client, fmt


# ---------------------------------------------------------------------------
# Argparse builders
# ---------------------------------------------------------------------------


_COMMON_DEFAULTS = {"socket": None, "as_json": False, "quiet": False, "full": False}


def _add_target_flag(parser: argparse.ArgumentParser) -> None:
    """Attach `--win HANDLE` to a state-changing subcommand.

    Lets the agent override `_resolve_target`'s default pick. The `win`
    handle comes from the `windows[N]{...,win,...}` table emitted on every
    state-changing command's output, so the agent never needs an extra
    snapshot round trip just to choose a target.
    """
    parser.add_argument(
        "--win",
        type=int,
        default=None,
        help="Window handle to operate in (see 'win' column of any windows table). "
        "Default: first non-caller window in the current tab.",
    )


def _add_common(parser: argparse.ArgumentParser) -> None:
    # SUPPRESS defaults so the same flags can live on both the top-level parser
    # and each subparser without the subparser's defaults clobbering a value
    # the top-level parser already set (e.g. `vergil --json where`).
    parser.add_argument(
        "--socket",
        default=argparse.SUPPRESS,
        help="Path to nvim socket (default: $NVIM, $NVIM_LISTEN_ADDRESS, then auto-discover).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit JSON instead of TOON (escape hatch for parsers).",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Suppress success output (errors still print).",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable message truncation in output.",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="vergil",
        description="Drive a running Neovim — open, point, and highlight to show users code.",
        epilog=(
            "Note for agents running inside a :terminal of the target nvim:\n"
            "  the ambient `windows[N]{...}` table appended to each command lists\n"
            "  your own terminal as a `term:...` row (the bufname embeds the PID\n"
            "  and the running command). `vergil open` edits in the focused\n"
            "  window, so opening while focus is on your own terminal will\n"
            "  displace your view. Scan the table for `term:<your-binary>` first;\n"
            "  switch focus (e.g. `vergil eval 'execute(\"wincmd w\")'`) before\n"
            "  opening if needed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"%(prog)s {__version__}"
    )
    _add_common(parser)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser(
        "status", help="Show the connection target and nvim version."
    )
    _add_common(p_status)

    p_where = sub.add_parser(
        "where",
        help="One-shot aggregate: socket, current buffer, position, highlight count.",
    )
    _add_common(p_where)

    p_open = sub.add_parser("open", help="Open a file, optionally at a position.")
    p_open.add_argument("file")
    p_open.add_argument("-l", "--line", type=int, default=1)
    p_open.add_argument("-c", "--col", type=int, default=1)
    _add_target_flag(p_open)
    _add_common(p_open)

    p_split = sub.add_parser(
        "split",
        help="Carve a new window for a file without replacing the current view.",
    )
    p_split.add_argument("file")
    p_split.add_argument("-l", "--line", type=int, default=1)
    p_split.add_argument("-c", "--col", type=int, default=1)
    p_split.add_argument(
        "-H",
        "--horizontal",
        action="store_true",
        help="Split horizontally (default: vertical).",
    )
    _add_target_flag(p_split)
    _add_common(p_split)

    p_scratch = sub.add_parser(
        "scratch",
        help="Open a scratch buffer in a new split with given content.",
    )
    p_scratch.add_argument(
        "content", help="Buffer content (use '-' to read from stdin)."
    )
    p_scratch.add_argument(
        "-t", "--title", default=None, help="Display name for the buffer."
    )
    p_scratch.add_argument(
        "--ft",
        default=None,
        help="Filetype for syntax highlighting (e.g. markdown, python, diff).",
    )
    p_scratch.add_argument(
        "-H",
        "--horizontal",
        action="store_true",
        help="Split horizontally (default: vertical).",
    )
    _add_target_flag(p_scratch)
    _add_common(p_scratch)

    p_qf = sub.add_parser(
        "qf",
        help="Populate the quickfix list from JSON-Lines on stdin and :copen.",
    )
    p_qf.add_argument(
        "--title", default="vergil", help="Quickfix list title (default: vergil)."
    )
    p_qf.add_argument(
        "-a",
        "--append",
        action="store_true",
        help="Append to existing list (default: replace).",
    )
    _add_common(p_qf)

    p_tour = sub.add_parser(
        "tour",
        help="Stage a guided code tour from JSON-Lines stops on stdin.",
        epilog=(
            "Stops are JSON objects, one per line on stdin:\n"
            '  {"file": "src/app.py", "line": 12, "end": 14, "type": "refactor",\n'
            '   "text": "why\\nmore"}\n'
            "file and line are required. end (default: line) extends the\n"
            "highlighted range. type color-codes the stop: new functionality\n"
            "(new, green), refactored existing functionality (refactor,\n"
            "accent), or a bug (bug, red); leave it off for any other change\n"
            "(the -g group). The comment gutter matches. text renders as\n"
            "read-only virtual lines above the stop (re-wrapped at 72 columns\n"
            "like any prose), and its first line becomes the quickfix entry.\n"
            "\n"
            "Be judicious with ranges: highlight only what the comment is\n"
            "about — a new function's name, a changed condition, a few key\n"
            "lines. Avoid highlighting whole functions or files; the quickfix\n"
            "entry already carries the location, and a wide highlight buries\n"
            "the point it was meant to make."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_tour.add_argument(
        "--title",
        default="vergil tour",
        help="Quickfix list title (default: vergil tour).",
    )
    p_tour.add_argument(
        "-g",
        "--group",
        default="VergilTourStop",
        help="Highlight group for untyped stops' line ranges (default: VergilTourStop, "
        "a background-only group linked to DiffAdd; any :hi group works). "
        "Typed stops use VergilTour{New,Refactor,Bug} regardless.",
    )
    _add_common(p_tour)

    p_goto = sub.add_parser("goto", help="Jump to file[:line[:col]].")
    p_goto.add_argument("location", help="file, file:line, or file:line:col")
    _add_target_flag(p_goto)
    _add_common(p_goto)

    p_point = sub.add_parser(
        "point", help="Jump to a location and show a floating message."
    )
    p_point.add_argument("location")
    p_point.add_argument("-m", "--message", default=None)
    p_point.add_argument(
        "--transient",
        action="store_true",
        help="Dismiss the float on cursor or mode change (covers terminal mode).",
    )
    p_point.add_argument(
        "--ttl", type=float, default=None, help="Dismiss the float after N seconds."
    )
    _add_target_flag(p_point)
    _add_common(p_point)

    p_hl = sub.add_parser(
        "highlight", help="Highlight a line range (optionally with a message)."
    )
    p_hl.add_argument("file")
    p_hl.add_argument("start", type=int)
    p_hl.add_argument("end", type=int)
    p_hl.add_argument("-g", "--group", default="Search", help="vim highlight group")
    p_hl.add_argument(
        "-m", "--message", default=None, help="Show floating message after highlight."
    )
    p_hl.add_argument(
        "--transient",
        action="store_true",
        help="Dismiss the float on cursor or mode change (covers terminal mode).",
    )
    p_hl.add_argument(
        "--ttl", type=float, default=None, help="Dismiss the float after N seconds."
    )
    _add_target_flag(p_hl)
    _add_common(p_hl)

    p_clear = sub.add_parser(
        "clear", help="Clear vergil highlights and floating messages."
    )
    p_clear.add_argument(
        "--file",
        help="Limit to a single file (default: all buffers). A scoped clear "
        "leaves tour navigation (quickfix list, announcer) intact.",
    )
    _add_common(p_clear)

    p_msg = sub.add_parser("message", help="Echo a message in nvim's command area.")
    p_msg.add_argument("text")
    p_msg.add_argument(
        "-l", "--level", choices=["info", "warn", "error"], default="info"
    )
    _add_common(p_msg)

    p_eval = sub.add_parser(
        "eval", help="Evaluate a vim expression and print its result."
    )
    p_eval.add_argument("expr")
    _add_common(p_eval)

    p_snap = sub.add_parser(
        "snapshot",
        help="Dump structured nvim state (tabs, windows, buffers, cursor, diagnostics).",
    )
    _add_common(p_snap)

    p_get = sub.add_parser(
        "get-buffer",
        help="Print a slice of a buffer (1-indexed, inclusive).",
    )
    p_get.add_argument("start", type=int, help="First line (1-indexed)")
    p_get.add_argument("end", type=int, help="Last line (inclusive)")
    p_get.add_argument(
        "-b",
        "--bufnr",
        type=int,
        default=0,
        help="Buffer number (0 = current, default)",
    )
    _add_common(p_get)

    args = parser.parse_args(argv)
    # Backfill defaults for any common flag neither the top-level nor the
    # subparser saw (SUPPRESS leaves them missing from the namespace).
    for k, v in _COMMON_DEFAULTS.items():
        if not hasattr(args, k):
            setattr(args, k, v)
    return args


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _maybe_relpath(p: str) -> str:
    """Render absolute paths as relative-to-CWD when shorter."""
    try:
        rel = os.path.relpath(p)
    except ValueError:
        return p
    return rel if len(rel) < len(p) else p


def _emit(args, payload: dict, body: str, hint: str = "", layout: str = "") -> None:
    if args.quiet:
        return
    if args.as_json:
        print(json.dumps(payload, indent=2))
        return
    out = fmt.join(body, layout, hint)
    if out:
        print(out)


def _capture_state(nvim, target: int | None = None) -> dict:
    """Snapshot the *target* window's buffer, cursor, and hl count.

    After the focus-preserving refactor, `vergil open` etc. operate in a
    non-focused target window when the agent is running inside its own
    `:terminal`. Querying `expand("%:p")` would return the user's focused
    window (the agent's terminal), not the file we just touched — agents
    parsing JSON would see a misleading "buffer/position" payload. So we
    resolve the target up front and read its state directly.

    When the target window has no named buffer (e.g. a fresh `:split`),
    emit explicit `(none)` rather than dropping keys silently — agents
    need to distinguish "no buffer" from "vergil failed to report."
    """
    if target is None:
        target = client._resolve_target(nvim)
    info = nvim.exec_lua(
        """
        local target = ...
        local buf = vim.api.nvim_win_get_buf(target)
        local cur = vim.api.nvim_win_get_cursor(target)
        local ns = vim.api.nvim_create_namespace('vergil')
        local hl = #vim.api.nvim_buf_get_extmarks(buf, ns, 0, -1, {})
        return { vim.api.nvim_buf_get_name(buf), cur[1], cur[2] + 1, hl }
        """,
        target,
    )
    buf_path, line, col, hl_count = info
    return {
        "buffer": _maybe_relpath(str(buf_path)) if buf_path else "(none)",
        "position": f"{line}:{col}" if buf_path else "(none)",
        "highlights": int(hl_count),
    }


_LAYOUT_SCHEMA = [
    "tab",
    "win",
    "buf",
    "name",
    "ft",
    "wxh",
    "pos",
    "cur",
    "diag",
    "role",
]


def _build_window_rows(state: dict) -> tuple[list[dict], int | None]:
    """Flatten an annotated snapshot into rows for the windows table.

    Expects `state` to have already been through `client._annotate_caller`
    so each window carries `is_caller` / `is_auto_target` flags. The
    `role` column collapses both into a single value: `caller` for the
    agent's own terminal, `auto` for vergil's default pick (only set when
    a caller exists), or empty for any other window.
    """
    rows: list[dict] = []
    current_idx: int | None = None
    for tab in state.get("tabs") or []:
        for w in tab.get("windows") or []:
            if w.get("is_current"):
                current_idx = len(rows)
            if w.get("is_caller"):
                role = "caller"
            elif w.get("is_auto_target"):
                role = "auto"
            else:
                role = ""
            rows.append(
                {
                    "tab": tab.get("tabnr"),
                    "win": w.get("winid"),
                    "buf": w.get("bufnr"),
                    "name": _maybe_relpath(w.get("bufname") or "") or "(none)",
                    "ft": w.get("filetype"),
                    "wxh": f"{w.get('width')}x{w.get('height')}",
                    "pos": f"{w.get('row')}:{w.get('col')}",
                    "cur": f"{w.get('cursor_line')}:{w.get('cursor_col')}",
                    "diag": w.get("diagnostics"),
                    "role": role,
                }
            )
    return rows, current_idx


def _layout_block(nvim) -> str:
    """AXI ambient context: compact windows table from the nvim snapshot.

    Attached after the primary output of every state-affecting command so
    agents always see layout (splits, focus, sizes, caller/auto roles)
    without an extra round trip. Skipped for raw-output commands (`eval`,
    `get-buffer`) and for `snapshot` itself (which already prints the
    table).
    """
    state = client._annotate_caller(client.snapshot(nvim))
    rows, current_idx = _build_window_rows(state)
    return fmt.table("windows", rows, _LAYOUT_SCHEMA, current_idx)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _connect(args):
    return client.connect(getattr(args, "socket", None))


def cmd_status(args) -> int:
    socket = client.find_socket(args.socket)
    nvim = client.connect(socket)
    payload = {
        "socket": socket,
        "servername": nvim.eval("v:servername"),
        "nvim_v_version": int(nvim.eval("v:version")),
    }
    _emit(
        args,
        payload,
        fmt.kv(payload),
        fmt.hint("vergil where", "vergil open <file>"),
        layout=_layout_block(nvim),
    )
    return 0


def cmd_where(args) -> int:
    nvim = _connect(args)
    socket = client.find_socket(args.socket)
    payload = {"socket": socket, **_capture_state(nvim)}
    # TOON: drop focus dups (buffer/position/highlights) — `*` in the
    # windows table already marks the focused row. JSON keeps the full
    # payload for parsers that don't render the table.
    _emit(args, payload, fmt.kv({"socket": socket}), layout=_layout_block(nvim))
    return 0


def _confirm(args, nvim, hint_line: str = "") -> None:
    # Focus state is preserved in the JSON payload (parsers may rely on it),
    # but suppressed in the TOON body — the windows table speaks for it.
    # When the agent passed --win, capture that window's state — otherwise
    # the JSON payload would describe a different window than the one the
    # op actually touched.
    target = client._resolve_target(nvim, getattr(args, "win", None))
    state = _capture_state(nvim, target=target)
    _emit(args, state, "", hint_line, layout=_layout_block(nvim))


def cmd_open(args) -> int:
    nvim = _connect(args)
    client.open_file(nvim, args.file, args.line, args.col, win=args.win)
    _confirm(
        args,
        nvim,
        fmt.hint("vergil point <loc> -m <msg>", "vergil highlight <file> <s> <e>"),
    )
    return 0


def cmd_split(args) -> int:
    nvim = _connect(args)
    client.split_file(
        nvim, args.file, args.line, args.col, vertical=not args.horizontal, win=args.win
    )
    _confirm(args, nvim, fmt.hint("vergil clear", "vergil point <loc> -m <msg>"))
    return 0


def cmd_scratch(args) -> int:
    nvim = _connect(args)
    content = sys.stdin.read() if args.content == "-" else args.content
    client.scratch(
        nvim,
        content,
        title=args.title,
        filetype=args.ft,
        vertical=not args.horizontal,
        win=args.win,
    )
    _confirm(
        args,
        nvim,
        fmt.hint(
            "<CR> on file:line jumps in the file viewer · gF and <C-w>F retain stock nvim semantics",
            "vergil clear",
        ),
    )
    return 0


def cmd_qf(args) -> int:
    nvim = _connect(args)
    raw = sys.stdin.read()
    items: list[dict] = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if ln:
            items.append(json.loads(ln))
    n = client.quickfix(nvim, items, replace=not args.append, title=args.title)
    payload = {"qf_items": n, "title": args.title}
    _emit(
        args,
        payload,
        fmt.kv(payload),
        fmt.hint("press <CR> in the qf window to jump", "vergil clear"),
        layout=_layout_block(nvim),
    )
    return 0


def cmd_tour(args) -> int:
    # Parse + validate before connecting: a bad stop stages nothing in nvim.
    stops = client.parse_stops(sys.stdin.read())  # Don't like Any here...
    nvim = _connect(args)
    n = client.tour(nvim, stops, title=args.title, group=args.group)
    payload = {"stops": n, "title": args.title}  # Likewise
    _emit(
        args,
        payload,
        fmt.kv(payload),
        fmt.hint(
            "]q / [q or <CR> in the quickfix window walk the stops",
            "vergil clear ends the tour",
        ),
        layout=_layout_block(nvim),
    )
    return 0


def cmd_goto(args) -> int:
    nvim = _connect(args)
    client.goto(nvim, client.parse_location(args.location), win=args.win)
    _confirm(args, nvim, fmt.hint("vergil point <loc> -m <msg>"))
    return 0


def cmd_point(args) -> int:
    nvim = _connect(args)
    client.point(
        nvim,
        client.parse_location(args.location),
        args.message,
        transient=args.transient,
        ttl=args.ttl,
        win=args.win,
    )
    _confirm(args, nvim, fmt.hint("vergil clear", "vergil highlight <file> <s> <e>"))
    return 0


def cmd_highlight(args) -> int:
    nvim = _connect(args)
    client.highlight_range(
        nvim, args.file, args.start, args.end, group=args.group, win=args.win
    )
    if args.message:
        client.show_float(
            nvim, args.message, transient=args.transient, ttl=args.ttl, win=args.win
        )
    _confirm(args, nvim, fmt.hint("vergil clear", "vergil point <loc> -m <msg>"))
    return 0


def cmd_clear(args) -> int:
    nvim = _connect(args)
    client.clear(nvim, args.file)
    _confirm(args, nvim)
    return 0


def cmd_message(args) -> int:
    nvim = _connect(args)
    client.message(nvim, args.text, args.level)
    payload = {
        "sent": fmt.summary(args.text) if not args.full else args.text,
        "level": args.level,
    }
    _emit(args, payload, fmt.kv(payload), layout=_layout_block(nvim))
    return 0


def cmd_eval(args) -> int:
    nvim = _connect(args)
    result = client.evaluate(nvim, args.expr)
    if args.as_json:
        print(json.dumps(result, default=str))
        return 0
    if args.quiet:
        return 0
    if isinstance(result, (dict, list)):
        print(json.dumps(result, default=str))
    else:
        print(result)
    return 0


def cmd_snapshot(args) -> int:
    nvim = _connect(args)
    state = client._annotate_caller(client.snapshot(nvim))
    if args.quiet:
        return 0
    if args.as_json:
        print(json.dumps(state, indent=2, default=str))
        return 0
    # TOON-style summary: scalar header + windows table.
    summary = {
        "cwd": state.get("cwd"),
        "mode": state.get("mode"),
        "tabs": len(state.get("tabs") or []),
        "buffers": len(state.get("buffers") or []),
        "diagnostics": state.get("total_diagnostics"),
    }
    rows, current_idx = _build_window_rows(state)
    body = fmt.kv(summary)
    table = fmt.table("windows", rows, _LAYOUT_SCHEMA, current_idx)
    print(fmt.join(body, table))
    return 0


def cmd_get_buffer(args) -> int:
    nvim = _connect(args)
    text = client.get_buffer(nvim, args.bufnr, args.start, args.end)
    if args.quiet:
        return 0
    if args.as_json:
        print(json.dumps({"text": text}, default=str))
        return 0
    print(text)
    return 0


HANDLERS = {
    "status": cmd_status,
    "where": cmd_where,
    "open": cmd_open,
    "split": cmd_split,
    "scratch": cmd_scratch,
    "qf": cmd_qf,
    "tour": cmd_tour,
    "goto": cmd_goto,
    "point": cmd_point,
    "highlight": cmd_highlight,
    "clear": cmd_clear,
    "message": cmd_message,
    "eval": cmd_eval,
    "snapshot": cmd_snapshot,
    "get-buffer": cmd_get_buffer,
}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return HANDLERS[args.cmd](args)
    except client.NvimNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
