# vergil

Drive a running Neovim from agents and shell. A small set of stateless
primitives so an LLM (or you) can open files, jump to a position,
highlight a range, show a floating annotation, or echo a message —
basically, "show the user this code."

Named after Dante's guide through the inferno. Output is shaped per the
[AXI](https://axi.md) (Agent eXperience Interface) approach so calls from
agents stay token-cheap and self-disclosing.

## How it works

`vergil` connects to a running Neovim instance over its msgpack-RPC socket
(via `pynvim`). Start Neovim with a known socket so vergil can find it:

```bash
nvim --listen /tmp/nvim.sock
# or set in your shell: export NVIM_LISTEN_ADDRESS=/tmp/nvim.sock
```

Inside a `:terminal` buffer Neovim already exports `$NVIM`, so vergil
auto-discovers it. Otherwise vergil falls back to scanning
`/run/user/$UID/nvim.*.0` and `/tmp/nvim*.sock`.

There is no persistent state on disk and no long-running process. Each
command is one Lua call into a small runtime vergil installs on connect
(`src/vergil/lua/vergil.lua`); `vergil tour` stages state inside Neovim
itself (a quickfix list and extmarks), all of which `vergil clear`
removes.

Vergil never shows a file in a terminal, quickfix, or scratch window. It
uses the current window when that window shows a file, else the first
file window in the current tab. If the tab has no file window, vergil
opens a vertical split for the file. So an agent that runs vergil from a
`:terminal` inside the same nvim keeps its own view. Pass `--win HANDLE`
(from the `win` column of any windows table) to choose a window yourself.
The handle must name a file window, except for `split` and `scratch`,
which add a window next to any window.
Files open with `:noswapfile`, so a stale swap file never raises E325 or
prompts, and a line past the end of the file clamps to the last line.

## Installation

Vergil needs Python 3.11 or later. It is tested with Neovim 0.12.

```bash
uv tool install git+https://github.com/ryanfreckleton/vergil
```

From a checkout: `uv tool install .`

To teach a coding agent the workflow, copy [SKILL.md](SKILL.md) into the
agent's skills folder, for example `~/.claude/skills/vergil/SKILL.md`.

## Usage

Run `vergil --help` for the command list and `vergil <cmd> --help` for
flags. Output is self-documenting — every TOON block carries its own
schema header and every command ends with a `hint:` line suggesting
plausible next commands, so the CLI is its own reference.

Common flags go before the subcommand: `vergil --socket PATH --json
open FILE`. They are `--socket PATH`, `--json`, `--full`, `-q/--quiet`.

Exit codes: `0` success, `1` nvim rejected the operation (the reason is
printed as `error: nvim: ...`), `2` configuration, IO, or input error.

When nvim waits at a hit-enter prompt it answers no request. Vergil then
exits `1` at once instead of hanging; press Enter in nvim and retry.

### Guided tours

`vergil tour` reads stops as JSON Lines on stdin and stages a whole
guided walkthrough in one shot — line highlights, commentary pinned
above each stop as virtual lines, and a quickfix list to step through:

```bash
vergil tour --title "auth refactor" <<'EOF'
{"file": "src/auth.py", "line": 12, "end": 18, "type": "new", "text": "Token check moved here.\nNote the early return."}
{"file": "src/routes.py", "line": 40, "type": "refactor", "text": "Callers now pass the session explicitly."}
EOF
```

Each stop needs `file` and `line`; `end` (defaults to `line`) extends the
highlight range and `text` is the commentary (re-wrapped to 72 rendered
columns, so write it as prose). An optional `type` color-codes the stop:
`new` (new functionality, green), `refactor` (refactored existing
functionality, accent), or `bug` (red); leave it off for any other
change. Each comment's gutter bar takes the same color. Walk the stops
with `]q` /
`[q` or `<CR>` in the quickfix window; nvim shows `(2 of 2): <first
comment line>` on each jump. Staging never moves
your cursor or steals focus; `vergil clear` ends the tour.

Be judicious with highlight ranges: highlight only what the comment is
about — a new function's name, a changed condition, a few key lines —
never whole functions or files. The quickfix entry already carries the
location, and `text` is the place for explanation; a wide highlight
buries the point it was meant to make.

Highlight groups (all background-only bands by default, so syntax colors
stay intact underneath): untyped stops use `VergilTourStop` (linked to
`DiffAdd`), typed stops use `VergilTourNew` (`DiffAdd`),
`VergilTourRefactor` (`DiffText`), and `VergilTourBug` (`DiffDelete`),
and commentary uses `VergilTourComment` (`Comment`). All links are
defined with `default = true`, so your colorscheme or a `:highlight`
command overrides them, and `-g GROUP` swaps the untyped group for a
single tour.

### Scratch outlines

`vergil scratch` opens a throwaway buffer in a new split with text you
pass as an argument or on stdin (`-`). Give it `--ft markdown` for
syntax colors and `-t TITLE` for a display name. Press `<CR>` on a
`path/to/file.py:42` token and the file opens at that line in another
window; the outline stays put. Use it for prose that does not fit
per-line stops: a diff summary, a list of findings, an index of a tour.

```bash
vergil scratch - -t findings --ft markdown <<'EOF'
# Review findings (press <CR> on a path to jump)

- src/auth.py:12  token check moved
- src/routes.py:40  callers pass the session
EOF
```

## AXI design notes

Vergil follows the [AXI](https://axi.md) design principles for agent-facing
CLIs:

- **TOON-ish output by default.** Compact `key: value` blocks and
  `name[N]{schema}:` tables instead of JSON. Measured ~25% shorter than
  `--json` on the same payload, which directly cuts agent token cost.
- **Pre-computed aggregates.** `vergil where` and `vergil snapshot`
  return socket, layout, focus, and diagnostics in a single round trip —
  no follow-up `eval` needed.
- **Ambient layout context.** Every state-affecting command appends a
  compact `windows[N]{...}` table showing all splits, their positions,
  sizes, focus marker, and cursor — so agents always see *where* their
  changes landed without an extra `snapshot` call.
- **Combined operations.** `point` is `goto`+float; `highlight -m` is
  `highlight`+float. One call, one round trip.
- **One round trip per command.** Every operation is a single
  `exec_lua` call into the runtime, and the confirmation (target window
  state plus layout) is one more. `vergil tour` validates every stop in
  Python first (atomic: a bad stop stages nothing), then installs all
  highlights, virtual-line comments, and quickfix entries in that one
  call.
- **Content-first confirmations.** Every state-changing command finishes
  by printing the resulting layout. Agents can see whether the action
  landed correctly without a follow-up query.
- **Contextual disclosure.** Each command appends a `hint:` line listing
  plausible next commands.
- **Truncation with size hint + escape hatch.** Long messages are cut to
  120 chars in default output and tagged with `(+N chars; --full)`.
- **Structured errors with clean exit codes.** All error paths write
  `error: <reason>` to stderr and exit non-zero. Codes: `0` success,
  `1` nvim rejected the operation, `2` configuration/IO error (no nvim,
  missing file, bad input).

Pass `--json` on any command to opt into a stable JSON envelope when you
need machine parsing.

## Tests

```bash
uv run --group dev pytest          # unit tests and live tests against a headless nvim
```

`tear/` holds a model test for [tear](https://github.com/anomalyco/tear).
It runs seeded sequences of real vergil commands and user actions against
a real `nvim --clean --headless`, and checks the rules above after every
step. nvim runs inside tear's deterministic sandbox (virtual clock, fixed
seed, no network), so a failure replays exactly from its token.

```bash
cd tear && bun install
bunx tear test vergil.tear.ts --runs 200     # explore
bunx tear test vergil.tear.ts --plant-bug    # prove the test can fail
bunx tear test vergil.tear.ts --replay TOKEN # reproduce one failure
```

It needs Bun and `uv sync` (for `.venv`). An AppImage nvim does not start
inside the sandbox; set `VERGIL_TEAR_NVIM` to an extracted or distro
binary. `VERGIL_TEAR_NO_DET=1` runs nvim outside the sandbox.

By default nvim runs headless, and a headless nvim never shows a hit-enter
prompt. Screen mode runs nvim with its real terminal UI in a pty, through
[terminal-control](https://github.com/anomalyco/terminal-control). The
model then also reads the screen: no command may end at a prompt or leave
an error on screen, and a command sent while nvim waits at a prompt must
fail fast.

```bash
bun add -d @kitlangton/terminal-control      # prebuilt termctrl
VERGIL_TEAR_TERMCTRL=/path/to/termctrl bunx tear test vergil.tear.ts --runs 100
```

`VERGIL_TEAR_CONFIG=1` loads your own nvim config instead of `--clean`
(ShaDa off). Add `VERGIL_TEAR_NO_DET=1` then: plugins that start child
processes (ALE, gitgutter) can stall nvim inside the tear 0.3.1 sandbox.
A failure in this mode may come from a plugin and not from vergil.

Limits: the screen is read after each step, so an error that flashes and
is redrawn within one step is only caught through `:messages`. `--ttl` is
not in the model: the sandbox's virtual clock jumps ahead whenever nvim is
idle.

## License

[ISC](LICENSE)
