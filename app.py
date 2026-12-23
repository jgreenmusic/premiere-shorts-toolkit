"""Shorts Toolkit app - a local web UI over shorts.py.

    .venv\\Scripts\\pythonw app.py      (or double-click "Shorts Toolkit.cmd")

Runs only on this PC (127.0.0.1). Opens in your browser. Every button runs the same
shorts.py command you could type yourself; the log panel shows its output.
The server closes itself a minute after the browser tab is closed.
"""
import csv
import glob
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = getattr(sys, "frozen", False)                 # running as the installed app
RES = getattr(sys, "_MEIPASS", HERE)                   # bundled files (ui, fonts, scripts, models)
APPDIR = os.path.dirname(sys.executable) if FROZEN else HERE
PORT = 8765
BRIDGE_PORTS = (8765, 8767, 8768, 8769)   # where the Premiere panels look (8766 is the phone companion)
PY = sys.executable.replace("pythonw.exe", "python.exe")
SETTINGS = os.path.join(os.path.expanduser("~"), ".shorts-toolkit.json")
DEFAULT_DIRS = [os.path.join(os.path.expanduser("~"), "Desktop", "Projects")]

sys.path.insert(0, HERE)
from shorts import __version__  # noqa: E402

# -- errors, kept for "Copy log" so a friend can send you exactly what went wrong ----
ERRORS = []
ERROR_LOG = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ShortsToolkit", "errors.log")


def note_error(where):
    """Remember the exception being handled (full traceback) and append it to errors.log."""
    import traceback
    entry = "%s  %s\n%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), where, traceback.format_exc().rstrip())
    ERRORS.append(entry)
    del ERRORS[:-30]
    try:
        os.makedirs(os.path.dirname(ERROR_LOG), exist_ok=True)
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(entry + "\n\n")
    except OSError:
        pass


def diagnostics():
    """Plain text for the Copy log button: versions, the last job's full output, recent errors.
    The home folder is written as ~ so the user's Windows name isn't in what they paste."""
    import platform
    with LOCK:
        job = dict(JOB, lines=list(JOB["lines"]))
    out = ["Shorts Toolkit %s (%s)" % (__version__, "installed" if FROZEN else "from source"),
           "Windows %s  |  Python %s  |  %s" % (platform.version(), platform.python_version(), platform.machine()),
           "App folder: %s" % APPDIR,
           "Copied: %s" % time.strftime("%Y-%m-%d %H:%M:%S"), ""]
    if job.get("title") or len(job["lines"]) > 0:
        state = "running" if not job["done"] else "exit code %s" % job.get("code")
        out += ["== Last job: %s (%s) ==" % (job.get("title") or "?", state)] + job["lines"][-400:] + [""]
    out += ["== Recent app errors (%d) ==" % len(ERRORS)] + (ERRORS[-10:] or ["none"])
    text = "\n".join(str(x) for x in out)
    home = os.path.expanduser("~")
    for form in (home, home.replace("\\", "\\\\"), home.replace("\\", "/")):
        text = re.sub(re.escape(form), "~", text, flags=re.I)
    return text


# -- settings (remembered folders) ------------------------------------------------
def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"dirs": DEFAULT_DIRS}


def save_settings(s):
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)


# -- project discovery + outputs -------------------------------------------------------
SYNCED = re.compile(r"_captions-synced(?:-v(\d+))?$")


def base_of(path):
    from prproj import base_stem
    return base_stem(path)


def list_projects():
    seen, out = set(), []
    for d in load_settings().get("dirs", DEFAULT_DIRS):
        for p in glob.glob(os.path.join(d, "*.prproj")):
            p = os.path.normpath(p)
            if p in seen:
                continue
            seen.add(p)
            stem = os.path.splitext(os.path.basename(p))[0]
            m = SYNCED.search(stem)
            from prproj import COPY_2020
            out.append(dict(path=p, name=stem, base=os.path.basename(base_of(p)),
                            version="premiere 2020 copy" if stem.endswith(COPY_2020) else
                            ("synced v%s" % (m.group(1) or "1")) if m else "original",
                            modified=os.path.getmtime(p)))
    for p in load_settings().get("clips", []):           # recordings opened with "Open clip..."
        p = os.path.normpath(p)
        if p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        stem = os.path.splitext(os.path.basename(p))[0]
        out.append(dict(path=p, name=stem, base=stem, version="clip", clip=True, modified=os.path.getmtime(p)))
    out.sort(key=lambda x: -x["modified"])
    return out


_proj_cache = {}


def project(path):
    """Parsed project, cached until the file changes."""
    key = (path, os.path.getmtime(path))
    if key not in _proj_cache:
        from clip import open_project
        _proj_cache.clear()
        _proj_cache[key] = open_project(path).sequences()
    return _proj_cache[key]


def pick(seqs, cfg):
    import pipeline
    if not seqs:
        raise pipeline.ProjectError("This project has no sequences yet - add your footage to a timeline in Premiere and save.")
    name = cfg.get("sequence")
    for s in seqs:
        if s.name == name:
            return s
    return pipeline.pick_sequence(type("P", (), {"sequences": lambda self: seqs})())


def project_info(path):
    import config
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    seqs = project(path)
    cur = pick(seqs, cfg)
    from clip import is_clip
    return dict(path=path, outdir=outdir, shorts_dir=base_of(path) + "_shorts", premiere_dir=base_of(path) + "_premiere", config=cfg,
                sequence=cur.name, clip=is_clip(path), premiere=premiere_info(path),
                kind=config.kind(cfg), speech=config.speech_on(cfg), reactions=config.reactions_on(cfg),
                kinds=[dict(id=k, label=v["label"], about=v["about"]) for k, v in config.KINDS.items()],
                sequences=[dict(name=s.name, captions=len(s.captions), video=len(s.video), audio=len(s.audio),
                                markers=len(s.markers), seconds=round(s.end_s, 1)) for s in seqs],
                results=results(outdir, base_of(path) + "_shorts", cfg, cur), transcript=transcript_info(outdir, cfg))


def transcript_info(outdir, cfg):
    """Step 2's Transcript card: which Whisper model the words come from, and what else is kept."""
    import captions as cap
    import whisper_gpu
    files, cur = cap.words_files(outdir), cap.words_file(outdir, cfg)
    on = next(((m, g) for p, m, g in files if p == cur), ("", False))
    old = bool(on[1] and cur and not cur.endswith("-gpu2.json"))      # made before the 0.39.0 listening fixes
    return dict(model=cap.project_model(outdir, cfg), current=on[0], gpu=on[1], old=old,
                kept=sorted({m for _, m, _ in files if m and m != on[0]}), best=cap.BEST_MODEL,
                gpu_found=bool(whisper_gpu.find(cap.BEST_MODEL)))


def marker_segments(path):
    import config
    cfg = config.load(base_of(path) + "_captions")
    seq = pick(project(path), cfg)
    have = {(round(s["start"], 1), round(s["end"], 1)) for s in cfg["shorts"]}
    seg = lambda a, b, name, kind: dict(start=round(a, 3), end=round(b, 3), seconds=round(b - a, 1), name=name,
                                        kind=kind, added=(round(a, 1), round(b, 1)) in have)
    import pipeline
    markers = pipeline.with_toolkit_markers(seq.markers, cfg)        # + the ones placed in step 1
    # range markers (made in Premiere, by step 1, or by shorts-to-markers.jsx) are Shorts already
    ranges = [seg(m.start_s, m.start_s + m.dur_s, re.sub(r"^(Short|Suggested): ", "", m.name), "range")
              for m in markers if m.dur_s > 0.5]
    cuts = [m.start_s for m in markers if m.dur_s <= 0.5] + [seq.end_s]
    between = [seg(a, b, "", "between") for a, b in zip(cuts, cuts[1:]) if b - a >= 1]
    return ranges + between


def results(outdir, shorts_dir, cfg, seq=None):
    """seq: the read sequence - with it each render also says whether its timeline changed (stale.py)."""
    r = {}
    rep = os.path.join(outdir, "caption-report.csv")
    if os.path.exists(rep):
        counts, total = {}, 0
        with open(rep, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                total += 1
                for s in row["status"].split("+"):
                    counts[s] = counts.get(s, 0) + 1
        drift = []
        txt = os.path.join(outdir, "caption-report.txt")
        if os.path.exists(txt):
            for line in open(txt, encoding="utf-8"):
                m = re.match(r"\s+(\d+:\d\d:\d\d)\s+([+-]\d+\.\d+)s", line)
                if m:
                    drift.append([m.group(1), float(m.group(2))])
        of = ""
        lc = os.path.join(outdir, "last-check.txt")
        if os.path.exists(lc):
            m = SYNCED.search(os.path.splitext(open(lc, encoding="utf-8").read().strip())[0])
            of = ("synced v%s" % (m.group(1) or "1")) if m else "original"
        r["check"] = dict(total=total, counts=counts, drift=drift, when=os.path.getmtime(rep), of=of)
    sj = os.path.join(outdir, "screams.json")
    if os.path.exists(sj):
        with open(sj, encoding="utf-8") as f:
            items = json.load(f)
        r["screams"] = dict(items=items, srt=os.path.join(outdir, "captions-with-screams.srt"),
                            when=os.path.getmtime(sj),
                            stale=os.path.getmtime(os.path.join(outdir, "toolkit.json")) > os.path.getmtime(sj)
                            if os.path.exists(os.path.join(outdir, "toolkit.json")) else False)
    lj = os.path.join(outdir, "laughs.json")
    if os.path.exists(lj):
        with open(lj, encoding="utf-8") as f:
            items = json.load(f)
        r["laughs"] = dict(items=items, installed=items is not None, when=os.path.getmtime(lj))
    short = os.path.join(outdir, "too-short-captions.txt")
    if os.path.exists(short):
        r["too_short"] = max(0, sum(1 for _ in open(short, encoding="utf-8")) - 3)
    em = os.path.join(outdir, "premiere-emphasis.csv")
    if os.path.exists(em):
        kinds = {}
        with open(em, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
        r["prepare"] = dict(loud=kinds.get("loud", 0), scream=kinds.get("scream", 0), when=os.path.getmtime(em))
    import previews
    previews.prune(outdir)                       # old previews go; the newest always stays
    r["previews"] = previews.listing(outdir)
    from shorts import safe_name
    import stale
    r["renders"] = {}
    recs = stale.load(outdir)
    for s in cfg.get("shorts", []):
        f = os.path.join(shorts_dir, safe_name(s["name"]) + ".mp4")
        if os.path.exists(f):
            try:                                 # what changed since it was rendered (step 6 "Re-render the changed")
                why = stale.status(cfg, s, f, seq, recs)["why"]
            except Exception:
                why = []
            r["renders"][s["name"]] = dict(path=f, when=os.path.getmtime(f), why=why)
    return r


# -- step 7: posting (through Post Studio) -------------------------------------------
PLATFORM_CACHE = {}


def post_view(path):
    import config
    import posting
    from shorts import safe_name
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    st = posting.status()
    out = dict(status=st, config=cfg.get("post") or config.DEFAULTS["post"], shorts=[], queue=[], platforms=[],
               ai=posting.ai_status())
    if not st["ok"]:
        return out
    try:
        if "list" not in PLATFORM_CACHE:
            PLATFORM_CACHE["list"] = posting.platforms()
        out["platforms"] = PLATFORM_CACHE["list"]
        sdir = base_of(path) + "_shorts"
        vids = [os.path.join(sdir, safe_name(x["name"]) + ".mp4") for x in cfg["shorts"]]
        have = {os.path.normcase(os.path.normpath(r["file"])): r for r in posting.show([v for v in vids if os.path.exists(v)])}
        for i, (x, v) in enumerate(zip(cfg["shorts"], vids)):
            r = have.get(os.path.normcase(os.path.normpath(v))) or {}
            out["shorts"].append(dict(i=i, name=x["name"], video=v, rendered=os.path.exists(v), seconds=round(x["end"] - x["start"], 1),
                                      posts=r.get("posts") or {}, subject=r.get("subject", "")))
        out["queue"] = posting.queue(os.path.abspath(path))
        out["ready"] = posting.readiness()
    except Exception as e:                        # Post Studio broken: say so, keep the rest of the app working
        out["status"] = dict(st, ok=False, error="Post Studio answered with an error: %s" % e)
    return out


# -- step 8: publish to YouTube ---------------------------------------------------------
UPLOADS = {}                      # the channel's uploads, fetched on demand (they only change when you act)


def _project_shorts(path):
    import config
    from shorts import safe_name
    cfg = config.load(base_of(path) + "_captions")
    sdir = base_of(path) + "_shorts"
    return cfg, [(i, x, os.path.join(sdir, safe_name(x["name"]) + ".mp4")) for i, x in enumerate(cfg["shorts"])]


def yt_view(path, refresh=False):
    import posting
    import youtube_step
    st = posting.status()
    out = dict(engine=st, account=None, plan=[], task={}, shorts=[], upload=[], fetched=None, error=None)
    if not st["ok"]:
        return out
    E = posting.engine()
    pub = E["publish"]
    acc = pub.accounts_status(check=False).get("youtube", {})
    out.update(account=dict(connected=bool(acc.get("connected")), who=acc.get("who")),
               plan=pub.settings()["plan"].get("youtube_shorts") or [], task=pub.task_status(),
               plan_label=pub.plan_label(pub.settings()["plan"].get("youtube_shorts") or []),
               plan_rows=[dict(time="%02d:%02d" % (h, m), days=[pub.DAYS[d] for d in sorted(ds)])
                          for h, m, ds in pub.plan_entries(pub.settings()["plan"].get("youtube_shorts") or [])],
               upload=[u for u in E["generate"].platforms(E["store"].ROOT)["youtube_shorts"].get("upload", [])
                       if u["key"] not in ("privacy", "notify", "thumbnail")])
    cfg, shorts = _project_shorts(path)
    uploads = None
    if acc.get("connected"):
        if refresh or "list" not in UPLOADS:
            try:
                UPLOADS.update(list=E["studio"].list_uploads(5000), when=time.time())   # ALL uploads: at 100 an older draft fell off the end and would have been uploaded twice
            except Exception as e:
                out["error"] = "Couldn't read your channel: %s" % e
        uploads = UPLOADS.get("list")
        out["fetched"] = UPLOADS.get("when")
    out["shorts"] = youtube_step.state(path, shorts, None, uploads)
    out["settings"] = (cfg.get("post") or {}).get("yt") or {}
    return out


def yt_rows(b):
    """The Shorts chosen on the page -> youtube_step.plan rows (nothing is sent)."""
    import posting
    import youtube_step
    cfg, shorts = _project_shorts(b["path"])
    uploads = UPLOADS.get("list") or []
    want = set(int(i) for i in b.get("indexes") or [])
    items = [r for r in youtube_step.state(b["path"], shorts, None, uploads) if not want or r["i"] in want]
    return youtube_step.plan(b["path"], items, uploads, b.get("mode", "plan"), b.get("start"), b.get("every", 24),
                             b.get("visibility", "schedule"), b.get("settings") or {}, bool(b.get("redo")))


def yt_task(on):
    import posting
    pub = posting.engine()["publish"]
    if not on:
        return pub.task_remove()
    if FROZEN:
        return pub.task_install(exe=os.path.join(APPDIR, "shorts-cli.exe"), args="publish-due", workdir=APPDIR)
    pyw = PY.replace("python.exe", "pythonw.exe")
    return pub.task_install(exe=pyw, args='"%s" publish-due' % os.path.join(HERE, "shorts.py"), workdir=HERE)


def tt_view(path):
    import posting
    import tiktok_step
    st = posting.status()
    out = dict(engine=st, account=None, plan=[], rows=[], task={}, auto=False)
    if not st["ok"]:
        return out
    pub = posting.engine()["publish"]
    acc = pub.accounts_status(check=False).get("tiktok", {})
    plan = pub.settings()["plan"].get("tiktok") or []
    cfg, shorts = _project_shorts(path)
    out.update(account=dict(connected=bool(acc.get("connected")), who=acc.get("who"), has_app=bool(acc.get("has_app"))),
               plan=plan, plan_label=pub.plan_label(plan), task=pub.task_status(),
               auto=bool(((cfg.get("post") or {}).get("tt") or {}).get("auto")), rows=tiktok_step.state(shorts))
    return out


def autopilot_publish(path, indexes):
    """After autopilot wrote the posts: publish those Shorts with step 8's saved settings."""
    import config
    y = ((config.load(base_of(path) + "_captions").get("post") or {}).get("yt")) or {}
    try:
        yt_view(path, refresh=True)                  # fresh channel state, so nothing is uploaded twice
        b = dict(path=path, indexes=indexes or [], mode=y.get("mode") or "plan", start=y.get("start"), every=y.get("every") or 24,
                 visibility=y.get("visibility") or "schedule", settings=y.get("settings") or {})
        rows = yt_rows(b)
    except Exception as e:                           # e.g. no posting times yet - say so in the log, don't guess
        with LOCK:
            JOB["lines"].append("Autopilot didn't publish to YouTube: %s (set it up in step 8)." % e)
        autopilot_tiktok(path, indexes)              # TikTok doesn't depend on YouTube's settings
        return
    fd, pf = tempfile.mkstemp(prefix="yt-plan-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(dict(rows=rows, settings=b["settings"], visibility=b["visibility"]), f)
    UPLOADS.clear()
    run_job("Publishing to YouTube (autopilot)", command("publish", dict(path=path, plan_file=pf)),
            lambda code: autopilot_tiktok(path, indexes))


def autopilot_tiktok(path, indexes):
    """Autopilot, TikTok: the new Shorts go to TikTok drafts at the next TikTok posting times."""
    import config
    if not (((config.load(base_of(path) + "_captions").get("post") or {}).get("tt")) or {}).get("auto"):
        return
    run_job("Sending to TikTok drafts (autopilot)", command("tiktok", dict(path=path, indexes=indexes or [])))


def open_post_studio():
    """Open Post Studio's Publish page (starting it if it isn't running)."""
    import posting
    import urllib.request
    try:
        urllib.request.urlopen("http://127.0.0.1:8770/api/state", timeout=1)
        webbrowser.open("http://127.0.0.1:8770/?view=publish")
    except OSError:
        pyw = posting.python().replace("python.exe", "pythonw.exe")
        subprocess.Popen([pyw, os.path.join(posting.home(), "app.py")], cwd=posting.home(),
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# -- the other window: Shorts Auto Run <-> Shorts Toolkit (peer.py) --------------------------
ME = "toolkit"                    # desktop.py sets "autorun" when this process is the Auto Run window
SHOW = None                       # set by desktop.py: show a project (and step) in this window, bring it to the front
STEPS = ("markers", "captions", "shorts", "screams", "look", "sound", "render", "post", "publish", "long", "premiere")


def busy_message():
    import peer
    job = peer.busy_with(ME)
    if job:
        return "%s is busy (%s) - wait for it to finish, or stop it there." % (peer.NAMES[peer.other(ME)], job)
    return "Something is already running."


def remember(path):
    """Make sure the project list shows this project (a clip opened in the other window, or a
    project from a folder this window was never pointed at)."""
    from clip import is_clip
    p = os.path.normpath(path)
    if any(os.path.normcase(x["path"]) == os.path.normcase(p) for x in list_projects()):
        return
    s = load_settings()
    if is_clip(p):
        s["clips"] = [p] + [c for c in s.get("clips", []) if os.path.normcase(c) != os.path.normcase(p)]
    else:
        d = os.path.dirname(p)
        s["dirs"] = s.get("dirs", DEFAULT_DIRS) + ([d] if d not in s.get("dirs", DEFAULT_DIRS) else [])
    save_settings(s)


def hand_over(who, path, tab=None):
    """Show this project in the other program: tell it if it is open, start it if it isn't."""
    import peer
    body = dict(path=path, tab=tab if tab in STEPS else None)
    if peer.tell(who, "/api/goto", body) is not None:
        return dict(ok=True, started=False)
    args = (["--autorun"] if who == "autorun" else []) + (["--project", path] if path else []) + (["--tab", tab] if tab in STEPS else [])
    if FROZEN:
        cmd = [os.path.join(APPDIR, "Shorts Toolkit.exe")] + args
    else:
        cmd = [PY.replace("python.exe", "pythonw.exe"), os.path.join(HERE, "desktop.py")] + args
    subprocess.Popen(cmd, cwd=APPDIR, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return dict(ok=True, started=True)


# -- jobs ------------------------------------------------------------------------------
JOB = {"id": 0, "lines": [], "done": True, "code": None, "title": "", "started": 0, "stopped": False, "paused": False}
PROC = [None]                     # the running job's process, so it can be stopped
HOLD = [None]                     # Auto Run: what to call this program "busy with" for a whole run, between its jobs too


def _tree(pid):
    import psutil
    try:
        root = psutil.Process(pid)
        return [root] + root.children(recursive=True)
    except psutil.NoSuchProcess:
        return []


def pause_job(pause=True):
    """Freeze (or continue) the running job and everything it started, in place:
    a paused render picks up exactly where it stopped."""
    p = PROC[0]
    if not p or p.poll() is not None:
        return False
    for proc in _tree(p.pid):
        try:
            proc.suspend() if pause else proc.resume()
        except Exception:
            pass
    JOB["paused"] = pause
    if pause:
        JOB["paused_at"] = time.time()
    else:
        JOB["started"] += time.time() - JOB.get("paused_at", time.time())   # pause doesn't count as time spent
    return True


def stop_job():
    """Stop the running job and everything it started (ffmpeg included)."""
    p = PROC[0]
    if not p or p.poll() is not None:
        return False
    JOB["stopped"] = True
    if JOB.get("paused"):
        pause_job(False)                        # a frozen process can't be asked to exit
    JOB["paused"] = False
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        p.kill()
    return True
LOCK = threading.Lock()


def command(action, o):
    p = o["path"]
    if action == "check":
        return ["captions", p]
    if action == "fix":
        return ["captions", p, "--fix"]
    if action == "screams":
        return ["screams", p]
    if action == "prepare":
        return ["prepare", p]
    if action == "preview":
        return ["style", p, "--preview", str(o["at"]), "--seconds", str(o.get("seconds", 10))] + (
            ["--index", str(int(o["index"]))] if o.get("index") is not None else [])
    if action == "make":
        c = ["make", p, "--preset", o.get("preset", "medium")]
        if o.get("indexes"):
            return c + ["--indexes", ",".join(str(int(i)) for i in o["indexes"])]
        return c + (["--index", str(int(o["index"]))] if o.get("index") is not None else [])
    if action == "moments":
        return ["moments", p]
    if action == "long":
        return ["long", p, "--preset", o.get("preset", "medium")]
    if action == "long-premiere":
        return ["long", p, "--premiere"]
    if action == "to-premiere":
        if o.get("indexes"):
            return ["to-premiere", p, "--indexes", ",".join(str(int(i)) for i in o["indexes"])]
        return ["to-premiere", p] + (["--index", str(int(o["index"]))] if o.get("index") is not None else [])
    if action == "markers":
        return ["markers", p, "--count", str(int(o.get("count", 10))), "--min", str(o.get("min", 15)),
                "--max", str(o.get("max", 30))] + (["--replace"] if o.get("replace") else [])
    if action == "timeline":
        return ["timeline", p, "--count", str(int(o.get("count", 12))), "--min", str(o.get("min", 15)),
                "--max", str(o.get("max", 30))]
    if action == "speech":
        return ["speech", p]
    if action == "speakers":
        return ["speakers", p, "--people", str(int(o.get("people") or 0))]
    if action == "relisten":
        return ["relisten", p, "--start", "%.2f" % float(o["start"]), "--end", "%.2f" % float(o["end"])]
    if action == "transcribe":
        return ["transcribe", p, "--model", str(o.get("model") or "large-v3-turbo")]
    if action == "post":
        c = ["post", p]
        if o.get("indexes"):
            c += ["--indexes", ",".join(str(int(i)) for i in o["indexes"])]
        if o.get("platforms"):
            c += ["--platforms", ",".join(o["platforms"])]
        if o.get("schedule"):
            c += ["--schedule", str(o["schedule"])]
        return c + (["--fresh"] if o.get("fresh") else [])
    if action == "publish":
        return ["publish", p, "--plan", o["plan_file"]]
    if action == "tiktok":
        c = ["tiktok", p, "--when", o.get("when") or "plan"]
        return c + (["--indexes", ",".join(str(int(i)) for i in o["indexes"])] if o.get("indexes") else [])
    if action == "tt-connect":
        return ["tiktok", "--connect"]
    if action == "yt-connect":
        return ["yt-connect"] + (["--forget"] if o.get("forget") else [])
    if action == "burn":
        return ["style", p, "--video", o["video"], "--start", str(o.get("start") or "0")]
    raise ValueError("unknown action %s" % action)


def after_render(path, idx):
    """What follows a render: nothing, or - with Autopilot on for this project - write the posts,
    then publish them like step 8 would."""
    import config
    if not (config.load(base_of(path) + "_captions").get("post") or {}).get("auto"):
        return None

    def after(code):
        if code == 0:
            run_job("Writing posts (autopilot)", command("post", dict(path=path, indexes=idx)),
                    lambda c: c == 0 and autopilot_publish(path, idx))
    return after


def markers_to_shorts(path):
    """Step 1's "Turn all into Shorts", for the quick run: every marker that isn't a Short yet
    becomes one. Returns the new Shorts' places in the list."""
    import config
    from shorts import write_marker_csv
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    shorts, new = list(cfg.get("shorts") or []), []
    for m in cfg.get("markers") or []:
        if any(abs(x["start"] - m["start"]) < 1 and abs(x["end"] - m["end"]) < 1 for x in shorts):
            continue
        new.append(len(shorts))
        shorts.append(dict(name=re.sub(r"^Marker", "Short", m["name"]), start=m["start"], end=m["end"]))
    if new:
        cfg = config.update(outdir, {"shorts": shorts})
        write_marker_csv(outdir, cfg["shorts"])
    return new


def run_job(title, argv, after=None):
    import peer
    if peer.busy_with(ME):                       # the other window is rendering / writing: one job at a time
        return None
    with LOCK:
        if not JOB["done"]:
            return None
        JOB.update(id=JOB["id"] + 1, lines=["$ shorts.py " + " ".join(argv)],
                   done=False, code=None, title=title, started=time.time())
        jid = JOB["id"]
    peer.set_job(ME, title)

    def work():
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        # the installed app ships a console twin, shorts-cli.exe; from source we run shorts.py
        cmd = [os.path.join(APPDIR, "shorts-cli.exe")] if FROZEN else [PY, os.path.join(HERE, "shorts.py")]
        JOB["stopped"] = False
        JOB["paused"] = False
        proc = subprocess.Popen(cmd + argv, cwd=APPDIR, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        PROC[0] = proc
        buf = b""
        while True:
            ch = proc.stdout.read(1)
            if not ch:
                break
            if ch in (b"\n", b"\r"):
                if buf.strip():
                    line = buf.decode("utf-8", "replace")
                    with LOCK:
                        # ffmpeg progress rewrites one line: keep only the latest
                        if line.startswith("frame=") and JOB["lines"] and JOB["lines"][-1].startswith("frame="):
                            JOB["lines"][-1] = line
                        else:
                            JOB["lines"].append(line)
                buf = b""
            else:
                buf += ch
        proc.wait()
        with LOCK:
            if JOB["stopped"]:
                JOB["lines"].append("Stopped.")
            JOB.update(done=True, code=proc.returncode)
        PROC[0] = None
        peer.set_job(ME, HOLD[0])
        if after:
            after(0 if JOB["stopped"] is False and proc.returncode == 0 else (proc.returncode or 1))

    threading.Thread(target=work, daemon=True).start()
    return jid


def make_snippet(path, a, b):
    """mp3 of the timeline audio around a scream candidate (0.5 s either side)."""
    import config
    import render
    from types import SimpleNamespace
    outdir = base_of(path) + "_captions"
    seq = pick(project(path), config.load(outdir))
    d = os.path.join(outdir, "snippets")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, "%.2f-%.2f.mp3" % (a, b))
    if not os.path.exists(out):
        render.snippet(SimpleNamespace(seq=seq), max(0, a - 0.5), b + 0.5, out)
    return out


def premiere_speakers(path):
    """Step 5 "Get speakers from Premiere": read who talks when from the transcript Premiere
    made with Speaker labeling on (speakers.py). Returns (answer, http status)."""
    import bridge
    import config
    import premiere_auto
    import speakers
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    if not bridge.connected("uxp"):
        return dict(error=premiere_auto.SPEECH_HELP if premiere_auto.exe() else "Premiere isn't installed on this PC."), 409
    seq = pick(project(path), cfg)
    p = bridge.panel("uxp") or {}
    if os.path.normcase(os.path.normpath(p.get("project") or "")) != os.path.normcase(os.path.normpath(path)):
        bridge.call("uxp", dict(op="open", project=path), 120)      # bring the project to the front
    ok, msg, data = bridge.call_data("uxp", dict(op="speakers", project=path, sequence=seq.name), 180)
    if not ok:
        return dict(error=msg or premiere_auto.SPEECH_HELP), 409
    result = speakers.from_premiere(data.get("transcripts") or {}, data.get("items") or [])
    if len(result["voices"]) < 2:
        return dict(error="Premiere's transcript has %s. In Premiere's Text panel, transcribe this sequence again "
                          "with Speaker labeling turned on, then press this again. Names you give the speakers "
                          "there (Speaker 1 > a name) carry over."
                          % ("no speakers" if not result["voices"] else "only one speaker")), 409
    speakers.save(outdir, result)
    speakers.after_new(outdir, result)
    return dict(speakers.summary(outdir), message=msg), 200


# -- native file dialog --------------------------------------------------------------------
DIALOG = None          # set by desktop.py: native dialogs from the app window


def browse(kind):
    if DIALOG:
        return DIALOG(kind)
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    if kind == "project":
        p = filedialog.askopenfilename(title="Choose a Premiere project",
                                       filetypes=[("Premiere project", "*.prproj")])
    elif kind == "clip":
        p = filedialog.askopenfilename(title="Choose a recording or video clip",
                                       filetypes=[("Video", "*.mp4 *.mov *.mkv *.m4v *.webm *.avi *.flv *.ts"), ("All files", "*.*")])
    elif kind == "video":
        p = filedialog.askopenfilename(title="Choose the video you exported from Premiere",
                                       filetypes=[("Video", "*.mp4 *.mov *.mkv"), ("All files", "*.*")])
    else:
        p = filedialog.askdirectory(title="Choose a folder with Premiere projects")
    root.destroy()
    return os.path.normpath(p) if p else None


def open_path(path, how):
    if how == "vscode":
        subprocess.Popen(["cmd", "/c", "code", path], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    elif how == "folder":
        subprocess.Popen(["explorer", "/select,", path] if os.path.isfile(path) else ["explorer", path])
    else:
        os.startfile(path)


def long_view(path):
    """The long video's framework for the page. Nothing is rendered or changed."""
    import config
    import longform
    import sfx
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    seq = pick(project(path), cfg)
    m = sfx.load_moments(outdir)
    parts = longform.outline(cfg, m, seq.end_s)
    d = base_of(path) + "_long"
    made = sorted((f for f in glob.glob(os.path.join(d, "*.mp4")) if not f.endswith(".part.mp4")), key=os.path.getmtime)
    row = lambda s, on: dict(name=s["name"], start=s["start"], end=s["end"], title=longform.title_of(cfg, s), on=on)
    left_out = (cfg.get("long") or {}).get("skip") or []
    return dict(parts=parts, total=longform.total(parts), chapters=longform.chapters(parts), problems=longform.problems(parts),
                moments=bool(m), folder=d, video=made[-1] if made else None,
                shorts=[row(s, True) for s in longform.ordered(cfg)] + [row(s, False) for s in cfg["shorts"] if s["name"] in left_out])


# -- Premiere bridge (bridge.py) --------------------------------------------------------------
def bridge_start(path, engine, style):
    import bridge
    import config
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    seq = pick(project(path), cfg)
    err = bridge.start(path, outdir, seq.name, engine, style, cfg["look"].get("punct", "keep"))
    if err or engine == "adobe":
        return err

    def after(code):
        if code != 0:
            return bridge.fail("the toolkit couldn't hear the words (see the log)")
        with open(os.path.join(outdir, "premiere-words.json"), encoding="utf-8") as f:
            bridge.words_ready(json.load(f))
    if not run_job("Hearing the words for Premiere captions", ["speech", path], after=after):
        bridge.fail("something else is running - try again when it's done")
        return "Something is already running."
    return None


# Premiere writes the captions with nobody at the keyboard (premiere_auto.py) - step 2's
# "Have Premiere write them". Shorts Auto Run takes the same route in its Captions step.
PREMIERE = dict(running=False, path=None, lines=[], project=None, error=None, stop=False)


def premiere_captions(path, style="premiere"):
    """Start it for this project or recording. Returns an error string or None."""
    import config
    import premiere_auto
    outdir = base_of(path) + "_captions"
    cfg = config.load(outdir)
    seq = pick(project(path), cfg)
    with LOCK:
        if PREMIERE["running"]:
            return "Premiere is already writing captions - wait for it, or stop it."
        PREMIERE.update(running=True, path=path, lines=[], project=None, error=None, stop=False)

    def work():
        try:
            made = premiere_auto.captions(path, seq.name, style, cfg["look"].get("punct", "keep"),
                                          say=lambda text: PREMIERE["lines"].append(time.strftime("%H:%M:%S ") + text),
                                          stopped=lambda: PREMIERE["stop"])
            remember(made)
            PREMIERE["project"] = made
        except premiere_auto.Stopped:
            PREMIERE["error"] = "Stopped."
        except premiere_auto.Problem as e:
            PREMIERE["error"] = str(e)
        except Exception as e:                           # noqa: BLE001 - shown in the app, kept for Copy log
            note_error("Premiere captions")
            PREMIERE["error"] = str(e)
        finally:
            PREMIERE["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return None


def premiere_view():
    import premiere_auto
    st = premiere_auto.status()
    return dict(PREMIERE, lines=list(PREMIERE["lines"]), installed=st["installed"], speech=st["speech"], year=st["year"])


# "Make a Premiere 2020 copy" (premiere2020.py): one at a time, shown on every step of that project
COPY2020 = dict(running=False, path=None, lines=[], copy=None, error=None, stop=False)


def premiere2020_copy(path):
    """Start making the Premiere 2020 copy of this project. Returns an error string or None."""
    import premiere2020
    import premiere_auto
    with LOCK:
        if COPY2020["running"]:
            return "A Premiere 2020 copy is already being made - wait for it."
        COPY2020.update(running=True, path=path, lines=[], copy=None, error=None, stop=False)

    def work():
        try:
            COPY2020["copy"] = premiere2020.make_copy(
                path, say=lambda text: COPY2020["lines"].append(time.strftime("%H:%M:%S ") + text),
                stopped=lambda: COPY2020["stop"])
        except premiere_auto.Stopped:
            COPY2020["error"] = "Stopped."
        except (premiere_auto.Problem, ValueError) as e:
            COPY2020["error"] = str(e)
        except Exception as e:                           # noqa: BLE001 - shown in the app, kept for Copy log
            note_error("Premiere 2020 copy")
            COPY2020["error"] = str(e)
        finally:
            COPY2020["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return None


def premiere2020_view():
    return dict(COPY2020, lines=list(COPY2020["lines"]))


def premiere_info(path):
    """For the project page: which Premiere the toolkit uses, and whether this project opens in it."""
    import premiere2020
    import premiere_auto
    from clip import is_clip
    st = premiere_auto.status()
    if is_clip(path):
        return dict(st, clip=True)
    fmt = premiere2020.project_format(path)
    cp = premiere2020.copy_path(path)
    return dict(st, clip=False, format=fmt, opens_in_2020=fmt is not None and fmt <= premiere2020.FORMAT_2020,
                is_copy=premiere2020.is_copy(path), copy=cp if os.path.exists(cp) else None,
                copy_name=os.path.basename(cp), year_2020=any(i["year"] == 2020 for i in st["installs"]))


# step 6's "Send to Premiere": after the files are written, Premiere makes "<name> - Shorts.prproj"
# with the Shorts in it (premiere_auto.shorts_project)
SHORTS_PRJ = dict(running=False, lines=[], project=None, message=None, error=None)


def premiere_shorts(path):
    import premiere_auto
    with LOCK:
        if SHORTS_PRJ["running"]:
            return "Premiere is already making the Shorts project - wait for it."
        SHORTS_PRJ.update(running=True, lines=[], project=None, message=None, error=None)

    def work():
        try:
            SHORTS_PRJ["project"], SHORTS_PRJ["message"] = premiere_auto.shorts_project(
                base_of(path) + "_premiere", os.path.basename(base_of(path)),
                say=lambda text: SHORTS_PRJ["lines"].append(time.strftime("%H:%M:%S ") + text))
        except premiere_auto.Problem as e:
            SHORTS_PRJ["error"] = str(e)
        except Exception as e:                           # noqa: BLE001 - shown in the app, kept for Copy log
            note_error("Premiere Shorts project")
            SHORTS_PRJ["error"] = str(e)
        finally:
            SHORTS_PRJ["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return None


# -- HTTP -------------------------------------------------------------------------------------
LAST_SEEN = [time.time()]
# installable-app files (phones fetch these before pairing)
STATIC = {"/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
          "/sw.js": ("sw.js", "text/javascript"), "/icon-192.png": ("icon-192.png", "image/png"),
          "/icon-512.png": ("icon-512.png", "image/png"), "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png")}
PUBLIC = set(STATIC) | {"/api/pair"}
PC_ONLY = {"/api/browse", "/api/open", "/api/goto", "/api/autorun/open"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def handle(self):
        # a video player cancels downloads whenever it seeks - that's normal, not an error
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    # -- the phone/tablet listener (remote.py) -----------------------------------------
    @property
    def remote(self):
        return getattr(self.server, "remote", False)

    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def guard(self, path):
        """True if the request may go on. On the remote listener: paired devices only,
        and never the things that act on the PC itself."""
        if not self.remote:
            return True
        import remote
        if path in PUBLIC:
            return True
        if not remote.check(self.cookie(remote.COOKIE)):
            if path == "/":
                self.send_file(os.path.join(RES, "ui", "pair.html"))
            else:
                self.send_json({"error": "This device isn't paired - open the toolkit's address again to pair."}, 401)
            return False
        if path in PC_ONLY or path.startswith("/api/remote") or path.startswith("/api/bridge") or path.startswith("/api/premiere"):
            self.send_json({"error": "That only works on the PC itself."}, 403)
            return False
        return True

    def known_project(self, p):
        """Remote devices may only work on projects the toolkit already lists."""
        if not self.remote or not p:
            return True
        want = os.path.normcase(os.path.normpath(p))
        return any(os.path.normcase(x["path"]) == want for x in list_projects())

    def do_GET(self):
        LAST_SEEN[0] = time.time()
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if not self.guard(u.path):
                return
            if not self.known_project(q.get("path") if u.path != "/media" else q.get("project")):
                return self.send_json({"error": "Unknown project."}, 403)
            if u.path == "/":
                return self.send_file(os.path.join(RES, "ui", "index.html"))
            if u.path in STATIC:
                return self.send_file(os.path.join(RES, "ui", STATIC[u.path][0]), STATIC[u.path][1])
            if u.path == "/api/remote":
                import remote
                return self.send_json(remote.info())
            if u.path == "/api/bridge":
                import bridge
                import premiere_install
                return self.send_json(dict(bridge.status(), installed=premiere_install.installed()))
            if u.path == "/api/bridge/auto":
                return self.send_json(premiere_view())
            if u.path == "/api/bridge/shorts":
                return self.send_json(dict(SHORTS_PRJ, lines=list(SHORTS_PRJ["lines"])))
            if u.path == "/api/premiere2020":
                return self.send_json(premiere2020_view())
            if u.path == "/api/diag":
                return self.send_json({"text": diagnostics()})
            if u.path == "/api/state":
                return self.send_json(dict(version=__version__, projects=list_projects(), remote=self.remote,
                                           dirs=load_settings().get("dirs", DEFAULT_DIRS),
                                           scripts=sorted(os.path.basename(p) for p in
                                                          glob.glob(os.path.join(RES, "premiere", "*.jsx")))))
            if u.path == "/api/info":
                return self.send_json(project_info(q["path"]))
            if u.path == "/api/post":
                return self.send_json(post_view(q["path"]))
            if u.path == "/api/tt":
                return self.send_json(tt_view(q["path"]))
            if u.path == "/api/yt":
                return self.send_json(yt_view(q["path"], q.get("refresh") == "1"))
            if u.path == "/api/markers":
                return self.send_json(marker_segments(q["path"]))
            if u.path == "/api/timeline":
                tj = os.path.join(base_of(q["path"]) + "_captions", "timeline.json")
                if not os.path.exists(tj):
                    return self.send_json({"missing": True})
                with open(tj, encoding="utf-8") as f:
                    d = json.load(f)
                d["when"] = os.path.getmtime(tj)
                import config
                import pipeline
                cfg = config.load(base_of(q["path"]) + "_captions")      # markers as they are now, not at analysis time
                d["markers"] = [dict(t=round(m.start_s, 3), dur=round(m.dur_s, 3), name=m.name) for m in
                                pipeline.with_toolkit_markers(pick(project(q["path"]), cfg).markers, cfg)]
                return self.send_json(d)
            if u.path == "/api/look-options":
                import style
                return self.send_json(dict(
                    fonts=style.font_list(), my_fonts=list(style.my_fonts()),
                    presets=[dict(name=n, about=a, look=style.preset_look(n)) for n, a, _ in style.PRESETS],
                    mine=load_settings().get("look_presets", {})))
            if u.path == "/font":                         # caption fonts, for the Look tab's live sample
                import style
                fp = style.font_path(q.get("name", "")) if q.get("name") in style.font_list() else None
                if not fp:
                    return self.send_json({"error": "no such font"}, 404)
                return self.send_file(fp, "font/ttf")
            if u.path == "/api/speakers":                  # step 5: who is talking, their names and colours
                import config
                import speakers
                import tracks
                outdir = base_of(q["path"]) + "_captions"
                cfg = config.load(outdir)
                d = speakers.summary(outdir, cfg)
                seq = pick(project(q["path"]), cfg)
                d["mic"] = tracks.has_track(seq, tracks.MIC_TRACK)
                d["friends_track"] = tracks.has_track(seq, tracks.FRIENDS_TRACK)
                return self.send_json(d)
            if u.path == "/api/sounds":                    # the sound library + what the rules can react to
                import sfx
                import soundlib
                return self.send_json(dict(soundlib.listing(), when=sfx.WHEN,
                                           moments=bool(sfx.load_moments(base_of(q["path"]) + "_captions")) if q.get("path") else False))
            if u.path == "/sound":                         # listening to a sound in the app
                import soundlib
                p = soundlib.path_of(q.get("id"))
                if not p:
                    return self.send_json({"error": "no such sound"}, 404)
                return self.send_file(p, "audio/wav")
            if u.path == "/api/sfx/plan":                  # what plays in one Short (or a count per Short)
                import config
                import sfx
                outdir = base_of(q["path"]) + "_captions"
                cfg, m = config.load(outdir), sfx.load_moments(outdir)
                if q.get("start"):
                    return self.send_json(dict(hits=sfx.plan(cfg, m, float(q["start"]), float(q["end"])), moments=bool(m)))
                rows = [dict(name=s["name"], hits=sum(1 for h in sfx.plan(cfg, m, float(s["start"]), float(s["end"])) if h.get("on", True)))
                        for s in cfg["shorts"]]
                return self.send_json(dict(rows=rows, moments=bool(m)))
            if u.path == "/api/long":                      # the long video's framework (nothing rendered)
                return self.send_json(long_view(q["path"]))
            if u.path == "/api/captions":
                import config
                import pipeline
                f = lambda k: float(q[k]) if q.get(k) not in (None, "") else None
                seq = pick(project(q["path"]), config.load(base_of(q["path"]) + "_captions"))    # cached until the project is saved again
                return self.send_json(pipeline.caption_list(q["path"], f("start"), f("end"), seq))
            if u.path == "/api/job":
                start = int(q.get("from", 0))
                with LOCK:
                    return self.send_json(dict(id=JOB["id"], title=JOB["title"], done=JOB["done"], stopped=JOB["stopped"], paused=JOB["paused"],
                                               code=JOB["code"], lines=JOB["lines"][start:],
                                               total=len(JOB["lines"]), started=JOB["started"]))
            if u.path == "/media":
                p = os.path.normpath(q["path"])
                folder = os.path.basename(os.path.dirname(p))
                allowed = ((folder.endswith("_captions") or folder.endswith("_shorts") or folder.endswith("_long") or folder == "snippets")
                           and p.lower().endswith((".mp4", ".mp3")))
                if not allowed and q.get("project"):      # source footage of the open project, for the player
                    seqs = project(q["project"])
                    allowed = any(os.path.normcase(os.path.normpath(v.path or "")) == os.path.normcase(p)
                                  for sq in seqs for v in sq.video + sq.audio)
                if not allowed:
                    return self.send_json({"error": "not allowed"}, 403)
                return self.send_file(p)
        except (Exception, SystemExit) as e:  # show errors in the UI instead of a dead page
            note_error("GET " + unquote(self.path))
            return self.send_json({"error": str(e)}, 500)
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path not in ("/api/bridge/hello", "/api/bridge/report"):    # Premiere's panels don't keep the app open
            LAST_SEEN[0] = time.time()
        try:
            if not self.guard(u.path):
                return
            if u.path == "/api/sounds/add":                # the raw file is the body: not JSON
                import soundlib
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if self.remote or self.headers.get("X-Shorts-Toolkit") != "1":
                    return self.send_json({"error": "That only works on the PC itself."}, 403)
                try:
                    return self.send_json(soundlib.add_stream(self.rfile, int(self.headers.get("Content-Length") or 0),
                                                              q.get("kind", "effect"), q.get("name", "")))
                except ValueError as e:
                    return self.send_json({"error": str(e)}, 400)
            if u.path == "/api/fonts/add":                 # a font file you picked: the raw file is the body
                import style
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if self.remote or self.headers.get("X-Shorts-Toolkit") != "1":
                    return self.send_json({"error": "That only works on the PC itself."}, 403)
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 < size <= 40 << 20:
                    return self.send_json({"error": "That file is empty or over 40 MB."}, 400)
                try:
                    return self.send_json({"name": style.add_font(self.rfile.read(size), q.get("name", ""))})
                except (ValueError, OSError) as e:
                    return self.send_json({"error": str(e)}, 400)
            b = self.body()
            if not self.known_project(b.get("path")):
                return self.send_json({"error": "Unknown project."}, 403)
            if u.path == "/api/sounds/remove" and not self.remote:
                import soundlib
                try:
                    soundlib.remove(b.get("id"))
                except ValueError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"ok": True})
            if u.path == "/api/sounds/folder" and not self.remote:
                import soundlib
                os.makedirs(soundlib.home(), exist_ok=True)
                open_path(soundlib.home(), "folder")
                return self.send_json({"ok": True})
            if u.path == "/api/open-url" and not self.remote:   # the checklist's links to YouTube Studio, nothing else
                if not re.match(r"https://studio\.youtube\.com/", b.get("url") or ""):
                    return self.send_json({"error": "not allowed"}, 403)
                os.startfile(b["url"])
                return self.send_json({"ok": True})
            if u.path == "/api/pair":
                import remote
                token = remote.pair(b.get("code", ""), self.headers.get("User-Agent") or "device")
                if not token:
                    return self.send_json({"error": "That code didn't match - check the code on the PC."}, 403)
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "%s=%s; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax" % (remote.COOKIE, token))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/api/remote":
                import remote
                if "enabled" in b:
                    remote.set_enabled(b["enabled"], Handler)
                if b.get("new_code"):
                    remote.new_code()
                if b.get("revoke"):
                    remote.revoke(b["revoke"])
                return self.send_json(remote.info())
            if u.path.startswith("/api/post/"):
                # these can put things on the internet: only from the app's own page
                if self.headers.get("X-Shorts-Toolkit") != "1" or self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost") and not self.remote:
                    return self.send_json({"error": "forbidden"}, 403)
                import posting
                if u.path == "/api/post/schedule":
                    if not self.known_project(b["path"]):
                        return self.send_json({"error": "Unknown project."}, 403)
                    import config
                    from shorts import safe_name
                    sh = config.load(base_of(b["path"]) + "_captions")["shorts"][int(b["index"])]
                    video = os.path.join(base_of(b["path"]) + "_shorts", safe_name(sh["name"]) + ".mp4")
                    j = posting.add(video, b["platform"], b["fields"], b.get("settings"), b.get("when"),
                                    dict(app="shorts-toolkit", project=os.path.abspath(b["path"]), short=sh["name"]),
                                    schedule=bool(b.get("schedule")))
                    return self.send_json(j)
                if u.path == "/api/post/field":
                    if not self.known_project(b["path"]):
                        return self.send_json({"error": "Unknown project."}, 403)
                    import config
                    from shorts import safe_name
                    sh = config.load(base_of(b["path"]) + "_captions")["shorts"][int(b["index"])]
                    video = os.path.join(base_of(b["path"]) + "_shorts", safe_name(sh["name"]) + ".mp4")
                    return self.send_json(posting.set_field(video, b["platform"], b["field"], b["value"]))
                if u.path == "/api/post/yt-times" and not self.remote:
                    # [{"time": "4pm", "days": ["mon", ...]}] (or plain "16:00" strings = every day)
                    pub = posting.engine()["publish"]
                    out, bad = [], []
                    for e in b.get("times", []):
                        t = e.get("time") if isinstance(e, dict) else str(e)
                        days = [d for d in (e.get("days") or []) if d in pub.DAYS] if isinstance(e, dict) else []
                        hm = pub.parse_time(t or "")
                        if not hm:
                            bad.append(str(t))
                        elif isinstance(e, dict) and not days:
                            bad.append("%s (no days ticked)" % t)
                        else:
                            out.append(hm + ("" if len(days) in (0, 7) else " " + " ".join(days)))
                    if bad:
                        return self.send_json({"error": "Couldn't read: %s. Use times like 4:00 PM or 16:00." % ", ".join(bad)}, 400)
                    plan = dict(pub.settings()["plan"])
                    plan["youtube_shorts"] = out
                    pub.save_settings({"plan": plan})
                    return self.send_json({"plan": out, "label": pub.plan_label(out)})
                if u.path == "/api/post/tt-times" and not self.remote:
                    pub = posting.engine()["publish"]
                    out, bad = [], []
                    for t in b.get("times", []):
                        hm = pub.parse_time(str(t))
                        (out if hm else bad).append(hm or str(t))
                    if bad:
                        return self.send_json({"error": "Couldn't read: %s. Use times like 6:00 PM or 18:00." % ", ".join(bad)}, 400)
                    plan = dict(pub.settings()["plan"])
                    plan["tiktok"] = out
                    pub.save_settings({"plan": plan})
                    return self.send_json({"plan": out, "label": pub.plan_label(out)})
                if u.path == "/api/post/tt-auto":
                    if not self.known_project(b["path"]):
                        return self.send_json({"error": "Unknown project."}, 403)
                    import config
                    config.update(base_of(b["path"]) + "_captions", {"post": {"tt": {"auto": bool(b.get("on"))}}})
                    if b.get("on") and not posting.engine()["publish"].task_status().get("on") and not self.remote:
                        yt_task(True)                    # TikTok has no "publish later": the 5-minute task sends them
                    return self.send_json(tt_view(b["path"]))
                if u.path == "/api/post/tt-send":
                    if not self.known_project(b["path"]):
                        return self.send_json({"error": "Unknown project."}, 403)
                    jid = run_job("Sending to TikTok drafts", command("tiktok", dict(path=b["path"], indexes=b.get("indexes"),
                                                                                    when=b.get("when") or "plan")))
                    return self.send_json({"id": jid} if jid else {"error": "Something is already running."}, 200 if jid else 409)
                if u.path == "/api/post/tt-connect" and not self.remote:
                    jid = run_job("Connecting TikTok", command("tt-connect", dict(path="")))
                    return self.send_json({"id": jid} if jid else {"error": "Something is already running."}, 200 if jid else 409)
                if u.path == "/api/post/yt-auto" and not self.remote:
                    return self.send_json(yt_task(bool(b.get("on"))))
                if u.path == "/api/post/yt-preview":
                    if not self.known_project(b["path"]):
                        return self.send_json({"error": "Unknown project."}, 403)
                    import config
                    config.update(base_of(b["path"]) + "_captions", {"post": {"yt": {k: b.get(k) for k in
                                  ("mode", "start", "every", "visibility", "settings")}}})
                    return self.send_json({"rows": yt_rows(b)})
                if u.path == "/api/post/yt-apply":
                    if not self.known_project(b["path"]):
                        return self.send_json({"error": "Unknown project."}, 403)
                    rows = yt_rows(b)
                    fd, pf = tempfile.mkstemp(prefix="yt-plan-", suffix=".json")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(dict(rows=rows, settings=b.get("settings") or {}, visibility=b.get("visibility", "schedule")), f)
                    UPLOADS.clear()                      # the channel is about to change
                    n = sum(1 for r in rows if r["action"] in ("fill", "upload"))
                    jid = run_job("Publishing %d Short%s to YouTube" % (n, "" if n == 1 else "s"),
                                  command("publish", dict(path=b["path"], plan_file=pf)))
                    return self.send_json({"id": jid, "count": n} if jid else {"error": "Something is already running."}, 200 if jid else 409)
                if u.path == "/api/post/yt-connect" and not self.remote:
                    UPLOADS.clear()
                    jid = run_job("Connecting YouTube", command("yt-connect", dict(path="", forget=bool(b.get("forget")))))
                    return self.send_json({"id": jid} if jid else {"error": "Something is already running."}, 200 if jid else 409)
                if u.path == "/api/post/home" and not self.remote:
                    st = load_settings()
                    st["post_studio"] = os.path.normpath(b["home"].strip().strip('"'))
                    save_settings(st)
                    PLATFORM_CACHE.clear()
                    return self.send_json(posting.status())
                if u.path == "/api/post/ai" and not self.remote:
                    return self.send_json(posting.start_ai())
                if u.path == "/api/post/stats" and not self.remote:
                    posting.engine()
                    from publish import stats as yt_stats
                    try:
                        r = yt_stats.report(log=lambda m: None)
                    except Exception as e:                     # not connected, offline, quota...
                        return self.send_json({"error": str(e)}, 400)
                    os.startfile(r["path"])
                    return self.send_json(r)
                if u.path == "/api/post/studio" and not self.remote:
                    open_post_studio()
                    return self.send_json({"ok": True})
                return self.send_json({"error": "not found"}, 404)
            if u.path == "/api/run":
                after, action = None, b["action"]
                if action == "make":
                    after = after_render(b["path"], b.get("indexes") or ([b["index"]] if b.get("index") is not None else None))
                if action == "quick":              # one press: markers -> each new one a Short -> render those
                    action = "markers"

                    def after(code, p=b["path"], preset=b.get("preset", "medium")):
                        idx = markers_to_shorts(p) if code == 0 else []
                        if idx:
                            run_job("Rendering %d new Short%s (quick run)" % (len(idx), "" if len(idx) == 1 else "s"),
                                    command("make", dict(path=p, preset=preset, indexes=idx)), after_render(p, idx))
                jid = run_job(b.get("title", action), command(action, b), after)
                return self.send_json({"id": jid} if jid else {"error": busy_message()},
                                      200 if jid else 409)
            if u.path == "/api/browse":
                p = browse(b.get("kind", "project"))
                if p and b.get("kind") == "folder":
                    s = load_settings()
                    s["dirs"] = [p] + [d for d in s.get("dirs", DEFAULT_DIRS) if d != p]
                    save_settings(s)
                if p and b.get("kind") == "clip":
                    from clip import is_clip
                    if not is_clip(p):
                        return self.send_json({"error": "That isn't a video file the toolkit can read."}, 400)
                    s = load_settings()
                    s["clips"] = [p] + [c for c in s.get("clips", []) if os.path.normcase(c) != os.path.normcase(p)]
                    save_settings(s)
                return self.send_json({"path": p})
            if u.path == "/api/open":
                p = b["path"]
                if b.get("script"):
                    p = os.path.join(RES, "premiere", os.path.basename(b["script"]))
                open_path(p, b.get("how", "file"))
                return self.send_json({"ok": True})
            if u.path == "/api/look-presets":             # your own presets, shared by every project
                import style
                st = load_settings()
                mine = st.get("look_presets", {})
                name = (b.get("name") or "").strip()[:40]
                if not name:
                    return self.send_json({"error": "Give the preset a name."}, 400)
                if b.get("delete"):
                    mine.pop(name, None)
                else:
                    mine[name] = {k: v for k, v in (b.get("look") or {}).items() if k in style.PRESET_KEYS}
                st["look_presets"] = mine
                save_settings(st)
                return self.send_json(dict(mine=mine))
            if u.path == "/api/config":
                import config
                cfg = config.update(base_of(b["path"]) + "_captions", b["patch"])
                if "shorts" in b["patch"]:                 # keep Premiere's marker list in step
                    from shorts import write_marker_csv
                    write_marker_csv(base_of(b["path"]) + "_captions", cfg["shorts"])
                if "markers" in b["patch"]:
                    from shorts import write_suggested_csv
                    write_suggested_csv(base_of(b["path"]) + "_captions", cfg["markers"])
                return self.send_json(cfg)
            if u.path == "/api/snippet":
                return self.send_json({"path": make_snippet(b["path"], float(b["start"]), float(b["end"]))})
            if u.path == "/api/speakers":
                import speakers
                outdir = base_of(b["path"]) + "_captions"
                if "voice" in b:                           # who this voice is ("" = not named)
                    speakers.name_voice(outdir, b["voice"], b.get("person"), b.get("me"))
                if b.get("name"):                          # a person's colour / "this is me"
                    speakers.set_person(b["name"], b.get("colour"), b.get("me"))
                if "on" in b:
                    import config
                    config.update(outdir, {"speakers": {"on": bool(b["on"])}})
                return self.send_json(speakers.summary(outdir))
            if u.path == "/api/speakers/premiere":
                return self.send_json(*premiere_speakers(b["path"]))
            if u.path == "/api/stop":
                return self.send_json({"stopped": stop_job()})
            if u.path == "/api/pause":
                return self.send_json({"ok": pause_job(bool(b.get("pause", True))), "paused": JOB["paused"]})
            if u.path == "/api/bridge/hello":
                import bridge
                return self.send_json({"command": bridge.hello(b.get("kind", "uxp"), b)})
            if u.path == "/api/bridge/report":
                import bridge
                bridge.report(b.get("kind", "uxp"), b)
                return self.send_json({"ok": True})
            if u.path == "/api/bridge/start":
                engine = b.get("engine", "adobe")
                if engine == "adobe":
                    import premiere_auto
                    if premiere_auto.exe() and not premiere_auto.can_transcribe():
                        engine = "whisper"           # Premiere 2020 has no Speech to Text: the toolkit listens instead
                err = bridge_start(b["path"], engine, b.get("style", "premiere"))
                return self.send_json({"error": err} if err else {"ok": True}, 409 if err else 200)
            if u.path == "/api/bridge/script":
                import bridge
                import config
                name = os.path.basename(b["script"])
                script = os.path.join(RES, "premiere", name)
                if not name.endswith(".jsx") or not os.path.exists(script):
                    return self.send_json({"error": "No such Premiere script."}, 404)
                import premiere_auto
                seq = pick(project(b["path"]), config.load(base_of(b["path"]) + "_captions")).name
                # a plain recording's Premiere project is <name>.prproj next to it (made by Auto Run / step 2)
                prj = premiere_auto.project_for(b["path"])
                ok, msg = bridge.run_script(prj if os.path.exists(prj) else b["path"], script, seq)
                if msg is None:
                    return self.send_json({"error": "The Shorts Toolkit panel isn't open in Premiere.", "no_panel": True}, 409)
                return self.send_json({"ok": ok, "message": msg} if ok else {"error": msg}, 200 if ok else 409)
            if u.path == "/api/bridge/cancel":
                import bridge
                bridge.cancel()
                return self.send_json({"ok": True})
            if u.path == "/api/bridge/auto":
                err = premiere_captions(b["path"], "short" if b.get("style") == "short" else "premiere")
                return self.send_json({"error": err} if err else premiere_view(), 409 if err else 200)
            if u.path == "/api/bridge/shorts":
                err = premiere_shorts(b["path"])
                return self.send_json({"error": err} if err else dict(SHORTS_PRJ, lines=[]), 409 if err else 200)
            if u.path == "/api/bridge/auto/stop":
                PREMIERE["stop"] = True
                return self.send_json({"ok": True})
            if u.path == "/api/premiere2020/copy":
                err = premiere2020_copy(b["path"])
                return self.send_json({"error": err} if err else premiere2020_view(), 409 if err else 200)
            if u.path == "/api/premiere2020/stop":
                COPY2020["stop"] = True
                return self.send_json({"ok": True})
            if u.path == "/api/premiere/choose":            # which Premiere the toolkit uses: a year, or "" = the newest
                s = load_settings()
                y = str(b.get("year") or "")
                if y:
                    s["premiere"] = int(y)
                else:
                    s.pop("premiere", None)
                save_settings(s)
                import premiere_auto
                return self.send_json(premiere_auto.status())
            if u.path == "/api/bridge/apply-look":         # the selected animated caption's look -> its whole timeline
                import bridge
                p = bridge.panel("cep")
                if not p:
                    return self.send_json({"error": "The Shorts Toolkit panel isn't open in Premiere.", "no_panel": True}, 409)
                ok, msg = bridge.call("cep", dict(op="script", project=p.get("project"), sequence=p.get("sequence"),
                                                  script=os.path.join(RES, "premiere", "apply-look.jsx")), 300)
                return self.send_json({"message": msg} if ok else {"error": msg or "Premiere didn't answer."}, 200 if ok else 409)
            if u.path == "/api/bridge/install":
                import premiere_install
                return self.send_json(premiere_install.install())
            if u.path == "/api/ping":
                return self.send_json({"ok": True})
            if u.path == "/api/goto":                      # the other window hands a project over (or says it changed)
                if b.get("path") and not b.get("reload"):
                    remember(b["path"])
                if SHOW:
                    SHOW(b.get("path"), b.get("tab"), bool(b.get("reload")))
                elif b.get("path") and not b.get("reload"):
                    from urllib.parse import quote
                    port = self.server.server_address[1]
                    webbrowser.open("http://127.0.0.1:%d/%s?project=%s%s" % (port, "auto" if ME == "autorun" else "", quote(b["path"]),
                                                                              "#" + b["tab"] if b.get("tab") in STEPS else ""))
                return self.send_json({"ok": True})
            if u.path == "/api/autorun/open":              # the toolkit's "Auto Run" button
                return self.send_json(hand_over("autorun", b.get("path")))
        except (Exception, SystemExit) as e:
            note_error("POST " + u.path)
            return self.send_json({"error": str(e)}, 500)
        self.send_json({"error": "not found"}, 404)

    def send_file(self, path, ctype=None):
        size = os.path.getsize(path)
        ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip()) if rng else None
        if ctype.startswith(("video/", "audio/")):   # phones' players (Safari) want HTTP/1.1 answers for media
            self.protocol_version = "HTTP/1.1"
        if m and (m.group(1) or m.group(2)):     # video seeking needs byte ranges
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:                                # "bytes=-500": the last 500 bytes
                start = max(0, size - int(m.group(2)))
            if start > end:                      # past the end of the file
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                return self.end_headers()
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        else:
            self.send_response(200)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open_shared(path) as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    return                       # the player stopped reading - normal when it seeks
                left -= len(chunk)


def open_shared(path):
    """open(path, "rb"), but on Windows the file may still be renamed or deleted while it is open.
    The player keeps a video open as long as it streams it; a re-render of that Short then
    moves it aside (render.put_in_place) instead of failing with "Access is denied"."""
    if os.name != "nt":
        return open(path, "rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    # GENERIC_READ, share read + write + delete, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
    h = k.CreateFileW(path, 0x80000000, 0x7, None, 3, 0x80, None)
    if h is None or h == wintypes.HANDLE(-1).value:
        return open(path, "rb")                  # let Python raise its usual error
    return os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY), "rb")


def make_server(port, host="127.0.0.1"):
    return ThreadingHTTPServer((host, port), Handler)


def already_running():
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def main():
    url = "http://127.0.0.1:%d/" % PORT
    if already_running():
        webbrowser.open(url)
        return
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    import peer
    import remote
    remote.autostart(Handler)
    peer.announce(ME, PORT)

    def reaper():                                # quit once the tab has been closed for a minute
        while True:
            time.sleep(10)
            if JOB["done"] and time.time() - LAST_SEEN[0] > 60:
                server.shutdown()
                return
    threading.Thread(target=reaper, daemon=True).start()
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        peer.gone(ME)


if __name__ == "__main__":
    main()
