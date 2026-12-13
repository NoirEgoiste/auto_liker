"""VK Dating contract tests with a local miniapp and fake server responses."""

import asyncio
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from auto_liker.adapters.vk_dating import VkDatingAdapter
from auto_liker.application import run_session
from auto_liker.domain import (
    ActionNotSent, ActionUncertain, AdapterError, ManualCheckRequired, Message, RateLimited, Reaction,
    RunStatus, Settings,
)


TOP = "https://vk.ru/dating"
APP = "https://miniapp.vkdating-app.ru/index.html#/"
API = "https://vkdating-app.ru/api/dating.like"
SUCCESS = {
    "is_reaction_upgrade_expected": False,
    "remaining": 98,
    "reset_after": "0001-01-01T00:00:00Z",
    "server_time": "2026-11-20T21:54:19.844018674Z",
}


class VkDatingProfileTypingTests(unittest.IsolatedAsyncioTestCase):
    """Exercise verified poll output without a browser or external actions."""

    def adapter(self, biography):
        class Observer:
            card = {"id": "101", "key": "fixture:101", "text": biography, "photo": True}

            async def evaluate(self, script):
                if script == "o=>o.attention()":
                    return None
                if script == "o=>o.poll()":
                    return {"card": self.card, "continuation": None, "empty": False}
                raise AssertionError(f"Unexpected observer operation: {script}")

        observer = Observer()
        adapter = VkDatingAdapter(SimpleNamespace(url=TOP))
        adapter._frame = SimpleNamespace(is_detached=lambda: False)
        adapter._observer = observer
        return adapter, observer

    async def test_verified_user_card_is_profile_but_service_notice_remains_a_notice(self):
        adapter, _ = self.adapter("Анна, 25\nЭто мэтч! Люблю книги.")
        adapter._messages.append(Message("notice", "Это мэтч!"))
        batch = await adapter.poll()
        self.assertTrue(batch.card.is_profile)
        self.assertTrue(batch.card.actionable)
        self.assertTrue(batch.card.has_photo)
        self.assertEqual(len(batch.messages), 1)
        self.assertFalse(batch.messages[0].is_profile)

    async def test_profile_notification_words_do_not_block_like_or_count_as_a_match(self):
        for stop_phrase in ("", "Лайки закончились?"):
            with self.subTest(stop_phrase=stop_phrase):
                adapter, observer = self.adapter("Анна, 25\nЭто мэтч! Лайки закончились? Люблю книги.")
                now = [0.0]

                async def sleep(seconds):
                    now[0] += seconds

                async def react(message_id, reaction):
                    self.assertEqual((message_id, reaction), ("vk_dating:101", Reaction.LIKE))
                    observer.card = None

                adapter.react = AsyncMock(side_effect=react)
                report = await run_session(adapter, Settings(
                    match_phrase="Это мэтч!", stop_phrase=stop_phrase, require_bot_phrases=False,
                    like_limit=1, reaction_delay=1, poll_interval=.5, idle_timeout=3,
                ), clock=lambda: now[0], sleep=sleep)
                self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                                 (RunStatus.COMPLETED, 1, 0, 0))
                adapter.react.assert_awaited_once()


def match_reply(user_id=101,name="Анна"):
    return {"chat":{"type":"user","user_id":user_id,"user":{"id":user_id,"name":name}}}


OUTER = '<!doctype html><title>VK Знакомства</title><iframe style="width:950px;height:850px" src="' + APP + '"></iframe>'
INNER = r"""<!doctype html><html lang="ru"><head><title>VK Знакомства</title><style>
body { margin: 0; }
.profile { width: 600px; min-height: 430px; }
.portrait { width: 220px; height: 220px; }
.reactions { display: flex; gap: 8px; }
[role=button] { display: inline-flex; width: 100px; height: 40px; cursor: pointer; }
.preloaded { visibility: hidden; position: absolute; top:0; }
</style></head><body>
<div role="tablist"><div role="tab" aria-selected="true">Анкеты</div>
<div role="tab" aria-selected="false">Лайки</div><div role="tab" aria-selected="false">Чаты</div></div>
<main id="cards"></main>
<script>
window.actions=[];
window.behavior={};
const image='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jYQ0AAAAASUVORK5CYII=';
function makeCard(data,current) {
    const root=document.createElement('div');
    root.className='profile'+(current?'':' preloaded');
    root.dataset.fixtureCard=String(data.id);
    const title=data.hideAge || data.age==null || data.age<=0 ? data.name : data.name+', '+data.age;
    root.innerHTML='<div class="media"><img class="portrait" alt="" src="'+image+'"></div>'
      +'<section class="details"><span class="vkuiTitle__level2"><div>Была сегодня</div>'
      +'<div class="name">'+title+'</div></span><p class="bio">'+(data.bio||'Книги и прогулки')+'</p></section>'
      +'<div class="reactions">'+['dislike','super_like','like'].map(reaction=>
        '<div role="button" tabindex="0" aria-label="'+reaction+'" data-reaction="'+reaction+'">'
        +'<svg class="vkuiIcon vkuiIcon--'+({dislike:'cancel_outline_24',super_like:'fire_alt_outline_24',like:'like_outline_24'}[reaction])+'"></svg></div>'
      ).join('')+'</div>';
    for(const button of root.querySelectorAll('[data-reaction]')) {
        button['__reactFiber$fixture']={memoizedProps:{card:{type:'user',key:'user-'+data.id,data},isCurrentPosition:current},return:null};
        button.onclick=()=>{
            const action=button.dataset.reaction;
            window.actions.push(action);
            const behavior=window.behavior;
            if(!behavior.noRequest) {
                const body=new FormData();
                body.append('user_id',String(behavior.targetId||data.id));
                body.append('_token','fixture-not-a-token');
                const endpoint=action==='super_like'?'superLike':action;
                fetch(behavior.endpoint||'https://vkdating-app.ru/api/dating.'+endpoint,{method:'POST',body}).catch(()=>{});
            }
            if(behavior.next!==false)window.renderCard({id:202,name:'Мария',age:26,bio:'Велосипед и книги'});
            if(behavior.locationAfterLike && action==='like')window.showLocation();
            if(behavior.menuAfterLike && action==='like')window.showMenu();
            if(behavior.promotionAfterLike && action==='like')window.showPromotion();
            if(behavior.matchAfterLike && action==='like'){
                window.showMatch(data.name);
                if(behavior.matchAfterLike==='once')behavior.matchAfterLike=false;
            }
        };
    }
    return root;
}
window.renderCard=(data={id:101,name:'Анна',age:25,bio:'Книги и прогулки'})=>{
    const root=document.querySelector('#cards');
    root.replaceChildren(makeCard(data,true),makeCard({id:303,name:'Елена',age:27},false));
};
window.renderCard();
window.showLocation=()=>{
    location.hash='#/';
    const panel=document.createElement('section');
    panel.dataset.fixtureLocation='true';
    panel.innerHTML='<h2>Знакомьтесь с теми, кто рядом</h2>'
      +'<p>Разрешите приложению доступ к местоположению и смотрите анкеты людей поблизости</p>'
      +'<div role="button" tabindex="0" data-fixture-grant>Разрешить доступ</div>'
      +'<div role="button" tabindex="0" data-fixture-decline>Не сейчас</div>';
    panel.querySelector('[data-fixture-grant]').onclick=()=>window.actions.push('location-grant');
    panel.querySelector('[data-fixture-decline]').onclick=()=>{
        window.actions.push('location-decline');
        if(!window.behavior.stickyLocation)window.renderCard({id:202,name:'Мария',age:26,bio:'Велосипед и книги'});
    };
    document.querySelector('#cards').replaceChildren(panel);
};
window.showMenu=()=>{
    window.showLocation();
    const panel=document.querySelector('[data-fixture-location]');
    panel.dataset.fixtureMenu='true';
    panel.querySelector('h2').textContent='Новые знакомства всегда под рукой';
    panel.querySelector('p').textContent='Установите пункт VK Знакомства в левое меню для быстрого доступа в приложение';
    const install=panel.querySelector('[data-fixture-grant]');
    install.textContent='Установить';
    install.onclick=()=>window.actions.push('menu-install');
    panel.querySelector('[data-fixture-decline]').onclick=()=>{
        window.actions.push('menu-decline');
        window.renderCard({id:202,name:'Мария',age:26,bio:'Велосипед и книги'});
    };
};
window.showMatch=(name='Анна')=>{
    for(const previous of document.querySelectorAll('[data-fixture-match]'))previous.remove();
    location.hash='#/?m=match';
    const dialog=document.createElement('div');
    dialog.className='vkuiModalCard__host';
    dialog.setAttribute('role','dialog');
    dialog.dataset.fixtureMatch='true';
    dialog.innerHTML='<h2>Это мэтч!</h2>'
      +'<p>Вы и '+name+' нравитесь друг другу. Может, это судьба? Напишите, чтобы узнать</p>'
      +'<div role="button" tabindex="0" aria-label="❤️" data-fixture-emoji>❤️</div>'
      +'<div role="button" tabindex="0" data-testid="close-button">'
      +'<span class="vkuiVisuallyHidden__host">Закрыть</span><svg class="vkuiIcon vkuiIcon--cancel_20"></svg></div>';
    dialog.querySelector('[data-fixture-emoji]').onclick=()=>window.actions.push('send-message');
    dialog.querySelector('[data-testid=close-button]').onclick=()=>{
        window.actions.push('match-close');
        location.hash='#/';
        if(window.behavior.matchCloseDelay)setTimeout(()=>dialog.remove(),window.behavior.matchCloseDelay);
        else dialog.remove();
    };
    document.body.append(dialog);
};
window.showPromotion=()=>{
    for(const previous of document.querySelectorAll('[data-fixture-promotion]'))previous.remove();
    location.hash='#/?m=superlike_send';
    const dialog=document.createElement('div');
    dialog.className='vkuiModalCard__host';
    dialog.setAttribute('role','dialog');
    dialog.dataset.fixturePromotion='true';
    dialog.innerHTML='<h2>Марина получает много лайков</h2>'
      +'<p>Отправьте суперлайк, чтобы увеличить шансы на мэтч. Получатель увидит вашу анкету среди первых с сообщением</p>'
      +'<div role="button" data-fixture-send>Отправить</div>'
      +'<p>5 суперлайков бесплатно каждую неделю с Премиум</p>'
      +'<div role="button" tabindex="0" data-testid="close-button">'
      +'<span class="vkuiVisuallyHidden__host">Закрыть</span><svg class="vkuiIcon vkuiIcon--cancel_20"></svg></div>';
    dialog.querySelector('[data-fixture-send]').onclick=()=>window.actions.push('send-superlike');
    dialog.querySelector('[data-testid=close-button]').onclick=()=>{
        window.actions.push('close');
        if(!window.behavior.stickyPromotion){
            location.hash='#/';
            if(window.behavior.promotionCloseDelay)setTimeout(()=>dialog.remove(),window.behavior.promotionCloseDelay);
            else dialog.remove();
        }
    };
    document.body.append(dialog);
};
window.showAd=(options={})=>{
    const panel=document.createElement('section');panel.dataset.fixtureAd='true';
    if(options.overlay)panel.setAttribute('role','dialog');
    panel.innerHTML='<h2>Реклама</h2><p>Предложение партнёра</p>'
      +(options.native ? '<button>':'<div role="button" tabindex="0">')
      +(options.label||'Пропустить')+(options.native ? '</button>':'</div>');
    const skip=panel.querySelector('button,[role=button]');
    skip.onclick=()=>{
        window.actions.push('ad-skip');
        window.adTimes=(window.adTimes||[]).concat(performance.now());
        if(window.behavior.stickyAd)return;
        panel.remove();
        if(window.behavior.nextAd){window.behavior.nextAd=false;window.showAd();return;}
        if(window.behavior.adLoading){
            document.querySelector('#cards').innerHTML='<div role="progressbar">Загрузка</div>';
            setTimeout(()=>window.renderCard({id:404,name:'Ирина',age:29}),40);
        }else window.renderCard({id:404,name:'Ирина',age:29});
    };
    document.querySelector('#cards').append(panel);
};
</script></body></html>"""


class VkDatingTests(unittest.IsolatedAsyncioTestCase):
    async def test_ad_skip_exact_label_offers_navigation_and_hides_underlying_profile(self):
        for options in ({},{"label":"пропустить","native":True},{"overlay":True}):
            with self.subTest(options=options):
                await self.frame.evaluate("window.renderCard();window.showAd("+json.dumps(options)+")")
                batch=await self.adapter.poll()
                self.assertIsNone(batch.card)
                self.assertEqual(batch.continuation.kind,'advertisement')
                self.assertEqual(batch.continuation.label.lower(),'пропустить')
                await self.adapter.advance(batch.continuation.id,batch.continuation.label)
                self.assertIn('Ирина',(await self.card()).text)
        self.assertEqual(await self.actions(),['ad-skip']*3)
        self.assertEqual(self.requests,[])

    async def test_ad_skip_session_respects_delay_and_counts_only_confirmed_like(self):
        await self.frame.evaluate("window.showAd();window.started=performance.now();"
            "document.addEventListener('click',e=>{if(e.target.closest('[data-reaction=like]'))window.likeTime=performance.now()})")
        report=await run_session(self.adapter,Settings(
            match_phrase='',require_bot_phrases=False,like_limit=1,reaction_delay=.03,
            poll_interval=.005,idle_timeout=.5))
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.COMPLETED,1,0))
        self.assertEqual(await self.actions(),['ad-skip','like'])
        elapsed=await self.frame.evaluate('[window.adTimes[0]-window.started,window.likeTime-window.adTimes[0]]')
        self.assertTrue(all(value>=25 for value in elapsed),elapsed)
        self.assertEqual(self.requests,[("POST",API)])

    async def test_ad_skip_disabled_duplicate_link_and_offscreen_controls_never_expose_profile(self):
        for mutation in (
            "skip.setAttribute('aria-disabled','true')", "skip.setAttribute('disabled','')",
            "panel.append(skip.cloneNode(true))",
            "const link=document.createElement('a');link.href='https://example.invalid/';skip.replaceWith(link);link.append(skip)",
        ):
            with self.subTest(mutation=mutation):
                await self.frame.evaluate("window.renderCard();window.showAd()")
                await self.frame.evaluate("()=>{const panel=document.querySelector('[data-fixture-ad]');const skip=panel.querySelector('[role=button]');"+mutation+"}")
                batch=await self.adapter.poll()
                self.assertIsNone(batch.card)
                self.assertIsNone(batch.continuation)
                self.assertFalse(await self.adapter._observer.evaluate('o=>o.empty()'))
        for mutation in ("panel.hidden=true","panel.style.transform='translateX(5000px)'",
                         "panel.setAttribute('aria-hidden','true')"):
            with self.subTest(hidden=mutation):
                await self.frame.evaluate("window.renderCard();window.showAd()")
                await self.frame.evaluate("()=>{const panel=document.querySelector('[data-fixture-ad]');"+mutation+"}")
                self.assertIsNotNone((await self.adapter.poll()).card)
        self.assertEqual(await self.actions(),[])

    async def test_ad_skip_revalidates_changed_or_replaced_button(self):
        for mutation in ("skip.textContent='Открыть'", "skip.setAttribute('aria-disabled','true')",
                         "skip.replaceWith(skip.cloneNode(true))"):
            with self.subTest(mutation=mutation):
                await self.frame.evaluate("window.renderCard();window.showAd()")
                prompt=(await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                await self.frame.evaluate("()=>{const skip=document.querySelector('[data-fixture-ad] [role=button]');"+mutation+"}")
                with self.assertRaises(ActionNotSent):
                    await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_ad_skip_sticky_creative_is_clicked_once_without_retry(self):
        await self.frame.evaluate("window.behavior.stickyAd=true;window.showAd()")
        prompt=(await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id,prompt.label)
        batch=await self.adapter.poll()
        self.assertIsNone(batch.continuation)
        self.assertIsNone(batch.card)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.actions(),['ad-skip'])

    async def test_ad_skip_button_disappearance_does_not_confirm_or_unmask_the_ad(self):
        mutations=("skip.hidden=true", "skip.remove()", "skip.replaceWith(skip.cloneNode(true))",
                   "skip.closest('section').style.transform='translateX(5000px)'")
        for overlay in (False,True):
            for mutation in mutations:
                with self.subTest(overlay=overlay,mutation=mutation):
                    await self.frame.evaluate("window.renderCard();window.showAd("+json.dumps({'overlay':overlay})+")")
                    prompt=(await self.adapter.poll()).continuation
                    await self.frame.evaluate("""mutation=>{
                        const skip=document.querySelector('[data-fixture-ad] [role=button]');
                        skip.onclick=()=>{window.actions.push('ad-skip');eval(mutation)};
                    }""",mutation)
                    with self.assertRaises(ActionUncertain):
                        await self.adapter.advance(prompt.id,prompt.label)
                    batch=await self.adapter.poll()
                    self.assertIsNone(batch.card)
                    self.assertIsNone(batch.continuation)
                    self.assertFalse(await self.adapter._observer.evaluate('o=>o.empty()'))
        self.assertEqual(await self.actions(),['ad-skip']*8)
        self.assertEqual(self.requests,[])

    async def test_ad_skip_dynamic_caption_does_not_restart_action_delay(self):
        await self.frame.evaluate("""()=>{
            window.showAd();let ticks=0;
            const caption=document.querySelector('[data-fixture-ad] p');
            window.adTimer=setInterval(()=>caption.textContent='До конца ролика '+(++ticks),5);
        }""")
        try:
            report=await asyncio.wait_for(run_session(self.adapter,Settings(
                match_phrase='',require_bot_phrases=False,like_limit=1,reaction_delay=.03,
                poll_interval=.005,idle_timeout=.3)),timeout=.7)
        finally:
            await self.frame.evaluate('clearInterval(window.adTimer)')
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.COMPLETED,1,0))
        self.assertEqual(await self.actions(),['ad-skip','like'])

    async def test_ad_skip_reused_control_after_confirmed_disappearance_is_a_new_ad(self):
        await self.frame.evaluate("""()=>{
            window.showAd();window.reusedAd=document.querySelector('[data-fixture-ad]');
            window.reusedAd.querySelector('[role=button]').onclick=()=>{
                window.actions.push('ad-skip');window.reusedAd.remove();
            };
        }""")
        first=(await self.adapter.poll()).continuation
        await self.adapter.advance(first.id,first.label)
        await self.frame.evaluate("document.querySelector('#cards').append(window.reusedAd)")
        second=(await self.adapter.poll()).continuation
        self.assertIsNotNone(second)
        self.assertNotEqual(first.id,second.id)
        await self.adapter.advance(second.id,second.label)
        self.assertEqual(await self.actions(),['ad-skip','ad-skip'])
        self.assertEqual(self.requests,[])

    async def test_ad_skip_loading_or_next_identical_ad_confirms_navigation(self):
        for behavior in ({'adLoading':True},{'nextAd':True}):
            with self.subTest(behavior=behavior):
                await self.frame.evaluate("window.renderCard();window.behavior="+json.dumps(behavior)+";window.showAd()")
                prompt=(await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                await self.adapter.advance(prompt.id,prompt.label)
                if behavior.get('nextAd'):
                    next_prompt=(await self.adapter.poll()).continuation
                    self.assertIsNotNone(next_prompt)
                    self.assertNotEqual(next_prompt.id,prompt.id)
                    await self.adapter.advance(next_prompt.id,next_prompt.label)
                await asyncio.sleep(.06)
                self.assertIn('Ирина',(await self.card()).text)
        self.assertEqual(await self.actions(),['ad-skip']*3)

    async def test_ad_skip_new_ad_before_reaction_is_proven_unsent(self):
        card=await self.card()
        await self.frame.evaluate('window.showAd()')
        with self.assertRaises(ActionNotSent):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_ad_skip_never_dismisses_security_limits_or_unknown_dialogs(self):
        for html,error in (
            ('<div role=dialog>Проверка безопасности: подтвердите, что вы не робот</div>',ManualCheckRequired),
            ('<div role=alert>Лайки закончились. Попробуйте завтра</div>',RateLimited),
            ('<div role=dialog>Новая неизвестная настройка <button>Пропустить</button></div>',AdapterError),
        ):
            with self.subTest(html=html):
                await self.frame.evaluate("window.renderCard();document.querySelectorAll('[data-fixture-extra]').forEach(e=>e.remove());window.showAd()")
                await self.frame.evaluate("html=>{const wrap=document.createElement('div');wrap.dataset.fixtureExtra='true';wrap.innerHTML=html;document.body.append(wrap)}",html)
                with self.assertRaises(error):
                    await self.adapter.poll()
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        executable = os.environ.get("AUTO_LIKER_CHROMIUM") or shutil.which("chromium")
        if not executable and not Path(self.playwright.chromium.executable_path).is_file():
            self.skipTest("Нужен Chromium для локальной проверки VK Dating")
        self.browser = await self.playwright.chromium.launch(executable_path=executable)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page(viewport={"width":1280,"height":1024},service_workers="block")
        self.reply = SUCCESS.copy()
        self.reply_sequence = None
        self.status = 200
        self.requests = []
        self.challenge_mode = None
        self.challenge_redirected = False
        self.continue_clicks = 0
        self.unexpected_requests = []
        self.addCleanup(self.assert_no_unexpected_requests)
        await self.page.context.route("**/*", self.route)
        self.adapter = VkDatingAdapter(self.page)
        self.adapter.receipt_timeout = 0.2
        await self.adapter.open_chat(TOP)
        self.frame = self.page.frame(url=APP)
        self.assertIsNotNone(self.frame)

    async def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        origin = f"{url.scheme}://{url.netloc}"
        if origin == "https://vk.ru" and url.path == "/challenge-click":
            self.continue_clicks += 1
            await route.fulfill(content_type="application/json",body="{}")
        elif origin == "https://vk.ru" and url.path == "/challenge.html":
            navigate="location.href='/dating'" if self.challenge_mode == "once" else ""
            html=('<!doctype html><title>Проверяем, что вы не робот</title>'
                  '<button onclick="fetch(\'/challenge-click\',{method:\'POST\'})'
                  '.then(()=>{'+navigate+'})">Продолжить</button>')
            await route.fulfill(content_type="text/html; charset=utf-8",body=html)
        elif origin == "https://vk.ru" and url.path == "/dating" and self.challenge_mode and not self.challenge_redirected:
            self.challenge_redirected = True
            # A new script-initiated navigation stays intercepted. HTTP redirects can bypass
            # the route handler for later requests in the redirect chain.
            await route.fulfill(content_type="text/html; charset=utf-8",body=(
                '<!doctype html><script>setTimeout(()=>location.replace("/challenge.html"),20)</script>'
            ))
        elif origin == "https://vk.ru" and url.path == "/dating":
            await route.fulfill(content_type="text/html; charset=utf-8", body=OUTER)
        elif origin == "https://miniapp.vkdating-app.ru" and url.path == "/index.html":
            await route.fulfill(content_type="text/html; charset=utf-8", body=INNER)
        elif origin == "https://vkdating-app.ru" and url.path.startswith("/api/"):
            if request.method == "OPTIONS":
                await route.fulfill(status=204,headers={
                    "Access-Control-Allow-Origin":"https://miniapp.vkdating-app.ru",
                    "Access-Control-Allow-Methods":"POST, OPTIONS",
                    "Access-Control-Allow-Headers":"Content-Type",
                })
            else:
                self.requests.append((request.method,request.url))
                reply=self.reply_sequence.pop(0) if self.reply_sequence else self.reply
                await route.fulfill(status=self.status,content_type="application/json",
                    headers={"Access-Control-Allow-Origin":"https://miniapp.vkdating-app.ru"},
                    body=json.dumps(reply))
        else:
            self.unexpected_requests.append(f"{url.scheme}://{url.hostname or ''}{url.path}")
            await route.abort()

    def assert_no_unexpected_requests(self):
        self.assertEqual(self.unexpected_requests,[],"Unexpected URLs were blocked (origin/path only)")

    async def card(self):
        batch = await self.adapter.poll()
        self.assertIsNotNone(batch.card)
        return batch.card

    async def actions(self):
        return await self.frame.evaluate("window.actions")

    async def test_ordinary_like_uses_exact_control_and_verified_server_receipt(self):
        card = await self.card()
        self.assertTrue(card.actionable)
        self.assertTrue(card.has_photo)
        self.assertIn("Анна",card.text)
        self.assertIn("Книги и прогулки",card.text)
        await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])
        self.assertIn("Мария",(await self.card()).text)

    async def test_login_uses_official_continue_once_before_opening_profiles(self):
        self.challenge_mode="once"
        await self.adapter.login()
        self.frame=self.page.frame(url=APP)
        self.assertEqual(self.continue_clicks,1)
        self.assertEqual(self.page.url,TOP)
        self.assertIn("Анна",(await self.card()).text)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_persistent_challenge_requires_manual_check_after_one_continue(self):
        self.challenge_mode="persistent"
        wait_for_url=self.page.wait_for_url
        waits=[]

        async def bounded_wait(*args,**kwargs):
            waits.append(True)
            kwargs["timeout"]=200
            return await wait_for_url(*args,**kwargs)

        with patch.object(self.page,"wait_for_url",bounded_wait):
            with self.assertRaises(ManualCheckRequired):
                await self.adapter.login()
        self.assertEqual(self.continue_clicks,1)
        self.assertEqual(len(waits),1)
        self.assertEqual(self.page.url,"https://vk.ru/challenge.html")
        self.assertEqual(self.requests,[])

    async def test_known_superlike_promotion_offers_only_close_before_returning_to_feed(self):
        await self.frame.evaluate("window.showPromotion()")
        batch=await self.adapter.poll()
        self.assertIsNone(batch.card)
        self.assertIsNotNone(batch.continuation)
        self.assertEqual((batch.continuation.label,batch.continuation.kind),("Закрыть","promotion"))
        self.assertEqual(await self.actions(),[])
        await self.adapter.advance(batch.continuation.id,batch.continuation.label)
        self.assertEqual(await self.actions(),["close"])
        self.assertEqual(await self.frame.evaluate("location.hash"),"#/")
        card=await self.card()
        await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["close","like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_changed_promotion_or_close_control_is_proven_unsent(self):
        for mutation in (
            "dialog.querySelector('h2').textContent='Новая неизвестная акция'",
            "close.setAttribute('aria-disabled','true')",
            "close.querySelector('svg').setAttribute('class','vkuiIcon vkuiIcon--fire_alt_outline_24')",
            "close.setAttribute('data-testid','another-close')",
        ):
            with self.subTest(mutation=mutation):
                await self.frame.evaluate("window.showPromotion()")
                prompt=(await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                await self.frame.evaluate("()=>{const dialog=document.querySelector('[data-fixture-promotion]');"
                    "const close=dialog.querySelector('[data-testid=close-button]');"+mutation+"}")
                with self.assertRaises(ActionNotSent):
                    await self.adapter.advance(prompt.id,prompt.label)
                self.assertEqual(await self.actions(),[])
                self.assertEqual(self.requests,[])

    async def test_sticky_promotion_close_is_uncertain_and_never_repeated(self):
        await self.frame.evaluate("window.behavior.stickyPromotion=true;window.showPromotion()")
        prompt=(await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id,prompt.label)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.actions(),["close"])
        self.assertEqual(self.requests,[])

    async def test_session_closes_promotion_between_confirmed_likes_without_extra_reactions(self):
        await self.frame.evaluate("window.behavior.promotionAfterLike=true")
        report=await run_session(self.adapter,Settings(
            match_phrase="",require_bot_phrases=False,like_limit=2,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.5,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.COMPLETED,2,0))
        self.assertEqual(await self.actions(),["like","close","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_hidden_preloaded_controls_never_become_a_second_action(self):
        card = await self.card()
        self.assertNotIn("Елена",card.text)
        await self.adapter.react(card.id,Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["like"])

    async def test_dislike_uses_red_cross_and_its_own_server_endpoint(self):
        self.reply={}
        card=await self.card()
        await self.adapter.react(card.id,Reaction.DISLIKE)
        self.assertEqual(await self.actions(),["dislike"])
        self.assertEqual(self.requests,[("POST","https://vkdating-app.ru/api/dating.dislike")])

    async def test_card_replacement_before_dispatch_is_proven_unsent(self):
        card = await self.card()
        await self.frame.evaluate("window.renderCard({id:404,name:'Ирина',age:29})")
        with self.assertRaises(ActionNotSent):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_react_state_change_without_dom_rerender_blocks_old_decision(self):
        card = await self.card()
        await self.frame.evaluate("""()=>{
            for(const button of document.querySelector('.profile').querySelectorAll('[data-reaction]')) {
                button['__reactFiber$fixture'].memoizedProps.card={type:'user',key:'user-404',data:{id:404,name:'Ирина',age:29}};
            }
        }""")
        with self.assertRaises(ActionNotSent):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])

    async def test_ambiguous_disabled_and_semantically_mismatched_controls_are_not_actionable(self):
        for mutation in (
            "b.parentElement.append(b.cloneNode(true))",
            "b.setAttribute('aria-disabled','true')",
            "b.setAttribute('disabled','')",
            "b.setAttribute('role','link')",
            "b.setAttribute('data-reaction','super_like')",
            "b.setAttribute('aria-label','super_like')",
            "b.querySelector('svg').setAttribute('class','vkuiIcon vkuiIcon--fire_alt_outline_24')",
        ):
            with self.subTest(mutation=mutation):
                await self.frame.evaluate("window.renderCard()")
                await self.frame.evaluate("()=>{const b=document.querySelector('.profile [data-reaction=like]');"+mutation+"}")
                self.assertIsNone((await self.adapter.poll()).card)
                self.assertEqual(await self.actions(),[])

    async def test_reactions_require_the_selected_profiles_tab(self):
        await self.frame.evaluate("""()=>{
            const tabs=document.querySelectorAll('[role=tab]');
            tabs[0].setAttribute('aria-selected','false');tabs[1].setAttribute('aria-selected','true');
        }""")
        self.assertIsNone((await self.adapter.poll()).card)
        self.assertEqual(await self.actions(),[])

    async def test_visible_modal_blocks_reaction_before_any_request(self):
        card = await self.card()
        await self.frame.evaluate("document.body.insertAdjacentHTML('beforeend','<div role=dialog>Проверка безопасности</div>')")
        with self.assertRaises(ManualCheckRequired):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_next_card_without_a_server_request_is_not_a_receipt(self):
        await self.frame.evaluate("window.behavior={noRequest:true}")
        card = await self.card()
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id,Reaction.LIKE)
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["like"])

    async def test_receipt_for_another_profile_does_not_confirm_our_like(self):
        await self.frame.evaluate("window.behavior={targetId:999}")
        card = await self.card()
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["like"])

    async def test_unrecognised_or_failed_server_responses_are_never_counted(self):
        for status,reply in ((200,{"success":True}),(200,{"error":"try again"}),
                             (200,{"error":{"code":"unexpected"}}),(200,{"error":{}}),(200,{"error":[]}),
                             (500,SUCCESS),(200,{**SUCCESS,"remaining":-1}),
                             (200,{**SUCCESS,"remaining":True})):
            with self.subTest(status=status,reply=reply):
                self.adapter=VkDatingAdapter(self.page)
                self.adapter.receipt_timeout=0.2
                await self.adapter.open_chat(TOP)
                self.frame=self.page.frame(url=APP)
                await self.frame.evaluate("window.actions=[];window.renderCard()")
                self.status,self.reply=status,reply
                card=await self.card()
                with self.assertRaises(ActionUncertain):
                    await self.adapter.react(card.id,Reaction.LIKE)
                with self.assertRaises(AdapterError):
                    await self.adapter.react(card.id,Reaction.LIKE)
                self.assertEqual(await self.actions(),["like"])

    async def test_final_confirmed_like_counts_before_zero_remaining_stops_next_poll(self):
        self.reply={**SUCCESS,"remaining":0}
        report=await run_session(self.adapter,Settings(
            match_phrase="",require_bot_phrases=False,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.1,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.RATE_LIMITED,1,0))
        self.assertEqual(await self.actions(),["like"])

    async def test_backend_reaction_limit_stops_without_counting_or_retrying_failed_like(self):
        self.status=400
        self.reply={"error":"reaction_limit","limits":{"likes":{
            "remaining":0,"reset_after":"2026-11-22T00:00:00Z",
        }}}
        report=await run_session(self.adapter,Settings(
            match_phrase="",require_bot_phrases=False,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.1,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.RATE_LIMITED,0,0))
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_unexpected_endpoint_cannot_supply_a_receipt(self):
        await self.frame.evaluate("window.behavior={endpoint:'https://vkdating-app.ru/api/dating.superLike'}")
        card=await self.card()
        with self.assertRaises(ActionUncertain):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["like"])

    async def test_leaving_miniapp_route_blocks_previous_candidate(self):
        card=await self.card()
        await self.frame.evaluate("location.hash='#/likes'")
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_leaving_vk_dating_page_blocks_previous_candidate(self):
        card=await self.card()
        await self.page.evaluate("history.replaceState(null,'','/feed')")
        with self.assertRaises(AdapterError):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

    async def test_empty_feed_refreshes_once_without_replaying_a_confirmed_user(self):
        self.adapter.empty_timeout=0.01
        first=await self.card()
        await self.adapter.react(first.id,Reaction.LIKE)
        await self.frame.evaluate("document.querySelector('#cards').replaceChildren()")
        self.assertIsNone((await self.adapter.poll()).continuation)
        await asyncio.sleep(0.025)
        prompt=(await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        self.assertEqual((prompt.label,prompt.kind),("Обновить анкеты","refresh"))
        self.assertEqual(self.requests,[("POST",API)])
        with patch.object(self.page,"reload",wraps=self.page.reload) as reload_page:
            await self.adapter.advance(prompt.id,prompt.label)
            self.frame=self.page.frame(url=APP)
            restored=await self.adapter.poll()
            self.assertIsNone(restored.card,"Reload must not replay the previously confirmed user 101")
            self.assertIsNone(restored.continuation)
            self.assertEqual(await self.actions(),[])
            await self.frame.evaluate("document.querySelector('#cards').replaceChildren()")
            await self.adapter.poll()
            await asyncio.sleep(0.025)
            self.assertIsNone((await self.adapter.poll()).continuation)
            with self.assertRaises(AdapterError):
                await self.adapter.advance(prompt.id,prompt.label)
            reload_page.assert_awaited_once()
        self.assertEqual(self.requests,[("POST",API)])

    async def test_empty_feed_initial_and_unknown_visible_interface_never_offer_refresh(self):
        self.adapter.empty_timeout=0.01
        await self.frame.evaluate("document.querySelector('#cards').replaceChildren()")
        await self.adapter.poll()
        await asyncio.sleep(0.025)
        self.assertIsNone((await self.adapter.poll()).continuation)
        self.assertEqual(self.requests,[])
        await self.frame.evaluate("window.renderCard()")
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        for html in (
            '<div role="button" data-reaction="unknown">Новая кнопка</div>',
            '<span class="vkuiTitle__level2">Неизвестная анкета</span>',
            '<div role="progressbar">Загрузка</div>',
            '<h2>Неизвестный запрос</h2><div role="button">Не сейчас</div>',
        ):
            with self.subTest(html=html):
                await self.frame.evaluate("html=>document.querySelector('#cards').innerHTML=html",html)
                await self.adapter.poll()
                await asyncio.sleep(0.025)
                self.assertIsNone((await self.adapter.poll()).continuation)
        self.assertEqual(self.requests,[("POST",API)])

    async def test_empty_feed_refill_before_advance_blocks_reload_as_proven_unsent(self):
        self.adapter.empty_timeout=0.01
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        await self.frame.evaluate("document.querySelector('#cards').replaceChildren()")
        await self.adapter.poll()
        await asyncio.sleep(0.025)
        prompt=(await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.frame.evaluate("window.renderCard({id:404,name:'Ирина',age:29})")
        with patch.object(self.page,"reload",wraps=self.page.reload) as reload_page:
            with self.assertRaises(ActionNotSent):
                await self.adapter.advance(prompt.id,prompt.label)
            reload_page.assert_not_awaited()
        self.assertIn("Ирина",(await self.card()).text)
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_empty_feed_zero_remaining_stops_before_recovery(self):
        self.adapter.empty_timeout=0.01
        self.reply={**SUCCESS,"remaining":0}
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        await self.frame.evaluate("document.querySelector('#cards').replaceChildren()")
        await asyncio.sleep(0.025)
        with patch.object(self.page,"reload",wraps=self.page.reload) as reload_page:
            with self.assertRaises(RateLimited):
                await self.adapter.poll()
            reload_page.assert_not_awaited()
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_location_card_declines_only_then_normal_likes_resume(self):
        await self.frame.evaluate("window.showLocation()")
        batch=await self.adapter.poll()
        self.assertIsNone(batch.card)
        self.assertIsNotNone(batch.continuation)
        self.assertEqual((batch.continuation.label,batch.continuation.kind),("Не сейчас","location"))
        self.assertEqual(await self.actions(),[])
        await self.adapter.advance(batch.continuation.id,batch.continuation.label)
        self.assertEqual(await self.actions(),["location-decline"])
        self.assertEqual(self.requests,[])
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["location-decline","like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_changed_location_card_or_decline_control_is_proven_unsent(self):
        for mutation in (
            "panel.querySelector('h2').textContent='Разрешите доступ к микрофону'",
            "decline.parentElement.append(decline.cloneNode(true))",
            "decline.setAttribute('aria-disabled','true')",
            "decline.setAttribute('disabled','')",
            "panel.querySelector('[data-fixture-grant]').textContent='Другая настройка'",
        ):
            with self.subTest(mutation=mutation):
                await self.frame.evaluate("window.showLocation()")
                prompt=(await self.adapter.poll()).continuation
                self.assertIsNotNone(prompt)
                await self.frame.evaluate("()=>{const panel=document.querySelector('[data-fixture-location]');"
                    "const decline=panel.querySelector('[data-fixture-decline]');"+mutation+"}")
                with self.assertRaises(ActionNotSent):
                    await self.adapter.advance(prompt.id,prompt.label)
                self.assertEqual(await self.actions(),[])
                self.assertEqual(self.requests,[])

    async def test_sticky_location_decline_is_uncertain_and_never_repeated(self):
        await self.frame.evaluate("window.behavior.stickyLocation=true;window.showLocation()")
        prompt=(await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        with self.assertRaises(ActionUncertain):
            await self.adapter.advance(prompt.id,prompt.label)
        with self.assertRaises(AdapterError):
            await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.actions(),["location-decline"])
        self.assertEqual(self.requests,[])

    async def test_session_declines_location_between_confirmed_likes_without_granting_access(self):
        await self.frame.evaluate("window.behavior.locationAfterLike=true")
        report=await run_session(self.adapter,Settings(
            match_phrase="",require_bot_phrases=False,like_limit=2,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.5,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.COMPLETED,2,0))
        self.assertEqual(await self.actions(),["like","location-decline","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_match_receipt_accepts_target_chat_and_clears_stale_remaining(self):
        self.reply=match_reply()
        self.adapter.remaining_likes=77
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        self.assertIsNone(self.adapter.remaining_likes,"A match without quota must not report stale remaining as current")
        after=await self.adapter.poll()
        self.assertEqual(after.messages,(),"A chat acknowledgement alone is not a popup notification")
        self.assertIsNotNone(after.card)
        self.assertIn("Мария",after.card.text)
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_match_receipt_rejects_foreign_or_malformed_chat(self):
        for reply in (
            {"chat":{"type":"user","user_id":999,"user":{"id":101,"name":"Анна"}}},
            {"chat":{"type":"user","user_id":101,"user":{"id":999,"name":"Анна"}}},
            {"chat":{"type":"service","user_id":101,"user":{"id":101,"name":"Анна"}}},
            {"chat":{"type":"user","user_id":101,"user":{"id":101,"name":""}}},
            {"chat":[]},
        ):
            with self.subTest(reply=reply):
                self.adapter=VkDatingAdapter(self.page)
                self.adapter.receipt_timeout=0.2
                await self.adapter.open_chat(TOP)
                self.frame=self.page.frame(url=APP)
                await self.frame.evaluate("window.actions=[];window.renderCard()")
                self.reply=reply
                with self.assertRaises(ActionUncertain):
                    await self.adapter.react((await self.card()).id,Reaction.LIKE)
                self.assertEqual(await self.actions(),["like"])

    async def test_new_match_popup_counts_once_and_closes_without_sending_a_message(self):
        self.reply=match_reply()
        await self.frame.evaluate("window.behavior.matchAfterLike='once'")
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        batch=await self.adapter.poll()
        self.assertIsNone(batch.card)
        self.assertEqual(len(batch.messages),1)
        self.assertIn("Это мэтч!",batch.messages[0].text)
        self.assertIn("Анна",batch.messages[0].text)
        self.assertTrue(batch.messages[0].id)
        self.assertIsNotNone(batch.continuation)
        self.assertEqual((batch.continuation.label,batch.continuation.kind),("Закрыть","match"))
        self.assertEqual((await self.adapter.poll()).messages,())
        await self.adapter.advance(batch.continuation.id,batch.continuation.label)
        self.reply=SUCCESS.copy()
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["like","match-close","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_startup_match_popup_does_not_replay_a_new_notification(self):
        await self.frame.evaluate("window.renderCard({id:202,name:'Мария',age:26});window.showMatch('Анна')")
        batch=await self.adapter.poll()
        self.assertEqual(batch.messages,())
        self.assertIsNone(batch.card)
        self.assertIsNotNone(batch.continuation)
        self.assertEqual((batch.continuation.label,batch.continuation.kind),("Закрыть","match"))
        await self.adapter.advance(batch.continuation.id,batch.continuation.label)
        self.assertEqual((await self.adapter.poll()).messages,())
        self.assertEqual(await self.actions(),["match-close"])
        self.assertEqual(self.requests,[])

    async def test_session_counts_match_between_likes_without_sending_a_message(self):
        self.reply_sequence=[match_reply(),SUCCESS.copy()]
        await self.frame.evaluate("window.behavior.matchAfterLike='once'")
        report=await run_session(self.adapter,Settings(
            match_phrase="Это мэтч!",require_bot_phrases=False,like_limit=2,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.5,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),(RunStatus.COMPLETED,2,0,1))
        self.assertEqual(await self.actions(),["like","match-close","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_match_close_animation_preserves_match_and_continues_likes(self):
        self.adapter.receipt_timeout=.6
        self.reply_sequence=[match_reply(),SUCCESS.copy()]
        await self.frame.evaluate("window.behavior.matchAfterLike='once';window.behavior.matchCloseDelay=150")
        report=await run_session(self.adapter,Settings(
            match_phrase="Это мэтч!",require_bot_phrases=False,like_limit=2,reaction_delay=.001,
            poll_interval=.001,idle_timeout=1,
        ))
        self.assertEqual((report.status,report.likes,report.matches),(RunStatus.COMPLETED,2,1))
        self.assertEqual(await self.actions(),["like","match-close","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_promotion_close_animation_waits_before_next_like(self):
        self.adapter.receipt_timeout=.6
        await self.frame.evaluate("window.behavior.promotionAfterLike=true;window.behavior.promotionCloseDelay=150")
        report=await run_session(self.adapter,Settings(
            match_phrase="",require_bot_phrases=False,like_limit=2,reaction_delay=.001,
            poll_interval=.001,idle_timeout=1,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes),(RunStatus.COMPLETED,2,0))
        self.assertEqual(await self.actions(),["like","close","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_close_animation_does_not_suppress_new_unknown_or_protection_dialogs(self):
        for html,error in (
            ('<div role="dialog">Проверка безопасности: не робот</div>',ManualCheckRequired),
            ('<div role="alert">Лайки закончились. Попробуйте завтра</div>',RateLimited),
            ('<div role="dialog">Новый неизвестный запрос</div>',AdapterError),
        ):
            with self.subTest(html=html):
                await self.frame.evaluate("document.querySelectorAll('[data-fixture-extra],[data-fixture-match]').forEach(e=>e.remove());window.showMatch()")
                self.adapter=VkDatingAdapter(self.page)
                self.adapter.receipt_timeout=.2
                await self.adapter.open_chat(TOP)
                prompt=(await self.adapter.poll()).continuation
                await self.frame.evaluate("""html=>{
                    const close=document.querySelector('[data-fixture-match] [data-testid=close-button]');
                    close.onclick=()=>{
                        window.actions.push('match-close');location.hash='#/';
                        const extra=document.createElement('section');extra.dataset.fixtureExtra='true';
                        extra.innerHTML=html;document.body.append(extra);
                    };
                }""",html)
                with self.assertRaises(error):
                    await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.actions(),['match-close']*3)
        self.assertEqual(self.requests,[])

    async def test_match_at_zero_quota_preserves_final_like_and_notification(self):
        self.reply={**match_reply(),"limits":{"likes":{"remaining":0,"reset_after":"2026-11-22T00:00:00Z"}}}
        await self.frame.evaluate("window.behavior.matchAfterLike='once'")
        report=await run_session(self.adapter,Settings(
            match_phrase="Это мэтч!",require_bot_phrases=False,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.5,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),(RunStatus.RATE_LIMITED,1,0,1))
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_menu_card_declines_only_and_changed_caption_is_proven_unsent(self):
        await self.frame.evaluate("window.showMenu()")
        original=await self.adapter.poll()
        self.assertIsNone(original.card)
        self.assertIsNotNone(original.continuation)
        self.assertEqual((original.continuation.label,original.continuation.kind),("Не сейчас","menu"))
        await self.frame.evaluate("document.querySelector('[data-fixture-menu] h2').textContent='Неизвестное предложение'")
        with self.assertRaises(ActionNotSent):
            await self.adapter.advance(original.continuation.id,original.continuation.label)
        self.assertIsNone((await self.adapter.poll()).continuation)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])
        await self.frame.evaluate("window.showMenu()")
        prompt=(await self.adapter.poll()).continuation
        self.assertIsNotNone(prompt)
        await self.adapter.advance(prompt.id,prompt.label)
        self.assertEqual(await self.actions(),["menu-decline"])
        self.assertEqual(self.requests,[])
        await self.adapter.react((await self.card()).id,Reaction.LIKE)
        self.assertEqual(await self.actions(),["menu-decline","like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_session_declines_menu_install_between_confirmed_likes(self):
        await self.frame.evaluate("window.behavior.menuAfterLike=true")
        report=await run_session(self.adapter,Settings(
            match_phrase="Это мэтч!",require_bot_phrases=False,like_limit=2,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.5,
        ))
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),(RunStatus.COMPLETED,2,0,0))
        self.assertEqual(await self.actions(),["like","menu-decline","like"])
        self.assertEqual(self.requests,[("POST",API),("POST",API)])

    async def test_match_at_zero_quota_waits_for_delayed_popup_without_new_actions(self):
        self.adapter.receipt_timeout=0.5
        self.reply={**match_reply(),"limits":{"likes":{"remaining":0,"reset_after":"2026-11-22T00:00:00Z"}}}
        await self.frame.evaluate("""()=>{
            const button=document.querySelector('.profile [data-reaction=like]');
            const original=button.onclick;
            button.onclick=event=>{
                original(event);
                setTimeout(()=>window.showMatch('Анна'),350);
            };
        }""")
        report=await run_session(self.adapter,Settings(
            match_phrase="Это мэтч!",require_bot_phrases=False,reaction_delay=0.001,
            poll_interval=0.001,idle_timeout=0.5,
        ))
        await self.frame.wait_for_function("!!document.querySelector('[data-fixture-match]')",timeout=1000)
        self.assertEqual((report.status,report.likes,report.dislikes,report.matches),(RunStatus.RATE_LIMITED,1,0,1))
        self.assertEqual(await self.actions(),["like"])
        self.assertEqual(self.requests,[("POST",API)])

    async def test_profile_with_hidden_or_unavailable_age_uses_name_only_and_correct_user(self):
        for index,fields in enumerate(({"age":None},{},{"age":0},{"age":25,"hideAge":True})):
            with self.subTest(fields=fields):
                self.adapter=VkDatingAdapter(self.page)
                self.adapter.receipt_timeout=0.2
                await self.adapter.open_chat(TOP)
                self.frame=self.page.frame(url=APP)
                data={"id":1001+index,"name":"Крис","bio":"Книги и прогулки",**fields}
                await self.frame.evaluate("data=>{window.actions=[];window.renderCard(data)}",data)
                card=await self.card()
                self.assertEqual(await self.frame.locator('.profile:not(.preloaded) .name').inner_text(),"Крис")
                self.assertIn("Крис",card.text)
                for fabricated in ("Крис, null","Крис, undefined","Крис, 0","Крис, 25"):
                    self.assertNotIn(fabricated,card.text)
                await self.adapter.react(card.id,Reaction.LIKE)
                self.assertEqual(await self.actions(),["like"])
                self.assertEqual(self.requests,[("POST",API)]*(index+1))

    async def test_hidden_age_profile_with_replaced_name_blocks_stale_like_as_unsent(self):
        await self.frame.evaluate("window.renderCard({id:1301,name:'Крис',age:null})")
        card=await self.card()
        await self.frame.evaluate("document.querySelector('.profile:not(.preloaded) .name').textContent='Другой пользователь'")
        with self.assertRaises(ActionNotSent):
            await self.adapter.react(card.id,Reaction.LIKE)
        self.assertEqual(await self.actions(),[])
        self.assertEqual(self.requests,[])

