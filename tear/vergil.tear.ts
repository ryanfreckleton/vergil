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

/** The planted bug: `vergil clear` only clears the current buffer's marks. */
export const BUG = "clear-current-only";

/** The files of a trial and their line counts. */
const FILES = { "a.py": 40, "b.md": 30 } as const;
type File = keyof typeof FILES;
const FILE_NAMES = Object.keys(FILES) as File[];

export type Act =
  | { op: "open"; file: File; line: number }
  | { op: "highlight"; file: File; start: number; end: number }
  | { op: "point"; file: File; line: number; transient: boolean }
  | { op: "tour"; tour: number }
  | { op: "message"; text: number; level: "info" | "warn" | "error" }
  | { op: "split"; file: File; line: number; horizontal: boolean }
  | { op: "scratch"; vertical: boolean }
  | { op: "clear" }
  | { op: "clearFile"; file: File }
  // What the user does between vergil calls.
  | { op: "user"; cmd: UserCmd }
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

  constructor(bug: string | undefined) {
    // A short path: unix socket paths are capped near 107 bytes on Linux.
    this.dir = mkdtempSync(join(tmpdir(), "vt-"));
    this.files = join(this.dir, "f");
    this.sock = join(this.dir, "nvim.sock");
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
    const nvim = [NVIM, "--clean", "--headless", "-n", "--listen", this.sock];
    const [cmd, ...args] = DET ? [TEAR, "det", "exec", "--", ...nvim] : nvim;
    this.proc = spawn(cmd!, args, { stdio: "ignore", env, cwd: this.files });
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

  /** What nvim is doing, for a failure report. Never throws. */
  probe(): string {
    const r = spawnSync(NVIM, ["--clean", "--headless", "--server", this.sock, "--remote-expr", "string(nvim_get_mode())"], {
      encoding: "utf8",
      timeout: 1500,
    });
    if (!r.error) return ((r.stdout ?? "") + (r.stderr ?? "")).trim();
    // nvim does not answer. Report what its threads are doing (Linux only, best effort):
    // a stall inside the sandbox was seen three times and never reproduced.
    const pid = this.proc?.pid;
    const sh = spawnSync("bash", ["-c", `for t in /proc/${pid}/task/*; do echo "$(basename $t) $(cat $t/comm) $(awk '/^State/{print $2}' $t/status) sys=$(cut -d' ' -f1-3 $t/syscall)"; done; ps -o pcpu,time,cmd -p ${pid} | tail -1 | cut -c1-80; ls -la /proc/${pid}/fd | awk '{print $9,$10,$11}' | tr '\n' ';'; gdb -p ${pid} -batch -ex 'thread apply all bt 14' 2>&1 | grep -E '^#|^Thread' | cut -c1-160`], { encoding: "utf8", timeout: 20000 });
    return `no answer (${r.error.message})\n${sh.stdout}${sh.stderr}`;
  }

  observe(): Snap {
    const r = spawnSync(
      NVIM,
      ["--clean", "--headless", "--server", this.sock, "--remote-expr", `luaeval("loadfile('${OBSERVE}')(_A)", '${this.files}')`],
      { encoding: "utf8", timeout: CALL_MS },
    );
    if (r.error) throw new Error(`observe did not finish in ${CALL_MS} ms (${r.error.message}); nvim: ${this.probe()}`);
    const out = (r.stdout ?? "") + (r.stderr ?? "");
    const json = out.slice(out.indexOf("{"));
    try {
      return JSON.parse(json) as Snap;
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
    case "highlight":
      return ["highlight", app.path(a.file), String(a.start), String(a.end)];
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
    const r = a.op === "user" ? app.user(a.cmd) : a.op === "key" ? app.keys(a.keys) : app.vergil(argv(app, a), stdin);
    return { code: r.code, stderr: r.stderr, snap: app.observe() };
  },
  observe: (app) => app.observe(),
  close: (app) => app.stop(),
});

/** Lines past the end of the file are on purpose: agents pass stale line numbers. */
const LINES = [1, 2, 17, 30, 40, 99];

function choices(snap: Snap): Choice<Act>[] {
  const out: Choice<Act>[] = [choice<Act>({ op: "clear" }, 2)];
  const plain = snap.wins.filter((x) => !x.float).length;
  const room = plain < 5;
  for (const cmd of USER_CMDS) {
    // nvim refuses to close the last window that is not a float.
    if (cmd === "close" && plain < 2) continue;
    if (cmd !== "wincmd w" && cmd !== "close" && !room) continue;
    out.push(choice<Act>({ op: "user", cmd }, 3));
  }
  out.push(choice<Act>({ op: "key", keys: "j" }, 3), choice<Act>({ op: "key", keys: "<Esc>" }, 2));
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

/** Only what nvim can't tell us: its state before the step that is running. */
interface State {
  before: Snap | null;
  /** The open vergil float, if any, closes on the next key press. */
  transient: boolean;
}

export default test<Act, State, { nvim: typeof nvimHost }>({
  id: "vergil",
  description: "vergil commands against a real nvim: marks, clears and errors",
  maxSteps: 10,
  bug: BUG,
  hosts: { nvim: nvimHost },
  state: () => ({ before: null, transient: false }),
  choices: (w) => choices(w.snapshots.nvim),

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
    if (a.op === "user") {
      assert(reply.code === 0, "user-command-runs", `:${a.cmd} failed: ${reply.stderr}`);
      return;
    }
    if (a.op === "key") {
      assert(reply.code === 0, "user-key-runs", `keys ${a.keys} failed: ${reply.stderr}`);
      // A key press closes a transient float and nothing else.
      expect(floats(after), "key-closes-only-transient-float").toEqual(w.state.transient ? 0 : floats(before));
      expect(after.marks, "key-keeps-marks").toEqual(before.marks);
      w.state.transient = false;
      return;
    }
    if (a.op === "point") w.state.transient = a.transient;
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
    const added = after.wins.filter((x) => !was.has(x.win));
    const shows = (x: Win, file: File, line: number) =>
      x.name === file && viewer(x) && x.line === Math.min(line, FILES[file]);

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
          if (old.buftype !== "terminal") expect(now.line, "tour-moves-no-cursor").toEqual(old.line);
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
        for (let ln = lo; ln <= hi; ln++) {
          assert(have.has(ln), "highlight-covers-range", `${a.file}:${ln} has no band after highlight ${a.start}..${a.end}`);
        }
        break;
      }
      case "clear":
        expect(after.marks, "clear-removes-every-mark").toEqual([]);
        expect(floats(after), "clear-closes-floats").toEqual(0);
        if (before.qf.vergil) {
          expect(after.qf, "clear-ends-tour").toEqual({ size: 0, title: "", vergil: false, open: false });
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
      case "open":
        expect(after.marks, "open-keeps-marks").toEqual(before.marks);
        // With no file window, the file gets a split of its own.
        expect(added.length, "open-reuses-a-viewer").toEqual(before.wins.some(viewer) ? 0 : 1);
        assert(after.wins.some((x) => shows(x, a.file, a.line)), "open-shows-file", `no file window shows ${a.file}:${a.line}`);
        break;
    }
  },

  check(w) {
    const snap = w.snapshots.nvim;
    expect(snap.errors, "no-nvim-error").toEqual([]);
    assert(!snap.blocking, "never-blocks", "nvim waits at a prompt");
    assert(snap.wins.filter((x) => x.vfloat).length <= 1, "at-most-one-float", "two vergil floats are open");
  },
});
