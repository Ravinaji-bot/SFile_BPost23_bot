"""
Series browser for the poster-style result list ("Select your Movie/Series below").

    result list : ONE button per series        -> 📺 Game of Thrones (Season 1–8)
    click       : season buttons               -> S08 S07 S06 / S05 S04 S03 / S02 S01      (+ back to results)
    click S01   : quality buttons + language buttons (only the ones that exist in the files; the chosen one gets a ✅)
                  as soon as quality AND language are chosen:  📦 Send Full Season  +  E01 E02 E03 ... buttons
    click E05   : that episode is sent (the same way as the "Send All" button of the bot)

Everything shown is read from the files: only seasons / qualities / languages / episodes that really exist.
Used from plugins/pmfilter.py (collapse() in the result list, handle() in the callback handler).
"""
import asyncio
import logging
import re

from pyrogram import enums
from pyrogram.errors import MessageNotModified, PeerIdInvalid, UserIsBlocked
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from database.users_chats_db import db
from plugins.autopost_extras import quality_label
from plugins.pretty_name import display_name
from utils import BoundedDict, get_episode_label, get_size, temp

logger = logging.getLogger(__name__)

PREFIX = "ser|"
STORE = BoundedDict(300)          # search key -> {"groups": [...], "back": [...], "n": int}
MAX_EPISODE_BUTTONS = 90          # Telegram: at most 100 buttons in one message
_KEEP = set()

# --------------------------------------------------------------------------- reading the files
_LANGS = [
    ("Hindi", r"hindi|hin"), ("English", r"english|eng"), ("Tamil", r"tamil|tam"), ("Telugu", r"telugu|tel"),
    ("Malayalam", r"malayalam|mal"), ("Kannada", r"kannada|kan"), ("Bengali", r"bengali|bangla"),
    ("Punjabi", r"punjabi"), ("Marathi", r"marathi"), ("Gujarati", r"gujarati"), ("Urdu", r"urdu"),
    ("Korean", r"korean"), ("Japanese", r"japanese"), ("Chinese", r"chinese|mandarin"), ("Spanish", r"spanish"),
    ("French", r"french"), ("German", r"german"), ("Russian", r"russian"), ("Turkish", r"turkish"),
    ("Thai", r"thai"), ("Arabic", r"arabic"), ("Indonesian", r"indonesian"), ("Multi", r"multi"),
]
# "Hindi" is a language, "Hindi Sub" / "Eng Subs" is not (it is only the subtitle)
_LANG_RES = [(name, re.compile(r"(?<![a-z0-9])(?:" + pat + r")(?![a-z0-9])(?!\s*[-_.]?\s*subs?(?![a-z]))", re.I))
             for name, pat in _LANGS]
_QUALITY_ORDER_RE = re.compile(r"^(\d+)p( HEVC)?$")


def file_langs(f):
    name = (getattr(f, "file_name", "") or "")
    cap = (getattr(f, "caption", "") or "")
    found = [n for n, rx in _LANG_RES if rx.search(name)]
    if not found:                                        # the file name has no language: the caption may
        found = [n for n, rx in _LANG_RES if rx.search(cap[:300])]
    return found or ["Other"]


def file_quality(f):
    return quality_label(getattr(f, "file_name", "") or "") or "Other"


def file_season(f):
    """Season number of a series file (None for a movie)."""
    label = get_episode_label(getattr(f, "file_name", "") or "") or ""
    m = re.search(r"(?:S|SEASON\s*)(\d+)", label, re.I)
    return int(m.group(1)) if m else None


def file_episode(f):
    """(start, end) of the episode(s) in the file, None for a whole-season pack."""
    label = get_episode_label(getattr(f, "file_name", "") or "") or ""
    m = re.search(r"E(\d+)(?:-(\d+))?", label, re.I)
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) else None
    return (a, b if b and b > a else None)


def _quality_sort(q):
    m = _QUALITY_ORDER_RE.match(q)
    return (0, int(m.group(1)), 1 if m.group(2) else 0) if m else (1, 0, 0)


def _key(t):
    return re.sub(r"[^a-z0-9]+", "", (t or "").lower())


def season_range(seasons):
    """[1,2,3,4,5,6,7,8] -> '1–8',  [1,2,4] -> '1–2, 4',  [3] -> '3'"""
    nums = sorted(set(seasons))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}–{nums[j]}")
        i = j + 1
    return ", ".join(out)


# --------------------------------------------------------------------------- the result list
def collapse(movies):
    """Replaces the per-season series entries of the result list by ONE entry per series.
    Returns (new_list, groups). A series entry is {"_series": index, "title": ..., "seasons": {n: [files]}, ...}."""
    groups, out, by_key = [], [], {}
    for mv in movies:
        season = mv.get("season")
        # a "pack" of a series (no season number, e.g. "Breaking Bad Complete") is season 0 = "Complete" of that series
        is_pack = season is None and mv.get("show_year", True) is False
        if not is_pack and (season is None or not str(season).isdigit()):
            out.append(mv)
            continue
        season = 0 if is_pack else season
        k = _key(mv["title"])
        g = by_key.get(k)
        if g is None:
            g = {"_series": len(groups), "kind": "series", "title": mv["title"], "seasons": {}, "cards": {}}
            by_key[k] = g
            groups.append(g)
            out.append(g)
        g["seasons"].setdefault(int(season), [])
        seen = {f.file_id for f in g["seasons"][int(season)]}
        g["seasons"][int(season)].extend(f for f in mv["files"] if f.file_id not in seen)
    return out, groups


def add_movie(groups, mv, card_key):
    """A movie of the result list becomes a group with ONE 'season' (0): same quality + language screen as a series."""
    g = {"_series": len(groups), "kind": "movie", "title": mv["title"], "year": mv.get("year"),
         "seasons": {0: list(mv["files"])}, "card": card_key}
    groups.append(g)
    return g


def register_cards(key, groups, register):
    """Every season of a series gets a poster-card key (like a movie): register(card_key, files) stores its files."""
    for g in groups:
        if g.get("kind") != "series":
            continue
        for season, files in g["seasons"].items():
            ck = f"{key}T{g['_series']}S{season}"        # only letters / digits / '-' : it travels inside a t.me ?start= link
            register(ck, files)
            g["cards"][season] = ck


def movie_button(key, g, label):
    return InlineKeyboardButton(label, callback_data=f"{PREFIX}1|{key}|{g['_series']}")


def series_label(g, limit=60):
    rng = season_range([n for n in g["seasons"] if n])
    suffix = f" (Season {rng})" if rng else " (Complete)"
    title = g["title"]
    room = max(limit - len("📺 ") - len(suffix), 8)
    if len(title) > room:
        title = title[:room - 1].rstrip() + "…"
    return "📺 " + title + suffix


def series_button(key, g):
    return InlineKeyboardButton(series_label(g), callback_data=f"{PREFIX}1|{key}|{g['_series']}")


def remember(key, groups, back_rows):
    if groups:
        STORE[key] = {"groups": groups, "back": back_rows, "n": 0}


# --------------------------------------------------------------------------- the screens
def _btn(text, data, style=None):
    return InlineKeyboardButton(text, callback_data=data, style=style) if style else InlineKeyboardButton(text, callback_data=data)


def _rows3(buttons):
    return [buttons[i:i + 3] for i in range(0, len(buttons), 3)]


def season_picker(key, gi, g):
    nums = sorted((n for n in g["seasons"] if n), reverse=True)
    rows = [[_btn("👇 ꜱᴇʟᴇᴄᴛ ꜱᴇᴀꜱᴏɴ 👇", f"{PREFIX}n")]]
    rows += _rows3([_btn(f"S{n:02d}", f"{PREFIX}2|{key}|{gi}|{n}|x|x") for n in nums])
    if 0 in g["seasons"]:
        rows.append([_btn("📦 ᴄᴏᴍᴘʟᴇᴛᴇ", f"{PREFIX}2|{key}|{gi}|0|x|x")])
    rows.append([_btn("↭ ʙᴀᴄᴋ ᴛᴏ ʀᴇsᴜʟᴛs ↭", f"{PREFIX}b|{key}")])
    return rows


def _options(files):
    quals = sorted({file_quality(f) for f in files}, key=_quality_sort)
    order = {name: i for i, (name, _) in enumerate(_LANGS)}          # Hindi, English, Tamil ... (the list above), Other last
    langs = sorted({l for f in files for l in file_langs(f)}, key=lambda x: (x == "Other", order.get(x, 99), x))
    return quals, langs


def _matching(files, quals, langs, qi, li):
    q, l = quals[qi], langs[li]
    return [f for f in files if file_quality(f) == q and l in file_langs(f)]


def season_screen(key, gi, g, season, qi, li):
    """Quality + language buttons; with both chosen: Send Full Season + the episode buttons."""
    files = g["seasons"][season]
    quals, langs = _options(files)
    show_quals = not (len(quals) == 1 and quals[0] == "Other")      # nothing to choose from: no buttons
    show_langs = not (len(langs) == 1 and langs[0] == "Other")
    qi = 0 if len(quals) == 1 else qi            # only one quality / language in the files: it is chosen by itself
    li = 0 if len(langs) == 1 else li

    def pick(new_q, new_l):
        return f"{PREFIX}2|{key}|{gi}|{season}|{new_q}|{new_l}"

    is_movie = g.get("kind") == "movie"
    head = f"🎬 {g['title'][:44]}" + (f" ({g['year']})" if g.get("year") else "") if is_movie else (f"📺 {g['title'][:40]} · S{season:02d}" if season else f"📺 {g['title'][:40]} · Complete")
    rows = [[_btn(head, f"{PREFIX}n")]]
    if show_quals:
        rows.append([_btn("✦ ǫᴜᴀʟɪᴛʏ ✦", f"{PREFIX}n")])
        rows += _rows3([_btn(("✅ " if qi == i else "") + q, pick(i, li)) for i, q in enumerate(quals)])
    if show_langs:
        rows.append([_btn("✦ ʟᴀɴɢᴜᴀɢᴇ ✦", f"{PREFIX}n")])
        rows += _rows3([_btn(("✅ " if li == i else "") + l, pick(qi, i)) for i, l in enumerate(langs)])

    if qi != "x" and li != "x":
        qi, li = int(qi), int(li)
        matched = _matching(files, quals, langs, qi, li)
        if matched:
            tail = f"{PREFIX}%s|{key}|{gi}|{season}|{qi}|{li}"
            rows.append([_btn("📦 ꜱᴇɴᴅ ᴀʟʟ" if is_movie else "📦 ꜱᴇɴᴅ ꜰᴜʟʟ ꜱᴇᴀꜱᴏɴ", tail % 5 + "|a", enums.ButtonStyle.SUCCESS)])
            eps, packs = {}, []
            for f in matched:
                e = file_episode(f)
                if e:
                    eps.setdefault(e, []).append(f)
                else:
                    packs.append(f)
            ep_buttons = []
            for (a, b) in sorted(eps):
                token = f"{a}-{b}" if b else str(a)
                label = f"E{a:02d}-{b:02d}" if b else f"E{a:02d}"
                fl = eps[(a, b)]
                label += f" · {get_size(fl[0].file_size)}" if len(fl) == 1 else f" · {len(fl)} files"
                ep_buttons.append(_btn(label, tail % 4 + f"|{token}"))
            for i, f in enumerate(packs):
                if is_movie:     # a movie: one button per file ("1.45 GB · name")
                    try:
                        nm = display_name(f.file_name, getattr(f, "caption", None)) or f.file_name
                    except Exception:
                        nm = f.file_name
                    ep_buttons.append(_btn(f"🔗 {get_size(f.file_size)} · {nm}"[:60], tail % 4 + f"|p{i}"))
                else:
                    ep_buttons.append(_btn(f"📦 Pack · {get_size(f.file_size)}", tail % 4 + f"|p{i}"))
            rows += [[b] for b in ep_buttons[:MAX_EPISODE_BUTTONS]] if is_movie else _rows3(ep_buttons[:MAX_EPISODE_BUTTONS])
    card = g.get("card") if is_movie else (g.get("cards") or {}).get(season)
    if card:                            # the poster-style card (all qualities of this movie / season) is one click away
        rows.append([_btn("🖼 ᴘᴏsᴛᴇʀ ᴄᴀʀᴅ", f"cardsend#{card}")])
    back = f"{PREFIX}1|{key}|{gi}" if len(g["seasons"]) > 1 else f"{PREFIX}b|{key}"
    rows.append([_btn("↭ ʙᴀᴄᴋ ᴛᴏ ꜱᴇᴀꜱᴏɴꜱ ↭" if len(g["seasons"]) > 1 else "↭ ʙᴀᴄᴋ ᴛᴏ ʀᴇsᴜʟᴛs ↭", back)])
    return rows


def files_for(g, season, qi, li, ep):
    """The files behind a button: ep 'a' = the whole chosen quality + language of the season."""
    files = g["seasons"][season]
    quals, langs = _options(files)
    matched = _matching(files, quals, langs, qi, li)
    if ep == "a":
        return matched
    if ep.startswith("p"):
        packs = [f for f in matched if not file_episode(f)]
        i = int(ep[1:])
        return packs[i:i + 1]
    a, _, b = ep.partition("-")
    want = (int(a), int(b) if b else None)
    return [f for f in matched if file_episode(f) == want]


# --------------------------------------------------------------------------- callbacks
async def _send(query, key, st, files):
    """Gives the files to the bot's normal 'Send All' delivery (deep link into the bot), like the Send All button."""
    if not files:
        return await query.answer("No file found.", show_alert=True)
    st["n"] += 1
    ekey = f"{key}X{st['n']}"                      # only letters / digits / '-' : it travels inside a t.me ?start= link
    temp.GETALL[ekey] = files
    t = asyncio.create_task(db.save_getall(ekey, [f.file_id for f in files]))
    _KEEP.add(t)
    t.add_done_callback(_KEEP.discard)
    try:
        await query.answer(url=f"https://telegram.me/{temp.U_NAME}?start=allfiles_{query.message.chat.id}_{ekey}")
    except UserIsBlocked:
        await query.answer("Unblock the bot first!", show_alert=True)
    except PeerIdInvalid:
        await query.answer(url=f"https://telegram.me/{temp.U_NAME}?start=sendfiles3_{ekey}")


async def _show(query, rows):
    try:
        await query.edit_message_reply_markup(InlineKeyboardMarkup(rows))
    except MessageNotModified:
        pass
    await query.answer()


async def handle(client, query):
    """Routes every callback that starts with 'ser|'."""
    parts = query.data.split("|")
    op = parts[1] if len(parts) > 1 else ""
    if op == "n":
        return await query.answer()
    key = parts[2] if len(parts) > 2 else ""
    st = STORE.get(key)
    if not st:
        return await query.answer("This list is old. Please search again.", show_alert=True)
    if op == "b":
        return await _show(query, st["back"])
    try:
        gi = int(parts[3])
        g = st["groups"][gi]
        if op == "1":                                              # a series was chosen
            if len(g["seasons"]) == 1:
                return await _show(query, season_screen(key, gi, g, next(iter(g["seasons"])), "x", "x"))
            return await _show(query, season_picker(key, gi, g))
        season = int(parts[4])
        qi = parts[5] if parts[5] == "x" else int(parts[5])
        li = parts[6] if parts[6] == "x" else int(parts[6])
        if op == "2":                                              # a season / quality / language was chosen
            return await _show(query, season_screen(key, gi, g, season, qi, li))
        if op in ("4", "5"):                                       # one episode / the full season
            return await _send(query, key, st, files_for(g, season, qi, li, parts[7]))
    except (IndexError, ValueError, KeyError):
        logger.warning("series browser: bad button %s", query.data)
    await query.answer("This button is old. Please search again.", show_alert=True)
