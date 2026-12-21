<h1 align="center">Shot Library</h1>

<p align="center">
  <b>Paste a script and get shots for every line.</b><br>
  Claude searches your own footage, film archives, YouTube, Vimeo and the stock sites you use.
</p>

<p align="center">
  Free and open source &middot; for Macs with Apple silicon
</p>

<p align="center">
  <a href="#install"><img src="docs/images/install.svg" alt="Install on your Mac" height="60"></a>
</p>

<p align="center">
Version 1.0.0
  &middot; <a href="GUIDE.md">User guide</a>
  &middot; <a href="SECURITY.md#what-goes-online">What goes online</a>
  &middot; <a href="CHANGELOG.md">Changelog</a>
</p>

<p align="center">
  <img src="docs/images/collection.webp" alt="Three lines of a script on the left and, next to each, the row of shots picked for it in a collection" width="100%">
</p>

<p align="center">
  <sub>Claude sets Shot Library up and picks shots for a script. Search, collections and downloads also work in the browser on their own.</sub>
</p>

## Why editors use it

You remember the shot, but not which drive it's on. Or the script says "the city wakes up" and you need ten options by tonight. Shot Library cuts every video in a folder into single shots and finds them by what's in the frame. It works with any footage: your own shoots, raw takes, interviews, B-roll, public-domain films.

- Give Claude the whole script. It searches your library, Moving Image Archive, Internet Archive, NASA, Wikimedia Commons, YouTube and Vimeo, and fills a collection with options for every line. With your yes, it also looks through Artlist, Artgrid, ShotDeck, Pinterest and Cosmos in your own Chrome, through the [Claude in Chrome extension](mcp/README.md#stock-sites-and-shotdeck). [Where Claude looks](mcp/README.md#where-claude-looks).
- Or search yourself. The shot may be somewhere in a three-hour film or in hundreds of hours of footage. Type "hands at a sewing machine" and the matching shots from all your videos come up in seconds, without logging or tagging anything first.
- Take only the piece you need. Press **PR** or **AE** and the shot lands at the playhead in Adobe Premiere Pro or Adobe After Effects. You can also download it as a MOV that starts and ends on the shot's frames, without opening the film in an editor.

### Why not just ask Claude?

Claude on its own finds links across the web, and for a few clips that may be all you need. With Shot Library it can also search your own footage and look at frames from inside the videos, and the picks stay on a page you can open later.

| | Claude on its own | Claude with Shot Library |
|---|---|---|
| A shot in a long film or a big archive of your own | Claude judges by file names, or goes through the videos again in every chat | Claude searches by what's in the frame and gets matches from every processed video in seconds |
| Videos on the web | Claude judges by titles and descriptions, unless it sets up its own tools to look inside | Claude sees frames with exact times before it picks |
| What you get | Links and timecodes in the chat | A page with shots, videos and photos under every line |
| Getting a shot out | Open or download the whole video, find the moment, cut it | Press PR or AE, and the piece you need is in your project |
| Showing the picks | Paste screenshots into a deck | A storyboard page or a file for Figma |

Shot Library never changes your original files.

## What you may use in a video

Shot Library finds footage but doesn't check whether you may use it. That part is yours.

- In a finished video, use what you shot, stock you have a license for, and archive films whose page says they are free to use.
- Videos on YouTube and Vimeo belong to whoever made them. Use them as references, and ask the author before one goes into your video, unless its page gives a license. Both sites' terms also limit downloading.
- Claude downloads a video only after your yes. Videos with DRM can't be downloaded.

The User guide lists [what each source allows](GUIDE.md#where-to-find-footage).

## What it does

The screenshots show a small demo library of public-domain films. The interface calls every video a film.

### Search

<p align="center">
  <img src="docs/images/hero.webp" alt="Search results for aerial view of a city: a grid of shots from several films" width="100%">
</p>

- Describe the shot in English. The best matches from all your videos come first, and hovering over a shot plays it.
- **Filters** narrow the grid by color, era, length, people, interior or exterior, and film. They can also leave out dialogue and burned-in subtitles.
- **Themes** has ready-made searches for common scenes.
- Clips from [Moving Image Archive](https://movingimagearchive.com), which lists them as public domain, show under your own results.

### Shot page

<p align="center">
  <img src="docs/images/shot-page.webp" alt="The shot page: the player, In and Out controls, the film strip and the Download shot button" width="100%">
</p>

- The player shows the original file. Move In and Out by a frame or a second, or select a run of shots on the film strip.
- **Download shot** gives a MOV (H.264), cut to the frame. Leave out the sound, add 1 s handles or make a fast copy without re-encoding.
- **Similar** finds shots that look like this one. **Hide shot** takes a badly cut one out of the results.

### Collections and storyboard

<p align="center">
  <img src="docs/images/storyboard.webp" alt="The storyboard view: a part with its mood, a line of voice-over and its footage list" width="100%">
</p>

- Shots picked for one line of a script stand together under that line.
- **Download collection** gives a ZIP of your shots, numbered in order, with a list of timecodes and rights.
- **Storyboard** turns the collection into a board for a client. Claude fills it in, or you paste your script and drag the shots to its lines. **Export for Figma** opens the board there as layers.

### After Effects and Premiere Pro

**AE** and **PR** put a shot, a video or a photo at the playhead of the open composition or sequence. **Picked → AE / PR** does it for all the picked cards, one after another. The file is saved next to your project. In Premiere Pro only the picture is placed, without the sound. A YouTube or Vimeo video placed this way is for the rough cut: [get permission](#what-you-may-use-in-a-video) before it stays in the finished one.

### Archives and Download

**Archives** searches Moving Image Archive on its own.

**Download** is optional, and the rest works without it. It's for your own uploads, videos you have permission to use and films from free archives: paste links from YouTube, Vimeo, archive.org or another site. It doesn't check rights, so download only what you [have the right to use](#what-you-may-use-in-a-video). You can [turn the tab off](GUIDE.md#download).

Download shot and Download collection save to your browser's Downloads folder, shots Claude saves go to `~/Movies/Shot Library`, and the Download tab saves to the folder you choose there the first time. The User guide lists [where to find footage](GUIDE.md#where-to-find-footage) and what each place lets you do with it.

### Claude

<p align="center">
  <img src="docs/images/claude-chat.webp" alt="An example chat with Claude: a five-line script goes in, Claude looks through twelve numbered shots of hands at work and answers with a collection of 22 shots" width="100%">
  <br><sub>An example chat</sub>
</p>

- Type `/shot-library-picker` in the Code tab of the Claude app, or paste the script into a chat. Claude reads all of it, looks through sheets of numbered frames and sends you a link to the collection.
- Claude downloads a video only when you ask. To find exact cuts it can also download videos to your Mac, look through them and delete them, after your yes.
- Claude sees your queries, thumbnails and the frames it looks at, and so does Anthropic. Your video files stay on the Mac. More in [the bridge's page](mcp/README.md).

### Speech and shot descriptions (optional)

Two more models can run on your Mac. [Speech](GUIDE.md#speech-optional) finds a phrase and cuts it with its sound. [Shot descriptions](GUIDE.md#shot-descriptions-optional) add a line about what happens in each shot, which helps search.

## Install

You need a Mac with Apple silicon, macOS 15 or newer and 16 GB of memory, and the Claude app with a paid plan (the free one has no Code tab). The AE and PR buttons need After Effects and Premiere Pro 2025 (version 25.0) or newer.

1. In your home folder, make a folder for the program, for example `Projects`. macOS guards Documents, Desktop and Downloads, so don't put it there.
2. Open that folder in the Code tab of the Claude app and send this message:

   ```text
   Install Shot Library for me: https://github.com/ominousopera/shot-library. Read the CLAUDE.md file in that repository before you run anything, then follow it.
   ```

Claude downloads this repository, reads its instructions and goes through the setup with you. It asks before every install and before large downloads.

The models are a 6.1 GB download. Processing takes about 15 to 30 minutes per hour of video on a recent high-end MacBook Pro (short clips and slower Macs take longer) and keeps 30 GB of the disk free. Exact numbers: [What your Mac needs](GUIDE.md#what-your-mac-needs).

Later, open the `shot-library` folder in the Code tab and ask for what you need: "process my new films", "move the films to an external drive", "update Shot Library".

<details>
<summary><b>Privacy and security</b></summary>

Processing and search run on your Mac, and your videos and downloaded shots never leave it. The service collects no statistics. These parts go online:

- Search sends the words of your query to Moving Image Archive as well.
- Download and the covers in collections connect to the sites the videos and photos come from.
- With the bridge, Claude and Anthropic see your queries, film titles, thumbnails and frames, and the speech and descriptions of the shots Claude reads. The service also searches the archives and YouTube for Claude.
- Once a day the service asks whether a newer Shot Library or a newer yt-dlp, the downloader, is out.

You can turn most of these off in `settings.local.toml`. The full list with every address, and how to report a vulnerability: [`SECURITY.md`](SECURITY.md#what-goes-online).
</details>

## Known limits

- Search understands English best. Russian queries are translated word by word; other languages aren't translated.
- Cutting into shots misses some dissolves, and a long raw take stays one shot: move In and Out to take part of it.
- A downloaded shot is at most 5 minutes long, and a collection ZIP at most 30 minutes.
- It hasn't been tested on a Mac with 16 GB. On a Mac with 36 GB, processing peaked at about 11.8 GB, so close other apps while it runs.
- Some sites refuse the downloader with error 403, Vimeo often. Updating yt-dlp doesn't always help.
- The service has no sign-in. While it runs, any app or user account on this Mac can open its page.
- Collections are kept only on your Mac, so [back up the library](docs/disk-and-start.md#5-back-up-restore-and-clear-the-library) now and then.

A few smaller ones are in the [guide](GUIDE.md#limits).

## FAQ

<details>
<summary><b>Does it come with footage?</b></summary>

No. The library is made from your own videos. Before you process any, you can already search the archives and, with Claude, YouTube.
</details>

<details>
<summary><b>Does the drive with my videos have to be connected?</b></summary>

Only to download a shot, process new videos or recognize speech. Search, previews and collections work without it.
</details>

<details>
<summary><b>Does it work with DaVinci Resolve or Final Cut Pro?</b></summary>

They open the downloaded MOV files. The buttons that place a shot on the timeline are only for After Effects and Premiere Pro, and no others are planned. The code is open, so you can fork this repository and ask Claude to add one for your editor: DaVinci Resolve takes scripts, and Final Cut Pro imports XML.
</details>

<details>
<summary><b>Can it run on Windows or on an Intel Mac?</b></summary>

Shot Library is made and tested only for Macs with Apple silicon, and no other versions are planned. Parts of it are written for macOS. The code is open, so you can fork this repository and ask Claude to make it work on your system.
</details>

<details>
<summary><b>Can a whole team use one copy?</b></summary>

It's made for one person on one Mac, so each editor installs their own copy. One library for everyone on a local network is possible, but you'd have to build that yourself: fork this repository and ask Claude to add it, starting with a sign-in.
</details>

<details>
<summary><b>Something went wrong. What do I do?</b></summary>

Open the `shot-library` folder in the Code tab and tell Claude what happened. You can also press Check in the Settings tab: it goes through the whole setup and says what to fix. If Shot Library doesn't start or that doesn't help, see [If something breaks](GUIDE.md#if-something-breaks).
</details>

## More documents

- [User guide](GUIDE.md): processing, optional models, updates, uninstall
- [External drive, the program and backups](docs/disk-and-start.md)
- [The Claude bridge](mcp/README.md)
- [Changelog](CHANGELOG.md)
- [Security and what goes online](SECURITY.md)

## Thanks

Thank you to the people who find, scan and keep old footage and open it to everyone:

- [Moving Image Archive](https://movingimagearchive.com), built by Cova and designed by Jean. They collect old films they list as public domain, cut them into shots and make them searchable by what's in the picture. Shot Library grew out of that idea, and its Archives tab searches their site.
- [Internet Archive](https://archive.org) and the [Prelinger Archives](https://archive.org/details/prelinger), with thousands of old ads and industrial, educational and home movies. The films in these screenshots come from there and from NASA.
- [NASA Image and Video Library](https://images.nasa.gov)
- [Wikimedia Commons](https://commons.wikimedia.org), the [Library of Congress](https://www.loc.gov) and the [US National Archives](https://www.archives.gov), for photos

Claude also looks for shots on [YouTube](https://www.youtube.com), [Vimeo](https://vimeo.com), [Artlist](https://artlist.io), [Artgrid](https://artgrid.io), [ShotDeck](https://shotdeck.com), [Pinterest](https://www.pinterest.com) and [Cosmos](https://www.cosmos.so). Thank you to everyone who shares their work there.

Shot Library is built on [SigLIP 2](https://arxiv.org/abs/2502.14786) by Google, [TransNetV2](https://github.com/soCzech/TransNetV2) by Tomáš Souček and Jakub Lokoč, [FFmpeg](https://ffmpeg.org) and [yt-dlp](https://github.com/yt-dlp/yt-dlp).

## License

Shot Library is licensed under GPL-3.0-or-later; see [`LICENSE`](LICENSE). Copyright (C) 2026 Nikita Kolesov. Third-party components and their licenses are listed in [`NOTICE.md`](NOTICE.md). The program comes with no warranty, and what you download and use with it is your responsibility.

Shot Library is an independent project. It is not affiliated with, sponsored or endorsed by Adobe, Anthropic, Google, YouTube, Vimeo or any other company or site named in this repository. Their names and trademarks belong to their holders.

If you run a site Shot Library works with, or hold the rights to something in this repository, open an issue or write to nk909@duck.com, and I will answer.

Built with the help of Claude Code.

---

If Shot Library saves you time, a star helps other editors find it.
