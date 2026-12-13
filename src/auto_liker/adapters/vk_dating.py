"""VK Dating's visible miniapp; reactions require a matching server receipt."""

import asyncio
from datetime import datetime
from email import policy
from email.parser import BytesParser
import hashlib
import json
import unicodedata
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as BrowserError, Page

from .qr_login import wait_with_qr
from .vk import VK_LOGIN_QR_BUTTON_NAMES, VK_LOGIN_QR_SELECTORS
from auto_liker.config import TIMEZONE_NAME
from auto_liker.domain import (
    ActionNotSent, ActionUncertain, AdapterError, Batch, ButtonInfo, Continuation, ManualCheckRequired,
    Message, RateLimited, Reaction,
)


DATING_URL = "https://vk.ru/dating"
APP_ORIGIN = "https://miniapp.vkdating-app.ru"


_WATCH = r"""() => {
    const shown=e=>!!e?.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
    const compact=s=>String(s||'').replace(/\s+/gu,' ').trim();
    const inApp=()=>location.origin==='https://miniapp.vkdating-app.ru' && location.pathname==='/index.html';
    const route=()=>inApp() && location.hash==='#/';
    const all=selector=>[...document.querySelectorAll(selector)].filter(shown);
    const disabled=e=>e.hasAttribute('disabled') || !!e.closest('[aria-disabled="true"],[disabled]')
        || getComputedStyle(e).pointerEvents==='none'
        || /(?:^|\s)vkui\S*__disabled(?:\s|$)/u.test(e.className);
    const icon={like:'vkuiIcon--like_outline_24',dislike:'vkuiIcon--cancel_outline_24',super_like:'vkuiIcon--fire_alt_outline_24'};
    const buttons=label=>all('[role="button"][aria-label="'+label+'"][data-reaction="'+label+'"]')
        .filter(e=>!disabled(e) && e.querySelector('svg.'+icon[label]));
    const signature=e=>JSON.stringify([e.tagName,e.getAttribute('role'),e.getAttribute('aria-label'),
        e.getAttribute('data-reaction'),disabled(e),[...e.querySelectorAll('svg')].map(s=>s.getAttribute('class'))]);
    const props=element=>{
        let node=element?.[Object.keys(element).find(k=>k.startsWith('__reactFiber$'))];
        // The DOM can retain the alternate fiber across a React commit. Select the branch
        // whose root is current, without invoking handlers or modifying application state.
        if(node) {
            let root=node;
            for(let i=0;root.return && i<120;i++) root=root.return;
            if(root.stateNode?.current && root.stateNode.current!==root) node=node.alternate;
        }
        for(let i=0;node && i<48;node=node.return,i++) {
            const p=node.memoizedProps;
            if(p?.card) return p;
        }
        return null;
    };
    const promotion=()=>{
        if(!inApp() || location.hash!=='#/?m=superlike_send') return null;
        const dialogs=all('[role="dialog"]');
        if(dialogs.length!==1 || !dialogs[0].classList.contains('vkuiModalCard__host')) return null;
        const dialog=dialogs[0],text=compact(dialog.innerText);
        if(!/^.{1,100} получает много лайков Отправьте суперлайк, чтобы увеличить шансы на мэтч\./u.test(text)) return null;
        const close=[...dialog.querySelectorAll('[role="button"][data-testid="close-button"]')]
            .filter(e=>shown(e) && !disabled(e) && compact(e.textContent)==='Закрыть'
                && e.querySelector('svg.vkuiIcon--cancel_20') && !e.closest('a[href]'));
        const like=all('[role="button"][aria-label="like"][data-reaction="like"]');
        const p=like.length===1 && props(like[0]);
        if(close.length!==1 || p?.isCurrentPosition!==true || p.card?.type!=='user'
            || !Number.isSafeInteger(p.card.data?.id)) return null;
        return {key:JSON.stringify([location.hash,text,p.card.key,signature(close[0])]),
            button:close[0],root:dialog,label:'Закрыть',kind:'promotion'};
    };
    const optionalPrompt=()=>{
        if(!route() || all('[role="dialog"],[role="alertdialog"],[data-reaction]').length) return null;
        const tabs=all('[role="tab"][aria-selected="true"]');
        if(tabs.length!==1 || compact(tabs[0].innerText)!=='Анкеты') return null;
        const candidates=all('button,[role="button"]');
        const decline=candidates.filter(e=>compact(e.textContent)==='Не сейчас' && !disabled(e) && !e.closest('a[href]'));
        if(decline.length!==1) return null;
        const specs=[
            {kind:'location',accept:'Разрешить доступ',title:'Знакомьтесь с теми, кто рядом',
                description:'Разрешите приложению доступ к местоположению и смотрите анкеты людей поблизости'},
            {kind:'menu',accept:'Установить',title:'Новые знакомства всегда под рукой',
                description:'Установите пункт VK Знакомства в левое меню для быстрого доступа в приложение'}
        ];
        const found=[];
        for(const spec of specs){
            const primary=candidates.filter(e=>compact(e.textContent)===spec.accept && !disabled(e) && !e.closest('a[href]'));
            if(primary.length!==1) continue;
            let root=decline[0].parentElement;
            while(root && root!==document.body && !(root.contains(primary[0])
                && compact(root.innerText).includes(spec.title) && compact(root.innerText).includes(spec.description))) root=root.parentElement;
            if(!root || root===document.body) continue;
            found.push({key:JSON.stringify([location.hash,compact(root.innerText),signature(decline[0]),signature(primary[0])]),
                button:decline[0],label:'Не сейчас',kind:spec.kind});
        }
        return found.length===1 ? found[0] : null;
    };
    const matchPopup=()=>{
        if(!inApp() || location.hash!=='#/?m=match') return null;
        const dialogs=all('[role="dialog"]');
        if(dialogs.length!==1) return null;
        const dialog=dialogs[0],text=compact(dialog.innerText);
        if(!text.includes('Это мэтч!') || !/Вы и .{1,100} нравитесь друг другу\./u.test(text)) return null;
        const close=[...dialog.querySelectorAll('button,[role="button"]')]
            .filter(e=>shown(e) && !disabled(e) && compact(e.textContent)==='Закрыть' && !e.closest('a[href]'));
        if(close.length!==1) return null;
        const likes=all('[role="button"][data-reaction="like"][aria-label="like"]');
        const next=likes.length===1 && props(likes[0]);
        return {key:JSON.stringify([location.hash,text,next?.card?.key||'',signature(close[0])]),
            button:close[0],root:dialog,label:'Закрыть',kind:'match',text};
    };
    let closingPopup=null;
    const closingPopupState=()=>{
        const popup=closingPopup;
        if(!popup)return null;
        if(!popup.root.isConnected || !shown(popup.root)){
            closingPopup=null;
            return null;
        }
        // The router may return to the feed before the captured modal's exit
        // animation finishes. Do not extend that exception to a repurposed node.
        return compact(popup.root.innerText)===popup.text
            && (location.hash===popup.hash || route()) ? popup : null;
    };
    const adNodes=new WeakMap(),adRoots=new Map();let adSequence=0;
    const adShown=e=>shown(e) && !e.closest('[hidden],[aria-hidden="true"],[inert]') && (()=>{
        const box=e.getBoundingClientRect();
        return box.width>0 && box.height>0 && box.right>0 && box.bottom>0
            && box.left<innerWidth && box.top<innerHeight;
    })();
    const adControls=()=>{
        if(!route())return [];
        const tabs=all('[role="tab"][aria-selected="true"]');
        if(tabs.length!==1 || compact(tabs[0].innerText)!=='Анкеты')return [];
        return all('button,[role="button"]').filter(e=>adShown(e)
            && compact(e.textContent).normalize('NFKC').toLowerCase()==='пропустить');
    };
    const adRoot=button=>{
        const dialog=button.closest('[role="dialog"],[role="alertdialog"],.vkuiAlert__host,.vkuiModalRoot__modal,.vkuiPopoutWrapper__host');
        // An unknown dialog is not an advertisement just because it has a skip button.
        if(dialog && !/(?:^|\s)реклама(?:\s|$|[.!:])/iu.test(compact(dialog.innerText)))return null;
        return dialog || button.closest('section,article,[role="region"]') || button.parentElement;
    };
    const adRootAlive=root=>root.isConnected && shown(root)
        && !root.closest('[hidden],[aria-hidden="true"],[inert]');
    const trackedAds=()=>{
        for(const [root,state] of adRoots){
            if(!adRootAlive(root)){
                state.closed=true;
                adRoots.delete(root);
            }
        }
        for(const button of adControls()){
            const root=adRoot(button);
            if(root && !adRoots.has(root))adRoots.set(root,{root,id:++adSequence,sent:false,closed:false});
        }
        return [...adRoots.values()];
    };
    const adPresent=()=>trackedAds().length>0 || adControls().length>0;
    const advertisement=()=>{
        const states=trackedAds();
        const skip=adControls();
        if(skip.length!==1 || disabled(skip[0]) || skip[0].closest('a[href]'))return null;
        const button=skip[0],root=adRoot(button),state=states.find(item=>item.root===root);
        if(!state || state.sent)return null;
        const text=compact(root.innerText);
        if(!adNodes.has(button))adNodes.set(button,++adSequence);
        // Captions and video countdowns change while the same skip control stays ready.
        return {key:JSON.stringify([location.hash,state.id,adNodes.get(button),signature(button)]),
            button,root,state,text,label:compact(button.textContent),kind:'advertisement'};
    };
    const navigation=()=>promotion() || matchPopup() || advertisement() || optionalPrompt();
    const attention=()=>{
        if(!inApp()) return {kind:'route',detail:'Открыт другой раздел VK Dating.'};
        const dialogs=all('[role="dialog"],[role="alertdialog"],.vkuiAlert__host,.vkuiModalRoot__modal,.vkuiPopoutWrapper__host');
        const alerts=all('[role="alert"],.vkuiSnackbar__in');
        const notice=compact([...dialogs,...alerts].map(e=>e.innerText).join(' '));
        if(/captcha|капч[ауи]|проверка безопасности|не робот|проверяем.*робот/iu.test(notice))
            return {kind:'manual',detail:'VK Dating запросил проверку: '+notice.slice(0,300)};
        if(/лайки.*законч|закончились.*лайк|лимит.*лайк|лайк.*лимит|слишком много.*(?:лайк|запрос)|попробуйте завтра/iu.test(notice))
            return {kind:'limit',detail:'VK Dating сообщил об ограничении: '+notice.slice(0,300)};
        if(all('iframe[src*="captcha" i]').length)
            return {kind:'manual',detail:'VK Dating запросил проверку безопасности в открытом окне.'};
        if(promotion() || matchPopup()) return null;
        const ads=trackedAds(),closing=closingPopupState();
        const knownRoots=ads.map(ad=>ad.root).concat(closing ? [closing.root] : []);
        const unknownDialogs=dialogs.filter(dialog=>!knownRoots.some(root=>dialog===root
            || (dialog.contains(root) && compact(dialog.innerText)===compact(root.innerText))));
        if(unknownDialogs.length) return {kind:'dialog',detail:'VK Dating показал окно: '+(notice.slice(0,300)||'без текста')};
        if(!route() && !closing) return {kind:'route',detail:'Открыт другой раздел VK Dating.'};
        return null;
    };
    const read=()=>{
        if(!route() || attention() || closingPopupState() || adPresent()) return null;
        const tabs=all('[role="tab"][aria-selected="true"]');
        if(tabs.length!==1 || compact(tabs[0].innerText)!=='Анкеты') return null;
        const likes=buttons('like'),dislikes=buttons('dislike');
        if(likes.length!==1 || dislikes.length!==1) return null;
        const like=likes[0],dislike=dislikes[0];
        if(like.parentElement!==dislike.parentElement) return null;
        // Reject conflicting aliases and duplicate controls, even if one has a wrong icon.
        if(all('[data-reaction="like"],[aria-label="like"]').length!==1
            || all('[data-reaction="dislike"],[aria-label="dislike"]').length!==1) return null;
        const p=props(like),q=props(dislike),data=p?.card?.data;
        if(p?.isCurrentPosition!==true || p.card.type!=='user' || q?.isCurrentPosition!==true
            || q.card.type!=='user' || !Number.isSafeInteger(data?.id) || data.id<1
            || data.id!==q.card.data?.id || p.card.key!=='user-'+data.id || q.card.key!==p.card.key
            || typeof data.name!=='string' || !compact(data.name)) return null;
        const nameOnly=compact(data.name);
        const nameAge=compact(data.name+', '+data.age);
        const titles=all('.vkuiTitle__level2').filter(e=>{
            const title=compact(e.innerText.split('\n').at(-1));
            return title===nameOnly || (Number.isInteger(data.age) && data.age>0 && title===nameAge);
        });
        if(titles.length!==1) return null;
        let root=like.parentElement;
        while(root && root!==document.body && !root.contains(titles[0])) root=root.parentElement;
        if(!root || root===document.body || !root.contains(dislike)) return null;
        const text=compact(root.innerText);
        const images=[...root.querySelectorAll('img')].filter(shown);
        const media=images.map(e=>{try{const u=new URL(e.currentSrc||e.src,location.href);return u.origin+u.pathname;}catch{return ''}});
        const displayedTitle=compact(titles[0].innerText.split('\n').at(-1));
        const key=JSON.stringify([data.id,data.name,displayedTitle,text,media,signature(like),signature(dislike)]);
        return {id:String(data.id),key,text,photo:!!images.length,buttons:[like,dislike]};
    };
    const empty=()=>{
        if(!route() || attention() || closingPopupState() || adPresent()) return false;
        const tabs=all('[role="tab"][aria-selected="true"]');
        return tabs.length===1 && compact(tabs[0].innerText)==='Анкеты'
            && compact(document.body.innerText)===compact(all('[role="tab"]').map(e=>e.innerText).join(' '))
            && !all('[data-reaction],.vkuiTitle__level2,[role="progressbar"],.vkuiSpinner__host').length;
    };
    return {
        attention,
        empty,
        poll(){const nav=navigation(),c=nav ? null : read();return {
            card:c && {id:c.id,key:c.key,text:c.text,photo:c.photo},
            continuation:nav && {key:nav.key,label:nav.label,kind:nav.kind,text:nav.text},empty:!nav && !c && empty()
        };},
        inspect(){return all('[role="button"][data-reaction]').map(e=>({label:e.getAttribute('aria-label')||'',disabled:disabled(e)}));},
        prepare({key,index,kind}){
            const advancing=kind==='continuation',current=()=>attention() ? null : advancing ? navigation() : read();
            const c=current();
            if(!c || c.key!==key || (!advancing && ![0,1].includes(index))) return null;
            const button=advancing ? c.button : c.buttons[index];let sent=false,blocked=false;
            function guard(event){
                if(!event.composedPath().includes(button)) return;
                document.removeEventListener('click',guard,true);
                const fresh=current();
                if(!fresh || fresh.key!==key || (advancing ? fresh.button : fresh.buttons[index])!==button){
                    blocked=true;event.preventDefault();event.stopImmediatePropagation();
                } else {
                    sent=true;
                    if(advancing && c.kind==='advertisement')c.state.sent=true;
                    if(advancing && ['match','promotion'].includes(c.kind))
                        closingPopup={root:c.root,text:compact(c.root.innerText),hash:location.hash};
                }
            }
            document.addEventListener('click',guard,true);
            return {button,state:()=>({sent,blocked}),closed:()=>{
                    if(!sent || !route())return false;
                    if(advancing && c.kind==='advertisement'){
                        trackedAds();
                        return c.state.closed;
                    }
                    if(advancing && ['match','promotion'].includes(c.kind)
                        && c.root.isConnected && shown(c.root))return false;
                    if(closingPopup?.root===c.root)closingPopup=null;
                    return !navigation() && !!read();
                },
                cancel:()=>{
                    document.removeEventListener('click',guard,true);
                    if(closingPopup?.root===c.root)closingPopup=null;
                }};
        }
    };
}"""


def _target(request) -> str | None:
    """Read only user_id from a UI-generated request; never log or retain auth fields."""
    try:
        content_type = request.headers.get("content-type", "")
        raw = request.post_data_buffer or b""
        if content_type.startswith("multipart/form-data"):
            message = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw
            )
            values = [part.get_content() for part in message.iter_parts()
                      if part.get_param("name", header="content-disposition") == "user_id"
                      and part.get_filename() is None]
        elif content_type.startswith("application/x-www-form-urlencoded"):
            values = parse_qs(raw.decode(), keep_blank_values=True).get("user_id", [])
        elif content_type.startswith("application/json"):
            value = json.loads(raw).get("user_id")
            values = [value] if type(value) in (str, int) else []
        else:
            return None
        if len(values) != 1:
            return None
        value = str(values[0]).strip()
        return value if value.isascii() and value.isdecimal() and int(value) > 0 else None
    except (ValueError, TypeError, AttributeError, UnicodeError):
        return None


def _server_time(value) -> bool:
    try:
        return isinstance(value, str) and datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is not None
    except (ValueError, OverflowError):
        return False


def _user_id(value) -> str | None:
    if type(value) not in (str, int):
        return None
    value = str(value)
    return str(int(value)) if value.isascii() and value.isdecimal() and int(value) > 0 else None


def _text_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class VkDatingAdapter:
    receipt_timeout = 8.0
    empty_timeout = 3.0

    def __init__(self, page: Page, *, timezone_name: str = TIMEZONE_NAME):
        self.page = page
        self.timezone_name = timezone_name
        self._frame = None
        self._observer = None
        self._candidate = None
        self._continuation = None
        self._refresh_prompt = None
        self._empty_since: float | None = None
        self._confirmed_reactions = 0
        self._last_refresh_count = 0
        self._attempted: set[str] = set()
        self._limit: RateLimited | None = None
        self._limit_drained = False
        self.remaining_likes: int | None = None
        self._pending_match: tuple[str, str] | None = None
        self._seen_matches: set[str] = set()
        self._messages: list[Message] = []

    def _take_messages(self) -> tuple[Message, ...]:
        messages = tuple(self._messages)
        self._messages.clear()
        return messages

    def _record_match(self, prompt: dict | None) -> None:
        pending = self._pending_match
        if not pending or not prompt or prompt.get("kind") != "match":
            return
        user_id, name = pending
        text = prompt.get("text", "")
        if _text_key(f"Вы и {name} нравитесь друг другу.") not in _text_key(text):
            return
        self._pending_match = None
        message_id = "vk_dating:match:" + user_id
        if message_id not in self._seen_matches:
            self._seen_matches.add(message_id)
            self._messages.append(Message(message_id, text))

    async def _capture_match(self) -> None:
        if not self._pending_match or self._observer is None or self._frame is None or self._frame.is_detached():
            return
        try:
            self._top_context()
            data = await self._observer.evaluate("o=>o.poll()")
            self._record_match(data.get("continuation"))
        except (BrowserError, AdapterError):
            # A received target-specific server success stays confirmed even if the
            # UI disappears afterwards. Count a match only when its popup was read.
            pass

    def _top_context(self) -> None:
        url = urlsplit(self.page.url)
        if url.scheme == "https" and url.netloc in {"vk.ru", "vk.com"} and url.path == "/challenge.html":
            raise ManualCheckRequired("VK проверяет браузер. Завершите проверку в открытом окне.")
        if (url.scheme != "https" or url.netloc not in {"vk.ru", "vk.com"}
                or url.path.rstrip("/") != "/dating" or url.query or url.fragment):
            raise AdapterError("Открыта другая страница; требуется https://vk.ru/dating.")

    async def _ready(self, *, allow_continue: bool, timeout: float = 45) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        continued = False
        login_opened = False
        while True:
            url = urlsplit(self.page.url)
            if url.scheme != "https" or url.netloc not in {
                "vk.ru", "vk.com", "id.vk.ru", "id.vk.com", "login.vk.ru", "login.vk.com",
            }:
                raise AdapterError("VK Dating перенаправил на неподдерживаемую страницу.")
            if url.hostname in {"vk.ru", "vk.com"} and url.path == "/challenge.html":
                button = self.page.get_by_role("button", name="Продолжить", exact=True)
                if allow_continue and not continued and await button.count() == 1 and await button.is_visible():
                    continued = True
                    await button.click(timeout=3500)
                    try:
                        await self.page.wait_for_url(
                            lambda current: urlsplit(str(current)).path != "/challenge.html", timeout=15_000,
                        )
                    except BrowserError as exc:
                        raise ManualCheckRequired("VK ожидает завершения проверки в открытом окне.") from exc
                else:
                    raise ManualCheckRequired("VK запросил проверку браузера. Пройдите её в открытом окне.")
            elif url.hostname in {"vk.ru", "vk.com"} and url.path.rstrip("/") == "/dating":
                self._top_context()
                frames = [frame for frame in self.page.frames if
                          (parsed := urlsplit(frame.url)).scheme == "https"
                          and parsed.netloc == "miniapp.vkdating-app.ru" and parsed.path == "/index.html"]
                if len(frames) > 1:
                    raise AdapterError("Найдено несколько окон VK Dating. Нужна одна текущая анкета.")
                if frames and await frames[0].locator("[role=tab], [role=dialog], [role=alert]").count():
                    self._frame = frames[0]
                    self._observer = await self._frame.evaluate_handle(_WATCH)
                    await self._check()
                    return
                # The anonymous site can retain /dating until its explicit
                # sign-in control opens VK's official QR login page.
                if not frames and not login_opened:
                    button = self.page.locator('button[data-testid="left_menu_login_button"]')
                    if await button.count() == 1 and await button.is_visible():
                        login_opened = True
                        await button.click(timeout=3500)
            elif url.hostname in {"vk.ru", "vk.com"} and url.path in {"", "/"}:
                # Recognize the public QR login screen, rather than accepting
                # an arbitrary page merely because it has a VK hostname.
                if not login_opened and not await self.page.locator(
                    '[data-testid="qr_container"], [data-test-id="enter-another-way"]'
                ).count():
                    raise AdapterError("VK Dating перенаправил на неподдерживаемую страницу.")
            elif url.hostname not in {"id.vk.ru", "id.vk.com", "login.vk.ru", "login.vk.com"}:
                raise AdapterError("VK Dating перенаправил на неподдерживаемую страницу.")
            if asyncio.get_running_loop().time() >= deadline:
                raise AdapterError("VK Dating не загрузил анкеты. Проверьте вход и окно браузера.")
            await asyncio.sleep(0.25)

    async def login(self) -> None:
        await self.page.goto(DATING_URL, wait_until="domcontentloaded")
        await self._ready_with_qr(allow_continue=True, timeout=300)

    async def _ready_with_qr(self, *, allow_continue: bool, timeout: float | None = None) -> None:
        options = {"allow_continue": allow_continue}
        if timeout is not None:
            options["timeout"] = timeout
        await wait_with_qr(
            self.page, self._ready(**options), platform="vk", qr_selectors=VK_LOGIN_QR_SELECTORS,
            qr_button_names=VK_LOGIN_QR_BUTTON_NAMES,
        )

    async def open_chat(self, link: str) -> None:
        url = urlsplit(link.strip())
        if (url.scheme != "https" or url.netloc not in {"vk.ru", "vk.com"}
                or url.path.rstrip("/") != "/dating" or url.query or url.fragment):
            raise AdapterError("Нужна ссылка https://vk.ru/dating.")
        if self.page.url.rstrip("/") not in {DATING_URL, "https://vk.com/dating"}:
            await self.page.goto(DATING_URL, wait_until="domcontentloaded")
        await self._ready_with_qr(allow_continue=True)

    async def confirm_manual_check(self) -> None:
        await self._ready_with_qr(allow_continue=False)

    async def _check(self) -> None:
        if self._limit is not None:
            await self._capture_match()
            if self._pending_match and not self._limit_drained:
                # The server can confirm a final match before its lazily loaded modal
                # appears. Drain it read-only; the known quota forbids any more actions.
                deadline = asyncio.get_running_loop().time() + min(2.0, self.receipt_timeout)
                while self._pending_match and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.05)
                    await self._capture_match()
                self._limit_drained = True
            raise RateLimited(str(self._limit), messages=self._take_messages())
        try:
            self._top_context()
        except AdapterError as exc:
            exc.messages += self._take_messages()
            raise
        if self._observer is None or self._frame is None or self._frame.is_detached():
            raise AdapterError("Окно VK Dating изменилось. Сеанс остановлен.", messages=self._take_messages())
        try:
            notice = await self._observer.evaluate("o=>o.attention()")
        except BrowserError as exc:
            raise AdapterError("Не удалось прочитать окно VK Dating.", messages=self._take_messages()) from exc
        if notice:
            if notice["kind"] == "manual":
                raise ManualCheckRequired(notice["detail"], messages=self._take_messages())
            if notice["kind"] == "limit":
                raise RateLimited(notice["detail"], messages=self._take_messages())
            raise AdapterError(notice["detail"], messages=self._take_messages())

    async def poll(self) -> Batch:
        await self._check()
        try:
            data = await self._observer.evaluate("o=>o.poll()")
        except BrowserError as exc:
            raise AdapterError("Не удалось прочитать анкету VK Dating.", messages=self._take_messages()) from exc
        self._record_match(data.get("continuation"))
        messages = self._take_messages()
        self._candidate = None
        self._continuation = None
        self._refresh_prompt = None
        if not data.get("empty"):
            self._empty_since = None
        if prompt := data["continuation"]:
            version = prompt["key"] + (str(self._confirmed_reactions) if prompt["kind"] in {"location", "menu", "advertisement"} else "")
            prompt_id = "vk_dating:close:" + hashlib.sha256(version.encode()).hexdigest()
            if prompt_id not in self._attempted:
                self._continuation = (prompt_id, prompt["key"], prompt["label"])
                return Batch(messages, None, Continuation(prompt_id, prompt["label"], prompt["kind"]))
            return Batch(messages, None)
        current = data["card"]
        if not current:
            if data.get("empty") and self._confirmed_reactions > self._last_refresh_count:
                now = asyncio.get_running_loop().time()
                if self._empty_since is None:
                    self._empty_since = now
                elif now - self._empty_since >= self.empty_timeout:
                    prompt_id = f"vk_dating:refresh:{self._confirmed_reactions}"
                    self._refresh_prompt = prompt_id
                    return Batch(messages, None, Continuation(prompt_id, "Обновить анкеты", "refresh"))
            return Batch(messages, None)
        message_id = "vk_dating:" + current["id"]
        if message_id in self._attempted:
            return Batch(messages, None)
        self._candidate = (message_id, current["id"], current["key"])
        return Batch(messages, Message(message_id, current["text"], has_photo=current["photo"],
                                       actionable=True, is_profile=True))

    async def inspect_buttons(self) -> tuple[ButtonInfo, ...]:
        await self._check()
        rows = await self._observer.evaluate("o=>o.inspect()")
        return tuple(ButtonInfo(row["label"], "dating", row["disabled"]) for row in rows)

    async def advance(self, continuation_id: str, label: str) -> None:
        if label == "Обновить анкеты":
            await self._refresh_feed(continuation_id)
            return
        prompt = self._continuation
        if not prompt or prompt[0] != continuation_id or label != prompt[2] or continuation_id in self._attempted:
            raise AdapterError("В VK Dating нет подтверждённого предложения, которое можно закрыть.")
        try:
            await self._check()
        except (ManualCheckRequired, RateLimited):
            raise
        except AdapterError as exc:
            raise ActionNotSent("Окно VK Dating изменилось до закрытия.") from exc
        action = await self._observer.evaluate_handle(
            "(o,a)=>o.prepare(a)", {"kind":"continuation", "key":prompt[1]},
        )
        handle = await action.evaluate_handle("a=>a?.button||null")
        button = handle.as_element()
        if button is None:
            await handle.dispose()
            await action.dispose()
            raise ActionNotSent("Кнопка закрытия VK Dating изменилась до нажатия.")
        self._attempted.add(continuation_id)
        self._continuation = None
        try:
            await button.click(timeout=3500)
            state = await action.evaluate("a=>a.state()")
            if state["blocked"]:
                self._attempted.discard(continuation_id)
                raise ActionNotSent("Закрытие VK Dating заблокировано: окно изменилось.")
            deadline = asyncio.get_running_loop().time() + self.receipt_timeout
            while True:
                await self._check()
                if await action.evaluate("a=>a.closed()"):
                    return
                if asyncio.get_running_loop().time() >= deadline:
                    raise ActionUncertain("VK Dating не подтвердил возврат к анкетам. Повтор отключён.")
                await asyncio.sleep(0.1)
        except BrowserError as exc:
            raise ActionUncertain("Не получено подтверждение закрытия окна VK Dating. Повтор отключён.") from exc
        finally:
            try:
                await action.evaluate("a=>a.cancel()")
                await handle.dispose()
                await action.dispose()
            except BrowserError:
                pass

    async def _refresh_feed(self, continuation_id: str) -> None:
        if continuation_id != self._refresh_prompt or self._confirmed_reactions <= self._last_refresh_count:
            raise AdapterError("Повторное обновление пустой ленты VK Dating не требуется.")
        await self._check()
        if not await self._observer.evaluate("o=>o.empty()"):
            raise ActionNotSent("Лента VK Dating изменилась до обновления. Новое состояние будет перечитано.")
        self._last_refresh_count = self._confirmed_reactions
        self._refresh_prompt = None
        self._empty_since = None
        self._candidate = None
        # A read-only reload restores the miniapp's stalled queue. Keep accepted user IDs
        # and counters across navigation, and allow only one reload until a new receipt.
        try:
            await self.page.reload(wait_until="domcontentloaded")
            await self._ready(allow_continue=True)
        except BrowserError as exc:
            raise AdapterError("Не удалось восстановить пустую ленту VK Dating.") from exc

    async def react(self, message_id: str, reaction: Reaction) -> None:
        candidate = self._candidate
        if not candidate or candidate[0] != message_id or message_id in self._attempted:
            raise AdapterError("Анкета VK Dating изменилась или реакция уже отправлялась.")
        if reaction not in (Reaction.LIKE, Reaction.DISLIKE):
            raise AdapterError("Поддержаны только обычный лайк и дизлайк.")
        await self._check()
        index = 0 if reaction is Reaction.LIKE else 1
        action = await self._observer.evaluate_handle("(o,a)=>o.prepare(a)", {"key": candidate[2], "index": index})
        handle = await action.evaluate_handle("a=>a?.button||null")
        button = handle.as_element()
        if button is None:
            await handle.dispose()
            await action.dispose()
            raise ActionNotSent("Анкета или кнопки VK Dating изменились до отправки.")
        endpoint = "/api/dating.like" if reaction is Reaction.LIKE else "/api/dating.dislike"
        requests = set()
        future = asyncio.get_running_loop().create_future()

        def request_seen(request):
            try:
                url = urlsplit(request.url)
                if (request.method == "POST" and url.scheme == "https" and url.netloc == "vkdating-app.ru"
                        and url.path == endpoint and not url.query and request.frame == self._frame
                        and _target(request) == candidate[1]):
                    requests.add(request)
            except (BrowserError, ValueError):
                return

        def response_seen(response):
            if response.request in requests and not future.done():
                future.set_result(response)

        self.page.on("request", request_seen)
        self.page.on("response", response_seen)
        self._attempted.add(message_id)
        self._candidate = None
        try:
            await button.click(timeout=3500)
            state = await action.evaluate("a=>a.state()")
            if state["blocked"]:
                self._attempted.discard(message_id)
                raise ActionNotSent("VK Dating изменил анкету; отправка заблокирована до обработчика.")
            if not state["sent"]:
                raise ActionUncertain("VK Dating не подтвердил отправку нажатия. Повтор отключён.")
            response = await asyncio.wait_for(future, timeout=self.receipt_timeout)
            if response.status == 429:
                raise RateLimited("VK Dating ограничил частоту запросов. Сеанс остановлен.")
            data = await asyncio.wait_for(response.json(), timeout=self.receipt_timeout)
            if isinstance(data, dict) and data.get("error") in ("reaction_limit", "like_limit"):
                raise RateLimited("VK Dating сообщил об исчерпании лимита реакций. Сеанс остановлен.")
            if response.status != 200:
                raise ActionUncertain("VK Dating не подтвердил реакцию успешным ответом. Повтор отключён.")
            if not isinstance(data, dict) or "error" in data:
                raise ActionUncertain("Неизвестный ответ VK Dating. Реакция не засчитана; повтор отключён.")
            if reaction is Reaction.LIKE:
                self._pending_match = None
                if "chat" in data:
                    chat = data["chat"]
                    user = chat.get("user") if isinstance(chat, dict) else None
                    if (not isinstance(chat, dict) or chat.get("type") != "user" or not isinstance(user, dict)
                            or _user_id(chat.get("user_id")) != candidate[1]
                            or _user_id(user.get("id")) != candidate[1]
                            or not isinstance(user.get("name"), str) or not user["name"].strip()):
                        raise ActionUncertain("VK Dating вернул неподтверждённые данные чата. Повтор отключён.")
                    self._pending_match = (candidate[1], user["name"])
                    limits = data.get("limits")
                    like_limits = limits.get("likes") if isinstance(limits, dict) else None
                    remaining = like_limits.get("remaining") if isinstance(like_limits, dict) else data.get("remaining")
                    if type(remaining) is not int or remaining < 0:
                        remaining = None
                    await self._capture_match()
                else:
                    remaining = data.get("remaining")
                    if (type(remaining) is not int or remaining < 0
                            or type(data.get("is_reaction_upgrade_expected")) is not bool
                            or not _server_time(data.get("server_time"))):
                        raise ActionUncertain("Ответ VK Dating не содержит подтверждённого остатка лайков. Повтор отключён.")
                self.remaining_likes = remaining
                if remaining == 0:
                    self._limit = RateLimited("VK Dating сообщил: осталось 0 обычных лайков. Сеанс остановлен.")
            self._confirmed_reactions += 1
        except (ActionNotSent, ActionUncertain, RateLimited):
            raise
        except (BrowserError, asyncio.TimeoutError, ValueError) as exc:
            raise ActionUncertain("Не получено подтверждение реакции VK Dating. Повтор отключён.") from exc
        finally:
            self.page.remove_listener("request", request_seen)
            self.page.remove_listener("response", response_seen)
            if not future.done():
                future.cancel()
            try:
                await action.evaluate("a=>a.cancel()")
                await handle.dispose()
                await action.dispose()
            except BrowserError:
                pass
