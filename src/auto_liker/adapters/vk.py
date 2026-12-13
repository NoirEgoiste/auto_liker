"""VK community conversations in the official mobile web messenger."""

import asyncio
import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.async_api import Error as BrowserError, Page, TimeoutError as BrowserTimeout

from .profiles import TEXT_PROFILE_MATCHER
from .qr_login import wait_with_qr
from auto_liker.config import VK_CONTINUE_LABEL, VK_RESTART_LABEL
from auto_liker.domain import ActionUncertain, AdapterError, Batch, ButtonInfo, Continuation, ManualCheckRequired, Message, RateLimited, Reaction
from .vk_modern import WATCH_MODERN


_HOME = "https://m.vk.ru"
_HOSTS = {"vk.me", "vk.ru", "vk.com", "www.vk.ru", "www.vk.com", "m.vk.ru", "m.vk.com"}
_INVALID = "Укажите HTTPS-ссылку на сообщество VK или на его диалог."
_HISTORY = ".messenger__layer_convo .mailScrap__items_peer, .ConvoMain .ConvoHistory__flow"

# Public VK login currently uses id.vk.ru/qr_auth; the VK ID auth bundle
# (static.vk.ru/vkid/*/719.js) also renders the older vkc__ QR component.
VK_LOGIN_QR_SELECTORS = (
    '[class*="QRCode__qr--"]', '[class*="QRCode__image--"]',
    '.vkc__QRCode-module__qr', '.vkc__QRCode-module__image',
)
VK_LOGIN_QR_BUTTON_NAMES = ("QR-код", "Войти по QR-коду", "Вход по QR-коду")


def _label_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).replace("\ufe0e", "").replace("\ufe0f", "")
    return " ".join(text.split())


def _peer(link: str) -> str | None:
    url = urlsplit(link)
    path = url.path.rstrip("/")
    query = parse_qs(url.query, keep_blank_values=True)
    if match := re.fullmatch(r"/write(-[1-9][0-9]*)", path):
        return match[1]
    if match := re.fullmatch(r"/(?:im|mail)/convo/(-[1-9][0-9]*)", path):
        return match[1]
    values = query.get("sel" if path == "/im" else "peer", [])
    if path in {"/mail", "/im"} and len(values) == 1 and re.fullmatch(r"-[1-9][0-9]*", values[0]):
        return values[0]
    return None


def _dialog_url(peer: str) -> str:
    return f"{_HOME}/mail?act=show&peer={peer}"


def _trusted_peer(href: str, base: str) -> str | None:
    try:
        url = urlsplit(urljoin(base, href))
        if url.scheme != "https" or url.netloc.lower() not in _HOSTS - {"vk.me"} or url.fragment:
            return None
        return _peer(url.geturl())
    except (TypeError, ValueError):
        return None


def _browser_error_kind(error: BrowserError) -> str:
    if match := re.search(r"net::(ERR_[A-Z0-9_]+)", str(error)):
        return match[1]
    if isinstance(error, BrowserTimeout):
        return "превышено время ожидания"
    if "Execution context was destroyed" in str(error):
        return "страница перенаправилась во время чтения"
    return "ошибка браузера"


def chat_url(link: str) -> str:
    try:
        url = urlsplit(link.strip())
    except ValueError as error:
        raise AdapterError(_INVALID) from error
    if url.scheme != "https" or url.netloc.lower() not in _HOSTS or url.fragment:
        raise AdapterError(_INVALID)
    if url.hostname != "vk.me" and (peer := _peer(link)):
        return _dialog_url(peer)
    name = url.path.strip("/")
    if not url.query and re.fullmatch(r"(?:club|public)[1-9][0-9]*", name):
        return _dialog_url("-" + re.search(r"[0-9]+", name)[0])
    if (not url.query and re.fullmatch(r"[A-Za-z][A-Za-z0-9._]{1,63}", name)
            and not re.match(r"(?:id|wall|photo|video|topic|write)[-_0-9]", name)
            and name not in {"im", "mail", "login", "feed", "settings", "away.php"}):
        return f"{_HOME}/{name}"
    raise AdapterError(_INVALID)


# The mobile client renders message IDs as msg_id_<id>. Scope every selector to
# the opened conversation to exclude pinned previews, reply quotes and chat lists.
_READ_CHAT = r"""
({ peer, labels, phrase, continueLabel, stopPhrase, restartLabel, limitProbe, probeDispatch, suppressedStopHigh=0, action }) => {
    const isTextProfile = (""" + TEXT_PROFILE_MATCHER + r""");
    const normalized = value => String(value || '').normalize('NFKC').toLowerCase().trim().replace(/\s+/gu, ' ');
    const stopKey = normalized(stopPhrase);
    const isStop = text => !!stopKey && normalized(text).includes(stopKey);
    const hasRestartOption = text => /(?:^|\s)1[.)]\s*смотреть\s+анкеты(?:[.!]|\s|$)/iu.test(text);
    const url = new URL(location.href);
    const routePeer = url.pathname.match(/^\/mail\/convo\/(-\d+)\/?$/)?.[1]
        ?? (url.pathname === '/mail' ? url.searchParams.get('peer') : null);
    const visible = el => !!el && el.checkVisibility() && !!el.getClientRects().length;
    const scope = [...document.querySelectorAll('.messenger__layer_convo')].find(visible);
    const list = scope?.querySelector('.mailScrap__items_peer');
    const header = scope?.querySelector('a.mailHat__convo[href]');
    const path = a => a && new URL(a.href, location.href).pathname.replace(/\/$/, '');
    const statusNodes = [...document.querySelectorAll(
        '[role=dialog], [aria-modal=true], [role=alert], .mailDialog, .Popup, .Snackbar, #captcha-root > *'
    )].filter(visible);
    const classify = text => {
        if (isStop(text)) return 'limit';
        if (/слишком много (запросов|сообщений|действий|попыток)|попробуйте (позже|позднее)|лимит (лайков|сообщений|действий) (исчерпан|достигнут)|too many (requests|messages)|flood control/i.test(text))
            return 'limit';
        if (/captcha|капч[ау]|проверка безопасности|подтвердите,? что (?:вы|ты)|докажите,? что (?:вы|ты)|не робот|пройдите проверку|security check|verify (?:you are|that you)/i.test(text))
            return 'manual';
        return '';
    };
    if (!['m.vk.ru', 'm.vk.com'].includes(url.hostname) || url.protocol !== 'https:' ||
        routePeer !== peer || !list || !header) return {state:'changed', rows:[], card:null};
    let state = 'ok';
    for (const node of statusNodes) {
        const classified = classify(node.innerText);
        if (classified === 'limit') { state = 'limit'; break; }
        if (classified || node.matches('[role=dialog], [aria-modal=true], .mailDialog, .Popup, #captcha-root > *'))
            state = 'manual';
    }
    const text = node => {
        if (!node) return '';
        const copy = node.cloneNode(true);
        for (const img of copy.querySelectorAll('img[alt]')) img.replaceWith(img.alt);
        for (const br of copy.querySelectorAll('br')) br.replaceWith('\n');
        return copy.textContent.trim();
    };
    const controls = keyboard => {
        if (!keyboard || !visible(keyboard)) return [];
        return [...keyboard.querySelectorAll('button, [role=button], [data-position]')].filter(b =>
            visible(b) && !b.closest('a[href], [disabled], [aria-disabled=true]') &&
            !b.querySelector('button, [role=button], [data-position]'));
    };
    const labelKey = value => value.normalize('NFKC').replace(/[\uFE0E\uFE0F]/g, '').trim().replace(/\s+/g, ' ');
    const buttonLabel = button => labelKey(text(button) || button.getAttribute('aria-label') || '');
    const unique = (buttons, label) => buttons.filter(b => buttonLabel(b) === labelKey(label));
    const matchKey = normalized(phrase);
    const items = [...list.querySelectorAll(':scope > .msg')];
    const rows = [];
    let current = null, currentButton = null, continuation = null, continuationButton = null;
    for (const el of items) {
        if (el.matches('.msg_service, .msg_removed, .msg_spam')) continue;
        const id = [...el.classList].find(c => c.startsWith('msg_id_'))?.slice(7);
        const author = el.querySelector('.msg__head > a.msg__author');
        if (!id || !author) continue;
        const incoming = path(author) === path(header) ||
            [`/club${-peer}`, `/public${-peer}`].includes(path(author));
        const body = el.querySelector('.msg__content > .msg__text .mi_body');
        const caption = text(body?.querySelector(':scope > .mi_text'));
        const media = body?.querySelector(':scope > .mi_medias');
        const photos = [...(media?.querySelectorAll('a[href^="/photo"], a[href*="z=photo"], .attachment_type_photo, .thumbs_map a[href*="photo"]') || [])];
        const hasPhoto = photos.length > 0;
        const mediaKey = photos.map(p => p.getAttribute('href') || p.dataset.photoId || p.getAttribute('data-id') || '').join('|');
        const inline = el.querySelector('.msg__content > .msg__keyboard');
        const isLast = el === items.at(-1);
        const keyboard = inline ?? (isLast ? scope.querySelector('.uMailWrite__keyboard') : null);
        const buttons = controls(keyboard);
        const actionable = incoming && (hasPhoto || isTextProfile(caption))
            && labelKey(labels[0]) !== labelKey(labels[1])
            && labels.every(label => unique(buttons, label).length === 1);
        const pending = el.matches('.msg_pending, .msg_failed');
        const key = JSON.stringify([id, caption, mediaKey]);
        const restriction = incoming && (isStop(caption) || (!hasPhoto && !isTextProfile(caption)))
            ? classify(caption) : '';
        const row = {id, text:caption, has_photo:hasPhoto, incoming, actionable, pending, key, restriction,sent_at:null};
        rows.push(row);
        const restarting = !limitProbe && hasRestartOption(caption);
        const navigationLabel = restarting ? restartLabel : continueLabel;
        if (incoming && isLast && !pending && navigationLabel && (!isStop(caption) || restarting)) {
            const matches = unique(buttons,navigationLabel);
            if (matches.length === 1) {
                const button = matches[0];
                continuation = {id,label:buttonLabel(button),messageKey:key,
                    key:JSON.stringify([key,buttonLabel(button),button.getAttribute('data-position'),
                        button.getAttribute('data-payload')])};
                continuationButton = button;
                continuation.receipt = inline ? 'callback' : 'text';
                continuation.restarting = restarting;
            }
        }
        // Only a known notification may follow a still-active inline keyboard.
        if (!incoming || hasPhoto || inline || !matchKey || !normalized(caption).includes(matchKey)) {
            current = null;
            currentButton = null;
        }
        if (actionable && !pending) {
            current = row;
            currentButton = action && unique(buttons, action.label)[0];
        }
    }
    const last = rows.at(-1);
    const latestIncoming = rows.findLast(row => row.incoming);
    if (continuation?.restarting) suppressedStopHigh=Math.max(suppressedStopHigh,Number(continuation.id));
    for (const row of rows) {
        row.stop_confirmed = row.incoming && isStop(row.text)
            && (Number(row.id)<=suppressedStopHigh || limitProbe) ? false : null;
        if (row.stop_confirmed === false) row.restriction='';
    }
    const lastState = latestIncoming && isStop(latestIncoming.text)
        ? limitProbe && Number(latestIncoming.id)>limitProbe.high ? 'unknown_time'
            : latestIncoming.stop_confirmed === false ? '' : 'limit'
        : last?.restriction;
    if (lastState === 'limit' || (lastState && state === 'ok')) state = lastState;
    if (state !== 'ok') return {state, rows, card:null, continuation:null};
    let receipt = null;
    if (action) {
        const advancing = action.kind === 'continuation';
        const candidate = advancing ? continuation : current;
        const button = advancing ? continuationButton : currentButton;
        if (candidate?.key !== action.key || !button ||
            (advancing && labelKey(action.label) !== labelKey(candidate.label)))
            return {state:'stale', rows, card:null};
        button.scrollIntoView({block:'nearest', inline:'nearest'});
        const box = button.getBoundingClientRect();
        const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        if (!top || !button.contains(top)) return {state:'manual', rows, card:null};
        // Recheck and activate this exact visible button in one event-loop turn.
        receipt = advancing ? continuation.receipt : null;
        if (advancing && continuation.restarting) {
            // This legacy layout has no reliable timestamp, but old notices
            // still must not prevent one explicit restart attempt.
            probeDispatch.startedAt=Date.now();
            probeDispatch.high=Math.max(...rows.map(row=>Number(row.id)));
            probeDispatch.active=true;
        }
        button.click();
    }
    return {state:'ok', receipt, rows, card:continuation ? null : current, continuation};
}
"""


_WATCH_CHAT = """options => {
    const read = (""" + _READ_CHAT + """);
    const seen = new Map(), pending = [];
    options={...options,limitProbe:null,suppressedStopHigh:0};
    const normalized=value=>String(value || '').normalize('NFKC').toLowerCase().trim().replace(/\\s+/gu,' ');
    const stopKey=normalized(options.stopPhrase);
    const isStop=row=>row.incoming && !!stopKey && normalized(row.text).includes(stopKey);
    const exportRow=row=>isStop(row) && (Number(row.id)<=options.suppressedStopHigh || options.limitProbe)
        ? {...row,stop_confirmed:false,restriction:''} : row;
    let high = 0;
    function capture(view, initial = false) {
        const previousHigh = high;
        for (const row of view.rows) {
            const key = JSON.stringify([row.text, row.has_photo, row.incoming]);
            const previous = seen.get(row.id);
            if (!initial && row.incoming && previous !== key &&
                (previous !== undefined || Number(row.id) > previousHigh)) pending.push(row);
            seen.set(row.id, key);
            high = Math.max(high, Number(row.id));
        }
    }
    capture(read(options), true);
    const observer = new MutationObserver(() => capture(read(options)));
    observer.observe(document.querySelector('.messenger__layer_convo .mailScrap__items_peer'),
        {subtree:true, childList:true, characterData:true, attributes:true});
    return {
        view({action, drain}) {
            let view = read(options);
            if (view.continuation?.restarting)
                options.suppressedStopHigh=Math.max(options.suppressedStopHigh,Number(view.continuation.id));
            capture(view);
            const bufferedRows=pending.map(exportRow);
            const bufferedState = options.limitProbe && bufferedRows.some(row=>isStop(row) && Number(row.id)>options.limitProbe.high)
                ? 'unknown_time' : bufferedRows.some(row => row.restriction === 'limit') ? 'limit'
                : bufferedRows.some(row => row.restriction === 'manual') ? 'manual' : '';
            if (view.state === 'ok' && bufferedState)
                view = {...view, state:bufferedState, card:null, continuation:null};
            if (action && view.state === 'ok') {
                const probe=view.continuation?.restarting ? {} : options.limitProbe;
                view = read({...options, probeDispatch:probe, action});
                if (probe?.active) options.limitProbe=probe;
                capture(view);
            }
            return {...view, updates: drain || view.state !== 'ok' ? pending.splice(0).map(exportRow) : []};
        }
    };
}"""

_INSPECT_BUTTONS = r"""peer => {
    const url = new URL(location.href);
    const routePeer = url.pathname.match(/^\/mail\/convo\/(-\d+)\/?$/)?.[1]
        ?? (url.pathname === '/mail' ? url.searchParams.get('peer') : null);
    const shown = el => !!el && !!el.getClientRects().length
        && getComputedStyle(el).visibility !== 'hidden';
    const modern = [...document.querySelectorAll('.ConvoMain')].find(shown);
    const scope = modern || [...document.querySelectorAll('.messenger__layer_convo')].find(shown);
    const header = scope?.querySelector(modern ? 'a.ConvoHeader__info[href]' : 'a.mailHat__convo[href]');
    if (url.protocol !== 'https:' || !['m.vk.ru','m.vk.com'].includes(url.hostname)
        || routePeer !== peer || !scope || !header) return {state:'changed', buttons:[]};
    if (modern) {
        const headerPeer = new URL(header.href).pathname.match(/^\/mail\/convo\/(-\d+)\/?$/)?.[1];
        if (headerPeer !== peer) return {state:'changed', buttons:[]};
    }
    const dialogs = [...document.querySelectorAll('[role="dialog"],[aria-modal="true"],.mailDialog,.Popup,#captcha-root > *')].filter(shown);
    if (dialogs.length) return {state:'manual', buttons:[]};
    const text = el => {
        const copy = el.cloneNode(true);
        copy.querySelectorAll('img[alt]').forEach(img => img.replaceWith(img.alt));
        return (copy.textContent || el.getAttribute('aria-label') || '').replace(/\s+/gu,' ').trim();
    };
    const roots = modern
        ? scope.querySelectorAll('.ConvoComposer__botKeyboard,.ConvoHistory__messageBlock [class*="BotKeyboard"]')
        : scope.querySelectorAll('.msg__keyboard,.uMailWrite__keyboard');
    const seen = new Set(), buttons = [];
    for (const root of roots) {
        if (!shown(root)) continue;
        for (const el of root.querySelectorAll('button,[role="button"],[data-position],a[href]')) {
            if (!shown(el) || seen.has(el) || el.querySelector('button,[role="button"],[data-position]'))
                continue;
            seen.add(el);
            buttons.push({
                label:text(el),
                kind:el.closest('.ConvoComposer__botKeyboard,.uMailWrite__keyboard') ? 'reply' : 'inline',
                disabled:el.matches('[disabled],[aria-disabled="true"]')
                    || !!el.closest('[aria-disabled="true"]')
            });
        }
    }
    return {state:'ok', buttons};
}"""


class VkAdapter:
    receipt_timeout = 8.0

    def __init__(self, page: Page, like_label: str, dislike_label: str, match_phrase: str = "",
                 continue_label: str = VK_CONTINUE_LABEL, *, stop_phrase: str = "",
                 timezone_name: str = "Europe/Moscow", restart_label: str = VK_RESTART_LABEL):
        self.page = page
        self.match_phrase = match_phrase
        self.stop_phrase = stop_phrase
        self.timezone_name = timezone_name
        self.restart_label = _label_key(restart_label)
        self.labels = (_label_key(like_label), _label_key(dislike_label))
        self.continue_label = _label_key(continue_label)
        self._peer_id: str | None = None
        self._observer = None
        self._offered: Message | None = None
        self._offered_key: str | None = None
        self._offered_keyboard: str | None = None
        self._offered_continuation: Continuation | None = None
        self._continuation_data: dict | None = None
        self._attempted: set[str] = set()
        self._modern = False
        self._deferred_limit: AdapterError | None = None

    async def login(self) -> None:
        await self.page.goto(f"{_HOME}/mail", wait_until="domcontentloaded")
        try:
            await wait_with_qr(
                self.page, self.page.locator(
                    ".uMessenger:visible, .MEApp__content[data-testid='me_main_content']:visible, "
                    ".MVKMessenger__integrationRoot .MEApp:visible"
                ).first.wait_for(timeout=300_000),
                platform="vk", qr_selectors=VK_LOGIN_QR_SELECTORS,
                qr_button_names=VK_LOGIN_QR_BUTTON_NAMES,
            )
        except BrowserTimeout as error:
            raise AdapterError("Не удалось подтвердить вход в мобильный VK Мессенджер.") from error
        if urlsplit(self.page.url).hostname not in {"m.vk.com", "m.vk.ru"}:
            raise AdapterError("VK не вернул браузер в мобильный мессенджер.")

    async def open_chat(self, link: str) -> None:
        target = chat_url(link)
        peer = _peer(target)
        if peer is None:
            peer = await self._resolve_community_peer(urlsplit(target).path)
        self._peer_id = peer
        try:
            await self.page.goto(_dialog_url(peer), wait_until="domcontentloaded")
        except BrowserError as error:
            raise AdapterError(f"Не удалось открыть диалог VK ({_browser_error_kind(error)}). Проверьте вход и повторите запуск.") from error
        try:
            await self.page.locator(_HISTORY).first.wait_for(state="attached", timeout=20_000)
        except BrowserTimeout as error:
            raise AdapterError("Не найдена история мобильного VK. Проверьте вход и доступ к диалогу.") from error
        self._modern = await self.page.locator(".ConvoMain:visible .ConvoHistory__flow").count() > 0
        self._observer = await self.page.evaluate_handle(
            WATCH_MODERN if self._modern else _WATCH_CHAT,
            {"peer": self._peer_id, "labels": self.labels, "phrase": self.match_phrase,
             "continueLabel": self.continue_label, "stopPhrase": self.stop_phrase,
             "timezoneName": self.timezone_name, "restartLabel": self.restart_label},
        )
        self._offered = None
        self._offered_key = None
        self._offered_keyboard = None
        self._offered_continuation = None
        self._continuation_data = None
        self._attempted.clear()
        self._deferred_limit = None

    async def _resolve_community_peer(self, path: str) -> str:
        # The handoff automatically redirects. Give it a separate page so its
        # pending navigation cannot interrupt opening the mobile messenger.
        page = await self.page.context.new_page()
        handoff = f"https://vk.me{path}"
        try:
            try:
                return await self._read_community_peer(page, path)
            except BrowserError as error:
                if peer := _trusted_peer(page.url, handoff):
                    return peer
                try:
                    await page.wait_for_url(lambda url: _trusted_peer(url, handoff) is not None,
                                            wait_until="commit", timeout=3_000)
                except BrowserError:
                    # Report the interrupted step if no trusted redirect completed.
                    pass
                if peer := _trusted_peer(page.url, handoff):
                    return peer
                raise AdapterError(f"Не удалось определить диалог сообщества VK ({_browser_error_kind(error)}). Проверьте доступ или укажите URL диалога.") from error
        finally:
            await page.close()

    async def _read_community_peer(self, page: Page, path: str) -> str:
        # VK's official handoff identifies the requested community. Scanning the
        # community feed also sees unrelated conversation previews and sidebars.
        handoff = f"https://vk.me{path}"
        await page.goto(handoff, wait_until="domcontentloaded")
        if peer := _trusted_peer(page.url, handoff):
            return peer
        current = urlsplit(page.url)
        if (current.scheme != "https" or current.netloc.lower() != "vk.me"
                or current.path.rstrip("/") != path or current.fragment):
            raise AdapterError("VK не открыл переход к сообщениям выбранного сообщества. Проверьте вход или укажите URL диалога.")
        links = page.get_by_role("link", name=re.compile(r"^(?:Write message|Написать сообщение)$", re.I))
        try:
            await links.first.wait_for(state="visible", timeout=12_000)
        except BrowserTimeout as error:
            # The handoff can redirect after its initial HTML has loaded.
            if peer := _trusted_peer(page.url, handoff):
                return peer
            raise AdapterError("VK не показал ссылку на сообщения сообщества. Проверьте доступ или укажите URL диалога.") from error
        candidates = {peer for href in await links.evaluate_all(
            "links => links.filter(a => a.checkVisibility() && a.getClientRects().length).map(a => a.getAttribute('href'))"
        ) if (peer := _trusted_peer(href, handoff))}
        if not candidates:
            if peer := _trusted_peer(page.url, handoff):
                return peer
            raise AdapterError("VK не показал корректную ссылку на сообщения сообщества. Проверьте доступ или укажите URL диалога.")
        if len(candidates) > 1:
            raise AdapterError("VK показал несколько адресов сообщений сообщества. Укажите URL нужного диалога.")
        return candidates.pop()

    def _message(self, row: dict) -> Message:
        message_id = f"{self._peer_id}:{row['id']}" if self._modern else row["id"]
        sent_at = None
        if type(raw_time := row.get("sent_at")) in (int, float) and raw_time > 0:
            try:
                sent_at = datetime.fromtimestamp(raw_time / 1000, timezone.utc)
            except (ValueError, OverflowError, OSError):
                pass
        return Message(message_id, row["text"], row["has_photo"], row["incoming"], row["actionable"],
                       sent_at=sent_at, stop_confirmed=row.get("stop_confirmed"))

    async def _view(self, action: dict | None = None, *, drain: bool = False,
                    receipt: bool = False) -> dict:
        if self._observer is None:
            raise AdapterError("Диалог VK не открыт.")
        deferred = self._deferred_limit if not receipt else None
        try:
            view = await self._observer.evaluate(
                "(observer, args) => observer.view(args)",
                {"action": None if deferred else action, "drain": drain or deferred is not None},
            )
        except BrowserError:
            if deferred is not None:
                self._deferred_limit = None
                raise deferred
            raise
        updates = tuple(self._message(row) for row in view["updates"])
        if deferred is not None:
            self._deferred_limit = None
            raise type(deferred)(str(deferred), messages=deferred.messages + updates)
        match view["state"]:
            case "limit":
                stop_key = " ".join(unicodedata.normalize("NFKC", self.stop_phrase).casefold().split())
                latest_incoming = next((row for row in reversed(view["rows"]) if row["incoming"]), None)
                candidates = list(view["updates"]) + ([latest_incoming] if latest_incoming else [])
                stopped = stop_key and any(
                    row["incoming"] and stop_key in " ".join(
                        unicodedata.normalize("NFKC", row["text"]).casefold().split()
                    ) for row in candidates
                )
                if self._modern:
                    stopped = view.get("stoppedByPhrase", False)
                detail = (f"Бот сообщил «{self.stop_phrase}». Работа остановлена." if stopped
                          else "VK или бот сообщили об ограничении. Работа остановлена.")
                if receipt:
                    self._deferred_limit = RateLimited(detail, messages=updates)
                    return view
                raise RateLimited(detail, messages=updates)
            case "manual":
                raise ManualCheckRequired("В VK открыто окно или запрошено подтверждение.", messages=updates)
            case "changed":
                raise AdapterError("Выбранный диалог или разметка VK изменились.", messages=updates)
            case "stale":
                raise AdapterError("Анкета VK изменилась до отправки реакции.", messages=updates)
            case "unsupported":
                raise AdapterError("Текущий интерфейс VK не предоставил подтверждённые данные сообщений.", messages=updates)
            case "readonly":
                raise AdapterError("VK ограничил отправку сообщений в выбранном диалоге.", messages=updates)
            case "unknown_time":
                error = AdapterError(
                    "VK вернул сообщение о лимите без проверяемого времени после нажатия «Смотреть анкеты».",
                    messages=updates)
                if receipt:
                    self._deferred_limit = error
                    return view
                raise error
        return view

    async def confirm_manual_check(self) -> None:
        if self._modern:
            await self._inspection_view()
        else:
            await self._view()

    async def _inspection_view(self) -> dict:
        if self._peer_id is None:
            raise AdapterError("Диалог VK не открыт.")
        data = await self.page.evaluate(_INSPECT_BUTTONS, self._peer_id)
        if data["state"] == "changed":
            raise AdapterError("Выбранный диалог VK изменился.")
        if data["state"] == "manual":
            raise ManualCheckRequired("В VK открыто окно или запрошено подтверждение.")
        return data

    async def inspect_buttons(self) -> tuple[ButtonInfo, ...]:
        data = await self._inspection_view()
        return tuple(ButtonInfo(**button) for button in data["buttons"])

    async def poll(self) -> Batch:
        view = await self._view(drain=True)
        self._offered = None
        self._offered_key = None
        self._offered_keyboard = None
        self._offered_continuation = None
        self._continuation_data = None
        if prompt := view.get("continuation"):
            version = hashlib.sha256(prompt["key"].encode()).hexdigest()
            prompt_id = f"{self._peer_id}:{prompt['id']}:continue:{version}"
            if prompt_id not in self._attempted:
                self._offered_continuation = Continuation(prompt_id,prompt["label"])
                self._continuation_data = prompt
        if row := view["card"]:
            version = hashlib.sha256(row["key"].encode()).hexdigest()
            message_id = f"{self._peer_id}:{row['id']}:{version}"
            if message_id not in self._attempted:
                self._offered = Message(message_id, row["text"], has_photo=row["has_photo"], actionable=True,
                                        sent_at=self._message(row).sent_at)
                self._offered_key = row["key"]
                self._offered_keyboard = row.get("keyboardKey")
        return Batch(tuple(self._message(row) for row in view["updates"]),
                     self._offered,self._offered_continuation)

    async def react(self, message_id: str, reaction: Reaction) -> None:
        if not self._offered or self._offered.id != message_id or message_id in self._attempted:
            raise AdapterError("Нет подтверждённой текущей анкеты VK для этой реакции.")
        label = self.labels[0 if reaction == Reaction.LIKE else 1]
        await self._perform_action(message_id,label,
            {"key":self._offered_key,"label":label,"keyboardKey":self._offered_keyboard},
            source_key=self._offered_key)

    async def advance(self, continuation_id: str, label: str) -> None:
        prompt = self._offered_continuation
        data = self._continuation_data
        if (not prompt or not data or prompt.id != continuation_id
                or _label_key(label) != _label_key(prompt.label) or continuation_id in self._attempted):
            raise AdapterError("Нет подтверждённого перехода VK с указанной кнопкой.")
        await self._perform_action(continuation_id,_label_key(label),
            {"kind":"continuation","key":data["key"],"label":_label_key(label),
             "keyboardKey":data.get("keyboardKey")},source_key=data["messageKey"],progress=True)

    async def _perform_action(self, action_id: str, label: str, action: dict, *,
                              source_key: str, progress: bool = False) -> None:
        try:
            before = await self._view(action)
        except BrowserError as error:
            self._attempted.add(action_id)
            self._offered = None
            self._offered_continuation = None
            raise ActionUncertain("Потеряна связь с браузером при нажатии кнопки VK.") from error
        self._offered = None
        self._offered_continuation = None
        self._attempted.add(action_id)
        text_receipt = (self._modern or progress) and before.get("receipt") == "text"
        old_ids = {row["id"] for row in before["rows"] if not row["pending"]}
        notice_phrase = _label_key(self.match_phrase).casefold()
        deadline = asyncio.get_running_loop().time() + self.receipt_timeout
        while True:
            try:
                after = await self._view(receipt=True)
            except (BrowserError, AdapterError) as error:
                detail = "После нажатия кнопки VK подтверждение не получено."
                if progress and isinstance(error, AdapterError):
                    detail += f" {error}"
                raise ActionUncertain(
                    detail,
                    messages=error.messages if isinstance(error, AdapterError) else (),
                ) from error
            for row in after["rows"]:
                if row["id"] in old_ids or row["pending"]:
                    continue
                if not row["incoming"] and _label_key(row["text"]) == label:
                    return
                if after["state"] == "ok" and not text_receipt and not progress and row["actionable"]:
                    return
            if after["state"] == "limit":
                # A fresh limit is itself an answer to navigation. It never
                # establishes that a pending like was accepted.
                if progress and after.get("stoppedByPhrase"):
                    return
                error, self._deferred_limit = self._deferred_limit, None
                raise ActionUncertain(
                    "После нажатия кнопки VK бот сообщил об ограничении без подтверждения реакции.",
                    messages=error.messages if error else (),
                )
            if after["state"] == "unknown_time":
                error, self._deferred_limit = self._deferred_limit, None
                raise ActionUncertain(
                    str(error) if error else "Не удалось определить время ответа VK о лимите.",
                    messages=error.messages if error else (),
                )
            card = after["card"]
            if not text_receipt and card and card["key"] != source_key:
                if not progress or not notice_phrase or notice_phrase not in _label_key(card["text"]).casefold():
                    return
            if asyncio.get_running_loop().time() >= deadline:
                raise ActionUncertain("VK не подтвердил реакцию. Проверьте диалог вручную.")
            await asyncio.sleep(0.1)
