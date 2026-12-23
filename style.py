"""Styled, subtly animated captions as an .ass subtitle file, burned in with ffmpeg.

Premiere's caption tracks can't animate, so the look lives here instead:
  - each caption pops in (fade + slight scale overshoot) and fades out
  - the word being spoken is highlighted (Whisper word times; estimated when unheard)
  - loud lines are a little bigger and warmer
  - screams grow letter by letter (screams.py), bigger, with a slight wobble
Everything is tunable in STYLE below.
"""
import os
import random
import re
import shutil
import subprocess
import sys

import numpy as np

import bleep
import captions as cap
import screams as sc

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.path.join(getattr(sys, "_MEIPASS", HERE), "fonts")     # bundled in the installed app

# Caption fonts: family name (what libass looks for) -> file. Bundled ones are free
# (OFL / Apache, licences in fonts/); the Windows ones are used only if this PC has them.
FONT_FILES = {
    "Montserrat Black": "Montserrat-Black.ttf", "Montserrat ExtraBold": "Montserrat-ExtraBold.ttf",
    "Poppins Black": "Poppins-Black.ttf", "Poppins ExtraBold": "Poppins-ExtraBold.ttf",
    "Anton": "Anton-Regular.ttf", "Bebas Neue": "BebasNeue-Regular.ttf", "Archivo Black": "ArchivoBlack-Regular.ttf",
    "Bangers": "Bangers-Regular.ttf", "Luckiest Guy": "LuckiestGuy-Regular.ttf", "Lilita One": "LilitaOne-Regular.ttf",
    "Titan One": "TitanOne-Regular.ttf", "Rubik Mono One": "RubikMonoOne-Regular.ttf",
    "Permanent Marker": "PermanentMarker-Regular.ttf",
}
SYSTEM_FONTS = {"Impact": "impact.ttf", "Arial Black": "ariblk.ttf", "Segoe UI Black": "seguibl.ttf",
                "Comic Sans MS": "comicbd.ttf"}
WINFONTS = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")


# -- fonts you added (step 5, Add a font): copied into the app's own folder, shared by every project
def my_fonts_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ShortsToolkit", "fonts")


def font_name(path):
    """The font's full name ("Oswald Bold"), which is what libass looks it up by. ValueError if
    the file isn't a .ttf / .otf font."""
    import struct
    try:
        with open(path, "rb") as f:
            data = f.read()
        if data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
            raise ValueError
        names = {}
        for i in range(struct.unpack(">H", data[4:6])[0]):
            tag, _, offset, _ = struct.unpack(">4sLLL", data[12 + i * 16:28 + i * 16])
            if tag != b"name":
                continue
            _, count, strings = struct.unpack(">HHH", data[offset:offset + 6])
            for n in range(count):
                pid, _, lang, nid, length, pos = struct.unpack(">6H", data[offset + 6 + n * 12:offset + 18 + n * 12])
                raw = data[offset + strings + pos:offset + strings + pos + length]
                text = raw.decode("utf-16-be" if pid in (0, 3) else "latin-1", "replace").strip()
                if nid in (1, 4) and text and (nid not in names or (pid, lang) == (3, 0x409)):
                    names[nid] = text
        name = names.get(4) or names.get(1)
    except (OSError, struct.error, ValueError):
        name = None
    if not name:
        raise ValueError("That isn't a font the toolkit can read (.ttf or .otf).")
    return name.replace(",", " ")                    # a comma would end the field in the subtitle file


_MINE = {}                                           # (path, changed) -> font name


def my_fonts():
    """{name: file} of the fonts you added."""
    out, d = {}, my_fonts_dir()
    try:
        files = sorted(os.listdir(d), key=str.lower)
    except OSError:
        return out
    for f in files:
        p = os.path.join(d, f)
        if not f.lower().endswith((".ttf", ".otf")):
            continue
        try:
            key = (p, os.path.getmtime(p))
            if key not in _MINE:
                _MINE[key] = font_name(p)
            out[_MINE[key]] = p
        except (OSError, ValueError):
            continue
    return out


def add_font(data, filename):
    """Keep a font file you picked. Returns its name; ValueError says what's wrong with it."""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in (".ttf", ".otf"):
        raise ValueError("Pick a .ttf or .otf font file.")
    d = my_fonts_dir()
    os.makedirs(d, exist_ok=True)
    part = os.path.join(d, "adding.part")
    with open(part, "wb") as f:
        f.write(data)
    try:
        name = font_name(part)
        safe = "".join(c if c.isalnum() or c in " -_" else "-" for c in name)
        os.replace(part, os.path.join(d, safe + ext))
    finally:
        if os.path.exists(part):
            os.remove(part)
    return name


def font_path(family):
    if family in FONT_FILES:
        return os.path.join(FONTS, FONT_FILES[family])
    if family in SYSTEM_FONTS and os.path.exists(os.path.join(WINFONTS, SYSTEM_FONTS[family])):
        return os.path.join(WINFONTS, SYSTEM_FONTS[family])
    return my_fonts().get(family)


def font_list():
    """Every font the Look tab can offer on this PC."""
    mine = list(my_fonts())
    return mine + [f for f in list(FONT_FILES) + list(SYSTEM_FONTS) if f not in mine and font_path(f)]


def copy_fonts(dst, st=None):
    """Put the bundled fonts (and the look's Windows font, if it uses one) where libass looks."""
    os.makedirs(dst, exist_ok=True)
    for f in os.listdir(FONTS):
        if f.endswith(".ttf"):
            shutil.copy2(os.path.join(FONTS, f), dst)
    # single captions and texts can use another font than the look, so every other font comes along
    for p in {font_path((st or {}).get("font", ""))} | {font_path(f) for f in SYSTEM_FONTS} | set(my_fonts().values()):
        if p and not p.startswith(FONTS):
            shutil.copy2(p, dst)

STYLE = dict(
    font="Montserrat Black",
    size=76,                 # px on a 1080x1920 frame
    outline=7, shadow=3,
    margin_v=560,            # distance from the bottom: clears the Shorts UI buttons
    margin_h=90,
    text="FFFFFF",           # RGB
    outline_col="000000",
    highlight="FFD23C",      # spoken word
    loud_col="FF8A3C",       # spoken word on a loud line
    loud_ratio=1.8,          # louder than normal talk by this -> "loud line"
    loud_scale=112,          # % size of loud lines
    scream_size=100,
    scream_col="FF5A3C",
    pop_ms=170,              # pop-in duration
    fade_in_ms=70, fade_out_ms=60,
)


def ass_color(rgb, alpha="00"):
    r, g, b = rgb[0:2], rgb[2:4], rgb[4:6]
    return "&H%s%s%s%s" % (alpha, b, g, r)


def ass_time(sec):
    sec = max(0.0, sec)
    cs = int(round(sec * 100))
    return "%d:%02d:%02d.%02d" % (cs // 360000, cs // 6000 % 60, cs // 100 % 60, cs % 100)


def main_style(st):
    """The caption line's style. With a background box, libass draws an opaque box
    (BorderStyle 3) in the box colour, padded by the outline width."""
    if st.get("box"):
        alpha = "%02X" % int(round((1 - float(st.get("box_opacity", 0.75))) * 255))
        border, outline, shadow = 3, max(8, int(st["size"] * .18)), 0
        out_col = back = ass_color(st.get("box_col", "000000"), alpha)
    else:
        border, outline, shadow = 1, st["outline"], st["shadow"]
        out_col, back = ass_color(st["outline_col"]), ass_color("000000", "80")
    return "Style: Main,%s,%d,%s,%s,%s,%s,0,0,0,0,100,100,%d,0,%d,%d,%d,2,%d,%d,%d,1" % (
        st["font"], st["size"], ass_color(st["text"]), ass_color(st["highlight"]), out_col, back,
        int(st.get("spacing", 0)), border, outline, shadow, st["margin_h"], st["margin_h"], st["margin_v"])


def wide_look(st):
    """The same look on a 1920x1080 frame: text a little smaller, near the bottom edge. Also the
    long video's chapter cards (Chapter style)."""
    w = dict(st, wide=True, size=int(st["size"] * 0.82), scream_size=int(st["scream_size"] * 0.85), margin_v=64, margin_h=160,
             outline=max(3, st["outline"] - 2))
    return w


def card_event(start, end, text, st):
    """A chapter title, top left, sliding nothing: it fades in and out over the footage."""
    return (start, end, "Chapter", "{\\fad(250,350)}" + esc(text))


def header(st):
    wide = st.get("wide")
    return "\n".join([
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: %d" % (1920 if wide else 1080),
        "PlayResY: %d" % (1080 if wide else 1920),
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        main_style(st),
        "Style: Scream,%s,%d,%s,%s,%s,%s,0,0,0,0,100,100,2,0,1,%d,%d,2,%d,%d,%d,1" % (
            st["font"], st["scream_size"], ass_color(st["scream_col"]), ass_color(st["scream_col"]),
            ass_color(st["outline_col"]), ass_color("000000", "80"),
            st["outline"] + 1, st["shadow"] + 1, 40, 40, st["margin_v"]),
        "Style: Laugh,%s,%d,%s,%s,%s,%s,0,0,0,0,100,100,1,0,1,%d,%d,2,%d,%d,%d,1" % (
            st["font"], int(st["size"] * 1.12), ass_color(st.get("laugh_col", "8AE3FF")),
            ass_color(st.get("laugh_col", "8AE3FF")), ass_color(st["outline_col"]), ass_color("000000", "80"),
            st["outline"], st["shadow"], 40, 40, st["margin_v"]),
        # texts you placed: everything about them is set on the line itself (text_events)
        "Style: Title,%s,%d,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,0,0,2,60,60,0,1" % (st["font"], st["size"]),
        "Style: TitleBox,%s,%d,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,3,0,0,2,60,60,0,1" % (st["font"], st["size"]),
    ] + (["Style: Chapter,%s,58,%s,%s,%s,%s,0,0,0,0,100,100,1,0,1,4,2,7,70,70,60,1" % (
        st["font"], ass_color(st["text"]), ass_color(st["text"]), ass_color(st["outline_col"]), ass_color("000000", "80"))] if wide else []) + [
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]) + "\n"


def esc(text):
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def word_times(c, m, start, end):
    """Start time of each display word: heard words use Whisper's time, the rest are
    spread between them by length."""
    shown = c.text.split()
    pos_of, p = [], 0
    for w in shown:                          # same token numbering as captions.align
        if cap.norm(w):
            pos_of.append(p)
            p += 1
        else:
            pos_of.append(None)
    heard = {pos: s for pos, s, e in (m.get("words") or [])}
    t = [heard.get(pos) if pos is not None else None for pos in pos_of]
    t = [None if x is None or not (start - 0.05 <= x < end) else x for x in t]
    if t and t[0] is None:
        t[0] = start
    # fill gaps by character length between known anchors
    i = 0
    while i < len(t):
        if t[i] is None:
            j = i
            while j < len(t) and t[j] is None:
                j += 1
            a = t[i - 1]
            b = t[j] if j < len(t) else end - 0.15 * (end - start)
            weights = [len(shown[k]) + 1 for k in range(i - 1, j)]
            total = sum(weights)
            acc = 0
            for k in range(i, j):
                acc += weights[k - i]
                t[k] = a + (b - a) * acc / total
            i = j
        i += 1
    for k in range(1, len(t)):               # never go backwards
        t[k] = max(t[k], t[k - 1])
    return shown, t


def caption_events(c, m, start, end, loud, st, highlight=True):
    shown, times = word_times(c, m, start, end)
    if st.get("punct", "keep") != "keep":            # drop punctuation, keep each word's time
        kept = [(cap.strip_punct(w, st["punct"]), t) for w, t in zip(shown, times)]
        kept = [(w, t) for w, t in kept if w]
        shown, times = [w for w, _ in kept], [t for _, t in kept]
    shown = bleep.caption_words(shown, st.get("bleep") or {})     # censor mode, off by default
    if not shown:
        return []
    case = st.get("case", "as_said")
    if (loud and st.get("loud_caps", True)) or case == "upper":
        shown = [w.upper() for w in shown]
    elif case == "lower":
        shown = [w.lower() for w in shown]
    n = int(st.get("words") or 0)                    # words on screen at once (0 = the whole caption)
    if not n or n >= len(shown):
        return line_events(shown, times, start, end, loud, st, highlight)
    ev = []
    for i in range(0, len(shown), n):
        a = start if i == 0 else times[i]
        b = times[i + n] if i + n < len(shown) else end
        if b - a > 0.01:
            ev += line_events(shown[i:i + n], times[i:i + n], a, b, loud, st, highlight)
    return ev


def anim_in(st, scale):
    """Tags that bring a line on screen, ending at `scale` %."""
    kind, p, f = st.get("anim", "pop"), st["pop_ms"], st["fade_in_ms"]
    if kind == "none":
        return "\\fscx%d\\fscy%d" % (scale, scale)
    if kind == "fade":
        return "\\fad(%d,0)\\fscx%d\\fscy%d" % (f * 2, scale, scale)
    if kind == "bounce":
        p = int(p * 1.4)
        return ("\\fad(%d,0)\\fscx70\\fscy70\\t(0,%d,\\fscx%d\\fscy%d)\\t(%d,%d,\\fscx%d\\fscy%d)\\t(%d,%d,\\fscx%d\\fscy%d)"
                % (f, int(p * .45), scale * 1.16, scale * 1.16, int(p * .45), int(p * .75), scale * .95, scale * .95,
                   int(p * .75), p, scale, scale))
    return ("\\fad(%d,0)\\fscx88\\fscy88\\t(0,%d,\\fscx104\\fscy104)\\t(%d,%d,\\fscx%d\\fscy%d)"
            % (f, int(p * .6), int(p * .6), p, scale, scale))


# -- movement -----------------------------------------------------------------------------
# Every way a line can come in, as (share of the time, size, tilt) steps plus where it starts
# from in px (right, down). "pop", "bounce", "fade" and "none" are the first four, drawn by anim_in.
MOVES_IN = {
    "slide_up":    dict(time=1.3, steps=[], frm=(0, 150)),
    "drop":        dict(time=1.3, steps=[], frm=(0, -150)),
    "slide_left":  dict(time=1.4, steps=[], frm=(420, 0)),
    "slide_right": dict(time=1.4, steps=[], frm=(-420, 0)),
    "slam":        dict(time=1.0, steps=[(0, 1.9, 0), (.7, .94, 0), (1, 1, 0)]),
    "grow":        dict(time=1.6, steps=[(0, .2, 0), (1, 1, 0)]),
    "swing":       dict(time=2.4, steps=[(0, .9, -9), (.3, 1.03, 6), (.6, 1, -3), (1, 1, 0)]),
    "shake":       dict(time=2.6, steps=[(0, 1.1, 5), (.2, 1.1, -5), (.4, 1.06, 4), (.6, 1.04, -3), (.8, 1.02, 2), (1, 1, 0)]),
    "bounce":      dict(time=1.4, steps=[(0, .7, 0), (.45, 1.16, 0), (.75, .95, 0), (1, 1, 0)]),
    "words":       dict(time=0, steps=[]),           # each word appears when it is said (line_events)
}
OUTS = ("fade", "none", "shrink", "grow", "drop")


def frame_size(st):
    return (1920, 1080) if st.get("wide") else (1080, 1920)


_WIDTHS = {}                                         # font name -> function(text) = width at size 1, or None


def text_width(family, text):
    """How wide a line is, per px of font size, as libass draws it (kerning left out); None if unknown."""
    import struct
    if family not in _WIDTHS:
        _WIDTHS[family] = None
        try:
            with open(font_path(family), "rb") as f:
                data = f.read()
            tab = {}
            for i in range(struct.unpack(">H", data[4:6])[0]):
                tag, _, o, _ = struct.unpack(">4sLLL", data[12 + i * 16:28 + i * 16])
                tab[tag] = o
            asc, desc = struct.unpack(">HH", data[tab[b"OS/2"] + 74:tab[b"OS/2"] + 78])      # libass sizes a font by these
            n = struct.unpack(">H", data[tab[b"hhea"] + 34:tab[b"hhea"] + 36])[0]
            adv = [struct.unpack(">H", data[tab[b"hmtx"] + 4 * i:tab[b"hmtx"] + 4 * i + 2])[0] for i in range(n)]
            c, glyph = tab[b"cmap"], {}
            for i in range(struct.unpack(">H", data[c + 2:c + 4])[0]):
                t = c + struct.unpack(">L", data[c + 8 + i * 8:c + 12 + i * 8])[0]
                if struct.unpack(">H", data[t:t + 2])[0] != 4:
                    continue
                seg = struct.unpack(">H", data[t + 6:t + 8])[0] // 2
                at = lambda k, sign="H": struct.unpack(">%d%s" % (seg, sign), data[t + 14 + k:t + 14 + k + seg * 2])
                ends, starts, deltas, offs = at(0), at(seg * 2 + 2), at(seg * 4 + 2), at(seg * 6 + 2)
                for j in range(seg):
                    for ch in range(starts[j], min(ends[j], 0xFFFE) + 1):
                        g = ch
                        if offs[j]:
                            p = t + 16 + seg * 6 + j * 2 + offs[j] + (ch - starts[j]) * 2
                            g = struct.unpack(">H", data[p:p + 2])[0]
                        glyph[ch] = (g + deltas[j]) & 0xFFFF if g or not offs[j] else 0
            if glyph and asc + desc:
                _WIDTHS[family] = lambda s: sum(adv[min(glyph.get(ord(x), 0), n - 1)] for x in s) / (asc + desc)
        except (OSError, TypeError, KeyError, IndexError, struct.error):
            pass
    fn = _WIDTHS[family]
    return fn(text) if fn else None


def keep_lines(shown, st, scale):
    """A line that is drawn much bigger for a moment would break into other lines and back while it
    moves. Returns ("\\q2", index of the word a new line starts at or None) to hold the line breaks
    of its normal size, or ("", None) when there is no need, or no telling."""
    if st.get("anim") not in ("slam", "shake", "swing") and st.get("anim_out") != "grow":
        return "", None
    k = st["size"] * scale / 100.0 * (1.18 if st.get("hl_mode") == "bigger" else 1.0) * 1.03
    room = frame_size(st)[0] - 80 - 4 * st["outline"]

    def wide(words):
        out = 0
        for line in " ".join(words).split("\n"):
            w = text_width(st["font"], line)
            if w is None:
                return 1e9
            out = max(out, w * k + int(st.get("spacing", 0)) * len(line))
        return out
    if wide(shown) <= room:
        return "\\q2", None
    halves = [(max(wide(shown[:i]), wide(shown[i:])), i) for i in range(1, len(shown))]
    if halves and min(halves)[0] <= room:
        return "\\q2", min(halves)[1]
    return "", None


def place_of(st):
    """(x, y) of the bottom middle of a line."""
    w, h = frame_size(st)
    return int(round(w * float(st.get("x", 50)) / 100)), h - int(st["margin_v"])


def moved_in(st, scale, d):
    """Tags for a line d ms into its way in, for the MOVES_IN kinds: size, tilt, position and the
    fade, carrying on from exactly where the animation is. Returns (tags, fade in ms left)."""
    m, tilt = MOVES_IN[st["anim"]], float(st.get("tilt") or 0)
    total = st["pop_ms"] * m["time"]
    f = max(0, int((st["fade_in_ms"] if m["time"] else 0) - d))
    size = "\\fscx%d\\fscy%d"
    turn = lambda r: "\\frz%.1f" % (r + tilt) if tilt or m["steps"] else ""
    steps = m["steps"]
    if not steps or d >= total:
        tags = size % (scale, scale) + turn(0)
    else:
        at = d / total
        i = max(k for k, s in enumerate(steps) if s[0] <= at)
        a, b = steps[i], steps[min(i + 1, len(steps) - 1)]
        part = (at - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0
        now = [a[k] + (b[k] - a[k]) * part for k in (1, 2)]
        tags = size % (now[0] * scale, now[0] * scale) + turn(now[1])
        t0 = 0
        for s in steps[i + 1:]:
            t1 = int(s[0] * total - d)
            tags += "\\t(%d,%d,%s%s)" % (t0, t1, size % (s[1] * scale, s[1] * scale), turn(s[2]))
            t0 = t1
    if m.get("frm"):
        x, y = place_of(st)
        left = max(0.0, 1 - d / total) if total else 0
        left = left * left                           # most of the way is covered early, then it settles
        if left > 0.001:
            tags += "\\move(%d,%d,%d,%d,0,%d)" % (x + m["frm"][0] * left, y + m["frm"][1] * left, x, y, max(1, total - d))
        else:
            tags += "\\pos(%d,%d)" % (x, y)
    return tags, f


def placed(st):
    """Does this line need its own position? (moved sideways, tilted, or told where to be)"""
    return bool(st.get("placed") or float(st.get("tilt") or 0) or float(st.get("x", 50)) != 50)


def with_place(tags, st):
    """Add position and tilt, unless the animation set them already."""
    if placed(st) and "\\pos(" not in tags and "\\move(" not in tags:
        tags += "\\pos(%d,%d)" % place_of(st)
    if float(st.get("tilt") or 0) and "\\frz" not in tags:
        tags += "\\frz%.1f" % float(st["tilt"])
    return tags


def way_out(st, scale, dur):
    """(tags, fade out ms) for the last dur ms of a line."""
    kind = st.get("anim_out", "fade")
    ms = min(int(st["fade_out_ms"] * 2.6 * st["pop_ms"] / 170.0), max(1, int(dur * .6)))
    if kind == "none":
        return "", 0
    if kind == "shrink":
        return "\\t(%d,%d,\\fscx5\\fscy5)" % (dur - ms, dur), int(ms * .5)
    if kind == "grow":
        return "\\t(%d,%d,\\fscx%d\\fscy%d)" % (dur - ms, dur, scale * 1.5, scale * 1.5), ms
    if kind == "drop":                               # tips over and falls out of view
        return "\\t(%d,%d,\\frz%.1f\\fscx%d\\fscy%d)" % (dur - ms, dur, float(st.get("tilt") or 0) - 24, scale * .5, scale * .5), ms
    return "", st["fade_out_ms"]


def own_tags(st):
    """Font, size, colours and outline written on the line itself: a caption with its own style."""
    t = "\\fn%s\\fs%d\\fsp%d\\1c%s" % (st["font"], st["size"], int(st.get("spacing", 0)), ass_color(st["text"]))
    if st.get("title_box"):
        a = "%02X" % int(round((1 - float(st.get("box_opacity", 0.75))) * 255))
        return t + "\\3c%s\\3a&H%s&\\bord%d\\shad0" % (ass_color(st.get("box_col", "000000")), a, max(8, int(st["size"] * .18)))
    if st.get("box"):
        return t
    return t + "\\3c%s\\bord%d\\shad%d" % (ass_color(st["outline_col"]), st["outline"], st["shadow"])


def text_events(texts, cfg):
    """The texts you placed on a Short: [{start, end, text, look}] as events of their own. They
    can be up at the same time as captions, so they stay out of "one caption at a time"."""
    out = []
    for x in texts or []:
        body, a, b = (x.get("text") or "").strip(), float(x["start"]), float(x["end"])
        if not body or b - a < 0.05:
            continue
        st = applied(dict(look(cfg), anim="pop", anim_out="fade", tilt=0, x=50, margin_v=1420, box=False, box_opacity=1.0), x.get("look"))
        st.update(own=True, placed=True, title_box=bool(st.get("box")), line_col=None)
        if st.get("case") == "upper":
            body = body.upper()
        elif st.get("case") == "lower":
            body = body.lower()
        if st["anim"] == "words":                    # nobody says a placed text: spread its words over the first part
            shown = body.replace("\n", " \n ").split(" ")
            step = min(0.35, (b - a) * .6 / max(1, len(shown)))
            times = [a + i * step for i in range(len(shown))]
        else:
            shown, times = [body], [a]
        out += [(s, e, "TitleBox" if st["title_box"] else "Title", t) for s, e, _, t in line_events(shown, times, a, b, False, st, False)]
    return out


def word_tags(w, on, col, st, scale):
    """One word, lit up (`on`) the way the look's highlight style says."""
    w = esc(w)
    if not on:
        return w
    mode, text = st.get("hl_mode", "color"), ass_color(st["text"])
    if mode == "bigger":
        big = int(scale * 1.18)
        return "{\\1c%s\\fscx%d\\fscy%d}%s{\\1c%s\\fscx%d\\fscy%d}" % (ass_color(col), big, big, w, text, scale, scale)
    if mode == "box":          # a thick outline in the highlight colour reads as a rounded box behind the word
        pad = max(10, int(st["size"] * .16))
        return "{\\3c%s\\bord%d\\shad0\\1c%s}%s{\\3c%s\\bord%d\\shad%d\\1c%s}" % (
            ass_color(col), pad, ass_color(st.get("hl_text", st["text"])), w,
            ass_color(st["outline_col"]), st["outline"], st["shadow"], text)
    return "{\\1c%s}%s{\\1c%s}" % (ass_color(col), w, text)


def line_events(shown, times, start, end, loud, st, highlight=True):
    """One line on screen from start to end, re-drawn at each spoken word to move the highlight."""
    col = st["loud_col"] if loud else st["highlight"]
    mode = st.get("hl_mode", "color") if highlight else "none"
    if st.get("record") is not None:                 # the same line for the Premiere template (ae_template.clips)
        st["record"].append(dict(start=start, end=end, words=list(shown), times=list(times), loud=loud, col=col,
                                 own={k: st[k] for k in ("font", "size", "outline", "outline_col", "shadow", "margin_v", "anim") if k in st}
                                 if st.get("own") else None,
                                 text_col=st["text"], hl_text=st.get("hl_text", st["text"]), mode=mode))
    scale = st["loud_scale"] if loud else 100
    intro = anim_in(st, scale)
    base = "\\fscx%d\\fscy%d" % (scale, scale)
    out = "\\fad(0,%d)" % st["fade_out_ms"]
    by_word = st.get("anim") == "words"
    hold, turn = keep_lines(shown, st, scale)
    if mode == "none" and not by_word:
        steps = [(start, end, None)]
    else:
        steps = [(times[k], times[k + 1] if k + 1 < len(times) else end, k) for k in range(len(times))]
        steps = [s for s in steps if s[1] - s[0] > 0.01] or [(start, end, None)]
        steps[0] = (start, steps[0][1], steps[0][2])
    ev = []
    for n, (a, b, k) in enumerate(steps):
        words = [word_tags(w, mode != "none" and k is not None and (i == k or (mode == "fill" and i < k)), col, st, scale)
                 for i, w in enumerate(shown)]
        if by_word and k is not None and k + 1 < len(words):     # not said yet: there, but not to be seen, so the line never moves
            words[k + 1] = "{\\alpha&HFF&}" + words[k + 1]
        d = int((a - start) * 1000)
        # a highlight step that starts mid-pop continues the pop instead of snapping
        if st.get("anim") in MOVES_IN and (n or st["anim"] != "bounce"):
            head, fi = moved_in(st, scale, d)
            head += "\\fad(%d,0)" % fi if fi else ""
        elif n == 0:
            head = intro
        elif st.get("anim", "pop") == "pop" and d < st["pop_ms"]:
            head = pop_from(d, st, loud)
        else:
            head = base
        tags = with_place(head, st)
        if n == len(steps) - 1:
            if st.get("anim_out", "fade") == "fade":
                tags += out
            else:
                more, fo = way_out(st, scale, max(1, int((b - a) * 1000)))
                tags += more + ("\\fad(0,%d)" % fo if fo else "")
        if st.get("own"):
            tags = own_tags(st) + tags
        fads = [x.split(")")[0].split(",") for x in tags.split("\\fad(")[1:]]
        if len(fads) == 2:                           # a line can only have one: in and out go together
            for x in fads:
                tags = tags.replace("\\fad(%s)" % ",".join(x), "", 1)
            tags += "\\fad(%s,%s)" % (fads[0][0], fads[1][1])
        if st.get("line_col"):                       # a speaker's colour on a line with no highlight
            tags = "\\1c%s" % ass_color(st["line_col"]) + tags
        body = " ".join(words) if turn is None else " ".join(words[:turn]) + "\\N" + " ".join(words[turn:])
        ev.append((a, b, "Main", "{%s%s}%s" % (hold, tags, body)))
    return ev


def speaker_look(st, col, highlight=True):
    """The look for one caption said by someone with colour `col`: their colour lights the
    spoken word (or its box, or the whole line when nothing is highlighted). Loud lines keep it
    too - bigger and in capitals as before - so a shout still shows who shouted."""
    if not col:
        return st
    import speakers
    s = dict(st, highlight=col, loud_col=col)
    if st.get("hl_mode") == "box":
        s["hl_text"] = speakers.text_on(col)
    if not highlight:
        s["text"] = s["line_col"] = col
    return s


def pop_from(d, st, loud):
    """Pop-in tags for a step that starts d ms into the pop animation."""
    end = st["loud_scale"] if loud else 100
    peak_t = int(st["pop_ms"] * .6)
    if d < peak_t:
        now = 88 + (104 - 88) * d / peak_t
        tags = "\\fscx%d\\fscy%d\\t(0,%d,\\fscx104\\fscy104)\\t(%d,%d,\\fscx%d\\fscy%d)" % (
            now, now, peak_t - d, peak_t - d, st["pop_ms"] - d, end, end)
    else:
        now = 104 + (end - 104) * (d - peak_t) / (st["pop_ms"] - peak_t)
        tags = "\\fscx%d\\fscy%d\\t(0,%d,\\fscx%d\\fscy%d)" % (now, now, st["pop_ms"] - d, end, end)
    if d < st["fade_in_ms"]:
        tags += "\\fad(%d,0)" % (st["fade_in_ms"] - d)
    return tags


def scream_events(cues, st, seed):
    rnd = random.Random(seed)
    ev = []
    for n, (a, b, text) in enumerate(cues):
        grow = 100 + int(12 * n / max(1, len(cues) - 1))
        tilt = rnd.uniform(-2.0, 2.0) if st.get("scream_tilt", True) else 0.0
        tags = "\\frz%.1f\\fscx%d\\fscy%d" % (tilt, grow, grow)
        if n == 0:
            tags += "\\fad(50,0)"
        if n == len(cues) - 1:
            tags += "\\t(0,120,\\fscx%d\\fscy%d)\\fad(0,80)" % (grow + 6, grow + 6)
        ev.append((a, b, "Scream", "{%s}%s" % (tags, esc(text))))
    return ev


def held_events(cues, st):
    """A soft drawn-out sound in the Main style, one more letter per cue, no wobble."""
    ev = []
    for n, (a, b, text) in enumerate(cues):
        tags = ""
        if n == 0:
            tags += "\\fad(%d,0)" % st["fade_in_ms"]
        if n == len(cues) - 1:
            tags += "\\fad(0,%d)" % st["fade_out_ms"]
        ev.append((a, b, "Main", ("{%s}" % tags if tags else "") + esc(text)))
    return ev


def look(cfg):
    """STYLE with the project's own settings (toolkit.json "look") on top."""
    st = applied(dict(STYLE), (cfg or {}).get("look", {}))
    st["bleep"] = bleep.settings(cfg)
    return st


def applied(st, lk):
    """A style with some look settings changed: the project's, one Short's, or one caption's."""
    lk = {k: v for k, v in (lk or {}).items() if v is not None}
    st = dict(st)
    st.update(size=int(lk.get("size", st["size"])), margin_v=int(lk.get("position", st["margin_v"])),
              text=lk.get("text", st["text"]), highlight=lk.get("highlight_col", st["highlight"]),
              loud_col=lk.get("loud_col", st["loud_col"]), scream_col=lk.get("scream_col", st["scream_col"]),
              laugh_col=lk.get("laugh_col", st.get("laugh_col", "8AE3FF")))
    if font_path(lk.get("font", "")):
        st["font"] = lk["font"]
    for key in ("case", "hl_mode", "anim", "anim_out", "box_col", "outline_col", "hl_text"):
        if lk.get(key):
            st[key] = lk[key]
    for key, kind in (("words", int), ("outline", int), ("shadow", int), ("spacing", int), ("box_opacity", float),
                      ("x", float), ("tilt", float), ("loud_scale", int), ("loud_caps", bool), ("scream_tilt", bool)):
        if lk.get(key) is not None:
            st[key] = kind(lk[key])
    if lk.get("anim_ms"):
        st["pop_ms"] = max(40, min(1500, int(lk["anim_ms"])))
    st["box"] = bool(lk.get("box", st.get("box", False)))
    st["scream_size"] = int(round(st["size"] * 1.32))
    st["punct"] = lk.get("punct", st.get("punct", "keep"))
    return st


def own_style(st, lk):
    """The style of one caption you styled by itself (its "look" in caption_edits / caption_adds)."""
    lk = {k: v for k, v in (lk or {}).items() if v is not None and k != "box"}
    if not lk:
        return st
    out = dict(applied(st, lk), own=True)
    out["loud_col"] = lk.get("highlight_col", out["loud_col"])
    if "position" in lk or "x" in lk:
        out["placed"] = True
    return out


# Ready-made looks, styled after what's common on Shorts / TikTok / Reels. A preset only
# sets these keys - position, scream/laugh colours, punctuation and censoring stay yours.
PRESET_KEYS = ("font", "size", "case", "words", "text", "highlight", "highlight_col", "hl_mode", "hl_text",
               "outline", "outline_col", "shadow", "box", "box_col", "box_opacity", "anim", "spacing", "loud_lines",
               "anim_out", "anim_ms", "x", "tilt", "loud_scale", "loud_caps", "scream_tilt")
_BASE = dict(font="Montserrat Black", size=76, case="as_said", words=0, text="FFFFFF", highlight=True,
             highlight_col="FFD23C", hl_mode="color", hl_text="FFFFFF", outline=7, outline_col="000000",
             shadow=3, box=False, box_col="000000", box_opacity=0.75, anim="pop", spacing=0, loud_lines=True,
             anim_out="fade", anim_ms=170, x=50, tilt=0, loud_scale=112, loud_caps=True, scream_tilt=True)
PRESETS = [
    ("Classic", "The toolkit's original: bold white, yellow spoken word, soft pop.", {}),
    ("Bold Pop", "Big capitals, 2 words at a time, the spoken word grows in green. The podcast-clip look.",
     dict(size=96, case="upper", words=2, highlight_col="3CFF6E", hl_mode="bigger", outline=9, anim="bounce")),
    ("One Word", "One huge word at a time, punched in. Fast and hypnotic.",
     dict(font="Anton", size=130, case="upper", words=1, highlight=False, outline=10, anim="bounce", spacing=2)),
    ("Word Box", "3 words, the spoken word sits in a coloured box.",
     dict(font="Poppins Black", size=80, words=3, highlight_col="7B5CFF", hl_mode="box", outline=6, shadow=0)),
    ("Karaoke", "Words fill in yellow as they're said.",
     dict(font="Poppins Black", size=80, words=4, highlight_col="FFE14D", hl_mode="fill", anim="fade")),
    ("TikTok Box", "Black text on a white box, like TikTok's own text.",
     dict(font="Montserrat ExtraBold", size=66, text="111111", highlight=False, box=True, box_col="FFFFFF",
          box_opacity=1.0, anim="fade", outline_col="FFFFFF", shadow=0)),
    ("Dark Box", "White text on a see-through black box. Easy to read over busy gameplay.",
     dict(font="Montserrat ExtraBold", size=70, box=True, box_col="000000", box_opacity=0.6, hl_mode="color", anim="fade")),
    ("Meme", "Classic meme caps: white, heavy black outline, no animation.",
     dict(font="Impact" if font_path("Impact") else "Anton", size=96, case="upper", highlight=False,
          outline=10, shadow=0, anim="none", spacing=1)),
    ("Comic", "Comic-book yellow capitals that bounce.",
     dict(font="Bangers", size=104, case="upper", words=3, text="FFE14D", highlight_col="FFFFFF",
          outline=9, anim="bounce", spacing=3)),
    ("Gamer", "Chunky rounded capitals, cyan spoken word.",
     dict(font="Luckiest Guy", size=88, case="upper", words=3, highlight_col="3CF0FF", outline=9, anim="pop")),
    ("Minimal", "Small, clean, no outline - just a soft shadow and a fade.",
     dict(font="Poppins ExtraBold", size=60, highlight=False, outline=0, shadow=5, anim="fade", loud_lines=False)),
    ("Marker", "Hand-written marker, white with an orange spoken word.",
     dict(font="Permanent Marker", size=84, highlight_col="FF8A3C", outline=6, anim="pop")),
]


def preset_look(name, presets=None):
    """The look keys a preset sets (built-in or one of yours: {name: keys})."""
    for n, _, keys in PRESETS:
        if n == name:
            return dict(_BASE, **keys, preset_name=n)
    if presets and name in presets:
        return dict(_BASE, **{k: v for k, v in presets[name].items() if k in PRESET_KEYS}, preset_name=name)
    return None


def laugh_events(cues, st):
    """Each new syllable gives the laugh a small bounce (106% -> 100%)."""
    ev = []
    for n, (a, b, text) in enumerate(cues):
        tags = "\\fscx106\\fscy106\\t(0,110,\\fscx100\\fscy100)"
        first, last = n == 0, n == len(cues) - 1
        if first or last:
            tags += "\\fad(%d,%d)" % (60 if first else 0, 90 if last else 0)
        ev.append((a, b, "Laugh", "{%s}%s" % (tags, esc(text))))
    return ev


def readable(text):
    """Seconds a caption needs on screen to be read: 0.5 s, more for longer text, 1.5 s at most."""
    return min(1.5, max(0.5, len(text) / 20.0))


def hold_for_speech(events, holds):
    """A laugh that starts while a spoken caption has only just appeared waits until the
    caption has been up long enough to read (the rule "one caption at a time" used to cut the
    caption to a flash). Laugh cues that would be over by then are dropped."""
    import bisect
    holds = sorted(holds)
    starts = [h[0] for h in holds]
    out = []
    for a, b, kind, text in events:
        if kind == "Laugh":
            i = bisect.bisect_right(starts, a) - 1
            if i >= 0 and a < holds[i][1]:
                a = holds[i][1]
                if b - a < 0.05:
                    continue
        out.append((a, b, kind, text))
    return out


def build(ctx, plan, record=None):
    """All caption events for the sequence (timeline seconds), from the loaded project
    (pipeline.load) and its scream plan (screams.plan_screams).
    record: a list that gets each spoken line as data (words, times, colours)."""
    import laughs as lg
    import speakers
    st = look(ctx.cfg)
    if record is not None:
        st["record"] = record
    lk = ctx.cfg.get("look", {})
    who = speakers.Who(getattr(ctx, "outdir", None), ctx.cfg)    # colours by who is talking (off = the look's own)
    normal = sc.talk_level(ctx.audio, ctx.regions)
    lplan = lg.plan_laughs(ctx.captions, ctx.audio, getattr(ctx, "sounds", None), ctx.regions,
                           ctx.cfg.get("laughs", {}), screams_on=[(p["start"], p["end"]) for p in plan if p["on"]])
    hidden = sc.replaced_captions(ctx.captions, plan) | lg.hidden_by(ctx.captions, lplan)
    events = []
    for p in lplan:
        if p["on"]:
            events += laugh_events(lg.cues_for(ctx.audio, p), st)
    edits = ctx.cfg.get("caption_edits") or {}
    fit = getattr(ctx, "fit", None) or {}
    holds = []                                        # (start, readable until) of every spoken caption
    add_look = {"%.2f" % float(x["start"]): x.get("look") for x in ctx.cfg.get("caption_adds") or [] if x.get("look")}
    mine_until = 0.0                                  # a caption whose end you set keeps the screen until then
    n_own = len(ctx.seq.captions) if not getattr(ctx, "auto", False) else 0    # captions you added come after these
    for c, m in zip(ctx.captions, ctx.matches):
        if c.index in hidden:
            continue
        cm = cap.edited(c, m, edits)                  # your fixes from the app
        if cm is None:
            continue
        own = edits.get(cap.caption_key(c)) or {}
        times = fit.get(c.index) if c.index < n_own else None
        c, m = cm
        c = cap.fitted(c, times, own)                 # timing fitted to the speech; your own timing wins
        if c.start_s < mine_until and own.get("start") is None:
            if c.end_s - mine_until < 0.1:            # nothing left of it to show
                continue
            c = cap.delayed(c, mine_until)
        if not c.text:
            continue
        loud = bool(lk.get("loud_lines", True) and normal
                    and sc.loudness(ctx.audio, c.start_s, c.end_s) / normal >= st["loud_ratio"])
        hl = lk.get("highlight", True)
        col = who.colour(c.start_s, c.end_s, own.get("speaker"))
        yours = own.get("look") or (add_look.get(cap.caption_key(c)) if not m.get("ratio") else None)
        events += caption_events(c, m, c.start_s, c.end_s, loud, own_style(speaker_look(st, col, hl), yours), hl)
        if own.get("end") is not None:
            mine_until = max(mine_until, c.end_s)
            holds.append((c.start_s, c.end_s))
        else:
            holds.append((c.start_s, min(c.end_s, c.start_s + readable(c.text))))
    events = hold_for_speech(events, holds)
    on = [p for p in plan if p["on"]]
    for i, p in enumerate(on):
        cues = sc.cues_for(ctx.audio, p["start"], p["end"], p["tpl"], p["bang"])
        if p.get("soft"):                    # a held "Ohhhh": the normal caption look, stretching
            events += held_events(sc.soften(cues), st)
        else:
            events += scream_events(cues, st, seed=i)
    events.sort(key=lambda x: x[0])
    for i in range(len(events) - 1):         # one caption on screen at a time
        a, b = events[i], events[i + 1]
        if a[1] > b[0]:
            events[i] = (a[0], b[0], a[2], a[3])
    return [e for e in events if e[1] - e[0] > 0.005] + text_events(ctx.cfg.get("texts"), ctx.cfg)


def for_short(ctx, short, plan, events, record=None):
    """(ctx, events, record) for one Short: the project's own when it has no look, zooms or texts
    of its own, else a copy with those applied."""
    import copy
    import config
    cfg = config.for_short(ctx.cfg, short)
    if cfg is ctx.cfg:
        return ctx, events, record
    own = copy.copy(ctx)
    own.cfg = cfg
    if short.get("look") or short.get("texts"):
        record = None if record is None else []
        events = build(own, plan, record)
    return own, events, record


_PLACE = re.compile(r"\\(?:pos|move)\([^)]*\)")
_SIZE = re.compile(r"\\fs(\d+)")


def for_wide(text):
    """A line drawn for the vertical frame, on the 1920x1080 one: positions there mean nothing here."""
    return _SIZE.sub(lambda m: "\\fs%d" % (int(m.group(1)) * .82), _PLACE.sub("", text))


def write_ass(path, events, st=STYLE, shift=0.0):
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(header(st))
        for a, b, style, text in events:
            if b - shift <= 0:
                continue
            if st.get("wide"):
                text = for_wide(text)
            f.write("Dialogue: %d,%s,%s,%s,,0,0,0,,%s\n" % (style.startswith("Title"), ass_time(a - shift), ass_time(b - shift), style, text))


def burn(video_in, ass_path, video_out, preset="medium", crf=18, extra_in=(), vf_before="", st=None):
    """Render the .ass onto a video. Audio is copied untouched."""
    work = os.path.dirname(os.path.abspath(ass_path))
    copy_fonts(os.path.join(work, "fonts"), st)
    vf = (vf_before + "," if vf_before else "") + "ass=%s:fontsdir=fonts" % os.path.basename(ass_path)
    cmd = ["ffmpeg", "-v", "error", "-stats", "-y", *extra_in, "-i", os.path.abspath(video_in),
           "-vf", vf, "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
           "-pix_fmt", "yuv420p", "-c:a", "copy", os.path.abspath(video_out)]
    subprocess.run(cmd, cwd=work, check=True)
