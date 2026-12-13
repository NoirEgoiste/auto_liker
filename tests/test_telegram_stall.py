"""Regression cases for returning from a sympathy bundle with notification tails."""

import unittest

import test_telegram as fixtures
from auto_liker.adapters.telegram import TelegramAdapter
from auto_liker.application import run_session
from auto_liker.domain import ActionUncertain, AdapterError, RateLimited, RunStatus, Settings


RESUME_LABEL = "Продолжить просмотр анкет"


def resume_keyboard(label=RESUME_LABEL, *, inline=False):
    markup = ('<div class="reply-markup"><button class="reply-markup-button">'
              f'<span class="reply-markup-button-text">{label}</span></button></div>')
    return markup if inline else '<div class="reply-keyboard active">' + markup + '</div>'


def revealed_pair():
    return fixtures.incoming_like_bundle().removesuffix(fixtures.bubble(22, fixtures.RETURN_MENU))


class TelegramSympathyStallTests(unittest.IsolatedAsyncioTestCase):
    open = fixtures.TelegramChatTest.open
    append = fixtures.TelegramChatTest.append

    async def asyncSetUp(self):
        await fixtures.TelegramChatTest.asyncSetUp(self)
        await self.page.clock.set_fixed_time(fixtures.VIEW_NOW)

    async def test_unbound_numbered_keyboard_after_old_or_new_match_tail_is_not_guessed(self):
        for age_days in (3, 0):
            with self.subTest(age_days=age_days):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
                await self.open(
                    fixtures.incoming_like_bundle()
                    + fixtures.bubble(23, "Есть взаимная симпатия!",
                                      timestamp=fixtures.VIEW_NOW.timestamp() - age_days * 86400),
                    fixtures.incoming_like_menu_keyboard(),
                )
                batch = await self.adapter.poll()
                self.assertEqual(batch.incoming_likes, ())
                self.assertIsNone(batch.continuation)
                self.assertEqual(batch.messages, ())

    async def test_match_arrival_does_not_strand_pending_collected_bundle(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        await self.open(fixtures.incoming_like_bundle(), fixtures.incoming_like_menu_keyboard())
        before = await self.adapter.poll()
        self.assertIsNotNone(before.continuation)
        await self.append(fixtures.bubble(23, "Есть взаимная симпатия!"))
        after = await self.adapter.poll()
        self.assertIsNotNone(after.continuation)
        self.assertEqual(after.continuation.id, before.continuation.id)
        self.assertTrue(after.incoming_like_pending)
        self.assertEqual(after.incoming_likes, ())
        self.assertEqual([message.text for message in after.messages], ["Есть взаимная симпатия!"])

    async def test_explicit_resume_reply_collects_adjacent_pair_for_old_or_current_notice(self):
        for age_days in (3, 0):
            with self.subTest(age_days=age_days):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
                await self.open(revealed_pair() + fixtures.bubble(
                    22, "Есть взаимная симпатия!", timestamp=fixtures.VIEW_NOW.timestamp()-age_days*86400),
                    resume_keyboard(RESUME_LABEL.lower()))
                batch = await self.adapter.poll()
                self.assertIsNotNone(batch.continuation)
                self.assertEqual((batch.continuation.label, batch.continuation.kind),
                                 (RESUME_LABEL.lower(), "incoming_likes"))
                self.assertEqual([profile.id for profile in batch.incoming_likes], ["42:20"])
                self.assertTrue(batch.incoming_like_pending)
                self.assertIsNone(batch.card)
                self.assertEqual(batch.messages, ())

    async def test_resume_reply_returns_to_profiles_then_confirms_normal_like(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        self.adapter.receipt_timeout = 0.15
        await self.open(revealed_pair() + fixtures.bubble(22, "Есть взаимная симпатия!"),
                        resume_keyboard())
        await self.page.evaluate("""data=>{
            window.actions=[];
            document.addEventListener('click',event=>{
                const button=event.target.closest('button'); if(!button) return;
                window.actions.push(button.textContent.trim());
                const step=data[window.actions.length-1]; if(!step) return;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',step.rows);
                document.querySelector('.reply-keyboard').outerHTML=step.keyboard;
            });
        }""", [
            {"rows":fixtures.bubble(23, RESUME_LABEL, outgoing=True)
                    + fixtures.bubble(24, "Ирина, 27, Казань", photo=True),
             "keyboard":fixtures.rich_reply_keyboard()},
            {"rows":fixtures.outgoing_animated_emoji(25), "keyboard":fixtures.rich_reply_keyboard()},
        ])
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", like_limit=1, stop_phrase="Лайки закончились?",
            reaction_delay=0.001, poll_interval=0.001, idle_timeout=0.1))
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.COMPLETED, 1, 0, 0))
        self.assertEqual([profile.id for profile in report.incoming_likes], ["42:20"])
        self.assertEqual(await self.page.evaluate("window.actions"), [RESUME_LABEL, "❤️"])

    async def test_inline_resume_on_contact_collects_then_accepts_callback_receipt(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        self.adapter.receipt_timeout = 0.15
        rows = revealed_pair().removesuffix('</div>') + resume_keyboard(inline=True) + '</div>'
        await self.open(rows)
        batch = await self.adapter.poll()
        self.assertEqual([profile.id for profile in batch.incoming_likes], ["42:20"])
        self.assertIsNotNone(batch.continuation)
        await self.page.get_by_role("button", name=RESUME_LABEL, exact=True).evaluate(
            "(button,data)=>button.onclick=()=>{document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);"
            "document.querySelector('.chat.active').insertAdjacentHTML('beforeend',data.keyboard)}",
            {"rows":fixtures.bubble(22, "Ирина, 27, Казань", photo=True),
             "keyboard":fixtures.rich_reply_keyboard()})
        await self.adapter.advance(batch.continuation.id, batch.continuation.label)
        after = await self.adapter.poll()
        self.assertFalse(after.incoming_like_pending)
        self.assertEqual(after.card.text, "Ирина, 27, Казань")

    async def test_resume_reply_new_profile_without_outgoing_receipt_remains_uncertain(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        self.adapter.receipt_timeout = 0.12
        await self.open(revealed_pair() + fixtures.bubble(22, "Есть взаимная симпатия!"), resume_keyboard())
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        await self.page.get_by_role("button", name=RESUME_LABEL, exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            fixtures.bubble(23, "Ирина, 27, Казань", photo=True))
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id, prompt.label)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)
        self.assertTrue((await self.adapter.poll()).incoming_like_pending)

    async def test_explicit_resume_rejects_disabled_duplicate_and_stale_inline_buttons(self):
        for mutation in (
            "document.querySelector('button').disabled=true",
            "document.querySelector('.reply-markup').append(document.querySelector('button').cloneNode(true))",
            "document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend','<div class=\"bubble is-in\" data-mid=\"23\" data-peer-id=\"42\"><div class=\"bubble-content\"><div class=\"message\">Другой вопрос</div></div></div>')",
        ):
            with self.subTest(mutation=mutation):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
                await self.open(fixtures.bubble(22, "Есть взаимная симпатия!").removesuffix('</div>')
                                + resume_keyboard(inline=True) + '</div>')
                await self.page.evaluate(mutation)
                self.assertIsNone((await self.adapter.poll()).continuation)

    async def test_resume_source_changes_are_revalidated_before_dispatch(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        await self.open(fixtures.bubble(22, "Есть взаимная симпатия!"), resume_keyboard())
        await self.page.evaluate("window.clicks=0;document.addEventListener('click',()=>window.clicks++)")
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.page.locator('[data-mid="22"] .message').evaluate("element=>element.textContent='Другой текст'")
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_stale_global_resume_keyboard_cannot_be_rebound_to_a_new_profile(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        await self.open(fixtures.bubble(1, "Есть взаимная симпатия!"), resume_keyboard())
        self.assertIsNotNone((await self.adapter.poll()).continuation)
        await self.append(fixtures.bubble(2, "Ирина, 27, Казань", photo=True))
        after = await self.adapter.poll()
        self.assertIsNone(after.continuation)
        self.assertIsNone(after.card)

    async def test_explicit_resume_collects_only_contiguous_visible_pairs(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        earlier = (fixtures.bubble(10, "Ольга, 26, Москва", photo=True)
                   + fixtures.bubble(11, 'Отлично! Надеюсь хорошо проведете время 🙌 Начинай общаться 👉 '
                                     '<a href="#234567890">Ольга</a>'))
        archive = earlier.replace('data-mid="10"', 'data-mid="1"').replace('data-mid="11"', 'data-mid="2"')
        await self.open(archive + fixtures.bubble(3, fixtures.RETURN_LABEL, outgoing=True)
                        + earlier + revealed_pair() + fixtures.bubble(22, "Есть взаимная симпатия!"),
                        resume_keyboard())
        batch = await self.adapter.poll()
        self.assertEqual([profile.id for profile in batch.incoming_likes], ["42:10", "42:20"])
        self.assertIsNotNone(batch.continuation)

    async def test_changed_numbered_keyboard_after_notification_is_not_rebound(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        await self.open(fixtures.incoming_like_bundle(), fixtures.incoming_like_menu_keyboard())
        self.assertIsNotNone((await self.adapter.poll()).continuation)
        await self.append(fixtures.bubble(23, "Есть взаимная симпатия!"))
        await self.page.locator('button').first.evaluate("button=>button.dataset.payload='changed'")
        self.assertIsNone((await self.adapter.poll()).continuation)

    async def test_fresh_match_is_counted_once_while_resume_and_likes_continue(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        self.adapter.receipt_timeout = 0.15
        await self.open(revealed_pair() + fixtures.bubble(22, "Симпатия раскрыта."), resume_keyboard())
        await self.append(fixtures.bubble(23, "Есть взаимная симпатия!", timestamp=fixtures.VIEW_NOW.timestamp()))
        await self.page.evaluate("""data=>{
            window.actions=[];
            document.addEventListener('click',event=>{
                const button=event.target.closest('button'); if(!button) return;
                window.actions.push(button.textContent.trim());
                const step=data[window.actions.length-1]; if(!step) return;
                document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',step.rows);
                document.querySelector('.reply-keyboard').outerHTML=step.keyboard;
            });
        }""", [
            {"rows":fixtures.bubble(24, RESUME_LABEL, outgoing=True)
                    + fixtures.bubble(25, "Ирина, 27, Казань", photo=True),
             "keyboard":fixtures.rich_reply_keyboard()},
            {"rows":fixtures.outgoing_animated_emoji(26), "keyboard":fixtures.rich_reply_keyboard()},
        ])
        report = await run_session(self.adapter, Settings(
            "Есть взаимная симпатия!", like_limit=1, stop_phrase="Лайки закончились?",
            reaction_delay=0.001, poll_interval=0.001, idle_timeout=0.1))
        self.assertEqual((report.status, report.likes, report.matches), (RunStatus.COMPLETED, 1, 1))
        self.assertEqual([profile.id for profile in report.incoming_likes], ["42:20"])
        self.assertEqual(await self.page.evaluate("window.actions"), [RESUME_LABEL, "❤️"])

    async def test_inline_resume_unrelated_notice_cannot_confirm_or_retire_flow(self):
        self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
        self.adapter.receipt_timeout = 0.12
        await self.open(revealed_pair().removesuffix('</div>') + resume_keyboard(inline=True) + '</div>')
        prompt = (await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.page.get_by_role("button", name=RESUME_LABEL, exact=True).evaluate(
            "(button,html)=>button.onclick=()=>document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',html)",
            fixtures.bubble(22, "Есть взаимная симпатия!"))
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id, prompt.label)
        self.assertTrue((await self.adapter.poll()).incoming_like_pending)

    async def test_resume_checks_limit_reply_time_against_actual_navigation(self):
        for offset in (-3600, 0, None):
            with self.subTest(limit_age_seconds=offset):
                self.adapter = TelegramAdapter(self.page, "❤️", "👎", "Есть взаимная симпатия!")
                self.adapter.receipt_timeout = 0.15
                await self.open(revealed_pair() + fixtures.bubble(22, "Симпатия раскрыта."), resume_keyboard())
                prompt = (await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                timestamp = None if offset is None else fixtures.VIEW_NOW.timestamp() + offset
                response = (fixtures.bubble(23, RESUME_LABEL, outgoing=True)
                            + fixtures.bubble(24, fixtures.DAILY_CAP, timestamp=timestamp))
                if offset == -3600:
                    response += fixtures.bubble(25, "Ирина, 27, Казань", photo=True)
                await self.page.get_by_role("button", name=RESUME_LABEL, exact=True).evaluate(
                    "(button,data)=>button.onclick=()=>{"
                    "document.querySelector('.bubbles-inner').insertAdjacentHTML('beforeend',data.rows);"
                    "document.querySelector('.reply-keyboard').outerHTML=data.keyboard}",
                    {"rows": response, "keyboard": fixtures.rich_reply_keyboard()})
                if offset == -3600:
                    await self.adapter.advance(prompt.id, prompt.label)
                    batch = await self.adapter.poll()
                    self.assertIsNotNone(batch.card)
                    self.assertEqual(batch.card.text, "Ирина, 27, Казань")
                elif offset == 0:
                    await self.adapter.advance(prompt.id, prompt.label)
                    with self.assertRaises(RateLimited):
                        await self.adapter.poll()
                else:
                    with self.assertRaisesRegex(AdapterError, "время") as caught:
                        await self.adapter.advance(prompt.id, prompt.label)
                        await self.adapter.poll()
                    self.assertNotIsInstance(caught.exception, RateLimited)

