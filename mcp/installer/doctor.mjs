#!/usr/bin/env node
// Diagnostics of the Shot Library bridge. Only reads: Node, the installed copy (version, commit,
// whether it was edited, whether the project has other code), the settings file and its mode, the
// service, the export folder, the registrations in Claude Code and in the Claude app, the skill,
// bridge processes that started before the copy was installed (from `ps`; nothing is stopped), and
// whether the installed bridge answers tools/list. Every problem comes with a fix.
// Usage: node mcp/installer/doctor.mjs [--json] [--home <folder>] [--url <service address>]. Exit 1 if something failed.
// --url checks the service at that address instead of the one in the settings. With --home (a made-up home folder
// for tests) the service is checked only at a --url address: the settings there name the real service's.
// Node built-ins only.

import fs from "node:fs";
import path from "node:path";
import { spawn } from "node:child_process";
import {
  makeEnv, nodeInfo, nodeItem, serverSpec, claudeEntry, desktopEntry, findOnPath, count,
  printItem, NAME, PROJECT_ENTRY, MCP_ROOT, doctorSkill, readManifest, changedInCopy, describeBuild, sourceFiles, hashFiles,
  gitInfo, describe, projectFolders, doctorProcesses, START, NO_CLAUDE_FIX,
} from "./lib.mjs";
import { checkUrl, checkExportDir, checkKey, ConfigError, BRIDGE_VERSION, DEFAULT_URL, KEY_OFF } from "../server/config.mjs";
import { createApi, ServiceError } from "../server/api.mjs";
import { freeBytes } from "../server/files.mjs";

function parseArgs(argv) {
  const o = { json: false, home: null, url: null, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--json") o.json = true;
    else if (a === "--home") { o.home = argv[++i]; if (!o.home) throw new Error("--home needs a folder"); }
    else if (a === "--url") {
      o.url = argv[++i];
      if (!o.url) throw new Error("--url needs the service address");
      try { o.url = checkUrl(o.url); } catch { throw new Error(`--url ${o.url}: only this computer, http://127.0.0.1:<port> or http://localhost:<port>`); }
    }
    else if (a === "--help" || a === "-h") o.help = true;
    else throw new Error(`unknown flag ${a}`);
  }
  return o;
}

// One initialize + tools/list against the bridge Claude runs, with the same settings file.
function bridgeAnswers(env, entry) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [entry], {
      env: { ...process.env, SHOT_BRIDGE_HOME: path.dirname(env.configFile), SHOT_BRIDGE_USER_HOME: env.home },
      stdio: ["pipe", "pipe", "ignore"],
    });
    const done = (r) => { clearTimeout(timer); child.kill(); resolve(r); };
    const timer = setTimeout(() => done({ ok: false, error: "no answer in 10 s" }), 10000);
    let buf = "";
    child.stdout.on("data", (d) => {
      buf += d;
      for (const line of buf.split("\n")) {
        try {
          const m = JSON.parse(line);
          if (m.id === 2) done({ ok: true, tools: ((m.result && m.result.tools) || []).length });
        } catch { /* partial line */ }
      }
    });
    child.on("error", (e) => done({ ok: false, error: e.message }));
    const send = (m) => child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", ...m })}\n`);
    send({ id: 1, method: "initialize", params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "doctor", version: "0" } } });
    send({ id: 2, method: "tools/list", params: {} });
  });
}

// What a registration entry starts: the installed copy (good) or something else.
function entryItem(env, who, entry, spec, fixMissing) {
  if (!entry) return { level: "warn", title: `${who}: the bridge is not registered`, fix: fixMissing };
  const args = Array.isArray(entry.args) ? entry.args : [];
  const nodeOk = typeof entry.command === "string" && fs.existsSync(entry.command);
  if (args.length === 1 && args[0] === env.installEntry) {
    if (!nodeOk) return { level: "fail", title: `${who}: the program ${entry.command} is missing`, fix: "sh mcp/setup.sh" };
    return { level: "ok", title: `${who}: starts the installed copy${entry.command === spec.command ? "" : ` with ${entry.command}`}` };
  }
  return { level: "warn", title: `${who}: ${NAME} starts another program`, detail: describe(entry), fix: "sh mcp/setup.sh --force, if you no longer need it" };
}

async function main() {
  const out = (s = "") => console.log(s);
  let opts;
  try { opts = parseArgs(process.argv.slice(2)); } catch (e) { console.error(`Error: ${e.message}`); return 1; }
  if (opts.help) { out("Bridge diagnostics (changes nothing): node mcp/installer/doctor.mjs [--json] [--url <service address>]"); return 0; }
  const env = makeEnv({ home: opts.home });
  if (!env.supported) { console.error("The bridge works on macOS only."); return 1; }
  const f = [];
  const add = (level, title, fix, detail) => f.push({ level, title, ...(fix ? { fix } : {}), ...(detail ? { detail } : {}) });
  const node = nodeInfo(env);
  const ni = nodeItem(node);
  f.push({ ...ni, level: ni.status, status: undefined });

  // The installed copy and the code in the project
  const man = readManifest(env);
  let projectFiles = null;
  try { projectFiles = hashFiles(MCP_ROOT, sourceFiles()); } catch { /* not a full project copy */ }
  const git = gitInfo();
  const projectBuild = describeBuild({ version: BRIDGE_VERSION, ...(git || {}) });
  if (!man) {
    add("fail", `The bridge is not installed: no ${env.manifestFile}`, "sh mcp/setup.sh");
  } else {
    add("ok", `Installed bridge ${describeBuild(man)}: ${env.installDir}`, null, man.installed_at ? `installed ${man.installed_at} from ${man.source || "?"}` : null);
    const edited = changedInCopy(env, man);
    if (edited.length) add("warn", `The installed copy was changed after installation: ${edited.slice(0, 3).join(", ")}`, "sh mcp/setup.sh");
    if (projectFiles) {
      const differ = Object.keys({ ...projectFiles, ...man.files }).filter((k) => projectFiles[k] !== man.files[k]);
      if (differ.length) {
        add("warn", `The project has other bridge code than the installed copy (${count(differ.length, "file")})`,
          "sh mcp/setup.sh, after you have looked at the changes", [`project: ${projectBuild}, ${MCP_ROOT}`, `installed: ${describeBuild(man)}`]);
      } else add("ok", `The installed copy matches the code in ${MCP_ROOT}`);
    }
  }

  // Settings
  let url = null;
  let read = false;
  let serviceKey = null;
  let exportDir = null;
  const folders = projectFolders();
  if (!fs.existsSync(env.configFile)) {
    add("fail", `No settings file: ${env.configFile}`, `start the service once (${START}), then sh mcp/setup.sh`,
      "without the settings there is no service key, and the bridge does not work");
    exportDir = env.defaultExportDir;
  } else {
    const mode = fs.statSync(env.configFile).mode & 0o777;
    if (mode !== 0o600) add("warn", `The settings file has mode ${mode.toString(8)}, not 600`, `chmod 600 "${env.configFile}"`);
    try {
      const j = JSON.parse(fs.readFileSync(env.configFile, "utf8"));
      const own = checkUrl(j.url ?? DEFAULT_URL);
      serviceKey = checkKey(j.serviceKey, env.configFile);
      // --home: the settings name the real service (setup writes its address there), so only --url is checked.
      url = opts.url || (env.simulate ? null : own);
      read = true;
      exportDir = checkExportDir(j.exportDir ?? env.defaultExportDir, { home: env.home, forbidden: [folders.project, folders.films, folders.data], file: env.configFile });
      add("ok", `Settings: ${env.configFile}${mode === 0o600 ? ", mode 600" : ""}`);
    } catch (e) {
      // A parse error's message quotes the text around the broken place, which can be part of the key: not shown.
      add("fail", `Settings are not usable: ${e instanceof SyntaxError ? "the file is not JSON" : e instanceof ConfigError ? e.message : e}`, "sh mcp/setup.sh");
    }
  }

  // Service. Without a key the bridge sends nothing anywhere, and doctor does not either.
  if (read && !serviceKey) {
    add("fail", "No service key in the settings: the bridge does not work until it has one",
      `start the service once (${START}), then sh mcp/setup.sh`, `the service writes its key to ${path.join(folders.data, "service.key")} (data folder: ${folders.dataFrom})`);
  } else if (url) {
    const checked = serviceKey !== KEY_OFF;
    if (!checked) add("warn", 'The service check is off ("serviceKey": "off" in the settings): meant only for a stand-in service', "sh mcp/setup.sh");
    try {
      const api = createApi(url);
      const h = checked ? await api.verify(serviceKey) : await api.get("/api/health", { timeoutMs: 5000 });
      add("ok", `Service ${url} answers${checked ? " and proves it is the Shot Library service on this port (key matches)" : ""}: ${Number(h.films)} films, ${Number(h.shots)} shots, index of ${String(h.built_at || "?").slice(0, 10).replace(/[^0-9-]/g, "")}`);
      if (h.restart_needed) add("warn", "The index was rebuilt, but the service still runs on the old one", "quit Shot Library and open it again");
    } catch (e) {
      if (!(e instanceof ServiceError)) throw e;
      if (["not_ours", "no_proof", "relayed"].includes(e.code)) {
        add("fail", `The program at ${url} did not prove it is the Shot Library service on this port`,
          e.code === "relayed" ? "check what runs on this port" : "quit Shot Library and open it again; if it is yours, sh mcp/setup.sh", e.message);
      } else add("fail", `Service ${url} does not answer`, `start the service (${START})`, e.code === "not_running" ? null : e.message);
    }
  } else if (env.simulate && read) add("info", "Service: not checked (--home without --url)");

  // Export folder
  if (exportDir) {
    let st = null;
    try { st = fs.statSync(exportDir); } catch { /* missing */ }
    if (!st) {
      if (fs.existsSync(path.dirname(exportDir))) add("info", `The folder for shots ${exportDir} does not exist yet: the bridge makes it on the first download`);
      else add("warn", `The folder for shots ${exportDir} does not exist and cannot be made: ${path.dirname(exportDir)} is missing`, "connect the disk or: sh mcp/setup.sh --export-dir \"<folder>\"");
    } else if (!st.isDirectory()) {
      add("fail", `${exportDir} is not a folder`, "sh mcp/setup.sh --export-dir \"<folder>\"");
    } else {
      try {
        fs.accessSync(exportDir, fs.constants.W_OK);
        const free = freeBytes(exportDir);
        const gb = free === null ? "?" : (free / 1e9).toFixed(1);
        add(free !== null && free < 2e9 ? "warn" : "ok", `Folder for shots ${exportDir}: writable, ${gb} GB free`);
      } catch {
        add("fail", `The folder for shots ${exportDir} is not writable`, "check its permissions or pick another folder");
      }
    }
  }

  // Registrations
  const spec = serverSpec(env, node);
  const cc = claudeEntry(env);
  if (!cc.ok) add("warn", `Claude Code: cannot read ${env.claudeConfigFile}`, null, cc.error);
  else {
    const it = entryItem(env, "Claude Code", cc.entry, spec, "sh mcp/setup.sh");
    // No claude command: setup could not register the bridge in Claude Code. Said as a fact with how to check and what
    // to do, as setup says it; the Claude app's entry is checked on its own below.
    if (!cc.entry && !findOnPath("claude") && !env.simulate) {
      Object.assign(it, { level: "info", title: "Claude Code: not registered, the claude command is not on PATH", fix: NO_CLAUDE_FIX });
    }
    f.push(it);
  }
  if (fs.existsSync(env.desktopDir)) {
    const d = desktopEntry(env);
    if (!d.ok) add("warn", `Claude app: ${env.desktopConfigFile} cannot be used`, null, d.error);
    else f.push(entryItem(env, "Claude app", d.entry, spec, "sh mcp/setup.sh"));
  } else add("info", "The Claude app for Mac is not installed");

  f.push(doctorSkill(env));

  // Bridge processes started before the installed copy was replaced (before doctor starts its own below)
  const procs = doctorProcesses(env, man);
  if (procs) f.push(procs);

  // The bridge Claude runs
  const entry = man ? env.installEntry : PROJECT_ENTRY;
  const b = await bridgeAnswers(env, entry);
  if (b.ok && b.tools > 0) add("ok", `The ${man ? "installed" : "project"} bridge answers: ${count(b.tools, "tool")}`);
  else add("fail", `The bridge does not answer tools/list: ${b.error || "empty list"}`, "sh mcp/setup.sh (it copies the bridge anew); if the error stays, it names what stops the bridge");

  const fails = f.filter((x) => x.level === "fail").length;
  const warns = f.filter((x) => x.level === "warn").length;
  if (opts.json) { out(JSON.stringify(f, null, 2)); return fails ? 1 : 0; }
  out("Claude ↔ Shot Library bridge: diagnostics");
  for (const x of f) printItem(out, x, "  ");
  out();
  out(!fails && !warns ? "Summary: all good." :
    `Summary: ${count(fails, "error")}, ${count(warns, "warning")}. Fix them as the "Fix:" lines say and run this again.`);
  return fails ? 1 : 0;
}

main().then((code) => { process.exitCode = code; }, (e) => { console.error(`Doctor error: ${e && e.stack ? e.stack : e}`); process.exitCode = 1; });
