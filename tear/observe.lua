-- Read-only snapshot of the sandbox nvim for the tear model test.
-- Loaded with `nvim --server SOCK --remote-expr`, never through vergil, so
-- the oracle does not depend on the tool under test. The chunk's argument
-- is the trial's file directory; paths under it are reported relative, so a snapshot is
-- the same on every run.
local api = vim.api
local root = ...

local function rel(name)
  if name:sub(1, #root + 1) == root .. '/' then return name:sub(#root + 2) end
  return name
end

local ns = api.nvim_get_namespaces().vergil

local wins = {}
for _, tab in ipairs(api.nvim_list_tabpages()) do
  for _, w in ipairs(api.nvim_tabpage_list_wins(tab)) do
    local buf = api.nvim_win_get_buf(w)
    local ok, tag = pcall(api.nvim_win_get_var, w, 'vergil_float')
    table.insert(wins, {
      win = w,
      tab = api.nvim_tabpage_get_number(tab),
      buf = buf,
      name = rel(api.nvim_buf_get_name(buf)),
      buftype = vim.bo[buf].buftype,
      float = api.nvim_win_get_config(w).relative ~= '',
      vfloat = ok and tag == true,
      current = w == api.nvim_get_current_win(),
      line = api.nvim_win_get_cursor(w)[1],
    })
  end
end

-- Per buffer: the lines that carry a vergil line band, and the number of
-- vergil commentary blocks (virt_lines).
local marks = {}
if ns then
  for _, buf in ipairs(api.nvim_list_bufs()) do
    local lines, notes = {}, 0
    for _, m in ipairs(api.nvim_buf_get_extmarks(buf, ns, 0, -1, { details = true })) do
      if m[4].virt_lines then
        notes = notes + 1
      else
        table.insert(lines, m[2] + 1)
      end
    end
    if #lines > 0 or notes > 0 then
      table.insert(marks, { name = rel(api.nvim_buf_get_name(buf)), lines = lines, notes = notes })
    end
  end
end

-- Errors the user saw: lines of the message history that look like an
-- error. Not v:errmsg: a `silent!` command sets it without showing
-- anything (stock ftplugins do that on every re-edit).
local errors = {}
for _, l in ipairs(vim.split(api.nvim_exec2('messages', { output = true }).output, '\n')) do
  if l:match('^E%d+:') or l:match('^Error') or l:match('stack traceback') then
    table.insert(errors, l)
  end
end

local qf = vim.fn.getqflist({ size = 1, title = 1, context = 1, winid = 1 })

return vim.json.encode({
  wins = wins,
  marks = marks,
  qf = {
    size = qf.size,
    title = qf.title,
    vergil = type(qf.context) == 'table' and qf.context.vergil == true,
    open = qf.winid ~= 0,
  },
  errors = errors,
  curtab = api.nvim_tabpage_get_number(0),
  splitkeep = vim.o.splitkeep,
  bufs = #vim.fn.getbufinfo({ buflisted = 1 }),
  mode = api.nvim_get_mode().mode,
  blocking = api.nvim_get_mode().blocking,
})
