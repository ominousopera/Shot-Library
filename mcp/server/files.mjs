// The only place where the bridge writes files: the export folder from the settings.
// The model may choose a subfolder name only (one level, letters, digits, space, - and _),
// never a path. Nothing is overwritten: a file is written to a hidden .part file and then
// linked to its name, which fails if the name is taken. Symbolic links inside the export
// folder are refused. The .part files being written are listed and removed on exit (removeOpenParts,
// called by index.mjs on end of input and on signals); the ones a crash left behind go later: the
// bridge's own .part files older than a day are removed from a folder before it writes there.
// Node built-ins only.

import fs from "node:fs";
import fsp from "node:fs/promises";
import path from "node:path";
import crypto from "node:crypto";

export class FileError extends Error {}

// What the model hears when the disk or macOS refuses a write in the export folder.
export function diskTrouble(code) {
  if (code === "ENOSPC" || code === "EDQUOT") return "The disk with the export folder is full, so nothing was saved. Ask the user to free space, then call again.";
  return `The bridge cannot write to the export folder (${code}), so nothing was saved. Ask the user to check that its disk is connected and not read-only and ` +
    "that Claude may use it (System Settings, Privacy & Security, Files & Folders), or to set another folder: sh mcp/setup.sh --export-dir \"<folder>\" in the project folder.";
}

const SUBFOLDER_RE = /^[\p{L}\p{N}](?:[\p{L}\p{N} _-]{0,62}[\p{L}\p{N}_-])?$/u;
// .mov: shots cut by the service; .mp4: Moving Image Archive files as the archive has them.
const FILENAME_RE = { mov: /^[A-Za-z0-9_-]{1,150}\.mov$/, mp4: /^[A-Za-z0-9_-]{1,150}\.mp4$/ };
const VIDEO_EXT = /\.(mov|mp4)$/;

// "" means the export folder itself.
export function checkSubfolder(value) {
  if (value === undefined || value === null) return "";
  if (typeof value !== "string") throw new FileError("subfolder must be a string.");
  const s = value.normalize("NFC").trim();
  if (!s) return "";
  if (!SUBFOLDER_RE.test(s)) {
    throw new FileError(`subfolder "${s.slice(0, 70)}" is not allowed: one folder name, up to 64 letters, digits, spaces, - or _ ` +
      "(no slashes, dots or paths). Example: Spring_spot");
  }
  return s;
}

export function checkFilename(value, ext = "mov") {
  if (typeof value !== "string" || !FILENAME_RE[ext].test(value)) {
    throw new FileError(`The service gave a file name the bridge does not accept (only Latin letters, digits, - and _ with .${ext}).`);
  }
  return value;
}

async function lstatOrNull(p) {
  try { return await fsp.lstat(p); } catch (e) { if (e.code === "ENOENT") return null; throw e; }
}

// Makes sure the export folder (and the subfolder) exist and are real folders inside it.
// The export folder itself is created only when its parent exists: an unplugged disk is an error,
// not a new empty folder in its place.
export async function prepareDir(exportDir, sub) {
  let st;
  try { st = await fsp.stat(exportDir); } catch (e) { if (e.code !== "ENOENT") throw new FileError(`Export folder ${exportDir}: ${e.message}`); }
  if (!st) {
    const parent = path.dirname(exportDir);
    if (!(await lstatOrNull(parent))) {
      throw new FileError(`The export folder ${exportDir} cannot be created: ${parent} does not exist (an external disk not connected?). ` +
        "Ask the user to connect it or set another folder: sh mcp/setup.sh --export-dir \"<folder>\" in the project folder.");
    }
    await fsp.mkdir(exportDir, { mode: 0o755 });
  } else if (!st.isDirectory()) {
    throw new FileError(`The export folder ${exportDir} is not a folder.`);
  }
  const base = await fsp.realpath(exportDir);
  if (!sub) return base;
  const dir = path.join(base, sub);
  const ls = await lstatOrNull(dir);
  if (ls && ls.isSymbolicLink()) throw new FileError(`${dir} is a symbolic link; the bridge writes only into real folders.`);
  if (ls && !ls.isDirectory()) throw new FileError(`${dir} exists and is not a folder.`);
  if (!ls) {
    // Two downloads into a new subfolder at once: the second finds it made by the first.
    try { await fsp.mkdir(dir, { mode: 0o755 }); } catch (e) { if (e.code !== "EEXIST") throw e; }
    const again = await lstatOrNull(dir);
    if (!again || again.isSymbolicLink() || !again.isDirectory()) throw new FileError(`${dir} is not a real folder.`);
  }
  const real = await fsp.realpath(dir);
  if (path.dirname(real) !== base) throw new FileError(`${dir} is outside the export folder.`);
  return real;
}

export function freeBytes(dir) {
  try {
    const s = fs.statfsSync(dir);
    return Number(s.bavail) * Number(s.bsize);
  } catch {
    return null;
  }
}

// Picks the final name: the server's name, or name_2.mov ... when a different file has it.
// Returns { file, existing } where existing means the same file (same size) is already there.
export async function pickName(dir, filename, expectedBytes) {
  const ext = (VIDEO_EXT.exec(filename) || [".mov"])[0];
  const stem = filename.replace(VIDEO_EXT, "");
  for (let i = 1; i <= 99; i++) {
    const name = i === 1 ? filename : `${stem}_${i}${ext}`;
    const file = path.join(dir, name);
    const st = await lstatOrNull(file);
    if (!st) return { file, existing: false };
    if (st.isFile() && !st.isSymbolicLink() && expectedBytes && st.size === expectedBytes) return { file, existing: true };
  }
  throw new FileError(`Too many files named like ${filename} in ${dir}.`);
}

// .part files being written now: removed by removeOpenParts() when the bridge exits mid-download.
const openParts = new Set();
const PART_RE = /^\.[A-Za-z0-9_-]{1,150}\.(mov|mp4)\.[0-9a-f]{8}\.part$/;
const PART_MAX_AGE_MS = 24 * 3600 * 1000;

export function removeOpenParts() {
  for (const p of openParts) { try { fs.unlinkSync(p); } catch { /* already gone */ } }
  openParts.clear();
}

// Leftovers of an earlier bridge that was killed without a chance to clean up (power cut, kill -9):
// only names of the bridge's own pattern, only files, only older than a day.
async function removeStaleParts(dir) {
  let names = [];
  try { names = await fsp.readdir(dir); } catch { return; }
  for (const n of names) {
    if (!PART_RE.test(n)) continue;
    const p = path.join(dir, n);
    if (openParts.has(p)) continue;
    const st = await lstatOrNull(p);
    if (st && st.isFile() && Date.now() - st.mtimeMs > PART_MAX_AGE_MS) await fsp.unlink(p).catch(() => {});
  }
}

// Writes through a hidden .part file; `fill(stream)` must end the stream. Never overwrites `file`.
export async function writeNew(file, fill) {
  const dir = path.dirname(file);
  await removeStaleParts(dir);
  const part = path.join(dir, `.${path.basename(file)}.${crypto.randomBytes(4).toString("hex")}.part`);
  const fh = await fsp.open(part, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_NOFOLLOW, 0o644);
  openParts.add(part);
  // flush: the data reaches the disk before the stream closes the file (and before the link below).
  const stream = fh.createWriteStream({ flush: true });
  const closed = new Promise((resolve) => stream.once("close", resolve));
  let linked = false;
  try {
    const result = await fill(stream);
    if (!stream.writableFinished) stream.end();
    await closed;
    try {
      await fsp.link(part, file);
    } catch (e) {
      // A disk without hard links (exFAT, some network shares): a look first, then a rename.
      if (e.code === "EEXIST" || await lstatOrNull(file)) throw new FileError(`${file} appeared while downloading; nothing overwritten. Call the tool again.`);
      await fsp.rename(part, file);
    }
    linked = true;
    return result;
  } finally {
    if (!linked) { stream.destroy(); await closed; }
    await fsp.unlink(part).catch(() => {});
    openParts.delete(part);
  }
}

// A small JSON file next to the shot: where it came from. Not overwritten either.
export async function writeProvenance(videoFile, data) {
  const file = videoFile.replace(VIDEO_EXT, ".json");
  try {
    await fsp.writeFile(file, `${JSON.stringify(data, null, 2)}\n`, { flag: "wx", mode: 0o644 });
    return file;
  } catch (e) {
    if (e.code === "EEXIST") return file;
    throw e;
  }
}
