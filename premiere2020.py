"""Premiere Pro 2020 copies of projects made in a newer Premiere.

Premiere opens a project only if it was saved by the same or an older version: 2026's projects
(format 45) are refused by 2020 (format 38), and changing the number in the file is not enough
(tested 2026-12-02: "The project could not be loaded, it may be damaged"). So a copy is rebuilt
instead, the way Premiere moves projects between versions itself:

  1. the toolkit reads the newer project (prproj.py, no Premiere needed) and writes every timeline
     that has something on it as an FCP XML file (Adobe's interchange format, which 2020 reads):
     video and audio clips on the same tracks at the same times, markers, the timeline's size and
     frame rate from the recording; each timeline's captions as an .srt of their own
  2. a blank project saved by Premiere 2020 (premiere/blank-2020.prproj) is copied to
     "<name> (Premiere 2020).prproj" next to the original
  3. Premiere 2020 opens that copy, and the toolkit's Captions panel imports the XML and the
     captions (premiere/build-2020.jsx) and saves it

The original project is never changed. A copy shares the original's toolkit folder
(<name>_captions), so Shorts, caption edits and settings are the same in both.

What does not come across: effects, transitions, speed changes and Motion settings (scale,
position) on clips, titles/graphics, and caption styling. Premiere 2020 captions are the older
kind: one caption clip on the top video track, editable in Window > Captions.
"""
import gzip
import os
import re
import shutil
import time
from xml.sax.saxutils import escape

SUFFIX = " (Premiere 2020)"
FORMAT_2020 = 38                    # <Project ... Version="38"> = saved by Premiere Pro 2020 (14.x)
COPY_RE = re.compile(re.escape(SUFFIX) + r"$")


def template():
    import runtime
    return os.path.join(runtime.RES, "premiere", "blank-2020.prproj")


def project_format(path):
    """The format number a .prproj was saved with (38 = Premiere 2020, 45 = 2026), or None."""
    try:
        with gzip.open(path, "rb") as f:
            head = f.read(65536).decode("utf-8", "replace")
    except (OSError, EOFError):
        return None
    m = re.search(r'<Project ObjectID="1" ClassID="[^"]+" Version="(\d+)"', head)
    return int(m.group(1)) if m else None


def is_copy(path):
    return bool(COPY_RE.search(os.path.splitext(path)[0]))


def copy_path(project):
    """Where the 2020 copy of this project goes: next to it, same name + " (Premiere 2020)"."""
    stem = os.path.splitext(os.path.normpath(os.path.abspath(project)))[0]
    return stem + SUFFIX + ".prproj"


def files_dir(project):
    """Where the copy's XML and caption files are kept: <name> (Premiere 2020) files."""
    return os.path.splitext(copy_path(project))[0] + " files"


def opens_in_2020(path):
    f = project_format(path)
    return f is not None and f <= FORMAT_2020


def blank(dest):
    """A fresh, empty Premiere 2020 project at dest (copied from the template; the project's own
    'last known path' inside is pointed at dest)."""
    with gzip.open(template(), "rb") as f:
        xml = f.read().decode("utf-8")
    xml = re.sub(r"(<project\.settings\.lastknowngoodprojectpath>)[^<]*(</project\.settings\.lastknowngoodprojectpath>)",
                 lambda m: m.group(1) + escape("\\\\?\\" + dest) + m.group(2), xml)
    part = dest + ".part"
    with gzip.open(part, "wb") as f:
        f.write(xml.encode("utf-8"))
    os.replace(part, dest)
    return dest


# ---------- 1. the newer project as FCP XML + .srt ----------

def _seq_format(seq):
    """(width, height, "num/den") for the timeline: from its first video file."""
    import premiere_export as pe
    for it in seq.video:
        if it.path and os.path.exists(it.path):
            m = pe.media(it.path)
            if m["w"]:
                return m["w"], m["h"], m["fps"]
    return 1920, 1080, "30/1"


def _sequence_xml(xml_writer, seq, srt_dir, log):
    """One timeline as <sequence>; writes its captions to srt_dir. Returns (xml, srt path or None, counts)."""
    import premiere_export as pe
    from prproj import TICKS
    sec = lambda t: t / TICKS
    missing = sorted({it.path for it in seq.video + seq.audio if it.path and not os.path.exists(it.path)})
    if missing:
        log("  media not found (left out): " + "; ".join(missing))
    vtracks = []
    top = max([it.track for it in seq.video] or [0])
    for n in range(1, top + 1):
        items = [xml_writer.clip(os.path.basename(it.path), it.path, sec(it.start), sec(it.end), sec(it.src_in))
                 for it in seq.video if it.track == n and it.path and os.path.exists(it.path)]
        vtracks.append(pe.track(items))
    if seq.captions:
        vtracks.append(pe.track([]))                # the captions go on this empty top track
    groups = []
    for n in range(1, max([it.track for it in seq.audio] or [0]) + 1):
        groups.append([(os.path.basename(it.path), it.path, sec(it.start), sec(it.end), sec(it.src_in), True, None)
                       for it in seq.audio if it.track == n and it.path and os.path.exists(it.path)])
    atracks = pe.audio_tracks(xml_writer, groups)
    marks = [pe.marker(m.start_s, m.start_s + m.dur_s, m.name, "", xml_writer.rate) for m in seq.markers]
    srt = None
    if seq.captions:
        srt = pe.write_srt(os.path.join(srt_dir, pe.safe(seq.name) + ".srt"),
                           [(c.start_s, c.end_s, c.text or " ") for c in seq.captions])
    w, h, _ = _seq_format(seq)
    x = pe.sequence(xml_writer, seq.name, seq.end_s, vtracks, atracks, marks, (w, h))
    return x, srt, dict(video=len(seq.video), audio=len(seq.audio), captions=len(seq.captions), markers=len(seq.markers))


def export(project, log=print):
    """Write the XML + caption files for a 2020 copy of project. Returns (listing path, summary lines).
    The listing (for build-2020.jsx): the XML first, then one "SRT<tab>timeline<tab>file" per captioned timeline."""
    import premiere_export as pe
    from prproj import Project
    seqs = [s for s in Project(project).sequences() if s.video or s.audio]
    if not seqs:
        raise ValueError("%s has no timeline with anything on it." % os.path.basename(project))
    d = files_dir(project)
    os.makedirs(d, exist_ok=True)
    pe._INFO.clear()
    parts, rows, summary = [], [], []
    for s in seqs:
        w, h, fps = _seq_format(s)
        xw = pe.Xml(pe.Rate(fps))
        log("Timeline \"%s\" (%dx%d, %s fps)" % (s.name, w, h, fps))
        x, srt, n = _sequence_xml(xw, s, d, log)
        parts.append(x)
        if srt:
            rows.append("SRT\t%s\t%s" % (s.name, srt))
        summary.append("\"%s\": %d video clip(s), %d audio clip(s), %d caption(s), %d marker(s)"
                       % (s.name, n["video"], n["audio"], n["captions"], n["markers"]))
    folder = os.path.splitext(os.path.basename(project))[0]
    path = os.path.join(d, pe.safe(folder) + ".xml")
    part = path + ".part"
    with open(part, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n<xmeml version="4"><bin><name>%s</name>'
                '<children>%s</children></bin></xmeml>\n' % (escape(folder), "".join(parts)))
    path = pe.place(part, path)
    listing = os.path.join(d, "build.txt")
    with open(listing, "w", encoding="utf-8") as f:
        f.write("\n".join([path] + rows) + "\n")
    return listing, summary


# ---------- 2 + 3. Premiere 2020 builds the copy ----------

def run_build(listing, project, timeout=900):
    """Have the Captions panel in Premiere (with project open) import what the listing names and save.
    Returns (ok, message)."""
    import json
    import bridge
    import runtime
    wrapper = os.path.join(os.path.dirname(listing), "build.jsx")
    with open(wrapper, "w", encoding="utf-8") as f:
        f.write("var SHORTS_LIST = %s;\n$.evalFile(File(%s));\n" % (
            json.dumps(listing), json.dumps(os.path.join(runtime.RES, "premiere", "build-2020.jsx"))))
    return bridge.call("cep", dict(op="script", project=project, sequence="*", script=wrapper), timeout)


def _starter(start):
    """How Premiere 2020 is started (the toolkit's panels put in place first)."""
    import premiere_auto
    import premiere_install
    if start is not None:
        return start
    program = premiere_auto.exe(2020)
    if not program:
        raise premiere_auto.Problem("Premiere Pro 2020 isn't installed on this PC.")
    if not premiere_install.current():
        r = premiere_install.install()
        if not r["ok"]:
            raise premiere_auto.Problem("The toolkit's Premiere panels couldn't be put in place: " + " ".join(r["lines"][:-1]))
    return lambda path: premiere_auto.launch([program, path])


def open_in_2020(dest, say=print, stopped=lambda: False, start=None):
    """Get dest open in Premiere 2020 with the toolkit's Captions panel answering for it."""
    import bridge
    import premiere_auto
    start = _starter(start)
    is_open = lambda: premiere_auto._norm((bridge.panel("cep") or {}).get("project")) == premiere_auto._norm(dest)
    if is_open():
        return
    other = premiere_auto.running_version()
    if other and other[0] != 14:
        raise premiere_auto.Problem("Premiere %s is open. Close it, then try again - this is done in Premiere 2020."
                                    % premiere_auto.year_of(other))
    wait = premiere_auto.WAIT
    if other:                                    # 2020 already open: ask it to open dest
        say("Opening %s in Premiere 2020..." % os.path.basename(dest))
        end = time.time() + wait["panel"]
        while not bridge.connected("cep") and time.time() < end:
            time.sleep(0.5)
        if not bridge.connected("cep"):
            raise premiere_auto.Problem("Premiere 2020 is open but the toolkit's Captions panel isn't answering. "
                                        + premiere_auto.CAPTIONS_HELP_2020)
        bridge.call("cep", dict(op="script", project="", sequence="*", script=_open_script(dest)), wait["ask"])
    else:
        say("Starting Premiere 2020 with %s..." % os.path.basename(dest))
        start(dest)
    end = time.time() + wait["premiere"]
    while not is_open():
        if stopped():
            raise premiere_auto.Stopped()
        if time.time() > end:
            raise premiere_auto.Problem("Premiere 2020 didn't report %s open. If it shows a question, answer it; if the "
                                        "project is open, the Captions panel isn't: %s"
                                        % (os.path.basename(dest), premiere_auto.CAPTIONS_HELP_2020))
        time.sleep(0.5)


def make_copy(project, say=print, stopped=lambda: False, start=None):
    """Make (or make again) the Premiere 2020 copy of project. Returns the copy's path.
    Raises premiere_auto.Problem with what to do when Premiere 2020 or its panel is in the way."""
    import bridge
    import premiere_auto
    from prproj import Project
    project = os.path.normpath(os.path.abspath(project))
    if is_copy(project) or opens_in_2020(project):
        raise premiere_auto.Problem("%s already opens in Premiere 2020 - no copy needed." % os.path.basename(project))
    dest = copy_path(project)
    start = _starter(start)

    say("Reading %s..." % os.path.basename(project))
    listing, summary = export(project, say)
    for line in summary:
        say("  " + line)

    open_now = premiere_auto._norm((bridge.panel("cep") or {}).get("project")) == premiere_auto._norm(dest)
    if os.path.exists(dest) and open_now:
        raise premiere_auto.Problem("%s is open in Premiere. Close it there (File > Close Project), then try again - "
                                    "it is rebuilt from the original." % os.path.basename(dest))
    if os.path.exists(dest):
        keep = os.path.join(files_dir(project), "earlier copies")
        os.makedirs(keep, exist_ok=True)
        old = os.path.join(keep, os.path.basename(os.path.splitext(dest)[0]) + time.strftime(" %Y-%m-%d %H.%M.%S.prproj"))
        os.replace(dest, old)
        say("The copy made earlier was moved to %s." % old)
    blank(dest)
    open_in_2020(dest, say, stopped, start)
    wait = premiere_auto.WAIT

    say("Premiere 2020 is importing the timelines and captions...")
    ok, msg = run_build(listing, dest)
    if not ok:
        raise premiere_auto.Problem("Premiere 2020 couldn't build the copy: " + (msg or premiere_auto.CAPTIONS_HELP_2020))
    say(msg)
    end = time.time() + wait["saved"]
    while True:
        try:
            got = [s for s in Project(dest).sequences() if s.video or s.audio]
        except Exception:                        # noqa: BLE001 - being written right now
            got = []
        if got or time.time() > end:
            break
        time.sleep(1)
    if not got:
        raise premiere_auto.Problem("Premiere said it was done, but the saved copy has no timelines yet. "
                                    "Save it in Premiere (Ctrl+S), then check.")
    say("Saved %s - %d timeline(s). Open it with Premiere Pro 2020." % (os.path.basename(dest), len(got)))
    return dest


def _open_script(path):
    import json
    import tempfile
    p = os.path.join(tempfile.gettempdir(), "shorts-toolkit-open-2020.jsx")
    with open(p, "w", encoding="utf-8") as f:
        f.write("app.openDocument(%s, true, true, true); 'Opening.';\n" % json.dumps(path))
    return p


def shorts_project(folder, name, lines, say=print, stopped=lambda: False, start=None):
    """Step 6's "Send to Premiere" when the toolkit uses Premiere 2020: the Shorts go into
    "<name> - Shorts (Premiere 2020).prproj" in folder (made from the blank the first time; later
    sends add timelines to it, earlier ones stay). lines = import.txt (the XML, then .srt files).
    The animated caption template is a Premiere 2026 feature, so the drawn caption layer (V3) is
    what shows the captions here. Returns (project path, Premiere's message)."""
    import premiere_auto
    dest = os.path.normpath(os.path.join(folder, "%s - Shorts%s.prproj" % (name, SUFFIX)))
    if not os.path.exists(dest):
        blank(dest)
        say("Made %s." % os.path.basename(dest))
    open_in_2020(dest, say, stopped, start)
    say("Premiere 2020 is importing the Shorts...")
    ok, msg = run_build(os.path.join(folder, "import.txt"), dest)
    if not ok:
        raise premiere_auto.Problem("Premiere 2020 couldn't import the Shorts: " + (msg or premiere_auto.CAPTIONS_HELP_2020))
    return dest, msg
