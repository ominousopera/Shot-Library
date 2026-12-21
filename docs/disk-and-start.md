# External drive, the Shot Library program and backups

You can keep your films on an external drive. The data folder (`data_dir` in `settings.local.toml`: index, thumbnails, proxies, collections) stays on the Mac, so search, thumbnails and collections work without the drive. You need the drive to download a shot, process new films or recognize speech.

[Prepare the drive](#1-prepare-the-drive) · [Test it](#2-test-the-drive) · [Copy the films](#3-copy-the-films) · [Start, stop, update](#4-start-stop-and-update-without-terminal) · [Backup](#5-back-up-restore-and-clear-the-library) · [Messages](#6-what-the-messages-mean) · [Check](#7-shot-library-check)

With Claude, open the `shot-library` folder in the Code tab and ask, for example "move the films to an external drive" or "back up my library": it goes through these steps with you. Without Claude, run the commands in Terminal from that folder. Claude runs only the short ones itself. The drive test and copying the films take hours, and backup, restore, clear and copying the films may ask you to confirm: run those in your own Terminal window and read each question before you answer. Add `--help` to any command to see everything it does.

## 1. Prepare the drive

Formatting erases everything on the drive. If your films are already on it, skip this section. Unplug every other external drive first, and check the name and size of the drive you selected before you click Erase.

1. Connect the drive and open Disk Utility.
2. In the View menu, choose Show All Devices. On the left, select the drive itself (the top line, with the maker's name), not the volume under it.
3. Click Erase and set:
   - Name: `FILMS` (Latin letters, no spaces);
   - Format: APFS (Encrypted), not a Case-sensitive variant;
   - Scheme: GUID Partition Map.
4. Pick a password and save it in your password manager. Without it, the data on the drive is gone for good.

The commands below see this drive as `/Volumes/FILMS`.

## 2. Test the drive

Do this for a new drive, before you copy the films. Some drives report more space than they have, and only filling the drive and reading it back shows it.

```bash
uv run python -m tools.disktest run /Volumes/FILMS
```

A 2 TB hard drive takes 10 to 12 hours. Leave the Mac on power with the lid open. The test writes only to its own folder on the drive, `ShotLibraryDiskTest`, and deletes it after a good check. If it stops, run the same command again.

| Result | What to do |
|---|---|
| "Disk test passed" | Copy the films. |
| "the drive holds less than it claims" or "read error" | Return the drive to the seller. Don't put films on it. |
| "the drive returned damaged data" or "write error" | Try another cable and USB port and run the test again. If it fails again, return the drive. |
| The drive no longer shows up in Finder | Return the drive to the seller. |

After a failure the test files stay on the drive. Delete them with `uv run python -m tools.disktest remove /Volumes/FILMS`.

## 3. Copy the films

This shows the plan and the time it will take, and copies nothing:

```bash
uv run python -m tools.films copy /Volumes/FILMS/films --dry-run
```

Then copy:

```bash
uv run python -m tools.films copy /Volumes/FILMS/films --write-settings
```

The command checks every copy against the original and never changes the originals. About 200 GB takes about an hour on a hard drive. If it stops, run it again: it skips the films it has already checked. If the folder already has other files with the same names, it asks before it replaces the ones that differ.

`--write-settings` points `films_dir` in `settings.local.toml` to the new folder. If you copied the films yourself, press Change next to Your films in the Settings tab and choose the new folder there. Then:

1. Quit Shot Library and open it again.
2. Open any shot and press Download shot. If the file downloads, the service reads films from the drive.
3. Delete the originals from the Mac yourself, only when everything works and you have a second copy of the films somewhere else.

To check the films on the drive at any time, run `uv run python -m tools.films check`. It reads every file in full, about half an hour per 200 GB.

## 4. Start, stop and update without Terminal

```bash
uv run python -m tools.launcher install
```

This puts the Shot Library program in the `Launchers` folder. Drag it to the Dock.

- Open it to start the service and the page in your browser. Closing the page stops nothing: a click on the Dock icon opens it again.
- Quit it with Cmd+Q to stop the service, or press Turn off in the Settings tab. Quitting also stops a job such as Process; its button goes on from there next time. If a download hasn't finished, or a shot file or a collection ZIP is being prepared, Turn off asks first, because turning off stops it.
- Update in the Settings tab gets the newest version and restarts the service. It also updates the Claude bridge and the After Effects and Premiere Pro extension if they are installed, and says whether to restart Claude.
- Check in the Settings tab runs the check from section 7.

macOS asks once whether Shot Library may show notifications and once whether it may read the films drive. Press Allow.

If you move the project folder, build the program again with `install --force`. To macOS it is a new program, so allow the films drive once more. If start at login is on, run `uv run python -m tools.launcher autostart on` again too: it keeps the folder's old path.

To start the service at login, run `uv run python -m tools.launcher autostart on`. macOS shows "Background Items Added" for it. `autostart off` turns it off.

## 5. Back up, restore and clear the library

Processing takes many hours, and your collections exist only on this Mac, so back up the library now and then. Quit Shot Library before each of these commands.

### Backup

```bash
uv run python -m tools.library backup /Volumes/FILMS/library-backup
```

It copies the index, thumbnails, proxies, speech, shot descriptions, collections, hidden shots and the film catalog `films.csv`, and checks every file. Expect about 6 MB per minute of film. The next backup to the same folder copies only what changed.

The films themselves aren't in this backup, and neither are the models (the `models` folder in the data folder). You can download the models again.

A backup follows the Mac: files that are gone from the Mac are removed from the backup too. If a lot would go, the command lists it and waits for `yes`. If you didn't delete those files on purpose, answer no and restore first.

### Restore

```bash
uv run python -m tools.library restore /Volumes/FILMS/library-backup
```

It brings back what is missing on the Mac. Files on the Mac that differ from the backup are listed and kept. `--overwrite` replaces them with the backup's versions; your current collections and film catalog are first saved to the `backups` folder in the data folder.

If a restore stops halfway, run it again before you start the service.

### Clear

This frees space on the Mac: it deletes everything that can be rebuilt from the films or restored from a backup. First see what would go:

```bash
uv run python -m tools.library clear --dry-run
```

Then run it without `--dry-run`. It works only with an up-to-date, checked backup on a connected drive, and deletes only after you type `yes`.

Your films, collections, hidden shots, the models, settings and logs stay. `--user-db` deletes the collections and hidden shots too. After clearing, Archives, Download and collections still work, but search in your films doesn't until you restore the backup or process the films again.

## 6. What the messages mean

Most messages tell you what to do. These need some explanation:

| Message | What to do |
|---|---|
| "The films drive isn't connected" | Connect it and press the button again. You don't have to restart Shot Library. |
| "macOS doesn't let Shot Library read the films folder" | In System Settings → Privacy & Security → Files & Folders, find Shot Library and turn on the switch for where the folder is: Removable Volumes for an external drive, Network Volumes for a network share, or Desktop Folder, Documents Folder or Downloads Folder. If it still fails, quit Shot Library and open it again. |
| "macOS doesn't let this app read…" (in Terminal) | Turn on the same setting for the app you run the command from: Terminal or Claude. |
| "…is checking that it's the same film" | The film file was renamed or moved. Wait a couple of minutes and press the button again. |
| "The films folder … isn't there" | The folder was moved or renamed. Choose it again in the Settings tab, next to Your films. |
| "The data folder … doesn't exist" | Fix `data_dir` in `settings.local.toml`. The service never creates this folder itself, so a typo can't hide your collections behind an empty library. |
| "There is no search index" | Restore the backup or process the films, then quit Shot Library and open it again. |
| "Port 8700 is in use by…" or "Port 8700 is used by…" | Close the program or the other copy of Shot Library that uses it, or change `[server] port` in `settings.local.toml`. |
| "…the backup will lose them" | Something is missing on the Mac. If you didn't delete it on purpose, answer no and restore first. |
| "The backup failed the check" | Run the backup again. If it happens again, the drive may be faulty: test it. |
| "…the file is cut off" or "may be damaged or not fully copied" | Copy the film again from the card or the camera and run the command again. The other films are processed anyway. |
| "service key … was empty or damaged" (in the log) | Press Update in the Settings tab so the Claude bridge gets the new key, then quit Claude with Cmd+Q and open it again. |
| "The service didn't start again" (after an update) | Open Shot Library yourself. If macOS can't open it, run `uv run python -m tools.launcher install --force`. |

If the service doesn't start, the reason is in the newest `launcher-*.log` in the `logs` folder of the data folder.

## 7. Shot Library check

```bash
uv run python -m tools.doctor
```

Run it when something doesn't work or after setting up a new Mac. It checks the tools (uv 0.14.0 or newer among them), the settings, the models, the index, the films folder, the service, free space, the After Effects and Premiere Pro panels and the Claude bridge, and says what to do about each problem. It changes nothing except its own log in the data folder, and goes nowhere online.

macOS gives access to the drive to each app separately, so Terminal may read it while the service can't. The check looks at both. A disconnected drive is only a warning.
