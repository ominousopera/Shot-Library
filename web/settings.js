// The Settings tab (/?view=settings): the folders, the search models and processing new films (server/setup.py), then
// update, the downloader yt-dlp with its own check and update (server/downloader.py), check and turn off
// (server/program.py).
// Uses $, S, t, el, num, api, go, sleep, checkUpdate, newVersionDot, pageBusy and showAlert of app.js and DL of
// download.js; onKey in app.js calls setOffClose on Escape.
'use strict';

const SET_POLL = 1500;                    // ms between questions while an update runs
const SET_DOUBLE = 600;                   // ms a button that starts a job stays pressed
const SET_FRESH = 10 * 60;                // seconds the result of an update stays on the page
const SET_JOB_FRESH = 24 * 3600;          // seconds the result of a job stays: it may end at night
const SET_DL_POLL = 1000;                 // ms between questions while yt-dlp is checked or updated
// setup and videos: the last answers of /api/setup and /api/setup/videos. asking: a folder window is open.
// dl: the last answer of /api/download/info, null if it didn't come. yt-dlp's row is there with the Download tab off
// too: YouTube and Vimeo for Claude use yt-dlp either way.
const SET = { timer: 0, updating: false, off: false, setupTimer: 0, setup: null, videos: null, asking: '', sending: false, error: null,
  dl: null, dlTimer: 0 };

async function setRoute() {
  if (SET.off) {                                         // turned off in this page; it may have been opened again since
    try { await api('/api/program'); } catch { return; }
    Object.assign(SET, { off: false, setup: null });
    $('set-gone').hidden = true;
  }
  SET.error = null;
  if (!SET.setup) $('set-rows').hidden = true;           // all the rows at once, so none of them jumps
  try {
    const [program, setup] = await Promise.all([api('/api/program'), api('/api/setup')]);
    if (S.view !== 'settings') return;
    setShow(program);
    setupShow(setup);
    setupVideos();
    setDlLoad();
  } catch (err) {
    // 404: the files of the page are newer than the program that runs, so none of the rows would work.
    showAlert(err.status === 404 ? t('set_old') : err.message, 'set-alert');
    if (err.status === 404) { $('set-rows').hidden = true; return; }
  }
  $('set-rows').hidden = false;
}

function setLeave() {
  clearTimeout(SET.timer);
  clearTimeout(SET.setupTimer);
  clearTimeout(SET.dlTimer);
  setOffClose();
}

function setLine(id, text, kind = '') {
  const n = $(id);
  n.textContent = text || '';
  n.className = `note set-note${kind ? ` ${kind}` : ''}`;
  n.hidden = !text;
}

// info: the answer of /api/program, with the running or the last update.
function setShow(info) {
  showAlert('', 'set-alert');
  $('set-version').textContent = t('set_version', { v: info.version || '?' });
  setNew(info.new);
  const u = info.update;
  const was = SET.updating;
  SET.updating = !!u && u.state === 'running';
  $('set-update').disabled = SET.updating;
  $('set-off').disabled = SET.updating;
  if (SET.updating) {
    setLine('set-update-note', u.step, 'busy');
    setPoll();
    return;
  }
  const fresh = u && (was || Date.now() / 1000 - (u.at || 0) < SET_FRESH);
  setLine('set-update-note', fresh ? u.text : '', fresh && u.state === 'failed' ? 'error' : '');
  if (was) checkUpdate();                 // the page's own files may be new too
}

// A newer version is out: what changed, above the Update button's result. fresh: {version, changes} or null.
function setNew(fresh) {
  const box = $('set-new');
  box.hidden = !fresh;
  newVersionDot(fresh ? fresh.version : '');
  if (!fresh) return;
  box.replaceChildren(el('b', { text: t('set_new', { v: fresh.version }) }),
    el('ul', {}, ...fresh.changes.map((x) => el('li', { text: x }))));
}

function setPoll() {
  clearTimeout(SET.timer);
  SET.timer = setTimeout(async () => {
    try {
      const info = await api('/api/program');
      if (S.view === 'settings') setShow(info);
    } catch (err) {
      if (S.view !== 'settings') return;
      // The service is stopped for a moment in the middle of an update; a refusal it sends itself is an error.
      if (err.status) { SET.updating = false; showAlert(err.message, 'set-alert'); return; }
      setLine('set-update-note', t('set_restarting'), 'busy');
      setPoll();
    }
  }, SET_POLL);
}

// --- the folders and the jobs ---

// info: the answer of /api/setup. While a job runs or the service restarts, the page asks again every SET_POLL ms.
function setupShow(info) {
  if (S.view !== 'settings') return;                     // the answer came after the person left
  const was = SET.setup;
  // The service started again: new folders, new shots. A reload would lose what the page is busy with: then a line.
  if (was && was.run !== info.run) {
    if (!pageBusy()) { location.reload(); return; }
    $('update-line').hidden = false;
  }
  SET.setup = info;
  setupRender();
  if (was && setupJob(was) && !setupJob(info)) setupVideos();
  clearTimeout(SET.setupTimer);
  if (setupJob(info) || info.restarting) SET.setupTimer = setTimeout(setupPoll, SET_POLL);
}

async function setupPoll() {
  try {
    setupShow(await api('/api/setup'));
  } catch (err) {
    if (S.view !== 'settings') return;
    if (err.status) {                      // a refusal of the service: said, and asked again less often
      showAlert(err.message, 'set-alert');
      SET.setupTimer = setTimeout(setupPoll, SET_POLL * 4);
      return;
    }
    SET.setup.restarting = true;           // no answer: the service is starting again
    setupRender();
    SET.setupTimer = setTimeout(setupPoll, SET_POLL);
  }
}

const setupJob = (info) => (info.job && info.job.state === 'running' ? info.job.job : '');

// New films are counted once: it reads the films drive.
async function setupVideos() {
  const s = SET.setup;
  if (!s || s.films.state !== 'ok' || setupJob(s)) return;
  try {
    SET.videos = await api('/api/setup/videos');
  } catch { SET.videos = null; return; }
  setupRender();
}

// One row: title, what there is now, a button. The result of the row's job or its error is a line under them.
// quiet: nothing has to be done here, so the row is one line with a pale button or none.
function setupRow(id, title, text, label = '', action = null, quiet = false) {
  const s = SET.setup;
  const job = s.job && s.job.job === id ? s.job : null;
  const runs = !!job && job.state === 'running';
  let note = null;
  if (runs) note = [job.step, 'busy'];
  else if (SET.error && SET.error.id === id) note = [SET.error.text, 'error'];
  else if (SET.asking === id) note = [t('set_window'), 'busy'];
  else if (job && job.text && Date.now() / 1000 - (job.at || 0) < SET_JOB_FRESH) note = [job.text, job.state === 'failed' ? 'error' : ''];
  let button = null;
  if (runs) button = el('button', { type: 'button', class: 'btn', text: t('set_stop'), onclick: () => setupDo(id, '/api/setup/stop') });
  else if (label) button = el('button', { type: 'button', class: `btn${quiet ? ' btn-quiet' : ''}`, text: label, onclick: action,
    disabled: !!setupJob(s) || s.restarting || !!SET.asking || SET.sending });
  return el('div', { class: `set-row${quiet ? ' quiet' : ''}`, id: `set-row-${id}` },
    el('div', { class: 'set-text' }, el('h2', { text: title }), el('p', { class: 'faint', text })), button,
    note && el('p', { class: `note set-note ${note[1]}`.trim(), role: 'status', text: note[0] }));
}

function setupRender() {
  const s = SET.setup;
  const v = SET.videos;
  const n = s.library.films;
  const job = (name) => () => setupDo(name, `/api/setup/jobs/${name}`);
  const rows = [];

  // A missing folder: none chosen yet (a new copy), or one chosen and then moved or renamed (films.chosen).
  const missing = s.films.state === 'missing';
  rows.push(setupRow('folder', t('set_videos'), missing ? (s.films.chosen ? t('set_videos_gone', { folder: s.films.folder }) : t('set_videos_none'))
    : [s.films.folder, n ? `${t('set_videos_n', { n, films: num(n) })}, ${t('set_shots_n', { n: s.library.shots, shots: num(s.library.shots) })}` : '',
      s.films.state === 'offline' ? t('set_videos_offline', { drive: s.films.drive }) : ''].filter(Boolean).join('\n'),
  missing ? t('set_choose') : t('set_change'), () => setupDo('folder', '/api/setup/films', true), !missing));

  rows.push(setupRow('library', t('set_library'), s.library.can_change ? `${s.library.folder}\n${t('set_library_about')}` : s.library.folder,
    s.library.can_change ? t('set_change') : '', () => setupDo('library', '/api/setup/library', true), true));

  rows.push(setupRow('models', t('set_models'), s.models.ready ? t('set_models_ready') : t('set_models_about', { size: s.models.size }),
    s.models.ready ? '' : t('set_download'), job('models'), s.models.ready));

  let text = t('set_new_about');
  let ready = false;
  if (missing) text = t('set_new_no_folder');
  else if (s.films.state === 'offline') text = t('set_new_offline');
  else if (v && v.access === 'no_access') text = t('set_new_no_access');
  else if (v && v.access !== 'ok') text = v.text || t('set_new_unreadable');
  else if (v) {
    text = v.new ? t('set_new_n', { n: v.new }) : n ? t('set_new_none') : t('set_new_empty');
    if (v.copying) text += `\n${t('set_new_copying', { n: v.copying })}`;
    ready = !!v.new && s.models.ready;
    if (v.new) text += `\n${s.models.ready ? t('set_new_about') : t('set_new_no_models')}`;
  }
  rows.push(setupRow('films', t('set_new_title'), text, ready ? t('set_process') : '', job('films'), !!v && v.access === 'ok' && !v.new));

  // Optional, and only for a library with films in it.
  for (const [name, size] of n ? [['speech', '1.6'], ['captions', '9.3']] : []) {
    const have = s[name].films;
    const all = have >= n;
    rows.push(setupRow(name, t(`set_${name}`), all ? t(`set_${name}_all`) : have ? t(`set_${name}_some`, { have: num(have), films: num(n) })
      : t(`set_${name}_about`, { size }), all ? '' : have ? t('set_continue') : t(`set_${name}_go`), job(name), true));
  }
  // Only the rows that changed are drawn again, and the focus stays on the row's button: it comes every SET_POLL ms.
  const box = $('set-setup');
  const at = document.activeElement && document.activeElement.closest ? document.activeElement.closest('.set-row') : null;
  rows.forEach((row, i) => {
    const old = box.children[i];
    if (!old) box.append(row); else if (old.outerHTML !== row.outerHTML) old.replaceWith(row);
  });
  while (box.children.length > rows.length) box.lastElementChild.remove();
  if (at && !at.isConnected) { const b = $(at.id) && $(at.id).querySelector('button'); if (b) b.focus(); }
}

// A button of a row. asks: the server opens a folder window and answers once it is closed.
async function setupDo(id, path, asks = false) {
  SET.error = null;
  showAlert('', 'set-alert');
  if (asks) SET.asking = id; else SET.sending = true;
  setupRender();
  try {
    // Stop takes the place of the button that starts a job: a double click must not reach it.
    const [r] = await Promise.all([api(path, { method: 'POST' }), asks ? null : sleep(SET_DOUBLE)]);
    SET.sending = false;
    if (!asks) { setupShow(r); return; }
    if (r.restarting) SET.setup.restarting = true;
  } catch (err) { SET.error = { id, text: err.message }; }
  SET.asking = '';
  SET.sending = false;
  if (S.view !== 'settings') return;
  setupRender();
  if (SET.setup.restarting) SET.setupTimer = setTimeout(setupPoll, SET_POLL);
}

async function setUpdate() {
  showAlert('', 'set-alert');
  $('set-update').disabled = true;
  try {
    setShow(await api('/api/program/update', { method: 'POST' }));
  } catch (err) {
    $('set-update').disabled = false;
    showAlert(err.message, 'set-alert');
  }
}

async function setCheck() {
  const b = $('set-check');
  b.disabled = true;
  setLine('set-check-note', t('set_checking'), 'busy');
  try {
    const r = await api('/api/program/check', { method: 'POST' });
    setLine('set-check-note', r.ok ? t('set_check_ok') : r.problems.map((p) => p.text).join('\n\n'), r.ok ? '' : 'error');
  } catch (err) { setLine('set-check-note', err.message, 'error'); }
  b.disabled = false;
}

// A download that is running or waiting, a shot file or a collection ZIP being prepared stops with the service: then
// one question comes first, in place of the button. The busy field of /api/program covers all of them; the Download
// queue gives the number of downloads. If neither can be read, the service is turned off as before.
async function setOff() {
  showAlert('', 'set-alert');
  $('set-off').disabled = true;
  const [program, jobs] = await Promise.all([api('/api/program').catch(() => null),
    DL.on ? api('/api/download/jobs').catch(() => null) : null]);
  const n = jobs ? jobs.active.length : 0;
  if (!n && !(program && program.busy)) { await setOffNow(); return; }
  $('set-off').disabled = false;
  if (S.view !== 'settings') return;                     // the person left while the queue was read
  $('set-off').hidden = true;
  $('set-off-text').textContent = n ? t('set_off_dl', { n }) : t('set_off_busy');
  $('set-off-ask').hidden = false;
  $('set-off-no').focus();
}

// back: Cancel or Escape, the focus goes back to Turn off.
function setOffClose(back = false) {
  $('set-off-ask').hidden = true;
  $('set-off').hidden = false;
  if (back) $('set-off').focus();
}

async function setOffNow() {
  setOffClose();
  $('set-off').disabled = true;
  try {
    await api('/api/program/off', { method: 'POST' });
  } catch (err) {
    $('set-off').disabled = false;
    showAlert(err.message, 'set-alert');
    return;
  }
  SET.off = true;
  $('set-rows').hidden = true;
  $('set-gone').hidden = false;
}

// --- the downloader: yt-dlp's version, the check for a newer one and the update through Homebrew ---

async function setDlLoad() {
  clearTimeout(SET.dlTimer);
  let info = null;
  try { info = await api('/api/download/info'); } catch { info = null; }
  if (S.view !== 'settings') return;
  SET.dl = info && info.ytdlp ? info : null;
  setDlRender();
  if (SET.dl && ['checking', 'upgrading'].includes(SET.dl.update.state)) SET.dlTimer = setTimeout(setDlLoad, SET_DL_POLL);
}

// The row: "Downloader (yt-dlp) <version>", its state, one button (Check for updates, or Update when a newer
// version is out and Homebrew installed yt-dlp), the result and the Homebrew output.
function setDlRender() {
  const i = SET.dl;
  $('set-dl').hidden = !i;
  if (!i) return;
  const y = i.ytdlp;
  const u = i.update;
  const busy = ['checking', 'upgrading'].includes(u.state);
  $('set-dl-version').textContent = y.found ? `${t('set_dl_title')} ${y.version || '?'}` : t('set_dl_title');
  let state = '';
  if (!y.found) state = t('set_dl_missing');
  else if (u.state === 'upgrading') state = t('dl_updating');
  else if (u.state === 'checking') state = t('dl_checking_upd');
  else if (u.available) state = t(y.brew ? 'dl_new' : 'dl_new_manual', { v: u.latest });
  else if (u.latest) state = t('dl_latest');
  const st = $('set-dl-state');
  st.textContent = state;
  st.hidden = !state;
  st.className = y.found ? 'faint' : 'd-err';
  const b = $('set-dl-button');
  const upgrade = y.found && u.available && y.brew;
  b.hidden = !y.found || (u.available && !y.brew);
  b.textContent = t(upgrade || u.state === 'upgrading' ? 'dl_update' : 'dl_check');
  b.disabled = busy;
  b.className = `btn${upgrade ? '' : ' btn-quiet'}`;
  const notes = [u.auto_done ? t('dl_auto_done', { from: u.auto_done.from, to: u.auto_done.to }) : '', busy ? '' : u.message || '']
    .filter(Boolean);
  setLine('set-dl-note', notes.join('\n'), !busy && u.message ? 'error' : '');
  const log = $('set-dl-log');
  log.hidden = !(u.log && u.log.length);
  if (!log.hidden) {
    $('set-dl-out').textContent = u.log.join('\n');
    if (u.state === 'upgrading') log.open = true;
  }
}

async function setDlPress() {
  const i = SET.dl;
  if (!i) return;
  const upgrade = i.ytdlp.brew && i.update.available;
  $('set-dl-button').disabled = true;
  try {
    await api(upgrade ? '/api/download/update' : '/api/download/update/check', { method: 'POST' });
  } catch (err) { showAlert(err.message, 'set-alert'); }
  setDlLoad();
}

// From init() in app.js.
function setSetup() {
  $('nav-settings').addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    if (S.view !== 'settings') go('/?view=settings');
  });
  $('set-update').addEventListener('click', setUpdate);
  $('set-check').addEventListener('click', setCheck);
  $('set-off').addEventListener('click', setOff);
  $('set-off-yes').addEventListener('click', setOffNow);
  $('set-off-no').addEventListener('click', () => setOffClose(true));
  $('set-dl-button').addEventListener('click', setDlPress);
}
