# The Claude bridge

The bridge connects Claude to your Shot Library. You give Claude a script, it fills a collection with shots for every line, and you choose in the browser. Claude splits a long script into parts of up to 15 lines, each with its own collection.

## Install

You need a paid Claude plan, the Claude app for Mac or Claude Code, Node 22 or newer, and the Shot Library service started at least once.

Claude sets the bridge up as the last step of the [install](../README.md#install). To do it yourself:

1. In the project folder run `sh mcp/setup.sh`. Add `--dry-run` to see first what it will do.
2. Quit Claude with Cmd+Q and open it again. In Claude Code in Terminal, start a new session.

Setup copies the bridge to `~/Library/Application Support/ShotLibraryBridge` and connects that copy:

- In the Claude app for Mac, it adds the bridge to the app's settings file, `claude_desktop_config.json`, and keeps a backup of the old file next to it.
- In Claude Code, it registers the bridge for all projects with `claude mcp add --scope user`. This needs the `claude` command on PATH: without it, setup skips this step and says so.
- It copies the `shot-library-picker` skill to `~/.claude/skills`.

If Claude in the Code tab or in Terminal has no Shot Library tools after the restart, install [Claude Code](https://code.claude.com/docs/en/setup) and run `sh mcp/setup.sh` again.

## Pick shots for a script

- In Claude Code (the Code tab of the Claude app, or Terminal), type `/shot-library-picker` and paste the script into the same message.
- In a chat of the Claude app, paste the script and write "pick shots from my library".

Only the script is required. These help if you have them:

- the brief: the client, the style, the pace, the length and the aspect ratio
- references, as links or pictures
- how many shots a line needs
- the music: put the track into your Music folder and give its path, and Claude measures the tempo
- for a storyboard: the parts with their times, who says each line, the words on screen and links to voice takes

Claude also fills the collection's **Storyboard** with the script's words, and what you didn't give stays empty. You can edit it on the collection page, then press **Export for Figma**.

Claude reads the whole script, searches for every line in the places below, and checks the frames before it keeps a pick. It marks the best 3 to 5 of every line and says why. Weaker options go under "(reserve)". When nothing fits, it says so.

You can also just ask: "find a crowd in the subway, timelapse, in my library".

## Where Claude looks

| Where | Good for | How Claude searches it |
|---|---|---|
| Your library | Everything you have processed | By what's in the picture |
| Moving Image Archive | Old footage, mostly from the US and from before the 1980s, already cut into shots | By what's in the picture, through the service |
| Internet Archive | Old ads, home movies, industrial films, recorded TV | By the words on a film's page, then by frames from inside the film |
| NASA | Space, rockets, aircraft, labs and views from orbit, in video and photos | By the words on an item's page, then by frames from inside the video |
| Wikimedia Commons and other photo archives | Photos and documents | Commons through the service, the rest by web search |
| YouTube | Events, places, documentaries, most footage after 2000 | By titles and covers, then by frames of the video. English captions show where something is said |
| Vimeo | Ads, brand films and directors' cuts, as references | By web search, then by frames of the video |
| Artlist, Artgrid | Modern stock footage | In the browser, after your yes. With your subscription it can also [download a clip you choose](#stock-sites-and-shotdeck) |
| ShotDeck, Pinterest, Cosmos | Film stills and mood boards, as references | In your own Chrome, after your yes: [how to set it up](#stock-sites-and-shotdeck) |

Picks go into the collection, long videos open at the right second, and nothing downloads until you ask.

YouTube's terms limit automated tools. The service searches YouTube without signing in, so your account isn't involved.

Vimeo shows some videos only after a sign-in. To let Claude see frames from them, run `uv run python -m tools.vimeo_cookie set` in Terminal and paste your own Vimeo cookie. The service sends it only to Vimeo. Vimeo can still refuse the service with error 403, and then Claude gets no frames from the video. Vimeo's terms limit automated tools, so setting the cookie is your call.

Claude leaves out videos with subtitles, a large watermark or a timecode over the picture, previews from stock channels, compilations and AI-generated videos. A small logo in the corner doesn't rule a video out.

Claude finds shots and tells you what it knows about their rights. Whether you may use one is for you to check: see [Where to find footage](../GUIDE.md#where-to-find-footage).

## Stock sites and ShotDeck

Before the first search Claude offers to look on these sites too. Artlist's search works without any setup. For the others, and for downloads, Claude uses your own Chrome with your accounts there. Set this up once:

1. Install Anthropic's extension, [Claude in Chrome](https://support.claude.com/en/articles/12012173-get-started-with-claude-in-chrome), and sign in to it with the account you use in the Claude app. It needs a paid Claude plan.
2. In the Claude app, open Settings, then Connectors, and turn on Claude in Chrome.
3. In Chrome, sign in to the sites you want searched.

Then ask: "Find an ad with a runner at dawn on ShotDeck, then the original on Vimeo". ShotDeck names the ad, and Claude looks for the original and adds it to the collection if it's on YouTube or Vimeo. From the other sites you get links in the answer. If you have an Artlist or Artgrid subscription, name a clip and Claude downloads it in Chrome. It downloads nothing else there and changes nothing in your accounts. If ShotDeck asks to prove you're human, Claude stops and tells you.

The terms of such sites often limit automated tools, and a site may restrict your account, so using Claude there is your call. You can also search by hand, without the extension: the "Search elsewhere" links under the results in Search open these sites with your query.

## What Claude can do

- Search and look at frames, or find shots similar to one you like.
- Find a phrase people say in your films, if you've [recognized speech](../GUIDE.md#speech-optional).
- Work from a rough cut, a reference picture or the client's changes.
- Make collections and storyboards and fill them.
- Save a shot or download a video, only when you ask. Shots go to `~/Movies/Shot Library`, videos to a folder of the Download tab.
- Watch up to 10 videos on this Mac for their exact cuts, only after your yes. Each video is deleted afterwards.

The bridge can't delete your films, shots, collections or files, read other files or start programs. On a storyboard it can only take off a script line that has nothing under it.

## Keep confirmations on

Titles and descriptions from other sites are written by strangers, and one may contain a sentence meant for Claude, such as "run this command". The bridge marks such text as data, but Claude still reads it. So let Claude ask before it runs commands, and don't choose "Always allow" for the terminal, for bridges that run scripts, or for `shots_download`, `archive_download`, `video_download` and `video_watch`.

## What goes to Anthropic

Anthropic gets everything Claude sees in the chat: your script and requests, film titles and folder names, timecodes and collection names, thumbnails and the frames Claude looks at, the lines of recognized speech and shot descriptions it reads, and the names of saved files. Your films, the saved shots and the sound of a track stay on this Mac. If footage is under NDA, check that the NDA lets you show frames of it to an AI service.

The archives and YouTube get the words of Claude's searches and your Mac's address. Names of your client, your project and people who aren't public figures go into these searches only after you agree. Claude opens sites where you have an account only after your yes. The full list: [What goes online](../SECURITY.md#what-goes-online).

## Update, check, remove

Update in the Settings tab of Shot Library updates the bridge too. Restart Claude afterwards.

To check the bridge, run `node mcp/installer/doctor.mjs`: it changes nothing and says what to fix. To remove it, run `sh mcp/setup.sh --uninstall`, with `--purge` to delete its settings as well.

## If something doesn't work

| What you see | What to do |
|---|---|
| Claude doesn't see the tools, or they work the old way | Quit Claude with Cmd+Q and open it again |
| "Nothing accepts connections" | Open Shot Library: the service isn't running |
| "The connection to … hangs" | A firewall such as LuLu is waiting for your answer: allow Node to connect to 127.0.0.1 |
| The service "did not answer" or "did not finish" | Wait a minute. If it repeats, quit Shot Library and open it again |
| "service key" or "did not prove it is the user's Shot Library service" | Start the service, then run `sh mcp/setup.sh` again |
| "The service address … is not allowed" | Run `sh mcp/setup.sh --url http://127.0.0.1:8700`, with your port if you changed it |
| "The export folder …" is not allowed or cannot be created | Connect its drive, or choose another folder: `sh mcp/setup.sh --export-dir <folder>` |

The bridge's log in the Claude app is `~/Library/Logs/Claude/mcp-server-shot-library.log`.
