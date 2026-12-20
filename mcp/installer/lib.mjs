// Shared parts of setup and doctor: where things live, the installed copy of the bridge,
// registration in Claude Code and in the Claude app for Mac, the skill.
//
// Claude never runs the bridge from the project folder. Setup copies server/ and the skill into
// ~/Library/Application Support/ShotLibraryBridge/app/ (read-only files, with install.json: version,
// commit, file hashes) and registers that copy. A git pull, a branch switch or an edit in the
// project changes nothing in Claude until setup runs again. Setup refuses to install
// from a temporary Claude worktree (.claude/worktrees/).
//
// Claude Code is changed only through its own `claude mcp add/remove` (its file is only read); the
// Claude app file is edited as JSON with a backup, keeping every other entry. An entry with our name
// that leads to some other program is replaced only with --force. --home <folder> treats
// that folder as the home folder and runs no commands. macOS only. Node built-ins only.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { BRIDGE_VERSION, GUIDE_TOPICS, MCP_NAME, APP_DIR_NAME, configPath, defaultExportDir } from "../server/config.mjs";

export const MCP_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PROJECT_ROOT = path.dirname(MCP_ROOT);
// The bridge in the project folder: doctor asks it for its tools when no copy is installed.
export const PROJECT_ENTRY = path.join(MCP_ROOT, "server", "index.mjs");
export const NAME = MCP_NAME;
const SKILL_NAME = "shot-library-picker";
const SKILL_REL = path.join("skill", SKILL_NAME, "SKILL.md");
export const MIN_NODE = 22;
export const ICONS = { ok: "✓", changed: "→", fail: "✗", warn: "!", info: "·", skip: "·" };
const KEEP_BACKUPS = 3;

// noClaudeCommand (tests, only with a made-up home): act as if the claude command were not on PATH.
export function makeEnv({ home = null, dryRun = false, force = false, noClaudeCommand = false } = {}) {
  const simulate = home != null;
  const h = simulate ? path.resolve(home) : os.homedir();
  const claudeDir = !simulate && process.env.CLAUDE_CONFIG_DIR ? process.env.CLAUDE_CONFIG_DIR : null;
  const appDir = path.join(h, "Library", "Application Support", APP_DIR_NAME);
  const installDir = path.join(appDir, "app");
  return {
    simulate, dryRun, force, home: h,
    noClaudeCommand: simulate && noClaudeCommand,
    appDir,
    configFile: configPath(appDir),
    installDir,
    installEntry: path.join(installDir, "server", "index.mjs"),
    manifestFile: path.join(installDir, "install.json"),
    defaultExportDir: defaultExportDir(h),
    claudeConfigFile: claudeDir ? path.join(claudeDir, ".claude.json") : path.join(h, ".claude.json"),
    skillDir: path.join(claudeDir || path.join(h, ".claude"), "skills", SKILL_NAME),
    desktopDir: path.join(h, "Library", "Application Support", "Claude"),
    desktopConfigFile: path.join(h, "Library", "Application Support", "Claude", "claude_desktop_config.json"),
    supported: process.platform === "darwin" || simulate,
  };
}

export function nodeMajor() {
  return Number(process.versions.node.split(".")[0]);
}

// PATH entry, not realpath: Homebrew's Cellar path changes on every upgrade.
export function findOnPath(name) {
  for (const d of (process.env.PATH || "").split(path.delimiter)) {
    if (!d || !path.isAbsolute(d)) continue;
    const p = path.join(d, name);
    try { const st = fs.statSync(p); if (st.isFile() && st.mode & 0o111) return p; } catch { /* not here */ }
  }
  return null;
}

const realOr = (p) => { try { return fs.realpathSync(p); } catch { return p; } };
const sha256 = (buf) => crypto.createHash("sha256").update(buf).digest("hex");
const stamp = () => new Date().toISOString().replace(/[:.]/g, "-");

// A temporary Claude worktree: the bridge must not be installed from it, it is a temporary copy of
// the project that disappears.
export function isWorktree(root = MCP_ROOT) {
  const marker = `${path.sep}.claude${path.sep}worktrees${path.sep}`;
  return `${root}${path.sep}`.includes(marker) || `${realOr(root)}${path.sep}`.includes(marker);
}

// ---------------------------------------------------------------------------
// Node: the program both clients start the bridge with
// ---------------------------------------------------------------------------

// An absolute node path: the Claude app starts servers without the Terminal's PATH. The one found
// first on PATH is used (as setup.sh does); its real place and version are shown, and a node from
// outside Homebrew and the system (nvm, fnm, volta, a download) gets a warning: such a path can
// disappear after an update, and whoever set PATH chose it. The warning looks at the path that is
// written into Claude (command) as well as at where it leads: a link in some other folder that
// leads into Homebrew is still that other folder's link.
export function nodeInfo(env) {
  const command = stableNode(findOnPath("node") || process.execPath);
  const real = realOr(command);
  let version = null;
  if (real === realOr(process.execPath)) version = process.versions.node;
  else if (!env.simulate) {
    const r = spawnSync(command, ["-p", "process.versions.node"], { encoding: "utf8", timeout: 10000 });
    if (r.status === 0 && /^\d+\.\d+\.\d+$/.test(r.stdout.trim())) version = r.stdout.trim();
  }
  const std = (p) => ["/opt/homebrew/", "/usr/local/", "/usr/bin/"].some((d) => p.startsWith(d));
  return { command, real, version, standard: std(command) && std(real) };
}

// Homebrew's links that outlive an upgrade. A path of one version (/opt/homebrew/Cellar/node/<version>/bin/node, what
// process.execPath gives when node is not on PATH) is gone after brew upgrade node, so the link that leads to the same
// program goes into Claude instead. A link found on PATH stays as found: whoever set PATH chose it (nodeItem warns).
export const STABLE_NODES = ["/opt/homebrew/bin/node", "/usr/local/bin/node"];
export function stableNode(found, links = STABLE_NODES) {
  const real = realOr(found);
  if (links.includes(found) || real !== found) return found;
  return links.find((p) => p !== real && fs.existsSync(p) && realOr(p) === real) || found;
}

export function nodeItem(node) {
  const where = node.real === node.command ? node.command : `${node.command} (really ${node.real})`;
  const major = node.version ? Number(node.version.split(".")[0]) : null;
  if (major !== null && major < MIN_NODE) {
    return { status: "fail", title: `Node ${node.version} at ${where} is too old: the bridge needs ${MIN_NODE} or newer`, fix: "brew install node, then run setup again" };
  }
  if (!node.standard) {
    return { status: "warn", title: `Node ${node.version || "?"} at ${where}: not from Homebrew or macOS`,
      detail: `Claude will start the bridge with ${node.command}. If it comes from a version manager (nvm, fnm, volta) or another folder on PATH, the bridge stops starting once that file is removed or changed.`,
      fix: "brew install node, then run setup again from a new Terminal window" };
  }
  return { status: "ok", title: `Node ${node.version || "?"}: ${where}` };
}

export function serverSpec(env, node = nodeInfo(env)) {
  return { command: node.command, args: [env.installEntry] };
}

// ---------------------------------------------------------------------------
// The installed copy
// ---------------------------------------------------------------------------

// The files Claude runs: server/*.mjs, the skill text (prompt shots_for_script reads it) and the
// notes next to it (the shots_guide tool reads them).
const GUIDE_RELS = GUIDE_TOPICS.map((t) => path.join("skill", SKILL_NAME, `${t}.md`));
export function sourceFiles(root = MCP_ROOT) {
  const names = fs.readdirSync(path.join(root, "server")).filter((f) => f.endsWith(".mjs")).sort();
  return [...names.map((f) => path.join("server", f)), SKILL_REL, ...GUIDE_RELS];
}

export function hashFiles(base, rels) {
  const out = {};
  for (const rel of rels) {
    const p = path.join(base, rel);
    const st = fs.lstatSync(p);
    if (!st.isFile()) throw new Error(`${p} is not a plain file`);
    out[rel] = sha256(fs.readFileSync(p));
  }
  return out;
}

// Commit of the project, read-only (git rev-parse, git status). null when there is no git or repo.
export function gitInfo(root = MCP_ROOT) {
  const git = findOnPath("git");
  if (!git) return null;
  const g = (...args) => spawnSync(git, ["-C", root, ...args], { encoding: "utf8", timeout: 10000 });
  const head = g("rev-parse", "--short=12", "HEAD");
  if (head.status !== 0) return null;
  const date = g("log", "-1", "--format=%cs", "HEAD");
  const dirty = g("status", "--porcelain", "--", "server", "skill");
  return { commit: head.stdout.trim(), date: date.status === 0 ? date.stdout.trim() : null, dirty: dirty.status === 0 && dirty.stdout.trim() !== "" };
}

export function readManifest(env) {
  try {
    const m = JSON.parse(fs.readFileSync(env.manifestFile, "utf8"));
    return m && typeof m === "object" && m.files && typeof m.files === "object" ? m : null;
  } catch { return null; }
}

export const describeBuild = (m) => `${m.version || "?"}${m.commit ? `, commit ${m.commit}${m.date ? ` of ${m.date}` : ""}${m.dirty ? " with uncommitted changes" : ""}` : ", no commit (not a git copy)"}`;

// Files of the installed copy that differ from its install.json (edited after installation).
export function changedInCopy(env, m) {
  const bad = [];
  for (const [rel, h] of Object.entries(m.files)) {
    try { if (sha256(fs.readFileSync(path.join(env.installDir, rel))) !== h) bad.push(rel); } catch { bad.push(rel); }
  }
  return bad;
}

const sameFiles = (a, b) => Object.keys(a).length === Object.keys(b).length && Object.entries(a).every(([k, v]) => b[k] === v);

export function installCopy(env) {
  const name = "copy";
  const rels = sourceFiles();
  const files = hashFiles(MCP_ROOT, rels);
  const git = gitInfo();
  const prev = readManifest(env);
  const intact = prev && changedInCopy(env, prev).length === 0;
  const build = { version: BRIDGE_VERSION, commit: git && git.commit, date: git && git.date, dirty: !!(git && git.dirty) };
  if (prev && intact && sameFiles(prev.files, files)) {
    return { status: "ok", name, title: `Installed bridge is up to date: ${env.installDir} (${describeBuild(prev)})` };
  }
  const detail = [`${describeBuild(build)}, from ${MCP_ROOT}`];
  if (prev) detail.push(intact ? `replaces ${describeBuild(prev)}` : "replaces a copy that was edited after installation");
  if (build.dirty) detail.push("the project has uncommitted changes in mcp/server or mcp/skill: the copy has them too");
  if (env.dryRun) return { status: "changed", name, title: `Would copy the bridge to ${env.installDir}`, detail };
  fs.mkdirSync(env.appDir, { recursive: true, mode: 0o700 });
  const tag = `${process.pid}-${crypto.randomBytes(3).toString("hex")}`;
  const fresh = `${env.installDir}.new-${tag}`;
  for (const rel of rels) {
    const to = path.join(fresh, rel);
    fs.mkdirSync(path.dirname(to), { recursive: true, mode: 0o755 });
    fs.copyFileSync(path.join(MCP_ROOT, rel), to);
    fs.chmodSync(to, 0o444);
  }
  const manifest = { name: NAME, ...build, source: MCP_ROOT, installed_at: new Date().toISOString().replace(/\.\d+Z$/, "Z"), files };
  fs.writeFileSync(path.join(fresh, "install.json"), `${JSON.stringify(manifest, null, 2)}\n`, { mode: 0o444 });
  if (JSON.stringify(hashFiles(fresh, rels)) !== JSON.stringify(files)) throw new Error("the copy does not match the project files");
  let old = null;
  if (fs.existsSync(env.installDir) || isLink(env.installDir)) {
    old = `${env.installDir}.old-${tag}`;
    fs.renameSync(env.installDir, old);
  }
  fs.renameSync(fresh, env.installDir);
  if (old) fs.rmSync(old, { recursive: true, force: true });
  return { status: "changed", name, title: `${prev ? "Installed bridge updated" : "Bridge copied"}: ${env.installDir}`, detail };
}

function isLink(p) { try { return fs.lstatSync(p).isSymbolicLink(); } catch { return false; } }

export function removeCopy(env) {
  const name = "copy";
  if (!fs.existsSync(env.installDir) && !isLink(env.installDir)) return { status: "ok", name, title: "No installed copy of the bridge" };
  if (env.dryRun) return { status: "changed", name, title: `Would delete ${env.installDir}` };
  fs.rmSync(env.installDir, { recursive: true, force: true });
  return { status: "changed", name, title: `Installed copy deleted: ${env.installDir}` };
}

// ---------------------------------------------------------------------------
// Bridge processes that are running now
// ---------------------------------------------------------------------------

// Claude starts the bridge once and keeps that process until the app quits (Claude Code: until the
// session ends). After an update such a process still runs the code it was started with, while new
// chats may get a new one: a mix of old and new tools. Doctor lists the
// processes that run the installed copy and started before it was installed. It only reads the
// output of `ps` and stops nothing.
// A line of `ps -o pid= -o etime= -o command=`: etime is the time since the start, [[dd-]hh:]mm:ss,
// the same in every locale. A bridge process is `<node> <installed index.mjs>` and nothing after it.
// The Claude app starts it through a helper of its own (`…/disclaimer --pgroup -- <node> <entry>`):
// that line is the same bridge once more and is not counted.
export function parsePs(text, entry, now = Date.now()) {
  const out = [];
  for (const line of String(text).split("\n")) {
    const m = /^\s*(\d+)\s+(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)\s+(.*)$/.exec(line);
    if (!m || !m[6].endsWith(` ${entry}`)) continue;
    const program = m[6].slice(0, -entry.length - 1);
    if (!/(^|\/)node[^/ ]*$/.test(program) || program.includes(" -- ")) continue;
    const secs = ((Number(m[2] || 0) * 24 + Number(m[3] || 0)) * 60 + Number(m[4])) * 60 + Number(m[5]);
    out.push({ pid: Number(m[1]), started: now - secs * 1000 });
  }
  return out;
}

// etime counts whole seconds, so a process started within this margin of the installation is not
// called old.
const STALE_MARGIN_MS = 2000;
export const staleProcesses = (list, installedAt) => list.filter((p) => p.started < installedAt - STALE_MARGIN_MS);

function bridgeProcesses(env) {
  // A UTF-8 locale: without one ps writes letters outside ASCII in a path as codes (M-PM^Z), and a
  // home folder with such a name would never match.
  const r = spawnSync("/bin/ps", ["-axww", "-o", "pid=", "-o", "etime=", "-o", "command="],
    { encoding: "utf8", timeout: 10000, maxBuffer: 16 * 1024 * 1024, env: { ...process.env, LC_ALL: "en_US.UTF-8" } });
  if (r.error || r.status !== 0) return { ok: false, error: r.error ? r.error.message : `ps ended with code ${r.status}` };
  return { ok: true, list: parsePs(r.stdout, env.installEntry).filter((p) => p.pid !== process.pid) };
}

const two = (n) => String(n).padStart(2, "0");
const localTime = (ms) => { const d = new Date(ms); return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}`; };

// The doctor item: old processes are a warning with the fix; none old is fine.
export function doctorProcesses(env, man) {
  const at = Date.parse(man && man.installed_at);
  if (!Number.isFinite(at)) return null;
  const ps = bridgeProcesses(env);
  if (!ps.ok) return { level: "info", title: "Running bridge processes: not checked, ps gave no list", detail: ps.error };
  const old = staleProcesses(ps.list, at);
  if (!old.length) {
    return ps.list.length
      ? { level: "ok", title: `Running bridge processes: ${ps.list.length}, all started after this copy was installed` }
      : { level: "info", title: "No bridge process is running now: Claude starts one when it opens" };
  }
  return {
    level: "warn",
    title: `${old.length === 1 ? "1 bridge process" : `${old.length} bridge processes`} started before this copy was installed and still ${old.length === 1 ? "runs" : "run"} the old code`,
    detail: [...old.slice(0, 5).map((p) => `pid ${p.pid}, started ${localTime(p.started)}`), old.length > 5 ? `and ${old.length - 5} more` : null,
      `this copy was installed ${localTime(at)}; Claude Code sessions in Terminal opened before that keep the old bridge too`],
    fix: "quit Claude with Cmd+Q and open it again; in Claude Code in Terminal, start a new session",
  };
}

// ---------------------------------------------------------------------------
// Commands
// ---------------------------------------------------------------------------

const quoteArg = (s) => (/^[A-Za-z0-9_./:=@-]+$/.test(s) ? s : `"${s.replace(/(["\\$`])/g, "\\$1")}"`);
export const showCommand = (cmd, args) => [cmd, ...args].map(quoteArg).join(" ");

export function run(env, lines, cmd, args, { mutating = true } = {}) {
  const shown = showCommand(cmd, args);
  if (env.simulate || (env.dryRun && mutating)) {
    lines.push(`[cmd] ${shown}`);
    return { ok: true, simulated: true, stdout: "", stderr: "" };
  }
  if (mutating) lines.push(`$ ${shown}`);
  const r = spawnSync(cmd, args, { encoding: "utf8", timeout: 60000, cwd: env.home });
  return { ok: !r.error && r.status === 0, simulated: false, stdout: r.stdout || "", stderr: `${r.stderr || ""}${r.error ? r.error.message : ""}`.trim() };
}

// A parse error is told without its message: Node quotes the text around the broken place, and Claude's settings may
// hold keys of other bridges.
function readJson(file) {
  try {
    return { ok: true, data: JSON.parse(fs.readFileSync(file, "utf8")) };
  } catch (e) {
    if (e.code === "ENOENT") return { ok: true, data: null };
    return { ok: false, error: e instanceof SyntaxError ? "the file is not JSON" : e.message };
  }
}

const isObject = (v) => !!v && typeof v === "object" && !Array.isArray(v);
const sameSpec = (cur, spec) => !!cur && cur.command === spec.command && Array.isArray(cur.args) &&
  cur.args.length === spec.args.length && cur.args.every((a, i) => a === spec.args[i]) &&
  !(isObject(cur.env) && Object.keys(cur.env).length);
// Ours: the installed copy, with any node.
const isOurs = (env, cur) => isObject(cur) && Array.isArray(cur.args) && cur.args.length === 1 && cur.args[0] === env.installEntry;
// An argument that looks like a key or token (20 or more letters and digits with a digit among them, alone or after
// "=") is shown as "…".
const masked = (a) => String(a).replace(/(^|=)(?=[^=]*\d)[A-Za-z0-9_+][A-Za-z0-9_+.-]{19,}={0,2}$/, "$1…");
// The entry as one line; for env only the names, values may be keys.
export const describe = (cur) => (isObject(cur) ? [cur.command, ...(Array.isArray(cur.args) ? cur.args.map(masked) : [])].join(" ") +
  (isObject(cur.env) ? ` (env: ${Object.keys(cur.env).join(", ")})` : "") : "?");

function foreign(env, where, cur, fix) {
  return { status: "fail", title: `${where}: an entry named ${NAME} already starts another program, not replaced`,
    detail: [describe(cur), "If you no longer need it, replace it with --force. Note the line above first: setup does not keep it."],
    fix };
}

// ---------------------------------------------------------------------------
// Claude Code (user scope: every project)
// ---------------------------------------------------------------------------

// What to do when the claude command is missing: said by setup and by doctor.
export const NO_CLAUDE_FIX = "if Claude in the Code tab or in Terminal has no Shot Library tools after the restart, install Claude Code (https://code.claude.com/docs/en/setup), then run sh mcp/setup.sh again";
const claudeAddArgs = (spec) => ["mcp", "add", "--scope", "user", NAME, "--", spec.command, ...spec.args];
const claudeRemoveArgs = () => ["mcp", "remove", NAME, "--scope", "user"];
const claudeCommand = (env) => (env.simulate ? (env.noClaudeCommand ? null : "claude") : findOnPath("claude"));

export function claudeEntry(env) {
  const r = readJson(env.claudeConfigFile);
  if (!r.ok) return { ok: false, error: r.error };
  const s = isObject(r.data) && isObject(r.data.mcpServers) ? r.data.mcpServers : {};
  return { ok: true, entry: Object.hasOwn(s, NAME) ? s[NAME] : null };
}

export function registerClaude(env, spec, opts) {
  const name = "Claude Code";
  if (opts.noClaude) return { status: "skip", name, title: "Claude Code: skipped (--no-claude)" };
  const claude = claudeCommand(env);
  const add = showCommand("claude", claudeAddArgs(spec));
  // Claude Code is registered only through its claude command. Without it this step is skipped and the user is told
  // how to check and what to do; the Claude app's entry (registerDesktop) and the skill are set up either way.
  if (!claude) {
    return { status: "skip", name, noCommand: true, title: "Claude Code: not registered, the claude command is not on PATH",
      fix: NO_CLAUDE_FIX };
  }
  const cur = claudeEntry(env);
  if (!cur.ok) return { status: "fail", name, title: `Claude Code: cannot read ${env.claudeConfigFile}`, detail: cur.error, fix: `run by hand: ${add}` };
  if (sameSpec(cur.entry, spec)) return { status: "ok", name, title: "Claude Code: the bridge is registered" };
  if (cur.entry && !isOurs(env, cur.entry) && !env.force) return { name, ...foreign(env, "Claude Code", cur.entry, "sh mcp/setup.sh --force") };
  const lines = [`using ${claude}`];
  if (cur.entry) {
    const r = run(env, lines, claude, claudeRemoveArgs());
    if (!r.ok) return { status: "fail", name, title: "Claude Code: could not remove the old entry", detail: r.stderr, lines };
  }
  const r = run(env, lines, claude, claudeAddArgs(spec));
  if (!r.ok) return { status: "fail", name, title: "Claude Code: registration failed", detail: r.stderr, lines, fix: `run by hand: ${add}` };
  return {
    status: "changed", name, lines,
    title: env.dryRun ? (cur.entry ? `Claude Code: would make the entry start the installed copy (now: ${describe(cur.entry)})` : "Claude Code: would register the bridge for all projects")
      : cur.entry ? `Claude Code: entry now starts the installed copy (was: ${describe(cur.entry)})` : "Claude Code: bridge registered for all projects",
  };
}

export function unregisterClaude(env, opts) {
  const name = "Claude Code";
  const cur = claudeEntry(env);
  // Left alone, an entry of this bridge still starts the installed copy: usesCopy keeps the copy and its settings.
  if (opts.noClaude) return { status: "skip", name, title: "Claude Code: skipped (--no-claude)", usesCopy: !!(cur.ok && cur.entry && isOurs(env, cur.entry)) };
  if (!cur.ok) return { status: "warn", name, title: `Claude Code: cannot read ${env.claudeConfigFile}`, detail: cur.error };
  if (!cur.entry) return { status: "ok", name, title: "Claude Code: no entry, nothing to remove" };
  if (!isOurs(env, cur.entry)) return { status: "skip", name, title: "Claude Code: the entry starts another program, left alone", detail: describe(cur.entry) };
  const claude = claudeCommand(env);
  if (!claude) return { status: "warn", name, title: "Claude Code: no claude command on PATH", fix: showCommand("claude", claudeRemoveArgs()) };
  const lines = [`using ${claude}`];
  const r = run(env, lines, claude, claudeRemoveArgs());
  if (!r.ok) return { status: "fail", name, title: "Claude Code: could not remove the entry", detail: r.stderr, lines };
  return { status: "changed", name, title: "Claude Code: entry removed", lines };
}

// ---------------------------------------------------------------------------
// Claude app for Mac: claude_desktop_config.json, key mcpServers
// ---------------------------------------------------------------------------

// A settings file kept as a symbolic link (dotfiles) stays a link: the file it leads to is written.
function writeTarget(file) {
  let st = null;
  try { st = fs.lstatSync(file); } catch { return file; }
  if (!st.isSymbolicLink()) return file;
  return fs.realpathSync(file); // throws for a link to nothing: the step fails, nothing written
}

function writeJsonKeepMode(file, data) {
  let mode = 0o600;
  try { mode = fs.statSync(file).mode & 0o777; } catch { /* new file */ }
  const tmp = `${file}.tmp-${process.pid}-${crypto.randomBytes(3).toString("hex")}`;
  fs.writeFileSync(tmp, `${JSON.stringify(data, null, 2)}\n`, { mode });
  fs.renameSync(tmp, file);
}

const BACKUP_RE = /^claude_desktop_config\.json\.bak-\d{4}-\d\d-\d\dT[\d-]+Z$/;
export function desktopBackups(env) {
  try { return fs.readdirSync(env.desktopDir).filter((f) => BACKUP_RE.test(f)).sort().map((f) => path.join(env.desktopDir, f)); } catch { return []; }
}

// A copy before every change, mode 0600 (other bridges may keep keys in this file); only the last
// KEEP_BACKUPS of our copies stay.
function backup(env) {
  if (!fs.existsSync(env.desktopConfigFile)) return null;
  const b = `${env.desktopConfigFile}.bak-${stamp()}`;
  fs.copyFileSync(env.desktopConfigFile, b, fs.constants.COPYFILE_EXCL);
  fs.chmodSync(b, 0o600);
  for (const old of desktopBackups(env).slice(0, -KEEP_BACKUPS)) fs.rmSync(old, { force: true });
  return b;
}

export function desktopEntry(env) {
  const r = readJson(env.desktopConfigFile);
  if (!r.ok) return { ok: false, error: r.error };
  if (r.data !== null && !isObject(r.data)) return { ok: false, error: "the file is not a JSON object" };
  const s = r.data ? r.data.mcpServers : undefined;
  if (s !== undefined && s !== null && !isObject(s)) return { ok: false, error: `mcpServers is ${Array.isArray(s) ? "a list" : typeof s}, not an object` };
  return { ok: true, data: r.data, entry: s && Object.hasOwn(s, NAME) ? s[NAME] : null };
}

function writeDesktop(env, change) {
  const target = writeTarget(env.desktopConfigFile);
  const cur = desktopEntry(env);
  const data = cur.data || {};
  change(data);
  const b = backup(env);
  writeJsonKeepMode(target, data);
  return b;
}

export function registerDesktop(env, spec, opts) {
  const name = "Claude app";
  if (opts.noDesktop) return { status: "skip", name, title: "Claude app: skipped (--no-desktop)" };
  if (!fs.existsSync(env.desktopDir)) return { status: "skip", name, notFound: true, title: "Claude app for Mac not found, skipped" };
  const cur = desktopEntry(env);
  if (!cur.ok) {
    return { status: "fail", name, title: `Claude app: ${env.desktopConfigFile} cannot be used`, detail: cur.error,
      fix: "fix the file or move it away, then run setup again" };
  }
  if (sameSpec(cur.entry, spec)) return { status: "ok", name, title: "Claude app: the bridge is connected" };
  if (cur.entry && !isOurs(env, cur.entry) && !env.force) return { name, ...foreign(env, "Claude app", cur.entry, "sh mcp/setup.sh --force") };
  if (env.dryRun) return { status: "changed", name, title: `Claude app: would add ${NAME} to ${env.desktopConfigFile}` };
  let b;
  try {
    b = writeDesktop(env, (data) => {
      if (!isObject(data.mcpServers)) data.mcpServers = {};
      data.mcpServers[NAME] = { command: spec.command, args: spec.args };
    });
  } catch (e) {
    return { status: "fail", name, title: `Claude app: could not write ${env.desktopConfigFile}`, detail: e.message };
  }
  const check = desktopEntry(env);
  if (!check.ok || !sameSpec(check.entry, spec)) {
    return { status: "fail", name, title: "Claude app: the entry is not in the file after writing", detail: b ? `previous file: ${b}` : null,
      fix: "check that the Claude app is closed, then run setup again" };
  }
  const detail = [b ? `previous file kept as ${b}` : null, cur.entry && !isOurs(env, cur.entry) ? `replaced: ${describe(cur.entry)}` : null];
  return { status: "changed", name, title: `Claude app: ${cur.entry ? "entry now starts the installed copy" : "bridge connected"}`, detail };
}

// After the registrations: with no claude command and no Claude app, nothing was registered anywhere, which is a
// warning with what to do. Otherwise the steps above already say what was set up and where.
export function reach(results) {
  const cc = results.find((r) => r.name === "Claude Code");
  if (!cc || !cc.noCommand) return null;
  const app = results.find((r) => r.name === "Claude app");
  if (app && app.notFound) {
    return { status: "warn", name: "reach", title: "No Claude will start the bridge: the claude command is not on PATH and the Claude app for Mac is not found",
      fix: "install the Claude app or Claude Code, then run sh mcp/setup.sh again" };
  }
  return null;
}

export function unregisterDesktop(env, opts) {
  const name = "Claude app";
  const cur = desktopEntry(env);
  if (opts.noDesktop) return { status: "skip", name, title: "Claude app: skipped (--no-desktop)", usesCopy: !!(cur.ok && cur.entry && isOurs(env, cur.entry)) };
  if (!cur.ok) return { status: "warn", name, title: `Claude app: ${env.desktopConfigFile} cannot be read`, detail: cur.error };
  if (!cur.entry) return { status: "ok", name, title: "Claude app: no entry, nothing to remove" };
  if (!isOurs(env, cur.entry)) return { status: "skip", name, title: "Claude app: the entry starts another program, left alone", detail: describe(cur.entry) };
  if (env.dryRun) return { status: "changed", name, title: `Claude app: would remove ${NAME}` };
  let b;
  try {
    b = writeDesktop(env, (data) => { delete data.mcpServers[NAME]; });
  } catch (e) {
    return { status: "fail", name, title: `Claude app: could not write ${env.desktopConfigFile}`, detail: e.message };
  }
  return { status: "changed", name, title: "Claude app: entry removed", detail: b ? [`previous file kept as ${b}`] : [] };
}

// ---------------------------------------------------------------------------
// The skill for Claude Code: a copy of skill/shot-library-picker in ~/.claude/skills.
// A folder with that name that is not ours (another name: in SKILL.md) is never touched. A SKILL.md
// the user edited (it differs from what setup put there last time) is kept as SKILL.md.bak-<time>.
// ---------------------------------------------------------------------------

// What a removal leaves in the skill folder: copies of an edited SKILL.md, and Finder's .DS_Store. A folder with only
// these holds no one's skill, so the skill goes in again.
const SKILL_LEFTOVER = /^(SKILL\.md\.bak-.+|\.DS_Store)$/;
function skillState(env) {
  const file = path.join(env.skillDir, "SKILL.md");
  if (!fs.existsSync(env.skillDir)) return { state: "missing" };
  let text = "";
  try { text = fs.readFileSync(file, "utf8"); } catch {
    let names = null;
    try { names = fs.readdirSync(env.skillDir); } catch { /* not a folder */ }
    return { state: names && !names.includes("SKILL.md") && names.every((n) => SKILL_LEFTOVER.test(n)) ? "missing" : "foreign" };
  }
  if (!new RegExp(`^name: ${SKILL_NAME}$`, "m").test(text)) return { state: "foreign" };
  const hash = sha256(Buffer.from(text, "utf8"));
  return { state: text === fs.readFileSync(path.join(MCP_ROOT, SKILL_REL), "utf8") ? "same" : "old", hash };
}

// prev: install.json of the copy before this run (what setup last put in the skill folder).
export function installSkill(env, opts, prev) {
  const name = "skill";
  if (opts.noSkill) return { status: "skip", name, title: "Skill for Claude Code: skipped (--no-skill)" };
  const st = skillState(env);
  if (st.state === "same") return { status: "ok", name, title: `Skill ${SKILL_NAME} is in place: ${env.skillDir}` };
  if (st.state === "foreign") return { status: "warn", name, title: `${env.skillDir} exists and is not this skill, left alone` };
  const edited = st.state === "old" && !(prev && prev.files && prev.files[SKILL_REL] === st.hash);
  if (env.dryRun) return { status: "changed", name, title: `Would copy skill ${SKILL_NAME} to ${env.skillDir}${edited ? " (your edited SKILL.md kept as a .bak file)" : ""}` };
  fs.mkdirSync(env.skillDir, { recursive: true });
  const detail = [`in Claude Code: /${SKILL_NAME} with the script text`];
  if (edited) {
    const b = path.join(env.skillDir, `SKILL.md.bak-${stamp()}`);
    fs.copyFileSync(path.join(env.skillDir, "SKILL.md"), b, fs.constants.COPYFILE_EXCL);
    detail.unshift(`your edited SKILL.md is kept as ${b}`);
  }
  fs.copyFileSync(path.join(MCP_ROOT, SKILL_REL), path.join(env.skillDir, "SKILL.md"));
  return { status: "changed", name, title: `Skill ${SKILL_NAME} ${st.state === "old" ? "updated" : "copied"}: ${env.skillDir}`, detail };
}

export function removeSkill(env, opts) {
  const name = "skill";
  if (opts.noSkill) return { status: "skip", name, title: "Skill: skipped (--no-skill)" };
  const st = skillState(env);
  if (st.state === "missing") return { status: "ok", name, title: "No skill, nothing to remove" };
  if (st.state === "foreign") return { status: "skip", name, title: `${env.skillDir} is not this skill, left alone` };
  if (env.dryRun) return { status: "changed", name, title: `Would remove the skill ${env.skillDir}` };
  fs.rmSync(path.join(env.skillDir, "SKILL.md"));
  let detail = null;
  try { fs.rmdirSync(env.skillDir); } catch { detail = "other files in the folder (such as SKILL.md.bak copies) were left in place"; }
  return { status: "changed", name, title: `Skill removed: ${env.skillDir}`, detail };
}

export function doctorSkill(env) {
  const st = skillState(env);
  if (st.state === "same") return { level: "ok", title: `Skill ${SKILL_NAME} for Claude Code is in place` };
  if (st.state === "old") return { level: "warn", title: `Skill ${SKILL_NAME} differs from the one in the project`, fix: "sh mcp/setup.sh" };
  if (st.state === "foreign") return { level: "warn", title: `${env.skillDir} exists but is not the bridge's skill` };
  return { level: "info", title: `No ${SKILL_NAME} skill: the bridge's prompt works in Claude Code anyway, the skill is optional`, fix: "sh mcp/setup.sh" };
}

// ---------------------------------------------------------------------------
// Folders the export folder must stay away from: the project, its films and its data
// (settings.toml and settings.local.toml of the project, top-level keys only).
// ---------------------------------------------------------------------------

export function projectFolders(root = PROJECT_ROOT) {
  const out = { project: root, films: path.join(root, "films"), data: path.join(root, "data"), dataFrom: "the default, data in the project folder" };
  for (const f of ["settings.toml", "settings.local.toml"]) {
    let text;
    try { text = fs.readFileSync(path.join(root, f), "utf8"); } catch { continue; }
    const top = text.split(/^\s*\[/m)[0];
    for (const [key, k] of [["films_dir", "films"], ["data_dir", "data"]]) {
      // A basic string's escapes (\", \\, \u00e9) are read as TOML reads them; a value they don't fit is left out.
      const m = new RegExp(`^\\s*(?:${key}|"${key}")\\s*=\\s*(?:"((?:[^"\\\\]|\\\\.)+)"|'([^']+)')`, "m").exec(top);
      if (!m) continue;
      let value = m[2];
      if (m[1] !== undefined) {
        try { value = JSON.parse(`"${m[1].replace(/\\U([0-9A-Fa-f]{8})/g, (_, h) => String.fromCodePoint(parseInt(h, 16)))}"`); } catch { continue; }
      }
      out[k] = path.resolve(root, value.replace(/^~(?=$|\/)/, os.homedir()));
      if (k === "data") out.dataFrom = `data_dir in ${f}`;
    }
  }
  return out;
}

// How the user starts the service: opening Shot Library, or the same start from Terminal.
export const START = "open Shot Library, or in the project folder: uv run python -m tools.launcher start";

export function printItem(out, item, indent = "") {
  out(`${indent}${ICONS[item.status || item.level] || "·"} ${item.title}`);
  for (const d of [].concat(item.detail ?? [])) if (d) out(`${indent}    ${d}`);
  for (const l of item.lines || []) out(`${indent}    ${l}`);
  if (item.fix) out(`${indent}    Fix: ${item.fix}`);
}

export const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
