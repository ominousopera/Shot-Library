// The card of an external item on a collection page. Claude adds videos, films and photos to collections through
// the bridge; the page only shows them.
// The card is deliberately unlike a shot card: the title and channel under the cover are always visible, and
// nothing plays on hover. A click plays the item in the card or opens it on its site in a new tab; linkTile in
// app.js adds this and the card's buttons.
// The browser fetches covers only for the cards it shows. linkThumb in app.js passes a cover only from the address
// the service names (for YouTube, the covers field of GET /api/youtube/info), and the page's Content Security
// Policy allows only those hosts.
// This file loads before app.js and uses its shared functions (el, t, go, ...) only when its own functions run.
'use strict';

// info: the GET /api/youtube/info answer or null.
const YT = { info: null };

// Card of an external collection item (linkTile in app.js): an archive clip, a video, an Internet Archive film,
// a NASA video or a photo. An item may have no link (empty url: the card goes nowhere) and no picture (empty thumb: an empty
// frame).
function ytTile(item) {
  const label = [item.title, item.channel].filter(Boolean).join(', ');
  const a = el('a', { class: 'tile yt-tile', href: item.url, target: '_blank', rel: 'noopener noreferrer',
    referrerpolicy: 'no-referrer', 'aria-label': label });
  const img = item.thumb ? el('img', { src: item.thumb, alt: '', loading: 'lazy', decoding: 'async', draggable: 'false',
    referrerpolicy: 'no-referrer' }) : null;
  // Now and then a cover fails to load the first time: it is requested once more. If that fails too,
  // the card keeps an empty frame, without the broken-image icon.
  if (img) img.addEventListener('error', () => {
    if (!img.isConnected) return;
    if (img.dataset.retry) { img.remove(); return; }
    img.dataset.retry = '1';
    img.removeAttribute('src');
    setTimeout(() => { img.src = item.thumb; }, 1000);
  });
  const frame = el('div', { class: 'frame' }, img);
  // The title and channel are third-party text: textContent only.
  a.append(frame, el('span', { class: 'yt-cap' }, el('span', { class: 'yt-name', text: item.title }),
    item.channel ? el('span', { class: 'yt-channel', text: item.channel }) : null));
  return a;
}

// Called from init() in app.js.
function ytSetup(info) {
  YT.info = info;
}
