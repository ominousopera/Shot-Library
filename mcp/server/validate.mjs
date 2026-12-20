// Argument validation for the shot-library MCP tools: checks a tool call's arguments
// against the tool's own inputSchema before the handler runs. Covers the JSON Schema subset
// the tools use: one type (incl. "integer"), enum, minimum/maximum, minLength/maxLength, pattern,
// minItems/maxItems, items, properties, required, additionalProperties: false.
// A pattern error names what the value is and where it comes from (HINTS) instead of the regular
// expression, and an unknown parameter gets "did you mean …" when a known one is close (ALIASES or
// a one- or two-letter slip).
// Failures go back as a tool execution error (isError: true) so the model can correct the
// call (MCP 2025-11-25), not as a JSON-RPC protocol error. Node built-ins only.

const MAX_ERRORS = 5;

// What a value with a pattern must be, by the parameter's name (the last part of its path).
export const HINTS = {
  shot: "a shot id from a result line, e.g. 1a2b3c4d-120 (not a cell or line number)",
  to: "a shot id from a result line, e.g. 1a2b3c4d-120 (not a cell or line number)",
  shots: "a shot id from a result line, e.g. 1a2b3c4d-120 (not a cell or line number)",
  film: "a film id from shots_films: 8 characters 0-9 a-f, e.g. 1a2b3c4d (not a title)",
  not_film: "a film id from shots_films: 8 characters 0-9 a-f, e.g. 1a2b3c4d (not a title)",
  id: "a collection id from shots_collections: 8 lowercase letters and digits",
  clip: "an archive shot id from archive_search: 8 characters 0-9 a-f, e.g. 92218467",
  video: "a YouTube video id from youtube_search or youtube_frames: 11 characters (not a YouTube link), or a Vimeo link: vimeo.com/<number>",
  url: "a link to the photo's page that starts with https:// (or http://)",
  year: "a film year or range: 1982, 1970-1989, -1960 or 1990-",
  country: "a two-letter country code in capitals, e.g. US or DE (not a country name), or mixed, or unknown",
};
// Names people and models reach for, and the parameter meant.
const ALIASES = {
  exclude: "no", hide: "no", without: "no", not: "no", none: "no", only: "has", include: "has", with: "has", require: "has",
  rank: "prefer", boost: "prefer", first: "prefer", query: "q", text: "q", search: "q", phrasings: "queries",
  limit: "size", count: "size", n: "size", films: "film", film_id: "film", exclude_film: "not_film", not_films: "not_film",
  exclude_folder: "not_folder", not_folders: "not_folder", types: "type", film_type: "type", genre: "kind",
  years: "year", decade: "era", decades: "era", colour: "color", resolution: "res", min_duration: "min",
  max_duration: "max", shot_id: "shot", collection: "id", board: "id", caption: "note", label: "note", folder: "subfolder",
  sound: "audio", margin: "handles", sheets: "sheet", countries: "country", place: "country", location: "country",
  file: "path", track: "path", song: "path", music: "path", picked: "pick", use: "pick", select: "pick",
};
function editDistance(a, b) {
  const d = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    let prev = d[0];
    d[0] = i;
    for (let j = 1; j <= b.length; j++) {
      const t = d[j];
      d[j] = Math.min(d[j] + 1, d[j - 1] + 1, prev + (a[i - 1] === b[j - 1] ? 0 : 1));
      prev = t;
    }
  }
  return d[b.length];
}
// The known parameter an unknown name most likely means, or null.
function closest(key, allowed) {
  const k = String(key).toLowerCase();
  if (ALIASES[k] && allowed.includes(ALIASES[k])) return ALIASES[k];
  let best = null;
  let dist = 3;
  for (const a of allowed) {
    const n = editDistance(k, a);
    if (n < dist && n < Math.max(2, a.length - 1)) { best = a; dist = n; }
  }
  return best;
}
const lastName = (path) => String(path).replace(/\[\d+\]$/, "").split(".").pop();

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function typeOf(v) {
  if (v === null) return "null";
  if (Array.isArray(v)) return "array";
  if (typeof v === "number") return Number.isInteger(v) ? "integer" : "number";
  return typeof v;
}

function matchesType(v, type) {
  switch (type) {
    case "string": return typeof v === "string";
    case "number": return typeof v === "number" && Number.isFinite(v);
    case "integer": return typeof v === "number" && Number.isInteger(v);
    case "boolean": return typeof v === "boolean";
    case "object": return isPlainObject(v);
    case "array": return Array.isArray(v);
    default: return true; // unknown type keyword: do not block the call
  }
}

function show(v) {
  if (typeof v === "string") {
    const s = v.length > 40 ? `${v.slice(0, 40)}…` : v;
    return `string ${JSON.stringify(s)}`;
  }
  if (typeof v === "number" || typeof v === "boolean" || v === null) return `${typeOf(v)} ${String(v)}`;
  return typeOf(v);
}

function article(type) {
  return /^[aeiou]/.test(type) ? `an ${type}` : `a ${type}`;
}

function listEnum(values) {
  return values.map((x) => (typeof x === "string" ? x : JSON.stringify(x))).join(", ");
}

function join(path, key) {
  if (typeof key === "number") return `${path || "arguments"}[${key}]`;
  return path ? `${path}.${key}` : key;
}

// Returns a list of "<path> <problem>" strings (empty when the value is valid).
function validate(schema, value, path = "", errors = []) {
  if (!schema || typeof schema !== "object" || errors.length >= MAX_ERRORS) return errors;
  const where = path || "arguments";
  const push = (problem) => { if (errors.length < MAX_ERRORS) errors.push(`${where} ${problem}`); };

  if (schema.type !== undefined && !matchesType(value, schema.type)) {
    push(`must be ${article(schema.type)} (got ${show(value)})`);
    return errors; // the other keywords assume the right type
  }
  if (Array.isArray(schema.enum) && !schema.enum.some((e) => e === value)) {
    push(`must be one of ${listEnum(schema.enum)} (got ${show(value)})`);
  }
  if (typeof value === "number") {
    if (typeof schema.minimum === "number" && value < schema.minimum) push(`must be >= ${schema.minimum} (got ${value})`);
    if (typeof schema.maximum === "number" && value > schema.maximum) push(`must be <= ${schema.maximum} (got ${value})`);
  }
  if (typeof value === "string") {
    const len = [...value].length; // code points, as JSON Schema counts
    if (typeof schema.minLength === "number" && len < schema.minLength) push(`must be at least ${schema.minLength} character(s) long (got ${len})`);
    if (typeof schema.maxLength === "number" && len > schema.maxLength) push(`must be at most ${schema.maxLength} characters long (got ${len})`);
    if (typeof schema.pattern === "string") {
      let re = null;
      try { re = new RegExp(schema.pattern, "u"); } catch { re = null; }
      const hint = HINTS[lastName(where)];
      if (re && !re.test(value)) push(hint ? `must be ${hint} (got ${show(value)})` : `must match ${schema.pattern} (got ${show(value)})`);
    }
  }
  if (Array.isArray(value)) {
    if (typeof schema.minItems === "number" && value.length < schema.minItems) push(`must have at least ${schema.minItems} item(s) (got ${value.length})`);
    if (typeof schema.maxItems === "number" && value.length > schema.maxItems) push(`must have at most ${schema.maxItems} items (got ${value.length})`);
    if (schema.items && typeof schema.items === "object") {
      for (let i = 0; i < value.length && errors.length < MAX_ERRORS; i++) validate(schema.items, value[i], join(path, i), errors);
    }
  }
  if (isPlainObject(value)) {
    const props = isPlainObject(schema.properties) ? schema.properties : {};
    for (const key of Array.isArray(schema.required) ? schema.required : []) {
      if (value[key] === undefined) push(`needs \`${key}\``);
    }
    for (const key of Object.keys(value)) {
      if (errors.length >= MAX_ERRORS) break;
      if (value[key] === undefined) continue;
      // null on an optional parameter means "not given".
      if (value[key] === null && Object.prototype.hasOwnProperty.call(props, key) && !(Array.isArray(schema.required) && schema.required.includes(key))) continue;
      if (Object.prototype.hasOwnProperty.call(props, key)) {
        validate(props[key], value[key], join(path, key), errors);
      } else if (schema.additionalProperties === false) {
        const allowed = Object.keys(props);
        const near = closest(key, allowed);
        errors.push(`${join(path, key)} is not a known parameter${near ? `; did you mean ${near}?` : ""} ` +
          `(${allowed.length ? `known: ${allowed.join(", ")}` : "this tool takes no parameters"})`);
      }
    }
  }
  return errors;
}

// null when the arguments fit the tool's inputSchema, else the error text for the model.
export function validateToolArgs(toolName, schema, args) {
  const errors = validate(schema, args);
  if (!errors.length) return null;
  return `Invalid arguments for ${toolName}: ${errors.join("; ")}. Fix the arguments and call ${toolName} again (its inputSchema lists the parameters).`;
}
