"""Animated scream captions: "A" -> "AA" -> ... -> "AAAAAHHHH", growing with the voice.

Finds drawn-out interjection captions (AAAH, OHHH, NOOO, WHOAAA ...), measures how
long the voice really lasts and how loud it is, and writes an .srt where each cue
adds one letter. Letters arrive in step with loudness: louder = faster.
Import the .srt into Premiere as its own caption track.
"""
import numpy as np

import captions as cap
from prproj import TICKS

# Each sound is a list of (letter, share). share=0 means "exactly once, not stretched";
# stretched letters split the extra length by their share.
TEMPLATES = [
    (r"a+h+|aa+h*",    [("A", .6), ("H", .4)]),      # "ah", "aaa" - not the word "a"
    (r"a+w+",          [("A", .6), ("W", .4)]),
    (r"o+h+|o+o+h*",   [("O", .6), ("H", .4)]),
    (r"n+o+",          [("N", 0), ("O", 1)]),
    (r"w+h*o+a+h*|w+o+a+h*", [("W", 0), ("H", 0), ("O", .5), ("A", .5)]),
    (r"y+e+a+h+",      [("Y", 0), ("E", 0), ("A", .5), ("H", .5)]),
]

LETTERS_PER_SEC = 7      # final length grows with scream length...
MIN_LETTERS, MAX_LETTERS = 5, 28
MIN_SCREAM = 0.7         # seconds of voice before a sound counts as drawn out
MAX_SCREAM = 6.0
PAD = 0.15               # final spelling stays up this long after the voice stops
HOP = 0.02               # loudness resolution, seconds


def template_for(text):
    import re
    words = [cap.norm(w) for w in text.split() if cap.norm(w)]
    if len(words) != 1:
        return None
    for pattern, tpl in TEMPLATES:
        if re.fullmatch(pattern, words[0]):
            return tpl
    return None


def spell(tpl, n):
    """The full spelling with about n letters, as a list in reveal order.
    Fixed letters appear once; stretched ones share the rest by their weight."""
    fixed = sum(1 for _, share in tpl if share == 0)
    shares = [share for _, share in tpl if share > 0]
    extra = max(len(shares), n - fixed)
    counts, left = [], extra
    for i, share in enumerate(shares):
        c = left if i == len(shares) - 1 else round(extra * share / sum(shares))
        counts.append(max(1, c))
        left -= c
    out, it = [], iter(counts)
    for letter, share in tpl:
        out += [letter] * (1 if share == 0 else next(it))
    return out


LOUD_RATIO = 1.6        # a scream is this much louder than the recording's normal talking


def loudness(audio, a, b):
    seg = audio[int(a * cap.RATE):int(b * cap.RATE)]
    return float(np.sqrt(np.mean(seg ** 2))) if len(seg) else 0.0


def talk_level(audio, regions):
    """Median loudness of voiced audio - 'normal talking' for this recording."""
    levels = [loudness(audio, r[0], r[1]) for r in regions if r[1] - r[0] > 0.3]
    return float(np.median(levels)) if levels else 0.0


def sustain_end(audio, start, end, hop=0.02):
    """Where the held sound actually stops: the first point after the opening where the
    voice drops under a fifth of its opening peak for 0.1 s (a breath, a gap before
    someone else's noise). Otherwise `end`."""
    x = audio[int(start * cap.RATE):int(end * cap.RATE)]
    h = int(hop * cap.RATE)
    n = len(x) // h
    if n < 3:
        return end
    env = np.sqrt((x[:n * h].reshape(n, h) ** 2).mean(1))
    low = env < 0.2 * env[:max(3, int(0.4 / hop))].max()
    run = 0
    for i in range(int(0.15 / hop), n):
        run = run + 1 if low[i] else 0
        if run * hop >= 0.1:
            return start + (i - run + 1) * hop
    return end


def find_screams(captions, regions, words, audio, loud_ratio=LOUD_RATIO, max_gap=0.25):
    """[(start_s, end_s, template, bang, [caption indexes], loudness_ratio)].

    The scream is the voice from the caption's start until (a) the voice stops or
    (b) anyone says another word - so a calm "Yeah." followed by more talking is
    not stretched into a scream. It must also be loud (loud_ratio x normal talk).
    """
    import bisect
    starts = [r[0] for r in regions]
    word_starts = [w[0] for w in words]
    normal = talk_level(audio, regions)

    def voice_end(t):
        """End of the continuous voice that is sounding at (or just after) t."""
        i = bisect.bisect_right(starts, t + 0.3) - 1
        if i < 0 or regions[i][1] < t - 0.1:
            return None
        end = regions[i][1]
        k = i + 1
        while k < len(regions) and regions[k][0] - end < max_gap:
            end = regions[k][1]
            k += 1
        return end

    found = []
    for c in captions:
        tpl = template_for(c.text)
        if not tpl:
            continue
        bang = "!" in c.text
        # "AH!" (0.08 s) straight into "AH!" is one scream split by Premiere: merge
        if found and found[-1][2] == tpl and c.start_s - found[-1][5] < 0.3:
            s, e, t, b, idx, _ = found[-1]
            found[-1] = (s, e, t, b or bang, idx + [c.index], c.end_s)
            continue
        found.append((c.start_s, None, tpl, bang, [c.index], c.end_s))

    caps = sorted((c for c in captions if c.text), key=lambda c: c.start_s)
    cap_starts = [c.start_s for c in caps]
    screams = []
    for s, _, tpl, bang, idx, _ in found:
        e = voice_end(s)
        if e is None:
            continue
        # the next caption ends it too: "Oh" + "shit" is a phrase, not a drawn-out OHHH.
        # (Whisper's word list often misses words a Premiere caption has.)
        j = bisect.bisect_right(cap_starts, s + 0.05)
        while j < len(caps) and caps[j].index in idx:
            j += 1
        if j < len(caps):
            e = min(e, caps[j].start_s)
        e = sustain_end(audio, s, e)
        # the first word after the scream begins that is NOT the scream itself
        i = bisect.bisect_right(word_starts, s + 0.15)
        while i < len(words) and word_starts[i] < e:
            if template_for(words[i][2]) != tpl:
                e = word_starts[i]
                break
            i += 1
        e = min(e, s + MAX_SCREAM)
        if e - s < MIN_SCREAM:
            continue
        ratio = loudness(audio, s, e) / normal if normal else 0.0
        if ratio < loud_ratio:
            continue
        screams.append((s, e, tpl, bang, idx, ratio))
    return screams


def cues_for(audio, start, end, tpl, bang):
    """(start_s, end_s, text) cues: one more letter each, paced by loudness."""
    n = max(MIN_LETTERS, min(MAX_LETTERS, round((end - start) * LETTERS_PER_SEC)))
    letters = spell(tpl, n)
    a, b = int(start * cap.RATE), int(end * cap.RATE)
    hop = int(HOP * cap.RATE)
    seg = audio[a:b]
    frames = max(1, len(seg) // hop)
    rms = np.sqrt(np.mean(seg[:frames * hop].reshape(frames, hop) ** 2, axis=1)) + 1e-6
    progress = np.cumsum(rms) / np.sum(rms)            # 0..1, climbs faster when loud
    times = start + (np.arange(frames) + 1) * HOP
    cues = []
    shown = 0
    t_prev = start
    for k in range(1, len(letters) + 1):
        # the moment enough loudness has passed to earn k letters
        i = int(np.searchsorted(progress, (k - 1) / len(letters)))
        t = start if k == 1 else float(times[min(i, frames - 1)])
        if k > 1 and t - t_prev < 1 / 30:
            continue                                   # faster than a frame: skip a step
        if shown:
            cues[-1][1] = t
        cues.append([t, None, "".join(letters[:k])])
        shown, t_prev = k, t
    if cues[-1][2] != "".join(letters):
        cues.append([t_prev + 1 / 30, None, "".join(letters)])
        cues[-2][1] = cues[-1][0]
    cues[-1][1] = end + PAD
    if bang:
        cues[-1][2] += "!"
    return cues


def soften(cues):
    """'OOOHHH' -> 'Ohhhh': a held sound in ordinary caption case."""
    return [[a, b, t[:1] + t[1:].lower()] for a, b, t in cues]


def srt_time(sec):
    ms = int(round(sec * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def write_srt(path, all_cues):
    with open(path, "w", encoding="utf-8") as f:
        for n, (s, e, text) in enumerate(all_cues, 1):
            f.write("%d\n%s --> %s\n%s\n\n" % (n, srt_time(s), srt_time(e), text))


# -- the full plan: detected + suggested + your own ------------------------------
LETTER_CHOICES = {"AH": "aah", "OH": "ohh", "NO": "noo", "WHOA": "whoa", "YEAH": "yeah", "AW": "aww"}
HELD_MIN = 0.9          # a quieter caption sound held this long is stretched ("Ohhhhh") in the normal caption look
HELD_MAX = 2.0
BURST_MIN = 0.8          # wordless voice must last this long to be suggested
BURST_PEAK = 0.7         # ...and peak at least this loud vs normal talk


def template_from_letters(letters):
    return template_for(LETTER_CHOICES.get((letters or "AH").upper(), "aah"))


def peak_level(audio, a, b, hop=0.05):
    x = audio[int(a * cap.RATE):int(b * cap.RATE)]
    h = int(hop * cap.RATE)
    n = len(x) // h
    return float(np.percentile(np.sqrt((x[:n * h].reshape(n, h) ** 2).mean(1)), 90)) if n else 0.0


def find_bursts(captions, regions, words, audio):
    """Wordless voice with no caption over it: screams Premiere never transcribed
    (also laughs and groans - so these are only SUGGESTED, off until you switch them on)."""
    import bisect
    spans = [(c.start_s, c.end_s) for c in captions if c.text]
    span_s, span_e = np.array([x[0] for x in spans], dtype=float), np.array([x[1] for x in spans], dtype=float)
    word_starts = [w[0] for w in words]
    base = np.median([peak_level(audio, r[0], r[1]) for r in regions if r[1] - r[0] > 0.3] or [0]) or 1.0
    out = []
    for a, b in regions:
        if b - a < BURST_MIN:
            continue
        near = np.nonzero((span_e > a) & (span_s < b))[0]         # only captions touching this burst (same sum, 30x faster)
        covered = sum(max(0.0, min(b, spans[k][1]) - max(a, spans[k][0])) for k in near) / (b - a)
        i, j = bisect.bisect_left(word_starts, a), bisect.bisect_left(word_starts, b)
        real_words = [w for w in words[i:j] if not template_for(w[2])]
        if covered > 0.3 or len(real_words) > 1:
            continue
        peak = peak_level(audio, a, b) / base
        if peak >= BURST_PEAK:
            out.append((a, min(b, a + MAX_SCREAM), peak))
    return out


def plan_screams(captions, regions, words, audio, cfg, sound_events=None):
    """Every scream candidate, each with on/off, as dicts. cfg = the project's "screams" settings."""
    def near(t, lst):
        return any(abs(t - x) < 0.3 for x in lst)
    by_index = {c.index: c for c in captions}
    plan = []
    for s, e, tpl, bang, idx, ratio in find_screams(captions, regions, words, audio, loud_ratio=0.0):
        loud = ratio >= cfg.get("loud", LOUD_RATIO)
        # a soft "ohhhh": stretched, not screamed. Past HELD_MAX it's often more than one sound -> suggested
        held = not loud and cfg.get("held", HELD_MIN) <= e - s <= HELD_MAX
        auto = (loud or held) and not cfg.get("only_mine")       # "only what I choose": found, but yours to switch on
        on = (auto and not near(s, cfg.get("off", []))) or (not auto and near(s, cfg.get("on", [])))
        plan.append(dict(start=s, end=e, tpl=tpl, bang=bang, replaces=idx, loud=ratio, soft=not loud,
                         source="caption" if loud and auto else ("drawn out" if held and auto else "quiet caption"), on=on,
                         was=", ".join(by_index[j].text for j in idx if j in by_index)))
    taken = [(p["start"], p["end"]) for p in plan]
    import sounds
    for s, e, peak in find_bursts(captions, regions, words, audio):
        if any(a - 0.3 < s < b for a, b in taken):
            continue
        if sounds.laugh_at(sound_events, s, e) >= 0.12:
            continue                      # the sound model hears laughing: it's a laugh, not a scream
        letters = cfg.get("letters", {}).get("%.2f" % s, "AH")
        plan.append(dict(start=s, end=e, tpl=template_from_letters(letters), bang=False, replaces=[], soft=False,
                         loud=peak, source="no caption", letters=letters, on=near(s, cfg.get("on", [])), was=""))
    for m in cfg.get("add", []):
        plan.append(dict(start=float(m["start"]), end=float(m["end"]), tpl=template_from_letters(m.get("letters")),
                         bang=True, replaces=[], soft=False, loud=0.0, source="added", letters=m.get("letters", "AH"),
                         on=True, was=""))
    plan.sort(key=lambda p: p["start"])
    return plan


def replaced_captions(captions, plan):
    """Captions hidden by the screams that are on: the ones they replace, plus any
    caption that starts while a scream is on screen (it would flash for a frame)."""
    hide = set()
    for p in plan:
        if not p["on"]:
            continue
        hide.update(p["replaces"])
        for c in captions:
            if p["start"] - 0.05 <= c.start_s < p["end"]:
                hide.add(c.index)
    return hide
