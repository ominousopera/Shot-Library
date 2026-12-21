// Shot Library -> After Effects: imports prepared files into a project folder and places them at the playhead of
// the active comp, each on a new layer at the top, one after another, as one undo step. ExtendScript is ES3: var,
// plain loops, no JSON. js/main.js loads this file and calls ShotLibraryHost.place(job) with the job as a JSON
// literal in which every non-ASCII character is escaped:
//   job.bin    the project folder path, e.g. ["Shot Library", "Collection name"]; missing folders are created
//   job.clips  [{paths, inPoint, outPoint, duration, still?}] in order: paths are spellings of one file (Unicode
//              forms); inPoint and outPoint (s of the file) trim a file with handles to the shot, null keeps the whole
//              file; still: true for a photo, whose layer lasts as After Effects' own setting for stills says
//              (Preferences > Import > Still Footage), at most STILL s in a job of several clips, so that the
//              setting "Length of Composition" leaves the others room; a photo larger than the comp is scaled to fit it
//   job.project the project file the service saved the files next to, or missing; another project open now
//              stops the press before any change (project_changed)
//   job.undo   the undo step's name
//   job.until  the time on this Mac's clock (ms) after which the job is no longer good: Shot Library has stopped
//              waiting for it, so nothing is placed and the answer is late (js/main.js sets it)
// ShotLibraryHost.project() answers the open project's file as a JSON string ("" for a project not saved yet):
// js/main.js passes it to the service, which saves the files of the AE button next to that project.
// The answer is a JSON text: {"ok": true, "result": {target, placed, imported, reused, skipped, cut}} or
// {"ok": false, "error": {"code", "message"}}. Codes the service turns into its own messages: no_comp, past_end,
// no_file, import_failed, project_changed, late (server/hosts.py, HOST_ERRORS); any other error comes as "script" with its text.
// The comp is the one in the active Composition viewer, the one open on the timeline: app.project.activeItem alone
// is the item selected in the Project panel while that panel has the focus.

$.global.ShotLibraryHost = (function () {
    var STILL = 5;           // s a photo lasts at most among other clips of one press, like an edit's default still
    var HOP = Object.prototype.hasOwnProperty;
    var ESC = { "\"": "\\\"", "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t" };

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

    function tryGet(obj, key) {
        try { return obj[key]; } catch (e) { return undefined; }
    }

    // One undo step named `name`, with After Effects' error dialogs suppressed: a dialog would block After Effects
    // until someone clicks it.
    function inUndoGroup(name, fn) {
        var suppressed = false;
        var prevOnError = tryGet(app, "onError");
        var hooked = false;
        try { app.onError = function () {}; hooked = true; } catch (eH) { /* not critical */ }
        try { app.beginSuppressDialogs(); suppressed = true; } catch (e0) { /* not critical */ }
        app.beginUndoGroup(name);
        try {
            return fn();
        } finally {
            app.endUndoGroup();
            if (suppressed) { try { app.endSuppressDialogs(false); } catch (e1) { /* ignore */ } }
            if (hooked) { try { app.onError = prevOnError; } catch (e2) { /* ignore */ } }
        }
    }

    function sameItem(a, b) { return !!(a && b && a.id === b.id); }

    // The folder `name` directly inside `parent`, made when missing.
    function folderIn(parent, name) {
        for (var i = 1; i <= app.project.numItems; i++) {
            var it = app.project.item(i);
            if (it instanceof FolderItem && it.name === name && sameItem(it.parentFolder, parent)) { return it; }
        }
        var made = app.project.items.addFolder(name);
        if (!sameItem(made.parentFolder, parent)) { made.parentFolder = parent; }
        return made;
    }

    function Case(code) { this.code = code; }

    // The comp open in the active Composition viewer, or null. Making that viewer active turns activeItem into its
    // comp, whatever the Project panel has selected.
    function viewedComp() {
        var viewer = tryGet(app, "activeViewer");
        if (!viewer || viewer.type !== ViewerType.VIEWER_COMPOSITION) { return null; }
        try { viewer.setActive(); } catch (eV) { return null; }
        var item = app.project.activeItem;
        return item instanceof CompItem ? item : null;
    }

    // Scale of a picture that fits the comp: the smaller ratio of the sides, in %, or 100 for one that fits as it is.
    function fitScale(item, comp) {
        var w = item.width * (item.pixelAspect || 1);
        var h = item.height;
        var cw = comp.width * (comp.pixelAspect || 1);
        var ch = comp.height;
        if (!(w > 0 && h > 0 && cw > 0 && ch > 0) || (w <= cw && h <= ch)) { return 100; }
        return Math.min(cw / w, ch / h) * 100;
    }

    function openProject() {
        var f = app.project ? app.project.file : null;
        return f ? String(f.fsName) : "";
    }

    function placeAll(job) {
        var comp = viewedComp();
        if (!comp) { throw new Case("no_comp"); }
        var fd = comp.frameDuration;
        var snap = function (x) { return Math.round(x / fd) * fd; };
        var t = snap(comp.time);
        if (t > comp.duration - fd / 2) { throw new Case("past_end"); }

        // Every file before any change: a missing one stops the press with nothing done. found holds each clip's
        // paths that exist, in both Unicode forms when the disk has both.
        var found = [];
        var c, k;
        for (c = 0; c < job.clips.length; c++) {
            var forms = [];
            for (k = 0; k < job.clips[c].paths.length; k++) {
                var f = new File(String(job.clips[c].paths[k]));
                if (f.exists) { forms.push(f); }
            }
            if (!forms.length) { throw new Case("no_file"); }
            found.push(forms);
        }

        var folder = app.project.rootFolder;
        for (var b = 0; b < job.bin.length; b++) { folder = folderIn(folder, String(job.bin[b])); }

        // Footage already in the project by its file's path as After Effects spells it: importFile() would add
        // the same file again as a new item every time.
        var have = {};
        for (var n = 1; n <= app.project.numItems; n++) {
            var old = app.project.item(n);
            if (!(old instanceof FootageItem)) { continue; }
            var oldFile = null;
            try { oldFile = old.mainSource.file; } catch (eSrc) { oldFile = null; }
            if (oldFile && !have["p:" + oldFile.fsName]) { have["p:" + oldFile.fsName] = old; }
        }

        // Every footage item before any layer: a file After Effects can't import stops the press before the
        // timeline changes.
        var items = [];
        var imported = 0;
        var reused = 0;
        for (c = 0; c < job.clips.length; c++) {
            var footage = null;
            for (k = 0; k < found[c].length && !footage; k++) { footage = have["p:" + found[c][k].fsName] || null; }
            if (footage) {
                reused++;
            } else {
                var io = new ImportOptions(found[c][0]);
                try {
                    if (io.canImportAs(ImportAsType.FOOTAGE)) { io.importAs = ImportAsType.FOOTAGE; }
                } catch (eAs) { io = new ImportOptions(found[c][0]); }
                footage = app.project.importFile(io);
                if (!footage) { throw new Case("import_failed"); }
                footage.parentFolder = folder;
                have["p:" + found[c][0].fsName] = footage;
                imported++;
            }
            items.push(footage);
        }

        var placed = 0;
        var skipped = 0;
        var cut = 0;
        for (c = 0; c < job.clips.length; c++) {
            var clip = job.clips[c];
            // A clip that would start past the comp's end is not placed: a layer cannot start there.
            if (t > comp.duration - fd / 2) { skipped++; continue; }
            var still = clip.still === true;
            var trimmed = !still && typeof clip.inPoint === "number" && typeof clip.outPoint === "number" && clip.outPoint > clip.inPoint;
            var layer = comp.layers.add(items[c]);
            layer.startTime = t - (trimmed ? clip.inPoint : 0);
            // ExtendScript reads a ? b : c ? d : e as (a ? b : c) ? d : e, so conditions are never chained.
            var length = items[c].duration;
            if (trimmed) { length = clip.outPoint - clip.inPoint; }
            if (still) { length = layer.outPoint - layer.inPoint; }
            if (trimmed) {
                layer.inPoint = t;
                layer.outPoint = t + length;
            }
            if (still && job.clips.length > 1 && length > STILL + fd / 2) {
                layer.outPoint = layer.inPoint + STILL;
                length = STILL;
            }
            if (still) {
                var s = fitScale(items[c], comp);
                if (s < 100) {
                    var sc = layer.property("ADBE Transform Group").property("ADBE Scale");
                    var v = sc.value;
                    sc.setValue(v && v.length === 3 ? [s, s, v[2]] : [s, s]);
                }
            }
            // A layer may run past the comp's end, where none of it shows: the clip counts as cut short. A still has
            // nothing to cut: alone, with After Effects' setting "Length of Composition", its layer runs to the end.
            if (!still && t + length > comp.duration + fd / 2) { cut++; }
            placed++;
            // The next clip starts on the frame where this one ends; a length that isn't whole frames is rounded
            // down, so no empty frame is left between them.
            t = Math.floor(layer.outPoint / fd + 1e-6) * fd;
        }
        return { target: comp.name, placed: placed, imported: imported, reused: reused, skipped: skipped, cut: cut };
    }

    function place(job) {
        try {
            if (!job || !(job.clips instanceof Array) || !(job.bin instanceof Array)) {
                return ser({ ok: false, error: { code: "script", message: "the job has no clips or no folder" } });
            }
            if (typeof job.until === "number" && new Date().getTime() > job.until) {
                return ser({ ok: false, error: { code: "late", message: "" } });
            }
            // Before the undo group: a press stopped here leaves no empty step in Edit > Undo.
            if (typeof job.project === "string" && job.project !== "" && openProject() !== job.project) {
                throw new Case("project_changed");
            }
            var name = String(job.undo || "Shot Library").substring(0, 100);
            var result = inUndoGroup(name, function () { return placeAll(job); });
            return ser({ ok: true, result: result });
        } catch (e) {
            if (e instanceof Case) { return ser({ ok: false, error: { code: e.code, message: "" } }); }
            var text = "";
            try { text = e.toString() + (e.line ? " (line " + e.line + ")" : ""); } catch (eT) { text = "unknown error"; }
            return ser({ ok: false, error: { code: "script", message: text } });
        }
    }

    // The open project's file, absolute; "" when it isn't saved yet (no file) or there is none.
    function project() {
        try {
            return ser(openProject());
        } catch (e) {
            return ser("");
        }
    }

    return { place: place, project: project };
})();
