import asyncio
import hmac
import html
import logging
import os
import time
from types import SimpleNamespace
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler,
    ContextTypes, MessageHandler, filters,
)

from db import Store
from moderation import (
    MIN_KEYWORD_LENGTH, MIN_TEXT_LENGTH_EXACT, build_fingerprint, compact_text, content_ad, duplicate_reason, has_external_link, illegal_content,
    links_to_approape, normalize_text, same_ad_text, unverified_ad, violation_action,
)
import posts

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ.get("DATABASE_URL", "")
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
TICK_SECRET = os.environ.get("TICK_SECRET", "")
GROUP_CHAT_ID = int(os.environ.get("GROUP_CHAT_ID") or 0)
SUPPORT_CHAT_ID = int(os.environ.get("SUPPORT_CHAT_ID") or 0)
GROUP_INVITE_URL = os.environ.get("GROUP_INVITE_URL", "").strip()
APPROAPE_BOT_API_KEY = os.environ.get("APPROAPE_BOT_API_KEY", "")
# /profil asks approape.ro which profile this Telegram account is linked to. The key
# must equal TELEGRAM_BOT_API_KEY on the site's Vercel project.
APPROAPE_API_URL = os.environ.get(
    "APPROAPE_API_URL", "https://www.approape.ro/api/claim-profile?mode=telegram-bot-profile"
)

DUPLICATE_COOLDOWN_HOURS = float(os.environ.get("DUPLICATE_COOLDOWN_HOURS", "6"))
VIOLATION_WINDOW_HOURS = float(os.environ.get("VIOLATION_WINDOW_HOURS", "48"))
MUTE_MINUTES = int(os.environ.get("MUTE_MINUTES", "60"))
PORT = int(os.environ.get("PORT", "10000"))

WELCOME_TTL_SECONDS = 180
NOTICE_TTL_SECONDS = 180
CACHE_TTL_SECONDS = 300
AD_LIMIT = 1  # unverified members: one promotion per 24 hours
VERIFIED_AD_LIMIT = 5  # verified members: five promotions per 24 hours
TOP_GIRL_AD_LIMIT = 10  # Top Girl tag: ten promotions per 24 hours
AD_WINDOW_HOURS = 24
AD_REMINDER_EVERY_DAYS = 7  # at most one reminder a week
# Telegram member tags: at most 16 characters, no emoji.
VERIFIED_TAG = "Verificată"
UNVERIFIED_TAG = "Reclamă neverif."
# Set by hand by an admin in Telegram; the tag grants a 10-promotions-per-24h tier.
TOP_GIRL_TAG = "Top Girl"
# Static and animated/video stickers are counted separately, 2 of each per day.
STICKERS_PER_DAY = 2
STICKER_WINDOW_HOURS = 24
# Ends every note that deletes an ad or a sticker over the limit.
REAL_MESSAGES_NOTE = ("Folosește grupul pentru conversații reale. Mai poți publica mesaje promoționale dacă incluzi linkul profilului tău de pe approape.ro.")

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("telegram-bot")

store = None
ADMIN_STATUSES = ("creator", "administrator")
READ_ONLY = ChatPermissions.no_permissions()
FALLBACK_POSTING = ChatPermissions(
    can_send_messages=True, can_send_audios=True, can_send_documents=True,
    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
    can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
    can_add_web_page_previews=True, can_invite_users=True,
)
_admin_cache = {}
_permissions_cache = {}
_support_ack_at = {}
_background = set()
# Serialize only a single member's messages; unrelated members must not queue behind each other.
_moderation_locks = defaultdict(asyncio.Lock)
# Telegram delivers each item in a media album as a separate update.
_video_album_cache = {}
VIDEO_ALBUM_BAN_THRESHOLD = 5
_tick_lock = asyncio.Lock()
_last_cleanup = 0.0
_delete_refusal_reported = False
LOCAL_TZ = ZoneInfo("Europe/Bucharest")


def in_chat(member):
    return member.status in ("creator", "administrator", "member") or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )


def spawn(coro):
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def delete_message_with_retry(bot, chat_id, message_id, *, purpose):
    """Retry transient Telegram transport failures without masking permission errors.

    A timeout can happen after Telegram has already deleted the message. In that case,
    the retry may return 'message to delete not found'; treat that as successful deletion.
    """
    for attempt in range(1, 4):
        try:
            await bot.delete_message(chat_id, message_id)
            return True
        except BadRequest as exc:
            if "message to delete not found" in str(exc).casefold():
                log.info("Message %s already deleted after %s timeout", message_id, purpose)
                return True
            raise
        except (TimedOut, NetworkError) as exc:
            if attempt == 3:
                log.warning(
                    "Telegram delete exhausted retries for message %s (%s): %s",
                    message_id, purpose, exc,
                )
                raise
            delay = 0.8 * attempt
            log.warning(
                "Telegram delete timeout for message %s (%s), retry %s/2 in %.1fs: %s",
                message_id, purpose, attempt, delay, exc,
            )
            await asyncio.sleep(delay)


async def delete_later(bot, chat_id, message_id, seconds):
    await asyncio.sleep(seconds)
    try:
        await delete_message_with_retry(bot, chat_id, message_id, purpose="temporary notice")
    except Exception:
        pass


async def delete_member_message(bot, message, user_id, reason):
    """Deletes a member's message; False when Telegram refused. A refusal is logged as
    `delete_failed` with Telegram's reason instead of passing for a deletion, and the first
    one since start is told to support: it usually means the bot lost "Delete messages"."""
    global _delete_refusal_reported
    try:
        await delete_message_with_retry(
            bot, message.chat_id, message.message_id, purpose="moderation",
        )
        return True
    except Exception as exc:
        log.warning("Message %s not deleted: %s", message.message_id, exc)
        await store.log_event(GROUP_CHAT_ID, user_id, "delete_failed", f"Telegram: {exc} — {reason}",
                              message.message_id)
        if SUPPORT_CHAT_ID and not _delete_refusal_reported:
            _delete_refusal_reported = True
            try:
                await bot.send_message(
                    SUPPORT_CHAT_ID,
                    f"⚠️ Telegram nu mă lasă să șterg mesaje din grup ({exc}). "
                    "Verifică dacă botul e admin cu dreptul „Delete messages”.")
            except Exception as alert_exc:
                log.warning("Delete refusal not reported to support: %s", alert_exc)
        return False


async def delete_ad(bot, message, reason):
    """Deletes an ad. Support gets a copy, taken before the deletion, with her name, and a reply
    to it reaches her: an admin can answer when it was not an ad."""
    user = message.from_user
    copy = None
    if SUPPORT_CHAT_ID:
        try:
            copy = await bot.copy_message(SUPPORT_CHAT_ID, message.chat_id, message.message_id)
        except Exception as exc:
            log.warning("Ad not copied to support: %s", exc)
    if not await delete_member_message(bot, message, user.id, reason):
        if copy:  # still in the group: nothing to answer
            try:
                await bot.delete_message(SUPPORT_CHAT_ID, copy.message_id)
            except Exception:
                pass
        return
    await store.log_event(GROUP_CHAT_ID, user.id, "delete", reason, message.message_id)
    if not copy:
        return
    try:
        header = await bot.send_message(
            SUPPORT_CHAT_ID,
            f"🗑 Promovare ștearsă: {user.mention_html()}" + (f" (@{user.username})" if user.username else "")
            + f" · id {user.id}\nMotiv: {html.escape(reason)}\n"
            "Dacă nu era promovare, răspunde cu reply și mesajul ajunge la ea.",
            parse_mode="HTML", reply_to_message_id=copy.message_id)
        await store.save_support_thread(header.message_id, user.id)
        await store.save_support_thread(copy.message_id, user.id)
    except Exception as exc:
        log.warning("Deleted ad not reported to support: %s", exc)


async def send_temporary(bot, chat_id, text, seconds, **kwargs):
    try:
        sent = await bot.send_message(chat_id, text, parse_mode="HTML", **kwargs)
        spawn(delete_later(bot, chat_id, sent.message_id, seconds))
    except Exception as exc:
        log.warning("Could not send notice: %s", exc)


async def ad_limit(user_id, message=None):
    if message is not None and is_top_girl(message):
        return TOP_GIRL_AD_LIMIT
    return VERIFIED_AD_LIMIT if await store.is_verified(GROUP_CHAT_ID, user_id) else AD_LIMIT


async def set_tag(bot, user_id, tag, current=None):
    """The tag shown next to her name in the group (Bot API 9.5, not wrapped by
    python-telegram-bot 22.5). Needs the bot's "manage tags" right; a refusal is only logged."""
    if current == tag:
        return
    try:
        await bot.do_api_request("setChatMemberTag",
                                 api_kwargs={"chat_id": GROUP_CHAT_ID, "user_id": user_id, "tag": tag})
    except Exception as exc:
        log.warning("Tag %r not set for %s: %s", tag, user_id, exc)


def is_top_girl(message):
    return (message.api_kwargs.get("sender_tag") or "").strip().casefold() == TOP_GIRL_TAG.casefold()


def is_tagged_unverified(message):
    return (message.api_kwargs.get("sender_tag") or "").strip().casefold() == UNVERIFIED_TAG.casefold()


async def tag_advertiser(bot, message):
    """Preserve manually assigned Top Girl and moderator tags."""
    if is_top_girl(message) or await store.is_moderator(GROUP_CHAT_ID, message.from_user.id):
        return
    user_id = message.from_user.id
    tag = VERIFIED_TAG if await store.is_verified(GROUP_CHAT_ID, user_id) else UNVERIFIED_TAG
    await set_tag(bot, user_id, tag, message.api_kwargs.get("sender_tag"))


async def is_admin(bot, chat_id, user_id):
    cached = _admin_cache.get(chat_id)
    if not cached or cached[0] < time.monotonic():
        admins = await bot.get_chat_administrators(chat_id)
        cached = (time.monotonic() + CACHE_TTL_SECONDS, {a.user.id for a in admins})
        _admin_cache[chat_id] = cached
    return user_id in cached[1]


async def can_moderate(bot, chat_id, user_id):
    """Telegram admins always retain access; delegated moderators get only moderation commands."""
    return await is_admin(bot, chat_id, user_id) or await store.is_moderator(chat_id, user_id)


async def posting_permissions(bot, chat_id):
    cached = _permissions_cache.get(chat_id)
    if not cached or cached[0] < time.monotonic():
        try:
            chat = await bot.get_chat(chat_id)
            perms = chat.permissions or FALLBACK_POSTING
        except Exception as exc:
            log.warning("Could not read group permissions: %s", exc)
            perms = FALLBACK_POSTING
        cached = (time.monotonic() + CACHE_TTL_SECONDS, perms)
        _permissions_cache[chat_id] = cached
    return cached[1]


async def allow_posting(bot, chat_id, user_id):
    try:
        await bot.restrict_chat_member(
            chat_id, user_id, await posting_permissions(bot, chat_id),
            use_independent_chat_permissions=True,
        )
    except Exception as exc:
        log.warning("Could not unlock %s: %s", user_id, exc)


async def mute_member(bot, user_id, reason):
    """Read-only with no end date: it lasts until an admin lifts it (/unlock, /verifica or
    `unmute @username` to the bot). False when Telegram refused."""
    try:
        await bot.restrict_chat_member(GROUP_CHAT_ID, user_id, READ_ONLY, use_independent_chat_permissions=True)
    except Exception as exc:
        log.warning("Could not mute %s: %s", user_id, exc)
        return False
    await store.log_event(GROUP_CHAT_ID, user_id, "mute", reason)
    return True


def invite_button(bot):
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "🔗 Linkul meu de invitație", url=f"https://t.me/{bot.username}?start=invite"
    )]])


async def personal_link(bot, user_id):
    link = await store.get_invite_link(GROUP_CHAT_ID, user_id)
    if link:
        return link
    created = await bot.create_chat_invite_link(GROUP_CHAT_ID, name=f"inv-{user_id}")
    await store.save_invite_link(GROUP_CHAT_ID, user_id, created.invite_link)
    return created.invite_link


async def lift_invite_locks(bot):
    """Members the old 3-invite rule left read-only are still restricted in Telegram itself,
    so dropping the rule in code does not let them post. Idempotent: runs on every start
    and only touches members still stored as locked."""
    try:
        for row in await store.locked_members(GROUP_CHAT_ID):
            await allow_posting(bot, GROUP_CHAT_ID, row["user_id"])
            await store.set_unlocked(GROUP_CHAT_ID, row["user_id"])
            await store.log_event(GROUP_CHAT_ID, row["user_id"], "unlock", "regula de 3 invitații scoasă")
            await asyncio.sleep(0.1)  # stay well under Telegram's rate limit
    except Exception:
        log.exception("Could not lift the old invite locks")


async def on_chat_member(update, context):
    cm = update.chat_member
    if not cm or cm.chat.id != GROUP_CHAT_ID:
        return

    old, new, user = cm.old_chat_member, cm.new_chat_member, cm.new_chat_member.user

    if old.status in ADMIN_STATUSES or new.status in ADMIN_STATUSES:
        _admin_cache.pop(GROUP_CHAT_ID, None)

    if user.is_bot or in_chat(old) or not in_chat(new):
        return

    # Everyone can post as soon as she joins. Invites are still credited, only as a count,
    # and only for a first join: coming back earns nobody anything.
    returning = await store.get_member(GROUP_CHAT_ID, user.id) is not None
    await store.add_member(GROUP_CHAT_ID, user, unlocked=True)
    if returning:
        return
    inviter_id = None
    if cm.invite_link:
        inviter_id = await store.inviter_for_link(GROUP_CHAT_ID, cm.invite_link.invite_link)
    elif cm.from_user and cm.from_user.id != user.id and not cm.from_user.is_bot:
        inviter_id = cm.from_user.id  # added by hand
    if inviter_id and inviter_id != user.id:
        await store.record_invite(GROUP_CHAT_ID, user.id, inviter_id)


async def invite_status(update, context):
    bot, user = context.bot, update.effective_user
    if not GROUP_CHAT_ID:
        await update.effective_message.reply_text("Botul nu este configurat încă.")
        return
    membership = await bot.get_chat_member(GROUP_CHAT_ID, user.id)
    if not in_chat(membership):
        await update.effective_message.reply_text("Intră întâi în grup, apoi revino aici.")
        return
    if membership.status in ADMIN_STATUSES:
        await update.effective_message.reply_text("Ești admin în grup — poți posta oricând.")
        return
    if await store.is_whitelisted(GROUP_CHAT_ID, user.id):
        await update.effective_message.reply_text("Ești pe lista albă a grupului — poți posta oricând.")
        return
    try:
        link = await personal_link(bot, user.id)
    except Exception:
        await update.effective_message.reply_text("Nu pot crea linkul acum. Încearcă din nou mai târziu.")
        return
    count = await store.invite_count(GROUP_CHAT_ID, user.id)
    limit = await ad_limit(user.id)
    ad_rule = f"cel mult {limit} promovări în 24 de ore"
    await update.effective_message.reply_text(
        f"🔥 Ești în joc. Acum joacă inteligent.\n\n"
        f"Limita ta: {ad_rule}. Reclamele peste limită se șterg. "
        f"Maximum {STICKERS_PER_DAY} stickere pe zi; fără duplicate de poze, linkuri sau numere.\n\n"
        f"Linkul tău de invitație: {link}\n\nVrei să crești grupul? Invită oameni cu el.\n👥 Ai adus: {count}",
        disable_web_page_preview=True,
    )


HELP_TOPICS = {
    "ajutor": ("Scrie-ne aici cu ce te putem ajuta. Echipa approape.ro îți răspunde în această conversație.", None),
    "cont": (
        "Ne pare rău că nu ți-ai putut face cont. Ca să te ajutăm, scrie-ne aici:\n"
        "1. numărul de telefon cu care ai încercat;\n2. ce eroare ai văzut;\n3. dacă ești escortă, creatoare sau client.\n\n"
        "Între timp poți intra pe approape.ro cu Google — merge și când SMS-ul nu vine.",
        "nu își poate face cont",
    ),
    "revendicare": (
        "Vrei să-ți revendici profilul de pe approape.ro și SMS-ul nu ajunge. Scrie-ne aici:\n"
        "1. linkul profilului;\n2. numărul de telefon de pe profil;\n3. o captură de ecran cu eroarea.",
        "vrea să-și revendice profilul, SMS-ul nu ajunge",
    ),
}
MENU = [
    ("sms", "📱 Nu primesc SMS-ul"), ("revendicare", "🔑 Revendicare profil"),
    ("grup", "💬 Cum pot posta în grup"), ("telegram", "✈️ Telegram pe profilul meu"),
    ("om", "🙋 Vorbește cu un om"),
]
MENU_ANSWERS = {
    "sms": "Când SMS-ul nu vine, intră pe approape.ro cu Google: în fereastra de autentificare alege «Continuă cu Google».",
    "telegram": "Pune-ți Telegramul pe profil din approape.ro: «Contul meu» → «Telegram» → scrie @numele_tău.",
    "om": "Scrie-ne aici mesajul tău. Îl primește echipa approape.ro și îți răspundem în această conversație.",
}


def menu_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"menu:{key}")] for key, label in MENU])


def answer_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🙋 Vorbește cu un om", callback_data="menu:om")],
        [InlineKeyboardButton("« Înapoi la meniu", callback_data="menu:meniu")],
    ])


async def show_menu(message):
    await message.reply_text("Salut! Cu ce te putem ajuta?", reply_markup=menu_keyboard())


async def help_topic(update, context, key):
    reply, support_note = HELP_TOPICS[key]
    await update.effective_message.reply_text(reply)
    if support_note and SUPPORT_CHAT_ID:
        user = update.effective_user
        note = await context.bot.send_message(
            SUPPORT_CHAT_ID,
            f"🆘 {user.full_name}" + (f" (@{user.username})" if user.username else "") + f" · id {user.id}\n"
            f"Vine de pe site: {support_note}. Răspunde cu reply aici.",
        )
        await store.save_support_thread(note.message_id, user.id)


async def cmd_profil(update, context):
    """Show only the profile linked to the sender's own Telegram account."""
    user = update.effective_user
    if not user:
        return
    if not APPROAPE_BOT_API_KEY:
        await update.effective_message.reply_text(
            "Conectarea cu approape.ro nu este configurată încă. Încearcă din nou mai târziu."
        )
        return
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                APPROAPE_API_URL,
                params={"telegram_id": str(user.id)},
                headers={"Authorization": f"Bearer {APPROAPE_BOT_API_KEY}"},
            )
        if response.status_code == 404:
            await update.effective_message.reply_text(
                "Nu găsesc încă un cont approape.ro conectat la acest Telegram. "
                "Intră pe site, conectează Telegram din Contul meu → Telegram, apoi încearcă din nou /profil."
            )
            return
        response.raise_for_status()
        payload = response.json()
        profile = payload.get("profile")
        if not payload.get("linked"):
            await update.effective_message.reply_text("Contul Telegram nu este conectat la approape.ro.")
        elif not payload.get("hasProfile") or not profile:
            await update.effective_message.reply_text(
                "Contul este conectat, dar nu are încă un profil public pe approape.ro."
            )
        else:
            status = {
                "active": "Activ",
                "inactive": "Inactiv / retras",
                "incomplete": "Incomplet",
                "not_a_profile": "Nu este profil de promovare",
            }.get(profile.get("status"), "Necunoscut")
            role = "Creatoare" if profile.get("role") == "creatoare" else "Profil"
            slug = profile.get("slug") or ""
            path = "creatoare" if profile.get("role") == "creatoare" else "escorte"
            link = f"https://www.approape.ro/{path}/{slug}" if slug else ""
            lines = [f"📋 {role} approape.ro", f"Status: {status}"]
            if link:
                lines.append(f"Profil: {link}")
            lines.append("Verificat pe site: " + ("Da" if profile.get("isVerified") else "Nu"))
            lines.append("Top Girl pe site: " + ("Da" if profile.get("isTopGirl") else "Nu"))
            lines.append("WhatsApp confirmat: " + ("Da" if profile.get("whatsappConfirmed") else "Nu"))
            await update.effective_message.reply_text("\n".join(lines), disable_web_page_preview=True)
    except httpx.HTTPStatusError as exc:
        log.warning("Approape profile lookup returned %s", exc.response.status_code)
        await update.effective_message.reply_text("Nu am putut verifica profilul acum. Încearcă din nou mai târziu.")
    except Exception as exc:
        log.warning("Approape profile lookup failed: %s", exc)
        await update.effective_message.reply_text("Nu am putut contacta approape.ro acum. Încearcă din nou mai târziu.")


async def cmd_start(update, context):
    payload = context.args[0] if context.args else ""
    if payload == "invite":
        await invite_status(update, context)
    elif payload in HELP_TOPICS:
        await help_topic(update, context, payload)
    else:
        await show_menu(update.effective_message)


async def on_menu(update, context):
    query = update.callback_query
    await query.answer()
    key = query.data.removeprefix("menu:")
    if key == "grup":
        await invite_status(update, context)
    elif key == "revendicare":
        await help_topic(update, context, "revendicare")
    elif key in MENU_ANSWERS:
        await query.message.reply_text(MENU_ANSWERS[key], reply_markup=None if key == "om" else answer_keyboard())
    else:
        await show_menu(query.message)


async def cmd_group_redirect(update, context):
    await send_temporary(
        context.bot, update.effective_chat.id, "Îți arăt regulile și linkul tău de invitație în privat:",
        NOTICE_TTL_SECONDS, reply_markup=invite_button(context.bot),
    )


def forwarded_origin_name(message):
    """Return the visible human name attached to Telegram's forward attribution."""
    origin = message.forward_origin
    if not origin:
        return ""
    name = getattr(origin, "sender_user_name", None)
    if name:
        return " ".join(name.split()).casefold()
    sender = getattr(origin, "sender_user", None)
    if sender:
        return " ".join(sender.full_name.split()).casefold()
    return ""


def fingerprint_of(message):
    text = message.text or message.caption or ""
    entities = {**message.parse_entities(), **message.parse_caption_entities()}
    urls, phones = [], []
    for entity, value in entities.items():
        if entity.type == MessageEntity.TEXT_LINK:
            urls.append(entity.url)
        elif entity.type == MessageEntity.URL:
            urls.append(value)
        elif entity.type == MessageEntity.PHONE_NUMBER:
            phones.append(value)
    media = []
    if message.photo:
        media.append(message.photo[-1].file_unique_id)
    for item in (message.video, message.animation, message.document, message.video_note):
        if item:
            media.append(item.file_unique_id)
    return build_fingerprint(text, urls, phones, media)


async def punish(bot, message, reason):
    deleted = await delete_member_message(bot, message, message.from_user.id, reason)
    count = await store.add_violation(message.chat_id, message.from_user.id, reason, VIOLATION_WINDOW_HOURS)
    action = violation_action(count)
    if deleted or action != "delete":
        await store.log_event(message.chat_id, message.from_user.id, action, reason, message.message_id)
    if action == "warn":
        await send_temporary(
            bot, message.chat_id,
            f"⚠️ {message.from_user.mention_html()}, mesaj șters ({reason}). Avertisment {count-1}/2 — "
            f"la următoarea abatere primești mute {MUTE_MINUTES} de minute.",
            NOTICE_TTL_SECONDS,
        )
    elif action == "mute":
        until = datetime.now(timezone.utc) + timedelta(minutes=MUTE_MINUTES)
        try:
            await bot.restrict_chat_member(
                message.chat_id, message.from_user.id, READ_ONLY,
                until_date=until, use_independent_chat_permissions=True,
            )
        except Exception:
            pass
        await send_temporary(
            bot, message.chat_id,
            f"🔇 {message.from_user.mention_html()} are mute {MUTE_MINUTES} de minute ({reason}).",
            NOTICE_TTL_SECONDS,
        )


async def group_url(bot):
    if GROUP_INVITE_URL:
        return GROUP_INVITE_URL
    try:
        chat = await bot.get_chat(GROUP_CHAT_ID)
        if getattr(chat, "username", None):
            return f"https://t.me/{chat.username}"
    except Exception:
        pass
    return None


async def ad_reminder_keyboard(bot):
    url = await group_url(bot)
    if url:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("🚀 DA", url=url),
            InlineKeyboardButton("✕ NU", callback_data="adreminder:no"),
        ]])
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🚀 DA", callback_data="adreminder:yes"),
        InlineKeyboardButton("✕ NU", callback_data="adreminder:no"),
    ]])


async def send_ad_reminder(bot, user_id):
    await bot.send_message(
        user_id,
        "⚡ Limita s-a resetat. Ai din nou promovările disponibile. Intră în grup și folosește-le cu cap — fiecare postare trebuie să conteze.",
        reply_markup=await ad_reminder_keyboard(bot),
    )


async def on_ad_reminder(update, context):
    query = update.callback_query
    await query.answer()
    if query.data == "adreminder:no":
        try:
            await query.message.edit_text("👌 Bine. Poți reveni când vrei să postezi.", reply_markup=None)
        except Exception:
            pass
        return
    url = await group_url(context.bot)
    if url:
        try:
            await query.message.edit_text("🚀 Te așteptăm în grup!", reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🚀 Intră în grup", url=url)]]
            ))
        except Exception:
            pass
    else:
        try:
            await query.message.edit_text(
                "🚀 Intră în grup și poți posta din nou.",
                reply_markup=None,
            )
        except Exception:
            pass


async def handle_ad(bot, message):
    user = message.from_user
    count = await store.recent_ad_count(GROUP_CHAT_ID, user.id, AD_WINDOW_HOURS)
    limit = await ad_limit(user.id, message)
    if count >= limit:
        oldest = await store.oldest_ad(GROUP_CHAT_ID, user.id, AD_WINDOW_HOURS)
        retry = oldest["created_at"] + timedelta(hours=AD_WINDOW_HOURS) if oldest else datetime.now(timezone.utc)
        local_retry = retry.astimezone(LOCAL_TZ).strftime("%d.%m.%Y la %H:%M")
        reason = f"promovări: limita {limit}/24h; următoarea postare permisă la " + local_retry
        await delete_ad(bot, message, reason)
        await store.set_time(f"ad_limit:{GROUP_CHAT_ID}:{user.id}", datetime.now(timezone.utc))
        again = f"Poți posta din nou {friendly_when(retry, datetime.now(timezone.utc))}."
        unit = "promovare" if limit == 1 else "promovări"
        verified_non_top = await store.is_verified(GROUP_CHAT_ID, user.id) and not is_top_girl(message)
        if verified_non_top:
            notice = (
                f"👑 {user.mention_html()}, ai atins limita de {limit} promovări în 24h. "
                f"Revii {friendly_when(retry, datetime.now(timezone.utc))}.\n\n"
                "Vrei promovare dublă? Devino TOP GIRL: 10 promovări/zi în grup + promovare pe approape.ro. "
                "Creează-ți contul și intră în TOP!"
            )
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
                "🚀 Devino TOP GIRL", url="https://approape.ro/?auth=login"
            )]])
            await send_temporary(bot, GROUP_CHAT_ID, notice, NOTICE_TTL_SECONDS, reply_markup=keyboard)
        else:
            notice = (f"⛔ {user.mention_html()}, ai epuizat plafonul: {limit} {unit} în 24h. "
                      f"Revii {friendly_when(retry, datetime.now(timezone.utc))}. "
                      f"Orice reclamă înainte de reset se șterge. Fără negocieri.\n\n{REAL_MESSAGES_NOTE}")
            await send_temporary(bot, GROUP_CHAT_ID, notice, NOTICE_TTL_SECONDS)
        return False

    return True


async def maybe_cleanup():
    global _last_cleanup
    if time.monotonic() - _last_cleanup < 3600:
        return
    _last_cleanup = time.monotonic()
    keep_hours = max(DUPLICATE_COOLDOWN_HOURS, AD_WINDOW_HOURS)
    await store.cleanup(keep_hours)


async def on_group_message(update, context):
    message = update.effective_message
    if not message or message.chat_id != GROUP_CHAT_ID or message.is_automatic_forward:
        return

    bot = context.bot

    if message.from_user and not message.from_user.is_bot:
        await store.set_time("last_human_at", datetime.now(timezone.utc))

    if message.sender_chat:
        if message.sender_chat.id == GROUP_CHAT_ID:
            return
        if await delete_member_message(bot, message, message.sender_chat.id, "postare ca un canal"):
            await store.log_event(
                GROUP_CHAT_ID,
                message.sender_chat.id,
                "delete",
                "postare ca un canal",
                message.message_id,
            )
        return

    user = message.from_user
    if not user or user.is_bot or await is_admin(bot, GROUP_CHAT_ID, user.id):
        return

    # Telegram sends media albums as separate messages. Count video items across the
    # album before deciding; photos and animations do not count as videos.
    if message.media_group_id:
        now = time.monotonic()
        for key, album in list(_video_album_cache.items()):
            if now - album["updated_at"] > 120:
                _video_album_cache.pop(key, None)
        album_key = (message.chat_id, message.media_group_id)
        album = _video_album_cache.setdefault(album_key, {
            "user_id": user.id, "message_ids": [], "video_count": 0, "updated_at": now,
        })
        # Do not let a media_group_id shared or replayed by another sender mix identities.
        if album["user_id"] != user.id:
            _video_album_cache.pop(album_key, None)
            album = _video_album_cache.setdefault(album_key, {
                "user_id": user.id, "message_ids": [], "video_count": 0, "updated_at": now,
            })
        if message.message_id not in album["message_ids"]:
            album["message_ids"].append(message.message_id)
            if message.video:
                album["video_count"] += 1
        album["updated_at"] = now
        if album["video_count"] >= VIDEO_ALBUM_BAN_THRESHOLD:
            album = _video_album_cache.pop(album_key)
            reason = f"album cu cel puțin {VIDEO_ALBUM_BAN_THRESHOLD} videoclipuri"
            error = await ban_member(bot, user.id, message.message_id, reason)
            # Some album parts may not yet be present in the message-history table.
            try:
                await bot.delete_messages(message.chat_id, sorted(album["message_ids"]))
            except Exception as exc:
                log.warning("Could not delete every message in video album %s: %s",
                            message.media_group_id, exc)
            if error:
                await alert_support(
                    bot, f"⚠️ Ban automat refuzat pentru {user.mention_html()} · id {user.id}: "
                    f"{html.escape(error)}. Mesajele albumului au fost șterse dacă Telegram a permis."
                )
            else:
                await alert_support(
                    bot, f"🚫 Ban automat: {user.mention_html()} · id {user.id}; "
                    f"{html.escape(reason)}."
                )
            return

    # Block forwards attributed to Florin Marius, including Telegram's hidden-user
    # attribution where the original account ID is deliberately unavailable.
    if forwarded_origin_name(message) == "florin marius":
        reason = "forward de la Florin Marius"
        error = await ban_member(bot, user.id, message.message_id, reason)
        if error:
            await alert_support(
                bot, f"⚠️ Ban automat refuzat pentru forward de la Florin Marius; "
                f"utilizatorul care l-a distribuit: {user.mention_html()} · id {user.id}. "
                f"Telegram: {html.escape(error)}"
            )
        else:
            await alert_support(
                bot, f"🚫 Ban automat: {user.mention_html()} · id {user.id}; "
                "a distribuit un mesaj atribuit lui Florin Marius."
            )
        return

    # Illegal content (minors, gore…) is banned outright, whitelist or not. An age under 18
    # may be legal ("nu accept sub 18 ani"), so it is deleted and left to a person.
    text = message.text or message.caption or ""
    verdict = illegal_content(text)
    if verdict == "ban":
        error = await ban_member(bot, user.id, message.message_id, "conținut ilegal (automat)")
        await alert_support(bot, f"🚫 Ban automat, conținut ilegal: {user.mention_html()} · id {user.id}\n"
                                 + (f"⚠️ Telegram a refuzat banul: {html.escape(error)}\n" if error else "")
                                 + f"<blockquote>{html.escape(text[:500])}</blockquote>")
        return
    if verdict == "review":
        if await delete_member_message(bot, message, user.id, "vârstă sub 18 menționată"):
            await store.log_event(GROUP_CHAT_ID, user.id, "delete", "vârstă sub 18 menționată", message.message_id)
        await alert_support(bot, f"⚠️ Mesaj șters, menționează o vârstă sub 18: {user.mention_html()} · id {user.id}\n"
                                 f"<blockquote>{html.escape(text[:500])}</blockquote>\n"
                                 f"Dacă e ilegal: /ban {user.id} (în privat la bot)")
        return

    if await store.is_whitelisted(GROUP_CHAT_ID, user.id):
        return

    fp = fingerprint_of(message)
    # A site link is welcome on its own. Do not let it whitelist a message that also
    # contains an unrelated external link: mixed-link messages still enter moderation.
    internal_site_link = links_to_approape(fp.urls)
    external_link_ad = has_external_link(fp.urls)
    if internal_site_link and not external_link_ad:
        return

    sticker = message.sticker
    is_sticker = bool(sticker and (sticker.is_animated or sticker.is_video))
    is_static_sticker = bool(sticker) and not is_sticker

    async with _moderation_locks[user.id]:
        member = await store.get_member(GROUP_CHAT_ID, user.id)
        if member is None:
            member = await store.add_member(
                GROUP_CHAT_ID,
                user,
                unlocked=True,
            )
        elif member["username"] != user.username:  # kept current for /verifica @username
            member = await store.add_member(GROUP_CHAT_ID, user)

        if sticker and await store.recent_sticker_count(
                GROUP_CHAT_ID, user.id, STICKER_WINDOW_HOURS, static=is_static_sticker) >= STICKERS_PER_DAY:
            # Deleted and explained, but not a violation: no warning, no mute.
            if await delete_member_message(bot, message, user.id, "stickere: limita zilnică"):
                await store.log_event(GROUP_CHAT_ID, user.id, "delete", "stickere: limita zilnică",
                                      message.message_id)
            await send_temporary(
                bot, GROUP_CHAT_ID,
                f"⛔ {user.mention_html()}, ai depășit limita de {STICKERS_PER_DAY} stickere în 24h. "
                f"Următoarele se șterg. {REAL_MESSAGES_NOTE}",
                NOTICE_TTL_SECONDS)
            return

        # Repeated text is an ad only when it duplicates/rephrases a message already
        # classified as an ad. Ordinary conversation must never become an ad just because
        # someone repeats a sentence.
        repeats = [r["id"] for r in await store.recent_texts(GROUP_CHAT_ID, user.id, AD_WINDOW_HOURS)
                   if same_ad_text(fp.text, r["text"])]
        await store.mark_ads(repeats)
        text_ad = bool(repeats) or (
            message.forward_origin is not None and len(fp.text) >= MIN_TEXT_LENGTH_EXACT
            and await store.text_posted_by_others(GROUP_CHAT_ID, user.id, fp.text, AD_WINDOW_HOURS))

        earlier = await store.recent_fingerprints(
            GROUP_CHAT_ID,
            user.id,
            DUPLICATE_COOLDOWN_HOURS,
        )

        entities = (message.entities or ()) + (message.caption_entities or ())
        custom_emoji = sum(e.type == MessageEntity.CUSTOM_EMOJI for e in entities)
        verified = await store.is_verified(GROUP_CHAT_ID, user.id)
        already_tagged_unverified = not verified and is_tagged_unverified(message)
        learned_ads = await store.learned_ads(GROUP_CHAT_ID)
        if already_tagged_unverified:
            # Once tagged, only a duplicate/near-copy of a message already marked as an ad
            # (or explicitly learned by an admin) counts as another promotion. New chat,
            # replies and unrelated messages are left alone, even if they contain a link.
            is_ad = external_link_ad or text_ad or any(
                same_ad_text(fp.text, normalize_text(old)) for old in learned_ads
            )
        else:
            unverified_hint = not verified and unverified_ad(text)
            is_ad = unverified_hint or external_link_ad or text_ad or content_ad(
                text, custom_emoji, await store.ad_keywords(GROUP_CHAT_ID), learned_ads)
        if is_ad:
            await tag_advertiser(bot, message)

        if is_ad and not await handle_ad(bot, message):
            return

        # A repeated photo, link or number is a violation, unless the text already made it
        # an ad: that is handled by the ad limit, not punished twice.
        reason = duplicate_reason(fp, earlier)
        if reason and not text_ad:
            await punish(bot, message, f"promovare repetată: {reason}")
            return

        # GIFs are not rate-limited.
        is_gif = message.animation is not None

        await store.save_message(
            GROUP_CHAT_ID,
            user.id,
            message.message_id,
            fp,
            is_gif,
            is_sticker,
            is_static_sticker,
            is_ad,
        )

        if is_ad:
            new_count = await store.recent_ad_count(
                GROUP_CHAT_ID,
                user.id,
                AD_WINDOW_HOURS,
            )
            limit = await ad_limit(user.id, message)
            if not await store.is_verified(GROUP_CHAT_ID, user.id) and not is_top_girl(message):
                # The first unverified promotion is the one allowed slot; use it to push verification firmly.
                await send_temporary(
                    bot, GROUP_CHAT_ID,
                    f"🚨 {user.mention_html()}, ai folosit singura promovare disponibilă fără verificare. "
                    "Vrei să continui? Atunci dovedește că tu ești cea care postează. "
                    "Trimite ACUM în privat la @approape_ro un video în care spui numele tău și numele grupului. "
                    "Până atunci ai doar 1 promovare în 24h. A doua reclamă va fi ștearsă. Fără excepții.",
                    NOTICE_TTL_SECONDS, reply_to_message_id=message.message_id,
                )
            elif new_count >= limit:  # only the last allowed ad gets a reply
                oldest = await store.oldest_ad(GROUP_CHAT_ID, user.id, AD_WINDOW_HOURS)
                retry = oldest["created_at"] + timedelta(hours=AD_WINDOW_HOURS) if oldest else datetime.now(timezone.utc)
                await send_temporary(
                    bot, GROUP_CHAT_ID,
                    f"📣 {user.mention_html()}, ai folosit toate cele {limit} promovări disponibile în 24h. "
                    f"Vei putea publica din nou {friendly_when(retry, datetime.now(timezone.utc))}.\n\n"
                    "🔥 Nu depinde doar de Telegram! Creează-ți un profil gratuit pe www.approape.ro "
                    "și fii găsită și de clienți care caută direct pe site.\n"
                    "👉 Adaugă-ți profilul și datele de contact pentru a atrage clienți și în afara grupului approape.ro.",
                    NOTICE_TTL_SECONDS,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                        "🚀 Creează-ți cont pe approape.ro", url="https://approape.ro/"
                    )]]),
                    disable_web_page_preview=True,
                )

        await maybe_cleanup()


async def on_private_message(update, context):
    message, user, bot = update.effective_message, update.effective_user, context.bot
    if not SUPPORT_CHAT_ID:
        await message.reply_text("Momentan nu putem primi mesaje aici. Scrie-ne pe Telegram la @approape_ro.")
        return
    header = await bot.send_message(
        SUPPORT_CHAT_ID,
        f"📩 {user.full_name}" + (f" (@{user.username})" if user.username else "") + f" · id {user.id}\n"
        "Răspunde cu reply la mesajul de mai jos.",
    )
    copy = await bot.copy_message(SUPPORT_CHAT_ID, message.chat_id, message.message_id)
    await store.save_support_thread(header.message_id, user.id)
    await store.save_support_thread(copy.message_id, user.id)
    last = _support_ack_at.get(user.id, 0)
    if time.monotonic() - last > 1800:
        _support_ack_at[user.id] = time.monotonic()
        await message.reply_text("Am primit mesajul. Îți răspundem aici cât de repede putem.")


async def on_support_reply(update, context):
    message = update.effective_message
    if not message.reply_to_message:
        return
    user_id = await store.support_user_for(message.reply_to_message.message_id)
    if not user_id:
        return
    try:
        await context.bot.copy_message(user_id, message.chat_id, message.message_id)
    except Exception as exc:
        await message.reply_text(f"Nu am putut trimite răspunsul: {exc}")


async def post_profile(bot, kind, profile):
    caption = posts.profile_caption(kind, profile)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
        "Ia legătura cu ea 💬", url=posts.profile_url(profile)
    )]])
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(profile.photo)
            resp.raise_for_status()
        await bot.send_photo(GROUP_CHAT_ID, photo=resp.content, caption=caption, parse_mode="HTML", reply_markup=keyboard)
    except Exception:
        await bot.send_message(GROUP_CHAT_ID, caption, parse_mode="HTML", reply_markup=keyboard)


async def post_promo_page(bot, page):
    """Publish a landing-page promotion, using a local profile photo for city pages."""
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
        "Vezi fetele", url=f"{posts.SITE}{page.path}?{posts.TRACKING}"
    )]])
    caption = posts.promo_caption(page)
    if page.kind == "city" and page.photo:
        try:
            await bot.send_photo(
                GROUP_CHAT_ID, photo=page.photo, caption=caption,
                parse_mode="HTML", reply_markup=keyboard,
            )
            return
        except Exception as exc:
            log.warning("Could not send city promo photo for %s: %s", page.path, exc)
    await bot.send_message(
        GROUP_CHAT_ID, caption, parse_mode="HTML",
        reply_markup=keyboard, disable_web_page_preview=False,
    )

async def run_ad_reminders(bot):
    """Tell her she can post again once the ad limit that blocked her lifts."""
    rows = await store.ad_limit_users(GROUP_CHAT_ID, AD_REMINDER_EVERY_DAYS + 1)
    now = datetime.now(timezone.utc)
    for row in rows:
        user_id = row["user_id"]
        last_limit = await store.get_time(f"ad_limit:{GROUP_CHAT_ID}:{user_id}")
        if not last_limit:
            continue
        last_reminder = await store.get_time(f"ad_reminder:{GROUP_CHAT_ID}:{user_id}")
        # One reminder per block, and none if she already had one this week.
        if last_reminder and (last_reminder >= last_limit
                              or now - last_reminder < timedelta(days=AD_REMINDER_EVERY_DAYS)):
            continue
        refused = await store.get_time(f"ad_reminder_refused:{GROUP_CHAT_ID}:{user_id}")
        if refused and refused >= last_limit:
            continue  # Telegram refused this block's reminder; no retry until the next block
        if not await store.is_verified(GROUP_CHAT_ID, user_id):
            continue  # unverified members cannot advertise at all
        if await store.recent_ad_count(GROUP_CHAT_ID, user_id, AD_WINDOW_HOURS) >= await ad_limit(user_id):
            continue  # still blocked by the verified daily limit
        try:
            await send_ad_reminder(bot, user_id)
            await store.set_time(f"ad_reminder:{GROUP_CHAT_ID}:{user_id}", now)
        except Forbidden:
            # She never opened the bot privately (or blocked it): bots cannot start a chat.
            await store.set_time(f"ad_reminder_refused:{GROUP_CHAT_ID}:{user_id}", now)
            await store.log_event(GROUP_CHAT_ID, user_id, "reminder_refused", "nu a deschis botul în privat")
        except Exception as exc:
            log.info("Could not send ad reminder to %s: %s", user_id, exc)


async def run_tick(bot):
    async with _tick_lock:
        await run_ad_reminders(bot)
        now = datetime.now(timezone.utc)
        stats = await store.daily_post_stats(GROUP_CHAT_ID)
        profile_posts_today = stats["profiles"] or 0
        promo_posts_today = stats.get("promotions", 0) or 0
        posted_today = profile_posts_today + promo_posts_today
        confirmed_today = stats["contact_confirmed"] or 0
        next_at = await store.get_time("next_post_at")
        scheduled_at = posts.next_post_time(now, posted_today)
        if next_at is None:
            await store.set_time("next_post_at", scheduled_at)
            return
        # Reconcile stale timestamps from the previous schedule; new slots are exact :03.
        saved_local = next_at.astimezone(LOCAL_TZ)
        if next_at > scheduled_at and not posts.is_post_slot(saved_local):
            await store.set_time("next_post_at", scheduled_at)
            next_at = scheduled_at
        last = await store.last_post(GROUP_CHAT_ID)
        last_human_at = await store.get_time("last_human_at")
        if not posts.due(now, next_at, last and last["posted_at"], last_human_at):
            return
        if posted_today >= posts.POSTS_PER_DAY:
            await store.set_time("next_post_at", posts.next_post_time(now, posts.POSTS_PER_DAY))
            return

        scheduled_hour = next_at.astimezone(LOCAL_TZ).hour
        if scheduled_hour in posts.PROMO_POST_HOURS:
            if promo_posts_today >= posts.PROMO_POSTS_PER_DAY:
                await store.set_time("next_post_at", posts.next_post_time(
                    now + timedelta(minutes=21), posted_today + 1))
                return
            try:
                site_data = await posts.fetch_site_profiles(now)
                promo_pages = site_data[3] if len(site_data) > 3 else []
                recent_pages = await store.recent_post_refs(GROUP_CHAT_ID, 7)
                page = posts.pick_promo_page(promo_pages, recent_pages)
            except Exception as exc:
                log.warning("Could not build city/service promotions: %s", exc)
                return
            if not page:
                log.warning("No city/service page currently has more than 10 active listings")
                await store.set_time("next_post_at", now + timedelta(minutes=20))
                return
            await post_promo_page(bot, page)
            await store.record_post(GROUP_CHAT_ID, f"{page.kind}_promo", page.path, now)
            await store.set_time("next_post_at", posts.next_post_time(
                now + timedelta(minutes=21), posted_today + 1))
            return

        if profile_posts_today >= posts.PROFILE_POSTS_PER_DAY:
            await store.set_time("next_post_at", posts.next_post_time(
                now + timedelta(minutes=21), posted_today + 1))
            return
        try:
            recent = await store.recent_post_refs(GROUP_CHAT_ID, posts.PROFILE_REPEAT_DAYS)
            new, top, recommended = (await posts.fetch_site_profiles(now))[:3]
            kind, profile = posts.pick_profile(
                new, top, recommended, recent, now, require_whatsapp=confirmed_today < 1)
        except Exception as exc:
            log.warning("Could not read profiles from site: %s", exc)
            return
        if not profile:
            log.warning("No eligible %s profile available for today's Telegram spotlight",
                        "WhatsApp-confirmed" if confirmed_today < 1 else "fresh")
            await store.set_time("next_post_at", now + timedelta(minutes=20))
            return
        await post_profile(bot, kind, profile)
        post_kind = f"whatsapp_{kind}" if profile.whatsapp_confirmed else kind
        await store.record_post(GROUP_CHAT_ID, post_kind, profile.path, now)
        await store.set_time("next_post_at", posts.next_post_time(
            now + timedelta(minutes=21), posted_today + 1))


async def cmd_testpost(update, context):
    """Admin-only immediate spotlight test. Uses normal eligibility/contact rules and
    records the post so the daily cap and repeat protection remain accurate."""
    message, bot = update.effective_message, context.bot
    if update.effective_chat.id != GROUP_CHAT_ID or not await is_admin(
        bot, GROUP_CHAT_ID, update.effective_user.id
    ):
        return

    async with _tick_lock:
        now = datetime.now(timezone.utc)
        stats = await store.daily_post_stats(GROUP_CHAT_ID)
        profile_posts_today = stats["profiles"] or 0
        promo_posts_today = stats.get("promotions", 0) or 0
        posted_today = profile_posts_today + promo_posts_today
        confirmed_today = stats["contact_confirmed"] or 0

        if posted_today >= posts.POSTS_PER_DAY or profile_posts_today >= posts.PROFILE_POSTS_PER_DAY:
            await admin_reply(update, bot, "Nu am trimis testul: limita zilnică de 7 postări (6 profiluri și 1 pagină) este deja atinsă.")
            return

        try:
            recent = await store.recent_post_refs(GROUP_CHAT_ID, posts.PROFILE_REPEAT_DAYS)
            new, top, recommended = (await posts.fetch_site_profiles(now))[:3]
            kind, profile = posts.pick_profile(
                new, top, recommended, recent, now,
                require_whatsapp=confirmed_today < 1,
            )
            if not profile:
                await admin_reply(
                    update, bot,
                    "Nu am găsit acum un profil eligibil. Dacă este prima promovare a zilei, "
                    "este obligatoriu contactul WhatsApp confirmat."
                )
                return

            await post_profile(bot, kind, profile)
            post_kind = f"whatsapp_{kind}" if profile.whatsapp_confirmed else kind
            await store.record_post(GROUP_CHAT_ID, post_kind, profile.path, now)
            await store.set_time("next_post_at", posts.next_post_time(
                now + timedelta(minutes=21), posted_today + 1))
            await admin_reply(
                update, bot,
                f"✅ Promovarea de test a fost publicată în grup: "
                f"<a href=\"{html.escape(posts.SITE + profile.path, quote=True)}\">{html.escape(profile.name)}</a>. "
                f"Este înregistrată în limita zilnică ({posted_today + 1}/{posts.POSTS_PER_DAY})."
            )
        except Exception as exc:
            log.exception("Admin test spotlight failed")
            await admin_reply(update, bot, f"❌ Nu am putut publica testul: {html.escape(str(exc)[:300])}")

async def cmd_chatid(update, context):
    chat = update.effective_chat
    if chat.type != "private" and not await is_admin(context.bot, chat.id, update.effective_user.id):
        return
    await update.effective_message.reply_text(f"chat id: {chat.id}")


def target_user(message, args):
    replied = message.reply_to_message
    if replied and replied.from_user and not replied.from_user.is_bot and not replied.sender_chat:
        return replied.from_user.id, replied.from_user.mention_html()
    if args and args[0].lstrip("-").isdigit():
        return int(args[0]), f"id {args[0]}"
    return None, None


async def cmd_whitelist(update, context):
    message, bot = update.effective_message, context.bot
    if not await is_admin(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    user_id, name = target_user(message, context.args)
    adding = message.text.split()[0].split("@")[0].lower() == "/whitelist"
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj al persoanei sau scrie id-ul ei după comandă.")
        return
    if adding:
        await store.add_whitelist(GROUP_CHAT_ID, user_id, update.effective_user.id)
        await allow_posting(bot, GROUP_CHAT_ID, user_id)
        await store.log_event(GROUP_CHAT_ID, user_id, "whitelist", f"de {update.effective_user.id}")
        text = f"✅ {name} e pe lista albă: nicio regulă a botului nu i se mai aplică."
    elif await store.remove_whitelist(GROUP_CHAT_ID, user_id):
        await store.log_event(GROUP_CHAT_ID, user_id, "unwhitelist", f"de {update.effective_user.id}")
        text = f"{name} nu mai e pe lista albă: regulele obișnuite i se aplică din nou."
    else:
        text = f"{name} nu era pe lista albă."
    await admin_reply(update, bot, text)


async def cmd_mod(update, context):
    """Grant moderator permissions; only Telegram admins can manage the role."""
    message, bot = update.effective_message, context.bot
    actor_id = update.effective_user.id
    if not await is_admin(bot, GROUP_CHAT_ID, actor_id):
        return
    if context.args and context.args[0].startswith("@"):
        member = await store.member_by_username(GROUP_CHAT_ID, context.args[0][1:])
        user_id = member["user_id"] if member else None
        name = html.escape(context.args[0])
    else:
        user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj, scrie ID-ul sau @username după /mod.")
        return
    if await is_admin(bot, GROUP_CHAT_ID, user_id):
        await admin_reply(update, bot, f"{name} este deja admin Telegram.")
        return
    await store.add_moderator(GROUP_CHAT_ID, user_id, actor_id)
    await set_tag(bot, user_id, "Moderator")
    await store.log_event(GROUP_CHAT_ID, user_id, "moderator_add", f"de {actor_id}")
    await admin_reply(update, bot, f"✅ {name} are acum permisiuni de moderator și tagul implicit «Moderator».")


async def cmd_unmod(update, context):
    """Revoke moderator permissions and clear the moderator display tag."""
    message, bot = update.effective_message, context.bot
    actor_id = update.effective_user.id
    if not await is_admin(bot, GROUP_CHAT_ID, actor_id):
        return
    if context.args and context.args[0].startswith("@"):
        member = await store.member_by_username(GROUP_CHAT_ID, context.args[0][1:])
        user_id = member["user_id"] if member else None
        name = html.escape(context.args[0])
    else:
        user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj, scrie ID-ul sau @username după /unmod.")
        return
    if not await store.remove_moderator(GROUP_CHAT_ID, user_id):
        await admin_reply(update, bot, f"{name} nu este moderator.")
        return
    await set_tag(bot, user_id, "")
    await store.log_event(GROUP_CHAT_ID, user_id, "moderator_remove", f"de {actor_id}")
    await admin_reply(update, bot, f"Moderatorul {name} a fost eliminat; permisiunile au fost retrase.")


async def cmd_modtag(update, context):
    """Change only the visible tag; the moderator role remains untouched."""
    message, bot = update.effective_message, context.bot
    actor_id = update.effective_user.id
    if not await is_admin(bot, GROUP_CHAT_ID, actor_id):
        return
    user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la moderator sau folosește /modtag ID etichetă.")
        return
    if not await store.is_moderator(GROUP_CHAT_ID, user_id):
        await admin_reply(update, bot, f"{name} nu este moderator. Tagul nu acordă permisiuni.")
        return
    replied = bool(message.reply_to_message and message.reply_to_message.from_user
                   and message.reply_to_message.from_user.id == user_id)
    tag_parts = context.args if replied else context.args[1:]
    tag = " ".join(tag_parts).strip()
    if not tag:
        await admin_reply(update, bot, "Specifică tagul după /modtag (maximum 16 caractere) sau folosește /modtag ID etichetă.")
        return
    if len(tag) > 16 or any(ord(char) > 0xFFFF for char in tag):
        await admin_reply(update, bot, "Tagul Telegram trebuie să aibă maximum 16 caractere și fără emoji.")
        return
    if not await store.set_moderator_tag(GROUP_CHAT_ID, user_id, tag):
        await admin_reply(update, bot, f"Nu am putut salva tagul pentru {name}.")
        return
    await set_tag(bot, user_id, tag)
    await store.log_event(GROUP_CHAT_ID, user_id, "moderator_tag", f"{tag} · de {actor_id}")
    await admin_reply(update, bot, f"🏷 Tagul lui {name} este acum «{html.escape(tag)}». Permisiunile de moderator au rămas active.")


async def cmd_modlist(update, context):
    message, bot = update.effective_message, context.bot
    actor_id = update.effective_user.id
    if not await can_moderate(bot, GROUP_CHAT_ID, actor_id):
        return
    rows = await store.moderators(GROUP_CHAT_ID)
    if not rows:
        await admin_reply(update, bot, "Lista moderatorilor este goală.")
        return
    lines = ["🛡 Moderatori:"]
    for row in rows:
        try:
            member = await bot.get_chat_member(GROUP_CHAT_ID, row["user_id"])
            user = member.user
            display = html.escape(user.full_name)
            if user.username:
                display += f" (@{html.escape(user.username)})"
        except Exception:
            display = f"id {row['user_id']}"
        lines.append(f"• {display} — {html.escape(row['tag'])}")
    await admin_reply(update, bot, "\n".join(lines))


async def verify_targets(message, args):
    """/verifica's members: the one replied to, plus each id, @username or picked mention
    after the command. A @username is found only for members the bot has seen in the group;
    those it does not know are returned apart."""
    targets, unknown = {}, []
    user_id, name = target_user(message, [])
    if user_id is not None:
        targets[user_id] = name
    for entity in message.entities:
        if entity.type == MessageEntity.TEXT_MENTION and entity.user:
            targets[entity.user.id] = entity.user.mention_html()
    for arg in (a.strip(",;") for a in args):
        if arg.lstrip("-").isdigit():
            known = await store.get_member(GROUP_CHAT_ID, int(arg))
            targets[int(arg)] = html.escape(known["first_name"]) if known and known["first_name"] else f"id {arg}"
        elif arg.startswith("@") and len(arg) > 1:
            known = await store.member_by_username(GROUP_CHAT_ID, arg[1:])
            if known:
                targets[known["user_id"]] = html.escape(arg)
            else:
                unknown.append(html.escape(arg))
    return list(targets.items()), unknown


async def cmd_verify(update, context):
    """/verifica marks members after the admin has received their verification video.
    Verified members may post VERIFIED_AD_LIMIT ads per 24 hours; unverified members
    cannot post ads. /neverifica takes verification back. Both accept a reply or a list
    of @usernames, ids or mentions."""
    message, bot = update.effective_message, context.bot
    if not await is_admin(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    targets, unknown = await verify_targets(message, context.args)
    adding = message.text.split()[0].split("@")[0].lower() == "/verifica"
    missing = (f"\nNu le cunosc pe {', '.join(unknown)}: n-au scris încă în grup. "
               "Dă reply la un mesaj al ei sau folosește id-ul.") if unknown else ""
    if not targets:
        await admin_reply(update, bot, "Dă reply la un mesaj al ei cu /verifica, sau scrie după comandă "
                                       "@username-urile sau id-urile, separate prin spațiu." + missing)
        return
    names = ", ".join(name for _, name in targets)
    if adding:
        for user_id, _ in targets:
            await store.add_verified(GROUP_CHAT_ID, user_id, update.effective_user.id)
            await store.log_event(GROUP_CHAT_ID, user_id, "verify", f"de {update.effective_user.id}")
            await set_tag(bot, user_id, VERIFIED_TAG)
            await allow_posting(bot, GROUP_CHAT_ID, user_id)  # lifts the mute an unverified ad earned
        if update.effective_chat.type != "private" and not missing:
            try:
                await bot.delete_message(update.effective_chat.id, message.message_id)
            except Exception as exc:
                log.warning("Admin command not deleted from the group: %s", exc)
        verb = "a fost verificată" if len(targets) == 1 else "au fost verificate"
        site_push = (
            "🔥 Ai confirmat că poți promova în grup. Următorul pas: construiește-ți prezența pe approape.ro.\n\n"
            "Dacă nu ai încă profil, creează-l gratuit. Dacă ai deja unul, actualizează-l și adaugă Telegram-ul "
            "în Contul meu → Telegram. Nu te limita la grup: fă-te ușor de găsit.\n"
            "👉 https://approape.ro/"
        )
        site_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
            "🚀 Creează-ți profilul pe approape.ro", url="https://approape.ro/"
        )]])
        await bot.send_message(
            GROUP_CHAT_ID, f"🎥 {names} {verb}.\n\n{site_push}",
            parse_mode="HTML", reply_markup=site_keyboard, disable_web_page_preview=True,
        )
        for user_id, _ in targets:
            try:
                await bot.send_message(user_id, site_push, reply_markup=site_keyboard,
                                       disable_web_page_preview=True)
            except Forbidden:
                pass
            except Exception as exc:
                log.info("Could not send site-profile nudge to verified member %s: %s", user_id, exc)
        if update.effective_chat.type == "private":
            await message.reply_text(f"Gata, {names} {'poate' if len(targets) == 1 else 'pot'} posta "
                                     f"{VERIFIED_AD_LIMIT} promovări pe zi.{missing}", parse_mode="HTML")
        elif missing:
            await admin_reply(update, bot, missing.strip())
        return
    lines = []
    for user_id, name in targets:
        if await store.remove_verified(GROUP_CHAT_ID, user_id):
            await store.log_event(GROUP_CHAT_ID, user_id, "unverify", f"de {update.effective_user.id}")
            await set_tag(bot, user_id, UNVERIFIED_TAG)
            lines.append(f"{name} nu mai e verificată: poate posta 1 promovare în 24h până la verificare.")
        else:
            lines.append(f"{name} nu era verificată.")
    await admin_reply(update, bot, "\n".join(lines) + missing)


async def cmd_mark_ad(update, context):
    """/promovare (or /reclama), as a reply: a message the rules missed is an ad. It counts toward her daily
    limit as if the bot had caught it, so with no ads left it is deleted with the limit note.
    The bot learns from it for good: a similar text from anyone is an ad from then on, and
    words after the command (comma-separated, with or without a reply) become keywords."""
    message, bot = update.effective_message, context.bot
    admin_id = update.effective_user.id
    if not await is_admin(bot, GROUP_CHAT_ID, admin_id):
        return
    keywords = [k for k in (compact_text(p) for p in " ".join(context.args).split(","))
                if len(k) >= MIN_KEYWORD_LENGTH]
    for keyword in keywords:
        await store.add_ad_keyword(GROUP_CHAT_ID, keyword, admin_id)
    learned_words = f"\nCuvinte noi de promovare: {', '.join(keywords)}." if keywords else ""
    ad = message.reply_to_message
    if not ad or not ad.from_user or ad.from_user.is_bot or ad.sender_chat:
        await admin_reply(update, bot, learned_words.strip() if keywords else
                          "Dă reply cu /promovare la mesajul care e promovare, sau scrie după comandă "
                          "cuvintele de promovare, separate prin virgulă.")
        return
    ad_text = normalize_text(ad.text or ad.caption or "")
    if len(ad_text) >= MIN_TEXT_LENGTH_EXACT:
        await store.add_learned_ad(GROUP_CHAT_ID, ad_text, admin_id)
        learned_words += "\nAm învățat textul: mesajele asemănătoare, de la oricine, sunt promovări de acum."
    user, name = ad.from_user, ad.from_user.mention_html()
    if (await is_admin(bot, GROUP_CHAT_ID, user.id) or await store.is_whitelisted(GROUP_CHAT_ID, user.id)
            or is_top_girl(ad)):
        await admin_reply(update, bot, f"{name} e admin, pe lista albă sau Top Girl: limita de promovări nu i se aplică."
                          + learned_words)
        return
    async with _moderation_locks[user.id]:
        await tag_advertiser(bot, ad)
        saved = await store.find_message(GROUP_CHAT_ID, ad.message_id)
        if saved and saved["is_ad"]:
            text = "Mesajul era deja numărat ca promovare."
        elif not await handle_ad(bot, ad):
            if not await store.is_verified(GROUP_CHAT_ID, user.id):
                muted = " și are mute" if is_tagged_unverified(ad) else ""
                text = f"{name} nu este verificată: promovarea a fost ștearsă{muted}."
            else:
                text = f"{name} a atins limita de promovări pe zi: mesajul a fost șters."
        else:
            if saved:
                await store.mark_ads([saved["id"]])
            else:
                await store.save_message(GROUP_CHAT_ID, user.id, ad.message_id, fingerprint_of(ad), False, is_ad=True)
            await store.log_event(GROUP_CHAT_ID, user.id, "ad_marked", f"de {update.effective_user.id}", ad.message_id)
            count = await store.recent_ad_count(GROUP_CHAT_ID, user.id, AD_WINDOW_HOURS)
            text = f"📣 Numărat ca promovare: {name} a folosit {count}/{await ad_limit(user.id)} promovări în ultimele 24h."
    await admin_reply(update, bot, text + learned_words)


async def cmd_unmark_ad(update, context):
    """/nupromovare (or /nureclama) undoes what /promovare taught: as a reply, the learned texts like that message
    are forgotten and it no longer counts as her ad; with words, those keywords are removed;
    alone, it lists what the bot learned."""
    message, bot = update.effective_message, context.bot
    if not await is_admin(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    lines = []
    for keyword in (compact_text(p) for p in " ".join(context.args).split(",")):
        if keyword:
            removed = await store.remove_ad_keyword(GROUP_CHAT_ID, keyword)
            lines.append(f"Cuvânt șters: {keyword}." if removed else f"„{keyword}” nu era printre cuvinte.")
    replied = message.reply_to_message
    if replied and replied.from_user and not replied.from_user.is_bot:
        replied_text = normalize_text(replied.text or replied.caption or "")
        forgotten = [t for t in await store.learned_ads(GROUP_CHAT_ID) if same_ad_text(replied_text, t)]
        await store.remove_learned_ads(GROUP_CHAT_ID, forgotten)
        await store.unmark_ad(GROUP_CHAT_ID, replied.message_id)
        lines.append(f"Texte uitate: {len(forgotten)}. Mesajul nu mai e numărat ca promovare.")
    if not lines:
        keywords = await store.ad_keywords(GROUP_CHAT_ID)
        learned = await store.learned_ads(GROUP_CHAT_ID)
        lines.append("Cuvinte învățate: " + (html.escape(", ".join(keywords)) if keywords else "niciunul"))
        lines.append(f"Texte învățate: {len(learned)}")
        lines += [f"• {html.escape(t[:60])}" for t in learned[:20]]
        lines.append("\nDă reply cu /nupromovare la un mesaj ca să uit textul lui, "
                     "sau scrie /nupromovare cuvânt1, cuvânt2.")
    await admin_reply(update, bot, "\n".join(lines))


async def cmd_ban(update, context):
    """/ban (reply or id) removes her from the group for good and deletes her messages:
    Telegram's revoke_messages, plus the ones the bot has on record (the last 24h)."""
    message, bot = update.effective_message, context.bot
    if not await can_moderate(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj al persoanei cu /ban, sau scrie id-ul ei după comandă.")
        return
    if await is_admin(bot, GROUP_CHAT_ID, user_id) or (await store.is_moderator(GROUP_CHAT_ID, user_id) and not await is_admin(bot, GROUP_CHAT_ID, update.effective_user.id)):
        await admin_reply(update, bot, f"{name} are un rol privilegiat: nu poate fi banat de un moderator.")
        return
    replied = message.reply_to_message.message_id if message.reply_to_message else None
    error = await ban_member(bot, user_id, replied, f"de {update.effective_user.id}")
    if error:
        await admin_reply(update, bot, f"Telegram nu m-a lăsat să o banez pe {name} ({html.escape(error)}). "
                                       "Verifică dacă botul e admin cu dreptul „Ban users”.")
        return
    await admin_reply(update, bot, f"🚫 {name} a fost banată, iar mesajele ei din grup au fost șterse.")


async def cmd_prefixed_moderation(update, context):
    """Handle commands addressed to the bot as '@botusername /mute @username'.

    The Telegram sender, not the textual bot mention, is always the actor.
    """
    message = update.effective_message
    if not message or not message.text or not update.effective_user:
        return
    parts = message.text.strip().split()
    if len(parts) < 3 or not parts[0].startswith("@"):
        return
    bot_username = (await context.bot.get_me()).username
    if parts[0][1:].casefold() != (bot_username or "").casefold():
        return
    command = parts[1].split("@")[0].casefold()
    if command not in ("/mute", "/ban", "/unlock", "/mod", "/unmod"):
        return
    target = parts[2].strip().rstrip(",;")
    if not target.startswith("@") or len(target) < 2:
        await admin_reply(update, context.bot, "Format: @botusername /mute @username")
        return
    member = await store.member_by_username(GROUP_CHAT_ID, target[1:])
    if not member:
        await admin_reply(update, context.bot, f"Nu găsesc {html.escape(target)}. Persoana trebuie să fi scris cel puțin o dată în grup sau folosește comanda cu ID-ul ei.")
        return
    proxy = SimpleNamespace(bot=context.bot, args=[str(member["user_id"])])
    if command == "/mute":
        await cmd_mute(update, proxy)
    elif command == "/mod":
        await cmd_mod(update, proxy)
    elif command == "/unmod":
        await cmd_unmod(update, proxy)
    elif command == "/ban":
        await cmd_ban(update, proxy)
    else:
        await cmd_unlock(update, proxy)


async def ban_member(bot, user_id, message_id, reason):
    """Bans her for good and deletes her messages: Telegram's revoke_messages, plus the ones
    the bot has on record (the last 24h) and `message_id`. Returns Telegram's refusal, or None."""
    try:
        await bot.ban_chat_member(GROUP_CHAT_ID, user_id, revoke_messages=True)
    except Exception as exc:
        log.warning("Ban of %s refused: %s", user_id, exc)
        return str(exc)
    ids = set(await store.message_ids(GROUP_CHAT_ID, user_id))
    if message_id:
        ids.add(message_id)
    ids = sorted(ids)
    for start in range(0, len(ids), 100):  # Telegram takes at most 100 per call
        try:
            await bot.delete_messages(GROUP_CHAT_ID, ids[start:start + 100])
        except Exception as exc:
            log.warning("Messages of banned %s not deleted: %s", user_id, exc)
    await store.log_event(GROUP_CHAT_ID, user_id, "ban", reason, message_id)
    return None


async def alert_support(bot, text):
    if not SUPPORT_CHAT_ID:
        return
    try:
        await bot.send_message(SUPPORT_CHAT_ID, text, parse_mode="HTML")
    except Exception as exc:
        log.warning("Support alert not sent: %s", exc)


async def admin_reply(update, bot, text):
    """Answer an admin command without the group seeing it: in the group the command is
    deleted and the answer goes to her privately. Telegram lets a bot write first only to
    someone who opened it once, so without that the 60s group notice is the fallback."""
    if update.effective_chat.type == "private":
        await update.effective_message.reply_text(text, parse_mode="HTML")
        return
    try:
        await bot.delete_message(update.effective_chat.id, update.effective_message.message_id)
    except Exception as exc:
        log.warning("Admin command not deleted from the group: %s", exc)
    try:
        await bot.send_message(update.effective_user.id, text, parse_mode="HTML")
    except Exception as exc:
        log.info("Admin answer not delivered privately (%s), posting it in the group", exc)
        await send_temporary(bot, GROUP_CHAT_ID, text, NOTICE_TTL_SECONDS)


EVENT_LABELS = {
    "delete": "șters", "warn": "avertisment", "mute": "mute", "unlock": "deblocat",
    "whitelist": "pus pe lista albă", "unwhitelist": "scos de pe lista albă",
    "reminder_refused": "reminder netrimis",
    "verify": "verificată", "unverify": "scoasă de la verificate",
    "delete_failed": "NEȘTERS", "ad_marked": "marcat promovare de admin", "ban": "banată",
    "moderator_add": "promovat moderator", "moderator_remove": "revocat moderator",
    "moderator_tag": "tag moderator schimbat",
}
UNMUTE_RE = r"(?i)^\s*/?unmute\s+@?(\w+)\s*$"
NEXT_ACTION_LABELS = {"delete": "ștergere", "warn": "avertisment", "mute": f"mute {MUTE_MINUTES} min"}


def local_when(at, now):
    """'azi la 19:43', 'mâine la 09:10' or '08.10 la 19:43', in Bucharest time."""
    at, today = at.astimezone(LOCAL_TZ), now.astimezone(LOCAL_TZ).date()
    if at.date() == today:
        day = "azi"
    elif at.date() == today + timedelta(days=1):
        day = "mâine"
    else:
        day = at.strftime("%d.%m")
    return f"{day} la {at.strftime('%H:%M')}"


def friendly_when(at, now):
    """'diseară după 19:43', 'mâine dimineață după 09:10', in Bucharest time. The ad
    window is 24h, so the moment is always today or tomorrow."""
    at = at.astimezone(LOCAL_TZ)
    today = at.date() == now.astimezone(LOCAL_TZ).date()
    if at.hour < 5:
        part = "la noapte"
    elif at.hour < 12:
        part = "azi dimineață" if today else "mâine dimineață"
    elif at.hour >= 17:
        part = "diseară" if today else "mâine seară"
    else:
        part = "azi" if today else "mâine"
    return f"{part} după {at.strftime('%H:%M')}"


async def posting_status(bot, user_id, member, ads, now):
    """One line saying whether she can post right now, and if not why and until when."""
    if await is_admin(bot, GROUP_CHAT_ID, user_id):
        return "👑 Admin: poate posta oricând."
    if await store.is_whitelisted(GROUP_CHAT_ID, user_id):
        return "⭐ Pe lista albă: poate posta, nicio regulă nu i se aplică."
    if member is None:
        return "❔ Nu știu dacă e în grup."
    if member.status == "left":
        return "🚪 A ieșit din grup."
    if member.status == "kicked":
        return "🚫 Scoasă din grup (ban)."
    if member.status == "restricted" and not getattr(member, "can_send_messages", True):
        until = getattr(member, "until_date", None)
        return f"🔇 Mute până {local_when(until, now)}." if until else "🔇 Nu poate scrie (restricționată fără termen)."
    if ads >= await ad_limit(user_id):
        oldest = await store.oldest_ad(GROUP_CHAT_ID, user_id, AD_WINDOW_HOURS)
        when = local_when(oldest["created_at"] + timedelta(hours=AD_WINDOW_HOURS), now) if oldest else "în curând"
        return f"⛔ Limita de {await ad_limit(user_id)} promovări/24h este atinsă: mesaje normale da, promovări din nou {when}."
    return "✅ Poate posta acum."


async def cmd_info(update, context):
    message, bot = update.effective_message, context.bot
    if not await is_admin(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj al persoanei cu /info, sau scrie id-ul ei după comandă.")
        return
    now = datetime.now(timezone.utc)
    try:
        member = await bot.get_chat_member(GROUP_CHAT_ID, user_id)
    except Exception:
        member = None
    known = await store.get_member(GROUP_CHAT_ID, user_id)
    if name.startswith("id ") and known:
        name = html.escape(known["first_name"] or "")
    if known and known["username"]:
        name += f" @{html.escape(known['username'])}"
    ads = await store.recent_ad_count(GROUP_CHAT_ID, user_id, AD_WINDOW_HOURS)
    static = await store.recent_sticker_count(GROUP_CHAT_ID, user_id, STICKER_WINDOW_HOURS, static=True)
    animated = await store.recent_sticker_count(GROUP_CHAT_ID, user_id, STICKER_WINDOW_HOURS, static=False)
    violations = await store.violation_count(GROUP_CHAT_ID, user_id, VIOLATION_WINDOW_HOURS)
    next_action = NEXT_ACTION_LABELS[violation_action(violations + 1)]
    invites = await store.invite_count(GROUP_CHAT_ID, user_id)

    lines = [f"ℹ️ {name} · id {user_id}", await posting_status(bot, user_id, member, ads, now), ""]
    if await store.is_verified(GROUP_CHAT_ID, user_id):
        lines.append(f"🎥 Verificată: {VERIFIED_AD_LIMIT} promovări în 24h")
        lines.append(f"📣 Promovări ({AD_WINDOW_HOURS}h): {ads}/{VERIFIED_AD_LIMIT}")
    else:
        lines.append(f"📣 Neverificată: {AD_LIMIT} promovare în 24h")
        lines.append(f"Promovări ({AD_WINDOW_HOURS}h): {ads}/{AD_LIMIT}")
    lines.append(f"🎨 Stickere ({STICKER_WINDOW_HOURS}h): statice {static}/{STICKERS_PER_DAY} · "
                 f"animate {animated}/{STICKERS_PER_DAY}")
    lines.append(f"⚠️ Abateri ({VIOLATION_WINDOW_HOURS:g}h): {violations} → următoarea: {next_action}")
    joined = f" · în grup din {known['first_seen'].astimezone(LOCAL_TZ):%d.%m}" if known else ""
    lines.append(f"👥 A adus: {invites}{joined}")
    reminder = await store.get_time(f"ad_reminder:{GROUP_CHAT_ID}:{user_id}")
    if reminder:
        lines.append(f"🔔 Reminder „poți posta”: trimis {local_when(reminder, now)}")

    events = await store.recent_events(GROUP_CHAT_ID, user_id, 5)
    if events:
        lines += ["", "Ultimele acțiuni:"]
        for event in events:
            label = EVENT_LABELS.get(event["event_type"], event["event_type"])
            reason = (event["reason"] or "").split(";")[0]
            lines.append(f"• {event['created_at'].astimezone(LOCAL_TZ):%d.%m %H:%M} {label}"
                         + (f": {html.escape(reason)}" if reason else ""))
    await admin_reply(update, bot, "\n".join(lines))


async def cmd_unlock(update, context):
    message, bot = update.effective_message, context.bot
    if not await can_moderate(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj al persoanei cu /unlock, sau scrie id-ul ei după comandă.")
        return
    if not await store.get_member(GROUP_CHAT_ID, user_id):
        try:
            tg_user = (await bot.get_chat_member(GROUP_CHAT_ID, user_id)).user
        except Exception:
            await admin_reply(update, bot, f"Nu găsesc {name} în grup.")
            return
        await store.add_member(GROUP_CHAT_ID, tg_user, legacy=True)
    await store.set_unlocked(GROUP_CHAT_ID, user_id)
    await allow_posting(bot, GROUP_CHAT_ID, user_id)
    await store.log_event(GROUP_CHAT_ID, user_id, "unlock", f"manual, de {update.effective_user.id}")
    await admin_reply(update, bot, f"✅ {name} poate posta din nou (mute ridicat). Regulile i se aplică în continuare.")


async def cmd_mute(update, context):
    """/mute, or just "mute", as a reply to her message (or /mute <id>): read-only until an
    admin lifts it."""
    message, bot = update.effective_message, context.bot
    if not await can_moderate(bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    user_id, name = target_user(message, context.args)
    if user_id is None:
        await admin_reply(update, bot, "Dă reply la un mesaj al persoanei cu mute, sau scrie id-ul ei după /mute.")
        return
    if await is_admin(bot, GROUP_CHAT_ID, user_id) or (await store.is_moderator(GROUP_CHAT_ID, user_id) and not await is_admin(bot, GROUP_CHAT_ID, update.effective_user.id)):
        await admin_reply(update, bot, f"{name} are un rol privilegiat: nu poate primi mute de la un moderator.")
        return
    if await mute_member(bot, user_id, f"manual, de {update.effective_user.id}"):
        text = f"🔇 {name} are mute până o deblochezi: scrie botului în privat „unmute @username”."
    else:
        text = f"Nu am putut da mute lui {name}: Telegram a refuzat (botul are dreptul „Restrict members”?)."
    await admin_reply(update, bot, text)


async def cmd_unmute(update, context):
    """`unmute @username` (or an id), written to the bot in private. The @username is found
    only for members the bot has seen in the group. Anyone who is not an admin is writing to
    the help desk like everybody else."""
    message, bot = update.effective_message, context.bot
    if not await can_moderate(bot, GROUP_CHAT_ID, update.effective_user.id):
        await on_private_message(update, context)
        return
    target = context.matches[0].group(1)
    member = (await store.get_member(GROUP_CHAT_ID, int(target)) if target.isdigit()
              else await store.member_by_username(GROUP_CHAT_ID, target))
    if not member:
        await message.reply_text(f"Nu o cunosc pe {target}: n-a scris încă în grup. "
                                 "Încearcă cu id-ul ei sau dă /unlock ca reply în grup.")
        return
    await store.set_unlocked(GROUP_CHAT_ID, member["user_id"])
    await allow_posting(bot, GROUP_CHAT_ID, member["user_id"])
    await store.log_event(GROUP_CHAT_ID, member["user_id"], "unlock", f"unmute, de {update.effective_user.id}")
    await message.reply_text(f"✅ {target} poate posta din nou (mute ridicat). Regulile i se aplică în continuare.")


async def cmd_stats(update, context):
    if not await is_admin(context.bot, GROUP_CHAT_ID, update.effective_user.id):
        return
    s = await store.stats(GROUP_CHAT_ID)
    await admin_reply(
        update, context.bot,
        f"📊 Membri urmăriți: {s['members']} (activi cu mesaje în 7 zile: {s['active_posters_7d']})\n"
        f"Verificate: {s['verified']} · Invitații: {s['invites']}\n"
        f"Promovări în 24h: {s['promotions_24h']}\n"
        f"Mesaje șterse (7 zile): {s['deleted_7d']} · Abateri (7 zile): {s['violations_7d']}\n"
        f"Spotlight-uri publicate (7 zile): {s['spotlights_7d']}"
    )


def build_application():
    telegram_request = HTTPXRequest(
        connection_pool_size=16,
        connect_timeout=10.0,
        read_timeout=20.0,
        write_timeout=20.0,
        pool_timeout=10.0,
    )
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .updater(None)
        .request(telegram_request)
        .build()
    )
    private = filters.ChatType.PRIVATE
    group = filters.Chat(GROUP_CHAT_ID) if GROUP_CHAT_ID else filters.ChatType.GROUPS
    application.add_handler(CommandHandler("chatid", cmd_chatid))
    application.add_handler(CommandHandler("stats", cmd_stats, filters=group))
    application.add_handler(CommandHandler("testpost", cmd_testpost, filters=group))
    application.add_handler(CommandHandler(["whitelist", "unwhitelist"], cmd_whitelist, filters=group))
    application.add_handler(CommandHandler("mod", cmd_mod, filters=group | private))
    application.add_handler(CommandHandler("unmod", cmd_unmod, filters=group | private))
    application.add_handler(CommandHandler("modtag", cmd_modtag, filters=group | private))
    application.add_handler(CommandHandler("modlist", cmd_modlist, filters=group | private))
    application.add_handler(CommandHandler("info", cmd_info, filters=group | private))
    application.add_handler(CommandHandler(["verifica", "neverifica"], cmd_verify, filters=group | private))
    application.add_handler(CommandHandler("unlock", cmd_unlock, filters=group | private))
    application.add_handler(CommandHandler("mute", cmd_mute, filters=group))
    application.add_handler(MessageHandler(group & filters.Regex(r"(?i)^@\w+\s+/(?:mute|ban|unlock|mod|unmod)\b"), cmd_prefixed_moderation))
    application.add_handler(MessageHandler(group & filters.REPLY & filters.Regex(r"(?i)^\s*mute\s*$"), cmd_mute))
    application.add_handler(CommandHandler(["promovare", "reclama"], cmd_mark_ad, filters=group))
    application.add_handler(CommandHandler(["nupromovare", "nureclama"], cmd_unmark_ad, filters=group | private))
    application.add_handler(CommandHandler("ban", cmd_ban, filters=group | private))
    application.add_handler(CommandHandler("start", cmd_start, filters=private))
    application.add_handler(CommandHandler("profil", cmd_profil, filters=private))
    application.add_handler(CallbackQueryHandler(on_ad_reminder, pattern=r"^adreminder:"))
    application.add_handler(CallbackQueryHandler(on_menu, pattern=r"^menu:"))
    application.add_handler(CommandHandler(["invite", "status"], invite_status, filters=private))
    application.add_handler(CommandHandler(["invite", "status"], cmd_group_redirect, filters=group))
    if SUPPORT_CHAT_ID:
        support = filters.Chat(SUPPORT_CHAT_ID)
        application.add_handler(MessageHandler(support & ~filters.COMMAND, on_support_reply))
    application.add_handler(MessageHandler(private & filters.Regex(UNMUTE_RE), cmd_unmute))
    application.add_handler(MessageHandler(private & ~filters.COMMAND, on_private_message))
    application.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(MessageHandler(group & ~filters.StatusUpdate.ALL, on_group_message), group=1)
    return application


app = FastAPI()
tg_app = None


@app.get("/")
async def health():
    return {"ok": True, "service": "telegram-group-bot", "commit": os.environ.get("RENDER_GIT_COMMIT", "")[:7]}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(received, WEBHOOK_SECRET):
        return Response(status_code=403)
    update = Update.de_json(await request.json(), tg_app.bot)
    await tg_app.process_update(update)
    return {"ok": True}


@app.api_route("/tick", methods=["GET", "POST"])
async def tick(request: Request):
    received = request.headers.get("X-Tick-Secret", "")
    if not TICK_SECRET or not GROUP_CHAT_ID or not hmac.compare_digest(received, TICK_SECRET):
        return Response(status_code=403)
    try:
        await run_tick(tg_app.bot)
    except Exception:
        log.exception("Scheduled task failed")
    return {"ok": True}


async def check_bot_delete_permission(bot):
    """Log the bot's actual Telegram admin status and message-deletion permission."""
    if not GROUP_CHAT_ID:
        log.warning("Cannot check Telegram delete permission: GROUP_CHAT_ID is not configured")
        return
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(GROUP_CHAT_ID, me.id)
        status = member.status
        can_delete = status in ADMIN_STATUSES and bool(
            getattr(member, "can_delete_messages", False)
        )
        log.info(
            "Telegram bot permissions: bot_id=%s status=%s can_delete_messages=%s",
            me.id, status, can_delete,
        )
        if not can_delete:
            log.error(
                "BOT CANNOT DELETE GROUP MESSAGES: promote it to administrator "
                "and enable 'Delete messages'."
            )
    except Exception:
        log.exception("Could not verify the bot's Telegram delete permission")


async def main():
    global store, tg_app
    if not DATABASE_URL or len(WEBHOOK_SECRET) < 16:
        raise SystemExit("DATABASE_URL and WEBHOOK_SECRET (min. 16 caractere) sunt obligatorii.")
    store = Store(DATABASE_URL)
    await store.open()
    tg_app = build_application()
    await tg_app.initialize()
    await check_bot_delete_permission(tg_app.bot)
    await tg_app.start()
    if GROUP_CHAT_ID:
        spawn(lift_invite_locks(tg_app.bot))
    if WEBHOOK_URL:
        await tg_app.bot.set_webhook(
            url=f"{WEBHOOK_URL}/telegram/webhook",
            secret_token=WEBHOOK_SECRET,
            allowed_updates=["message", "chat_member", "callback_query"],
        )
        log.info("Webhook set")
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info"))
    try:
        await server.serve()
    finally:
        await tg_app.stop()
        await tg_app.shutdown()
        await store.close()


if __name__ == "__main__":
    asyncio.run(main())