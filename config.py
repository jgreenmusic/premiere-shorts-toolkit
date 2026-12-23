"""Per-project settings: <project>_captions/toolkit.json.

Everything the app lets you change lives here, so each project keeps its own look,
its list of Shorts and your scream decisions. Missing keys fall back to DEFAULTS.
"""
import copy
import json
import os

DEFAULTS = {
    "sequence": None,             # which sequence to use (None = the one with captions / the first)
    "kind": "gaming",             # what the recording is: gaming (talk, screams, laughs) or music (KINDS below)
    "music": {                    # only used when kind is "music" (music.py)
        "captions": False,        # False = no speech-to-text at all: it invents words over music. True = caption
                                  # the singing / talking like any other project (steps 2 and 5 come back)
        "fade_in": 0.0,           # seconds of fade at the start of a Short's sound (0 = starts on the beat)
        "fade_out": 0.35,         # ...and at its end, so a cut never clicks or stops dead
    },
    "fit_timing": True,           # Premiere captions: move the ones that are off and hold each for as long as
                                  # its words are voiced, in everything the toolkit renders (step 2)
    "look": {
        "size": 76,               # caption text size, px on 1080x1920
        "position": 560,          # distance from the bottom, px (clears the Shorts buttons)
        "highlight": True,        # colour the word being spoken
        "text": "FFFFFF",
        "highlight_col": "FFD23C",
        "loud_col": "FF8A3C",
        "scream_col": "FF5A3C",
        "laugh_col": "8AE3FF",
        "loud_lines": True,       # shouted lines bigger + capitals
        "punct": "keep",          # punctuation on screen: keep / soft (no . , ; :) / all (no ? ! either)
        "preset_name": "",        # the preset this look started from (style.PRESETS / your own), "Custom" once changed
        "font": "Montserrat Black",
        "case": "as_said",        # as_said / upper / lower
        "words": 0,               # words on screen at once (0 = the whole caption)
        "hl_mode": "color",       # spoken word: color / bigger / box / fill (karaoke)
        "hl_text": "FFFFFF",      # text colour inside a highlight box
        "outline": 7, "outline_col": "000000", "shadow": 3,
        "box": False, "box_col": "000000", "box_opacity": 0.75,   # background box behind each line
        "anim": "pop",            # how a line comes in: pop / bounce / fade / none
        "spacing": 0,             # letter spacing, px
    },
    "layout": {
        "blur_trim": 0.25,        # 0 = whole gameplay visible with tall blur bands above/below;
                                  # 1 = gameplay fills the screen (sides cropped).
                                  # 0.25 = blur bands a quarter smaller than "whole gameplay"
        # only there once you set them (render.framing has the defaults): x, y (0-100: which part of the
        # picture shows, how high it sits), bg (blur / black / color), bg_col, bright, contrast, sat
    },
    "screams": {
        "loud": 1.6,              # how much louder than normal talk counts as a scream
        "on": [],                 # starts (s) of suggested screams you switched ON
        "off": [],                # starts (s) of detected screams you switched OFF
        "add": [],                # [{"start": s, "end": s, "letters": "AH"}] added by hand
        "letters": {},            # {"start": "OH"} letter choice for a suggestion
    },
    "laughs": {
        "on": [], "off": [],      # starts (s) of laughs you switched on / off
        "add": [],                # [{"start": s, "end": s, "style": "ha"}]
        "style": {},              # {"start": "heh"} spelling choice: heh, huh, hehe, ha, HA
    },
    "shorts": [],                 # [{"name": "...", "start": s, "end": s}]
    "markers": [],                # step 1: suggested range markers placed by the toolkit
                                  # [{"name", "start", "end", "score", "why"}]
    "dismissed": [],              # [[start, end]] suggestions you removed - never suggested again
    "post": {                     # step 7 - posting through Post Studio
        "subject": "",            # what it is, named exactly (e.g. the game) - posts only name what's here
        "notes": "",              # context the AI can trust (who's in it, channel, schedule...)
        "platforms": ["youtube_shorts", "tiktok", "instagram_reels", "facebook"],
        "settings": {},           # {platform: {upload setting: value}} e.g. made for kids, TikTok privacy
        "auto": False,            # after a render: write posts + schedule into the posting plan
        "short_notes": {},
        "avoid": "",              # comma list: names/words that must never appear in a post (e.g. friends' real names)
        "clean": False,           # no swearing in post text
        "detail": "quick",        # quick = one AI call a Short (title, one line, hashtags, tags to the max, ~10 s);
                                  # full = frames + summary + a write per platform (~95 s a Short)
        "examples": "",           # titles in Julian's own voice, one per line - the AI copies the voice
        "base_tags": "",          # comma list: tags that top every YouTube Short's tags up to the 500-char limit        # {short name: "what happens in this one"} - the best help for visual gags
    },
    "bleep": {                    # censor mode - OFF unless switched on (bleep.py)
        "on": False,
        "level": "strong",        # strong = f/s/b/c-words...; all = also ass, damn, hell, dick...
        "look": "grawlix",        # captions: grawlix "#$@&%!" / stars "f**k" / none
        "sound": "beep",          # audio: beep (1 kHz) / mute / none
        "extra": "",              # more words to bleep, comma separated
    },
    "sfx": {                      # sound effects (sfx.py) - OFF unless switched on
        "on": False,
        "volume": 0.5,            # all effects together. 100% = as the file is: the built-in sounds sit ~10 dB above
                                  # normal talk there, 50% ~4 dB above (measured on a real recording)
        "spacing": 0.4,           # seconds kept between two effects from rules
        "rules": [],              # when they fire: see sfx.py
        "add": [],                # [{"t": s, "sound": id, "volume": 1}] placed by hand
        "off": [],                # rule hits you switched off, "<rule>@<time>"
    },
    "bed": {                      # music under a Short (sfx.py) - OFF unless switched on; only tracks you added
        "on": False,
        "tracks": [],             # sound ids; several = shared out between the Shorts
        "volume": 0.15,
        "duck": 0.45,             # share of that level kept while someone talks
        "fade_in": 0.4, "fade_out": 1.0,
        "vary": True,             # True = each Short starts somewhere else in the track
        "skip": [],               # names of Shorts with no music
    },
    "long": {                     # long video made from the Shorts (longform.py)
        "title": "",
        "before": 8.0,            # seconds of the recording kept before each Short
        "after": 8.0,             # ...and after it
        "join": 30.0,             # Shorts this close together in the recording become one stretch
        "order": [],              # Short names in the order you set ([] = as in the recording)
        "skip": [],               # names of Shorts left out
        "titles": {},             # {Short name: chapter title}
        "captions": True,         # burn the captions in
        "music": False,           # the music under the Shorts (bed) here too; sound effects always come along
        "chapter_cards": True,    # show each chapter's title on screen for a few seconds
        "fade": 0.25,             # seconds of fade through black between chapters (0 = straight cut)
        "link": "",               # the long video's address once it is on YouTube
    },
    "speakers": {                 # colour captions by who is talking (speakers.py) - off until analysed
        "on": False,
        "who": {},                # {voice id in speakers.json: person name} - people/colours in ~/.shorts-toolkit.json
    },
    "premiere": {                 # step 6, Send to Premiere
        "animated": True,         # captions as clips of the animated template (ae_template.py), editable in
                                  # Essential Graphics; the drawn caption layer stays on V3, switched off
    },
    "caption_edits": {},          # {"<start s, 2 decimals>": {"text": "..."} or {"hide": true}} - fixes
                                  # made in the app; null = back to the original. Also "start"/"end" (s): timing fixes
    "caption_adds": [],           # [{"start": s, "end": s, "text": "..."}] captions you added (e.g. missed words)
    "caption_dismissed": [],      # starts (s) of "missing words" suggestions you dismissed
    "caption_heard_skip": [],     # caption keys whose "heard" suggestion (re-listen) you turned down
    "whisper_model": "",          # "" = the model of the transcript the project has (new: large-v3-turbo on
                                  # a graphics card, else small); set by "Transcribe again" in step 2
}


# What each kind of recording switches on. Add a kind here and the app's chooser shows it.
KINDS = {
    "gaming": dict(label="Gaming / talking", speech=True, reactions=True,
                   about="Picks loud, busy moments, screams and laughs. Shorts start and end in a pause in the talking."),
    "music": dict(label="Music stream", speech=False, reactions=False,
                  about="Picks where the music is fullest or something comes in. Shorts start on a beat or a change "
                        "in the music and end on a bar line, with a short fade. No captions unless you ask for them."),
}


def kind(cfg):
    k = cfg.get("kind")
    return k if k in KINDS else "gaming"


def speech_on(cfg):
    """Does this project use speech-to-text and captions?"""
    k = kind(cfg)
    return KINDS[k]["speech"] or bool(k == "music" and (cfg.get("music") or {}).get("captions"))


def reactions_on(cfg):
    """Screams and laughs (step 4)?"""
    return KINDS[kind(cfg)]["reactions"]


def path_for(outdir):
    return os.path.join(outdir, "toolkit.json")


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def for_short(cfg, short):
    """The project's settings with one Short's own on top. A Short in cfg["shorts"] can carry
        "look", "layout"   only the settings that differ from the project's
        "moves"            zooms you placed: [{"start", "end", "zoom", "x", "y", "ease"}]
        "texts"            words you put on the picture: [{"start", "end", "text", "look"}]
    (times are timeline seconds, so trimming the Short does not move them). They live on the Short
    itself: a new name keeps them. A Short with none of these gets cfg itself back."""
    own = {k: short[k] for k in ("look", "layout", "moves", "texts") if short and short.get(k)}
    return _merge(cfg, own) if own else cfg


def load(outdir):
    try:
        with open(path_for(outdir), encoding="utf-8") as f:
            return _merge(DEFAULTS, json.load(f))
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULTS)


def save(outdir, cfg):
    os.makedirs(outdir, exist_ok=True)
    tmp = path_for(outdir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path_for(outdir))


def update(outdir, patch):
    """Deep-merge a partial change (lists are replaced whole) and save."""
    cfg = _merge(load(outdir), patch)
    save(outdir, cfg)
    return cfg
