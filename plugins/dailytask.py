"""
Daily Task - every user completes ONE task every 24 hours before the bot answers him:

    "Tap 🚀 Start Task, press START in the partner bot (your referral link), come back, tap ✅ I've Done It"

 * Works for searches in the bot's PM and for every file / post-card link (these always open in the bot's PM).
 * Admins, banned users, verification links (notcopy) and referral links (reff_) are never stopped.
 * Telegram does NOT tell a bot whether a user really started another bot, so the bot can only
   ask, wait a few seconds and trust the "I've Done It" button. It is a gentle push, not a lock.
 * The task text says it is OUR referral link (honest wording; edit it with /dailytask text).

Only for some words (e.g. "king"):  /dailytask words king, pushpa
    then the task is asked ONLY when the search (in the bot's PM and in groups) contains one of these words, or when
    the file / card link is for a file whose name contains one. Without words it is asked from everybody (PM only).

Admin commands (ADMINS only):
    /dailytask                    status + help
    /dailytask on | off           switch the task on / off for ALL users (starts OFF)
    /dailytask link <url>         the link the "Start Task" button opens   (https://t.me/moon_birdsbot?start=193861)
    /dailytask text               reply to a message = your own task text (HTML, links ok). "/dailytask text reset"
    /dailytask words king, pushpa only searches / files with these words need the task   (words off = everybody)
    /dailytask hours <n>          how long one finished task stays valid (default 24)
    /dailytask once               ask every user only ONE time, never again   (= hours 0; "/dailytask hours 24" = every 24 h)
    /dailytask wait <seconds>     "I've Done It" works only after this many seconds (default 20)
    /dailytask stats              how many users finished the task
    /dailytask reset <user_id>    ask this one user again
"""
import asyncio
import logging
import re
import time

from pyrogram import Client, StopPropagation, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from database.users_chats_db import db
from info import ADMINS
from utils import temp

logger = logging.getLogger(__name__)

DEFAULT_LINK = "https://t.me/moon_birdsbot?start=193861"
K_ON, K_LINK, K_TEXT, K_HOURS, K_WAIT, K_WORDS = "DT_ON", "DT_LINK", "DT_TEXT", "DT_HOURS", "DT_WAIT", "DT_WORDS"
ALL_KEYS = (K_ON, K_LINK, K_TEXT, K_HOURS, K_WAIT, K_WORDS)
GROUP_NOTICE_SECONDS = 120        # the task message in a group disappears after this many seconds
_KEEP = set()
GATED = ("allfiles", "getfile", "postcard", "sendall", "sendcard", "sendfiles", "file")   # /start payloads that ask for files
DEFAULT_TEXT = (
    "<b>🔓 Unlock Access</b>\n\n"
    "One quick step to continue using this bot:\n\n"
    "1️⃣ Tap <b>🚀 Start Task</b> and press <b>START</b> in the bot that opens\n"
    "2️⃣ Come back here and tap <b>✅ I've Done It</b>\n\n"
    "<i>💙 Support us: a quick START on our referral link. Thank you!</i>"
)

_pending = {}      # user id -> {"shown": time, "payload": the /start payload he came with}
_cache = {"t": 0.0, "v": None}


def _col():
    return db.db.dailytask


async def _cfg(bot, fresh=False):
    """The settings (one database read, kept for 15 seconds)."""
    if not fresh and _cache["v"] is not None and time.time() - _cache["t"] < 15:
        return _cache["v"]
    row = {}
    try:
        row = await db.botcol.find_one({"id": int(bot.me.id)}, {k: 1 for k in ALL_KEYS} | {"_id": 0}) or {}
    except Exception as e:
        logger.warning("daily task: settings not read (%s)", e)
    cfg = {
        "on": bool(row.get(K_ON, False)),
        "link": row.get(K_LINK) or DEFAULT_LINK,
        "text": row.get(K_TEXT) or DEFAULT_TEXT,
        "hours": 24.0 if row.get(K_HOURS) is None else float(row.get(K_HOURS)),     # 0 = only once, never again
        "wait": int(row.get(K_WAIT) if row.get(K_WAIT) is not None else 20),
        "words": [str(w).lower() for w in (row.get(K_WORDS) or []) if str(w).strip()],
    }
    _cache.update(t=time.time(), v=cfg)
    return cfg


async def _set(bot, key, value):
    await db.update_bot_setting(bot.me.id, key, value)
    _cache["v"] = None


async def _is_done(uid, cfg):
    row = await _col().find_one({"_id": uid})
    if cfg["hours"] <= 0:                      # "once" mode: finished one time = never asked again
        return bool(row)
    return bool(row and time.time() - float(row.get("done_at", 0)) < cfg["hours"] * 3600)


def _task_markup(cfg):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🚀 Start Task", url=cfg["link"])],
                                 [InlineKeyboardButton("✅ I've Done It", callback_data="dt|done")]])


# --------------------------------------------------------------------------- the gate
def _has_word(text, words):
    """True when one of the words is in the text as a whole word ("king" matches "king kong", not "kingdom")."""
    t = (text or "").lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t) for w in words)


async def _payload_matches(payload, words):
    """Is this /start link for a file whose name has one of the words? (unknown -> False: the user is let through)"""
    try:
        if payload.lower().startswith("getfile"):
            return _has_word(payload.replace("-", " "), words)
        parts = payload.split("_", 2)
        if len(parts) < 3:
            return False
        if parts[0].lower() in ("file", "files"):
            from database.ia_filterdb import get_file_details
            names = [getattr(d, "file_name", "") for d in (await get_file_details(parts[2]) or [])]
        else:
            names = [getattr(f, "file_name", "") for f in (temp.GETALL.get(parts[2]) or [])]
        return any(_has_word(n, words) for n in names)
    except Exception as e:
        logger.warning("daily task: could not read the files of %s (%s)", payload[:30], e)
        return False


async def _forget_later(msg, seconds):
    await asyncio.sleep(seconds)
    try:
        await msg.delete()
    except Exception:
        pass


@Client.on_message(filters.incoming & filters.text, group=-2)
async def dailytask_gate(bot, message):
    try:
        if not message.from_user:
            return
        cfg = await _cfg(bot)
        if not cfg["on"]:
            return
        uid = message.from_user.id
        if uid in ADMINS or uid in getattr(temp, "BANNED_USERS", []):
            return
        private = message.chat.id > 0
        words = cfg["words"]
        text = (message.text or "").strip()
        payload = None
        if not private:
            # groups are only touched in word mode: a search that has one of the words
            if not words or text.startswith("/") or not _has_word(text, words):
                return
        elif text.startswith("/"):
            parts = text.split(None, 1)
            if parts[0].split("@")[0].lower() != "/start" or len(parts) < 2:
                return                                       # other commands and a plain /start are never stopped
            payload = parts[1].strip()
            if not payload.lower().startswith(GATED):
                return                                       # verification (notcopy) and referral (reff_) links pass
            if words and not await _payload_matches(payload, words):
                return                                       # word mode: only files with those words
        elif words and not _has_word(text, words):
            return                                           # word mode: only searches with those words
        if await _is_done(uid, cfg):
            return
        old = _pending.get(uid)
        if old and time.time() - old["shown"] < (20 if not private else 4):   # tapping fast: not the same task again
            message.stop_propagation()
        _pending[uid] = {"shown": time.time(), "payload": payload or (old or {}).get("payload")}
        sent = await message.reply_text(cfg["text"], reply_markup=_task_markup(cfg),
                                        link_preview_options=LinkPreviewOptions(is_disabled=True))
        if not private:
            t = asyncio.create_task(_forget_later(sent, GROUP_NOTICE_SECONDS))
            _KEEP.add(t)
            t.add_done_callback(_KEEP.discard)
        message.stop_propagation()
    except StopPropagation:
        raise
    except Exception:
        logger.exception("daily task gate failed - the user is let through")


@Client.on_callback_query(filters.regex(r"^dt\|"), group=-2)
async def dailytask_done(bot, query):
    try:
        cfg = await _cfg(bot)
        uid = query.from_user.id
        if not cfg["on"] or await _is_done(uid, cfg):
            await query.answer("✅ Already done. You can use the bot.", show_alert=True)
            return query.stop_propagation()
        st = _pending.get(uid)
        if st:
            left = int(cfg["wait"] - (time.time() - st["shown"]))
            if left > 0:
                await query.answer(f"Please press START in the task bot first, then tap again (wait {left} s).", show_alert=True)
                return query.stop_propagation()
        await _col().update_one({"_id": uid}, {"$set": {"done_at": time.time()}, "$inc": {"count": 1}}, upsert=True)
        payload = (st or {}).get("payload")
        _pending.pop(uid, None)
        rows = []
        if payload:
            rows.append([InlineKeyboardButton("🔓 Continue", url=f"https://t.me/{temp.U_NAME}?start={payload}")])
        txt = ("✅ <b>Task done!</b> " + ("You are all set." if cfg["hours"] <= 0
                                          else f"You can use the bot for the next {cfg['hours']:g} hours.")
               + ("" if payload else "\n\nNow search again."))
        try:
            await query.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(rows) if rows else None)
        except Exception:
            await query.answer("✅ Done!", show_alert=True)
        await query.answer()
    except StopPropagation:
        raise
    except Exception:
        logger.exception("daily task done-button failed")
        try:
            await query.answer("Something went wrong, please try again.", show_alert=True)
        except Exception:
            pass
    query.stop_propagation()


# --------------------------------------------------------------------------- admin
@Client.on_message(filters.command("dailytask") & filters.private & filters.user(ADMINS))
async def dailytask_cmd(bot, message):
    args = message.command[1:]
    sub = args[0].lower() if args else ""
    cfg = await _cfg(bot, fresh=True)

    if sub in ("on", "off"):
        await _set(bot, K_ON, sub == "on")
        return await message.reply_text(
            ("✅ Task is ON: every user must finish it ONE time (never asked again) before searches and file links work."
             if cfg["hours"] <= 0 else
             f"✅ Task is ON: every user must finish it once in {cfg['hours']:g} hours before searches and file links work.")
            + f"\nLink: {cfg['link']}" if sub == "on"
            else "✅ Daily task is OFF. Nobody is asked.", link_preview_options=LinkPreviewOptions(is_disabled=True))

    if sub == "words":
        rest = (message.text or "").split(None, 2)
        arg = rest[2].strip() if len(rest) > 2 else ""
        if not arg or arg.lower() == "show":
            return await message.reply_text("🔑 Words: " + (", ".join(cfg["words"]) if cfg["words"] else "none (everybody is asked in the bot's PM)")
                                            + "\n\n/dailytask words king, pushpa\n/dailytask words off")
        if arg.lower() in ("off", "clear", "none"):
            await _set(bot, K_WORDS, [])
            return await message.reply_text("✅ No words: the task is asked from everybody in the bot's PM (groups are not touched).")
        words = [w.strip().lower() for w in re.split(r"[,;\n]+", arg) if w.strip()]
        await _set(bot, K_WORDS, words)
        return await message.reply_text("✅ The task is asked only when a search (PM or group) or a file has one of these words: "
                                        + ", ".join(words) + "\nWhole words only: \"king\" matches \"king kong\", not \"kingdom\".")

    if sub == "link":
        if len(args) < 2 or not args[1].lower().startswith("https://"):
            return await message.reply_text("Usage: /dailytask link https://t.me/moon_birdsbot?start=193861")
        await _set(bot, K_LINK, args[1])
        return await message.reply_text(f"✅ Task link saved:\n{args[1]}", link_preview_options=LinkPreviewOptions(is_disabled=True))

    if sub == "text":
        if len(args) > 1 and args[1].lower() == "reset":
            await _set(bot, K_TEXT, "")
            return await message.reply_text("✅ Task text is the default again.")
        rep = message.reply_to_message
        body = (rep.text or rep.caption) if rep else None
        if not body:
            return await message.reply_text("Reply to a message with your task text (links / bold work) and send /dailytask text\n"
                                            "/dailytask text reset  -> back to the default.")
        await _set(bot, K_TEXT, getattr(body, "html", None) or str(body))
        return await message.reply_text("✅ Task text saved. It is shown as it is, so keep a line saying it is your referral link.")

    if sub == "once":
        await _set(bot, K_HOURS, 0)
        return await message.reply_text("✅ Once only: every user does the task ONE time and is never asked again.\n"
                                        "/dailytask hours 24 = ask again every 24 hours.")

    if sub in ("hours", "wait"):
        try:
            val = float(args[1])
            assert val >= 0
        except Exception:
            return await message.reply_text(f"Usage: /dailytask {sub} <number>")
        await _set(bot, K_HOURS if sub == "hours" else K_WAIT, val if sub == "hours" else int(val))
        return await message.reply_text(f"✅ {sub} = {args[1]}")

    if sub == "reset":
        if len(args) < 2 or not args[1].lstrip("-").isdigit():
            return await message.reply_text("Usage: /dailytask reset <user_id>")
        await _col().delete_one({"_id": int(args[1])})
        _pending.pop(int(args[1]), None)
        return await message.reply_text("✅ That user will be asked again.")

    if sub == "stats":
        now = time.time()
        total = await _col().count_documents({})
        if cfg["hours"] <= 0:
            return await message.reply_text(f"📊 Task (once only)\nUsers who finished it: {total}")
        active = await _col().count_documents({"done_at": {"$gt": now - cfg["hours"] * 3600}})
        return await message.reply_text(f"📊 Task\nValid now (finished in the last {cfg['hours']:g} h): {active}\n"
                                        f"Ever finished: {total}")

    await message.reply_text(
        f"📌 Daily task: {'ON' if cfg['on'] else 'OFF'}\nLink: {cfg['link']}\nWords: {', '.join(cfg['words']) or 'none (everybody, PM only)'}\n"
        f"Valid for: {'once only' if cfg['hours'] <= 0 else format(cfg['hours'], 'g') + ' h'}    "
        f"'Done' works after: {cfg['wait']} s\n\n"
        "/dailytask on | off\n/dailytask words king, pushpa   (or: words off)\n/dailytask link <https-link>\n/dailytask text   (reply to your text)\n"
        "/dailytask once  (only one time)   /dailytask hours <n>   /dailytask wait <seconds>\n/dailytask stats\n/dailytask reset <user_id>",
        link_preview_options=LinkPreviewOptions(is_disabled=True))
