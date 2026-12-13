"""The visible Telegram Web K chat. Login and challenges belong to Telegram's UI."""

import asyncio
import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError, Page

from .profiles import TEXT_PROFILE_MATCHER
from .qr_login import wait_with_qr
from .telegram_media import capture_profile_photos
from auto_liker.config import (
    TG_DAILY_LIMIT_PHRASE, TG_DISMISS_LABEL, TG_INCOMING_LIKE_PHRASE,
    TG_MAIN_MENU_LABEL, TG_RESUME_LABEL, TG_RETURN_LABEL, TG_VIEW_LABEL,
)
from auto_liker.domain import (
    ActionNotSent, ActionUncertain, AdapterError, Batch, ButtonInfo, Continuation, IncomingLikeProfile,
    ManualCheckRequired, Message, RateLimited, Reaction,
)


WEB = "https://web.telegram.org/k/"
# Web K's current SignQRCard uses CSS modules; older deployed versions used
# page-signQR/qr-container. Keep the scope on the login card in both layouts.
_LOGIN_QR_SELECTORS = (
    "#auth-pages .page-signQR .qr-container canvas",
    "#auth-pages .page-signQR .qr-container img",
    ".page-signQR .qr-container canvas",
    ".page-signQR .qr-container img",
    "[class*='pageSignQR'] canvas[class*='qrCanvas']",
    "[class*='pageSignQR'] [class*='qrContainer'] canvas",
)
_LOGIN_QR_BUTTON_NAMES = (
    "Log in by QR Code >", "Log in by QR Code",
    "Вход по QR-коду >", "Вход по QR-коду",
)
_USERNAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,31}")
_RESERVED = {
    "addemoji", "addlist", "addstickers", "addtheme", "auth", "bg", "boost", "c", "confirmphone",
    "contact", "giftcode", "invoice", "iv", "joinchat", "login", "m", "proxy", "s", "setlanguage",
    "share", "socks", "web", "www",
}


class _LimitTimeMissing(AdapterError):
    """A new limit reply cannot be correlated with a navigation request."""


def chat_url(link: str) -> str:
    try:
        url = urlsplit(link.strip())
    except ValueError as exc:
        raise AdapterError("Некорректная ссылка Telegram.") from exc
    if url.scheme == "https" and not url.query:
        if url.netloc.lower() == "t.me" and not url.fragment:
            name = url.path.removeprefix("/").removesuffix("/")
            if _USERNAME.fullmatch(name) and name.lower() not in _RESERVED:
                return f"{WEB}#@{name}"
        if url.netloc.lower() == "web.telegram.org" and url.path == "/k/":
            peer = url.fragment
            if re.fullmatch(r"-?[1-9]\d*", peer) or (
                peer.startswith("@") and _USERNAME.fullmatch(peer[1:])
            ):
                return f"{WEB}#{peer}"
    raise AdapterError("Нужна ссылка https://t.me/username или ссылка на чат https://web.telegram.org/k/#…")


# A single observer stays in the selected chat while Python waits or confirms a click. Keeping
# the initial maximum mid also prevents a scroll through older history from replaying matches.
_OBSERVE_CHAT = r"""({peer, route, labels, matchPhrase, stopPhrase = '', timezoneName, viewLabel, dismissLabel, incomingLikePhrase, returnLabel, resumeLabel, dailyLimitPhrase, mainMenuLabel}) => {
    const isTextProfile = (""" + TEXT_PROFILE_MATCHER + r""");
    const shown = el => !!el && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const visible = (root, selector) => [...root.querySelectorAll(selector)].filter(shown);
    const compact = s => s.replace(/\s+/gu, ' ').trim();
    const buttonText = s => compact(s.normalize('NFKC').replace(/[\uFE0E\uFE0F]/gu, ''));
    const folded = s => compact(String(s || '').normalize('NFKC')).toLowerCase();
    const matchKey = folded(matchPhrase), stopKey = folded(stopPhrase);
    const incomingLikeKey = folded(incomingLikePhrase);
    const navigationLabel = buttonText(viewLabel || '');
    const dismissalLabel = buttonText(dismissLabel || '');
    const returnToProfilesLabel = buttonText(returnLabel || '');
    const resumeKey = folded(buttonText(resumeLabel || ''));
    const mainMenuButtonLabel = buttonText(mainMenuLabel || '');
    const dailyLimitKey = folded(buttonText(dailyLimitPhrase || ''));
    const calendarZone = timezoneName || 'Europe/Moscow';
    const calendar = new Intl.DateTimeFormat('en-CA', {
        timeZone:calendarZone, year:'numeric',month:'2-digit',day:'2-digit'
    });
    const dayKey = value => {
        const parts=Object.fromEntries(calendar.formatToParts(new Date(value)).map(part=>[part.type,part.value]));
        return [parts.year,parts.month,parts.day].join('-');
    };
    const isStop = value => !!stopKey && folded(value).includes(stopKey);
    const isOldStop = row => isStop(row.text) && row.sent_at !== null && row.sent_at <= Date.now()
        && dayKey(row.sent_at)<dayKey(Date.now());
    const isDailyLimit = value => !!dailyLimitKey && !isTextProfile(value)
        && folded(buttonText(value)).startsWith(dailyLimitKey);
    const isOldDailyLimit = row => isDailyLimit(row.text) && row.sent_at !== null && row.sent_at <= Date.now()
        && dayKey(row.sent_at)<dayKey(Date.now());
    const isLimitNotice = row => !!row?.incoming && (isStop(row.text) || isDailyLimit(row.text));
    // Set only in the capture-phase dispatch guard, never when merely offering a button.
    let limitProbe = null;
    const probeState = row => {
        if (!limitProbe || !isLimitNotice(row)) return null;
        if (Number(row.mid) <= limitProbe.after) return false;
        if (row.sent_at === null) return 'unknown';
        return row.sent_at >= limitProbe.at - 60_000;
    };
    const timestamp = el => {
        const value=el.dataset.timestamp;
        if (!value || !/^[1-9]\d*$/u.test(value)) return null;
        const seconds=Number(value), millis=seconds*1000;
        return Number.isSafeInteger(seconds) && Number.isFinite(new Date(millis).getTime()) ? millis : null;
    };
    const text = el => {
        if (!el) return '';
        const copy = el.cloneNode(true);
        copy.querySelectorAll('.time,.clearfix,.reactions,.reply,.attachment,.reply-markup,.spoiler-overlay').forEach(part => part.remove());
        copy.querySelectorAll('img[alt]').forEach(img => img.replaceWith(img.alt));
        copy.querySelectorAll('br').forEach(br => br.replaceWith(' '));
        return compact(copy.textContent);
    };
    const chats = () => visible(document, '.chat.active');
    const chat = chats()[0];
    const headerId = () => chat.querySelector('.chat-info .peer-title[data-peer-id]')?.dataset.peerId;
    const bubbles = () => [...chat.querySelectorAll('.bubbles-inner:not(.bubbles-remover) .bubble[data-mid][data-peer-id]:not(.service)')]
        .filter(el => el.dataset.peerId === peer && /^\d+$/.test(el.dataset.mid) && Number(el.dataset.mid) > 0)
        .sort((a,b) => Number(a.dataset.mid) - Number(b.dataset.mid));
    const read = el => {
        const body = el.querySelector('.bubble-content .message');
        let caption = text(body);
        if (!body && el.classList.contains('is-out') && el.classList.contains('emoji-big')) {
            const emojis = el.querySelectorAll('.bubble-content > .attachment.spoilers-container > img.emoji.emoji-image[alt]');
            const animated = el.matches('.sticker.sticker-animated')
                ? el.querySelectorAll('.bubble-content > .attachment.media-sticker-wrapper[data-sticker-emoji]') : [];
            if (emojis.length === 1 && animated.length === 0)
                caption = buttonText(emojis[0].getAttribute('alt') || '');
            else if (emojis.length === 0 && animated.length === 1)
                caption = buttonText(animated[0].getAttribute('data-sticker-emoji') || '');
        }
        // Use stable media identities when Web K exposes them. Blob URLs can change on rerender.
        const media = el.querySelector('.attachment [data-photo-id],.attachment [data-mid]');
        return {mid: el.dataset.mid, text: caption, photo: el.classList.contains('photo') && !!el.querySelector('.attachment'),
                media: media?.dataset.photoId || media?.dataset.mid || '', incoming: el.classList.contains('is-in'),
                links:[...(body?.querySelectorAll('a[href]') || [])].map(a=>({href:a.getAttribute('href'),text:text(a)})),
                sent_at:timestamp(el)};
    };
    const sameChat = () => location.origin === 'https://web.telegram.org' && location.pathname === '/k/'
        && [route.toLowerCase(), '#' + peer].includes(location.hash.toLowerCase())
        && chats().length === 1 && chats()[0] === chat && (!headerId() || headerId() === peer);
    const controls = root => !root || !shown(root) ? []
        : visible(root, 'button.reply-markup-button:not([disabled]):not([aria-disabled="true"])')
            .filter(el => ![...el.classList].some(c => c.startsWith('is-') && !['is-first', 'is-last'].includes(c))
                && !el.closest('a[href],[disabled],[aria-disabled="true"]')
                && !el.querySelector('.reply-markup-button-icon'));
    const buttons = (root, requestedLabels=labels) => {
        const candidates=controls(root);
        const found = requestedLabels.map(label => candidates.filter(el =>
            buttonText(text(el.querySelector('.reply-markup-button-text') || el)) === buttonText(label)));
        return found.length && found.every(group => group.length === 1)
            && new Set(found.map(group=>group[0])).size === found.length
            ? found.map(group => group[0]) : null;
    };
    const keyboardKey = root => JSON.stringify([...root.querySelectorAll('.reply-markup-button')].map(el=>[
        el.tagName,buttonText(text(el.querySelector('.reply-markup-button-text') || el)),
        el.getAttribute('type'),el.closest('a[href]')?.getAttribute('href'),el.getAttribute('href'),
        el.disabled,el.getAttribute('aria-disabled'),!!el.querySelector('.reply-markup-button-icon'),
        [...el.classList].filter(name=>name.startsWith('is-')).sort(),
        Object.entries(el.dataset).sort((a,b)=>a[0].localeCompare(b[0]))
    ]));
    const sourceKey = message => JSON.stringify([message.mid,message.text,message.media,message.sent_at,message.links]);
    const hasPendingOutgoing = () => [...chat.querySelectorAll('.bubble[data-peer-id]')].some(el=>
        el.dataset.peerId === peer && el.classList.contains('is-out') && el.matches('.is-outgoing,.is-error'));
    const navigationBindings = new Map();
    const isNotification = el => matchKey && el.classList.contains('is-in')
        && !el.matches('.photo') && !el.querySelector('.attachment,.reply-markup')
        && folded(text(el.querySelector('.message'))).includes(matchKey);
    const isIncomingLikeNotice = el => !!incomingLikeKey && !!el && el.classList.contains('is-in')
        && !el.matches('.photo') && !el.querySelector('.attachment,.reply-markup')
        && folded(text(el.querySelector('.message'))) === incomingLikeKey;
    const revealPrefix = folded('Отлично! Надеюсь хорошо проведете время 🙌 Начинай общаться 👉');
    const menuPrefix = folded('1. Смотреть анкеты. 2. Моя анкета. 3. Я больше не хочу никого искать.');
    const contactUrl = message => {
        if (!message.incoming || message.photo || !folded(message.text).startsWith(revealPrefix + ' ')
            || message.links.length !== 1 || !message.links[0].text) return '';
        const href=message.links[0].href;
        if (/^#[1-9]\d*$/u.test(href)) return 'https://web.telegram.org/k/' + href;
        try {
            const url=new URL(href);
            const username=url.pathname.replace(/^\//u,'').replace(/\/$/u,'');
            // Public username links may carry a draft. Store only the profile address;
            // never follow the link or use its prefilled message (core.telegram.org/api/links).
            const parameters=[...url.searchParams.entries()];
            const profileOnly=parameters.every(([name,value])=>name==='text' || (name==='profile' && value===''))
                && new Set(parameters.map(([name])=>name)).size===parameters.length;
            const reserved=new Set(['addemoji','addlist','addstickers','addtheme','auth','bg','boost','c',
                'confirmphone','contact','giftcode','invoice','iv','joinchat','login','m','proxy','s',
                'setlanguage','share','socks','web','www']);
            if (url.protocol==='https:' && url.host==='t.me' && !url.username && !url.password && !url.hash && profileOnly
                && /^[a-zA-Z][a-zA-Z0-9_]{0,31}$/u.test(username) && !reserved.has(username.toLowerCase()))
                return 'https://t.me/' + username;
        } catch {}
        return '';
    };
    const incomingPair = (profileElement,contactElement) => {
        if (!profileElement || !contactElement) return null;
        const profile=read(profileElement),contact=read(contactElement),url=contactUrl(contact);
        return profile.incoming && isTextProfile(profile.text) && url
            ? {profile,contact,url,key:JSON.stringify([sourceKey(profile),profile.photo,sourceKey(contact),url])} : null;
    };
    const resumeNavigation = (rows=bubbles()) => {
        if (!resumeKey || !sameChat() || hasPendingOutgoing()
            || !chat.querySelector('.bubbles.scrolled-down')) return null;
        const owner=rows.at(-1),message=owner && read(owner);
        if (!message?.incoming || isLimitNotice(message)) return null;
        const inline=owner.querySelector('.reply-markup');
        const replyRoots=!message.photo && !isTextProfile(message.text)
            ? visible(chat,'.reply-keyboard.active') : [];
        const roots=[...(inline && shown(inline) ? [inline] : []),
            ...(replyRoots.length===1 ? replyRoots : [])];
        const matches=roots.flatMap(root=>controls(root).filter(button=>
            folded(buttonText(text(button.querySelector('.reply-markup-button-text') || button)))===resumeKey
        ).map(button=>({root,button})));
        if (matches.length!==1) return null;
        const {root,button}=matches[0],signature=keyboardKey(root);
        const label=buttonText(text(button.querySelector('.reply-markup-button-text') || button));
        return {message,key:JSON.stringify([sourceKey(message),signature,label]),keyboardKey:signature,
            label,pair:[button],inline:root===inline,kind:'incoming_likes',resume:true,probe:true};
    };
    const resumeBundle = rows => {
        const prompt=resumeNavigation(rows);
        if (!prompt) return null;
        const last=rows.length-1;
        const contactIndex=contactUrl(read(rows[last])) ? last : last-1;
        let pair=incomingPair(rows[contactIndex-1],rows[contactIndex]);
        if (!pair) return null;
        for (let index=contactIndex-3;index>=0;index-=2) {
            const earlier=incomingPair(rows[index],rows[index+1]);
            if (!earlier) break;
            pair=earlier;
        }
        return {profile:pair.profile,menu:prompt.message};
    };
    const returnBindings=new Map();
    const returnBundle = (rows=bubbles()) => {
        if (!returnToProfilesLabel || !chat.querySelector('.bubbles.scrolled-down') || rows.length<3) return null;
        let index=rows.length-1;
        while(index>=0 && isNotification(rows[index])) index--;
        if (index<2) return null;
        const menu=read(rows[index]);
        if (!menu.incoming || menu.photo || !folded(menu.text).startsWith(menuPrefix)) return null;
        const pairs=[];
        for (let pairIndex=index-2;pairIndex>=0;pairIndex-=2) {
            const pair=incomingPair(rows[pairIndex],rows[pairIndex+1]);
            if (!pair) break;
            pairs.unshift(pair);
        }
        if (!pairs.length) return null;
        const roots=visible(chat,'.reply-keyboard.active');
        if (roots.length!==1 || buttons(roots[0])) return null;
        const controls=buttons(roots[0],[returnToProfilesLabel]);
        if (!controls) return null;
        const signature=keyboardKey(roots[0]),source=sourceKey(menu);
        if (index===rows.length-1) returnBindings.set(source,signature);
        if (returnBindings.get(source)!==signature) return null;
        return {profile:pairs[0].profile,key:JSON.stringify(pairs.map(pair=>pair.key)),
            menu,root:roots[0],pair:controls,keyboardKey:signature};
    };
    let incomingFlow=null, bootstrapAllowed=true;
    const incomingSeen=new Map(), pendingIncoming=new Map();
    const takeIncomingLikes = () => {
        const profiles=[...pendingIncoming.values()];
        pendingIncoming.clear();
        return profiles;
    };
    const captureIncomingLikes = rows => {
        const bundle=returnBundle(rows) || resumeBundle(rows);
        // The current revealed bundle can be restored after a process restart. Older bundles
        // followed by an outgoing return or a feed card never qualify as the active tail.
        if (!incomingFlow && bootstrapAllowed && bundle) {
            incomingFlow={after:Number(bundle.profile.mid)-1,menuMid:Number(bundle.menu.mid),bootstrap:true};
            bootstrapAllowed=false;
        }
        if (!incomingFlow) {
            if (rows.at(-1)?.classList.contains('is-out')) bootstrapAllowed=false;
            return;
        }
        if (bundle) {
            // Web K can load the earlier profiles in this same revealed tail later.
            // Do not move the watermark of a newly initiated reveal or cross a menu boundary.
            if (incomingFlow.bootstrap && incomingFlow.menuMid===Number(bundle.menu.mid))
                incomingFlow.after=Math.min(incomingFlow.after,Number(bundle.profile.mid)-1);
            incomingFlow.menuMid=Number(bundle.menu.mid);
        }
        for (let index=0;index<rows.length-1;index++) {
            if (Number(rows[index].dataset.mid)<=incomingFlow.after) continue;
            const pair=incomingPair(rows[index],rows[index+1]);
            if (!pair || incomingSeen.get(pair.profile.mid)===pair.key) continue;
            incomingSeen.set(pair.profile.mid,pair.key);
            pendingIncoming.set(pair.profile.mid,{message:pair.profile,telegramUrl:pair.url,key:pair.key});
        }
        if (incomingFlow.menuMid && rows.some(el=>Number(el.dataset.mid)>incomingFlow.menuMid
            && el.classList.contains('is-out') && !el.matches('.is-error,.is-outgoing')
            && buttonText(read(el).text)===returnToProfilesLabel)) incomingFlow=null;
    };
    const current = (confirmingResume=false) => {
        if (hasPendingOutgoing() || (incomingFlow && !confirmingResume)) return null;
        const rows = bubbles();
        let index = rows.length - 1;
        const notice = isIncomingLikeNotice(rows[index]) ? read(rows[index--]) : null;
        if (!notice) while (index >= 0 && isNotification(rows[index])) index--;
        const last = rows[index];
        const message = last && read(last);
        if (!message?.incoming || isStop(message.text) || isDailyLimit(message.text)
            || (!message.photo && !isTextProfile(message.text))
            || !chat.querySelector('.bubbles.scrolled-down')) return null;
        const inline = last.querySelector('.reply-markup');
        // Unlike an inline callback, the chat-wide reply keyboard has no visible message id.
        if (!inline && index !== rows.length - 1 && !notice) return null;
        const roots=visible(chat,'.reply-keyboard.active');
        if (notice && !inline && roots.length !== 1) return null;
        const root=inline || roots[0];
        const pair = buttons(root);
        if (!pair) return null;
        const signature=keyboardKey(root);
        // This exact bot notice explicitly refers to the immediately preceding question.
        // Bind both sources and the reply keyboard; ordinary notification tails remain blocked.
        const key=notice ? JSON.stringify([sourceKey(message),sourceKey(notice),signature]) : sourceKey(message);
        if (!notice) bootstrapAllowed=false;
        return {message,key,keyboardKey:signature,pair,inline:!!inline,forceLike:!!notice};
    };
    const navigation = () => {
        if (hasPendingOutgoing() || !chat.querySelector('.bubbles.scrolled-down')) return null;
        const resume=resumeNavigation();
        if (resume) return resume;
        if (incomingFlow) {
            const bundle=returnBundle();
            return bundle && {message:bundle.menu,key:JSON.stringify([bundle.key,sourceKey(bundle.menu),bundle.keyboardKey]),
                keyboardKey:bundle.keyboardKey,label:returnToProfilesLabel,pair:bundle.pair,inline:false,kind:'incoming_likes'};
        }
        if (!navigationLabel && !dismissalLabel && !mainMenuButtonLabel && !returnToProfilesLabel) return null;
        const roots=visible(chat,'.reply-keyboard.active');
        if (roots.length !== 1) return null;
        const root=roots[0];
        if (buttons(root)) return null;
        const rows=bubbles();
        let index=rows.length-1;
        while(index>=0 && isNotification(rows[index])) index--;
        const message=rows[index] && read(rows[index]);
        if (!message?.incoming || (limitProbe && isLimitNotice(message))) return null;
        if (matchKey && folded(message.text).includes(matchKey)) return null;
        if (isTextProfile(message.text)) return null;
        // A fully revealed current bundle belongs to collection, even if another caller
        // has already retired its flow. Generic feed navigation must not bypass that work.
        if (returnBundle(rows)) return null;
        const mainPair = mainMenuButtonLabel && isLimitNotice(message)
            ? buttons(root,[mainMenuButtonLabel]) : null;
        const previous=rows[index-1], previousMessage=previous && read(previous);
        const fromMainMenu=previous?.classList.contains('is-out') && !previous.matches('.is-error,.is-outgoing')
            && buttonText(previousMessage.text)===mainMenuButtonLabel;
        const numberedLabels=[...new Set([returnToProfilesLabel,'1','1. Смотреть анкеты','1. Смотреть анкеты.']
            .filter(Boolean).map(buttonText))];
        const numberedPairs=!message.photo
            && ((fromMainMenu && folded(message.text).startsWith(menuPrefix)) || isLimitNotice(message))
            ? numberedLabels.map(label=>({label,pair:buttons(root,[label])})).filter(item=>item.pair) : [];
        const feed=numberedPairs.length===1 ? numberedPairs[0] : null;
        const feedPair=feed?.pair;
        const dismissPair = dismissalLabel ? buttons(root,[dismissalLabel]) : null;
        const label = feedPair ? feed.label : mainPair ? mainMenuButtonLabel
            : dismissPair ? dismissalLabel : navigationLabel;
        const pair = feedPair || mainPair || dismissPair || (label ? buttons(root,[label]) : null);
        if (!pair) return null;
        if (dismissPair ? (message.photo && !message.text.trim())
            : (!isLimitNotice(message) && message.photo)) return null;
        const signature=keyboardKey(root), source=sourceKey(message);
        if (index===rows.length-1) navigationBindings.set(source,signature);
        if (navigationBindings.get(source)!==signature) return null;
        return {message,key:JSON.stringify([source,signature,label,calendarZone,dayKey(Date.now()),
                feedPair && fromMainMenu ? sourceKey(previousMessage) : null]),
            keyboardKey:signature,label,pair,inline:false,
            probe:!!(feedPair || mainPair || label===navigationLabel)};
    };
    const stopConfirmation = row => {
        if (!isLimitNotice(row)) return null;
        const state=probeState(row);
        if (state !== null) return state === true;
        return navigation()?.probe ? false : null;
    };
    const publicRow = row => ({...row,stop_confirmed:stopConfirmation(row)});
    const takeRows = () => pending.splice(0).map(publicRow);
    let stoppedByPhrase = false, dailyLimitReached = false;
    const attention = () => {
        stoppedByPhrase = false;
        dailyLimitReached = false;
        if (!sameChat()) return 'chat';
        capture();
        const dialogs = visible(document, '[role="dialog"],.popup:not(.hiding),iframe[src*="captcha" i]');
        const alerts = visible(document, '[role="alert"],.toast');
        const last = bubbles().filter(el => el.classList.contains('is-in')).at(-1);
        const lastMessage=last && read(last);
        const incoming=lastMessage?.text || '';
        const stopRows=[...(lastMessage ? [lastMessage] : []),...pending.filter(row=>row.incoming)];
        const stopNotices=[...dialogs,...alerts].map(el=>el.innerText);
        if (stopRows.some(row=>probeState(row)==='unknown')) return 'limit-time';
        const blocking = row => {
            const confirmed=stopConfirmation(row);
            return confirmed===null ? !(isOldStop(row) || isOldDailyLimit(row)) : confirmed;
        };
        if (stopRows.some(row=>isStop(row.text) && blocking(row)) || stopNotices.some(isStop)) {
            stoppedByPhrase = true;
            return 'limit';
        }
        if (stopRows.some(row=>isDailyLimit(row.text) && blocking(row)) || stopNotices.some(isDailyLimit)) {
            dailyLimitReached = true;
            return 'limit';
        }
        const notice = [isTextProfile(incoming) || (lastMessage && isLimitNotice(lastMessage)) ? '' : incoming,
                        ...pending.filter(row => row.incoming && !row.photo && !isTextProfile(row.text)
                            && !isLimitNotice(row)).map(row => row.text),
                        ...[...dialogs,...alerts].map(el => el.innerText)].join('\n');
        if (/flood[_ ]wait|too many (?:requests|attempts)|rate limit|слишком много (?:запросов|попыток)|лимит (?:лайков|запросов)|превышен лимит/iu.test(notice)) return 'limit';
        if (dialogs.length || /captcha|капч[ауи]|проверка безопасности|подтвердите,? что вы (?:человек|не робот)|verify (?:that )?you(?: are|'re) (?:a )?human/iu.test(notice)) return 'manual';
        return null;
    };
    const seen = new Map(), pending = [];
    let high = 0;
    function capture(initial = false) {
        if (!sameChat()) return;
        const rows = bubbles(), previousHigh = high;
        for (const el of rows) {
            const row = read(el), prev = seen.get(row.mid);
            const key = JSON.stringify([row.text,row.photo,row.incoming,row.sent_at,row.media,row.links]);
            if (row.incoming && !initial && prev !== key && (prev !== undefined || Number(row.mid) > previousHigh)) pending.push(row);
            seen.set(row.mid, key);
            high = Math.max(high, Number(row.mid));
        }
        captureIncomingLikes(rows);
    }
    capture(true);
    const observer = new MutationObserver(() => capture());
    observer.observe(chat, {subtree:true, childList:true, characterData:true, attributes:true, attributeFilter:['class','data-mid','href','src']});
    return {
        attention,
        stoppedByPhrase: () => stoppedByPhrase,
        dailyLimitReached: () => dailyLimitReached,
        validIncomingLike({mid,key}) {
            if (!sameChat()) return false;
            capture();
            if (!incomingFlow) return false;
            const rows=bubbles(),index=rows.findIndex(el=>el.dataset.mid===mid);
            return index>=0 && incomingPair(rows[index],rows[index+1])?.key===key;
        },
        inspection() {
            const status=attention();
            if (status==='chat') return status;
            if (visible(document,'[role="dialog"],.popup:not(.hiding),iframe[src*="captcha" i]').length) return 'manual';
            return status==='manual' ? status : null;
        },
        poll() {
            capture();
            const prompt=navigation(), card=prompt ? null : current();
            return {rows: takeRows(),
                card: card && {message:card.message,key:card.key,keyboardKey:card.keyboardKey,forceLike:card.forceLike},
                incomingLikePending:!!incomingFlow || !!card?.forceLike || prompt?.kind==='incoming_likes',
                incomingLikes:takeIncomingLikes(),
                continuation:prompt && {message:prompt.message,key:prompt.key,keyboardKey:prompt.keyboardKey,label:prompt.label,kind:prompt.kind}};
        },
        prepare({kind, key, keyboardKey:expectedKeyboard, index}) {
            const advancing=kind==='continuation';
            const candidate=() => advancing ? navigation() : current();
            const card = candidate();
            if (attention() || card?.key !== key || card.keyboardKey !== expectedKeyboard) return null;
            if (!advancing && card.forceLike && index !== 0) return null;
            const button = card.pair[index], before = high;
            const receiptLabel=advancing ? card.label : labels[index];
            const textReceipt=(advancing && !card.resume) || !card.inline;
            // Playwright may wait for the button to be actionable. A reply keyboard can survive
            // a card replacement in that window, so check identity again at event dispatch.
            let sent = false, blocked = false;
            function guard(event) {
                if (!event.composedPath().includes(button)) return;
                document.removeEventListener('click', guard, true);
                const active = candidate();
                if (attention() || active?.key !== key || active.keyboardKey !== expectedKeyboard
                    || active.pair[index] !== button) {
                    blocked = true;
                    event.preventDefault();
                    event.stopImmediatePropagation();
                } else {
                    sent = true;
                    if (advancing && card.probe) limitProbe={at:Date.now(),after:high};
                    bootstrapAllowed=false;
                    if (!advancing && card.forceLike) incomingFlow={after:before,menuMid:null};
                }
            }
            document.addEventListener('click', guard, true);
            return {button, cancel: () => document.removeEventListener('click', guard, true), confirmed() {
                if (blocked) return {confirmed:false,blocked:true};
                if (!sent || !sameChat()) return {confirmed:false};
                const status = attention();
                const rows = bubbles(), active = current(advancing && card.resume);
                const outgoing = rows.some(el => Number(el.dataset.mid) > before && el.classList.contains('is-out')
                    && !el.matches('.is-error,.is-outgoing') && buttonText(read(el).text) === buttonText(receiptLabel));
                // An acknowledged final reply still counts when the bot simultaneously
                // announces the daily limit. The next poll reports that limit.
                if ((outgoing && (!status || status === 'limit' || status === 'limit-time'))
                    || (advancing && card.probe && status === 'limit'
                        && rows.some(el=>probeState(read(el))===true))) {
                    if (advancing && card.resume) incomingFlow=null;
                    return {confirmed:true,status,stoppedByPhrase,dailyLimitReached,rows:status?.startsWith('limit') ? takeRows() : [],
                        incomingLikes:status?.startsWith('limit') ? takeIncomingLikes() : []};
                }
                if (status || textReceipt) return {confirmed:false};
                const next = active && active.key !== key && (!card.resume || Number(active.message.mid)>before);
                const original = rows.find(el => el.dataset.mid === card.message.mid);
                const removed = card.inline && original && !original.querySelector('.reply-markup');
                const confirmed=!!(next || removed);
                if (confirmed && advancing && card.resume) incomingFlow=null;
                return {confirmed};
            }};
        }
    };
}"""


class TelegramAdapter:
    receipt_timeout = 8.0

    def __init__(self, page: Page, like_label: str, dislike_label: str, match_phrase: str = "",
                 *, stop_phrase: str = "", timezone_name: str = "Europe/Moscow",
                 view_label: str = TG_VIEW_LABEL, is_premium: bool = False,
                 dismiss_label: str = TG_DISMISS_LABEL,
                 incoming_like_phrase: str = TG_INCOMING_LIKE_PHRASE,
                 return_label: str = TG_RETURN_LABEL, output_dir: Path | None = None,
                 daily_limit_phrase: str = TG_DAILY_LIMIT_PHRASE,
                 main_menu_label: str = TG_MAIN_MENU_LABEL,
                 resume_label: str = TG_RESUME_LABEL):
        if type(is_premium) is not bool:
            raise ValueError("Параметр is_premium должен быть логическим значением.")
        self.page = page
        self.is_premium = is_premium
        self.labels = [like_label, dislike_label]
        self.match_phrase = match_phrase
        self.stop_phrase = stop_phrase
        self.timezone_name = timezone_name
        self.view_label = view_label
        self.dismiss_label = dismiss_label
        self.incoming_like_phrase = incoming_like_phrase
        self.return_label = return_label
        self.daily_limit_phrase = daily_limit_phrase
        self.main_menu_label = main_menu_label
        self.resume_label = resume_label
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self._observer = None
        self._peer = ""
        self._route = ""
        self._attempted: set[str] = set()
        self._candidate: tuple[str, str, str] | None = None
        self._continuation: tuple[str, str, str, str] | None = None
        self._deferred_limit: RateLimited | _LimitTimeMissing | None = None
        self._incoming_profiles: dict[str, IncomingLikeProfile] = {}
        self._profile_sources: dict[str, dict] = {}

    async def login(self) -> None:
        try:
            await self.page.goto(WEB, wait_until="domcontentloaded")
            await wait_with_qr(
                self.page,
                self.page.locator(
                    "#column-left .chatlist-container:visible, #column-left .chatlist:visible, "
                    "#column-left .chatlist-chat:visible, #column-left .sidebar-header:visible"
                ).first.wait_for(timeout=300_000),
                platform="telegram", qr_selectors=_LOGIN_QR_SELECTORS,
                qr_button_names=_LOGIN_QR_BUTTON_NAMES,
            )
        except BrowserError as exc:
            raise AdapterError("Telegram не подтвердил вход за отведённое время. Завершите вход в браузере.") from exc

    async def open_chat(self, link: str) -> None:
        target = chat_url(link)
        route = urlsplit(target).fragment
        try:
            # A fresh document prevents an old chat left in a neighbouring tab of the SPA
            # from being observed while a username is resolving.
            await self.page.goto("about:blank")
            await self.page.goto(target, wait_until="domcontentloaded")
            ready = await self.page.wait_for_function(r"""route => {
                const chat = document.querySelector('.chat.active');
                if (!chat || !chat.querySelector('.bubbles')) return false;
                const bubble = chat.querySelector('.bubbles-inner:not(.bubbles-remover) .bubble[data-peer-id][data-mid]');
                const peer = chat.querySelector('.chat-info .peer-title[data-peer-id]')?.dataset.peerId || bubble?.dataset.peerId;
                if (!peer || (!route.startsWith('@') && route !== peer)) return false;
                if (![route.toLowerCase(), peer].includes(location.hash.slice(1).toLowerCase())) return false;
                const control = [...chat.querySelectorAll('.chat-input-control-button')].some(el => el.getClientRects().length);
                return bubble || control ? peer : false;
            }""", arg=route, timeout=45_000)
            self._peer = await ready.json_value()
            self._route = f"#{route}"
            self._observer = await self.page.evaluate_handle(
                _OBSERVE_CHAT, {"peer": self._peer, "route": f"#{route}", "labels": self.labels,
                                "matchPhrase": self.match_phrase, "stopPhrase": self.stop_phrase,
                                "timezoneName":self.timezone_name,"viewLabel":self.view_label,
                                "dismissLabel":self.dismiss_label,"incomingLikePhrase":self.incoming_like_phrase,
                                "returnLabel":self.return_label,"dailyLimitPhrase":self.daily_limit_phrase,
                                "mainMenuLabel":self.main_menu_label,"resumeLabel":self.resume_label},
            )
            self._attempted.clear()
            self._candidate = None
            self._continuation = None
            self._deferred_limit = None
            self._incoming_profiles.clear()
            self._profile_sources.clear()
        except BrowserError as exc:
            raise AdapterError("Не удалось открыть историю выбранного чата Telegram.") from exc

    async def _collect_profiles(self, rows: list[dict], *, capture_photos: bool = True) -> tuple[IncomingLikeProfile, ...]:
        previous = self._incoming_profiles.copy()
        for row in rows:
            message = row["message"]
            profile_id = f"{self._peer}:{message['mid']}"
            old = self._incoming_profiles.get(profile_id)
            self._incoming_profiles[profile_id] = IncomingLikeProfile(
                profile_id, message["text"], row["telegramUrl"], old.photo_paths if old else (),
            )
            self._profile_sources[profile_id] = row
        if capture_photos:
            for profile_id, row in self._profile_sources.items():
                profile = self._incoming_profiles[profile_id]
                if profile.photo_paths or row.get("captured"):
                    continue
                try:
                    paths = await capture_profile_photos(
                        self.page, self._peer, self._route, row["message"]["mid"], self.output_dir,
                        expected_text=row["message"]["text"], expected_timestamp=row["message"]["sent_at"],
                    )
                    valid = await self._observer.evaluate(
                        "(observer,args)=>observer.validIncomingLike(args)",
                        {"mid":row["message"]["mid"],"key":row["key"]},
                    )
                    if not valid:
                        raise AdapterError("Источник анкеты или контакта входящего лайка изменился.")
                except (AdapterError, BrowserError) as exc:
                    raise AdapterError(
                        str(exc) if isinstance(exc, AdapterError) else "Не удалось сохранить фото входящего лайка.",
                        incoming_likes=tuple(self._incoming_profiles.values()),
                    ) from exc
                self._incoming_profiles[profile_id] = IncomingLikeProfile(
                    profile.id, profile.text, profile.telegram_url, tuple(paths),
                )
                # A text-only profile and an explicitly disabled output directory need no retry.
                if paths or not row["message"]["photo"] or self.output_dir is None:
                    self._profile_sources[profile_id] = {**row, "captured": True}
        return tuple(profile for key, profile in self._incoming_profiles.items() if previous.get(key) != profile)

    def _limit_error(self, stopped_by_phrase: bool, messages: tuple[Message, ...],
                     *, daily_limit_reached: bool = False) -> RateLimited:
        detail = (f"Бот сообщил о дневном лимите «{self.daily_limit_phrase}». Сеанс остановлен."
                  if daily_limit_reached else
                  f"Получена фраза остановки «{self.stop_phrase}». Сеанс остановлен."
                  if stopped_by_phrase else
                  "Telegram или бот сообщил об ограничении. Сеанс остановлен.")
        return RateLimited(detail, messages=messages,incoming_likes=tuple(self._incoming_profiles.values()))

    def _time_error(self, messages: tuple[Message, ...]) -> _LimitTimeMissing:
        return _LimitTimeMissing(
            "Не удалось определить время нового сообщения о лимите Telegram после перехода к анкетам.",
            messages=messages,incoming_likes=tuple(self._incoming_profiles.values()))

    async def _check(self, *, inspection: bool = False) -> None:
        if self._observer is None:
            raise AdapterError("Чат Telegram не открыт.")
        deferred = self._deferred_limit if not inspection else None
        try:
            data = await self._observer.evaluate("""(o,args) => {
                const status = args.inspection ? o.inspection() : o.attention();
                const batch=!args.inspection && status!=='chat' && (status || args.drain) ? o.poll() : null;
                return {status, stoppedByPhrase:o.stoppedByPhrase(),dailyLimitReached:o.dailyLimitReached(),
                        rows:batch?.rows || [],incomingLikes:batch?.incomingLikes || []};
            }""", {"inspection":inspection,"drain":deferred is not None})
        except BrowserError:
            if deferred is not None:
                self._deferred_limit = None
                raise deferred
            raise
        status = data["status"]
        if not inspection:
            await self._collect_profiles(data.get("incomingLikes",[]),capture_photos=False)
        messages = tuple(self._message(row) for row in data["rows"])
        if deferred is not None:
            self._deferred_limit = None
            raise type(deferred)(str(deferred),messages=deferred.messages+messages,
                                 incoming_likes=tuple(self._incoming_profiles.values()) or deferred.incoming_likes)
        if status == "limit":
            raise self._limit_error(data["stoppedByPhrase"],messages,daily_limit_reached=data["dailyLimitReached"])
        if status == "limit-time":
            raise self._time_error(messages)
        if status == "manual":
            raise ManualCheckRequired("Проверьте открытое окно или сообщение Telegram вручную.", messages=messages,
                                      incoming_likes=tuple(self._incoming_profiles.values()))
        if status == "chat":
            raise AdapterError("Выбранный чат Telegram был закрыт или изменён.",
                               incoming_likes=tuple(self._incoming_profiles.values()))

    async def confirm_manual_check(self) -> None:
        try:
            await self._check()
        except BrowserError as exc:
            raise AdapterError("Окно Telegram было закрыто или перезагружено.",
                               incoming_likes=tuple(self._incoming_profiles.values())) from exc

    def _message(self, row: dict) -> Message:
        sent_at = None
        if type(raw_time := row.get("sent_at")) in (int,float) and raw_time > 0:
            try:
                sent_at = datetime.fromtimestamp(raw_time/1000,timezone.utc)
            except (ValueError,OverflowError,OSError):
                pass
        return Message(f"{self._peer}:{row['mid']}", row["text"], has_photo=row["photo"],
                       incoming=row["incoming"],sent_at=sent_at,stop_confirmed=row.get("stop_confirmed"))

    def _require_supported_mode(self) -> None:
        if self.is_premium:
            raise AdapterError("Автоматические действия Telegram при is_premium=True пока не реализованы.")

    async def poll(self) -> Batch:
        self._require_supported_mode()
        try:
            await self._check()
            data = await self._observer.evaluate("o => o.poll()")
        except BrowserError as exc:
            raise AdapterError("Не удалось прочитать выбранный чат Telegram.",
                               incoming_likes=tuple(self._incoming_profiles.values())) from exc
        messages = tuple(self._message(row) for row in data["rows"])
        try:
            profiles = await self._collect_profiles(data.get("incomingLikes",[]))
        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            # The browser event buffer has already been drained. Preserve this observation
            # on the original interrupt so the final report survives a cancelled photo wait.
            exc.messages = messages + tuple(getattr(exc,"messages",()))
            exc.incoming_likes = tuple(self._incoming_profiles.values()) + tuple(getattr(exc,"incoming_likes",()))
            raise
        except AdapterError as exc:
            raise AdapterError(str(exc),messages=messages+exc.messages,incoming_likes=exc.incoming_likes) from exc
        self._candidate = None
        self._continuation = None
        card = None
        if current := data["card"]:
            msg = self._message(current["message"])
            version = hashlib.sha256(current["key"].encode()).hexdigest()
            card_id = f"{msg.id}:{version}"
            if card_id not in self._attempted:
                self._candidate = (card_id, current["key"],current["keyboardKey"])
                card = Message(card_id, msg.text, has_photo=msg.has_photo, actionable=True,sent_at=msg.sent_at,
                               force_like=current.get("forceLike",False))
        continuation = None
        if prompt := data.get("continuation"):
            version = hashlib.sha256(prompt["key"].encode()).hexdigest()
            prompt_id = f"{self._peer}:{prompt['message']['mid']}:continue:{version}"
            if prompt_id not in self._attempted:
                self._continuation = (prompt_id,prompt["key"],prompt["keyboardKey"],prompt["label"])
                continuation = Continuation(prompt_id,prompt["label"],prompt.get("kind") or "profiles")
        return Batch(messages, card,continuation,incoming_likes=profiles,
                     incoming_like_pending=data.get("incomingLikePending",False))

    async def inspect_buttons(self) -> tuple[ButtonInfo, ...]:
        await self._check(inspection=True)
        rows = await self.page.locator(
            ".chat.active .reply-markup .reply-markup-button, "
            ".chat.active .reply-keyboard.active .reply-markup-button"
        ).evaluate_all(r"""elements => elements.filter(el => el.getClientRects().length &&
            getComputedStyle(el).visibility !== 'hidden').map(el => {
                const copy = (el.querySelector('.reply-markup-button-text') || el).cloneNode(true);
                copy.querySelectorAll('img[alt]').forEach(img => img.replaceWith(img.alt));
                return {label:copy.textContent.replace(/\s+/gu,' ').trim(),
                    kind:el.closest('.reply-keyboard') ? 'reply' : 'inline',
                    disabled:el.matches('[disabled],[aria-disabled="true"],.is-disabled')};
            })""")
        return tuple(ButtonInfo(**row) for row in rows)

    async def advance(self, continuation_id: str, label: str) -> None:
        self._require_supported_mode()
        prompt=self._continuation
        if not prompt or prompt[0] != continuation_id or prompt[3] != label or continuation_id in self._attempted:
            raise AdapterError("В выбранном диалоге Telegram нет подтверждённого перехода бота.",
                               incoming_likes=tuple(self._incoming_profiles.values()))
        await self._perform_action(continuation_id,{"kind":"continuation","key":prompt[1],
                                  "keyboardKey":prompt[2],"index":0})

    async def react(self, message_id: str, reaction: Reaction) -> None:
        self._require_supported_mode()
        if not self._candidate or self._candidate[0] != message_id or message_id in self._attempted:
            raise AdapterError("Анкета Telegram изменилась или реакция уже отправлялась.",
                               incoming_likes=tuple(self._incoming_profiles.values()))
        await self._perform_action(message_id,{"key":self._candidate[1],"keyboardKey":self._candidate[2],
                                  "index":0 if reaction is Reaction.LIKE else 1})

    async def _perform_action(self, action_id: str, options: dict) -> None:
        try:
            await self._check()
            action = await self._observer.evaluate_handle(
                "(o, args) => o.prepare(args)",options,
            )
            button_handle = await action.evaluate_handle("a => a?.button || null")
            button = button_handle.as_element()
            if button is None:
                await self._check()
                await button_handle.dispose()
                await action.dispose()
                raise ActionNotSent("Анкета или кнопки Telegram изменились до нажатия.",
                                   incoming_likes=tuple(self._incoming_profiles.values()))
        except BrowserError as exc:
            raise AdapterError("Не удалось проверить кнопку Telegram.",
                               incoming_likes=tuple(self._incoming_profiles.values())) from exc
        self._attempted.add(action_id)
        self._candidate = None
        self._continuation = None
        try:
            await button.click(timeout=3500)
            deadline = asyncio.get_running_loop().time() + self.receipt_timeout
            while True:
                receipt=await action.evaluate("a => a.confirmed()")
                if receipt.get("blocked"):
                    self._attempted.discard(action_id)
                    raise ActionNotSent("Отправка Telegram заблокирована: содержимое чата изменилось.",
                                        incoming_likes=tuple(self._incoming_profiles.values()))
                if receipt["confirmed"]:
                    if receipt.get("status") in {"limit", "limit-time"}:
                        await self._collect_profiles(receipt.get("incomingLikes",[]),capture_photos=False)
                        rows=tuple(self._message(row) for row in receipt["rows"])
                        self._deferred_limit=(self._time_error(rows) if receipt["status"] == "limit-time" else
                            self._limit_error(receipt["stoppedByPhrase"],rows,
                                              daily_limit_reached=receipt.get("dailyLimitReached",False)))
                    return
                await self._check()
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.1)
        except ActionNotSent:
            raise
        except _LimitTimeMissing as exc:
            # Navigation does not change a reaction counter. Stop with the exact
            # timestamp diagnostic instead of claiming a confirmed daily limit.
            if options.get("kind") == "continuation":
                raise
            raise ActionUncertain(f"Подтверждение реакции Telegram не получено. {exc}",
                                  messages=exc.messages,incoming_likes=tuple(self._incoming_profiles.values())) from exc
        except (BrowserError, AdapterError) as exc:
            messages = exc.messages if isinstance(exc, AdapterError) else ()
            raise ActionUncertain("После нажатия Telegram не подтвердил реакцию. Повтор отключён.",
                                  messages=messages,incoming_likes=tuple(self._incoming_profiles.values())) from exc
        finally:
            try:
                await action.evaluate("a => a.cancel()")
                await button_handle.dispose()
                await action.dispose()
            except BrowserError:
                pass
        raise ActionUncertain("Не получено подтверждение реакции от чата Telegram.",
                              incoming_likes=tuple(self._incoming_profiles.values()))
