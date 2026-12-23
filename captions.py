"""Caption timing: rebuild the sequence audio, find when each word is spoken,
and compare/realign the captions against it."""
import hashlib
import json
import os
import re
import subprocess
from difflib import SequenceMatcher
from statistics import median

import numpy as np

from prproj import TICKS

RATE = 16000  # Whisper wants 16 kHz mono


# -- 1. timeline audio --------------------------------------------------------
_KEYS = {}               # id(array) -> (weakref, content hash) for audio whose hash is already known


def audio_key(audio):
    """Content hash of the timeline audio - names the cached transcript, voice and sound files.
    Hashing 2 h of audio takes ~0.25 s and three steps ask for it, so it is worked out once."""
    k = _KEYS.get(id(audio))
    if k and k[0]() is audio:
        return k[1]
    key = hashlib.sha1(audio.tobytes()).hexdigest()[:16]
    _remember_key(audio, key)
    return key


def _remember_key(audio, key):
    import weakref
    try:
        _KEYS[id(audio)] = (weakref.ref(audio), key)
    except TypeError:
        pass


def timeline_audio(seq, log=print, rate=RATE, window=None, cache_dir=None, track=1):
    """Mix every audio clip into one mono array laid out on the sequence timeline.
    window=(start s, end s): only that stretch (index 0 = window start) - for one Short.
    cache_dir: keep the decoded audio there (audio-*.f32, ~230 MB per hour) so the next command
    reads it back instead of decoding the whole recording again (6 s for 2 h of video). It is
    the exact same samples; a different edit or a changed source file makes a new one.
    track: which sound track of each file (tracks.py). 1 = the mix, as always; another one
    (e.g. tracks.MIC_TRACK) only comes from files that have it, silence elsewhere, never cached."""
    import tracks
    items = sorted(tracks.mix_items(seq.audio), key=lambda a: a.start)
    if track != 1:
        items = [a for a in items if tracks.audio_streams(a.path) >= track]
        cache_dir = None
        if not items:
            return None
    if window:
        w0, w1 = int(window[0] * TICKS), int(window[1] * TICKS)
        items = [a for a in items if a.end > w0 and a.start < w1]
    if not items:
        if track != 1:
            return None
        raise SystemExit("This sequence has no audio clips.")
    for a in items:
        if not a.speed_ok:
            log("  ! clip at %s has a speed change - its timing is approximated" % fmt(a.start / TICKS))
        if not a.path or not os.path.exists(a.path):
            raise SystemExit("Media offline: %s" % a.path)
    # Merge runs that are contiguous in both timeline and source: one ffmpeg call each.
    runs = []
    for a in items:
        r = runs[-1] if runs else None
        if r and r["path"] == a.path and r["track"] == a.track and r["end"] == a.start \
                and r["src_out"] == a.src_in:
            r["end"], r["src_out"] = a.end, a.src_out
        else:
            runs.append(dict(path=a.path, track=a.track, start=a.start, end=a.end,
                             src_in=a.src_in, src_out=a.src_out))
    if window:                                   # trim each run to the window, timeline re-based on it
        for r in runs:
            cut = max(0, w0 - r["start"])
            r["start"], r["src_in"] = r["start"] + cut, r["src_in"] + cut
            r["end"] = min(r["end"], w1)
        runs = [dict(r, start=r["start"] - w0, end=r["end"] - w0) for r in runs if r["end"] > r["start"]]
    total = (w1 - w0 if window else max(a.end for a in items)) / TICKS
    size = int(total * rate) + rate
    cache = None
    if cache_dir and not window:
        sig = hashlib.sha1(json.dumps([[r["path"], os.path.getsize(r["path"]), os.stat(r["path"]).st_mtime_ns, r["track"],
                                        r["start"], r["end"], r["src_in"], r["src_out"]] for r in runs] + [rate, size]
                                      ).encode()).hexdigest()[:16]
        cache = os.path.join(cache_dir, "audio-%s.f32" % sig)
        try:
            if os.path.getsize(cache) == size * 4:
                with open(cache + ".key", encoding="utf-8") as f:
                    key = f.read().strip()
                buf = np.fromfile(cache, dtype=np.float32)
                if len(buf) == size and len(key) == 16:
                    _remember_key(buf, key)
                    log("  using the decoded audio kept from last time (%s of timeline)" % fmt(total))
                    return buf
        except OSError:
            pass
    buf = np.zeros(size, dtype=np.float32)
    log("  decoding %d audio run(s) (%s of timeline)" % (len(runs), fmt(total)))
    for r in runs:
        dur = (r["end"] - r["start"]) / TICKS
        pcm = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", "%.6f" % (r["src_in"] / TICKS), "-t", "%.6f" % dur,
             "-i", r["path"], "-map", "0:a:%d" % (track - 1), "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
            capture_output=True, check=True).stdout
        x = np.frombuffer(pcm, dtype=np.float32)
        i = int(round(r["start"] / TICKS * rate))
        n = min(len(x), len(buf) - i)
        buf[i:i + n] += x[:n]
    if cache:                                    # keep it for next time; never a reason to fail
        try:
            import glob
            for old in glob.glob(os.path.join(cache_dir, "audio-*.f32")) + glob.glob(os.path.join(cache_dir, "audio-*.f32.key")):
                os.remove(old)                   # one per project: the edit changed, the old one is no use
            buf.tofile(cache + ".part")
            os.replace(cache + ".part", cache)
            with open(cache + ".key", "w", encoding="utf-8") as f:
                f.write(audio_key(buf))
        except OSError:
            pass
    return buf


# -- 2. words with timestamps ---------------------------------------------------
# Which Whisper model a project uses. New projects get the best model when Whisper runs on the
# graphics card (there it is better AND faster: 87 min in 112 s, 7,175 words, against 'small'
# 193 s, 6,150). An older project keeps the model of the transcript it already has - it is
# never transcribed again by itself; "Transcribe again" in step 2 (shorts.py transcribe) does it.
BEST_MODEL = "large-v3-turbo"
_WORDS_NAME = re.compile(r"^words-[0-9a-f]{16}-(.+?)(-novad)?(-gpu2?)?\.json$")


def words_files(outdir):
    """This project's cached transcripts, oldest first: [(path, model, made on the GPU)]."""
    import glob
    out = []
    for p in sorted(glob.glob(os.path.join(outdir, "words-*.json")), key=os.path.getmtime):
        m = _WORDS_NAME.match(os.path.basename(p))
        out.append((p, m.group(1), bool(m.group(3))) if m else (p, "", False))
    return out


def default_model():
    """For a project with no transcript yet."""
    import whisper_gpu
    return BEST_MODEL if whisper_gpu.find(BEST_MODEL) else "small"


def project_model(outdir, cfg=None):
    """The model chosen in step 2 (toolkit.json whisper_model), else the one of the newest
    transcript, else default_model()."""
    if cfg is None:
        import config
        cfg = config.load(outdir)
    if cfg.get("whisper_model"):
        return cfg["whisper_model"]
    have = [m for _, m, _ in words_files(outdir) if m]
    return have[-1] if have else default_model()


def words_file(outdir, cfg=None):
    """The transcript every step reads: the newest one of the project's model (an older one
    is kept, so switching back needs no new transcription), else the newest, else None."""
    files = words_files(outdir)
    if not files:
        return None
    model = project_model(outdir, cfg)
    mine = [p for p, m, _ in files if m == model]
    return (mine or [files[-1][0]])[-1]


def _save_json(path, data):
    """Written whole or not at all: a run stopped half way must not leave half a transcript."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(path + ".part", path)


def start_at_voice(words, regions, join=0.2, longest=1.0, longest_sound=4.0):
    """Whisper on the graphics card starts each word where the one before ended, so the first
    word after a pause "starts" in the pause and its caption came up early. A word longer than
    it takes to say starts where the voice under it starts, at most `longest` seconds before its end
    (`longest_sound` for a drawn-out "Nooo")."""
    runs = []
    for a, b in regions:
        if runs and a - runs[-1][1] < join:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    import bisect
    firsts = [r[0] for r in runs]
    out = []
    for w in words:
        s, e, t = w[0], w[1], norm(w[2])
        typical = 0.12 + 0.07 * len(t)
        if e - s > 2 * typical:
            latest = e - typical
            i = bisect.bisect_left(firsts, e) - 1            # the last burst that began before the word's end
            s = max(s, min(runs[i][0], latest)) if i >= 0 and runs[i][1] > s else latest
            s = max(s, e - (longest_sound if INTERJECTION.match(t) else max(longest, typical)))
        out.append([round(s, 3), e] + list(w[2:]))
    return out


def no_flashes(words, least=0.16):
    """A word given almost no time (0.04 s) would flash by as a caption: it takes what it is
    short of from the pause after it, else from the longer of its neighbours. Order is kept."""
    out = [list(w) for w in words]
    for i, w in enumerate(out):
        short = least - (w[1] - w[0])
        if short <= 0:
            continue
        nxt, prv = out[i + 1] if i + 1 < len(out) else None, out[i - 1] if i else None
        room = nxt[0] - w[1] if nxt else short
        take = min(short, max(0.0, room))
        w[1], short = w[1] + take, short - take
        if short > 0.001:
            after = nxt[1] - nxt[0] - least if nxt else 0.0
            before = prv[1] - prv[0] - least if prv and w[0] - prv[1] < 0.001 else 0.0
            if after >= before and after > 0:
                w[1] = nxt[0] = w[1] + min(short, after)
            elif before > 0:
                w[0] = prv[1] = w[0] - min(short, before)
    return [[round(w[0], 3), round(w[1], 3)] + w[2:] for w in out]


def transcribe(audio, cache_dir, model=None, log=print, vad=True, fresh=False):
    """faster-whisper word timestamps, cached by audio content + model. vad=False hears
    speech under loud game sound that the voice filter throws away (used for re-listens:
    on one Short it found 11 lines where the filtered pass found 1).
    With a graphics card build of Whisper (whisper_gpu.py) new transcripts are made there and
    cached as words-<key>-gpu2.json (-gpu: made before 0.39.0). A transcript made on the processor is still used first:
    caption edits are keyed by caption start, and different words could orphan them.
    fresh=True ("Transcribe again" with the same model) passes over those older ones.
    model=None: the project's own (project_model)."""
    import whisper_gpu
    model = model or project_model(cache_dir)
    key = audio_key(audio) + "-" + model + ("" if vad else "-novad")
    cache = os.path.join(cache_dir, "words-%s.json" % key)
    gpu_cache = os.path.join(cache_dir, "words-%s-gpu2.json" % key)
    exe = whisper_gpu.find(model)
    older = [] if fresh and exe else [cache, os.path.join(cache_dir, "words-%s-gpu.json" % key)]
    for c in [gpu_cache] + older:
        if os.path.exists(c):
            try:
                with open(c, encoding="utf-8") as f:
                    words = json.load(f)
            except ValueError:
                log("  ! %s is damaged - listening again" % os.path.basename(c))
                continue
            log("  using cached transcript %s" % os.path.basename(c))
            return words
    if exe:
        log("  transcribing with Whisper '%s' on the graphics card" % model)
        for again in (False, True):              # a busy card often works the second time
            try:
                words = whisper_gpu.transcribe(exe, audio, model=model, vad=vad, log=log)
            except Exception as e:
                log("  ! graphics card Whisper failed (%s) - %s" % (e, "using the processor" if again else "trying once more"))
            else:
                words = no_flashes(start_at_voice(words, voice_regions(audio, cache_dir, log=log)))
                _save_json(gpu_cache, words)
                return words
    from faster_whisper import WhisperModel
    log("  transcribing with Whisper '%s' on CPU - this is the slow step" % model)
    wm = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
    segments, _ = wm.transcribe(audio, language="en", word_timestamps=True, vad_filter=vad,
                                condition_on_previous_text=False)
    words, last = [], -60
    for seg in segments:
        for w in seg.words:
            words.append([round(w.start, 3), round(w.end, 3), w.word.strip(), round(w.probability, 3)])
        if seg.end - last >= 60:
            last = seg.end
            log("    ... %s" % fmt(seg.end))
    _save_json(cache, words)
    return words


# -- Whisper repetition loops -----------------------------------------------------
# On screaming / noisy stretches Whisper can latch onto one phrase and repeat it ("Help me!"
# x11, "We got it." x9). Real repeats ("wait, wait, wait") are confident, at a human pace
# and voiced; loop repeats show at least one of: words stacked on one instant with no
# length, low confidence, faster than anyone talks, or no voice under them.
LOOP_MIN = 3            # a phrase repeated this many times in a row is checked
LOOP_CONF = 0.5         # mean word confidence a repeat needs...
LOOP_SURE = 0.9         # ...and above this the voice check is skipped (VAD misses fast words)
LOOP_VOICED = 0.25      # share of the repeat's span the voice detector must hear
LOOP_PACE = 0.1         # seconds per word, at least


def _voiced(a, b, regions):
    if b <= a:
        b = a + 0.05
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in regions) / (b - a)


def clean_loops(words, regions=None, keep=()):
    """Words without Whisper's repetition loops (see above). Keeps at least the best
    repeat of every phrase. regions: voice regions [[a, b], ...] or None. keep: start
    times of captions you retyped in the app - their first word is never dropped."""
    if not words:
        return words
    keep = [float(t) for t in keep]
    mine = lambda w: any(abs(w[0] - t) < 0.006 for t in keep)
    # 1. words piled onto the same instant with no length
    out = [words[0]]
    for w in words[1:]:
        p = out[-1]
        if w[1] - w[0] < 0.03 and w[0] - p[0] < 0.03 and norm(w[2]) == norm(p[2]) and not mine(w):
            continue
        out.append(w)
    words = out
    toks = [norm(w[2]) for w in words]
    drop = set()
    i = 0
    while i < len(words):
        best = None
        for n in (4, 3, 2, 1):                       # longest repeating phrase starting here
            g = toks[i:i + n]
            if len(g) < n or not all(g):
                continue
            r = 1
            while toks[i + r * n:i + (r + 1) * n] == g:
                r += 1
            if r >= LOOP_MIN:
                best = (n, r)
                break
        if not best:
            i += 1
            continue
        n, r = best
        reps = [words[i + k * n:i + (k + 1) * n] for k in range(r)]
        scores = []
        for rep in reps:
            conf = sum(w[3] if len(w) > 3 else 1.0 for w in rep) / n
            a, b = rep[0][0], rep[-1][1]
            voiced = _voiced(a, b, regions) if regions else 1.0
            # pace only for phrases: Whisper often gives a line's last single word no length
            fast = n > 1 and (b - a) / n < LOOP_PACE
            ok = conf >= LOOP_CONF and not fast and (conf >= LOOP_SURE or voiced >= LOOP_VOICED)
            scores.append((ok, not fast, conf * min(1.0, voiced + 0.2)))
        keep_best = max(range(r), key=lambda k: scores[k])     # a believable repeat first
        for k in range(r):
            if not scores[k][0] and k != keep_best:
                drop.update(range(i + k * n, i + (k + 1) * n))
        i += n * r
    return [w for j, w in enumerate(words) if j not in drop or mine(w)]


def retyped(cfg):
    """Start times of the captions you retyped (toolkit.json caption_edits with text)."""
    return [k for k, e in ((cfg or {}).get("caption_edits") or {}).items() if e and e.get("text")]


# -- your caption edits (toolkit.json "caption_edits") -------------------------
def caption_key(c):
    """A caption's id for edits: its start on the timeline, to the hundredth of a second."""
    return "%.2f" % c.start_s


def edited(c, m, edits):
    """(caption, match) with your edit applied, or None if you took it out. New text
    has no heard-word times, so its words are spread evenly over the caption."""
    e = (edits or {}).get(caption_key(c))
    if not e:
        return c, m
    if e.get("hide"):
        return None
    from dataclasses import replace
    if e.get("text") is not None and e["text"].strip() != c.text:
        c, m = replace(c, text=e["text"].strip()), dict(m, words=[])
    if e.get("start") is not None or e.get("end") is not None:      # your timing fix
        s = float(e["start"]) if e.get("start") is not None else c.start_s
        t = float(e["end"]) if e.get("end") is not None else c.end_s
        if t > s:
            c = replace(c, start=int(round(s * TICKS)), end=int(round(t * TICKS)))
    return c, m


def fitted(c, times, edit=None):
    """The caption with its fitted (start, end) ticks - except an edge you set yourself."""
    if not times:
        return c
    from dataclasses import replace
    e = edit or {}
    s = c.start if e.get("start") is not None else times[0]
    t = c.end if e.get("end") is not None else times[1]
    return replace(c, start=s, end=t) if t > s else c


def delayed(c, start_s):
    """The caption starting later (its end stays)."""
    from dataclasses import replace
    return replace(c, start=int(round(start_s * TICKS)))


def added_captions(cfg, first_index):
    """Captions you added in the app (toolkit.json "caption_adds"), as (caption, match)."""
    from prproj import Caption
    out = []
    for n, a in enumerate((cfg or {}).get("caption_adds") or []):
        if a.get("text", "").strip() and float(a["end"]) > float(a["start"]):
            c = Caption(first_index + n, int(round(float(a["start"]) * TICKS)), int(round(float(a["end"]) * TICKS)),
                        a["text"].strip())
            out.append((c, dict(ratio=0.0, run=0, first_heard=False, last_heard=False,
                                speech_start=None, speech_end=None, words=[])))
    return out


def missing_words(captions, words, cfg, start=None, end=None, pad=0.15, gap=0.5, max_words=4):
    """Speech Whisper heard where no caption is on screen - words the captions missed.
    Grouped into short lines like auto captions. Lines you dismissed are left out."""
    spans = sorted((c.start_s - pad, c.end_s + pad) for c in captions if c.text)
    spans += [(float(a["start"]) - pad, float(a["end"]) + pad) for a in (cfg or {}).get("caption_adds") or []]
    spans.sort()
    import bisect
    starts = [s for s, _ in spans]

    def covered(t):
        i = bisect.bisect_right(starts, t) - 1
        return any(spans[k][0] <= t <= spans[k][1] for k in range(max(0, i - 3), i + 1))

    loose = [w for w in words if (start is None or w[0] >= start) and (end is None or w[0] < end)
             and norm(w[2]) and not covered((w[0] + w[1]) / 2)]
    groups, cur = [], []
    for w in loose:
        if cur and (w[0] - cur[-1][1] > gap or len(cur) >= max_words or cur[-1][2].rstrip()[-1:] in ".?!"):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    dismissed = (cfg or {}).get("caption_dismissed") or []
    out = []
    for g in groups:
        s, t = g[0][0], max(g[-1][1], g[0][0] + 0.4)
        if any(abs(s - d) < 0.05 for d in dismissed):
            continue
        if len(g) == 1 and (covered(s - 0.3) or covered(t + 0.3)):
            continue          # one word against a caption: that caption's timing, not a missed line
        out.append(dict(start=round(s, 2), end=round(t, 2), text=" ".join(w[2].strip() for w in g)))
    return out


def heard_fixes(rows, words, ranges, skip=()):
    """What a re-listen heard under each caption, where it differs from the caption's text.
    rows: [{key, s, e, text, hidden}]; words: the re-listen's [start, end, word, p];
    ranges: the stretches re-listened. The two word streams are lined up by their text
    (word times are only good to ~0.5 s and Premiere captions are 1-3 word fragments, so
    timing alone hands words to the wrong fragment). Where they differ, the heard words go
    to the nearest caption in that stretch. A suggestion must bring a word the caption
    doesn't have - the model missing a word is not a reason to drop it."""
    import difflib
    inside = lambda t: any(a <= t <= b for a, b in ranges)
    live = [r for r in rows if not r["hidden"] and inside((r["s"] + r["e"]) / 2)]
    heard = [w for w in words if inside((w[0] + w[1]) / 2) and norm(w[2])]
    if not live or not heard:
        return {}
    ct = [(norm(x), k) for k, r in enumerate(live) for x in r["text"].split() if norm(x)]
    ht = [norm(w[2]) for w in heard]
    got = {k: [] for k in range(len(live))}

    def near(j, ks, slack=None):
        m = (heard[j][0] + heard[j][1]) / 2
        d = lambda k: 0 if live[k]["s"] <= m <= live[k]["e"] else min(abs(m - live[k]["s"]), abs(m - live[k]["e"]))
        k = min(ks, key=d)
        return k if slack is None or d(k) <= slack else None

    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, [t for t, _ in ct], ht, autojunk=False).get_opcodes():
        for j in range(j1, j2):
            if op == "equal":
                k = ct[i1 + j - j1][1]
            elif op == "replace":
                k = near(j, sorted({ct[i][1] for i in range(i1, i2)}), slack=0.6)
            else:                                   # heard but not in any caption's text
                ks = [ct[i][1] for i in (i1 - 1, i1) if 0 <= i < len(ct)]
                k = near(j, ks, slack=0.6) if ks else None    # far from both: a missed line
            if k is not None:
                got[k].append(heard[j][2].strip())
    out = {}
    for k, r in enumerate(live):
        h = " ".join(got[k])
        mine = [x for x in (norm(y) for y in r["text"].split()) if x]
        new = [x for x in (norm(y) for y in h.split()) if x]
        close = len(new) == len(mine) and difflib.SequenceMatcher(None, " ".join(mine), " ".join(new)).ratio() > 0.85
        if h and r["key"] not in skip and not close and any(x not in mine for x in new):    # not just fuckin'/fucking
            out[r["key"]] = h
    return out


# -- punctuation on screen ----------------------------------------------------
# "keep": as heard.  "soft": no . , ; : or … (? and ! stay - they change how a line
# reads).  "all": none of those either. Apostrophes in words (don't) and hyphens inside
# words (co-op) and decimal points (2.5) always stay.
PUNCT_MODES = ("keep", "soft", "all")
_SOFT = re.compile(r"(?<!\d)[.,;:…]+|[.,;:…]+(?!\d)")
_HARD = re.compile(r"[?!¿¡\"“”«»()\[\]]+|(?<![\w])[-–—]+|[-–—]+(?![\w])")


def strip_punct(word, mode="keep"):
    """One word without the punctuation this mode drops ("" if nothing is left)."""
    if mode not in ("soft", "all"):
        return word
    w = _SOFT.sub("", word)
    if mode == "all":
        w = re.sub(r"(?<=\w)[–—](?=\w)", " ", w)     # "no—way" -> "no way"
        w = _HARD.sub("", w)
    return w.strip()


def strip_punct_text(text, mode="keep"):
    return " ".join(x for x in (strip_punct(w, mode) for w in text.split()) if x)


# -- 3. match caption text to spoken words -----------------------------------
def norm(word):
    return re.sub(r"[^a-z0-9']", "", word.lower().replace("’", "'"))


def align(captions, words, max_shift=8.0):
    """Return per-caption dicts: matched speech start/end (seconds) and match ratio."""
    cap_tok, cap_of, cap_pos = [], [], []
    for c in captions:
        toks = [norm(t) for t in c.text.split() if norm(t)]
        for p, t in enumerate(toks):
            cap_tok.append(t)
            cap_of.append(c.index)
            cap_pos.append((p, len(toks)))
    w_tok = [norm(w[2]) for w in words]
    hits = {c.index: [] for c in captions}   # (word, length of the matching run it came from)
    sm = SequenceMatcher(None, cap_tok, w_tok, autojunk=False)
    for a, b, n in sm.get_matching_blocks():
        for k in range(n):
            c = captions[cap_of[a + k]]
            w = words[b + k]
            if abs(w[0] - c.start_s) <= max_shift:
                hits[c.index].append((w, n, cap_pos[a + k]))
    expected = local_offsets(captions, hits)
    out = []
    for c in captions:
        ntok = sum(1 for t in c.text.split() if norm(t))
        # Only words heard where the neighbours say this caption's speech is.
        # Stops a common word ("I'm", "Oh") matching the same word said elsewhere.
        e = expected[c.index]
        lo, hi = c.start_s + e - WINDOW, c.end_s + e + WINDOW
        inside = [(w, n, pos) for w, n, pos in hits[c.index] if lo <= w[0] <= hi]
        h = [fix_stretched(w) for w, n, pos in inside]
        out.append(dict(
            ratio=(len(h) / ntok) if ntok else 0.0,
            run=max((n for w, n, pos in inside), default=0),
            # an edge can only be judged if the word AT that edge was heard
            first_heard=any(pos[0] == 0 for w, n, pos in inside),
            last_heard=any(pos[0] == pos[1] - 1 for w, n, pos in inside),
            speech_start=min(w[0] for w in h) if h else None,
            speech_end=max(w[1] for w in h) if h else None,
            # (position of the word in the caption, start, end) for word highlighting
            words=sorted((pos[0], fw[0], fw[1]) for (w, n, pos), fw in zip(inside, h))))
    reject_outliers(captions, out)
    return out


WINDOW = 0.75  # seconds either side of where a caption's words are expected


def local_offsets(captions, hits, strong_run=3, window=15):
    """Expected (speech - caption) offset around each caption, from strong
    anchors only: words matched as part of a 3+ word run, which are very
    unlikely to be coincidences."""
    anchors = []
    for c in captions:
        strong = [w for w, n, _ in hits[c.index] if n >= strong_run]
        if strong:
            anchors.append((c.index, min(w[0] for w in strong) - c.start_s))
    out = {}
    pos = 0
    for c in captions:
        while pos < len(anchors) and anchors[pos][0] < c.index:
            pos += 1
        near = [o for _, o in anchors[max(0, pos - window):pos + window]]
        out[c.index] = median(near) if near else 0.0
    return out


def fix_stretched(w):
    """Whisper often stretches the first word of a phrase back into the pause
    before it ("You" lasting 0.5s). Pull an implausibly long word's start
    forward to a normal speaking length for its size."""
    start, end, text = w[0], w[1], w[2]
    typical = 0.12 + 0.07 * len(norm(text))
    if end - start > 2.0 * typical:
        start = end - typical
    return [start, end] + list(w[2:])


def reject_outliers(captions, matches, window=12, max_dev=0.75, strong_run=3):
    """Drop matches that disagree with their neighbours.

    Short common phrases ("Oh.", "Yeah,") can match the same words said seconds
    away. A real timing error is only believed if the caption's offset agrees
    with nearby captions, or is backed by a run of 3+ consecutive matched words.
    """
    offs = {i: m["speech_start"] - captions[i].start_s
            for i, m in enumerate(matches) if m["speech_start"] is not None and m["ratio"] >= 0.5}
    keys = sorted(offs)
    for pos, i in enumerate(keys):
        near = [offs[j] for j in keys[max(0, pos - window):pos + window + 1] if j != i]
        if not near:
            continue
        if abs(offs[i] - median(near)) > max_dev and matches[i]["run"] < strong_run:
            matches[i].update(ratio=0.0, speech_start=None, speech_end=None, words=[], rejected=True)


# -- 4. decide new timing ------------------------------------------------------
def retime(captions, matches, frame, min_ratio=0.5, tail=0.25, min_dur=0.5, close_gap=0.2):
    """Return {index: (start_ticks, end_ticks)} for every caption, plus the offsets used."""
    snap = lambda s: int(round(s * TICKS / frame)) * frame
    good = [i for i, m in enumerate(matches) if m["ratio"] >= min_ratio]
    offsets = {i: matches[i]["speech_start"] - captions[i].start_s for i in good}
    starts = []
    for i, c in enumerate(captions):
        if i in offsets:
            starts.append(matches[i]["speech_start"])
        else:
            # not enough matched words: shift by what its confident neighbours needed
            near = sorted(good, key=lambda j: abs(j - i))[:6]
            off = median(offsets[j] for j in near) if near else 0.0
            starts.append(c.start_s + off)
    new = {}
    ends = []
    for i, c in enumerate(captions):
        if i in offsets:
            end = max(matches[i]["speech_end"] + tail, starts[i] + min_dur)
        else:
            end = starts[i] + (c.end_s - c.start_s)
        ends.append(end)
    for i in range(len(captions)):
        if i + 1 < len(captions):
            nxt = starts[i + 1]
            if ends[i] > nxt or 0 < nxt - ends[i] < close_gap:
                ends[i] = nxt
        s, e = snap(starts[i]), snap(ends[i])
        if i and s < new[i - 1][1]:
            s = new[i - 1][1]
        if e <= s:
            e = s + frame
        new[i] = (max(0, s), e)
    return new, offsets


def fmt(sec):
    sign = "-" if sec < 0 else ""
    sec = abs(sec)
    return "%s%d:%02d:%05.2f" % (sign, sec // 3600, sec % 3600 // 60, sec % 60)


# -- 5. how long each caption's SOUND lasts -----------------------------------
def voice_regions(audio, cache_dir, log=print):
    """Where someone is vocalising, from the Silero voice detector bundled with
    faster-whisper. Much finer than Whisper's word ends (which are packed end to
    end), and it follows a drawn-out 'Ohhhh' to where the sound actually stops."""
    key = audio_key(audio)
    cache = os.path.join(cache_dir, "voice-%s.json" % key)
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    log("  detecting voice activity")
    opts = VadOptions(threshold=0.5, min_speech_duration_ms=80,
                      min_silence_duration_ms=120, speech_pad_ms=30)
    regions = [[round(r["start"] / RATE, 3), round(r["end"] / RATE, 3)]
               for r in get_speech_timestamps(audio, opts)]
    _save_json(cache, regions)
    return regions


INTERJECTION = re.compile(r"^(o+h+|a+h+|a+w+|o+o+h*|w+h*o+a+h*|n+o+|y+e+a+h+|h+m+|u+g+h+|w+o+w+|h+a+(h+a+)*|e+h+|u+h+|o+w+)$")


def fit_durations(captions, matches, regions, times, words=(), pad=0.15, hold=1.0,
                  interjection_hold=4.0, cps=20.0, min_dur=0.5, max_min_dur=1.5):
    """New end (seconds) for each caption so it is on screen for the sound it shows.

    times: {index: (start_s, end_s)} after any start-time fixes.
    - Last word heard: end = where the voice around that word actually stops
      (+ a short pad). A drawn-out interjection ("Ohhhh") may hold up to 4 s;
      other captions up to 1 s past the word, so continuous crosstalk can't
      stretch them. In continuous talk the sound ends where the next word starts.
    - Not matched: only TRIMMED, to where voice last occurs inside the caption.
      Never extended - there is no evidence of what it belongs to.
    - Never shorter than a readable minimum (text length / cps, 0.5-1.5 s).
    Returns {index: new_end_s} and a per-caption note of what decided it.
    """
    import bisect
    starts = [r[0] for r in regions]
    word_starts = sorted(w[0] for w in words)

    def next_word_after(t):
        i = bisect.bisect_right(word_starts, t + 0.02)
        return word_starts[i] if i < len(word_starts) else None

    def region_at(t):
        i = bisect.bisect_right(starts, t) - 1
        return regions[i] if i >= 0 and regions[i][1] >= t else None

    def last_voice(a, b):
        """Latest moment of voice inside [a, b], or None."""
        i = bisect.bisect_right(starts, b) - 1
        if i >= 0 and regions[i][1] > a:
            return min(regions[i][1], b)
        return None

    def voice_chain(a, b, max_gap=0.35):
        """End of the voice burst that starts this caption, or None."""
        i = bisect.bisect_right(starts, a + 0.5) - 1
        j = i
        while j >= 0 and regions[j][1] > a - 0.2:   # earliest region touching the start
            j -= 1
        j += 1
        if j > i or j >= len(regions) or regions[j][0] > a + 0.5:
            return None
        end = regions[j][1]
        k = j + 1
        while k < len(regions) and regions[k][0] - end < max_gap and regions[k][0] < b:
            end = regions[k][1]
            k += 1
        return min(end, b)

    ends, notes = {}, {}
    for c, m in zip(captions, matches):
        s, e = times[c.index]
        toks = [norm(t) for t in c.text.split() if norm(t)]
        need = min(max_min_dur, max(min_dur, len(c.text) / cps))
        if m.get("last_heard") and m["speech_end"] is not None:
            word_end = m["speech_end"]
            r = region_at(word_end) or region_at(word_end - 0.1)
            if r:
                limit = interjection_hold if (len(toks) == 1 and INTERJECTION.match(toks[0])) else hold
                sound_end = min(r[1], word_end + limit)
                # continuous talk: this word's sound ends when the next word
                # (anyone's) begins, even if the voice detector sees no gap
                nxt = next_word_after(word_end)
                if nxt is not None and nxt < sound_end:
                    sound_end = max(word_end, nxt)
                note = "voice"
            else:
                # Whisper's word end fell in silence: the sound stopped earlier
                sound_end = last_voice(s, word_end) or word_end
                note = "voice-trim"
            new_end = max(sound_end + pad, s + need)
        else:
            # Words not heard by Whisper. The caption's own words are the FIRST
            # burst of voice in it; voice after a real pause is someone/something
            # else. Follow that burst (gaps under 0.35 s), no longer than the text
            # could plausibly take to say (interjections: up to 4 s). Trim only.
            chain = voice_chain(s, e)
            if chain is None:
                continue                      # no voice found at all: can't judge
            interj = len(toks) == 1 and INTERJECTION.match(toks[0])
            say = interjection_hold if interj else 0.3 + 0.09 * len(c.text)
            new_end = min(e, max(min(chain, s + say) + pad, s + need))
            note = "trim-only"
        if abs(new_end - e) >= 0.05:
            ends[c.index] = new_end
            notes[c.index] = note
    return ends, notes


# -- 6. captions made from speech, for sequences that have none ---------------------
def auto_captions(words, max_words=3, max_chars=18, gap=0.35):
    """Short caption chunks straight from Whisper's words (Shorts-style: 1-3 words).
    Returns (captions, matches) shaped like the Premiere ones, so everything
    downstream (screams, styling, rendering) works the same."""
    from prproj import Caption
    chunks, cur = [], []
    for w in words:
        text = w[2].strip()
        if not text:
            continue
        if cur and (len(cur) >= max_words or w[0] - cur[-1][1] > gap
                    or len(" ".join(x[2] for x in cur + [w])) > max_chars
                    or cur[-1][2].rstrip()[-1:] in ".?!,"):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    caps, matches = [], []
    for i, ch in enumerate(chunks):
        start = ch[0][0]
        end = ch[-1][1] + 0.12
        if i + 1 < len(chunks):
            end = min(end, chunks[i + 1][0][0])
        end = max(end, min(start + 0.4, chunks[i + 1][0][0] if i + 1 < len(chunks) else start + 0.4))
        c = Caption(i, int(start * TICKS), int(end * TICKS), " ".join(x[2].strip() for x in ch))
        caps.append(c)
        matches.append(dict(ratio=1.0, run=len(ch), first_heard=True, last_heard=True,
                            speech_start=start, speech_end=ch[-1][1],
                            words=[(p, x[0], x[1]) for p, x in enumerate(ch)]))
    return caps, matches
