// The Download tab: a video downloader by link on top of yt-dlp (server/downloader.py).
// Address: /?view=download. The box takes one link or many (one per line or separated by spaces, up to 30).
// The server splits the text into links (/api/download/links), then the tab fetches the details of each
// one in turn (/api/download/probe; the server keeps the pause between probes of the same site). Links Claude put
// into the tab's list come into the box unchecked when the tab opens; only Enter checks them (dlTakePending).
// One link gives a large card: thumbnail, the "For editing", "Best quality" (only when it is better than
// H.264) and "Audio only" tiles, height, section with chapters, folder, "Download". When "Best quality" needs
// conversion, a "Convert to" choice appears under the tiles: H.264 (the default) or ProRes 422. Several links give
// rows, each showing what it will produce or an error, with a shared option and height that a row can override, a
// section per row and one button for all. Below are the queue and history as cards, and at the bottom a line when
// yt-dlp or ffmpeg is missing. The yt-dlp version and its update are in the Settings tab (web/settings.js).
// Only the link text, the probe id, option, height, audio format, section, folder and the conversion target
// (h264 or prores) go to the server.
// Video and chapter titles are third-party text: textContent only, no markup.
// This file loads before app.js and uses its shared functions (el, t, api, go, ...) only when its own functions run.
'use strict';

// on: whether the tab exists (the download field in /api/health); info: tab details, fetched when it opens.
const DL = {
  on: false, info: null, rows: [], parseSeq: 0, working: false, notes: null, claude: [],
  preset: 'edit', height: 0, af: 'wav', target: 'h264', folder: null,
  list: { active: [], history: [] }, timer: 0, choosing: false, starting: false,
};
const DL_PRESETS = ['edit', 'best', 'audio'];
const DL_HEIGHTS = [0, 2160, 1440, 1080, 720];
const DL_TARGETS = ['h264', 'prores'];     // what "Best quality" converts VP9, AV1 and others to
const ICON_LINK = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M6.5 9.5 9.5 6.5M7 4.5l1.3-1.3a2.6 2.6 0 0 1 3.7 3.7L10.7 8.2M9 11.5l-1.3 1.3a2.6 2.6 0 0 1-3.7-3.7l1.3-1.3"/></svg>';
const ICON_X = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>';
const ICON_FINDER = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 4.5h4l1.2 1.5H14v6.5H2z"/></svg>';
const ICON_AGAIN = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M13 8a5 5 0 1 1-1.5-3.6M13 2.5v2.5h-2.5"/></svg>';
const ICON_GEAR = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 5h10M3 11h10M6 3v4M10 9v4"/></svg>';

const dlStore = {
  get() { try { return JSON.parse(store.get('dl') || '{}'); } catch { return {}; } },
  set(v) { store.set('dl', JSON.stringify({ ...dlStore.get(), ...v })); },
};

function bytes(n) {
  if (!n) return '';
  if (n >= 1e9) return `${num(n / 1e9, n >= 1e10 ? 0 : 1)} ${t('dl_gb')}`;
  return `${num(Math.max(1, n / 1e6), 0)} ${t('dl_mb')}`;
}
const approx = (n) => (n ? `≈ ${bytes(n)}` : '');

function minutes(sec) {
  if (sec < 60) return t('dl_secs', { n: Math.max(1, Math.round(sec)) });
  return t('dl_mins', { n: Math.round(sec / 60) });
}

const CODEC_NAME = { h264: 'H.264', hevc: 'HEVC', vp9: 'VP9', av1: 'AV1', prores: 'ProRes 422', pcm: 'WAV', aac: 'AAC', '': 'MP4', other: '' };
const heightName = (h) => (h === 2160 ? '4K' : h ? `${h}p` : t('dl_best'));
const fpsText = (f) => `${num(f, f % 1 ? 2 : 0)} ${t('fps')}`;

// --- row: one link ---------------------------------------------------------------------------------
// row: {key, url | text, state: held|wait|checking|ready|error|dup|queued, probe, error, preset, height,
//       from, to, open, force, jobs}. preset and height null mean the shared values. held: a link Claude put into the
//       box, not checked until the person presses Enter.

const single = () => DL.rows.length === 1 ? DL.rows[0] : null;

// The option and height of a row that will go into the download. There is no "Best quality" tile when the file
// would be the same as with "For editing": then "For editing" is used; without H.264, "Best quality".
function dlEff(r) {
  const p = r.probe;
  const height = r.height ?? DL.height;
  let preset = r.preset ?? DL.preset;
  if (!p || preset === 'audio') return { preset, height: preset === 'audio' ? 0 : height };
  const h = String(height);
  if (preset === 'best' && !p.plans.best[h]) preset = 'edit';
  if (preset === 'edit' && !p.plans.edit[h] && p.plans.best[h]) preset = 'best';
  return { preset, height };
}

// The "Best quality" plan for the conversion target: the plan itself is ProRes 422, and the H.264 plan sits in it
// under the h264 key. A video may have no H.264 target (the frame is larger than 4K): then ProRes stays.
const dlPick = (pl, target = DL.target) => (pl && pl.convert && target === 'h264' && pl.h264 ? pl.h264 : pl);

function dlPlanOf(r, eff = dlEff(r)) {
  const p = r.probe;
  if (!p) return null;
  if (eff.preset === 'audio') return p.plans.audio[DL.af];
  const pl = p.plans[eff.preset][String(eff.height)];
  return eff.preset === 'best' ? dlPick(pl) : pl;
}

// What goes to the server as convert_to: the plan's target, or the shared choice when the details say no
// conversion is needed (the server decides from the downloaded file and may convert it after all).
const dlTarget = (pl) => (pl && pl.convert && pl.target ? pl.target : DL.target);

// The row's section: {bad} on an error, otherwise {lo, hi, seconds}; the whole video has lo and hi null.
function dlSec(r) {
  const read = (v) => {
    v = String(v || '').trim().replace(',', '.');
    if (!v) return null;
    if (!/^(\d+:)?\d{1,2}(:\d{1,2})?(\.\d+)?$|^\d+(\.\d+)?$/.test(v)) return NaN;
    const parts = v.split(':');
    if (parts.length > 1 && parts.slice(1).some((x) => parseFloat(x) >= 60)) return NaN;
    return parts.reduce((s, x) => s * 60 + parseFloat(x), 0);
  };
  const a = read(r.from);
  const b = read(r.to);
  const dur = r.probe && r.probe.duration;
  if (a == null && b == null) return { lo: null, hi: null, seconds: null };
  if (Number.isNaN(a) || Number.isNaN(b)) return { bad: true };
  const lo = a ?? 0;
  const hi = b ?? dur;
  if (hi == null || hi - lo < 1 || (dur && hi > dur + 0.5)) return { bad: true };
  if (lo <= 0 && dur && hi >= dur - 0.5) return { lo: null, hi: null, seconds: null };
  return { lo, hi, seconds: hi - lo };
}

function dlShare(r) {
  const sec = dlSec(r);
  return sec.seconds && r.probe && r.probe.duration ? sec.seconds / r.probe.duration : 1;
}

// What will come out, in one line: "3840×2160 · AV1 → H.264 · 60 fps · ≈ 88 MB".
function planLine(pl, share = 1) {
  if (!pl) return '';
  const size = pl.size ? pl.size * share : null;
  if (pl.kind === 'audio') return [CODEC_NAME[pl.codec], approx(size)].filter(Boolean).join(' · ');
  // The site didn't name the codec (archive.org): at least the file format shows
  const name = (c) => (c === '' ? String(pl.ext || '?').toUpperCase() : CODEC_NAME[c] || c);
  const codec = pl.convert ? `${name(pl.source_codec)} → ${CODEC_NAME[pl.codec]}` : name(pl.codec);
  const parts = [`${pl.w}×${pl.h}`, codec];
  if (pl.fps) parts.push(fpsText(pl.fps));
  if (pl.hdr) parts.push('HDR → SDR');      // HDR always comes out as ordinary video
  if (size) parts.push(approx(size));
  return parts.join(' · ');
}

// How much space a row needs: the final file and, with conversion, the downloaded source.
const dlNeed = (pl, share) => (pl ? ((pl.size || 0) + (pl.source_size || 0)) * share : 0);

// An already downloaded file with the same option, height and section (the server sends them in the details;
// the tab adds what was downloaded in this window itself).
function dlDone(r) {
  const p = r.probe;
  if (!p || !p.done || !p.done.length) return null;
  const eff = dlEff(r);
  const sec = dlSec(r);
  if (sec.bad) return null;
  const near = (x, y) => (x == null && y == null) || (x != null && y != null && Math.abs(x - y) < 0.01);
  const pl = dlPlanOf(r, eff);
  return p.done.find((d) => d.preset === eff.preset
    && (eff.preset === 'audio' ? d.audio_format === DL.af : d.heights.includes(eff.height))
    // an H.264 file and a ProRes file are different: "already downloaded" only for the same target
    && (eff.preset !== 'best' || !pl || !pl.convert || (d.convert_to || 'prores') === pl.target)
    && near(d.start, sec.lo) && near(d.end, sec.hi)) || null;
}

// --- links: box text -> rows -----------------------------------------------------------------------

const urlBox = () => $('d-url');

function dlGrow() {
  const u = urlBox();
  u.style.height = 'auto';
  const multi = u.value.trim().split(/\s+/).length > 1 || u.value.includes('\n');
  $('d-url-field').classList.toggle('multi', multi);
  u.style.height = `${Math.min(u.scrollHeight, 220)}px`;
  $('d-clear').hidden = !u.value;
}

// The site of a link without "www.", or '' for text that isn't a link
const dlSite = (url) => { try { return new URL(url).hostname.toLowerCase().replace(/^www\./, ''); } catch { return ''; } };
// A link that stands for one of Claude's links: the link itself, the link with typed or pasted text glued to its
// end, or another link on its site (the person deleted the end of Claude's link with Backspace). Such a link waits
// for Enter, so the site gets no request the person didn't ask for.
const dlOfClaude = (url, u) => url.startsWith(u) || (!!dlSite(url) && dlSite(url) === dlSite(u));
const dlFromClaude = (url) => DL.claude.some((u) => dlOfClaude(url, u));

// again: the person pressed Enter. Only Enter checks Claude's links; any other parse (typing, pasting) leaves
// those still in the box waiting, glued text included. A link of Claude's stays waiting while a
// link in the box, as the server reads it, stands for it: a quote or a bracket typed in front is not part of a link.
async function dlParse(again = false) {
  const text = urlBox().value;
  const seq = ++DL.parseSeq;
  if (again) dlClaudeLine([]);
  if (!text.trim()) { dlClear(false); return; }
  let r;
  try {
    r = await api('/api/download/links', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }) });
  } catch (err) { if (seq === DL.parseSeq) showAlert(err.message, 'd-alert'); return; }
  if (seq !== DL.parseSeq) return;
  if (!again) dlClaudeLine(DL.claude.filter((u) => r.items.some((it) => it.url && dlOfClaude(it.url, u))));
  showAlert('', 'd-alert');
  const old = new Map(DL.rows.map((x) => [x.key, x]));
  DL.rows = r.items.map((it) => {
    const key = it.key || `bad:${it.text}`;
    const was = old.get(key);
    if (was) {
      // Enter checks Claude's links and again the links whose details failed to load
      if (again && (was.state === 'held' || (was.state === 'error' && was.url))) Object.assign(was, { state: 'wait', error: null });
      return was;
    }
    if (it.error) return { key, text: it.text, state: 'error', error: it.message };
    return { key, url: it.url, state: !again && dlFromClaude(it.url) ? 'held' : 'wait', probe: null, error: null,
      preset: null, height: null, from: '', to: '', open: false, force: false, jobs: [] };
  });
  DL.notes = { over: r.over, dups: r.dups, none: !r.items.length };
  dlRender();
  dlWork();
}

// Row details one at a time: the site sees an ordinary visitor, not a burst of 30 requests. Held rows wait for Enter.
async function dlWork() {
  if (DL.working) return;
  DL.working = true;
  try {
    for (;;) {
      const r = DL.rows.find((x) => x.state === 'wait');
      if (!r) break;
      r.state = 'checking';
      dlRender();
      try {
        const p = await api('/api/download/probe', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: r.url }) });
        r.probe = p;
        const twin = DL.rows.find((x) => x !== r && x.probe && x.probe.key === p.key && x.state !== 'dup');
        r.state = twin && DL.rows.indexOf(twin) < DL.rows.indexOf(r) ? 'dup' : 'ready';
      } catch (err) {
        r.state = 'error';
        r.error = err.message;
      }
      if (DL.rows.includes(r)) dlRender();
    }
  } finally { DL.working = false; }
}

function dlClear(empty = true) {
  DL.parseSeq++;
  DL.rows = []; DL.notes = null;
  dlClaudeLine([]);
  if (empty) urlBox().value = '';
  dlGrow();
  showAlert('', 'd-alert');
  dlRender();
}

function dlRemove(r) {
  DL.rows = DL.rows.filter((x) => x !== r);
  // A removed row that stands for a link of Claude's (the link, text glued to it, a link on its site) stops that
  // link waiting, unless another row still holds the link; Claude's other links still waiting stay in the box
  if (r.url) {
    const rest = DL.rows.map((x) => x.url).filter(Boolean);
    dlClaudeLine(DL.claude.filter((u) => !dlOfClaude(r.url, u) || rest.some((x) => x.startsWith(u))));
  }
  const lines = DL.rows.map((x) => x.url || x.text);
  urlBox().value = [...lines, ...DL.claude.filter((u) => !lines.some((l) => l.startsWith(u)))].join('\n');
  dlGrow();
  if (r.state !== 'dup' && r.probe) {
    // a row that repeats this video becomes a normal one, whatever the removed row was doing (ready, queued, failed)
    const twin = DL.rows.find((x) => x.state === 'dup' && x.probe && x.probe.key === r.probe.key);
    if (twin) twin.state = 'ready';
  }
  dlRender();
}

// --- overall view -----------------------------------------------------------------------------------

// The line under the box while the tab has nothing to show: no links, no queue, no history
function dlEmptyLine() {
  $('d-hint').hidden = !!(DL.rows.length || DL.claude.length || DL.list.active.length || DL.list.history.length);
}

// The line above the box while Claude's links wait there unchecked: it goes once the box is checked or cleared
function dlClaudeLine(links) {
  DL.claude = links;
  $('d-claude').hidden = !links.length;
  dlEmptyLine();
}

function dlRender() {
  dlEmptyLine();
  const one = single();
  // One row is left: its own option and height from the batch become the shared ones. The card's tiles and
  // height change the shared values, so the download gets what is on screen.
  if (one && (one.preset != null || one.height != null)) {
    if (one.preset != null) DL.preset = one.preset;
    if (one.height != null) DL.height = one.height;
    one.preset = null; one.height = null;
  }
  const card = one && one.state === 'ready' ? one : null;
  const multi = DL.rows.length > 1;
  $('d-wait').hidden = !(one && (one.state === 'checking' || one.state === 'wait'));
  // A redraw doesn't clear a button error (Download, Choose…, Download again): a new parse of the box
  // or a successful action clears it
  if (one && one.state === 'error') showAlert(one.error, 'd-alert');
  $('d-card').hidden = !card;
  $('d-batch').hidden = !multi;
  const notes = $('d-notes');
  const n = DL.notes;
  const lines = [];
  if (n && n.none && urlBox().value.trim()) lines.push(t('dl_no_links'));
  if (n && n.over) lines.push(t('dl_over', { max: (DL.info && DL.info.max_links) || 30, n: n.over }));
  if (n && n.dups) lines.push(t('dl_dups', { n: n.dups }));
  notes.textContent = lines.join(' ');
  notes.hidden = !lines.length;
  // The folder and the button live where the work is now: in the card or under the rows
  const home = card ? $('d-card') : $('d-batch');
  if (card || multi) {
    (card ? $('d-opts') : $('d-bopts')).append($('d-folder-row'));
    home.append($('d-go-row'));
  }
  if (card) dlRenderCard(card);
  if (multi) dlRenderBatch();
}

// --- one link: card ---------------------------------------------------------------------------------

function dlRenderCard(r) {
  const p = r.probe;
  const img = $('d-thumb');
  if (p.thumb) { img.src = p.thumb; img.hidden = false; } else { img.removeAttribute('src'); img.hidden = true; }
  $('d-title').textContent = p.title;
  $('d-sub').textContent = [p.author, p.site, p.duration ? hms(p.duration) : ''].filter(Boolean).join(' · ');
  const note = $('d-note');
  note.hidden = !p.note;
  if (p.note) note.textContent = dlPlaylist(p.note);
  $('d-to').placeholder = p.duration ? hms(p.duration) : t('dl_end');
  for (const [id, k] of [['d-from', 'from'], ['d-to', 'to']]) if (document.activeElement !== $(id)) $(id).value = r[k];
  dlRenderOptions(r);
}

// A link to a playlist: only its first video is downloaded. Some playlists come without a name.
const dlPlaylist = (note) => (note.playlist ? t('dl_playlist', { name: note.playlist, n: note.count ?? '?' })
  : t('dl_playlist_unnamed', { n: note.count ?? '?' }));

function dlTile(r, k, eff) {
  const p = r.probe;
  const h = String(r.height ?? DL.height);
  const pl = k === 'audio' ? p.plans.audio[DL.af] : k === 'best' ? dlPick(p.plans.best[h]) : p.plans[k][h];
  const share = dlShare(r);
  let sub;
  // For editing gives H.264 (ProRes above the H.264 frame limit): another codec is converted, and then its line
  // says so, like Best quality's
  const about = () => t('dl_convert_about', { codec: CODEC_NAME[pl.codec], time: minutes((pl.convert_seconds || 0) * share) });
  // No H.264 at the chosen height: another height may still have it
  if (k === 'edit') sub = !pl ? t(h === '0' ? 'dl_no_h264_tile' : 'dl_no_h264_height') : pl.convert ? about() : t('dl_preset_edit_sub');
  else if (k === 'best') sub = pl.convert ? about() : t('dl_no_convert');
  else sub = t('dl_preset_audio_sub');
  const b = el('button', { type: 'button', class: 'd-tile', 'aria-pressed': String(eff.preset === k), 'data-preset': k,
    disabled: !pl },
    el('span', { class: 'd-tile-name', text: t(`dl_preset_${k}`) }),
    el('span', { class: 'd-tile-sub', text: sub }),
    el('span', { class: 'd-tile-plan', text: pl ? planLine(pl, share) : '' }));
  b.addEventListener('click', () => { DL.preset = k; dlStore.set({ preset: k }); dlRender(); });
  return b;
}

// Toggle buttons that keep focus: a redraw must not take focus away from the button
function segButtons(box, items, attr) {
  const f = box.contains(document.activeElement) ? document.activeElement.getAttribute(attr) : null;
  box.replaceChildren(...items);
  if (f != null) { const back = box.querySelector(`[${attr}="${f}"]`); if (back) back.focus({ preventScroll: true }); }
}

function heightSeg(box, cur, max, onPick) {
  segButtons(box, DL_HEIGHTS.map((h) => {
    const b = el('button', { type: 'button', 'aria-pressed': String(cur === h), 'data-h': h,
      disabled: !!(h && max && h > max), text: heightName(h) });
    b.addEventListener('click', () => onPick(h));
    return b;
  }), 'data-h');
}

function afSeg(box) {
  segButtons(box, ['wav', 'm4a'].map((f) => {
    const b = el('button', { type: 'button', 'aria-pressed': String(DL.af === f), 'data-af': f, text: f.toUpperCase() });
    b.addEventListener('click', () => { DL.af = f; dlStore.set({ af: f }); dlRender(); });
    return b;
  }), 'data-af');
}

// "Convert to": H.264 or ProRes 422. The row shows only when "Best quality" is chosen, it needs conversion and
// the video has both targets. plans are the best (ProRes) plans of the videos the choice applies to.
function convRow(row, box, hint, plans) {
  row.hidden = !plans.length;
  if (!plans.length) return;
  segButtons(box, DL_TARGETS.map((k) => {
    const b = el('button', { type: 'button', 'aria-pressed': String(DL.target === k), 'data-conv': k, text: CODEC_NAME[k] });
    b.addEventListener('click', () => { DL.target = k; dlStore.set({ target: k }); dlRender(); });
    return b;
  }), 'data-conv');
  hint.textContent = t('dl_convert_hint');
}

// The row's best plan if the target choice applies to it: "Best quality" is chosen, conversion is needed, H.264 exists
function dlConvPlan(r) {
  if (!r.probe || r.state !== 'ready') return null;
  const eff = dlEff(r);
  const pl = eff.preset === 'best' ? r.probe.plans.best[String(eff.height)] : null;
  return pl && pl.convert && pl.h264 ? pl : null;
}

// The video's chapters as buttons: a click sets the row's section start and end, a second click on the same
// chapter clears them.
function chapterButtons(r, onPick) {
  const p = r.probe;
  if (!p.chapters || !p.chapters.length) return null;
  const sec = dlSec(r);
  const near = (x, y) => x != null && Math.abs(x - y) < 0.5;
  return el('div', { class: 'd-chapters', role: 'group', 'aria-label': t('dl_chapters') },
    ...p.chapters.map((c, i) => {
      const on = (near(sec.lo, c.start) || (sec.lo == null && c.start < 0.5 && sec.hi != null))
        && (near(sec.hi, c.end) || (sec.hi == null && p.duration && Math.abs(c.end - p.duration) < 0.5 && sec.lo != null));
      const b = el('button', { type: 'button', class: 'd-chap', 'aria-pressed': String(on), 'data-c': i },
        el('span', { class: 'd-chap-t', text: hms(c.start) }), el('span', { text: c.title || t('dl_chapter_n', { n: i + 1 }) }));
      b.addEventListener('click', () => {
        if (on) { r.from = ''; r.to = ''; } else { r.from = hms(c.start); r.to = hms(c.end); }
        onPick();
      });
      return b;
    }));
}

function dlRenderOptions(r) {
  const p = r.probe;
  const eff = dlEff(r);
  const tiles = ['edit', ...(p.plans.best[String(DL.height)] ? ['best'] : []), 'audio'].map((k) => dlTile(r, k, eff));
  segButtons($('d-presets'), tiles, 'data-preset');
  $('d-presets').dataset.n = tiles.length;
  const audio = eff.preset === 'audio';
  $('d-height-row').hidden = audio;
  $('d-af-row').hidden = !audio;
  heightSeg($('d-height'), DL.height, p.max, (h) => { DL.height = h; dlRender(); });
  afSeg($('d-af'));
  convRow($('d-conv-row'), $('d-conv'), $('d-conv-hint'), [dlConvPlan(r)].filter(Boolean));
  const ch = chapterButtons(r, () => dlRender());
  const chBox = $('d-chapters-row');
  chBox.hidden = !ch;
  if (ch) {
    const f = document.activeElement && document.activeElement.closest('.d-chap');
    const fi = f ? f.dataset.c : null;
    chBox.querySelector('.d-chapters-box').replaceChildren(ch);
    if (fi != null) { const back = ch.querySelector(`[data-c="${fi}"]`); if (back) back.focus({ preventScroll: true }); }
  }
  dlRenderGo();
}

// --- several links: rows ---------------------------------------------------------------------------

function dlRenderBatch() {
  const ready = DL.rows.filter((r) => r.probe);
  const max = Math.max(0, ...ready.map((r) => r.probe.max || 0)) || null;
  segButtons($('d-bpreset'), DL_PRESETS.map((k) => {
    const b = el('button', { type: 'button', 'aria-pressed': String(DL.preset === k), 'data-preset': k, text: t(`dl_preset_${k}`) });
    b.addEventListener('click', () => { DL.preset = k; dlStore.set({ preset: k }); dlRender(); });
    return b;
  }), 'data-preset');
  $('d-bheight-row').hidden = DL.preset === 'audio';
  $('d-baf-row').hidden = DL.preset !== 'audio';
  heightSeg($('d-bheight'), DL.height, max, (h) => { DL.height = h; dlRender(); });
  afSeg($('d-baf'));
  convRow($('d-bconv-row'), $('d-bconv'), $('d-bconv-hint'), DL.rows.map(dlConvPlan).filter(Boolean));
  const box = $('d-rows');
  const f = document.activeElement;
  const fRow = box.contains(f) ? f.closest('.d-line') : null;
  const fKey = fRow ? fRow.dataset.key : null;
  const fSel = fRow ? dlFocusSel(f) : null;
  box.replaceChildren(...DL.rows.map(dlLine));
  if (fKey != null) {
    const row = [...box.children].find((x) => x.dataset.key === fKey);
    const back = row && fSel && row.querySelector(fSel);
    if (back) { back.focus({ preventScroll: true }); if (back.tagName === 'INPUT') back.setSelectionRange(back.value.length, back.value.length); }
  }
  dlRenderGo();
}

function dlFocusSel(e) {
  for (const a of ['data-act', 'data-preset', 'data-h', 'data-c', 'data-time']) {
    if (e.hasAttribute(a)) return `[${a}="${e.getAttribute(a)}"]`;
  }
  return null;
}

function dlLine(r) {
  const thumb = el('div', { class: 'frame d-lthumb' });
  const p = r.probe;
  // The row's picture survives redraws: otherwise it flickers on every typed character
  if (p && p.thumb) thumb.append(r.img || (r.img = el('img', { src: p.thumb, alt: '', decoding: 'async', draggable: 'false' })));
  const body = el('div', { class: 'd-lbody' });
  const btns = el('div', { class: 'd-cbtns' });
  const state = el('div', { class: 'd-cstate' });
  if (!p) {
    body.append(el('div', { class: 'd-ltitle', text: r.url || r.text, title: r.url || r.text }));
    if (r.state === 'error') state.append(el('span', { class: 'd-err', text: r.error }));
    else state.append(el('span', { class: r.state === 'checking' ? 'd-busy' : 'faint',
      text: t(r.state === 'checking' ? 'dl_checking' : r.state === 'held' ? 'dl_held' : 'dl_waiting') }));
    body.append(state);
  } else {
    body.append(el('div', { class: 'd-ltitle', text: p.title, title: p.title }),
      el('div', { class: 'd-csub', text: [p.author, p.site, p.duration ? hms(p.duration) : ''].filter(Boolean).join(' · ') }));
    if (p.note) body.append(el('div', { class: 'd-csub', text: dlPlaylist(p.note) }));
    const eff = dlEff(r);
    const pl = dlPlanOf(r, eff);
    const sec = dlSec(r);
    const what = [t(`dl_preset_${eff.preset}`)];
    if (pl) what.push(planLine(pl, dlShare(r)));
    if (sec.lo != null) what.push(`${hms(sec.lo)}–${hms(sec.hi)}`);
    if (r.state === 'dup') state.append(el('span', { class: 'faint', text: t('dl_dup') }));
    else if (r.state === 'queued') state.append(el('span', { class: 'faint', text: t('dl_added') }));
    else if (r.state === 'error') state.append(el('span', { class: 'd-err', text: r.error }));
    else {
      state.append(el('span', { text: what.join(' · ') }));
      if (sec.bad) state.append(el('span', { class: 'd-err', text: t('dl_section_hint', { dur: p.duration ? hms(p.duration) : '?' }) }));
      else if (!pl) state.append(el('span', { class: 'd-err', text: t('dl_no_variant') }));
      const done = dlDone(r);
      if (done && !r.force) {
        state.append(el('span', { class: 'd-done', text: t('dl_done_already') }));
        btns.append(iconBtn('tbtn', t('dl_reveal'), ICON_FINDER, () => dlReveal(done.id), { 'data-act': 'reveal' }),
          iconBtn('tbtn', t('dl_retry'), ICON_AGAIN, () => { r.force = true; dlRender(); }, { 'data-act': 'again' }));
      }
    }
    body.append(state);
    if (r.state === 'ready') {
      btns.append(iconBtn('tbtn', t('dl_row_settings'), ICON_GEAR, () => { r.open = !r.open; dlRender(); },
        { 'data-act': 'open', 'aria-expanded': String(r.open) }));
    }
  }
  btns.append(iconBtn('tbtn', t('dl_remove'), ICON_X, () => dlRemove(r), { 'data-act': 'remove' }));
  const kids = [thumb, body, btns];
  if (p && r.open && r.state === 'ready') kids.push(dlLineOpts(r));
  return el('article', { class: `d-line${r.state === 'error' ? ' failed' : ''}${r.state === 'dup' || r.state === 'queued' ? ' quiet' : ''}`,
    'data-key': r.key }, ...kids);
}

// The row's own option, height and section
function dlLineOpts(r) {
  const p = r.probe;
  const eff = dlEff(r);
  const h = String(eff.height);
  const seg = el('div', { class: 'seg', role: 'group', 'aria-label': t('dl_option') },
    ...DL_PRESETS.filter((k) => k === 'audio' || p.plans[k][h]).map((k) => el('button', { type: 'button',
      'aria-pressed': String(eff.preset === k), 'data-preset': k, text: t(`dl_preset_${k}`),
      onclick: () => { r.preset = k; dlRender(); } })));
  const hs = el('div', { class: 'seg', role: 'group', 'aria-label': t('dl_height') });
  heightSeg(hs, eff.height, p.max, (x) => { r.height = x; dlRender(); });
  const time = (k, ph, label) => {
    const i = el('input', { class: 'd-time', inputmode: 'decimal', maxlength: 12, spellcheck: 'false', placeholder: ph,
      'aria-label': t(label), 'data-time': k });
    i.value = r[k];
    i.addEventListener('input', () => { r[k] = i.value; dlRender(); });
    return i;
  };
  const rows = [
    el('div', { class: 'd-row' }, el('span', { class: 'f-label', text: t('dl_option') }), seg),
  ];
  if (eff.preset !== 'audio') rows.push(el('div', { class: 'd-row' }, el('span', { class: 'f-label', text: t('dl_height') }), hs));
  rows.push(el('div', { class: 'd-row' }, el('span', { class: 'f-label', text: t('dl_section') }),
    el('div', { class: 'd-times' }, time('from', '0:00', 'dl_from'), el('span', { class: 'faint', text: '–' }),
      time('to', p.duration ? hms(p.duration) : t('dl_end'), 'dl_to'))));
  const ch = chapterButtons(r, () => dlRender());
  if (ch) rows.push(el('div', { class: 'd-row d-row-top' }, el('span', { class: 'f-label', text: t('dl_chapters') }), ch));
  return el('div', { class: 'd-lopts' }, ...rows);
}

// --- the "Download" button, estimate and space -------------------------------------------------------

// The rows the button will send to the queue. A single link goes even when it is already downloaded:
// its button then says "Download again".
function dlTodo() {
  return DL.rows.filter((r) => r.state === 'ready' && dlPlanOf(r) && !dlSec(r).bad
    && (r.force || DL.rows.length === 1 || !dlDone(r)));
}

function dlRenderGo() {
  const one = single();
  const go = $('d-go');
  const out = $('d-est');
  const doneBox = $('d-done');
  const todo = dlTodo();
  const folder = ((DL.info && DL.info.folders) || []).find((f) => f.path === DL.folder);
  let need = 0;
  let conv = 0;
  for (const r of todo) {
    const pl = dlPlanOf(r);
    const sh = dlShare(r);
    need += dlNeed(pl, sh);
    if (pl && pl.convert && pl.convert_seconds) conv += pl.convert_seconds * sh;
  }
  const size = todo.reduce((s, r) => { const pl = dlPlanOf(r); return s + (pl && pl.size ? pl.size * dlShare(r) : 0); }, 0);
  const noSpace = !!(folder && folder.free != null && need * 1.1 > folder.free);
  const maxBytes = DL.info && DL.info.max_bytes;
  const big = maxBytes ? todo.map((r) => dlNeed(dlPlanOf(r), dlShare(r))).find((x) => x > maxBytes) : null;
  out.classList.toggle('error', false);
  doneBox.replaceChildren();
  doneBox.hidden = true;
  if (one) {
    const sec = dlSec(one);
    const done = dlDone(one);
    go.textContent = t(done && !one.force ? 'dl_go_again' : 'dl_go');
    if (done) {
      doneBox.hidden = false;
      doneBox.append(el('span', { class: 'd-done', text: t('dl_done_already') }),
        el('span', { class: 'd-cfile', text: done.file, title: `${done.folder}/${done.file}` }),
        el('button', { type: 'button', class: 'link-btn', text: t('dl_reveal'), onclick: () => dlReveal(done.id) }));
    }
    if (sec.bad) {
      out.classList.add('error');
      out.textContent = t('dl_section_hint', { dur: one.probe.duration ? hms(one.probe.duration) : '?' });
      go.disabled = true;
      return;
    }
    const pl = dlPlanOf(one);
    const sh = dlShare(one);
    let text = pl && pl.size ? approx(pl.size * sh) : '';
    if (pl && pl.convert && pl.convert_seconds) text += `${text ? ' · ' : ''}${t('dl_convert_time', { time: minutes(pl.convert_seconds * sh) })}`;
    out.textContent = text;
  } else {
    go.textContent = todo.length ? t('dl_go_all', { n: todo.length }) : t('dl_go');
    const parts = [];
    if (size) parts.push(approx(size));
    if (conv) parts.push(t('dl_convert_time', { time: minutes(conv) }));
    out.textContent = parts.join(' · ');
  }
  if (big) {
    out.classList.add('error');
    out.textContent = t('dl_too_big_before', { size: bytes(big), max: bytes(maxBytes) });
  } else if (noSpace) {
    out.classList.add('error');
    out.textContent = t('dl_no_space_before', { folder: folder.name, need: bytes(need * 1.1), free: bytes(folder.free) });
  }
  go.disabled = DL.starting || noSpace || !!big || !todo.length;
}

// --- folder ---------------------------------------------------------------------------------------

function dlRenderFolders() {
  const folders = (DL.info && DL.info.folders) || [];
  const sel = $('d-folder');
  if (!DL.folder || !folders.some((f) => f.path === DL.folder)) DL.folder = (folders[0] || {}).path || null;
  sel.replaceChildren(...folders.map((f) => el('option', { value: f.path, title: f.path, selected: f.path === DL.folder,
    text: f.ok ? f.name : `${f.name} · ${t('dl_folder_gone')}` })));
  sel.hidden = !folders.length;
  const cur = folders.find((f) => f.path === DL.folder);
  $('d-folder-path').textContent = DL.folder ? [DL.folder, cur && cur.free != null ? t('dl_free', { v: bytes(cur.free) }) : ''].filter(Boolean).join(' · ') : '';
  $('d-folder-path').hidden = !DL.folder;
  $('d-choose').textContent = t(folders.length ? 'dl_choose' : 'dl_choose_first');
}

async function dlChoose() {
  if (DL.choosing) return;
  DL.choosing = true;
  const btn = $('d-choose');
  btn.disabled = true;
  btn.textContent = t('dl_choosing');
  try {
    const r = await api('/api/download/folders/choose', { method: 'POST' });
    if (DL.info) DL.info.folders = r.folders;
    if (r.folder) DL.folder = r.folder;
    showAlert('', 'd-alert');
  } catch (err) { showAlert(err.message, 'd-alert'); }
  finally { DL.choosing = false; btn.disabled = false; dlRenderFolders(); dlRender(); }
}

// --- download --------------------------------------------------------------------------------------

async function dlStart(e) {
  if (e) e.preventDefault();
  if (DL.starting) return;
  const todo = dlTodo();
  if (!todo.length) return;
  if (!DL.folder) { dlChoose(); return; }
  DL.starting = true;
  $('d-go').disabled = true;
  let failed = null;
  try {
    for (const r of todo) {
      const eff = dlEff(r);
      const sec = dlSec(r);
      const target = dlTarget(dlPlanOf(r, eff));
      try {
        const j = await api('/api/download/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ probe: r.probe.id, preset: eff.preset, height: eff.preset === 'audio' ? 0 : eff.height,
            // three decimals, as the server accepts: 7:08.268 is 428.268, not 428.26800000000003
            audio_format: DL.af, start: sec.lo != null ? sec.lo.toFixed(3) : null, end: sec.hi != null ? sec.hi.toFixed(3) : null,
            folder: DL.folder, convert_to: target }) });
        r.jobs.push({ id: j.id, preset: eff.preset, height: eff.height, af: DL.af, start: sec.lo, end: sec.hi, target });
        r.force = false;
        if (DL.rows.length > 1) r.state = 'queued';
      } catch (err) {
        if (DL.rows.length > 1) { r.state = 'error'; r.error = err.message; } else failed = err.message;
      }
    }
    showAlert(failed || '', 'd-alert');
    await dlLoadList();
  } finally { DL.starting = false; dlRender(); }
}

async function dlReveal(hid) {
  try { await api(`/api/download/history/${encodeURIComponent(hid)}/reveal`, { method: 'POST' }); showAlert('', 'd-alert'); }
  catch (err) { showAlert(err.message, 'd-alert'); }
}

// What is downloaded in this window immediately becomes "already downloaded" for its row
function dlNoteDone() {
  let changed = false;
  for (const h of DL.list.history) {
    if (h.state !== 'done' || !h.exists || !h.job) continue;
    for (const r of DL.rows) {
      const j = r.probe && r.jobs.find((x) => x.id === h.job);
      if (!j || r.probe.done.some((d) => d.id === h.id)) continue;
      const plans = r.probe.plans[j.preset] || {};
      const of = (x) => (j.preset === 'best' ? dlPick(plans[String(x)], j.target) : plans[String(x)]);
      const ref = of(j.height);
      const heights = j.preset === 'audio' ? DL_HEIGHTS : DL_HEIGHTS.filter((x) => {
        const pl = of(x);
        return x === j.height || (pl && ref && pl.h === ref.h && pl.codec === ref.codec && pl.convert === ref.convert);
      });
      r.probe.done.unshift({ id: h.id, preset: j.preset, audio_format: j.af, heights, start: j.start, end: j.end,
        file: h.file, folder: h.folder, convert_to: j.preset === 'best' ? j.target : null });
      if (r.state === 'queued') r.state = 'ready';     // downloaded: the row shows the finished file
      changed = true;
    }
  }
  if (changed) dlRender();
}

// --- queue and history ------------------------------------------------------------------------------

async function dlLoadList() {
  const before = DL.list.active.length;
  try {
    DL.list = await api('/api/download/jobs');
  } catch (err) {
    showAlert(err.message, 'd-alert');
    dlSchedule();   // the server missed one answer: polling goes on, download progress doesn't freeze
    return;
  }
  dlRenderList();
  dlNoteDone();
  if (before && DL.list.active.length < before) dlLoadInfo();   // free space after a download
  dlSchedule();
}

function dlSchedule() {
  clearTimeout(DL.timer);
  if (S.view !== 'download') return;
  if (DL.list.active.length) DL.timer = setTimeout(dlLoadList, 1000);
}

function dlWhat(x) {
  const parts = [t(`dl_preset_${x.preset}`)];
  if (x.preset === 'audio') parts.push(String(x.audio_format || '').toUpperCase());
  else if (x.info && x.info.width) parts.push(`${x.info.width}×${x.info.height}`, CODEC_NAME[x.info.video_codec] || x.info.video_codec || '');
  else if (x.height) parts.push(heightName(x.height));
  if (x.start != null && x.end != null) parts.push(`${hms(x.start)}–${hms(x.end)}`);
  if (x.bytes) parts.push(bytes(x.bytes));
  return parts.filter(Boolean).join(' · ');
}

// The video's page for a history row: https only, anything else gives no link
function dlHref(url) {
  try {
    const u = new URL(url);
    return u.protocol === 'https:' ? u.href : null;
  } catch { return null; }
}

function dlCard(x, active) {
  // In the history the title and the thumbnail open the video's page in a new tab; the buttons stay buttons.
  const href = active ? null : dlHref(x.url);
  const page = (attrs) => (href ? el('a', { ...attrs, href, target: '_blank', rel: 'noopener noreferrer',
    referrerpolicy: 'no-referrer' }) : el('div', attrs));
  // The thumbnail is the same link as the title: one stop for the keyboard and screen readers, on the title.
  const thumb = page({ class: 'frame d-cthumb', tabindex: href ? '-1' : null, 'aria-hidden': href ? 'true' : null });
  if (x.thumb) thumb.append(el('img', { src: x.thumb, alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' }));
  const body = el('div', { class: 'd-cbody' },
    page({ class: 'd-ctitle', text: x.title, title: href ? t('dl_open_page', { title: x.title }) : x.title }),
    el('div', { class: 'd-csub', text: [x.author, dlWhat(x)].filter(Boolean).join(' · ') }));
  const btns = el('div', { class: 'd-cbtns' });
  if (active) {
    const pct = Math.round((x.fraction || 0) * 100);
    const state = x.state === 'queued' ? t('dl_queued')
      : x.state === 'convert' ? t('dl_converting', { codec: CODEC_NAME[x.convert_to] || CODEC_NAME.prores })
      : x.phase === 'merge' ? t('dl_merging') : t('dl_downloading');
    const speed = x.state === 'download' && x.phase !== 'merge' && x.speed ? t('dl_speed', { v: bytes(x.speed) })
      : x.realtime ? `${num(x.realtime, 1)}×` : '';
    const bar = el('div', { class: 'd-bar', role: 'progressbar', 'aria-valuemin': 0, 'aria-valuemax': 100,
      'aria-valuenow': pct, 'aria-label': `${x.title}: ${state}` }, el('span'));
    bar.firstChild.style.width = `${x.state === 'queued' ? 0 : pct}%`;
    body.append(bar, el('div', { class: 'd-cstate' },
      el('span', { text: state }), el('span', { text: x.state === 'queued' ? '' : `${pct}%` }), el('span', { text: speed })));
    btns.append(iconBtn('tbtn', t('dl_cancel'), ICON_X, async () => {
      try { await api(`/api/download/jobs/${encodeURIComponent(x.id)}/cancel`, { method: 'POST' }); }
      catch (err) { showAlert(err.message, 'd-alert'); }
      dlLoadList();
    }));
  } else {
    const line = el('div', { class: 'd-cstate' });
    if (x.state === 'failed') line.append(el('span', { class: 'd-err', text: x.message || t('dl_failed_state') }));
    else if (!x.exists) {
      // The file is on a drive that isn't connected, or wasn't found and the films drive, where moved downloads
      // usually go, isn't connected to look there.
      const gone = x.drive ? t('dl_file_drive_off', { drive: x.drive })
        : x.films_drive ? t('dl_file_films_off', { drive: x.films_drive }) : t('dl_file_moved');
      line.append(el('span', { class: 'faint', text: gone }));
    } else {
      line.append(el('span', { text: x.premiere ? t('dl_premiere_yes') : t('dl_premiere_no') }));
      if (x.converted) line.append(el('span', { text: t('dl_converted', { codec: CODEC_NAME[(x.info || {}).video_codec] || CODEC_NAME.prores }) }));
      if (x.warning_text) line.append(el('span', { class: 'd-err', text: x.warning_text }));
      // A file found after it was moved (into the films folder, say) shows its new folder.
      if (x.moved) line.append(el('span', { class: 'faint d-cfile', text: t('dl_file_moved_to', { folder: x.moved }), title: `${x.moved}/${x.file}` }));
      else line.append(el('span', { class: 'faint d-cfile', text: x.file, title: `${x.folder}/${x.file}` }));
    }
    body.append(line);
    // AE and PR: the file as it is, at the playhead (server/placing.py, place_download). Only a finished file with a
    // picture that opens without a converted copy, as the row says ("Opens in Premiere").
    if (x.state === 'done' && x.exists && x.premiere && x.info && x.info.video_codec) {
      btns.append(...hostButtons((h) => `/api/hosts/${h}/downloads/${encodeURIComponent(x.id)}`, 'd-alert'));
    }
    if (x.exists) btns.append(iconBtn('tbtn', t('dl_reveal'), ICON_FINDER, () => dlAct(x, 'reveal')));
    btns.append(iconBtn('tbtn', t('dl_retry'), ICON_AGAIN, () => dlAct(x, 'retry')),
      iconBtn('tbtn', t('dl_forget'), ICON_X, () => dlAct(x, 'forget')));
  }
  return el('article', { class: 'd-item' }, thumb, body, btns);
}

async function dlAct(x, what) {
  try {
    if (what === 'forget') await api(`/api/download/history/${encodeURIComponent(x.id)}`, { method: 'DELETE' });
    else await api(`/api/download/history/${encodeURIComponent(x.id)}/${what}`, { method: 'POST' });
    showAlert('', 'd-alert');
  } catch (err) { showAlert(err.message, 'd-alert'); }
  if (what === 'forget') for (const r of DL.rows) if (r.probe) r.probe.done = r.probe.done.filter((d) => d.id !== x.id);
  if (what !== 'reveal') { dlLoadList(); dlRender(); }
}

function dlRenderList() {
  const box = $('d-list');
  const { active, history } = DL.list;
  const kids = [];
  if (active.length) kids.push(el('div', { class: 'label', text: t('dl_queue') }), ...active.map((x) => dlCard(x, true)));
  if (history.length) kids.push(el('div', { class: 'label', text: t('dl_history') }), ...history.map((x) => dlCard(x, false)));
  // The redraw once a second must not take focus away from a button: focus returns to the same button.
  const f = document.activeElement;
  const fi = box.contains(f) ? [...box.querySelectorAll('button')].indexOf(f) : -1;
  box.replaceChildren(...kids);
  dlEmptyLine();
  if (fi >= 0) { const b = box.querySelectorAll('button')[fi]; if (b) b.focus({ preventScroll: true }); }
}

// --- yt-dlp and ffmpeg ------------------------------------------------------------------------------

async function dlLoadInfo() {
  try { DL.info = await api('/api/download/info'); } catch { return; }
  dlRenderTool();
  dlRenderFolders();
  if (DL.rows.length) dlRenderGo();
  dlSchedule();
}

// Without yt-dlp or ffmpeg nothing downloads: the line under the content says what to install.
function dlRenderTool() {
  const box = $('d-tool');
  const i = DL.info;
  box.replaceChildren();
  if (!i || !i.enabled) return;
  if (!i.ytdlp.found) box.append(el('span', { class: 'd-err', text: t('dl_missing') }), el('code', { text: 'brew install yt-dlp' }));
  if (!i.ffmpeg) box.append(el('span', { class: 'd-err', text: t('dl_no_ffmpeg') }));
}

// --- tab ---------------------------------------------------------------------------------------------

// Links Claude put into the tab's list (the bridge's video_download with a link to another site). The tab takes
// the list when it is open and puts the links into the box unchecked, with a line above it: nothing goes to their
// sites until the person presses Enter in the box (dlParse). Then their details are fetched one by one, and only
// the Download button downloads. The box text ends with a line break, so the caret waits on an empty line and
// what the person types or pastes next starts a line of its own.
async function dlTakePending() {
  if (!DL.info || !DL.info.enabled) return;
  let r;
  try { r = await api('/api/download/pending', { method: 'POST' }); } catch { return; }
  const u = urlBox();
  const have = u.value.trim();
  const add = (r && Array.isArray(r.links) ? r.links : [])
    .filter((x) => typeof x === 'string' && !have.split(/\s+/).includes(x));
  if (!add.length) return;
  u.value = `${[have, ...add].filter(Boolean).join('\n')}\n`;
  dlGrow();
  dlClaudeLine([...DL.claude, ...add]);
}

async function dlRoute() {
  await Promise.all([dlLoadInfo(), dlLoadList()]);
  await dlTakePending();
  // A check for the latest yt-dlp version once a day, only when this tab is open. The server decides whether it is
  // time; the Settings tab shows the result.
  if (DL.info && DL.info.enabled) api('/api/download/update/check?auto=1', { method: 'POST' }).catch(() => {});
  if (!DL.rows.length) requestAnimationFrame(() => urlBox().focus({ preventScroll: true }));
}

function dlLeave() {
  clearTimeout(DL.timer);
}

// Labels and handlers of the tab: from init() in app.js. on is the download field of GET /api/health.
function dlSetup(on) {
  DL.on = on;
  $('nav-download').hidden = !on;
  const saved = dlStore.get();
  if (DL_PRESETS.includes(saved.preset)) DL.preset = saved.preset;
  if (['wav', 'm4a'].includes(saved.af)) DL.af = saved.af;
  if (DL_TARGETS.includes(saved.target)) DL.target = saved.target;
  $('d-url-field').insertAdjacentHTML('afterbegin', ICON_LINK);
  const url = urlBox();
  // Pasting into the box only (Cmd+V): the tab doesn't watch the clipboard
  url.addEventListener('paste', () => setTimeout(() => { dlGrow(); dlParse(); }, 0));
  let debounce = 0;
  url.addEventListener('input', () => {
    dlGrow();
    clearTimeout(debounce);
    debounce = setTimeout(() => dlParse(), 700);
  });
  url.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); clearTimeout(debounce); dlParse(true); }
    if (e.key === 'Escape' && url.value) { e.preventDefault(); dlClear(); }
  });
  $('d-clear').addEventListener('click', () => { dlClear(); url.focus(); });
  $('d-form').addEventListener('submit', dlStart);
  for (const [id, k] of [['d-from', 'from'], ['d-to', 'to']]) {
    $(id).addEventListener('input', (e) => { const r = single(); if (r) { r[k] = e.target.value; dlRender(); } });
  }
  $('d-folder').addEventListener('change', (e) => { DL.folder = e.target.value; dlRenderFolders(); dlRender(); });
  $('d-choose').addEventListener('click', dlChoose);
  // Back to an open Download tab after asking Claude for links: the tab takes them in without a reload
  document.addEventListener('visibilitychange', () => { if (!document.hidden && S.view === 'download') dlTakePending(); });
  $('nav-download').addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    if (S.view !== 'download') go('/?view=download');
    else url.focus();
  });
}
