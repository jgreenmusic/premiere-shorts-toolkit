"""Read (and carefully patch) Premiere Pro .prproj files.

A .prproj is gzipped XML. Everything here is read-only except `write_patched`,
which only ever rewrites exact numbers we located ourselves and always writes a
NEW file - the original project is never touched.
"""
import base64
import gzip
import os
import re
import struct
from dataclasses import dataclass, field

TICKS = 254016000000  # Premiere ticks per second

SYNCED_RE = re.compile(r"_captions-synced(?:-v(\d+))?$")
COPY_2020 = " (Premiere 2020)"     # premiere2020.py: "<name> (Premiere 2020).prproj" next to <name>.prproj
CAPTION_FILES = (".srt", ".scc", ".mcc", ".stl", ".vtt", ".xml", ".dfxp")


def base_stem(path):
    """The path without extension of the project whose toolkit data this one uses: a synced copy
    (<name>_captions-synced[-vN]) and a Premiere 2020 copy (<name> (Premiere 2020)) share their
    original's <name>_captions, <name>_shorts... folders."""
    stem = os.path.splitext(path)[0]
    if stem.endswith(COPY_2020):
        stem = stem[:-len(COPY_2020)]
    return SYNCED_RE.sub("", stem)


def original_of_copy(path):
    """For a Premiere 2020 copy: the newer project it was made from, if it is still there."""
    stem = os.path.splitext(path)[0]
    if not stem.endswith(COPY_2020):
        return None
    orig = stem[:-len(COPY_2020)] + ".prproj"
    return orig if os.path.exists(orig) else None


@dataclass
class AudioItem:
    track: int
    start: int          # timeline ticks
    end: int
    src_in: int         # source ticks
    src_out: int
    path: str

    @property
    def speed_ok(self):
        return (self.end - self.start) == (self.src_out - self.src_in)


@dataclass
class Caption:
    index: int
    start: int                      # timeline ticks
    end: int
    text: str
    # character spans in the XML of the four numbers we may rewrite
    spans: dict = field(default_factory=dict, repr=False)

    @property
    def start_s(self):
        return self.start / TICKS

    @property
    def end_s(self):
        return self.end / TICKS


VideoItem = AudioItem                # same shape: timeline span + source span + file


@dataclass
class Marker:
    start_s: float
    dur_s: float
    name: str


@dataclass
class Sequence:
    name: str
    audio: list
    captions: list
    caption_frame: int              # caption track frame duration, ticks
    video: list = field(default_factory=list)      # clips with real media (not graphics)
    markers: list = field(default_factory=list)    # sequence markers, sorted

    @property
    def end_s(self):
        return max([a.end for a in self.audio + self.video] or [0]) / TICKS


class Project:
    def __init__(self, path):
        self.path = path
        with gzip.open(path, "rb") as f:
            self.xml = f.read().decode("utf-8")
        self._index = {}
        for m in re.finditer(r'<(\w+) Object(?:ID|UID)="([^"]+)"', self.xml):
            self._index[m.group(2)] = (m.group(1), m.start())
        self._blobs = dict(re.findall(
            r'<FormattedTextData Encoding="base64" BinaryHash="([^"]+)">(.*?)</FormattedTextData>',
            self.xml, re.S))

    # -- low level ---------------------------------------------------------
    def _span(self, obj_id):
        tag, start = self._index[obj_id]
        return start, self.xml.find("</%s>" % tag, start)

    def _obj(self, obj_id):
        s, e = self._span(obj_id)
        return self.xml[s:e]

    def _ref(self, text, tag):
        m = re.search(r'<%s Object(?:Ref|URef)="([^"]+)"' % tag, text)
        return m.group(1) if m else None

    def _number_span(self, base, text, tag):
        """Absolute (start, end) of the digits inside the first <tag>...</tag>."""
        m = re.search(r"<%s>(-?\d+)</%s>" % (tag, tag), text)
        return (base + m.start(1), base + m.end(1)) if m else None

    def _media_path(self, source_id):
        media = self._ref(self._obj(source_id), "Media")
        m = re.search(r"<FilePath>([^<]*)</FilePath>", self._obj(media)) if media else None
        return m.group(1) if m else None

    # -- public ------------------------------------------------------------
    def sequences(self):
        out = []
        for m in re.finditer(r'<Sequence ObjectUID="([^"]+)"', self.xml):
            out.append(self._sequence(m.group(1)))
        self._borrow_captions(out)
        return out

    def _borrow_captions(self, seqs):
        """A Premiere 2020 copy holds its captions in Premiere 2020's older caption format, which
        this reader doesn't parse - so its timelines take the captions of the same timeline in the
        original project (same times: the copy was built from it). Their positions in the XML are
        the original's, so they are marked as not patchable (write_patched skips them)."""
        orig = original_of_copy(self.path)
        if not orig:
            return
        try:
            theirs = {s.name: s for s in Project(orig).sequences()}
        except (OSError, ValueError, EOFError):
            return
        for s in seqs:
            o = theirs.get(s.name)
            # the original's exact times win over the copy's .srt (rounded to the millisecond): caption
            # edits are keyed by start time, and a rounding difference would lose them
            if o and o.captions and (not s.captions or getattr(s, "from_srt", False)):
                s.captions = [Caption(c.index, c.start, c.end, c.text, dict.fromkeys(("Start", "End", "InPoint", "OutPoint", "clip_id")))
                              for c in o.captions]
                s.caption_frame = o.caption_frame

    def _tracks(self, group_id):
        return re.findall(r'<Track Index="\d+" Object(?:Ref|URef)="([^"]+)"', self._obj(group_id))

    def _items(self, track_id):
        return re.findall(r'<TrackItem Index="\d+" ObjectRef="(\d+)"', self._obj(track_id))

    def _sequence(self, uid):
        seq = self._obj(uid)
        name = re.search(r"<Name>([^<]*)</Name>", seq).group(1)
        groups = re.findall(r"<Second Object(?:Ref|URef)=\"([^\"]+)\"", seq)
        audio, captions, video, cap_frame, srt_clips = [], [], [], TICKS // 60, []
        for gid in groups:
            tag = self._index[gid][0]
            if tag == "VideoTrackGroup":
                for n, tid in enumerate(self._tracks(gid), 1):
                    for iid in self._items(tid):
                        if self._index[iid][0] == "VideoClipTrackItem":
                            try:
                                v = self._audio_item(n, iid)
                            except (AttributeError, KeyError, TypeError):
                                continue            # graphics/titles: no media
                            # a Premiere 2020 caption clip (an imported .srt on a video track) is not video
                            if v.path and v.path.lower().endswith(CAPTION_FILES):
                                srt_clips.append(v)
                            elif v.path:
                                video.append(v)
            elif tag == "AudioTrackGroup":
                for n, tid in enumerate(self._tracks(gid), 1):
                    for iid in self._items(tid):
                        if self._index[iid][0] == "AudioClipTrackItem":
                            audio.append(self._audio_item(n, iid))
            elif tag == "DataTrackGroup":
                fr = re.search(r"<FrameRate>(\d+)</FrameRate>", self._obj(gid))
                if fr:
                    cap_frame = int(fr.group(1))
                for tid in self._tracks(gid):
                    for iid in self._items(tid):
                        if self._index[iid][0] == "CaptionDataClipTrackItem":
                            captions.append(self._caption(iid))
        audio.sort(key=lambda a: (a.start, a.track))
        if not captions and srt_clips:
            captions = [_srt_caption(c) for c in _srt_captions(srt_clips)]
        captions.sort(key=lambda c: c.start)
        # A styled block is style strings then the text, text LAST: [font, text]
        # or, since Premiere added caption animation, [AnimationType, font, text].
        # Learn the style strings from multi-string blocks, strip them everywhere.
        style = {s for c in captions for b in c._strings if len(b) > 1 for s in b[:-1]}
        for i, c in enumerate(captions):
            c.index = i
            c.text = " ".join(b[-1] if len(b) > 1 else b[0] for b in c._strings
                              if b and (len(b) > 1 or b[0] not in style)).strip()
            del c._strings
        video.sort(key=lambda v: (v.start, v.track))
        out = Sequence(name, audio, captions, cap_frame, video, self._markers(seq))
        out.from_srt = bool(srt_clips) and all(getattr(c, "from_srt", False) for c in captions)
        return out

    def _markers(self, seq):
        import json
        mid = self._ref(seq.split("</MarkerOwner>")[0], "Markers") if "<MarkerOwner" in seq else None
        out = []
        if not mid:
            return out
        for r in re.findall(r'ObjectRef="(\d+)"', self._obj(mid)):
            m = re.search(r"<DVAMarker>(.*?)</DVAMarker>", self._obj(r), re.S)
            if not m:
                continue
            try:
                d = json.loads(m.group(1)).get("DVAMarker", {})
            except ValueError:
                continue
            start = int((d.get("mStartTime") or {}).get("ticks", 0)) / TICKS
            dur = int((d.get("mDuration") or {}).get("ticks", 0)) / TICKS
            out.append(Marker(start, dur, d.get("mName") or d.get("mComment") or ""))
        return sorted(out, key=lambda m: m.start_s)

    def _audio_item(self, track, iid):          # audio AND video clip items
        item = self._obj(iid)
        clip = self._obj(self._ref(self._obj(self._ref(item, "SubClip")), "Clip"))
        num = lambda t, s: _num(t, s)
        return AudioItem(track, num("Start", item), num("End", item),
                         num("InPoint", clip), num("OutPoint", clip),
                         self._media_path(self._ref(clip, "Source")))

    def _caption(self, iid):
        base, _ = self._span(iid)
        item = self._obj(iid)
        clip_id = self._ref(self._obj(self._ref(item, "SubClip")), "Clip")
        cbase, _ = self._span(clip_id)
        clip = self._obj(clip_id)
        spans = {"Start": self._number_span(base, item, "Start"),
                 "End": self._number_span(base, item, "End"),
                 "InPoint": self._number_span(cbase, clip, "InPoint"),
                 "OutPoint": self._number_span(cbase, clip, "OutPoint"),
                 "clip_id": clip_id}
        # Premiere leaves a value out when it is 0 (e.g. a caption at 0:00)
        val = lambda k: int(self.xml[spans[k][0]:spans[k][1]]) if spans[k] else 0
        strings = []
        for bid in re.findall(r'<BlockVectorItem Index="\d+" ObjectRef="(\d+)"', item):
            h = re.search(r'BinaryHash="([^"]+)"', self._obj(bid))
            if h and h.group(1) in self._blobs:
                strings.append(_caption_strings(base64.b64decode(self._blobs[h.group(1)])))
        cap = Caption(0, val("Start"), val("End"), "", spans)
        cap._strings = strings
        return cap

    def write_patched(self, captions, new_times, out_path):
        """new_times: {caption index: (start_ticks, end_ticks)}. Writes a new gzipped project.

        Each caption's timeline Start/End and its clip In/Out move by the same deltas,
        so clip duration always equals timeline duration (Premiere requires that).
        """
        seen = set()
        edits = []
        for c in captions:
            if c.index not in new_times:
                continue
            if not all(c.spans[k] for k in ("Start", "End", "InPoint", "OutPoint")):
                continue                  # a value Premiere left out (0): can't rewrite in place, skip
            if not c.spans.get("clip_id"):
                continue                  # borrowed from the original (a Premiere 2020 copy): not in this file
            if c.spans["clip_id"] in seen:
                raise RuntimeError("caption clip %s is shared - refusing to patch" % c.spans["clip_id"])
            seen.add(c.spans["clip_id"])
            ns, ne = new_times[c.index]
            val = lambda k: int(self.xml[c.spans[k][0]:c.spans[k][1]])
            new_in = val("InPoint") + (ns - c.start)
            new_out = val("OutPoint") + (ne - c.end)
            for k, v in (("Start", ns), ("End", ne), ("InPoint", new_in), ("OutPoint", new_out)):
                edits.append((c.spans[k], str(v)))
        edits.sort(key=lambda e: e[0][0], reverse=True)
        xml = self.xml
        for (s, e), v in edits:
            xml = xml[:s] + v + xml[e:]
        with gzip.open(out_path, "wb") as f:
            f.write(xml.encode("utf-8"))
        return len(edits) // 4


def _srt_captions(clips):
    """Premiere 2020 captions: each caption clip shows a stretch of an imported .srt. Read that file
    (if it is still there) and place its lines on the timeline. -> [(start ticks, end ticks, text)].
    Text retyped in Premiere's Captions panel lives in the project, not the file, so it isn't seen."""
    out = []
    for c in clips:
        if not c.path.lower().endswith(".srt") or not os.path.exists(c.path):
            continue
        with open(c.path, encoding="utf-8-sig", errors="replace") as f:
            blocks = re.split(r"\r?\n\s*\r?\n", f.read().strip())
        for b in blocks:
            m = re.search(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})", b)
            if not m:
                continue
            g = m.groups()
            t0 = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3].ljust(3, "0")) / 1000
            t1 = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7].ljust(3, "0")) / 1000
            text = " ".join(l.strip() for l in b[m.end():].strip().splitlines() if l.strip())
            s, e = round(t0 * TICKS), round(t1 * TICKS)
            if e <= c.src_in or s >= c.src_out:               # outside the part of the file this clip shows
                continue
            s, e = max(s, c.src_in), min(e, c.src_out)
            out.append((c.start + s - c.src_in, c.start + e - c.src_in, text))
    return out


def _srt_caption(t):
    c = Caption(0, t[0], t[1], "", dict.fromkeys(("Start", "End", "InPoint", "OutPoint", "clip_id")))
    c._strings = [[t[2]]] if t[2] else []
    c.from_srt = True
    return c


def _num(tag, text):
    """Integer inside <tag>; Premiere omits the tag when the value is 0."""
    m = re.search(r"<%s>(-?\d+)</%s>" % (tag, tag), text)
    return int(m.group(1)) if m else 0


# Premiere stores caption text as a FlatBuffer. Rather than depend on its
# undocumented schema, pull out the length-prefixed UTF-8 strings; the font
# name is the only other string in a block and is removed in _sequence().
def _flat_strings(blob):
    out = []
    for o in range(len(blob) - 4):
        n = struct.unpack_from("<I", blob, o)[0]
        if 0 < n < 1000 and o + 4 + n < len(blob) and blob[o + 4 + n] == 0:
            try:
                s = blob[o + 4:o + 4 + n].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if s.strip() and all(ch.isprintable() or ch in "\n\r" for ch in s):
                out.append(s)
    return out


def _caption_strings(blob):
    return _flat_strings(blob)
