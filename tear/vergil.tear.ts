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

/** The planted bug: `vergil clear` only clears the current buffer's marks. */
export const BUG = "clear-current-only";

/** The files of a trial and their line counts. */
const FILES = { "a.py": 40, "b.md": 30 } as const;
type File = keyof typeof FILES;
const FILE_NAMES = Object.keys(FILES) as File[];

export type Act =
  | { op: "open"; file: File; line: number }
  | { op: "highlight"; file: File; start: number; end: number }
  | { op: "clear" }
  | { op: "clearFile"; file: File };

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
    this.proc = spawn(
      TEAR,
      ["det", "exec", "--", NVIM, "--clean", "--headless", "-n", "--listen", this.sock],
      { stdio: "ignore", env, cwd: this.files },
    );
    for (let i = 0; i < 400; i++) {
      if (existsSync(this.sock)) return;
      await new Promise((r) => setTimeout(r, 10));
    }
    throw new Error("the sandbox nvim socket never appeared");
  }

  /** Run one real vergil command against the sandbox. */
  vergil(args: string[]): { code: number; stdout: string; stderr: string } {
    const env: Record<string, string | undefined> = { ...process.env, PYTHONPATH: this.pythonPath };
    delete env.NVIM;
    delete env.NVIM_LISTEN_ADDRESS;
    const r = spawnSync(
      PYTHON,
      ["-c", "import sys; from vergil.cli import main; sys.exit(main())", "--socket", this.sock, "--json", ...args],
      { env, cwd: this.files, encoding: "utf8", timeout: 8000 },
    );
    return { code: r.status ?? -1, stdout: r.stdout ?? "", stderr: (r.stderr ?? "").trim() };
  }

  observe(): Snap {
    const r = spawnSync(
      NVIM,
      ["--clean", "--headless", "--server", this.sock, "--remote-expr", `luaeval("loadfile('${OBSERVE}')(_A)", '${this.files}')`],
      { encoding: "utf8", timeout: 8000 },
    );
    const out = (r.stdout ?? "") + (r.stderr ?? "");
    const json = out.slice(out.indexOf("{"));
    try {
      return JSON.parse(json) as Snap;
    } catch {
      throw new Error(`observe failed (exit ${r.status}): ${out.slice(0, 400)}`);
    }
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
    const r = app.vergil(argv(app, a));
    return { code: r.code, stderr: r.stderr, snap: app.observe() };
  },
  observe: (app) => app.observe(),
  close: (app) => app.stop(),
});

/** Lines past the end of the file are on purpose: agents pass stale line numbers. */
const LINES = [1, 2, 17, 30, 40, 99];

function choices(): Choice<Act>[] {
  const out: Choice<Act>[] = [choice<Act>({ op: "clear" }, 2)];
  for (const file of FILE_NAMES) {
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

/** Only what nvim can't tell us: the marks seen before the step that is running. */
interface State {
  before: Marks[];
}

export default test<Act, State, { nvim: typeof nvimHost }>({
  id: "vergil",
  description: "vergil commands against a real nvim: marks, clears and errors",
  maxSteps: 10,
  bug: BUG,
  hosts: { nvim: nvimHost },
  state: () => ({ before: [] }),
  choices,

  act(w, a) {
    w.state.before = w.snapshots.nvim.marks;
    w.hosts.nvim.send(a);
  },

  reply(w, sent, raw) {
    const reply = raw as Reply;
    const a = sent.action;
    assert(reply.code === 0, "exit-zero", `vergil ${a.op} exited ${reply.code}: ${reply.stderr}`);
    switch (a.op) {
      case "highlight": {
        // The whole range carries a band, clamped to the file.
        const n = FILES[a.file];
        const lo = Math.min(Math.min(a.start, a.end), n);
        const hi = Math.min(Math.max(a.start, a.end), n);
        const have = new Set(bands(reply.snap, a.file));
        for (let ln = lo; ln <= hi; ln++) {
          assert(have.has(ln), "highlight-covers-range", `${a.file}:${ln} has no band after highlight ${a.start}..${a.end}`);
        }
        break;
      }
      case "clear":
        expect(reply.snap.marks, "clear-removes-every-mark").toEqual([]);
        break;
      case "clearFile": {
        // That file's marks go; every other buffer keeps its own.
        const others = (marks: Marks[]) => marks.filter((m) => m.name !== a.file);
        expect(bands(reply.snap, a.file), "clear-file-removes-its-marks").toEqual([]);
        expect(others(reply.snap.marks), "clear-file-keeps-other-marks").toEqual(others(w.state.before));
        break;
      }
      case "open":
        expect(reply.snap.marks, "open-keeps-marks").toEqual(w.state.before);
        break;
    }
  },

  check(w) {
    const snap = w.snapshots.nvim;
    expect(snap.errors, "no-nvim-error").toEqual([]);
    assert(!snap.blocking, "never-blocks", "nvim waits at a prompt");
  },
});
