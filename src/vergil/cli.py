"""vergil — drive Neovim from agents.

Output is AXI-style by default: compact TOON-ish key/value blocks, an
optional `hint:` line suggesting next commands, and definitive empty
states. Pass `--json` to get a stable JSON envelope instead, or `--quiet`
to suppress all stdout on success. Common flags go before the subcommand:
`vergil --socket PATH --json open FILE`.

Vergil itself is stateless: each invocation connects, acts, and exits.
`vergil tour` does stage state *inside Neovim* (a quickfix list, extmarks,
and extmarks); `vergil clear` removes all of it.

Subcommands:
    status, where, open, split, scratch, tour, goto, point, highlight,
    clear, message, eval, snapshot, get-buffer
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


def _add_target_flag(parser: argparse.ArgumentParser) -> None:
    """`--win HANDLE` overrides the default target window.

    Handles come from the `win` column of the windows table every
    state-changing command prints.
    """
    parser.add_argument(
        "--win",
        type=int,
        default=None,
        help="Window handle to operate in (see the 'win' column of any windows table). "
        "Default: the current window if it shows a file, else the first file window "
        "in the current tab, else a new vertical split.",
    )


def _add_float_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--transient",
        action="store_true",
        help="Dismiss the float on the next key press or click (covers terminal mode).",
    )
    parser.add_argument(
        "--ttl", type=float, default=None, help="Dismiss the float after N seconds."
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="vergil",
        description="Drive a running Neovim — open, point, and highlight to show users code.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to nvim socket (default: $NVIM, $NVIM_LISTEN_ADDRESS, then auto-discover).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit JSON instead of TOON (escape hatch for parsers).",
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress success output (errors still print)."
    )
    parser.add_argument("--full", action="store_true", help="Disable message truncation in output.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show the connection target and nvim version.")
    sub.add_parser(
        "where",
        help="One-shot aggregate: socket, current buffer, position, highlight count.",
    )

    p_open = sub.add_parser("open", help="Open a file, optionally at a position.")
    p_open.add_argument("file")
    p_open.add_argument("-l", "--line", type=int, default=1)
    p_open.add_argument("-c", "--col", type=int, default=1)
    _add_target_flag(p_open)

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

    p_scratch = sub.add_parser(
        "scratch",
        help="Open a scratch buffer in a new split with given content.",
    )
    p_scratch.add_argument("content", help="Buffer content (use '-' to read from stdin).")
    p_scratch.add_argument("-t", "--title", default=None, help="Display name for the buffer.")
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

    p_goto = sub.add_parser("goto", help="Jump to file[:line[:col]].")
    p_goto.add_argument("location", help="file, file:line, or file:line:col")
    _add_target_flag(p_goto)

    p_point = sub.add_parser("point", help="Jump to a location and show a floating message.")
    p_point.add_argument("location")
    p_point.add_argument("-m", "--message", default=None)
    _add_float_flags(p_point)
    _add_target_flag(p_point)

    p_hl = sub.add_parser("highlight", help="Highlight a line range (optionally with a message).")
    p_hl.add_argument("file")
    p_hl.add_argument("start", type=int)
    p_hl.add_argument("end", type=int)
    p_hl.add_argument("-g", "--group", default="Search", help="vim highlight group")
    p_hl.add_argument(
        "-m", "--message", default=None, help="Show floating message after highlight."
    )
    _add_float_flags(p_hl)
    _add_target_flag(p_hl)

    p_clear = sub.add_parser("clear", help="Clear vergil highlights and floating messages.")
    p_clear.add_argument(
        "--file",
        help="Limit to a single file (default: all buffers). A scoped clear "
        "leaves the tour's quickfix list intact.",
    )

    p_msg = sub.add_parser("message", help="Echo a message in nvim's command area.")
    p_msg.add_argument("text")
    p_msg.add_argument("-l", "--level", choices=["info", "warn", "error"], default="info")

    p_eval = sub.add_parser("eval", help="Evaluate a vim expression and print its result.")
    p_eval.add_argument("expr")

    sub.add_parser(
        "snapshot",
        help="Dump structured nvim state (tabs, windows, buffers, cursor, diagnostics).",
    )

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

    return parser.parse_args(argv)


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


_LAYOUT_SCHEMA = ["tab", "win", "buf", "name", "ft", "wxh", "pos", "cur", "diag"]


def _window_rows(state: dict) -> tuple[list[dict], int | None]:
    """Flatten a snapshot into rows for the windows table."""
    rows: list[dict] = []
    current_idx: int | None = None
    for tab in state.get("tabs") or []:
        for w in tab.get("windows") or []:
            if w.get("is_current"):
                current_idx = len(rows)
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
                }
            )
    return rows, current_idx


def _layout_block(state: dict) -> str:
    """AXI ambient context: compact windows table from a snapshot.

    Appended to every state-affecting command so agents see the layout
    (splits, focus, sizes) without an extra round trip.
    """
    rows, current_idx = _window_rows(state)
    return fmt.table("windows", rows, _LAYOUT_SCHEMA, current_idx)


def _state_from_report(rep: dict) -> dict:
    """Buffer/position/highlights of the target window.

    An unnamed buffer (e.g. a fresh `:split`) renders as explicit `(none)`
    so agents can tell "no buffer" from "vergil failed to report".
    """
    buf_path = rep.get("buffer") or ""
    return {
        "buffer": _maybe_relpath(buf_path) if buf_path else "(none)",
        "position": f"{rep['line']}:{rep['col']}" if buf_path else "(none)",
        "highlights": int(rep.get("highlights") or 0),
    }


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _connect(args):
    return client.connect(args.socket)


def _confirm(args, nvim, hint_line: str = "") -> None:
    """Print the target window's state and the layout after a state change.

    Focus state lives in the JSON payload (parsers may rely on it) but is
    left out of the TOON body, where the windows table speaks for it.
    """
    rep = client.report(nvim, getattr(args, "win", None))
    _emit(args, _state_from_report(rep), "", hint_line, layout=_layout_block(rep["snapshot"]))


def cmd_status(args) -> int:
    socket = client.find_socket(args.socket)
    nvim = client.connect(socket)
    servername, version = nvim.eval("[v:servername, v:version]")
    payload = {"socket": socket, "servername": servername, "nvim_v_version": int(version)}
    _emit(
        args,
        payload,
        fmt.kv(payload),
        fmt.hint("vergil where", "vergil open <file>"),
        layout=_layout_block(client.snapshot(nvim)),
    )
    return 0


def cmd_where(args) -> int:
    socket = client.find_socket(args.socket)
    rep = client.report(client.connect(socket))
    payload = {"socket": socket, **_state_from_report(rep)}
    # TOON: the `*` row of the windows table already shows focus; JSON keeps
    # the full payload for parsers that don't render the table.
    _emit(args, payload, fmt.kv({"socket": socket}), layout=_layout_block(rep["snapshot"]))
    return 0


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
    split = "split" if args.horizontal else "vsplit"
    client.open_file(nvim, args.file, args.line, args.col, split=split, win=args.win)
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


def cmd_tour(args) -> int:
    # Parse + validate before connecting: a bad stop stages nothing in nvim.
    stops = client.parse_stops(sys.stdin.read())
    nvim = _connect(args)
    n = client.tour(nvim, stops, title=args.title, group=args.group)
    payload = {"stops": n, "title": args.title}
    _emit(
        args,
        payload,
        fmt.kv(payload),
        fmt.hint(
            "]q / [q or <CR> in the quickfix window walk the stops",
            "vergil clear ends the tour",
        ),
        layout=_layout_block(client.snapshot(nvim)),
    )
    return 0


def cmd_goto(args) -> int:
    nvim = _connect(args)
    loc = client.parse_location(args.location)
    client.open_file(nvim, loc.file, loc.line, loc.col, win=args.win)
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
    client.highlight_range(nvim, args.file, args.start, args.end, group=args.group, win=args.win)
    if args.message:
        client.show_float(nvim, args.message, transient=args.transient, ttl=args.ttl, win=args.win)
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
    _emit(args, payload, fmt.kv(payload), layout=_layout_block(client.snapshot(nvim)))
    return 0


def cmd_eval(args) -> int:
    nvim = _connect(args)
    result = client.evaluate(nvim, args.expr)
    if args.quiet:
        return 0
    if args.as_json or isinstance(result, (dict, list)):
        print(json.dumps(result, default=str))
    else:
        print(result)
    return 0


def cmd_snapshot(args) -> int:
    nvim = _connect(args)
    state = client.snapshot(nvim)
    if args.quiet:
        return 0
    if args.as_json:
        print(json.dumps(state, indent=2, default=str))
        return 0
    summary = {
        "cwd": state.get("cwd"),
        "mode": state.get("mode"),
        "tabs": len(state.get("tabs") or []),
        "buffers": len(state.get("buffers") or []),
        "diagnostics": state.get("total_diagnostics"),
    }
    print(fmt.join(fmt.kv(summary), _layout_block(state)))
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


def _fail(reason: str, code: int) -> int:
    print(f"error: {reason}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 success, 1 nvim rejected the operation, 2 config/IO/input error."""
    args = parse_args(argv)
    from pynvim.api.common import NvimError

    try:
        return HANDLERS[args.cmd](args)
    except (client.NvimNotFoundError, ValueError) as e:
        return _fail(str(e), 2)
    except client.NvimBusyError as e:
        return _fail(f"nvim: {e}", 1)
    except FileNotFoundError as e:
        return _fail(str(e), 2)
    except OSError as e:
        return _fail(f"cannot connect to nvim: {e}", 2)
    except NvimError as e:
        # Lua errors arrive with a stack traceback; the first line is the reason.
        return _fail(f"nvim: {str(e).splitlines()[0] if str(e) else e!r}", 1)


if __name__ == "__main__":
    sys.exit(main())
