-- vergil runtime — installed into a connected nvim via exec_lua on every
-- connect. Everything lives under _G.vergil; re-running this chunk is safe.
-- Each CLI command maps to one function here, so a command costs one RPC
-- round trip plus the report it prints.

_G.vergil = _G.vergil or {}
local M = _G.vergil
local api = vim.api
local NS = api.nvim_create_namespace('vergil')

-- ---------------------------------------------------------------------------
-- Target window
-- ---------------------------------------------------------------------------

-- A window vergil may show a file in: a normal (non-floating) window whose
-- buffer is an ordinary file buffer. Terminals, quickfix, help, scratch
-- outlines, and floats are never targets.
local function is_viewer(win)
  if api.nvim_win_get_config(win).relative ~= '' then return false end
  return vim.bo[api.nvim_win_get_buf(win)].buftype == ''
end

-- Pick the window to operate in. An explicit handle wins. Otherwise the
-- current window if it is a viewer, else the first viewer in the current
-- tab, else the current window (M.open then splits it; see there). The
-- "first viewer" rule is what keeps an agent that drives vergil from a
-- :terminal from replacing its own view.
function M.target(win)
  if win and win ~= vim.NIL and win ~= 0 then
    if not api.nvim_win_is_valid(win) then error('invalid window: ' .. win, 0) end
    return win
  end
  local cur = api.nvim_get_current_win()
  if is_viewer(cur) then return cur end
  for _, w in ipairs(api.nvim_tabpage_list_wins(0)) do
    if is_viewer(w) then return w end
  end
  return cur
end

-- ---------------------------------------------------------------------------
-- Inspection
-- ---------------------------------------------------------------------------

-- Snapshot of nvim state: layout, cursor, last visual selection, loaded
-- buffers, diagnostics counts, and recent jumps. Buffer contents are not
-- inlined — use get_buffer to pull excerpts on demand.
function M.snapshot()
  local current_win = api.nvim_get_current_win()
  local diag_all = vim.diagnostic.get()
  local diag_by_buf = {}
  for _, d in ipairs(diag_all) do
    diag_by_buf[d.bufnr] = (diag_by_buf[d.bufnr] or 0) + 1
  end

  local tabs = {}
  for _, tabid in ipairs(api.nvim_list_tabpages()) do
    local windows = {}
    for _, winid in ipairs(api.nvim_tabpage_list_wins(tabid)) do
      local bufnr = api.nvim_win_get_buf(winid)
      local cursor = api.nvim_win_get_cursor(winid)
      local pos = api.nvim_win_get_position(winid)
      table.insert(windows, {
        winid = winid,
        bufnr = bufnr,
        bufname = api.nvim_buf_get_name(bufnr),
        filetype = vim.bo[bufnr].filetype,
        modified = vim.bo[bufnr].modified,
        width = api.nvim_win_get_width(winid),
        height = api.nvim_win_get_height(winid),
        row = pos[1],
        col = pos[2],
        cursor_line = cursor[1],
        cursor_col = cursor[2],
        is_current = (winid == current_win),
        diagnostics = diag_by_buf[bufnr] or 0,
      })
    end
    table.insert(tabs, {
      tabid = tabid,
      tabnr = api.nvim_tabpage_get_number(tabid),
      is_current = (tabid == api.nvim_get_current_tabpage()),
      windows = windows,
    })
  end

  local buffers = {}
  for _, bufnr in ipairs(api.nvim_list_bufs()) do
    if api.nvim_buf_is_loaded(bufnr) and vim.bo[bufnr].buflisted then
      table.insert(buffers, {
        bufnr = bufnr,
        bufname = api.nvim_buf_get_name(bufnr),
        filetype = vim.bo[bufnr].filetype,
        modified = vim.bo[bufnr].modified,
        line_count = api.nvim_buf_line_count(bufnr),
        diagnostics = diag_by_buf[bufnr] or 0,
      })
    end
  end

  local last_visual
  local s, e = vim.fn.getpos("'<"), vim.fn.getpos("'>")
  if s[2] > 0 and e[2] > 0 then
    last_visual = {
      start_line = s[2], start_col = s[3],
      end_line   = e[2], end_col   = e[3],
    }
  end

  local jumps_raw = vim.fn.getjumplist()[1] or {}
  local jumps = {}
  for i = math.max(1, #jumps_raw - 9), #jumps_raw do
    local j = jumps_raw[i]
    if j then
      table.insert(jumps, {
        bufnr = j.bufnr,
        bufname = api.nvim_buf_get_name(j.bufnr),
        line = j.lnum,
        col = j.col,
      })
    end
  end

  return {
    cwd = vim.fn.getcwd(),
    mode = vim.fn.mode(),
    tabs = tabs,
    buffers = buffers,
    last_visual = last_visual,
    recent_jumps = jumps,
    total_diagnostics = #diag_all,
  }
end

-- The confirmation every state-changing command prints, in one round trip:
-- the target window's buffer, cursor, and vergil mark count, plus the
-- full snapshot for the layout table.
function M.report(win)
  local target = M.target(win)
  local buf = api.nvim_win_get_buf(target)
  local cur = api.nvim_win_get_cursor(target)
  return {
    buffer = api.nvim_buf_get_name(buf),
    line = cur[1],
    col = cur[2] + 1,
    highlights = #api.nvim_buf_get_extmarks(buf, NS, 0, -1, {}),
    snapshot = M.snapshot(),
  }
end

-- Fetch a slice of a buffer (1-indexed, inclusive). bufnr=0 means current.
function M.get_buffer(bufnr, start_line, end_line)
  if bufnr == 0 or bufnr == nil then
    bufnr = api.nvim_get_current_buf()
  end
  local total = api.nvim_buf_line_count(bufnr)
  start_line = math.max(1, start_line or 1)
  end_line   = math.min(total, end_line or total)
  local lines = api.nvim_buf_get_lines(bufnr, start_line - 1, end_line, false)
  return table.concat(lines, "\n")
end

-- ---------------------------------------------------------------------------
-- Showing files
-- ---------------------------------------------------------------------------

-- Show o.file at (o.line, o.col) in the target window and recenter.
-- o.split = 'vsplit' | 'split' adds a window instead of replacing the
-- target's buffer. Returns the bufnr.
--
-- `noswapfile`: vergil only shows files, so a stale swap file must neither
-- raise E325 nor pop the ATTENTION prompt. `hide`: a modified previous
-- buffer stays alive in the buffer list instead of raising E37. The line is
-- clamped to the buffer (stale line numbers are common in agent input).
--
-- A file never replaces the view of a non-viewer window. With no viewer in
-- the tab (an agent's :terminal fills the screen), the file gets a vertical
-- split carved from the target instead. An explicit o.win that is not a
-- viewer is an error: an agent that passes its own terminal by mistake
-- must keep its view.
function M.open(o)
  local target = M.target(o.win)
  local split = o.split
  if not split and not is_viewer(target) then
    if o.win and o.win ~= vim.NIL and o.win ~= 0 then
      error('window ' .. target .. ' is not a file window', 0)
    end
    split = 'vsplit'
  end
  return api.nvim_win_call(target, function()
    local cmd = split and ('noswapfile ' .. split) or 'noswapfile hide edit'
    vim.cmd(cmd .. ' ' .. vim.fn.fnameescape(o.file))
    local buf = api.nvim_get_current_buf()
    local line = math.min(math.max(o.line or 1, 1), api.nvim_buf_line_count(buf))
    api.nvim_win_set_cursor(0, { line, math.max((o.col or 1) - 1, 0) })
    vim.cmd('normal! zz')
    return buf
  end)
end

-- Open o.file and band lines o.line..o['end'] with o.group.
function M.highlight(o)
  local buf = M.open(o)
  local n = api.nvim_buf_line_count(buf)
  for ln = math.min(o.line, n), math.min(o['end'], n) do
    api.nvim_buf_set_extmark(buf, NS, ln - 1, 0, { line_hl_group = o.group })
  end
  return buf
end

-- Open a scratch buffer in a new split (o.cmd = 'vnew' | 'new') carved
-- from the target window, filled with o.content. nofile + hidden +
-- unlisted + no swap: no on-disk identity, never prompts, survives when
-- its window moves on (`:b#` brings it back). `<CR>` on a `path:line`
-- token jumps there via jump_link; gF and friends keep stock semantics.
function M.scratch(o)
  return api.nvim_win_call(M.target(o.win), function()
    vim.cmd(o.cmd)
    local buf = api.nvim_get_current_buf()
    vim.bo[buf].buftype = 'nofile'
    vim.bo[buf].bufhidden = 'hide'
    vim.bo[buf].swapfile = false
    vim.bo[buf].buflisted = false
    if o.filetype and o.filetype ~= '' then
      vim.bo[buf].filetype = o.filetype
    end
    api.nvim_buf_set_lines(buf, 0, -1, false, vim.split(o.content, '\n', { plain = true }))
    if o.title and o.title ~= '' then
      pcall(api.nvim_buf_set_name, buf, '[vergil:' .. o.title .. ']')
    end
    vim.keymap.set('n', '<CR>', '<cmd>lua vergil.jump_link()<CR>',
      { buffer = buf, silent = true, noremap = true })
    return buf
  end)
end

-- Split a whitespace-bounded token into (abspath, line) when it names a
-- readable file, else nil. Accepts `path`, `path:line` and `path:line:col`,
-- with the punctuation prose puts around a link: `(src/a.py:3),`.
function M.parse_link(token)
  token = (token or ''):gsub('^[%(%[<"\'`]+', ''):gsub('[%)%]>"\'`,.;:]+$', '')
  local file, lnum = token:match('^(.+):(%d+):%d+$')
  if not file then file, lnum = token:match('^(.+):(%d+)$') end
  if not file then file = token end
  if file == '' then return nil end
  local abspath = vim.fn.fnamemodify(file, ':p')
  if vim.fn.filereadable(abspath) == 0 then return nil end
  return abspath, tonumber(lnum) or 1
end

-- Jump to the `path[:line]` under the cursor in a viewer window other than
-- the current one, so a scratch outline stays put while the user reads
-- from it. With no other viewer the file gets a vertical split.
--
-- A word that names no readable file does nothing. Before this check,
-- <CR> on any word of the prose opened an empty buffer of that name.
function M.jump_link()
  -- <cWORD> is whitespace-bounded, so `path/to/foo.py:42` stays one token.
  local abspath, lnum = M.parse_link(vim.fn.expand('<cWORD>'))
  if not abspath then return end

  local cur_win = api.nvim_get_current_win()
  local target
  for _, win in ipairs(api.nvim_tabpage_list_wins(0)) do
    if win ~= cur_win and is_viewer(win) then
      target = win
      break
    end
  end
  if target then
    -- Focus follows the jump; `<C-w>p` returns to the outline. Focus
    -- first, then open. In the other order, with 'splitkeep' screen and a
    -- large 'scrolloff', nvim "fixes" the cursor when it enters the window
    -- and the jump lands some lines above the link's target.
    api.nvim_set_current_win(target)
    M.open({ win = target, file = abspath, line = lnum, col = 1 })
    return
  end
  vim.cmd('noswapfile vsplit ' .. vim.fn.fnameescape(abspath))
  api.nvim_win_set_cursor(0, { math.min(lnum, api.nvim_buf_line_count(0)), 0 })
  vim.cmd('normal! zz')
end

-- ---------------------------------------------------------------------------
-- Floats
-- ---------------------------------------------------------------------------

-- on_key namespace of the transient float's key watcher.
local KEY_NS = api.nvim_create_namespace('vergil_transient')

function M.close_floats()
  vim.on_key(nil, KEY_NS)
  for _, w in ipairs(api.nvim_list_wins()) do
    local ok, tag = pcall(api.nvim_win_get_var, w, 'vergil_float')
    if ok and tag then pcall(api.nvim_win_close, w, true) end
  end
end

-- Show o.text in a float anchored at the target window's cursor line.
-- Persistent by default. o.transient closes it on the user's next key
-- press or mouse click, in any mode (terminal mode included); o.ttl_ms
-- closes it after a delay. With neither it lasts until the next vergil
-- call that opens or clears floats.
--
-- Transient watches keys (vim.on_key), not CursorMoved/ModeChanged. Those
-- events also fire with no user action: output in a focused terminal moves
-- its cursor, and vergil's own nvim_win_call out of a terminal changes the
-- mode. Either closed the float before the user had read it.
function M.float(o)
  M.close_floats()
  local lines = vim.split(o.text or '', '\n', { plain = true })
  if #lines > 12 then lines = vim.list_slice(lines, 1, 12) end
  local width = 1
  for _, l in ipairs(lines) do width = math.max(width, vim.fn.strdisplaywidth(l)) end
  local buf = api.nvim_create_buf(false, true)
  api.nvim_buf_set_lines(buf, 0, -1, false, lines)
  vim.bo[buf].modifiable = false
  vim.bo[buf].bufhidden = 'wipe'
  local target = M.target(o.win)
  local cur = api.nvim_win_get_cursor(target)
  local win = api.nvim_open_win(buf, false, {
    relative = 'win', win = target, bufpos = { cur[1] - 1, cur[2] },
    row = 1, col = 0, width = math.min(width, 80) + 2, height = #lines,
    style = 'minimal', border = 'rounded', focusable = false,
  })
  api.nvim_win_set_var(win, 'vergil_float', true)
  local function close() pcall(api.nvim_win_close, win, true) end
  if o.transient then
    vim.on_key(function()
      vim.on_key(nil, KEY_NS)
      -- Scheduled: a window must not close while nvim handles the key.
      vim.schedule(close)
    end, KEY_NS)
  end
  if (o.ttl_ms or 0) > 0 then
    vim.defer_fn(close, o.ttl_ms)
  end
  return win
end

-- ---------------------------------------------------------------------------
-- Tours
-- ---------------------------------------------------------------------------

-- Stage a guided tour in one call: per-stop line highlights, commentary
-- pinned as virt_lines, and a quickfix list. Buffers load hidden — no
-- window shows them, the cursor never moves, focus stays where it was.
-- Re-running replaces any previous tour completely. `stops` entries:
-- {file=abspath, line, end, text, group}; `opts`: {title}. Inputs are
-- pre-validated Python-side.
--
-- There is deliberately no "you are at stop N" echo: nvim already prints
-- `(N of M): <first comment line>` on every quickfix jump, and a second
-- message on the same jump raises the hit-enter prompt in a TUI.
function M.tour(stops, opts)
  -- default=true: an existing user/colorscheme definition wins.
  -- DiffAdd is a background-only tint in most schemes — visible where
  -- CursorLine-style groups wash out, yet syntax colors stay intact under
  -- the band. Typed stops borrow the diff palette: green = new, the
  -- DiffText accent = refactor (DiffChange washes out), red = bug.
  api.nvim_set_hl(0, 'VergilTourComment', { link = 'Comment', default = true })
  api.nvim_set_hl(0, 'VergilTourStop', { link = 'DiffAdd', default = true })
  api.nvim_set_hl(0, 'VergilTourNew', { link = 'DiffAdd', default = true })
  api.nvim_set_hl(0, 'VergilTourRefactor', { link = 'DiffText', default = true })
  api.nvim_set_hl(0, 'VergilTourBug', { link = 'DiffDelete', default = true })
  -- Replace semantics: drop the previous tour's marks first. No is-loaded
  -- guard: extmarks survive :bunload, so skipping unloaded buffers would
  -- double marks on a re-run.
  for _, buf in ipairs(api.nvim_list_bufs()) do
    api.nvim_buf_clear_namespace(buf, NS, 0, -1)
  end

  local total = #stops
  local items = {}
  for i, stop in ipairs(stops) do
    local buf = vim.fn.bufadd(stop.file)
    -- Extmarks on an unloaded buffer fail — load first, without a swap
    -- file (see M.open).
    vim.cmd('noswapfile call bufload(' .. buf .. ')')
    local nlines = api.nvim_buf_line_count(buf)
    local line = math.min(stop.line, nlines)
    local endl = math.min(stop['end'], nlines)
    for ln = line, endl do
      api.nvim_buf_set_extmark(buf, NS, ln - 1, 0, { line_hl_group = stop.group })
    end
    local text_lines = {}
    if stop.text and stop.text ~= '' then
      text_lines = vim.split(stop.text, '\n', { plain = true })
    end
    -- The gutter cell carries the stop's band color, tying each comment to
    -- the kind of change it annotates.
    local virt = {
      { { '┃ ', stop.group },
        { string.format('[%d/%d] %s', i, total, text_lines[1] or ''), 'VergilTourComment' } },
    }
    for j = 2, #text_lines do
      table.insert(virt, { { '┃ ', stop.group }, { text_lines[j], 'VergilTourComment' } })
    end
    -- Commentary sits above the range like a review note.
    api.nvim_buf_set_extmark(
      buf, NS, line - 1, 0, { virt_lines = virt, virt_lines_above = true })
    local first = text_lines[1] or (vim.fn.fnamemodify(stop.file, ':~:.') .. ':' .. line)
    table.insert(items, { filename = stop.file, lnum = line, col = 1, text = first })
  end

  -- context tags the list as vergil-owned so M.clear can recognize it
  -- regardless of --title.
  vim.fn.setqflist({}, 'r', { items = items, title = opts.title, context = { vergil = true } })
  -- Restore focus by handle, not `wincmd p`: when the quickfix window is
  -- already open and focused, :copen moves nowhere and `wincmd p` would
  -- then take the user to some other window.
  local cur = api.nvim_get_current_win()
  vim.cmd('botright copen')
  if api.nvim_win_is_valid(cur) then api.nvim_set_current_win(cur) end
  return total
end

-- Shorten `msg` so it fits the command line in one row. A longer echo
-- wraps and raises the hit-enter prompt, which blocks the user and every
-- RPC call until they press Enter.
--
-- The room is v:echospace, not the screen width: the ruler and the showcmd
-- column take part of the last row, and a message that reaches them raises
-- the prompt too. (A full-width message did, on a default 80-column nvim.)
function M.fit_message(msg)
  msg = msg:gsub('\n.*', '')
  local max = math.max(vim.v.echospace, 1)
  if vim.fn.strdisplaywidth(msg) <= max then return msg end
  local n = math.max(max - 1, 0)
  local out = vim.fn.strcharpart(msg, 0, n)
  while n > 0 and vim.fn.strdisplaywidth(out) > max - 1 do
    n = n - 1
    out = vim.fn.strcharpart(msg, 0, n)
  end
  return out .. '…'
end

-- Echo `text` in the command area with highlight group `hl`, shortened
-- to one row (see fit_message) and kept in :messages.
function M.message(text, hl)
  api.nvim_echo({ { M.fit_message(text), hl } }, true, {})
end

-- Clear vergil marks, floats, and the tour's quickfix list. With `file`
-- (abs path) only that buffer's marks go and the quickfix list stays, so a
-- scoped clear never half-kills a tour spanning other files.
function M.clear(file)
  if file == vim.NIL then file = nil end
  for _, buf in ipairs(api.nvim_list_bufs()) do
    if file == nil or api.nvim_buf_get_name(buf) == file then
      api.nvim_buf_clear_namespace(buf, NS, 0, -1)
    end
  end
  M.close_floats()
  if file ~= nil then return end
  -- Only drop a quickfix list vergil staged itself; never a user's list.
  local ctx = vim.fn.getqflist({ context = 1 }).context
  if type(ctx) == 'table' and ctx.vergil then
    -- Empty the list first, and tolerate a failed :cclose. When the user
    -- closed every other window, nvim refuses to close the quickfix window
    -- (E444); the tour must still end, with that window left empty.
    vim.fn.setqflist({}, 'r', { items = {}, title = '', context = {} })
    pcall(vim.cmd, 'cclose')
  end
end
