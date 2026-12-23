"""Render a finished vertical Short straight from the project's source media.

For a timeline range it rebuilds the picture (topmost video clip at each moment) and
the sound (every audio clip, mixed), lays the gameplay over a blurred copy of itself
at 1080x1920, and burns in the styled captions. Premiere effects (scale, crop,
colour, audio gain) are not applied - this is the toolkit's own layout.
"""
import os
import shutil
import subprocess

from prproj import TICKS
import bleep
import sfx
import style
import tracks

W, H = 1080, 1920
WIDE_W, WIDE_H = 1920, 1080


def _pieces(items, a, b):
    """[(t0, t1, item-or-None)] covering [a, b): the highest-track item at each moment."""
    cuts = {a, b}
    for it in items:
        s, e = it.start / TICKS, it.end / TICKS
        if e > a and s < b:
            cuts.update(t for t in (s, e) if a < t < b)
    cuts = sorted(cuts)
    out = []
    for t0, t1 in zip(cuts, cuts[1:]):
        mid = (t0 + t1) / 2
        cover = [it for it in items if it.start / TICKS <= mid < it.end / TICKS]
        top = max(cover, key=lambda it: it.track) if cover else None
        if out and out[-1][2] is top and top is not None:
            out[-1] = (out[-1][0], t1, top)      # same clip continues
        else:
            out.append((t0, t1, top))
    return out


def _src(item, t):
    return (item.src_in + (t * TICKS - item.start)) / TICKS


def probe(path):
    """(width, height, frame rate as an ffmpeg string like '60/1'), via PyAV (no ffprobe needed)."""
    try:
        import av
        with av.open(path) as c:
            v = c.streams.video[0]
            r = v.average_rate or v.guessed_rate or 30
            return v.codec_context.width, v.codec_context.height, "%d/%d" % (r.numerator, r.denominator)
    except Exception:
        return 1920, 1080, "30/1"


def fg_size(src_w, src_h, blur_trim):
    """(width, height) of the gameplay laid over the blur. blur_trim shrinks the blur bands:
    0 = whole gameplay visible, 1 = gameplay fills the height (sides cropped)."""
    full_h = W * src_h / src_w                    # gameplay height at full width
    band = max(0.0, (H - full_h) / 2) * (1 - max(0.0, min(1.0, blur_trim)))
    fg_h = int(round((H - 2 * band) / 2)) * 2
    return int(round(fg_h * src_w / src_h / 2)) * 2, fg_h


def blur_filter():
    """The blurred, darkened full-frame copy behind the gameplay."""
    # the blur is done at quarter size then scaled up - looks the same (checked side by side)
    # and a 30 s Short renders in 8 s instead of 22 s on the 9950X
    bw, bh = W // 4, H // 4
    return ("scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,boxblur=6:2,eq=brightness=-0.06,scale=%d:%d"
            % (bw, bh, bw, bh, W, H))


def framing(layout):
    """The layout settings with their defaults, kept within limits."""
    ly = {k: v for k, v in (layout or {}).items() if v is not None}
    num = lambda k, d, lo, hi: max(lo, min(hi, float(ly.get(k, d))))
    return dict(blur_trim=num("blur_trim", 0.25, 0, 1), x=num("x", 50, 0, 100), y=num("y", 50, 0, 100),
                bg=ly.get("bg", "blur"), bg_col=ly.get("bg_col", "000000"),
                bright=num("bright", 0, -0.5, 0.5), contrast=num("contrast", 1, 0.5, 2), sat=num("sat", 1, 0, 3))


def zoom_filter(moves, a, b, seen):
    """The zooms you placed, as one ffmpeg filter on the recording, or "". seen: the middle of the
    part of the picture that shows (0-1), so the point you zoom on ends up in the middle of the
    Short. "perspective" moves by parts of a pixel: slow zooms stay smooth, where crop would step."""
    ms = []
    for m in sorted(moves or [], key=lambda m: float(m["start"])):
        s, e = max(float(m["start"]), a) - a, min(float(m["end"]), b) - a
        s = max(s, ms[-1]["e"]) if ms else s         # one zoom at a time
        z = max(1.0, min(6.0, float(m.get("zoom", 1.4))))
        if e - s >= 0.05 and z > 1.001:
            ease = max(0.0, min(float(m.get("ease", 0.25)), (e - s) / 2))
            ms.append(dict(s=s, e=e, z=z, ease=ease, x=float(m.get("x", 50)) / 100, y=float(m.get("y", 50)) / 100))
    if not ms:
        return ""
    t = "on/%s"

    def build(fps):
        now = t % fps
        amount = []
        for m in ms:
            if m["ease"] < 0.01:                     # a hard cut in and out
                amount.append("%.4f*gte(%s,%.4f)*lt(%s,%.4f)" % (m["z"] - 1, now, m["s"], now, m["e"]))
            else:
                u = "clip(min((%s-%.4f)/%.4f,(%.4f-%s)/%.4f),0,1)" % (now, m["s"], m["ease"], m["e"], now, m["ease"])
                amount.append("%.4f*%s*%s*(3-2*%s)" % (m["z"] - 1, u, u, u))
        z = "(1+%s)" % "+".join(amount)

        def pick(key):
            out = "%.4f" % ms[-1][key]
            for m in reversed(ms[:-1]):
                out = "if(lt(%s,%.4f),%.4f,%s)" % (now, m["e"], m[key], out)
            return out
        left = "clip(%s-%.4f/%s,0,1-1/%s)" % (pick("x"), seen, z, z)
        top = "clip(%s-0.5/%s,0,1-1/%s)" % (pick("y"), z, z)
        x0, x1, y0, y1 = "W*%s" % left, "W*(%s+1/%s)" % (left, z), "H*%s" % top, "H*(%s+1/%s)" % (top, z)
        return ("perspective=x0='%s':y0='%s':x1='%s':y1='%s':x2='%s':y2='%s':x3='%s':y3='%s':interpolation=cubic:eval=frame:enable='%s'"
                % (x0, y0, x1, y0, x0, y1, x1, y1, "+".join("between(t,%.4f,%.4f)" % (m["s"], m["e"]) for m in ms)))
    return build


def layout_filter(src_w, src_h, layout, moves=None, a=0.0, b=0.0, fps="60/1"):
    """The recording over its background: size, position and colour from the layout, plus zooms."""
    ly = framing(layout)
    fg_w, fg_h = fg_size(src_w, src_h, ly["blur_trim"])
    over = max(0, fg_w - W)                          # px of the picture that don't fit: x says which side goes
    crop = "crop=%d:%d:%d:0" % (min(fg_w, W), fg_h, int(round(over * ly["x"] / 100))) if over else "null"
    seen = (over * ly["x"] / 100 + min(fg_w, W) / 2) / fg_w
    zoom = zoom_filter(moves, a, b, seen)
    colour = ""
    if (ly["bright"], ly["contrast"], ly["sat"]) != (0, 1, 1):
        colour = "eq=brightness=%.3f:contrast=%.3f:saturation=%.3f," % (ly["bright"], ly["contrast"], ly["sat"])
    back = blur_filter()
    if ly["bg"] in ("black", "color"):
        back = "scale=%d:%d,setsar=1,drawbox=color=0x%s:t=fill" % (W, H, ly["bg_col"] if ly["bg"] == "color" else "000000")
    return ("%ssplit[bg][fg];[bg]%s[b];[fg]%sscale=%d:%d,%s[f];[b][f]overlay=(W-w)/2:(H-h)*%.4f"
            % (colour, back, zoom("(%s)" % fps) + "," if zoom else "", fg_w, fg_h, crop, ly["y"] / 100))


def fade_filter(cfg, dur):
    """Music: a Short's sound fades in / out (project settings) so a cut never clicks or stops
    dead. Everything else: untouched."""
    import config
    if config.kind(cfg) != "music":
        return "anull"
    m = cfg.get("music") or {}
    fi = max(0.0, min(float(m.get("fade_in") or 0), dur / 2))
    fo = max(0.0, min(float(m.get("fade_out") or 0), dur / 2))
    parts = (["afade=t=in:st=0:d=%.3f" % fi] if fi else []) + (["afade=t=out:st=%.3f:d=%.3f" % (dur - fo, fo)] if fo else [])
    return ",".join(parts) or "anull"


def _picture(seq, a, b, inputs, fl):
    """ffmpeg inputs + graph lines for the timeline's picture from a to b as [vcat]: one input
    per piece, gaps are black. Returns (width, height, frame rate) of the first clip."""
    vid = _pieces(seq.video, a, b)
    if not any(p[2] for p in vid):
        raise SystemExit("No video on the timeline between %.1fs and %.1fs." % (a, b))
    first = next(p[2] for p in vid if p[2])
    sw, sh, fps = probe(first.path)
    vlabels = []
    for i, (t0, t1, it) in enumerate(vid):
        dur = t1 - t0
        if it:
            inputs += ["-ss", "%.4f" % _src(it, t0), "-t", "%.4f" % dur, "-i", it.path]
        else:
            inputs += ["-f", "lavfi", "-t", "%.4f" % dur, "-i", "color=black:s=%dx%d:r=%s" % (sw, sh, fps)]
        idx = sum(1 for x in inputs if x == "-i") - 1
        fl.append("[%d:v]scale=%d:%d,setsar=1,fps=%s,setpts=PTS-STARTPTS[v%d]" % (idx, sw, sh, fps, i))
        vlabels.append("[v%d]" % i)
    fl.append("%sconcat=n=%d:v=1:a=0[vcat]" % ("".join(vlabels), len(vlabels)))
    return sw, sh, fps


def wide_filter(fade=0.0, dur=0.0):
    """The recording as it is on a 1920x1080 frame (bars only if it isn't 16:9), for the long video."""
    f = "scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1" % (WIDE_W, WIDE_H, WIDE_W, WIDE_H)
    if fade > 0:
        f += ",fade=t=in:st=0:d=%.3f,fade=t=out:st=%.3f:d=%.3f" % (fade, max(0.0, dur - fade), fade)
    return f


def make_short(ctx, a, b, out_path, events, log=print, preset="medium", crf=18, name=None, wide=None):
    """wide: render a stretch of the long video instead: {"fade": s, "cards": ass events, "captions": bool}."""
    seq = ctx.seq
    work = os.path.join(ctx.outdir, "work")
    os.makedirs(work, exist_ok=True)

    inputs, fl = [], []
    sw, sh, fps = _picture(seq, a, b, inputs, fl)
    # sound: every audio clip in range, delayed into place and mixed (track 1 of a multi-track file, once)
    alabels = []
    for it in tracks.mix_items(seq.audio):
        s, e = max(a, it.start / TICKS), min(b, it.end / TICKS)
        if e - s <= 0.001:
            continue
        inputs += ["-ss", "%.4f" % _src(it, s), "-t", "%.4f" % (e - s), "-i", it.path]
        idx = sum(1 for x in inputs if x == "-i") - 1
        ms = int(round((s - a) * 1000))
        fl.append("[%d:a:0]aresample=48000,asetpts=PTS-STARTPTS,adelay=%d:all=1[a%d]" % (idx, ms, len(alabels)))
        alabels.append("[a%d]" % len(alabels))
    if alabels:
        fl.append("%samix=inputs=%d:normalize=0:duration=longest,apad,atrim=0:%.4f[amix]"
                  % ("".join(alabels), len(alabels), b - a))
        # censor mode (off unless switched on): beep or mute each spoken curse
        bl = bleep.settings(ctx.cfg)
        sp = bleep.spans(getattr(ctx, "words", None), bl, a, b)
        fl += bleep.audio_filter("[amix]", "[acat]", sp, bl.get("sound"), b - a)
        if sp:
            log("  bleeping %d word(s)" % len(sp))
        # sound effects + music under it, already mixed into one file (off unless switched on)
        lay = sfx.layer(ctx, events, a, b, name, os.path.join(work, "sound-layer.wav"), bool(wide))
        final = "[acat]"
        if lay:
            inputs += ["-i", lay]
            idx = sum(1 for x in inputs if x == "-i") - 1
            fl.append("[acat][%d:a:0]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.94:level=0:latency=1[asfx]" % idx)
            final = "[asfx]"
            log("  sound effects / music added")
        tail = fade_filter(ctx.cfg, b - a)
        if wide and wide.get("fade"):
            tail = "afade=t=in:st=0:d=%.3f,afade=t=out:st=%.3f:d=%.3f" % (wide["fade"], max(0.0, b - a - wide["fade"]), wide["fade"])
        fl.append("%s%s[aout]" % (final, tail))

    # captions for this range, times shifted to start at 0
    ass = os.path.join(work, "short.ass")
    st = style.look(ctx.cfg)
    if wide:
        st = style.wide_look(st)
        events = ([e for e in events if e[1] > a and e[0] < b] if wide.get("captions", True) else []) + list(wide.get("cards") or [])
    style.write_ass(ass, events, st=st, shift=a)
    style.copy_fonts(os.path.join(work, "fonts"), st)
    pic = wide_filter(wide.get("fade", 0), b - a) if wide else layout_filter(sw, sh, ctx.cfg["layout"], ctx.cfg.get("moves"), a, b, fps)
    fl.append("[vcat]%s,ass=short.ass:fontsdir=fonts[vout]" % pic)

    # render to "<name>.part.mp4" first: a stopped or failed render never leaves a
    # broken file that looks finished
    part = os.path.splitext(out_path)[0] + ".part.mp4"
    graph = os.path.join(work, "graph.txt")
    with open(graph, "w", encoding="utf-8") as f:
        f.write(";\n".join(fl))
    cmd = ["ffmpeg", "-v", "error", "-stats", "-y"] + inputs + [
        "-/filter_complex", "graph.txt", "-map", "[vout]"]
    cmd += (["-map", "[aout]", "-c:a", "aac", "-b:a", "320k"] if alabels else [])
    cmd += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", "-t", "%.4f" % (b - a), os.path.abspath(part)]
    log("  rendering %s (%.1fs, %d video piece(s), %d audio clip(s))"
        % (os.path.basename(out_path), b - a, len(_pieces(seq.video, a, b)), len(alabels)))
    subprocess.run(cmd, cwd=work, check=True)
    put_in_place(part, out_path)                 # only a finished video gets the real name
    return out_path


class InUse(Exception):
    """The old video can't be replaced: another program has it open."""


def put_in_place(part, out_path, wait=5.0):
    """Rename the finished render over the old video. Windows refuses that while the old one is
    open - e.g. the app's own player streaming it (app.send_file opens with share-delete for
    this) - but lets the old one be moved aside, so do that and delete it."""
    import time
    old = os.path.splitext(out_path)[0] + ".old.part.mp4"     # *.part.mp4 = cleared by the next make
    give_up = time.time() + wait
    while True:
        try:
            return os.replace(part, out_path)
        except PermissionError:
            pass
        try:
            os.replace(out_path, old)
            os.replace(part, out_path)
            try:
                os.remove(old)
            except OSError:
                pass
            return
        except PermissionError:
            if time.time() > give_up:
                raise InUse("%s is open in another program (a video player, Explorer's preview...) - "
                            "close it and render this Short again." % os.path.basename(out_path))
            time.sleep(0.5)


def snippet(ctx, a, b, out_path):
    """Short mp3 of the timeline audio, for listening to a scream candidate in the app."""
    seq = ctx.seq
    inputs, fl, labels = [], [], []
    for it in tracks.mix_items(seq.audio):
        s, e = max(a, it.start / TICKS), min(b, it.end / TICKS)
        if e - s <= 0.001:
            continue
        inputs += ["-ss", "%.4f" % _src(it, s), "-t", "%.4f" % (e - s), "-i", it.path]
        k = len(labels)
        fl.append("[%d:a:0]asetpts=PTS-STARTPTS,adelay=%d:all=1[a%d]" % (k, int((s - a) * 1000), k))
        labels.append("[a%d]" % k)
    if not labels:
        return None
    fl.append("%samix=inputs=%d:normalize=0[out]" % ("".join(labels), len(labels)))
    subprocess.run(["ffmpeg", "-v", "error", "-y"] + inputs + ["-filter_complex", ";".join(fl), "-map", "[out]",
                    "-ac", "2", "-b:a", "160k", out_path], check=True)
    return out_path
