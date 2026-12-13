"""Read the selected VK conversation from its confirmed client message state."""

from .profiles import TEXT_PROFILE_MATCHER

WATCH_MODERN = r"""({peer, labels, phrase, continueLabel, stopPhrase, timezoneName, restartLabel}) => {
    const isTextProfile = (""" + TEXT_PROFILE_MATCHER + r""");
    const shown = el => !!el && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const labelKey = value => String(value || '').normalize('NFKC').replace(/[\uFE0E\uFE0F]/gu,'').replace(/\s+/gu,' ').trim();
    const folded = value => String(value || '').normalize('NFKC').toLowerCase().replace(/\s+/gu,' ').trim();
    const matchKey = folded(phrase);
    const stopKey = folded(stopPhrase);
    const isStop = text => !!stopKey && folded(text).includes(stopKey);
    const continuationLabel = labelKey(continueLabel);
    const restartButtonLabel = labelKey(restartLabel);
    const calendarZone = timezoneName || 'Europe/Moscow';
    const calendar = new Intl.DateTimeFormat('en-CA', {
        timeZone:calendarZone, year:'numeric', month:'2-digit', day:'2-digit'
    });
    const dayKey = value => {
        const parts = Object.fromEntries(calendar.formatToParts(new Date(value)).map(part=>[part.type,part.value]));
        return `${parts.year}-${parts.month}-${parts.day}`;
    };
    const serverTime = value => typeof value === 'number' && Number.isFinite(value) && value > 0
        && Number.isFinite(new Date(value).getTime()) ? value : null;
    const isOldStop = row => isStop(row.text) && row.sent_at !== null && row.sent_at <= Date.now()
        && dayKey(row.sent_at) < dayKey(Date.now());
    // A restart is a single availability probe. Only a new server message after
    // the actual activation can confirm its limit, allowing minute-rounded time.
    let restartProbe = null, suppressedStopHigh = 0;
    const stopConfirmation = row => {
        if (!row.incoming || !isStop(row.text)) return null;
        if (Number(row.id) <= suppressedStopHigh) return false;
        if (restartProbe) {
            if (Number(row.id) <= restartProbe.high) return false;
            return row.sent_at === null ? false : row.sent_at >= restartProbe.startedAt - 60000;
        }
        return isOldStop(row) ? false : null;
    };
    const unknownStopTime = row => restartProbe && row.incoming && isStop(row.text)
        && Number(row.id)>restartProbe.high && row.sent_at === null;
    const blockingStop = row => row.incoming && isStop(row.text) && stopConfirmation(row) !== false;
    const restrictionOf = row => unknownStopTime(row) ? 'unknown_time'
        : row.incoming && isStop(row.text) ? (blockingStop(row) ? 'limit' : '') : row.restriction;
    const hasRestartOption = text => /(?:^|\n)\s*1[.)]\s*смотреть\s+анкеты(?:[.!]|\s|$)/iu.test(text);
    const selectedPeer = Number(peer);
    const seen = new Map(), pending = [], keyboardBindings = new Map();
    let store = null, unsubscribe = null, initialized = false, high = 0, disposed = false;
    let capturing = false, interval = null;

    const classify = text => {
        if (isStop(text)) return 'limit';
        if (/слишком много (?:запросов|сообщений|действий|попыток)|попробуйте (?:позже|позднее)|лимит (?:лайков|сообщений|действий) (?:исчерпан|достигнут)|too many (?:requests|messages)|flood[_ ](?:control|wait)/iu.test(text)) return 'limit';
        if (/captcha|капч[ау]|проверка безопасности|подтвердите,? что (?:вы|ты)|докажите,? что (?:вы|ты)|не робот|пройдите проверку|security check|verify (?:you are|that you)/iu.test(text)) return 'manual';
        return '';
    };
    const empty = state => ({state, rows:[], card:null});
    function scopeView() {
        const url = new URL(location.href);
        const route = url.pathname.match(/^\/mail\/convo\/(-\d+)\/?$/)?.[1]
            || (url.pathname === '/mail' ? url.searchParams.get('peer') : null);
        const scopes = [...document.querySelectorAll('.ConvoMain')].filter(shown);
        const scope = scopes[0];
        const header = scope?.querySelector('a.ConvoHeader__info[href]');
        const headerPeer = header && new URL(header.href).pathname.match(/^\/mail\/convo\/(-\d+)\/?$/)?.[1];
        if (url.protocol !== 'https:' || !['m.vk.ru','m.vk.com'].includes(url.hostname)
            || route !== peer || scopes.length !== 1 || headerPeer !== peer) return null;
        return scope;
    }
    function selectedConversation(candidate) {
        const state = candidate.getState();
        if (!state || typeof state.then === 'function' || typeof state.convos?.get !== 'function') return null;
        const conversation = state.convos.get(selectedPeer) || state.convos.get(peer);
        return Number(conversation?.peerId) === selectedPeer
            && Array.isArray(conversation?.history?.confirmed) && Array.isArray(conversation.history.pending)
            ? conversation : null;
    }
    function findStore(scope) {
        const node = scope.querySelector('.ConvoHistory__messageBlock') || scope;
        const key = Object.keys(node).find(name => name.startsWith('__reactFiber$'));
        let fiber = node[key];
        const tried = new Set();
        for (let depth = 0; fiber && depth < 200; fiber = fiber.return, depth++) {
            for (const context of [fiber.memoizedProps?.value, fiber.pendingProps?.value, fiber.memoizedState?.value]) {
                for (const candidate of [context, context?.store]) {
                    if (!candidate || tried.has(candidate) || typeof candidate.getState !== 'function'
                        || typeof candidate.subscribe !== 'function') continue;
                    tried.add(candidate);
                    try {
                        if (selectedConversation(candidate)) return candidate;
                    } catch (_) { /* Another React context may expose an unrelated store. */ }
                }
            }
        }
        return null;
    }
    function propsValues(element) {
        const key = Object.keys(element).find(name => name.startsWith('__reactProps$'));
        const visited = new Set(), values = [];
        const search = (value, depth) => {
            if (!value || typeof value !== 'object' || depth > 10 || visited.has(value) || values.length > 250) return;
            visited.add(value);
            if (Array.isArray(value)) {
                for (const item of value) search(item,depth+1);
                return;
            }
            values.push(value);
            search(value.props,depth+1);
            search(value.children,depth+1);
        };
        search(element[key],0);
        return values;
    }
    function messageFromProps(element) {
        return propsValues(element).map(value=>value.message).find(message=>Number(message?.peerId)===selectedPeer);
    }
    function textOf(message) {
        return message.chunks.map(chunk => chunk.kind === 'LineBreak' ? '\n'
            : typeof chunk.text === 'string' ? chunk.text : '').join('');
    }
    function photoKeys(message) {
        const photos = message.attaches?.photos;
        if (photos === undefined) return [];
        if (!Array.isArray(photos)) return null;
        const keys = [];
        for (const photo of photos) {
            if (!Number.isSafeInteger(Number(photo.ownerId)) || !Number.isSafeInteger(Number(photo.id))
                || !Number(photo.id)) return null;
            keys.push([photo.ownerId,photo.id,photo.position ?? 0]);
        }
        return keys;
    }
    function rowOf(message) {
        if (message.kind !== 'Normal') return null;
        const cmid = Number(message.cmid);
        if (Number(message.peerId) !== selectedPeer || !Number.isSafeInteger(cmid) || cmid <= 0
            || typeof message.isOut !== 'boolean' || !Array.isArray(message.chunks)) return false;
        if (message.chunks.some(chunk => chunk.kind !== 'LineBreak' && typeof chunk.text !== 'string')) return false;
        const photos = photoKeys(message);
        if (!photos) return false;
        const text = textOf(message);
        const sentAt = serverTime(message.sentAt);
        const oldStop = isOldStop({text,sent_at:sentAt});
        return {id:String(cmid), text, has_photo:photos.length > 0, incoming:!message.isOut,
            actionable:false, pending:false, sent_at:sentAt,
            key:JSON.stringify([cmid,text,photos,message.updatedAt ?? null,sentAt]),
            restriction:!message.isOut && !oldStop && (isStop(text) || (!photos.length && !isTextProfile(text)))
                ? classify(text) : '', model:message};
    }
    const publicRow = row => ({id:row.id,text:row.text,has_photo:row.has_photo,incoming:row.incoming,
        actionable:row.actionable,pending:false,key:row.key,restriction:row.restriction,sent_at:row.sent_at,
        stop_confirmed:stopConfirmation(row)});
    const keyboardKey = keyboard => JSON.stringify([keyboard.kind,keyboard.authorId,keyboard.oneTime,
        keyboard.buttons.map(line => line.map(button => [button.type,button.label,button.payload]))]);
    const buttonKey = button => JSON.stringify([button.type,button.label,button.payload]);
    function keyboardButtons(root, keyboard, row, inline, requestedLabels = labels) {
        if (!root || !shown(root) || Number(keyboard?.authorId) !== selectedPeer
            || !Array.isArray(keyboard.buttons) || !requestedLabels.length
            || requestedLabels.some(label => !labelKey(label))) return null;
        const models = keyboard.buttons.flat();
        const renderedModels = propsValues(root).filter(value=>value.button && Number(value.authorId)===selectedPeer
            && (inline ? Number(value.cmid)===Number(row.id) : !value.inline));
        const renderedKeys = new Set(renderedModels.map(value=>buttonKey(value.button)));
        if (!models.every(model=>renderedKeys.has(buttonKey(model)))) return null;
        const elements = [...root.querySelectorAll('button.BotKeyboard__button')].filter(element =>
            shown(element) && !element.matches('[disabled],[aria-disabled="true"]')
            && !element.closest('a[href],[aria-disabled="true"]'));
        const result = [];
        for (const label of requestedLabels) {
            const model = models.filter(button => labelKey(button.label) === labelKey(label));
            const nodes = elements.filter(element => {
                const copy = element.cloneNode(true);
                copy.querySelectorAll('img[alt]').forEach(img=>img.replaceWith(img.alt));
                return labelKey(copy.textContent || element.getAttribute('aria-label')) === labelKey(label);
            });
            if (model.length !== 1 || !['text','callback'].includes(model[0].type) || nodes.length !== 1) return null;
            result.push(nodes[0]);
        }
        return new Set(result).size === requestedLabels.length ? result : null;
    }
    function messageElement(scope, row) {
        const element = [...scope.querySelectorAll('.ConvoHistory__messageBlock')].find(node =>
            node.closest('[data-itemkey]')?.getAttribute('data-itemkey') === row.id);
        if (!element || !shown(element)) return null;
        const model = messageFromProps(element);
        const rendered = model && rowOf(model);
        return rendered && rendered.key === row.key && String(model.cmid) === row.id ? element : null;
    }
    function activeCard(scope, conversation, rows) {
        if (conversation.history.pending.length) return null;
        let index = rows.length - 1;
        while (index >= 0 && rows[index].incoming && !rows[index].has_photo && matchKey
            && folded(rows[index].text).includes(matchKey) && !rows[index].model.keyboard) index--;
        const row = rows[index];
        if (!row?.incoming || isStop(row.text) || (!row.has_photo && !isTextProfile(row.text))
            || row.model.isAlive === false || row.model.isUnavailable) return null;
        const element = messageElement(scope,row);
        if (!element) return null;
        const inline = element.querySelector('[class*="BotKeyboard"]');
        const keyboard = inline ? row.model.keyboard : conversation.currentKeyboard;
        const pair = keyboardButtons(inline || scope.querySelector('.ConvoComposer__botKeyboard'),keyboard,row,!!inline);
        if (!pair) return null;
        const binding = keyboardKey(keyboard);
        if (index === rows.length-1 || inline) keyboardBindings.set(row.key,binding);
        if (keyboardBindings.get(row.key) !== binding) return null;
        return {row,buttons:pair,key:row.key,keyboardKey:binding,keyboard};
    }
    function activeContinuation(scope, conversation, rows) {
        if (conversation.history.pending.length) return null;
        let index = rows.length - 1;
        while (index >= 0 && rows[index].incoming && !rows[index].has_photo && matchKey
            && folded(rows[index].text).includes(matchKey) && !rows[index].model.keyboard) index--;
        const row = rows[index];
        if (!row?.incoming || row.model.isAlive === false || row.model.isUnavailable) return null;
        const restarting = !restartProbe && hasRestartOption(row.text);
        const requestedLabel = restarting ? restartButtonLabel : continuationLabel;
        if (!requestedLabel || (isStop(row.text) && !restarting)) return null;
        const element = messageElement(scope,row);
        if (!element) return null;
        const inline = element.querySelector('[class*="BotKeyboard"]');
        const keyboard = inline ? row.model.keyboard : conversation.currentKeyboard;
        const buttons = keyboardButtons(inline || scope.querySelector('.ConvoComposer__botKeyboard'),
            keyboard,row,!!inline,[requestedLabel]);
        if (!buttons) return null;
        const model = keyboard.buttons.flat().find(button => labelKey(button.label) === requestedLabel);
        const binding = keyboardKey(keyboard);
        const bindingId = 'continue:' + row.key;
        if (index === rows.length - 1 || inline) keyboardBindings.set(bindingId,binding);
        if (keyboardBindings.get(bindingId) !== binding) return null;
        return {row,buttons,key:JSON.stringify([row.key,buttonKey(model)]),
            label:model.label,keyboardKey:binding,keyboard,restarting};
    }
    function read() {
        const scope = scopeView();
        if (!scope) return empty('changed');
        if (!store) {
            store = findStore(scope);
            if (store) unsubscribe = store.subscribe(()=>capture());
        }
        if (!store) return empty('unsupported');
        let conversation;
        try { conversation = selectedConversation(store); } catch (_) { return empty('unsupported'); }
        if (!conversation) return empty('unsupported');
        const rows = [];
        for (const node of conversation.history.confirmed) {
            if (node.kind !== 'Node') continue;
            const row = rowOf(node.item);
            if (row === false) return empty('unsupported');
            if (row) rows.push(row);
        }
        rows.sort((a,b)=>Number(a.id)-Number(b.id));
        let state = 'ok';
        let stoppedByPhrase = false;
        const notices = [...document.querySelectorAll(
            '[role="dialog"],[aria-modal="true"],[role="alert"],.mailDialog,.Popup,.Snackbar,#captcha-root > *,iframe[src*="captcha" i]'
        )].filter(shown);
        for (const notice of notices) {
            const restriction = classify(notice.innerText || '');
            if (restriction === 'limit') { state='limit'; stoppedByPhrase=isStop(notice.innerText || ''); break; }
            if (restriction || notice.matches('[role="dialog"],[aria-modal="true"],.mailDialog,.Popup,#captcha-root > *,iframe')) state='manual';
        }
        const latestTimestamp = Number(conversation.timestamp) * 1000;
        const baselineReady = !Number.isFinite(latestTimestamp) || latestTimestamp <= 0
            || rows.some(row => Number(row.model.sentAt) >= latestTimestamp);
        const last = rows.at(-1);
        const latestIncoming = rows.findLast(row => row.incoming);
        const availableContinuation = state === 'ok' && baselineReady
            ? activeContinuation(scope,conversation,rows) : null;
        if (availableContinuation?.restarting)
            suppressedStopHigh=Math.max(suppressedStopHigh,Number(availableContinuation.row.id));
        const restriction = latestIncoming && isStop(latestIncoming.text)
            ? restrictionOf(latestIncoming) : last && restrictionOf(last);
        if (baselineReady && (restriction === 'limit' || (restriction && state === 'ok'))) {
            state=restriction;
            if (latestIncoming && blockingStop(latestIncoming)) stoppedByPhrase=true;
        }
        if (conversation.canWrite?.allowed === false && state === 'ok') state='readonly';
        const continuation = state === 'ok' && baselineReady ? availableContinuation : null;
        const card = state === 'ok' && baselineReady && !continuation ? activeCard(scope,conversation,rows) : null;
        if (card) card.row.actionable=true;
        return {state,rows,card,continuation,baselineReady,stoppedByPhrase};
    }
    function record(view) {
        if (!initialized && view.baselineReady === false) return;
        const previousHigh = high;
        for (const row of view.rows) {
            const signature = JSON.stringify([row.text,row.has_photo,row.incoming,row.sent_at]);
            const previous = seen.get(row.id);
            if (initialized && row.incoming && previous !== signature
                && (previous !== undefined || Number(row.id) > previousHigh)) pending.push(publicRow(row));
            seen.set(row.id,signature);
            high=Math.max(high,Number(row.id));
        }
        if (view.state !== 'unsupported' && view.state !== 'changed') initialized=true;
    }
    function capture() {
        if (disposed || capturing) return;
        capturing=true;
        try { record(read()); } finally { capturing=false; }
    }
    capture();
    const observer = new MutationObserver(()=>capture());
    observer.observe(document,{subtree:true,childList:true,characterData:true,attributes:true});
    interval=setInterval(capture,250);
    return {
        view({action,drain}) {
            let view=read();
            let receipt=null;
            record(view);
            const buffered = pending.some(unknownStopTime) ? 'unknown_time'
                : pending.some(row=>restrictionOf(row)==='limit') ? 'limit'
                : pending.some(row=>restrictionOf(row)==='manual') ? 'manual' : '';
            if (view.state==='ok' && buffered) view={...view,state:buffered,card:null,continuation:null,
                stoppedByPhrase:pending.some(blockingStop)};
            if (action && view.state==='ok') {
                const advancing = action.kind === 'continuation';
                const current = advancing ? view.continuation : view.card;
                const targets = advancing ? [current?.label || ''] : labels;
                const index = targets.findIndex(label=>labelKey(label)===labelKey(action.label));
                if (!current || current.key!==action.key || current.keyboardKey!==action.keyboardKey || index<0)
                    view={...view,state:'stale',card:null,continuation:null};
                else {
                    const button=current.buttons[index];
                    button.scrollIntoView({block:'nearest',inline:'nearest'});
                    const box=button.getBoundingClientRect();
                    const top=document.elementFromPoint(box.x+box.width/2,box.y+box.height/2);
                    if (!top || !button.contains(top)) view={...view,state:'manual',card:null};
                    else {
                        receipt=current.keyboard.buttons.flat().find(model=>labelKey(model.label)===labelKey(action.label)).type;
                        if (advancing && current.restarting) {
                            restartProbe={startedAt:Date.now(),high:Math.max(high,...view.rows.map(row=>Number(row.id)))};
                            suppressedStopHigh=Math.max(suppressedStopHigh,restartProbe.high);
                        }
                        button.click();
                    }
                }
            }
            return {state:view.state, receipt, stoppedByPhrase:view.stoppedByPhrase, rows:view.rows.map(publicRow),
                card:view.card && {...publicRow(view.card.row),keyboardKey:view.card.keyboardKey},
                continuation:view.continuation && {id:view.continuation.row.id,
                    key:view.continuation.key,messageKey:view.continuation.row.key,
                    label:view.continuation.label,keyboardKey:view.continuation.keyboardKey},
                updates:drain || view.state!=='ok' ? pending.splice(0).map(publicRow) : []};
        },
        dispose() {
            disposed=true;
            observer.disconnect();
            clearInterval(interval);
            if (typeof unsubscribe==='function') unsubscribe();
        }
    };
}"""
