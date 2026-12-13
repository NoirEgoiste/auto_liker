"""Save already displayed, source-bound Telegram photos for the local report."""

import asyncio
import base64
import hashlib
import os
from pathlib import Path
import re

from playwright.async_api import Error as BrowserError, Page, TimeoutError as BrowserTimeout

from auto_liker.domain import AdapterError


_SOURCE = r"""args => {
    const shown=el=>!!el.getClientRects().length && getComputedStyle(el).visibility!=='hidden';
    const chats=[...document.querySelectorAll('.chat.active')].filter(shown);
    const chat=chats[0];
    if(location.origin!=='https://web.telegram.org' || location.pathname!=='/k/'
        || ![args.route.toLowerCase(),'#'+args.peer].includes(location.hash.toLowerCase())
        || chats.length!==1 || chat.querySelector('.chat-info .peer-title[data-peer-id]')?.dataset.peerId!==args.peer)
        return {state:'changed'};
    const source=[...chat.querySelectorAll('.bubbles-inner:not(.bubbles-remover) .bubble[data-mid][data-peer-id]')]
        .find(el=>el.dataset.mid===args.mid && el.dataset.peerId===args.peer && el.classList.contains('is-in'));
    if(!source) return {state:'changed'};
    const copy=source.querySelector('.message')?.cloneNode(true);
    copy?.querySelectorAll('.time,.clearfix,.reactions,.reply,.attachment,.reply-markup,.spoiler-overlay').forEach(el=>el.remove());
    copy?.querySelectorAll('img[alt]').forEach(el=>el.replaceWith(el.alt));
    copy?.querySelectorAll('br').forEach(el=>el.replaceWith(' '));
    const caption=(copy?.textContent || '').replace(/\s+/gu,' ').trim();
    const timestamp=/^[1-9]\d*$/u.test(source.dataset.timestamp || '') ? Number(source.dataset.timestamp)*1000 : null;
    if((typeof args.expected_text==='string' && caption!==args.expected_text)
        || (typeof args.expected_timestamp==='number' && timestamp!==args.expected_timestamp))
        return {state:'changed'};
    if(!source.classList.contains('photo')) return {state:'empty'};
    const images=[...source.querySelectorAll('.attachment img.media-photo')];
    const urls=[...new Set(images.map(img=>img.currentSrc || img.src).filter(Boolean))];
    if(urls.some(url=>!url.startsWith('blob:') || new URL(url).origin!==location.origin))
        return {state:'unsupported'};
    if(!images.length || !urls.length || images.some(img=>!img.complete || img.naturalWidth<=0)) {
        source.scrollIntoView({block:'nearest'});
        return {state:'loading'};
    }
    return {state:'ready',urls,signature:JSON.stringify([timestamp,caption,urls])};
}"""

_FETCH = r"""async args => {
    const read=(""" + _SOURCE + r""");
    const initial=read(args);
    if(initial.state!=='ready') return initial;
    const photos=[];
    for(const url of initial.urls) {
        const response=await fetch(url);
        const blob=await response.blob();
        if(!response.ok || !['image/jpeg','image/png','image/webp'].includes(blob.type)
            || blob.size<=0 || blob.size>16*1024*1024) return {state:'unsupported'};
        const bytes=new Uint8Array(await blob.arrayBuffer());
        let binary='';
        for(let index=0;index<bytes.length;index+=32768)
            binary+=String.fromCharCode(...bytes.subarray(index,index+32768));
        photos.push({mime:blob.type,data:btoa(binary)});
    }
    const current=read(args);
    if(current.state!=='ready' || current.signature!==initial.signature) return {state:'changed'};
    document.querySelector('.chat.active .bubbles-inner:not(.bubbles-remover)')?.lastElementChild
        ?.scrollIntoView({block:'end',inline:'nearest'});
    return {state:'ready',photos};
}"""


async def capture_profile_photos(
    page: Page, peer: str, route: str, message_id: str, output_dir: Path | None,
    *, expected_text: str | None = None, expected_timestamp: float | None = None,
) -> tuple[str, ...]:
    if output_dir is None:
        return ()
    if not re.fullmatch(r"-?[1-9]\d*", peer) or not re.fullmatch(r"[1-9]\d*", message_id):
        raise AdapterError("Некорректный источник фото входящей симпатии.")
    args = {"peer": peer, "route": route, "mid": message_id,
            "expected_text": expected_text, "expected_timestamp": expected_timestamp}
    try:
        await page.wait_for_function(
            "args => (" + _SOURCE + ")(args).state !== 'loading'", arg=args, timeout=5000,
        )
        data = await asyncio.wait_for(page.evaluate(_FETCH, args), timeout=10)
    except (BrowserError, BrowserTimeout, asyncio.TimeoutError) as exc:
        raise AdapterError("Не удалось загрузить фото входящей симпатии.") from exc
    if data["state"] == "empty":
        return ()
    if data["state"] == "changed":
        raise AdapterError("Чат или источник фото входящей симпатии изменился.")
    if data["state"] != "ready":
        raise AdapterError("Фото входящей симпатии недоступно в поддерживаемом формате.")
    photos = []
    for photo in data["photos"]:
        try:
            raw = base64.b64decode(photo["data"], validate=True)
        except (ValueError, TypeError) as exc:
            raise AdapterError("Не удалось прочитать фото входящей симпатии.") from exc
        mime = photo["mime"]
        valid = ((mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"))
                 or (mime == "image/jpeg" and raw.startswith(b"\xff\xd8\xff"))
                 or (mime == "image/webp" and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"))
        if not valid:
            raise AdapterError("Содержимое фото входящей симпатии не распознано.")
        suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[mime]
        digest = hashlib.sha256(peer.encode() + b":" + message_id.encode() + b":" + raw).hexdigest()
        photos.append((digest + suffix, raw))
    directory = Path(output_dir).resolve()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = []
        for filename, raw in photos:
            path = directory / filename
            if not path.exists():
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(raw)
            result.append(str(path))
    except OSError as exc:
        raise AdapterError("Не удалось сохранить фото входящей симпатии.") from exc
    return tuple(dict.fromkeys(result))
