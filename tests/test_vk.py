import os
import asyncio
from pathlib import Path
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout, async_playwright

from auto_liker.adapters.vk import VkAdapter, chat_url
from auto_liker.domain import ActionUncertain, AdapterError, ManualCheckRequired, RateLimited, Reaction


CHAT = "https://m.vk.ru/mail?act=show&peer=-42"
KEYS = '<button data-position="0">Да</button><button data-position="1">Нет</button>'


class VkLinksTest(unittest.TestCase):
    def test_numeric_and_named_community_links(self):
        for form in ("https://vk.com/club42", "https://vk.ru/public42", "https://vk.com/im?sel=-42",
                     "https://vk.ru/im/convo/-42?entrypoint=community", "https://m.vk.ru/mail/convo/-42",
                     "https://vk.ru/write-42", "https://m.vk.ru/write-42?entrypoint=community", CHAT):
            with self.subTest(form=form):
                self.assertEqual(chat_url(form), CHAT)
        self.assertEqual(chat_url("https://vk.me/date_bot"), "https://m.vk.ru/date_bot")

    def test_rejects_non_community_targets(self):
        for form in ("http://vk.com/club42", "https://vk.com.evil.org/club42", "https://user@vk.ru/club42",
                     "https://vk.ru:1337/club42", "https://vk.ru/im?sel=123", "https://vk.ru/id42",
                     "https://vk.ru/write42",
                     "https://vk.ru/im?sel=-42&sel=-43", "https://vk.cc/short", "https://vk.com/wall-42_1"):
            with self.subTest(form=form), self.assertRaises(AdapterError):
                chat_url(form)


def msg(mid, text, *, photo=False, keyboard=False, own=False):
    author = "/id12" if own else "/sample_group"
    media = '<div class="mi_medias"><a href="/photo-42_11">Открыть</a></div>' if photo else ""
    keys = f'<div class="msg__keyboard">{KEYS}</div>' if keyboard else ""
    return (f'<div class="msg msg_id_{mid}" role="listitem"><div class="msg__content">'
            f'<div class="msg__head"><a class="msg__author" href="{author}">Автор</a></div>'
            f'<div class="msg__text"><div class="mi_cont"><div class="mi_body">'
            f'<div class="mi_text">{text}</div>{media}</div></div></div>{keys}</div></div>')


class VkDomTest(unittest.IsolatedAsyncioTestCase):
    async def test_plain_main_menu_offers_verified_numeric_profile_restart(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", stop_phrase="Лайки закончились?", restart_label="1")
        await self.open(msg(1, "1. Смотреть анкеты. 2. Моя анкета."),
                        '<div class="uMailWrite__keyboard"><button data-position="0">1</button>'
                        '<button data-position="1">2</button></div>')
        await self.page.evaluate("window.clicks=0; document.addEventListener('click',()=>window.clicks++)")
        batch = await self.adapter.poll()
        self.assertIsNone(batch.card)
        self.assertEqual(batch.continuation.label, "1")
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_undated_legacy_daily_limit_offers_verified_numeric_restart(self):
        self.adapter = VkAdapter(
            self.page, "Да", "Нет", stop_phrase="Лайки закончились?",
            timezone_name="Europe/Moscow", restart_label="1",
        )
        await self.open(
            msg(1, "Лайки закончились? 1. Смотреть анкеты."),
            '<div class="uMailWrite__keyboard"><button data-position="0">1</button></div>',
        )
        await self.page.evaluate("window.clicks=0; document.addEventListener('click',()=>window.clicks++)")
        self.assertTrue(await self.page.get_by_role("button", name="1", exact=True).is_visible())
        self.assertEqual((await self.adapter.poll()).continuation.label, "1")
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_legacy_restart_without_reply_time_cannot_claim_confirmed_daily_limit(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "Лайки закончились? 1. Смотреть анкеты."),
                        '<div class="uMailWrite__keyboard"><button data-position="0">1</button></div>')
        await self.page.get_by_role("button", name="1", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend',html)",
            msg(2, "Лайки закончились?"))
        prompt = (await self.adapter.poll()).continuation
        with self.assertRaises(AdapterError) as caught:
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertNotIsInstance(caught.exception, RateLimited)
        self.assertFalse(any(m.stop_confirmed for m in caught.exception.messages))

    async def test_legacy_pending_limit_is_rechecked_when_restart_keyboard_arrives_later(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        await self.append(msg(2,"Лайки закончились? 1. Смотреть анкеты."))
        await self.page.evaluate("""()=>document.querySelector('.messenger__layer_convo').insertAdjacentHTML(
            'beforeend','<div class=uMailWrite__keyboard><button data-position=0>1</button></div>')""")
        batch=await self.adapter.poll()
        self.assertEqual(batch.continuation.label,'1')
        self.assertFalse(batch.messages[0].stop_confirmed)

    async def test_configured_daily_limit_on_current_photo_stops_immediately(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "ЛАЙКИ<br>  ЗАКОНЧИЛИСЬ? Возвращайся завтра", photo=True, keyboard=True))
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertIn("Лайки закончились?", str(caught.exception))
        self.assertEqual(caught.exception.messages, ())

    async def test_historical_and_outgoing_daily_limit_do_not_stop_current_profile(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "Лайки закончились?") + msg(2, "Лайки закончились?", own=True)
                        + msg(3, "Анкета", photo=True, keyboard=True))
        self.assertIsNotNone((await self.adapter.poll()).card)
        await self.append(msg(4, "Лайки закончились?", own=True))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_current_daily_limit_is_not_hidden_by_a_later_outgoing_message(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "Лайки закончились?") + msg(2, "Да", own=True))
        with self.assertRaises(RateLimited):
            await self.adapter.poll()

    async def test_daily_limit_before_dispatch_blocks_click_and_keeps_notifications(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", "Вы понравились", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.page.evaluate("window.clicks=0; document.addEventListener('click',()=>window.clicks++)")
        await self.append(msg(2, "Лайки закончились?", photo=True) + msg(3, "Вы понравились"))
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Лайки закончились?", "Вы понравились"])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_daily_limit_after_confirmed_outgoing_keeps_the_last_like_receipt(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", "Вы понравились", stop_phrase="Лайки закончились?")
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="Да", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend',html)",
            msg(2, "Да", own=True) + msg(3, "Лайки закончились?") + msg(4, "Вы понравились"),
        )
        await self.adapter.react(original.id, Reaction.LIKE)
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Лайки закончились?", "Вы понравились"])

    async def test_legacy_continuation_returns_to_profiles_without_a_reaction(self):
        keys = ('<button data-position="0">Анкеты в Telegram</button>'
                '<button data-position="1">Анкеты в VK</button>')
        await self.open(msg(1,"Вернуться к анкетам"),
                        '<div class="uMailWrite__keyboard">' + keys + '</div>')
        prompt = (await self.adapter.poll()).continuation
        self.assertEqual(prompt.label,"Анкеты в VK")
        await self.page.get_by_role("button",name="Анкеты в VK",exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend',html)",
            msg(2,"Анкеты в VK",own=True),
        )
        await self.adapter.advance(prompt.id,prompt.label)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id,prompt.label)

    async def test_text_only_profile_inline_keyboard_uses_actual_photo_flag(self):
        await self.open(msg(1, "Анна, 16, Москва. Книги", keyboard=True))
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        self.assertFalse(card.has_photo)
        await self.page.get_by_role("button", name="Да", exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend',html)",
            msg(2, "Да", own=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)

    async def test_text_only_profile_reply_keyboard_and_plain_ad(self):
        await self.open(msg(1, "Ян, 100, Казань. Читаю"),
                        f'<div class="uMailWrite__keyboard">{KEYS}</div>')
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        self.assertFalse(card.has_photo)
        await self.append(msg(2, "Реклама — продолжить просмотр?"))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_inspection_reads_legacy_keyboards_without_clicks(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True),
                        '<div class="uMailWrite__keyboard"><button disabled>Пауза</button></div>')
        await self.page.evaluate("window.clicks=0; document.addEventListener('click', () => window.clicks++)")
        buttons = await self.adapter.inspect_buttons()
        self.assertEqual([(b.label, b.kind, b.disabled) for b in buttons],
                         [("Да", "inline", False), ("Нет", "inline", False), ("Пауза", "reply", True)])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_outgoing_emoji_receipt_accepts_the_same_visible_label(self):
        self.adapter = VkAdapter(self.page, "❤", "👎")
        self.adapter.receipt_timeout = 0.15
        html = msg(1, "Анкета", photo=True, keyboard=True).replace(">Да<", ">❤<").replace(">Нет<", ">👎<")
        await self.open(html)
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="❤").evaluate(
            """(button, html) => button.onclick = () =>
               document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend', html)""",
            msg(2, "❤️", own=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)

    async def test_limit_before_a_match_blocks_the_reaction_and_preserves_both_events(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", "Вы понравились")
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.page.evaluate("window.clicks = 0; document.addEventListener('click', () => window.clicks++)")
        await self.append(msg(2, "Слишком много запросов") + msg(3, "Вы понравились"))
        with self.assertRaises(RateLimited) as raised:
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertIn("Вы понравились", [m.text for m in raised.exception.messages])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        executable = os.environ.get("AUTO_LIKER_CHROMIUM") or shutil.which("chromium")
        if not executable and not Path(self.playwright.chromium.executable_path).is_file():
            self.skipTest("Для проверки разметки VK нужен Chromium")
        self.browser = await self.playwright.chromium.launch(executable_path=executable)
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context()
        self.page = await self.context.new_page()
        self.adapter = VkAdapter(self.page, "Да", "Нет")

    async def open(self, history, keyboard=""):
        html = ('<div class="uMessenger"><div class="messenger__layer_convo">'
                '<a class="mailHat__convo" href="/sample_group">Сообщество</a>'
                '<div class="mailScrap__items_peer">' + history + '</div>' + keyboard + '</div></div>')
        await self.page.route(CHAT, lambda r: r.fulfill(content_type="text/html; charset=utf-8", body=html))
        await self.adapter.open_chat(CHAT)

    async def append(self, html):
        await self.page.locator(".mailScrap__items_peer").evaluate(
            "(list, html) => list.insertAdjacentHTML('beforeend', html)", html)

    async def test_baseline_edits_and_all_new_messages(self):
        await self.open(msg(10, "Старое совпадение") + msg(11, "Анкета", photo=True, keyboard=True))
        batch = await self.adapter.poll()
        self.assertEqual(batch.messages, ())
        self.assertEqual(batch.card.text, "Анкета")
        await self.append(msg(12, "Первое совпадение") + msg(13, "Моё сообщение", own=True) +
                          msg(14, "Второе совпадение"))
        self.assertEqual([m.id for m in (await self.adapter.poll()).messages], ["12", "14"])
        await self.page.locator(".msg_id_12 .mi_text").evaluate("(e) => e.innerText = 'Мэтч!'")
        self.assertEqual([m.text for m in (await self.adapter.poll()).messages], ["Мэтч!"])
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_reply_keyboard_click_requires_receipt_and_retains_notifications(self):
        await self.open(msg(1, "Анкета", photo=True), f'<div class="uMailWrite__keyboard">{KEYS}</div>')
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        await self.page.get_by_role("button", name="Нет").evaluate(
            """(button, html) => button.onclick = () =>
               document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend', html)""",
            msg(2, "Нет", own=True) + msg(3, "Совпадение"))
        await self.adapter.react(card.id, Reaction.DISLIKE)
        batch = await self.adapter.poll()
        self.assertEqual([m.text for m in batch.messages], ["Совпадение"])
        self.assertIsNone(batch.card)

    async def test_new_photo_never_receives_previous_cards_reaction(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        card = (await self.adapter.poll()).card
        await self.append(msg(2, "Другая анкета", photo=True, keyboard=True))
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)

    async def test_changed_chat_refuses_reaction(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        card = (await self.adapter.poll()).card
        await self.page.evaluate("history.replaceState({}, '', '/mail?act=show&peer=-100')")
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)

    async def test_visible_challenge_then_rate_limit(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        card = (await self.adapter.poll()).card
        await self.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div role=dialog>Подтвердите, что вы человек</div>')")
        with self.assertRaises(ManualCheckRequired):
            await self.adapter.react(card.id, Reaction.LIKE)
        await self.page.get_by_role("dialog").evaluate("(e) => e.remove()")
        await self.adapter.confirm_manual_check()
        await self.append(msg(2, "Слишком много запросов. Попробуйте позже"))
        with self.assertRaises(RateLimited):
            await self.adapter.poll()

    async def test_no_receipt_is_uncertain_even_when_unrelated_match_arrives(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        self.adapter.receipt_timeout = 0.15
        await self.page.get_by_role("button", name="Да").evaluate(
            """(button, html) => button.onclick = () =>
               document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend', html)""",
            msg(2, "Входящее совпадение"))
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual([m.text for m in (await self.adapter.poll()).messages], ["Входящее совпадение"])

    async def test_inline_card_survives_known_notification_but_not_an_unrelated_prompt(self):
        self.adapter = VkAdapter(self.page, "Да", "Нет", "Мэтч")
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.append(msg(2, "У вас мЭтЧ!"))
        self.assertEqual((await self.adapter.poll()).card.id, original.id)
        await self.append(msg(3, "Поменять анкету?"))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_caption_edit_before_click_leaves_card_alone(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        card = (await self.adapter.poll()).card
        await self.page.locator(".mi_text").evaluate("(e) => e.textContent = 'Теперь есть стоп-слово'")
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)

    async def test_check_at_open_is_deferred_to_first_poll(self):
        await self.open(msg(1, "Исторический мэтч"), '<div role="dialog">Проверка безопасности</div>')
        with self.assertRaises(ManualCheckRequired) as caught:
            await self.adapter.poll()
        self.assertEqual(caught.exception.messages, ())
        await self.page.get_by_role("dialog").evaluate("(e) => e.remove()")
        await self.adapter.confirm_manual_check()
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_limit_keeps_all_new_notifications(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        await self.append(msg(2, "Вы понравились") + msg(3, "Слишком много запросов"))
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Вы понравились", "Слишком много запросов"])

    async def test_message_removed_before_poll_is_still_reported(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        await self.append(msg(2, "Вы понравились"))
        await self.page.locator(".msg_id_2").evaluate("(e) => e.remove()")
        self.assertEqual([m.text for m in (await self.adapter.poll()).messages], ["Вы понравились"])
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_emoji_variation_and_images_match_visible_labels(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎")
        html = msg(1, "Анкета", photo=True, keyboard=True)
        await self.open(html.replace("Да", '<img alt="❤">').replace("Нет", '<img alt="👎">'))
        self.assertIsNotNone((await self.adapter.poll()).card)

    async def test_equivalent_labels_do_not_share_a_single_button(self):
        self.adapter = VkAdapter(self.page, "❤️", "❤")
        await self.open(msg(1, "Анкета", photo=True, keyboard=True).replace("Да", "❤"))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_same_id_media_edit_invalidates_pending_reaction(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.page.locator(".mi_medias a").evaluate("(e) => e.href = '/photo-42_12'")
        replacement = (await self.adapter.poll()).card
        self.assertNotEqual(original.id, replacement.id)
        with self.assertRaises(AdapterError):
            await self.adapter.react(original.id, Reaction.LIKE)

    async def test_successful_version_is_not_offered_again(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="Да").evaluate(
            """(button, html) => button.onclick = () =>
               document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend', html)""",
            msg(2, "Да", own=True))
        await self.adapter.react(original.id, Reaction.LIKE)
        await self.page.locator(".msg_id_2").evaluate("(e) => e.remove()")
        self.assertIsNone((await self.adapter.poll()).card)
        with self.assertRaises(AdapterError):
            await self.adapter.react(original.id, Reaction.LIKE)

    async def test_notification_and_limit_during_click_are_attached_to_uncertainty(self):
        await self.open(msg(1, "Анкета", photo=True, keyboard=True))
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("button", name="Да").evaluate(
            """(button, html) => button.onclick = () =>
               document.querySelector('.mailScrap__items_peer').insertAdjacentHTML('beforeend', html)""",
            msg(2, "Вы понравились") + msg(3, "Слишком много запросов"))
        with self.assertRaises(ActionUncertain) as caught:
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Вы понравились", "Слишком много запросов"])


class VkModernDomTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await VkDomTest.asyncSetUp(self)

    async def open(self, *, header_peer="-42"):
        html = (
            '<div class="MEApp__content" data-testid="me_main_content"><div class="ConvoMain">'
            f'<a class="ConvoHeader__info" href="/mail/convo/{header_peer}?entrypoint=unknown">Сообщество</a>'
            '<div class="ConvoHistory"><div class="ConvoHistory__flow" role="list">'
            '<section class="ConvoStack"><article class="ConvoHistory__messageBlock" aria-labelledby=":r1:preview">'
            '<div id=":r1:preview" class="ConvoMessageWithoutBubble">'
            '<a class="AttachPhotos__link" href="/photo-42_123">Фото</a>'
            '<span data-testid="vkme_message_text">Вымышленная анкета</span>'
            '</div></article></section></div></div>'
            '<div class="ConvoComposer__botKeyboard" role="menu"><div class="BotKeyboard__row">'
            '<button class="BotKeyboard__button" role="menuitem" type="button">❤️</button>'
            '<button class="BotKeyboard__button" role="menuitem" type="button">💌</button>'
            '<button class="BotKeyboard__button" role="menuitem" type="button">👎</button>'
            '<button class="BotKeyboard__button" role="menuitem" type="button" disabled>💤</button>'
            '</div></div></div></div>'
        )
        await self.page.route(CHAT, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
        await asyncio.wait_for(self.adapter.open_chat(CHAT), timeout=3)

    async def test_modern_login_recognizes_observed_messenger_root(self):
        await self.page.route(
            "https://m.vk.ru/mail",
            lambda route: route.fulfill(content_type="text/html; charset=utf-8",
                                       body='<div class="MEApp__content" data-testid="me_main_content">Мессенджер</div>'),
        )
        await asyncio.wait_for(self.adapter.login(), timeout=3)

    async def test_modern_login_recognizes_inbox_without_open_conversation(self):
        await self.page.route(
            "https://m.vk.ru/mail",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<div class="MVKMessenger__integrationRoot"><div class="MEApp">Мессенджер</div></div>',
            ),
        )
        await asyncio.wait_for(self.adapter.login(), timeout=3)

    async def test_modern_chat_inspection_finds_each_button_once(self):
        await self.open()
        await self.page.evaluate("window.clicks=0; document.addEventListener('click', () => window.clicks++)")
        buttons = await self.adapter.inspect_buttons()
        self.assertEqual([(b.label, b.kind, b.disabled) for b in buttons],
                         [("❤️", "reply", False), ("💌", "reply", False),
                          ("👎", "reply", False), ("💤", "reply", True)])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)


    async def test_inspection_rejects_another_peer_in_the_header(self):
        await self.open(header_peer="-43")
        with self.assertRaises(AdapterError):
            await self.adapter.inspect_buttons()

    async def test_inspection_rejects_a_changed_route(self):
        await self.open()
        await self.page.evaluate("history.replaceState(null,'','/mail?act=show&peer=-43')")
        with self.assertRaises(AdapterError):
            await self.adapter.inspect_buttons()

    async def test_modern_missing_message_state_stops_before_a_reaction(self):
        await self.open()
        await self.page.evaluate("window.clicks=0; document.addEventListener('click', () => window.clicks++)")
        with self.assertRaisesRegex(AdapterError, "подтверждённые данные"):
            await self.adapter.poll()
        with self.assertRaises(AdapterError):
            await self.adapter.react("unknown", Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)


class VkCommunityResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await VkDomTest.asyncSetUp(self)
        self.community = "https://vk.me/sample_group"
        self.community_html = '<a href="https://vk.ru/write-42">Write message</a>'
        self.visits = []
        self.handoff_pages = []
        self.unexpected = []
        await self.page.context.route("**/*", self.route)
        self.addCleanup(self.assert_no_unexpected_requests)

    def assert_no_unexpected_requests(self):
        self.assertEqual(self.unexpected, [])

    async def route(self, route):
        self.visits.append(route.request.url)
        if route.request.url == self.community:
            self.handoff_pages.append(route.request.frame.page)
            html = self.community_html
        elif route.request.url == "https://m.vk.ru/sample_group":
            # This unrelated preview must never be used to choose a recipient.
            html = '<a href="/mail?peer=-43">Сообщения</a><a href="/mail?peer=-44">Превью</a>'
        elif route.request.url == CHAT:
            html = ('<div class="uMessenger"><div class="messenger__layer_convo">'
                    '<a class="mailHat__convo" href="/sample_group">Сообщество</a>'
                    '<div class="mailScrap__items_peer"></div></div></div>')
        else:
            self.unexpected.append(route.request.url)
            await route.abort()
            return
        await route.fulfill(content_type="text/html; charset=utf-8", body=html)

    async def test_named_community_uses_its_official_message_handoff_not_sidebar_links(self):
        self.community_html = ('<a href="https://vk.ru/mail?peer=-43">Сообщения</a>'
                               '<a href="https://vk.ru/write-42">Write message</a>'
                               '<a hidden href="https://vk.ru/write-44">Write message</a>')
        await self.adapter.open_chat("https://vk.ru/sample_group")
        self.assertEqual(self.page.url, CHAT)
        self.assertEqual(self.adapter._peer_id, "-42")
        self.assertEqual(self.visits, [self.community, CHAT])
        self.assertNotIn(self.page, self.handoff_pages)
        self.assertTrue(all(page.is_closed() for page in self.handoff_pages))
        self.assertEqual(self.page.context.pages, [self.page])

    async def test_localized_duplicate_primary_links_for_one_peer_are_unambiguous(self):
        self.community_html = ('<a href="https://vk.ru/write-42">Написать сообщение</a>'
                               '<a href="https://vk.com/im?sel=-42">Write message</a>')
        await self.adapter.open_chat("https://vk.me/sample_group")
        self.assertEqual(self.page.url, CHAT)
        self.assertEqual(self.adapter._peer_id, "-42")

    async def test_unsafe_and_malformed_primary_links_cannot_select_a_recipient(self):
        self.community_html = (
            '<a href="javascript://m.vk.ru/mail?peer=-43">Write message</a>'
            '<a href="http://vk.ru/write-44">Write message</a>'
            '<a href="https://vk.ru.evil.invalid/write-45">Write message</a>'
            '<a href="https://user@vk.ru/write-46">Write message</a>'
            '<a href="https://[">Write message</a>'
            '<a href="https://vk.ru/write-42">Write message</a>')
        await self.adapter.open_chat("https://vk.ru/sample_group")
        self.assertEqual(self.page.url, CHAT)
        self.assertEqual(self.adapter._peer_id, "-42")

    async def test_conflicting_primary_recipients_stop_without_opening_either_chat(self):
        self.community_html = ('<a href="https://vk.ru/write-42">Write message</a>'
                               '<a href="https://vk.ru/write-43">Написать сообщение</a>')
        with self.assertRaisesRegex(AdapterError, "несколько"):
            await self.adapter.open_chat("https://vk.ru/sample_group")
        self.assertEqual(self.page.url, "about:blank")
        self.assertEqual(self.page.context.pages, [self.page])
        self.assertNotIn(CHAT, self.visits)

    async def test_primary_without_a_valid_community_peer_is_not_reported_as_ambiguity(self):
        self.community_html = '<a href="https://vk.ru/write42">Write message</a>'
        with self.assertRaisesRegex(AdapterError, "ссылку") as caught:
            await self.adapter.open_chat("https://vk.ru/sample_group")
        self.assertNotIn("неоднозначен", str(caught.exception))
        self.assertNotIn(CHAT, self.visits)

    async def test_explicit_dialog_url_bypasses_community_handoff(self):
        await self.adapter.open_chat("https://vk.ru/write-42")
        self.assertEqual(self.visits, [CHAT])

    async def test_official_handoff_redirect_can_identify_the_community(self):
        page = SimpleNamespace(url="https://vk.ru/write-42", goto=AsyncMock())
        adapter = VkAdapter(page, "Да", "Нет")
        self.assertEqual(await adapter._read_community_peer(page, "/sample_group"), "-42")
        page.goto.assert_awaited_once_with(self.community, wait_until="domcontentloaded")

    async def test_handoff_redirect_to_a_person_never_opens_a_community_chat(self):
        page = SimpleNamespace(url="https://vk.ru/write42", goto=AsyncMock())
        adapter = VkAdapter(page, "Да", "Нет")
        with self.assertRaisesRegex(AdapterError, "выбранного сообщества"):
            await adapter._read_community_peer(page, "/sample_group")
        self.assertNotIn(CHAT, self.visits)


class VkNavigationTests(unittest.IsolatedAsyncioTestCase):
    def resolver(self, *, failed_read=None, redirect=None):
        handoff = "https://vk.me/sample_group"
        links = SimpleNamespace(first=SimpleNamespace(wait_for=AsyncMock()),
                                evaluate_all=AsyncMock(return_value=["https://vk.ru/write-42"]))
        resolver = SimpleNamespace(url=handoff, goto=AsyncMock(), close=AsyncMock(),
                                   get_by_role=Mock(return_value=links), wait_for_url=AsyncMock())
        if failed_read:
            async def interrupted_read(_):
                if redirect:
                    resolver.url = redirect
                raise BrowserError(failed_read)
            links.evaluate_all.side_effect = interrupted_read
        main = SimpleNamespace(context=SimpleNamespace(new_page=AsyncMock(return_value=resolver)),
                               goto=AsyncMock(side_effect=AssertionError("Основная страница не должна открывать vk.me")))
        return VkAdapter(main, "Да", "Нет"), main, resolver, links

    async def test_handoff_uses_a_separate_page_and_closes_it(self):
        adapter, main, resolver, links = self.resolver()
        self.assertEqual(await adapter._resolve_community_peer("/sample_group"), "-42")
        main.goto.assert_not_awaited()
        main.context.new_page.assert_awaited_once()
        resolver.close.assert_awaited_once()
        links.evaluate_all.assert_awaited_once()

    async def test_redirect_during_link_read_resolves_without_reading_again(self):
        adapter, main, resolver, links = self.resolver(
            failed_read="Execution context was destroyed, most likely because of a navigation",
            redirect="https://vk.ru/write-42",
        )
        self.assertEqual(await adapter._resolve_community_peer("/sample_group"), "-42")
        resolver.close.assert_awaited_once()
        links.evaluate_all.assert_awaited_once()
        resolver.wait_for_url.assert_not_awaited()

    async def test_pending_redirect_is_awaited_once_after_interrupted_read(self):
        adapter, main, resolver, links = self.resolver(failed_read="Execution context was destroyed")
        async def redirect(predicate, **kwargs):
            self.assertFalse(predicate("https://vk.ru/write42"))
            self.assertFalse(predicate("http://vk.ru/write-42"))
            self.assertTrue(predicate("https://vk.ru/write-42"))
            resolver.url = "https://vk.ru/write-42"
        resolver.wait_for_url.side_effect = redirect
        self.assertEqual(await adapter._resolve_community_peer("/sample_group"), "-42")
        resolver.wait_for_url.assert_awaited_once()
        resolver.close.assert_awaited_once()
        links.evaluate_all.assert_awaited_once()

    async def test_interrupted_read_without_trusted_redirect_reports_step_and_closes_page(self):
        adapter, main, resolver, links = self.resolver(
            failed_read="Execution context was destroyed at https://vk.ru/write-123456789",
            redirect="https://vk.ru/write42",
        )
        resolver.wait_for_url.side_effect = BrowserTimeout("Timeout")
        with self.assertRaisesRegex(AdapterError, "сообществ") as caught:
            await adapter._resolve_community_peer("/sample_group")
        self.assertNotIn("123456789", str(caught.exception))
        resolver.close.assert_awaited_once()
        links.evaluate_all.assert_awaited_once()

    async def test_dialog_navigation_failure_reports_step_without_account_url_or_retry(self):
        page = SimpleNamespace(goto=AsyncMock(side_effect=BrowserError(
            "Page.goto: net::ERR_ABORTED at https://m.vk.ru/mail?act=show&peer=-123456789")))
        with self.assertRaisesRegex(AdapterError, "открыть диалог VK.*ERR_ABORTED") as caught:
            await VkAdapter(page, "Да", "Нет").open_chat(CHAT)
        self.assertNotIn("123456789", str(caught.exception))
        page.goto.assert_awaited_once()

