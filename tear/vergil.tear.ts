/**
 * Model test for vergil against a real Neovim.
 *
 * Each trial starts a fresh `nvim --clean --headless` inside tear's
 * deterministic sandbox (`tear det exec`: virtual clock, fixed seed, no
 * network), then runs a seeded sequence of real `vergil` commands against
 * it. After every step the test reads nvim's state through `observe.lua`
 * and checks the rules vergil's README promises.
 *
 * Environment:
 *   VERGIL_TEAR_NVIM    nvim binary (default: `nvim`). An AppImage does not
 *                       run in the sandbox: point this at an extracted or
 *                       distro binary.
 *   VERGIL_TEAR_PYTHON  python with vergil's dependencies (default:
 *                       ../.venv/bin/python, made by `uv sync`).
 */

import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { resolveTearBinaryPath } from "@anomaly/tear";
import { assert, choice, expect, host, test, type Choice } from "@anomaly/tear/mbt";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(HERE, "../src");
const OBSERVE = join(HERE, "observe.lua");
const NVIM = process.env.VERGIL_TEAR_NVIM ?? "nvim";
const PYTHON = process.env.VERGIL_TEAR_PYTHON ?? resolve(HERE, "../.venv/bin/python");
const TEAR = process.env.TEAR_BIN ?? resolveTearBinaryPath();

/** Limit for one call into nvim. Well under tear's 10 s host timeout, so a hang is reported with its cause. */
const CALL_MS = 3000;
/** VERGIL_TEAR_NO_DET=1 runs nvim outside tear's sandbox, to tell a sandbox fault from a vergil fault. */
const DET = process.env.VERGIL_TEAR_NO_DET !== "1";

/**
 * VERGIL_TEAR_TERMCTRL: path of `termctrl` (anomalyco/terminal-control). When
 * set, nvim runs with its real terminal UI in a pty, and the model also reads
 * the screen. Only then does nvim show a hit-enter prompt.
 */
const TERMCTRL = process.env.VERGIL_TEAR_TERMCTRL;
const TUI = TERMCTRL !== undefined && TERMCTRL !== "";
/**
 * VERGIL_TEAR_CONFIG=1 loads the user's own nvim config instead of `--clean`.
 * A failure there may come from a plugin and not from vergil. ShaDa is off
 * (`-i NONE`), so the trial's files do not enter the user's history.
 */
const CONFIG = process.env.VERGIL_TEAR_CONFIG === "1";
const PROMPT = /Press ENTER|-- More --/;

/** The planted bug: `vergil clear` only clears the current buffer's marks. */
export const BUG = "clear-current-only";

/** The files of a trial and their line counts. */
const FILES = { "a.py": 40, "b.md": 30 } as const;
type File = keyof typeof FILES;
const FILE_NAMES = Object.keys(FILES) as File[];

export type Act =
  | { op: "open"; file: File; line: number }
  | { op: "goto"; file: File; line: number }
  // `--win`: the window at index `idx` of the snapshot, whatever it shows.
  | { op: "openWin"; file: File; line: number; idx: number; win?: number }
  | { op: "highlight"; file: File; start: number; end: number; msg?: boolean }
  | { op: "point"; file: File; line: number; transient: boolean }
  | { op: "tour"; tour: number }
  | { op: "message"; text: number; level: "info" | "warn" | "error" }
  | { op: "split"; file: File; line: number; horizontal: boolean }
  | { op: "scratch"; vertical: boolean }
  | { op: "clear" }
  | { op: "clearFile"; file: File }
  // What the user does between vergil calls.
  | { op: "user"; cmd: UserCmd }
  // The user moves to a window (a click, or <C-w> keys).
  | { op: "focus"; win: number }
  // The user runs a command whose output ends at a hit-enter prompt (screen mode only).
  | { op: "prompt" }
  // A key the user presses (typed input, unlike an Ex command over RPC).
  | { op: "key"; keys: string };

/** Ex commands a user (or the agent's own terminal) may run at any time. */
const USER_CMDS = [
  "wincmd w",
  "close",
  "split | terminal cat",
  "copen",
  "help",
  "normal! j",
  "silent! cnext",
  // The user's own quickfix list: vergil must never drop it.
  'cgetexpr "a.py:2:mine"',
  "tabnew",
  "tabnext",
] as const;
type UserCmd = (typeof USER_CMDS)[number];

/** Tours to stage. A stop: file, first line, last line, type, text. */
type Stop = { file: File; line: number; end?: number; type?: "new" | "refactor" | "bug"; text?: string };
const TOURS: Stop[][] = [
  [
    { file: "a.py", line: 3, end: 5, type: "new", text: "first stop" },
    { file: "b.md", line: 10, type: "refactor", text: "second stop\nwith a second line" },
    { file: "a.py", line: 38, end: 99, type: "bug", text: "past the end of the file" },
  ],
  [{ file: "b.md", line: 1, end: 2 }],
  [
    { file: "a.py", line: 99, text: "a line that does not exist" },
    { file: "a.py", line: 3, end: 5, text: "the same range as another tour" },
  ],
  // Commentary wider than the screen: walking the tour must raise no prompt.
  [
    { file: "b.md", line: 4, type: "new", text: "a long first line of commentary ".repeat(6) },
    { file: "a.py", line: 20, text: "ｗｉｄｅ ｃｈａｒａｃｔｅｒｓ ".repeat(8) + "\nsecond line" },
  ],
];

const MESSAGES = ["short", "x".repeat(200), "two\nlines", "wide ｗｉｄｅ ".repeat(12)];

interface Win {
  win: number;
  tab: number;
  buf: number;
  name: string;
  buftype: string;
  float: boolean;
  vfloat: boolean;
  current: boolean;
  line: number;
}
interface Marks {
  name: string;
  lines: number[];
  notes: number;
}
export interface Snap {
  wins: Win[];
  marks: Marks[];
  qf: { size: number; title: string; vergil: boolean; open: boolean };
  /** Error lines in nvim's message history. */
  errors: string[];
  mode: string;
  blocking: boolean;
  /** Number of the current tab. */
  curtab: number;
  /** Count of listed buffers. */
  bufs: number;
  /** The 'splitkeep' option. */
  splitkeep: string;
  /** The screen, when nvim waits at a hit-enter prompt; else "". Screen mode only. */
  prompt: string;
  /** Screen lines that show an nvim error (E123: ...). Screen mode only. */
  screenErrors: string[];
}
export interface Reply {
  code: number;
  stderr: string;
  snap: Snap;
}

/** One running sandbox nvim and the files it shows. */
class Sandbox {
  readonly dir: string;
  readonly files: string;
  readonly sock: string;
  readonly pythonPath: string;
  private proc: ChildProcess | undefined;
  private readonly session: string;
  /** The last snapshot read; reported again while a prompt blocks nvim. */
  private last: Snap = {
    wins: [], marks: [], qf: { size: 0, title: "", vergil: false, open: false }, errors: [],
    mode: "n", blocking: false, curtab: 1, bufs: 1, splitkeep: "cursor", prompt: "", screenErrors: [],
  };

  constructor(bug: string | undefined) {
    // A short path: unix socket paths are capped near 107 bytes on Linux.
    this.dir = mkdtempSync(join(tmpdir(), "vt-"));
    this.files = join(this.dir, "f");
    this.sock = join(this.dir, "nvim.sock");
    this.session = this.dir.split("/").pop()!;
    mkdirSync(this.files);
    for (const [name, lines] of Object.entries(FILES)) {
      let text = "";
      for (let i = 1; i <= lines; i++) text += `${name} line ${i}\n`;
      writeFileSync(join(this.files, name), text);
    }
    this.pythonPath = bug === undefined ? SRC : this.mutant(bug);
  }

  /** A copy of vergil's source with one planted bug; the real source is never touched. */
  private mutant(bug: string): string {
    if (bug !== BUG) throw new Error(`unknown bug: ${bug}`);
    const out = join(this.dir, "mutant");
    cpSync(SRC, out, { recursive: true });
    const lua = join(out, "vergil/lua/vergil.lua");
    const before = readFileSync(lua, "utf8");
    const marker = "function M.clear(file)";
    const at = before.indexOf(marker);
    const loop = "for _, buf in ipairs(api.nvim_list_bufs()) do";
    const loopAt = before.indexOf(loop, at);
    if (at < 0 || loopAt < 0) throw new Error("the planted bug no longer applies to vergil.lua");
    const after =
      before.slice(0, loopAt) +
      "for _, buf in ipairs({ api.nvim_get_current_buf() }) do" +
      before.slice(loopAt + loop.length);
    writeFileSync(lua, after);
    return out;
  }

  async start(): Promise<void> {
    const env = { ...process.env };
    delete env.NVIM;
    delete env.NVIM_LISTEN_ADDRESS;
    // No python3 provider: the stock python ftplugin probes for it with a
    // child process (vim.system():wait()). Inside tear's sandbox that wait
    // sometimes spins forever in the shim's virtual timers (about 1 trial in
    // 250), and nvim stops answering. The probe is no part of vergil.
    const nvim = [NVIM, "--clean", "--headless", "-n", "--cmd", "let g:loaded_python3_provider = 0", "--listen", this.sock];
    if (TUI) nvim.splice(nvim.indexOf("--headless"), 1);
    if (CONFIG) nvim.splice(nvim.indexOf("--clean"), 1, "-i", "NONE");
    const [cmd, ...args] = DET ? [TEAR, "det", "exec", "--", ...nvim] : nvim;
    if (TUI) {
      const r = spawnSync(TERMCTRL!, ["start", this.session, "--cols", "80", "--rows", "24", "--cwd", this.files, "--", cmd!, ...args], {
        env: { ...env, TERM: "xterm-256color" },
        encoding: "utf8",
        timeout: CALL_MS,
      });
      if (r.status !== 0) throw new Error(`termctrl start failed: ${r.stderr}`);
    } else {
      this.proc = spawn(cmd!, args, { stdio: "ignore", env, cwd: this.files });
    }
    for (let i = 0; i < 400; i++) {
      if (existsSync(this.sock)) return;
      await new Promise((r) => setTimeout(r, 10));
    }
    throw new Error("the sandbox nvim socket never appeared");
  }

  /** Run one real vergil command against the sandbox. */
  vergil(args: string[], input = ""): { code: number; stdout: string; stderr: string } {
    const env: Record<string, string | undefined> = { ...process.env, PYTHONPATH: this.pythonPath };
    delete env.NVIM;
    delete env.NVIM_LISTEN_ADDRESS;
    const r = spawnSync(
      PYTHON,
      ["-c", "import sys; from vergil.cli import main; sys.exit(main())", "--socket", this.sock, "--json", ...args],
      { env, cwd: this.files, encoding: "utf8", timeout: CALL_MS, input },
    );
    if (r.error) return { code: -1, stdout: "", stderr: `vergil did not finish in ${CALL_MS} ms (${r.error.message}); nvim: ${this.probe()}` };
    return { code: r.status ?? -1, stdout: r.stdout ?? "", stderr: (r.stderr ?? "").trim() };
  }

  /** The visible screen (screen mode only). */
  screen(): string {
    const r = spawnSync(TERMCTRL!, ["show", this.session, "--settle-ms", "40", "--deadline-ms", "1000"], { encoding: "utf8", timeout: CALL_MS });
    return r.stdout ?? "";
  }

  /** What nvim is doing, for a failure report. Never throws. */
  probe(): string {
    if (TUI) return `screen:\n${this.screen().trimEnd()}`;
    const r = spawnSync(NVIM, ["--clean", "--headless", "--server", this.sock, "--remote-expr", "string(nvim_get_mode())"], {
      encoding: "utf8",
      timeout: 1500,
    });
    if (!r.error) return ((r.stdout ?? "") + (r.stderr ?? "")).trim();
    // nvim does not answer. Report what its threads are doing (Linux only, best
    // effort). Set TEAR_CALL_TIMEOUT_MS=90000 so tear waits for this report.
    const pid = this.proc?.pid;
    const sh = spawnSync("bash", ["-c", `for t in /proc/${pid}/task/*; do echo "$(basename $t) $(cat $t/comm) $(awk '/^State/{print $2}' $t/status) sys=$(cut -d' ' -f1-3 $t/syscall)"; done; ps -o pcpu,time,cmd -p ${pid} | tail -1 | cut -c1-80; ls -la /proc/${pid}/fd | awk '{print $9,$10,$11}' | tr '\n' ';'; gdb -p ${pid} -batch -ex 'thread apply all bt 14' 2>&1 | grep -E '^#|^Thread' | cut -c1-160`], { encoding: "utf8", timeout: 20000 });
    return `no answer (${r.error.message})\n${sh.stdout}${sh.stderr}`;
  }

  observe(): Snap {
    let screen = "";
    if (TUI) {
      // At a prompt nvim answers nothing: report the prompt with the last state.
      screen = this.screen();
      if (PROMPT.test(screen)) return { ...this.last, prompt: screen.trimEnd() };
    }
    const r = spawnSync(
      NVIM,
      ["--clean", "--headless", "--server", this.sock, "--remote-expr", `luaeval("loadfile('${OBSERVE}')(_A)", '${this.files}')`],
      { encoding: "utf8", timeout: CALL_MS },
    );
    if (r.error) {
      // The prompt may have been drawn after the first look at the screen.
      if (TUI && PROMPT.test((screen = this.screen()))) return { ...this.last, prompt: screen.trimEnd() };
      throw new Error(`observe did not finish in ${CALL_MS} ms (${r.error.message}); nvim: ${this.probe()}`);
    }
    const out = (r.stdout ?? "") + (r.stderr ?? "");
    const json = out.slice(out.indexOf("{"));
    try {
      const snap = JSON.parse(json) as Snap;
      snap.prompt = "";
      snap.screenErrors = screen.split("\n").filter((l) => /^E\d+: /.test(l.trim()));
      this.last = snap;
      return snap;
    } catch {
      throw new Error(`observe failed (exit ${r.status}): ${out.slice(0, 400)}`);
    }
  }

  /** Run an Ex command as the user would, outside vergil. */
  user(cmd: string): { code: number; stderr: string } {
    const r = spawnSync(
      NVIM,
      ["--clean", "--headless", "--server", this.sock, "--remote-expr", `execute('${cmd}')`],
      { encoding: "utf8", timeout: CALL_MS },
    );
    if (r.error) return { code: -1, stderr: `:${cmd} did not finish in ${CALL_MS} ms; nvim: ${this.probe()}` };
    return { code: r.status ?? -1, stderr: (r.stderr ?? "").trim() };
  }

  /** Type keys as the user would. */
  keys(keys: string): { code: number; stderr: string } {
    const r = spawnSync(NVIM, ["--clean", "--headless", "--server", this.sock, "--remote-send", keys], {
      encoding: "utf8",
      timeout: CALL_MS,
    });
    if (r.error) return { code: -1, stderr: `keys ${keys} did not finish in ${CALL_MS} ms; nvim: ${this.probe()}` };
    return { code: r.status ?? -1, stderr: (r.stderr ?? "").trim() };
  }

  path(file: File): string {
    return join(this.files, file);
  }

  async stop(): Promise<void> {
    if (TUI) spawnSync(TERMCTRL!, ["stop", this.session], { encoding: "utf8", timeout: CALL_MS });
    const proc = this.proc;
    if (proc && proc.exitCode === null) {
      const gone = new Promise((r) => proc.once("exit", r));
      proc.kill("SIGTERM");
      await gone;
    }
    rmSync(this.dir, { recursive: true, force: true });
  }
}

function argv(app: Sandbox, a: Act): string[] {
  switch (a.op) {
    case "open":
      return ["open", app.path(a.file), "-l", String(a.line)];
    case "goto":
      return ["goto", `${app.path(a.file)}:${a.line}`];
    case "openWin":
      return ["open", app.path(a.file), "-l", String(a.line), "--win", String(a.win)];
    case "highlight":
      return ["highlight", app.path(a.file), String(a.start), String(a.end), ...(a.msg ? ["-m", "a note"] : [])];
    case "point":
      return ["point", `${app.path(a.file)}:${a.line}`, "-m", "look here\nsecond line", ...(a.transient ? ["--transient"] : [])];
    case "tour":
      return ["tour", "--title", `tour ${a.tour}`];
    case "message":
      return ["message", MESSAGES[a.text]!, "-l", a.level];
    case "split":
      return ["split", app.path(a.file), "-l", String(a.line), ...(a.horizontal ? ["--horizontal"] : [])];
    case "scratch":
      return ["scratch", "see a.py:3\nand b.md:7", "-t", "outline", ...(a.vertical ? [] : ["--horizontal"])];
    case "user":
    case "focus":
    case "prompt":
    case "key":
      throw new Error("a user action is not a vergil command");
    case "clear":
      return ["clear"];
    case "clearFile":
      return ["clear", "--file", app.path(a.file)];
  }
}

export const nvimHost = host<Sandbox, Act, Reply, Snap>({
  async open(ctx) {
    const app = new Sandbox(ctx.bug);
    await app.start();
    return app;
  },
  act(app, a) {
    const stdin =
      a.op === "tour" ? TOURS[a.tour]!.map((x) => JSON.stringify({ ...x, file: app.path(x.file) })).join("\n") : "";
    const r = a.op === "user" ? app.user(a.cmd) : a.op === "focus" ? app.user(`call win_gotoid(${a.win})`) : a.op === "key" ? app.keys(a.keys) : a.op === "prompt" ? app.keys(':echo "a\\nb\\nc"<CR>') : app.vergil(argv(app, a), stdin);
    return { code: r.code, stderr: r.stderr, snap: app.observe() };
  },
  observe: (app) => app.observe(),
  close: (app) => app.stop(),
});

/** Lines past the end of the file are on purpose: agents pass stale line numbers. */
const LINES = [1, 2, 17, 30, 40, 99];

function choices(snap: Snap, prompted: boolean): Choice<Act>[] {
  if (prompted) {
    // nvim waits at a prompt: the user presses Enter, or vergil is called and must fail fast.
    return [
      choice<Act>({ op: "key", keys: "<CR>" }, 3),
      choice<Act>({ op: "clear" }),
      choice<Act>({ op: "open", file: "a.py", line: 2 }),
      choice<Act>({ op: "tour", tour: 0 }),
      choice<Act>({ op: "message", text: 0, level: "info" }),
    ];
  }
  const out: Choice<Act>[] = [choice<Act>({ op: "clear" }, 2)];
  if (TUI) out.push(choice<Act>({ op: "prompt" }, 3));
  const plain = snap.wins.filter((x) => !x.float).length;
  const room = plain < 5;
  for (const cmd of USER_CMDS) {
    // nvim refuses to close the last window that is not a float.
    if (cmd === "close" && plain < 2) continue;
    if (cmd !== "wincmd w" && cmd !== "close" && !room) continue;
    out.push(choice<Act>({ op: "user", cmd }, 3));
  }
  out.push(choice<Act>({ op: "key", keys: "j" }, 3), choice<Act>({ op: "key", keys: "<Esc>" }, 2));
  // In a scratch outline, <CR> follows the link under the cursor: on a
  // link to a.py:3, on a link to b.md:7, and on a word that is no link.
  if (snap.wins.some((x) => x.current && x.buftype === "nofile" && !x.float)) {
    for (const keys of ["ggw<CR>", "ggjw<CR>", "gg<CR>"]) out.push(choice<Act>({ op: "key", keys }, 8));
  }
  for (const x of snap.wins) {
    // Outlines get more visits: their links are only reachable from there.
    if (!x.float && !x.current) out.push(choice<Act>({ op: "focus", win: x.win }, x.buftype === "nofile" ? 8 : 1));
  }
  // The user walks the quickfix list by typing the command, so nvim prints
  // its "(N of M): text" message.
  for (let n = 1; n <= Math.min(snap.qf.size, 3); n++) out.push(choice<Act>({ op: "key", keys: `:cc ${n}<CR>` }, 4));
  snap.wins.forEach((x, idx) => {
    out.push(choice<Act>({ op: "openWin", file: FILE_NAMES[idx % 2]!, line: 9, idx, win: x.win }, 2));
  });
  if (room) {
    out.push(choice<Act>({ op: "scratch", vertical: true }, 2), choice<Act>({ op: "scratch", vertical: false }, 2));
  }
  TOURS.forEach((_, tour) => out.push(choice<Act>({ op: "tour", tour }, 3)));
  MESSAGES.forEach((_, text) => out.push(choice<Act>({ op: "message", text, level: (["info", "warn", "error"] as const)[text % 3]! })));
  for (const file of FILE_NAMES) {
    out.push(choice<Act>({ op: "point", file, line: 4, transient: false }, 2));
    out.push(choice<Act>({ op: "point", file, line: 99, transient: true }, 2));
    if (room) {
      out.push(choice<Act>({ op: "split", file, line: 7, horizontal: false }, 2));
      out.push(choice<Act>({ op: "split", file, line: 99, horizontal: true }, 2));
    }
    for (const line of LINES) out.push(choice<Act>({ op: "open", file, line }));
    out.push(choice<Act>({ op: "goto", file, line: 12 }, 2));
    out.push(choice<Act>({ op: "highlight", file, start: 6, end: 8, msg: true }, 2));
    for (const [start, end] of [[1, 1], [2, 5], [17, 30], [30, 17], [38, 99], [99, 120]]) {
      out.push(choice<Act>({ op: "highlight", file, start: start!, end: end! }));
    }
    out.push(choice<Act>({ op: "clearFile", file }, 3));
  }
  return out;
}

const bands = (snap: Snap, file: string): number[] =>
  [...(snap.marks.find((m) => m.name === file)?.lines ?? [])].sort((x, y) => x - y);

/** A window vergil may show a file in. */
const viewer = (w: Win): boolean => w.buftype === "" && !w.float;

/** Where each link of the scratch outline leads. */
const LINKS: Record<string, { file: File; line: number } | null> = {
  "ggw<CR>": { file: "a.py", line: 3 },
  "ggjw<CR>": { file: "b.md", line: 7 },
  "gg<CR>": null,
};

/** Only what nvim can't tell us: its state before the step that is running. */
interface State {
  before: Snap | null;
  /** The open vergil float, if any, closes on the next key press. */
  transient: boolean;
  /** The user put nvim at a hit-enter prompt and has not pressed Enter yet. */
  prompted: boolean;
}

export default test<Act, State, { nvim: typeof nvimHost }>({
  id: "vergil",
  description: "vergil commands against a real nvim: marks, clears and errors",
  maxSteps: 12,
  bug: BUG,
  hosts: { nvim: nvimHost },
  state: () => ({ before: null, transient: false, prompted: false }),
  choices: (w) => choices(w.snapshots.nvim, w.state.prompted),

  act(w, a) {
    w.state.before = w.snapshots.nvim;
    w.hosts.nvim.send(a);
  },

  reply(w, sent, raw) {
    const reply = raw as Reply;
    const a = sent.action;
    const before = w.state.before!;
    const after = reply.snap;
    const floats = (s: Snap) => s.wins.filter((x) => x.vfloat).length;
    if (a.op === "prompt") {
      assert(after.prompt !== "", "user-prompt-appears", "the echo left no hit-enter prompt");
      w.state.prompted = true;
      return;
    }
    if (w.state.prompted) {
      if (a.op === "key") {
        assert(after.prompt === "", "enter-dismisses-prompt", after.prompt);
        w.state.prompted = false;
        // The key went to the prompt; a transient float closes with it or stays.
        w.state.transient = floats(after) > 0 && w.state.transient;
        return;
      }
      // nvim answers no request at a prompt: vergil says so at once and changes nothing.
      expect(reply.code, "busy-exits-1").toEqual(1);
      assert(reply.stderr.includes("hit-enter prompt"), "busy-says-why", reply.stderr);
      return;
    }
    // No vergil command and no modelled user action ends at a prompt.
    assert(after.prompt === "", "no-hit-enter-prompt", `${JSON.stringify(a)} left nvim at a prompt:\n${after.prompt}`);
    expect(after.screenErrors, "no-error-on-screen").toEqual([]);
    if (a.op === "user" || a.op === "focus") {
      assert(reply.code === 0, "user-command-runs", `${JSON.stringify(a)} failed: ${reply.stderr}`);
      return;
    }
    if (a.op === "key") {
      assert(reply.code === 0, "user-key-runs", `keys ${a.keys} failed: ${reply.stderr}`);
      // A key press closes a transient float and nothing else.
      expect(floats(after), "key-closes-only-transient-float").toEqual(w.state.transient ? 0 : floats(before));
      expect(after.marks, "key-keeps-marks").toEqual(before.marks);
      w.state.transient = false;
      if (a.keys in LINKS) {
        const link = LINKS[a.keys];
        const from = before.wins.find((x) => x.current)!;
        const outline = after.wins.find((x) => x.win === from.win);
        expect(outline?.buf, "jump-keeps-outline").toEqual(from.buf);
        if (link) {
          const now = after.wins.find((x) => x.current)!;
          assert(
            now.win !== from.win && now.name === link.file && now.line === link.line && viewer(now),
            "jump-follows-link",
            `after <CR> on ${link.file}:${link.line} the focused window is ${JSON.stringify(now)}`,
          );
        } else {
          // <CR> on a word that is no link does nothing.
          // (Floats are left out: the key press may close a transient one.)
          const layout = (s: Snap) => s.wins.filter((x) => !x.float).map((x) => [x.win, x.buf, x.current]);
          expect(layout(after), "jump-ignores-non-link").toEqual(layout(before));
          expect(after.bufs, "jump-makes-no-buffer").toEqual(before.bufs);
        }
      }
      return;
    }
    if (a.op === "openWin") {
      const target = before.wins[a.idx]!;
      if (!viewer(target)) {
        // Not a file window: refused, and nothing changes.
        expect(reply.code, "win-rejects-non-viewer").toEqual(1);
        assert(reply.stderr.includes("is not a file window"), "win-reject-says-why", reply.stderr);
        expect(after.wins, "win-reject-changes-no-window").toEqual(before.wins);
        return;
      }
    }
    if (a.op === "point") w.state.transient = a.transient;
    if (a.op === "highlight" && a.msg) w.state.transient = false;
    if (a.op === "clear" || a.op === "clearFile") w.state.transient = false;
    assert(reply.code === 0, "exit-zero", `vergil ${a.op} exited ${reply.code}: ${reply.stderr}`);

    // Rules for every vergil command.
    const was = new Map(before.wins.map((x) => [x.win, x]));
    const cur = (s: Snap) => s.wins.find((x) => x.current)?.win;
    // One exception: `clear` closes the tour's quickfix window, so focus must leave it.
    const closesFocused = a.op === "clear" && before.qf.vergil && before.wins.some((x) => x.current && x.buftype === "quickfix");
    if (!closesFocused) expect(cur(after), "focus-stays").toEqual(cur(before));
    for (const now of after.wins) {
      const old = was.get(now.win);
      if (old && !viewer(old)) {
        // A terminal, quickfix, help or scratch window keeps its buffer.
        expect(now.buf, "non-viewer-window-untouched").toEqual(old.buf);
      }
    }
    // Floats are left out: a plugin (treesitter-context, say) may redraw its own at any time.
    const added = after.wins.filter((x) => !x.float && !was.has(x.win));
    // The file is shown in the tab the user looks at.
    const shows = (x: Win, file: File, line: number) =>
      x.name === file && viewer(x) && x.tab === after.curtab && x.line === Math.min(line, FILES[file]);
    const hadViewer = before.wins.some((x) => viewer(x) && x.tab === before.curtab);

    // The marks a tour must leave: per file, the clamped bands and one note per stop.
    const tourMarks = (stops: Stop[]): Marks[] =>
      FILE_NAMES.map((name) => {
        const mine = stops.filter((x) => x.file === name);
        const lines: number[] = [];
        for (const x of mine) {
          const lo = Math.min(x.line, FILES[name]);
          const hi = Math.min(x.end ?? x.line, FILES[name]);
          for (let ln = lo; ln <= hi; ln++) lines.push(ln);
        }
        return { name, lines: lines.sort((p, q) => p - q), notes: mine.length };
      }).filter((m) => m.notes > 0);
    const sorted = (marks: Marks[]): Marks[] =>
      marks.map((m) => ({ ...m, lines: [...m.lines].sort((p, q) => p - q) })).sort((p, q) => p.name.localeCompare(q.name));

    switch (a.op) {
      case "tour": {
        const stops = TOURS[a.tour]!;
        // Staging only: nothing the user looks at moves.
        for (const now of after.wins) {
          const old = was.get(now.win);
          // Two exceptions: the quickfix list is replaced, and a terminal moves
          // its own cursor when :copen resizes it.
          if (!old || old.buftype === "quickfix") continue;
          expect(now.buf, "tour-moves-no-window").toEqual(old.buf);
          // With 'splitkeep' screen or topline, nvim itself moves the cursor when the
          // quickfix window opens: the user asked for still text over a still cursor.
          if (old.buftype !== "terminal" && before.splitkeep === "cursor") expect(now.line, "tour-moves-no-cursor").toEqual(old.line);
        }
        expect(after.qf, "tour-stages-quickfix").toEqual({ size: stops.length, title: `tour ${a.tour}`, vergil: true, open: true });
        expect(sorted(after.marks), "tour-replaces-all-marks").toEqual(tourMarks(stops));
        break;
      }
      case "point": {
        assert(after.wins.some((x) => shows(x, a.file, a.line)), "point-shows-file", `no file window shows ${a.file}:${a.line}`);
        expect(floats(after), "point-shows-one-float").toEqual(1);
        expect(after.marks, "point-keeps-marks").toEqual(before.marks);
        break;
      }
      case "message":
        expect(after.wins, "message-changes-no-window").toEqual(before.wins);
        expect(after.marks, "message-keeps-marks").toEqual(before.marks);
        break;
      case "split": {
        expect(added.length, "split-adds-one-window").toEqual(1);
        assert(shows(added[0]!, a.file, a.line), "split-shows-file", `the new window shows ${JSON.stringify(added[0])}`);
        expect(after.marks, "split-keeps-marks").toEqual(before.marks);
        break;
      }
      case "scratch": {
        expect(added.length, "scratch-adds-one-window").toEqual(1);
        expect(added[0]!.buftype, "scratch-is-nofile").toEqual("nofile");
        expect(after.marks, "scratch-keeps-marks").toEqual(before.marks);
        break;
      }
      case "highlight": {
        // The whole range carries a band, clamped to the file.
        const n = FILES[a.file];
        const lo = Math.min(Math.min(a.start, a.end), n);
        const hi = Math.min(Math.max(a.start, a.end), n);
        const have = new Set(bands(after, a.file));
        assert(after.wins.some((x) => shows(x, a.file, Math.min(a.start, a.end))), "highlight-shows-file", `no file window shows ${a.file}`);
        if (a.msg) expect(floats(after), "highlight-message-shows-one-float").toEqual(1);
        for (let ln = lo; ln <= hi; ln++) {
          assert(have.has(ln), "highlight-covers-range", `${a.file}:${ln} has no band after highlight ${a.start}..${a.end}`);
        }
        break;
      }
      case "clear":
        expect(after.marks, "clear-removes-every-mark").toEqual([]);
        expect(floats(after), "clear-closes-floats").toEqual(0);
        if (before.qf.vergil) {
          // nvim never closes its last window: there the quickfix window stays, empty.
          const plain = before.wins.filter((x) => !x.float);
          const last = plain.length === 1 && plain[0]!.buftype === "quickfix";
          expect(after.qf, "clear-ends-tour").toEqual({ size: 0, title: "", vergil: false, open: last });
        } else {
          expect(after.qf, "clear-keeps-user-quickfix").toEqual(before.qf);
        }
        break;
      case "clearFile": {
        // That file's marks go; every other buffer keeps its own.
        const others = (marks: Marks[]) => marks.filter((m) => m.name !== a.file);
        expect(bands(reply.snap, a.file), "clear-file-removes-its-marks").toEqual([]);
        expect(others(after.marks), "clear-file-keeps-other-marks").toEqual(others(before.marks));
        expect(after.qf, "clear-file-keeps-quickfix").toEqual(before.qf);
        break;
      }
      case "openWin": {
        const now = after.wins.find((x) => x.win === a.win);
        assert(now !== undefined && now.name === a.file && now.line === a.line, "win-shows-file", `window ${a.win} shows ${JSON.stringify(now)}`);
        expect(added.length, "win-adds-no-window").toEqual(0);
        expect(after.marks, "win-keeps-marks").toEqual(before.marks);
        break;
      }
      case "open":
      case "goto":
        expect(after.marks, "open-keeps-marks").toEqual(before.marks);
        // With no file window, the file gets a split of its own.
        expect(added.length, "open-reuses-a-viewer").toEqual(hadViewer ? 0 : 1);
        assert(after.wins.some((x) => shows(x, a.file, a.line)), "open-shows-file", `no file window shows ${a.file}:${a.line}`);
        break;
    }
  },

  check(w) {
    const snap = w.snapshots.nvim;
    expect(snap.errors, "no-nvim-error").toEqual([]);
    assert(!snap.blocking, "never-blocks", "nvim waits at a prompt");
    assert(snap.prompt === "" || w.state.prompted, "no-hit-enter-prompt", `nvim waits at a prompt:\n${snap.prompt}`);
    assert(snap.wins.filter((x) => x.vfloat).length <= 1, "at-most-one-float", "two vergil floats are open");
  },
});
