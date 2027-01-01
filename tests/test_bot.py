"""Handler tests against a real Postgres. Telegram is faked.

    TEST_DATABASE_URL=postgresql://... pytest
"""
import asyncio
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update

import bot
from db import Store

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")

G = bot.GROUP_CHAT_ID
S = bot.SUPPORT_CHAT_ID
ADMIN_ID = 1
BOT_USER = {"id": 999, "is_bot": True, "first_name": "Bot", "username": "approape_bot"}


def user(uid, is_bot=False, username=None):
    data = {"id": uid, "is_bot": is_bot, "first_name": f"U{uid}"}
    if username:
        data["username"] = username
    return data


class FakeBot:
    def __init__(self):
        self.username = "approape_bot"
        self.links = 0
        self.restrict_chat_member = AsyncMock()
        self.delete_message = AsyncMock()
        self.delete_messages = AsyncMock()
        self.ban_chat_member = AsyncMock()
        self.do_api_request = AsyncMock(return_value=True)
        self.send_message = AsyncMock(return_value=SimpleNamespace(message_id=500))
        self.copy_message = AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(message_id=501))
        self.get_chat = AsyncMock(return_value=SimpleNamespace(permissions=None))
        self.get_chat_administrators = AsyncMock(
            return_value=[SimpleNamespace(user=SimpleNamespace(id=ADMIN_ID))])
        self.get_chat_member = AsyncMock(side_effect=lambda chat_id, uid: SimpleNamespace(
            status="member", user=SimpleNamespace(id=uid, username=None, first_name=f"U{uid}", is_bot=False)))
        self.answer_callback_query = AsyncMock()
        self.send_photo = AsyncMock()
        self.send_poll = AsyncMock()

    async def create_chat_invite_link(self, chat_id, name):
        self.links += 1
        return SimpleNamespace(invite_link=f"https://t.me/+link{self.links}")

    def posting_unlocked(self, uid):
        return any(c.args[1] == uid and c.args[2] is bot.FALLBACK_POSTING
                   for c in self.restrict_chat_member.call_args_list)


@pytest.fixture
def run():
    loop = asyncio.new_event_loop()
    yield loop.run_until_complete
    loop.close()


@pytest.fixture
def env(run, monkeypatch):
    store = Store(DSN)
    run(store.open())
    run(store._execute("TRUNCATE members, invite_links, invites, messages, violations, support_threads, moderation_events, bot_posts, bot_state, whitelist, verified, learned_ads, ad_keywords"))
    bot.store = store
    bot._admin_cache.clear()
    bot._permissions_cache.clear()
    bot._support_ack_at.clear()
    # Each test has its own event loop; discard locks created by the previous loop.
    bot._moderation_locks.clear()
    bot._tick_lock = asyncio.Lock()
    bot._delete_refusal_reported = False
    fake = FakeBot()
    yield SimpleNamespace(bot=fake, store=store, ctx=SimpleNamespace(bot=fake, args=[]))
    run(asyncio.sleep(0))
    run(store.close())


def join(env, run, uid, link=None, old="left", new="member", is_bot=False, by=None, username=None):
    """`by`: the member who added her by hand (Telegram reports the adder as `from`)."""
    data = {
        "update_id": 1,
        "chat_member": {
            "chat": {"id": G, "type": "supergroup", "title": "g"},
            "from": user(by or uid), "date": 0,
            "old_chat_member": {"status": old, "user": user(uid, is_bot, username)},
            "new_chat_member": {"status": new, "user": user(uid, is_bot, username)},
        },
    }
    if link:
        data["chat_member"]["invite_link"] = {
            "invite_link": link, "creator": BOT_USER, "creates_join_request": False,
            "is_primary": False, "is_revoked": False}
    run(bot.on_chat_member(Update.de_json(data, None), env.ctx))


def message(env, run, uid, text=None, chat=G, mid=10, username=None, **extra):
    msg = {"message_id": mid, "date": 0, "from": user(uid, username=username),
           "chat": {"id": chat, "type": "supergroup" if chat == G else "private"}, **extra}
    if text is not None:
        msg["text"] = text
    upd = Update.de_json({"update_id": 2, "message": msg}, None)
    handler = bot.on_group_message if chat == G else bot.on_private_message
    run(handler(upd, env.ctx))
    return upd


def posting_member(env, run, uid):
    """A member who has joined and can post normal messages."""
    run(env.store.add_member(G, SimpleNamespace(id=uid, username=None, first_name=f"U{uid}"), unlocked=True))


def verified_member(env, run, uid):
    """A member who has sent a verification video and may post up to three ads a day."""
    posting_member(env, run, uid)
    run(env.store.add_verified(G, uid, ADMIN_ID))


def gif_update(uid, mid, unique_id):
    gif = {"file_id": unique_id, "file_unique_id": unique_id, "width": 1, "height": 1, "duration": 1}
    return Update.de_json({"update_id": mid, "message": {
        "message_id": mid, "date": 0, "from": user(uid), "chat": {"id": G, "type": "supergroup"},
        "animation": gif, "document": {"file_id": unique_id, "file_unique_id": unique_id}}}, None)


def private_command(env, run, uid, text, username=None):
    upd = Update.de_json({"update_id": 3, "message": {
        "message_id": 1, "date": 0, "from": user(uid, username=username), "text": text,
        "chat": {"id": uid, "type": "private"}}}, env.bot)
    return upd




def events(env, run, uid):
    rows = run(env.store._all(
        "SELECT event_type FROM moderation_events WHERE user_id=%s ORDER BY id", (uid,)))
    return [r["event_type"] for r in rows]


def test_one_link_per_person(env, run):
    for _ in range(2):
        run(bot.invite_status(private_command(env, run, 50, "/invite"), env.ctx))
    assert env.bot.links == 1


def test_rejoin_self_invite_and_bots_earn_nothing(env, run):
    join(env, run, 50)
    run(bot.invite_status(private_command(env, run, 50, "/invite"), env.ctx))
    link = run(env.store.get_invite_link(G, 50))
    join(env, run, 50, link=link)               # self, as a rejoin
    join(env, run, 70, link=link, is_bot=True)  # a bot
    join(env, run, 71)                          # 71 joins on their own...
    join(env, run, 71, link=link)               # ...then leaves and comes back through her link
    assert run(env.store.invite_count(G, 50)) == 0


def test_members_added_by_hand_count_for_whoever_added_them(env, run):
    for invited in (120, 121, 122):
        join(env, run, invited, by=110)
    assert run(env.store.invite_count(G, 110)) == 3
    env.bot.restrict_chat_member.assert_not_awaited()


def test_someone_added_by_hand_counts_once_for_whoever_brought_her_first(env, run):
    join(env, run, 120, by=110)
    join(env, run, 120, old="left", by=111)  # leaves, another member adds her again
    assert run(env.store.invite_count(G, 110)) == 1
    assert run(env.store.invite_count(G, 111)) == 0










def test_new_member_can_post_without_invites(env, run):
    join(env, run, 80)
    env.bot.restrict_chat_member.assert_not_awaited()
    env.bot.send_message.assert_not_awaited()  # no welcome asking for invites
    message(env, run, 80, "salut")
    env.bot.delete_message.assert_not_awaited()


def test_joining_through_her_link_still_credits_her(env, run):
    run(bot.invite_status(private_command(env, run, 50, "/invite"), env.ctx))
    link = run(env.store.get_invite_link(G, 50))
    assert link in env.bot.send_message.call_args.kwargs["text"]
    join(env, run, 61, link=link)
    assert run(env.store.invite_count(G, 50)) == 1
    assert "Ai adus: 0" in env.bot.send_message.call_args.kwargs["text"]


def test_member_from_before_the_bot_can_post(env, run):
    message(env, run, 90, "Bună tuturor, sunt aici de mult timp")
    env.bot.delete_message.assert_not_awaited()
    env.bot.restrict_chat_member.assert_not_awaited()


def test_members_the_old_invite_rule_locked_are_lifted_once(env, run):
    run(env.store.add_member(G, SimpleNamespace(id=90, username=None, first_name="U90"), legacy=True))
    posting_member(env, run, 91)
    run(bot.lift_invite_locks(env.bot))
    assert env.bot.posting_unlocked(90) and not env.bot.posting_unlocked(91)
    assert run(env.store.get_member(G, 90))["unlocked"]
    assert events(env, run, 90) == ["unlock"]
    run(bot.lift_invite_locks(env.bot))  # every restart: nothing left to lift
    assert env.bot.restrict_chat_member.await_count == 1






def test_admin_is_never_moderated_even_untracked(env, run):
    for i in range(5):
        message(env, run, ADMIN_ID, "Același anunț de la admin, sună 0722123456", mid=i)
    env.bot.delete_message.assert_not_awaited()


def test_repeated_ad_escalates_delete_warn_warn_mute(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunț: sună 0722123456", mid=1)
    env.bot.send_message.reset_mock()
    for mid in range(2, 6):
        message(env, run, 90, f"Variantă {mid}, tot 0722 123 456", mid=mid)
    assert env.bot.delete_message.await_count == 4
    notices = [c.args[1] for c in env.bot.send_message.call_args_list]
    assert len(notices) == 3
    assert "Avertisment 1/2" in notices[0] and "Avertisment 2/2" in notices[1]
    assert "mute" in notices[2]
    mute = env.bot.restrict_chat_member.call_args
    assert mute.args[1] == 90 and mute.kwargs.get("until_date")
    assert events(env, run, 90) == ["delete", "warn", "warn", "mute"]


def test_gifs_are_not_limited(env, run):
    posting_member(env, run, 90)
    for mid in (1, 2, 3):
        gif = {"file_id": "a", "file_unique_id": f"gif{mid}", "width": 1, "height": 1, "duration": 1}
        message(env, run, 90, mid=mid, animation=gif, document={"file_id": "a", "file_unique_id": f"gif{mid}"})
    env.bot.delete_message.assert_not_awaited()


AD = "Acesta este un anunt suficient de lung"


def test_the_same_text_posted_again_the_same_day_is_deleted(env, run):
    posting_member(env, run, 90)
    run(env.store.add_learned_ad(G, AD, ADMIN_ID))
    message(env, run, 90, AD, mid=1)
    message(env, run, 90, AD, mid=2)
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1
    env.bot.delete_message.assert_awaited_once_with(G, 2)
    assert "ai epuizat plafonul: 1 promovare în 24h" in last_text(env)
    assert run(env.store._one("SELECT COUNT(*) AS n FROM violations"))["n"] == 0


def test_the_same_text_hours_apart_still_counts(env, run):
    # The duplicate check only looks back 6h; the ad limit must see the whole day.
    posting_member(env, run, 90)
    run(env.store.add_learned_ad(G, AD, ADMIN_ID))
    message(env, run, 90, AD, mid=1)
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '7 hours'"))
    message(env, run, 90, AD, mid=2)
    env.bot.delete_message.assert_awaited_once_with(G, 2)
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1


def test_the_same_text_is_allowed_again_after_a_day(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, AD, mid=1)
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '25 hours'"))
    message(env, run, 90, AD, mid=2)
    env.bot.delete_message.assert_not_awaited()


def test_reworded_copies_are_the_same_ad(env, run):
    # Real variants one member posted on 2026-10-05; only exact copies counted then.
    verified_member(env, run, 90)
    message(env, run, 90, "Doamne/domnișoare nesatisfăcute, aștept mesaj în privat", mid=1)
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '10 hours'"))
    message(env, run, 90, "Doamne/domnișoare nesatisfăcute pm me", mid=2)
    env.bot.delete_message.assert_not_awaited()
    assert run(env.store.recent_ad_count(G, 90, 24)) == 2
    assert run(env.store._one("SELECT COUNT(*) AS n FROM violations"))["n"] == 0


def test_a_font_swap_is_the_same_text(env, run):
    verified_member(env, run, 90)
    message(env, run, 90, "𝐃𝐢𝐬𝐩𝐨𝐧𝐢𝐛𝐢𝐥𝐚 𝐩𝐞𝐧𝐭𝐫𝐮 videocall și sexting", mid=1)
    message(env, run, 90, "Disponibila pentru videocall și sexting", mid=2)
    env.bot.delete_message.assert_not_awaited()
    assert run(env.store.recent_ad_count(G, 90, 24)) == 2


def test_different_messages_from_one_member_are_not_ads(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Bună dimineața tuturor, ce mai faceți azi?", mid=1)
    message(env, run, 90, "Știe cineva un restaurant bun în Cluj pentru diseară?", mid=2)
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0


def test_short_or_emoji_repeats_are_not_ads(env, run):
    posting_member(env, run, 90)
    for mid in (1, 2, 3):
        message(env, run, 90, "🔥🔥🔥❤️❤️", mid=mid)
        message(env, run, 90, "mersi", mid=mid + 10)
    env.bot.delete_message.assert_not_awaited()


def test_two_animated_sticker_messages_a_day(env, run):
    posting_member(env, run, 90)
    sticker = {"file_id": "s", "file_unique_id": "st1", "width": 512, "height": 512,
               "type": "regular", "is_animated": True, "is_video": False}
    message(env, run, 90, mid=1, sticker=sticker)
    message(env, run, 90, mid=2, sticker={**sticker, "file_unique_id": "st2"})
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '23 hours'"))
    message(env, run, 90, mid=3, sticker={**sticker, "file_unique_id": "st3", "is_animated": False, "is_video": True})
    env.bot.delete_message.assert_awaited_once_with(G, 3)
    notice = env.bot.send_message.call_args.args[1]
    assert "2 stickere în 24h" in notice and "se șterg" in notice
    assert events(env, run, 90) == ["delete"]  # not a violation: no warning, no mute
    assert run(env.store._one("SELECT COUNT(*) AS n FROM violations"))["n"] == 0


def test_animated_sticker_allowed_again_after_a_day(env, run):
    posting_member(env, run, 90)
    sticker = {"file_id": "s", "file_unique_id": "st1", "width": 512, "height": 512,
               "type": "regular", "is_animated": True, "is_video": False}
    message(env, run, 90, mid=1, sticker=sticker)
    message(env, run, 90, mid=2, sticker={**sticker, "file_unique_id": "st2"})
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '25 hours'"))
    message(env, run, 90, mid=3, sticker={**sticker, "file_unique_id": "st3"})
    env.bot.delete_message.assert_not_awaited()


def test_two_static_stickers_a_day(env, run):
    posting_member(env, run, 90)
    sticker = {"file_id": "s", "file_unique_id": "st1", "width": 512, "height": 512,
               "type": "regular", "is_animated": False, "is_video": False}
    message(env, run, 90, mid=1, sticker=sticker)
    message(env, run, 90, mid=2, sticker={**sticker, "file_unique_id": "st2"})
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '23 hours'"))
    message(env, run, 90, mid=3, sticker={**sticker, "file_unique_id": "st3"})
    env.bot.delete_message.assert_awaited_once_with(G, 3)
    notice = env.bot.send_message.call_args.args[1]
    assert "2 stickere în 24h" in notice and "se șterg" in notice
    assert events(env, run, 90) == ["delete"]  # not a violation: no warning, no mute
    assert run(env.store._one("SELECT COUNT(*) AS n FROM violations"))["n"] == 0


def test_static_and_animated_sticker_limits_are_separate(env, run):
    posting_member(env, run, 90)
    sticker = {"file_id": "s", "file_unique_id": "st1", "width": 512, "height": 512,
               "type": "regular", "is_animated": True, "is_video": False}
    message(env, run, 90, mid=1, sticker=sticker)
    message(env, run, 90, mid=2, sticker={**sticker, "file_unique_id": "st2"})
    message(env, run, 90, mid=3, sticker={**sticker, "file_unique_id": "st3", "is_animated": False})
    message(env, run, 90, mid=4, sticker={**sticker, "file_unique_id": "st4", "is_animated": False})
    env.bot.delete_message.assert_not_awaited()


def test_static_sticker_allowed_again_after_a_day(env, run):
    posting_member(env, run, 90)
    sticker = {"file_id": "s", "file_unique_id": "st1", "width": 512, "height": 512,
               "type": "regular", "is_animated": False, "is_video": False}
    message(env, run, 90, mid=1, sticker=sticker)
    message(env, run, 90, mid=2, sticker={**sticker, "file_unique_id": "st2"})
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '25 hours'"))
    message(env, run, 90, mid=3, sticker={**sticker, "file_unique_id": "st3"})
    env.bot.delete_message.assert_not_awaited()


def test_approape_only_links_remain_allowed(env, run):
    posting_member(env, run, 90)
    for mid in range(1, 4):
        message(env, run, 90, "Profilul meu: https://www.approape.ro/escorte/ana sună 0722123456", mid=mid)
    message(env, run, 90, "detalii", mid=4,
            entities=[{"type": "text_link", "offset": 0, "length": 7, "url": "https://approape.ro/escorte/ana"}])
    message(env, run, 91, "Nouă aici, vezi approape.ro/creatoare/ana", mid=5,
            entities=[{"type": "url", "offset": 16, "length": 25}])
    env.bot.delete_message.assert_not_awaited()
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0


def test_mixed_approape_and_external_links_do_not_bypass_ad_limit(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Profilul meu https://approape.ro/escorte/ana și detalii https://example.com/ana", mid=1)
    message(env, run, 90, "Alt profil https://www.approape.ro/escorte/ana și detalii https://example.com/ana2", mid=2)
    assert member_deletions(env) == [2]
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1


def test_a_lookalike_domain_is_not_approape(env, run):
    posting_member(env, run, 90)
    for mid in (1, 2):
        message(env, run, 90, "Vezi https://approape.ro.example.com/x", mid=mid)
    assert member_deletions(env) == [2]
    assert "ai epuizat plafonul: 1 promovare în 24h" in last_text(env)


def test_stickers_arriving_together_are_still_limited(env, run):
    # Telegram delivers a backlog (e.g. when Render wakes up) over parallel
    # webhook requests, so the handlers run concurrently.
    posting_member(env, run, 90)
    updates = [Update.de_json({"update_id": mid, "message": {
        "message_id": mid, "date": 0, "from": user(90), "chat": {"id": G, "type": "supergroup"},
        "sticker": {"file_id": "s", "file_unique_id": f"st{mid}", "width": 512, "height": 512,
                    "type": "regular", "is_animated": False, "is_video": False}}}, None) for mid in range(1, 5)]

    async def burst():
        await asyncio.gather(*(bot.on_group_message(u, env.ctx) for u in updates))
    run(burst())
    assert env.bot.delete_message.await_count == 2


def forwarded(uid, mid, text=None, **extra):
    """A message she forwarded from someone else (here: a channel)."""
    msg = {"message_id": mid, "date": 0, "from": user(uid), "chat": {"id": G, "type": "supergroup"},
           "forward_origin": {"type": "channel", "date": 0, "message_id": 7,
                              "chat": {"id": -1009, "type": "channel", "title": "c"}}, **extra}
    if text is not None:
        msg["text"] = text
    return Update.de_json({"update_id": mid, "message": msg}, None)


def test_forwarding_text_someone_else_posted_is_an_ad(env, run):
    posting_member(env, run, 90)
    posting_member(env, run, 91)
    message(env, run, 90, AD, mid=1)
    run(bot.on_group_message(forwarded(91, 2, AD), env.ctx))
    assert run(env.store.recent_ad_count(G, 91, 24)) == 1
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0  # the original is not her ad
    assert member_deletions(env) == []


def test_forwarded_repeats_are_blocked_for_unverified_members(env, run):
    posting_member(env, run, 90)
    posting_member(env, run, 91)
    message(env, run, 90, AD, mid=1)
    message(env, run, 90, "Alt anunt la fel de lung ca primul", mid=2)
    run(bot.on_group_message(forwarded(91, 3, AD), env.ctx))
    run(bot.on_group_message(forwarded(91, 4, "Alt anunt la fel de lung ca primul"), env.ctx))
    assert member_deletions(env) == [4]
    assert run(env.store.recent_ad_count(G, 91, 24)) == 1


def test_forwarding_text_seen_more_than_a_day_ago_is_not_an_ad(env, run):
    posting_member(env, run, 90)
    posting_member(env, run, 91)
    message(env, run, 90, AD, mid=1)
    run(env.store._execute("UPDATE messages SET created_at = now() - interval '25 hours'"))
    run(bot.on_group_message(forwarded(91, 2, AD), env.ctx))
    assert run(env.store.recent_ad_count(G, 91, 24)) == 0


def test_short_forwards_and_new_forwards_are_not_ads(env, run):
    posting_member(env, run, 90)
    posting_member(env, run, 91)
    message(env, run, 90, "mersi mult", mid=1)
    run(bot.on_group_message(forwarded(91, 2, "mersi mult"), env.ctx))
    run(bot.on_group_message(forwarded(91, 3, "Ceva nou, nemaivazut in grup pana acum"), env.ctx))
    assert run(env.store.recent_ad_count(G, 91, 24)) == 0


def test_text_someone_else_posted_is_not_an_ad_unless_forwarded(env, run):
    # Typing the same answer as someone else ("multumesc pentru recomandare") is chat, not an ad.
    posting_member(env, run, 90)
    posting_member(env, run, 91)
    message(env, run, 90, AD, mid=1)
    message(env, run, 91, AD, mid=2)
    assert run(env.store.recent_ad_count(G, 91, 24)) == 0


def test_forwarded_stickers_follow_the_sticker_limit(env, run):
    posting_member(env, run, 90)
    for mid in (1, 2, 3):
        sticker = {"file_id": "s", "file_unique_id": f"st{mid}", "width": 512, "height": 512,
                   "type": "regular", "is_animated": False, "is_video": False}
        run(bot.on_group_message(forwarded(90, mid, sticker=sticker), env.ctx))
    env.bot.delete_message.assert_awaited_once_with(G, 3)


def test_hidden_link_counts_as_a_link(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "vezi aici", mid=1,
            entities=[{"type": "text_link", "offset": 0, "length": 4, "url": "https://x.ro/a"}])
    message(env, run, 90, "detalii", mid=2,
            entities=[{"type": "text_link", "offset": 0, "length": 7, "url": "https://www.x.ro/a/"}])
    assert member_deletions(env) == [2]


def test_help_message_reaches_support_and_reply_comes_back(env, run):
    upd = Update.de_json({"update_id": 4, "message": {
        "message_id": 7, "date": 0, "from": user(42), "text": "SMS-ul nu vine",
        "chat": {"id": 42, "type": "private"}}}, env.bot)
    run(bot.on_private_message(upd, env.ctx))
    env.bot.copy_message.assert_awaited_with(S, 42, 7)

    reply = Update.de_json({"update_id": 5, "message": {
        "message_id": 8, "date": 0, "from": user(ADMIN_ID), "text": "Te ajutăm",
        "chat": {"id": S, "type": "supergroup"},
        "reply_to_message": {"message_id": 501, "date": 0, "chat": {"id": S, "type": "supergroup"}}}}, None)
    run(bot.on_support_reply(reply, env.ctx))
    env.bot.copy_message.assert_awaited_with(42, S, 8)


def test_a_deleted_ad_reaches_support_and_a_reply_reaches_her(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1)
    message(env, run, 90, "Alt anunt, vezi https://example.com/2", mid=2)
    assert member_deletions(env) == [2]
    header = next(c for c in env.bot.send_message.call_args_list if c.args[0] == S)
    assert "Promovare ștearsă" in header.args[1] and "id 90" in header.args[1]
    env.bot.copy_message.assert_awaited_once_with(S, G, 2)
    assert header.kwargs["reply_to_message_id"] == 501

    reply = Update.de_json({"update_id": 5, "message": {
        "message_id": 8, "date": 0, "from": user(ADMIN_ID), "text": "Scuze, nu era reclamă",
        "chat": {"id": S, "type": "supergroup"},
        "reply_to_message": {"message_id": 501, "date": 0, "chat": {"id": S, "type": "supergroup"}}}}, None)
    run(bot.on_support_reply(reply, env.ctx))
    env.bot.copy_message.assert_awaited_with(90, S, 8)


def start(env, run, uid, payload):
    upd = private_command(env, run, uid, f"/start {payload}")
    run(bot.cmd_start(upd, SimpleNamespace(bot=env.bot, args=[payload])))


def test_account_help_link_explains_and_alerts_support(env, run):
    start(env, run, 42, "cont")
    texts = [(c.kwargs.get("chat_id") or c.args[0], c.kwargs.get("text") or c.args[1])
             for c in env.bot.send_message.call_args_list]
    assert texts[0][0] == 42 and "numărul de telefon" in texts[0][1]
    assert texts[1][0] == S and "nu își poate face cont" in texts[1][1]
    # An admin replying to that alert reaches the person.
    assert run(env.store.support_user_for(500)) == 42


def test_plain_help_link_does_not_alert_support(env, run):
    start(env, run, 42, "ajutor")
    assert env.bot.send_message.await_count == 1


def test_unknown_start_payload_shows_invite_status(env, run):
    start(env, run, 42, "invite")
    assert "Linkul tău" in env.bot.send_message.call_args.kwargs["text"]


# ---- scheduled posts ----------------------------------------------------
from datetime import datetime, timedelta, timezone

import posts


class FakeHttp:
    """Stands in for httpx.AsyncClient when the bot downloads a profile photo."""
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        return SimpleNamespace(content=b"webp-bytes", raise_for_status=lambda: None)


@pytest.fixture
def daytime(monkeypatch):
    """Freeze 'now' at 14:00 Bucharest time and serve enough distinct profiles, one WhatsApp-confirmed."""
    now = datetime.now(posts.LOCAL_TZ).replace(hour=14, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(bot, "datetime", Clock)
    monkeypatch.setattr(bot.httpx, "AsyncClient", FakeHttp)
    rec = posts.Profile("/escorte/ana", "Ana", "Cluj", "https://x/ana.webp", whatsapp_confirmed=True)
    rec2 = posts.Profile("/escorte/bia", "Bia", "Iași", "https://x/bia.webp")
    rec3 = posts.Profile("/creatoare/cora", "Cora", "Timișoara", "https://x/cora.webp")
    extra = [
        posts.Profile(f"/escorte/profil-{i}", f"Profil {i}", "București", f"https://x/{i}.webp")
        for i in range(4, 16)
    ]

    async def fake_site(_now):
        return [], None, [rec, rec2, rec3, *extra]
    monkeypatch.setattr(posts, "fetch_site_profiles", fake_site)
    return now


def test_tick_posts_six_profile_spotlights_daily_and_one_has_confirmed_whatsapp(env, run, daytime):
    run(bot.run_tick(env.bot))  # first tick plans the next slot
    env.bot.send_photo.assert_not_awaited()

    for _ in range(6):
        run(env.store.set_time("next_post_at", daytime - timedelta(minutes=1)))
        run(bot.run_tick(env.bot))

    assert env.bot.send_photo.await_count == 6
    rows = run(env.store._all("SELECT kind, ref FROM bot_posts ORDER BY id"))
    assert len(rows) == 6
    assert len({row["ref"] for row in rows}) == 6
    assert sum(row["kind"].startswith("whatsapp_") for row in rows) >= 1
    sent = env.bot.send_photo.call_args
    assert "Ia legătura cu ea" not in sent.kwargs["caption"]
    assert sent.kwargs["reply_markup"].inline_keyboard[0][0].text == "Ia legătura cu ea 💬"
    assert env.bot.send_message.await_count == 0


def test_tick_reconciles_old_saved_schedule_and_posts_at_fixed_20_slot(env, run, daytime, monkeypatch):
    target = daytime.astimezone(posts.LOCAL_TZ).replace(
        hour=20, minute=1, second=0, microsecond=0
    ).astimezone(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return target

    monkeypatch.setattr(bot, "datetime", Clock)
    # This test targets the exact 20:01 profile slot; no random delay is used.
    monkeypatch.setattr(posts.random, "random", lambda: 0)
    old_slot = target.astimezone(posts.LOCAL_TZ).replace(
        hour=21, minute=0, second=0, microsecond=0
    ).astimezone(timezone.utc)
    run(env.store.set_time("next_post_at", old_slot))
    run(bot.run_tick(env.bot))

    assert env.bot.send_photo.await_count == 1
    assert run(env.store.daily_post_stats(G))["profiles"] == 1



def test_tick_publishes_city_promo_with_see_girls_button(env, run, daytime, monkeypatch):
    target = daytime.astimezone(posts.LOCAL_TZ).replace(
        hour=22, minute=5, second=0, microsecond=0
    ).astimezone(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return target

    monkeypatch.setattr(bot, "datetime", Clock)
    page = posts.PromoPage("city", "/timisoara", "Timișoara", 18, "https://x/timisoara.webp")

    async def fake_site(_now):
        return [], None, [], [page]

    monkeypatch.setattr(posts, "fetch_site_profiles", fake_site)
    run(env.store.set_time("next_post_at", target - timedelta(minutes=1)))
    run(bot.run_tick(env.bot))

    assert env.bot.send_photo.await_count == 1
    sent = env.bot.send_photo.call_args
    assert sent.kwargs["photo"] == "https://x/timisoara.webp"
    assert "18 anunțuri active" in sent.kwargs["caption"]
    assert sent.kwargs["reply_markup"].inline_keyboard[0][0].text == "Vezi fetele"
    assert sent.kwargs["reply_markup"].inline_keyboard[0][0].url.startswith(
        "https://www.approape.ro/timisoara?"
    )
    stats = run(env.store.daily_post_stats(G))
    assert stats["profiles"] == 0 and stats["promotions"] == 1

def test_profile_posted_recently_is_not_repeated(env, run, daytime):
    two_hours_ago = daytime - timedelta(hours=2)
    run(env.store.record_post(G, "whatsapp_recommended", "/escorte/ana", two_hours_ago))
    run(env.store.set_time("next_post_at", daytime - timedelta(minutes=1)))

    run(bot.run_tick(env.bot))
    assert env.bot.send_photo.await_count == 1
    assert "/escorte/ana" not in env.bot.send_photo.call_args.kwargs["caption"]
    stats = run(env.store.daily_post_stats(G))
    assert stats["profiles"] == 2 and stats["contact_confirmed"] == 1


def test_group_message_marks_people_as_active(env, run):
    message(env, run, ADMIN_ID, "salut")
    assert run(env.store.get_time("last_human_at")) is not None


def test_tick_endpoint_refuses_without_the_secret(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(bot, "TICK_SECRET", "s" * 20)
    client = TestClient(bot.app)
    assert client.get("/tick").status_code == 403
    assert client.get("/tick", headers={"X-Tick-Secret": "wrong"}).status_code == 403


# ---- whitelist ------------------------------------------------------------
def group_command(env, run, uid, text, reply_to_uid=None, handler=None, reply_text="hei"):
    msg = {"message_id": 30, "date": 0, "from": user(uid), "text": text,
           "chat": {"id": G, "type": "supergroup"},
           "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}
    if reply_to_uid:
        msg["reply_to_message"] = {"message_id": 29, "date": 0, "from": user(reply_to_uid),
                                   "chat": {"id": G, "type": "supergroup"}, "text": reply_text}
    upd = Update.de_json({"update_id": 6, "message": msg}, None)
    run((handler or bot.cmd_whitelist)(upd, SimpleNamespace(bot=env.bot, args=text.split()[1:])))


COMMAND_MID = 30  # group_command's message id; admin commands are deleted from the group


def member_deletions(env):
    """Messages the bot deleted, minus the admin commands it removes on purpose."""
    return [c.args[1] for c in env.bot.delete_message.call_args_list if c.args[1] != COMMAND_MID]


def test_whitelisted_member_skips_every_rule(env, run):
    group_command(env, run, ADMIN_ID, "/whitelist", reply_to_uid=90)
    assert env.bot.posting_unlocked(90)  # a lock or mute she had is lifted
    for mid in range(1, 5):  # repeated ad, phone number
        message(env, run, 90, "Același anunț, sună 0722123456", mid=mid)
    assert member_deletions(env) == []
    assert events(env, run, 90) == ["whitelist"]


def test_unwhitelist_brings_the_rules_back(env, run):
    group_command(env, run, ADMIN_ID, "/whitelist 90")
    group_command(env, run, ADMIN_ID, "/unwhitelist", reply_to_uid=90)
    run(env.store.add_learned_ad(G, AD, ADMIN_ID))
    for mid in (1, 2):
        message(env, run, 90, AD, mid=mid)
    assert member_deletions(env) == [2]
    assert events(env, run, 90)[:2] == ["whitelist", "unwhitelist"]


def test_only_admins_can_whitelist(env, run):
    group_command(env, run, 91, "/whitelist", reply_to_uid=91)
    assert not run(env.store.is_whitelisted(G, 91))


def test_whitelist_without_a_target_explains_how(env, run):
    group_command(env, run, ADMIN_ID, "/whitelist")
    assert "Dă reply" in env.bot.send_message.call_args.args[1]




def test_whitelisted_private_status(env, run):
    group_command(env, run, ADMIN_ID, "/whitelist 96")
    run(bot.invite_status(private_command(env, run, 96, "/status"), env.ctx))
    assert "lista albă" in env.bot.send_message.call_args.kwargs["text"]


# ---- verified: 5 ads a day ------------------------------------------------
def test_verified_member_may_post_five_ads_a_day(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "/verifica", reply_to_uid=90, handler=bot.cmd_verify)
    assert run(env.store.is_verified(G, 90))
    for mid in range(1, 7):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid)
    assert member_deletions(env) == [6]
    assert "ai atins limita de 5 promovări în 24h" in last_text(env)
    assert "10 promovări/zi în grup + promovare pe approape.ro" in last_text(env)
    assert any(
        kwargs.get("reply_markup")
        and kwargs["reply_markup"].inline_keyboard[0][0].text == "🚀 Devino TOP GIRL"
        for call in env.bot.send_message.call_args_list
        for kwargs in [call.kwargs]
    )
    assert "video" not in last_text(env)  # already verified: nothing to offer
    assert events(env, run, 90)[0] == "verify"


def test_only_the_last_allowed_ad_gets_an_accepted_reply(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "/verifica", reply_to_uid=90, handler=bot.cmd_verify)
    env.bot.send_message.reset_mock()
    for mid in range(1, 5):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid)
    assert not env.bot.send_message.called  # below the 5-ad limit: no reply
    message(env, run, 90, "Anunt numarul 5, vezi https://example.com/5", mid=5)
    assert "ai folosit toate cele 5 promovări disponibile" in last_text(env)


def test_unverified_member_can_post_one_ad_until_verified(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1)
    message(env, run, 90, "Alt anunt, vezi https://example.com/2", mid=2)
    assert member_deletions(env) == [2]
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1
    assert any("Trimite ACUM în privat la @approape_ro un video" in c.args[1] for c in env.bot.send_message.call_args_list)

def test_neverifica_returns_member_to_one_ad_per_day(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "/verifica 90", handler=bot.cmd_verify)
    group_command(env, run, ADMIN_ID, "/neverifica", reply_to_uid=90, handler=bot.cmd_verify)
    for mid in (1, 2):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid)
    assert member_deletions(env) == [2]
    assert any("Trimite ACUM în privat la @approape_ro un video" in c.args[1] for c in env.bot.send_message.call_args_list)


def test_verifica_announces_her_in_the_group_for_good(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "/verifica", reply_to_uid=90, handler=bot.cmd_verify)
    env.bot.delete_message.assert_any_await(G, COMMAND_MID)
    group_announce = next(c for c in env.bot.send_message.call_args_list if c.args[0] == G)
    private_nudge = next(c for c in env.bot.send_message.call_args_list if c.args[0] == 90)
    assert "a fost verificată" in group_announce.args[1]
    assert "approape.ro" in group_announce.args[1] and "approape.ro" in private_nudge.args[1]
    assert group_announce.kwargs["reply_markup"].inline_keyboard[0][0].url == "https://approape.ro/"
    run(asyncio.sleep(0))
    assert member_deletions(env) == []  # the announcement is never scheduled for deletion


def test_admin_commands_in_the_group_are_answered_privately(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=90, handler=bot.cmd_info)
    env.bot.delete_message.assert_any_await(G, COMMAND_MID)
    assert env.bot.send_message.call_args.args[0] == ADMIN_ID
    assert all(c.args[0] != G for c in env.bot.send_message.call_args_list)


def test_stats_is_answered_privately_and_the_command_deleted(env, run):
    group_command(env, run, ADMIN_ID, "/stats", handler=bot.cmd_stats)
    env.bot.delete_message.assert_any_await(G, COMMAND_MID)
    assert env.bot.send_message.call_args.args[0] == ADMIN_ID
    assert "Membri urmăriți" in env.bot.send_message.call_args.args[1]


def test_admin_answer_falls_back_to_the_group_when_she_never_opened_the_bot(env, run):
    posting_member(env, run, 90)
    async def send(chat_id, text, **kwargs):
        if chat_id == ADMIN_ID:
            raise bot.Forbidden("bot can't initiate conversation with a user")
        return SimpleNamespace(message_id=500)
    env.bot.send_message = AsyncMock(side_effect=send)
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=90, handler=bot.cmd_info)
    assert env.bot.send_message.call_args.args[0] == G


def test_only_admins_can_verify(env, run):
    group_command(env, run, 91, "/verifica", reply_to_uid=91, handler=bot.cmd_verify)
    assert not run(env.store.is_verified(G, 91))


# ---- /reclama, /ban -------------------------------------------------------
MISSED_AD = "Fete noi in zona ta, astept mesajul tau"  # no link, no selling words: the rules let it through


def test_reclama_counts_a_missed_ad_and_the_verified_daily_limit_applies(env, run):
    verified_member(env, run, 90)
    message(env, run, 90, MISSED_AD, mid=29)  # group_command replies to message 29
    group_command(env, run, ADMIN_ID, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad)
    assert "1/5 promovări" in env.bot.send_message.call_args.args[1]
    for mid in range(2, 7):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=30 + mid)
    assert member_deletions(env) == [36]
    assert events(env, run, 90) == ["ad_marked", "delete"]


def test_reclama_deletes_the_ad_when_verified_member_has_used_five(env, run):
    verified_member(env, run, 90)
    for mid in (1, 2, 3, 4, 5):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid)
    message(env, run, 90, MISSED_AD, mid=29)
    group_command(env, run, ADMIN_ID, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad)
    assert member_deletions(env) == [29]
    assert any("ai atins limita de 5 promovări în 24h" in c.args[1] for c in env.bot.send_message.call_args_list)


def test_reclama_on_an_ad_already_counted_changes_nothing(env, run):
    verified_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=29)
    group_command(env, run, ADMIN_ID, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad)
    assert member_deletions(env) == []
    assert "deja" in env.bot.send_message.call_args.args[1]


def test_only_admins_can_mark_ads(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, MISSED_AD, mid=29)
    group_command(env, run, 91, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad)
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0


def test_ban_removes_her_and_deletes_her_messages(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Salut tuturor", mid=1)
    message(env, run, 90, "Ce mai faceti azi", mid=2)
    group_command(env, run, ADMIN_ID, "/ban", reply_to_uid=90, handler=bot.cmd_ban)
    env.bot.ban_chat_member.assert_awaited_once_with(G, 90, revoke_messages=True)
    env.bot.delete_messages.assert_awaited_once_with(G, [1, 2, 29])
    assert events(env, run, 90) == ["ban"]


def test_a_refused_ban_is_explained_to_the_admin(env, run):
    env.bot.ban_chat_member = AsyncMock(side_effect=bot.Forbidden("not enough rights"))
    group_command(env, run, ADMIN_ID, "/ban 90", handler=bot.cmd_ban)
    assert "Ban users" in env.bot.send_message.call_args.args[1]
    assert events(env, run, 90) == []


def test_admins_cannot_be_banned_and_only_admins_can_ban(env, run):
    group_command(env, run, ADMIN_ID, f"/ban {ADMIN_ID}", handler=bot.cmd_ban)
    group_command(env, run, 91, "/ban", reply_to_uid=90, handler=bot.cmd_ban)
    env.bot.ban_chat_member.assert_not_awaited()


def test_a_refused_delete_is_logged_as_such_and_support_told_once(env, run):
    posting_member(env, run, 90)
    async def delete(chat_id, message_id):
        raise bot.Forbidden("message can't be deleted")
    env.bot.delete_message = AsyncMock(side_effect=delete)
    for mid in (1, 2, 3):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid)
    assert events(env, run, 90) == ["delete_failed"] * 2
    alerts = [c for c in env.bot.send_message.call_args_list if c.args[0] == S]
    assert len(alerts) == 1 and "Delete messages" in alerts[0].args[1]
    assert [c.args for c in env.bot.delete_message.call_args_list if c.args[0] == S] == [(S, 501)] * 2


def test_ads_detected_by_content_are_blocked_for_unverified_members(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Hei! Show web doar pentru tine, sexting", mid=1)
    message(env, run, 90, "Canal privat pe Snapchat, scrie-mi", mid=2)
    assert member_deletions(env) == [2]
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1


def test_short_hints_are_ads_only_from_unverified_members(env, run):
    posting_member(env, run, 90)
    verified_member(env, run, 91)
    message(env, run, 90, "libera la webb", mid=1)
    message(env, run, 91, "libera la webb", mid=2)
    assert member_deletions(env) == []
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1
    assert run(env.store.recent_ad_count(G, 91, 24)) == 0


def test_custom_emoji_layout_counts_as_an_ad(env, run):
    posting_member(env, run, 90)
    emoji = [{"type": "custom_emoji", "offset": i, "length": 1, "custom_emoji_id": str(i)} for i in range(5)]
    message(env, run, 90, "abcde Hai la mine", mid=1, entities=emoji)
    message(env, run, 90, "Vezi https://example.com/1", mid=2)
    assert member_deletions(env) == [2]
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1


def test_reclama_learns_the_ad_so_a_similar_one_from_anyone_counts(env, run):
    for uid in (90, 91):
        verified_member(env, run, uid)
    message(env, run, 90, MISSED_AD, mid=29)
    group_command(env, run, ADMIN_ID, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad, reply_text=MISSED_AD)
    assert "Am învățat" in env.bot.send_message.call_args.args[1]
    message(env, run, 91, "Fete noi in zona ta, astept mesajele tale", mid=40)  # learned ad
    message(env, run, 91, "Alt anunt, vezi https://example.com/1", mid=41)
    assert member_deletions(env) == []
    assert run(env.store.recent_ad_count(G, 91, 24)) == 2


def test_reclama_words_become_keywords_with_or_without_a_reply(env, run):
    posting_member(env, run, 91)
    group_command(env, run, ADMIN_ID, "/reclama Video Call, cam", handler=bot.cmd_mark_ad)
    assert "videocall" in env.bot.send_message.call_args.args[1]
    assert run(env.store.ad_keywords(G)) == ["videocall"]  # "cam" is too short to be safe
    message(env, run, 91, "Fac video-call seara", mid=1)
    message(env, run, 91, "Și video call dimineața", mid=2)
    assert member_deletions(env) == [2]


def test_nureclama_forgets_the_learned_text_and_uncounts_the_message(env, run):
    for uid in (90, 91):
        verified_member(env, run, uid)
    message(env, run, 90, MISSED_AD, mid=29)
    group_command(env, run, ADMIN_ID, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad, reply_text=MISSED_AD)
    group_command(env, run, ADMIN_ID, "/nureclama", reply_to_uid=90, handler=bot.cmd_unmark_ad, reply_text=MISSED_AD)
    assert "Texte uitate: 1" in env.bot.send_message.call_args.args[1]
    assert run(env.store.learned_ads(G)) == []
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0
    message(env, run, 91, "Fete noi in zona ta, astept mesajele tale", mid=40)  # no longer an ad
    message(env, run, 91, "Alt anunt, vezi https://example.com/1", mid=41)  # so this is her first
    assert member_deletions(env) == []


def test_nureclama_removes_keywords_and_lists_what_was_learned(env, run):
    group_command(env, run, ADMIN_ID, "/reclama video call, cam show", handler=bot.cmd_mark_ad)
    group_command(env, run, ADMIN_ID, "/nureclama Video Call, xyzw", handler=bot.cmd_unmark_ad)
    answer = env.bot.send_message.call_args.args[1]
    assert "Cuvânt șters: videocall" in answer and "„xyzw” nu era" in answer
    group_command(env, run, ADMIN_ID, "/nureclama", handler=bot.cmd_unmark_ad)
    assert "Cuvinte învățate: camshow" in env.bot.send_message.call_args.args[1]


def test_only_admins_can_unlearn(env, run):
    group_command(env, run, ADMIN_ID, "/reclama video call", handler=bot.cmd_mark_ad)
    group_command(env, run, 91, "/nureclama video call", handler=bot.cmd_unmark_ad)
    assert run(env.store.ad_keywords(G)) == ["videocall"]


def test_illegal_content_bans_her_and_deletes_everything(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Salut tuturor", mid=1)
    message(env, run, 90, "Am si fete minore", mid=2)
    env.bot.ban_chat_member.assert_awaited_once_with(G, 90, revoke_messages=True)
    env.bot.delete_messages.assert_awaited_once_with(G, [1, 2])
    alert = env.bot.send_message.call_args
    assert alert.args[0] == S and "Ban automat" in alert.args[1]
    assert events(env, run, 90) == ["ban"]


def test_illegal_content_is_banned_even_when_whitelisted(env, run):
    group_command(env, run, ADMIN_ID, "/whitelist 90")
    message(env, run, 90, "video gore", mid=1)
    env.bot.ban_chat_member.assert_awaited_once()


def test_an_age_under_18_is_deleted_and_sent_to_support_not_banned(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Fata 17 ani, Bucuresti", mid=1)
    assert member_deletions(env) == [1]
    env.bot.ban_chat_member.assert_not_awaited()
    assert "/ban 90" in env.bot.send_message.call_args.args[1]


# ---- member tags ----------------------------------------------------------
def tags(env):
    return [(c.kwargs["api_kwargs"]["user_id"], c.kwargs["api_kwargs"]["tag"])
            for c in env.bot.do_api_request.call_args_list if c.args[0] == "setChatMemberTag"]


def test_an_unverified_member_posting_an_ad_is_tagged(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Salut tuturor", mid=1)  # not an ad: no tag
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=2)
    assert tags(env) == [(90, "Reclamă neverif.")]


def test_a_member_already_tagged_is_not_tagged_again(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1, sender_tag="Reclamă neverif.")
    assert tags(env) == []


def test_tagged_unverified_only_loses_duplicate_or_near_copy_of_marked_ad(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Sunt în spam când ies adaug ok?", mid=1, sender_tag="Reclamă neverif.")
    message(env, run, 90, "Sunt în spam când ies adaug ok?", mid=2, sender_tag="Reclamă neverif.")
    assert member_deletions(env) == []
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0

    message(env, run, 90, "Anunț, vezi https://example.com/1", mid=3, sender_tag="Reclamă neverif.")
    assert member_deletions(env) == []
    assert run(env.store.recent_ad_count(G, 90, 24)) == 1
    assert any("Trimite ACUM în privat la @approape_ro un video" in c.args[1] for c in env.bot.send_message.call_args_list)

    # A different conversational reply is allowed, but a close copy of the marked ad is deleted.
    message(env, run, 90, "Sunt în spam, când ies mă adaugi și pe mine?", mid=4, sender_tag="Reclamă neverif.")
    assert member_deletions(env) == []
    message(env, run, 90, "Anunț vezi https://example.com/1", mid=5, sender_tag="Reclamă neverif.")
    assert member_deletions(env) == [5]
    assert not muted_until_lifted(env, 90)

def test_a_verified_member_still_tagged_unverified_posts_normally(env, run):
    verified_member(env, run, 90)
    message(env, run, 90, "Salut tuturor", mid=1, sender_tag="Reclamă neverif.")
    assert member_deletions(env) == []
    assert run(env.store.recent_ad_count(G, 90, 24)) == 0


def test_top_girl_can_post_ten_ads_but_not_eleven_and_keeps_her_tag(env, run):
    posting_member(env, run, 90)
    for mid in range(1, 12):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid, sender_tag="Top Girl")
    assert member_deletions(env) == [11]
    assert tags(env) == []

def test_verifica_and_neverifica_set_the_tag(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "/verifica", reply_to_uid=90, handler=bot.cmd_verify)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1, sender_tag="Verificată")
    group_command(env, run, ADMIN_ID, "/neverifica 90", handler=bot.cmd_verify)
    assert tags(env) == [(90, "Verificată"), (90, "Reclamă neverif.")]


def test_reclama_tags_her(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, MISSED_AD, mid=29)
    group_command(env, run, ADMIN_ID, "/reclama", reply_to_uid=90, handler=bot.cmd_mark_ad)
    assert tags(env) == [(90, "Reclamă neverif.")]


def test_a_refused_tag_does_not_stop_moderation(env, run):
    posting_member(env, run, 90)
    env.bot.do_api_request = AsyncMock(side_effect=bot.Forbidden("not enough rights to manage tags"))
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1)
    message(env, run, 90, "Alt anunt, vezi https://example.com/2", mid=2)
    assert member_deletions(env) == [2]


# ---- /start menu --------------------------------------------------------
def tap(env, run, uid, key):
    upd = Update.de_json({"update_id": 7, "callback_query": {
        "id": "1", "from": user(uid), "chat_instance": "c", "data": f"menu:{key}",
        "message": {"message_id": 3, "date": 0, "from": BOT_USER, "text": "Salut!",
                    "chat": {"id": uid, "type": "private"}}}}, env.bot)
    run(bot.on_menu(upd, env.ctx))


def last_text(env):
    call = env.bot.send_message.call_args
    return call.kwargs.get("text") or call.args[1]


def test_plain_start_shows_the_help_menu(env, run):
    run(bot.cmd_start(private_command(env, run, 42, "/start"), env.ctx))
    markup = env.bot.send_message.call_args.kwargs["reply_markup"]
    assert [row[0].callback_data for row in markup.inline_keyboard] == [f"menu:{k}" for k, _ in bot.MENU]


def test_menu_answers_sms_on_the_spot_without_alerting_support(env, run):
    tap(env, run, 42, "sms")
    env.bot.answer_callback_query.assert_awaited()
    assert "Continuă cu Google" in last_text(env)
    assert env.bot.send_message.await_count == 1


def test_menu_claim_asks_for_details_and_alerts_support(env, run):
    tap(env, run, 42, "revendicare")
    chats = [c.kwargs.get("chat_id") or c.args[0] for c in env.bot.send_message.call_args_list]
    assert chats == [42, S]


def test_menu_group_shows_her_invite_status(env, run):
    tap(env, run, 42, "grup")
    assert "Linkul tău" in last_text(env)


def test_menu_back_shows_the_menu_again(env, run):
    tap(env, run, 42, "meniu")
    assert last_text(env) == "Salut! Cu ce te putem ajuta?"


# ---- /info and /unlock ----------------------------------------------------
def test_info_shows_unverified_daily_limit_and_invites(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1)
    message(env, run, 90, "Alt anunt, vezi https://example.com/2", mid=2)
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=90, handler=bot.cmd_info)
    text = last_text(env)
    for part in ("A adus: 0", "Neverificată: 1 promovare în 24h", "Promovări (24h): 1/1",
                 "Stickere (24h): statice 0/2 · animate 0/2",
                 "Abateri (48h): 0 → următoarea: ștergere"):
        assert part in text, part
    assert member_deletions(env) == [2]

def test_info_shows_verified_limit_of_five(env, run):
    verified_member(env, run, 94)
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=94, handler=bot.cmd_info)
    assert "Verificată: 5 promovări în 24h" in last_text(env)

def test_info_shows_unverified_member_can_chat_with_one_ad_limit(env, run):
    posting_member(env, run, 91)
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=91, handler=bot.cmd_info)
    assert "Neverificată: 1 promovare în 24h" in last_text(env)

def test_info_says_when_unverified_limit_is_reached(env, run):
    posting_member(env, run, 92)
    for mid in (1, 2):
        message(env, run, 92, f"Anunt, vezi https://example.com/{mid}", mid=mid)
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=92, handler=bot.cmd_info)
    text = last_text(env)
    assert "Neverificată: 1 promovare în 24h" in text
    assert "Ultimele acțiuni:" in text and "șters: promovări: limita 1/24h" in text

def test_info_shows_a_mute_with_its_end(env, run):
    posting_member(env, run, 93)
    until = datetime.now(timezone.utc) + timedelta(minutes=30)
    env.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status="restricted", can_send_messages=False, until_date=until,
        user=SimpleNamespace(id=93, username=None, first_name="U93", is_bot=False)))
    group_command(env, run, ADMIN_ID, "/info", reply_to_uid=93, handler=bot.cmd_info)
    assert f"🔇 Mute până {bot.local_when(until, datetime.now(timezone.utc))}." in last_text(env)


def test_info_and_unlock_are_admin_only(env, run):
    group_command(env, run, 77, "/info 90", handler=bot.cmd_info)
    group_command(env, run, 77, "/unlock 90", handler=bot.cmd_unlock)
    env.bot.send_message.assert_not_awaited()
    env.bot.restrict_chat_member.assert_not_awaited()


def test_unlock_lifts_a_mute_but_keeps_the_other_rules(env, run):
    group_command(env, run, ADMIN_ID, "/unlock 91", handler=bot.cmd_unlock)
    assert env.bot.posting_unlocked(91)
    run(env.store.add_learned_ad(G, AD, ADMIN_ID))
    for mid in (1, 2):
        message(env, run, 91, AD, mid=mid)
    assert member_deletions(env) == [2]
    assert events(env, run, 91) == ["unlock", "delete"]


def test_health_reports_the_live_commit(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("RENDER_GIT_COMMIT", "ab27b5d0123456789")
    assert TestClient(bot.app).get("/").json()["commit"] == "ab27b5d"




def hit_ad_limit(env, run, uid, hours_ago, ads_still_in_window):
    """A verified member was blocked hours_ago; her remaining ads are under 24h old."""
    run(env.store.add_verified(G, uid, ADMIN_ID))
    now = datetime.now(timezone.utc)
    run(env.store.log_event(G, uid, "delete", "reclame: limita 3/24h"))
    run(env.store.set_time(f"ad_limit:{G}:{uid}", now - timedelta(hours=hours_ago)))
    run(env.store._execute("DELETE FROM messages WHERE user_id=%s", (uid,)))
    for n in range(ads_still_in_window):
        run(env.store._execute(
            "INSERT INTO messages(chat_id,user_id,message_id,text,urls,phones,media,is_ad) "
            "VALUES(%s,%s,%s,'ad','{}','{}','{}',true)", (G, uid, 900 + n)))


def reminders_sent(env, uid):
    return sum(1 for c in env.bot.send_message.call_args_list if c.args[0] == uid)


def test_ad_reminder_waits_until_the_limit_lifts(env, run):
    hit_ad_limit(env, run, 50, hours_ago=1, ads_still_in_window=5)
    run(bot.run_ad_reminders(env.bot))
    assert reminders_sent(env, 50) == 0

    hit_ad_limit(env, run, 50, hours_ago=20, ads_still_in_window=0)
    run(bot.run_ad_reminders(env.bot))
    assert reminders_sent(env, 50) == 1


def test_ad_reminder_is_sent_once_not_on_every_tick(env, run):
    hit_ad_limit(env, run, 51, hours_ago=30, ads_still_in_window=0)
    for _ in range(3):
        run(bot.run_ad_reminders(env.bot))
    assert reminders_sent(env, 51) == 1


def test_ad_reminder_at_most_once_a_week(env, run):
    now = datetime.now(timezone.utc)
    # Reminded 3 days ago, blocked again since and the limit has lifted: same week, no reminder.
    run(env.store.set_time(f"ad_reminder:{G}:52", now - timedelta(days=3)))
    hit_ad_limit(env, run, 52, hours_ago=30, ads_still_in_window=0)
    run(bot.run_ad_reminders(env.bot))
    assert reminders_sent(env, 52) == 0

    # A week after the last reminder, a new block earns another one.
    run(env.store.set_time(f"ad_reminder:{G}:52", now - timedelta(days=7.1)))
    run(bot.run_ad_reminders(env.bot))
    assert reminders_sent(env, 52) == 1


def test_ad_reminder_refused_by_telegram_is_not_retried(env, run):
    from telegram.error import Forbidden
    env.bot.send_message = AsyncMock(side_effect=Forbidden("bot can't initiate conversation with a user"))
    hit_ad_limit(env, run, 53, hours_ago=30, ads_still_in_window=0)
    for _ in range(3):
        run(bot.run_ad_reminders(env.bot))
    assert env.bot.send_message.await_count == 1

    # Blocked again later: she may have opened the bot since, so it tries once more.
    run(env.store.set_time(f"ad_limit:{G}:53", datetime.now(timezone.utc)))
    run(bot.run_ad_reminders(env.bot))
    assert env.bot.send_message.await_count == 2


def test_ad_reminder_network_error_is_retried(env, run):
    env.bot.send_message = AsyncMock(side_effect=[RuntimeError("timeout"), SimpleNamespace(message_id=1)])
    hit_ad_limit(env, run, 54, hours_ago=30, ads_still_in_window=0)
    run(bot.run_ad_reminders(env.bot))
    run(bot.run_ad_reminders(env.bot))
    assert env.bot.send_message.await_count == 2
    assert run(env.store.get_time(f"ad_reminder:{G}:54")) is not None


def test_retry_time_is_said_in_words():
    tz = bot.LOCAL_TZ
    now = datetime(2026, 10, 6, 14, 0, tzinfo=tz)
    assert bot.friendly_when(datetime(2026, 10, 6, 19, 43, tzinfo=tz), now) == "diseară după 19:43"
    assert bot.friendly_when(datetime(2026, 10, 6, 15, 5, tzinfo=tz), now) == "azi după 15:05"
    assert bot.friendly_when(datetime(2026, 10, 7, 2, 30, tzinfo=tz), now) == "la noapte după 02:30"
    assert bot.friendly_when(datetime(2026, 10, 7, 9, 10, tzinfo=tz), now) == "mâine dimineață după 09:10"
    assert bot.friendly_when(datetime(2026, 10, 7, 13, 0, tzinfo=tz), now) == "mâine după 13:00"
    assert bot.friendly_when(datetime(2026, 10, 7, 17, 0, tzinfo=tz), now) == "mâine seară după 17:00"


def test_verifica_takes_a_list_of_usernames(env, run):
    for uid, name in ((90, "ana"), (91, "Maria")):
        message(env, run, uid, "Salut", mid=uid, username=name)
    group_command(env, run, ADMIN_ID, "/verifica @Ana, @maria @necunoscuta", handler=bot.cmd_verify)
    assert run(env.store.is_verified(G, 90)) and run(env.store.is_verified(G, 91))
    assert tags(env) == [(90, "Verificată"), (91, "Verificată")]
    assert any("au fost verificate" in str(c.args[1]) for c in env.bot.send_message.call_args_list
               if c.args[0] == G)
    assert "@necunoscuta" in last_text(env)


def test_a_changed_username_is_found(env, run):
    message(env, run, 90, "Salut", mid=1, username="vechi")
    message(env, run, 90, "Salut iar", mid=2, username="nou")
    group_command(env, run, ADMIN_ID, "/verifica @nou", handler=bot.cmd_verify)
    assert run(env.store.is_verified(G, 90))


# ---- mute: unverified ads, /mute, unmute ----------------------------------
def muted_until_lifted(env, uid):
    """The bot restricted her with no end date."""
    calls = [c for c in env.bot.restrict_chat_member.call_args_list if c.args[1] == uid]
    return bool(calls) and calls[-1].args[2] is bot.READ_ONLY and not calls[-1].kwargs.get("until_date")


def unmute_update(env, uid, text):
    upd = Update.de_json({"update_id": 7, "message": {
        "message_id": 1, "date": 0, "from": user(uid), "text": text,
        "chat": {"id": uid, "type": "private"}}}, env.bot)
    return upd, SimpleNamespace(bot=env.bot, args=[], matches=[re.match(bot.UNMUTE_RE, text)])


def test_untagged_unverified_member_can_post_one_ad_per_day(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1)
    message(env, run, 90, "Alt anunt, vezi https://example.com/2", mid=2)
    assert member_deletions(env) == [2]
    env.bot.restrict_chat_member.assert_not_awaited()
    assert events(env, run, 90) == ["delete"]

def test_tagged_unverified_member_is_not_muted_after_daily_limit(env, run):
    posting_member(env, run, 90)
    message(env, run, 90, "Anunt, vezi https://example.com/1", mid=1, sender_tag="Reclamă neverif.")
    message(env, run, 90, "Alt anunt, vezi https://example.com/2", mid=2, sender_tag="Reclamă neverif.")
    assert member_deletions(env) == [2]
    assert not muted_until_lifted(env, 90)
    assert events(env, run, 90) == ["delete"]

def test_a_verified_member_over_the_ad_limit_is_not_muted(env, run):
    verified_member(env, run, 90)
    for mid in range(1, 7):
        message(env, run, 90, f"Anunt numarul {mid}, vezi https://example.com/{mid}", mid=mid)
    assert member_deletions(env) == [6]
    env.bot.restrict_chat_member.assert_not_awaited()


def test_admin_replying_mute_mutes_the_author_of_the_post(env, run):
    posting_member(env, run, 90)
    group_command(env, run, ADMIN_ID, "mute", reply_to_uid=90, handler=bot.cmd_mute)
    assert muted_until_lifted(env, 90)
    assert events(env, run, 90) == ["mute"]
    env.bot.delete_message.assert_awaited_with(G, COMMAND_MID)


def test_mute_from_a_non_admin_is_ignored(env, run):
    posting_member(env, run, 90)
    group_command(env, run, 91, "mute", reply_to_uid=90, handler=bot.cmd_mute)
    env.bot.restrict_chat_member.assert_not_awaited()


def test_an_admin_cannot_be_muted(env, run):
    env.bot.get_chat_administrators.return_value = [
        SimpleNamespace(user=SimpleNamespace(id=ADMIN_ID)), SimpleNamespace(user=SimpleNamespace(id=2))]
    group_command(env, run, ADMIN_ID, "/mute", reply_to_uid=2, handler=bot.cmd_mute)
    env.bot.restrict_chat_member.assert_not_awaited()
    assert "rol privilegiat" in last_text(env)
    assert "nu poate primi mute de la un moderator" in last_text(env)


def test_unmute_by_username_in_private_lifts_the_mute(env, run):
    run(env.store.add_member(G, SimpleNamespace(id=90, username="Ana_90", first_name="Ana"), unlocked=True))
    run(bot.mute_member(env.bot, 90, "test mute"))
    assert muted_until_lifted(env, 90)
    upd, ctx = unmute_update(env, ADMIN_ID, "unmute @ana_90")
    run(bot.cmd_unmute(upd, ctx))
    assert env.bot.posting_unlocked(90)
    assert events(env, run, 90) == ["mute", "unlock"]


def test_unmute_of_an_unknown_username_says_so(env, run):
    upd, ctx = unmute_update(env, ADMIN_ID, "unmute @nobody")
    run(bot.cmd_unmute(upd, ctx))
    assert not env.bot.posting_unlocked(0)
    assert "Nu o cunosc" in env.bot.send_message.call_args.kwargs["text"]


def test_unmute_from_a_non_admin_goes_to_support_like_any_message(env, run):
    upd, ctx = unmute_update(env, 42, "unmute @ana_90")
    run(bot.cmd_unmute(upd, ctx))
    env.bot.copy_message.assert_awaited_with(S, 42, 1)
    env.bot.restrict_chat_member.assert_not_awaited()


def test_verifica_lifts_a_manual_mute_and_sets_verified_tier(env, run):
    posting_member(env, run, 90)
    run(bot.mute_member(env.bot, 90, "test"))
    group_command(env, run, ADMIN_ID, "/verifica", reply_to_uid=90, handler=bot.cmd_verify)
    assert env.bot.posting_unlocked(90)
    assert run(env.store.is_verified(G, 90))


class FakeProfileApi:
    """Stands in for httpx.AsyncClient when /profil asks approape.ro."""
    calls = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, params=None, headers=None):
        FakeProfileApi.calls.append((url, params, headers))
        payload = {"linked": True, "hasProfile": True, "profile": {
            "status": "active", "role": "escort", "slug": "ana",
            "isVerified": True, "isTopGirl": False, "whatsappConfirmed": True}}
        return SimpleNamespace(status_code=200, json=lambda: payload, raise_for_status=lambda: None)


def test_profil_asks_the_site_for_the_linked_profile(env, run, monkeypatch):
    FakeProfileApi.calls = []
    monkeypatch.setattr(bot, "APPROAPE_BOT_API_KEY", "k")
    monkeypatch.setattr(bot.httpx, "AsyncClient", FakeProfileApi)
    run(bot.cmd_profil(private_command(env, run, 50, "/profil"), env.ctx))
    (url, params, headers), = FakeProfileApi.calls
    assert url.endswith("/api/claim-profile?mode=telegram-bot-profile")
    assert params == {"telegram_id": "50"} and headers == {"Authorization": "Bearer k"}
    text = env.bot.send_message.call_args.kwargs["text"]
    assert "Status: Activ" in text and "https://www.approape.ro/escorte/ana" in text



def test_five_videos_in_one_album_delete_and_ban_sender(env, run):
    posting_member(env, run, 90)
    for mid in range(1, 6):
        message(
            env, run, 90, mid=mid, media_group_id="video-album-1",
            video={
                "file_id": f"video-{mid}", "file_unique_id": f"video-unique-{mid}",
                "width": 640, "height": 360, "duration": 10,
            },
        )

    env.bot.ban_chat_member.assert_awaited_once_with(G, 90, revoke_messages=True)
    env.bot.delete_messages.assert_awaited()
    deleted_ids = set()
    for call in env.bot.delete_messages.await_args_list:
        deleted_ids.update(call.args[1])
    assert set(range(1, 6)).issubset(deleted_ids)
    assert any(row["event_type"] == "ban" for row in run(env.store.recent_events(G, 90, 20)))



@pytest.mark.parametrize("origin", [
    {"type": "hidden_user", "sender_user_name": "Florin Marius", "date": 0},
    {"type": "user", "sender_user": {"id": 777, "is_bot": false, "first_name": "Florin", "last_name": "Marius"}, "date": 0},
])
def test_forward_attributed_to_florin_marius_bans_poster(env, run, origin):
    posting_member(env, run, 90)
    upd = Update.de_json({"update_id": 990, "message": {
        "message_id": 990, "date": 0, "from": user(90),
        "chat": {"id": G, "type": "supergroup"},
        "forward_origin": origin,
        "text": "Mesaj retransmis",
    }}, None)

    run(bot.on_group_message(upd, env.ctx))

    env.bot.ban_chat_member.assert_awaited_once_with(G, 90, revoke_messages=True)
    env.bot.delete_messages.assert_awaited()
    events = run(env.store.recent_events(G, 90, 20))
    assert any(row["event_type"] == "ban" and "Florin Marius" in row["reason"]
               for row in events)
