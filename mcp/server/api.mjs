// Requests to the Shot Library service. Only to the address from the settings (this computer),
// only paths the bridge builds itself (/api/..., /media/...), no redirects, limited size and time.
// Answers of the service are data: the bridge reads fields it knows and runs nothing from them.
// The service's own error text never reaches the model: the bridge says what happened in its own
// words by the error code (ERRORS below); only for a code it does not know, or a bad value, does it
// add the service's text, cleaned, as one field service="…" (data.mjs), and for an item under another
// caption that caption as note="…". Node built-ins only.

import http from "node:http";
import crypto from "node:crypto";
import { field } from "./data.mjs";

// A connection of its own for every request: a limit would leave a call waiting behind long cuts, and a kept-alive
// connection may be closed by the service at the very moment it is used again.
const agent = new http.Agent();

export class ServiceError extends Error {
  constructor(message, { code = "service", status = 0, retryAfter = null } = {}) {
    super(message);
    this.code = code;
    this.status = status;
    // yt_busy, yt_captions_busy, music_busy: the seconds the service named to its next free call (Retry-After), else null.
    this.retryAfter = retryAfter;
  }
}

// What the bridge says for each error code of the service (server/messages.py). Fixed English text,
// written for the model: what happened and what to do. Codes that name a film (FILM_CODES) get the
// film from the bridge's own list as film="…" in index.mjs, never from the service's text.
// A link that cannot be saved as a photo: said the same way when the bridge itself refuses it and when the service does.
export const LINK_BAD_URL = "This link cannot be saved as a photo. A photo link is the https address of the photo's page on a public site, up to 500 characters: " +
  "ASCII only, no spaces; percent-encode other characters (the bridge does it after the site name; a site name with such characters is refused). " +
  "No port, password or IP address. A YouTube, Vimeo or archive page is not a photo: add it as video or clip.";
// A Vimeo link that is not a public video: the same words from the bridge's own check and from the service's.
export const VIMEO_BAD = "This is not a link to a public Vimeo video. Only a link like vimeo.com/<number> (or player.vimeo.com/video/<number>) goes in: " +
  "a code after the number means a private video, and showcases, channels and groups are not videos.";
// The service does not know a request of this bridge or a field of it: it was started before the bridge was
// updated. Every such case is told with these words, and the bridge goes on with the rest of a call where it can.
export const OLDER_SERVICE = "The running Shot Library service was started before the bridge was updated and does not know this request. " +
  "Ask the user to quit Shot Library and open it again, then call again.";
// The library has no films of the user's own yet: said by shots_status, shots_films and a library search alike.
export const NO_FILMS = "The user has no films of their own in the library yet, so shots_search and shots_similar find nothing. " +
  "Do not call them again in this run: pick every line from archive_search (Moving Image Archive; source \"ia\" for Internet Archive), " +
  "youtube_search, Vimeo and photos.";
const PHOTO_TAKEN = "That link is already on another card of this collection: give another page of the same photo.";
const ERRORS = {
  shot_not_found: "The service has no such shot. The index may have been rebuilt and shot numbers changed: search again.",
  film_not_found: "There is no such film in the library. Take film ids from shots_films.",
  // The service runs before the user's first film is processed: the library is empty, the other sources are not.
  no_films: NO_FILMS,
  not_found: OLDER_SERVICE,
  method_not_allowed: OLDER_SERVICE,
  bad_param: "The service refused a value of the request.",
  query_empty: "The query is empty. Describe the shot in words.",
  query_too_long: "The query is too long for the service. Shorten it.",
  page_too_far: "There are no more results past this page. Narrow the query or add filters.",
  foreign_origin: "The service refused the request as coming from another site. Ask the user to update the bridge and the service.",
  export_too_long: "This piece is longer than the service exports as one file. Move the edges closer, turn off handles or pick a shorter range.",
  export_empty: "The start is after the end, so there is nothing to cut. Change start or end.",
  range_other_film: "A range can only take shots of one film.",
  films_offline: "The drive with the films is not connected. Search and collections still work. Ask the user to connect it, then call again.",
  films_folder_missing: "The films folder set in films_dir does not exist, and it is not on a disconnected drive: the folder was moved or the path has a typo. " +
    "Search and collections still work. Ask the user to choose the films folder again in the Settings tab of Shot Library, then call again.",
  // macOS takes the right to read the folder from Shot Library when it is installed anew. The switch depends on where
  // the folder is: an external drive, a network share, or Desktop, Documents or Downloads.
  films_no_access: "macOS does not let Shot Library read the films folder, so nothing was cut. Search and collections still work. " +
    "Ask the user to open System Settings, Privacy & Security, Files & Folders, find Shot Library and turn on the switch for where the folder is " +
    "(Removable Volumes for an external drive, Network Volumes for a network share, or Desktop Folder, Documents Folder or Downloads Folder), then call again; " +
    "if it still fails, ask the user to quit Shot Library and open it again.",
  source_missing: "The film's file is not in the films folder: the drive may be disconnected or the file removed. Ask the user to check the films folder.",
  source_changed: "The film's file changed after it was processed, so nothing was cut. The user has to process the film again.",
  source_checking: "The service is checking a renamed or moved film file. Try again in a few minutes.",
  export_failed: "Cutting failed on the service (ffmpeg error). Try once more; the details are in the service log.",
  export_stalled: "Cutting stalled and the service stopped it. Try once more; the details are in the service log.",
  server_stopping: "The service is shutting down. Call again once it is running.",
  export_busy: "The service is busy with other exports. Wait a minute and call again.",
  export_not_found: "The exported file is already gone from the service's cache. Call shots_download again.",
  export_no_space: "The service's disk is almost full, so the export stopped. Ask the user to free space.",
  board_not_found: "There is no such collection: it was deleted or the id is wrong. See the list with shots_collections.",
  board_name_empty: "The collection name is empty.",
  board_name_long: "The collection name is too long. Make it shorter.",
  board_note_long: "The caption is longer than 120 characters. Make it shorter.",
  boards_too_many: "There are too many collections. The user can delete old ones in the web interface.",
  board_full: "The collection is full. Make another one.",
  item_too_long: "This range is too long for a collection: it has to fit in one export. Move the edges closer or take fewer shots.",
  userdb_write_failed: "The service could not save the change: its database is not writable. Ask the user to check the service.",
  userdb_busy: "The service could not read or save collections: another program has their database open. " +
    "Ask the user to close that program, then call again; no restart is needed.",
  // Links of a collection (server/links.py): an archive clip, an Internet Archive film, a YouTube, Vimeo or NASA
  // video, a photo link.
  link_what: "The service takes one thing per item: an archive clip, a YouTube or Vimeo video (with t and end in seconds) or a photo link with a title.",
  link_clip_unknown: "The service does not remember this archive clip (it forgets them when it restarts and in a long run). Find it again with the same archive_search, then add it.",
  link_video_unknown: "The service does not remember this YouTube video (it forgets them when it restarts and in a long run). Find it again with the same youtube_search or open it with youtube_frames, then call this again.",
  link_bad_time: "The times do not fit the video: t must be inside it and end after t, both in seconds. Check them against youtube_frames, or a Vimeo video's length.",
  link_no_moment: "Only a YouTube or Vimeo video, an Internet Archive film or a NASA video can be moved to another moment.",
  link_time_taken: "That moment of this video is already another card of the collection: pick another second, or use that card.",
  link_bad_url: LINK_BAD_URL,
  link_title_empty: "The photo needs a title: its caption, year and archive in a few words.",
  link_not_found: "This item is no longer in the collection. See what it holds with shots_collections.",
  // Another page for a photo card without a picture ({place, url, title}).
  link_not_photo: "Only a photo card takes another link; that place holds a shot, clip, film or video.",
  link_has_picture: "That photo card already has its picture: its link stays.",
  link_photo_same: "That is the card's own link: give another page of the same photo.",
  // The service names the other card's place when it knows it (link_photo_taken) or not (_here); the bridge says the same for both.
  link_photo_taken: PHOTO_TAKEN,
  link_photo_taken_here: PHOTO_TAKEN,
  link_picture_waiting: "That card's picture is still being fetched, so its link stays. Change a link only when the answer lists its card without a picture.",
  link_photo_blocked: "ShotDeck and Flim pages get no picture: link another page of the same photo.",
  link_photo_search_page: "That is a search or category page, not the page of one photo: link the page of one photo.",
  // A pick (PUT /api/boards/{id}/picks/item/{n}): the shot was removed meanwhile.
  item_not_found: "This shot is no longer in the collection. See what it holds with shots_collections.",
  board_links_full: "The collection already holds 1500 archive clips, videos and photos, which is the limit. Make another collection for the rest (shots_collection_create).",
  // Vimeo (server/vimeo.py): the service asks vimeo.com (oEmbed) once when a video is added.
  link_vimeo_url: VIMEO_BAD,
  vimeo_not_found: "Vimeo says this video does not exist or is not public, so it was not added. Check the number; a private video cannot go in.",
  vimeo_not_shared: "Vimeo does not share this video's details (it may be private or embedding is off), so it was not added. Give the user its link to open on vimeo.com.",
  vimeo_no_answer: "Vimeo did not answer the service, so the video was not added. One more try later is fine. " +
    "If it keeps failing, a firewall app may be waiting for the user's answer about Python: tell the user.",
  vimeo_bad_answer: "Vimeo sent an answer the service cannot read, so the video was not added. Go on without it; one more try later is fine.",
  vimeo_busy: "The service's limit of 30 new Vimeo videos a minute is used up, so this one was not added.",
  // youtube_frames with a Vimeo link (server/frames.py): the service takes the frames with yt-dlp. Each text says
  // whether to call again; without frames a Vimeo video still goes into the collection, without t.
  vimeo_frames_closed: "Vimeo does not let the service see this video's frames: it is private, needs a password, plays only on certain sites, or was removed. " +
    "Do not call youtube_frames for it again: pick it by its title, credits and description, add it without t and mark it \"not seen\".",
  // Vimeo serves this video to yt-dlp only with an account (the player answers 401) and the user has set no Vimeo
  // cookie (server/vimeocookie.py); other Vimeo videos may still work.
  vimeo_frames_signin: "Vimeo shows this video's frames to the service's yt-dlp only after a sign-in, and no Vimeo cookie is set; other Vimeo videos may still give frames. " +
    "Do not call youtube_frames for this video again: pick it by its title, author and cover, add it without t and mark it \"not seen\". " +
    "If it is one of the line's best Vimeo videos and you have the Claude in Chrome tools, shots_guide topics [\"vimeo\"] says how to look at it in Chrome. " +
    "Once a run, tell the user such videos give frames after they set their Vimeo cookie in Terminal: uv run python -m tools.vimeo_cookie set. Never ask for the cookie in the chat.",
  // The service tried the user's Vimeo cookie and Vimeo still asked for a sign-in.
  vimeo_frames_cookie_expired: "Vimeo still asks for a sign-in for this video with the user's Vimeo cookie: they may have signed out of Vimeo, or the cookie expired. " +
    "Do not call youtube_frames for this video again: pick it by its title, author and cover, add it without t and mark it \"not seen\". " +
    "Once a run, tell the user to set the cookie again in Terminal: uv run python -m tools.vimeo_cookie set. Never ask for the cookie in the chat.",
  // Vimeo serves this video only under DRM: yt-dlp cannot read it, so there are no frames and no download.
  vimeo_frames_drm: "Vimeo protects this video from copying (DRM), so the service cannot take its frames or download it. " +
    "Do not call youtube_frames for it again: pick it by its title, author and cover, add it without t and mark it \"not seen\".",
  vimeo_frames_not_found: "Vimeo has no public video with this number. Check the number in the link; the same number will fail again.",
  vimeo_frames_busy: "The service is busy with other Vimeo sheets, or its limit of 20 Vimeo runs in 10 minutes is used up. " +
    "Wait, then call again for this video; look at Vimeo videos one at a time and go on with other videos meanwhile.",
  vimeo_frames_down: "Vimeo is not answering right now (it is busy or down). Try this video again in a few minutes; " +
    "meanwhile go on with other sources. The video can go in without t.",
  vimeo_frames_timeout: "Vimeo did not answer the service in time. A firewall app such as LuLu may be waiting for the user's answer about yt-dlp or Python: tell the user. " +
    "Do not retry at once; the video can go in without t.",
  vimeo_frames_failed: "Vimeo frames did not work this time. One more try later is fine; if it keeps failing, the user can update yt-dlp in the Settings tab of Shot Library. " +
    "The video can go in without t.",
  vimeo_robot: "Vimeo asked to confirm the service is not a robot, so the service keeps away from Vimeo for 30 minutes. Do not retry and do not look for a way around it: " +
    "pick Vimeo videos by title and description, add them without t, and tell the user.",
  vimeo_no_length: "Vimeo gave no length for this video, so the service cannot spread frames over it. Call again with from and to (seconds) around the part you need, such as 0 and 60.",
  vimeo_no_ytdlp: "yt-dlp or ffmpeg is not installed on this Mac, so the service cannot take Vimeo frames. Pick Vimeo videos by title and description and tell the user (brew install yt-dlp ffmpeg).",
  internal: "The service hit an internal error. The details are in the service log.",
  // Moving Image Archive (server/archive.py): the service talks to the site, the bridge only to the service.
  mia_off: "Moving Image Archive search is turned off in the service settings ([archive] enabled = false). Use the user's library only.",
  mia_unreachable: "Moving Image Archive does not answer (no internet, or the site is down). Go on with the user's library; try the archive later, not at once.",
  mia_bad_response: "Moving Image Archive sent an answer the service cannot read; the site may have changed. Go on with the user's library.",
  mia_busy: "Moving Image Archive asks to slow down (the service sends it at most 25 requests a minute). Do not retry now: go on with the user's library or what you have.",
  mia_too_big: "Moving Image Archive sent an answer that was too large, so the service dropped it. Try later.",
  mia_clip_unknown: "The service no longer remembers this archive shot (it was probably restarted). Run archive_search again.",
  mia_clip_gone: "This shot is no longer on the archive's site.",
  mia_file_gone: "The service no longer has this archive file. Call archive_download again.",
  mia_write_failed: "The service could not save the archive file: its disk is full or its data folder is not writable. Ask the user to check.",
  // Internet Archive (server/openarchives.py): archive_search with source ia; the service talks to archive.org.
  ia_off: "Internet Archive search is turned off in the service settings ([ia] enabled = false). Use archive_search without source and the user's library.",
  ia_unreachable: "Internet Archive does not answer (no internet, or archive.org is down). Go on with the other sources; try it later, not at once.",
  ia_down: "archive.org answered with a server error, so the service waits before asking it again. Go on with the other sources.",
  ia_busy: "The service's limit of 20 Internet Archive searches a minute is used up, or archive.org asked to slow down. Do not retry now: go on with the other sources.",
  ia_bad_response: "Internet Archive sent an answer the service cannot read. Go on with the other sources.",
  ia_bad_query: "Internet Archive could not read this query. Use plain words; collection:<name> only as a word of its own.",
  ia_too_big: "Internet Archive sent an answer that was too large, so the service dropped it. Try a narrower query.",
  ia_collections: "A query names at most 3 collections (collection:<name>). Split it into two searches.",
  // Wikimedia Commons (server/commons.py): archive_search with source commons; the service talks to its API.
  commons_off: "Wikimedia Commons search is turned off in the service settings ([commons] enabled = false). Find photos with your web search.",
  commons_unreachable: "Wikimedia Commons does not answer (no internet, or the site is down). Go on with the other sources; try it later, not at once.",
  commons_down: "Wikimedia Commons answered with a server error, so the service waits before asking it again. Go on with the other sources.",
  commons_busy: "The service's limit of 10 Commons searches a minute is used up, or Commons asked to slow down. Do not retry now: go on with the other sources.",
  commons_refused: "Wikimedia Commons refused the service's search, so the service waits before asking again. Go on with the other sources and tell the user once.",
  commons_bad_response: "Wikimedia Commons sent an answer the service cannot read. Go on with the other sources.",
  commons_bad_query: "Wikimedia Commons could not read this query. Use plain words.",
  commons_too_big: "Wikimedia Commons sent an answer that was too large, so the service dropped it. Try a narrower query.",
  // NASA Image and Video Library (server/nasa.py): archive_search with source nasa or nasa_photos, frames in archive_shot.
  nasa_off: "NASA search is turned off in the service settings ([nasa] enabled = false). Go on with the other sources.",
  nasa_unreachable: "NASA's library does not answer (no internet, or the site is down). Go on with the other sources; try it later, not at once.",
  nasa_down: "NASA's library answered with a server error, so the service waits before asking it again. Go on with the other sources.",
  nasa_busy: "The service's limit of 20 NASA requests a minute is used up, or NASA asked to slow down. Do not retry now: go on with the other sources.",
  nasa_refused: "NASA's library refused the service's request, so the service waits before asking again. Go on with the other sources and tell the user once.",
  nasa_bad_response: "NASA's library sent an answer the service cannot read. Go on with the other sources.",
  nasa_bad_query: "NASA's library could not read this query. Use plain words.",
  nasa_too_big: "NASA's library sent an answer that was too large, so the service dropped it. Try a narrower query.",
  nasa_video_unknown: "The service no longer remembers this NASA video (it was probably restarted). Run archive_search with source nasa again.",
  nasa_video_gone: "NASA has no video under this number: it is a photo, or the video was taken down.",
  nasa_no_ffmpeg: "ffmpeg is not installed on the user's Mac, so there are no frames from inside.",
  // Frames from inside a film: archive_shot shows the cover instead and says why.
  ia_film_unknown: "The service no longer remembers this film (it was probably restarted). Run archive_search with source ia again.",
  ia_frames_busy: "The service is holding off archive.org: it used up its 120 requests a minute, or it is pausing after archive.org asked it to wait or failed.",
  ia_no_frames: "archive.org has no frames from inside this film.",
  // video_watch (server/watch.py): a few other videos watched on this Mac.
  watch_off: "This source is turned off in the service settings, so its videos cannot be watched.",
  watch_count: "Give 1-10 videos to watch at a time.",
  watch_twice: "A video is in the list twice: keep it once.",
  watch_disk: "Too little free disk: watching needs 31 GB free on the disk of the service's data folder. Tell the user.",
  watch_full_memory: "This Mac has under 16 GB of memory, too little for a full watch. Offer the light one.",
  watch_busy: "Another list is being watched. video_watched gives its progress; start this one when it ends.",
  watch_not_planned: "Not started: the user has not seen this list and its time in the last 30 minutes. Call video_watch without confirm, show the user the answer, and confirm only after their yes.",
  watch_not_watched: "This video has not been watched yet: video_watched without arguments gives the progress.",
  watch_no_shots: "The watch found no shots in this video.",
  watch_no_models: "The service could not set up its watch folder: its model files are missing or would not copy. Tell the user.",
  watch_no_program: "yt-dlp or ffmpeg is not installed on this Mac, so videos can't be watched. Tell the user to install them in Terminal: brew install yt-dlp ffmpeg.",
  watch_no_clone: "The service could not set up its watch folder: the disk of its data folder can't clone files (it isn't APFS). Tell the user.",
  // YouTube for the bridge (server/youtube.py): the service runs yt-dlp and fetches covers and storyboards itself.
  yt_bridge_off: "YouTube for Claude is turned off in the service settings ([youtube] bridge = false). Go on without the YouTube tools: shots_guide youtube tells the other ways.",
  yt_no_ytdlp: "yt-dlp is not installed on this Mac, so the service cannot reach YouTube. Go on without the YouTube tools and tell the user (brew install yt-dlp).",
  yt_robot: "YouTube asked to confirm it is not a robot, so the service stopped going there for 30 minutes. Do not retry and do not look for a way around it: go on without the YouTube tools and tell the user.",
  yt_paused: "YouTube asked to confirm it is not a robot, and the service is still keeping away from it. Do not retry and do not look for a way around it: go on without the YouTube tools.",
  // One limit for the whole service (server/youtube.py): another chat's searches or the stills of a
  // collection page may have used it up, so the refusal says so rather than blame this chat.
  yt_busy: "The service's limit of 60 YouTube calls in 10 minutes is used up. It is one limit for the whole service: every Claude chat and session " +
    "counts, and so do the stills of YouTube videos in collections. Go on with the other sources and come back to YouTube later.",
  yt_no_network: "The service cannot reach YouTube: no internet, or a firewall is holding yt-dlp. Go on without the YouTube tools and tell the user.",
  yt_timeout: "YouTube did not answer in time. A firewall app may be waiting for the user's answer about yt-dlp or Python: tell the user. Do not retry at once.",
  yt_outdated: "YouTube changed something this yt-dlp does not handle yet. The user can update yt-dlp in the Settings tab of Shot Library. Go on without the YouTube tools.",
  yt_bad_response: "YouTube sent an answer the service cannot read. Go on without it; one more try later is fine.",
  yt_failed: "The YouTube call did not work this time. One more try is fine; then go on without it.",
  yt_no_video: "YouTube does not give this video without signing in, or it is private, removed or not out yet. Pick another video.",
  // A typo in the id (say, a capital I for a small l): no advice to call again as it is.
  yt_not_found: "Video not found: YouTube has no video with this id. Check the id against the youtube_search line (I and l, O and 0 look alike); if it is exact, the video was removed. The same id will fail again.",
  yt_no_frames: "YouTube has no storyboard for this video, so there are no frames to show.",
  // youtube_frames with say: the service reads a video's captions from YouTube, 30 files in 10 minutes at most.
  yt_captions_busy: "The service's limit of 30 caption files in 10 minutes is used up. It is one limit for every Claude chat and session. " +
    "Use youtube_frames without say meanwhile; come back to say later.",
  yt_captions_failed: "YouTube did not give this video's captions to the service. Find the passage by its frames: call youtube_frames without say. " +
    "For 15 minutes say on this video gets the same answer.",
  // The caption file is fetched by the service's own Python, not by yt-dlp: a firewall can hold it alone, and search and frames still work.
  yt_captions_no_network: "The service's Python could not reach www.youtube.com for the captions: no internet, or a firewall such as LuLu keeps it from going there. " +
    "This affects say only: go on with youtube_search and youtube_frames without say, and tell the user.",
  yt_captions_timeout: "www.youtube.com did not send the captions in time. A firewall app may be waiting for the user's answer about the service's Python: tell the user. " +
    "This affects say only: go on with youtube_search and youtube_frames without say.",
  // YouTube refused the caption files of 3 videos in a row (403 or an empty file); only say rests.
  yt_captions_off: "YouTube refused caption files for several videos in a row, so the service turned say off for 30 minutes. " +
    "youtube_search and youtube_frames without say work as before: find passages by their frames.",
  // The tempo of a track (server/music.py): the service reads the file on this Mac, only from its [music] folders;
  // nothing goes online. Each text says what to do next.
  music_off: "Measuring music is turned off in the service settings ([music] enabled = false). Go on without the track's numbers and tell the user.",
  music_bad_path: "The service refused the path. Give the full path of the track file, such as ~/Music/brief/track.mp3, without \"..\"; a loop of links or a very long name is refused too.",
  music_not_allowed: "The service reads tracks only from the folders set in [music] folders of its settings (by default the Music folder, ~/Music); " +
    "hidden folders and links that lead outside are refused. Ask the user to put the file there, then call again with its new path.",
  music_bad_type: "This is not an audio or video file the service measures. It takes wav, aif, aiff, mp3, m4a, aac, flac, ogg, opus, mp4, mov and m4v: ask the user for the track in one of these.",
  music_not_found: "There is no file at this path. Check the folder and the exact file name with the user (spaces count), then call again.",
  music_no_access: "macOS did not let the service read this file. Ask the user to allow it in the macOS window that asks whether Python may access the Music folder, " +
    "or in System Settings, Privacy & Security, Files & Folders; then call again.",
  music_unreadable: "The service could not read this file. Ask the user to check that it opens in a player, then call again.",
  music_not_file: "This is a folder or a special file, not a track. Give the path of an audio or video file.",
  music_too_big: "The file is over 2 GB. Ask the user to export only the audio (WAV or MP3) into the Music folder and measure that.",
  music_too_long: "The track is 15 minutes or longer. Ask the user to cut out the part the video uses, under 15 minutes, into the Music folder and measure that.",
  music_too_short: "The track is shorter than 5 seconds, too short to find a tempo.",
  music_not_audio: "ffmpeg could not read sound from this file: it is not audio, it is damaged, or it has no sound track. Ask the user for another file of the track.",
  music_slow: "Reading the file took too long, so the service stopped. Ask the user to export only the audio (WAV or MP3) and measure that.",
  music_busy: "Another track is being measured right now. Call again in a few seconds.",
  music_no_ffmpeg: "ffmpeg is not installed on this Mac, so the service cannot measure the track. Tell the user to install it in Terminal (brew install ffmpeg), then call again.",
};
// The Download tab's codes (server/messages.py) as video_download hears them, from a request or from a failed download
// in the tab's history. What only the user can do (a folder, a cookie, an update) goes to the user.
export const DOWNLOAD_ERRORS = {
  dl_off: "The Download tab is turned off in the service's settings ([downloader] enabled = false), so nothing is downloaded. Tell the user.",
  dl_stopping: "The service is shutting down, so nothing was downloaded. Call again once it is running.",
  dl_no_ytdlp: "yt-dlp is not installed, so nothing is downloaded. Tell the user to install it in Terminal: brew install yt-dlp.",
  dl_no_ffmpeg: "ffmpeg is not installed, so the video cannot be put together. Tell the user to install it in Terminal: brew install ffmpeg.",
  dl_bad_link: "The service takes only an http:// or https:// page address without spaces, a login or a password. Give the video page's own link.",
  dl_odd_port: "The site serves this video through an unusual network port, which the downloader does not open, so nothing was downloaded. Tell the user.",
  dl_local_link: "This link leads to this computer or the local network: the Download tab works only with the internet.",
  dl_unsupported: "yt-dlp cannot download from this page. Give the video page's own link.",
  dl_unavailable: "The video is not available: removed, private, or it needs a sign-in. Nothing was downloaded.",
  dl_no_video_in_post: "The site showed no video in this post: it may play only for signed-in accounts. Nothing was downloaded.",
  dl_vimeo_signin: "Vimeo gives this video only after a sign-in, and no Vimeo cookie is set. Tell the user it downloads once they set their Vimeo cookie " +
    "in Terminal: uv run python -m tools.vimeo_cookie set. Never ask for the cookie in the chat.",
  dl_vimeo_cookie_expired: "Vimeo still asks for a sign-in with the user's Vimeo cookie: they may have signed out, or it expired. Tell them to set it again " +
    "in Terminal: uv run python -m tools.vimeo_cookie set.",
  dl_forbidden: "The site refused the download (403). One more try later is fine; else the user tries the link in the Download tab.",
  dl_drm: "The video is copy-protected (DRM): it cannot be downloaded.",
  dl_live: "This is a live stream: it can be downloaded only after it ends.",
  dl_password: "This video needs a password, and the service never enters one.",
  dl_no_network: "The service could not reach the site: no internet, or a firewall such as LuLu may be waiting for the user's answer about the service's Python. Tell the user.",
  dl_outdated: "yt-dlp seems too old for this site. Tell the user to update it in the Settings tab of Shot Library, then call again.",
  dl_rate_limited: "The site refuses this computer for now (429). Download nothing more from it for 15-30 minutes, and tell the user.",
  dl_robot: "The site asked to confirm it is not a robot. Do not retry and do not look for a way around it: go on without this video, and tell the user.",
  dl_certificate: "The site's security certificate did not pass the check on this Mac: a wrong date, or a VPN, antivirus or work network that inspects connections. Tell the user.",
  dl_site_down: "The site has a server error right now. One more try in a few minutes is fine.",
  dl_busy: "The service is checking other links right now. Call again in a few seconds.",
  dl_probe_expired: "The video's details are out of date. Call again.",
  dl_section_bad: "start and end must lie within the video, the end at least 1 s after the start.",
  dl_format: "The video gives nothing at this height or option. Try another height or preset.",
  dl_no_h264: "The video has no H.264 version: preset best converts it to H.264.",
  dl_no_h264_target: "Above 4K the service cannot convert to H.264: pick height 2160 or lower.",
  dl_too_big: "The file would be over the service's limit for one download. Take a part (start and end) or a lower height.",
  dl_no_space: "Not enough free space in the download folder. Tell the user; another folder of the Download tab may have room.",
  dl_queue_full: "The Download tab has 20 downloads waiting already. Wait for some to finish.",
  dl_folder_unknown: "The Download tab has no such folder. Ask the user to choose one there with Choose…, then call again.",
  dl_folder_missing: "The download folder is not there: its disk is disconnected or it was moved. Ask the user to connect it or choose another folder in the Download tab.",
  dl_folder_forbidden: "The service never downloads into the films or data folder. Ask the user to choose another folder in the Download tab.",
  dl_folder_readonly: "The download folder is not writable. Ask the user to choose another folder in the Download tab.",
  dl_too_long: "The download took longer than the service allows and was stopped. Take a part (start and end), or try later.",
  dl_stalled: "The download got stuck (nothing came in for minutes) and was stopped. One more try is fine.",
  dl_failed: "yt-dlp could not download the video. One more try is fine; if it fails again, tell the user to update yt-dlp in the Settings tab.",
  dl_convert_failed: "The video downloaded, but the conversion failed. Try preset edit, or tell the user.",
  dl_empty_file: "The site sent a file with no video (or no sound) in it, so it was not kept. A part near the end of a film may lie past the end of the site's copy: try a moment a little earlier.",
  dl_short_file: "The site sent a much shorter file than the part asked for, so it was not kept. A part near the end of a film may lie past the end of the site's copy: try a moment a little earlier.",
  dl_convert_format: "The video came in a file format the converter does not open. Try another preset or a lower height.",
  dl_probe_timeout: "The video downloaded, but checking the file took too long, so it was not kept. One more try is fine; if it fails again, tell the user.",
  dl_write_failed: "The file could not be written into the download folder: its disk may be disconnected. Tell the user.",
  dl_disk_full: "The disk of the download folder ran out of space during the download. Tell the user.",
  dl_interrupted: "The service was restarted before the download finished. Call again to start it over.",
  dl_name_taken: "The download folder has too many files with this name. Ask the user to choose another folder in the Download tab.",
  dl_pending_full: "The Download tab's list already holds 30 links from Claude. The user takes them in by opening the tab; add more after that.",
};
Object.assign(ERRORS, DOWNLOAD_ERRORS);
// Codes whose text on the service names a film: index.mjs adds film="…" from its own list.
export const FILM_CODES = new Set(["source_missing", "source_changed", "source_checking"]);
const CODE_RE = /^[a-z][a-z0-9_]{0,39}$/;

// bad_param: the service's text is written for the web page ("Invalid value for “hidden”. Fix it in
// the filters or in the URL", or "… in the request. Reload the page and try again" for a request body).
// The bridge reads only the quoted name, maps it to its own parameter and says what values fit;
// index.mjs puts it in the same words as a schema error. Advice meant for the page is cut off:
// Claude has no filters, URL or page to reload.
const PARAM_OF_LABEL = {
  "era on screen": "era", "film year": "year", years: "year", "film type": "type", genre: "kind", rights: "rights", resolution: "res",
  "shot in": "country",
  color: "color", "aspect ratio": "aspect", hidden: "no", only: "has", "shown first": "prefer", film: "film",
  "films to leave out": "not_film", "folders to leave out": "not_folder", "shots per film": "per_film", "min, s": "min", "max, s": "max", page: "page",
  "page size": "size", query: "q", "start offset": "start", "end offset": "end", "last shot of the range": "to", shot: "shot",
  say: "say", "more like this": "more", "less like this": "less",
};
const PARAM_ADVICE = {
  era: "decades such as 1960 or 1980", year: "a year or range: 1982, 1970-1989, -1960, 1990-",
  has: "each key in only one of has, no and prefer", no: "each key in only one of has, no and prefer",
  prefer: "each key in only one of has, no and prefer", film: "film ids from shots_films", not_film: "film ids from shots_films",
  not_folder: "folder names from shots_films, \"/\" for films outside folders", type: "film types from the head of shots_films",
  country: "two-letter country codes such as US or DE, mixed or unknown",
  say: "the words said in the video, letters or digits",
  more: "shot ids from sheets, 40 in more and less together", less: "shot ids from sheets, 40 in more and less together",
};
function badParam(theirs) {
  const m = /“([^”]{1,40})”/.exec(theirs || "");
  const param = m && PARAM_OF_LABEL[m[1].toLowerCase()];
  if (param) return `the service refused the value of ${param}${PARAM_ADVICE[param] ? ` (it takes ${PARAM_ADVICE[param]})` : ""}`;
  const text = String(theirs || "").replace(/\s*(Fix it in the filters or in the URL|Reload the page and try again)\.?\s*$/, "");
  return `the service refused a value${text ? `: ${field("service", text, 160)}` : ""}`;
}

// The ServiceError for an HTTP error answer: own text by code; the service's text only as a field.
// retryAfter: the Retry-After header, a number of seconds (busy, paused or down sources, music_busy), never text.
export function errorFromAnswer(status, j, retryAfter) {
  const code = j && typeof j.error === "string" && CODE_RE.test(j.error) ? j.error : "http";
  const theirs = j && typeof j.message === "string" ? j.message : "";
  let msg = ERRORS[code];
  const wait = /^[0-9]{1,4}$/.test(String(retryAfter ?? "")) ? Math.min(600, Math.max(1, Number(retryAfter))) : null;
  if (code === "mia_busy") msg = `${msg} Wait ${wait ?? 60} s before the next archive call.`;
  if (code === "ia_busy" || code === "ia_down") msg = `${msg} Wait ${wait ?? 60} s before the next search with source ia.`;
  if (code === "commons_busy" || code === "commons_down" || code === "commons_refused") msg = `${msg} Wait ${wait ?? 60} s before the next search with source commons.`;
  if (code === "nasa_busy" || code === "nasa_down" || code === "nasa_refused") msg = `${msg} Wait ${wait ?? 60} s before the next NASA call.`;
  if (code === "ia_frames_busy") msg = `${msg} Wait ${wait ?? 60} s.`;
  if (code === "vimeo_busy") msg = `${msg} Add it again in ${wait ?? 60} s.`;
  if (code === "vimeo_frames_busy") msg = `${msg} The next Vimeo sheet is free in about ${wait ?? 60} s.`;
  if (code === "vimeo_robot" && /^[0-9]{1,5}$/.test(String(retryAfter ?? ""))) msg = `${msg} About ${Math.min(60, Math.max(1, Math.ceil(Number(retryAfter) / 60)))} min left.`;
  // YouTube pauses are long (up to 30 minutes), so the header is read without the 10-minute cap above.
  if (code === "yt_busy" || code === "yt_captions_busy" || code === "yt_paused" || code === "yt_captions_off") {
    const s = /^[0-9]{1,5}$/.test(String(retryAfter ?? "")) ? Number(retryAfter) : null;
    // The limit: the service names the seconds until its nearest free call. A fixed "About 1 min left"
    // would get a batch sent a minute later refused again: one call comes back at a time, each
    // 10 minutes after it was made.
    // Without the header the wait is still bounded: the oldest call leaves the 10-minute window by then.
    if (code === "yt_busy" || code === "yt_captions_busy") {
      msg = s ? `${msg} The next call is free in ${Math.min(600, s)} s. Calls come back one at a time: send one then, not a batch.`
        : `${msg} Wait up to 10 minutes. Calls come back one at a time: send one then, not a batch.`;
    }
    else if (s) msg = `${msg} About ${Math.min(60, Math.max(1, Math.ceil(s / 60)))} min left.`;
  }
  if (code === "bad_param") return new ServiceError(badParam(theirs), { code, status });
  // The item stands under another caption (another line of the script) and is not moved to this one.
  // The caption and the place come from the service's text, the caption only as a field.
  if (code === "item_other_caption" || code === "link_other_caption") {
    const m = /under “([^”]{0,200})” at place ([0-9]{1,6})\./.exec(theirs);
    const where = m ? `in ${field("note", m[1], 120)} at place ${Number(m[2])}` : "in the collection under another caption";
    return new ServiceError(`already ${where}; pick another ${code === "item_other_caption" ? "shot" : "one"}, ` +
      "or the user moves it on the collection page", { code, status });
  }
  if (code === "yt_busy" || code === "yt_captions_busy" || code === "music_busy") {
    const s = /^[0-9]{1,5}$/.test(String(retryAfter ?? "")) ? Number(retryAfter) : null;
    return new ServiceError(msg, { code, status, retryAfter: s && s >= 1 ? s : null });
  }
  if (!msg) {
    msg = `The service refused the request (HTTP ${Number(status) || 0}${code !== "http" ? `, code ${code}` : ""}).` +
      `${theirs ? ` Its message: ${field("service", theirs, 160)}.` : ""}`;
  }
  const e = new ServiceError(msg, { code, status });
  // The shot the service did not find, when its text names one: only an id of the shot pattern, which the caller
  // checks against the ids it sent (more and less of shots_search).
  if (code === "shot_not_found") {
    const m = /\b([0-9a-f]{8}-[0-9]{1,7})\b/.exec(theirs);
    if (m) e.shot = m[1];
  }
  // The bridge checks every key of a board against the service's own list before sending, so a field
  // the service calls unknown means it was started before the bridge was updated: saveStory
  // in index.mjs then says OLDER_SERVICE.
  if (code === "story_bad" && /unknown field “/.test(theirs)) e.olderService = true;
  return e;
}

// How a user starts the service: opening Shot Library, or the same start from Terminal.
const START = "by opening Shot Library (or with uv run python -m tools.launcher start in the project folder)";
// A service that took the connection and then said nothing: a slow job or a stuck service.
const STUCK = "Call again in a minute; if it fails again, ask the user to quit Shot Library and open it again.";
function notRunning(origin) {
  return `Nothing accepts connections at ${origin} (connection refused): the Shot Library service is not running. Ask the user to start it ` +
    `${START}, then call the tool again.`;
}
// The service took the connection and dropped it before its answer (a reset): it is not "not running". A busy or
// restarting service looks like this.
function dropped(origin) {
  return `The service at ${origin} dropped the connection before answering (connection reset): it did not answer this time and may be busy or restarting. ${STUCK}`;
}
// The connection was neither accepted nor refused: on a Mac this is often a firewall (LuLu, Little
// Snitch) holding a new program's connection until someone answers its alert.
export function hangs(origin, seconds) {
  return `The connection to ${origin} hangs: it was neither accepted nor refused in ${seconds} s. A firewall such as LuLu or Little Snitch ` +
    "may be holding it: ask the user to answer its alert about Node and allow connections to 127.0.0.1, then call again. " +
    "With no alert on screen, ask the user to quit Shot Library and open it again.";
}

function notProved(origin) {
  return `The program at ${origin} did not prove it is the user's Shot Library service, so the bridge stopped before sending it anything from this chat. ` +
    "It may be a service that cannot read or make its key data/service.key (the service's log says why), or another program on that port. " +
    "Ask the user to quit Shot Library, open it again " +
    "and run sh mcp/setup.sh again in the project folder; if no Shot Library service should run there, " +
    "something else holds the port.";
}
export function relayed(origin, port, other) {
  return `The answer at ${origin} came from the user's Shot Library service on port ${other}: another program on port ${port} passes the bridge's requests on to it, ` +
    "so the bridge stopped before sending it anything from this chat. " +
    `Ask the user to check what runs on port ${port}. If the service is meant to run on port ${other}, run sh mcp/setup.sh --url http://127.0.0.1:${other} in the project folder.`;
}
export function noKey(file) {
  return `The bridge settings (${file}) have no service key, so the bridge cannot tell the user's Shot Library service from another program on its port, and it sends nothing. ` +
    `Ask the user to start the service once ${START}, ` +
    "then run sh mcp/setup.sh in the project folder: it copies the key into the settings.";
}
function notOurs(origin) {
  return `The program at ${origin} is not the user's Shot Library service, or the service has a new key; the bridge stopped before sending it anything from this chat. ` +
    "Ask the user to check what runs on this port. If it is their service, run sh mcp/setup.sh again in the project folder.";
}

// Path builder: fixed prefix, every value encoded. Never takes a path from outside.
export function apiPath(prefix, query = {}) {
  if (!/^\/(api|media)\/[A-Za-z0-9/_.:-]*$/.test(prefix) || prefix.includes("..")) {
    throw new ServiceError(`internal: bad path ${prefix}`);
  }
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null || v === "") continue;
    for (const x of Array.isArray(v) ? v : [v]) qs.append(k, String(x));
  }
  const s = qs.toString();
  return s ? `${prefix}?${s}` : prefix;
}

function target(origin) {
  const u = new URL(origin);
  // localhost may resolve to ::1, where the service does not listen: connect to 127.0.0.1, keep the Host name.
  return { host: "127.0.0.1", port: Number(u.port) || 80, hostHeader: u.host };
}

// One request. onBody gets the response stream once status and type are checked. timeoutMs is
// the longest silence; deadlineMs (default: timeoutMs) the longest time for the whole request,
// body included, so a service that drips a byte at a time cannot hold a call forever.
function request(origin, method, pathAndQuery, { body = null, timeoutMs = 30000, deadlineMs = timeoutMs, accept, onBody }) {
  const t = target(origin);
  return new Promise((resolve, reject) => {
    let settled = false;
    let res = null;
    const finish = (fn, v) => { if (!settled) { settled = true; clearTimeout(deadline); fn(v); } };
    // ECONNRESET in the middle of an answer: the service stopped or restarted.
    const fail = (e) => finish(reject, e instanceof ServiceError || !["ECONNRESET", "EPIPE"].includes(e && e.code) ? e
      : new ServiceError(dropped(origin), { code: "dropped" }));
    // Was the connection accepted? A timeout before that is a hanging connection, not a slow service.
    let connected = false;
    const t0 = Date.now();
    const hung = (ms) => new ServiceError(hangs(origin, Math.max(1, Math.round(ms / 1000))), { code: "hangs" });
    const deadline = setTimeout(() => {
      const e = !connected ? hung(deadlineMs)
        : new ServiceError(`The service did not finish within ${Math.round(deadlineMs / 1000)} s; the request was stopped. ${STUCK}`, { code: "timeout" });
      fail(e);
      if (res) res.destroy(e);
      req.destroy(e);
    }, deadlineMs);
    // X-Shot-Library-Bridge: the service's YouTube addresses for the bridge answer only a request
    // that carries it and has no Origin or Sec-Fetch-Site (server/app.py, not_from_page). A page's
    // <img> or plain request cannot set a header of its own. It is a mark, not a secret.
    const headers = { Host: t.hostHeader, "User-Agent": "shot-library-bridge", "X-Shot-Library-Bridge": "1" };
    let payload = null;
    if (body !== null) {
      payload = Buffer.from(JSON.stringify(body));
      headers["Content-Type"] = "application/json";
      headers["Content-Length"] = payload.length;
    }
    const req = http.request({ host: t.host, port: t.port, method, path: pathAndQuery, headers, agent, timeout: timeoutMs }, (r) => {
      res = r;
      const status = res.statusCode || 0;
      const type = String(res.headers["content-type"] || "");
      if (status >= 300 && status < 400) {
        res.resume();
        fail(new ServiceError(`The service answered with a redirect (${status}); the bridge does not follow redirects.`, { status }));
        return;
      }
      if (status >= 400) {
        readAll(res, 64 * 1024).then((buf) => {
          let j = null;
          try { j = JSON.parse(buf.toString("utf8")); } catch { /* not JSON */ }
          fail(errorFromAnswer(status, j, res.headers["retry-after"]));
        }, fail);
        return;
      }
      if (accept && !type.startsWith(accept)) {
        res.resume();
        fail(new ServiceError(`The service answered with ${field("type", type || "no type", 60)} instead of ${accept}.`, { status }));
        return;
      }
      onBody(res).then((v) => finish(resolve, v), fail);
    });
    req.on("socket", (sock) => {
      if (!sock.connecting) connected = true;
      else sock.once("connect", () => { connected = true; });
    });
    req.on("timeout", () => req.destroy(!connected ? hung(timeoutMs) : new ServiceError(
      `The service accepted the connection but did not answer within ${Math.round(timeoutMs / 1000)} s: it may be busy or stuck. ${STUCK}`, { code: "timeout" })));
    req.on("error", (e) => {
      if (e instanceof ServiceError) fail(e);
      // macOS itself gives up on a connection nobody accepts (connect ETIMEDOUT): it hung, as above.
      else if (e.code === "ETIMEDOUT" && !connected) fail(hung(Date.now() - t0));
      else if (["ECONNREFUSED", "EHOSTUNREACH", "EADDRNOTAVAIL"].includes(e.code)) {
        fail(new ServiceError(notRunning(origin), { code: "not_running" }));
      } else if (["ECONNRESET", "EPIPE"].includes(e.code)) fail(e);
      else fail(new ServiceError(`Request to the service failed: ${field("error", e.message, 120)}`));
    });
    if (payload) req.write(payload);
    req.end();
  });
}

function readAll(stream, maxBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let n = 0;
    stream.on("data", (c) => {
      n += c.length;
      if (n > maxBytes) {
        stream.destroy();
        reject(new ServiceError(`The service answer is larger than ${Math.round(maxBytes / 1024)} KB; refused.`));
        return;
      }
      chunks.push(c);
    });
    stream.on("end", () => resolve(Buffer.concat(chunks)));
    stream.on("error", reject);
  });
}

export function createApi(origin) {
  return {
    origin,
    async json(method, pathAndQuery, { body = null, timeoutMs = 30000, maxBytes = 4 * 1024 * 1024 } = {}) {
      const buf = await request(origin, method, pathAndQuery, {
        body, timeoutMs, accept: "application/json", onBody: (res) => readAll(res, maxBytes),
      });
      try {
        return JSON.parse(buf.toString("utf8"));
      } catch {
        throw new ServiceError("The service answered with broken JSON.");
      }
    },
    get(pathAndQuery, opts) { return this.json("GET", pathAndQuery, opts); },
    post(pathAndQuery, body = null, opts = {}) { return this.json("POST", pathAndQuery, { ...opts, body }); },
    // To mark an item picked (Pick on the collection page): PUT /api/boards/{id}/picks/{item|link}/{n}, no body. And
    // to give a photo card without a picture another page of the same photo: PUT
    // /api/boards/{id}/links/{n}/photo with {url, title}; the card keeps its place, caption and mark.
    put(pathAndQuery, body = null, opts = {}) { return this.json("PUT", pathAndQuery, { ...opts, body }); },
    // To take the mark Pick off one item: the only DELETE the bridge sends, so its path is built here. Removing an
    // item or a collection is the user's, on the page.
    unpick(board, src, n) {
      if (!["item", "link"].includes(src) || !/^[0-9]{1,18}$/.test(String(n))) throw new ServiceError("internal: bad pick");
      return this.json("DELETE", apiPath(`/api/boards/${board}/picks/${src}/${n}`));
    },
    // The Storyboard's texts (PATCH /api/boards/{id}/storyboard with the board as JSON: given fields replace, the rest
    // stay) and one card by its number: its caption ({note}) or a video's moment ({t, end}).
    patch(pathAndQuery, body, opts = {}) { return this.json("PATCH", pathAndQuery, { ...opts, body }); },
    // A contact sheet, how many of its cells the service could not fill (X-Sheet-Missing, archive sheets) and, when
    // the service reordered the cells (X-Sheet-Order, an archive sheet with dark_last), the new order as places in
    // the asked list from 1; null when it did not.
    async sheet(pathAndQuery, { maxBytes = 2 * 1024 * 1024, timeoutMs = 30000 } = {}) {
      let missing = 0;
      let order = null;
      const buf = await request(origin, "GET", pathAndQuery, {
        timeoutMs, accept: "image/jpeg",
        onBody: (res) => {
          const m = String(res.headers["x-sheet-missing"] || "");
          missing = /^[0-9]{1,2}$/.test(m) ? Number(m) : 0;
          const o = String(res.headers["x-sheet-order"] || "");
          order = /^[0-9]{1,2}(,[0-9]{1,2}){0,47}$/.test(o) ? o.split(",").map(Number) : null;
          return readAll(res, maxBytes);
        },
      });
      if (buf.length < 4 || buf[0] !== 0xff || buf[1] !== 0xd8) throw new ServiceError("The contact sheet is not a JPEG image.");
      return { buf, missing, order };
    },
    // The real frames of a collection's video cards, links being their numbers. The service waits for the missing ones
    // up to 40 s, so the request may take longer than others. Resolves { buf, shown, loading, failed, retry, paused }:
    // the contact sheet of the frames that are ready, null when none is, and which cards are on it (shown, in cell
    // order), still loading or failed, the seconds until a loading one may be taken, and the minutes left of a site's
    // pause after a robot check. With a sheet that comes in the X-Stills header, without one as the JSON answer.
    async stills(board, links) {
      let head = null;
      const buf = await request(origin, "GET", apiPath(`/api/boards/${board}/stills`, { links: links.join(",") }), {
        timeoutMs: 58000,
        onBody: (res) => {
          if (String(res.headers["content-type"] || "").startsWith("image/jpeg")) head = String(res.headers["x-stills"] || "");
          return readAll(res, 2 * 1024 * 1024);
        },
      });
      let j = null;
      try { j = JSON.parse(head ?? buf.toString("utf8")); } catch { /* refused below */ }
      const ids = (v) => (Array.isArray(v) ? v.filter((x) => links.includes(x)) : []);
      const whole = (v, max) => (Number.isFinite(v) && v > 0 ? Math.min(max, Math.ceil(v)) : 0);
      if (!j || typeof j !== "object" || (head !== null && (buf.length < 4 || buf[0] !== 0xff || buf[1] !== 0xd8 || !ids(j.shown).length))) {
        throw new ServiceError("The service sent frames the bridge cannot read.");
      }
      const paused = j.paused && typeof j.paused === "object" ? j.paused : {};
      return { buf: head === null ? null : buf, shown: head === null ? [] : ids(j.shown), loading: ids(j.loading), failed: ids(j.failed),
        retry: whole(j.retry, 3600), paused: { youtube: whole(paused.youtube, 60), vimeo: whole(paused.vimeo, 60) } };
    },
    // Is the program on the port the user's service, answering on this very port? It must sign a
    // fresh random number together with the port it listens on, HMAC-SHA256 under the service key
    // (server/identity.py, port_proof); the bridge checks it against the port it connected to. A
    // program that passes the number on to the service on another port gets a signature of that
    // other port, so it is caught. The key itself never travels. Resolves the
    // health answer; throws ServiceError not_ours / relayed / no_proof otherwise.
    async verify(key) {
      const nonce = crypto.randomBytes(16).toString("hex");
      let h;
      try {
        h = await this.get(apiPath("/api/health", { nonce }), { timeoutMs: 10000 });
      } catch (e) {
        // Not an answer of the service at all (a web page, another protocol): another program holds the port.
        if (["service", "http"].includes(e.code) && e.status < 500) throw new ServiceError(notProved(origin), { code: "no_proof" });
        throw e;
      }
      const hex = (v) => (typeof v === "string" && /^[0-9a-f]{64}$/.test(v) ? Buffer.from(v, "hex") : null);
      const sign = (text) => crypto.createHmac("sha256", Buffer.from(key, "hex")).update(text).digest();
      const port = target(origin).port;
      const signed = hex(h && h.port_proof);
      if (signed) {
        if (crypto.timingSafeEqual(signed, sign(`shot-library-health-port:${port}:${nonce}`))) return h;
        const other = h && Number.isInteger(h.port) && h.port > 0 && h.port < 65536 && h.port !== port ? h.port : null;
        if (other && crypto.timingSafeEqual(signed, sign(`shot-library-health-port:${other}:${nonce}`))) {
          throw new ServiceError(relayed(origin, port, other), { code: "relayed" });
        }
        throw new ServiceError(notOurs(origin), { code: "not_ours" });
      }
      throw new ServiceError(notProved(origin), { code: "no_proof" });
    },
    // Streams a file into `out` (a writable stream). Resolves { bytes, sha256, declared }. Fails when
    // the body is longer than maxBytes or than its Content-Length, or does not end by deadlineMs.
    // expectBytes: the size the service announced before; a Content-Length that differs stops at once.
    download(pathAndQuery, out, { maxBytes, expectBytes = null, accept, timeoutMs = 120000, deadlineMs = timeoutMs }) {
      return request(origin, "GET", pathAndQuery, {
        timeoutMs, deadlineMs, accept,
        onBody: (res) => new Promise((resolve, reject) => {
          const declared = Number(res.headers["content-length"]);
          if (expectBytes !== null && Number.isFinite(declared) && declared !== expectBytes) {
            res.destroy();
            reject(new ServiceError(`The service announced ${expectBytes} bytes but sends ${declared}; nothing was kept.`));
            return;
          }
          if (Number.isFinite(declared) && declared > maxBytes) {
            res.destroy();
            reject(new ServiceError(`The file is ${Math.round(declared / 1e6)} MB, more than the ${Math.round(maxBytes / 1e6)} MB limit.`));
            return;
          }
          const h = crypto.createHash("sha256");
          let bytes = 0;
          let failed = false;
          const fail = (e) => { if (!failed) { failed = true; res.destroy(); reject(e); } };
          res.on("data", (c) => {
            bytes += c.length;
            if (bytes > maxBytes) { fail(new ServiceError("The file is larger than the limit; download stopped.")); return; }
            if (Number.isFinite(declared) && bytes > declared) { fail(new ServiceError("The service sent more than it announced; download stopped.")); return; }
            h.update(c);
            if (!out.write(c)) { res.pause(); out.once("drain", () => res.resume()); }
          });
          res.on("error", fail);
          out.on("error", fail);
          res.on("aborted", () => fail(new ServiceError("The service broke the connection during the download.")));
          res.on("end", () => {
            if (failed) return;
            if (Number.isFinite(declared) && bytes !== declared) { fail(new ServiceError("The download ended before the whole file arrived.")); return; }
            out.end(() => resolve({ bytes, sha256: h.digest("hex"), declared: Number.isFinite(declared) ? declared : null }));
          });
        }),
      });
    },
  };
}
