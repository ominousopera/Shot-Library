#!/usr/bin/env node
// Setup of the Shot Library bridge for Claude (macOS). Usually started as `sh mcp/setup.sh [flags]`
// from the project folder. Non-interactive and safe to repeat: every step says what it changed or
// that it was already so. Exit 0 on success, 1 if a step failed. Node built-ins only.

import fs from "node:fs";
import path from "node:path";
import {
  makeEnv, nodeMajor, MIN_NODE, nodeInfo, nodeItem, serverSpec, registerClaude, unregisterClaude, registerDesktop, unregisterDesktop,
  printItem, count, ICONS, MCP_ROOT, installSkill, removeSkill, installCopy, removeCopy, readManifest, isWorktree, projectFolders,
  desktopBackups, reach, START,
} from "./lib.mjs";
import { checkUrl, checkExportDir, writeConfig, DEFAULT_URL, KEY_RE, KEY_OFF } from "../server/config.mjs";
import { createApi, ServiceError } from "../server/api.mjs";

const HELP = `Setup of the Shot Library bridge for Claude (macOS only)

Run it from the project folder:
  sh mcp/setup.sh [flags]

What it does:
  writes the bridge settings (service address, folder for downloaded shots, the service key
    from data/service.key, so the bridge can tell the service from another program on its port)
    to ~/Library/Application Support/ShotLibraryBridge/config.json, mode 0600; without the key
    (the service makes it on its first run) setup stops and installs nothing;
  copies the bridge to ~/Library/Application Support/ShotLibraryBridge/app/;
    Claude runs this copy, so changes in the project folder reach Claude only when you run setup again;
  registers that copy in Claude Code for all projects (claude mcp add --scope user), when the
    claude command is on PATH; without it this step is skipped and setup says so;
  adds it to the Claude app's settings (claude_desktop_config.json, with a backup of the file),
    when the Claude app for Mac is installed;
  copies the shot-library-picker skill to ~/.claude/skills (/shot-library-picker in Claude Code);
  checks that the service answers.
  Running it again is safe. To update the bridge, run it again.

Flags:
  --url <address>        service address, this computer only (default ${DEFAULT_URL})
  --export-dir <folder>  where the bridge saves downloaded shots (default ~/Movies/Shot Library)
  --force                replace an entry named shot-library that starts some other program
  --no-claude            leave Claude Code alone
  --no-desktop           leave the Claude app for Mac alone
  --no-skill             do not copy the skill to ~/.claude/skills
  --no-service-check     do not check the service: Update runs setup while the service is stopped and starts it next
  --dry-run              show what would be done, change nothing
  --uninstall            remove the bridge from Claude Code and the Claude app, delete the installed copy
  --purge                with --uninstall: delete the bridge settings too
                         (downloaded shots are never deleted)
  --help                 this help

After every setup, quit Claude with Cmd+Q and open it again. In the Code tab you can go on in the
same session. In Claude Code in Terminal, start a new session. Until then Claude keeps running the
old bridge.

Check after setup: node mcp/installer/doctor.mjs`;

function parseArgs(argv) {
  const o = { url: null, exportDir: null, force: false, noClaude: false, noDesktop: false, noSkill: false, dryRun: false, uninstall: false, purge: false, home: null, noClaudeCommand: false, help: false };
  const valued = new Set(["--url", "--export-dir", "--home"]);
  for (let i = 0; i < argv.length; i++) {
    let a = argv[i];
    let v;
    const eq = a.indexOf("=");
    if (a.startsWith("--") && eq > 0) { v = a.slice(eq + 1); a = a.slice(0, eq); }
    if (valued.has(a) && v === undefined) {
      v = argv[++i];
      if (v === undefined || v.startsWith("--")) throw new Error(`${a} needs a value`);
    } else if (!valued.has(a) && v !== undefined) throw new Error(`${a} takes no value`);
    switch (a) {
      case "--url": o.url = v; break;
      case "--export-dir": o.exportDir = v; break;
      case "--home": o.home = v; break;
      case "--force": o.force = true; break;
      case "--no-claude": o.noClaude = true; break;
      case "--no-desktop": o.noDesktop = true; break;
      case "--no-skill": o.noSkill = true; break;
      case "--no-service-check": o.noServiceCheck = true; break;
      case "--no-claude-command": o.noClaudeCommand = true; break;
      case "--dry-run": o.dryRun = true; break;
      case "--uninstall": o.uninstall = true; break;
      case "--purge": o.purge = true; break;
      case "--help": case "-h": o.help = true; break;
      default: throw new Error(`unknown flag ${argv[i]}`);
    }
  }
  if (o.purge && !o.uninstall) throw new Error("--purge works only together with --uninstall");
  // Like --home, for tests: acts as if the claude command were not on PATH.
  if (o.noClaudeCommand && !o.home) throw new Error("--no-claude-command works only together with --home");
  if (o.uninstall && (o.url || o.exportDir || o.force)) throw new Error("--url, --export-dir and --force do not go with --uninstall");
  return o;
}

// The settings file: kept as it is unless a flag changes it; a broken file is set aside, not lost.
function settingsStep(env, opts) {
  const name = "settings";
  let old = {};
  let broken = null;
  if (fs.existsSync(env.configFile)) {
    try {
      const j = JSON.parse(fs.readFileSync(env.configFile, "utf8"));
      if (j && typeof j === "object" && !Array.isArray(j)) old = j; else broken = "not a JSON object";
    } catch (e) {
      // A parse error's message quotes the text around the broken place, which can be part of the key: not shown.
      broken = e instanceof SyntaxError ? "not JSON" : e.message;
    }
  }
  let url;
  let exportDir;
  let f;
  try {
    url = checkUrl(opts.url ?? old.url ?? DEFAULT_URL);
  } catch {
    return { status: "fail", name, title: `This service address is not allowed: ${opts.url ?? old.url}`, detail: "use http://127.0.0.1:<port> or http://localhost:<port>: the bridge talks only to this computer", fix: `sh mcp/setup.sh --url ${DEFAULT_URL}` };
  }
  try {
    f = projectFolders();
    exportDir = checkExportDir(opts.exportDir ?? old.exportDir ?? env.defaultExportDir, { home: env.home, forbidden: [f.project, f.films, f.data], file: env.configFile });
  } catch (e) {
    return { status: "fail", name, title: e.message, fix: 'sh mcp/setup.sh --export-dir "~/Movies/Shot Library"' };
  }
  // The service key (server/identity.py): read from the project's data folder, never printed. The
  // bridge does not work without it, so no key is a failed step, and nothing
  // is written or installed until the service has made one.
  const keyFile = path.join(f.data, "service.key");
  let serviceKey = null;
  let keyFrom = null;
  let text = null;
  try { text = fs.readFileSync(keyFile, "utf8").trim(); } catch { /* the service has not made its key yet */ }
  if (text !== null) {
    if (!KEY_RE.test(text)) {
      return { status: "fail", name, title: `${keyFile} is not a service key (64 lowercase hex characters)`,
        detail: "the bridge cannot check the service with it; the old key in the settings is not used either",
        fix: `move ${keyFile} aside, start the service once (${START}) so it makes a new key, then run setup again` };
    }
    serviceKey = text;
    keyFrom = `service key copied from ${keyFile}`;
  } else if (typeof old.serviceKey === "string" && KEY_RE.test(old.serviceKey)) {
    serviceKey = old.serviceKey;
    keyFrom = `service key kept from the old settings (${keyFile} is missing)`;
  } else if (old.serviceKey === KEY_OFF) {
    serviceKey = KEY_OFF;
    keyFrom = `the service check stays off ("serviceKey": "off" in the settings)`;
  } else {
    return { status: "fail", name, title: `No service key yet: ${keyFile} is missing`,
      detail: ["without the key the bridge cannot tell the service from another program on its port, so it does not work",
        "the service makes the key the first time it runs", `data folder: ${f.data} (${f.dataFrom})`],
      fix: `start the service (${START}), then run setup again` };
  }
  const next = { url, exportDir, serviceKey };
  let mode = null;
  try { mode = fs.statSync(env.configFile).mode & 0o777; } catch { /* none */ }
  const same = !broken && old.url === url && old.exportDir === exportDir && (old.serviceKey ?? null) === serviceKey &&
    Object.keys(old).length === Object.keys(next).length;
  const detail = [`service ${url}`, `folder for shots ${exportDir}`, keyFrom];
  const out = { url, exportDir, serviceKey, keyFile };
  if (same && mode === 0o600) return { status: "ok", name, title: `Settings are in place: ${env.configFile}`, detail, ...out };
  if (env.dryRun) return { status: "changed", name, title: `Would write the settings to ${env.configFile}`, detail, ...out };
  if (broken) {
    const aside = `${env.configFile}.corrupted-${Date.now()}`;
    fs.renameSync(env.configFile, aside);
    detail.push(`the old file could not be read (${broken}); it is kept as ${aside}`);
  }
  writeConfig(next, env.configFile);
  return { status: "changed", name, title: `${same ? "Settings file mode fixed to 0600" : "Settings written"}: ${env.configFile}`, detail, ...out };
}

function exportDirStep(env, dir) {
  const name = "folder for shots";
  try {
    if (fs.statSync(dir).isDirectory()) return { status: "ok", name, title: `Folder for shots exists: ${dir}` };
    return { status: "fail", name, title: `${dir} exists but is not a folder`, fix: 'sh mcp/setup.sh --export-dir "<another folder>"' };
  } catch { /* missing */ }
  if (!fs.existsSync(path.dirname(dir))) {
    return { status: "warn", name, title: `${path.dirname(dir)} does not exist, so the folder for shots is not created`, detail: "an external disk not connected? The bridge will say so when it downloads" };
  }
  if (env.dryRun) return { status: "changed", name, title: `Would create the folder for shots: ${dir}` };
  fs.mkdirSync(dir, { mode: 0o755 });
  return { status: "changed", name, title: `Folder for shots created: ${dir}` };
}

async function serviceStep(env, url, key, noCheck = false) {
  const name = "service";
  // Update (tools.launcher) runs setup while the service is stopped and starts it right after: a "does not answer"
  // with advice to start it would be wrong there.
  if (noCheck) return { status: "skip", name, title: "Service: not checked now (--no-service-check): Update starts it after this step" };
  if (env.simulate) return { status: "skip", name, title: "Service: not checked (--home)" };
  try {
    const api = createApi(url);
    const checked = key && key !== KEY_OFF;
    const h = checked ? await api.verify(key) : await api.get("/api/health", { timeoutMs: 5000 });
    return { status: "ok", name, title: `Service answers${checked ? " and proves it is the Shot Library service on this port" : ""}: ${Number(h.films)} films, ${Number(h.shots)} shots` };
  } catch (e) {
    if (!(e instanceof ServiceError)) throw e;
    const why = { not_ours: "its key differs from data/service.key", no_proof: "it gives no proof: a service that cannot read or make data/service.key (its log says why), or another program",
      relayed: "another program on this port passes requests on to your service on a different port" }[e.code];
    if (why) {
      return { status: "warn", name, title: `The program at ${url} did not prove it is the Shot Library service on this port`, detail: why,
        fix: e.code === "relayed" ? "check what runs on this port; or point the bridge at the service: sh mcp/setup.sh --url http://127.0.0.1:<its port>"
          : "quit Shot Library and open it again, then run setup again" };
    }
    return { status: "warn", name, title: `The service at ${url} does not answer`, detail: "the bridge is installed and starts working once the service runs", fix: `start the service (${START})` };
  }
}

// --purge: only the bridge's own files; anything else in the folder stays, and the folder with it.
const OWN_SETTINGS = /^(config\.json|config\.json\.corrupted-\d+|config\.json\.tmp-[\w-]+|app\.(new|old)-[\w-]+)$/;
function purgeStep(env) {
  const name = "settings";
  if (!fs.existsSync(env.appDir)) return { status: "ok", name, title: "No bridge settings, nothing to delete" };
  const names = fs.readdirSync(env.appDir);
  const own = names.filter((n) => OWN_SETTINGS.test(n));
  const other = names.filter((n) => !OWN_SETTINGS.test(n) && n !== "app");
  if (env.dryRun) return { status: "changed", name, title: `Would delete the bridge settings in ${env.appDir}` };
  for (const n of own) fs.rmSync(path.join(env.appDir, n), { recursive: true, force: true });
  if (other.length) {
    return { status: "changed", name, title: `Bridge settings deleted; ${env.appDir} stays because other files are in it`, detail: other.slice(0, 5).join(", ") };
  }
  try { fs.rmdirSync(env.appDir); } catch { /* the copy is still there (a step failed) */ }
  return { status: "changed", name, title: `Bridge settings deleted: ${env.appDir}` };
}

async function main() {
  const out = (s = "") => console.log(s);
  let opts;
  try { opts = parseArgs(process.argv.slice(2)); } catch (e) {
    console.error(`Error: ${e.message}\nHelp: sh mcp/setup.sh --help`);
    return 1;
  }
  if (opts.help) { out(HELP); return 0; }
  const env = makeEnv({ home: opts.home, dryRun: opts.dryRun, force: opts.force, noClaudeCommand: opts.noClaudeCommand });
  if (!env.supported) { console.error("The bridge works on macOS only."); return 1; }
  if (nodeMajor() < MIN_NODE) { console.error(`The bridge needs Node ${MIN_NODE} or newer, this is ${process.versions.node}. Install it with Homebrew (brew install node) or from https://nodejs.org`); return 1; }
  if (opts.home && !fs.existsSync(opts.home)) { console.error(`Error: the --home folder ${opts.home} does not exist`); return 1; }
  if (!opts.uninstall && isWorktree()) {
    console.error(`Not installing: ${MCP_ROOT} is in a temporary Claude worktree, a temporary copy of the project that ` +
      "disappears, and the bridge would stop working with it.\n" +
      "Run setup from the main project folder instead: sh mcp/setup.sh");
    return 1;
  }

  out(opts.uninstall ? "Removing the Claude ↔ Shot Library bridge" : "Setting up the Claude ↔ Shot Library bridge");
  out(`Project: ${MCP_ROOT}`);
  if (env.dryRun) out("Dry run (--dry-run): nothing is changed, only shown.");
  if (env.simulate) out(`--home ${env.home}: no commands are run, they are printed as [cmd] lines.`);
  out();

  const results = [];
  const show = (item) => { results.push(item); printItem(out, item); };

  // What an uninstall that did not finish leaves behind, and the clients left alone that still start the copy: for its
  // last lines, which must not say the bridge is gone.
  let unfinished = null;
  let using = [];
  if (opts.uninstall) {
    show(unregisterClaude(env, opts));
    show(unregisterDesktop(env, opts));
    show(removeSkill(env, opts));
    // A client left alone with --no-claude or --no-desktop may still start the installed copy: then the copy and
    // its settings stay, or that client would start a bridge that is gone.
    using = results.filter((r) => r.usesCopy).map((r) => r.name);
    const stuck = results.filter((r) => r.status === "fail" || r.status === "warn");
    if (stuck.length) {
      unfinished = stuck.map((r) => r.title);
      show({ status: "warn", name: "copy", title: `Installed copy kept: ${env.installDir}`, detail: "a step above did not finish, and Claude may still start this copy" });
    } else if (using.length) {
      show({ status: "skip", name: "copy", title: `Installed copy kept: ${env.installDir}`, detail: `${using.join(" and ")} still starts it` });
    } else show(removeCopy(env));
    // The copy stays (a client left alone, or a step that did not finish) and Claude may still start it: its settings stay
    // with it. A run once the step is fixed deletes them too.
    if (opts.purge && (using.length || unfinished)) show({ status: "skip", name: "settings", title: "Bridge settings kept: the installed copy still uses them" });
    else if (opts.purge) show(purgeStep(env));
    else out(`  · Settings stay: ${env.configFile} (to delete them too: sh mcp/setup.sh --uninstall --purge)`);
    const left = desktopBackups(env);
    if (left.length) {
      out(`  · ${count(left.length, "backup")} of the Claude app settings ${left.length === 1 ? "stays" : "stay"}, the newest is ${left[left.length - 1]}.`);
      out("    They hold the whole settings file; delete them when you no longer need them.");
    }
    out("  · Downloaded shots are never deleted.");
  } else {
    const node = nodeInfo(env);
    show(nodeItem(node));
    const prev = readManifest(env);
    const s = settingsStep(env, opts);
    show(s);
    if (s.status !== "fail") {
      show(exportDirStep(env, s.exportDir));
      show(await serviceStep(env, s.url, s.serviceKey, opts.noServiceCheck));
    }
    const copy = results.some((r) => r.status === "fail") ? null : installCopy(env);
    if (!copy) {
      show({ status: "skip", name: "copy", title: "Bridge not copied and not registered: fix the steps above first" });
    } else {
      show(copy);
      const spec = serverSpec(env, node);
      show(registerClaude(env, spec, opts));
      show(registerDesktop(env, spec, opts));
      show(installSkill(env, opts, prev));
      const where = reach(results);
      if (where) show(where);
    }
  }

  const failed = results.filter((r) => r.status === "fail").length;
  const warned = results.filter((r) => r.status === "warn").length;
  const changed = results.filter((r) => r.status === "changed").length;
  out();
  const problems = [failed ? count(failed, "error") : "", warned ? count(warned, "warning") : ""].filter(Boolean).join(", ") || "no errors";
  out(`Summary: ${problems}, ${count(changed, "change")}${env.dryRun ? " (planned)" : ""}.`);
  out("Next:");
  const next = [];
  if (failed && !unfinished) next.push(`fix the steps marked ${ICONS.fail} as their "Fix:" lines say, then run setup again`);
  if (env.dryRun) next.push("that was a dry run: run without --dry-run to apply it");
  else if (unfinished) {
    next.push(`the bridge is not removed yet: ${unfinished.join("; ")}. The installed copy stays in ${env.installDir}, and Claude may still start it`);
    next.push(`fix that, then run sh mcp/setup.sh --uninstall${opts.purge ? " --purge" : ""} again: it removes what is left`);
  } else if (opts.uninstall && using.length) {
    next.push(`the bridge stays in ${using.join(" and ")} (left alone), and so does the installed copy; to remove it there too: sh mcp/setup.sh --uninstall`);
  } else if (opts.uninstall) next.push("the bridge is gone once you quit Claude with Cmd+Q and open it again. In the Code tab you can go on in the same session. In Claude Code in Terminal, start a new session");
  else if (!failed) {
    next.push("restart Claude (see below)");
    next.push("check: node mcp/installer/doctor.mjs");
  }
  next.forEach((l, i) => out(`  ${i + 1}. ${l}`));
  // Claude keeps the bridge process it started until the app quits, so without a restart the chat
  // goes on with the old code, or with a mix of old and new tools. Said after
  // every install, also when nothing changed: a process may be left from an earlier update.
  if (!opts.uninstall && !failed) {
    out();
    out(`==> ${env.dryRun ? "AFTER THE REAL RUN, RESTART CLAUDE" : "RESTART CLAUDE NOW"}: Quit Claude with Cmd+Q and open it again. In the Code tab you can go on in the same session.`);
    out("    In Claude Code in Terminal, start a new session.");
    out("    Until then Claude keeps running the bridge it started before, with the old code. Closing the window is not enough.");
  }
  // An uninstall that didn't finish is not done, even when no step failed outright
  return failed || unfinished ? 1 : 0;
}

main().then((code) => { process.exitCode = code; }, (e) => { console.error(`Setup error: ${e && e.stack ? e.stack : e}`); process.exitCode = 1; });
