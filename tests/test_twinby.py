"""Native feed behavior from an anonymized hierarchy actually observed in Twinby.

Only profile content and image hashes are synthetic. Unknown screens are never
assigned guessed selectors, and this suite does not connect to Android.
"""

from collections import deque
from dataclasses import replace
import hashlib
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

from auto_liker.android import (
    AndroidImageDigest, AndroidSnapshot, AndroidSnapshotChanged, parse_ui,
)
from auto_liker.application import run_session
from auto_liker.domain import (
    ActionNotSent, ActionUncertain, FeedExhausted, ManualCheckRequired, Reaction, RunStatus, Settings,
)
from auto_liker.adapters.twinby import TwinbyAdapter


FIXTURE = Path(__file__).parent / 'fixtures' / 'twinby_feed.xml'
EMPTY_FIXTURE = Path(__file__).parent / 'fixtures' / 'twinby_empty.xml'
TAGGED_FIXTURE = Path(__file__).parent / 'fixtures' / 'twinby_profile_tags.xml'
CARD = 'profileFeed-ProfileCard'
LIKE = 'profileFeed-Button-Like'
DISLIKE = 'profileFeed-Button-Dislike'
PHOTO = (22, 362, 1058, 2098)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def feed(*, text=None, name=None, photo='first-photo', edit=None, fixture=FIXTURE):
    root = ET.fromstring(fixture.read_text(encoding='utf-8'))
    front = next(el for el in root.iter() if el.get('resource-id') == CARD
                 and el.get('clickable') == 'true')
    if text is not None:
        front.set('content-desc', text)
    if name is not None:
        next(el for el in front.iter() if el.get('content-desc') == 'Анна, 25').set('content-desc', name)
    if edit:
        edit(root, front)
    xml = ET.tostring(root, encoding='unicode')
    images = () if photo is None else (AndroidImageDigest(PHOTO, digest(photo)),)
    return AndroidSnapshot('com.twinby', xml, parse_ui(xml), images)


def overlay(root, front, text='Unknown offer'):
    ET.SubElement(root, 'android.widget.Button', {
        'package': 'com.twinby', 'class': 'android.widget.Button', 'text': text,
        'clickable': 'true', 'enabled': 'true', 'displayed': 'true',
        'bounds': '[100,500][900,1000]',
    })


def blank(*, text=''):
    xml = ('<hierarchy><android.widget.FrameLayout package="com.twinby" '
           'class="android.widget.FrameLayout" bounds="[0,0][1080,2340]" '
           f'text="{text}"/></hierarchy>')
    return AndroidSnapshot('com.twinby', xml, parse_ui(xml))


def empty_feed(*, edit=None):
    root = ET.fromstring(EMPTY_FIXTURE.read_text(encoding='utf-8'))
    if edit:
        edit(root)
    xml = ET.tostring(root, encoding='unicode')
    return AndroidSnapshot('com.twinby', xml, parse_ui(xml))


class Session:
    def __init__(self, initial=None, *, after=(), guard=None, click_error=None):
        self.current = initial or feed()
        self.after = deque(after)
        self.guard = guard
        self.click_error = click_error
        self.clicked = []
        self.time = 0.0
        self.sleeps = []
        self.reads = 0

    async def snapshot(self):
        self.reads += 1
        if self.after and self.clicked:
            event = self.after.popleft()
            if isinstance(event, BaseException):
                raise event
            self.current = event
        return self.current

    async def click_if_unchanged(self, expected, target, *, verify):
        # Exercise the adapter predicate like both transport guards do.
        for _ in range(2):
            if not verify(self.guard or self.current):
                raise ActionNotSent('Guard rejected the changed screen')
        if isinstance(self.click_error, ActionNotSent):
            raise self.click_error
        self.clicked.append((target.resource_id, self.time))
        if self.click_error:
            raise self.click_error

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.time += seconds

    def adapter(self, **kwargs):
        return TwinbyAdapter(self, receipt_timeout=1, poll_interval=.25,
                             clock=lambda: self.time, sleep=self.sleep, **kwargs)


class TwinbyFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_receipt_window_accepts_next_profile_after_thirty_five_seconds(self):
        next_feed = feed(text='Следующая анкета', photo='later-photo')
        session = Session(after=(*([feed()] * 35), next_feed))
        adapter = TwinbyAdapter(session, poll_interval=1,
                                clock=lambda: session.time, sleep=session.sleep)
        original = (await adapter.poll()).card
        await adapter.react(original.id, Reaction.LIKE)
        self.assertEqual(session.time, 35)
        self.assertEqual(session.clicked, [(LIKE, 0)])
        self.assertNotEqual((await adapter.poll()).card.id, original.id)

    async def test_default_receipt_window_ends_after_sixty_seconds_without_repeating(self):
        session = Session()
        adapter = TwinbyAdapter(session, poll_interval=1,
                                clock=lambda: session.time, sleep=session.sleep)
        original = (await adapter.poll()).card
        with self.assertRaises(ActionUncertain):
            await adapter.react(original.id, Reaction.LIKE)
        self.assertEqual(session.time, 60)
        session.current = feed(text='Карточка появилась после завершения ожидания', photo='late-photo')
        current = (await adapter.poll()).card
        self.assertFalse(current.actionable)
        with self.assertRaises(ActionUncertain):
            await adapter.react(current.id, Reaction.LIKE)
        self.assertEqual(session.clicked, [(LIKE, 0)])

    async def test_observed_profile_tags_are_filter_text_and_never_reaction_targets(self):
        session = Session(feed(fixture=TAGGED_FIXTURE), after=(feed(text='Другая анкета', photo='next'),))
        adapter = session.adapter()
        card = (await adapter.poll()).card
        self.assertTrue(card.actionable)
        self.assertIn('Reading', card.text)
        self.assertIn('Travel', card.text)
        settings = Settings(match_phrase='', like_limit=1, require_bot_phrases=False,
                            excluded_words=('Reading',))
        reaction = settings.reaction_for(card.text)
        self.assertIs(reaction, Reaction.DISLIKE)
        await adapter.react(card.id, reaction)
        self.assertEqual(session.clicked, [(DISLIKE, 0)])

    async def test_profile_image_tags_cannot_be_large_over_reactions_or_nested(self):
        def change(root, front, *, bounds=None, class_name=None, nested=False):
            chip = next(el for el in front if el.get('content-desc') == 'Reading')
            if bounds:
                chip.set('bounds', bounds)
            if class_name:
                chip.set('class', class_name)
            if nested:
                front.remove(chip)
                next(el for el in front if el.get('resource-id') == LIKE).append(chip)
        edits = (
            lambda root, front: change(root, front, bounds='[77,600][1003,1750]'),
            lambda root, front: change(root, front, bounds='[904,1829][1025,1950]'),
            lambda root, front: change(root, front, class_name='android.widget.Button'),
            lambda root, front: change(root, front, nested=True),
        )
        for index, edit in enumerate(edits):
            with self.subTest(index=index), self.assertRaises(ManualCheckRequired):
                await Session(feed(fixture=TAGGED_FIXTURE, edit=edit)).adapter().poll()

    async def test_observed_empty_feed_stops_without_changing_filters(self):
        session = Session(empty_feed())
        with self.assertRaises(FeedExhausted) as raised:
            await session.adapter().poll()
        self.assertIn('все анкеты', str(raised.exception))
        self.assertEqual(session.clicked, [])

    async def test_application_reports_native_feed_exhaustion_without_manual_prompt(self):
        session = Session(empty_feed())
        settings = Settings(match_phrase='', like_limit=1, require_bot_phrases=False,
                            reaction_delay=.25, poll_interval=.25, idle_timeout=1)
        prompts = []
        async def manual(reason):
            prompts.append(reason)
        report = await run_session(session.adapter(), settings, clock=lambda: session.time,
                                   sleep=session.sleep, on_manual_check=manual)
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.EXHAUSTED, 0, 0))
        self.assertEqual(prompts, [])
        self.assertEqual(session.clicked, [])
        self.assertEqual(session.sleeps, [])

    async def test_empty_phrase_inside_profile_is_still_an_ordinary_profile(self):
        snapshot = feed(text="You've seen everyone nearby Widen your search radius or check out other cities")
        batch = await Session(snapshot).adapter().poll()
        self.assertTrue(batch.card.actionable)
        self.assertTrue(batch.card.is_profile)

    async def test_empty_feed_with_unknown_modal_is_manual(self):
        snapshot = empty_feed(edit=lambda root: overlay(root, None, 'Unknown offer'))
        with self.assertRaises(ManualCheckRequired):
            await Session(snapshot).adapter().poll()

    async def test_empty_heading_alone_or_changed_search_controls_are_not_exhaustion(self):
        def disabled_add(root):
            next(el for el in root.iter() if el.get('content-desc') == 'Add 6 mi').set('enabled', 'false')
        def changed_slider(root):
            next(el for el in root.iter() if el.get('class') == 'android.widget.SeekBar').set('class', 'android.widget.Button')
        def nested_offer(root):
            slider = next(el for el in root.iter() if el.get('class') == 'android.widget.SeekBar')
            overlay(slider, None, 'Upgrade search')
        for snapshot in (blank(text="You've seen everyone nearby"),
                         empty_feed(edit=disabled_add), empty_feed(edit=changed_slider),
                         empty_feed(edit=nested_offer)):
            with self.subTest(xml=snapshot.xml[:60]), self.assertRaises(ManualCheckRequired):
                await Session(snapshot).adapter().poll()

    async def test_empty_search_after_click_does_not_falsely_confirm_last_reaction(self):
        session = Session(after=(empty_feed(),))
        adapter = session.adapter()
        original = (await adapter.poll()).card
        with self.assertRaises(ActionUncertain):
            await adapter.react(original.id, Reaction.LIKE)
        self.assertEqual(session.clicked, [(LIKE, 0)])
        session.current = feed(text='После ручной смены фильтра', photo='other')
        next_card = (await adapter.poll()).card
        self.assertFalse(next_card.actionable)
        with self.assertRaises(ActionUncertain):
            await adapter.react(next_card.id, Reaction.LIKE)
        self.assertEqual(session.clicked, [(LIKE, 0)])

    async def test_reads_only_foreground_profile_and_real_photo(self):
        adapter = Session().adapter()
        batch = await adapter.poll()
        self.assertTrue(batch.card.actionable)
        self.assertTrue(batch.card.has_photo)
        self.assertIn('Анна, 25', batch.card.text)
        self.assertIn('Люблю книги и прогулки.', batch.card.text)
        for excluded in ('Мария', 'Люблю спорт', '70%', 'profileFeed-', 'Tab', 'Filters'):
            self.assertNotIn(excluded, batch.card.text)
        self.assertEqual(batch.messages, ())

    async def test_identity_uses_photo_and_clean_text_without_background(self):
        first = await Session(feed()).adapter().poll()
        same = await Session(feed()).adapter().poll()
        changed_photo = await Session(feed(photo='other')).adapter().poll()
        changed_text = await Session(feed(text='Люблю музыку')).adapter().poll()
        self.assertEqual(first.card.id, same.card.id)
        self.assertNotEqual(first.card.id, changed_photo.card.id)
        self.assertNotEqual(first.card.id, changed_text.card.id)
        self.assertNotIn('Анна', first.card.id)

    async def test_no_image_digest_waits_and_duplicate_digest_requires_manual_check(self):
        self.assertIsNone((await Session(feed(photo=None)).adapter().poll()).card)
        duplicate = feed()
        duplicate = replace(duplicate, image_digests=duplicate.image_digests * 2)
        with self.assertRaises(ManualCheckRequired):
            await Session(duplicate).adapter().poll()

    async def test_hidden_photo_and_second_foreground_are_not_actionable(self):
        for edit in (
            lambda root, front: next(el for el in front.iter()
                if el.get('bounds') == '[22,362][1058,2098]'
                and el.get('class') == 'android.widget.ImageView').set('displayed', 'false'),
            lambda root, front: next(el for el in root.iter()
                if el.get('resource-id') == CARD and el is not front).set('clickable', 'true'),
        ):
            adapter = Session(feed(edit=edit)).adapter()
            try:
                batch = await adapter.poll()
            except ManualCheckRequired:
                continue
            self.assertIsNone(batch.card)

    async def test_disabled_missing_or_duplicated_normal_pair_requires_manual_check(self):
        def duplicate(root, front):
            node = next(el for el in front if el.get('resource-id') == LIKE)
            root.append(ET.fromstring(ET.tostring(node)))
        def remove(root, front):
            front.remove(next(el for el in front if el.get('resource-id') == DISLIKE))
        def disable(root, front):
            next(el for el in front if el.get('resource-id') == LIKE).set('enabled', 'false')
        for edit in (duplicate, remove, disable):
            with self.subTest(edit=edit.__name__), self.assertRaises(ManualCheckRequired):
                await Session(feed(edit=edit)).adapter().poll()

    async def test_unknown_overlay_foreign_package_and_auth_are_manual(self):
        def disabled_overlay(root, front):
            overlay(root, front)
            root[-1].set('enabled', 'false')
        for snapshot in (feed(edit=overlay), feed(edit=disabled_overlay),
                         replace(feed(), package='com.other'), blank(text='Sign in')):
            with self.subTest(snapshot=snapshot.package), self.assertRaises(ManualCheckRequired):
                await Session(snapshot).adapter().poll()

    async def test_empty_loading_and_inconsistent_capture_wait_without_action(self):
        self.assertIsNone((await Session(blank()).adapter().poll()).card)
        session = Session()
        async def changed():
            raise AndroidSnapshotChanged('Transition')
        session.snapshot = changed
        self.assertIsNone((await session.adapter().poll()).card)

    async def test_only_standalone_overlay_phrases_are_notifications(self):
        adapter = Session(feed(text='У вас мэтч, лимит')).adapter(match_phrase='мэтч', stop_phrase='лимит')
        batch = await adapter.poll()
        self.assertEqual(batch.messages, ())
        self.assertFalse(batch.card.stop_confirmed)
        adapter = Session(feed(edit=lambda root, front: overlay(root, front, 'У вас мэтч'))).adapter(match_phrase='мэтч')
        with self.assertRaises(ManualCheckRequired) as raised:
            await adapter.poll()
        self.assertEqual(len(raised.exception.messages), 1)
        self.assertIn('мэтч', raised.exception.messages[0].text)

    async def test_exact_normal_buttons_are_selected_and_new_card_is_preserved(self):
        for reaction, target in ((Reaction.LIKE, LIKE), (Reaction.DISLIKE, DISLIKE)):
            with self.subTest(reaction=reaction):
                next_feed = feed(text='Люблю искусство', name='Елена, 27', photo='next')
                session = Session(after=(next_feed,))
                adapter = session.adapter()
                original = (await adapter.poll()).card
                self.assertIsNone(await adapter.react(original.id, reaction))
                self.assertEqual(session.clicked, [(target, 0)])
                next_batch = await adapter.poll()
                self.assertIn('Елена', next_batch.card.text)
                self.assertNotEqual(next_batch.card.id, original.id)
                self.assertEqual(session.reads, 2)

    async def test_stale_photo_text_overlay_or_pair_is_blocked_before_click(self):
        disabled = feed(edit=lambda root, front: next(el for el in front
            if el.get('resource-id') == LIKE).set('enabled', 'false'))
        for stale in (feed(photo='changed'), feed(text='Changed bio'), feed(edit=overlay), disabled):
            with self.subTest(stale=stale.xml[-100:]):
                session = Session(guard=stale)
                adapter = session.adapter()
                card = (await adapter.poll()).card
                with self.assertRaises(ActionNotSent):
                    await adapter.react(card.id, Reaction.LIKE)
                self.assertEqual(session.clicked, [])

    async def test_sdk_ack_photo_carousel_and_duplicate_text_do_not_confirm_reaction(self):
        for after in ((feed(),), (feed(photo='carousel'),), (feed(text='Updated same profile'),),
                      (AndroidSnapshotChanged('Animation'), feed(photo='carousel'))):
            with self.subTest(after=len(after)):
                session = Session(after=after)
                adapter = session.adapter()
                card = (await adapter.poll()).card
                with self.assertRaises(ActionUncertain):
                    await adapter.react(card.id, Reaction.LIKE)
                self.assertAlmostEqual(session.time, 1)
                with self.assertRaises(ActionUncertain):
                    await adapter.react(card.id, Reaction.LIKE)
                self.assertEqual(len(session.clicked), 1)

    async def test_click_error_or_modal_after_click_is_uncertain_and_never_repeated(self):
        for kwargs in ({'click_error': ConnectionError('Lost SDK acknowledgement')},
                       {'after': (feed(edit=overlay),)}):
            with self.subTest(kwargs=tuple(kwargs)):
                session = Session(**kwargs)
                adapter = session.adapter()
                card = (await adapter.poll()).card
                with self.assertRaises(ActionUncertain):
                    await adapter.react(card.id, Reaction.LIKE)
                if kwargs.get('after'):
                    await self._clear_modal(session, adapter)
                else:
                    await adapter.confirm_manual_check()
                with self.assertRaises(ActionUncertain):
                    await adapter.react(card.id, Reaction.LIKE)
                self.assertEqual(len(session.clicked), 1)

    async def _clear_modal(self, session, adapter):
        session.current = feed()
        await adapter.confirm_manual_check()

    async def test_uncertain_action_latches_even_if_same_profile_changes_photo(self):
        session = Session(after=(feed(photo='carousel'),))
        adapter = session.adapter()
        card = (await adapter.poll()).card
        with self.assertRaises(ActionUncertain):
            await adapter.react(card.id, Reaction.LIKE)
        await adapter.confirm_manual_check()
        changed = (await adapter.poll()).card
        self.assertNotEqual(changed.id, card.id)
        self.assertFalse(changed.actionable)
        with self.assertRaises(ActionUncertain):
            await adapter.react(changed.id, Reaction.LIKE)
        self.assertEqual(len(session.clicked), 1)

    async def test_nested_unknown_modal_or_control_is_manual(self):
        def nested(root, front):
            overlay(front, front, 'Buy Premium')
        def extra_unlabelled(root, front):
            el = ET.SubElement(front, 'android.view.View', {
                'package': 'com.twinby', 'class': 'android.view.View',
                'clickable': 'true', 'displayed': 'true', 'enabled': 'true',
                'bounds': '[100,600][800,1000]',
            })
        for edit in (nested, extra_unlabelled):
            with self.subTest(edit=edit.__name__), self.assertRaises(ManualCheckRequired):
                await Session(feed(edit=edit)).adapter().poll()

    async def test_overlay_cannot_hide_inside_known_header_or_navigation(self):
        def header(root, front):
            parent = next(el for el in root.iter() if el.get('content-desc') == 'Filters')
            overlay(parent, front, 'Buy Premium')
        def navigation(root, front):
            parent = next(el for el in root.iter() if el.get('content-desc') == 'Лайки\nTab 2 of 5')
            overlay(parent, front, 'Buy Premium')
        for edit in (header, navigation):
            with self.subTest(edit=edit.__name__), self.assertRaises(ManualCheckRequired):
                await Session(feed(edit=edit)).adapter().poll()

    async def test_guard_notice_is_preserved_on_proven_unsent_action(self):
        session = Session(guard=feed(edit=lambda root, front: overlay(root, front, 'Лимит лайков')))
        adapter = session.adapter(stop_phrase='лимит лайков')
        card = (await adapter.poll()).card
        with self.assertRaises(ActionNotSent) as raised:
            await adapter.react(card.id, Reaction.LIKE)
        self.assertEqual(len(raised.exception.messages), 1)
        self.assertIn('Лимит лайков', raised.exception.messages[0].text)
        self.assertEqual(session.clicked, [])

    async def test_proven_unsent_attempt_can_be_reobserved_and_safely_retried(self):
        session = Session(click_error=ActionNotSent('No activation'))
        adapter = session.adapter()
        card = (await adapter.poll()).card
        with self.assertRaises(ActionNotSent):
            await adapter.react(card.id, Reaction.DISLIKE)
        session.click_error = None
        session.after.append(feed(text='Next card', name='Ольга, 28', photo='next'))
        card = (await adapter.poll()).card
        await adapter.react(card.id, Reaction.DISLIKE)
        self.assertEqual(len(session.clicked), 1)

    async def test_unknown_id_invalid_reaction_and_advance_never_activate_anything(self):
        session = Session()
        adapter = session.adapter()
        card = (await adapter.poll()).card
        with self.assertRaises(ActionNotSent):
            await adapter.react('unknown', Reaction.LIKE)
        with self.assertRaises(ValueError):
            await adapter.react(card.id, 'superlike')
        with self.assertRaises(ManualCheckRequired):
            await adapter.advance('whatever', 'Закрыть')
        self.assertEqual(session.clicked, [])

    async def test_application_counts_filters_and_delays_only_confirmed_native_outcomes(self):
        second = feed(text='Читаю книги', name='Елена, 27', photo='second')
        third = feed(text='Люблю театр', name='Ольга, 28', photo='third')
        session = Session(feed(text='КУРЮ'), after=(second, second, second, third))
        adapter = session.adapter()
        settings = Settings(match_phrase='', like_limit=1, require_bot_phrases=False,
                            excluded_words=('курю',), reaction_delay=.5,
                            poll_interval=.25, idle_timeout=2)
        report = await run_session(adapter, settings, clock=lambda: session.time, sleep=session.sleep)
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.COMPLETED, 1, 1, 0))
        self.assertEqual(session.clicked, [(DISLIKE, .5), (LIKE, 1.0)])

    async def test_application_does_not_count_unconfirmed_sdk_click(self):
        session = Session()
        adapter = session.adapter()
        settings = Settings(match_phrase='', like_limit=1, require_bot_phrases=False,
                            reaction_delay=.25, poll_interval=.25, idle_timeout=1)
        report = await run_session(adapter, settings, clock=lambda: session.time, sleep=session.sleep)
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.UNCERTAIN, 0, 0))
        self.assertEqual(len(session.clicked), 1)

    async def test_application_profile_bio_phrases_do_not_block_or_count_notifications(self):
        session = Session(feed(text='У вас мэтч, лимит'), after=(
            feed(text='Следующая анкета', name='Елена, 27', photo='second'),))
        adapter = session.adapter(match_phrase='мэтч', stop_phrase='лимит')
        settings = Settings(match_phrase='мэтч', stop_phrase='лимит', like_limit=1,
                            require_bot_phrases=False, reaction_delay=.25,
                            poll_interval=.25, idle_timeout=1)
        report = await run_session(adapter, settings, clock=lambda: session.time, sleep=session.sleep)
        self.assertEqual((report.status, report.likes, report.matches), (RunStatus.COMPLETED, 1, 0))
