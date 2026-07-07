-- vergil snapshot helpers — installed into a connected nvim via exec_lua.
-- All exports namespaced under _G.vergil to avoid global pollution.
-- Idempotent: re-running this chunk is safe.

_G.vergil = _G.vergil or {}

-- Snapshot of nvim state. Returns a Lua table (pynvim deserializes it to a
-- Python dict). Includes layout, cursor, last visual selection, loaded
-- buffers, diagnostics counts, and recent jumps. Buffer contents are not
-- inlined — use vergil.get_buffer to pull excerpts on demand.
function _G.vergil.snapshot()
  local current_win = vim.api.nvim_get_current_win()
  local diag_all = vim.diagnostic.get()
  local diag_by_buf = {}
  for _, d in ipairs(diag_all) do
    diag_by_buf[d.bufnr] = (diag_by_buf[d.bufnr] or 0) + 1
  end

  local tabs = {}
  for _, tabid in ipairs(vim.api.nvim_list_tabpages()) do
    local windows = {}
    for _, winid in ipairs(vim.api.nvim_tabpage_list_wins(tabid)) do
      local bufnr = vim.api.nvim_win_get_buf(winid)
      local cursor = vim.api.nvim_win_get_cursor(winid)
      local pos = vim.api.nvim_win_get_position(winid)
      table.insert(windows, {
        winid = winid,
        bufnr = bufnr,
        bufname = vim.api.nvim_buf_get_name(bufnr),
        filetype = vim.bo[bufnr].filetype,
        modified = vim.bo[bufnr].modified,
        width = vim.api.nvim_win_get_width(winid),
        height = vim.api.nvim_win_get_height(winid),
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
      tabnr = vim.api.nvim_tabpage_get_number(tabid),
      is_current = (tabid == vim.api.nvim_get_current_tabpage()),
      windows = windows,
    })
  end

  local buffers = {}
  for _, bufnr in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_loaded(bufnr) and vim.bo[bufnr].buflisted then
      table.insert(buffers, {
        bufnr = bufnr,
        bufname = vim.api.nvim_buf_get_name(bufnr),
        filetype = vim.bo[bufnr].filetype,
        modified = vim.bo[bufnr].modified,
        line_count = vim.api.nvim_buf_line_count(bufnr),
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
        bufname = vim.api.nvim_buf_get_name(j.bufnr),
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

-- Jump to the `path[:line]` under the cursor, reusing an existing
-- non-terminal, non-scratch window in the current tab instead of
-- creating a new split. Used by the `<CR>` / `gF` keymaps installed
-- on vergil scratch buffers so the outline buffer stays put while the
-- user navigates from it.
function _G.vergil.jump_link()
  -- <cWORD> is whitespace-bounded, so `path/to/foo.py:42` stays one token.
  -- <cfile> would honor 'isfname' and strip the `:line` suffix.
  local token = vim.fn.expand('<cWORD>')
  if token == nil or token == '' then return end
  local file, lnum = token:match('^(.+):(%d+)$')
  if not file then file, lnum = token, nil end
  local abspath = vim.fn.fnamemodify(file, ':p')

  local cur_win = vim.api.nvim_get_current_win()
  local target = nil
  for _, win in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    if win ~= cur_win then
      local buf = vim.api.nvim_win_get_buf(win)
      if vim.bo[buf].buftype ~= 'terminal' then
        target = win
        break
      end
    end
  end
  if not target then
    -- No suitable existing window (e.g. scratch is the only non-terminal
    -- window). Fall back to a vsplit so we don't get stuck.
    vim.cmd('vertical wincmd F')
    return
  end

  vim.api.nvim_win_call(target, function()
    vim.cmd('hide edit ' .. vim.fn.fnameescape(abspath))
    if lnum then
      pcall(vim.api.nvim_win_set_cursor, 0, { tonumber(lnum), 0 })
      vim.cmd('normal! zz')
    end
  end)
  -- Transfer focus so the user is reading the file they just jumped to;
  -- they can come back to the outline with `:b#` or `<C-w>p`.
  vim.api.nvim_set_current_win(target)
end

-- Stage a guided tour in one call: per-stop line highlights, commentary
-- pinned as virt_lines, a quickfix list, and a change-debounced announcer.
-- Buffers load hidden (bufadd+bufload) — no window shows them, the cursor
-- never moves, focus stays where it was. Re-running replaces any previous
-- tour completely. `stops` entries: {file=abspath, line, end, text};
-- `opts`: {title, group}. Inputs are pre-validated Python-side.
function _G.vergil.tour(stops, opts)
  local ns = vim.api.nvim_create_namespace('vergil')
  -- default=true: an existing user/colorscheme definition wins (users can
  -- restyle either group with :hi or their colorscheme).
  vim.api.nvim_set_hl(0, 'VergilTourComment', { link = 'Comment', default = true })
  -- DiffAdd is a background-only tint in most schemes — visible where
  -- CursorLine-style groups wash out (e.g. Solarized light), yet it still
  -- leaves syntax token colors intact under the band.
  vim.api.nvim_set_hl(0, 'VergilTourStop', { link = 'DiffAdd', default = true })
  -- Typed stops color-code by change kind, borrowing the diff palette the
  -- scheme already tuned: green = new functionality, accent = refactored,
  -- red = bug. DiffText (not DiffChange) for refactors: it is the stronger
  -- accent and DiffChange washes out in several schemes.
  vim.api.nvim_set_hl(0, 'VergilTourNew', { link = 'DiffAdd', default = true })
  vim.api.nvim_set_hl(0, 'VergilTourRefactor', { link = 'DiffText', default = true })
  vim.api.nvim_set_hl(0, 'VergilTourBug', { link = 'DiffDelete', default = true })
  -- Replace semantics: previous tour's augroup/state, then its marks.
  _G.vergil.tour_clear()
  -- No is-loaded guard: extmarks survive :bunload, and clearing the
  -- namespace on an unloaded buffer works — skipping them would double
  -- marks when a toured buffer was unloaded before a re-run.
  for _, buf in ipairs(vim.api.nvim_list_bufs()) do
    vim.api.nvim_buf_clear_namespace(buf, ns, 0, -1)
  end

  local total = #stops
  local items = {}
  local ranges = {}
  for i, stop in ipairs(stops) do
    local buf = vim.fn.bufadd(stop.file)
    -- Extmarks on an unloaded buffer fail ("out of range") — load first.
    vim.fn.bufload(buf)
    local nlines = vim.api.nvim_buf_line_count(buf)
    local line = math.min(stop.line, nlines)
    local endl = math.min(stop['end'], nlines)
    local grp = stop.group or opts.group
    for ln = line, endl do
      vim.api.nvim_buf_set_extmark(buf, ns, ln - 1, 0, { line_hl_group = grp })
    end
    local text_lines = {}
    if stop.text and stop.text ~= '' then
      text_lines = vim.split(stop.text, '\n', { plain = true })
    end
    -- The gutter cell carries the stop's band color, visually tying each
    -- comment to the kind of change it annotates.
    local virt = {
      { { '┃ ', grp },
        { string.format('[%d/%d] %s', i, total, text_lines[1] or ''), 'VergilTourComment' } },
    }
    for j = 2, #text_lines do
      table.insert(virt, { { '┃ ', grp }, { text_lines[j], 'VergilTourComment' } })
    end
    -- Commentary sits *above* the range like a review note: the user reads
    -- the comment first, then the code it points at.
    vim.api.nvim_buf_set_extmark(
      buf, ns, line - 1, 0, { virt_lines = virt, virt_lines_above = true })
    local first = text_lines[1] or (stop.file .. ':' .. line)
    table.insert(items, { filename = stop.file, lnum = line, col = 1, text = first })
    table.insert(ranges, { buf = buf, line = line, endl = endl, first = first })
  end

  -- context tags the list as vergil-owned so `vergil clear` can recognize
  -- it regardless of --title (titles are user-chosen and can't be trusted
  -- as an ownership marker).
  vim.fn.setqflist({}, 'r', { items = items, title = opts.title, context = { vergil = true } })
  vim.cmd('botright copen')
  vim.cmd('wincmd p')

  _G.vergil._tour = { stops = ranges, last_announced = nil }
  local grp = vim.api.nvim_create_augroup('VergilTour', { clear = true })
  vim.api.nvim_create_autocmd({ 'CursorMoved', 'BufEnter' }, {
    group = grp,
    callback = function()
      local t = _G.vergil._tour
      if not t then return end
      local buf = vim.api.nvim_get_current_buf()
      local row = vim.api.nvim_win_get_cursor(0)[1]
      for idx, s in ipairs(t.stops) do
        if s.buf == buf and row >= s.line and row <= s.endl then
          -- :cnext fires BufEnter *and* CursorMoved back to back; announcing
          -- only on stop change dedupes that and keeps scrolling within one
          -- stop silent.
          if t.last_announced ~= idx then
            t.last_announced = idx
            vim.api.nvim_echo(
              { { string.format('tour [%d/%d]: %s', idx, #t.stops, s.first) } }, true, {})
          end
          return
        end
      end
    end,
  })
  return total
end

-- Tear down tour bookkeeping (augroup + state). Mark removal is the
-- namespace clear the callers already perform.
function _G.vergil.tour_clear()
  -- E367 if the group was never created — tolerated.
  pcall(vim.api.nvim_del_augroup_by_name, 'VergilTour')
  _G.vergil._tour = nil
end

-- Fetch a slice of a buffer (1-indexed, inclusive). bufnr=0 means current.
-- Returns text as a single string with newlines.
function _G.vergil.get_buffer(bufnr, start_line, end_line)
  if bufnr == 0 or bufnr == nil then
    bufnr = vim.api.nvim_get_current_buf()
  end
  local total = vim.api.nvim_buf_line_count(bufnr)
  start_line = math.max(1, start_line or 1)
  end_line   = math.min(total, end_line or total)
  local lines = vim.api.nvim_buf_get_lines(bufnr, start_line - 1, end_line, false)
  return table.concat(lines, "\n")
end
