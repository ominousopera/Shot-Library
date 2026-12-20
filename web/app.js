// Shot Library: the web interface, with no build step and no third-party scripts.
// Every page has its own address, so links and the Back button work:
//   /  (and filters)                                                    home page: showcase, random shots;
//   /?q=… (similar and filters: film, not_film, not_folder, type, year, era, kind, rights, country, res, mark,
//          min, max, color, aspect, has, no, prefer, mix, titles)     search and results;
//   /?view=hidden                                                       the Hidden shots window over search;
//   /?view=films                                                        film gallery;
//   /?shot=<shot> (to, start, end, at)                                  shot page, with the film strip;
//   /?view=collections                                                  collection list;
//   /?collection=<collection> (picked=1: the Picked view, picks only;
//          storyboard=1: the Storyboard view)                           collection;
//   /?view=archives (q, color, aspect, ymin, ymax)                      Archives tab, web/archive.js;
//   /?view=download                                                     Download tab, web/download.js.
//   /?view=settings                                                     Settings tab, web/settings.js.
// On the shot page, to extends the range up to shot to, and start and end shift its edges: this is how a
// collection opens its own range. at is the found moment of a long shot in the results (open_at, film time in s):
// the player starts there and the bar under it marks the moment.
// The results are not unloaded when a shot page opens, only hidden: Back returns to them
// without a new search and at the same place. Interface text is in web/lang/en.json.
'use strict';

const $ = (id) => document.getElementById(id);
const STRIP_PAGE = 60;   // film strip shots per request
// Grid shots per batch: 60 divides by every column count (5, 4, 3, 2 in app.css, --cols),
// so the last row before "Show more" is always full. It can be partial only at the end of the results.
const GRID_PAGE = 60;
const MAX_QUERY = 300;   // characters in a query: as many as the server accepts (server/app.py, MAX_QUERY_CHARS)
const S = {
  L: {}, films: [], view: '',
  // results
  key: null, st: null, mode: 'start', items: [], page: 0, hasMore: false, searching: false,
  source: null, seq: 0, searchedAs: null, notTranslated: [],
  noClose: false,              // the best shot is below the model threshold: a "No close matches" line above the grid
  seed: null,                  // home page showcase: its own order on every visit (GET /api/showcase)
  fdesc: null, themes: null,   // the filters panel description and the themes from the server
  listUrl: null, listY: 0,
  qDraft: '',                  // after a reload: the search box text typed before it, for the first list loaded
  backTo: null,                // the shot left by Back: its thumbnail gets the focus in the results or Hidden shots
  backTile: null,              // the card of Said in your films that opened that shot (its tile is not in the grid)
  toQuery: false,              // "/" on the shot page: the results open at the top with the cursor in the search box
  // shot page
  card: null, shotSeq: 0, strip: null,
  edit: { start: 0, end: 0 },   // shift of In and Out, in film frames
  moment: null,                 // the found moment of a long shot (at in the address), film time in s
  sel: null,                    // a range of several shots: { to: the shot at the other end, x: its description }
  shotKey: '',                  // what is open on the shot page: shot, to, start, end, at
  head: null,                   // the frame on screen, counted from the start of what loops (frame steps)
  stepTo: null,                 // a frame step asked for and not on screen yet: a held key counts from it
  trackSpan: null,              // the film frames the bar under the player spans: { a: first, w: width }
  // collections
  boards: null, board: null, boardSeq: 0,
  boardPicked: false,           // the Picked view: only items marked with Pick (picked=1 in the address)
  boardBusy: false,             // a collection edit is running (pick, caption, reorder): a second click waits
  boardFocus: null,             // what gets focus after a redraw: { key, cls }
  boardStory: false,            // the Storyboard view: the collection as a storyboard (storyboard=1 in the address)
  storyFocus: null,             // the storyboard field that gets focus after saving (data-f)
};

// --- small helpers ---------------------------------------------------------------------------

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? '' : String(v));
  }
  for (const kid of kids) if (kid != null) e.append(kid);
  return e;
}

const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private window: just don't remember */ } },
};

// Text typed in the search box and not sent yet, kept in this browser tab. The page reloads itself after the
// service restarts or is updated (checkUpdate, and setupShow in settings.js): the first list loaded after a reload
// puts the text back in the box (loadList). Any other list sets the box to its own query and forgets the text.
const queryDraft = {
  get() { try { return sessionStorage.getItem('q-draft') || ''; } catch { return ''; } },
  set(v) {
    try { if (v.trim()) sessionStorage.setItem('q-draft', v); else sessionStorage.removeItem('q-draft'); }
    catch { /* private window: a reload empties the box */ }
  },
};

// Whether the page was opened by a reload, not by a link or an address typed in this tab.
function reloaded() {
  try { return performance.getEntriesByType('navigation')[0].type === 'reload'; } catch { return false; }
}

function t(key, params = {}) {
  let s = S.L[key];
  if (s == null) return key;
  if (Array.isArray(s)) s = s[plural(params.n ?? 0)] ?? s[0];
  return String(s).replace(/\{(\w+)\}/g, (_, k) => (params[k] ?? ''));
}

function plural(n) {
  return Math.abs(Math.trunc(n)) === 1 ? 0 : 1;
}

function num(x, digits) {
  return Number(x).toLocaleString('en-US',
    { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
const secs = (d) => t('seconds', { s: num(d, d < 10 ? 1 : 0) });
// Length of a finished file: with tenths under a minute, so 10.5 s doesn't become "11 s".
const fileSecs = (d) => t('seconds', { s: num(d, d < 60 ? 1 : 0) });
// File size in decimal megabytes, as in Finder: a file Finder shows as 37.4 MB reads "37.4 MB" here, not
// "35.7 MB"; from 100 MB on, without decimals.
const mb = (bytes) => t('mb', { n: num(bytes / 1e6, bytes < 1e8 ? 1 : 0) });
// A photo's size in pixels, "4000 × 3000"; empty when either side is not a positive whole number.
const pixels = (w, h) => (Number.isInteger(w) && Number.isInteger(h) && w > 0 && h > 0 ? `${w} × ${h}` : '');
// "1,116 shots": the number by the language's rules, the word by the number.
const nOf = (key, n, more = false) => t(key, { n }).replace(String(n), `${num(n, 0)}${more ? '+' : ''}`);
// The film's English title, or without it whatever the catalog has (the server puts it in both fields).
const title = (x) => x.title_en || x.title_ru || '';

function hms(sec) {
  const s = Math.max(0, Math.round(sec));
  const p = (v) => String(v).padStart(2, '0');
  return s >= 3600 ? `${Math.floor(s / 3600)}:${p(Math.floor(s % 3600 / 60))}:${p(s % 60)}` : `${Math.floor(s / 60)}:${p(s % 60)}`;
}

function tc(frames, fps) {
  const n = Math.max(1, Math.round(fps));
  const f = Math.max(0, Math.round(frames));
  const s = Math.floor(f / n);
  const p = (v) => String(v).padStart(2, '0');
  return `${p(Math.floor(s / 3600))}:${p(Math.floor(s % 3600 / 60))}:${p(s % 60)}:${p(f % n)}`;
}

class UiError extends Error {}

// Our own page's mark on every request to the server. Without it the server changes no data and doesn't go
// online (server/app.py, marked): so an image or form of another site in a browser without Sec-Fetch-Site
// can't start anything. Another site can't send such a header without the server's consent (preflight). The
// same mark lets the server queue missing video still frames when it shows a collection (server/frames.py).
const PAGE_MARK = { 'X-Shot-Library-Page': '1' };

async function api(path, opts = {}) {
  let r;
  try {
    r = await fetch(path, { ...opts, headers: { ...PAGE_MARK, ...(opts.headers || {}) }, credentials: 'same-origin' });
  } catch {
    throw new UiError(t('net_error'));
  }
  let data = null;
  try { data = await r.json(); } catch { /* not JSON: the general message below */ }
  if (!r.ok) {
    const err = new UiError((data && data.message) || t('net_error'));
    err.status = r.status;
    err.code = (data && data.error) || '';
    throw err;
  }
  return data;
}

// The alert line of each view
const VIEW_ALERT = { search: 'alert', films: 'films-alert', shot: 'shot-alert', boards: 'boards-alert', board: 'board-alert',
  archive: 'm-alert', download: 'd-alert', settings: 'set-alert' };

function showAlert(msg, id = 'alert') {
  const a = $(id);
  a.textContent = msg || '';
  a.hidden = !msg;
}

// --- page address ------------------------------------------------------------------------------

function readUrl() {
  const p = new URLSearchParams(location.search);
  return {
    q: (p.get('q') || '').trim(), similar: p.get('similar') || '',
    view: p.get('view') || '',
    f: readFilters(p), shot: p.get('shot') || '',
    to: p.get('to') || '', start: intParam(p.get('start')), end: intParam(p.get('end')), at: timeParam(p.get('at')),
    collection: p.get('collection') || '', picked: p.get('picked') === '1', storyboard: p.get('storyboard') === '1',
  };
}

// Filters in the page address: the same parameters as the API's (server/filters.py). Lists are comma-separated,
// films, folders and film types repeat the parameter. mix and titles have no control in the panel: they come only
// from a link and stay in the address.
const F_MULTI = ['film', 'not_film', 'not_folder', 'type', 'era', 'kind', 'rights', 'country', 'has', 'no', 'prefer'];
const F_REPEAT = ['film', 'not_film', 'not_folder', 'type'];
const F_NAMES = ['not_folder', 'type'];   // names as the user wrote them: a comma is part of the name
const F_LONG = ['film', 'not_film', 'not_folder'];   // up to the server's MAX_FILMS (server/app.py): more would give a 400
const MAX_FILMS = 2000;
const F_ONE = ['year', 'res', 'mark', 'min', 'max', 'color', 'aspect', 'mix', 'titles'];

function readFilters(p) {
  const f = {};
  for (const k of F_MULTI) {
    const all = p.getAll(k);
    const v = [...new Set(F_NAMES.includes(k) ? all.filter((x) => x.trim())
      : all.flatMap((x) => x.split(',')).map((x) => x.trim()).filter(Boolean))];
    if (v.length) f[k] = v.slice(0, F_LONG.includes(k) ? MAX_FILMS : 20);
  }
  for (const k of F_ONE) { const v = (p.get(k) || '').trim(); if (v) f[k] = v.slice(0, 40); }
  return f;
}

function writeFilters(p, f) {
  for (const k of F_MULTI) {
    const v = f[k] || [];
    if (!v.length) continue;
    if (F_REPEAT.includes(k)) for (const x of v) p.append(k, x); else p.set(k, v.join(','));
  }
  for (const k of F_ONE) if (f[k] != null && f[k] !== '') p.set(k, f[k]);
  return p;
}

function intParam(v) {
  const n = parseInt(v || '0', 10);
  return Number.isFinite(n) && Math.abs(n) <= 100000 ? n : 0;
}

// A film time in seconds, or null when there is none or it makes no sense.
function timeParam(v) {
  const n = Number(v);
  return v && Number.isFinite(n) && n >= 0 && n < 1e6 ? n : null;
}

function urlOf(st) {
  const p = new URLSearchParams();
  if (st.view) p.set('view', st.view);
  else if (st.similar) p.set('similar', st.similar);
  else if (st.q) p.set('q', st.q);
  if (!st.view) writeFilters(p, st.f || {});
  const s = p.toString();
  return s ? `/?${s}` : '/';
}

// at: the found moment of a long shot in the results (open_at); the page opens there.
const shotUrl = (id, at = null) => `/?shot=${encodeURIComponent(id)}${at != null ? `&at=${at}` : ''}`;
// The Storyboard view (storyboard=1) shows the whole collection, so picked is not written next to it.
const boardUrl = (id, picked = false, story = false) => `/?collection=${encodeURIComponent(id)}${story ? '&storyboard=1' : picked ? '&picked=1' : ''}`;
const listKey = (st) => urlOf(st);

function modeOf(st) {
  if (st.similar) return 'similar';
  if (st.q) return 'text';
  return 'start';
}

// Goes to a new address. The scroll position of the page being left is saved in its history entry.
function go(url, state = null, { replace = false } = {}) {
  // The same address (Enter again with the same query) adds no extra history entry.
  if (url === location.pathname + location.search) replace = true;
  if (!replace) {
    if (S.view === 'search') S.listY = scrollY;
    history.replaceState({ ...(history.state || {}), y: scrollY }, '', location.href);
  }
  history[replace ? 'replaceState' : 'pushState'](state, '', url);
  route();
}

// A new list: the text typed before a reload is not put over it (S.qDraft). Back and the Search tab bring it back.
function navigate(patch, { keepFilters = true } = {}) {
  S.qDraft = '';
  const cur = S.st || readUrl();
  const base = keepFilters ? { f: cur.f } : {};
  go(urlOf({ q: '', similar: '', view: '', ...base, ...patch }));
}

// --- playing a shot without neighbouring frames ------------------------------------------------
// Plays the file shot.src (the film original on the shot page, the proxy in the grid) or shot.proxy.
// The proxy keeps the frame timestamps of the original, so the shot times from the index fit both.
// The video itself is invisible. A canvas goes on screen, and only a frame whose timestamp is inside
// the shot is drawn on it (requestVideoFrameCallback reports the timestamp of the presented frame). A frame
// of a neighbouring shot never reaches the canvas, even if the page is busy and the video didn't stop in
// time: the last frame of the shot is just held longer. On the last frame the video stops and after one
// frame duration seeks back to the first.
// preroll (s): seek this much earlier than the wanted point and let the video play up to it. Originals
// need it: at some cuts, Chrome shows the frame after the cut after a seek exactly to the frame before it,
// while frames come right during playback.

class ShotLoop {
  // startHold, endHold: how many milliseconds to hold the first frame after the start and the last frame
  // before the loop repeats (once). So after an edge is moved, the edge frame itself is visible.
  constructor(video, canvas, shot, { startAt = null, onFrame = null, startHold = 0, endHold = 0, preroll = 0 } = {}) {
    this.v = video; this.c = canvas; this.s = shot; this.onFrame = onFrame;
    this.startHold = startHold; this.endHold = endHold; this.preroll = preroll;
    const fd = 1 / shot.fps;
    this.fd = fd;
    this.t0 = shot.start + fd * 0.3;
    this.endOver = shot.end - fd * 0.5;   // a timestamp from this one on: already the next shot
    this.last = shot.end - fd * 1.5;      // a timestamp from this one: the last frame of the shot
    this.from = startAt != null ? Math.min(Math.max(startAt + fd * 0.3, this.t0), Math.max(this.t0, this.last)) : this.t0;
    this.paused = false; this.stopped = false; this.seeking = false;
  }

  start() {
    const v = this.v;
    this.c.classList.remove('on');
    const src = new URL(this.s.src || this.s.proxy, location.href).href;
    if (v.src !== src) { v.preload = 'auto'; v.src = src; v.load(); }
    this.seek(this.from);
    this.handle = v.requestVideoFrameCallback(this.tick);
    return this;
  }

  seek(time) {
    const v = this.v;
    this.seeking = true;
    clearTimeout(this.hold);
    const done = () => {
      this.seeking = false;
      // A jump asked for while this seek ran (a click on the bar right after the shot opened) is taken now
      if (this.next) { const [t2, p2] = this.next; this.next = null; this.jump(t2, p2); return; }
      if (this.startHold && !this.preroll) {
        const ms = this.startHold;
        this.startHold = 0;
        this.hold = setTimeout(() => { if (!this.paused && !this.stopped) v.play().catch(() => {}); }, ms);
        return;
      }
      if (!this.paused && !this.stopped) v.play().catch(() => {});
    };
    const go = () => {
      v.addEventListener('seeked', done, { once: true });
      v.currentTime = Math.max(0, time - this.preroll);
    };
    if (v.readyState >= 1) go(); else v.addEventListener('loadedmetadata', go, { once: true });
  }

  tick = (now, meta) => {
    if (this.stopped) return;
    const time = meta.mediaTime;
    const inShot = time >= this.s.start - this.fd * 0.5 && time < this.endOver;
    if (!inShot) {
      // A frame after the last one: the video didn't stop in time (the page was busy). Start over.
      // A frame from elsewhere without moving forward: an old frame after a seek, just wait.
      if (!this.seeking && this.good != null && time > this.good) {
        this.good = null;
        this.v.pause();
        this.seek(this.t0);
      }
    } else {
      // Missed callbacks (the page was busy) at the very end of the shot: the video may have gone
      // further than this timestamp, so such a frame is not drawn.
      const jumped = this.presented != null && meta.presentedFrames - this.presented > 1;
      this.good = time;
      if (!(jumped && time >= this.last - this.fd)) this.draw();
      // With preroll, the first frame is held once the video has played up to it.
      if (this.startHold && this.preroll && !this.seeking && time >= this.from - this.fd) {
        const ms = this.startHold;
        this.startHold = 0;
        this.v.pause();
        this.hold = setTimeout(() => { if (!this.paused && !this.stopped) this.v.play().catch(() => {}); }, ms);
      }
      if (this.onFrame) this.onFrame(time);
      if (!this.seeking && time >= this.last && !this.paused) {
        this.v.pause();
        const ms = this.endHold || this.fd * 1000;
        this.endHold = 0;
        this.hold = setTimeout(() => { if (!this.stopped && !this.paused) this.seek(this.t0); }, ms);
      }
    }
    this.presented = meta.presentedFrames;
    this.handle = this.v.requestVideoFrameCallback(this.tick);
  };

  draw() {
    const v = this.v, c = this.c;
    if (!v.videoWidth) return;
    if (c.width !== v.videoWidth || c.height !== v.videoHeight) { c.width = v.videoWidth; c.height = v.videoHeight; }
    c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
    c.classList.add('on');
  }

  // The latest time jump seeks to. An original stops two frames before the last one of the shot: a seek exactly
  // to the last frame before a cut shows the frame after it in some films. While playing, the proxy stops one frame
  // before its last, which would start the loop over; paused, it reaches the last frame.
  reach() {
    return this.preroll ? this.last - this.fd : this.paused ? this.s.end - this.fd * 0.7 : this.last;
  }

  // Seeking from the bar under the player and the frame step: exactly to the frame, without preroll, no further
  // than reach(). play=false stops on the frame while the bar is dragged. While one seek runs the next one waits,
  // and only the latest is taken.
  jump(time, play = true) {
    if (this.stopped) return;
    const to = Math.min(Math.max(time, this.t0), Math.max(this.t0, this.reach()));
    clearTimeout(this.hold);
    // The timestamp of the shot's last frame (good) is not reset: tick uses it to notice that the video went past
    // the end of the shot if the frames near the end came in a burst and the last one inside the shot never showed.
    this.startHold = 0; this.endHold = 0;
    if (this.seeking) { this.next = [to, play]; return; }
    const v = this.v;
    v.pause();
    this.seeking = true;
    const done = () => {
      this.seeking = false;
      if (this.next) { const [t2, p2] = this.next; this.next = null; this.jump(t2, p2); return; }
      if (play && !this.paused && !this.stopped) v.play().catch(() => {});
    };
    const go = () => { v.addEventListener('seeked', done, { once: true }); v.currentTime = to; };
    if (v.readyState >= 1) go(); else v.addEventListener('loadedmetadata', go, { once: true });
  }

  toggle() {
    this.paused = !this.paused;
    if (this.paused) { clearTimeout(this.hold); this.v.pause(); }
    else if (this.v.currentTime >= this.last) this.seek(this.t0);
    else this.v.play().catch(() => {});
    return this.paused;
  }

  stop() {
    this.stopped = true;
    clearTimeout(this.hold);
    if (this.handle) this.v.cancelVideoFrameCallback(this.handle);
    this.v.pause();
    this.c.classList.remove('on');
  }
}

// --- grid preview: playing on hover ------------------------------------------------------------
// The shot plays in the card from the proxy, muted, from start to end in a loop (ShotLoop). There is one video
// for the whole page, so only one card plays. Loading starts not at once but after
// HOVER_DELAY: moving the mouse across the grid doesn't pull proxies. Until the first frame arrives the
// thumbnail and a thin loading bar show. When the pointer leaves, the video stops and the file is released.
// On touch screens and with reduced motion there is no preview.

const HOVER_DELAY = 200;
// A found moment close to the end of a long shot: the loop starts MOMENT_LEAD s before the end, so the moment plays
// before the loop goes back to the first frame. The mark on the bar stays on the moment itself.
const MOMENT_LEAD = 3;
const momentStart = (at, start, end) => Math.max(start, Math.min(at, end - MOMENT_LEAD));
const hover = { video: null, canvas: null, loop: null, tile: null, timer: 0 };
const noPreview = () => matchMedia('(hover: none), (prefers-reduced-motion: reduce)').matches;

function hoverVideo() {
  if (!hover.video) {
    hover.video = el('video', { muted: true, playsinline: true, preload: 'none', 'aria-hidden': 'true' });
    hover.video.muted = true;
    hover.canvas = el('canvas', { 'aria-hidden': 'true' });
  }
  return hover.video;
}

function startHover(tileEl) {
  const item = tileEl._item;
  if (!item || hover.tile === tileEl || noPreview()) return;
  stopHover();
  hover.tile = tileEl;
  hover.timer = setTimeout(() => {
    if (hover.tile !== tileEl || !tileEl.isConnected) return;
    const v = hoverVideo();
    tileEl.classList.add('loading');
    tileEl.querySelector('.frame').append(v, hover.canvas);
    let first = true;
    hover.loop = new ShotLoop(v, hover.canvas, item, {
      startAt: item.open_at != null ? momentStart(item.open_at, item.start, item.end) : null,
      onFrame: () => { if (first) { first = false; tileEl.classList.remove('loading'); } },
    }).start();
  }, HOVER_DELAY);
}

function stopHover() {
  clearTimeout(hover.timer);
  if (hover.loop) hover.loop.stop();
  if (hover.tile) hover.tile.classList.remove('loading');
  hover.loop = null;
  hover.tile = null;
  const v = hover.video;
  if (v && v.getAttribute('src')) { v.removeAttribute('src'); v.load(); }   // release the file and the connection
}

// --- grid preview: frames under the mouse ------------------------------------------------------
// Until the video is on, the mouse position across the card picks one of the shot's previews (thumbs: early,
// middle, late), so a quick pass over the grid already shows the shot. The previews are requested once, when
// the mouse comes onto the card, and the card switches only to a preview the browser has already decoded:
// moving the mouse requests nothing. When the mouse leaves, the card's own preview comes back. A touch does
// nothing here. A collection item that is not exactly one shot keeps its one preview: the others may lie
// outside its range.

const thumbOk = new Set();      // preview URLs decoded on this page
const thumbWait = new Map();    // preview URL -> promise, while it loads

function preloadThumb(url) {
  if (thumbOk.has(url)) return Promise.resolve(true);
  let p = thumbWait.get(url);
  if (!p) {
    const img = new Image();
    img.src = url;
    p = img.decode().then(() => { thumbOk.add(url); return true; }, () => false);
    thumbWait.set(url, p);
  }
  return p;
}

function scrubbable(a) {
  const item = a._item;
  const thumbs = (item && item.thumbs) || [];
  const img = a.querySelector('.frame img');
  if (thumbs.length < 2 || !img || item.shots > 1 || item.shift_start || item.shift_end) return;
  const own = img.getAttribute('src');
  let at = -1;   // the preview under the mouse
  const show = () => {
    const url = at >= 0 ? thumbs[at] : own;
    if (thumbOk.has(url) && img.getAttribute('src') !== url) img.src = url;
  };
  const pick = (e) => {
    const r = img.getBoundingClientRect();
    if (!r.width) return;
    at = Math.min(thumbs.length - 1, Math.max(0, Math.floor((e.clientX - r.left) / r.width * thumbs.length)));
    show();
  };
  a.addEventListener('pointerenter', (e) => {
    if (e.pointerType === 'touch') return;
    for (const url of thumbs) preloadThumb(url).then((ok) => { if (ok && at >= 0) show(); });
    pick(e);
  });
  a.addEventListener('pointermove', (e) => { if (e.pointerType !== 'touch') pick(e); });
  a.addEventListener('pointerleave', () => {
    at = -1;
    if (img.getAttribute('src') !== own) img.src = own;
  });
}

// --- shot card -----------------------------------------------------------------------------------

const ICON_DL = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2.5v8M4.5 7 8 10.5 11.5 7M3 13.5h10"/></svg>';
const ICON_ADD = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>';
const ICON_HIDE = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M1.8 8s2.3-4 6.2-4 6.2 4 6.2 4-2.3 4-6.2 4-6.2-4-6.2-4z"/><circle cx="8" cy="8" r="1.8"/><path d="M3 13 13 3"/></svg>';
const ICON_OUT = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.5"/><path d="M5.5 8h5"/></svg>';
const ICON_BUSY = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2.5a5.5 5.5 0 1 1-5.5 5.5"/></svg>';
const ICON_DONE = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m3.5 8.5 3 3 6-7"/></svg>';

function iconBtn(cls, label, icon, onclick, extra = {}) {
  const b = el('button', { type: 'button', class: `tbtn ${cls}`, title: label, 'aria-label': label, onclick, ...extra });
  b.innerHTML = icon;
  return b;
}

// What to drag by. For the mouse only: the arrows next to it do the same from the keyboard.
function dragHandle(title) {
  const e = el('span', { class: 'tbtn sb-grip', draggable: 'true', title, 'aria-hidden': 'true' });
  e.innerHTML = ICON_GRIP;
  return e;
}

// The row of buttons at the bottom right of a card; btns go in before Pick and "+", which stay last. Those two show
// alone on a picked card and on one already in a collection, so they sit in the corner, and the others appear to
// their left on hover. Every button keeps its place whether it shows or not: nothing moves on hover.
function tileBtns(frame, ...btns) {
  let row = frame.querySelector('.tile-btns');
  if (!row) { row = el('span', { class: 'tile-btns' }); frame.append(row); }
  const last = [...row.children].find((b) => b.classList.contains('tbtn-pick') || b.classList.contains('tbtn-add'));
  if (last) last.before(...btns); else row.append(...btns);
  return row;
}

// "1960s", "1920s–30s", "1990s–2010s"; '' when the era is unknown. The second decade drops its century when both
// have the same one: the card's line is short, and the title needs the room.
function eraSpan(era) {
  if (!era || !era.length) return '';
  const lo = era[0], hi = era[era.length - 1];
  const end = Math.floor(lo / 100) === Math.floor(hi / 100) ? hi % 100 : hi;
  return lo === hi ? t('decade', { d: lo }) : `${t('decade', { d: lo })}–${t('decade', { d: end })}`;
}

// When a film is from and what it is, for film lists: "2019 · music video". A film without a year shows the decades on
// screen in its place.
const filmFacts = (x) => [x.year || eraSpan(x.era), x.type].filter(Boolean).join(' · ');

// Era on screen for the frame of a card. Empty if the film year falls inside it or right after it (the film came out
// a year or two after shooting), and for a film without a year: there is nothing to differ from.
function cardEra(item) {
  const era = item.era || [];
  if (!era.length || !item.year) return '';
  return item.year >= era[0] && item.year <= era[era.length - 1] + 10 ? '' : eraSpan(era);
}

// On the frame: the length and, when it differs from the film year, the era on screen ("6 s · Era 1960s").
// The year sits under the frame next to the film title, so it can't be taken for the time on screen.
function cardMeta(item) {
  const era = cardEra(item);
  return era ? `${secs(item.duration)} · ${t('era_card', { era })}` : secs(item.duration);
}

function cardOverlay(frame, item) {
  frame.append(el('span', { class: 'ov' }, el('span', { class: 'ov-m', text: cardMeta(item) })), el('span', { class: 'tload' }));
}

// The line under the frame: the film title (truncated), the film year, when it is known, and what the film is.
const cardFacts = (item) => [item.year, item.type].filter(Boolean).join(' · ');

function cardCaption(item) {
  const facts = cardFacts(item);
  return el('span', { class: 'cap' }, el('span', { class: 'cap-t', text: title(item) }),
    facts ? el('span', { class: 'cap-y', text: facts }) : null);
}

// Download straight from the card: the same defaults as "Download shot" (frame-accurate, with sound,
// handles as in the server settings). While cutting runs, the card's button spins and a seconds counter
// runs; a second click on the same card starts nothing. Errors are the server's texts, as on the
// shot page. Progress is kept by key, so it survives a redraw of the grid.
const cardDl = new Map();   // key -> { started, timer, done }
// Shots with a Hide shot / Unhide shot request in flight: the button waits for the answer, a second click isn't sent.
// The state comes from the server's answer, not from flipping it here.
const hiding = new Set();

function cardDlKey(id, params) { return `${id}?${params}`; }

function paintCardDl(key) {
  const st = cardDl.get(key);
  for (const tile of document.querySelectorAll('.tile')) {
    if (tile._dlKey !== key) continue;
    const btn = tile.querySelector('.tbtn-dl');
    const meta = tile.querySelector('.ov-m');
    tile.classList.toggle('dl-busy', !!(st && !st.done));
    if (btn) {
      btn.disabled = !!(st && !st.done);
      btn.classList.toggle('done', !!(st && st.done));
      btn.innerHTML = st ? (st.done ? ICON_DONE : ICON_BUSY) : ICON_DL;
    }
    if (meta) {
      meta.textContent = st && !st.done ? t('dl_card_busy', { s: Math.round((Date.now() - st.started) / 1000) })
        : cardMeta(tile._item);
    }
  }
}

async function downloadFromCard(id, params, alertId = 'alert') {
  return cardDownload(cardDlKey(id, params), `/api/shots/${encodeURIComponent(id)}/export?${params}`, alertId);
}

// The browser downloads a file the service prepared. Only the service's own /media/ address goes into the link.
function saveFile(url, name) {
  if (typeof url !== 'string' || !url.startsWith('/media/')) return false;
  const a = el('a', { href: url, download: name, hidden: true });
  document.body.append(a);
  a.click();
  a.remove();
  return true;
}

// The shared part of a card download: endpoint (POST) prepares the file and answers { url, filename }.
// The cards of the Archives tab use it too (web/archive.js).
// onDone(res): what the card's view says after the file went to the browser (the archive card names its size).
async function cardDownload(key, endpoint, alertId = 'alert', onDone = null) {
  if (cardDl.has(key) && !cardDl.get(key).done) return;
  showAlert('', alertId);                // the error of an earlier try is no longer true
  const st = { started: Date.now(), done: false, timer: setInterval(() => paintCardDl(key), 1000) };
  cardDl.set(key, st);
  paintCardDl(key);
  let res = null;
  try {
    res = await api(endpoint, { method: 'POST' });
  } catch (err) { showAlert(err.message, alertId); }
  clearInterval(st.timer);
  if (!res || !saveFile(res.url, res.filename)) { cardDl.delete(key); paintCardDl(key); return; }
  st.done = true;
  paintCardDl(key);
  if (onDone) onDone(res);
  setTimeout(() => { if (cardDl.get(key) === st) { cardDl.delete(key); paintCardDl(key); } }, 2500);
}

function cardDlButton(tileEl, id, params, alertId) {
  tileEl._dlKey = cardDlKey(id, params);
  return iconBtn('tbtn-dl', t('download'), ICON_DL, (e) => {
    e.preventDefault(); e.stopPropagation();
    downloadFromCard(id, params, alertId);
  });
}

// --- AE and PR: the file goes to the playhead in After Effects or Premiere Pro (server/hosts.py) ---------
// The server prepares the file as Download does, keeps it in the Download tab's folder and hands it to the
// Shot Library extension in that app (hosts/). The buttons show only for an app where the extension is installed or
// has run on this Mac (GET /api/hosts, ready).
// While the server works the button spins; a second click on it starts nothing. Errors are the server's texts.
const HOSTS = { ae: false, pr: false };
const HOST_APPS = { ae: 'After Effects', pr: 'Premiere Pro' };
const hostBusy = new Map();   // key -> { done }

function hostSetup(info) {
  HOSTS.ae = !!(info && info.ae && info.ae.ready);
  HOSTS.pr = !!(info && info.pr && info.pr.ready);
  for (const h of Object.keys(HOSTS)) {
    $(`s-${h}`).hidden = !HOSTS[h];
    $(`s-${h}`).addEventListener('click', () => placeShot(h));
    $(`b-${h}`).addEventListener('click', () => placePicked(h));
  }
}

const hostKeys = () => Object.keys(HOSTS).filter((h) => HOSTS[h]);

function paintHost(key) {
  const st = hostBusy.get(key);
  for (const b of document.querySelectorAll('.tbtn-host')) {
    if (b._hostKey !== key) continue;
    b.disabled = !!(st && !st.done);
    b.classList.toggle('busy', !!(st && !st.done));
    b.classList.toggle('done', !!(st && st.done));
    if (st) b.innerHTML = st.done ? ICON_DONE : ICON_BUSY;
    else b.textContent = b._hostText;
  }
}

// What a placement left undone, for the alert line: the files went to the Download folder and not next to the
// project (and why), clips cut or left out at the comp's end, picked cards that could not be prepared, Premiere's own
// warnings. '' when everything went in.
function hostSummary(res) {
  const parts = [];
  if (res.fallback) parts.push(res.fallback);
  if (res.cut) parts.push(t('host_cut', { n: res.cut }));
  if (res.skipped) parts.push(t('host_skipped', { n: res.skipped }));
  for (const f of res.failed || []) parts.push(t('host_left_out', { title: f.title, error: f.message }));
  for (const w of res.warnings || []) parts.push(w);
  return parts.join(' ');
}

// What the AE and PR buttons last wrote in an alert line: the next press clears it, so a warning from an earlier
// press doesn't stay under one that went through. Other errors in the line stay. A success line (ok) goes after
// six seconds; a warning stays until the next press.
const hostLines = new Map();   // alert id -> { text, timer }

function setHostLine(id, text, ok = false) {
  const was = hostLines.get(id);
  if (was) clearTimeout(was.timer);
  hostLines.delete(id);
  const a = $(id);
  a.classList.remove('ok');
  if (!text) {
    if (was && a.textContent === was.text) showAlert('', id);
    return;
  }
  showAlert(text, id);
  if (ok) a.classList.add('ok');
  const line = { text, timer: 0 };
  if (ok) line.timer = setTimeout(() => { if (hostLines.get(id) === line) setHostLine(id, ''); }, 6000);
  hostLines.set(id, line);
}

// One press of AE or PR on a card: url is the server route for that host. A success shows briefly: in the line
// under a collection's title, elsewhere in the view's alert line.
async function sendToHost(url, alertId) {
  const key = url;
  if (hostBusy.has(key) && !hostBusy.get(key).done) return null;
  const st = { done: false };
  hostBusy.set(key, st);
  paintHost(key);
  setHostLine(alertId, '');
  let res = null;
  try {
    res = await api(url, { method: 'POST' });
  } catch (err) { setHostLine(alertId, err.message); }
  if (!res) { hostBusy.delete(key); paintHost(key); return null; }
  st.done = true;
  paintHost(key);
  const done = t('host_placed_card', { app: res.app, target: res.target || '' });
  const left = hostSummary(res);
  if (left) setHostLine(alertId, `${done} ${left}`);
  else if (alertId === 'board-alert') flashBoard(done);
  else setHostLine(alertId, done, true);
  setTimeout(() => { if (hostBusy.get(key) === st) { hostBusy.delete(key); paintHost(key); } }, 2500);
  return res;
}

// The AE and PR buttons of a card. route(host) is the server address for that host.
function hostButtons(route, alertId = 'alert') {
  return hostKeys().map((h) => {
    const label = t(`to_${h}`);
    const b = el('button', { type: 'button', class: 'tbtn tbtn-host', title: label, 'aria-label': label,
      onclick: (e) => { e.preventDefault(); e.stopPropagation(); sendToHost(route(h), alertId); } });
    b._hostKey = route(h);
    b._hostText = h.toUpperCase();
    b.textContent = b._hostText;
    if (hostBusy.has(b._hostKey)) requestAnimationFrame(() => paintHost(b._hostKey));
    return b;
  });
}

function shotHostRoute(id, params, board = null) {
  return (h) => {
    const p = new URLSearchParams(params);
    if (board) p.set('board', board);
    return `/api/hosts/${h}/shots/${encodeURIComponent(id)}?${p}`;
  };
}

// The last collection the user added a shot to on this site: a click on "+" on a card adds the shot
// straight to it. Remembered in the browser; a collection changed by the bridge is not put here, otherwise
// shots would go into another project.
const lastBoard = {
  get() { try { return JSON.parse(store.get('shots.board') || 'null'); } catch { return null; } },
  set(b) { store.set('shots.board', b ? JSON.stringify({ id: b.id, name: b.name }) : ''); paintCardBoards(); },
};

const quoted = (boards) => boards.map((b) => `“${b.name}”`).join(', ');

// The "+" button on result cards: a check mark if the shot is already in a collection (which one, in the tooltip).
// Archive shots (web/archive.js) get the mark only from adds made on this page: archive results don't carry it.
function paintCardBoards(only = null) {
  const last = lastBoard.get();
  for (const tile of document.querySelectorAll('#grid .tile, #w-grid .tile, #m-grid .tile, #x-grid .tile')) {
    const item = tile._item;
    const btn = tile.querySelector('.tbtn-add');
    if (!btn || (only && item !== only)) continue;
    const boards = item.boards || [];
    const label = boards.length ? t('in_board_card', { names: quoted(boards) })
      : last ? t('to_last_board', { name: last.name }) : t('to_board');
    tile.classList.toggle('in-board', boards.length > 0);
    btn.innerHTML = boards.length ? ICON_DONE : ICON_ADD;
    btn.title = label;
    btn.setAttribute('aria-label', label);
  }
}

// A click on "+" on a card: the whole shot goes straight to the last collection. The choice menu opens on a
// second click (the shot is already in a collection), on Shift-click, and the first time, before there is a
// last collection. An archive shot (item.clip, web/archive.js) goes the same way.
async function cardAdd(e, item) {
  const btn = e.currentTarget;
  const last = lastBoard.get();
  const seg = cardSeg(item);
  const menu = () => openBoardMenu(btn, seg, seg.clip || item.shot ? '' : t('bm_whole', { tc: item.tc_in, dur: secs(item.duration) }));
  if (e.shiftKey || !last || (item.boards || []).length || bm.open) { menu(); return; }
  btn.disabled = true;
  try {
    await boardAdd(last.id, seg);
    item.boards = [{ id: last.id, name: last.name }];
    S.boards = null;
    addedLine(btn.closest('.tile'), last.name, menu);
  } catch (err) {
    // The shot wasn't added: the menu offers the choice and shows the refusal. The last collection is forgotten only
    // when it was deleted; a network failure, a busy database or an archive shot the server has forgotten leave it alone.
    if (err.code === 'board_not_found') lastBoard.set(null);
    menu();
    bmNote(err.message, 'error');
  }
  btn.disabled = false;
  paintCardBoards(item);
}

// What a card adds: an archive shot by its id, a phrase said in a film as its range (saidTile), or the whole shot.
const cardSeg = (item) => (item.clip ? { clip: item.clip }
  : item.shot ? { shot: item.shot, to: item.to || '', start: item.shift_start, end: item.shift_end } : { shot: item.id });

// Where "+" put the shot, in place of the line under the frame for ADDED_MS, with Change to pick another collection.
// The line stays while the mouse is over it or Change has the keyboard focus.
const ADDED_MS = 3000;

function addedLine(tile, name, menu) {
  const cap = tile && tile.querySelector('.cap');
  if (!cap || cap.hidden) return;
  const line = el('span', { class: 'cap cap-added', role: 'status' }, el('span', { class: 'cap-t', text: t('card_added', { name }) }),
    el('button', { type: 'button', class: 'link-btn', text: t('card_change'), onclick: (e) => {
      e.preventDefault(); e.stopPropagation();
      back();
      menu();
    } }));
  const back = () => { line.remove(); cap.hidden = false; };
  const leave = () => {
    if (!line.isConnected) return;
    if (line.matches(':hover') || line.querySelector(':focus-visible')) setTimeout(leave, 500); else back();
  };
  cap.hidden = true;
  cap.after(line);
  setTimeout(leave, ADDED_MS);
}

// inHidden: a card of the Hidden shots window: no card buttons, Unhide shot instead, and Back from its shot page
// returns to the window.
function tileOf(item, i, inHidden = false) {
  const era = cardEra(item);
  const label = [title(item), cardFacts(item), era ? `${t('era')}: ${era}` : '', item.tc_in, secs(item.duration)].filter(Boolean).join(', ');
  const a = el('a', { class: 'tile', href: shotUrl(item.id, item.open_at), 'data-i': i, 'aria-label': label });
  a._item = item;
  const frame = el('div', { class: 'frame' },
    el('img', { src: item.thumbs[item.poster] || item.thumbs[0], alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' }));
  a.append(frame, cardCaption(item));
  cardOverlay(frame, item);
  // The source resolution in the frame corner, only when it is unusual: 4K or SD. HD is the common case,
  // and on every card it would say nothing. In the pill with the year, the card buttons would cover it
  // on a narrow screen.
  if (item.res && item.res !== 'HD' && !inHidden) frame.append(el('span', { class: 'res', text: item.res }));
  // The shot was hidden while the results were open: the tile stays in place but faded, as on the film strip.
  // A "hidden" mark in the corner alone isn't enough: after Back the shot would seem not hidden.
  if (item.hidden && !inHidden) {
    a.classList.add('gone');
    frame.append(el('span', { class: 'flag', text: t('hidden_flag') }));
  } else if (item.dialog) frame.append(el('span', { class: 'flag', text: t('dialog_flag') }));
  if (!inHidden) {
    const params = new URLSearchParams({ mode: 'exact', audio: '1' }).toString();
    // Leave the film out of the results: only in text search and in Similar.
    const leaveOut = ['text', 'similar'].includes(S.mode) && item.film ? iconBtn('tbtn-out', t('leave_out_film'), ICON_OUT, (e) => {
      e.preventDefault(); e.stopPropagation();
      const f = (S.st || readUrl()).f || {};
      if (!(f.not_film || []).includes(item.film)) filtersChanged({ f: setKey(f, 'not_film', [...(f.not_film || []), item.film]) });
    }) : null;
    if (leaveOut) a.append(el('span', { class: 'tile-top' }, leaveOut));
    // A shot hidden on its page stays here faded, without the button: it comes back from its page or Hidden shots.
    const hide = item.hidden ? null : iconBtn('tbtn-hide', t('hide'), ICON_HIDE, (e) => {
      e.preventDefault(); e.stopPropagation();
      hideOnCard(item, true);
    });
    frame.append(el('span', { class: 'tile-btns' },
      hide, cardDlButton(a, item.id, params), ...hostButtons(shotHostRoute(item.id, params)),
      iconBtn('tbtn-add', t('to_board'), ICON_ADD, (e) => {
        e.preventDefault(); e.stopPropagation();
        cardAdd(e, item);
      }, { 'aria-haspopup': 'dialog', 'aria-expanded': 'false' })));
    if (cardDl.has(a._dlKey)) requestAnimationFrame(() => paintCardDl(a._dlKey));
  }
  if (inHidden) {
    a.append(el('button', { type: 'button', class: 'btn btn-small restore', text: t('restore'), onclick: (e) => {
      e.preventDefault(); e.stopPropagation();
      unhideInWindow(item, a, e.currentTarget);
    } }));
  }
  hoverable(a);
  a.addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    stopHover();
    S.backTile = null;
    go(shotUrl(item.id, item.open_at), inHidden ? { fromHidden: true } : { fromList: true });
  });
  return a;
}

// Hide shot on a card: the shot goes at once, and its card turns into a thin line with Undo. A few seconds later the
// line leaves and the cards after it move up, but never under the mouse: a click meant for one card would then land
// on the next, so the line waits while the mouse is over the results or Undo has the keyboard focus. Later the shot
// comes back from the Hidden shots window.
const UNDO_MS = 6000;

async function hideOnCard(item, on) {
  if (hiding.has(item.id)) return;
  hiding.add(item.id);
  try {
    const res = await api(`/api/shots/${encodeURIComponent(item.id)}/hide`, { method: on ? 'POST' : 'DELETE' });
    showAlert('');
    stopHover();
    const held = $('grid').contains(document.activeElement);
    const now = markHidden(item.id, !!(res && res.hidden), true);
    if (held && now) (now.querySelector('.undo') || now).focus({ preventScroll: true });
  } catch (err) { showAlert(err.message); }
  hiding.delete(item.id);
}

function hiddenLine(item, i) {
  const line = el('div', { class: 'hidden-line', 'data-i': i }, el('span', { text: `${t('hidden_now')} ·` }),
    el('button', { type: 'button', class: 'link-btn undo', text: t('undo'), onclick: () => hideOnCard(item, false) }));
  const leave = () => {
    if (!line.isConnected) return;   // Undo, or other results
    if (S.view !== 'search' || $('grid').matches(':hover') || line.querySelector(':focus-visible')
      || $('more').disabled) { setTimeout(leave, 500); return; }   // disabled: the next batch is loading
    const at = S.items.indexOf(item);
    line.remove();
    if (at < 0) return;
    S.items.splice(at, 1);
    for (const x of $('grid').querySelectorAll('[data-i]')) if (+x.dataset.i > at) x.dataset.i -= 1;
    renderStatus();
  };
  setTimeout(leave, UNDO_MS);
  return line;
}

function hoverable(a) {
  scrubbable(a);
  a.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') startHover(a); });
  a.addEventListener('pointerleave', () => { if (hover.tile === a && document.activeElement !== a) stopHover(); });
  // From the keyboard the preview follows focus on the card, and on the buttons inside the card too.
  a.addEventListener('focusin', () => startHover(a));
  a.addEventListener('focusout', (e) => { if (!a.contains(e.relatedTarget) && hover.tile === a) stopHover(); });
}

// --- results -----------------------------------------------------------------------------------

function filterParams(st) {
  return writeFilters(new URLSearchParams(), st.f || {});
}

// more: a batch added to the results already shown ("Show more"); skip: how many first shots of the page are
// already in the grid (after a shot is hidden the server shifts the results).
async function loadPage(page, more = false, skip = 0) {
  const st = S.st;
  const seq = ++S.seq;
  const p = filterParams(st);
  p.set('page', page);
  p.set('size', GRID_PAGE);
  let data;
  try {
    if (S.mode === 'text') { p.set('q', st.q); data = await api(`/api/search?${p}`); }
    else if (S.mode === 'similar') data = await api(`/api/shots/${encodeURIComponent(st.similar)}/similar?${p}`);
    else if (S.mode === 'start') {
      if (S.seed != null) p.set('seed', S.seed);
      data = await api(`/api/showcase?${p}`);
      S.seed = data.seed;
    }
  } catch (err) {
    // An error of a request already replaced by another search doesn't belong to the new results.
    if (seq !== S.seq) return false;
    throw err;
  }
  if (seq !== S.seq) return false; // another search started while we waited
  if (!more) { S.items = []; S.page = 0; }
  const have = new Set(S.items.map((x) => x.id));
  S.items.push(...data.items.slice(skip).filter((x) => !have.has(x.id)));
  S.page = Math.max(S.page, page);
  S.hasMore = !!data.has_more;
  if (!more) {
    S.searchedAs = S.mode === 'text' ? data.searched_as || null : null;
    S.notTranslated = S.mode === 'text' ? data.not_translated || [] : [];
    S.noClose = S.mode === 'text' && !!data.no_close_match;
  }
  if (data.source) S.source = data.source;
  return true;
}

async function loadList(st) {
  stopHover();
  S.st = st; S.key = listKey(st); S.mode = modeOf(st);
  S.listUrl = S.mode === 'start' ? null : listKey(st);
  S.items = []; S.page = 0; S.hasMore = false; S.source = null;
  S.noClose = false;
  showAlert('');
  $('q').value = S.qDraft || (S.mode === 'text' ? st.q : '');
  if (!S.qDraft) queryDraft.set('');
  S.qDraft = '';
  syncFilters();
  S.searching = true;
  $('grid').replaceChildren();
  renderStatus();
  // Under text search results: the Moving Image Archive block (it searches by itself if the query was sent
  // to it in this tab; web/archive.js) and links to other sites' search. The archive request goes its own way:
  // the library results don't wait for it and don't break with it.
  // A query over the limit (only possible in a link: the input box won't take a longer one) would be refused
  // by the server: it doesn't go out, and there is one refusal, above the grid.
  const side = S.mode === 'text' && st.q.length <= MAX_QUERY ? st.q : '';
  mixReset(side);
  loadElsewhere(side);
  loadWords(side, st.f || {});
  try {
    if (await loadPage(1)) { S.searching = false; renderList(); }
  } catch (err) {
    S.searching = false;
    S.searchedAs = null;
    S.notTranslated = [];
    // The error first, then the grid: on a search error "Nothing found" is not shown.
    showAlert(err.message);
    renderList();
  }
}

// The user sent a query: Enter in the search box or a click on a theme. The panel filters stay, as users
// expect, and show as pills under the box. "Without <film>" applies to the results of one query: with new
// text the left-out films come back.
function searchFor(q) {
  const cur = S.st || readUrl();
  const f = q === cur.q ? cur.f : setKey(cur.f || {}, 'not_film');
  S.key = null;   // Enter again with the same text searches again
  sentAll(q);     // the archive block searches for it by itself (web/archive.js)
  navigate({ q, f }, { keepFilters: false });
}

async function loadMore() {
  if (!S.hasMore || $('more').disabled) return false;
  $('more').disabled = true;
  const before = S.items.length;
  try {
    // The server leaves out shots hidden after the list loaded (Hide shot), and all results after them move
    // forward: the next batch starts at the position equal to the number of visible shots, not at a new page.
    // Otherwise one shot would go missing for every hide.
    const shown = S.items.filter((x) => !x.hidden).length;
    const page = Math.floor(shown / GRID_PAGE) + 1;
    const skip = shown % GRID_PAGE;
    let ok = await loadPage(page, true, skip);
    if (ok && skip && S.hasMore) ok = await loadPage(page + 1, true);
    if (ok) appendTiles(before);
    return true;
  } catch (err) {
    // The first of two requests came: its shots get their tiles, or the counter and the arrows would count unseen ones.
    if (S.items.length > before) appendTiles(before);
    showAlert(err.message);
    return false;
  }
  finally { $('more').disabled = false; renderStatus(); }
}

// "Said in your films" under the library results: where the words of the query are said in a row (GET /api/speech, the
// speech that the speech pipeline recognized; nothing goes online). One word is said too often to help, so it takes
// two, in each part of "a | b". The query goes as typed: a dubbed film speaks the dub's language. Of the panel filters
// only Film counts here, with the folders and films left out. A card is the phrase itself, cut by its times: it opens,
// downloads and adds exactly that range.
const WORDS_SIZE = 48;   // the most the server gives
const WORDS = { items: [], more: false, shown: 0, seq: 0, hidden: new Set() };   // hidden: shots hidden on this page
const wordsIn = (q) => (q.match(/[\p{L}\p{N}'’]+/gu) || []).length;

async function loadWords(q, f) {
  const seq = ++WORDS.seq;
  Object.assign(WORDS, { items: [], more: false, shown: 0 });
  WORDS.hidden.clear();   // the answer leaves the hidden shots out by itself
  $('w-grid').replaceChildren();
  wordsRender();
  if (q.split('|').some((x) => wordsIn(x) < 2)) return;
  const p = new URLSearchParams({ say: q, in_a_row: '1', size: WORDS_SIZE });
  for (const k of ['film', 'not_film', 'not_folder']) for (const x of f[k] || []) p.append(k, x);
  let data = null;
  try { data = await api(`/api/speech?${p}`); } catch { /* no block: the results above don't depend on it */ }
  if (seq !== WORDS.seq || !data) return;
  WORDS.items = data.items || [];
  WORDS.more = data.count > WORDS.items.length;
  wordsShow(mixRows());
}

function wordsShow(n) {
  const to = Math.min(n, WORDS.items.length);
  for (let i = WORDS.shown; i < to; i++) $('w-grid').append(saidTile(WORDS.items[i]));
  WORDS.shown = Math.max(WORDS.shown, to);
  wordsFade();
  paintCardBoards();
  wordsRender();
}

// Phrases over a shot hidden since the search stay in their places, faded.
function wordsFade() {
  for (const x of $('w-grid').children) x.classList.toggle('gone', [...WORDS.hidden].some((id) => inPhrase(x._item, id)));
}

function wordsRender() {
  $('words').hidden = !WORDS.items.length;
  $('w-count').textContent = WORDS.items.length ? nOf('times_count', WORDS.items.length, WORDS.more) : '';
  $('w-more').hidden = WORDS.shown >= WORDS.items.length;
  wordsCount();
}

// The count next to the library count; a click scrolls to the block.
function wordsCount() {
  if (S.searching) return;   // the line is empty while the library is searched: renderStatus calls again
  srcCount('src-words', WORDS.items.length ? t('words_count', { n: nOf('times_count', WORDS.items.length, WORDS.more) }) : '', 'words', t('words_count_title'));
  $('status').parentElement.hidden = !$('status').childElementCount;
}

function saidTile(item) {
  const a = el('a', { class: 'tile', href: item.link, 'aria-label': `${item.text}, ${title(item)}, ${item.tc_in}` });
  a._item = item;
  const frame = el('div', { class: 'frame' }, item.thumbs.length
    ? el('img', { src: item.thumbs[item.poster], alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' }) : null);
  a.append(frame, cardCaption(item), el('span', { class: 'cap-said', title: item.text, text: `“${item.text}”` }));
  cardOverlay(frame, item);
  const params = new URLSearchParams({ mode: 'exact', audio: '1', start: String(item.shift_start), end: String(item.shift_end) });
  if (item.to) params.set('to', item.to);
  frame.append(el('span', { class: 'tile-btns' },
    cardDlButton(a, item.shot, params.toString()), ...hostButtons(shotHostRoute(item.shot, params.toString())),
    iconBtn('tbtn-add', t('to_board'), ICON_ADD, (e) => {
      e.preventDefault(); e.stopPropagation();
      cardAdd(e, item);
    }, { 'aria-haspopup': 'dialog', 'aria-expanded': 'false' })));
  if (cardDl.has(a._dlKey)) requestAnimationFrame(() => paintCardDl(a._dlKey));
  hoverable(a);
  a.addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    stopHover();
    S.backTile = a;
    go(item.link, { fromList: true, fromWords: true });
  });
  return a;
}

// "Search elsewhere": links to YouTube and stock site searches with the same query (in English, after the
// glossary), or to a site's search page when its address can't carry the query. The server builds the links
// (GET /api/elsewhere, server/elsewhere.py) but doesn't go there itself; the browser opens a site in a new tab
// only on a click, without our page's address.
const elsewhere = { seq: 0 };

async function loadElsewhere(q) {
  const seq = ++elsewhere.seq;
  const box = $('elsewhere');
  if (!q) { box.hidden = true; box.replaceChildren(); return; }
  let data = null;
  try { data = await api(`/api/elsewhere?${new URLSearchParams({ q })}`); } catch { /* no line */ }
  if (seq !== elsewhere.seq) return;
  box.replaceChildren();
  const links = (data && data.links) || [];
  box.hidden = !links.length;
  if (!links.length) return;
  box.append(el('span', { class: 'faint', text: t('elsewhere') }));
  for (const x of links) {
    const url = httpsUrl(x.url);          // every outside link on the page goes through the same check
    if (!url) continue;
    box.append(el('a', { href: url, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer',
      title: x.query ? t('elsewhere_title', { site: x.name, q: x.query }) : t('elsewhere_page', { site: x.name }),
      text: x.name }));
  }
}

function appendTiles(from) {
  const g = $('grid');
  for (let i = from; i < S.items.length; i++) g.append(tileOf(S.items[i], i));
  paintCardBoards();
  $('more').hidden = !S.hasMore;
  renderActive();
}

function renderList() {
  const g = $('grid');
  g.replaceChildren();
  appendTiles(0);
  if (!S.items.length && $('alert').hidden && !S.searching) {
    // An empty showcase without filters and an empty film list: the index isn't built yet, filters play no part.
    // The service works without films: one line and a way to the archives instead of the showcase,
    // and the themes under it, so the page isn't empty: a theme searches the archives.
    // The film list didn't load at the start: its error, not a library without films.
    const noFilms = S.mode === 'start' && !S.films.length && !activeFilters((S.st || readUrl()).f || {}).length;
    if (noFilms && filmsLoadError) g.append(el('p', { class: 'empty', text: filmsLoadError }));
    else if (noFilms && !$('nav-archives').hidden) {
      g.append(el('p', { class: 'empty' }, `${t('home_no_films')} `, el('a', { href: '/?view=archives', onclick: (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        go('/?view=archives');
      } }, t('home_to_archives'))));
      const groups = themeGroups();
      if (groups.length) g.append(el('div', { class: 'home-themes' }, ...groups));
    } else {
      const msg = noFilms ? t('films_empty') : S.mode === 'start' ? t('showcase_empty') : t('nothing');
      g.append(el('p', { class: 'empty', text: msg }));
    }
  }
  renderStatus();
  markNav();
}

function renderStatus() {
  const box = $('status');
  box.replaceChildren();
  const clear = () => el('button', { type: 'button', 'aria-label': t('clear'), title: t('clear'), text: '×',
    onclick: () => navigate({ q: $('q').value.trim() }) });
  if (S.mode === 'similar' && S.source) {
    const s = S.source;
    box.append(el('span', { class: 'mode' }, el('img', { src: s.thumbs[s.poster] || s.thumbs[0], alt: '' }),
      el('span', { text: `${t('mode_similar')}: ${title(s)}, ${s.tc_in}` }), clear()));
  }
  if (S.searching && S.mode !== 'start') {
    box.append(el('span', { class: 'pill' }, el('span', { class: 'dot' }), el('span', { text: t('searching') })));
  } else if (S.searching) {
    // the showcase loads fast: no "Searching…" pill
  } else if (S.mode !== 'start' && S.items.length) {
    box.append(el('span', { class: 'pill' }, el('span', { class: 'dot' }),
      el('span', { text: nOf('shots_count', S.items.length, S.hasMore) })));
  }
  renderActive();
  $('no-close').hidden = !(S.mode === 'text' && S.noClose && S.items.length && !S.searching);
  // "Searched as": while a new search runs the previous line stays (the grid under it doesn't jump),
  // and the answer replaces it. Other modes (showcase, Similar) have no such line.
  const sa = $('searched-as');
  // Words missing from the glossary went into the search in Russian: the line names them separately.
  const unknown = S.mode === 'text' ? S.notTranslated : [];
  const shown = S.mode === 'text' && (S.searchedAs || unknown.length);
  sa.hidden = !shown;
  sa.textContent = !shown ? '' : [
    S.searchedAs ? t('searched_as', { q: S.searchedAs }) : '',
    unknown.length ? t('not_translated', { words: unknown.join(', ') }) : '',
  ].filter(Boolean).join(' · ');
  wordsCount();   // how many times the words are said in the films
  mixCount(S.mode === 'text');   // the Moving Image Archive count next to the library count
  // An empty status line takes no space: the grid starts right under the search box.
  box.parentElement.hidden = !box.childElementCount;
}

// --- hidden shots --------------------------------------------------------------------------------
// A window over the search page, opened with the eye button next to Filters and built like the filters panel:
// Done, Escape and a click outside close it, and focus goes back to the button. It shows the shots hidden with
// Hide shot (GET /api/hidden, newest first) and, under them, the marks whose shots are no longer in the index.
// The answer comes whole; cards are added HID_PAGE at a time as the window scrolls. An open window is kept in its
// history entry (hidden: true), so Back from a shot opened in it shows it again, and /?view=hidden opens it over
// the search page.
const HID_PAGE = 60;
const hid = { items: [], orphans: [], shown: 0, y: 0, seq: 0 };

const hiddenOpen = () => !$('hidden-panel').hidden;

// focusId: the shot whose card gets focus once the window is drawn (Back from that shot's page).
async function openHidden(focusId = null) {
  const box = $('hidden-panel');
  if (box.hidden) {
    toggleFilters(false); toggleThemes(false);
    box.hidden = false;
    $('hidden-btn').setAttribute('aria-expanded', 'true');
    holdWidth($('search-form'), true);
    if (!(history.state && history.state.hidden)) history.replaceState({ ...(history.state || {}), hidden: true }, '', location.href);
  }
  const seq = ++hid.seq;
  let data;
  try {
    data = await api('/api/hidden');
  } catch (err) {
    if (seq === hid.seq) showAlert(err.message, 'hidden-alert');
    return;
  }
  if (seq !== hid.seq || !hiddenOpen()) return;
  showAlert('', 'hidden-alert');
  hid.items = data.items.filter((x) => x.shot).map((x) => x.shot);
  hid.orphans = data.items.filter((x) => !x.shot);
  renderHidden(focusId);
}

// byUser: Done, Escape or a click outside. Then the window starts from the top next time and its history entry
// forgets it. Leaving the page (a shot opened from the window, another section, Back) keeps both.
function closeHidden(byUser = false) {
  const box = $('hidden-panel');
  if (box.hidden) return;
  hid.y = $('h-body').scrollTop;
  hid.seq++;
  box.hidden = true;
  $('hidden-btn').setAttribute('aria-expanded', 'false');
  holdWidth($('search-form'), !$('filters').hidden || !$('themes').hidden);
  if (hover.tile && box.contains(hover.tile)) stopHover();
  if (!byUser) return;
  hid.y = 0; hid.shown = 0;
  if (history.state && history.state.hidden) history.replaceState({ ...history.state, hidden: false }, '', location.href);
}

function renderHidden(focusId = null) {
  const g = $('hidden-grid');
  // As many cards as were shown before, so Back from a shot finds the window scrolled where it was.
  const want = Math.max(hid.shown, HID_PAGE);
  g.replaceChildren();
  hid.shown = 0;
  addHidden(want);
  hiddenEmpty();
  renderOrphans();
  countHidden();
  $('h-body').scrollTop = hid.y;
  const i = focusId ? hid.items.findIndex((x) => x.id === focusId) : -1;
  const tile = i >= 0 && i < hid.shown ? [...g.children][i] : null;
  if (tile) requestAnimationFrame(() => tile.focus({ preventScroll: true }));
}

function addHidden(n = HID_PAGE) {
  const g = $('hidden-grid');
  const end = Math.min(hid.items.length, hid.shown + n);
  for (let i = hid.shown; i < end; i++) g.append(tileOf(hid.items[i], i, true));
  hid.shown = end;
}

// Near the bottom of the window the next cards come.
function moreHidden() {
  const b = $('h-body');
  if (hid.shown < hid.items.length && b.scrollTop + b.clientHeight > b.scrollHeight - 600) addHidden();
}

function hiddenEmpty() {
  if (!hid.items.length && !hid.orphans.length) $('hidden-grid').replaceChildren(el('p', { class: 'empty', text: t('hidden_empty') }));
}

function countHidden() {
  $('hidden-count').textContent = hid.items.length ? nOf('shots_count', hid.items.length) : '';
}

// Unhide shot on a card of the window: the card goes at once, focus moves to its neighbour.
async function unhideInWindow(item, tile, btn) {
  btn.disabled = true;
  try {
    await api(`/api/shots/${encodeURIComponent(item.id)}/hide`, { method: 'DELETE' });
  } catch (err) {
    btn.disabled = false;
    showAlert(err.message, 'hidden-alert');
    return;
  }
  showAlert('', 'hidden-alert');
  // The window may have been drawn again while the answer came: the card is looked up by its shot.
  const kids = [...$('hidden-grid').children];
  const at = kids.findIndex((k) => k._item && k._item.id === item.id);
  const card = at >= 0 ? kids[at] : tile;
  const next = at >= 0 ? kids[at + 1] || kids[at - 1] : null;
  if (hover.tile === card) stopHover();
  card.remove();
  const i = hid.items.findIndex((x) => x.id === item.id);
  if (i >= 0) { hid.items.splice(i, 1); if (i < hid.shown) hid.shown--; }
  markHidden(item.id, false);
  countHidden();
  hiddenEmpty();
  moreHidden();
  const back = next && next.isConnected ? next.querySelector('.restore') : null;
  (back || $('h-close')).focus();
}

function renderOrphans() {
  const box = $('orphans');
  box.replaceChildren();
  box.hidden = !hid.orphans.length;
  if (box.hidden) return;
  const ul = el('ul');
  for (const o of hid.orphans) {
    ul.append(el('li', {},
      // A film that left the index has no title here: its number stands in
      el('span', { text: title(o) || o.film }),
      el('span', { text: t('seconds', { s: `${num(o.start, 2)}–${num(o.end, 2)}` }) }),
      el('button', { type: 'button', class: 'btn btn-small', text: t('remove_mark'), onclick: async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          await api(`/api/hidden/${o.mark}`, { method: 'DELETE' });
        } catch (err) {
          btn.disabled = false;
          showAlert(err.message, 'hidden-alert');
          return;
        }
        showAlert('', 'hidden-alert');
        hid.orphans = hid.orphans.filter((x) => x.mark !== o.mark);
        renderOrphans();
        if (!hid.orphans.length) $('h-close').focus();
        hiddenEmpty();
      } })));
  }
  box.append(el('p', { text: t('orphans_lead') }), ul);
}

// --- filters ------------------------------------------------------------------------------------
// The panel is built from the server's description (GET /api/filters): five rows (color, era on screen,
// length, people, place), two check boxes and a collapsed section with the film choice. A row option's set field
// lists the API parameters it sets. The filter state lives only in the page address (st.f); the panel shows and
// changes it. The other parameters (film year, film type, genre, rights, resolution, aspect ratio, channel logo, order,
// other frame attributes) are not shown in the panel, but it understands them and names them on pills: saved links
// and the bridge use them.

const fname = (key) => (S.fdesc && S.fdesc.names[key]) || key;
const attrName = (key) => {
  const a = S.fdesc && S.fdesc.attrs.find((x) => x.key === key);
  return a ? a.name : key;
};
const valName = (k, v) => (S.fdesc && S.fdesc.names[`${k}.${v}`]) || String(v);
// The country where the film was shot (the catalog's country column): the country code as is, in capitals; mixed
// (shot around the world) and unknown in words. There is no panel filter, only a line on the shot page and a
// pill for the country parameter in the address.
const countryName = (v) => (/^[a-z]{2}$/i.test(v) ? String(v).toUpperCase() : valName('country', String(v).toLowerCase()));
// The description of a frame attribute (attrs) or just the parameter name (names): for the shot page.
const fdef = (key) => {
  if (!S.fdesc) return null;
  const a = S.fdesc.attrs.find((x) => x.key === key);
  if (a) return a;
  return S.fdesc.names[key] ? { name: S.fdesc.names[key] } : null;
};
const POS = ['has', 'no', 'prefer'];

function setKey(f, key, v) {
  const out = { ...f };
  if (v == null || v === '' || (Array.isArray(v) && !v.length)) delete out[key]; else out[key] = v;
  return out;
}

function toggleIn(f, key, v) {
  const cur = f[key] || [];
  return setKey(f, key, cur.includes(v) ? cur.filter((x) => x !== v) : [...cur, v]);
}

// An option is on if the address has everything it sets; null means the parameter must be absent.
function matches(f, set) {
  return Object.entries(set).every(([k, v]) => {
    if (Array.isArray(v)) return v.every((x) => (f[k] || []).includes(x));
    if (v == null) return f[k] == null || f[k] === '';
    return String(f[k] ?? '') === String(v);
  });
}

function unset(f, set) {
  let out = { ...f };
  for (const [k, v] of Object.entries(set)) {
    out = Array.isArray(v) ? setKey(out, k, (out[k] || []).filter((x) => !v.includes(x))) : setKey(out, k);
  }
  return out;
}

function apply(f, set) {
  let out = { ...f };
  for (const [k, v] of Object.entries(set)) {
    if (!Array.isArray(v)) { out = setKey(out, k, v == null ? '' : String(v)); continue; }
    if (POS.includes(k)) for (const p of POS) if (p !== k) out = setKey(out, p, (out[p] || []).filter((x) => !v.includes(x)));
    out = setKey(out, k, [...new Set([...(out[k] || []), ...v])]);
  }
  return out;
}

const decadesOf = (row) => row.values.map((v) => v.value);

// The era in the address is a list of decades. The slider shows from the first to the last chosen one.
function eraRange(f, row) {
  const all = decadesOf(row);
  const idx = (f.era || []).map((d) => all.indexOf(d)).filter((i) => i >= 0);
  return idx.length ? [Math.min(...idx), Math.max(...idx)] : [0, all.length - 1];
}

function eraText(f, row) {
  const all = decadesOf(row);
  const [a, b] = eraRange(f, row);
  if (!(f.era || []).length) return t('any');
  const name = (i) => row.values[i].name;
  return a === b ? name(a) : `${name(a)}–${name(b)}`;
}

// Active filters as pills: the name and how to clear it in one action.
function activeFilters(f) {
  const out = [];
  if (!S.fdesc) return out;
  const add = (label, clear) => out.push({ label, clear });
  let rest = { ...f };   // what no pill names yet
  for (const row of S.fdesc.rows) {
    if (row.type === 'decades') {
      if ((f.era || []).length) add(`${row.name}: ${eraText(f, row)}`, (g) => setKey(g, 'era'));
      rest = setKey(rest, 'era');
      continue;
    }
    for (const v of row.values) {
      if (!matches(f, v.set)) continue;
      // "Color: Color" reads oddly: if the value has the row's name, the pill is one word.
      add(v.name === row.name ? v.name : `${row.name}: ${v.name}`, (g) => unset(g, v.set));
      rest = unset(rest, v.set);
    }
  }
  for (const c of S.fdesc.checks) {
    if (!matches(f, c.set)) continue;
    add(c.name, (g) => unset(g, c.set));
    rest = unset(rest, c.set);
  }
  if ((rest.film || []).length) {
    const one = rest.film.length === 1 && S.films.find((x) => x.id === rest.film[0]);
    add(one ? title(one) : `${fname('film')}: ${nOf('films_count', rest.film.length)}`, (g) => setKey(g, 'film'));
  }
  // Folders switched off in the Film section, a pill for each; when one of many is left on, a pill that names it.
  const folders = rest.not_folder || [];
  const left = [...new Set(S.films.map((x) => x.folder || NO_FOLDER))].filter((x) => !folders.includes(x));
  if (folders.length > 3 && left.length === 1) {
    add(`${fname('film')}: ${left[0] === NO_FOLDER ? t('folder_none') : left[0]}`, (g) => setKey(g, 'not_folder'));
  } else for (const x of folders) {
    add(x === NO_FOLDER ? t('without_folder_none') : t('without_film', { name: x }),
      (g) => setKey(g, 'not_folder', (g.not_folder || []).filter((y) => y !== x)));
  }
  // Films left out with the card button: a pill for each, and × brings the film back.
  const without = rest.not_film || [];
  for (const id of without) {
    const film = S.films.find((x) => x.id === id);
    add(t('without_film', { name: film ? title(film) : id }),
      (g) => setKey(g, 'not_film', (g.not_film || []).filter((x) => x !== id)));
  }
  for (const k of ['type', 'kind', 'rights', 'era']) {
    if ((rest[k] || []).length) add(`${fname(k)}: ${rest[k].map((v) => valName(k, v)).join(', ')}`, (g) => setKey(g, k));
  }
  if ((rest.country || []).length) add(`${fname('country')}: ${rest.country.map(countryName).join(', ')}`, (g) => setKey(g, 'country'));
  if (rest.res === '4k') add(fname('res.only4k'), (g) => setKey(g, 'res'));
  else if (rest.res) add(`${fname('res')}: ${valName('res', rest.res)}`, (g) => setKey(g, 'res'));
  for (const k of ['aspect', 'color', 'mark']) {
    if (rest[k]) add(`${fname(k)}: ${valName(k, rest[k])}`, (g) => setKey(g, k));
  }
  if (rest.year) add(`${fname('year')}: ${rest.year.replace('-', '–')}`, (g) => setKey(g, 'year'));
  if (rest.min || rest.max) {
    const range = rest.min && rest.max ? `${rest.min}–${rest.max}` : rest.min ? `${t('from')} ${rest.min}` : `${t('to')} ${rest.max}`;
    add(`${fname('duration')}: ${t('seconds', { s: range })}`, (g) => setKey(setKey(g, 'min'), 'max'));
  }
  for (const p of POS) {
    for (const key of rest[p] || []) {
      add(`${attrName(key)}: ${fname(`pos.${p}`)}`, (g) => setKey(g, p, (g[p] || []).filter((x) => x !== key)));
    }
  }
  if (f.mix === '0') add(`${fname('mix')}: ${t('off')}`, (g) => setKey(g, 'mix'));
  const titlesDefault = S.fdesc.order ? !!S.fdesc.order.titles : true;
  if (f.titles != null && (f.titles === '1') !== titlesDefault) {
    add(`${fname('titles')}: ${f.titles === '1' ? t('on') : t('off')}`, (g) => setKey(g, 'titles'));
  }
  return out;
}

// A filter pill with its clear button, as above the results and in Archives (web/archive.js).
function filterPill(label, clear) {
  return el('span', { class: 'fchip' }, el('span', { text: label }),
    el('button', { type: 'button', class: 'x', 'aria-label': `${t('clear')}: ${label}`, title: t('clear'), text: '×', onclick: clear }));
}

// Pills above the results. Filters stay for the next query: next to them is a button that clears them all at once.
function renderActive() {
  const st = S.st || readUrl();
  const box = $('active');
  const list = ['text', 'similar', 'start'].includes(S.mode) ? activeFilters(st.f || {}) : [];
  box.replaceChildren(...list.map((a) => filterPill(a.label, () => filtersChanged({ f: a.clear(st.f || {}) }))));
  if (list.length) box.append(el('button', { type: 'button', class: 'link-btn', text: t('reset'), onclick: () => filtersChanged({ f: {} }) }));
  box.hidden = !list.length;
}

function syncFilters() {
  const st = S.st || readUrl();
  const n = activeFilters(st.f || {}).length;
  $('filter-badge').hidden = !n;
  $('filter-badge').textContent = n;
  renderPanel();
  renderActive();
}

function filtersChanged(patch) {
  const st = { ...(S.st || readUrl()), ...patch };
  navigate(st, { keepFilters: false });
}

const changeF = (fn) => filtersChanged({ f: fn({ ...((S.st || readUrl()).f || {}) }) });

// A panel toggle button: aria-pressed, and data-fk to bring focus back after a redraw.
function tog(label, pressed, fk, onclick) {
  return el('button', { type: 'button', class: 'tog', 'aria-pressed': String(!!pressed), 'data-fk': fk, text: label, onclick });
}

function frow(label, ...kids) {
  return el('div', { class: 'f-row' }, el('div', { class: 'f-label', text: label }),
    el('div', { class: 'f-ctl' }, ...kids));
}

// A row of "one of" options: pressing again clears the choice.
function choiceRow(row, f) {
  return frow(row.name, el('div', { class: 'togs', role: 'group', 'aria-label': row.name },
    ...row.values.map((v) => {
      const on = matches(f, v.set);
      return tog(v.name, on, `${row.key}=${v.value}`,
        () => changeF((g) => (on ? unset(g, v.set) : apply(row.values.reduce((h, x) => unset(h, x.set), g), v.set))));
    })));
}

// Era on screen: a slider with two handles over decades. The ends mean "any".
function eraRow(row, f) {
  const all = decadesOf(row);
  const [a, b] = eraRange(f, row);
  const max = all.length - 1;
  const out = el('span', { class: 'f-val', text: eraText(f, row) });
  const range = (v, fk, label) => el('input', { type: 'range', min: 0, max, step: 1, value: v, 'data-fk': fk,
    'aria-label': label, 'aria-valuetext': row.values[v].name });
  const lo = range(a, 'era-lo', `${row.name}, ${t('from')}`);
  const hi = range(b, 'era-hi', `${row.name}, ${t('to')}`);
  const track = el('div', { class: 'dual' }, el('span', { class: 'dual-fill' }), lo, hi);
  const paint = () => {
    let x = +lo.value, y = +hi.value;
    if (x > y) [x, y] = [y, x];
    track.style.setProperty('--a', `${(x / Math.max(1, max)) * 100}%`);
    track.style.setProperty('--b', `${(y / Math.max(1, max)) * 100}%`);
    out.textContent = x === 0 && y === max ? t('any') : x === y ? row.values[x].name
      : `${row.values[x].name}–${row.values[y].name}`;
    lo.setAttribute('aria-valuetext', row.values[+lo.value].name);
    hi.setAttribute('aria-valuetext', row.values[+hi.value].name);
  };
  const commit = () => {
    let x = +lo.value, y = +hi.value;
    if (x > y) [x, y] = [y, x];
    changeF((g) => setKey(g, 'era', x === 0 && y === max ? [] : all.slice(x, y + 1)));
  };
  for (const r of [lo, hi]) { r.addEventListener('input', paint); r.addEventListener('change', commit); }
  paint();
  return frow(row.name, el('div', { class: 'era' }, track, out));
}

function checkBox(def, f) {
  const on = matches(f, def.set);
  return el('label', { class: 'check' }, el('input', { type: 'checkbox', 'data-fk': `check=${def.key}`, checked: on,
    onchange: (e) => changeF((g) => (e.target.checked ? apply(g, def.set) : unset(g, def.set))) }),
  el('span', { text: def.name }));
}

// The films of the Film section by folder: the first level of the films folder, named as on the disk, and the films
// outside folders at the end. A check box is on where the search looks, for folders and films alike. A folder's box
// switches the whole folder (not_folder); a film's box leaves that film out (not_film) or brings it back, and a film
// of a folder that is off brings the folder back. A folder with some of its films left out shows a dash. A film's name
// searches that film only (film); with films picked that way, the other films' boxes add them to the pick or take them
// out of it, and a folder's box searches that folder alone (or, when all its films are picked, takes them out). An
// emptied pick goes back to the folders as they were. A library without folders is one plain list.
const NO_FOLDER = '/';   // what the server names the films outside folders

function filmChoice(films, f, wasOpen) {
  const byFilm = (f.film || []).length > 0;
  const folderOf = (x) => x.folder || NO_FOLDER;
  const folderOff = (x) => (f.not_folder || []).includes(folderOf(x));
  const searched = (x) => (byFilm ? f.film.includes(x.id) : !folderOff(x)) && !(f.not_film || []).includes(x.id);
  const only = (x) => changeF((h) => setKey(setKey(setKey(h, 'film', [x.id]), 'not_film'), 'not_folder',
    (h.not_folder || []).filter((y) => y !== folderOf(x))));
  const flip = (h, x) => {
    if (byFilm && searched(x)) return setKey(h, 'film', h.film.filter((y) => y !== x.id));
    if (searched(x)) return setKey(h, 'not_film', [...(h.not_film || []), x.id]);
    const g = setKey(setKey(h, 'not_film', (h.not_film || []).filter((y) => y !== x.id)), 'not_folder',
      (h.not_folder || []).filter((y) => y !== folderOf(x)));
    return byFilm ? setKey(g, 'film', [...new Set([...h.film, x.id])]) : g;
  };
  const row = (x) => el('label', { class: 'check' },
    el('input', { type: 'checkbox', 'data-fk': `film=${x.id}`, checked: searched(x), onchange: () => changeF((h) => flip(h, x)) }),
    el('button', { type: 'button', class: 'f-only', 'data-fk': `only=${x.id}`, title: t('film_only'),
      'aria-label': `${t('film_only')}: ${title(x)}`, text: title(x), onclick: (e) => { e.preventDefault(); only(x); } }),
    el('span', { class: 'y', text: filmFacts(x) }));
  const folders = new Map();
  for (const x of films) folders.set(folderOf(x), [...(folders.get(folderOf(x)) || []), x]);
  const names = [...folders.keys()].filter((x) => x !== NO_FOLDER).sort((x, y) => x.localeCompare(y, 'en'));
  if (!names.length) return films.map((x) => row(x));
  if (folders.has(NO_FOLDER)) names.push(NO_FOLDER);
  return names.map((name) => {
    const list = folders.get(name);
    const off = !byFilm && (f.not_folder || []).includes(name);
    const on = list.filter(searched).length;
    const label = name === NO_FOLDER ? t('folder_none') : name;
    const ids = new Set(list.map((x) => x.id));
    const box = el('input', { type: 'checkbox', 'data-fk': `folder=${name}`, checked: on === list.length, title: t('folder_on'),
      'aria-label': `${t('folder_on')}: ${label}`,
      onchange: () => changeF((h) => {
        const g = setKey(h, 'not_film', (h.not_film || []).filter((y) => !ids.has(y)));
        if (byFilm) {
          return on === list.length ? setKey(g, 'film', h.film.filter((y) => !ids.has(y)))
            : setKey(setKey(g, 'film'), 'not_folder', names.filter((x) => x !== name));
        }
        const rest = (g.not_folder || []).filter((y) => y !== name);
        return setKey(g, 'not_folder', on === list.length ? [...rest, name] : rest);
      }) });
    box.indeterminate = on > 0 && on < list.length;
    return el('details', { class: off ? 'f-folder off' : 'f-folder', 'data-folder': name,
      open: wasOpen.get(name) ?? ((on > 0 && on < list.length) || (byFilm && on > 0)) },
    el('summary', {}, box, el('span', { class: 'name', text: label }), el('span', { class: 'y', text: num(list.length, 0) })),
    el('div', { class: 'f-list' }, ...list.map((x) => row(x))));
  });
}

function renderPanel() {
  const body = $('f-body');
  if (!S.fdesc) { body.replaceChildren(); return; }
  const f = (S.st || readUrl()).f || {};
  const focus = document.activeElement && body.contains(document.activeElement) ? document.activeElement.dataset.fk : null;
  const scrolls = [...body.querySelectorAll('.f-films')].map((x) => x.scrollTop);
  const wasOpen = body.querySelector('.f-more') ? body.querySelector('.f-more').open : null;
  const foldersOpen = new Map([...body.querySelectorAll('.f-folder')].map((x) => [x.dataset.folder, x.open]));

  const rows = S.fdesc.rows.map((row) => (row.type === 'decades' ? eraRow(row, f) : choiceRow(row, f)));
  const checks = el('div', { class: 'f-checks' }, ...S.fdesc.checks.map((c) => checkBox(c, f)));

  // The collapsed section: the film choice, named after it ("Film").
  const moreKids = [];
  let moreOn = false;
  let moreName = '';
  for (const m of S.fdesc.more) {
    if (m.type !== 'films') continue;
    const films = [...m.values].sort((x, y) => title(x).localeCompare(title(y), 'en'));
    moreOn ||= !!((f.film || []).length || (f.not_folder || []).length);
    moreName = m.name;
    // The list spans the panel from the left edge, like the check boxes above it.
    moreKids.push(el('div', { class: 'f-films' }, ...filmChoice(films, f, foldersOpen)));
  }
  const more = el('details', { class: 'f-more' }, el('summary', {}, el('span', { text: moreName })), ...moreKids);
  more.open = wasOpen ?? moreOn;

  body.replaceChildren(...rows, checks, more);
  [...body.querySelectorAll('.f-films')].forEach((x, i) => { x.scrollTop = scrolls[i] || 0; });
  if (focus) {
    const back = [...body.querySelectorAll('[data-fk]')].find((x) => x.dataset.fk === focus);
    if (back) back.focus({ preventScroll: true });
  }
}

// --- themes ----------------------------------------------------------------------------------------

// Theme groups as rows of chips; a chip searches its query. Used by the Themes panel and the home page without films.
function themeGroups() {
  return (S.themes ? S.themes.groups : []).map((g) => el('div', { class: 't-group' },
    el('div', { class: 'label', text: g.name }),
    el('div', { class: 'chips t-chips' }, ...g.themes.map((th) => {
      const q = th.query;
      return el('button', { type: 'button', class: `chip${th.mark === 'few' ? ' few' : ''}`, text: q,
        title: th.mark === 'few' ? t('theme_few') : null,
        onclick: () => { toggleThemes(false); $('q').value = q; searchFor(q); } });
    }))));
}

function renderThemes() {
  $('themes-body').replaceChildren(...themeGroups());
}

function toggleThemes(open) {
  const box = $('themes');
  const show = open ?? box.hidden;
  if (show) toggleFilters(false);
  box.hidden = !show;
  $('themes-btn').setAttribute('aria-expanded', String(show));
  holdWidth($('search-form'), show || !$('filters').hidden);
  if (show) { renderThemes(); const first = box.querySelector('button'); if (first) first.focus(); }
}

// --- film gallery ---------------------------------------------------------------------------------

// The list of films is loaded once, at start. Its error stays on the Films screen; any other message there (a cut
// that failed while the user was on this screen) goes when the screen is opened again.
let filmsLoadError = '';

function openFilms() {
  showView('films');
  showAlert(filmsLoadError, 'films-alert');
  renderFilms();
}

// The films whose title has every word typed in the Film title box, in any order and without accents. What was typed
// stays while the page is open: after Back from a film the same films are on the screen.
const fold = (x) => String(x || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

function filmsByTitle() {
  const words = fold($('films-q').value).split(/\s+/).filter(Boolean);
  if (!words.length) return S.films;
  return S.films.filter((f) => {
    const names = fold(`${f.title_en || ''} ${f.title_ru || ''}`);
    return words.every((w) => names.includes(w));
  });
}

function renderFilms() {
  const films = filmsByTitle();
  $('films-q').hidden = !S.films.length;
  $('films-count').textContent = films.length ? nOf('films_count', films.length) : '';
  $('gallery').replaceChildren(...films.map((f) => {
    const frame = el('div', { class: 'frame' }, f.cover ? el('img', { src: f.cover, alt: '', loading: 'lazy', decoding: 'async' }) : null);
    const kids = [frame, el('span', { class: 'name', text: title(f) }),
      el('span', { class: 'm', text: `${filmFacts(f) || '—'} · ${hms(f.duration)} / ${nOf('shots_count', f.shots)}` })];
    if (!f.first_shot) return el('div', { class: 'film-tile' }, ...kids);
    // A film opens as regular results with this film chosen: all its shots in order in the grid.
    // There is no separate film page.
    const url = urlOf({ f: { film: [f.id] } });
    return el('a', { class: 'film-tile', href: url, onclick: (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      S.qDraft = '';                     // the film's shots, not the text typed before a reload
      go(url);
    } }, ...kids);
  }));
  if (!films.length && $('films-alert').hidden) {
    $('gallery').append(el('p', { class: 'empty', text: t(S.films.length ? 'films_none' : 'films_empty') }));
  }
}

// --- shot page --------------------------------------------------------------------------------------

let shotLoop = null;

// --- the original on the shot page --------------------------------------------------------------
// The shot page plays the film file itself (the server sends it in ranges, the player seeks to the shot),
// so the real quality of the source shows; the grid keeps the light proxy. With no original
// (the drive is not connected, the file is being checked or not found) or if the browser can't play it
// (container, codec), the proxy plays, with one line under the player saying why. The shot card comes anew on
// every open, so a connected drive is picked up without a reload.
const ORIGINAL_PREROLL = 0.2;   // s: preroll for the original (ShotLoop)
const origBad = new Set();   // films whose original this browser failed to play: until the page reloads

function shotSource(c) {
  const o = c.original || {};
  if (o.url && !origBad.has(c.film)) return { src: o.url, note: '' };
  return { src: c.proxy, note: t(`orig_${o.url ? 'unsupported' : (o.state || 'missing')}`) };
}

function isOriginal(v) {
  const o = S.card && S.card.original;
  return !!(o && o.url && v.src === new URL(o.url, location.href).href);
}

// Why the films folder is missing, by /api/health: 'offline' (its drive isn't connected), 'folder' (there is no
// such folder on a connected drive or on the Mac: a typo in films_dir or a moved folder), or null while it is there.
async function filmsGone() {
  const h = await api('/api/health');
  if (h.films_online !== false) return null;
  return h.films_missing === 'folder' ? 'folder' : 'offline';
}

// The shot card says only "missing" when the films folder itself is gone: the note then names films_dir instead of
// sending the person to look for one film.
async function checkFilmsFolder(c) {
  let gone = null;
  try { gone = await filmsGone(); } catch { return; }
  if (gone !== 'folder' || S.card !== c || (c.original || {}).state !== 'missing') return;
  c.original = { state: 'folder' };
  const { note } = shotSource(c);
  $('p-note').textContent = note;
  $('p-note').hidden = !note;
}

// A video error or a file without a picture (the browser decoded only the sound): back to the proxy.
async function originalFailed(why) {
  const c = S.card;
  if (!c || !isOriginal($('p-video'))) return;
  if (why === 'network') {
    let gone = null;
    try { gone = await filmsGone(); } catch { /* the next open asks again */ }
    if (S.card !== c) return;
    c.original = { state: gone || 'failed' };
  } else origBad.add(c.film);
  playShot();
}

function watchOriginal() {
  const v = $('p-video');
  v.addEventListener('error', () => {
    const code = v.error ? v.error.code : 0;
    if (code === 1) return;   // we aborted the load ourselves (the file changed)
    originalFailed(code === 2 ? 'network' : 'codec');
  });
  v.addEventListener('loadedmetadata', () => { if (!v.videoWidth) originalFailed('codec'); });
}

// The card of the shot at the other end of a range, with the phrases said in the whole range.
const rangeEnd = (id, to) => api(`/api/shots/${encodeURIComponent(to)}?to=${encodeURIComponent(id)}`);

async function openShot(st) {
  const id = st.shot;
  const key = [id, st.to, st.start, st.end, st.at].join('|');
  if (S.card && S.shotKey === key) return;
  stopHover();
  closeBoardMenu();
  const seq = ++S.shotSeq;
  showAlert('', 'shot-alert');
  let card;
  let other = null;
  try {
    // A link from a collection: a range up to shot to. Its edges are needed at once, and the strip may not hold it.
    [card, other] = await Promise.all([api(`/api/shots/${encodeURIComponent(id)}`),
      st.to && st.to !== id ? rangeEnd(id, st.to).catch(() => null) : null]);
  } catch (err) {
    if (seq !== S.shotSeq) return;
    closeShot();
    $('v-shot').classList.add('broken');
    showAlert(err.message, 'shot-alert');
    return;
  }
  if (seq !== S.shotSeq) return;
  $('v-shot').classList.remove('broken');
  S.card = card;
  S.shotKey = key;
  // The moment comes rounded to 4 decimals: on the last frame it can equal the shot end, and it stays.
  S.moment = st.at != null && st.at >= card.start && st.at <= card.end ? st.at : null;
  S.edit = { start: st.start || 0, end: st.end || 0 };
  S.sel = other && other.film === card.film ? { to: other.id, x: other, speech: other.speech } : null;
  clampEdit();
  renderShot();
  playShot();
  if ((card.original || {}).state === 'missing') checkFilmsFolder(card);
  const sp = S.strip;
  if (sp && sp.film === card.film && sp.items.some((x) => x.id === card.id)) markStrip(true);
  else loadStrip(card);
}

// focus: 'start' shows the first frame and holds it; 'end' plays the last one and a half
// seconds and holds the last frame. Without focus the range loops from the start, or from the found moment
// of a long shot (S.moment) when it is inside the range.
function playShot(focus = null) {
  if (shotLoop) shotLoop.stop();
  const c = S.card;
  const sel = selection();
  $('p-poster').src = c.thumbs[c.poster] || c.thumbs[0] || '';
  if (c.width && c.height) $('p-player').style.aspectRatio = `${c.width} / ${c.height}`;
  $('p-play').textContent = t('pause');
  const source = shotSource(c);
  $('p-note').textContent = source.note;
  $('p-note').hidden = !source.note;
  const piece = { id: c.id, src: source.src, fps: c.fps, start: sel.start, end: sel.end };
  const moment = !focus && S.moment != null && S.moment >= sel.start && S.moment <= sel.end ? S.moment : null;
  S.head = null;
  S.stepTo = null;
  const loop = shotLoop = new ShotLoop($('p-video'), $('p-canvas'), piece, {
    preroll: source.src === c.proxy ? 0 : ORIGINAL_PREROLL,
    startAt: focus === 'end' ? Math.max(sel.start, sel.end - 1.5) : moment != null ? momentStart(moment, sel.start, sel.end) : null,
    startHold: focus === 'start' ? 900 : 0,
    endHold: focus === 'end' ? 900 : 0,
    onFrame: (time) => {
      $('p-pos').textContent = tc((time - sel.start) * c.fps, c.fps);
      trackHead(time);
      S.head = sel.lo + Math.round((time - sel.start) * c.fps);
      if (!loop.seeking) S.stepTo = null;
    },
  }).start();
}

// --- keys of the player: I, O and the frame step --------------------------------------------
// The frame on screen is S.head, a film frame position counted from the start of what loops, so it fits both
// the original and the proxy. A step asked for and not on screen yet is S.stepTo: a held key counts from it and
// loses no frames.

// , and . stop the player and step it one frame back or forward, over real frames in a film with a cadence, as
// the "1 frame" buttons do. The step stays inside what loops and goes no further than the player can show paused
// (reach): otherwise S.stepTo would name a frame that never comes on screen, and I or O would take it. At that
// frame "." does nothing.
function stepFrame(dir) {
  const c = S.card;
  const from = S.stepTo ?? S.head;
  if (!c || !shotLoop || from == null) return;
  if (!shotLoop.paused) togglePlay();
  const sel = selection();
  const last = Math.min(sel.hi - 1, sel.lo + Math.floor((shotLoop.reach() - sel.start) * c.fps + 1e-6));
  const to = Math.max(sel.lo, Math.min(last, frameStep(c, from, dir)));
  if (dir > 0 ? to <= from : to >= from) return;
  S.stepTo = to;
  shotLoop.jump(sel.start + (to - sel.lo + 0.3) / c.fps, false);
}

// I puts In on the frame on screen, O puts Out there (Out is the last frame that goes into the file), as if the
// edge was moved there with the buttons. In a film with a cadence In goes back to the real frame where the picture
// on screen starts, and Out takes in the repeats of that picture.
function markEdge(edge) {
  const c = S.card;
  let at = S.stepTo ?? S.head;
  if (!c || at == null) return;
  const sel = selection();
  if (edge === 'start') {
    for (let k = 0; k < 8 && at > sel.lo && !isRealFrame(c, at); k++) at--;
    if (at !== sel.lo) shiftEdge('start', at - sel.lo);
  } else {
    const hi = Math.min(sel.hi, frameStep(c, at, 1));
    if (hi !== sel.hi) shiftEdge('end', hi - sel.hi);
  }
}

// The four keys by their place on the keyboard when the layout gives a letter that isn't Latin (KeyI in a
// Cyrillic layout), so they work without switching the layout. With Shift a comma gives "<" and does nothing.
const PLAYER_KEYS = { KeyI: 'i', KeyO: 'o', Comma: ',', Period: '.' };
const playerKey = (e) => (e.key.length === 1 && e.key.charCodeAt(0) < 128 ? e.key.toLowerCase() : PLAYER_KEYS[e.code]);

// --- In and Out ------------------------------------------------------------------------------
// In and Out move by frames and by seconds, both ways and past the shot edges into the neighbouring shots.
// The shift is kept in film frames (positions on the grid of its frame rate) and goes to the server as is:
// start shifts the first frame, end shifts the end. A second is as many frames as a timecode second has
// (24 at 23.976). The player loops exactly what will go into the file.

// What is selected before the shift: the open shot or the range from it to a shot chosen with Shift-click.
function selBase() {
  const c = S.card;
  const one = { lo: c.start_frame, hi: c.end_frame, start: c.start, end: c.end, shots: 1 };
  const other = S.sel && (S.sel.x || (S.strip && S.strip.items.find((x) => x.id === S.sel.to)));
  if (!other) return one;
  const [a, b] = other.start < c.start ? [other, c] : [c, other];
  const inStrip = S.strip && S.strip.film === c.film ? S.strip.items.filter((x) => x.start >= a.start && x.start <= b.start).length : 0;
  const shots = Math.max(inStrip, 2);
  return { lo: a.start_frame, hi: b.end_frame, start: a.start, end: b.end, shots, first: a, last: b };
}

// Shift-click on the strip: a range from the open shot to this one. An edge shift is kept if that edge of the
// range didn't change. Shift-click on the open shot clears the selection.
function selectTo(id) {
  const before = selBase();
  const x = id && S.strip && S.strip.items.find((it) => it.id === id);
  const sel = S.sel = id && id !== S.card.id ? { to: id, x } : null;
  if (sel) rangeEnd(S.card.id, id).then((c) => { sel.speech = c.speech; if (S.sel === sel) renderSaid(); }, () => {});
  const after = selBase();
  if (after.lo !== before.lo) S.edit.start = 0;
  if (after.hi !== before.hi) S.edit.end = 0;
  clampEdit();                 // a kept shift may now sit past the other edge: then the range has no shift
  renderSel();
  renderEdit();
  renderDownload();
  playShot();
}

function renderSel() {
  const c = S.card;
  if (!c) return;
  const b = selBase();
  const range = b.shots > 1 || !!S.sel;
  for (const a of $('strip').children) {
    const x = S.strip && S.strip.items.find((it) => it.id === a.dataset.id);
    a.classList.toggle('sel', range && !!x && x.start >= b.start - 1e-6 && x.end <= b.end + 1e-6);
  }
  const info = $('sel-info');
  info.classList.toggle('on', range);
  info.textContent = range ? t('sel_info', { n: nOf('shots_count', b.shots), tc_in: tc(b.lo, c.fps), tc_out: tc(b.hi - 1, c.fps),
    dur: secs((b.end - b.start)) }) : t('sel_hint');
  $('sel-clear').hidden = !range;
  $('s-dl').textContent = range ? t('download_range', { n: nOf('shots_count', b.shots) }) : t('download');
  renderSaid();
}

function selection() {
  const c = S.card;
  const b = selBase();
  const lo = b.lo + S.edit.start;
  const hi = b.hi + S.edit.end;
  // Shot edges have exact timestamps; moved edges have a grid position.
  const time = (slot) => (slot === b.lo ? b.start : slot === b.hi ? b.end : slot / c.fps);
  return { lo, hi, start: time(lo), end: time(hi), frames: hi - lo, base: b };
}

// Real frames of a film recorded at a higher frame rate than its real one (server/cadence.py): position i is a
// new frame if floor((i - phase) * q) is greater than for i - 1, q = real_fps / fps. "1 frame" steps over
// such positions; "1 s" lands on the nearest real frame after the step. In a regular film every
// position is a frame.
function isRealFrame(c, i) {
  if (!c.real_fps || c.cadence_phase == null || c.real_fps >= c.fps * 0.99) return true;
  const q = c.real_fps / c.fps;
  const ph = c.cadence_phase;
  return Math.floor((i - ph) * q) > Math.floor((i - 1 - ph) * q);
}

// An edge shift in real frames: how many there are between the shot edge and the moved edge.
function realShift(c, from, shift) {
  if (!shift || !c.real_fps || c.real_fps >= c.fps * 0.99) return shift;
  const [a, b] = shift > 0 ? [from + 1, from + shift] : [from + shift + 1, from];
  let n = 0;
  for (let i = a; i <= b; i++) if (isRealFrame(c, i)) n++;
  return shift > 0 ? n : -n;
}

function frameStep(c, slot, dir, seconds = false) {
  let i = slot + dir * (seconds ? Math.max(1, Math.round(c.fps)) : 1);
  for (let k = 0; k < 8 && !isRealFrame(c, i); k++) i += dir;
  return i;
}

function shiftEdge(edge, delta) {
  const c = S.card;
  if (!c) return;
  const b = selBase();
  const lo0 = c.film_first_frame ?? 0;
  const hi0 = c.film_end_frame ?? b.hi;
  if (edge === 'start') {
    const lo = Math.max(lo0, Math.min(b.lo + S.edit.start + delta, b.hi + S.edit.end - 1));
    S.edit.start = lo - b.lo;
  } else {
    const hi = Math.min(hi0, Math.max(b.hi + S.edit.end + delta, b.lo + S.edit.start + 1));
    S.edit.end = hi - b.hi;
  }
  renderEdit();
  dlHint();
  playShot(edge);
}

// Shifts from the page address (start, end) stay within the film; if the start is not before the end, the whole
// shot without shifts. Otherwise In could sit past the end of the film and the length would be zero.
function clampEdit() {
  const c = S.card;
  const b = selBase();
  const lo0 = c.film_first_frame ?? 0;
  const hi0 = c.film_end_frame ?? b.hi;
  const lo = Math.max(lo0, b.lo + S.edit.start);
  const hi = Math.min(hi0, b.hi + S.edit.end);
  S.edit = lo < hi ? { start: lo - b.lo, end: hi - b.hi } : { start: 0, end: 0 };
}

function resetEdit() {
  S.edit = { start: 0, end: 0 };
  renderEdit();
  dlHint();
  playShot();
}

function shiftText(n) {
  if (!n) return '';
  const sign = n > 0 ? '+' : '−';
  return sign + t('shift_frames', { n: Math.abs(n) }).replace(String(Math.abs(n)), num(Math.abs(n), 0));
}

// The right column: the shot's number and the length of what is selected now and will go into the file (a shot, a shot
// with moved edges, or a range of several shots). In and Out are under the player.
function renderShotFacts(sel) {
  const c = S.card;
  const sp = S.strip;
  const at = sp && sp.film === c.film ? sp.items.findIndex((x) => x.id === c.id) : -1;
  facts($('s-shot'), [
    ['shot', at >= 0 ? t('shot_pos', { i: num(sp.offset + at + 1, 0), n: num(sp.total, 0) }) : `#${c.shot_no}`],
    ['length', `${secs(sel.end - sel.start)} · ${t('frames', { n: sel.frames })}`],
    ['source', `${c.width}×${c.height} · ${c.fps_text} ${t('fps')}` +
      (c.real_fps ? ` · ${t('real_fps', { fps: num(c.real_fps, 3).replace(/[,.]?0+$/, '') })}` : '')],
    c.bw || c.narrow ? ['picture', [c.bw ? valName('color', 'bw') : '', narrowName(c)].filter(Boolean).join(', ')] : null,
  ]);
}

// A narrow shot: a narrow file with its proportion, or a narrower picture with bars inside a wide frame.
function narrowName(c) {
  if (!c.narrow) return '';
  if (c.pillarbox) return t('narrow_bars');
  const r = Number(c.aspect);
  return r > 0 ? t('narrow_file', { ratio: num(r, 2) }) : t('narrow');
}

function renderEdit() {
  const c = S.card;
  if (!c) return;
  const sel = selection();
  renderShotFacts(sel);
  $('t-in').textContent = tc(sel.lo, c.fps);
  $('t-out').textContent = tc(sel.hi - 1, c.fps);    // the last frame, like a shot's Out
  $('t-in-shift').textContent = shiftText(realShift(c, sel.base.lo, S.edit.start));
  $('t-out-shift').textContent = shiftText(realShift(c, sel.base.hi, S.edit.end));
  $('t-reset').hidden = !S.edit.start && !S.edit.end;
  $('p-len').textContent = tc(sel.frames, c.fps);
  // The track: the shot as a frame, the selected range filled, with a margin around.
  const lo = Math.min(sel.lo, sel.base.lo);
  const hi = Math.max(sel.hi, sel.base.hi);
  const pad = Math.max(Math.round(c.fps), Math.round((hi - lo) * 0.15));
  const a = lo - pad;
  const w = hi + pad - a;
  const put = (id, x0, x1) => { const e = $(id); e.style.left = `${(x0 - a) / w * 100}%`; e.style.width = `${(x1 - x0) / w * 100}%`; };
  put('t-shot', sel.base.lo, sel.base.hi);
  put('t-sel', sel.lo, sel.hi);
  const mark = $('t-at');
  mark.hidden = S.moment == null;
  if (S.moment != null) mark.style.left = `${(S.moment * c.fps - a) / w * 100}%`;
  S.trackSpan = { a, w };
  trackHead(sel.start);
}

// A click on the bar jumps to that point of the shot, dragging shows the frames under the mouse; after
// release the shot plays on unless it was paused. The bar is wider than the shot by a margin at the edges:
// a click in the margin goes to the edge of the range.
function setupSeek() {
  const track = $('t-track');
  let drag = false;
  const timeAt = (e) => {
    const r = track.getBoundingClientRect();
    const x = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    return (S.trackSpan.a + x * S.trackSpan.w) / S.card.fps;
  };
  const move = (e, play) => {
    if (!shotLoop || !S.card || !S.trackSpan) return;
    const time = timeAt(e);
    S.stepTo = null;
    shotLoop.jump(time, play);
    const sel = selection();
    trackHead(Math.min(Math.max(time, sel.start), sel.end));
  };
  track.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    drag = true;
    track.setPointerCapture(e.pointerId);
    move(e, false);
  });
  track.addEventListener('pointermove', (e) => { if (drag) move(e, false); });
  const end = (e) => {
    if (!drag) return;
    drag = false;
    move(e, true);
  };
  track.addEventListener('pointerup', end);
  track.addEventListener('pointercancel', end);
}

function trackHead(time) {
  const c = S.card;
  if (!c || !S.trackSpan) return;
  const x = (time * c.fps - S.trackSpan.a) / S.trackSpan.w * 100;
  $('t-head').style.left = `${Math.max(0, Math.min(100, x))}%`;
}

function closeShot() {
  S.shotSeq++;
  if (shotLoop) shotLoop.stop();
  shotLoop = null;
  if ($('p-video').getAttribute('src')) { $('p-video').removeAttribute('src'); $('p-video').load(); }
  $('p-poster').removeAttribute('src');
  S.card = null;
  S.shotKey = '';
  S.moment = null;
  clearTimeout(boardHintTimer);
}

const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1);

function facts(box, rows) {
  box.replaceChildren(...rows.filter(Boolean).flatMap(([k, v]) => [el('dt', { text: t(k) }), el('dd', { text: String(v) })]));
}

// The film catalog stores rights as a code (copyrighted, public_domain). An unknown value is shown as is.
function rightsLabel(code) {
  if (!code) return t('rights_unknown');
  const key = 'rights_' + code;
  const text = t(key);
  return text === key ? code : text;
}

function renderShot() {
  const c = S.card;
  if (!c) return;
  document.title = `${title(c)} · ${c.tc_in} · ${t('title')}`;
  $('s-title').textContent = title(c);
  const line = typeof c.caption === 'string' ? c.caption : '';   // what the shot shows, when pipeline captions made it
  $('s-line').textContent = line;
  $('s-line').hidden = !line;
  facts($('s-film'), [
    ['year', c.year ?? '—'],
    c.type ? ['type', capital(c.type)] : null,
    c.era && c.era.length ? ['era', c.era.map((d) => t('decade', { d })).join(', ')] : null,
    // The catalog's mixed column: archive next to new filming, so this shot can be older or newer than the film.
    c.mixed ? ['footage', t('footage_mixed')] : null,
    // Where the film was shot, from the catalog: the first country is the main one. Unknown means no line.
    c.country && c.country.length ? ['country', c.country.map(countryName).join(', ')] : null,
    c.director ? ['director', c.director] : null,
    ['rights', capital(rightsLabel(c.rights))],
    c.attribution ? ['attribution', c.attribution] : null,
    // Burned into the film's picture (the channel logo from the index and the burned-in mark in the catalog notes):
    // it may not be in every shot.
    c.burned_in && c.burned_in.length ? ['burned_in', t('burned_check', { what: c.burned_in.map((k) => t('burned_' + k)).join(', ') })] : null,
  ]);
  renderShotAttrs(c);
  $('p-pos').textContent = tc(0, c.fps);
  renderEdit();
  renderSel();
  $('s-hide').textContent = c.hidden ? t('restore') : t('hide');
  $('s-hide').disabled = hiding.has(c.id);
  $('s-hide-note').textContent = c.hidden ? t('hidden_done') : t('hide_hint');
  renderDownload();
  renderCtx();
}

// What is said during the shot or the selected range (pipeline speech), one phrase a line; a click on a phrase puts In
// and Out around it. Nothing when the film has no recognized speech.
function renderSaid() {
  const box = $('s-said');
  const speech = (S.sel && S.sel.speech) || S.card.speech;
  if (box._speech === speech) return;   // the film strip is loading: the lines stay under the mouse and the focus
  box._speech = speech;
  const said = Array.isArray(speech) ? speech.filter((x) => x && typeof x.text === 'string') : [];
  box.hidden = !said.length;
  box.replaceChildren(...(said.length ? [el('span', { class: 'label', text: t('said') }), ...said.map((x) => el('button', {
    type: 'button', class: 'said-line', title: t('said_cut'), text: x.text, onclick: () => cutPhrase(x) }))] : []));
}

// In and Out around a phrase, in whole frames, as the search by words cuts it (server/library.py, _said_item). A phrase
// may start or end outside the shot: the edges then move into the neighbouring shots.
function cutPhrase(x) {
  const c = S.card;
  if (!c) return;
  const b = selBase();
  S.edit = { start: Math.floor(x.start * c.fps) - b.lo, end: Math.ceil(x.end * c.fps) - b.hi };
  clampEdit();
  renderEdit();
  dlHint();
  playShot();
}

// What the filters see in the frame, in small print: the no= filter hides the shot by it.
// Without the filter descriptions (they didn't load) a feature has no name: it is left out, not shown as its key.
function renderShotAttrs(c) {
  const on = (c.attrs || []).filter((a) => a.on).map((a) => fdef(a.key)?.name).filter(Boolean);
  if (c.subs && fdef('subs')?.name) on.push(fdef('subs').name);
  const box = $('s-attrs');
  box.hidden = !on.length;
  box.replaceChildren(el('span', { class: 'label', text: `${t('frame_attrs')}: ` }), el('span', { text: on.join(', ') }));
}

// The list the shot page was opened from: the results, or the Hidden shots window (which loads whole).
function ctxList() {
  const st = history.state;
  if (st && st.fromHidden) return { items: hid.items, more: false };
  if (st && st.fromWords && S.key) return { items: [], more: false };   // a phrase: only the way back, no "n of N"
  return st && st.fromList && S.key ? { items: S.items, more: S.hasMore } : null;
}

function ctxIndex() {
  const list = ctxList();
  return list && S.card ? list.items.findIndex((x) => x.id === S.card.id) : -1;
}

function ctxBoard() {
  const st = history.state;
  return st && st.fromBoard && S.card && S.board && S.board.id === st.fromBoard && S.board.items[st.item] ? st.item : -1;
}

function boardStep(i, delta) {
  const items = S.board.items;
  for (let j = i + delta; j >= 0 && j < items.length; j += delta) if (items[j].link) return j;
  return -1;
}

// If the shot was opened from results: "Back to results" and paging through the results right from the shot page.
// If from a collection: "Back to collection" and paging through its shots.
function renderCtx() {
  const b = ctxBoard();
  const list = ctxList();
  const i = b < 0 ? ctxIndex() : -1;
  // A shot reached along the film strip may not be in the list: the way back stays, the counter and arrows go.
  $('ctx').hidden = b < 0 && !(list && S.card);
  $('ctx-nav').hidden = i < 0 && b < 0;
  if (b >= 0) {
    $('ctx-back-text').textContent = t('back_to_board');
    $('ctx-prev').title = t('prev_item'); $('ctx-prev').setAttribute('aria-label', t('prev_item'));
    $('ctx-next').title = t('next_item'); $('ctx-next').setAttribute('aria-label', t('next_item'));
    $('ctx-pos').textContent = t('result_pos', { i: b + 1, n: S.board.items.length });
    $('ctx-prev').disabled = boardStep(b, -1) < 0;
    $('ctx-next').disabled = boardStep(b, 1) < 0;
    return;
  }
  // The showcase and the Hidden shots window: just "Back"
  const plain = S.mode === 'start' || (history.state && history.state.fromHidden);
  $('ctx-back-text').textContent = t(plain ? 'back' : 'back_to_results');
  $('ctx-prev').title = t('prev_result'); $('ctx-prev').setAttribute('aria-label', t('prev_result'));
  $('ctx-next').title = t('next_result'); $('ctx-next').setAttribute('aria-label', t('next_result'));
  if (i < 0) return;
  $('ctx-pos').textContent = t('result_pos', { i: i + 1, n: `${list.items.length}${list.more ? '+' : ''}` });
  $('ctx-prev').disabled = i === 0;
  $('ctx-next').disabled = i >= list.items.length - 1 && !list.more;
}

async function stepResult(delta) {
  const b = ctxBoard();
  if (b >= 0) {
    const j = boardStep(b, delta);
    if (j >= 0) go(S.board.items[j].link, { ...history.state, item: j }, { replace: true });
    return;
  }
  const i = ctxIndex();
  if (i < 0) return;
  const j = i + delta;
  const c = S.card;
  if (j >= ctxList().items.length && ctxList().more) {
    await loadMore();
    if (S.card !== c || !ctxList()) return;      // the person left the shot while the next results loaded
  }
  const items = ctxList().items;
  if (j < 0 || j >= items.length) return;
  switchShot(items[j].id, items[j].open_at);
}

function switchShot(id, at = null) {
  go(shotUrl(id, at), history.state, { replace: true });
}

// --- film strip ------------------------------------------------------------------------------------
// Loads in batches: first the page with the chosen shot, the neighbouring ones on scrolling to an edge.

async function loadStrip(card) {
  const sp = { film: card.film, items: [], lo: 0, offset: 0, total: 0, hasMore: false, busy: false, pos: 0 };
  S.strip = sp;
  $('strip').replaceChildren();
  $('strip-count').textContent = '';
  let data;
  try {
    data = await api(`/api/films/${encodeURIComponent(card.film)}/shots?at=${encodeURIComponent(card.id)}&size=${STRIP_PAGE}`);
  } catch (err) {
    if (S.strip === sp) showAlert(err.message, 'shot-alert');
    return;
  }
  if (S.strip !== sp) return;
  sp.items = data.items; sp.lo = data.page; sp.offset = (data.page - 1) * STRIP_PAGE;
  sp.total = data.total; sp.hasMore = data.has_more; sp.pos = data.position ?? 0;
  renderStrip();
  markStrip(false);
  renderShot();
  // The shot is at the start of its strip page: the scroll is already at the left edge and no scroll event will
  // come, so the earlier shots are loaded at once.
  onStripScroll();
}

function stripItem(x) {
  return el('a', {
    href: shotUrl(x.id), 'data-id': x.id, title: `#${x.shot_no} · ${x.tc_in} · ${secs(x.duration)}`,
    class: x.hidden ? 'gone' : null,
    onclick: (e) => {
      if (e.shiftKey && e.button === 0 && S.card && S.card.film === x.film) {
        e.preventDefault();
        selectTo(S.sel && S.sel.to === x.id ? null : x.id);
        return;
      }
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      if (!S.card || S.card.id !== x.id) switchShot(x.id);
    },
  }, el('div', { class: 'frame' }, el('img', { src: x.thumbs[x.poster] || x.thumbs[0], alt: '', loading: 'lazy', decoding: 'async' })),
  el('span', { text: x.tc_in }));
}

function renderStrip() {
  const sp = S.strip;
  $('strip').replaceChildren(...sp.items.map(stripItem));
  $('strip-count').textContent = nOf('shots_count', sp.total);
  renderSel();
}

function markStrip(smooth, scroll = true) {
  const box = $('strip');
  let cur = null;
  for (const a of box.children) {
    const on = !!S.card && a.dataset.id === S.card.id;
    a.classList.toggle('current', on);
    if (on) cur = a;
  }
  if (cur && scroll) {
    const left = cur.offsetLeft - box.offsetLeft - (box.clientWidth - cur.offsetWidth) / 2;
    box.scrollTo({ left: Math.max(0, left), behavior: smooth ? 'smooth' : 'auto' });
  }
}

async function stripPage(dir) {
  const sp = S.strip;
  if (!sp || sp.busy || (dir < 0 ? sp.lo <= 1 : !sp.hasMore)) return false;
  sp.busy = true;
  const ok = await stripLoad(sp, dir);
  sp.busy = false;
  // What was loaded may not be enough to scroll (a short strip, a shot at the edge): check again.
  if (ok && S.strip === sp) onStripScroll();
  return ok;
}

async function stripLoad(sp, dir) {
  // Forward starts from the number of visible strip shots: the server leaves out shots hidden on it,
  // and the strip after them moves up. Backward has no shift: the hidden ones are further on.
  const next = sp.offset + sp.items.filter((x) => !x.hidden).length;
  const page = dir < 0 ? sp.lo - 1 : Math.floor(next / STRIP_PAGE) + 1;
  const skip = dir < 0 ? 0 : next % STRIP_PAGE;
  try {
    const data = await api(`/api/films/${encodeURIComponent(sp.film)}/shots?page=${page}&size=${STRIP_PAGE}`);
    if (S.strip !== sp) return false;
    const box = $('strip');
    const have = new Set(sp.items.map((x) => x.id));
    data.items = data.items.slice(skip).filter((x) => !have.has(x.id));
    const nodes = data.items.map(stripItem);
    if (dir < 0) {
      const w = box.scrollWidth;
      sp.items.unshift(...data.items); sp.lo = page; sp.offset = (page - 1) * STRIP_PAGE;
      box.prepend(...nodes);
      box.scrollLeft += box.scrollWidth - w;
    } else {
      sp.items.push(...data.items); sp.hasMore = data.has_more;
      box.append(...nodes);
    }
    sp.total = data.total;
    markStrip(false, false);
    renderSel();
    return true;
  } catch (err) {
    if (S.strip === sp) showAlert(err.message, 'shot-alert');     // not over another film's page
    return false;
  }
}

function onStripScroll() {
  const box = $('strip');
  if (box.scrollLeft < 400) stripPage(-1);
  if (box.scrollLeft + box.clientWidth > box.scrollWidth - 400) stripPage(1);
}

async function stepFilm(delta) {
  const sp = S.strip;
  if (!sp || !S.card) return;
  const here = () => {
    const i = sp.items.findIndex((x) => x.id === S.card.id);
    return i >= 0 ? i : sp.pos - sp.offset - (delta > 0 ? 1 : 0);   // a hidden shot is not on the strip
  };
  // After a wait the person may be on another shot or page: then the step is dropped.
  const gone = () => S.strip !== sp || !S.card;
  let j = here() + delta;
  if (j >= sp.items.length) { await stripPage(1); if (gone()) return; j = here() + delta; }
  if (j < 0) { await stripPage(-1); if (gone()) return; j = here() + delta; }
  if (j >= 0 && j < sp.items.length) switchShot(sp.items[j].id);
}

// --- shot download ------------------------------------------------------------------------------
// The server cuts the shot (or takes it from the cache) and answers where the file is. While it works,
// a seconds counter runs under the button; then the browser downloads the file from the link in the answer.

// busy: { id, timer } while a file is being prepared. opts: the check boxes under "Download shot" and the shot
// they belong to. The check boxes apply to one shot: on another shot and after a page reload it is again a
// frame-accurate cut with sound and handles from the settings: otherwise a forgotten "fast" would silently cut
// the next files on keyframes.
const dl = { busy: null, opts: null };

function dlOptions() {
  return { mute: $('s-mute').checked, margin: $('s-margin').checked, fast: $('s-fast').checked };
}

function dlNote(text, kind = '') {
  const n = $('s-dl-note');
  n.replaceChildren(...(kind === 'busy' ? [el('span', { class: 'dot' })] : []), el('span', { text }));
  n.className = `note${kind ? ` ${kind}` : ''}`;
}

// Why the selection can't be downloaded as one file, or '' when it fits. The limit counts the handles too, so a
// range that fits only without them gets its own line.
function dlTooLong() {
  const c = S.card;
  const o = dlOptions();
  const sel = selection();
  const max = c.export.max_seconds;
  const base = sel.frames / c.fps;
  const length = base + (o.margin ? 2 * c.export.margin_seconds : 0);
  if (length <= max + 1e-6) return '';
  // Rounded up: 300.2 s over a 300 s limit must not read "300 s".
  if (base <= max + 1e-6) return t('dl_too_long_margin', { max, len: num(Math.ceil(length), 0) });
  const key = (sel.base.shots > 1 || S.sel) ? 'dl_too_long_range' : (S.edit.start || S.edit.end) ? 'dl_too_long_sel' : 'dl_too_long';
  return t(key, { max, len: num(Math.ceil(base), 0) });
}

// The file of this shot is being made (Download, AE or PR): its note counts the seconds and its end sets the button.
const fileBusyHere = (c) => [dl.busy, hostShot.busy].some((b) => b && b.id === c.id);

function dlHint() {
  const c = S.card;
  scheduleBoardHint();
  if (!c || fileBusyHere(c)) return;
  const o = dlOptions();
  const sel = selection();
  const edited = S.edit.start || S.edit.end;
  const long = dlTooLong();
  const other = dl.busy || hostShot.busy;
  $('s-dl').disabled = !!long || !!other;
  if (other) { dlNote(t('dl_other_busy', { what: other.label })); return; }   // another shot's file is in progress
  if (long) { dlNote(long, 'error'); return; }
  const range = sel.base.shots > 1 || !!S.sel;
  const parts = [t(o.fast ? 'dl_fast_hint' : range ? 'dl_range_hint' : edited ? 'dl_edit_hint' : 'dl_exact_hint')];
  if (o.margin) parts.push(t('dl_margin_hint', { s: num(c.export.margin_seconds, c.export.margin_seconds % 1 ? 1 : 0) }));
  dlNote(parts.join(' '));
}

function renderDownload() {
  const c = S.card;
  if (!dl.opts || dl.opts.id !== c.id) dl.opts = { id: c.id, mute: false, margin: !!c.export.margin, fast: false };
  $('s-mute').checked = dl.opts.mute;
  $('s-margin').checked = dl.opts.margin;
  $('s-fast').checked = dl.opts.fast;
  $('s-margin-text').textContent = t('margin', { s: num(c.export.margin_seconds, c.export.margin_seconds % 1 ? 1 : 0) });
  if (fileBusyHere(c)) { $('s-dl').disabled = true; return; }
  dlHint();
}

function dlOptionChanged() {
  if (S.card) dl.opts = { id: S.card.id, ...dlOptions() };
  dlHint();
}

async function downloadShot() {
  const c = S.card;
  if (!c || dl.busy || hostShot.busy) return;
  const o = dlOptions();
  const params = new URLSearchParams({ mode: o.fast ? 'fast' : 'exact', audio: o.mute ? '0' : '1', margin: o.margin ? '1' : '0',
    start: String(S.edit.start), end: String(S.edit.end) });
  if (S.sel) params.set('to', S.sel.to);
  const id = c.id;
  const label = `${title(c)}, ${c.tc_in}`;
  const started = Date.now();
  const tick = () => {
    if (S.card && S.card.id === id) dlNote(t('dl_busy', { s: Math.round((Date.now() - started) / 1000) }), 'busy');
  };
  dl.busy = { id, label, timer: setInterval(tick, 1000) };
  $('s-dl').disabled = true;
  tick();
  let res = null;
  let error = null;
  try {
    res = await api(`/api/shots/${encodeURIComponent(id)}/export?${params}`, { method: 'POST' });
  } catch (err) { error = err.message; }
  clearInterval(dl.busy.timer);
  dl.busy = null;
  if (res) saveFile(res.url, res.filename);
  if (S.view !== 'shot' || !S.card || S.card.id !== id) {
    // The user went to another shot or another view. The file downloads anyway, and an error shows in the alert
    // line of the view on screen, with the title and timecode of the shot that failed to cut.
    if (error) showAlert(t('dl_failed_other', { what: label, error }), VIEW_ALERT[S.view] || 'alert');
    if (S.card && S.view === 'shot') dlHint();
    return;
  }
  // In and Out may have moved while the file was cut: the button follows the selection as it is now
  const long = dlTooLong();
  $('s-dl').disabled = !!long;
  if (error) { dlNote(error, 'error'); return; }
  const size = mb(res.size);
  const parts = [t(res.cached ? 'dl_cached' : 'dl_ready', { dur: fileSecs(res.duration), size, name: res.filename })];
  if (res.over_before > 0.0005 || res.over_after > 0.0005) {
    parts.push(t('dl_longer', { a: secs(res.over_before), b: secs(res.over_after) }));
  }
  // Fast mode was asked for and the server cut the shot exactly: its one line says why
  if (res.note) parts.push(res.note);
  if (long) parts.push(long);
  dlNote(parts.join(' '), long ? 'error' : '');
}

// AE and PR on the shot page: the same file as Download shot with the options and In and Out as set, into the
// project folder of the collection the shot was opened from. The note under the buttons counts seconds while the
// server cuts the file and the app places it, then says where it went.
const hostShot = { busy: null };

async function placeShot(host) {
  const c = S.card;
  if (!c || dl.busy || hostShot.busy) return;
  const o = dlOptions();
  const params = new URLSearchParams({ mode: o.fast ? 'fast' : 'exact', audio: o.mute ? '0' : '1', margin: o.margin ? '1' : '0',
    start: String(S.edit.start), end: String(S.edit.end) });
  if (S.sel) params.set('to', S.sel.to);
  const board = ctxBoard() >= 0 ? S.board.id : null;
  const id = c.id;
  const app = HOST_APPS[host];
  const label = `${title(c)}, ${c.tc_in}`;
  const started = Date.now();
  const tick = () => {
    if (S.card && S.card.id === id) dlNote(t('host_busy_note', { app, s: Math.round((Date.now() - started) / 1000) }), 'busy');
  };
  hostShot.busy = { id, label, timer: setInterval(tick, 1000) };
  const buttons = ['s-dl', 's-ae', 's-pr'].map((x) => $(x));
  const was = buttons.map((b) => b.disabled);
  for (const b of buttons) b.disabled = true;
  tick();
  let res = null;
  let error = null;
  try {
    res = await api(shotHostRoute(id, params.toString(), board)(host), { method: 'POST' });
  } catch (err) { error = err.message; }
  clearInterval(hostShot.busy.timer);
  hostShot.busy = null;
  buttons.forEach((b, i) => { b.disabled = was[i]; });
  if (S.view !== 'shot' || !S.card || S.card.id !== id) {
    if (error) showAlert(t('dl_failed_other', { what: label, error }), VIEW_ALERT[S.view] || 'alert');
    if (S.card && S.view === 'shot') dlHint();
    return;
  }
  // In and Out may have moved while the file was made: Download follows the selection as it is now
  $('s-dl').disabled = !!dlTooLong();
  if (error) { dlNote(error, 'error'); return; }
  const done = t('host_placed', { app: res.app, target: res.target || '', name: res.files[0], folder: res.folder });
  const left = hostSummary(res);
  dlNote(left ? `${done} ${left}` : done, left ? 'error' : '');
}

async function toggleHidden() {
  const c = S.card;
  if (!c || hiding.has(c.id)) return;
  hiding.add(c.id);
  $('s-hide').disabled = true;
  try {
    const res = await api(`/api/shots/${encodeURIComponent(c.id)}/hide`, { method: c.hidden ? 'DELETE' : 'POST' });
    c.hidden = !!(res && res.hidden);
    markHidden(c.id, c.hidden);
  } catch (err) { if (S.card === c) showAlert(err.message, 'shot-alert'); }
  hiding.delete(c.id);
  if (S.card === c) renderShot();
}

// A shot was hidden or brought back (on its page, on its card or in the Hidden shots window): its card in the results
// and on the film strip follow. undo: the card turns into a line with Undo instead of fading. The card's new element
// is returned.
function markHidden(id, hidden, undo = false) {
  const i = S.items.findIndex((x) => x.id === id);
  let now = null;
  if (i >= 0) {
    S.items[i].hidden = hidden;
    const tile = $('grid').querySelector(`[data-i="${i}"]`);
    if (tile) {
      now = hidden && undo ? hiddenLine(S.items[i], i) : tileOf(S.items[i], i);
      tile.replaceWith(now);
      paintCardBoards(S.items[i]);
    }
  }
  const s = S.strip && S.strip.items.find((x) => x.id === id);
  if (s) s.hidden = hidden;
  const a = $('strip').querySelector(`a[data-id="${CSS.escape(id)}"]`);
  if (a) a.classList.toggle('gone', hidden);
  WORDS.hidden[hidden ? 'add' : 'delete'](id);
  wordsFade();
  return now;
}

// Whether a phrase (saidTile) shows this shot: the search by words leaves such phrases out.
function inPhrase(item, id) {
  const no = (x) => Number(x.split('-')[1]);
  return id.startsWith(`${item.film}-`) && no(id) >= no(item.shot) && no(id) <= no(item.to || item.shot);
}

function togglePlay() {
  if (!shotLoop) return;
  const paused = shotLoop.toggle();
  S.stepTo = null;
  $('p-play').textContent = paused ? t('play') : t('pause');
}

// --- collections ------------------------------------------------------------------------------
// A collection item is a range of a film: a shot or a range of several shots, with or without moved edges.
// From the shot page exactly what loops in the player is added; from the results, the whole shot.
// The server stores the range in film frames, so a collection survives an index rebuild.

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// What the menu adds: a range of a shot, or an archive shot by its id ({ clip }).
function segParams(seg) {
  if (seg.clip) return new URLSearchParams({ clip: seg.clip });
  const p = new URLSearchParams({ shot: seg.shot });
  if (seg.to && seg.to !== seg.shot) p.set('to', seg.to);
  if (seg.start) p.set('start', String(seg.start));
  if (seg.end) p.set('end', String(seg.end));
  return p;
}

// What loops in the shot page player.
function currentSeg() {
  const c = S.card;
  return c ? { shot: c.id, start: S.edit.start, end: S.edit.end, to: S.sel ? S.sel.to : '' } : null;
}

// --- the "Add to collection" menu ---

// loaded: the list of collections came, so a new name can be checked against it; failed: why it didn't come.
const bm = { open: false, anchor: null, seg: null, boards: [], seq: 0, busy: false, loaded: false, failed: '' };

// Adds a range of a shot (/items) or an archive shot (/links, the same request the bridge sends) to a collection.
// Returns the new item's id and the collection's count of such items: shots, or external items for an archive shot.
async function boardAdd(boardId, seg) {
  const id = encodeURIComponent(boardId);
  if (seg.clip) {
    const r = await api(`/api/boards/${id}/links`, { method: 'POST', body: JSON.stringify({ clip: seg.clip }),
      headers: { 'Content-Type': 'application/json' } });
    return { item: r.link.id, n: r.links_count };
  }
  const r = await api(`/api/boards/${id}/items?${segParams(seg)}`, { method: 'POST' });
  return { item: r.item.id, n: r.count };
}

async function boardRemove(boardId, itemId, seg) {
  const r = await api(`/api/boards/${encodeURIComponent(boardId)}/${seg.clip ? 'links' : 'items'}/${itemId}`,
    { method: 'DELETE' });
  return seg.clip ? r.links_count : r.count;
}

async function openBoardMenu(anchor, seg, what) {
  if (bm.open && bm.anchor === anchor) { closeBoardMenu(); return; }
  closeBoardMenu();
  bm.open = true; bm.anchor = anchor; bm.seg = seg; bm.boards = []; bm.loaded = false; bm.failed = '';
  anchor.setAttribute('aria-expanded', 'true');
  $('bm-what').textContent = what || '';
  $('bm-what').hidden = !what;
  $('bm-note').textContent = '';
  $('bm-note').className = 'note';
  $('bm-name').value = '';
  $('bm-list').replaceChildren(el('span', { class: 'note', text: t('bm_loading') }));
  $('bmenu').hidden = false;
  placeMenu();
  const seq = ++bm.seq;
  try {
    const data = await api(`/api/boards?${segParams(seg)}`);
    if (seq !== bm.seq) return;
    // The count next to a name: shots, or external items when an archive shot is added.
    bm.boards = data.items.map((b) => ({ ...b, n: seg.clip ? b.links_count : b.count }));
    bm.loaded = true;
    renderBoardMenu();
  } catch (err) {
    if (seq !== bm.seq) return;
    bm.failed = err.message;
    $('bm-list').replaceChildren();
    bmNote(err.message, 'error');
  }
  if (!bm.boards.length) $('bm-name').focus();
  placeMenu();
}

function closeBoardMenu() {
  if (!bm.open) return;
  bm.open = false; bm.seq++;
  if (bm.anchor) bm.anchor.setAttribute('aria-expanded', 'false');
  bm.anchor = null;
  $('bmenu').hidden = true;
}

function placeMenu() {
  if (!bm.open || !bm.anchor) return;
  const m = $('bmenu');
  const r = bm.anchor.getBoundingClientRect();
  if (!r.width && !r.height) { closeBoardMenu(); return; }
  const w = m.offsetWidth, h = m.offsetHeight;
  const left = Math.max(16, Math.min(r.left, innerWidth - w - 16));
  let top = r.bottom + 8;
  if (top + h > innerHeight - 8 && r.top - h - 8 > 8) top = r.top - h - 8;
  m.style.left = `${Math.round(left)}px`;
  m.style.top = `${Math.round(Math.max(8, top))}px`;
}

function bmNote(text, kind = '') {
  $('bm-note').textContent = text || '';
  $('bm-note').className = `note${kind ? ` ${kind}` : ''}`;
}

// Under a collection that holds the shot and has script lines there is a list to put the shot under one of them.
function renderBoardMenu() {
  const list = $('bm-list');
  if (!bm.boards.length) { list.replaceChildren(el('span', { class: 'note', text: t('bm_none') })); return; }
  list.replaceChildren(...bm.boards.flatMap((b) => [el('label', { class: 'check' },
    el('input', { type: 'checkbox', checked: b.item != null, disabled: bm.busy, onchange: (e) => toggleInBoard(b, e.target.checked) }),
    el('span', { text: b.name }),
    el('span', { class: 'y', text: num(b.n, 0) })),
  ...(b.item != null && b.lines && b.lines.length ? [lineSelect(b.lines, b.line || '', (line) => lineInBoard(b, line))] : [])]));
}

async function lineInBoard(b, line) {
  if (bm.busy) return;
  bm.busy = true;
  renderBoardMenu();
  try {
    await api(`/api/boards/${encodeURIComponent(b.id)}/${bm.seg.clip ? 'links' : 'items'}/${b.item}`,
      { method: 'PATCH', body: JSON.stringify({ note: line }), headers: { 'Content-Type': 'application/json' } });
    b.line = line;
    bmNote(t('story_saved'));
  } catch (err) { bmNote(err.message, 'error'); }
  bm.busy = false;
  S.boards = null;
  if (bm.open) renderBoardMenu();
}

// The script lines of a collection the shot has just been added to.
async function linesOf(b) {
  try {
    const now = (await api(`/api/boards?${segParams(bm.seg)}`)).items.find((x) => x.id === b.id);
    if (now) Object.assign(b, { line: now.line, lines: now.lines });
  } catch { /* no list: the shot is in the collection anyway */ }
}

async function toggleInBoard(b, on) {
  if (bm.busy) return;
  bm.busy = true;
  renderBoardMenu();
  try {
    if (on) {
      const r = await boardAdd(b.id, bm.seg);
      b.item = r.item; b.n = r.n;
      bmNote(t('bm_added', { name: b.name }));
      lastBoard.set(b);
      await linesOf(b);
    } else if (b.item != null) {
      b.n = await boardRemove(b.id, b.item, bm.seg);
      b.item = null;
      bmNote(t('bm_removed', { name: b.name }));
    }
  } catch (err) { bmNote(err.message, 'error'); }
  bm.busy = false;
  if (bm.open) { renderBoardMenu(); placeMenu(); }
  S.boards = null;
  syncCardBoards();
  scheduleBoardHint(0);
}

// The menu changed the shot's collections: the mark follows on every card that adds exactly the same (cardSeg): a whole
// shot in the results, a phrase in Said in your films, an archive shot in Archives and under Search.
function syncCardBoards() {
  if (!bm.seg) return;
  const key = (seg) => segParams(seg).toString();
  const seg = key(bm.seg);
  const tiles = [...document.querySelectorAll('#w-grid .tile, #m-grid .tile, #x-grid .tile')].map((x) => x._item);
  const items = new Set([...S.items, ...tiles].filter((x) => x && key(cardSeg(x)) === seg));
  const boards = bm.boards.filter((b) => b.item != null).map((b) => ({ id: b.id, name: b.name }));
  for (const item of items) { item.boards = boards; paintCardBoards(item); }
}

// A collection with the same name already exists: a second one is not created, otherwise the Add to collection
// menu couldn't tell them apart. Case and extra spaces don't matter.
function takenName(list, name) {
  const key = (x) => x.replace(/\s+/g, ' ').trim().toLowerCase();
  return (list || []).find((b) => key(b.name || '') === key(name)) || null;
}

async function createInMenu(e) {
  e.preventDefault();
  const name = $('bm-name').value.trim();
  if (bm.busy) return;
  if (!name) { bmNote(t('board_name_empty'), 'error'); $('bm-name').focus(); return; }
  // The name is checked against the list: until it comes, a second collection of the same name could be made.
  if (!bm.loaded) { bmNote(bm.failed || t('bm_loading'), bm.failed ? 'error' : ''); return; }
  const same = takenName(bm.boards, name);
  if (same) { bmNote(t('board_name_taken', { name: same.name }), 'error'); $('bm-name').focus(); return; }
  bm.busy = true;
  try {
    const b = await api('/api/boards', { method: 'POST', body: JSON.stringify({ name }), headers: { 'Content-Type': 'application/json' } });
    let r;
    try {
      r = await boardAdd(b.id, bm.seg);
    } catch (err) {
      // The range wasn't added (over the limit, the shot is gone): the empty collection is not kept.
      await api(`/api/boards/${encodeURIComponent(b.id)}`, { method: 'DELETE' }).catch(() => {});
      throw err;
    }
    bm.boards.unshift({ ...b, item: r.item, n: r.n });
    $('bm-name').value = '';
    bmNote(t('bm_created', { name: b.name }));
    lastBoard.set(b);
  } catch (err) { bmNote(err.message, 'error'); }
  bm.busy = false;
  if (bm.open) { renderBoardMenu(); placeMenu(); }
  S.boards = null;
  syncCardBoards();
  scheduleBoardHint(0);
}

// --- on the shot page: which collections already hold this range ---

let boardHintTimer = 0;
let boardHintSeq = 0;

function scheduleBoardHint(ms = 250) {
  clearTimeout(boardHintTimer);
  if (!S.card) return;
  boardHintTimer = setTimeout(boardHint, ms);
}

async function boardHint() {
  const seg = currentSeg();
  if (!seg) return;
  const seq = ++boardHintSeq;
  let data = null;
  try { data = await api(`/api/boards?${segParams(seg)}`); } catch { /* range too long and the like: no hint */ }
  if (seq !== boardHintSeq || !S.card) return;
  const box = $('s-board-note');
  const has = data ? data.items.filter((b) => b.item != null) : [];
  if (!has.length) { box.replaceChildren(); box.hidden = true; return; }
  box.hidden = false;
  const kids = [el('span', { text: `${t('in_boards')} ` })];
  has.forEach((b, i) => {
    if (i) kids.push(el('span', { text: ', ' }));
    kids.push(el('a', { href: boardUrl(b.id), text: b.name, onclick: (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault(); go(boardUrl(b.id));
    } }));
  });
  box.replaceChildren(...kids);
}

function boardMenuFromShot() {
  const c = S.card;
  if (!c) return;
  const sel = selection();
  const what = t('bm_piece', { tc_in: tc(sel.lo, c.fps), tc_out: tc(sel.hi - 1, c.fps), dur: secs(sel.frames / c.fps) });
  openBoardMenu($('s-board'), currentSeg(), what);
}

// --- collection list ---

async function loadBoards() {
  showAlert('', 'boards-alert');
  if (S.boards) renderBoards();
  try {
    const d = await api('/api/boards');
    S.boards = d.items;
    S.boardsVimeo = d.vimeo_covers;
  } catch (err) { showAlert(err.message, 'boards-alert'); S.boards = S.boards || []; }
  renderBoards();
}

// A collection's cover: the preview of its first shot; without shots, the picture of its first outside card that
// has one (cover_links from the server, in collection order), with the same checks as that card gets on the
// collection page (linkThumb). None: the cover is the collection's name and counts as text.
function boardCover(b) {
  if (b.cover) return b.cover;
  for (const link of Array.isArray(b.cover_links) ? b.cover_links : []) {
    const src = link && typeof link === 'object' ? linkThumb(link, S.boardsVimeo) : null;
    if (src) return src;
  }
  return null;
}

function renderBoards() {
  const list = S.boards || [];
  $('boards-count').textContent = list.length ? nOf('boards_count', list.length) : '';
  $('boards').replaceChildren(...list.map((b) => el('a', { class: 'film-tile', href: boardUrl(b.id), onclick: (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    go(boardUrl(b.id));
  } },
  boardFrame(b),
  el('span', { class: 'name', text: b.name }),
  el('span', { class: 'm', text: boardMeta(b) }))));
  if (S.boards && !list.length && $('boards-alert').hidden) $('boards').append(el('p', { class: 'empty', text: t('boards_empty') }));
}

// The cover frame of a collection in the list: under the picture, the name and counts, as in a link card without
// a picture; they show when there is no picture or it fails to load.
function boardFrame(b) {
  const src = boardCover(b);
  return el('div', { class: 'frame' },
    el('span', { class: 'frame-text' }, el('span', { class: 'frame-title', text: b.name }),
      el('span', { class: 'frame-host', text: boardMeta(b) })),
    src ? el('img', { src, alt: '', loading: 'lazy', decoding: 'async', referrerpolicy: 'no-referrer' }) : null);
}

// "191 shots · 12:30 · 178 links · 24 picked". External items (links) and Pick marks are named
// only when there are any; a collection of external items alone shows only their count. One line for
// the collection header and for the list.
function boardMeta(b) {
  const parts = b.count || !b.links_count ? [nOf('shots_count', b.count), hms(b.seconds)] : [];
  if (b.links_count) parts.push(nOf('links_count', b.links_count));
  if (b.picked_count) parts.push(t('picked_count', { n: num(b.picked_count, 0) }));
  return parts.join(' · ');
}

async function createBoard(e) {
  e.preventDefault();
  const name = $('nb-name').value.trim();
  showAlert('', 'boards-alert');
  if (!name) { showAlert(t('board_name_empty'), 'boards-alert'); $('nb-name').focus(); return; }
  const same = takenName(S.boards, name);
  if (same) { showAlert(t('board_name_taken', { name: same.name }), 'boards-alert'); $('nb-name').focus(); return; }
  try {
    const b = await api('/api/boards', { method: 'POST', body: JSON.stringify({ name }), headers: { 'Content-Type': 'application/json' } });
    $('nb-name').value = '';
    S.boards = null;
    go(boardUrl(b.id));
  } catch (err) { showAlert(err.message, 'boards-alert'); }
}

// --- collection page ---

const arch = { board: null, job: null, started: 0, last: null };   // the ZIP being built now
let boardFlash = { text: '', timer: 0, board: null };   // a short message on the collection board (flashBoard)

async function openBoard(id, savedY) {
  const seq = ++S.boardSeq;
  showAlert('', 'board-alert');
  closeRename(); closeConfirm();
  if (arch.last && arch.last.res) arch.last = null;   // "Done… is downloading" is about the ZIP just built
  if (S.board && S.board.id === id) { renderBoard(); restoreScroll(savedY); }
  else { S.board = null; $('b-head').hidden = true; $('b-grid').replaceChildren(); }
  let b;
  try {
    b = await api(`/api/boards/${encodeURIComponent(id)}`);
  } catch (err) {
    if (seq !== S.boardSeq) return;
    S.board = null;
    $('b-head').hidden = true;
    $('b-grid').replaceChildren();
    showAlert(err.message, 'board-alert');
    return;
  }
  if (seq !== S.boardSeq) return;
  const same = S.board && JSON.stringify(S.board) === JSON.stringify(b);
  S.board = b;
  if (!same) { renderBoard(); restoreScroll(savedY); }
}

// Reloads the open collection after an edit. While the answer was on its way, the user may have gone to another
// collection: then the answer is dropped, as in openBoard.
async function refreshBoard() {
  if (!S.board) return;
  const id = S.board.id;
  const seq = S.boardSeq;
  try {
    const b = await api(`/api/boards/${encodeURIComponent(id)}`);
    if (seq !== S.boardSeq || !S.board || S.board.id !== id) return;
    S.board = b;
    if (arch.last && arch.last.board === id) arch.last = null;   // collection changed: the old ZIP result is stale
    if (boardFile.board === id && !boardFile.busy) boardFile.text = '';   // so is the old Figma board line
    renderBoard();
  } catch (err) { if (seq === S.boardSeq) showAlert(err.message, 'board-alert'); }
}

function renderBoard() {
  const b = S.board;
  if (!b || S.view !== 'board') return;
  document.title = `${b.name} · ${t('title')}`;
  $('b-head').hidden = false;
  $('b-name').textContent = b.name;
  renderBoardHead();
  const g = $('b-grid');
  const links = b.links || [];
  stopHover();
  stopPlay();
  // The Storyboard view: the same collection as a storyboard in its own block, the grid stays empty.
  const sb = $('b-story');
  g.hidden = S.boardStory;
  sb.hidden = !S.boardStory;
  if (S.boardStory) {
    g.replaceChildren();
    renderStory(sb, b);
    renderBoardNote();
    const f = S.boardFocus;
    S.boardFocus = null;
    if (f) storyFocusTile(sb, f);
    watchFrames();
    return;
  }
  sb.replaceChildren();
  const parts = boardParts(b.items, links, S.boardPicked);
  const note = openNote();
  g.replaceChildren(...parts);
  paintHostStates();
  if (!b.items.length && !links.length) g.append(el('p', { class: 'empty', text: t('board_empty') }));
  else if (!parts.length) g.append(el('p', { class: 'empty', text: t('picked_none_view') }));
  renderBoardNote();
  // After an edit focus returns to the same place: the same button of the same item, wherever it stands now.
  const f = S.boardFocus;
  S.boardFocus = null;
  if (f) focusAfterEdit(g, f);
  if (note) reopenNote(note);
  watchFrames();
}

// The server fetches still frames at the chosen moment and photo pictures in the background, one at a time
// (server/frames.py). While that runs (frames_pending in the collection answer), the page asks every FRAMES_POLL ms
// what is ready and puts the frame into the card in place of the cover without redrawing the collection: a playing
// player and an open caption stay. No longer than FRAMES_WATCH ms per collection view; the next view shows the rest.
const FRAMES_POLL = 4000;
const FRAMES_WATCH = 10 * 60 * 1000;
const frameWatch = { board: null, timer: 0, until: 0 };

function watchFrames() {
  const b = S.board;
  if (!b || !(b.frames_pending > 0) || (frameWatch.board === b.id && frameWatch.timer)) return;
  clearTimeout(frameWatch.timer);
  Object.assign(frameWatch, { board: b.id, until: Date.now() + FRAMES_WATCH });
  frameWatch.timer = setTimeout(pollFrames, FRAMES_POLL);
}

async function pollFrames() {
  frameWatch.timer = 0;
  const id = frameWatch.board;
  if (!S.board || S.board.id !== id || S.view !== 'board') return;
  let r = null;
  try { r = await api(`/api/boards/${encodeURIComponent(id)}/frames`); } catch { /* next time */ }
  if (!S.board || S.board.id !== id || S.view !== 'board') return;
  if (r && r.frames && typeof r.frames === 'object') applyFrames(r.frames);
  // A redraw during the request (watchFrames) may have started the next poll already: one chain at a time
  if (frameWatch.timer || frameWatch.board !== id) return;
  if ((!r || r.pending > 0) && Date.now() < frameWatch.until) frameWatch.timer = setTimeout(pollFrames, FRAMES_POLL);
}

function applyFrames(got) {
  for (const link of S.board.links || []) {
    const url = frameUrl(got[String(link.id)]);
    if (!url || link.frame === url || !FRAME_KINDS.includes(link.kind)) continue;
    link.frame = url;
    const tiles = [...$('b-grid').querySelectorAll(`.link-tile[data-link="${Number(link.id)}"]`),
      ...$('b-story').querySelectorAll(`.link-tile[data-link="${Number(link.id)}"]`)];
    for (const tile of tiles) {
      const frame = tile.querySelector('.frame');
      if (!frame) continue;
      const img = frame.querySelector('img');
      if (img) img.src = url;
      else {
        const pic = el('img', { src: url, alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' });
        const words = frame.querySelector('.frame-text');
        if (words) words.after(pic); else frame.prepend(pic);      // it covers the title, as in linkTile
      }
    }
  }
}

// The header: a line with counts and the All / Picked view switch. The switch shows when there is something
// to show in Picked (or that view is already open from a link).
function renderBoardHead() {
  const b = S.board;
  $('b-meta').textContent = boardMeta(b);
  const v = $('b-view');
  v.hidden = S.boardStory || (!b.picked_count && !S.boardPicked);
  for (const x of v.querySelectorAll('button')) x.setAttribute('aria-pressed', String((x.dataset.v === 'picked') === S.boardPicked));
  // Collection / Storyboard. In the storyboard the main button is Export for Figma; the collection ZIP stays in
  // Collection.
  for (const x of $('b-mode').querySelectorAll('button')) x.setAttribute('aria-pressed', String((x.dataset.m === 'storyboard') === S.boardStory));
  $('b-dl').hidden = S.boardStory;
  $('b-svg').hidden = !S.boardStory;
  for (const h of Object.keys(HOSTS)) $(`b-${h}`).hidden = !HOSTS[h] || S.boardStory;
}

function setBoardView(picked) {
  const b = S.board;
  if (!b || picked === S.boardPicked) return;
  if (boardFile.board === b.id && !boardFile.busy) boardFile.text = '';
  go(boardUrl(b.id, picked), { ...(history.state || {}), y: 0 }, { replace: true });
}

function setBoardMode(story) {
  const b = S.board;
  if (!b || story === S.boardStory) return;
  if (boardFile.board === b.id && !boardFile.busy) boardFile.text = '';
  go(boardUrl(b.id, false, story), { ...(history.state || {}), y: 0 }, { replace: true });
}

// What the ZIP takes: all shots in the All view, only picked ones in the Picked view. files is how many of them
// can be downloaded (the film is in the index), seconds is their length, missing is how many have no film.
function boardChosen(b) {
  const items = S.boardPicked ? b.items.filter((x) => x.picked) : b.items;
  const here = items.filter((x) => !x.missing);
  return { count: items.length, files: here.length, missing: items.length - here.length,
    seconds: here.reduce((sum, x) => sum + (x.duration || 0), 0) };
}

// "Picked shots only: 12 of 191." is added to the hint after a ZIP in the Picked view.
function pickedOnly(n) {
  return S.boardPicked && S.board && n ? ` ${t('picked_only', { n: num(n, 0), total: num(S.board.count, 0) })}` : '';
}

function renderBoardNote() {
  const b = S.board;
  if (!b) return;
  const n = $('b-note');
  const say = (text, kind = '') => {
    n.replaceChildren(...(kind === 'busy' ? [el('span', { class: 'dot' })] : []), el('span', { text }));
    n.className = `note${kind ? ` ${kind}` : ''}`;
  };
  // The Picked view: the ZIP takes only picked shots, and everything below is counted from them.
  const ch = S.boardPicked ? boardChosen(b) : { files: b.count - b.missing, missing: b.missing, seconds: b.seconds };
  const files = ch.files;
  const tooLong = ch.seconds > b.archive_max_seconds + 1e-6;
  const linksIn = S.boardPicked ? (b.links || []).filter((x) => x.picked).length : b.links_count;
  $('b-dl').disabled = !!arch.board || !files || tooLong;
  for (const h of Object.keys(HOSTS)) $(`b-${h}`).disabled = !!hostRun.board || !b.picked_count;
  const storyLines = (b.story && Array.isArray(b.story.lines)) ? b.story.lines : [];
  $('b-svg').disabled = !!boardFile.busy || !(b.count || b.links_count || storyLines.length);
  // A short message (link copied, caption kept) shows even while a ZIP or file is being built:
  // after six seconds the line shows the build progress again.
  if (boardFlash.text && boardFlash.board === b.id) { say(boardFlash.text); return; }
  if (hostRun.board === b.id) {
    say(hostRunNote(hostRun.viewBoard === b.id ? hostRun.view : null, HOST_APPS[hostRun.host],
      Math.round((Date.now() - hostRun.started) / 1000)), 'busy');
    return;
  }
  if (arch.board === b.id) {
    const j = arch.job;
    const s = Math.round((Date.now() - arch.started) / 1000);
    say(j ? t('arch_busy', { done: j.done, total: j.total, s }) : t('arch_start'), 'busy');
    return;
  }
  const file = boardFile.board === b.id ? boardFile : null;
  if (S.boardStory) {
    // Storyboard: progress and result of the Figma export, otherwise a single hint.
    if (file && file.busy) { say(t('svg_busy'), 'busy'); return; }
    if (file && file.text) { say(file.text, file.error ? 'error' : ''); return; }
    say(storyMade(b.story || {}) ? t('story_hint') : '');
    return;
  }
  if (file && file.busy) { say(t('svg_busy'), 'busy'); return; }
  if (file && file.text) { say(file.text, file.error ? 'error' : ''); return; }
  const last = arch.last && arch.last.board === b.id ? arch.last : null;
  if (last && last.error) { say(last.error, 'error'); return; }
  if (last && last.res) {
    const size = mb(last.res.size);
    const done = t('arch_ready', { n: nOf('files_count', last.res.total), size, name: last.res.filename })
      + pickedOnly(last.res.total);
    say(linksIn ? `${done} ${t('arch_links')}` : done);   // external items are not downloaded into the ZIP
    return;
  }
  if (tooLong) { say(t('arch_too_long', { len: Math.ceil(ch.seconds / 60), max: Math.round(b.archive_max_seconds / 60) }), 'error'); return; }
  const parts = [];
  if (ch.missing) parts.push(t('missing_note', { n: ch.missing }));
  if (files && S.boardPicked) parts.push(t('picked_hint', { n: nOf('shots_count', files) }), t('arch_hint', { folder: `${b.folder}-picked` }));
  else if (files) parts.push(t('arch_hint', { folder: b.folder }));
  // The ZIP button is greyed out: no picked shots, or the collection has links only. The hint says there are no
  // video files.
  else if (S.boardPicked && b.count) parts.push(t('picked_none'));
  else if (!b.count && b.links_count) parts.push(t('links_only'));
  say(parts.join(' '));
}

// The message belongs to the collection on screen: another one opened within the six seconds doesn't show it.
function flashBoard(text) {
  clearTimeout(boardFlash.timer);
  boardFlash.text = text;
  boardFlash.board = S.board && S.board.id;
  renderBoardNote();
  boardFlash.timer = setTimeout(() => { boardFlash.text = ''; renderBoardNote(); }, 6000);
}

// --- editing a collection on its page: Pick, caption, moving items up and down ---------------------------
// Each edit is one request to the server (server/app.py), then the collection is reloaded and redrawn;
// focus returns to the same button of the same item (S.boardFocus), or, if it is gone, to a neighbouring
// one (focusAfterEdit). While a request runs, clicks on edit buttons do nothing (S.boardBusy):
// two quick clicks to move up don't move an item two places past what is visible. An error is the server's
// text above the grid, and the collection is redrawn: the caption field closes and the pencil works again.

const ICON_EDIT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10.5 3 13 5.5 6 12.5H3.5V10z"/></svg>';
const ICON_PREV = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10 3.5 5.5 8l4.5 4.5"/></svg>';
const ICON_NEXT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3.5 10.5 8 6 12.5"/></svg>';
const ICON_UP = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 10 8 5.5l4.5 4.5"/></svg>';
const ICON_DOWN = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 6 8 10.5 12.5 6"/></svg>';
const ICON_LINES = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 4.5h10M3 8h10M3 11.5h6"/></svg>';
const ICON_GRIP = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 4v.01M10 4v.01M6 8v.01M10 8v.01M6 12v.01M10 12v.01"/></svg>';
const ICON_REMOVE = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 4 8 8M12 4l-8 8"/></svg>';

async function boardEdit(path, method, body, focus, b = S.board) {
  if (!b || S.boardBusy) return null;
  S.boardBusy = true;
  showAlert('', 'board-alert');
  // The item's neighbours at the moment of the click: if after the edit it is gone from the page (unpicked in
  // the Picked view), focus goes to the nearest card after it, or, if there is none, before it.
  if (focus) {
    const keys = [...$('b-grid').children].map((x) => x.dataset && x.dataset.key).filter((k) => k && !k.startsWith('group:'));
    const k = keys.indexOf(focus.key);
    focus.near = k < 0 ? [] : [...keys.slice(k + 1), ...keys.slice(0, k).reverse()];
  }
  let res = null;
  try {
    res = await api(`/api/boards/${encodeURIComponent(b.id)}/${path}`, body === undefined ? { method }
      : { method, body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } });
    S.boards = null;
    if (S.board && S.board.id === b.id) {
      S.boardFocus = focus || null;
      await refreshBoard();
    }
  } catch (err) {
    // The server refused (busy, the item is gone, the caption is too long): the text goes above the grid, and the
    // collection is redrawn so the caption field doesn't stay open and dead. If the item is gone, the collection
    // is reloaded.
    // Nothing is shown when another collection is open by now: a caption is saved after the click outside it.
    if (S.board && S.board.id === b.id) {
      showAlert(err.message, 'board-alert');
      S.boardFocus = focus || null;
      renderBoard();
      if (err.status === 404) await refreshBoard();
    }
  } finally {
    S.boardBusy = false;               // a failed reload must not leave every edit button dead
  }
  return res;
}

// Focus after an edit (S.boardFocus): the same button of the same item; if it is gone (no arrow at the edge any
// more), the other arrow, then the check mark or the group caption; if the item itself is gone, the check mark of
// a neighbouring card.
const FOCUS_NEXT = { 'tmove-up': ['tmove-down'], 'tmove-down': ['tmove-up'], 'gmove-up': ['gmove-down'], 'gmove-down': ['gmove-up'] };

function focusAfterEdit(g, f) {
  const byKey = (key) => [...g.children].find((x) => x.dataset && x.dataset.key === key);
  const at = byKey(f.key) || (f.alt && byKey(f.alt));
  if (at) {
    for (const cls of [f.cls, ...(FOCUS_NEXT[f.cls] || []), 'tbtn-pick', 'b-part-name']) {
      const btn = at.querySelector(`.${cls}`);
      if (btn && !btn.hidden) { btn.focus(); return; }
    }
    return;
  }
  for (const key of f.near || []) {
    const btn = byKey(key) && byKey(key).querySelector('.tbtn-pick');
    if (btn) { btn.focus(); return; }
  }
}

const itemKey = (src, id) => `${src}:${id}`;
const itemPath = (src, id) => `${src === 'item' ? 'items' : 'links'}/${encodeURIComponent(id)}`;

// The Pick mark: one button at the bottom right of the frame. On a picked item it is light and always shown,
// and the card has a thin light frame; on the others it shows on hover and focus, and always on a touch screen.
function pickButton(tile, src, x) {
  const btn = iconBtn('tbtn-pick', t(x.picked ? 'unpick' : 'pick'), ICON_DONE, (e) => {
    e.preventDefault(); e.stopPropagation();
    boardEdit(`picks/${src}/${encodeURIComponent(x.id)}`, x.picked ? 'DELETE' : 'PUT', undefined,
      { key: itemKey(src, x.id), cls: 'tbtn-pick' });
  }, { 'aria-pressed': String(!!x.picked) });
  btn.classList.toggle('done', !!x.picked);
  tile.classList.toggle('picked', !!x.picked);
  return btn;
}

// Move earlier and Move later within a group: arrows at the frame edges, only when there is room (can.up, can.down).
function moveButtons(frame, src, id, can) {
  const go1 = (dir, cls) => iconBtn(`tile-move ${cls}`, t(dir === 'up' ? 'move_earlier' : 'move_later'),
    dir === 'up' ? ICON_PREV : ICON_NEXT, (e) => {
      e.preventDefault(); e.stopPropagation();
      boardEdit('move', 'POST', { [src]: id, dir }, { key: itemKey(src, id), cls });
    });
  if (can.up) frame.append(go1('up', 'tmove-up'));
  if (can.down) frame.append(go1('down', 'tmove-down'));
}

// Whether the left mouse button is down (watchPress). A press that opens the context menu may end without a pointerup,
// and so may one let go outside the window: the menu itself and the next move with no button down end it too.
let pressed = false;

function watchPress() {
  const on = (type, fn) => document.addEventListener(type, fn, true);
  on('pointerdown', (e) => { pressed = e.button === 0; });
  on('pointermove', (e) => { if (!e.buttons) pressed = false; });
  for (const type of ['pointerup', 'contextmenu', 'drop', 'dragend']) on(type, () => { pressed = false; });
}

// Runs fn when the press of the mouse that is on has ended with its click or drop, and the edit it started is done.
// Saving a caption redraws the grid: done at once, it would take the card from under the click that closed the field.
function afterPress(fn) {
  if (pressed || S.boardBusy) setTimeout(() => afterPress(fn), 30); else fn();
}

// A caption field in place of the line under the frame (or instead of the group heading): Enter, Tab and a click outside
// save, Esc cancels. Up to 120 characters, as on the server. An empty caption takes the item out of the group, so only
// Enter saves it. onSave and onCancel get true when the focus should come back to the card: after a key. A field that is
// closing is read-only.
function noteField(value, onSave, onCancel) {
  const input = el('input', { class: 'note-input', maxlength: '120', spellcheck: 'false', 'aria-label': t('caption'),
    placeholder: t('caption_ph') });
  input.value = value;
  input._was = value;
  const finish = (key) => {
    if (input.readOnly) return;
    input.readOnly = true;
    const text = input.value.trim();
    const save = key !== 'Escape' && text !== value && (text || key === 'Enter');
    afterPress(() => (save ? onSave(text, !!key) : onCancel(!!key)));
  };
  input.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.isComposing) return;
    if (e.key === 'Enter' || e.key === 'Escape') { e.preventDefault(); finish(e.key); }
    else if (e.key === 'Tab') finish(e.key);
  });
  // Switching to another window takes the focus too, but the field stays the page's active element: it stays open.
  input.addEventListener('blur', () => { if (document.activeElement !== input) finish(''); });
  // The field is inside a link card: a click on it doesn't open the shot.
  input.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); });
  return input;
}

// The caption field open when the grid is redrawn (by an edit that was being saved): what was typed and the cursor go
// to the field of the same card on the new grid. A field nothing was typed into just opens there again: the edit may
// have changed this card's caption too (its group got another name). The field of the edit itself may still stand
// there, read-only.
function openNote() {
  const input = [...$('b-grid').querySelectorAll('.note-input')].find((x) => !x.readOnly);
  const at = input && input.closest('[data-key]');
  if (!at) return null;
  input.readOnly = true;   // the redraw takes the focus from it: that is not a click outside
  return { key: at.dataset.key, value: input.value, typed: input.value !== input._was, from: input.selectionStart, to: input.selectionEnd };
}

function reopenNote(was) {
  const at = [...$('b-grid').children].find((x) => x.dataset && x.dataset.key === was.key);
  if (!at || !at._editNote) return;
  const input = at._editNote();
  if (!was.typed) return;
  input.value = was.value;
  input.setSelectionRange(was.from, was.to);
}

function noteButton(tile, src, x) {
  const board = S.board;
  tile._editNote = () => {
    const cap = tile.querySelector('.cap, .yt-cap');
    const focus = { key: itemKey(src, x.id), cls: 'tbtn-note' };
    const input = noteField(x.note || '', (note, back) => boardEdit(itemPath(src, x.id), 'PATCH', { note }, back ? focus : null, board), (back) => {
      input.remove();
      if (cap) cap.hidden = false;
      tile.removeAttribute('draggable');
      const btn = tile.querySelector('.tbtn-note');
      if (btn && back) btn.focus();
    });
    if (cap) cap.hidden = true;
    tile.setAttribute('draggable', 'false');   // selecting text in the field with the mouse doesn't drag the card
    tile.querySelector('.frame').after(input);
    input.focus();
    input.select();
    return input;
  };
  return iconBtn('tbtn-note', t('edit_caption'), ICON_EDIT, (e) => {
    e.preventDefault(); e.stopPropagation();
    if (!S.boardBusy && !tile.querySelector('.note-input')) tile._editNote();
  });
}

// Edit buttons on the card of a shot or an external collection item. can says where it can move, or null
// (the Picked view: only part of the collection shows there, so the order can't be edited).
function editControls(tile, src, x, can) {
  tile.dataset.key = itemKey(src, x.id);
  const frame = tile.querySelector('.frame');
  const btns = tileBtns(frame);
  btns.prepend(S.boardStory ? lineButton(tile, src, x) : noteButton(tile, src, x));
  if (S.boardStory) tile.setAttribute('draggable', 'true');     // a card without its film isn't a link
  btns.append(pickButton(tile, src, x));
  if (can) moveButtons(frame, src, x.id, can);
}

// A group heading (the caption of a script line): a click on it edits the caption of the whole group at once;
// the Move up and Move down arrows move the whole group. Items without a caption get a thin rule above.
function partHead(note, can, list = []) {
  if (!note) return el('div', { class: 'b-part b-part-end' });
  const head = el('div', { class: 'b-part' });
  head.dataset.key = `group:${note}`;
  const name = el('button', { type: 'button', class: 'b-part-name', title: t('rename_caption'), text: note });
  const board = S.board;
  head._editNote = () => {
    // Focus after the edit goes to the heading with the new caption; if the server refused, to the same heading (alt).
    // kept: the groups merged and both lines had storyboard texts, so the texts of line to stayed.
    const input = noteField(note, (to, back) => boardEdit('groups', 'PATCH', { note, to },
      back ? { key: `group:${to}`, alt: `group:${note}`, cls: 'b-part-name' } : null, board)
      .then((r) => { if (r && r.kept) flashBoard(t('story_kept', { note: to })); }),
      (back) => { input.remove(); name.hidden = false; if (back) name.focus(); });
    name.hidden = true;
    head.prepend(input);
    input.focus();
    input.select();
    return input;
  };
  name.addEventListener('click', () => { if (!S.boardBusy) head._editNote(); });
  head.append(name);
  const counts = groupCount(list);
  if (counts) head.append(el('span', { class: 'b-part-count', text: counts }));
  if (can && (can.up || can.down)) {
    const btns = el('span', { class: 'b-part-btns' });
    for (const [dir, ok] of [['up', can.up], ['down', can.down]]) {
      if (!ok) continue;
      const cls = dir === 'up' ? 'gmove-up' : 'gmove-down';
      btns.append(iconBtn(cls, t(dir === 'up' ? 'move_up' : 'move_down'), dir === 'up' ? ICON_UP : ICON_DOWN, () => {
        boardEdit('move', 'POST', { group: note, dir }, { key: `group:${note}`, cls });
      }));
    }
    head.append(btns);
  }
  return head;
}

// The item caption (the beat and script line; the bridge sends it or the user edits it): neighbouring items with
// one caption go under one heading, as on a storyboard. A collection without captions is a plain grid
// without headings. The caption is third-party text, so textContent only.
// links are the external collection items (an archive clip, an Internet Archive film, a YouTube, Vimeo or NASA
// video, a photo). The server sets the overall order with the place field; under a heading the shots come first,
// then the external items of that line. A shot's number i counts only among shots: the shot page pages through the collection by it.
// picked is the Picked view: only items marked with Pick, without order arrows.
// The group count by source: "7 shots · 3 archive · 1 IA film · 2 NASA · 5 YouTube · 2 Vimeo · 1 photo", non-zero only.
const COUNT_KEYS = [['archive', 'archive_count'], ['ia', 'ia_count'], ['nasa', 'nasa_count'], ['youtube', 'youtube_count'], ['vimeo', 'vimeo_count'],
  ['photo', 'photos_count']];

function groupCount(list) {
  const shots = list.filter((e) => !e.link).length;
  const parts = shots ? [nOf('shots_count', shots)] : [];
  for (const [kind, key] of COUNT_KEYS) {
    const n = list.filter((e) => e.link && e.x.kind === kind).length;
    if (n) parts.push(nOf(key, n));
  }
  return parts.join(' · ');
}

function boardParts(items, links = [], picked = false) {
  let all = [...items.map((item, i) => ({ x: item, i })),
    ...links.filter((x) => x && LINK_KINDS[x.kind]).map((link) => ({ x: link, link: true }))];
  const at = (e) => (Number.isFinite(e.x.place) ? e.x.place : Infinity);
  if (all.length > items.length) all.sort((a, b) => (at(a) - at(b)) || 0);
  if (picked) all = all.filter((e) => e.x.picked);
  const runs = [];
  for (const e of all) {
    const note = e.x.note || '';
    if (runs.length && runs[runs.length - 1].note === note) runs[runs.length - 1].list.push(e);
    else runs.push({ note, list: [e] });
  }
  const out = [];
  runs.forEach((run, r) => {
    if (r || run.note) out.push(partHead(run.note, picked ? null : { up: r > 0, down: r < runs.length - 1 }, run.list));
    const shots = run.list.filter((e) => !e.link);
    const ext = run.list.filter((e) => e.link);
    const can = (k, n) => (picked ? null : { up: k > 0, down: k < n - 1 });
    shots.forEach((e, k) => out.push(boardTile(e.x, e.i, can(k, shots.length))));
    ext.forEach((e, k) => out.push(linkTile(e.x, can(k, ext.length))));
  });
  return out;
}

// Remove on a collection card takes two clicks: the first asks "Remove?", the second removes. Moving the mouse
// off the tile or focus off the button cancels the question. Otherwise, after a removal the next tile would take
// its place, and a stray second click would remove that one too.
// One button for a shot and for an external item: path is the item's address on the server.
function removeButton(tile, path) {
  const rm = el('button', {
    type: 'button', class: 'btn btn-small tile-act', text: t('remove_item'),
    onclick: async (e) => {
      e.preventDefault(); e.stopPropagation();
      const btn = e.currentTarget;
      if (!btn.dataset.ask) { btn.dataset.ask = '1'; btn.textContent = t('remove_item_ask'); return; }
      btn.disabled = true;
      try {
        await api(path, { method: 'DELETE' });
        S.boards = null;
        await refreshBoard();
      } catch (err) {
        // The server refused: the item stays, and the button works again, not greyed out and without the question.
        showAlert(err.message, 'board-alert');
        btn.disabled = false;
        unask();
      }
    },
  });
  const unask = () => { if (rm.dataset.ask && !rm.disabled) { delete rm.dataset.ask; rm.textContent = t('remove_item'); } };
  tile.addEventListener('mouseleave', unask);
  rm.addEventListener('blur', unask);
  tile.append(rm);
}

// can: where the shot can move within the group (editControls); null in the Picked view.
function boardTile(item, i, can = null) {
  const b = S.board;
  const label = `${title(item)}, ${item.tc_in}, ${secs(item.duration)}`;
  const a = el(item.missing ? 'div' : 'a', { class: item.missing ? 'tile gone' : 'tile', href: item.link, 'data-i': i, 'aria-label': label });
  const frame = el('div', { class: 'frame' },
    item.thumbs.length ? el('img', { src: item.thumbs[item.poster] || item.thumbs[0], alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' }) : null);
  a.append(frame, cardCaption(item));
  a._item = item;
  cardOverlay(frame, item);
  let flag = '';
  if (item.missing) flag = t('missing_flag');
  else if (item.shots > 1) flag = t('piece_flag', { n: nOf('shots_count', item.shots) });
  else if (item.shift_start || item.shift_end) flag = t('edited_flag');
  else if (item.hidden) flag = t('hidden_flag');
  if (flag) frame.append(el('span', { class: 'flag', text: flag }));
  removeButton(a, `/api/boards/${encodeURIComponent(b.id)}/items/${item.id}`);
  editControls(a, 'item', item, can);
  if (item.missing) return a;
  // Download exactly this collection range: the shot, the range up to shot to and the edge shifts, as in the ZIP.
  const params = new URLSearchParams({ mode: 'exact', audio: '1', start: String(item.shift_start || 0),
    end: String(item.shift_end || 0) });
  if (item.to) params.set('to', item.to);
  tileBtns(frame, cardDlButton(a, item.shot, params.toString(), 'board-alert'),
    ...hostButtons(shotHostRoute(item.shot, params.toString(), b.id), 'board-alert'));
  if (cardDl.has(a._dlKey)) requestAnimationFrame(() => paintCardDl(a._dlKey));
  hoverable(a);
  a.addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    stopHover();
    go(item.link, { fromBoard: b.id, item: i });
  });
  return a;
}

// --- the Storyboard view: the collection as a storyboard (server/storyboard.py) -----------------------
// The server builds the board (project details, stages, parts, lines in order): the story field of the collection
// answer. A line's items are [kind, number] of its tiles, Pick-marked first; the tiles are the same as in the grid
// (boardTile, linkTile), without order arrows. Board texts are third-party text (Claude writes them from the
// script): textContent only. Every field is edited with a click: an input, Save or Enter (⌘↩ for multi-line
// fields), Esc and Cancel cancel. A field is one PATCH …/storyboard.
// The same board is built by hand: a script pasted into a box becomes lines and parts, lines and parts are added, moved
// and deleted, cards go from line to line. Each step is one POST …/storyboard/edit (server/storyboard.py, EDITS; the
// rules that split a script are there too, split_script), and the last one can be undone (storyNote).

// Script line fields: key, label (text key), character limit as on the server, whether it is multi-line
// (server/storyboard.py, LINE_FIELDS).
const STORY_LINE = [['time', 'sb_time', 60], ['text', 'sb_text', 1500, true], ['style', 'sb_style', 200],
  ['source', 'sb_source', 300], ['on_screen', 'sb_on_screen', 2000, true], ['picture', 'sb_picture', 2000, true],
  ['animation', 'sb_animation', 600, true], ['sound', 'sb_sound', 600, true], ['voice', 'sb_voice', 200],
  ['voice_url', 'sb_voice_url', 500]];
const STORY_FIELD = Object.fromEntries(STORY_LINE.map((x) => [x[0], x]));
// Fields with a label above the value, in order under the line heading.
const STORY_LABELED = ['on_screen', 'picture', 'animation', 'sound', 'voice', 'voice_url'];
// Project details: six in a row under the stages, the other three in the header and the headline.
const STORY_PASS_ROW = [['production', 'sb_production'], ['client', 'sb_client'], ['studio', 'sb_studio'],
  ['runtime', 'sb_runtime'], ['reference', 'sb_reference'], ['draft', 'sb_draft']];
const STORY_PASS = [['title', 'sb_title'], ['heading', 'sb_heading'], ['project', 'sb_project'], ...STORY_PASS_ROW];
const STORY_KINDS = [['', 'sb_kind_none'], ['voice', 'sb_kind_voice'], ['sfx', 'sb_kind_sfx']];

// Where the field lives: project details, part number n, or the line with caption line. This gives the edit
// body and the focus key.
function storyBody(scope, name, value) {
  if (scope.part) return { part: { n: scope.part, [name]: value } };
  if (scope.line != null) return { lines: [{ line: scope.line, [name]: value }] };
  return { passport: { [name]: value } };
}
const storyKey = (scope, name) => `${scope.part ? `part:${scope.part}` : scope.line != null ? `line:${scope.line}` : 'passport'}:${name}`;

const storySave = (body, focus) => storySend('storyboard', 'PATCH', body, t('story_saved'), focus);
const storyEdit = (body, said, focus) => storySend('storyboard/edit', 'POST', body, said, focus);
// A field of the board. The time and text of a line go as a step by hand: the caption of a line without shots is made from
// them, and it follows them (r.lines holds the line's caption after the step).
const storyPut = (scope, name, value) => (scope.line != null && (name === 'time' || name === 'text')
  ? storyEdit({ op: 'line', line: scope.line, [name]: value }, t('story_saved'), (r) => storyKey({ line: r.lines[0] || scope.line }, name))
  : storySave(storyBody(scope, name, value), storyKey(scope, name)));

// Sends one step and draws the board again: from the answer (story), or from the collection read again when the step could
// change captions and order of its items. said: what the line with Undo says. focus: what gets the focus then, a data-f of
// the board, { key, cls } of a card's button, or a function of the answer.
async function storySend(path, method, body, said, focus) {
  const b = S.board;
  if (!b || S.boardBusy) return false;
  S.boardBusy = true;
  showAlert('', 'board-alert');
  // The button the step was made with, or for Save in an open field the button that opened it: Undo focuses it again.
  const a = document.activeElement;
  const ed = a && a.closest ? a.closest('.sb-ed') : null;
  const back = (a && a.dataset && a.dataset.f) || (ed && ed._by) || null;
  const undo = path === 'storyboard/undo' ? storyStep : null;
  let ok = true;
  try {
    const r = await api(`/api/boards/${encodeURIComponent(b.id)}/${path}`, { method, body: JSON.stringify(body),
      headers: { 'Content-Type': 'application/json' } });
    S.boards = null;
    if (S.board && S.board.id === b.id) {
      if (boardFile.board === b.id && !boardFile.busy) boardFile.text = '';
      const at = typeof focus === 'function' ? focus(r) : focus;
      if (at && at.key) S.boardFocus = at; else S.storyFocus = at;
      // Undo turns back what the step did to the numbers of the parts and the caption of a line.
      storyShift = { board: b.id, ...(undo ? storyUnshift(undo.shift) : storyShiftOf(body, r, b.story)) };
      Object.assign(storyStep, { board: b.id, undo: r.undo || null, text: r.undo ? said : '', error: false, back,
        until: Date.now() + UNDO_MS, shift: null });
      if (r.story) { S.board.story = r.story; S.boardBusy = false; renderBoard(); } else await refreshBoard();
    }
  } catch (err) {
    // The server refused: an open field keeps the typed text, and the reason stands in the line at the bottom. The board
    // has changed elsewhere (409): it is read again, and the open fields, the one that was saving too, keep their words.
    ok = false;
    Object.assign(storyStep, { board: b.id, undo: null, text: err.message, error: true, shift: null });
    storyNote();
    if (err.status === 409) {
      for (const x of $('b-story').querySelectorAll('.sb-ed')) x._saving = false;
      if (body.op === 'script') Object.assign(storyDraft, { board: b.id, text: body.text });
      await refreshBoard();
    }
  } finally {
    storyShift = null;
    S.boardBusy = false;
  }
  return ok;
}

// What a step does to the places of open fields (storyTyped): parts that change their numbers and a line whose caption
// changes. parts: [old number, new number] for every old part, new 0 when it is gone; line: [old caption, new caption].
// A script or a new part adds parts after the part of its place: their count is known from the board read after it
// (insert, resolved in renderStory).
let storyShift = null;

function storyShiftOf(body, r, story) {
  const old = story && Array.isArray(story.parts) ? story.parts.length : 0;
  const nums = Array.from({ length: old }, (_, i) => i + 1);
  if (body.op === 'part_move') {
    const order = nums.slice();
    order.splice(body.to - 1, 0, ...order.splice(body.part - 1, 1));
    return { parts: nums.map((n) => [n, order.indexOf(n) + 1]) };
  }
  if (body.op === 'part_delete') return { parts: nums.map((n) => [n, n === body.part ? 0 : n > body.part ? n - 1 : n]) };
  if (body.op === 'part_add' || body.op === 'script') {
    // The place: after a line (its part), at the start of a part, or at the end (then no part moves).
    const lines = story && Array.isArray(story.lines) ? story.lines : [];
    const after = body.after != null ? lines.find((x) => x.line === body.after) : null;
    const at = body.after != null ? (after ? after.part || 0 : old) : body.part != null ? body.part : old;
    return { insert: { at, old } };
  }
  if (body.op === 'line' && r && Array.isArray(r.lines) && r.lines[0] && r.lines[0] !== body.line) {
    return { line: [body.line, r.lines[0]] };
  }
  return {};
}

// The parts of an insert, once the board after it is known: count is its number of parts now.
function storyResolve(shift, count) {
  if (!shift || !shift.insert) return shift;
  const { at, old } = shift.insert;
  const added = Math.max(0, count - old);
  const parts = Array.from({ length: old }, (_, i) => [i + 1, i + 1 <= at ? i + 1 : i + 1 + added]);
  return { ...shift, insert: null, parts };
}

// The way back for Undo: the parts the step added are gone again, the moved ones return, the caption is the old one.
function storyUnshift(shift) {
  if (!shift) return {};
  return { parts: shift.parts ? shift.parts.filter(([, now]) => now).map(([was, now]) => [now, was]) : null,
    gone: !!shift.parts, line: shift.line ? [shift.line[1], shift.line[0]] : null };
}

// The data-f of an open field after the shift: '' when its part is gone.
function storyShifted(by, shift) {
  if (!shift || !by) return by;
  const field = /^part:(\d+):(label|time|mood|title)$/.exec(by);
  if (field && shift.parts) {
    const now = new Map(shift.parts).get(Number(field[1]));
    // An unknown number after Undo is a part the step had added: it is gone again.
    if (now === undefined) return shift.gone ? '' : by;
    return now ? `part:${now}:${field[2]}` : '';
  }
  if (shift.line) {
    const [was, now] = shift.line;
    if (by === `part:${was}`) return `part:${now}`;             // "+ Part" under the line
    const name = by.slice(by.lastIndexOf(':') + 1);
    if (by === `line:${was}:${name}` && STORY_FIELD[name]) return `line:${now}:${name}`;
  }
  return by;
}

// What the last step did, with Undo, in a thin line at the bottom of the window, like the one after Hide shot. It leaves
// after UNDO_MS, but not from under the mouse or the keyboard focus. A refusal stands there too, until the next step.
// back: the button the step was made with (data-f); it gets the focus again after Undo.
// shift: what the step did to the parts and captions (storyShiftOf), turned back by its Undo.
const storyStep = { board: null, undo: null, text: '', error: false, back: null, until: 0, shift: null };

function storyNote() {
  const root = $('b-story');
  const old = root.querySelector('.sb-said');
  if (old) old.remove();
  if (!storyStep.text || !S.board || storyStep.board !== S.board.id) return;
  const line = el('div', { class: `hidden-line sb-said${storyStep.error ? ' error' : ''}`, role: 'status' },
    el('span', { text: storyStep.undo ? `${storyStep.text} ·` : storyStep.text }),
    storyStep.undo ? el('button', { type: 'button', class: 'link-btn undo', 'data-f': 'undo', text: t('undo'),
      onclick: () => storySend('storyboard/undo', 'POST', { undo: storyStep.undo }, '', storyStep.back) }) : null);
  root.append(line);
  if (storyStep.error) return;
  const leave = () => {
    if (!line.isConnected) return;
    if (line.matches(':hover') || line.querySelector(':focus-visible')) { setTimeout(leave, 500); return; }
    storyStep.text = '';
    line.remove();
  };
  setTimeout(leave, Math.max(0, storyStep.until - Date.now()));
}

// A board field: the text (or "+ field name" for an empty one); a click opens an input in its place.
function storyField(scope, name, value, label, max, multi = false, cls = '') {
  const key = storyKey(scope, name);
  const show = el('button', { type: 'button', class: `sb-f${value ? '' : ' empty'}${cls ? ` ${cls}` : ''}`, 'data-f': key,
    title: t('sb_edit_tip', { field: t(label) }), text: value || t('sb_add', { field: t(label) }) });
  const box = el('div', { class: 'sb-fbox' }, show);
  show.addEventListener('click', () => { if (!S.boardBusy && !box.querySelector('.sb-ed')) show._open(); });
  show._open = () => {
    const input = el(multi ? 'textarea' : 'input', { maxlength: String(max), spellcheck: 'false', 'aria-label': t(label),
      ...(multi ? { rows: '4', title: t('sb_multi_tip') } : {}) });
    input.value = value || '';
    const close = () => { ed.remove(); show.hidden = false; show.focus(); };
    const save = async () => {
      const v = input.value.trim();
      if (v === (value || '')) { close(); return; }
      ed._saving = true;
      ed._saving = await storyPut(scope, name, v);
    };
    const ed = el('div', { class: 'sb-ed' }, input, el('div', { class: 'sb-ed-btns' },
      el('button', { type: 'button', class: 'btn btn-small', text: t('save'), onclick: save }),
      el('button', { type: 'button', class: 'link-btn', text: t('cancel'), onclick: close })));
    input.addEventListener('keydown', (e) => {
      e.stopPropagation();
      if (e.key === 'Escape') { e.preventDefault(); close(); }
      else if (e.key === 'Enter' && !e.isComposing && (!multi || e.metaKey || e.ctrlKey)) { e.preventDefault(); save(); }
    });
    ed._by = key;
    show.hidden = true;
    box.append(ed);
    input.focus();
    if (!multi) input.select();
  };
  return box;
}

// The open fields and forms of the board and what is typed in them, for a step that draws the board again: _by is the data-f
// of the button that opens one. The one that has just saved its words closes; the script box keeps its own (storyDraft).
// shift: what the step did to the parts and captions (storyShift): a field of a moved part opens on that part, a field
// of a deleted one closes.
function storyTyped(root, shift = null) {
  return [...root.querySelectorAll('.sb-ed')].filter((ed) => ed._by && !ed._saving)
    .map((ed) => ({ by: storyShifted(ed._by, shift),
      values: [...ed.querySelectorAll('input, textarea')].map((x) => x.value) }))
    .filter((x) => x.by);
}

function storyTypedBack(root, typed) {
  for (const { by, values } of typed) {
    const btn = root.querySelector(`[data-f="${CSS.escape(by)}"]`);
    if (!btn) continue;                  // its line or part is gone
    btn._open();
    const ed = [...root.querySelectorAll('.sb-ed')].find((x) => x._by === by);
    const inputs = [...ed.querySelectorAll('input, textarea')];
    inputs.forEach((x, i) => { x.value = values[i]; });
    // At the end of the words: opening a field selects them, and the next key would replace them.
    if (inputs.length === 1) inputs[0].setSelectionRange(values[0].length, values[0].length);
  }
}

// The label above a filled field; an empty one reads "+ field name" by itself.
function storyLabeled(label, field) {
  return el('div', { class: 'sb-pair' }, el('span', { class: 'label', text: t(label) }), field);
}

// Heading fonts of the storyboard when [storyboard] font is empty: the system font, which every Mac has.
const SB_FONTS = 'system-ui, -apple-system, "Helvetica Neue", Arial, sans-serif';
const SB_FONT_NAME = /^[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}$/;     // the same check as the server (storyboard.FONT_NAME)

function renderStory(root, b) {
  const st = b.story && typeof b.story === 'object' ? b.story : {};
  const p = st.passport || {};
  const items = new Map((b.items || []).map((x, i) => [x.id, { x, i }]));
  const links = new Map((b.links || []).filter((x) => x && LINK_KINDS[x.kind]).map((x) => [x.id, x]));
  const out = [];
  const parts = Array.isArray(st.parts) ? st.parts : [];
  const all = Array.isArray(st.lines) ? st.lines : [];
  const lines = all.filter((x) => x.line);
  // The studio mark from the settings ([storyboard]): the name, the logo and the heading font; empty by default.
  const brand = b.brand && typeof b.brand === 'object' ? b.brand : {};
  const font = typeof brand.font === 'string' && SB_FONT_NAME.test(brand.font) ? `"${brand.font}", ${SB_FONTS}` : SB_FONTS;
  root.style.setProperty('--sb-font', font);
  if (!storyMade(st)) {
    // No storyboard yet: a box for the script and one button.
    out.push(storyScript({}, null));
  } else {
    out.push(...storyTop(p, Array.isArray(st.stages) ? st.stages : [], brand));
    // Consecutive lines of one part go under its header; a part without lines stands where its number puts it.
    const secs = [];
    for (const line of lines) {
      if (!secs.length || secs[secs.length - 1].n !== line.part) secs.push({ n: line.part, lines: [] });
      secs[secs.length - 1].lines.push(line);
    }
    for (const { n } of parts) {
      if (secs.some((x) => x.n === n)) continue;
      const at = secs.findIndex((x) => x.n > n);
      secs.splice(at < 0 ? secs.length : at, 0, { n, lines: [] });
    }
    const byN = new Map(parts.map((x) => [x.n, x]));
    secs.forEach((sec, k) => {
      const part = byN.get(sec.n);
      const box = el('section', { class: 'sb-part' });
      if (part) box.append(storyPartHead(part, parts.length));
      if (!sec.lines.length) box.append(storyGap({ part: sec.n }, sec.n, 'open'));
      sec.lines.forEach((line, i) => {
        box.append(storyLine(line, items, links, part, storyMoves(secs, k, i)),
          storyGap({ after: line.line }, sec.n || 0, k === secs.length - 1 && i === sec.lines.length - 1 ? 'open' : ''));
      });
      out.push(box);
    });
    if (!secs.length) out.push(storyGap({}, 0, 'open'));
  }
  if (all.length > lines.length || (lines.length && items.size + links.size)) out.push(storyLoose(all.find((x) => !x.line), items, links));
  const shift = storyShift && storyShift.board === b.id ? storyResolve(storyShift, parts.length) : null;
  if (shift) {
    storyShift = null;
    if (!shift.gone) storyStep.shift = shift;                  // for Undo of this step
    if (shift.line && storyDraft.at === shift.line[0]) storyDraft.at = shift.line[1];
  }
  const typed = root._board === b.id ? storyTyped(root, shift) : [];
  root._board = b.id;
  root.replaceChildren(...out);
  storyNote();
  storyDraftBack(root, b);
  storyTypedBack(root, typed);
  const f = S.storyFocus;
  S.storyFocus = null;
  if (!f) return;
  // At the first and the last place one of the two arrows is gone: the focus goes to the other.
  const at = root.querySelector(`[data-f="${CSS.escape(f)}"]`)
    || root.querySelector(`[data-f="${CSS.escape(f.replace(/:(up|down)$/, (x) => (x === ':up' ? ':down' : ':up')))}"]`);
  if (at) at.focus({ preventScroll: f === 'undo' });
}

// Whether the collection has a storyboard: a script line (a caption makes one too), a part or any project details.
function storyMade(st) {
  return (st.lines || []).some((x) => x.line) || (st.parts || []).length > 0 || STORY_PASS.some(([k]) => (st.passport || {})[k]);
}

// The top of the board: the header as in the SVG (the studio and "Client × studio" on the left, the logo in the middle,
// the project and draft on the right), the stages of work, the project details and the headline. Only what is filled in
// shows; Project details, or a click on any of them, opens them all in one form.
function storyTop(p, stages, brand) {
  const studio = typeof brand.studio === 'string' ? brand.studio : '';
  const logo = typeof brand.logo === 'string' && brand.logo.startsWith('/media/') ? brand.logo : null;
  const box = el('div', { class: 'sb-details' });
  const open = (name) => {
    if (box.querySelector('.sb-form')) return;
    const was = [...box.children];
    const close = () => { box.replaceChildren(...was); more.focus(); };
    const form = storyForm(p, close);
    box.replaceChildren(form);
    (form.inputs.get(name) || form.inputs.get('title')).focus();
  };
  const value = (k, label, cls = '') => (p[k] ? el('button', { type: 'button', class: `sb-f${cls ? ` ${cls}` : ''}`, 'data-f': `passport:${k}`,
    title: t('sb_edit_tip', { field: t(label) }), text: p[k], onclick: () => open(k) }) : null);
  const more = el('button', { type: 'button', class: 'link-btn sb-more', 'data-f': 'details', text: t('story_details'), onclick: () => open('title') });
  more._open = () => open('title');
  const pass = STORY_PASS_ROW.map(([k, label]) => [label, value(k, label)]).filter(([, v]) => v);
  if (pass.length) box.append(el('div', { class: 'sb-pass' }, ...pass.map(([label, v]) => storyLabeled(label, v))));
  const title = value('title', 'sb_title', 'sb-title');
  if (title) box.append(title);
  return [
    el('div', { class: logo ? 'sb-head with-logo' : 'sb-head' },
      el('div', { class: 'sb-head-l' }, studio ? el('span', { class: 'label', text: studio }) : null, value('heading', 'sb_heading')),
      logo ? el('img', { class: 'sb-logo', src: logo, alt: studio, draggable: 'false' }) : null,
      el('div', { class: 'sb-head-r' }, value('project', 'sb_project'),
        p.draft ? el('span', { class: 'label', text: `${t('sb_draft')} ${p.draft}` }) : null, more)),
    // Stages of work: the current one is marked, and a click makes a stage current.
    el('div', { class: 'sb-stages', role: 'group', 'aria-label': t('sb_stages') }, ...stages.map((name, k) => {
      const n = k + 1;
      return el('button', { type: 'button', class: 'sb-stage', 'data-f': `stage:${n}`, 'aria-pressed': String(n === p.stage),
        title: t('sb_stage'), text: `${String(n).padStart(2, '0')} ${name}`,
        onclick: () => { if (n !== p.stage) storySave({ passport: { stage: n } }, `stage:${n}`); } });
    })),
    box];
}

// All project details at once: Enter or Save saves what changed, Esc and Cancel leave everything as it was.
function storyForm(p, close) {
  const inputs = new Map(STORY_PASS.map(([k, label]) => {
    const input = el('input', { maxlength: '200', spellcheck: 'false', 'aria-label': t(label) });
    input.value = p[k] || '';
    return [k, input];
  }));
  const form = el('form', { class: 'sb-ed sb-form', autocomplete: 'off', onsubmit: (e) => {
    e.preventDefault();
    const changed = [...inputs].map(([k, input]) => [k, input.value.trim()]).filter(([k, v]) => v !== (p[k] || ''));
    if (!changed.length) { close(); return; }
    form._saving = true;
    storySave({ passport: Object.fromEntries(changed) }, 'details').then((ok) => { form._saving = ok; });
  } }, el('div', { class: 'sb-form-grid' }, ...STORY_PASS.map(([k, label]) => storyLabeled(label, inputs.get(k)))),
  el('div', { class: 'sb-ed-btns' }, el('button', { type: 'submit', class: 'btn btn-small', text: t('save') }),
    el('button', { type: 'button', class: 'link-btn', text: t('cancel'), onclick: close })));
  form.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.key === 'Escape') { e.preventDefault(); close(); }
  });
  form.inputs = inputs;
  form._by = 'details';
  return form;
}

// The box for a script: a whole one at first, more of it later (at is the place: after a line, at the start of a part,
// or the end of the board). The server splits it into lines and parts. Enter starts a new row, so a new line; ⌘↩ saves.
// What is typed stays when another step draws the board again, and when the person looks at something else (storyDraft).
const storyDraft = { board: null, at: '', text: '' };
const gapKey = (at) => (at.after != null ? at.after : at.part != null ? String(at.part) : '');

function storyScript(at, close) {
  const input = el('textarea', { rows: close ? '3' : '12', spellcheck: 'false', 'aria-label': t('story_script'), placeholder: t('story_script_ph') });
  const keep = () => Object.assign(storyDraft, { board: S.board.id, at: gapKey(at), text: input.value });
  const drop = () => { storyDraft.text = ''; close(); };
  const save = async () => {
    if (!input.value.trim()) { input.focus(); return; }
    storyDraft.text = '';
    // Then "+ Line" under the last new line is ready for the next one; a first script stays in sight from its top.
    const ok = await storyEdit({ op: 'script', text: input.value, ...at }, t('story_added'),
      (r) => (close && r.lines.length ? `add:${r.lines[r.lines.length - 1]}` : null));
    if (!ok) keep();
  };
  input.addEventListener('input', keep);
  input.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.key === 'Escape' && close) { e.preventDefault(); drop(); }
    else if (e.key === 'Enter' && !e.isComposing && (e.metaKey || e.ctrlKey)) { e.preventDefault(); save(); }
  });
  return el('div', { class: `sb-ed sb-script${close ? '' : ' first'}` }, input, el('div', { class: 'sb-ed-btns' },
    el('button', { type: 'button', class: `btn${close ? ' btn-small' : ''}`, text: t(close ? 'story_add' : 'story_make'), onclick: save }),
    close ? el('button', { type: 'button', class: 'link-btn', text: t('cancel'), onclick: drop }) : null));
}

// Opens the box with the script that was being typed. The line it stood under may be gone: then at the end of the board.
function storyDraftBack(root, b) {
  const text = storyDraft.board === b.id ? storyDraft.text : '';
  if (!text) return;
  if (!root.querySelector('.sb-script')) {
    const btn = root.querySelector(`[data-f="${CSS.escape(`add:${storyDraft.at}`)}"]`) || root.querySelector('.sb-gap.open [data-f^="add:"]');
    if (btn) btn._open();
  }
  const input = root.querySelector('.sb-script textarea');
  if (input) input.value = text;
}

// The place under a line, or in a part without lines, with "+ Line" and "+ Part". n is the number of the part it is in.
// A new part takes the lines below it. cls 'open': the buttons always show, otherwise on hover and focus.
function storyGap(at, n, cls) {
  const row = el('div', { class: `sb-gap${cls ? ` ${cls}` : ''}` });
  const add = (f, field, make) => {
    const btn = el('button', { type: 'button', class: 'link-btn', 'data-f': `${f}:${gapKey(at)}`, text: t('sb_add', { field: t(field) }) });
    btn._open = () => {
      const btns = [...row.children];
      const box = make(() => { row.replaceChildren(...btns); row.classList.remove('editing'); btn.focus(); });
      row.classList.add('editing');
      box._by = box.classList.contains('sb-script') ? null : `${f}:${gapKey(at)}`;
      row.replaceChildren(box);
      box.children[0].focus();
    };
    btn.addEventListener('click', () => { if (!S.boardBusy) btn._open(); });
    return btn;
  };
  row.append(add('add', 'sb_line', (close) => storyScript(at, close)), add('part', 'sb_part', (close) => storyPartNew(at, n, close)));
  return row;
}

function storyPartNew(at, n, close) {
  const input = el('input', { maxlength: '120', spellcheck: 'false', 'aria-label': t('sb_part_title'), placeholder: t('sb_part_title') });
  const save = async () => {
    ed._saving = true;
    ed._saving = await storyEdit({ op: 'part_add', title: input.value.trim(), ...at }, t('story_part_added'), `part:${n + 1}:title`);
  };
  input.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.key === 'Escape') { e.preventDefault(); close(); }
    else if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); save(); }
  });
  const ed = el('div', { class: 'sb-ed' }, input, el('div', { class: 'sb-ed-btns' },
    el('button', { type: 'button', class: 'btn btn-small', text: t('story_add'), onclick: save }),
    el('button', { type: 'button', class: 'link-btn', text: t('cancel'), onclick: close })));
  return ed;
}

// Where Move up and Move down put line i of section k, as the place of a step (after a line or at the start of a part):
// within its part, then over the edge into the neighbouring one. null: nowhere. before is the place in front of the line.
function storyMoves(secs, k, i) {
  const { n, lines } = secs[k];
  const start = (sec) => ({ part: sec.n || 0 });
  const end = (sec) => (sec.lines.length ? { after: sec.lines[sec.lines.length - 1].line } : start(sec));
  const before = i ? { after: lines[i - 1].line } : start(secs[k]);
  let up = null;
  if (i) up = i > 1 ? { after: lines[i - 2].line } : start(secs[k]);
  else if (k) up = end(secs[k - 1]);
  else if (n) up = { part: 0 };          // out of the first part: above its heading
  const down = i < lines.length - 1 ? { after: lines[i + 1].line } : k < secs.length - 1 ? start(secs[k + 1]) : null;
  return { before, up, down };
}

// Move up, Move down and Delete of a line or a part; a line also has a handle to drag it by.
function storyButtons(name, { up, down, remove, what, grip }) {
  const btn = (f, label, icon, fn) => iconBtn(`sb-${f}`, label, icon, fn, { 'data-f': `${name}:${f}` });
  return el('span', { class: 'b-part-btns' }, grip ? dragHandle(t('story_drag')) : null,
    up ? btn('up', t('move_up'), ICON_UP, up) : null, down ? btn('down', t('move_down'), ICON_DOWN, down) : null,
    btn('remove', what, ICON_REMOVE, remove));
}

function storyPartHead(part, count) {
  const scope = { part: part.n };
  const move = (by, f) => () => storyEdit({ op: 'part_move', part: part.n, to: part.n + by }, t('story_part_moved'), `part:${part.n + by}:${f}`);
  const mood = storyField(scope, 'mood', part.mood, 'sb_mood', 600, true);
  return el('div', { class: 'sb-part-head', 'data-part': part.n },
    el('div', { class: 'sb-part-meta' }, storyField(scope, 'label', part.label, 'sb_label', 40),
      storyField(scope, 'time', part.time, 'sb_time', 60), part.mood ? null : mood,
      storyButtons(`part:${part.n}`, { up: part.n > 1 ? move(-1, 'up') : null, down: part.n < count ? move(1, 'down') : null,
        what: t('story_part_delete'), remove: () => storyEdit({ op: 'part_delete', part: part.n }, t('story_part_deleted'), 'undo') })),
    storyField(scope, 'title', part.title, 'sb_part_title', 120, false, 'sb-part-title'),
    part.mood ? storyLabeled('sb_mood', mood) : null);
}

// Shots and other items without a caption: they are in the collection, but in no line. An empty one shows only while a
// card is dragged, as a place to drop it.
function storyLoose(line, items, links) {
  const opts = line ? storyOptions(line, items, links) : [];
  return el('section', { class: `sb-loose${opts.length ? '' : ' none'}`, 'data-line': '' }, el('span', { class: 'label', text: t('story_loose') }),
    el('div', { class: 'sb-opts' }, ...opts.map((o) => el('div', { class: 'sb-opt' }, o.tile, storyOptCap(o)))));
}

// A line's options in board order (Pick first): the card (the same as in the grid, without order arrows) and,
// for the caption and FOOTAGE, the number, caption, year, source and address. The card's own caption goes away:
// a short "N · caption · year ↗" line stands under the frame. Titles, channels and hosts are third-party text:
// textContent only.
function storyOptions(line, items, links) {
  const out = [];
  for (const ref of Array.isArray(line.items) ? line.items : []) {
    const [src, id] = Array.isArray(ref) ? ref : [];
    let o = null;
    if (src === 'item' && items.has(id)) {
      const { x, i } = items.get(id);
      o = { tile: boardTile(x, i, null), name: title(x), year: x.year,
        source: [t('title'), x.tc_in].filter(Boolean).join(' · '), url: null };
    } else if (src === 'link' && links.has(id)) {
      const x = links.get(id);
      o = { tile: linkTile(x, null), name: x.title || t(LINK_KINDS[x.kind]), year: x.year, source: storySource(x),
        url: httpsUrl(x.url) };
    }
    if (!o) continue;
    o.n = out.length + 1;
    const cap = o.tile.querySelector('.cap') || o.tile.querySelector('.yt-cap');
    if (cap) cap.remove();
    out.push(o);
  }
  return out;
}

// The source of an external item in FOOTAGE, as in the SVG (server/library.py, board_svg): kind, time and channel
// for a video, the host for a photo. The year stands apart, after the caption.
function storySource(x) {
  if (x.kind === 'archive') return x.source || t('link_archive');
  if (LINK_WHOLE[x.kind]) return `${t(LINK_KINDS[x.kind])} · ${linkSource({ ...x, year: null })}`;
  if (x.kind === 'photo') return [t('link_photo'), x.host].filter(Boolean).join(' · ');
  return [t(LINK_KINDS[x.kind]), linkSource(x)].filter(Boolean).join(' · ');
}

// The one-line caption under the frame: number, caption (truncated), year; "↗" opens the source in a new tab
// (a library shot has none: a click on the frame opens the shot anyway).
function storyOptCap(o) {
  return el('div', { class: 'sb-optcap' }, el('span', { class: 'sb-on', text: `${o.n} ·` }),
    el('span', { class: 'sb-oname', text: o.name || t('sb_untitled') }),
    o.year ? el('span', { class: 'sb-oyear', text: `· ${o.year}` }) : null,
    o.url ? el('a', { class: 'sb-go', href: o.url, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer',
      title: t('sb_go'), 'aria-label': t('sb_go_n', { n: o.n }), text: '↗' }) : null);
}

// A board line, as in the SVG: on the left the large frame of the first option (Pick, otherwise the
// first in order) with the line's text over it in a serif font, and under it the other options, 4 per row;
// on the right the line caption, the part label in orange, time and kind, the line text, style, source, the
// labelled fields, a quiet "+ field name" for every empty one (the SVG leaves them out) and FOOTAGE.
function storyLine(line, items, links, part, { before, up, down }) {
  const opts = storyOptions(line, items, links);
  const frames = el('div', { class: 'sb-frames' });
  if (opts.length) {
    const [first, ...rest] = opts;
    first.tile.classList.add('sb-still-tile');
    // The title over the large frame: clicks pass through to the card (playback, buttons); it hides during playback.
    if (line.text) first.tile.querySelector('.frame').append(el('span', { class: 'sb-over', 'aria-hidden': 'true' },
      el('span', { class: 'sb-over-t', text: line.text })));
    frames.append(el('div', { class: 'sb-still' }, first.tile, storyOptCap(first)));
    if (rest.length) frames.append(el('div', { class: 'sb-opts' }, ...rest.map((o) => el('div', { class: 'sb-opt' }, o.tile, storyOptCap(o)))));
  } else {
    frames.append(el('p', { class: 'faint sb-none', text: t('story_no_options') }));
  }
  const scope = { line: line.line };
  const field = (k, cls = '') => {
    const [, label, max, multi] = STORY_FIELD[k];
    return storyField(scope, k, line[k], label, max, !!multi, cls);
  };
  const kind = el('select', { class: 'sb-kind', 'aria-label': t('sb_kind'), 'data-f': storyKey(scope, 'kind') },
    ...STORY_KINDS.map(([v, label]) => el('option', { value: v, text: t(label) })));
  kind.value = line.kind || '';
  // A refused step (another one is running, the server said no) shows the kind as it is.
  kind.addEventListener('change', async () => {
    if (!(await storySave(storyBody(scope, 'kind', kind.value), storyKey(scope, 'kind')))) kind.value = line.kind || '';
  });
  const move = (to, f) => (to ? () => storyEdit({ op: 'line_move', line: line.line, ...to }, t('story_moved'), `line:${line.line}:${f}`) : null);
  const text = el('div', { class: 'sb-text' }, storyRepeats(line) ? null : el('span', { class: 'sb-cap', text: line.line }),
    el('div', { class: 'sb-row sb-meta' }, part && part.label ? el('span', { class: 'sb-part-l', text: part.label }) : null,
      field('time', 'sb-time'), kind,
      storyButtons(`line:${line.line}`, { grip: true, up: move(up, 'up'), down: move(down, 'down'), what: t('story_delete'),
        remove: () => storyEdit({ op: 'line_delete', line: line.line }, t('story_deleted'), 'undo') })),
    field('text', 'sb-say'), line.style ? field('style', 'sb-style') : null, line.source ? field('source', 'sb-src') : null);
  for (const k of STORY_LABELED) {
    if (!line[k]) continue;
    const box = field(k);
    // The voice link opens with a separate button: a click on the text itself edits it.
    const url = k === 'voice_url' ? httpsUrl(line[k]) : null;
    if (url) box.append(el('a', { class: 'link-btn sb-open', href: url, target: '_blank', rel: 'noopener noreferrer',
      referrerpolicy: 'no-referrer', text: t('sb_open') }));
    text.append(storyLabeled(STORY_FIELD[k][1], box));
  }
  // The empty fields, all in one row.
  const empty = ['style', 'source', ...STORY_LABELED].filter((k) => !line[k]);
  if (empty.length) text.append(el('div', { class: 'sb-adds' }, ...empty.map((k) => field(k))));
  const foot = storyFootage(opts);
  if (foot) text.append(foot);
  const a = el('article', { class: 'sb-line', 'data-line': line.line }, frames, text);
  a._before = before;
  return a;
}

// The caption of a line is usually its own time and first words (the server makes it so, and Claude does). Then it isn't
// shown above the same words.
function storyRepeats(line) {
  const one = (x) => x.replace(/\s+/g, ' ').trim();
  const cap = line.line.replace(/ \(\d+\)$/, '');
  return [line.text, `${line.time} ${line.text}`].some((x) => one(x).startsWith(cap));
}

// A line's words in one row, for a list to choose from (as words_of on the server).
const storyWords = (line) => (line.text ? `${line.time} ${line.text}`.replace(/\s+/g, ' ').trim().slice(0, 120) : line.line);

// A list of script lines ([[caption, words], ...]) with "Not in a line" first.
function lineSelect(lines, now, onPick) {
  const list = el('select', { class: 'note-input sb-lines', 'aria-label': t('story_to_line') },
    ...[['', t('story_loose')], ...lines].map(([key, words]) => el('option', { value: key, text: words })));
  list.value = now;
  list.addEventListener('change', () => onPick(list.value));
  return list;
}

// On a card of the storyboard the list of lines takes the place of the caption field: the caption is what puts an item
// under a line. The same as dragging the card there.
function lineButton(tile, src, x) {
  const lines = ((S.board.story || {}).lines || []).filter((y) => y.line);
  const mine = lines.find((y) => (y.items || []).some(([kind, id]) => kind === src && id === x.id));
  const btn = iconBtn('tbtn-note', t('story_to_line'), ICON_LINES, (e) => {
    e.preventDefault(); e.stopPropagation();
    if (S.boardBusy || tile.querySelector('.sb-lines')) return;
    const list = lineSelect(lines.map((y) => [y.line, storyWords(y)]), mine ? mine.line : '', (line) => {
      storyEdit({ op: 'item', src, id: x.id, line }, t('story_item_moved'), { key: itemKey(src, x.id), cls: 'tbtn-note' });
    });
    list.addEventListener('click', (ev) => { ev.preventDefault(); ev.stopPropagation(); });
    list.addEventListener('keydown', (ev) => {
      ev.stopPropagation();
      if (ev.key === 'Escape') { ev.preventDefault(); list.remove(); btn.focus(); }
    });
    list.addEventListener('blur', () => { if (document.activeElement !== list) list.remove(); });
    tile.querySelector('.frame').after(list);
    list.focus();
    try { list.showPicker(); } catch { /* an older browser: the list opens with a click */ }
  });
  return btn;
}

// --- dragging in the storyboard: a card onto a line or onto "Not in a line", a line by its handle between the others ---

const storyDrag = { what: null };       // { src, id, from } for a card, { line, before } for a line

// What a drop here would do: the element to mark, how, and the step. null: nothing.
function storyDrop(e) {
  const w = storyDrag.what;
  let at = w && e.target instanceof Element ? e.target.closest('[data-line], [data-part], .sb-gap') : null;
  if (at && at.classList.contains('sb-gap')) at = at.previousElementSibling;      // the row under a line belongs to it
  if (!at) return null;
  const line = at.dataset.line;
  if (w.src) {
    return line == null || line === w.from ? null
      : { at, cls: 'drop-in', body: { op: 'item', src: w.src, id: w.id, line }, said: t('story_item_moved') };
  }
  const here = (to) => to.after === w.line || (to.after === w.before.after && to.part === w.before.part);     // it is there already
  const step = (to, cls) => (here(to) ? null : { at, cls, body: { op: 'line_move', line: w.line, ...to }, said: t('story_moved') });
  if (at.dataset.part) return step({ part: Number(at.dataset.part) }, 'drop-after');
  if (!line || line === w.line) return null;
  const r = at.getBoundingClientRect();
  return e.clientY < r.top + r.height / 2 ? step(at._before, 'drop-before') : step({ after: line }, 'drop-after');
}

function setupStoryDrag(root) {
  let marked = null;
  const mark = (to) => {
    if (marked && (!to || marked.at !== to.at || marked.cls !== to.cls)) marked.at.classList.remove(marked.cls);
    if (to) to.at.classList.add(to.cls);
    marked = to;
  };
  const end = () => { mark(null); storyDrag.what = null; root.classList.remove('drag-card'); };
  root.addEventListener('dragstart', (e) => {
    const from = e.target instanceof Element ? e.target : null;
    const line = from && from.closest('[data-line]');
    const tile = from && from.closest('.tile[data-key]');
    const grip = from && from.closest('.sb-grip');
    if (S.boardBusy || !line || !(tile || grip)) return;
    stopHover();
    if (grip) {
      storyDrag.what = { line: line.dataset.line, before: line._before };
      e.dataTransfer.setDragImage(line.querySelector('.sb-text'), 0, 0);
    } else {
      const [src, id] = tile.dataset.key.split(':');
      storyDrag.what = { src, id: Number(id), from: line.dataset.line };
    }
    // Not the address of the card: dropped elsewhere, it would open a page there.
    e.dataTransfer.clearData();
    e.dataTransfer.setData('text/plain', '');
    e.dataTransfer.effectAllowed = 'move';
    // After the browser has taken the picture of the card: the place that opens now would move it.
    if (!grip) setTimeout(() => { if (storyDrag.what) root.classList.add('drag-card'); });
  });
  root.addEventListener('dragover', (e) => {
    const to = storyDrop(e);
    mark(to);
    if (to) { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; }
  });
  root.addEventListener('dragleave', (e) => { if (!root.contains(e.relatedTarget)) mark(null); });
  root.addEventListener('drop', (e) => {
    const to = storyDrop(e);
    if (!storyDrag.what) return;
    e.preventDefault();
    end();
    if (to) storyEdit(to.body, to.said, null);
  });
  root.addEventListener('dragend', end);
}

// FOOTAGE: all options of the line by number: caption, year, source and address (opens in a new tab).
function storyFootage(opts) {
  if (!opts.length) return null;
  return el('div', { class: 'sb-footage' }, el('span', { class: 'label', text: t('sb_footage') }),
    el('ol', {}, ...opts.map((o) => el('li', {}, el('span', { class: 'sb-fn', text: String(o.n) }),
      el('span', { class: 'sb-ft', text: [o.name || t('sb_untitled'), o.year, o.source].filter(Boolean).join(' · ') }),
      o.url ? el('a', { class: 'sb-fu', href: o.url, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer',
        text: o.url }) : null))));
}

// Focus after a tile edit in the storyboard (pick, caption): the same button of the same tile.
function storyFocusTile(root, f) {
  const at = root.querySelector(`[data-key="${CSS.escape(f.key)}"]`);
  const btn = at && (at.querySelector(`.${f.cls}`) || at.querySelector('.tbtn-pick'));
  if (btn) btn.focus();
}

// --- external collection items: a Moving Image Archive clip, an Internet Archive film, a video, a photo link ---
// They sit in a collection next to the shots (the collection answer, the links list). ytTile draws the card
// (youtube.js): the title and source under the frame. A click plays the item in the card if it can play here
// (below), otherwise it opens the other site in a new tab. A kind mark in the corner, Remove at the top right,
// Download and the other buttons at the bottom right (linkDlButton). Nothing plays on hover.
// Title, channel, host and caption are third-party text: textContent only. The browser takes the picture itself
// from the other site's storage, lazily and without Referer; a photo has no such picture at all. The server has
// already checked the link and the picture address; they are checked again before going into the markup
// (httpsUrl, linkThumb). An Internet Archive film (ia) or a NASA video (nasa): a click opens its page on archive.org or
// images.nasa.gov. This page itself doesn't go there: the server fetches the picture and serves it from its own
// address (frame); until it has it, the card is text only.
const LINK_KINDS = { archive: 'link_archive', ia: 'link_ia', nasa: 'link_nasa', youtube: 'link_youtube', vimeo: 'link_vimeo', photo: 'link_photo' };
// The card's tooltip: where a click leads. A photo has none: the host already shows under the frame.
const LINK_OPEN = { archive: 'mia_open', ia: 'ia_open', nasa: 'nasa_open', youtube: 'yt_open', vimeo: 'vimeo_open' };
// What a film's card without a time stands for.
const LINK_WHOLE = { ia: 'link_ia_whole', nasa: 'link_nasa_whole' };

// A link goes into href only if it is https: anything else (http, javascript:, data:, an address without a
// scheme) gives a card that goes nowhere.
function httpsUrl(x) {
  if (typeof x !== 'string' || !/^https:\/\/[a-z0-9]/i.test(x)) return null;
  try { return new URL(x).protocol === 'https:' ? x : null; } catch { return null; }
}

// A picture address is used only if it starts with the storage the server named for this kind and allowed in the
// page's Content Security Policy: an archive thumbnail must start with media from GET /api/archive/info, a video
// cover with covers from GET /api/youtube/info. With the Archives tab or YouTube covers turned off, the card has
// no picture. A Vimeo cover only from the start of the vimeo_covers address in the collection answer: exactly
// "https, host, /video/", as in the page policy. The page code itself holds no third-party addresses.
// A video with a time gets a still frame at that moment instead of the cover (server/frames.py) once the server has
// fetched it: the picture comes from the service itself, and only an address of the service's own form passes
// (frameUrl), in the same name forms as frames.NAME_RE. A photo gets its picture the same way (server/photos.py),
// an Internet Archive film its cover, or for a moment the picture nearest to it, a NASA video its preview or the
// frame at the moment; until then the card is text only.
const FRAME_URL = /^\/media\/frames\/[a-z2-9]{8}\/(?:(youtube|vimeo)-[A-Za-z0-9_-]{1,12}-[0-9]{1,8}|photo-[0-9a-f]{40}|(?:ia|nasa)-[0-9a-f]{40}(?:-[0-9]{1,8})?)\.jpg$/;
const frameUrl = (x) => (typeof x === 'string' && FRAME_URL.test(x) ? x : null);
const FRAME_KINDS = ['youtube', 'vimeo', 'photo', 'ia', 'nasa'];

// An address from one of the allowed storages (the media field in /api/archive/info, covers in /api/youtube/info).
// A storage is exactly "https", a host and a slash; the address starts with it.
const STORE = /^https:\/\/[a-z0-9.-]+\/$/;
const fromStore = (url, stores) => typeof url === 'string'
  && (stores || []).some((p) => typeof p === 'string' && STORE.test(p) && url.startsWith(p));

// vimeoCovers: the Vimeo cover prefix from the collection answer (or from the collection list).
function linkThumb(link, vimeoCovers = S.board && S.board.vimeo_covers) {
  if (FRAME_KINDS.includes(link.kind) && frameUrl(link.frame)) return link.frame;
  if (link.kind === 'vimeo') {
    const p = vimeoCovers;
    const ok = typeof p === 'string' && /^https:\/\/[a-z0-9.-]+\/video\/$/.test(p);
    return ok && typeof link.thumb === 'string' && link.thumb.startsWith(p) ? link.thumb : null;
  }
  const from = link.kind === 'archive' ? (MIA.info && MIA.info.enabled && MIA.info.media) || []
    : link.kind === 'youtube' ? [YT.info && YT.info.covers] : [];
  return fromStore(link.thumb, from) ? link.thumb : null;
}

// The second line under the frame: the film year and the archive for a clip, the year and the time (or "whole
// film") for an Internet Archive film, the time (or "whole video") for a NASA video, time and channel (author on Vimeo) for a video, the host for a photo.
// Year and time come first: it is one line, truncated on a narrow card, and they are needed in full.
// Time: a range when an end is set ("0:00–0:30", the start may be zero), otherwise "at 0:42"
// for a video or film that doesn't start at the beginning. Seconds round down, as in the link (&t=12s and
// ?start=12 at 12.7 s are 0:12).
function linkSource(link) {
  if (link.kind === 'photo') return link.host || '';
  if (link.kind === 'archive') return [link.year, link.source].filter(Boolean).join(' · ');
  const clock = (sec) => hms(Math.floor(Number(sec) || 0));
  const at = link.end ? `${clock(link.start)}–${clock(link.end)}` : link.start >= 1 ? t('link_at', { t: clock(link.start) }) : '';
  if (LINK_WHOLE[link.kind]) return [link.year, at || t(LINK_WHOLE[link.kind])].filter(Boolean).join(' · ');
  return [at, link.source].filter(Boolean).join(' · ');
}

// The site of a card's link: the host field from the server, otherwise from the link; none for a link the server
// didn't let through (its caption says so).
function linkHost(link, url) {
  if (!url) return '';
  if (typeof link.host === 'string' && link.host) return link.host;
  try { return new URL(url).host; } catch { return ''; }
}

function linkTile(link, can = null) {
  const url = httpsUrl(link.url);
  const kind = t(LINK_KINDS[link.kind]);
  // The server didn't let the link through on reading (empty url): the card goes nowhere and can only be removed.
  const a = ytTile({ title: link.title || '', channel: url ? linkSource(link) : t('link_blocked'), url, thumb: linkThumb(link) });
  a.classList.add('link-tile');
  a.dataset.link = String(link.id);
  const playable = url && canPlay(link);
  if (url && LINK_OPEN[link.kind]) a.title = t(playable ? 'play_here' : LINK_OPEN[link.kind]);
  a.setAttribute('aria-label', `${kind}: ${a.getAttribute('aria-label')}`);
  const frame = a.querySelector('.frame');
  frame.append(el('span', { class: 'flag', text: kind }));
  // A Vimeo video with no details from Vimeo: embedding is not allowed for it, so it won't play on the page.
  if (url && vimeoClosed(link)) frame.append(el('span', { class: 'frame-note', text: t('vimeo_no_play') }));
  // Under the picture, the title and the host: they show when there is none (a page that names none, a site that
  // refuses, a picture still on its way, one that failed to load) instead of an empty box. The picture comes later
  // in the frame and covers them. Third-party text: textContent only.
  else {
    frame.prepend(el('span', { class: 'frame-text' }, el('span', { class: 'frame-title', text: link.title || '' }),
      el('span', { class: 'frame-host', text: linkHost(link, url) })));
  }
  // A photo's full size on its site, when the server learned it while taking the picture (server/photos.py).
  const size = link.kind === 'photo' && Array.isArray(link.size) ? pixels(link.size[0], link.size[1]) : '';
  if (size) frame.append(el('span', { class: 'res', text: size }));
  removeButton(a, `/api/boards/${encodeURIComponent(S.board.id)}/links/${encodeURIComponent(link.id)}`);
  editControls(a, 'link', link, can);
  if (url && linkHasFile(link)) {
    const board = encodeURIComponent(S.board.id);
    tileBtns(frame, linkDlButton(a, link), ...hostButtons((h) => `/api/hosts/${h}/boards/${board}/links/${link.id}`,
      'board-alert'));
    if (cardDl.has(a._dlKey)) requestAnimationFrame(() => paintCardDl(a._dlKey));
  }
  if (playable) {
    // A click on the card plays the video right here; the "Open on …" button leads to the other site, and Cmd-click
    // or the middle button opens it in a new tab.
    frame.append(el('span', { class: 'play-mark', 'aria-hidden': 'true' }));
    tileBtns(frame, iconBtn('tbtn-open', t(LINK_OPEN[link.kind]), ICON_OPEN, (e) => {
      e.preventDefault(); e.stopPropagation();
      window.open(url, '_blank', 'noopener,noreferrer');
    }));
    a.addEventListener('click', (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      if (play.tile === a) stopPlay(true); else startPlay(a, link);
    });
  }
  return a;
}

// Download on an external card: an archive clip comes to the browser as on the Archives tab; a YouTube or Vimeo
// video, an Internet Archive film or a NASA video downloads the card's moment into the Download tab's folder (preset Edit),
// and the line under the collection title names the file when it is there. A photo: the server fetches its
// full-size version from its site on this press and saves it in the same folder; the line names its size and type.
// Needs the archive or the Download tab.
function linkHasFile(link) {
  if (link.kind === 'photo') return !!DL.on;
  if (!link.ref) return false;
  if (link.kind === 'archive') return !!(MIA.info && MIA.info.enabled);
  return ['youtube', 'vimeo', 'ia', 'nasa'].includes(link.kind) && !!DL.on;
}

function linkDlButton(tileEl, link) {
  const photo = link.kind === 'photo';
  const url = `/api/boards/${encodeURIComponent(S.board.id)}/links/${link.id}/${photo ? 'photo-file' : 'download'}`;
  tileEl._dlKey = url;
  return iconBtn('tbtn-dl', t(link.kind === 'archive' ? 'dl_clip' : photo ? 'dl_photo' : 'dl_part'), ICON_DL, (e) => {
    e.preventDefault(); e.stopPropagation();
    linkDownload(url);
  });
}

// Whether the collection with this id is on screen: a late answer speaks only there.
const onBoard = (board) => S.view === 'board' && !!S.board && S.board.id === board;

function boardSays(text, board) {
  if (onBoard(board)) flashBoard(text);
}

async function linkDownload(url) {
  const key = url;
  if (cardDl.has(key) && !cardDl.get(key).done) return;
  const st = { started: Date.now(), done: false, timer: setInterval(() => paintCardDl(key), 1000) };
  cardDl.set(key, st);
  paintCardDl(key);
  const board = S.board && S.board.id;
  let ok = false;
  try {
    const res = await api(url, { method: 'POST' });
    if (res.kind === 'photo') {
      boardSays(t('photo_saved', { name: res.file, folder: res.folder, size: pixels(res.width, res.height),
        type: res.format, mb: mb(res.bytes) }), board);
      ok = true;
    } else if (res.kind === 'archive') {
      ok = saveFile(res.url, res.filename);
    } else if (res.done) {
      boardSays(t('dl_saved', { name: res.file, folder: res.folder }), board);
      ok = true;
    } else ok = await followJob(res.job, board);
  } catch (err) { if (onBoard(board)) showAlert(err.message, 'board-alert'); }
  clearInterval(st.timer);
  if (!ok) { cardDl.delete(key); paintCardDl(key); return; }
  st.done = true;
  paintCardDl(key);
  setTimeout(() => { if (cardDl.get(key) === st) { cardDl.delete(key); paintCardDl(key); } }, 2500);
}

// Follows a download of the Download tab until it ends; true when the file is there. A download canceled in
// the tab leaves no history entry. board: the collection it was started from, where its end is said.
async function followJob(job, board) {
  for (;;) {
    await sleep(1500);
    const list = await api('/api/download/jobs');
    if ((list.active || []).some((x) => x.id === job)) continue;
    const h = (list.history || []).find((x) => x.job === job);
    if (h && h.state === 'done') {
      boardSays(t('dl_saved', { name: h.file, folder: h.folder }), board);
      return true;
    }
    if (onBoard(board)) showAlert((h && h.message) || t('dl_link_stopped'), 'board-alert');
    return false;
  }
}

// --- play on click on the collection page ---------------------------------------------------------
// An archive clip, a YouTube or a Vimeo video plays right in its card. Before a click the page has no
// player, no video and none of their scripts: the player frame or <video> appears only on a click. One card
// plays at a time: a click on another removes the previous player; Escape or another click on the card closes it.
// The player address is built from the start the server named (players in the collection answer: the same list as
// in the page policy's frame-src) and the video id from the database, checked here once more. The page asks the
// server for an archive clip's file (…/links/{id}/video); it must lie in the archive storage
// the server named (media from /api/archive/info, the policy's media-src). A photo doesn't play.
const play = { tile: null, box: null, media: null, href: null, video: false, seq: 0, off: null };
const YT_ID = /^[A-Za-z0-9_-]{11}$/;
const VIMEO_ID = /^[1-9][0-9]{0,11}$/;
// The player frame. Referer: Vimeo plays without it; the YouTube player doesn't play without it ("Error 153"),
// so it gets only the site address without a path (strict-origin: http://127.0.0.1:8700/). sandbox keeps the
// player from navigating this page away and from opening forms on it; allow-same-origin leaves the player its
// own site and gives it no access to our page (the site is different).
const FRAME_SANDBOX = 'allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox';
const FRAME_REFERRER = { youtube: 'strict-origin', vimeo: 'no-referrer' };

// The start of a player address from the collection answer: exactly "https", a host and /embed/ (YouTube)
// or /video/ (Vimeo).
const PLAYER_START = { youtube: /^https:\/\/[a-z0-9.-]+\/embed\/$/, vimeo: /^https:\/\/[a-z0-9.-]+\/video\/$/ };

function playerStart(kind) {
  const p = S.board && S.board.players && S.board.players[kind];
  return typeof p === 'string' && PLAYER_START[kind].test(p) ? p : null;
}

// Vimeo didn't share the video's details (a "Vimeo <id>" card without cover and author): that is how it
// answers when embedding is not allowed, and the player won't show such a video.
function vimeoClosed(link) {
  return link.kind === 'vimeo' && !link.thumb && !link.source && link.title === `Vimeo ${link.ref}`;
}

function canPlay(link) {
  if (link.kind === 'archive') return !!(link.ref && MIA.info && MIA.info.enabled && (MIA.info.media || []).length);
  if (link.kind === 'youtube') return !!playerStart('youtube') && YT_ID.test(link.ref || '');
  if (link.kind === 'vimeo') return !!playerStart('vimeo') && VIMEO_ID.test(link.ref || '') && !vimeoClosed(link);
  return false;
}

// The player address: only a checked video id, and the start and end seconds as whole numbers from the collection
// answer. Exactly the excerpt plays: YouTube stops at end by itself, and the page stops Vimeo
// with a message to the player (vimeoStopAt). The start rounds down to a second, the end up: the whole excerpt plays.
function playerSpan(link) {
  const t0 = Math.floor(Number(link.start) || 0);
  const t1 = Math.ceil(Number(link.end) || 0);
  return { t0, t1: t1 > t0 ? t1 : 0 };
}

function playerUrl(link) {
  const { t0, t1 } = playerSpan(link);
  if (link.kind === 'youtube') {
    return `${playerStart('youtube')}${link.ref}?${t0 >= 1 ? `start=${t0}&` : ''}${t1 ? `end=${t1}&` : ''}autoplay=1&rel=0`;
  }
  return `${playerStart('vimeo')}${link.ref}?dnt=1&autoplay=1${t0 >= 1 ? `#t=${t0}s` : ''}`;
}

// Stopping the Vimeo player at the end of the excerpt: the page talks to the player with messages (postMessage), as
// its own library does, but without that script on our page. The player reports "ready" and the time
// (timeupdate); when the time crosses the end, the page asks for a pause. Messages are taken only from this
// frame and from the player address the server named; ours go only there too. Watching again from the start
// stops again, and playing on after the pause works: the pause is set only on the crossing.
function vimeoStopAt(frame, end) {
  let origin;
  try { origin = new URL(frame.getAttribute('src')).origin; } catch { return () => {}; }
  let before = -1;
  const send = (method, value) => {
    const w = frame.contentWindow;
    if (w) w.postMessage(value === undefined ? { method } : { method, value }, origin);
  };
  const listen = () => send('addEventListener', 'timeupdate');
  const on = (e) => {
    if (e.origin !== origin || e.source !== frame.contentWindow) return;
    let d = e.data;
    if (typeof d === 'string') { try { d = JSON.parse(d); } catch { return; } }
    if (!d || typeof d !== 'object') return;
    if (d.event === 'ready') listen();
    else if (d.event === 'timeupdate' && d.data && Number.isFinite(d.data.seconds)) {
      const sec = d.data.seconds;
      if (before < end && sec >= end) send('pause');
      before = sec;
    }
  };
  window.addEventListener('message', on);
  frame.addEventListener('load', listen);
  return () => window.removeEventListener('message', on);
}

function stopPlay(refocus = false) {
  const { tile, box, media, href, video, off } = play;
  play.seq++;
  Object.assign(play, { tile: null, box: null, media: null, href: null, video: false, off: null });
  if (off) off();
  if (!tile) return;
  tile.classList.remove('playing', 'loading');
  if (href) tile.setAttribute('href', href);
  if (media && video) { media.pause(); media.removeAttribute('src'); media.load(); }   // release the file
  if (box) box.remove();
  if (refocus && tile.isConnected) tile.focus();
}

async function startPlay(tile, link) {
  stopPlay();
  stopHover();
  const seq = play.seq;
  // While the card plays it has no address: a click on the player's buttons doesn't lead to the other site.
  Object.assign(play, { tile, href: tile.getAttribute('href') });
  tile.removeAttribute('href');
  tile.classList.add('playing');
  const box = el('span', { class: 'play-box' });
  box.addEventListener('click', (e) => e.stopPropagation());   // a click on the player doesn't close it
  play.box = box;
  let media;
  if (link.kind === 'archive') {
    tile.classList.add('loading');
    let url = null;
    try {
      url = (await api(`/api/boards/${encodeURIComponent(S.board.id)}/links/${encodeURIComponent(link.id)}/video`)).video;
    } catch (err) {
      if (seq === play.seq) { stopPlay(); showAlert(err.message, 'board-alert'); }
      return;
    }
    if (seq !== play.seq) return;            // while waiting for the address, another card was clicked or it closed
    if (!fromStore(url, MIA.info && MIA.info.media)) { stopPlay(); showAlert(t('play_failed'), 'board-alert'); return; }
    tile.classList.remove('loading');
    media = el('video', { class: 'play-v', controls: true, autoplay: true, playsinline: true, src: url });
  } else {
    media = el('iframe', { class: 'play-v', src: playerUrl(link), title: link.title || t(LINK_KINDS[link.kind]),
      allow: 'autoplay; fullscreen; picture-in-picture', allowfullscreen: true, referrerpolicy: FRAME_REFERRER[link.kind],
      sandbox: FRAME_SANDBOX });
  }
  Object.assign(play, { media, video: link.kind === 'archive' });
  if (link.kind === 'vimeo' && playerSpan(link).t1) play.off = vimeoStopAt(media, Number(link.end));
  box.append(media);
  tile.querySelector('.frame').append(box);
  if (play.video) media.play().catch(() => { /* the browser blocked autoplay: the player buttons stay */ });
}

// The board for Figma as one SVG. The server sends the file in one answer with a summary in X-Shots-* headers;
// a line under the button says what to do with the file. The line stays until the collection changes or
// another file starts.
const boardFile = { board: null, busy: false, text: '', error: false };

function boardFileText(name, size, n) {
  const plates = n('Plates');
  return t('svg_ready', { file: name, n: nOf('options_count', n('Tiles')), size: mb(size) }) + (plates ? ` ${t('svg_plates', { n: plates })}` : '');
}

async function saveBoardFile() {
  const b = S.board;
  if (!b || boardFile.busy) return;
  Object.assign(boardFile, { board: b.id, busy: true, text: '', error: false });
  if (arch.last && arch.last.board === b.id) arch.last = null;
  clearTimeout(boardFlash.timer); boardFlash.text = '';
  renderBoardNote();
  try {
    let r;
    try {
      // The board is always whole: it has all options, picked ones first.
      r = await fetch(`/api/boards/${encodeURIComponent(b.id)}/storyboard.svg`, { headers: PAGE_MARK, credentials: 'same-origin' });
    } catch { throw new UiError(t('net_error')); }
    if (!r.ok) {
      let data = null;
      try { data = await r.json(); } catch { /* not JSON: the general message */ }
      throw new UiError((data && data.message) || t('net_error'));
    }
    const blob = await r.blob();
    const name = (/filename="([^"]+)"/.exec(r.headers.get('Content-Disposition') || '') || [])[1] || 'storyboard.svg';
    const url = URL.createObjectURL(blob);
    const a = el('a', { href: url, download: name, hidden: true });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    boardFile.text = boardFileText(name, blob.size, (k) => Number(r.headers.get(`X-Shots-${k}`)) || 0);
  } catch (err) { boardFile.text = err.message; boardFile.error = true; }
  boardFile.busy = false;
  if (S.board && S.view === 'board') renderBoardNote();
}

async function downloadBoard() {
  const b = S.board;
  if (!b || arch.board) return;
  arch.board = b.id; arch.job = null; arch.started = Date.now(); arch.last = null;
  if (boardFile.board === b.id && !boardFile.busy) boardFile.text = '';
  clearTimeout(boardFlash.timer); boardFlash.text = '';
  renderBoardNote();
  const ticker = setInterval(() => { if (S.board && S.board.id === arch.board) renderBoardNote(); }, 1000);
  let res = null;
  let error = null;
  try {
    res = await api(`/api/boards/${encodeURIComponent(b.id)}/archive${S.boardPicked ? '?picked=1' : ''}`, { method: 'POST' });
    while (res.state === 'running') {
      arch.job = res;
      if (S.board && S.board.id === b.id) renderBoardNote();
      await sleep(800);
      res = await api(`/api/archives/${encodeURIComponent(res.job)}`);
    }
    if (res.state !== 'ready') error = res.message || t('net_error');
  } catch (err) { error = err.message; }
  clearInterval(ticker);
  if (!error && res) saveFile(res.url, res.filename);
  arch.last = { board: b.id, error, res: error ? null : res };
  arch.board = null; arch.job = null;
  if (S.board && S.view === 'board') renderBoardNote();
}

// Picked -> AE / PR: every picked shot, video and photo of the collection, in its order, one after another from the
// playhead (server/placing.py). The server cuts the shots, fetches the photos and waits for video downloads, so this
// can take minutes: every second the page asks how it goes, the line under the title counts the cards ("8 of 14
// ready for After Effects · 2 downloading · 1 failed") and each card says its own state (paintHostStates). A card
// that can't be prepared says why on itself and in the alert. The states stay until the next press.
const hostRun = { board: null, host: null, started: 0, view: null, viewBoard: null, asking: false };
const CARD_STATES = { waiting: 'host_card_waiting', preparing: 'host_card_preparing',
  downloading: 'host_card_downloading', ready: 'host_card_ready', placed: 'host_card_placed',
  skipped: 'host_card_skipped', failed: 'host_card_failed' };

// The line while Picked runs, from the server's view of the cards (run_view); s: seconds since the press.
function hostRunNote(v, app, s) {
  const cards = (v && v.cards) || [];
  const count = (st) => cards.filter((c) => c.state === st).length;
  if (v && v.phase === 'place') return t('host_picked_placing', { n: nOf('clips_count', count('ready')), app, s });
  if (!cards.length) return t('host_busy_note', { app, s });
  const parts = [t('host_picked_ready', { ready: num(count('ready'), 0), n: num(cards.length, 0), app })];
  if (count('downloading')) parts.push(t('host_picked_downloading', { n: num(count('downloading'), 0) }));
  if (count('failed')) parts.push(t('host_picked_failed', { n: num(count('failed'), 0) }));
  return `${parts.join(' · ')} · ${t('seconds', { s })}`;
}

// Each card's state on the card itself: a label over the frame, and for a failed one its reason under it.
function paintHostStates() {
  const g = $('b-grid');
  const v = S.board && hostRun.viewBoard === S.board.id ? hostRun.view : null;
  const byKey = new Map(((v && v.cards) || []).map((c) => [itemKey(c.src, c.id), c]));
  const button = (hostRun.host || 'ae').toUpperCase();
  for (const tile of g.children) {
    if (!tile.dataset || !tile.dataset.key) continue;
    const c = byKey.get(tile.dataset.key);
    const old = tile.querySelector('.host-state');
    if (old) old.remove();
    const why = tile.querySelector('.host-why');
    if (why) why.remove();
    tile.classList.toggle('host-on', !!c);
    if (!c || !CARD_STATES[c.state]) continue;
    const frame = tile.querySelector('.frame');
    if (!frame) continue;
    frame.append(el('span', { class: `host-state ${c.state}`,
      text: t(CARD_STATES[c.state], { p: c.percent || 0, button }) }));
    if (c.state === 'failed' && c.message) frame.after(el('p', { class: 'host-why', text: c.message }));
  }
}

async function askHostRun(host, id) {
  if (hostRun.asking) return;
  hostRun.asking = true;
  try {
    const v = await api(`/api/hosts/${host}/boards/${encodeURIComponent(id)}/picked`);
    if (hostRun.board === id) {
      Object.assign(hostRun, { view: v, viewBoard: id });
      if (S.view === 'board' && S.board && S.board.id === id) { paintHostStates(); renderBoardNote(); }
    }
  } catch (err) { /* the line goes on counting seconds */ }
  hostRun.asking = false;
}

async function placePicked(host) {
  const b = S.board;
  if (!b || hostRun.board) return;
  Object.assign(hostRun, { board: b.id, host, started: Date.now(), view: null, viewBoard: b.id });
  clearTimeout(boardFlash.timer); boardFlash.text = '';
  showAlert('', 'board-alert');
  paintHostStates();
  renderBoardNote();
  const ticker = setInterval(() => {
    askHostRun(host, b.id);
    if (S.board && S.board.id === hostRun.board) renderBoardNote();
  }, 1000);
  let res = null;
  try {
    res = await api(`/api/hosts/${host}/boards/${encodeURIComponent(b.id)}/picked`, { method: 'POST' });
  } catch (err) { setHostLine(S.view === 'board' ? 'board-alert' : VIEW_ALERT[S.view] || 'alert', err.message); }
  clearInterval(ticker);
  hostRun.board = null;
  // The cards' last states: from the answer, or after an error from the server's view of the press.
  if (res && res.cards) Object.assign(hostRun, { view: { running: false, phase: null, cards: res.cards }, viewBoard: b.id });
  else if (!res) {
    try {
      Object.assign(hostRun, { view: await api(`/api/hosts/${host}/boards/${encodeURIComponent(b.id)}/picked`),
        viewBoard: b.id });
    } catch (err) { hostRun.view = null; }
  }
  const here = S.view === 'board' && S.board && S.board.id === b.id;
  if (here) paintHostStates();
  if (res && here) {
    const left = hostSummary(res);
    if (left) setHostLine('board-alert', left);
    flashBoard(t('host_picked_done', { n: nOf('clips_count', res.placed), app: res.app, target: res.target || '',
      folder: res.folder }));
  } else if (S.view === 'board' && S.board) renderBoardNote();
}

async function copyBoardLink() {
  const b = S.board;
  if (!b) return;
  // In the Picked or Storyboard view the link leads to that view.
  const url = `${location.origin}${boardUrl(b.id, S.boardPicked, S.boardStory)}`;
  try {
    await navigator.clipboard.writeText(url);
    flashBoard(t('link_copied', { url }));
    return;
  } catch { /* clipboard unavailable (no permission or the page is not focused): the execCommand fallback below */ }
  const box = el('textarea', { readonly: true, 'aria-hidden': 'true', class: 'copy-box' });
  box.value = url;
  document.body.append(box);
  box.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  box.remove();
  $('b-copy').focus();
  flashBoard(t(ok ? 'link_copied' : 'link_manual', { url }));
}

function openRename() {
  const b = S.board;
  if (!b) return;
  closeConfirm();
  $('b-name').hidden = true;
  $('b-rename').hidden = false;
  $('b-actions').hidden = true;
  $('b-name-input').value = b.name;
  $('b-name-input').focus();
  $('b-name-input').select();
}

// back: Cancel or Escape, the focus goes back to the button that opened it.
function closeRename(back = false) {
  $('b-name').hidden = false;
  $('b-rename').hidden = true;
  $('b-actions').hidden = false;
  if (back) $('b-rename-btn').focus();
}

async function saveRename(e) {
  e.preventDefault();
  const b = S.board;
  const name = $('b-name-input').value.trim();
  if (!b) return;
  if (!name || name === b.name) { closeRename(); return; }
  showAlert('', 'board-alert');
  try {
    const r = await api(`/api/boards/${encodeURIComponent(b.id)}`, { method: 'PATCH', body: JSON.stringify({ name }), headers: { 'Content-Type': 'application/json' } });
    b.name = r.name;
    S.boards = null;
    if ((lastBoard.get() || {}).id === b.id) lastBoard.set(b);
    closeRename();
    await refreshBoard();
  } catch (err) { showAlert(err.message, 'board-alert'); }   // in red above the grid, like other server refusals
}

function openConfirm() {
  const b = S.board;
  if (!b) return;
  $('b-actions').hidden = true;
  $('b-confirm').hidden = false;
  $('b-confirm-text').textContent = t('delete_confirm', { name: b.name });
  $('b-delete-no').focus();
}

function closeConfirm(back = false) {
  $('b-confirm').hidden = true;
  if ($('b-rename').hidden) $('b-actions').hidden = false;
  if (back) $('b-delete').focus();
}

async function deleteBoard() {
  const b = S.board;
  if (!b) return;
  showAlert('', 'board-alert');
  try {
    await api(`/api/boards/${encodeURIComponent(b.id)}`, { method: 'DELETE' });
    S.board = null; S.boards = null;
    if ((lastBoard.get() || {}).id === b.id) lastBoard.set(null);
    closeConfirm();
    go('/?view=collections', null, { replace: true });
  } catch (err) { closeConfirm(); showAlert(err.message, 'board-alert'); }
}

function setupBoards() {
  $('s-board').addEventListener('click', boardMenuFromShot);
  $('bm-form').addEventListener('submit', createInMenu);
  $('nb-form').addEventListener('submit', createBoard);
  $('b-dl').addEventListener('click', downloadBoard);
  $('b-svg').addEventListener('click', () => saveBoardFile());
  setupStoryDrag($('b-story'));
  $('b-mode').addEventListener('click', (e) => {
    const btn = e.target instanceof Element ? e.target.closest('button[data-m]') : null;
    if (btn) setBoardMode(btn.dataset.m === 'storyboard');
  });
  $('b-copy').addEventListener('click', copyBoardLink);
  $('b-rename-btn').addEventListener('click', openRename);
  $('b-rename').addEventListener('submit', saveRename);
  $('b-rename-cancel').addEventListener('click', () => closeRename(true));
  $('b-delete').addEventListener('click', openConfirm);
  $('b-delete-no').addEventListener('click', () => closeConfirm(true));
  $('b-delete-yes').addEventListener('click', deleteBoard);
  $('b-view').addEventListener('click', (e) => {
    const btn = e.target instanceof Element ? e.target.closest('button[data-v]') : null;
    if (btn) setBoardView(btn.dataset.v === 'picked');
  });
  $('b-all').addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault(); go('/?view=collections');
  });
  document.addEventListener('click', (e) => {
    if (!bm.open) return;
    const target = e.target instanceof Element ? e.target : null;
    if (target && (target.closest('#bmenu') || (bm.anchor && bm.anchor.contains(target)))) return;
    closeBoardMenu();
  });
  window.addEventListener('scroll', placeMenu, { passive: true });
  window.addEventListener('resize', placeMenu);
  // The window changed width: the search box with an open panel takes the new width and holds it again.
  window.addEventListener('resize', () => {
    for (const [form, panels] of [['search-form', ['filters', 'themes', 'hidden-panel']], ['m-form', ['m-filters']]]) {
      if (!$(form) || !panels.some((id) => $(id) && !$(id).hidden)) continue;
      holdWidth($(form), false);
      holdWidth($(form), true);
    }
  });
  $('strip').addEventListener('scroll', closeBoardMenu, { passive: true });
}

// --- keyboard -------------------------------------------------------------------------------------

function gridColumns() {
  const tiles = $('grid').querySelectorAll('[data-i]');
  if (!tiles.length) return 1;
  const top = tiles[0].offsetTop;
  let n = 0;
  for (const tl of tiles) { if (tl.offsetTop !== top) break; n++; }
  return n || 1;
}

function onKey(e) {
  const target = e.target instanceof Element ? e.target : document.body;
  const inField = target.matches('input, textarea, select');
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === 'Escape' && bm.open) {
    e.preventDefault();
    const back = bm.anchor;
    closeBoardMenu();
    if (back && back.isConnected) back.focus();
    return;
  }
  if (S.view === 'board') {
    if (e.key === 'Escape' && play.tile && !inField) { e.preventDefault(); stopPlay(true); }
    else if (e.key === 'Escape' && !$('b-rename').hidden) { e.preventDefault(); closeRename(true); }
    else if (e.key === 'Escape' && !$('b-confirm').hidden) { e.preventDefault(); closeConfirm(true); }
    return;
  }
  if (S.view === 'shot') {
    if (inField) return;
    // Arrows go where the ‹ › buttons go: through the results or the collection the shot was opened from. Without
    // them (the shot was opened from Films or a link), along the film strip. Otherwise an arrow would lead onto the
    // strip, and "Back to results" with its counter would disappear.
    const ctx = ctxBoard() >= 0 || ctxIndex() >= 0;
    if (e.key === 'ArrowRight') { e.preventDefault(); if (ctx) stepResult(1); else stepFilm(1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); if (ctx) stepResult(-1); else stepFilm(-1); }
    else if (e.key === ' ' && !target.matches('button, a')) { e.preventDefault(); togglePlay(); }
    else if (playerKey(e) === 'i') { e.preventDefault(); markEdge('start'); }
    else if (playerKey(e) === 'o') { e.preventDefault(); markEdge('end'); }
    else if (playerKey(e) === ',') { e.preventDefault(); stepFrame(-1); }
    else if (playerKey(e) === '.') { e.preventDefault(); stepFrame(1); }
    // "/" leads to the search box here too: to the last results, like "01 Search", with the cursor in the box.
    else if (e.key === '/') { e.preventDefault(); S.toQuery = true; S.listY = 0; navSearch(); }
    else if (e.key === 'Escape' && history.state && (history.state.fromList || history.state.fromBoard || history.state.fromHidden)) { e.preventDefault(); history.back(); }
    return;
  }
  if (S.view === 'archive') {
    if (e.key === 'Escape' && !$('m-filters').hidden) { miaToggleFilters(false); $('m-filter-btn').focus(); }
    return;
  }
  if (S.view === 'settings') {
    if (e.key === 'Escape' && !$('set-off-ask').hidden) { e.preventDefault(); setOffClose(true); }
    return;
  }
  if (S.view !== 'search') return;
  if (e.key === 'Escape') {
    if (hiddenOpen()) { closeHidden(true); $('hidden-btn').focus(); }
    else if (!$('filters').hidden) { toggleFilters(false); $('filter-btn').focus(); }
    else if (!$('themes').hidden) { toggleThemes(false); $('themes-btn').focus(); }
    else if (inField) target.blur();
    return;
  }
  if (e.key === '/' && !inField) { e.preventDefault(); $('q').focus(); $('q').select(); return; }
  if (!e.key.startsWith('Arrow')) return;      // the grid's columns are read only for an arrow, not for every key typed
  const tile = target.closest('#grid .tile');   // arrows move through the library results, not the archive block
  if (tile || (target === $('q') && e.key === 'ArrowDown')) {
    const cols = { ArrowRight: 1, ArrowLeft: -1 }[e.key] ?? (e.key === 'ArrowDown' ? gridColumns() : -gridColumns());
    e.preventDefault();
    const i = tile ? +tile.dataset.i + cols : 0;
    const next = $('grid').querySelector(`.tile[data-i="${Math.max(0, Math.min(i, S.items.length - 1))}"]`);
    if (next) next.focus();
    if (tile && i >= S.items.length && S.hasMore) loadMore();
  }
}

function toggleFilters(open) {
  const box = $('filters');
  const show = open ?? box.hidden;
  if (show && !$('themes').hidden) toggleThemes(false);
  box.hidden = !show;
  $('filter-btn').setAttribute('aria-expanded', String(show));
  holdWidth($('search-form'), show || !$('themes').hidden);
  if (show) renderPanel();
}

// The filters and themes panels are tied to the right edge of the search box, and its width depends on the
// neighbour on the right: the result count, "Searching…", the "Similar to" pill. While a panel is open the box
// holds its width, otherwise after a click on a filter the panel would slide out from under the mouse.
function holdWidth(form, on) {
  form.style.flex = on ? `0 0 ${form.getBoundingClientRect().width}px` : '';
}

// --- interface texts -----------------------------------------------------------------------------
// The service is English only: the page always loads web/lang/en.json.

// Returns false when the texts didn't load: the page then stays on the search section with that line.
async function loadTexts() {
  try {
    const r = await fetch('/lang/en.json');
    if (!r.ok) throw new Error(r.status);
    S.L = await r.json();
  } catch {
    return false;
  }
  document.title = t('title');
  for (const e of document.querySelectorAll('[data-t]')) e.textContent = t(e.dataset.t);
  for (const e of document.querySelectorAll('[data-t-title]')) e.title = t(e.dataset.tTitle);
  for (const e of document.querySelectorAll('[data-t-aria]')) e.setAttribute('aria-label', t(e.dataset.tAria));
  for (const e of document.querySelectorAll('[data-t-ph]')) e.placeholder = t(e.dataset.tPh);
  $('q').placeholder = t('placeholder');
  $('m-q').placeholder = t('mia_placeholder');
  return true;
}

// --- routing ---------------------------------------------------------------------------------------

// Each view's section in index.html.
const VIEW_SECTIONS = { search: 'v-search', films: 'v-films', shot: 'v-shot', boards: 'v-boards', board: 'v-board',
  archive: 'v-archive', download: 'v-download', settings: 'v-settings' };

function showSection(v) {
  for (const [k, id] of Object.entries(VIEW_SECTIONS)) $(id).hidden = k !== v;
}

// The view route() opens for the page address.
function urlView(st) {
  if (st.shot) return 'shot';
  if (st.collection) return 'board';
  return { collections: 'boards', archives: 'archive', download: 'download', films: 'films',
    settings: 'settings' }[st.view] || 'search';
}

function showView(v) {
  const changed = S.view !== v;
  if (S.view === 'shot' && v !== 'shot' && S.card) S.backTo = S.card.id;   // whose thumbnail gets focus in the results
  S.view = v;
  // Before the section goes: a hidden section reads its scroll as 0. route() opens the window again when the
  // history entry kept it open.
  closeHidden();
  showSection(v);
  if (v !== 'archive') { miaStopHover(); miaToggleFilters(false); }
  if (v !== 'download') dlLeave();
  if (v !== 'settings') setLeave();
  closeBoardMenu();
  if (v !== 'shot') { closeShot(); document.title = pageTitle(v); }
  if (v !== 'search' && v !== 'board') stopHover();
  if (v !== 'board') stopPlay();
  if (v !== 'search') { toggleFilters(false); toggleThemes(false); }
  markNav();
  return changed;
}

// The browser tab names the section, so several open tabs can be told apart. The shot and collection pages set
// their own titles once they load.
function pageTitle(v) {
  const name = { films: 'nav_films', boards: 'nav_boards', archive: 'nav_archives', download: 'nav_download',
    settings: 'nav_settings' }[v];
  return name ? `${t(name)} · ${t('title')}` : t('title');
}

function markNav() {
  const v = S.view;
  $('nav-search').toggleAttribute('aria-current', v === 'search');
  $('nav-films').toggleAttribute('aria-current', v === 'films');
  $('nav-boards').toggleAttribute('aria-current', v === 'boards' || v === 'board');
  $('nav-archives').toggleAttribute('aria-current', v === 'archive');
  $('nav-download').toggleAttribute('aria-current', v === 'download');
  $('nav-settings').toggleAttribute('aria-current', v === 'settings');
}

// To the last results; on the results themselves, into the query box (the / key).
function navSearch() {
  if (S.view !== 'search') go(S.listUrl || '/');
  else $('q').focus();
}

// After Update the service runs new page code, while an open page keeps the old code until it reloads. /api/health
// names the build of the page's files (page_build); the page keeps the one it started with and asks again when it
// comes to the front (at most every UPDATE_GAP ms) and every UPDATE_POLL ms. A new build reloads the page when
// nothing is going on; otherwise one line offers Reload.
const UPDATE_POLL = 5 * 60 * 1000;
const UPDATE_GAP = 30 * 1000;
const pageBuild = { mine: null, asked: 0 };

// Whether a reload would cut something short: a press of AE or PR, a download or a collection archive the page
// follows, a collection change being saved, links waiting in the Download box (on any tab), In and Out or a range set
// on a shot page (the address doesn't keep them), an open caption or storyboard field, a script typed and set aside,
// or a typed field. The empty box of a first script doesn't count: it stands there whenever a collection has no board.
function pageBusy() {
  if (hostRun.board || hostShot.busy || dl.busy || arch.board || S.boardBusy) return true;
  if ([...cardDl.values()].some((x) => !x.done)) return true;
  if (DL.starting || DL.choosing || DL.rows.length) return true;
  if (S.view === 'shot' && S.card && (S.edit.start || S.edit.end || S.sel)) return true;
  if (storyDraft.text) return true;
  const a = document.activeElement;
  if (a && a.matches && a.matches('input:not([type=checkbox]):not([type=radio]), textarea') && a.value) return true;
  if (document.querySelector('.note-input:not(select)')) return true;
  return S.view === 'board' && S.boardStory && !!document.querySelector('#b-story .sb-ed:not(.sb-script)');
}

// The dot on the Settings tab. version: the newer version, or '' when there is none.
function newVersionDot(version) {
  const a = $('nav-settings');
  a.classList.toggle('has-new', !!version);
  if (version) a.title = t('set_new', { v: version });
  else a.removeAttribute('title');
}

// h is an /api/health answer already received; without it the server is asked again.
async function checkUpdate(h) {
  pageBuild.asked = Date.now();
  try {
    if (!h) h = await api('/api/health');
  } catch { return; }      /* the server is restarting or stopped: any other request will say so */
  newVersionDot((h && h.new_version) || '');
  // The index was rebuilt but the server still runs on the old one: a quiet line above the page.
  $('restart-line').hidden = !(h && h.restart_needed);
  // The page's files, and the index: the list of films and the filters were read at the start of the page.
  const build = h && h.page_build && [h.page_build, h.built_at].filter(Boolean).join(' ');
  if (!build) return;
  if (!pageBuild.mine) pageBuild.mine = build;
  else if (build !== pageBuild.mine) {
    if (!pageBusy()) location.reload();
    else $('update-line').hidden = false;
  }
}

function watchUpdates() {
  const front = () => { if (!document.hidden && Date.now() - pageBuild.asked > UPDATE_GAP) checkUpdate(); };
  document.addEventListener('visibilitychange', front);
  window.addEventListener('focus', front);
  setInterval(() => { if (!document.hidden) checkUpdate(); }, UPDATE_POLL);
  $('update-reload').addEventListener('click', () => location.reload());
}

function restoreScroll(y) {
  requestAnimationFrame(() => scrollTo(0, y || 0));
}

async function route() {
  const st = readUrl();
  // /?view=hidden opens the Hidden shots window over the last results.
  if (st.view === 'hidden') {
    history.replaceState({ ...(history.state || {}), hidden: true }, '', S.listUrl || '/');
    return route();
  }
  const saved = history.state && history.state.y;
  if (st.shot) {
    if (showView('shot')) scrollTo(0, 0);
    await openShot(st);
    return;
  }
  if (st.collection) {
    if (showView('board')) stopHover();
    S.boardStory = st.storyboard;
    S.boardPicked = st.picked && !st.storyboard;
    await openBoard(st.collection, saved);
    return;
  }
  if (st.view === 'collections') {
    showView('boards');
    await loadBoards();
    if (S.view === 'boards') restoreScroll(saved);
    return;
  }
  if (st.view === 'archives') {
    showView('archive');
    await miaRoute(saved);
    return;
  }
  if (st.view === 'download') {
    showView('download');
    await dlRoute();
    if (S.view === 'download') restoreScroll(saved);
    return;
  }
  if (st.view === 'settings') {
    showView('settings');
    await setRoute();
    return;
  }
  if (st.view === 'films') {
    openFilms();
    restoreScroll(saved);
    return;
  }
  showView('search');
  if (history.state && history.state.hidden) {
    openHidden(S.backTo);   // the card of the shot left by Back gets focus in the window, not in the results
    S.backTo = null;
  }
  if (listKey(st) !== S.key) {
    await loadList(st);
    if (S.view === 'search') restoreScroll(saved);
  } else {
    S.st = st;
    renderStatus();
    restoreScroll(saved ?? S.listY);
    focusBack();
  }
  if (S.toQuery) {   // "/" on the shot page: the results open at the top, the cursor in the search box
    S.toQuery = false;
    $('q').focus(); $('q').select();
  }
}

// Back from the shot page to the same results: focus goes to this shot's thumbnail so the arrows continue
// from it. If the results were paged on the shot page and the shot went off screen, it is scrolled into view.
// A phrase opened from Said in your films (S.backTile) has its card there, not in the grid.
function focusBack() {
  const id = S.backTo, from = S.backTile;
  S.backTo = S.backTile = null;
  if (S.toQuery || !id) return;   // toQuery: the search box needs focus, not the thumbnail
  const i = S.items.findIndex((x) => x.id === id);
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const tile = from && from.isConnected ? from : $('grid').querySelector(`.tile[data-i="${i}"]`);
    if (!tile) return;
    const r = tile.getBoundingClientRect();
    if (r.bottom < 0 || r.top > innerHeight) tile.scrollIntoView({ block: 'center' });
    tile.focus({ preventScroll: true });
  }));
}

async function init() {
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
  S.qDraft = reloaded() ? queryDraft.get() : '';
  if (!S.qDraft) queryDraft.set('');
  // index.html shows the search section. While the texts and the first answers load, the section the address
  // names is shown instead, still empty, so a collection or a shot does not open over the search page.
  showSection(urlView(readUrl()));
  if (!(await loadTexts())) {
    // Without the texts every line would show its key. The line stays in the search section, which has an alert.
    showSection('search');
    showAlert('Could not load interface texts. Reload the page.');
    return;
  }
  try {
    [S.films, S.fdesc, S.themes] = await Promise.all([api('/api/films').then((d) => d.items), api('/api/filters'),
      api('/api/themes')]);
  } catch (err) { filmsLoadError = err.message; showAlert(err.message); showAlert(err.message, 'films-alert'); }
  // The page doesn't fetch the Download tab details: /api/health says whether it exists (the download field).
  const [miaInfo, health, ytInfo, hostInfo] = await Promise.all([api('/api/archive/info').catch(() => null),
    api('/api/health').catch(() => null), api('/api/youtube/info').catch(() => null),
    api('/api/hosts').catch(() => null)]);
  hostSetup(hostInfo);
  miaSetup(miaInfo);
  dlSetup(!!(health && health.download));
  ytSetup(ytInfo);
  // Tabs turned off in settings leave no gap in the numbers of the header.
  [...document.querySelectorAll('.nav a:not([hidden]) .no')]
    .forEach((e, i) => { e.textContent = String(i + 1).padStart(2, '0'); });
  setSetup();
  checkUpdate(health);
  watchUpdates();

  $('search-form').addEventListener('submit', (e) => {
    e.preventDefault();
    toggleFilters(false);
    const q = $('q').value.trim();
    if (!q) { navigate({}); return; }
    searchFor(q);
  });
  // The form also holds the filter fields, so Enter in the query box submits the form explicitly.
  $('q').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); $('search-form').requestSubmit(); }
  });
  $('q').addEventListener('input', () => queryDraft.set($('q').value));
  $('filter-btn').addEventListener('click', () => toggleFilters());
  $('themes-btn').addEventListener('click', () => toggleThemes());
  document.addEventListener('click', (e) => {
    if (!e.target.isConnected) return;   // a panel button redrawn after the press
    if (!$('filters').hidden && !e.target.closest('#filters, #filter-btn')) toggleFilters(false);
    if (!$('themes').hidden && !e.target.closest('#themes, #themes-btn')) toggleThemes(false);
  });
  // A click outside the Hidden shots window closes it before the click does anything else (opens a card of the
  // results, say): its history entry forgets the window, and Back from there doesn't bring it back.
  document.addEventListener('click', (e) => {
    if (hiddenOpen() && e.target.isConnected && !e.target.closest('#hidden-panel, #hidden-btn')) closeHidden(true);
  }, true);
  $('f-reset').addEventListener('click', () => filtersChanged({ f: {} }));
  $('f-close').addEventListener('click', () => { toggleFilters(false); $('filter-btn').focus(); });
  $('hidden-btn').addEventListener('click', () => { if (hiddenOpen()) closeHidden(true); else openHidden(); });
  $('h-close').addEventListener('click', () => { closeHidden(true); $('hidden-btn').focus(); });
  $('h-body').addEventListener('scroll', moreHidden, { passive: true });
  $('more').addEventListener('click', () => loadMore());
  $('w-more').addEventListener('click', () => wordsShow(WORDS.items.length));
  $('films-q').addEventListener('input', renderFilms);
  watchOriginal();

  // The header: "Search" returns to the last results; from the search page it goes home, with a new showcase.
  const plain = (e) => e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0;
  $('nav-search').addEventListener('click', (e) => {
    if (plain(e)) return;
    e.preventDefault();
    if (S.view !== 'search') { navSearch(); return; }
    $('q').value = '';
    S.seed = null; S.key = null;
    navigate({});
    scrollTo(0, 0);
  });
  $('nav-films').addEventListener('click', (e) => { if (plain(e)) return; e.preventDefault(); if (S.view !== 'films') go('/?view=films'); });
  $('nav-boards').addEventListener('click', (e) => { if (plain(e)) return; e.preventDefault(); if (S.view !== 'boards') go('/?view=collections'); });
  setupBoards();

  $('p-player').addEventListener('click', togglePlay);
  $('p-play').addEventListener('click', togglePlay);
  setupSeek();
  $('strip').addEventListener('scroll', onStripScroll, { passive: true });
  $('ctx-back').addEventListener('click', () => history.back());
  $('ctx-prev').addEventListener('click', () => stepResult(-1));
  $('ctx-next').addEventListener('click', () => stepResult(1));
  $('s-similar').addEventListener('click', () => {
    const st = S.st || readUrl();
    navigate({ f: st.f, similar: S.card.id }, { keepFilters: false });
  });
  $('s-hide').addEventListener('click', toggleHidden);
  $('s-dl').addEventListener('click', downloadShot);
  $('trim').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-d]');
    if (!b || !S.card) return;
    const d = b.dataset.d;
    const edge = b.closest('.trim-edge').dataset.edge;
    const sb = selBase();
    const cur = edge === 'start' ? sb.lo + S.edit.start : sb.hi + S.edit.end;
    shiftEdge(edge, frameStep(S.card, cur, d[0] === '-' ? -1 : 1, d[1] === 's') - cur);
  });
  $('t-reset').addEventListener('click', resetEdit);
  $('sel-clear').addEventListener('click', () => selectTo(null));
  for (const id of ['s-mute', 's-margin', 's-fast']) $(id).addEventListener('change', dlOptionChanged);

  document.addEventListener('keydown', onKey);
  watchPress();
  window.addEventListener('popstate', () => { toggleFilters(false); toggleThemes(false); miaToggleFilters(false); closeHidden(); route(); });
  await route();
}

init();
