// The Archives tab: Moving Image Archive search (server/archive.py) in our own grid.
// Address: /?view=archives (q, color=color|bw, aspect=4:3|3:2|16:9, ymin, ymax). Without a query, the archive's
// feed; with a query, its search, if the query was sent in this browser tab (miaRoute). "Show more" loads 60 more
// shots. A card leads to the shot's page on the archive site; its buttons are "Download shot", AE and PR when the
// extension is installed (hostButtons in app.js) and "Add to collection" (the same "+" and menu as on library cards,
// cardAdd in app.js; the server adds the shot by its id, as for the bridge).
// The collection page shows the shot as a card (linkTile in app.js).
// The browser takes thumbnails and hover video straight from the archive's storage (allowed in the server's CSP).
// This file loads before app.js and uses its shared functions (el, t, api, go, ...) only when its own functions run.
'use strict';

const MIA = {
  info: null, st: null, key: null, items: [], page: 0, hasMore: false, searching: false, waiting: false,
  searchedAs: null, seq: 0, lastUrl: null,
  hover: { video: null, tile: null, timer: 0 },
};
const MIA_YEARS = [1890, 2021];
const MIA_COLORS = ['bw', 'color'];
const MIA_ASPECTS = ['4:3', '3:2', '16:9'];
const ICON_OPEN = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M9.5 2.5h4v4M13.5 2.5 7.5 8.5M12 9.5v4H2.5V4h4"/></svg>';

function miaRead(p) {
  const year = (k) => {
    const n = parseInt(p.get(k) || '', 10);
    return Number.isFinite(n) && n > MIA_YEARS[0] && n < MIA_YEARS[1] ? n : null;
  };
  const st = {
    q: (p.get('q') || '').trim().slice(0, 300),
    color: MIA_COLORS.includes(p.get('color')) ? p.get('color') : null,
    aspect: MIA_ASPECTS.includes(p.get('aspect')) ? p.get('aspect') : null,
    ymin: year('ymin'), ymax: year('ymax'),
  };
  if (st.ymin != null && st.ymax != null && st.ymin > st.ymax) [st.ymin, st.ymax] = [st.ymax, st.ymin];
  return st;
}

function miaUrl(st) {
  const p = new URLSearchParams({ view: 'archives' });
  if (st.q) p.set('q', st.q);
  if (st.color) p.set('color', st.color);
  if (st.aspect) p.set('aspect', st.aspect);
  if (st.ymin != null) p.set('ymin', st.ymin);
  if (st.ymax != null) p.set('ymax', st.ymax);
  return `/?${p}`;
}

const miaNav = (patch) => go(miaUrl({ ...(MIA.st || miaRead(new URLSearchParams(location.search))), ...patch }));

// --- results -----------------------------------------------------------------------------------

// A query from a link opened from outside (a bookmark, a chat, another site) doesn't go to the archive by
// itself: it stays in the box, and the search runs on Enter or the button under the box. Otherwise another
// site could make this Mac search the archive for anything with a single link. The marks are the same as for
// the archive block in Search (sentHas('mix', ...) below): a query sent in this tab runs again after a reload.
async function miaRoute(saved) {
  const st = miaRead(new URLSearchParams(location.search));
  const url = miaUrl(st);
  MIA.lastUrl = url;
  if (url === MIA.key) {
    MIA.st = st;
    miaRenderStatus();
    restoreScroll(saved);
    return;
  }
  MIA.st = st;
  MIA.items = []; MIA.page = 0; MIA.hasMore = false; MIA.searchedAs = null;
  $('m-q').value = st.q;
  miaSyncFilters();
  showAlert('', 'm-alert');
  MIA.waiting = !!st.q && !sentHas('mix', st.q);
  if (MIA.waiting) {
    MIA.key = null;   // once marked, the same address runs the search
    MIA.seq++;        // the answer of an earlier search doesn't fill this page
    MIA.searching = false;
    miaRender();
    restoreScroll(saved);
    return;
  }
  MIA.key = url;
  MIA.searching = true;
  $('m-grid').replaceChildren();
  $('m-more').hidden = true;
  miaRenderStatus();
  try {
    if (await miaLoad(1)) { MIA.searching = false; miaRender(); }
  } catch (err) {
    // The answer to an earlier query came while a new one runs: its error doesn't affect the new results
    if (MIA.key !== url) return;
    MIA.searching = false;
    miaRender();
    showAlert(err.message, 'm-alert');
  }
  restoreScroll(saved);
}

async function miaLoad(page) {
  const st = MIA.st;
  const seq = ++MIA.seq;
  const p = new URLSearchParams();
  if (st.q) p.set('q', st.q);
  for (const k of ['color', 'aspect', 'ymin', 'ymax']) if (st[k] != null) p.set(k, st[k]);
  p.set('page', page);
  const data = await api(`/api/archive/shots?${p}`);
  if (seq !== MIA.seq) return false;
  if (page === 1) MIA.items = [];
  MIA.items.push(...data.items);
  MIA.page = page;
  MIA.hasMore = !!data.has_more;
  if (page === 1) MIA.searchedAs = data.searched_as || null;
  return true;
}

async function miaMore() {
  if (!MIA.hasMore) return;
  $('m-more').disabled = true;
  const key = MIA.key;
  try {
    const before = MIA.items.length;
    if (await miaLoad(MIA.page + 1)) miaAppend(before);
  } catch (err) { if (MIA.key === key) showAlert(err.message, 'm-alert'); }
  finally { $('m-more').disabled = false; miaRenderStatus(); }
}

function miaRender() {
  miaStopHover();
  $('m-grid').replaceChildren();
  miaAppend(0);
  if (MIA.waiting) {
    $('m-grid').append(el('div', { class: 'more-wrap' }, el('button', { type: 'button', class: 'btn',
      text: t('mix_go'), onclick: () => $('m-form').requestSubmit() })));
  } else if (!MIA.items.length && $('m-alert').hidden && !MIA.searching) {
    $('m-grid').append(el('p', { class: 'empty', text: t('nothing') }));
  }
  miaRenderStatus();
}

function miaAppend(from) {
  const g = $('m-grid');
  for (let i = from; i < MIA.items.length; i++) g.append(miaTile(MIA.items[i], i));
  paintCardBoards();
  $('m-more').hidden = !MIA.hasMore;
}

function miaRenderStatus() {
  const box = $('m-status');
  box.replaceChildren();
  if (MIA.searching) {
    box.append(el('span', { class: 'pill' }, el('span', { class: 'dot' }), el('span', { text: t('searching') })));
  } else if (MIA.st && MIA.st.q && MIA.items.length) {
    box.append(el('span', { class: 'pill' }, el('span', { class: 'dot' }),
      el('span', { text: nOf('shots_count', MIA.items.length, MIA.hasMore) })));
  }
  const sa = $('m-searched-as');
  const shown = !!(MIA.st && MIA.st.q && MIA.searchedAs);
  sa.hidden = !shown;
  sa.textContent = shown ? t('searched_as', { q: MIA.searchedAs }) : '';
}

// --- card --------------------------------------------------------------------------------------

function miaTile(item, i, alertId = 'm-alert') {
  const label = `${item.title}, ${item.year ? `${item.year}, ` : ''}${secs(item.duration)}`;
  // Leads to the shot's page on the archive site, in a new tab: archive shots have no shot page of our own.
  const a = el('a', { class: 'tile', href: item.page, target: '_blank', rel: 'noopener noreferrer',
    'data-i': i, 'aria-label': label });
  a._item = { ...item, title_en: item.title, clip: item.id };
  const img = el('img', { src: item.thumb, alt: '', loading: 'lazy', decoding: 'async', draggable: 'false',
    referrerpolicy: 'no-referrer' });
  // The archive's storage now and then drops the connection: the thumbnail is requested once more.
  img.addEventListener('error', () => {
    if (img.dataset.retry || !img.isConnected) return;
    img.dataset.retry = '1';
    img.removeAttribute('src');
    setTimeout(() => { img.src = item.thumb; }, 1000);
  });
  const frame = el('div', { class: 'frame' }, img);
  a.append(frame, cardCaption(a._item));
  cardOverlay(frame, a._item);
  const key = `mia:${item.id}`;
  a._dlKey = key;
  frame.append(el('span', { class: 'tile-btns' },
    iconBtn('tbtn-dl', t('mia_download'), ICON_DL, (e) => {
      e.preventDefault(); e.stopPropagation();
      cardDownload(key, `/api/archive/shots/${encodeURIComponent(item.id)}/download`, alertId, (res) => miaSaved(res, alertId));
    }),
    // AE and PR: the same file as Download, placed at the playhead (server/placing.py, place_archive).
    ...hostButtons((h) => `/api/hosts/${h}/archive/${encodeURIComponent(item.id)}`, alertId),
    iconBtn('tbtn-add', t('to_board'), ICON_ADD, (e) => {
      e.preventDefault(); e.stopPropagation();
      cardAdd(e, a._item);
    }, { 'aria-haspopup': 'dialog', 'aria-expanded': 'false' })));
  if (cardDl.has(key)) requestAnimationFrame(() => paintCardDl(key));
  a.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') miaStartHover(a); });
  a.addEventListener('pointerleave', () => { if (MIA.hover.tile === a && document.activeElement !== a) miaStopHover(); });
  a.addEventListener('focusin', () => miaStartHover(a));
  a.addEventListener('focusout', (e) => { if (!a.contains(e.relatedTarget) && MIA.hover.tile === a) miaStopHover(); });
  return a;
}

// After a download: the file's picture size, which the archive gives only with the file, in a short line that goes by
// itself like the AE and PR one. Without a size (ffprobe could not read the file) only the name and megabytes.
function miaSaved(res, alertId) {
  const size = pixels(res.width, res.height);
  const name = String(res.filename || '');
  const mbs = Number.isFinite(res.bytes) ? mb(res.bytes) : '';
  setHostLine(alertId, size ? t('mia_ready', { size: size.replace(/ × /, '×'), mb: mbs, name })
    : t('mia_ready_nosize', { mb: mbs, name }), true);
}

// Hover preview: the archive's shot file is exactly the shot, so it just loops.
function miaStartHover(tile) {
  const item = tile._item;
  if (!item || !item.video || MIA.hover.tile === tile || noPreview()) return;
  miaStopHover();
  MIA.hover.tile = tile;
  MIA.hover.timer = setTimeout(() => {
    if (MIA.hover.tile !== tile || !tile.isConnected) return;
    // A new element every time: after a load error the old one doesn't always take the next file.
    const v = MIA.hover.video = el('video', { class: 'mia-v', muted: true, playsinline: true, loop: true,
      preload: 'auto', 'aria-hidden': 'true' });
    v.muted = true;
    v.addEventListener('playing', () => { v.classList.add('on'); tile.classList.remove('loading'); });
    v.addEventListener('error', () => tile.classList.remove('loading'));
    tile.classList.add('loading');
    tile.querySelector('.frame').append(v);
    v.src = item.video;
    v.play().catch(() => { /* the browser refused to play: the picture stays */ });
  }, HOVER_DELAY);
}

function miaStopHover() {
  const h = MIA.hover;
  clearTimeout(h.timer);
  if (h.tile) h.tile.classList.remove('loading');
  h.tile = null;
  const v = h.video;
  h.video = null;
  if (v) { v.pause(); v.removeAttribute('src'); v.load(); v.remove(); }   // release the file and the connection
}

// --- filters: color, film year, aspect ratio, as on the archive site --------------------------

function miaActiveCount(st) {
  return ['color', 'aspect'].filter((k) => st[k]).length + (st.ymin != null || st.ymax != null ? 1 : 0);
}

function miaSyncFilters() {
  const st = MIA.st || miaRead(new URLSearchParams(location.search));
  const n = miaActiveCount(st);
  $('m-badge').hidden = !n;
  $('m-badge').textContent = n;
  miaRenderActive(st);
  miaRenderPanel();
}

// The filters that are on, as pills under the search box, the same as in Search.
function miaRenderActive(st) {
  const on = [];
  const add = (label, patch) => on.push(filterPill(label, () => miaNav(patch)));
  if (st.color) add(st.color === 'bw' ? `${t('color')}: ${t('color_bw')}` : t('color_color'), { color: null });
  if (st.ymin != null || st.ymax != null) add(`${t('film_year')}: ${miaYears(st.ymin, st.ymax)}`, { ymin: null, ymax: null });
  if (st.aspect) add(`${t('aspect')}: ${st.aspect}`, { aspect: null });
  if (on.length) on.push(el('button', { type: 'button', class: 'link-btn', text: t('reset'), onclick: miaReset }));
  $('m-active').replaceChildren(...on);
  $('m-active').hidden = !on.length;
}

const miaReset = () => miaNav({ color: null, aspect: null, ymin: null, ymax: null });
// "1950–1980", "…–1980": null is the end of the scale.
const miaYears = (a, b) => (a != null && a === b ? String(a) : `${a ?? '…'}–${b ?? '…'}`);

function miaYearsRow(st) {
  const [lo0, hi0] = MIA_YEARS;
  const out = el('span', { class: 'f-val' });
  const range = (v, fk, label) => el('input', { type: 'range', min: lo0, max: hi0, step: 1, value: v, 'data-fk': fk,
    'aria-label': label });
  const lo = range(st.ymin ?? lo0, 'm-ylo', `${t('film_year')}, ${t('from')}`);
  const hi = range(st.ymax ?? hi0, 'm-yhi', `${t('film_year')}, ${t('to')}`);
  const track = el('div', { class: 'dual' }, el('span', { class: 'dual-fill' }), lo, hi);
  const pair = () => { let x = +lo.value, y = +hi.value; if (x > y) [x, y] = [y, x]; return [x, y]; };
  const paint = () => {
    const [x, y] = pair();
    const span = hi0 - lo0;
    track.style.setProperty('--a', `${((x - lo0) / span) * 100}%`);
    track.style.setProperty('--b', `${((y - lo0) / span) * 100}%`);
    out.textContent = x === lo0 && y === hi0 ? t('any_year') : miaYears(x === lo0 ? null : x, y === hi0 ? null : y);
  };
  const commit = () => {
    const [x, y] = pair();
    miaNav({ ymin: x === lo0 ? null : x, ymax: y === hi0 ? null : y });
  };
  for (const r of [lo, hi]) { r.addEventListener('input', paint); r.addEventListener('change', commit); }
  paint();
  return frow(t('film_year'), el('div', { class: 'era' }, track, out));
}

function miaChoice(label, key, values, names, st) {
  return frow(label, el('div', { class: 'togs', role: 'group', 'aria-label': label },
    ...values.map((v) => {
      const on = st[key] === v;
      return tog(names[v] || v, on, `m-${key}=${v}`, () => miaNav({ [key]: on ? null : v }));
    })));
}

function miaRenderPanel() {
  const body = $('m-f-body');
  const st = MIA.st || miaRead(new URLSearchParams(location.search));
  const focus = document.activeElement && body.contains(document.activeElement) ? document.activeElement.dataset.fk : null;
  body.replaceChildren(
    miaChoice(t('color'), 'color', MIA_COLORS, { color: t('color_color'), bw: t('color_bw') }, st),
    miaYearsRow(st),
    miaChoice(t('aspect'), 'aspect', MIA_ASPECTS, {}, st));
  if (focus) {
    const back = [...body.querySelectorAll('[data-fk]')].find((x) => x.dataset.fk === focus);
    if (back) back.focus({ preventScroll: true });
  }
}

function miaToggleFilters(open) {
  const box = $('m-filters');
  const show = open ?? box.hidden;
  box.hidden = !show;
  $('m-filter-btn').setAttribute('aria-expanded', String(show));
  holdWidth($('m-form'), show);
  if (show) miaRenderPanel();
}

// --- Moving Image Archive block under the Search results ---------------------------------------
// A text search shows the archive block under the library shots. It searches by itself for every query
// the user sent to the archive in this tab: Enter in the search box or a click on a theme (the sources
// search together), or this block's button. The archive request runs apart from the library results and
// doesn't wait for them; an archive error is one line in the block itself, and the results above stay as they were.
// The showcase and "Similar" don't show the block and don't go to the archive.
// A link with a query opened from outside (a bookmark, a chat, another site) doesn't go to the archive by
// itself: the block shows a button. Otherwise another site could make this Mac search the archive for anything
// with a single link. The tab remembers sent queries in sessionStorage until it is closed, so a reload and Back
// search by themselves (SENT below). The first view is MIX_PAGE shots from one server request to the site; the
// page shows MIX_ROWS rows, and "Show more" first reveals shots already received (the browser fetches their
// thumbnails only then), then loads MIX_PAGE more. The server translates a Russian query with the glossary,
// as in Archives.
const MIX_PAGE = 24;
const MIX_ROWS = 2;
const MIX = { q: '', items: [], shown: 0, page: 0, hasMore: false, state: 'idle', seq: 0, error: '' };
// Marks for "the user sent this query to this source": mix is Moving Image Archive. They are set by Enter,
// a click on a theme (sentAll), the block's button, and Enter or the button in the Archives tab.
const SENT_MAX = 50;
const SENT = { mix: { key: 'shots.sent', list: null } };

const mixOn = () => !!(MIA.info && MIA.info.enabled);

function sentList(src) {
  const s = SENT[src];
  if (s.list) return s.list;
  let list = [];
  try {
    const raw = JSON.parse(sessionStorage.getItem(s.key) || '[]');
    if (Array.isArray(raw)) list = raw.filter((x) => typeof x === 'string').slice(-SENT_MAX);
  } catch { /* private window or a damaged record: remembered only until a reload */ }
  s.list = list;
  return list;
}

// Called only from handlers of the user's own actions (Enter, a theme, the block's button, a search in the
// Archives tab): a query from the page address never gets here.
function sentMark(src, q) {
  if (!q) return;
  const s = SENT[src];
  s.list = [...sentList(src).filter((x) => x !== q), q].slice(-SENT_MAX);
  try { sessionStorage.setItem(s.key, JSON.stringify(s.list)); } catch { /* won't be remembered after a reload */ }
}

const sentHas = (src, q) => sentList(src).includes(q);

// Enter in the search box and a click on a theme: the query is sent to every source.
function sentAll(q) {
  for (const src of Object.keys(SENT)) sentMark(src, q);
}

// From loadList (app.js): q is the query of text search results, empty for the showcase and Similar.
function mixReset(q) {
  // The same results (a library filter changed, back from a shot page): the block stays as it was
  if (MIX.q === q && ['loading', 'done'].includes(MIX.state)) { mixRender(); return; }
  MIX.seq++;
  Object.assign(MIX, { q, items: [], shown: 0, page: 0, hasMore: false, state: 'idle', error: '' });
  $('x-grid').replaceChildren();
  if (q && mixOn() && sentHas('mix', q)) mixGo();
  else mixRender();
}

async function mixLoad(page) {
  const seq = ++MIX.seq;
  const p = new URLSearchParams({ q: MIX.q, page, size: MIX_PAGE });
  const data = await api(`/api/archive/shots?${p}`);
  if (seq !== MIX.seq) return false;
  if (page === 1) MIX.items = [];
  MIX.items.push(...data.items);
  MIX.page = page;
  MIX.hasMore = !!data.has_more;
  return true;
}

async function mixGo() {
  if (!MIX.q || MIX.state === 'loading') return;
  MIX.state = 'loading'; MIX.error = ''; MIX.shown = 0;
  $('x-grid').replaceChildren();
  mixRender();
  const mine = MIX.seq + 1;   // the number mixLoad will take: it shows whether the answer is still wanted
  try {
    if (!(await mixLoad(1))) return;
    MIX.state = 'done';
    mixShow(mixRows());
  } catch (err) {
    if (MIX.seq !== mine) return;   // an error of an earlier query doesn't affect the new results
    MIX.state = 'error'; MIX.error = err.message;
  }
  mixRender();
}

// The block's button: "Search the archive" for a link opened from outside, and "Try again" after an error.
function mixClick() {
  sentMark('mix', MIX.q);
  mixGo();
}

async function mixMore() {
  if (MIX.state !== 'done') return;
  if (MIX.shown < MIX.items.length) { mixShow(MIX.items.length); mixRender(); return; }
  if (!MIX.hasMore) return;
  $('x-more').disabled = true;
  const mine = MIX.seq + 1;
  try {
    if (await mixLoad(MIX.page + 1)) mixShow(MIX.items.length);
  } catch (err) { if (MIX.seq === mine) showAlert(err.message, 'x-alert'); }
  finally { $('x-more').disabled = false; mixRender(); }
}

// How many cards fit in MIX_ROWS rows at the current window width (app.css sets the column count).
function mixRows() {
  const cols = parseInt(getComputedStyle(document.documentElement).getPropertyValue('--cols'), 10);
  return MIX_ROWS * (cols > 0 ? cols : 5);
}

// Cards up to the n-th: only shown shots are in the markup, and the browser doesn't request the other thumbnails.
function mixShow(n) {
  const g = $('x-grid');
  const to = Math.min(n, MIX.items.length);
  for (let i = MIX.shown; i < to; i++) g.append(miaTile(MIX.items[i], i, 'x-alert'));
  MIX.shown = Math.max(MIX.shown, to);
  paintCardBoards();
}

// The archive count next to the library count (app.js, renderStatus); a click scrolls to the block.
function mixCountText() {
  if (!(mixOn() && MIX.q)) return '';
  if (MIX.state === 'loading') return t('mix_count_searching');
  if (MIX.state === 'error') return t('mix_count_error');
  if (MIX.state === 'idle') return t('mix_count_idle');
  return t('mix_count', { n: `${num(MIX.items.length, 0)}${MIX.hasMore ? '+' : ''}` });
}

// A source count in the status line: cls is its class, target is the block a click leads to.
function srcCount(cls, text, target, hint) {
  const box = $('status');
  let b = box.querySelector(`.${cls}`);
  if (!text) { if (b) b.remove(); return; }
  if (!b) {
    b = el('button', { type: 'button', class: `src-count ${cls}`, title: hint,
      onclick: () => $(target).scrollIntoView({ behavior: 'smooth', block: 'start' }) });
    box.append(b);
  }
  b.textContent = text;
}

const mixCount = (show = true) => srcCount('src-mix', show ? mixCountText() : '', 'mix', t('mix_count_title'));

function mixRender() {
  const box = $('mix');
  box.hidden = !(mixOn() && MIX.q);
  mixCount(S.mode === 'text');
  $('status').parentElement.hidden = !$('status').childElementCount;
  if (box.hidden) return;
  const go = $('x-go');
  go.hidden = !['idle', 'error'].includes(MIX.state);
  go.textContent = t(MIX.state === 'error' ? 'mix_retry' : 'mix_go');
  if (MIX.state === 'error') showAlert(MIX.error, 'x-alert');
  else if (MIX.state !== 'done') showAlert('', 'x-alert');
  const st = $('x-status');
  st.replaceChildren();
  if (MIX.state === 'loading') {
    st.append(el('span', { class: 'pill' }, el('span', { class: 'dot' }), el('span', { text: t('searching') })));
  } else if (MIX.state === 'done' && MIX.items.length) {
    st.append(el('span', { class: 'pill' }, el('span', { class: 'dot' }),
      el('span', { text: nOf('shots_count', MIX.items.length, MIX.hasMore) })));
  }
  const g = $('x-grid');
  if (MIX.state === 'done' && !MIX.items.length && !g.childElementCount) {
    g.append(el('p', { class: 'empty', text: t('mix_nothing') }));
  }
  $('x-more').hidden = !(MIX.state === 'done' && (MIX.shown < MIX.items.length || MIX.hasMore));
}

// Labels and handlers of the tab: from init() in app.js. info is the GET /api/archive/info answer or null.
function miaSetup(info) {
  MIA.info = info;
  $('nav-archives').hidden = !(info && info.enabled);
  // The archive site address comes from the server: the markup has no external addresses.
  if (info && info.site) $('m-credit').href = $('x-credit').href = info.site;
  $('x-go').addEventListener('click', mixClick);
  $('x-more').addEventListener('click', mixMore);
  $('m-form').addEventListener('submit', (e) => {
    e.preventDefault();
    miaToggleFilters(false);
    MIA.key = null;   // Enter again with the same text searches again (the answer comes from the server cache)
    const q = $('m-q').value.trim().slice(0, 300).trim();   // as miaRead will read it from the address
    sentMark('mix', q);   // Enter or the "Search the archive" button: the user sent the query
    miaNav({ q });
  });
  $('m-q').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); $('m-form').requestSubmit(); }
  });
  $('m-filter-btn').addEventListener('click', () => miaToggleFilters());
  $('m-f-reset').addEventListener('click', miaReset);
  $('m-f-close').addEventListener('click', () => { miaToggleFilters(false); $('m-filter-btn').focus(); });
  $('m-more').addEventListener('click', miaMore);
  document.addEventListener('click', (e) => {
    if (!e.target.isConnected) return;
    if (!$('m-filters').hidden && !e.target.closest('#m-filters, #m-filter-btn')) miaToggleFilters(false);
  });
  $('nav-archives').addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    if (S.view !== 'archive') go(MIA.lastUrl || '/?view=archives');
    else $('m-q').focus();
  });
}
