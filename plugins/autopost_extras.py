"""
Extra options for /autopost (all OFF / unchanged until you switch them on):

    * #sample      - a 30 second sample video is posted FIRST in every collection
    * quality order- every collection is sent in the order  480p HEVC, 480p, 720p, 720p HEVC, 1080p, 1080p HEVC
    * caption      - "auto" (the bot's own caption, as always) or "custom" (your template with links / styles)
    * footer       - lines under the caption ("Join Main Channel", "Powered by ...")
    * remove words - words that are cut out of every caption; channel links / @usernames are cut out too

This file only holds the helpers (no Telegram commands): plugins/autopost.py uses them.
"""
import asyncio
import html
import json
import logging
import os
import re
import shutil
import tempfile

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------------- settings keys (bot settings)
K_SAMPLE, K_ORDER, K_ORDER_LIST = "AP_SAMPLE", "AP_ORDER", "AP_ORDER_LIST"
K_CAPMODE, K_TEMPLATE, K_FOOTER = "AP_CAPMODE", "AP_TEMPLATE", "AP_FOOTER"
K_REMOVE, K_CLEAN = "AP_REMOVE", "AP_CLEAN"
ALL_KEYS = (K_SAMPLE, K_ORDER, K_ORDER_LIST, K_CAPMODE, K_TEMPLATE, K_FOOTER, K_REMOVE, K_CLEAN)

DEFAULT_ORDER = ["480p HEVC", "480p", "720p", "720p HEVC", "1080p", "1080p HEVC"]
SAMPLE_SECONDS = 30
CAPTION_LIMIT = 1024

PLACEHOLDERS = ("name", "title", "year", "size", "quality", "language", "season", "episode", "tag",
                "file_caption", "footer")


async def load_extra_cfg(db, bot_id):
    """ONE database read for all the extra options. Every value has a safe default."""
    row = {}
    try:
        row = await db.botcol.find_one({"id": int(bot_id)}, {k: 1 for k in ALL_KEYS} | {"_id": 0}) or {}
    except Exception as e:
        logger.warning("autopost extras: settings not read (%s) - defaults used", e)
    order_list = row.get(K_ORDER_LIST) or DEFAULT_ORDER
    remove = row.get(K_REMOVE) or []
    return {
        "sample": bool(row.get(K_SAMPLE, False)),
        "order": bool(row.get(K_ORDER, False)),
        "order_list": list(order_list),
        "cap_mode": row.get(K_CAPMODE) if row.get(K_CAPMODE) in ("auto", "custom") else "auto",
        "template": row.get(K_TEMPLATE) or "",
        "footer": row.get(K_FOOTER) or "",
        "remove": [str(w) for w in remove if str(w).strip()],
        "clean": bool(row.get(K_CLEAN, True)),
    }


# ----------------------------------------------------------------------------- cleaning words / links
_MARK = "\x00"
_LINK_PATTERNS = [
    r"https?://[^\s<>\"']+",                                              # any http(s) link
    r"\b(?:t|telegram)\.(?:me|dog)/[A-Za-z0-9_+/\-]+",                    # t.me/channel
    r"\btg://[^\s<>\"']+",
    r"\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)?\.[a-z]{2,6}(?![a-z0-9])",       # www.site.com / www.site.co.in
    r"(?<![A-Za-z0-9])[a-z0-9][a-z0-9-]{2,}\.(?:com|net|org|info|xyz|bid|vip|biz)(?![a-z0-9])",   # site.com
    r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{3,31}",                             # @username
]
_LINK_RE = re.compile("|".join(f"(?:{p})" for p in _LINK_PATTERNS), re.IGNORECASE)
# "Join @channel", "Downloaded from www.site.com", "Uploaded by @x"  -> the lead word goes away with the link
_LEAD_RE = re.compile(
    r"(?:join(?:\s+(?:us|now|our|my))?|follow(?:\s+us)?|visit|subscribe(?:\s+to)?|download(?:ed)?\s+from|"
    r"upload(?:ed)?\s+by|shared\s+by|powered\s+by|via|credits?|source|support|get\s+more\s+at|more\s+at)"
    r"(?:\s+(?:on|at|from|to))?[\s:\-\u2013\u2014|>\u00bb\u27a5\u279c]*(?=\x00)",
    re.IGNORECASE)
_PROMO_REST = re.compile(r"(?:for\s+(?:more|updates|latest)|more|updates?|channel|group|main\s+channel|backup(?:\s+channel)?|our\s+\w+)\b",
                         re.IGNORECASE)
_EDGE = " .\t-\u2013\u2014|:\u2022\u00b7,;~_*>\u00bb\u27a5\u279c"


def clean_text(text, words=(), links=True):
    """Cuts channel links / @usernames (links=True) and the given words/phrases out of `text`.
    Never raises. Normal file names ('Fight.Club.1999.mkv', 'Lola.Run.mkv') are left alone."""
    t = text or ""
    try:
        if links:
            kept = []
            for ln in t.split("\n"):
                had = bool(_LINK_RE.search(ln))
                ln = _LEAD_RE.sub("", _LINK_RE.sub(_MARK, ln)).replace(_MARK, "")
                rest = ln.strip(_EDGE)
                # a line that was only "Join @channel for more" / "Our channel : @x" is dropped completely
                if had and len(rest) <= 30 and _PROMO_REST.match(rest):
                    continue
                kept.append(ln)
            t = "\n".join(kept)
        for w in words or ():
            w = (w or "").strip()
            if w:
                t = re.sub(r"(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])", "", t, flags=re.IGNORECASE)
        t = re.sub(r"\[\s*\]|\(\s*\)|\{\s*\}", "", t)                      # empty brackets left behind
        t = re.sub(r"([._])\1+(?=[A-Za-z0-9])", r"\1", t)                       # 'x265..mkv' (a word was cut out of a dotted name)
        lines = [ln.strip(_EDGE) for ln in re.sub(r"[ \t]{2,}", " ", t).split("\n")]
        t = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    except Exception as e:                       # a bad word list must never stop a post
        logger.warning("autopost extras: clean_text failed (%s)", e)
        return text or ""
    return t


def parse_words(text):
    """'a, b ; c' -> ['a', 'b', 'c'] (one phrase per comma / semicolon / new line)."""
    out = []
    for part in re.split(r"[,;\n]+", text or ""):
        part = part.strip()
        if part and part.lower() not in [o.lower() for o in out]:
            out.append(part)
    return out


# ----------------------------------------------------------------------------- quality order
_RES_RE = re.compile(r"(?<![a-z0-9])(2160|1440|1080|720|576|540|480|360|240)p?(?![a-z0-9])", re.IGNORECASE)
_HEVC_RE = re.compile(r"(?<![a-z0-9])(?:hevc|x\.?265|h\.?265)(?![a-z0-9])", re.IGNORECASE)
_LABEL_RE = re.compile(r"^(\d{3,4})p(?:\s+hevc)?$", re.IGNORECASE)


def quality_label(name):
    """'Movie 1080p WEB-DL x265' -> '1080p HEVC';  'Movie 480p x264' -> '480p';  no resolution -> None.
    (540p counts as 480p, like everywhere else in the bot.)"""
    m = _RES_RE.search(name or "")
    if not m:
        return None
    res = int(m.group(1))
    if res == 540:
        res = 480
    return f"{res}p" + (" HEVC" if _HEVC_RE.search(name or "") else "")


def parse_order(text):
    """'480p hevc, 480p, 720p' -> ['480p HEVC', '480p', '720p']  (None when something is not a quality)."""
    out = []
    for part in re.split(r"[,;\n]+", text or ""):
        part = re.sub(r"\s+", " ", part.strip())
        if not part:
            continue
        if not _LABEL_RE.match(part):
            return None
        label = part.lower().replace(" hevc", " HEVC")
        if label not in out:
            out.append(label)
    return out or None


def order_files(files, order, inner_key):
    """Keeps only the qualities in `order` and sorts by that order (then by `inner_key`: episode, size, name).
    Returns None when NO file matches (the caller then keeps its normal order, so nothing is ever lost)."""
    rank = {lbl.lower(): i for i, lbl in enumerate(order or [])}
    kept = []
    for f in files:
        lbl = quality_label(f.get("n") or "")
        r = rank.get(lbl.lower()) if lbl else None
        if r is not None:
            kept.append((r, inner_key(f), f))
    if not kept:
        return None
    kept.sort(key=lambda x: (x[0], x[1]))
    return [f for _, _, f in kept]


# ----------------------------------------------------------------------------- captions
def visible_len(cap_html):
    """Length Telegram counts: the text without the HTML tags."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", cap_html or "")))


def render_template(template, values):
    """Fills {name} {title} {year} {size} {quality} {language} {season} {episode} {tag} {file_caption} {footer}.
    Unknown {words} stay as they are. `values` must already be HTML-safe."""
    def rep(m):
        key = m.group(1).lower()
        return values.get(key, m.group(0)) if key in PLACEHOLDERS else m.group(0)
    return re.sub(r"\{(\w+)\}", rep, template or "")


def add_footer(cap_html, footer_html, template=""):
    """Footer goes under the caption (or where the template has {footer})."""
    footer_html = footer_html or ""
    if "{footer}" in (template or ""):
        return cap_html
    if not footer_html.strip():
        return cap_html
    return f"{cap_html}\n\n{footer_html}"


def fit_caption(candidates, fallback):
    """First candidate that fits Telegram's caption limit, else the fallback (cut if needed)."""
    for c in candidates:
        if c and visible_len(c) <= CAPTION_LIMIT:
            return c
    fb = fallback or ""
    if visible_len(fb) <= CAPTION_LIMIT:
        return fb
    return html.escape(html.unescape(re.sub(r"<[^>]+>", "", fb))[:CAPTION_LIMIT - 5])


# ----------------------------------------------------------------------------- 30 second sample
def ffmpeg_ready():
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


async def _run(cmd, timeout):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return -9, b"", b"timeout"
    return proc.returncode, out, err


async def _probe(path):
    code, out, _ = await _run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
                               "-of", "json", path], 30)
    if code != 0:
        return None
    try:
        data = json.loads(out.decode() or "{}")
        dur = float((data.get("format") or {}).get("duration") or 0)
        vid = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
        return {"duration": dur, "width": int(vid.get("width") or 0), "height": int(vid.get("height") or 0)}
    except Exception:
        return None


async def make_sample(bot, file_id, file_size, seconds=SAMPLE_SECONDS, max_mb=None):
    """Downloads only the FIRST part of the video, cuts `seconds` seconds out of it with ffmpeg.
    Returns (clip, "") or (None, reason). clip = {"path", "duration", "width", "height", "dir"};
    the caller must call drop_sample(clip) when the clip is uploaded."""
    if not ffmpeg_ready():
        return None, "ffmpeg is not installed on the server"
    try:
        max_mb = int(max_mb or os.environ.get("AUTOPOST_SAMPLE_MB", "60"))
    except ValueError:
        max_mb = 60
    tmp = tempfile.mkdtemp(prefix="apsample_")
    ok = False
    try:
        part = os.path.join(tmp, "part.bin")
        want = max_mb * 1024 * 1024
        chunks = max(2, int((min(int(file_size or want), want)) // (1024 * 1024)) + 1)
        got = 0
        with open(part, "wb") as fh:
            async for chunk in bot.stream_media(file_id, limit=chunks):
                fh.write(chunk)
                got += len(chunk)
        if got < 256 * 1024:
            return None, "could not read the start of the video"

        out = os.path.join(tmp, "sample.mp4")
        # 1) fast: the video is copied as it is, only the audio is made AAC (mp4 needs it)
        base = ["ffmpeg", "-y", "-v", "error", "-i", part, "-t", str(seconds), "-map", "0:v:0", "-map", "0:a:0?",
                "-sn", "-dn", "-c:v", "copy", "-tag:v", "hvc1", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", out]
        code, _, err = await _run(base, 180)
        info = await _probe(out) if code == 0 and os.path.exists(out) else None
        if not info or info["duration"] < 3 or info["width"] <= 0:
            # 2) slower but safe: make a small 480p H.264 clip
            if os.path.exists(out):
                os.remove(out)
            enc = ["ffmpeg", "-y", "-v", "error", "-i", part, "-t", str(seconds), "-map", "0:v:0", "-map", "0:a:0?",
                   "-sn", "-dn", "-vf", "scale=-2:'min(480,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out]
            code, _, err = await _run(enc, 300)
            info = await _probe(out) if code == 0 and os.path.exists(out) else None
        if not info or info["duration"] < 3 or info["width"] <= 0:
            return None, "ffmpeg could not make a clip from the start of this file"
        os.remove(part)
        ok = True
        return {"path": out, "duration": int(info["duration"]), "width": info["width"], "height": info["height"],
                "dir": tmp}, ""
    except Exception as e:
        logger.warning("autopost sample failed: %s", e)
        return None, str(e)[:120]
    finally:
        if not ok:                       # failed: nothing is kept (a good clip is removed by drop_sample after the upload)
            shutil.rmtree(tmp, ignore_errors=True)


def drop_sample(clip, tmp_dir=None):
    """Removes the temporary files of a sample (also after a failure: pass tmp_dir)."""
    d = (clip or {}).get("dir") or tmp_dir
    if d:
        shutil.rmtree(d, ignore_errors=True)
