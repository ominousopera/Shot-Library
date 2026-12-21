// Shot Library -> Premiere Pro: imports prepared files into a bin and places their video at the playhead of the
// active sequence, one after another, on the first video track above every clip in that range. ExtendScript is ES3:
// var, plain loops, no JSON; Premiere's collections are 0-based with numItems and numTracks. js/main.js loads this
// file and calls ShotLibraryHost.place(job) with the job as a JSON literal in which every non-ASCII character is
// escaped. The job is the same as After Effects gets (hosts/ae/jsx/place.jsx); its undo name is not used, because
// Premiere's ExtendScript has no undo groups: every change is its own Edit > Undo step.
// ShotLibraryHost.project() answers the open project's file as a JSON string ("" when there is none): js/main.js
// passes it to the service, which saves the files of the PR button next to that project.
// The answer is a JSON text: {"ok": true, "result": {target, track, placed, imported, reused, warnings}} or
// {"ok": false, "error": {"code", "message"}}. Codes the service turns into its own messages: no_sequence, no_file,
// import_failed, no_length, no_track, project_changed, late (server/hosts.py, HOST_ERRORS); any other error comes as "script" with its
// text, and says how many clips of the job are already on the track. late: job.until (ms on this Mac's clock, set by
// js/main.js) has passed and Shot Library has stopped waiting, so nothing is placed.
// A file already in the project is used again only through a master clip: one in the job's top bin ("Shot Library")
// or one named as the file, as Premiere names a master it imports. The editor's own subclips share the master's media
// path under other names and are never taken for it. Timeline positions go to Premiere in ticks, whole frames of the
// sequence.
// Only video is placed, as a video-only subclip: Premiere's overwriteClip on video track N also writes the clip's
// sound over audio track N, whatever is there. The track must be free over the whole range, and the clips already
// on it and every audio track are read back afterwards. ExtendScript cannot add a track without the undocumented QE
// DOM, so a sequence with no free track above gets no_track.
// A photo (a clip with still: true) has no sound and goes on as its master clip, for as long as Premiere's own still
// image duration makes it on import (Preferences > Timeline > Still Image Default Duration); STILL s when Premiere
// gives no length for it. A photo larger than the sequence's frame (size: [width, height] in the job) gets Scale to
// Frame Size before it goes on, so all of it shows.
// job.project: the project file the service saved the files next to, or missing; another project open now stops the
// press before any change (project_changed).

$.global.ShotLibraryHost = (function () {
    var TPS = 254016000000;          // Premiere's ticks per second
    var BIN = 2;
    var ROOT = 3;
    var HOP = Object.prototype.hasOwnProperty;
    var ESC = { "\"": "\\\"", "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t" };
    // The names this file gives its subclips: "<item name> [1.00-4.50]". A subclip shares its master's media path,
    // so it must not be taken for the master.
    var SUBCLIP = / \[[0-9.]+-[0-9.]+\]$/;
    var IN_HOME = 2;                 // a master's rank: in the job's top bin, named as its file, or both (3)
    var BY_NAME = 1;
    var OWN_END = 1;                 // s: how far a master's out point may sit before the service's length and still be its end
    var STILL = 5;                   // s a photo is counted for when Premiere gives no length for it
    // s added to a subclip's edges: Premiere takes the media frame a time falls in, and a time rounded a hair below
    // a frame's start would give the frame before it. Far shorter than a frame, so a time inside a frame stays in it.
    var INSIDE = 0.0005;

    function hex4(n) {
        var h = n.toString(16);
        while (h.length < 4) { h = "0" + h; }
        return h;
    }

    // A JSON string in pure ASCII.
    function quote(s) {
        var out = [];
        for (var i = 0; i < s.length; i++) {
            var ch = s.charAt(i);
            var code = s.charCodeAt(i);
            if (HOP.call(ESC, ch)) { out.push(ESC[ch]); } else if (code < 0x20 || code > 0x7e) { out.push("\\u" + hex4(code)); } else { out.push(ch); }
        }
        return "\"" + out.join("") + "\"";
    }

    // Plain values only: the answer holds strings, numbers, booleans, arrays and plain objects.
    function ser(v) {
        if (v === null || v === undefined) { return "null"; }
        var t = typeof v;
        if (t === "number") { return isFinite(v) ? String(v) : "null"; }
        if (t === "boolean") { return v ? "true" : "false"; }
        if (t === "string") { return quote(v); }
        var parts = [];
        var i;
        if (v instanceof Array) {
            for (i = 0; i < v.length; i++) { parts.push(ser(v[i])); }
            return "[" + parts.join(",") + "]";
        }
        for (var k in v) {
            if (HOP.call(v, k) && v[k] !== undefined) { parts.push(quote(k) + ":" + ser(v[k])); }
        }
        return "{" + parts.join(",") + "}";
    }

    function Case(code) { this.code = code; }

    function time(seconds) {
        var t = new Time();
        t.seconds = seconds;
        return t;
    }

    // Ticks per frame of the sequence; a sequence that doesn't say gets 25 frames a second.
    function ticksPerFrame(seq) {
        var tb = Number(seq.timebase);
        return tb > 0 ? tb : TPS / 25;
    }

    // Frame n of the sequence as a Time in whole ticks, so Premiere rounds nothing.
    function frameTime(n, tpf) {
        var t = new Time();
        t.ticks = String(n * tpf);
        return t;
    }

    // The bin `name` directly inside `parent`, made when missing.
    function binIn(parent, name) {
        var i;
        for (i = 0; i < parent.children.numItems; i++) {
            if (parent.children[i].type === BIN && parent.children[i].name === name) { return parent.children[i]; }
        }
        parent.createBin(name);
        for (i = 0; i < parent.children.numItems; i++) {
            if (parent.children[i].type === BIN && parent.children[i].name === name) { return parent.children[i]; }
        }
        throw new Error("Premiere Pro didn't make the bin " + name);
    }

    function mediaPath(it) {
        try { return String(it.getMediaPath()); } catch (e) { return ""; }
    }

    function isSequence(it) {
        try { return !!it.isSequence(); } catch (e) { return false; }
    }

    function baseName(p) {
        return String(p).replace(/^.*[\/\\]/, "");
    }

    // Clips under `folder`, deep into bins when asked: every clip of a file by its media path ("p:", a list of
    // {item, bin, home}), and the subclips this file made by media path and name ("s:"). home: folder lies in the
    // job's top bin; top: the name of that bin, for the bins directly in the project's root.
    function collect(folder, into, deep, home, top) {
        for (var i = 0; i < folder.children.numItems; i++) {
            var it = folder.children[i];
            if (it.type === BIN || it.type === ROOT) {
                if (deep) { collect(it, into, deep, home || (folder.type === ROOT && it.name === top), top); }
                continue;
            }
            if (isSequence(it)) { continue; }
            var mp = mediaPath(it);
            if (mp === "") { continue; }
            if (SUBCLIP.test(it.name)) {
                if (!into["s:" + mp + "|" + it.name]) { into["s:" + mp + "|" + it.name] = it; }
                continue;
            }
            if (!into["p:" + mp]) { into["p:" + mp] = []; }
            into["p:" + mp].push({ item: it, bin: folder, home: home });
        }
        return into;
    }

    // The master clip of the file spelled as paths, as {item, bin}: of the clips of its media path, one in the job's
    // top bin or one named as the file in any of its spellings, as Premiere names a master it imports. Both beat the
    // bin alone, the bin beats the name alone, and of equals the first wins. null when there is none.
    function pick(found, paths) {
        var names = {};
        var best = null;
        var bestRank = 0;
        var i, k;
        for (i = 0; i < paths.length; i++) { names["n:" + baseName(paths[i])] = true; }
        for (i = 0; i < paths.length; i++) {
            var all = found["p:" + paths[i]] || [];
            for (k = 0; k < all.length; k++) {
                var rank = (all[k].home ? IN_HOME : 0) + (names["n:" + all[k].item.name] ? BY_NAME : 0);
                if (rank > bestRank) {
                    best = all[k];
                    bestRank = rank;
                }
            }
        }
        return best;
    }

    function clipsOf(track) {
        var out = [];
        for (var i = 0; i < track.clips.numItems; i++) {
            var c = track.clips[i];
            out.push({ name: c.name, start: c.start.seconds, end: c.end.seconds });
        }
        return out;
    }

    function busy(track, a, b, eps) {
        var all = clipsOf(track);
        for (var i = 0; i < all.length; i++) {
            if (all[i].start < b - eps && all[i].end > a + eps) { return true; }
        }
        return false;
    }

    function snapshot(clips) {
        var parts = [];
        for (var i = 0; i < clips.length; i++) { parts.push(clips[i].name + "|" + clips[i].start + "|" + clips[i].end); }
        return parts.join("\n");
    }

    function audioSnapshot(seq) {
        var parts = [];
        for (var i = 0; i < seq.audioTracks.numTracks; i++) { parts.push("A" + (i + 1) + ":" + snapshot(clipsOf(seq.audioTracks[i]))); }
        return parts.join("\n");
    }

    // The frames the ranges take one after another.
    function total(spans, fd) {
        var sum = 0;
        for (var i = 0; i < spans.length; i++) { sum += Math.ceil((spans[i][1] - spans[i][0]) / fd - 1e-6) * fd; }
        return sum;
    }

    function locked(track) {
        try { return !!track.isLocked(); } catch (e) { return false; }
    }

    // The first unlocked video track above every clip in [a, b); no_track when there is none.
    function freeTrack(seq, a, b, eps) {
        var top = -1;
        var v;
        for (v = 0; v < seq.videoTracks.numTracks; v++) {
            if (busy(seq.videoTracks[v], a, b, eps)) { top = v; }
        }
        for (v = top + 1; v < seq.videoTracks.numTracks; v++) {
            if (!locked(seq.videoTracks[v])) { return v; }
        }
        throw new Case("no_track");
    }

    // The video-only subclip of the master for span: the one an earlier press made when the same shot is pressed
    // again, otherwise a new one; null when Premiere makes none.
    // A new subclip lands in the project's root, so it moves to its master's bin: they lie together.
    function subclipOf(master, span, have) {
        var item = master.item;
        var name = item.name + " [" + span[0].toFixed(2) + "-" + span[1].toFixed(2) + "]";
        var key = "s:" + mediaPath(item) + "|" + name;
        if (!have[key]) {
            var made = item.createSubClip(name, time(span[0] + INSIDE), time(span[1] + INSIDE), 0, 1, 0);
            if (made) {
                have[key] = made;
                var home = master.bin;
                if (home && home.type !== ROOT) {
                    try { made.moveBin(home); } catch (eMove) { /* the subclip stays in the root and still works */ }
                }
            }
        }
        return have[key] || null;
    }

    function openProject() {
        var p = app.project ? app.project.path : "";
        return p ? String(p) : "";
    }

    // A photo larger than the frame: Scale to Frame Size, so all of it shows. Its size comes with the job.
    function fitStill(item, clip, seq) {
        var size = clip.size;
        var fw = Number(seq.frameSizeHorizontal);
        var fh = Number(seq.frameSizeVertical);
        if (!(size instanceof Array) || size.length !== 2) { return; }
        if (fw > 0 && fh > 0 && size[0] <= fw && size[1] <= fh) { return; }
        item.setScaleToFrameSize();
    }

    function placeAll(job, progress) {
        if (typeof job.project === "string" && job.project !== "" && openProject() !== job.project) {
            throw new Case("project_changed");
        }
        var project = app.project;
        var seq = project ? project.activeSequence : null;
        if (!seq) { throw new Case("no_sequence"); }
        var tpf = ticksPerFrame(seq);
        var fd = tpf / TPS;
        var eps = fd / 1000;
        var home = String(job.bin[0]);

        // Every file before any change: a missing one stops the press with nothing done.
        var files = [];
        var c, p;
        for (c = 0; c < job.clips.length; c++) {
            var found = null;
            for (p = 0; p < job.clips[c].paths.length && !found; p++) {
                if (new File(String(job.clips[c].paths[p])).exists) { found = String(job.clips[c].paths[p]); }
            }
            if (!found) { throw new Case("no_file"); }
            files.push(found);
        }

        // Source ranges from the job: the shot inside a file with handles, otherwise the whole file by the
        // service's length (null when it has none). With every length known, the track is chosen before any change,
        // so a sequence without a free track is left as it was.
        var spans = [];
        var known = true;
        for (c = 0; c < job.clips.length; c++) {
            var a0 = job.clips[c].inPoint;
            var z0 = job.clips[c].outPoint;
            var d0 = job.clips[c].duration;
            if (typeof a0 === "number" && typeof z0 === "number" && z0 > a0) {
                spans.push([a0, z0, true]);
            } else {
                spans.push([0, typeof d0 === "number" && d0 > 0 ? d0 : null, false]);
                if (spans[c][1] === null) { known = false; }
            }
        }
        var at = Math.round(seq.getPlayerPosition().seconds / fd) * fd;
        var frame = Math.round(at / fd);
        var index = known ? freeTrack(seq, at, at + total(spans, fd), eps) : -1;

        var bin = project.rootItem;
        for (var b = 0; b < job.bin.length; b++) { bin = binIn(bin, String(job.bin[b])); }

        // Files already in the project are used again; the others are imported together, as one undo step.
        var have = collect(project.rootItem, {}, true, false, home);
        var fresh = [];
        var asked = {};
        var reused = 0;
        var old = [];
        for (c = 0; c < job.clips.length; c++) {
            old.push(!!pick(have, job.clips[c].paths));
            if (old[c]) {
                reused++;
            } else if (!asked["f:" + files[c]]) {
                asked["f:" + files[c]] = true;
                fresh.push(files[c]);
            }
        }
        var imported = 0;
        if (fresh.length) {
            if (project.importFiles(fresh, true, bin, false) === false) { throw new Case("import_failed"); }
            var landed0 = collect(bin, {}, false, true, home);
            for (c = 0; c < job.clips.length; c++) {
                if (pick(have, job.clips[c].paths)) { continue; }
                var got = pick(landed0, job.clips[c].paths);
                if (!got) { throw new Case("import_failed"); }
                for (p = 0; p < job.clips[c].paths.length; p++) { have["p:" + job.clips[c].paths[p]] = [got]; }
                imported++;
            }
        }
        var items = [];
        for (c = 0; c < job.clips.length; c++) { items.push(pick(have, job.clips[c].paths)); }

        // A whole file runs to the end of its media. The service's length counts the longest stream, so Premiere's
        // own out point wins when shorter: a master imported by this press has no marks yet, and its out point is
        // the media's end. A master already in the project may carry an out point the editor set in the Source
        // Monitor; there the out point counts only within OWN_END of the service's length, where it is the media's
        // end and not a mark, or when the service has no length. An out point passed over stays in spare, for a
        // media shorter than the service's length. A shorter range keeps the chosen track free.
        var spare = [];
        for (c = 0; c < job.clips.length; c++) {
            spare.push(-1);
            if (spans[c][2]) { continue; }
            var own = -1;
            try { own = items[c].item.getOutPoint().seconds; } catch (eOut) { own = -1; }
            if (own > 0 && own < 86400 && (spans[c][1] === null || own < spans[c][1])) {
                if (spans[c][1] === null || !old[c] || spans[c][1] - own <= OWN_END) {
                    spans[c][1] = own;
                } else {
                    spare[c] = own;
                }
            }
            if (spans[c][1] === null && job.clips[c].still === true) { spans[c][1] = STILL; }
            if (spans[c][1] === null) { throw new Case("no_length"); }
        }
        if (!known) { index = freeTrack(seq, at, at + total(spans, fd), eps); }
        var track = seq.videoTracks[index];
        var label = "V" + (index + 1);
        progress.label = label;

        var audioBefore = audioSnapshot(seq);
        var trackBefore = clipsOf(track);
        var placed = 0;
        var warnings = [];
        var t;
        for (c = 0; c < items.length; c++) {
            t = frame * fd;
            var sub = job.clips[c].still === true ? items[c].item : subclipOf(items[c], spans[c], have);
            if (job.clips[c].still === true) {
                try { fitStill(sub, job.clips[c], seq); } catch (eFit) {
                    warnings.push(String(sub.name) + " is larger than the frame; scale it down by hand.");
                }
            }
            if (!sub && spare[c] > 0) {
                // The media ends before the service's length: the master's out point was its end after all.
                spans[c][1] = spare[c];
                sub = subclipOf(items[c], spans[c], have);
            }
            if (!sub) {
                throw new Error("Premiere Pro made no video-only subclip of " + items[c].item.name + ". Is the file video?");
            }
            var name = String(sub.name);
            track.overwriteClip(sub, frameTime(frame, tpf));
            var landed = null;
            var now = clipsOf(track);
            for (var n = 0; n < now.length; n++) {
                if (Math.abs(now[n].start - t) < fd / 2) { landed = now[n]; }
            }
            if (!landed) {
                throw new Error("nothing landed on " + label + " at " + t.toFixed(3) + " s; the subclip " + name +
                    " stays in the project");
            }
            if (Math.abs((landed.end - landed.start) - (spans[c][1] - spans[c][0])) >= fd) {
                warnings.push(name + " came out a frame or more off its length on " + label + ".");
            }
            placed++;
            progress.placed = placed;
            // The next clip starts on the frame where this one ends.
            frame = Math.floor(landed.end / fd + 1e-6);
        }

        // Every clip that was on the track before is still there unchanged, and no audio track changed.
        var after = {};
        var nowAll = clipsOf(track);
        for (var m = 0; m < nowAll.length; m++) { after["c:" + snapshot([nowAll[m]])] = true; }
        var lost = 0;
        for (var k = 0; k < trackBefore.length; k++) {
            if (!after["c:" + snapshot([trackBefore[k]])]) { lost++; }
        }
        if (lost) { warnings.push(lost + (lost === 1 ? " clip" : " clips") + " already on " + label + " changed. Check the timeline and undo the placement if it is wrong."); }
        if (audioSnapshot(seq) !== audioBefore) { warnings.push("An audio track changed. Check the timeline and undo the placement if it is wrong."); }
        return { target: seq.name, track: label, placed: placed, imported: imported, reused: reused, warnings: warnings };
    }

    function place(job) {
        var progress = { placed: 0, label: "" };
        try {
            if (!job || !(job.clips instanceof Array) || !(job.bin instanceof Array) || !job.clips.length) {
                return ser({ ok: false, error: { code: "script", message: "the job has no clips or no folder" } });
            }
            if (typeof job.until === "number" && new Date().getTime() > job.until) {
                return ser({ ok: false, error: { code: "late", message: "" } });
            }
            return ser({ ok: true, result: placeAll(job, progress) });
        } catch (e) {
            if (e instanceof Case) { return ser({ ok: false, error: { code: e.code, message: "" } }); }
            var text = "";
            try { text = e.toString() + (e.line ? " (line " + e.line + ")" : ""); } catch (eT) { text = "unknown error"; }
            // Premiere has no undo group: the clips placed before the error stay, and the editor has to know.
            if (progress.placed) {
                text = progress.placed + (progress.placed === 1 ? " clip is" : " clips are") + " already on " +
                    progress.label + ", then: " + text;
            }
            return ser({ ok: false, error: { code: "script", message: text } });
        }
    }

    // The open project's file, absolute (app.project.path); "" when no project is open.
    function project() {
        try {
            return ser(openProject());
        } catch (e) {
            return ser("");
        }
    }

    return { place: place, project: project };
})();
