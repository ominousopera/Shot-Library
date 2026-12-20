// Settings of the Shot Library bridge: one small JSON file, mode 0600, outside the repository.
//   ~/Library/Application Support/ShotLibraryBridge/config.json
//   { "url": "http://127.0.0.1:8700", "exportDir": "/Users/<you>/Movies/Shot Library", "serviceKey": "<64 hex>" }
// serviceKey is the service's own key (data/service.key of the project, copied here by the setup):
// with it the bridge checks before every call that the program on the port is the user's service
// on that very port (api.mjs, verify). Without it the bridge does not work: every tool says to start
// the service and run the setup. "serviceKey": "off" turns the check off on
// purpose; it is meant only for a stand-in service, the setup never writes it.
// The service address may only be this computer (http://127.0.0.1 or http://localhost, any port):
// the service has no login, so any other address is refused. The address never comes from a tool
// call or a server answer, only from this file. SHOT_BRIDGE_HOME replaces the folder, SHOT_BRIDGE_USER_HOME the home
// folder (the setup's check passes both). SHOT_BRIDGE_LEGEND_MS, SHOT_BRIDGE_CUT_WAIT_MS and SHOT_BRIDGE_VIDEO_WAIT_MS
// in index.mjs change how long the bridge waits or repeats a legend; the tests set them.
// macOS only. Node built-ins only.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";

export const BRIDGE_VERSION = "1.0.0";
// Notes of the script method that are not needed in every run: files next to the skill text,
// given to Claude by the shots_guide tool (topic = file name without .md).
export const GUIDE_TOPICS = ["youtube", "photos", "cases", "pace", "browser", "vimeo", "storyboard", "sources", "lines"];
export const MCP_NAME = "shot-library";
// The installer builds the same places from the home folder it is given (installer/lib.mjs, makeEnv).
export const APP_DIR_NAME = "ShotLibraryBridge";
export const DEFAULT_URL = "http://127.0.0.1:8700";

export function homeDir() {
  return process.env.SHOT_BRIDGE_USER_HOME || os.homedir();
}

function appDataDir() {
  if (process.env.SHOT_BRIDGE_HOME) return process.env.SHOT_BRIDGE_HOME;
  return path.join(homeDir(), "Library", "Application Support", APP_DIR_NAME);
}

export function configPath(dir = appDataDir()) {
  return path.join(dir, "config.json");
}

export function defaultExportDir(home = homeDir()) {
  return path.join(home, "Movies", "Shot Library");
}

export class ConfigError extends Error {}

// "http://127.0.0.1:8700" or "http://localhost:8700" (port optional, no path, user, query or hash).
// Returns the normalised origin, or throws ConfigError with a fix.
export function checkUrl(value) {
  const bad = (why) => new ConfigError(
    `The service address in ${configPath()} is not allowed: ${why}. Only this computer is allowed: ` +
    `http://127.0.0.1:<port> or http://localhost:<port>. Fix it in the project folder with: sh mcp/setup.sh --url ${DEFAULT_URL}`);
  if (typeof value !== "string" || !value.trim()) throw bad("it is empty");
  let u;
  try { u = new URL(value.trim()); } catch { throw bad(`"${String(value).slice(0, 80)}" is not an address`); }
  if (u.protocol !== "http:") throw bad(`only http:// is used for the local service, not ${u.protocol}//`);
  if (u.hostname !== "127.0.0.1" && u.hostname !== "localhost") throw bad(`${u.hostname} is not this computer`);
  if (u.username || u.password) throw bad("a user name or password in the address");
  if ((u.pathname && u.pathname !== "/") || u.search || u.hash) throw bad("a path or parameters after the port");
  return `http://${u.hostname}${u.port ? `:${u.port}` : ""}`;
}

// The export folder must be a folder of its own: the model picks subfolder names inside it, so it
// must not be the disk root, the home folder, ~/Library, a hidden folder of the home folder, a system
// folder or the top of an external disk. `forbidden` adds folders it must neither be in nor contain
// (the setup passes the project folder, the films folder and the data folder). Symbolic links are followed.
// file: the settings file to name in the message (the setup passes the one it writes).
export function checkExportDir(value, { home = homeDir(), forbidden = [], file = configPath() } = {}) {
  if (typeof value !== "string" || !value.trim()) {
    throw new ConfigError(`exportDir in ${file} is empty. Fix it in the project folder with: sh mcp/setup.sh --export-dir "<folder>"`);
  }
  const p = value.trim().replace(/^~(?=$|\/)/, home);
  if (!path.isAbsolute(p)) {
    throw new ConfigError(`The export folder must be a full path (starts with / or ~), got "${value.slice(0, 120)}"; it goes to exportDir in ${file}.`);
  }
  const dir = path.normalize(p).replace(/(.)\/+$/, "$1");
  const problem = exportDirProblem(dir, home, forbidden);
  if (problem) {
    throw new ConfigError(`The export folder ${dir} is not allowed: ${problem}. Pick a folder of its own, for example ` +
      `~/Movies/Shot Library, and run in the project folder: sh mcp/setup.sh --export-dir "<folder>"`);
  }
  return dir;
}

const inside = (a, b) => a === b || a.startsWith(b.endsWith(path.sep) ? b : b + path.sep);

// The real path of the deepest part that exists, with the rest added back.
function realLoose(p) {
  let head = p;
  const rest = [];
  for (;;) {
    try { return path.join(fs.realpathSync(head), ...rest.reverse()); } catch { /* go up */ }
    const up = path.dirname(head);
    if (up === head) return p;
    rest.push(path.basename(head));
    head = up;
  }
}

function placeProblem(dir, home) {
  if (dir === path.sep) return "it is the root of the disk";
  if (dir === home) return "it is the home folder itself";
  if (inside(dir, home)) {
    const first = path.relative(home, dir).split(path.sep)[0];
    if (first === "Library") return "it is inside ~/Library, where macOS and apps keep their files";
    if (first.startsWith(".")) return "it is inside a hidden folder of the home folder";
    return null;
  }
  const parts = dir.split(path.sep).filter(Boolean);
  if (parts[0] === "Volumes") return parts.length < 3 ? "it is the top of a disk; pick a folder on it" : null;
  return "it is outside the home folder and outside external disks (/Volumes/<disk>/…)";
}

function exportDirProblem(dir, home, forbidden = []) {
  const real = realLoose(dir);
  const realHome = realLoose(home);
  const plain = (d, h) => (d === path.sep ? "it is the root of the disk" : d === h ? "it is the home folder itself"
    : /^\/Volumes(\/[^/]+)?$/.test(d) ? "it is the top of a disk; pick a folder on it" : null);
  const first = plain(dir, home) || plain(real, realHome);
  if (first) return first;
  for (const f of forbidden) {
    if (!f) continue;
    const rf = realLoose(f);
    if (inside(real, rf) || inside(rf, real) || inside(dir, f) || inside(f, dir)) return `it overlaps ${f}`;
  }
  return placeProblem(dir, home) || placeProblem(real, realHome);
}

// The service key: 64 hex characters; "off" (KEY_OFF, a stand-in service); absent is null, and the bridge
// then refuses to work (index.mjs).
export const KEY_RE = /^[0-9a-f]{64}$/;
export const KEY_OFF = "off";
export function checkKey(value, file = configPath()) {
  if (value === undefined || value === null) return null;
  if (value === KEY_OFF) return KEY_OFF;
  if (typeof value !== "string" || !KEY_RE.test(value)) {
    throw new ConfigError(`serviceKey in ${file} is not 64 hex characters. Run sh mcp/setup.sh in the project folder: it copies the key from the service.`);
  }
  return value;
}

// Raw file content: { exists, data, error }. A parse error is told without its message: Node quotes the text around
// the broken place, and that can be part of the service key.
function readRaw(file = configPath()) {
  let text;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch (e) {
    if (e.code === "ENOENT") return { exists: false, data: null };
    return { exists: true, data: null, error: e.message };
  }
  try {
    const data = JSON.parse(text);
    if (!data || typeof data !== "object" || Array.isArray(data)) return { exists: true, data: null, error: "not a JSON object" };
    return { exists: true, data };
  } catch (e) {
    return { exists: true, data: null, error: e instanceof SyntaxError ? "not JSON" : e.message };
  }
}

// Settings for the bridge. A missing file means defaults and no key, so the tools say to run the
// setup; a broken file or a bad value is an error with a fix, never a guess.
export function load() {
  const raw = readRaw();
  if (raw.error) {
    throw new ConfigError(`The bridge settings file ${configPath()} is broken (${raw.error}). Run sh mcp/setup.sh in the project folder: it keeps a copy and writes a new file.`);
  }
  const d = raw.data || {};
  return {
    file: configPath(),
    fromFile: raw.exists,
    url: checkUrl(d.url === undefined ? DEFAULT_URL : d.url),
    exportDir: checkExportDir(d.exportDir === undefined ? defaultExportDir() : d.exportDir),
    serviceKey: checkKey(d.serviceKey),
  };
}

// Atomic write with mode 0600: temporary file in the same folder, then rename.
export function writeConfig(data, file = configPath()) {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const tmp = `${file}.tmp-${process.pid}-${crypto.randomBytes(3).toString("hex")}`;
  fs.writeFileSync(tmp, `${JSON.stringify(data, null, 2)}\n`, { mode: 0o600 });
  fs.renameSync(tmp, file);
  fs.chmodSync(file, 0o600);
}
