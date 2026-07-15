---
name: vergil
description: Drive a running Neovim from the shell to give guided code tours — open files, jump to positions, and stage color-coded highlights with inline commentary. Triggers when the user asks to give or walk them through a guided code tour, show or point at code in nvim, explain a change/diff in the editor, or otherwise drive a running Neovim from an agent.
allowed-tools: Bash, Read
---

# Guided code tours in Neovim with `vergil`

`vergil` drives a **running** Neovim over its msgpack-RPC socket so you can show
the user code: open files, jump to positions, highlight ranges, and stage whole
color-coded walkthroughs. It is stateless — each call connects, acts, and exits;
the only persistent state lives inside nvim (a tour's quickfix list, extmarks,
and one augroup), all removed by `vergil clear`.

## Connect to an nvim

vergil needs a running nvim listening on a socket.

- If the user already has nvim open, it may be discoverable: `vergil status`
  (auto-discovers via `$NVIM`, then `/run/user/$UID/nvim.*.0`, `/tmp/nvim*.sock`).
- To start a fresh nvim in a new terminal tab (WezTerm example), give it a known
  socket and pass `--socket` on every call:

```bash
SOCK=/tmp/vergil-tour.sock
wezterm cli spawn --cwd "$PWD" -- nvim --listen "$SOCK" path/to/file
vergil --socket "$SOCK" status      # confirm the connection
```

When `$NVIM` / `$NVIM_LISTEN_ADDRESS` is set (e.g. inside a `:terminal`),
`--socket` is optional.

## Prefer `vergil tour` for walkthroughs

`vergil tour` stages an entire guided tour in ONE call from JSON-Lines on stdin:
color-coded line highlights (background-only bands, so the user's syntax colors
show through), commentary pinned as virtual lines above each stop, and a
quickfix list to step through. This is the right tool for "give me a guided
tour" — reach for it before the one-off primitives below.

```bash
vergil --socket "$SOCK" tour --title "auth refactor" <<'EOF'
{"file": "src/auth.py", "line": 12, "end": 18, "type": "new", "text": "Token check moved here.\nNote the early return."}
{"file": "src/routes.py", "line": 40, "type": "refactor", "text": "Callers now pass the session explicitly."}
{"file": "src/db.py", "line": 88, "type": "bug", "text": "Fixes the N+1 that shipped last week."}
EOF
```

Per stop:
- `file` and `line` are required; `end` (default `line`) extends the highlight range.
- `text` is the commentary — write it as prose; it re-wraps at 72 columns and its
  first line becomes the quickfix entry. Use `\n` to start a new paragraph.
- `type` color-codes the stop: `new` (green / `DiffAdd`), `refactor`
  (accent / `DiffText`), `bug` (red / `DiffDelete`); omit for a neutral stop.
  The comment's gutter bar matches. Override the untyped band with `-g GROUP`.

The user walks stops with `]q` / `[q` or `<CR>` in the quickfix window; the first
comment line of each stop is echoed as they land on it (`tour [2/3]: ...`).
Staging never moves the cursor or steals focus. `vergil clear` ends the tour.

**Keep highlight ranges tight** — a changed condition, a new function's name, a
few key lines. A wide highlight buries the point, and the quickfix entry already
carries the location; `text` is where the explanation goes.

## One-off primitives (ad hoc pointing)

For a single gesture rather than a staged tour:

```bash
vergil --socket "$SOCK" open FILE -l LINE                    # open a file at a line
vergil --socket "$SOCK" goto FILE:LINE[:COL]                 # jump
vergil --socket "$SOCK" point FILE:LINE -m "note"            # jump + floating note
vergil --socket "$SOCK" highlight FILE START END -m "note"   # highlight range + float
vergil --socket "$SOCK" message "text"                       # echo in the command area
vergil --socket "$SOCK" clear                                # remove all vergil state
```

Floating messages (`-m`) render on a **single line** and truncate at roughly one
editor width — fine for a short phrase, but for anything longer use `vergil tour`,
whose virtual-line commentary wraps as prose. `point`/`highlight` floats accept
`--transient` (dismiss on cursor/mode change) and `--ttl N` (dismiss after N s).

## Inspect state

```bash
vergil --socket "$SOCK" where       # socket, current buffer, position, highlight count
vergil --socket "$SOCK" snapshot    # tabs, windows, buffers, cursor, diagnostics
```

## Notes

- Output is compact TOON; add `--json` for machine parsing, `--full` to disable
  truncation. Every command ends with a `hint:` line of plausible next steps, and
  state-changing commands append a `windows[...]` table showing where the action
  landed.
- If you drive from a `:terminal` inside the *same* nvim, `open` edits the focused
  window — scan the ambient `windows[...]` table for your own `term:` row and
  switch focus first (`vergil eval 'execute("wincmd w")'`). Driving from a
  separate shell (the common case) needs no such care.
