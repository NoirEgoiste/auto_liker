import asyncio
import os
import shutil
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from playwright.async_api import async_playwright

from auto_liker.adapters.telegram import TelegramAdapter, chat_url
from auto_liker.application import run_session
from auto_liker.domain import ActionNotSent, ActionUncertain, AdapterError, ManualCheckRequired, RateLimited, Reaction, RunStatus, Settings


VIEW_LABEL = "🚀 Смотреть анкеты"
VIEW_NOW = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
INCOMING_LIKE_NOTICE = "Кому-то понравилась твоя анкета! Заканчивай с вопросом выше и посмотрим кто это"
RETURN_LABEL = "1 🚀"
DAILY_CAP = "Слишком много ❤️ за сегодня."
MAIN_MENU_LABEL = "Главное меню"
RETURN_MENU = ("1. Смотреть анкеты.\n2. Моя анкета.\n3. Я больше не хочу никого искать.\n***\n"
               "4. Активируй Premium — будь в топе ⭐️.")


class TelegramLinksTest(unittest.TestCase):
    def test_selects_only_supported_telegram_routes(self):
        for link, peer in [
            ("https://t.me/example_bot", "@example_bot"),
            ("https://web.telegram.org/k/#-123456", "-123456"),
            ("https://web.telegram.org/k/#@ExampleBot", "@ExampleBot"),
        ]:
            with self.subTest(link=link):
                self.assertEqual(chat_url(link), f"https://web.telegram.org/k/#{peer}")
        for link in (
            "https://t.me.evil.org/example", "https://evil.org@t.me/example",
            "https://t.me/example?start=invitation", "https://t.me/+invite",
            "https://t.me/foo/bar", "https://t.me/share", "https://t.me:1234/example",
        ):
            with self.subTest(link=link), self.assertRaises(AdapterError):
                chat_url(link)


def bubble(mid, caption, *, photo=False, buttons=False, outgoing=False, peer=42, timestamp=None):
    direction = "is-out" if outgoing else "is-in"
    media = '<div class="attachment"><img class="media-photo" alt=""></div>' if photo else ""
    markup = keyboard() if buttons else ""
    if isinstance(timestamp, float) and timestamp.is_integer():
        timestamp = int(timestamp)
    sent_at = f' data-timestamp="{timestamp}"' if timestamp is not None else ""
    return (f'<div class="bubble {direction} {"photo" if photo else ""}" data-mid="{mid}" data-peer-id="{peer}"{sent_at}>'
            f'<div class="bubble-content"><div class="message">{caption}<span class="time">12:23</span></div>'
            f'{media}</div>{markup}</div>')


def keyboard():
    return ('<div class="reply-markup">'
            '<button class="reply-markup-button"><span class="reply-markup-button-text">Лайк</span></button>'
            '<button class="reply-markup-button"><span class="reply-markup-button-text">Пропуск</span></button></div>')


def view_keyboard():
    return ('<div class="reply-keyboard active is-shown"><div class="reply-markup">'
            '<button class="rp reply-markup-button is-first is-last">'
            f'<span class="reply-markup-button-text">{VIEW_LABEL}</span></button></div></div>')


def rich_reply_keyboard():
    labels = ("❤️⭐", "❤️", "💌📹🎤", "👎", "💤")
    controls = []
    for index, label in enumerate(labels):
        edge = " is-first" if index == 0 else " is-last" if index == len(labels) - 1 else ""
        controls.append(f'<button class="rp reply-markup-button{edge}">'
                        f'<span class="reply-markup-button-text">{label}</span></button>')
    return '<div class="reply-keyboard active is-shown"><div class="reply-markup">' + ''.join(controls) + '</div></div>'


def dismiss_keyboard(other="Расскажи больше"):
    return ('<div class="reply-keyboard active is-shown"><div class="reply-markup">'
            f'<button class="rp reply-markup-button is-first"><span class="reply-markup-button-text">{other}</span></button>'
            '<button class="rp reply-markup-button is-last"><span class="reply-markup-button-text">Не интересно</span></button>'
            '</div></div>')


def incoming_like_menu_keyboard():
    return '<div class="reply-keyboard active"><div class="reply-markup">' + ''.join(
        f'<button class="reply-markup-button"><span class="reply-markup-button-text">{label}</span></button>'
        for label in (RETURN_LABEL, "2", "3", "4")
    ) + '</div></div>'


def daily_cap_keyboard():
    return ('<div class="reply-keyboard active"><div class="reply-markup">'
            '<button class="reply-markup-button">Активируй Premium — будь в топе ⭐️</button>'
            f'<button class="reply-markup-button">{MAIN_MENU_LABEL}</button></div></div>')


def incoming_like_bundle(*, photo=True, href="#123456789", contact_prefix="", menu=RETURN_MENU):
    contact = (contact_prefix or "Отлично! Надеюсь хорошо проведете время 🙌<br><br>Начинай общаться 👉 ")
    return (bubble(20, "Елена, 24, Москва", photo=photo)
            + bubble(21, contact + f'<a href="{href}">Елена</a>') + bubble(22, menu))


def outgoing_big_emoji(mid, label="❤️", *, pending=False):
    state = " is-outgoing" if pending else " is-read"
    return (f'<div class="bubble emoji-big can-have-big-emoji is-message-empty has-floating-time '
            f'just-media hide-name is-out{state}" data-mid="{mid}" data-peer-id="42">'
            '<div class="bubble-content"><div class="attachment spoilers-container" aria-label="Open media">'
            f'<img class="emoji emoji-image" alt="{label}"></div><span class="time">12:23</span></div></div>')


def outgoing_animated_emoji(mid, label="❤️", *, pending=False):
    state = " is-outgoing" if pending else " is-read"
    return (f'<div class="bubble emoji-big can-have-big-emoji sticker sticker-animated is-message-empty '
            f'has-floating-time just-media hide-name is-out{state}" data-mid="{mid}" data-peer-id="42">'
            '<div class="bubble-content"><div class="attachment media-sticker-wrapper" '
            f'data-sticker-emoji="{label}"><canvas class="lottie"></canvas></div>'
            '<span class="time">12:23</span></div></div>')


class TelegramChatTest(unittest.IsolatedAsyncioTestCase):
    async def test_incoming_like_draft_links_are_saved_as_plain_profile_urls(self):
        for suffix in ("?text=Hello%20from%20the%20bot%21", "?text=Hello&amp;profile"):
            with self.subTest(suffix=suffix):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                await self.open(incoming_like_bundle(href="https://t.me/ExamplePerson" + suffix),
                                incoming_like_menu_keyboard())
                batch = await self.adapter.poll()
                self.assertEqual([p.telegram_url for p in batch.incoming_likes],
                                 ["https://t.me/ExamplePerson"])
                self.assertEqual(batch.continuation.kind, "incoming_likes")
                self.assertTrue(self.page.url.endswith('#42'))

    async def test_incoming_like_links_reject_other_link_types_and_ambiguous_parameters(self):
        for href in ("https://t.me/ExamplePerson?direct", "https://t.me/ExamplePerson?start=hello",
                     "https://t.me/ExamplePerson?text=one&amp;text=two",
                     "https://t.me/ExamplePerson?profile=other", "https://user:pass@t.me/ExamplePerson"):
            with self.subTest(href=href):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                await self.open(incoming_like_bundle(href=href), incoming_like_menu_keyboard())
                batch = await self.adapter.poll()
                self.assertEqual(batch.incoming_likes, ())
                self.assertIsNone(batch.continuation)

    async def test_incoming_like_bootstrap_collects_all_contiguous_pairs_only(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        earlier = (bubble(10, "Ольга, 26, Москва", photo=True)
                   + bubble(11, 'Отлично! Надеюсь хорошо проведете время 🙌 Начинай общаться 👉 '
                                '<a href="#234567890">Ольга</a>'))
        archived = earlier.replace('data-mid="10"', 'data-mid="1"').replace('data-mid="11"', 'data-mid="2"')
        await self.open(archived + bubble(3, RETURN_LABEL, outgoing=True)
                        + earlier + incoming_like_bundle(), incoming_like_menu_keyboard())
        batch = await self.adapter.poll()
        self.assertEqual([profile.id for profile in batch.incoming_likes], ["42:10", "42:20"])
        self.assertEqual(batch.continuation.kind, "incoming_likes")

    async def test_incoming_like_bootstrap_collects_earlier_pair_loaded_for_same_menu(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
        first = await self.adapter.poll()
        await self.page.locator('.bubbles-inner').evaluate(
            "(element,html)=>element.insertAdjacentHTML('afterbegin',html)",
            bubble(10, "Ольга, 26, Москва", photo=True)
            + bubble(11, 'Отлично! Надеюсь хорошо проведете время 🙌 Начинай общаться 👉 '
                         '<a href="#234567890">Ольга</a>'),
        )
        second = await self.adapter.poll()
        self.assertEqual([profile.id for profile in second.incoming_likes], ["42:10"])
        self.assertNotEqual(first.continuation.id, second.continuation.id)

    async def test_guard_proves_blocked_dispatch_and_fresh_card_can_be_liked(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        self.adapter.receipt_timeout = 0.15
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        card = (await self.adapter.poll()).card
        await self.page.evaluate("""()=>{
            window.clicks=0;
            document.addEventListener('click',()=>window.clicks++);
            document.addEventListener('click',()=>{
                document.querySelector('.bubble .message').textContent='Мария, 26, Москва';
            },{capture:true,once:true});
        }""")
        with self.assertRaises(ActionNotSent):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)
        fresh = (await self.adapter.poll()).card
        self.assertEqual(fresh.text, "Мария, 26, Москва")
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_animated_emoji(2),
        )
        await self.adapter.react(fresh.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_menu_history_loading_blocks_unsent_transition_then_collects_bundle(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        await self.open(bubble(19, MAIN_MENU_LABEL, outgoing=True) + bubble(22, RETURN_MENU),
                        incoming_like_menu_keyboard())
        prompt = (await self.adapter.poll()).continuation
        await self.page.evaluate("""html=>{
            window.clicks=0;
            document.addEventListener('click',()=>window.clicks++);
            document.addEventListener('click',()=>{
                document.querySelector('[data-mid="22"]').insertAdjacentHTML('beforebegin',html);
            },{capture:true,once:true});
        }""", incoming_like_bundle().removesuffix(bubble(22, RETURN_MENU)))
        with self.assertRaises(ActionNotSent):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)
        restored = await self.adapter.poll()
        self.assertEqual([profile.id for profile in restored.incoming_likes], ["42:20"])
        self.assertEqual(restored.continuation.kind, "incoming_likes")

    async def test_tg_daily_cap_current_unknown_and_future_dates_allow_main_menu_probe(self):
        for timestamp in (None, VIEW_NOW.timestamp(), VIEW_NOW.timestamp()+86400, 253402300800):
            with self.subTest(timestamp=timestamp):
                await self.page.clock.set_fixed_time(VIEW_NOW)
                self.adapter = TelegramAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?")
                await self.open(bubble(1, DAILY_CAP + "<br>Перейди на Premium и получи больше ❤️!",
                                       timestamp=timestamp), daily_cap_keyboard())
                await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
                prompt = (await self.adapter.poll()).continuation
                self.assertEqual(prompt.label, MAIN_MENU_LABEL)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_tg_daily_cap_normalizes_emoji_whitespace_and_ignores_profile_bio_quotes(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        await self.open(bubble(1, '  СЛИШКОМ   много <img alt="❤︎"> <br> за сегодня. Перейди на Premium!'),
                        daily_cap_keyboard())
        self.assertEqual((await self.adapter.poll()).continuation.label, MAIN_MENU_LABEL)
        for caption in ("Анна, 25, Москва. Цитата: " + DAILY_CAP,
                        DAILY_CAP + ", 25, Москва. Это имя анкеты"):
            with self.subTest(caption=caption):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                await self.open(bubble(1, caption, photo=True), rich_reply_keyboard())
                self.assertIsNotNone((await self.adapter.poll()).card)

    async def test_tg_daily_cap_queued_notice_preserves_match_and_identified_profile(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
        await self.append(bubble(23, DAILY_CAP, timestamp=VIEW_NOW.timestamp())
                          + bubble(24, "Есть взаимная симпатия!"))
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.poll()
        self.assertEqual([profile.id for profile in raised.exception.incoming_likes], ["42:20"])
        self.assertIn("Есть взаимная симпатия!", [message.text for message in raised.exception.messages])

    async def test_tg_daily_cap_old_notice_restarts_via_main_and_numbered_menu_without_premium(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!",
                                       stop_phrase="Лайки закончились?")
        self.adapter.receipt_timeout = 0.15
        await self.open(bubble(1, DAILY_CAP + " Приходи завтра.", timestamp=VIEW_NOW.timestamp()-86400),
                        daily_cap_keyboard())
        await self.page.evaluate("""data=>{
            window.actions=[];
            document.addEventListener('click',event=>{
                const button=event.target.closest('button');
                if(!button) return;
                const label=button.textContent.trim();
                window.actions.push(label);
                const step=data[window.actions.length-1];
                if(!step) return;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',step.rows);
                document.querySelector('.reply-keyboard').outerHTML=step.keyboard;
            });
        }""", [
            {"rows":bubble(2, MAIN_MENU_LABEL, outgoing=True) + bubble(3, RETURN_MENU),
             "keyboard":incoming_like_menu_keyboard()},
            {"rows":bubble(4, RETURN_LABEL, outgoing=True) + bubble(5, "Ирина, 27, Казань", photo=True),
             "keyboard":rich_reply_keyboard()},
            {"rows":outgoing_animated_emoji(6) + bubble(7, DAILY_CAP, timestamp=VIEW_NOW.timestamp())
                    + bubble(8, "Есть взаимная симпатия!"), "keyboard":daily_cap_keyboard()},
        ])
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=0.1,
        ))
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 0, 1))
        self.assertIn(DAILY_CAP, report.detail)
        self.assertNotIn("Лайки закончились?", report.detail)
        self.assertEqual(await self.page.evaluate("window.actions"), [MAIN_MENU_LABEL, RETURN_LABEL, "❤️"])

    async def test_tg_daily_cap_old_main_menu_is_revalidated_before_dispatch(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        await self.open(bubble(1, DAILY_CAP, timestamp=VIEW_NOW.timestamp()-86400), daily_cap_keyboard())
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        self.assertEqual((prompt.label, prompt.kind), (MAIN_MENU_LABEL, "profiles"))
        await self.page.locator('.bubble').evaluate(
            "(element,timestamp)=>element.dataset.timestamp=timestamp", str(int(VIEW_NOW.timestamp())))
        with self.assertRaises(ActionNotSent):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_tg_daily_cap_generic_restart_never_leaves_active_incoming_flow(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        await self.show_incoming_like_notice()
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_animated_emoji(13),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        await self.append(bubble(14, DAILY_CAP, timestamp=VIEW_NOW.timestamp()-86400))
        await self.page.locator('.reply-keyboard').evaluate("(element,html)=>element.outerHTML=html", daily_cap_keyboard())
        pending = await self.adapter.poll()
        self.assertTrue(pending.incoming_like_pending)
        self.assertIsNone(pending.continuation)
        await self.append(bubble(15, RETURN_MENU))
        await self.page.locator('.reply-keyboard').evaluate("(element,html)=>element.outerHTML=html", incoming_like_menu_keyboard())
        self.assertIsNone((await self.adapter.poll()).continuation)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def show_incoming_like_notice(self, *, suffix="", before_notice=""):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        self.adapter.receipt_timeout = 0.15
        await self.open(bubble(10, "Анна, 25, Москва", photo=True) + before_notice
                        + bubble(12, INCOMING_LIKE_NOTICE + suffix), rich_reply_keyboard())
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")

    async def test_incoming_like_notice_binds_question_and_requires_confirmed_like(self):
        await self.show_incoming_like_notice()
        batch = await self.adapter.poll()
        self.assertIsNotNone(batch.card)
        self.assertEqual(batch.card.text, "Анна, 25, Москва")
        self.assertTrue(batch.card.force_like)
        self.assertTrue(batch.incoming_like_pending)
        self.assertEqual(batch.messages, ())
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_animated_emoji(13),
        )
        await self.adapter.react(batch.card.id, Reaction.LIKE)
        after = await self.adapter.poll()
        self.assertIsNone(after.card)
        self.assertTrue(after.incoming_like_pending)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_incoming_like_current_bundle_is_collected_before_return_and_normal_likes_resume(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", output_dir=Path("/tmp/fixture-report"))
        self.adapter.receipt_timeout = 0.15
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
        with patch("auto_liker.adapters.telegram.capture_profile_photos", new_callable=AsyncMock,
                   return_value=("/tmp/fixture-report/42-20.jpg",)) as capture:
            batch = await self.adapter.poll()
            self.assertEqual([(profile.id, profile.text, profile.telegram_url, profile.photo_paths)
                              for profile in batch.incoming_likes],
                             [("42:20", "Елена, 24, Москва", "https://web.telegram.org/k/#123456789",
                               ("/tmp/fixture-report/42-20.jpg",))])
            self.assertIsNone(batch.card)
            self.assertTrue(batch.incoming_like_pending)
            self.assertEqual((batch.continuation.label, batch.continuation.kind), (RETURN_LABEL, "incoming_likes"))
            again = await self.adapter.poll()
            self.assertEqual(again.incoming_likes, ())
            capture.assert_awaited_once_with(
                self.page, "42", "#42", "20", Path("/tmp/fixture-report"),
                expected_text="Елена, 24, Москва", expected_timestamp=None,
            )
        await self.page.get_by_role("button", name=RETURN_LABEL, exact=True).evaluate(
            "(button,data)=>button.onclick=()=>{document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);"
            "document.querySelector('.reply-keyboard').outerHTML=data.keyboard}",
            {"rows":bubble(23, RETURN_LABEL, outgoing=True) + bubble(24, "Анна, 25, Москва", photo=True),
             "keyboard":rich_reply_keyboard()},
        )
        await self.adapter.advance(batch.continuation.id, batch.continuation.label)
        after = await self.adapter.poll()
        self.assertFalse(after.incoming_like_pending)
        self.assertEqual(after.incoming_likes, ())
        self.assertEqual(after.card.text, "Анна, 25, Москва")

    async def test_incoming_like_autoreveal_waits_without_reacting_to_liker_photo(self):
        await self.show_incoming_like_notice()
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_animated_emoji(13) + bubble(20, "Елена, 24, Москва", photo=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        waiting = await self.adapter.poll()
        self.assertIsNone(waiting.card)
        self.assertTrue(waiting.incoming_like_pending)
        await self.append(bubble(21, 'Отлично! Надеюсь хорошо проведете время 🙌<br>Начинай общаться 👉 '
                                     '<a href="#123456789">Елена</a>') + bubble(22, RETURN_MENU))
        await self.page.locator('.reply-keyboard').evaluate(
            "(element,html)=>element.outerHTML=html", incoming_like_menu_keyboard())
        revealed = await self.adapter.poll()
        self.assertEqual([profile.id for profile in revealed.incoming_likes], ["42:20"])
        self.assertTrue(revealed.incoming_like_pending)
        self.assertEqual(revealed.continuation.kind, "incoming_likes")
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_incoming_like_archived_bundle_is_not_harvested_after_return_or_new_feed(self):
        for suffix, keyboard_html in (
            (bubble(23, RETURN_LABEL, outgoing=True), incoming_like_menu_keyboard()),
            (bubble(23, "Анна, 25, Москва", photo=True), rich_reply_keyboard()),
        ):
            with self.subTest(suffix=suffix):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                await self.open(incoming_like_bundle() + suffix, keyboard_html)
                batch = await self.adapter.poll()
                self.assertEqual(batch.incoming_likes, ())
                self.assertFalse(batch.incoming_like_pending)
                self.assertIsNone(batch.continuation)

    async def test_incoming_like_bootstrap_requires_adjacent_reveal_contact_and_numbered_menu(self):
        for rows in (
            incoming_like_bundle(contact_prefix="Реклама. Начинай общаться 👉 "),
            incoming_like_bundle(href="https://evil.invalid/#123456789"),
            incoming_like_bundle(href="#-123456789"),
            incoming_like_bundle(menu="1. Купить рекламу. 2. Моя анкета."),
            incoming_like_bundle().replace(bubble(21, 'Отлично! Надеюсь хорошо проведете время 🙌<br><br>Начинай общаться 👉 '
                                                       '<a href="#123456789">Елена</a>'),
                                           bubble(21, "Другое сообщение") + bubble(215, "Текст")),
        ):
            with self.subTest(rows=rows):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                await self.open(rows, incoming_like_menu_keyboard())
                batch = await self.adapter.poll()
                self.assertEqual(batch.incoming_likes, ())
                self.assertFalse(batch.incoming_like_pending)
                self.assertIsNone(batch.continuation)

    async def test_incoming_like_text_only_profile_and_actual_public_username_are_reported(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        await self.open(incoming_like_bundle(photo=False, href="https://t.me/ExamplePerson"), incoming_like_menu_keyboard())
        batch = await self.adapter.poll()
        self.assertEqual([(profile.telegram_url, profile.photo_paths) for profile in batch.incoming_likes],
                         [("https://t.me/ExamplePerson", ())])
        self.assertEqual(batch.continuation.kind, "incoming_likes")

    async def test_incoming_like_return_revalidates_contact_menu_and_keyboard(self):
        for mutation in (
            "document.querySelector('[data-mid=\"20\"] .message').textContent='Другая, 24, Москва'",
            "document.querySelector('[data-mid=\"21\"] a').href='#987654321'",
            "document.querySelector('[data-mid=\"22\"] .message').textContent='Другое меню'",
            "document.querySelector('.reply-keyboard button').dataset.payload='changed'",
        ):
            with self.subTest(mutation=mutation):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
                await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
                prompt = (await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                await self.page.evaluate(mutation)
                with self.assertRaises(AdapterError):
                    await self.adapter.advance(prompt.id, prompt.label)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_incoming_like_return_requires_outgoing_receipt_and_never_retries(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        self.adapter.receipt_timeout = 0.12
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.page.get_by_role("button", name=RETURN_LABEL, exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(23, "Анна, 25, Москва", photo=True),
        )
        with self.assertRaises(ActionUncertain) as raised:
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual([profile.id for profile in raised.exception.incoming_likes], ["42:20"])
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_incoming_like_bundle_survives_same_batch_limit_and_photo_capture_error(self):
        await self.show_incoming_like_notice()
        self.adapter.stop_phrase = "Лайки закончились?"
        # Reopen so the observer receives the configured stop phrase.
        await self.open(bubble(10, "Анна, 25, Москва", photo=True) + bubble(12, INCOMING_LIKE_NOTICE), rich_reply_keyboard())
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_animated_emoji(13) + incoming_like_bundle() + bubble(23, "Лайки закончились?"),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.poll()
        self.assertEqual([profile.id for profile in raised.exception.incoming_likes], ["42:20"])
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", output_dir=Path("/tmp/fixture-report"))
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
        with patch("auto_liker.adapters.telegram.capture_profile_photos", new_callable=AsyncMock,
                   side_effect=AdapterError("Фото не удалось сохранить.")):
            with self.assertRaises(AdapterError) as failed:
                await self.adapter.poll()
        self.assertEqual([(profile.id, profile.telegram_url) for profile in failed.exception.incoming_likes],
                         [("42:20", "https://web.telegram.org/k/#123456789")])

    async def test_incoming_like_contact_change_during_photo_capture_stops_before_return(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", output_dir=Path("/tmp/fixture-report"))
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())

        async def capture(*args, **kwargs):
            await self.page.locator('[data-mid="21"] a').evaluate("anchor=>anchor.href='#987654321'")
            return ("/tmp/fixture-report/42-20.jpg",)

        with patch("auto_liker.adapters.telegram.capture_profile_photos", side_effect=capture):
            with self.assertRaises(AdapterError) as raised:
                await self.adapter.poll()
        self.assertEqual([profile.photo_paths for profile in raised.exception.incoming_likes], [()])
        self.assertIsNone(self.adapter._continuation)

    async def test_incoming_like_photo_capture_interrupt_preserves_partial_profile_and_drained_messages(self):
        for interrupted in (asyncio.CancelledError, KeyboardInterrupt):
            with self.subTest(interrupted=interrupted):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!",
                                               output_dir=Path("/tmp/fixture-report"))
                await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())
                await self.append(bubble(23, "Есть взаимная симпатия!"))
                with patch("auto_liker.adapters.telegram.capture_profile_photos", new_callable=AsyncMock,
                           side_effect=interrupted()):
                    with self.assertRaises(interrupted) as caught:
                        await self.adapter.poll()
                self.assertEqual([(profile.id, profile.telegram_url, profile.photo_paths)
                                  for profile in caught.exception.incoming_likes],
                                 [("42:20", "https://web.telegram.org/k/#123456789", ())])
                self.assertEqual([message.text for message in caught.exception.messages], ["Есть взаимная симпатия!"])

    async def test_incoming_like_lazy_photo_source_can_finish_loading_during_capture(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", output_dir=Path("/tmp/fixture-report"))
        await self.open(incoming_like_bundle(), incoming_like_menu_keyboard())

        async def capture(*args, **kwargs):
            await self.page.locator('[data-mid="20"] img.media-photo').evaluate(
                "image=>image.src='blob:https://web.telegram.org/loaded-photo'")
            return ("/tmp/fixture-report/42-20.jpg",)

        with patch("auto_liker.adapters.telegram.capture_profile_photos", side_effect=capture):
            batch = await self.adapter.poll()
        self.assertEqual([profile.photo_paths for profile in batch.incoming_likes],
                         [("/tmp/fixture-report/42-20.jpg",)])
        self.assertEqual(batch.continuation.kind, "incoming_likes")

    async def test_incoming_like_session_collects_returns_then_resumes_normal_reactions(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!",
                                       stop_phrase="Лайки закончились?")
        self.adapter.receipt_timeout = 0.15
        await self.open(bubble(10, "Анна, 25, Москва", photo=True) + bubble(12, INCOMING_LIKE_NOTICE),
                        rich_reply_keyboard())
        await self.page.evaluate("""data=>{
            window.actions=[];
            document.addEventListener('click',event=>{
                const button=event.target.closest('button');
                if(!button) return;
                const label=button.textContent.trim();
                window.actions.push(label);
                const step=data[window.actions.length-1];
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',step.rows);
                document.querySelector('.reply-keyboard').outerHTML=step.keyboard;
            });
        }""", [
            {"rows":outgoing_animated_emoji(13) + incoming_like_bundle(), "keyboard":incoming_like_menu_keyboard()},
            {"rows":bubble(23, RETURN_LABEL, outgoing=True) + bubble(24, "Ирина, 27, Казань", photo=True),
             "keyboard":rich_reply_keyboard()},
            {"rows":outgoing_animated_emoji(25) + bubble(26, "Лайки закончились?"),
             "keyboard":rich_reply_keyboard()},
        ])
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", excluded_words=("Анна",), stop_phrase="Лайки закончились?",
            reaction_delay=0.001, poll_interval=0.001, idle_timeout=0.1,
        ))
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 2, 0, 0))
        self.assertEqual([profile.id for profile in report.incoming_likes], ["42:20"])
        self.assertEqual(await self.page.evaluate("window.actions"), ["❤️", RETURN_LABEL, "❤️"])

    async def test_incoming_like_notice_requires_exact_tail_and_immediate_question(self):
        for suffix, before_notice in (
            (" — реклама", ""),
            ("", bubble(11, "Лайк", outgoing=True)),
            ("", bubble(11, "Другое сообщение")),
            ("", bubble(11, "Есть взаимная симпатия!")),
        ):
            with self.subTest(suffix=suffix, before_notice=before_notice):
                await self.show_incoming_like_notice(suffix=suffix, before_notice=before_notice)
                batch = await self.adapter.poll()
                self.assertIsNone(batch.card)
                self.assertFalse(batch.incoming_like_pending)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)
        await self.show_incoming_like_notice()
        await self.append(bubble(13, "Есть взаимная симпатия!"))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_incoming_like_notice_revalidates_question_notice_and_keyboard(self):
        for mutation in (
            "document.querySelector('[data-mid=\"10\"] .message').textContent='Другая анкета'",
            "document.querySelector('[data-mid=\"12\"] .message').textContent='Другое уведомление'",
            "document.querySelector('[data-mid=\"12\"]').dataset.mid='14'",
            "document.querySelector('.reply-keyboard button').dataset.payload='changed'",
            "document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend','<div class=\"bubble is-out is-outgoing\" data-peer-id=\"42\" data-mid=\"13.0001\"></div>')",
        ):
            with self.subTest(mutation=mutation):
                await self.show_incoming_like_notice()
                card = (await self.adapter.poll()).card
                self.assertIsNotNone(card)
                await self.page.evaluate(mutation)
                with self.assertRaises(AdapterError):
                    await self.adapter.react(card.id, Reaction.LIKE)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_incoming_like_notice_cannot_submit_dislike(self):
        await self.show_incoming_like_notice()
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.DISLIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_incoming_like_notice_new_profile_does_not_confirm_or_retry_like(self):
        await self.show_incoming_like_notice()
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(13, "Следующая анкета", photo=True),
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_animated_emoji_text_reply_is_confirmed_and_final_counts_are_kept(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!",
                                       stop_phrase="Лайки закончились?")
        self.adapter.receipt_timeout = 0.2
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_animated_emoji(2) + bubble(3, "Есть взаимная симпатия!")
            + bubble(4, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()),
        )
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1,
        ), wall_clock=lambda: VIEW_NOW)
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 0, 1))

    async def test_animated_emoji_waits_for_ack_during_static_image_replacement(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        self.adapter.receipt_timeout = 0.5
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.pending);
                setTimeout(()=>document.querySelector('.bubble[data-mid="2"]').outerHTML=data.confirmed,50);
            }""", {"pending": outgoing_big_emoji(2, pending=True), "confirmed": outgoing_animated_emoji(2)},
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertTrue(await self.page.locator('.bubble[data-mid="2"] .media-sticker-wrapper').count())

    async def test_animated_emoji_ordinary_stickers_pending_and_ambiguous_metadata_do_not_ack(self):
        for rendered in (
            outgoing_animated_emoji(2).replace('emoji-big ', ''),
            outgoing_animated_emoji(2, pending=True),
            outgoing_animated_emoji(2, "❤️⭐"),
            outgoing_animated_emoji(2).replace('<span class="time">',
                '<div class="attachment media-sticker-wrapper" data-sticker-emoji="❤️"></div><span class="time">'),
        ):
            with self.subTest(rendered=rendered):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                self.adapter.receipt_timeout = 0.12
                await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
                card = (await self.adapter.poll()).card
                await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
                    "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
                    rendered,
                )
                with self.assertRaises(ActionUncertain):
                    await self.adapter.react(card.id, Reaction.LIKE)

    async def show_dismiss_menu(self, *, caption="Совет от Дайвинчика", photo=False, other="Расскажи больше"):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!",
                                       stop_phrase="Лайки закончились?", is_premium=False)
        self.adapter.receipt_timeout = 0.2
        await self.open(bubble(1, caption, photo=photo, timestamp=VIEW_NOW.timestamp()), dismiss_keyboard(other))
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")

    async def test_dismiss_advertisement_then_big_emoji_like_preserves_separate_counts(self):
        await self.show_dismiss_menu()
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        self.assertEqual(prompt.label, "Не интересно")
        await self.page.get_by_role("button", name="Не интересно", exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.navigation);
                document.querySelector('.reply-keyboard').outerHTML=data.keyboard;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.profile);
                document.querySelectorAll('.reply-keyboard button')[1].onclick=()=>{
                    document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.final);
                };
            }""",
            {"navigation": bubble(2, "Не интересно", outgoing=True, timestamp=VIEW_NOW.timestamp()),
             "keyboard": rich_reply_keyboard(), "profile": bubble(3, "Анна, 25, Москва", photo=True),
             "final": outgoing_big_emoji(4) + bubble(5, "Есть взаимная симпатия!")
                      + bubble(6, "Лайки закончились?", timestamp=VIEW_NOW.timestamp())},
        )
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1,
        ), wall_clock=lambda: VIEW_NOW)
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 0, 1))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_dismiss_uses_exact_label_with_variable_neighboring_buttons(self):
        for other in ("Расскажи больше", "Открыть предложение", "Другая кнопка"):
            with self.subTest(other=other):
                await self.show_dismiss_menu(other=other)
                batch = await self.adapter.poll()
                self.assertEqual(batch.continuation.label, "Не интересно")
                self.assertIsNone(batch.card)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_dismiss_does_not_replace_profile_or_known_match_actions(self):
        for caption, photo in (("Анна, 25, Москва", False), ("Анна, 25, Москва", True),
                               ("", True), ("Есть взаимная симпатия!", False),
                               ("Есть взаимная симпатия!", True)):
            with self.subTest(caption=caption, photo=photo):
                await self.show_dismiss_menu(caption=caption, photo=photo)
                self.assertIsNone((await self.adapter.poll()).continuation)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)
        await self.show_dismiss_menu(caption="Рекламное предложение", photo=True)
        self.assertEqual((await self.adapter.poll()).continuation.label, "Не интересно")

    async def test_dismiss_rejects_disabled_duplicate_link_icon_or_pending_buttons(self):
        for mutation in (
            "document.querySelectorAll('.reply-keyboard button')[1].disabled=true",
            "document.querySelector('.reply-markup').append(document.querySelectorAll('.reply-keyboard button')[1].cloneNode(true))",
            "document.querySelectorAll('.reply-keyboard button')[1].insertAdjacentHTML('beforeend','<i class=\"reply-markup-button-icon\"></i>')",
            "document.querySelectorAll('.reply-keyboard button')[1].outerHTML='<a href=\"/other\"><button class=\"reply-markup-button\">Не интересно</button></a>'",
            "document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend','<div class=\"bubble is-out is-outgoing\" data-peer-id=\"42\" data-mid=\"2.0001\"></div>')",
        ):
            with self.subTest(mutation=mutation):
                await self.show_dismiss_menu()
                await self.page.evaluate(mutation)
                self.assertIsNone((await self.adapter.poll()).continuation)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_dismiss_revalidates_source_keyboard_and_selected_peer_before_dispatch(self):
        for mutation in (
            "document.querySelector('.message').textContent='Другое сообщение'",
            "document.querySelectorAll('.reply-keyboard button')[1].dataset.payload='changed'",
            "location.hash='#9876'",
        ):
            with self.subTest(mutation=mutation):
                await self.show_dismiss_menu()
                prompt = (await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                await self.page.evaluate(mutation)
                with self.assertRaises(AdapterError):
                    await self.adapter.advance(prompt.id, prompt.label)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_dismiss_needs_confirmed_outgoing_and_never_repeats_uncertain_click(self):
        await self.show_dismiss_menu()
        self.adapter.receipt_timeout = 0.12
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.page.get_by_role("button", name="Не интересно", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(2, "Анна, 25, Москва", photo=True),
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id, prompt.label)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_dismiss_new_limit_wins_and_preserves_match_before_dispatch(self):
        await self.show_dismiss_menu()
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.append(bubble(2, "Есть взаимная симпатия!")
                          + bubble(3, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()))
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertIn("Есть взаимная симпатия!", [message.text for message in caught.exception.messages])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_big_emoji_outgoing_confirms_plain_heart_and_retains_final_limit_and_match(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(
            self.page, "❤️", "👎", "Есть взаимная симпатия!", stop_phrase="Лайки закончились?",
        )
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        initial = (await self.adapter.poll()).card
        self.assertEqual(initial.text, "Анна, 25, Москва")
        self.assertTrue(initial.has_photo)
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_big_emoji(2) + bubble(3, "Есть взаимная симпатия!", timestamp=VIEW_NOW.timestamp())
            + bubble(4, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()),
        )
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1,
        ), wall_clock=lambda: VIEW_NOW)
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 0, 1))
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_big_emoji_arbitrary_photo_sticker_and_unverified_alt_do_not_confirm(self):
        examples = (
            '<div class="bubble photo is-out" data-mid="2" data-peer-id="42">'
            '<div class="bubble-content"><div class="attachment"><img alt="❤️"></div></div></div>',
            outgoing_big_emoji(2).replace('class="emoji emoji-image"', 'class="sticker"'),
            outgoing_big_emoji(2).replace('emoji-big ', ''),
            outgoing_big_emoji(2).replace('class="attachment spoilers-container" aria-label="Open media"',
                                          'class="attachment"'),
            outgoing_big_emoji(2).replace('</div><span class="time">',
                                          '<img class="emoji emoji-image" alt="❤️"></div><span class="time">'),
            outgoing_big_emoji(2, "❤️⭐"),
        )
        for rendered in examples:
            with self.subTest(rendered=rendered):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎")
                self.adapter.receipt_timeout = 0.12
                await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
                card = (await self.adapter.poll()).card
                await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
                await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
                    "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
                    rendered,
                )
                with self.assertRaises(ActionUncertain):
                    await self.adapter.react(card.id, Reaction.LIKE)
                with self.assertRaises(AdapterError):
                    await self.adapter.react(card.id, Reaction.LIKE)
                self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_big_emoji_pending_outgoing_is_not_a_confirmed_reply(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        self.adapter.receipt_timeout = 0.12
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        card = (await self.adapter.poll()).card
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            outgoing_big_emoji(2, pending=True),
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_big_emoji_reply_confirms_only_after_pending_class_is_removed(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        self.adapter.receipt_timeout = 0.5
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        card = (await self.adapter.poll()).card
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        await self.page.get_by_role("button", name="❤️", exact=True).evaluate(
            """(button,html)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html);
                setTimeout(()=>document.querySelector('.bubble[data-mid="2"]').classList.remove('is-outgoing'),50);
            }""", outgoing_big_emoji(2, "❤", pending=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertFalse(await self.page.locator('.bubble[data-mid="2"]').evaluate("element=>element.classList.contains('is-outgoing')"))
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_big_emoji_fallback_never_changes_incoming_text_or_photo_flags(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        await self.append(outgoing_big_emoji(2).replace(' is-out ', ' is-in ')
                          + bubble(3, "Новая анкета", photo=True))
        messages = (await self.adapter.poll()).messages
        self.assertEqual([(message.text, message.has_photo, message.incoming) for message in messages],
                         [("", False, True), ("Новая анкета", True, True)])

    async def test_premium_flag_requires_an_actual_boolean(self):
        for value in ("false", "true", 0, 1, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                TelegramAdapter(self.page, "❤️", "👎", is_premium=value)

    async def test_premium_true_allows_readonly_login_open_and_inspection_but_blocks_actions(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", is_premium=True)
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        await self.adapter.login()
        await self.adapter.open_chat("https://web.telegram.org/k/#42")
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        buttons = await self.adapter.inspect_buttons()
        self.assertEqual([button.label for button in buttons], ["❤️⭐", "❤️", "💌📹🎤", "👎", "💤"])
        for operation in (lambda: self.adapter.poll(),
                          lambda: self.adapter.react("unoffered", Reaction.LIKE),
                          lambda: self.adapter.advance("unoffered", VIEW_LABEL)):
            with self.subTest(operation=operation), self.assertRaises(AdapterError) as caught:
                await operation()
            self.assertIn("premium", str(caught.exception).casefold())
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_premium_false_rich_reply_layout_uses_only_plain_heart_and_outgoing_receipt(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", is_premium=False)
        await self.open(bubble(1, "Анна, 25, Москва", photo=True), rich_reply_keyboard())
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        await self.page.locator('.reply-keyboard').evaluate(
            """(root,html)=>{
                window.sent=[];
                for(const button of root.querySelectorAll('button')) button.onclick=()=>{
                    window.sent.push(button.textContent);
                    document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html);
                };
            }""", bubble(2, "❤️", outgoing=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.sent"), ["❤️"])

    async def test_view_inspection_with_current_limit_lists_buttons_without_draining_notifications(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", "Есть взаимная симпатия!",
                                       stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Лайки закончились?"), view_keyboard())
        await self.append(bubble(2, "Есть взаимная симпатия!") + bubble(3, "Лайки закончились?"))
        buttons = await self.adapter.inspect_buttons()
        self.assertEqual([(button.label, button.kind) for button in buttons], [(VIEW_LABEL, "reply")])
        batch = await self.adapter.poll()
        self.assertEqual(batch.continuation.label, VIEW_LABEL)
        self.assertIn("Есть взаимная симпатия!", [message.text for message in batch.messages])
        self.assertFalse(next(message for message in batch.messages
                              if message.text == "Лайки закончились?").stop_confirmed)

    async def test_view_inspection_refuses_wrong_peer(self):
        await self.open(bubble(1, "Можно смотреть анкеты"), view_keyboard())
        await self.page.evaluate("location.hash='#9876'")
        with self.assertRaises(AdapterError):
            await self.adapter.inspect_buttons()

    async def test_view_inspection_refuses_manual_dialog_even_with_current_limit(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Лайки закончились?"), view_keyboard())
        await self.page.evaluate("document.body.insertAdjacentHTML('beforeend','<div role=dialog>Проверка безопасности</div>')")
        with self.assertRaises(ManualCheckRequired):
            await self.adapter.inspect_buttons()

    async def show_view_menu(self, text="Можно смотреть анкеты", *, timestamp=None,
                             now=VIEW_NOW, timezone_name="Europe/Moscow"):
        await self.page.clock.set_fixed_time(now)
        self.adapter = TelegramAdapter(
            self.page, "Лайк", "Пропуск", "Есть взаимная симпатия!",
            stop_phrase="Лайки закончились?", timezone_name=timezone_name, view_label=VIEW_LABEL,
        )
        await self.open(bubble(10, text, timestamp=timestamp), view_keyboard())
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")

    async def test_view_menu_navigation_counts_only_confirmed_like_and_keeps_final_match(self):
        await self.show_view_menu()
        prompt = (await self.adapter.poll()).continuation
        self.assertEqual(prompt.label, VIEW_LABEL)
        self.assertIsNone((await self.adapter.poll()).card)
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.navigation);
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.profile);
                document.querySelector('.reply-keyboard .reply-markup-button').onclick=()=>{
                    document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.final);
                };
            }""",
            {"navigation": bubble(11, VIEW_LABEL, outgoing=True, timestamp=VIEW_NOW.timestamp()),
             "keyboard": keyboard(), "profile": bubble(12, "Анна, 25, Москва", timestamp=VIEW_NOW.timestamp()),
             "final": bubble(13, "Лайк", outgoing=True, timestamp=VIEW_NOW.timestamp())
                      + bubble(14, "Есть взаимная симпатия!", timestamp=VIEW_NOW.timestamp())
                      + bubble(15, "Лайки закончились?", timestamp=VIEW_NOW.timestamp())},
        )
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1,
        ), wall_clock=lambda: VIEW_NOW)
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 0, 1))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_view_unknown_today_and_future_daily_limit_allow_probe(self):
        for timestamp in (None, "invalid", VIEW_NOW.timestamp(),
                          datetime(2026, 11, 20, 12, tzinfo=timezone.utc).timestamp()):
            with self.subTest(timestamp=timestamp):
                await self.show_view_menu("Лайки закончились?", timestamp=timestamp)
                self.assertEqual((await self.adapter.poll()).continuation.label, VIEW_LABEL)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_far_future_timestamp_does_not_look_like_previous_day(self):
        await self.show_view_menu("Лайки закончились?", timestamp=253402300800)
        self.assertEqual((await self.adapter.poll()).continuation.label, VIEW_LABEL)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_transient_profile_with_stale_menu_keyboard_does_not_restart(self):
        for caption, photo in (("Новая анкета", True), ("Анна, 25, Москва", False)):
            with self.subTest(photo=photo):
                await self.show_view_menu()
                await self.append(bubble(11, caption, photo=photo))
                pending = await self.adapter.poll()
                self.assertIsNone(pending.continuation)
                self.assertIsNone(pending.card)
                await self.page.locator('.reply-keyboard').evaluate("(element,html)=>element.innerHTML=html", keyboard())
                ready = await self.adapter.poll()
                self.assertIsNone(ready.continuation)
                self.assertEqual(ready.card.text, caption)
                self.assertEqual(ready.card.has_photo, photo)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_previous_day_stop_with_try_later_allows_known_view_button(self):
        await self.show_view_menu(
            "Лайки закончились? Попробуйте позже.",
            timestamp=datetime(2026, 11, 18, 12, tzinfo=timezone.utc).timestamp(),
        )
        prompt = (await self.adapter.poll()).continuation
        self.assertEqual(prompt.label, VIEW_LABEL)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_previous_day_navigation_is_revalidated_after_midnight(self):
        await self.show_view_menu(
            "Лайки закончились?", timestamp=datetime(2026, 11, 18, 12, tzinfo=timezone.utc).timestamp(),
        )
        prompt = (await self.adapter.poll()).continuation
        await self.page.clock.set_fixed_time(datetime(2026, 11, 20, 12, tzinfo=timezone.utc))
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_pending_outgoing_blocks_navigation_until_removed(self):
        await self.show_view_menu()
        pending = bubble(11, "Отправляется", outgoing=True).replace('bubble is-out', 'bubble is-out is-outgoing')
        await self.append(pending)
        batch = await self.adapter.poll()
        self.assertIsNone(batch.continuation)
        self.assertIsNone(batch.card)
        await self.page.locator('.bubble[data-mid="11"]').evaluate("element=>element.remove()")
        self.assertEqual((await self.adapter.poll()).continuation.label, VIEW_LABEL)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_daily_limit_probe_is_independent_of_calendar_timezone(self):
        now = datetime(2026, 11, 19, 0, 30, tzinfo=timezone.utc)
        timestamp = datetime(2026, 11, 18, 21, 30, tzinfo=timezone.utc).timestamp()
        await self.show_view_menu("Лайки закончились?", timestamp=timestamp, now=now)
        self.assertEqual((await self.adapter.poll()).continuation.label, VIEW_LABEL)
        await self.show_view_menu("Лайки закончились?", timestamp=timestamp, now=now, timezone_name="UTC")
        self.assertEqual((await self.adapter.poll()).continuation.label, VIEW_LABEL)

    async def test_view_probe_stops_only_on_new_fresh_limit_including_minute_tolerance(self):
        for offset in (-60, 0, 90):
            with self.subTest(offset=offset):
                await self.show_view_menu("Лайки закончились?", timestamp=VIEW_NOW.timestamp())
                prompt = (await self.adapter.poll()).continuation
                await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
                    "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
                    bubble(11, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()+offset),
                )
                await self.adapter.advance(prompt.id, prompt.label)
                with self.assertRaises(RateLimited) as caught:
                    await self.adapter.poll()
                self.assertTrue(next(message for message in caught.exception.messages
                                     if message.id == "42:11").stop_confirmed)
                self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_view_probe_ignores_same_day_older_limit_and_likes_new_card(self):
        await self.show_view_menu("Лайки закончились?", timestamp=VIEW_NOW.timestamp())
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
                document.querySelector('.reply-keyboard button').onclick=()=>
                    document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.receipt);
            }""",
            {"rows":bubble(11, VIEW_LABEL, outgoing=True)
                     + bubble(12, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()-61)
                     + bubble(13, "Анна, 25, Москва"),
             "keyboard":keyboard(), "receipt":bubble(14, "Лайк", outgoing=True)},
        )
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", like_limit=1, stop_phrase="Лайки закончились?",
            reaction_delay=0.001, poll_interval=0.001, idle_timeout=0.1,
        ), wall_clock=lambda: VIEW_NOW)
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 1))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_view_probe_does_not_treat_retimestampped_original_as_new_response(self):
        await self.show_view_menu("Лайки закончились?", timestamp=VIEW_NOW.timestamp()-86400)
        prompt = (await self.adapter.poll()).continuation
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('[data-mid="10"]').dataset.timestamp=data.timestamp;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
            }""", {"timestamp":str(int(VIEW_NOW.timestamp())),
                     "rows":bubble(11, VIEW_LABEL, outgoing=True) + bubble(12, "Анна, 25, Москва"),
                     "keyboard":keyboard()},
        )
        await self.adapter.advance(prompt.id, prompt.label)
        batch = await self.adapter.poll()
        self.assertEqual(batch.card.text, "Анна, 25, Москва")
        self.assertTrue(all(message.stop_confirmed is False for message in batch.messages
                            if message.text == "Лайки закончились?"))

    async def test_view_probe_undated_new_limit_reports_missing_time(self):
        await self.show_view_menu("Лайки закончились?", timestamp=VIEW_NOW.timestamp())
        prompt = (await self.adapter.poll()).continuation
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(11, VIEW_LABEL, outgoing=True) + bubble(12, "Лайки закончились?"),
        )
        await self.adapter.advance(prompt.id, prompt.label)
        with self.assertRaises(AdapterError) as caught:
            await self.adapter.poll()
        self.assertNotIsInstance(caught.exception, RateLimited)
        self.assertIn("время", str(caught.exception).lower())

    async def test_view_probe_undated_limit_preserves_confirmed_last_like(self):
        await self.show_view_menu("Лайки закончились?", timestamp=VIEW_NOW.timestamp())
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
                document.querySelector('.reply-keyboard button').onclick=()=>
                    document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.receipt);
            }""", {"rows":bubble(11, VIEW_LABEL, outgoing=True) + bubble(12, "Анна, 25, Москва"),
                     "keyboard":keyboard(), "receipt":bubble(13, "Лайк", outgoing=True)
                                                       + bubble(14, "Лайки закончились?")},
        )
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", stop_phrase="Лайки закончились?",
            reaction_delay=0.001, poll_interval=0.001, idle_timeout=0.1,
        ), wall_clock=lambda:VIEW_NOW)
        self.assertEqual((report.status, report.likes), (RunStatus.ERROR, 1))
        self.assertIn("время", report.detail)

    async def test_view_probe_reference_is_actual_dispatch_not_first_poll(self):
        await self.show_view_menu("Лайки закончились?", timestamp=VIEW_NOW.timestamp())
        prompt = (await self.adapter.poll()).continuation
        await self.page.clock.set_fixed_time(datetime.fromtimestamp(VIEW_NOW.timestamp()+300, timezone.utc))
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
            }""", {"rows":bubble(11, VIEW_LABEL, outgoing=True)
                              + bubble(12, "Лайки закончились?", timestamp=VIEW_NOW.timestamp())
                              + bubble(13, "Анна, 25, Москва"), "keyboard":keyboard()},
        )
        await self.adapter.advance(prompt.id, prompt.label)
        batch = await self.adapter.poll()
        self.assertEqual(batch.card.text, "Анна, 25, Москва")
        self.assertFalse(next(message for message in batch.messages if message.id=="42:12").stop_confirmed)

    async def test_tg_daily_cap_final_numbered_dispatch_resets_reference(self):
        await self.page.clock.set_fixed_time(VIEW_NOW)
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", stop_phrase="Лайки закончились?")
        await self.open(bubble(1, DAILY_CAP, timestamp=VIEW_NOW.timestamp()), daily_cap_keyboard())
        prompt = (await self.adapter.poll()).continuation
        await self.page.get_by_role("button", name=MAIN_MENU_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);
                document.querySelector('.reply-keyboard').outerHTML=data.keyboard;
            }""", {"rows":bubble(2, MAIN_MENU_LABEL, outgoing=True) + bubble(3, RETURN_MENU),
                     "keyboard":incoming_like_menu_keyboard()},
        )
        await self.adapter.advance(prompt.id, prompt.label)
        numbered = (await self.adapter.poll()).continuation
        self.assertEqual(numbered.label, RETURN_LABEL)
        await self.page.clock.set_fixed_time(datetime.fromtimestamp(VIEW_NOW.timestamp()+300, timezone.utc))
        await self.page.get_by_role("button", name=RETURN_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
            }""", {"rows":bubble(4, RETURN_LABEL, outgoing=True)
                              + bubble(5, DAILY_CAP, timestamp=VIEW_NOW.timestamp())
                              + bubble(6, "Анна, 25, Москва"), "keyboard":keyboard()},
        )
        await self.adapter.advance(numbered.id, numbered.label)
        self.assertEqual((await self.adapter.poll()).card.text, "Анна, 25, Москва")

    async def test_view_limit_probe_prefers_explicit_numbered_button(self):
        await self.show_view_menu("Лайки закончились?")
        await self.page.locator('.reply-keyboard').evaluate(
            "(element,html)=>element.outerHTML=html", incoming_like_menu_keyboard().replace(RETURN_LABEL, "1"))
        prompt = (await self.adapter.poll()).continuation
        self.assertEqual(prompt.label, "1")

    async def test_view_timestamp_is_exposed_as_aware_message_time(self):
        await self.show_view_menu()
        await self.append(bubble(11, "Есть взаимная симпатия!", timestamp=VIEW_NOW.timestamp()))
        notice = (await self.adapter.poll()).messages[0]
        self.assertEqual(notice.sent_at, VIEW_NOW)

    async def test_view_navigation_requires_confirmed_outgoing_not_just_next_profile(self):
        await self.show_view_menu()
        prompt = (await self.adapter.poll()).continuation
        self.adapter.receipt_timeout = 0.12
        await self.page.get_by_role("button", name=VIEW_LABEL, exact=True).evaluate(
            """(button,data)=>button.onclick=()=>{
                document.querySelector('.reply-keyboard').innerHTML=data.keyboard;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.profile);
            }""", {"keyboard": keyboard(), "profile": bubble(11, "Анна, 25, Москва")},
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id, prompt.label)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_view_reply_reaction_requires_confirmed_outgoing_not_just_next_profile(self):
        await self.show_view_menu()
        await self.page.locator('.reply-keyboard').evaluate("(element,html)=>element.innerHTML=html", keyboard())
        await self.append(bubble(11, "Анна, 25, Москва"))
        card = (await self.adapter.poll()).card
        self.adapter.receipt_timeout = 0.12
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(element,html)=>element.parentElement.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(12, "Ирина, 27, Казань"),
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_view_support_preserves_inline_callback_next_profile_confirmation(self):
        await self.show_view_menu()
        await self.page.locator('.reply-keyboard').evaluate("element=>element.remove()")
        await self.append(bubble(11, "Анна, 25, Москва", buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(element,html)=>element.parentElement.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(12, "Ирина, 27, Казань", buttons=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual((await self.adapter.poll()).card.text, "Ирина, 27, Казань")
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_view_navigation_revalidates_source_peer_keyboard_and_payload(self):
        for mutation in (
            "document.querySelector('.message').textContent='Другое меню'",
            "document.querySelector('.peer-title').dataset.peerId='9876'",
            "location.hash='#9876'",
            "document.querySelector('.reply-keyboard').innerHTML="
            "document.querySelector('.reply-keyboard').innerHTML.replace('Смотреть анкеты','Другая команда')",
            "document.querySelector('.reply-keyboard button').dataset.payload='changed'",
        ):
            with self.subTest(mutation=mutation):
                await self.show_view_menu()
                prompt = (await self.adapter.poll()).continuation
                await self.page.evaluate(mutation)
                with self.assertRaises(AdapterError):
                    await self.adapter.advance(prompt.id, prompt.label)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_navigation_rejects_disabled_duplicate_icon_and_link_buttons(self):
        for mutation in (
            "document.querySelector('.reply-keyboard button').disabled=true",
            "document.querySelector('.reply-markup').append(document.querySelector('.reply-keyboard button').cloneNode(true))",
            "document.querySelector('.reply-keyboard button').insertAdjacentHTML('beforeend','<i class=reply-markup-button-icon></i>')",
            "document.querySelector('.reply-keyboard button').outerHTML="
            "'<a class=reply-markup-button href=https://example.invalid/>🚀 Смотреть анкеты</a>'",
            "document.querySelector('.reply-keyboard button').outerHTML="
            "'<a href=https://example.invalid/>'+document.querySelector('.reply-keyboard button').outerHTML+'</a>'",
        ):
            with self.subTest(mutation=mutation):
                await self.show_view_menu()
                await self.page.evaluate(mutation)
                self.assertIsNone((await self.adapter.poll()).continuation)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_new_daily_limit_between_poll_and_advance_prevents_dispatch(self):
        await self.show_view_menu()
        prompt = (await self.adapter.poll()).continuation
        await self.append(bubble(11, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()))
        with self.assertRaises(ActionNotSent):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_view_confirmed_final_reply_keeps_limit_and_match_after_disconnect(self):
        await self.show_view_menu()
        await self.page.locator('.reply-keyboard').evaluate("(element,html)=>element.innerHTML=html", keyboard())
        await self.append(bubble(11, "Анна, 25, Москва"))
        card = (await self.adapter.poll()).card
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(element,html)=>element.parentElement.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(12, "Лайк", outgoing=True, timestamp=VIEW_NOW.timestamp())
            + bubble(13, "Есть взаимная симпатия!", timestamp=VIEW_NOW.timestamp())
            + bubble(14, "Лайки закончились?", timestamp=VIEW_NOW.timestamp()),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        await self.page.close()
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertIn("Есть взаимная симпатия!", [message.text for message in caught.exception.messages])

    async def test_daily_limit_phrase_stops_on_latest_photo_message(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "ЛАЙКИ\n   закончились? Приходите завтра", photo=True, buttons=True))
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.poll()
        self.assertIn("Лайки закончились?", str(raised.exception))
        self.assertEqual(raised.exception.messages, ())

    async def test_latest_daily_limit_is_reported_even_after_an_outgoing_reply_at_startup(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Лайки закончились?") + bubble(2, "Лайк", outgoing=True))
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.poll()
        self.assertIn("Лайки закончились?", str(raised.exception))
        self.assertEqual(raised.exception.messages, ())

    async def test_historical_and_outgoing_daily_limit_phrases_do_not_stop(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Лайки закончились?")
                        + bubble(2, "Лайки закончились?", outgoing=True)
                        + bubble(3, "Новая анкета", photo=True, buttons=True))
        self.assertIsNotNone((await self.adapter.poll()).card)
        await self.append(bubble(4, "Лайки закончились?", outgoing=True))
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_queued_daily_limit_blocks_reaction_even_when_match_arrives_after_it(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", "Это мэтч",
                                       stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Анкета", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        await self.append(bubble(2, "Лайки закончились?", photo=True) + bubble(3, "Это мэтч"))
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertIn("Это мэтч", [m.text for m in raised.exception.messages])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_confirmed_final_like_is_preserved_before_daily_limit_report(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", "Это мэтч",
                                       stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Анкета", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(e,html)=>e.parentElement.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(2, "Лайк", outgoing=True) + bubble(3, "Лайки закончились?") + bubble(4, "Это мэтч"),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.poll()
        self.assertIn("Это мэтч", [m.text for m in raised.exception.messages])

    async def test_daily_limit_after_unconfirmed_click_remains_uncertain_and_is_not_retried(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", stop_phrase="Лайки закончились?")
        await self.open(bubble(1, "Анкета", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(e,html)=>e.parentElement.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(2, "Лайки закончились?"),
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_text_only_profile_inline_keyboard_uses_actual_photo_flag(self):
        await self.open(bubble(1, "Анна, 16, Москва. Книги", buttons=True))
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        self.assertFalse(card.has_photo)
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(element,html)=>element.parentElement.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            bubble(2, "Лайк", outgoing=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)

    async def test_text_only_profile_reply_keyboard_and_plain_ad(self):
        await self.open(bubble(1, "Ян, 100, Казань. Читаю"),
                        '<div class="reply-keyboard active">' + keyboard() + '</div>')
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        self.assertFalse(card.has_photo)
        await self.append(bubble(2, "Реклама — продолжить просмотр?"))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_inspection_reads_inline_and_reply_buttons_without_clicking(self):
        await self.open(bubble(1, "Анкета", photo=True, buttons=True),
                        '<div class="reply-keyboard active">' + keyboard() + '</div>')
        await self.page.evaluate("window.clicks = 0; document.addEventListener('click', () => window.clicks++)")
        buttons = await self.adapter.inspect_buttons()
        self.assertEqual([(button.label, button.kind) for button in buttons],
                         [("Лайк", "inline"), ("Пропуск", "inline"),
                          ("Лайк", "reply"), ("Пропуск", "reply")])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        executable = os.environ.get("AUTO_LIKER_CHROMIUM") or shutil.which("chromium")
        if not executable and not Path(self.pw.chromium.executable_path).is_file():
            self.skipTest("Нужен Chromium для локальной проверки разметки Telegram")
        self.browser = await self.pw.chromium.launch(executable_path=executable)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск")

    async def open(self, bubbles, keyboard_html="", link="https://web.telegram.org/k/#42"):
        html = ('<div id="column-left"><div class="chatlist-container">Диалоги</div></div>'
                '<div class="chat tabs-tab active"><div class="chat-info"><span class="peer-title" '
                'data-peer-id="42">Test</span></div><div class="bubbles scrolled-down"><div class="bubbles-inner">'
                + bubbles + '</div></div>' + keyboard_html + '</div>')
        await self.page.route("https://web.telegram.org/**", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
        await self.adapter.open_chat(link)

    async def append(self, text):
        await self.page.locator(".bubbles-inner").evaluate("(e, html) => e.insertAdjacentHTML('beforeend', html)", text)

    async def test_existing_card_available_history_excluded_and_new_events_seen_once(self):
        await self.open(bubble(10, "Старый мэтч") + bubble(11, "Первая", photo=True, buttons=True))
        batch = await self.adapter.poll()
        self.assertEqual(batch.messages, ())
        self.assertEqual(batch.card.text, "Первая")
        await self.append(bubble(8, "Старая история") + bubble(12, "Мэтч") + bubble(13, "Мой мэтч", outgoing=True))
        self.assertEqual([m.text for m in (await self.adapter.poll()).messages], ["Мэтч"])
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_replaced_card_cannot_receive_old_decision(self):
        await self.open(bubble(1, "Одна", photo=True, buttons=True))
        before = (await self.adapter.poll()).card
        await self.page.locator(".message").evaluate("(e) => e.textContent = 'Другая'")
        after = (await self.adapter.poll()).card
        self.assertNotEqual(before.id, after.id)
        await self.page.evaluate("window.clicks = 0; document.addEventListener('click', () => window.clicks++)")
        with self.assertRaises(AdapterError):
            await self.adapter.react(before.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_inline_click_confirms_next_card_but_preserves_match_for_poll(self):
        await self.open(bubble(1, "Первая", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.get_by_text("Пропуск", exact=True).evaluate(
            "(e, html) => e.parentElement.onclick = () => document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend', html)",
            bubble(2, "Это мэтч") + bubble(3, "Вторая", photo=True, buttons=True),
        )
        await self.adapter.react(card.id, Reaction.DISLIKE)
        batch = await self.adapter.poll()
        self.assertEqual([m.text for m in batch.messages], ["Это мэтч", "Вторая"])
        self.assertEqual(batch.card.text, "Вторая")

    async def test_reply_keyboard_uses_new_outgoing_message_as_receipt(self):
        await self.open(bubble(4, "Фото", photo=True), '<div class="reply-keyboard active">' + keyboard() + '</div>')
        card = (await self.adapter.poll()).card
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(e, html) => e.parentElement.onclick = () => document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend', html)",
            bubble(5, "Лайк", outgoing=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_match_during_delay_leaves_only_scoped_inline_card_actionable(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", "это мэтч")
        await self.open(bubble(1, "Первое", photo=True, buttons=True))
        original = (await self.adapter.poll()).card
        await self.append(bubble(2, "Это МЭТЧ!"))
        await self.page.get_by_text("Лайк", exact=True).evaluate(
            "(e, html) => e.parentElement.onclick = () => document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend', html)",
            bubble(3, "Следующее", photo=True, buttons=True),
        )
        await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual([m.text for m in (await self.adapter.poll()).messages], ["Это МЭТЧ!", "Следующее"])

    async def test_match_tail_never_reassigns_global_reply_keyboard(self):
        self.adapter = TelegramAdapter(self.page, "Лайк", "Пропуск", "мэтч")
        await self.open(bubble(1, "Первое", photo=True), '<div class="reply-keyboard active">' + keyboard() + '</div>')
        await self.append(bubble(2, "Мэтч!"))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_emoji_images_and_username_resolving_to_peer(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        html = bubble(10, "Первое", photo=True, buttons=True).replace("Лайк", '<img alt="❤">').replace("Пропуск", '<img alt="👎">')
        await self.open(html, link="https://t.me/ExampleBot")
        await self.page.evaluate("history.replaceState(null, '', '#42')")
        card = (await self.adapter.poll()).card
        self.assertEqual(card.text, "Первое")
        await self.page.locator(".reply-markup-button").last.evaluate(
            "(e, html) => e.onclick = () => document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend', html)",
            html.replace('data-mid="10"', 'data-mid="11"'),
        )
        await self.adapter.react(card.id, Reaction.DISLIKE)

    async def test_equivalent_emoji_labels_cannot_share_one_button(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "❤")
        html = bubble(1, "Анкета", photo=True, buttons=True).replace("Лайк", '<img alt="❤">')
        await self.open(html)
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_hidden_or_ambiguous_buttons_are_not_actions(self):
        await self.open(bubble(4, "Фото", photo=True, buttons=True))
        await self.page.locator(".reply-markup").evaluate("(e) => e.append(e.firstElementChild.cloneNode(true))")
        self.assertIsNone((await self.adapter.poll()).card)
        await self.page.locator(".reply-markup-button").last.evaluate("(e) => e.remove()")
        await self.page.locator(".reply-markup-button").first.evaluate("(e) => e.style.display = 'none'")
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_challenge_blocks_click_and_rate_limit_is_reported(self):
        await self.open(bubble(1, "Первая", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.evaluate("document.body.insertAdjacentHTML('beforeend','<div role=dialog>Проверка безопасности</div>')")
        with self.assertRaises(ManualCheckRequired):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(ManualCheckRequired):
            await self.adapter.confirm_manual_check()
        await self.page.get_by_role("dialog").evaluate("(e) => e.remove()")
        await self.adapter.confirm_manual_check()
        await self.append(bubble(2, "Слишком много запросов. Попробуйте позже"))
        with self.assertRaises(RateLimited):
            await self.adapter.poll()

    async def test_limit_retains_notifications_from_the_same_batch(self):
        await self.open(bubble(1, "Анкета", photo=True, buttons=True))
        await self.append(bubble(2, "Вы понравились") + bubble(3, "Слишком много запросов"))
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.poll()
        self.assertIn("Вы понравились", [m.text for m in raised.exception.messages])

    async def test_limit_still_blocks_when_a_match_is_the_last_message(self):
        await self.open(bubble(1, "Анкета", photo=True, buttons=True))
        await self.append(bubble(2, "Слишком много запросов") + bubble(3, "Вы понравились"))
        with self.assertRaises(RateLimited):
            await self.adapter.poll()

    async def test_match_removed_before_poll_is_retained_by_observer(self):
        await self.open(bubble(1, "Анкета", photo=True, buttons=True))
        await self.append(bubble(2, "Вы понравились"))
        await self.page.locator('.bubble[data-mid="2"]').evaluate("(e) => e.remove()")
        self.assertEqual([m.text for m in (await self.adapter.poll()).messages], ["Вы понравились"])

    async def test_uncertain_click_is_never_retried(self):
        await self.open(bubble(1, "Первая", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        self.adapter.receipt_timeout = 0.15
        await self.page.evaluate("window.clicks = 0; document.addEventListener('click', () => window.clicks++)")
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_different_chat_aborts(self):
        await self.open(bubble(1, "Фото", photo=True, buttons=True))
        card = (await self.adapter.poll()).card
        await self.page.evaluate("window.location.hash = '#9876'")
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
