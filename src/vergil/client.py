"""Connect to a running Neovim and perform guide operations.

All operations live behind a small wrapper around `pynvim.Nvim` so the
CLI layer stays declarative.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pynvim

NAMESPACE = "vergil"

_LUA_BOOTSTRAP_CACHE: str | None = None


def _bootstrap_lua() -> str:
    """Read and cache the Lua module that defines vergil.snapshot / .get_buffer."""
    global _LUA_BOOTSTRAP_CACHE
    if _LUA_BOOTSTRAP_CACHE is None:
        _LUA_BOOTSTRAP_CACHE = (
            importlib.resources.files("vergil").joinpath("lua/snapshot.lua").read_text()
        )
    return _LUA_BOOTSTRAP_CACHE


LEVEL_HL = {
    "info": "Normal",
    "warn": "WarningMsg",
    "error": "ErrorMsg",
}


class NvimNotFoundError(RuntimeError):
    """No running nvim instance was discoverable."""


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
    """Attach to a running nvim and install vergil's Lua helpers.

    The bootstrap is idempotent — re-running on every connect costs one RPC
    round trip but keeps vergil stateless. Helpers live under `_G.vergil.*`
    inside nvim and are reachable via `v:lua.vergil.<fn>(...)`.
    """
    import pynvim

    path = find_socket(socket_path)
    nvim = pynvim.attach("socket", path=path)
    nvim.exec_lua(_bootstrap_lua())
    return nvim


def snapshot(nvim: "pynvim.Nvim") -> dict:
    """Return a structured snapshot of the connected nvim's state."""
    return nvim.exec_lua("return vergil.snapshot()")


def get_buffer(nvim: "pynvim.Nvim", bufnr: int, start_line: int, end_line: int) -> str:
    """Return text for `bufnr` from `start_line`..`end_line` (1-indexed, inclusive)."""
    return nvim.exec_lua(
        "local b, s, e = ...; return vergil.get_buffer(b, s, e)",
        bufnr,
        start_line,
        end_line,
    )


# ---------------------------------------------------------------------------
# Location parsing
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


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def _ns(nvim: "pynvim.Nvim") -> int:
    return nvim.api.create_namespace(NAMESPACE)


# ---------------------------------------------------------------------------
# Caller-window detection (so we don't displace the calling agent's terminal)
# ---------------------------------------------------------------------------

# nvim's `:terminal` bufname embeds the spawned process's PID. Across nvim
# versions the surrounding separators vary (`term://CWD//PID:CMD` raw,
# `term:/CWD/PID:/CMD` after path normalization), but the PID always sits
# between a `/` or `:` and a following `:`.
_TERM_PID_RE = re.compile(r"[:/](\d+):")


def _terminal_pid_from_bufname(name: str) -> int | None:
    """Return the spawned-process PID embedded in a `term:` bufname, or None."""
    if not name.startswith("term:"):
        return None
    m = _TERM_PID_RE.search(name)
    return int(m.group(1)) if m else None


def _ancestor_pids(max_depth: int = 8) -> set[int]:
    """Best-effort walk of vergil's process ancestry.

    Linux uses `/proc/<pid>/status`; on platforms without /proc we fall
    back to `(pid, ppid)`, which still catches the common direct-from-shell
    invocation. Returned set is used to identify the calling terminal's
    job among the windows in the target nvim.
    """
    pids: set[int] = {os.getpid(), os.getppid()}
    pid = os.getppid()
    for _ in range(max_depth):
        try:
            with open(f"/proc/{pid}/status") as f:
                next_pid: int | None = None
                for line in f:
                    if line.startswith("PPid:"):
                        next_pid = int(line.split()[1])
                        break
            if next_pid is None or next_pid <= 1 or next_pid in pids:
                break
            pids.add(next_pid)
            pid = next_pid
        except OSError:
            break
    return pids


def _resolve_target(nvim: "pynvim.Nvim", override: int | None = None) -> int:
    """Pick the window vergil should operate in. Always returns a handle.

    With `override` set, return it verbatim — the agent has chosen a
    target (e.g. via `--win`) and we honor it. Otherwise apply the
    caller-protection heuristic: if a window's `:terminal` job PID
    matches one of vergil's process ancestors (the agent's own
    terminal), we route operations to a *different* window so the
    agent's view isn't displaced. The auto-pick is only a *suggestion* —
    agents can always disagree by passing an explicit handle.
    """
    if override is not None:
        return override
    cur = nvim.api.get_current_win().handle
    try:
        wins = list(nvim.api.tabpage_list_wins(nvim.api.get_current_tabpage()))
    except Exception:
        return cur
    if len(wins) < 2:
        return cur
    self_pids = _ancestor_pids()
    caller: int | None = None
    for w in wins:
        buf = nvim.api.win_get_buf(w)
        term_pid = _terminal_pid_from_bufname(nvim.api.buf_get_name(buf))
        if term_pid is not None and term_pid in self_pids:
            caller = w.handle
            break
    if caller is None:
        return cur
    for w in wins:
        if w.handle != caller:
            return w.handle
    return cur


def _annotate_caller(state: dict) -> dict:
    """Tag windows in a snapshot with `is_caller` and `is_auto_target`.

    `is_caller` flags the agent's own `:terminal` (PID matches an
    ancestor of vergil's process). `is_auto_target` marks the window
    `_resolve_target` would pick by default — set on the first
    non-caller window of the *current* tab, but only when there's a
    caller to avoid; with no caller the default is just "current
    window," and there's nothing useful to advertise.

    Mutates `state` in place and returns it.
    """
    self_pids = _ancestor_pids()
    for tab in state.get("tabs") or []:
        for w in tab.get("windows") or []:
            pid = _terminal_pid_from_bufname(w.get("bufname") or "")
            w["is_caller"] = pid is not None and pid in self_pids
    for tab in state.get("tabs") or []:
        if not tab.get("is_current"):
            continue
        wins = tab.get("windows") or []
        if any(w.get("is_caller") for w in wins):
            for w in wins:
                if not w.get("is_caller"):
                    w["is_auto_target"] = True
                    break
    return state


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def _open(
    nvim: "pynvim.Nvim",
    file: str,
    line: int,
    col: int,
    target: int | None = None,
) -> int:
    """Edit `file`, position cursor at (line, col), and recenter the view.

    When a non-caller window exists in the current tab, the operation runs
    inside it via `nvim_win_call` so the agent's own terminal isn't
    displaced and the user's focus is left where it was. Returns the bufnr
    that ended up loaded in the target window, so callers like
    `highlight_range` can apply marks without re-querying focus.

    Validates that `file` exists before issuing `:edit` — otherwise nvim
    silently creates a new empty buffer at the resolved path, which is
    almost never what an agent intends and hides typos / cwd surprises.
    """
    p = Path(file).expanduser()
    try:
        abspath = str(p.resolve(strict=True))
    except FileNotFoundError as e:
        raise FileNotFoundError(
            f"file not found: {file} (resolved: {p.resolve()}, cwd: {Path.cwd()})"
        ) from e
    line = max(1, line)
    col = max(1, col)
    return int(
        nvim.exec_lua(
            # `hide edit` keeps a modified previous buffer alive (hidden in the
            # buffer list) instead of erroring with E37 — the user can come
            # back to it via `:b#` or the buffer-list UI.
            """
            local target, file, line, col = ...
            return vim.api.nvim_win_call(target, function()
              vim.cmd('hide edit ' .. vim.fn.fnameescape(file))
              vim.api.nvim_win_set_cursor(0, {line, col - 1})
              vim.cmd('normal! zz')
              return vim.api.nvim_get_current_buf()
            end)
            """,
            _resolve_target(nvim, target),
            abspath,
            line,
            col,
        )
    )


def open_file(
    nvim, file: str, line: int = 1, col: int = 1, *, win: int | None = None
) -> None:
    _open(nvim, file, line, col, target=win)


def scratch(
    nvim,
    content: str,
    title: str | None = None,
    filetype: str | None = None,
    vertical: bool = True,
    *,
    win: int | None = None,
) -> int:
    """Open a scratch buffer in a new split and fill it with `content`.

    Buffer is `nofile` + `bufhidden=hide` + `buflisted=false` +
    `swapfile=false`. It has no on-disk identity, never prompts about
    unsaved changes, doesn't pollute `:ls`, and — importantly —
    *survives* when its window changes buffer (the user can reach it
    again via `:b#`).

    To make the agent's "outline of links" pattern work without losing
    the outline, we install a single buffer-local `<CR>` mapping that
    calls `vergil.jump_link()` (defined in lua/snapshot.lua). It reuses
    an existing non-terminal, non-scratch window to open the target,
    so navigation neither accumulates new splits nor displaces the
    outline. The scratch buffer survives because of `bufhidden=hide`;
    the user can return to it with `:b#` or `<C-w>p`.

    `gF`, `<C-w>F`, `<C-w>gF` are deliberately left at their built-in
    nvim semantics — power users keep all their standard tools, and
    the scratch only owns the one keystroke (`<CR>`) that's otherwise
    inert in a normal-mode markdown buffer. Agents should put a one-line
    header in the content so users know `<CR>` is the link key.

    Setting `filetype` enables syntax highlighting; `title` becomes a
    display name like `[vergil:my-title]`. Returns the bufnr.
    """
    return int(
        nvim.exec_lua(
            """
            local target, content, title, filetype, cmd = ...
            return vim.api.nvim_win_call(target, function()
              vim.cmd(cmd)
              local buf = vim.api.nvim_get_current_buf()
              vim.bo[buf].buftype = 'nofile'
              vim.bo[buf].bufhidden = 'hide'
              vim.bo[buf].swapfile = false
              vim.bo[buf].buflisted = false
              if filetype and filetype ~= '' then
                vim.bo[buf].filetype = filetype
              end
              vim.api.nvim_buf_set_lines(
                buf, 0, -1, false, vim.split(content, '\\n', { plain = true })
              )
              if title and title ~= '' then
                pcall(vim.api.nvim_buf_set_name, buf, '[vergil:' .. title .. ']')
              end
              vim.keymap.set('n', '<CR>', '<cmd>lua vergil.jump_link()<CR>',
                { buffer = buf, silent = true, noremap = true })
              return buf
            end)
            """,
            _resolve_target(nvim, win),
            content,
            title or "",
            filetype or "",
            "vnew" if vertical else "new",
        )
    )


def quickfix(
    nvim,
    items: list[dict],
    replace: bool = True,
    title: str = "vergil",
) -> int:
    """Populate the quickfix list with `items` and open the qf window.

    Each item dict matches nvim's quickfix shape: `filename`, `lnum`,
    optional `col`, optional `text`, optional `type` (E/W/I). The qf
    window opens at the bottom; focus is restored to the previous window
    so the agent's terminal isn't grabbed.

    Returns the number of items installed.
    """
    nvim.exec_lua(
        """
        local items, action, title = ...
        -- context tags the list as vergil-owned so `vergil clear` can
        -- recognize it regardless of the (user-chosen) title.
        vim.fn.setqflist(
          {}, action, { items = items, title = title, context = { vergil = true } })
        vim.cmd('botright copen')
        vim.cmd('wincmd p')
        """,
        items,
        "r" if replace else "a",
        title,
    )
    return len(items)


def _line_field(obj: dict, key: str, default: int | None = None) -> int:
    """Fetch a 1-based line-number field from a stop object.

    bool is an int subclass; `true` is not a line number.
    """
    v = obj.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool) or v < 1:
        raise ValueError(f"'{key}' (integer >= 1) is required")
    return v


# Stop `type` -> highlight group. All default-linked to diff groups in the
# Lua bootstrap: green for new functionality, the changed-text accent for
# refactors, red for bugs. No "delete" type — a tour visits code that
# exists, so deleted code has no lines to highlight. Untyped stops ("other
# change") fall back to the -g/--group choice.
TYPE_GROUPS = {
    "new": "VergilTourNew",
    "refactor": "VergilTourRefactor",
    "bug": "VergilTourBug",
}


def _parse_stop(obj: dict) -> dict:
    """Validate one stop object into canonical form.

    Raises ValueError with a bare reason (the caller prefixes the line
    number) or FileNotFoundError with full path detail (same shape as
    `vergil open`, so it needs no prefix).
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
    p = Path(file).expanduser()
    try:
        abspath = str(p.resolve(strict=True))
    except FileNotFoundError as e:
        raise FileNotFoundError(
            f"file not found: {file} (resolved: {p.resolve()}, cwd: {Path.cwd()})"
        ) from e
    return {"file": abspath, "line": line, "end": end, "text": text, "type": typ}


def parse_stops(raw: str) -> list[dict]:
    """Parse and validate JSON-Lines tour stops from `raw` stdin text.

    Validation is atomic: any malformed line or missing file raises before
    the caller stages anything, so a bad tour leaves nvim untouched. Field
    rules live in _parse_stop; this loop owns JSON decoding and prefixes
    every field error with the offending line number.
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
    already fit pass through verbatim — only overlong lines are reflowed.
    """
    if not text:
        return text
    width = _WRAP_WIDTH - 2  # the `┃ ` gutter
    lines: list[str] = []
    for i, src in enumerate(text.split("\n")):
        # The [n/total] header lands on the first source line only.
        indent = " " * len(f"[{n}/{total}] ") if i == 0 else ""
        if not src.strip():
            lines.append("")
            continue
        if len(indent) + len(src) <= width:
            lines.append(src)
            continue
        pieces = textwrap.wrap(src, width=width, initial_indent=indent)
        pieces[0] = pieces[0][len(indent):]
        lines.extend(pieces)
    return "\n".join(lines)


def tour(
    nvim,
    stops: list[dict],
    title: str = "vergil tour",
    group: str = "VergilTourStop",
) -> int:
    """Stage a guided tour (highlights, virt_lines commentary, quickfix).

    One exec_lua round trip; `stops` must come from `parse_stops`. Staging
    only — buffers load hidden, focus and cursor stay with the user, and
    the announcer autocmds echo as they walk stops via :cnext/:cprev.
    Commentary renders as virtual lines *above* each stop's range, so the
    user reads the note first, then the code it annotates; it is re-wrapped
    to 72 rendered columns like any prose. Typed stops (new/refactor/bug)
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
    nvim.exec_lua(
        "local stops, opts = ...; return vergil.tour(stops, opts)",
        staged,
        {"title": title, "group": group},
    )
    return total


def split_file(
    nvim,
    file: str,
    line: int = 1,
    col: int = 1,
    vertical: bool = True,
    *,
    win: int | None = None,
) -> int:
    """Carve a new window in the target view and load `file` into it.

    Where `_open` *replaces* the target window's buffer, `split_file`
    leaves the existing buffer in place and adds an adjacent window
    showing `file`. Useful when the agent wants to *add* context — diff
    against another file, show a referenced symbol — without clobbering
    whatever the user (or the agent's previous step) was looking at.

    The split happens inside `nvim_win_call(target, ...)`, so it carves
    space out of the file-viewer side of the layout rather than the
    caller's terminal, and the caller's focus is restored on return.
    Returns the bufnr loaded into the new window.
    """
    p = Path(file).expanduser()
    try:
        abspath = str(p.resolve(strict=True))
    except FileNotFoundError as e:
        raise FileNotFoundError(
            f"file not found: {file} (resolved: {p.resolve()}, cwd: {Path.cwd()})"
        ) from e
    line = max(1, line)
    col = max(1, col)
    return int(
        nvim.exec_lua(
            """
            local target, file, line, col, cmd = ...
            return vim.api.nvim_win_call(target, function()
              vim.cmd(cmd .. ' ' .. vim.fn.fnameescape(file))
              vim.api.nvim_win_set_cursor(0, {line, col - 1})
              vim.cmd('normal! zz')
              return vim.api.nvim_get_current_buf()
            end)
            """,
            _resolve_target(nvim, win),
            abspath,
            line,
            col,
            "vsplit" if vertical else "split",
        )
    )


def goto(nvim, loc: Location, *, win: int | None = None) -> None:
    _open(nvim, loc.file, loc.line, loc.col, target=win)


def message(nvim, msg: str, level: str = "info") -> None:
    hl = LEVEL_HL.get(level, "Normal")
    nvim.api.echo([[msg, hl]], True, {})


def highlight_range(
    nvim,
    file: str,
    start: int,
    end: int,
    group: str = "Search",
    *,
    win: int | None = None,
) -> None:
    """Highlight lines `start..end` (1-indexed, inclusive) in `file`.

    Uses the bufnr returned by `_open` rather than `nvim.current.buffer`
    so highlights land on the file even when `_open` ran in a non-focused
    target window (caller's terminal stays untouched).
    """
    if end < start:
        start, end = end, start
    bufnr = _open(nvim, file, start, 1, target=win)
    ns = _ns(nvim)
    for ln in range(start - 1, end):
        nvim.api.buf_add_highlight(bufnr, ns, group, ln, 0, -1)


def clear(nvim, file: str | None = None) -> None:
    """Clear vergil-namespaced highlights/virt_lines, floats, and tour state.

    With `file` set, only that buffer's marks are cleared and the tour's
    navigation (quickfix list, announcer augroup, state) is left intact —
    a scoped clear must not half-kill a tour spanning other files. A full
    clear tears the tour down completely.
    """
    ns = _ns(nvim)
    if file is None:
        for buf in nvim.buffers:
            nvim.api.buf_clear_namespace(buf, ns, 0, -1)
    else:
        abspath = str(Path(file).expanduser().resolve())
        for buf in nvim.buffers:
            if buf.name == abspath:
                nvim.api.buf_clear_namespace(buf, ns, 0, -1)
    _close_floats(nvim)
    if file is not None:
        return
    # Tour teardown: drop the announcer augroup + state, then close/empty
    # the quickfix list — but only one vergil staged itself (tagged via
    # setqflist context, so any --title works); never clobber a list the
    # user built themselves.
    nvim.exec_lua(
        """
        vergil.tour_clear()
        local ctx = vim.fn.getqflist({ context = 1 }).context
        if type(ctx) == 'table' and ctx.vergil then
          vim.cmd('cclose')
          vim.fn.setqflist({}, 'r', { items = {}, title = '', context = {} })
        end
        """
    )


def _close_floats(nvim) -> None:
    """Close any windows we previously tagged as vergil guide floats."""
    for win in nvim.api.list_wins():
        try:
            tag = nvim.api.win_get_var(win, "vergil_float")
        except Exception:
            continue
        if tag:
            try:
                nvim.api.win_close(win, True)
            except Exception:
                pass


def show_float(
    nvim,
    msg: str,
    transient: bool = False,
    ttl: float | None = None,
    *,
    win: int | None = None,
) -> None:
    """Show a floating window with `msg`. Persistent by default.

    Anchored to the target window's buffer position via `relative='win' +
    bufpos`, so the bubble appears at the *file's* cursor (the line being
    annotated) regardless of where the user's actual focus is sitting.

    Dismissal is opt-in:
      - `transient=True` arms a one-shot autocmd on `CursorMoved`,
        `CursorMovedI`, `TermLeave`, and `ModeChanged` — covers normal,
        insert, and terminal modes so the float dismisses on real user
        activity rather than vanishing only outside `:terminal`.
      - `ttl=N` schedules a `vim.defer_fn` close after N seconds.
      - Both flags may be combined; whichever fires first closes the
        window (subsequent close attempts no-op via `pcall`).
      - With neither flag the float persists until the next vergil call
        that opens or clears floats (`point`, `highlight -m`, `clear`).
    """
    _close_floats(nvim)
    lines = msg.splitlines() or [""]
    width = min(max((len(line) for line in lines), default=1), 80)
    height = min(len(lines), 12)
    buf = nvim.api.create_buf(False, True)
    nvim.api.buf_set_lines(buf, 0, -1, False, lines[:height])
    nvim.api.buf_set_option(buf, "modifiable", False)
    nvim.api.buf_set_option(buf, "bufhidden", "wipe")
    target = _resolve_target(nvim, win)
    cur = nvim.api.win_get_cursor(target)
    win = nvim.api.open_win(
        buf,
        False,
        {
            "relative": "win",
            "win": target,
            "bufpos": [cur[0] - 1, cur[1]],
            "row": 1,
            "col": 0,
            "width": width + 2,
            "height": height,
            "style": "minimal",
            "border": "rounded",
            "focusable": False,
        },
    )
    nvim.api.win_set_var(win, "vergil_float", True)
    if transient or (ttl and ttl > 0):
        nvim.exec_lua(
            """
            local win, transient, ttl_ms = ...
            if transient then
              vim.api.nvim_create_autocmd(
                {'CursorMoved', 'CursorMovedI', 'TermLeave', 'ModeChanged'},
                { once = true,
                  callback = function()
                    pcall(vim.api.nvim_win_close, win, true)
                  end })
            end
            if ttl_ms > 0 then
              vim.defer_fn(function()
                pcall(vim.api.nvim_win_close, win, true)
              end, ttl_ms)
            end
            """,
            int(win.handle),
            bool(transient),
            int(ttl * 1000) if ttl else 0,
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
    _open(nvim, loc.file, loc.line, loc.col, target=win)
    if msg:
        show_float(nvim, msg, transient=transient, ttl=ttl, win=win)


def evaluate(nvim, expr: str):
    return nvim.eval(expr)
