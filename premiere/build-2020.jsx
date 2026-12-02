// Premiere Pro 2020: fill the open (blank) project from a list the toolkit wrote, then save it.
// Used for "Premiere 2020 copies" (premiere2020.py) and for Shorts sent to Premiere 2020.
//
// SHORTS_LIST (set by the small wrapper the toolkit writes) = a text file:
//   line 1      the FCP XML with the timelines
//   SRT<tab>timeline name<tab>file.srt   captions for that timeline (put on its top video track)
//   any other line = a file to import into the "Captions (text)" bin without placing it
// Written in ES3 (ExtendScript): no JSON, no let, and no unescaped / inside [] in a regex.

(function () {
    var p = app.project;
    if (!p || !p.path) return "No project is open in Premiere.";
    if (typeof SHORTS_LIST == "undefined") return "No list given.";
    var list = new File(SHORTS_LIST);
    if (!list.exists) return "The list is missing: " + SHORTS_LIST;
    var lines = [];
    list.encoding = "UTF-8";
    list.open("r");
    while (!list.eof) {
        var ln = list.readln();
        if (ln && ln.length) lines.push(ln);
    }
    list.close();
    if (!lines.length) return "The list is empty.";

    var xml = new File(lines[0]);
    if (!xml.exists) return "The timeline file is missing: " + xml.fsName;

    var before = {};
    for (var i = 0; i < p.sequences.numSequences; i++) before[p.sequences[i].sequenceID] = true;
    if (!p.importFiles([xml.fsName], true, p.rootItem, false)) return "Premiere couldn't import " + xml.name;
    var added = [];
    for (var n = 0; n < p.sequences.numSequences; n++) {
        if (!before[p.sequences[n].sequenceID]) added.push(p.sequences[n]);
    }
    if (!added.length) return "Premiere read " + xml.name + " but no timeline showed up.";

    function findChild(bin, name) {
        for (var k = bin.children.numItems - 1; k >= 0; k--) {
            if (bin.children[k].name == name) return bin.children[k];
        }
        return null;
    }
    function seqNamed(name) {
        for (var s = 0; s < added.length; s++) if (added[s].name == name) return added[s];
        return null;
    }

    var bin = null, placed = 0, notPlaced = [];
    for (var j = 1; j < lines.length; j++) {
        var parts = lines[j].split("\t");
        var path = parts.length == 3 ? parts[2] : lines[j];
        var f = new File(path);
        if (!f.exists) { notPlaced.push(File.decode(f.name) + " (missing)"); continue; }
        if (!bin) bin = findChild(p.rootItem, "Captions (text)") || p.rootItem.createBin("Captions (text)") || p.rootItem;
        if (!p.importFiles([f.fsName], true, bin, false)) { notPlaced.push(File.decode(f.name) + " (not imported)"); continue; }
        if (parts.length != 3) continue;
        var fname = File.decode(f.name);
        var item = findChild(bin, fname) || findChild(bin, fname.replace(/\.srt$/i, ""));
        var seq = seqNamed(parts[1]);
        if (!item || !seq) { notPlaced.push(File.decode(f.name)); continue; }
        try {
            var tr = seq.videoTracks[seq.videoTracks.numTracks - 1];
            tr.overwriteClip(item, 0);
            if (tr.clips.numItems) placed++;
            else notPlaced.push(File.decode(f.name));
        } catch (e) {
            notPlaced.push(File.decode(f.name) + " (" + e + ")");
        }
    }
    p.openSequence(added[0].sequenceID);
    p.save();
    var msg = "Imported " + added.length + " timeline" + (added.length == 1 ? "" : "s");
    if (placed) msg += ", captions placed on " + placed;
    if (notPlaced.length) msg += ". Captions not placed (they are in the Captions (text) bin - drag them onto the top video track): " + notPlaced.join(", ");
    return msg + ". Saved.";
})();
