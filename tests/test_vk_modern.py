import asyncio
import json
import os
from pathlib import Path
import shutil
import unittest
from datetime import datetime, timezone

from playwright.async_api import async_playwright

from auto_liker.adapters.vk import VkAdapter
from auto_liker.application import run_session
from auto_liker.domain import ActionUncertain, AdapterError, ManualCheckRequired, RateLimited, Reaction, RunStatus, Settings


CHAT = "https://m.vk.ru/mail?act=show&peer=-42"


def message(cmid, text="Анкета", *, photo=True, outgoing=False, kind="Normal"):
    return {
        "kind": kind, "cmid": cmid, "peerId": -42,
        "authorId": 11 if outgoing else -42, "isOut": outgoing,
        "randomId": -1000 - cmid if outgoing else 0,
        "sentAt": cmid * 1000, "chunks": [{"kind": "Text", "text": text}],
        "attaches": {"photos": [{"kind": "Photo", "ownerId": -42, "id": cmid, "position": 1}]} if photo else {},
    }


HTML = """<div class="MVKMessenger__integrationRoot"><div class="MEApp"><div class="ConvoMain">
<a class="ConvoHeader__info" href="/mail/convo/-42">Сообщество</a>
<div class="ConvoHistory__flow"></div>
<div class="ConvoComposer__botKeyboard"><div class="BotKeyboard__row">
<button class="BotKeyboard__button" role="menuitem">❤️</button>
<button class="BotKeyboard__button" role="menuitem">👎</button>
</div></div></div></div></div>
<script>
window.convo = {peerId:-42, history:{confirmed:[],pending:[]},
    currentKeyboard:{kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
        {type:'text',label:'❤️',payload:'1'}, {type:'text',label:'👎',payload:'2'}]]},
    canWrite:{allowed:true}};
window.listeners = new Set();
window.store = {getState:()=>({convos:new Map([[-42, window.convo]])}),
    subscribe:listener=>{window.listeners.add(listener);return ()=>window.listeners.delete(listener)}};
window.render = () => {
    const history=document.querySelector('.ConvoHistory__flow'); history.replaceChildren();
    for (const node of window.convo.history.confirmed) {
        const model=node.item;
        const wrapper=document.createElement('div'); wrapper.dataset.itemkey=String(model.cmid);
        const article=document.createElement('article'); article.className='ConvoHistory__messageBlock';
        article.setAttribute('aria-labelledby', ':random-' + Math.random());
        article.innerHTML='<span data-testid="vkme_message_text"></span>';
        article.querySelector('span').textContent=model.chunks.map(c=>c.text||'').join('');
        article.__reactProps$fixture={children:{props:{message:model}}};
        article.__reactFiber$fixture={return:{memoizedProps:{value:window.store}}};
        wrapper.append(article);history.append(wrapper);
    }
    const keyboard=document.querySelector('.ConvoComposer__botKeyboard');
    const buttons=JSON.parse(JSON.stringify(window.convo.currentKeyboard.buttons)).flat();
    keyboard.__reactProps$fixture={children:[{props:{children:buttons.map(button=>({props:{button,authorId:-42,inline:false}}))}}]};
};
window.setMessages=(models,render=true)=>{
    window.convo.history.confirmed=models.map(item=>({kind:'Node',item}));
    if(render) window.render();
    for(const listener of [...window.listeners]) listener();
};
window.appendMessage=(model,render=true)=>window.setMessages(
    [...window.convo.history.confirmed.map(node=>node.item),model],render);
window.clicks=0;
document.addEventListener('click',()=>window.clicks++);
</script>"""


class VkModernFlowTests(unittest.IsolatedAsyncioTestCase):
    async def show_previous_day_restart(self, *, text="Лайки закончились?\n1. Смотреть анкеты.", sent_at="yesterday"):
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 12, tzinfo=timezone.utc))
        self.adapter = VkAdapter(self.page, "❤️", "👎", "Вы понравились", stop_phrase="Лайки закончились?",
                                 timezone_name="Europe/Moscow", restart_label="1")
        notice = message(10, text, photo=False)
        notice["sentAt"] = (datetime(2026, 11, 18, 12, tzinfo=timezone.utc).timestamp() * 1000
                            if sent_at == "yesterday" else sent_at)
        await self.open([notice])
        await self.page.evaluate("""() => {
            window.convo.currentKeyboard={kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
                {type:'text',label:'1',payload:'1'},{type:'text',label:'2',payload:'2'},
                {type:'text',label:'3',payload:'3'},{type:'text',label:'✈️ 4',payload:'4'}]]};
            const root=document.querySelector('.ConvoComposer__botKeyboard');
            root.innerHTML=window.convo.currentKeyboard.buttons.flat().map(button=>
                '<button class="BotKeyboard__button" role="menuitem">'+button.label+'</button>').join('');
            window.render();
            for(const listener of window.listeners) listener();
        }""")

    async def test_restart_is_offered_for_today_future_and_undated_limit_messages(self):
        now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        for sent_at in (None, "invalid", now.timestamp()*1000, now.timestamp()*1000+86400000):
            with self.subTest(sent_at=sent_at):
                await self.show_previous_day_restart(sent_at=sent_at)
                batch = await self.adapter.poll()
                self.assertEqual(batch.continuation.label, "1")
                self.assertIsNone(batch.card)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_verified_main_menu_offers_view_profiles_without_a_limit_notice(self):
        await self.show_previous_day_restart(text="1. Смотреть анкеты.\n2. Моя анкета.")
        batch = await self.adapter.poll()
        self.assertIsNotNone(batch.continuation)
        self.assertEqual(batch.continuation.label, "1")
        self.assertIsNone(batch.card)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_main_menu_does_not_guess_numeric_one_without_the_view_profiles_option(self):
        await self.show_previous_day_restart(text="1. Настройки.\n2. Моя анкета.")
        batch = await self.adapter.poll()
        self.assertIsNone(batch.continuation)
        self.assertIsNone(batch.card)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_main_menu_probe_stops_on_a_fresh_limit_reply_without_repeating_one(self):
        now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        await self.show_previous_day_restart(text="1. Смотреть анкеты.\n2. Моя анкета.")
        reply = message(11, "Лайки закончились?\n1. Смотреть анкеты.", photo=False)
        reply["sentAt"] = now.timestamp() * 1000
        await self.page.get_by_role("menuitem", name="1", exact=True).evaluate(
            "(button,reply)=>button.onclick=()=>window.appendMessage(reply)", reply)
        report = await run_session(self.adapter, Settings(
            "Вы понравились", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1), wall_clock=lambda: now)
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.RATE_LIMITED, 0, 0))
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_restart_new_near_or_future_limit_reply_confirms_stop_without_text_receipt(self):
        now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        for delta in (-60000, 0, 60000):
            with self.subTest(delta=delta):
                await self.show_previous_day_restart(sent_at=now.timestamp()*1000)
                reply = message(11, "Лайки закончились?\n1. Смотреть анкеты.", photo=False)
                reply["sentAt"] = now.timestamp()*1000+delta
                await self.page.get_by_role("menuitem", name="1", exact=True).evaluate(
                    "(button,reply)=>button.onclick=()=>window.appendMessage(reply)", reply)
                prompt = (await self.adapter.poll()).continuation
                await self.adapter.advance(prompt.id, prompt.label)
                with self.assertRaises(RateLimited) as caught:
                    await self.adapter.poll()
                self.assertTrue(caught.exception.messages[0].stop_confirmed)
                self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_restart_ignores_new_historical_limit_and_same_id_timestamp_edits(self):
        now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        await self.show_previous_day_restart(sent_at=now.timestamp()*1000)
        reply = message(12, "Лайки закончились?\n1. Смотреть анкеты.", photo=False)
        reply["sentAt"] = now.timestamp()*1000-60001
        await self.page.get_by_role("menuitem", name="1", exact=True).evaluate(
            """(button,reply)=>button.onclick=()=>{
                window.convo.history.confirmed[0].item.sentAt=Date.now()+60000;
                window.appendMessage({kind:'Normal',cmid:11,peerId:-42,isOut:true,sentAt:Date.now(),
                    chunks:[{kind:'Text',text:'1'}],attaches:{}});
                window.appendMessage(reply);
            }""", reply)
        prompt = (await self.adapter.poll()).continuation
        await self.adapter.advance(prompt.id,prompt.label)
        batch = await self.adapter.poll()
        self.assertIsNone(batch.continuation)
        self.assertTrue(all(m.stop_confirmed is False for m in batch.messages if "Лайки закончились?" in m.text))
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_restart_new_undated_limit_reply_reports_unverifiable_time(self):
        await self.show_previous_day_restart()
        reply = message(11, "Лайки закончились?", photo=False)
        reply["sentAt"] = None
        await self.page.get_by_role("menuitem", name="1", exact=True).evaluate(
            "(button,reply)=>button.onclick=()=>window.appendMessage(reply)", reply)
        prompt = (await self.adapter.poll()).continuation
        with self.assertRaises(AdapterError) as caught:
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertNotIsInstance(caught.exception, RateLimited)
        self.assertFalse(any(m.stop_confirmed for m in caught.exception.messages))
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_restart_stale_reply_allows_like_and_undated_final_reply_keeps_confirmed_count(self):
        await self.show_previous_day_restart()
        now=datetime(2026,11,19,12,tzinfo=timezone.utc)
        models=[message(11,'1',photo=False,outgoing=True),
                message(12,'Лайки закончились?',photo=False),
                message(13,'Ирина, 25, Москва',photo=False),
                message(14,'❤️',photo=False,outgoing=True),
                message(15,'Лайки закончились?',photo=False)]
        for model in models:
            model['sentAt']=now.timestamp()*1000
        models[1]['sentAt']-=60001
        models[-1]['sentAt']=None
        await self.page.get_by_role('menuitem',name='1',exact=True).evaluate(
            """(button,models)=>button.onclick=()=>{
                window.appendMessage(models[0]); window.appendMessage(models[1]);
                window.convo.currentKeyboard={kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
                    {type:'text',label:'❤️',payload:'1'},{type:'text',label:'👎',payload:'2'}]]};
                const root=document.querySelector('.ConvoComposer__botKeyboard');
                root.innerHTML='<button class="BotKeyboard__button" role="menuitem">❤️</button>'
                    +'<button class="BotKeyboard__button" role="menuitem">👎</button>';
                window.appendMessage(models[2]);
                root.firstElementChild.onclick=()=>{
                    window.appendMessage(models[3]);window.appendMessage(models[4]);
                };
            }""",models)
        report=await run_session(self.adapter,Settings(
            'Вы понравились',stop_phrase='Лайки закончились?',reaction_delay=.001,
            poll_interval=.001,idle_timeout=1),wall_clock=lambda:now)
        self.assertEqual((report.status,report.likes),(RunStatus.ERROR,1))
        self.assertIn('времени',report.detail)
        self.assertEqual(await self.page.evaluate('window.clicks'),2)

    async def test_previous_day_restart_returns_to_profiles_and_counts_only_confirmed_likes(self):
        await self.show_previous_day_restart()
        models = [message(11, "1", photo=False, outgoing=True), message(12, "Ирина, 25, Москва", photo=False),
                  message(13, "❤️", photo=False, outgoing=True), message(14, "Лайки закончились?", photo=False),
                  message(15, "Вы понравились", photo=False)]
        for model in models:
            model["sentAt"] = datetime(2026, 11, 19, 12, tzinfo=timezone.utc).timestamp() * 1000
        await self.page.get_by_role("menuitem", name="1", exact=True).evaluate(
            """(button,models)=>button.onclick=()=>{
                window.appendMessage(models[0]);
                window.convo.currentKeyboard={kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
                    {type:'text',label:'❤️',payload:'1'},{type:'text',label:'👎',payload:'2'}]]};
                const root=document.querySelector('.ConvoComposer__botKeyboard');
                root.innerHTML='<button class="BotKeyboard__button" role="menuitem">❤️</button>'
                    + '<button class="BotKeyboard__button" role="menuitem">👎</button>';
                window.appendMessage(models[1]);
                root.firstElementChild.onclick=()=>{
                    for(const model of models.slice(2)) window.appendMessage(model);
                };
            }""", models,
        )
        report = await run_session(self.adapter, Settings(
            "Вы понравились", stop_phrase="Лайки закончились?", reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1, timezone_name="Europe/Moscow",
        ), wall_clock=lambda: datetime(2026, 11, 19, 12, tzinfo=timezone.utc))
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),
                         (RunStatus.RATE_LIMITED,1,0,1))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_previous_day_restart_requires_the_verified_menu_option(self):
        await self.show_previous_day_restart(text="Лайки закончились?\n1. Другая команда.")
        batch = await self.adapter.poll()
        self.assertIsNone(batch.continuation)
        self.assertIsNone(batch.card)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_previous_day_restart_rejects_disabled_duplicate_and_pending_buttons(self):
        for mutation in (
            "document.querySelector('.BotKeyboard__button').disabled=true",
            "document.querySelector('.ConvoComposer__botKeyboard').append(document.querySelector('.BotKeyboard__button').cloneNode(true))",
            "window.convo.history.pending=[{kind:'Sending'}]",
            "window.convo.currentKeyboard.buttons[0][0].type='open_link';window.render()",
            "document.querySelector('.BotKeyboard__button').outerHTML='<a href=\"/other\"><button class=\"BotKeyboard__button\" role=\"menuitem\">1</button></a>'",
        ):
            with self.subTest(mutation=mutation):
                await self.show_previous_day_restart()
                await self.page.evaluate(mutation)
                self.assertIsNone((await self.adapter.poll()).continuation)
                self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_restart_still_revalidates_payload(self):
        await self.show_previous_day_restart()
        prompt = (await self.adapter.poll()).continuation
        self.assertEqual(prompt.label,"1")
        await self.page.evaluate("window.convo.currentKeyboard.buttons[0][0].payload='changed'")
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_restart_reply_time_is_anchored_to_dispatch_not_menu_poll(self):
        now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        for minutes in (0, 5):
            with self.subTest(minutes=minutes):
                await self.show_previous_day_restart()
                prompt = (await self.adapter.poll()).continuation
                await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 12, 5, tzinfo=timezone.utc))
                reply=message(12,"Лайки закончились?",photo=False)
                reply['sentAt']=now.timestamp()*1000+minutes*60000
                await self.page.get_by_role('menuitem',name='1',exact=True).evaluate(
                    """(button,reply)=>button.onclick=()=>{
                        window.appendMessage({kind:'Normal',cmid:11,peerId:-42,isOut:true,sentAt:Date.now(),
                            chunks:[{kind:'Text',text:'1'}],attaches:{}});
                        window.appendMessage(reply);
                    }""", reply)
                await self.adapter.advance(prompt.id,prompt.label)
                if minutes:
                    with self.assertRaises(RateLimited):
                        await self.adapter.poll()
                else:
                    batch=await self.adapter.poll()
                    self.assertFalse(batch.messages[-1].stop_confirmed)
                self.assertEqual(await self.page.evaluate('window.clicks'),1)

    async def test_previous_day_restart_is_blocked_by_a_new_current_day_limit(self):
        await self.show_previous_day_restart()
        prompt = (await self.adapter.poll()).continuation
        current = message(11, "Лайки закончились?", photo=False)
        current["sentAt"] = datetime(2026, 11, 19, 12, tzinfo=timezone.utc).timestamp() * 1000
        await self.append(current, render=False)
        with self.assertRaises(RateLimited):
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_previous_day_restart_uses_original_sent_time_not_edit_time(self):
        await self.show_previous_day_restart()
        await self.page.evaluate("""updatedAt=>{
            window.convo.history.confirmed[0].item.updatedAt=updatedAt;
            window.render();
            for(const listener of window.listeners) listener();
        }""", datetime(2026, 11, 19, 12, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual((await self.adapter.poll()).continuation.label, "1")

    async def test_previous_day_stop_photo_is_never_an_actionable_profile(self):
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 12, tzinfo=timezone.utc))
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?",
                                 timezone_name="Europe/Moscow")
        notice = message(10, "Лайки закончились?", photo=True)
        notice["sentAt"] = datetime(2026, 11, 18, 12, tzinfo=timezone.utc).timestamp() * 1000
        await self.open([notice])
        self.assertIsNone((await self.adapter.poll()).card)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_queued_stop_is_rechecked_after_the_calendar_day_changes(self):
        await self.show_previous_day_restart()
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 20, 59, 59, tzinfo=timezone.utc))
        notice = message(11, "Лайки закончились? Попробуйте позже", photo=False)
        notice["sentAt"] = datetime(2026, 11, 19, 20, 59, tzinfo=timezone.utc).timestamp() * 1000
        await self.append(notice, render=False)
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 21, tzinfo=timezone.utc))
        batch = await self.adapter.poll()
        self.assertEqual([m.id for m in batch.messages], ["-42:11"])
        self.assertIsNone(batch.card)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_previous_day_stop_and_generic_limit_copy_are_ignored(self):
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 0, 30, tzinfo=timezone.utc))
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?",
                                 timezone_name="Europe/Moscow")
        old = message(10, "Лайки закончились? Попробуйте позже", photo=False)
        old["sentAt"] = datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc).timestamp() * 1000
        await self.open([old])
        batch = await self.adapter.poll()
        self.assertIsNone(batch.card)
        self.assertEqual(batch.messages, ())
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_stop_uses_configured_calendar_day_instead_of_utc_date(self):
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 0, 30, tzinfo=timezone.utc))
        notice = message(10, "Лайки закончились?", photo=False)
        notice["sentAt"] = datetime(2026, 11, 18, 21, 30, tzinfo=timezone.utc).timestamp() * 1000
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?",
                                 timezone_name="Europe/Moscow")
        await self.open([notice])
        with self.assertRaises(RateLimited):
            await self.adapter.poll()
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?", timezone_name="UTC")
        await self.open([notice])
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_unknown_or_future_stop_date_still_stops(self):
        await self.page.clock.set_fixed_time(datetime(2026, 11, 19, 12, tzinfo=timezone.utc))
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?",
                                 timezone_name="Europe/Moscow")
        for sent_at in (None, "invalid", datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp() * 1000,
                        253402300800000):  # 10000-01-01 must never look like a previous day.
            with self.subTest(sent_at=sent_at):
                notice = message(10, "Лайки закончились?", photo=False)
                notice["sentAt"] = sent_at
                await self.open([notice])
                with self.assertRaises(RateLimited):
                    await self.adapter.poll()

    async def test_new_messages_expose_aware_server_timestamp(self):
        await self.open()
        await self.append(message(11, "Уведомление", photo=False))
        notice = (await self.adapter.poll()).messages[0]
        self.assertEqual(notice.sent_at, datetime.fromtimestamp(11, timezone.utc))

    async def test_configured_daily_limit_on_current_photo_stops_immediately(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?")
        await self.open([message(10, "ЛАЙКИ\n  ЗАКОНЧИЛИСЬ? Возвращайся завтра", photo=True)])
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertIn("Лайки закончились?", str(caught.exception))
        self.assertEqual(caught.exception.messages, ())
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_historical_and_outgoing_daily_limit_text_do_not_stop_current_profile(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?")
        await self.open([message(8, "Лайки закончились?", photo=False),
                         message(9, "Лайки закончились?", photo=False, outgoing=True), message(10)])
        self.assertIsNotNone((await self.adapter.poll()).card)
        await self.append(message(11, "Лайки закончились?", photo=False, outgoing=True))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_current_daily_limit_is_not_hidden_by_a_later_outgoing_message(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?")
        await self.open([message(10, "Лайки закончились?", photo=False),
                         message(11, "❤️", photo=False, outgoing=True)])
        with self.assertRaises(RateLimited):
            await self.adapter.poll()
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_daily_limit_before_dispatch_blocks_click_and_keeps_notifications(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", "Вы понравились", stop_phrase="Лайки закончились?")
        await self.open()
        original = (await self.adapter.poll()).card
        await self.append(message(11, "Лайки закончились?", photo=True), render=False)
        await self.append(message(12, "Вы понравились", photo=False), render=False)
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Лайки закончились?", "Вы понравились"])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_daily_limit_after_confirmed_outgoing_keeps_the_last_like_receipt(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", "Вы понравились", stop_phrase="Лайки закончились?")
        await self.open()
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(11, "❤️", photo=False, outgoing=True),
             message(12, "Лайки закончились?", photo=False),
             message(13, "Вы понравились", photo=False)],
        )
        await self.adapter.react(original.id, Reaction.LIKE)
        await self.append(message(14, "Вы понравились", photo=False), render=False)
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Лайки закончились?", "Вы понравились", "Вы понравились"])
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_daily_limit_without_outgoing_receipt_never_accepts_a_callback_next_card(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", "Вы понравились", stop_phrase="Лайки закончились?")
        await self.open()
        await self.page.evaluate("""() => {
            for (const button of window.convo.currentKeyboard.buttons[0]) button.type='callback';
            window.render();
        }""")
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(11, "Лайки закончились?", photo=False), message(12)],
        )
        with self.assertRaises(ActionUncertain) as caught:
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertIn("Лайки закончились?", [m.text for m in caught.exception.messages])
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_deferred_daily_limit_retains_saved_notifications_after_disconnect(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", "Вы понравились", stop_phrase="Лайки закончились?")
        await self.open()
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(11, "❤️", photo=False, outgoing=True),
             message(12, "Лайки закончились?", photo=False),
             message(13, "Вы понравились", photo=False)],
        )
        await self.adapter.react(original.id, Reaction.LIKE)
        await self.page.close()
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertIn("Лайки закончились?", str(caught.exception))
        self.assertEqual([m.text for m in caught.exception.messages],
                         ["Лайки закончились?", "Вы понравились"])

    async def test_text_only_profile_is_actionable_with_its_actual_photo_flag(self):
        await self.open([message(10, "Анна, 16, Москва. Люблю книги", photo=False)])
        card = (await self.adapter.poll()).card
        self.assertIsNotNone(card)
        self.assertFalse(card.has_photo)
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(11, "❤️", photo=False, outgoing=True),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_text_only_profiles_use_the_filter_through_the_session(self):
        await self.open([message(10, "Ирина, 27, Москва. КУРЮ.", photo=False)])
        await self.page.get_by_role("menuitem", name="👎").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(11, "👎", photo=False, outgoing=True),
             message(12, "Ян, 100, Казань. Читаю", photo=False)],
        )
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(13, "❤️", photo=False, outgoing=True),
        )
        report = await run_session(self.adapter, Settings(
            "Вы понравились", 1, excluded_words=("курю",), reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=0.05,
        ))
        self.assertEqual((report.status, report.likes, report.dislikes),
                         (RunStatus.COMPLETED, 1, 1))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_plain_menu_ad_and_notification_do_not_become_profiles(self):
        await self.open([message(10, "Продолжить просмотр анкет?", photo=False)])
        for cmid, text in enumerate(
            ("Реклама — подпишитесь на канал", "Вы понравились 3 людям",
             "Акция, 2000, скидки!", "Продолжить, 0, дальше"), start=11,
        ):
            await self.append(message(cmid, text, photo=False))
            self.assertIsNone((await self.adapter.poll()).card)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_separate_text_description_replaces_the_photo_decision(self):
        await self.open([message(10, "")])
        original = (await self.adapter.poll()).card
        await self.append(message(11, "Анна, 25, Москва. Курю", photo=False))
        current = (await self.adapter.poll()).card
        self.assertIsNotNone(current)
        self.assertFalse(current.has_photo)
        self.assertIn("Курю", current.text)
        with self.assertRaises(AdapterError):
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        executable = os.environ.get("AUTO_LIKER_CHROMIUM") or shutil.which("chromium")
        if not executable and not Path(self.pw.chromium.executable_path).is_file():
            self.skipTest("Нужен Chromium")
        self.browser = await self.pw.chromium.launch(executable_path=executable)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()
        await self.page.clock.set_fixed_time(datetime(1970, 1, 1, 12, tzinfo=timezone.utc))
        self.adapter = VkAdapter(self.page, "❤️", "👎", "вы понравились")

    async def open(self, models=None):
        models = [message(10)] if models is None else models
        initial = HTML.replace("</script>", "window.setMessages(" + json.dumps(models, ensure_ascii=False) + ");</script>")
        await self.page.route(CHAT, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=initial))
        await self.adapter.open_chat(CHAT)

    async def append(self, model, *, render=True):
        await self.page.evaluate("({model,render})=>window.appendMessage(model,render)",
                                 {"model": model, "render": render})

    async def show_continuation(self, *, kind="text"):
        await self.open([message(10, "Можно вернуться к анкетам", photo=False)])
        await self.page.evaluate("""kind => {
            window.convo.currentKeyboard={kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
                {type:'text',label:'Анкеты в Telegram',payload:'tg'},
                {type:kind,label:'Анкеты в VK',payload:'vk'}]]};
            const root=document.querySelector('.ConvoComposer__botKeyboard');
            root.innerHTML='<button class="BotKeyboard__button" role="menuitem">Анкеты в Telegram</button>'
                + '<button class="BotKeyboard__button" role="menuitem">Анкеты в VK</button>';
            window.render();
            for(const listener of window.listeners) listener();
        }""", kind)

    async def test_continuation_returns_to_profiles_without_consuming_a_like(self):
        await self.show_continuation()
        await self.page.get_by_role("menuitem", name="Анкеты в VK", exact=True).evaluate(
            """(button,models)=>button.onclick=()=>{
                window.appendMessage(models[0]);window.appendMessage(models[1]);
                window.convo.currentKeyboard={kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
                    {type:'text',label:'❤️',payload:'1'},{type:'text',label:'👎',payload:'2'}]]};
                const root=document.querySelector('.ConvoComposer__botKeyboard');
                root.innerHTML='<button class="BotKeyboard__button" role="menuitem">❤️</button>'
                    + '<button class="BotKeyboard__button" role="menuitem">👎</button>';
                window.appendMessage(models[2]);
                root.firstElementChild.onclick=()=>{
                    window.appendMessage(models[3]);window.appendMessage(models[4]);
                };
            }""",
            [message(11,"Анкеты в VK",photo=False,outgoing=True),
             message(12,"Вы понравились",photo=False),message(13,"Ирина, 26, Москва",photo=False),
             message(14,"❤️",photo=False,outgoing=True),message(15,"Вы понравились",photo=False)],
        )
        report = await run_session(self.adapter, Settings(
            "Вы понравились", 1, reaction_delay=0.001, poll_interval=0.001, idle_timeout=1,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),
                         (RunStatus.COMPLETED,1,0,2))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_continuation_payload_change_blocks_the_old_button(self):
        await self.show_continuation()
        prompt = (await self.adapter.poll()).continuation
        self.assertEqual(prompt.label,"Анкеты в VK")
        await self.page.evaluate("window.convo.currentKeyboard.buttons[0][1].payload='changed'")
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"),0)

    async def test_uncertain_continuation_stops_without_spending_reaction_budget_or_retrying(self):
        await self.show_continuation()
        self.adapter.receipt_timeout = 0.12
        await self.page.get_by_role("menuitem", name="Анкеты в VK", exact=True).evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(11,"Вы понравились",photo=False),
        )
        report = await run_session(self.adapter, Settings(
            "Вы понравились",1,reaction_delay=0.001,poll_interval=0.001,idle_timeout=1,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),
                         (RunStatus.UNCERTAIN,0,0,1))
        self.assertEqual(await self.page.evaluate("window.clicks"),1)

    async def test_continuation_callback_accepts_a_new_profile(self):
        await self.show_continuation(kind="callback")
        prompt = (await self.adapter.poll()).continuation
        await self.page.get_by_role("menuitem",name="Анкеты в VK",exact=True).evaluate(
            """(button,model)=>button.onclick=()=>{
                window.convo.currentKeyboard={kind:'InputKeyboard',authorId:-42,oneTime:false,buttons:[[
                    {type:'text',label:'❤️',payload:'1'},{type:'text',label:'👎',payload:'2'}]]};
                const root=document.querySelector('.ConvoComposer__botKeyboard');
                root.innerHTML='<button class="BotKeyboard__button" role="menuitem">❤️</button>'
                    + '<button class="BotKeyboard__button" role="menuitem">👎</button>';
                window.appendMessage(model);
            }""",
            message(11,"Ирина, 26, Москва",photo=False),
        )
        await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.page.evaluate("window.clicks"),1)

    async def test_disabled_continuation_is_not_offered(self):
        await self.show_continuation()
        await self.page.get_by_role("menuitem",name="Анкеты в VK",exact=True).evaluate(
            "button=>button.disabled=true",
        )
        self.assertIsNone((await self.adapter.poll()).continuation)
        self.assertEqual(await self.page.evaluate("window.clicks"),0)

    async def test_stable_cmid_and_card_survive_a_react_rerender(self):
        await self.open()
        first = await self.adapter.poll()
        self.assertEqual(first.messages, ())
        self.assertEqual(first.card.text, "Анкета")
        self.assertIn(":10:", first.card.id)
        await self.page.evaluate("window.render()")
        second = await self.adapter.poll()
        self.assertEqual(second.messages, ())
        self.assertEqual(second.card.id, first.card.id)

    async def test_partial_history_waits_for_latest_known_message_before_baseline(self):
        await self.open([message(1, "Старая анкета")])
        await self.page.evaluate("window.convo.timestamp=100")
        # Reopen the watcher while the store contains only an older history page.
        from auto_liker.adapters.vk_modern import WATCH_MODERN
        await self.adapter._observer.evaluate("observer=>observer.dispose()")
        self.adapter._observer = await self.page.evaluate_handle(
            WATCH_MODERN, {"peer":"-42", "labels":["❤", "👎"], "phrase":"вы понравились"},
        )
        self.assertIsNone((await self.adapter.poll()).card)
        await self.append(message(50, "Вы понравились", photo=False))
        self.assertEqual((await self.adapter.poll()).messages, ())
        await self.append(message(100, "Текущая анкета"))
        baseline = await self.adapter.poll()
        self.assertEqual(baseline.messages, ())
        self.assertEqual(baseline.card.text, "Текущая анкета")
        await self.append(message(101, "Вы понравились", photo=False), render=False)
        self.assertEqual([m.id for m in (await self.adapter.poll()).messages], ["-42:101"])

    async def test_partial_initial_history_does_not_replay_an_old_daily_limit(self):
        self.adapter = VkAdapter(self.page, "❤️", "👎", stop_phrase="Лайки закончились?")
        await self.open([message(1, "Лайки закончились?", photo=False)])
        await self.page.evaluate("window.convo.timestamp=100")
        from auto_liker.adapters.vk_modern import WATCH_MODERN
        await self.adapter._observer.evaluate("observer=>observer.dispose()")
        self.adapter._observer = await self.page.evaluate_handle(
            WATCH_MODERN, {"peer":"-42", "labels":["❤", "👎"], "phrase":"", "stopPhrase":"Лайки закончились?"},
        )
        batch = await self.adapter.poll()
        self.assertEqual(batch.messages, ())
        self.assertIsNone(batch.card)
        await self.append(message(100, "Текущая анкета"))
        self.assertIsNotNone((await self.adapter.poll()).card)

    async def test_session_filters_profiles_and_counts_notifications_during_confirmed_reactions(self):
        await self.open([message(10, "КУРЮ")])
        await self.page.get_by_role("menuitem", name="👎").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(11, "👎", photo=False, outgoing=True),
             message(12, "Вы понравились", photo=False), message(13, "Знакомлюсь")],
        )
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(14, "❤️", photo=False, outgoing=True),
             message(15, "Вы понравились", photo=False)],
        )
        report = await run_session(self.adapter, Settings(
            "Вы понравились", 1, excluded_words=("курю",), reaction_delay=0.001,
            poll_interval=0.001, idle_timeout=1,
        ))
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.COMPLETED, 1, 1, 2))
        self.assertEqual(await self.page.evaluate("window.clicks"), 2)

    async def test_store_updates_for_another_peer_are_ignored(self):
        await self.open()
        await self.adapter.poll()
        await self.page.evaluate("""() => {
            window.other={peerId:-43,history:{confirmed:[],pending:[]}};
            window.store.getState=()=>({convos:new Map([[-42,window.convo],[-43,window.other]])});
        }""")
        await self.page.evaluate("""model => {
            model.peerId=-43;
            window.other.history.confirmed.push({kind:'Node',item:model});
            for (const listener of window.listeners) listener();
        }""", message(11, "Вы понравились", photo=False))
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_store_events_are_retained_without_rendering_and_do_not_replay_history(self):
        await self.open([message(10), message(11, "Старая симпатия", photo=False)])
        self.assertEqual((await self.adapter.poll()).messages, ())
        await self.append(message(12, "Вы понравились", photo=False), render=False)
        await self.append(message(13, "Вы понравились", photo=False), render=False)
        await self.append(message(14, "Вы понравились", photo=False, outgoing=True), render=False)
        batch = await self.adapter.poll()
        self.assertEqual([(m.id, m.text) for m in batch.messages],
                         [("-42:12", "Вы понравились"), ("-42:13", "Вы понравились")])
        self.assertEqual((await self.adapter.poll()).messages, ())
        await self.page.evaluate("m=>window.setMessages([m,...window.convo.history.confirmed.map(n=>n.item)])",
                                 message(1, "История", photo=False))
        self.assertEqual((await self.adapter.poll()).messages, ())

    async def test_confirmed_outgoing_is_receipt_even_with_nonzero_random_id(self):
        await self.open()
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(11, "❤️", photo=False, outgoing=True))
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_pending_reply_blocks_a_click_and_cannot_supply_its_receipt(self):
        await self.open()
        card = (await self.adapter.poll()).card
        await self.page.evaluate("m=>{window.convo.history.pending=[m];for(const fn of window.listeners)fn()}",
                                 message(0, "❤️", photo=False, outgoing=True, kind="Sending"))
        self.assertIsNone((await self.adapter.poll()).card)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_pending_after_our_click_is_not_confirmation(self):
        await self.open()
        card = (await self.adapter.poll()).card
        self.adapter.receipt_timeout = 0.12
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>{window.convo.history.pending=[model];for(const fn of window.listeners)fn()}",
            message(0, "❤️", photo=False, outgoing=True, kind="Sending"))
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_photo_or_text_edit_invalidates_a_pending_decision(self):
        await self.open()
        original = (await self.adapter.poll()).card
        replacement = message(10, "Теперь есть стоп-слово")
        replacement["attaches"]["photos"][0]["id"] = 777
        await self.page.evaluate("m=>window.setMessages([m])", replacement)
        with self.assertRaises(AdapterError):
            await self.adapter.react(original.id, Reaction.LIKE)
        current = (await self.adapter.poll()).card
        self.assertNotEqual(original.id, current.id)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_notice_tail_keeps_a_previously_bound_keyboard_and_collects_match_during_click(self):
        await self.open()
        original = (await self.adapter.poll()).card
        await self.append(message(11, "Вы понравились", photo=False))
        card = (await self.adapter.poll()).card
        self.assertEqual(card.id, original.id)
        await self.page.get_by_role("menuitem", name="👎").evaluate(
            "(button,models)=>button.onclick=()=>{for(const model of models)window.appendMessage(model)}",
            [message(12, "Вы понравились", photo=False), message(13, "👎", photo=False, outgoing=True),
             message(14, "Следующая")])
        await self.adapter.react(card.id, Reaction.DISLIKE)
        batch = await self.adapter.poll()
        self.assertEqual([m.text for m in batch.messages], ["Вы понравились", "Следующая"])
        self.assertEqual(batch.card.text, "Следующая")

    async def test_next_incoming_card_with_pending_text_is_not_a_receipt(self):
        await self.open()
        self.adapter.receipt_timeout = 0.12
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            """(button,models)=>button.onclick=()=>{
                window.convo.history.pending=[models[0]];
                window.appendMessage(models[1]);
            }""",
            [message(0, "❤️", photo=False, outgoing=True, kind="Sending"), message(11, "Следующая")],
        )
        report = await run_session(self.adapter, Settings(
            "Вы понравились", 1, reaction_delay=0.001, poll_interval=0.001, idle_timeout=1,
        ))
        self.assertEqual((report.status, report.likes), (RunStatus.UNCERTAIN, 0))
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_incoming_card_without_confirmed_text_reply_is_not_a_receipt(self):
        await self.open()
        card = (await self.adapter.poll()).card
        self.adapter.receipt_timeout = 0.12
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(11, "Входящая анкета"),
        )
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_callback_reaction_accepts_a_new_confirmed_card_as_response(self):
        await self.open()
        await self.page.evaluate("""() => {
            for (const button of window.convo.currentKeyboard.buttons[0]) button.type='callback';
            window.render();
        }""")
        card = (await self.adapter.poll()).card
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(11, "Ответ бота"),
        )
        await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual((await self.adapter.poll()).card.text, "Ответ бота")
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_keyboard_store_change_without_render_does_not_rebind_after_poll(self):
        await self.open()
        original = (await self.adapter.poll()).card
        await self.page.evaluate("window.convo.currentKeyboard.buttons[0][0].payload='changed'")
        self.assertIsNone((await self.adapter.poll()).card)
        with self.assertRaises(AdapterError):
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_keyboard_change_after_an_accepted_reaction_does_not_repeat_the_card(self):
        await self.open()
        original = (await self.adapter.poll()).card
        await self.page.get_by_role("menuitem", name="❤️").evaluate(
            "(button,model)=>button.onclick=()=>window.appendMessage(model)",
            message(11, "❤️", photo=False, outgoing=True))
        await self.adapter.react(original.id, Reaction.LIKE)
        await self.page.evaluate("m=>{window.convo.currentKeyboard.buttons[0][0].payload='new';window.setMessages([m])}",
                                 message(10))
        self.assertIsNone((await self.adapter.poll()).card)
        with self.assertRaises(AdapterError):
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 1)

    async def test_match_tail_with_a_replaced_keyboard_does_not_reuse_an_old_card(self):
        await self.open()
        await self.adapter.poll()
        await self.page.evaluate("window.convo.currentKeyboard.buttons[0][0].payload='changed'")
        await self.append(message(11, "Вы понравились", photo=False))
        self.assertIsNone((await self.adapter.poll()).card)

    async def test_route_and_header_are_verified_before_clicking(self):
        await self.open()
        card = (await self.adapter.poll()).card
        await self.page.locator(".ConvoHeader__info").evaluate("el=>el.href='/mail/convo/-43'")
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

    async def test_limit_preserves_notifications_from_the_same_store_update(self):
        await self.open()
        await self.append(message(11, "Слишком много запросов", photo=False), render=False)
        await self.append(message(12, "Вы понравились", photo=False), render=False)
        with self.assertRaises(RateLimited) as caught:
            await self.adapter.poll()
        self.assertIn("Вы понравились", [m.text for m in caught.exception.messages])

    async def test_manual_check_blocks_the_reaction_and_preserves_notifications(self):
        await self.open()
        original = (await self.adapter.poll()).card
        await self.append(message(11, "Вы понравились", photo=False))
        await self.page.evaluate("document.body.insertAdjacentHTML('beforeend','<div role=dialog>Проверка безопасности</div>')")
        with self.assertRaises(ManualCheckRequired) as caught:
            await self.adapter.react(original.id, Reaction.LIKE)
        self.assertEqual([m.text for m in caught.exception.messages], ["Вы понравились"])
        self.assertEqual(await self.page.evaluate("window.clicks"), 0)

