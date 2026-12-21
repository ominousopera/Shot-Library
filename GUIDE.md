# User guide

What the [README](README.md) leaves out. A film here is any video in your films folder: a feature, a raw take, an interview, B-roll.

**With Claude you don't need the commands on this page.** Open the `shot-library` folder in the Code tab and ask in your own words: "process my new films", "recognize the speech", "install the buttons for Premiere Pro", "update Shot Library", "something broke, check it". The Settings tab has buttons for the everyday jobs. A command on this page runs in Terminal, in that folder.

- Set up: [What your Mac needs](#what-your-mac-needs) · [Processing films](#processing-films) · [Search model](#search-model) · [Speech](#speech-optional) · [Shot descriptions](#shot-descriptions-optional) · [The AE and PR buttons](#the-ae-and-pr-buttons)
- Use: [Tips for each tab](#tips-for-each-tab) · [Where to find footage](#where-to-find-footage) · [Limits](#limits)
- Keep it working: [Updates](#updates) · [If something breaks](#if-something-breaks) · [Uninstall](#uninstall)
- Other pages: [External drive, the program and backups](docs/disk-and-start.md) · [The Claude bridge](mcp/README.md) · [What goes online](SECURITY.md#what-goes-online)

## What your Mac needs

- Memory: 16 GB or more. Processing takes up to about 12 GB, the service about 1.5 GB.
- Disk: 8.1 GB for the models (about 11 GB free while they install), 1.6 GB for Python packages, about 6 MB per minute of video for the library and up to 20 GB for the cache of downloaded shots. Processing also keeps 30 GB free and stops below that.
- Time: about 15 to 30 minutes per hour of video on a recent high-end MacBook Pro (short clips take longer), longer on slower Macs.

A firewall such as LuLu asks the first time each program goes online. Until you answer, the program waits and seems to hang.

## Processing films

Put the videos into the films folder or into folders inside it, up to six levels down. Any file names work. Then press Process next to New films in the Settings tab and keep the lid open: closing it puts the Mac to sleep. Files changed in the last 15 minutes wait for the next time, since they may still be copying. If the films are on an external drive, macOS asks for access: press Allow.

In Terminal, the first command lists the videos and the second processes them:

```bash
uv run python -m pipeline catalog
caffeinate -i uv run python -m pipeline.guard -- uv run python -m pipeline all
```

The guard stops the run before the Mac runs out of memory or disk, and the same command goes on from there. To process one video, add `--only` and its short hash from the first command, such as `1a2b3c4d`. Afterwards quit Shot Library and open it again, so it loads the new shots.

You can correct titles, years, directors and rights in `films.csv`, then run `all` again, quit Shot Library and open it again. For three more columns, quitting and opening it again is enough: `country` (such as `US`), `mixed` (`yes` if the video mixes footage from different years) and `type` (any words, such as `music video`).

## Search model

Search uses SigLIP 2 So400m. The smaller Base model finds worse matches, but needs 6 GB less disk space and about 5 GB of memory for processing. To use it, add to the end of `settings.local.toml`:

```toml
[model]
name = "siglip2-base-256"
```

Do this before you install the models, and only Base is downloaded (1.5 GB). On a processed library, run `pipeline all` again, then quit Shot Library and open it again. To go back, delete the two lines and do the same; if So400m was never installed, run `tools.models` and `pipeline all` first.

## Speech (optional)

Search for words people say in your films and cut the phrase with its sound. Recognition runs on your Mac and takes about 2 minutes per hour of video on a recent high-end MacBook Pro. Connect the films drive and press Recognize in the Settings tab, or in Terminal:

```bash
brew install whisper-cpp
uv run python -m tools.models speech
caffeinate -i uv run python -m pipeline.guard -- uv run python -m pipeline speech
```

The model is a 1.6 GB download. After the commands, quit Shot Library and open it again. New films need this step too.

## Shot descriptions (optional)

A model on your Mac writes one line about what happens in each shot. Search uses these words, and Claude reads them when it picks shots. The model is sometimes wrong, so trust the picture. Press Describe in the Settings tab, or in Terminal:

```bash
uv run python -m tools.models captions
caffeinate -i uv run python -m pipeline.guard -- uv run python -m pipeline captions
```

The model is a 9.3 GB download and takes 3 GB afterwards, with about 13.5 GB free while it installs. Describing takes about 0.8 seconds a shot on a recent MacBook Pro and up to about 6.5 GB of memory, so don't run it together with `speech`. After the commands, quit Shot Library and open it again. New films need this step too.

## The AE and PR buttons

The buttons work in After Effects and Premiere Pro 2025 (version 25.0) or newer, through an extension:

```bash
uv run python -m tools.hosts install
```

Restart After Effects and Premiere Pro, then open Window > Extensions > Shot Library in each and leave the panel open: the buttons work only while it is.

The shot's file is saved in a `Shot Library` folder next to your project, or in the last folder of the Download tab if the project isn't saved yet.

In After Effects the clip goes on a new top layer, and one undo takes it back. Premiere Pro gets only the picture, on the first free video track above the clips at the playhead, and undo takes a few steps there.

The extension never saves, opens or closes your project, deletes nothing and doesn't go online.

Adobe hasn't signed this panel, so the command turns on Adobe's `PlayerDebugMode` setting. With it, the apps load any unsigned panel. `uv run python -m tools.hosts uninstall` removes the extension and puts the setting back, unless another unsigned panel may need it.

## Tips for each tab

### Search

<p align="center">
  <img src="docs/images/search.webp" alt="Search results for crowd on a city street, with the filters panel open" width="100%">
</p>

- In the Film filter, a check box is on for every folder and film the search looks in. Clear one to leave it out, or click a film's name to search that film alone.
- To bring back a shot you hid, click the crossed-out eye in the search box and press Unhide shot.
- If you've recognized speech, type two or more words, and Said in your films shows where people say them.
- On the shot page, shift-click the film strip to select several shots and download them as one file.
- Make your own list of Themes: see the top of [`rules/themes.md`](rules/themes.md).

### Films

<p align="center">
  <img src="docs/images/films.webp" alt="The Films tab: the Film title box and cards with a cover, title, year, length and number of shots" width="100%">
</p>

Type part of a title to find a film. Its card opens all of its shots in order.

### Collections and storyboard

The ZIP holds files only for your own shots; `list.txt` in it lists everything else in the collection.

You can build a storyboard without Claude. Open a collection, switch it to **Storyboard**, paste your script and press **Make storyboard**:

- Each row of the script becomes a line. Empty rows are skipped.
- A row that starts with `#` starts a part. So does a heading such as `PART 1`, `ACT II` or `SCENE 3: The bridge`.
- A time at the start of a row (`0:14`, `0:14-0:20` or `00:00:14`) becomes the time of the line or part. A time alone on its row goes to the next line.

Point at a line to move or delete it, or to add a line or a part below it. Drag a card to another line, or press the list button on the card and choose the line there. After you add a shot to the collection from the search results, click the check mark on its card and choose the line from the list under the collection's name. Shots of a deleted line stay in the collection under **Not in a line**. **Undo** at the bottom of the page takes back the last step.

To put your studio on the storyboard, add this to `settings.local.toml`, then quit Shot Library and open it again:

```toml
[storyboard]
studio = "Your Studio"
logo = "/path/to/logo.svg"
font = "Your Font"
```

In the logo file, convert text to outlines first.

### Download

<p align="center">
  <img src="docs/images/download.webp" alt="The Download tab: the box for links and the line about rights" width="100%">
</p>

The tab saves your own uploads, videos you have permission to use and films from free archives. Choose For editing (H.264 in MP4) or Best quality, and a section if you need only part of the video.

Videos with copy protection (DRM) can't be downloaded. The downloader signs in only to Vimeo, if you've set [your Vimeo cookie](SECURITY.md#what-goes-online), so private, members-only and age-restricted videos on other sites don't download.

If you don't need the tab, add this to `settings.local.toml`, then quit Shot Library and open it again:

```toml
[downloader]
enabled = false
```

## Where to find footage

What you may do with a find depends on who owns it. Shot Library doesn't check that, so check it yourself before you use a shot.

| Where | Good for | Using it in your video |
|---|---|---|
| Your own shoots | Raw takes, interviews, B-roll | It's yours. For a client's material, your contract decides |
| [Moving Image Archive](https://movingimagearchive.com) | Old films, mostly from the US, already cut into shots, in the Archives tab | The archive lists them as public domain |
| [Internet Archive](https://archive.org), with the [Prelinger Archives](https://archive.org/details/prelinger) | Old ads, industrial, educational and amateur films | Each item's page states its rights |
| [NASA Image and Video Library](https://images.nasa.gov) | Space, rockets, aviation and views from orbit | Generally not copyrighted in the US, but NASA's logo has rules of its own |
| [Wikimedia Commons](https://commons.wikimedia.org) | Photos and some video | Each file names its license. Some ask for credit |
| [Artlist](https://artlist.io), [Artgrid](https://artgrid.io) and other stock sites | Modern footage shot for editing | You pay, often by subscription, and get a license. Your plan's license says which projects it covers |
| [YouTube](https://www.youtube.com), [Vimeo](https://vimeo.com) | Events, places, documentaries, ads, directors' films | The video belongs to its author. Ask for permission, unless its page gives a license |
| [ShotDeck](https://shotdeck.com), [Flim](https://app.flim.ai), [Frame Set](https://frameset.app), [Clip.cafe](https://clip.cafe) | Finding the film, ad or music video a shot comes from | For reference. To use the shot, get the rights from whoever made it or holds them |
| [Pinterest](https://www.pinterest.com), [Cosmos](https://www.cosmos.so) | Mood boards | For reference. Find the original and who made it first |

Say you need a runner at dawn. ShotDeck finds one in a sneaker ad and names the ad. Look up the original on Vimeo or YouTube, and you have a reference and know whom to ask for the rights.

A film that is public domain in the US may not be elsewhere, and a clip can contain music, a logo or a person with rights of their own. YouTube's and Vimeo's terms limit downloading, even of footage you have the right to use.

## Limits

The main ones are in the [README](README.md#known-limits). A few more:

- A downloaded shot's timecode counts from the start of the video file. The camera's own timecode isn't used.
- A link to a shot works until the search index is rebuilt. Collections and hidden shots survive a rebuild.
- Recognized speech gets rare words and names wrong now and then. Check the edges of a phrase you cut.
- Some photo sites refuse the service, and their cards in collections stay text.

## Updates

When a newer version is out, the Settings tab gets an orange dot and lists what changed. Press Update there. It gets the newest version, restarts Shot Library and updates the Claude bridge and the extension if they are installed. You can also ask Claude "update Shot Library", or run `uv run python -m tools.launcher update`.

Don't change the code of the copy you use: the change gets in the way of updates. To adapt Shot Library, work in a fork of your own.

## If something breaks

Press Check in the Settings tab, or run `uv run python -m tools.doctor` if Shot Library doesn't start. It goes through the whole setup and says what to fix. Other things to try:

- If Shot Library doesn't start after an update, run `uv run python -m tools.launcher update` in its folder: that brings the fix if one is out. If not, go back to the version you had before the update: `git checkout HEAD@{1}`, then `uv sync --locked`. Once the fix is out, run `git switch main`, then the same update command.
- If YouTube or another site stopped downloading, press Check for updates next to the downloader in the Settings tab, then Update. If the message says the site refused access (error 403), an update may not help: some sites block download programs.
- If a program seems to hang, a firewall such as LuLu is probably waiting for your answer. After `brew upgrade` it asks again, since the updated ffmpeg is a new program to it: without an answer, frames and parts of online videos stop coming.
- If a message isn't clear, look it up in [What the messages mean](docs/disk-and-start.md#6-what-the-messages-mean).

If that doesn't help, open an Issue with the check's output and the newest logs from the `logs` folder in your data folder. Anyone can read an Issue, and logs contain the names of your films and folders, so remove what you don't want to show. Report security problems privately: [`SECURITY.md`](SECURITY.md).

## Uninstall

With Claude: ask "uninstall Shot Library". Without it, in this folder, in this order:

1. Quit Shot Library with Cmd+Q. Then run `uv run python -m tools.launcher stop` (in case the service was started another way) and `uv run python -m tools.launcher autostart off`. If you added Shot Library to Login Items in System Settings yourself, remove it there.
2. If you installed the AE and PR buttons: `uv run python -m tools.hosts uninstall`. If you set a Vimeo cookie: `uv run python -m tools.vimeo_cookie remove`.
3. If you installed the Claude bridge: `sh mcp/setup.sh --uninstall --purge`, then quit Claude with Cmd+Q and open it again.
4. Look at `films_dir` (your videos) and `data_dir` (the library) in `settings.local.toml`. A line that isn't there means the folder is inside this one: `films` or `data`. If your videos are inside this folder or the data folder, move them out now. To keep your collections, [back them up](docs/disk-and-start.md#5-back-up-restore-and-clear-the-library) first.
5. Take Shot Library out of the Dock, move this folder and the data folder to the Trash and empty it.

Your videos elsewhere and the shots you downloaded stay. The Homebrew tools stay too; remove the ones you don't use with `brew uninstall`. `uv cache clean` frees another 1.6 GB; it clears uv's cache for all your projects.
