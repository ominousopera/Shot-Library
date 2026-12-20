# Changelog

Release notes for every version are on the Releases page of this repository.

## 1.0.0

The first version. Shot Library cuts the films in a folder into single shots. You describe a shot in English, pick it from a grid and download it cut to the frame as a MOV file for Premiere Pro or After Effects.

- Search all your films by meaning, with filters. A shot downloads exactly to its frames or as a fast copy, with or without sound and handles.
- A shot of 20 seconds or longer opens at the moment the search found, when that moment is 10 seconds or more into the shot. The player starts there and a mark on the bar shows it; Claude's contact sheets show that frame too.
- The Film filter shows your folders and can leave out a whole one. Hide a badly cut shot right on its card, with Undo, and bring it back later from Hidden shots.
- Keep shots in collections. A collection downloads as a ZIP or opens as a storyboard you can export to Figma. Claude fills in the storyboard, or you paste a script and build it by hand.
- The Archives tab searches Moving Image Archive, a site of old films cut into shots, which it lists as public domain. The Download tab saves videos from links you paste.
- With the Claude bridge, you give Claude a video script, and it searches your library, Moving Image Archive, Internet Archive, NASA, Wikimedia Commons and YouTube for every line and fills a collection.
- When frames aren't enough, Claude can watch up to 10 YouTube videos or Internet Archive films on your Mac, after your yes, and see their exact cuts. Each video is deleted once its cuts are found.
- Optional: recognize the speech in your films on your Mac with whisper.cpp. Type words as they are said, and Said in your films shows where; a click on a line on the shot page sets In and Out around it. Claude searches speech too and cuts a phrase with its sound.
- Optional: a vision-language model on your Mac describes each shot in one line. The line shows on the shot page, its words count in search, and Claude reads it when picking shots.
- Shot Library is one program in the Dock: open it to start, quit it to stop. In the Settings tab you choose the folder with your films, download the models and process the films; it shows how far each job is, and you can stop a job and go on later. The tab also updates Shot Library, checks the setup and turns it off. When a newer version is out, the tab gets a dot and shows what changed.
- The AE and PR buttons put a shot, a video or a photo on the timeline in After Effects or Premiere Pro 2025 or newer, through an extension you install with `uv run python -m tools.hosts install`.
