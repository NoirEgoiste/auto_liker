"""Conservative adapter for the observed Twinby Android profile feed.

A profile key fingerprints visible text and a transient photo hash, not a
server-side user ID. Appium acknowledgements do not confirm a reaction: another
valid foreground card with different text and photo must appear before it is counted.
Unknown screens and overlays always need the operator; this module never closes
promotions, opens tabs, or chooses a premium reaction.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
import hashlib
import math
import re
import time
import unicodedata
import xml.etree.ElementTree as ET

from auto_liker.android import (
    AndroidNode, AndroidSnapshot, AndroidSnapshotChanged, parse_ui,
)
from auto_liker.domain import (
    ActionNotSent, ActionUncertain, AdapterError, Batch, FeedExhausted, ManualCheckRequired, Message, Reaction,
)


TWINBY_PACKAGE = 'com.twinby'
_CARD = 'profileFeed-ProfileCard'
_LIKE = 'profileFeed-Button-Like'
_DISLIKE = 'profileFeed-Button-Dislike'
_CONTROL_PREFIX = 'profileFeed-Button-'
_NAVIGATION = ('Chat', 'Likes', 'Feed', 'Games', 'Profile')
_BUTTONS = {_LIKE, _DISLIKE, 'profileFeed-Button-Superlike',
            'profileFeed-Button-Rewind', 'profileFeed-Button-Compatibility'}


def _compact(value: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', value).split())


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _area(node: AndroidNode) -> int:
    if node.bounds is None:
        return 0
    left, top, right, bottom = node.bounds
    return (right-left) * (bottom-top)


class _Tree:
    """Retain subtree membership absent from the transport's flat node list."""

    def __init__(self, snapshot: AndroidSnapshot):
        # parse_ui applies the transport's XML limits, editable-field redaction,
        # bounds checks and inherited visibility before ElementTree is used.
        nodes = parse_ui(snapshot.xml)
        if nodes != snapshot.nodes:
            raise ManualCheckRequired('Структура Twinby не совпала с проверенными Android-элементами.')
        self.root = ET.fromstring(snapshot.xml)
        self.nodes: dict[ET.Element, AndroidNode] = {}
        self.parents: dict[ET.Element, ET.Element | None] = {}
        self.enabled: dict[ET.Element, bool] = {}
        iterator = iter(nodes)

        def visit(element: ET.Element, parent: ET.Element | None, enabled: bool) -> None:
            self.parents[element] = parent
            enabled = enabled and element.get('enabled', 'true') == 'true'
            self.enabled[element] = enabled
            if element.attrib and any(key in element.attrib for key in
                    ('class', 'package', 'resource-id', 'content-desc', 'bounds')):
                self.nodes[element] = next(iterator)
            for child in element:
                visit(child, element, enabled)

        visit(self.root, None, True)

    def inside(self, element: ET.Element, root: ET.Element) -> bool:
        while element is not None:
            if element is root:
                return True
            element = self.parents[element]
        return False

    def live(self, element: ET.Element) -> bool:
        return self.nodes[element].displayed and self.enabled[element]

    def header(self, card: ET.Element | None) -> set[ET.Element]:
        # The observed header has Filters and two blank square sibling actions.
        # Geometry identifies this existing structure; these nodes are never used
        # as click targets. Any extra or changed header remains unsupported.
        filters = [el for el, node in self.nodes.items()
                   if node.displayed and node.clickable and node.content_desc == 'Filters'
                   and not node.resource_id and not node.text and node.bounds]
        if len(filters) != 1:
            return set()
        filters = filters[0]
        parent = self.parents[filters]
        if parent is None or (card is not None and self.parents[card] is not parent):
            return set()
        bounds = self.nodes[filters].bounds
        squares = []
        for el in parent:
            node = self.nodes.get(el)
            if node is None or not (node.displayed and node.clickable and node.bounds):
                continue
            if node.resource_id or node.text or node.content_desc:
                continue
            left, top, right, bottom = node.bounds
            if (right-left == bottom-top and right > left and left >= bounds[2]
                    and top >= bounds[1] and bottom <= bounds[3]
                    and (card is None or bottom < self.nodes[card].bounds[1])):
                squares.append(el)
        if len(squares) != 2:
            return set()
        return {filters, *squares}

    def navigation(self) -> set[ET.Element]:
        found: dict[int, ET.Element] = {}
        for el, node in self.nodes.items():
            if not (node.displayed and node.clickable and node.class_name == 'android.widget.Button'):
                continue
            match = re.fullmatch(r'[^\n]+\nTab ([1-5]) of 5', node.content_desc)
            if not match:
                continue
            number = int(match[1])
            markers = [child for child in el.iter() if child in self.nodes
                       and self.nodes[child].content_desc == 'navigationBar-' + _NAVIGATION[number-1]
                       and self.nodes[child].displayed]
            if len(markers) != 1 or number in found:
                return set()
            found[number] = el
        return set(found.values()) if set(found) == {1, 2, 3, 4, 5} else set()

    def empty_body(self, header: set[ET.Element], navigation: set[ET.Element]) -> set[ET.Element]:
        """Recognize the observed empty search, without permitting new controls.

        The English heading alone can occur in a biography or another dialog.
        Require its complete sibling layout, range controls and normal feed
        navigation. These elements are only observed, never activated here.
        """
        if len(header) != 3 or len(navigation) != 5 or not all(
                self.live(el) for el in header | navigation):
            return set()
        filters = next(el for el in header if self.nodes[el].content_desc == 'Filters')
        body = self.parents[filters]

        def plain(el, clickable=False, class_name='android.view.View'):
            node = self.nodes[el]
            return (self.live(el) and node.package == TWINBY_PACKAGE
                    and node.class_name == class_name and node.clickable == clickable
                    and node.bounds is not None and _area(node) > 0
                    and not (node.resource_id or node.text or node.editable or node.password))

        labels = {}
        for description, clickable in (
            ("You've seen everyone nearby", False),
            ('Widen your search radius or check out other cities', False),
            ('Distance:', False), ('Explore other cities', True), ('Add 6 mi', True),
        ):
            matches = [el for el, node in self.nodes.items()
                       if node.displayed and node.content_desc == description]
            if (len(matches) != 1 or not plain(matches[0], clickable)
                    or self.parents[matches[0]] is not body):
                return set()
            labels[description] = matches[0]
        heading, explanation, distance, explore, add = labels.values()
        if not (max(self.nodes[el].bounds[3] for el in header) < self.nodes[heading].bounds[1]
                < self.nodes[explanation].bounds[1] < self.nodes[distance].bounds[1]
                < self.nodes[explore].bounds[1] < self.nodes[add].bounds[1]):
            return set()
        ranges = [el for el, node in self.nodes.items()
                  if node.displayed and self.parents[el] is body
                  and re.fullmatch(r'\d+\s*[-–]\s*\d+\s+mi', _compact(node.content_desc))]
        if len(ranges) != 1 or not plain(ranges[0]):
            return set()
        pictures = [el for el, node in self.nodes.items()
                    if node.displayed and self.parents[el] is body
                    and node.class_name == 'android.widget.ImageView']
        if (len(pictures) != 1 or not plain(pictures[0], class_name='android.widget.ImageView')
                or self.nodes[pictures[0]].content_desc
                or self.nodes[pictures[0]].bounds[3] >= self.nodes[heading].bounds[1]):
            return set()
        sliders = [el for el, node in self.nodes.items()
                   if node.displayed and node.class_name == 'android.widget.SeekBar']
        if len(sliders) != 2 or not all(
                plain(el, True, 'android.widget.SeekBar')
                and re.fullmatch(r'(?:100|[1-9]?\d)%', self.nodes[el].content_desc)
                for el in sliders):
            return set()
        track = self.parents[sliders[0]]
        outer = self.parents.get(track)
        if (track is None or outer is None or self.parents[sliders[1]] is not track
                or self.parents.get(outer) is not body or track not in self.nodes
                or outer not in self.nodes or not plain(track) or not plain(outer)
                or self.nodes[track].bounds != self.nodes[outer].bounds):
            return set()
        ends = [el for el, node in self.nodes.items()
                if node.displayed and node.clickable and self.parents[el] is body
                and el not in header and not (node.resource_id or node.text or node.content_desc)]
        if len(ends) != 2 or not all(plain(el, True) for el in ends):
            return set()
        left, right = sorted((self.nodes[el].bounds for el in ends))
        track_bounds = self.nodes[track].bounds
        if not (left[2] == track_bounds[0] < track_bounds[2] == right[0]
                and left[1] == right[1] and left[3] == right[3]
                and self.nodes[distance].bounds[3] < left[1] < left[3]
                < self.nodes[explore].bounds[1]):
            return set()
        return {*labels.values(), *ranges, *pictures, *sliders, *ends}


@dataclass(frozen=True)
class _Candidate:
    snapshot: AndroidSnapshot
    message: Message
    like: AndroidNode
    dislike: AndroidNode
    photo_digest: str


class TwinbyAdapter:
    def __init__(
        self, session, *, match_phrase: str = '', stop_phrase: str = '',
        receipt_timeout: float = 60, poll_interval: float = .3,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        for value in (receipt_timeout, poll_interval):
            if type(value) not in (int, float) or not 0 < value < math.inf:
                raise ValueError('Интервалы Twinby должны быть конечными числами больше нуля.')
        if not isinstance(match_phrase, str) or not isinstance(stop_phrase, str):
            raise ValueError('Фразы Twinby должны быть строками.')
        self._session = session
        self._match_phrase = _compact(match_phrase).casefold()
        self._stop_phrase = _compact(stop_phrase).casefold()
        self._receipt_timeout = receipt_timeout
        self._poll_interval = poll_interval
        self._clock = clock
        self._sleep = sleep
        self._candidate: _Candidate | None = None
        self._prefetched: _Candidate | None = None
        self._attempted: set[str] = set()
        self._unresolved = False

    def _notices(self, text: str) -> tuple[Message, ...]:
        key = _compact(text).casefold()
        if not key or not any(phrase and phrase in key
                               for phrase in (self._match_phrase, self._stop_phrase)):
            return ()
        return (Message('twinby:notice:' + _hash(key), text),)

    def _read(self, snapshot: AndroidSnapshot) -> _Candidate | None:
        if snapshot.package != TWINBY_PACKAGE:
            raise ManualCheckRequired('Откройте Twinby и вручную проверьте текущий экран.')
        tree = _Tree(snapshot)
        cards = [el for el, node in tree.nodes.items() if node.resource_id == _CARD]
        foreground = [el for el in cards if tree.live(el) and tree.nodes[el].clickable]
        if len(foreground) > 1:
            raise ManualCheckRequired('В Twinby неоднозначная передняя анкета. Проверьте экран вручную.')
        card = foreground[0] if foreground else None
        if card is not None and (tree.nodes[card].bounds is None or _area(tree.nodes[card]) <= 0):
            raise ManualCheckRequired('Границы передней анкеты Twinby не подтверждены.')
        header = tree.header(card)
        navigation = tree.navigation()
        known_external = header | navigation
        known_external.update(el for el, node in tree.nodes.items()
                              if tree.parents[el] in navigation and not node.clickable
                              and node.class_name == 'android.view.View'
                              and not (node.resource_id or node.text)
                              and node.content_desc in {'navigationBar-' + name for name in _NAVIGATION})
        empty_body = tree.empty_body(header, navigation) if not cards else set()
        known_external.update(empty_body)
        external_text = []
        unknown = False
        for el, node in tree.nodes.items():
            if (not node.displayed or el in known_external
                    or any(tree.inside(el, root) for root in cards)):
                continue
            if node.clickable or node.editable or node.password:
                unknown = True
            for value in (node.text, node.content_desc):
                value = _compact(value)
                if value and value not in external_text:
                    external_text.append(value)
                    unknown = True
        if any(node.displayed and node.package and node.package != TWINBY_PACKAGE
               for el, node in tree.nodes.items()):
            unknown = True
        if unknown:
            raise ManualCheckRequired(
                'В Twinby появился неподдерживаемый экран или диалог. Проверьте его вручную.',
                messages=self._notices('\n'.join(external_text)),
            )
        if empty_body:
            raise FeedExhausted('Twinby: все анкеты в выбранном радиусе просмотрены. Измените фильтры вручную.')
        if card is None:
            if any(tree.live(el) for el in cards):
                raise ManualCheckRequired('Передняя анкета Twinby недоступна. Проверьте экран вручную.')
            return None
        self._check_card_controls(tree, cards, card)
        normal = {}
        for resource_id in (_LIKE, _DISLIKE):
            matches = [el for el, node in tree.nodes.items()
                       if node.resource_id == resource_id and tree.live(el)]
            if (len(matches) != 1 or not tree.inside(matches[0], card)
                    or not tree.nodes[matches[0]].clickable):
                raise ManualCheckRequired('Обычные кнопки лайка и пропуска Twinby не подтверждены.')
            normal[resource_id] = tree.nodes[matches[0]]
        # A disabled/hidden foreground pair cannot be borrowed from background
        # cards, and premium controls never participate in normal reactions.
        images = [node for el, node in tree.nodes.items()
                  if tree.inside(el, card) and tree.live(el)
                  and node.class_name == 'android.widget.ImageView'
                  and not (node.resource_id or node.content_desc or node.text or node.editable)
                  and _area(node) > 0]
        if not images:
            return None
        largest = max(_area(node) for node in images)
        photos = [node for node in images if _area(node) == largest]
        if len(photos) != 1:
            raise ManualCheckRequired('Основное фото анкеты Twinby неоднозначно.')
        digests = [item.digest for item in snapshot.image_digests if item.bounds == photos[0].bounds]
        if not digests:
            return None
        if len(digests) != 1 or not re.fullmatch(r'[a-f0-9]{64}', digests[0]):
            raise ManualCheckRequired('Изображение анкеты Twinby не подтверждено.')
        fragments = []
        controls = [el for el, node in tree.nodes.items()
                    if node.resource_id.startswith(_CONTROL_PREFIX)
                    or node.class_name == 'android.widget.Button']
        for el, node in tree.nodes.items():
            if (not tree.inside(el, card) or not tree.live(el)
                    or any(tree.inside(el, control) for control in controls)):
                continue
            for value in (node.text, node.content_desc):
                value = _compact(value)
                if value and not value.startswith(_CONTROL_PREFIX) and value not in fragments:
                    fragments.append(value)
        text = '\n'.join(fragments)
        if not text:
            return None
        message = Message('twinby:profile:' + _hash(text + '\0' + digests[0]), text,
                          has_photo=True, actionable=True, stop_confirmed=False, is_profile=True)
        return _Candidate(snapshot, message, normal[_LIKE], normal[_DISLIKE], digests[0])

    @staticmethod
    def _check_card_controls(tree: _Tree, cards: list[ET.Element], card: ET.Element) -> None:
        bounds = tree.nodes[card].bounds
        if bounds is None or _area(tree.nodes[card]) <= 0:
            raise ManualCheckRequired('Границы анкеты Twinby не подтверждены.')
        left, top, right, bottom = bounds
        reaction_bounds = [node.bounds for el, node in tree.nodes.items()
                           if tree.inside(el, card) and node.displayed
                           and node.resource_id in _BUTTONS and node.bounds is not None]
        blank_controls = []
        for el, node in tree.nodes.items():
            if not node.displayed or not node.clickable or el is card:
                continue
            if any(root is not card and tree.inside(el, root) for root in cards):
                raise ManualCheckRequired('Позади анкеты Twinby появились активные элементы.')
            if not tree.inside(el, card):
                continue
            if node.resource_id in _BUTTONS:
                continue
            # The observed profile attributes are small labelled ImageViews.
            # Read them as profile text; never activate them. Keep their region
            # below the photo and strictly above every reaction control.
            if (tree.parents[el] is card and node.class_name == 'android.widget.ImageView'
                    and tree.live(el) and node.bounds is not None
                    and not (node.resource_id or node.text or node.editable or node.password)
                    and 0 < len(_compact(node.content_desc)) <= 80 and reaction_bounds):
                x1, y1, x2, y2 = node.bounds
                width, height = x2-x1, y2-y1
                if (left <= x1 < x2 <= right and top + (bottom-top)*.6 <= y1 < y2
                        < min(control[1] for control in reaction_bounds)
                        and (bottom-top)/32 <= height <= (bottom-top)/16
                        and height*1.5 <= width <= (right-left)/2):
                    continue
            if (node.resource_id or node.text or node.content_desc or node.editable
                    or node.class_name != 'android.view.View' or node.bounds is None):
                raise ManualCheckRequired('В анкете Twinby появился неподдерживаемый элемент или диалог.')
            x1, y1, x2, y2 = node.bounds
            # Exactly the observed two edge photo strips and small upper-right
            # action are allowed as inert controls. A new blank popup/control
            # cannot be hidden merely by nesting it inside the profile card.
            kind = None
            if y1 == top and y2 == bottom and x1 == left and left < x2 < right:
                kind = 'left'
            elif y1 == top and y2 == bottom and x2 == right and left < x1 < right:
                kind = 'right'
            elif (x2 == right and top < y1 < y2 < top + (bottom-top)/3
                  and x2-x1 == y2-y1 and left < x1 < right):
                kind = 'corner'
            if kind is None or kind in blank_controls:
                raise ManualCheckRequired('Незнакомая структура элементов анкеты Twinby. Проверьте экран вручную.')
            blank_controls.append(kind)
        if set(blank_controls) != {'left', 'right', 'corner'}:
            raise ManualCheckRequired('Элементы передней анкеты Twinby не подтверждены.')

    def _batch(self, candidate: _Candidate | None) -> Batch:
        self._candidate = candidate
        card = (replace(candidate.message, actionable=(not self._unresolved
                        and candidate.message.id not in self._attempted))
                if candidate else None)
        # Profile biographies are not incoming-match notifications.
        return Batch((), card)

    async def poll(self) -> Batch:
        self._candidate = None
        if self._prefetched is not None:
            candidate, self._prefetched = self._prefetched, None
            return self._batch(candidate)
        try:
            snapshot = await self._session.snapshot()
        except AndroidSnapshotChanged:
            return Batch((), None)
        return self._batch(self._read(snapshot))

    async def react(self, message_id: str, reaction: Reaction) -> None:
        if not isinstance(reaction, Reaction):
            raise ValueError('Twinby поддерживает только обычный лайк или пропуск.')
        if self._unresolved or message_id in self._attempted:
            raise ActionUncertain('Реакция для этой анкеты Twinby уже могла быть отправлена. Повтор отключён.')
        candidate = self._candidate
        if candidate is None or candidate.message.id != message_id:
            raise ActionNotSent('Анкета Twinby устарела. Сначала прочитайте текущую анкету.')
        target = candidate.like if reaction is Reaction.LIKE else candidate.dislike
        guard_notices: dict[str, Message] = {}

        def unchanged(snapshot: AndroidSnapshot) -> bool:
            try:
                current = self._read(snapshot)
                return (current is not None and current.message.id == message_id
                        and current.message.text == candidate.message.text
                        and current.like == candidate.like and current.dislike == candidate.dislike)
            except AdapterError as exc:
                guard_notices.update((message.id, message) for message in exc.messages)
                return False

        self._attempted.add(message_id)
        self._unresolved = True
        self._candidate = None
        try:
            await self._session.click_if_unchanged(candidate.snapshot, target, verify=unchanged)
        except ActionNotSent as exc:
            self._attempted.discard(message_id)
            self._unresolved = False
            if guard_notices:
                notices = {message.id: message for message in exc.messages}
                notices.update(guard_notices)
                raise ActionNotSent(str(exc), messages=tuple(notices.values()),
                                    incoming_likes=exc.incoming_likes) from exc
            raise
        except Exception as exc:
            raise ActionUncertain(
                'Результат нажатия Twinby неизвестен. Повтор отключён.',
                messages=getattr(exc, 'messages', ()),
            ) from exc
        deadline = self._clock() + self._receipt_timeout
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise ActionUncertain('Переход к другой анкете Twinby не подтверждён. Повтор отключён.')
            try:
                snapshot = await asyncio.wait_for(self._session.snapshot(), timeout=remaining)
                current = self._read(snapshot)
            except AndroidSnapshotChanged:
                current = None
            except Exception as exc:
                raise ActionUncertain(
                    'После нажатия Twinby не удалось подтвердить следующую анкету. Повтор отключён.',
                    messages=getattr(exc, 'messages', ()),
                ) from exc
            if (current is not None and current.message.id != message_id
                    and current.message.text != candidate.message.text
                    and current.photo_digest != candidate.photo_digest):
                self._prefetched = current
                self._unresolved = False
                return
            remaining = deadline - self._clock()
            if remaining > 0:
                await self._sleep(min(self._poll_interval, remaining))

    async def advance(self, continuation_id: str, label: str) -> None:
        raise ManualCheckRequired('Автоматический переход или закрытие диалогов Twinby не поддерживается.')

    async def confirm_manual_check(self) -> None:
        self._candidate = self._prefetched = None
        await self.poll()
