import asyncio
import unittest
from collections import deque
from datetime import datetime, timezone

from auto_liker.application import run_session
from auto_liker.domain import (
    ActionNotSent, ActionUncertain, AdapterError, Batch, Continuation, FeedExhausted, IncomingLikeProfile, ManualCheckRequired, Message, RateLimited,
    Reaction, RunStatus, Settings,
)


def card(message_id, text=""):
    return Message(message_id, text, has_photo=True, actionable=True)


def settings(**overrides):
    values = dict(match_phrase="вы понравились", like_limit=1,
                  excluded_words=("курю", "ищу СПОНСОРА"), reaction_delay=1,
                  poll_interval=0.5, idle_timeout=2)
    values.update(overrides)
    return Settings(**values)


class ScriptedChat:
    def __init__(self, *events, reaction_errors=(), advance_errors=(), verification_error=None):
        self.events = deque(events)
        self.reaction_errors = deque(reaction_errors)
        self.advance_errors = deque(advance_errors)
        self.verification_error = verification_error
        self.time = 0.0
        self.card = None
        self.continuation = None
        self.incoming_likes = ()
        self.incoming_like_pending = False
        self.attempts = []
        self.advances = []
        self.confirmations = 0

    async def poll(self):
        if self.events:
            event = self.events.popleft()
            if isinstance(event, BaseException):
                raise event
            self.card = event.card
            self.continuation = event.continuation
            self.incoming_likes = event.incoming_likes
            self.incoming_like_pending = event.incoming_like_pending
            return event
        return Batch((), self.card, self.continuation, self.incoming_likes, self.incoming_like_pending)

    async def react(self, message_id, reaction):
        self.attempts.append((message_id, reaction, self.time))
        if self.reaction_errors:
            error = self.reaction_errors.popleft()
            if error is not None:
                raise error

    async def advance(self, continuation_id, label):
        self.advances.append((continuation_id, label, self.time))
        if self.advance_errors:
            raise self.advance_errors.popleft()

    async def confirm_manual_check(self):
        self.confirmations += 1
        if self.verification_error:
            raise self.verification_error

    async def sleep(self, seconds):
        assert seconds > 0
        self.time += seconds

    async def run(self, *, wall_clock=None, **overrides):
        timing = {} if wall_clock is None else {"wall_clock": wall_clock}
        return await run_session(self, settings(**overrides), clock=lambda: self.time,
                                 sleep=self.sleep, **timing)


class SettingsTest(unittest.TestCase):
    def test_verified_profile_biography_cannot_be_a_limit_notification(self):
        options = settings(stop_phrase="Лайки закончились?")
        profile = Message("profile", "Лайки закончились?", is_profile=True, stop_confirmed=True)
        self.assertFalse(options.is_current_stop(profile, datetime.now(timezone.utc)))

    def test_adapter_probe_result_takes_precedence_over_calendar_date(self):
        options = settings(stop_phrase="Лайки закончились?")
        now = datetime(2026, 11, 19, 21, 0, 10, tzinfo=timezone.utc)
        for sent_at in (None, now, datetime(2026, 11, 20, 9, tzinfo=timezone.utc)):
            with self.subTest(sent_at=sent_at):
                self.assertFalse(options.is_current_stop(Message(
                    "previous", "Лайки закончились?", sent_at=sent_at, stop_confirmed=False), now))
        # A verified response within the allowed clock tolerance can cross midnight.
        verified = Message("reply", "Лайки закончились?",
                           sent_at=datetime(2026, 11, 19, 20, 59, 59, tzinfo=timezone.utc),
                           stop_confirmed=True)
        self.assertTrue(options.is_current_stop(verified, now))
        self.assertFalse(options.is_current_stop(Message(
            "out", "Лайки закончились?", incoming=False, stop_confirmed=True), now))
        self.assertFalse(options.is_current_stop(Message(
            "ordinary", "Анна, 25", stop_confirmed=True), now))

    def test_current_daily_limit_uses_moscow_calendar_date(self):
        options = settings(stop_phrase="Лайки закончились?")
        now = datetime(2026, 11, 18, 21, 10, tzinfo=timezone.utc)  # 19 ноября в Москве.
        yesterday = Message("old", "Лайки закончились?",
                            sent_at=datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc))
        today = Message("today", "Лайки закончились?",
                        sent_at=datetime(2026, 11, 18, 21, 0, tzinfo=timezone.utc))
        self.assertFalse(options.is_current_stop(yesterday, now))
        self.assertTrue(options.is_current_stop(today, now))
        self.assertTrue(settings(stop_phrase="Лайки закончились?", timezone_name="UTC")
                        .is_current_stop(yesterday, now))

    def test_unknown_naive_and_future_limit_dates_still_stop(self):
        options = settings(stop_phrase="Лайки закончились?")
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        for sent_at in (None, datetime(2026, 11, 18, 9),
                        datetime(2026, 11, 20, 9, tzinfo=timezone.utc)):
            with self.subTest(sent_at=sent_at):
                self.assertTrue(options.is_current_stop(
                    Message("limit", "Лайки закончились?", sent_at=sent_at), now))
        self.assertFalse(options.is_current_stop(Message("out", "Лайки закончились?",
                                                         incoming=False, sent_at=now), now))
        self.assertFalse(options.is_current_stop(Message("ordinary", "Остались лайки", sent_at=now), now))

    def test_invalid_timezone_is_rejected(self):
        for name in ("Unknown/Timezone", "", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                settings(timezone_name=name)

    def test_invalid_configuration_is_rejected_before_login(self):
        for options in ({"match_phrase": " \t"}, {"like_limit": 0}, {"like_limit": 1.5},
                        {"reaction_delay": 0}, {"reaction_delay": float("nan")},
                        {"poll_interval": 0}, {"idle_timeout": float("inf")}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                settings(**options)

    def test_unlimited_run_requires_a_nonempty_stop_phrase(self):
        for phrase in ("", " \t", None, 123):
            with self.subTest(phrase=phrase), self.assertRaises(ValueError):
                settings(like_limit=None, stop_phrase=phrase)

    def test_stop_phrase_is_normalized_and_numeric_quota_is_optional(self):
        options = Settings(match_phrase="Есть взаимная симпатия!",
                           stop_phrase="Лайки закончились?")
        self.assertIsNone(options.like_limit)
        self.assertTrue(options.is_stop("На сегодня ЛАЙКИ\n закончились? Приходи завтра"))
        self.assertFalse(options.is_stop("Лайки остались"))
        self.assertFalse(settings().is_stop("Лайки закончились?"))


class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_exhausted_feed_reports_available_reactions_without_wait_or_manual_prompt(self):
        chat = ScriptedChat(*([Batch((), card("first"))] * 3), FeedExhausted("Нет анкет в выбранном радиусе."))
        report = await chat.run(like_limit=2)
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.EXHAUSTED, 1, 0))
        self.assertEqual(chat.attempts, [("first", Reaction.LIKE, 1)])
        self.assertEqual(chat.confirmations, 0)
        self.assertIn("радиусе", report.detail)

    async def test_verified_profile_notification_words_do_not_block_reaction_or_inflate_report(self):
        profile = Message("native-profile", "Вы понравились. Лайки закончились? Люблю книги.",
                          has_photo=True, actionable=True, is_profile=True)
        chat = ScriptedChat(*([Batch((profile,), profile)] * 3), Batch((), None))
        report = await chat.run(stop_phrase="Лайки закончились?")
        self.assertEqual(chat.attempts, [("native-profile", Reaction.LIKE, 1)])
        self.assertEqual((report.status, report.likes, report.matches), (RunStatus.COMPLETED, 1, 0))

    async def test_unverified_current_limit_allows_delayed_probe_then_verified_reply_reports(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        old = Message("previous", "Лайки закончились?", sent_at=now, stop_confirmed=False)
        restart = Continuation("restart", "1")
        match = Message("match", "Вы понравились", sent_at=now)
        limit = Message("reply", "Лайки закончились?", sent_at=now, stop_confirmed=True)
        chat = ScriptedChat(
            Batch((old,), None, restart), Batch((old,), None, restart), Batch((), None, restart),
            Batch((match, limit), None),
        )
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?", wall_clock=lambda: now)
        self.assertEqual(chat.advances, [("restart", "1", 1)])
        self.assertEqual(chat.attempts, [])
        self.assertEqual((report.status, report.likes, report.matches), (RunStatus.RATE_LIMITED, 0, 1))
        self.assertIn("Лайки закончились?", report.detail)

    async def test_stale_probe_reply_does_not_block_likes_or_discard_matches(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        stale = Message("previous", "Лайки закончились?", sent_at=now, stop_confirmed=False)
        restart = Continuation("restart", "1")
        photo = card("new-profile")
        chat = ScriptedChat(
            Batch((stale,), None, restart), Batch((), None, restart), Batch((), None, restart),
            Batch((stale, Message("match", "Вы понравились")), photo),
        )
        report = await chat.run(stop_phrase="Лайки закончились?", wall_clock=lambda: now)
        self.assertEqual(chat.advances, [("restart", "1", 1)])
        self.assertEqual(chat.attempts, [("new-profile", Reaction.LIKE, 2)])
        self.assertEqual((report.status, report.likes, report.matches), (RunStatus.COMPLETED, 1, 1))

    async def test_unverified_limit_attached_to_error_does_not_misreport_daily_limit(self):
        stale = Message("previous", "Лайки закончились?", stop_confirmed=False)
        chat = ScriptedChat(AdapterError("Не удалось определить время нового ответа", messages=(stale,)))
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?")
        self.assertEqual(report.status, RunStatus.ERROR)
        self.assertIn("время", report.detail)

    async def test_incoming_like_finishes_bound_question_with_like_then_resumes_word_filter(self):
        forced = Message("question", "КУРЮ", has_photo=True, actionable=True, force_like=True)
        reveal = Continuation("reveal", "Посмотреть", kind="incoming_likes")
        liker = IncomingLikeProfile("liker", "Анна, 25", "https://t.me/anna", ("/tmp/anna.jpg",))
        normal = card("normal", "КУРЮ")
        accepted = card("accepted", "Читаю")
        chat = ScriptedChat(
            *([Batch((), forced, incoming_like_pending=True)] * 3),
            *([Batch((), None, reveal, incoming_like_pending=True)] * 3),
            Batch((), normal, incoming_likes=(liker,)), Batch((), normal), Batch((), normal),
            Batch((), accepted), Batch((), accepted), Batch((), accepted), Batch((), None),
        )
        report = await chat.run(like_limit=2)
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.COMPLETED, 2, 1))
        self.assertEqual([attempt[:2] for attempt in chat.attempts],
                         [("question", Reaction.LIKE), ("normal", Reaction.DISLIKE),
                          ("accepted", Reaction.LIKE)])
        self.assertEqual(chat.advances, [("reveal", "Посмотреть", 2)])
        self.assertEqual(report.incoming_likes, (liker,))
        self.assertEqual(report.matches, 0)

    async def test_incoming_like_profile_updates_merge_without_duplicate_people_or_photos(self):
        initial = IncomingLikeProfile("one", photo_paths=("/tmp/one.jpg", "/tmp/one.jpg"))
        enriched = IncomingLikeProfile("one", "Анна, 25", "https://t.me/anna",
                                      ("/tmp/one.jpg", "/tmp/two.jpg"))
        other = IncomingLikeProfile("two", "Ирина, 27")
        chat = ScriptedChat(
            Batch((), None, incoming_likes=(initial, other)),
            Batch((), None, incoming_likes=(enriched, initial, IncomingLikeProfile(""))),
        )
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.IDLE)
        self.assertEqual(report.incoming_likes,
                         (IncomingLikeProfile("one", "Анна, 25", "https://t.me/anna",
                                              ("/tmp/one.jpg", "/tmp/two.jpg")), other))

    async def test_like_cap_allows_pending_reveal_navigation_but_no_next_reaction(self):
        photo = card("p")
        reveal = Continuation("reveal", "Посмотреть", kind="incoming_likes")
        liker = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")
        chat = ScriptedChat(
            Batch((), photo), Batch((), photo), Batch((), photo),
            *([Batch((), None, reveal, incoming_like_pending=True)] * 3),
            Batch((), card("next"), incoming_likes=(liker,)),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 1))
        self.assertEqual(report.incoming_likes, (liker,))
        self.assertEqual(chat.advances, [("reveal", "Посмотреть", 2)])
        self.assertEqual([attempt[:2] for attempt in chat.attempts], [("p", Reaction.LIKE)])

    async def test_like_cap_returns_partial_capture_when_pending_flow_requires_another_heart(self):
        photo = card("p")
        forced = Message("question", "КУРЮ", actionable=True, force_like=True)
        partial = IncomingLikeProfile("liker", photo_paths=("/tmp/liker.jpg",))
        chat = ScriptedChat(
            Batch((), photo), Batch((), photo), Batch((), photo),
            Batch((), forced, incoming_likes=(partial,), incoming_like_pending=True),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.COMPLETED, 1, 0))
        self.assertEqual(report.incoming_likes, (partial,))
        self.assertEqual(chat.time, 1)
        self.assertEqual(len(chat.attempts), 1)

    async def test_like_cap_waits_for_readonly_capture_without_reacting_or_hanging(self):
        photo = card("p")
        partial = IncomingLikeProfile("liker", photo_paths=("/tmp/liker.jpg",))
        chat = ScriptedChat(
            Batch((), photo), Batch((), photo), Batch((), photo),
            Batch((), None, incoming_like_pending=True),
            Batch((), None, incoming_likes=(partial,), incoming_like_pending=True),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 1))
        self.assertEqual(report.incoming_likes, (partial,))
        self.assertEqual(chat.time, 3)
        self.assertEqual(len(chat.attempts), 1)

    async def test_incoming_like_pending_never_overrides_daily_stop(self):
        forced = Message("question", "КУРЮ", actionable=True, force_like=True)
        liker = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")
        chat = ScriptedChat(Batch((Message("limit", "Лайки закончились?"),), forced,
                                  Continuation("reveal", "Посмотреть", kind="incoming_likes"),
                                  (liker,), True))
        report = await chat.run(stop_phrase="Лайки закончились?")
        self.assertEqual(report.status, RunStatus.RATE_LIMITED)
        self.assertEqual(report.incoming_likes, (liker,))
        self.assertEqual((chat.attempts, chat.advances), ([], []))

    async def test_profile_captures_attached_to_poll_errors_are_preserved(self):
        initial = IncomingLikeProfile("liker", photo_paths=("/tmp/liker.jpg",))
        final = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")
        for error, expected in ((AdapterError, RunStatus.ERROR), (RateLimited, RunStatus.RATE_LIMITED)):
            with self.subTest(error=error):
                chat = ScriptedChat(Batch((), None, incoming_likes=(initial,)),
                                    error("Остановка", incoming_likes=(final,)))
                report = await chat.run()
                self.assertEqual(report.status, expected)
                self.assertEqual(report.incoming_likes,
                                 (IncomingLikeProfile("liker", telegram_url="https://t.me/anna",
                                                      photo_paths=("/tmp/liker.jpg",)),))

    async def test_profile_captures_survive_uncertainty_and_interrupt_without_retry(self):
        initial = IncomingLikeProfile("liker", photo_paths=("/tmp/liker.jpg",))
        final = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")
        for error, expected in ((ActionUncertain("Нет подтверждения", incoming_likes=(initial,)),
                                 RunStatus.UNCERTAIN),
                                (asyncio.CancelledError(), RunStatus.INTERRUPTED)):
            with self.subTest(status=expected):
                chat = ScriptedChat(
                    Batch((), card("p"), incoming_likes=(initial,)),
                    Batch((), card("p")), Batch((), card("p")),
                    AdapterError("Связь потеряна", incoming_likes=(final,)),
                    reaction_errors=(error,),
                )
                report = await chat.run()
                self.assertEqual(report.status, expected)
                self.assertEqual(report.likes, 0)
                self.assertEqual(report.incoming_likes,
                                 (IncomingLikeProfile("liker", telegram_url="https://t.me/anna",
                                                      photo_paths=("/tmp/liker.jpg",)),))
                self.assertEqual(len(chat.attempts), 1)

    async def test_profile_captures_attached_to_manual_check_are_preserved(self):
        liker = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")
        chat = ScriptedChat(ManualCheckRequired("Проверка", incoming_likes=(liker,)),
                            Batch((), card("p")))
        report = await chat.run()
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 1))
        self.assertEqual(report.incoming_likes, (liker,))
        self.assertEqual(chat.confirmations, 1)

    async def test_first_poll_interrupt_preserves_already_observed_messages_and_profiles(self):
        notice = Message("match", "Вы понравились")
        liker = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")
        for error in (asyncio.CancelledError(), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                error.messages = (notice, notice)
                error.incoming_likes = (liker,)
                chat = ScriptedChat(error)
                report = await chat.run()
                self.assertEqual((report.status, report.likes, report.matches),
                                 (RunStatus.INTERRUPTED, 0, 1))
                self.assertEqual(report.incoming_likes, (liker,))
                self.assertEqual((chat.attempts, chat.advances), ([], []))

    async def test_drain_timeout_preserves_partial_data_on_cancellation_cause(self):
        notice = Message("match", "Вы понравились")
        liker = IncomingLikeProfile("liker", telegram_url="https://t.me/anna")

        class CaptureChat(ScriptedChat):
            async def poll(self):
                if self.events:
                    return await super().poll()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as exc:
                    exc.messages = (notice,)
                    exc.incoming_likes = (liker,)
                    raise

        for click_error, expected in ((ActionUncertain("Нет подтверждения"), RunStatus.UNCERTAIN),
                                      (asyncio.CancelledError(), RunStatus.INTERRUPTED)):
            with self.subTest(status=expected):
                chat = CaptureChat(Batch((), card("p")), Batch((), card("p")), Batch((), card("p")),
                                   reaction_errors=(click_error,))
                report = await chat.run(idle_timeout=0.01)
                self.assertEqual((report.status, report.likes, report.matches), (expected, 0, 1))
                self.assertEqual(report.incoming_likes, (liker,))
                self.assertEqual(len(chat.attempts), 1)
                self.assertIn("Не удалось дочитать последние уведомления", report.detail)

    async def test_old_limit_allows_restart_then_current_limit_ends_with_confirmed_counts(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        old = Message("old", "Лайки закончились?",
                      sent_at=datetime(2026, 11, 18, 18, tzinfo=timezone.utc))
        restart = Continuation("restart", "1")
        photo = card("p")
        current = Message("today", "Лайки закончились?", sent_at=now)
        match = Message("match", "Вы понравились", sent_at=now)
        chat = ScriptedChat(
            Batch((old,), None, restart), Batch((), None, restart), Batch((), None, restart),
            Batch((), photo), Batch((), photo), Batch((), photo), Batch((current, match), None),
        )
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?", wall_clock=lambda: now)
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 0, 1))
        self.assertEqual(chat.advances, [("restart", "1", 1)])
        self.assertEqual(chat.attempts, [("p", Reaction.LIKE, 2)])

    async def test_old_limit_card_without_restart_button_is_not_liked(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        old = Message("old", "Лайки закончились?", actionable=True,
                      sent_at=datetime(2026, 11, 18, 18, tzinfo=timezone.utc))
        chat = ScriptedChat(Batch((), old))
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?", wall_clock=lambda: now)
        self.assertEqual((report.status, report.likes), (RunStatus.IDLE, 0))
        self.assertEqual(chat.attempts, [])

    async def test_old_stop_phrase_during_delay_does_not_cancel_current_profile(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        old = Message("old", "Лайки закончились?",
                      sent_at=datetime(2026, 11, 18, 18, tzinfo=timezone.utc))
        photo = card("p")
        chat = ScriptedChat(Batch((), photo), Batch((old,), photo))
        report = await chat.run(stop_phrase="Лайки закончились?", wall_clock=lambda: now)
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 1))

    async def test_old_stop_phrase_attached_to_error_does_not_report_current_daily_limit(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        old = Message("old", "Лайки закончились?",
                      sent_at=datetime(2026, 11, 18, 18, tzinfo=timezone.utc))
        chat = ScriptedChat(AdapterError("Диалог изменился", messages=(old,)))
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?", wall_clock=lambda: now)
        self.assertEqual(report.status, RunStatus.ERROR)
        self.assertEqual(report.detail, "Диалог изменился")

    async def test_current_unknown_and_future_limit_prevent_restart(self):
        now = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        for sent_at in (now, None, datetime(2026, 11, 20, 9, tzinfo=timezone.utc)):
            with self.subTest(sent_at=sent_at):
                limit = Message("limit", "Лайки закончились?", sent_at=sent_at)
                chat = ScriptedChat(Batch((limit,), None, Continuation("restart", "1")))
                report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?", wall_clock=lambda: now)
                self.assertEqual(report.status, RunStatus.RATE_LIMITED)
                self.assertEqual(chat.advances, [])

    async def test_unlimited_run_passes_ten_likes_and_stops_on_incoming_phrase(self):
        events = []
        for index in range(12):
            photo = card(str(index))
            events.extend((Batch((), photo), Batch((), photo), Batch((), photo)))
        notice = Message("n", "Вы понравились")
        exhausted = Message("limit", "На сегодня ЛАЙКИ\nзакончились? Возвращайся завтра.")
        events.append(Batch((notice, notice, exhausted), card("stale"),
                            Continuation("ad", "Анкеты в VK")))
        chat = ScriptedChat(*events)
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.RATE_LIMITED, 12, 0, 1))
        self.assertEqual(len(chat.attempts), 12)
        self.assertEqual(chat.advances, [])
        self.assertIn("Лайки закончились?", report.detail)

    async def test_stop_phrase_precedes_stale_card_and_continuation_at_start(self):
        for batch in (
            Batch((Message("limit", "Лайки закончились?"),), card("stale"),
                  Continuation("ad", "Анкеты в VK")),
            Batch((), card("limit", "Лайки закончились?")),
        ):
            with self.subTest(batch=batch):
                chat = ScriptedChat(batch)
                report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?")
                self.assertEqual((report.status, report.likes, chat.time),
                                 (RunStatus.RATE_LIMITED, 0, 0))
                self.assertEqual(chat.attempts, [])
                self.assertEqual(chat.advances, [])

    async def test_stop_phrase_arriving_during_delay_prevents_click(self):
        photo = card("p")
        chat = ScriptedChat(Batch((), photo),
                            Batch((Message("limit", "Лайки закончились?"),), photo))
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, chat.time), (RunStatus.RATE_LIMITED, 0.5))
        self.assertEqual(chat.attempts, [])

    async def test_outgoing_stop_phrase_does_not_end_session(self):
        photo = card("p")
        chat = ScriptedChat(Batch((Message("out", "Лайки закончились?", incoming=False),), photo))
        report = await chat.run(stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 1))

    async def test_stop_after_final_confirmed_like_keeps_count_and_reports_daily_limit(self):
        photo = card("p")
        chat = ScriptedChat(Batch((), photo), Batch((), photo), Batch((), photo),
                            Batch((Message("limit", "Лайки закончились?"),
                                   Message("n", "Вы понравились")), None))
        report = await chat.run(stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, report.likes, report.matches),
                         (RunStatus.RATE_LIMITED, 1, 1))
        self.assertEqual(len(chat.attempts), 1)

    async def test_stop_phrase_attached_to_manual_check_ends_without_prompt(self):
        chat = ScriptedChat(ManualCheckRequired("Открыто окно", messages=(
            Message("limit", "Лайки закончились?"), Message("n", "Вы понравились"))))
        prompts = []

        async def prompt(reason):
            prompts.append(reason)

        report = await run_session(chat, settings(like_limit=None, stop_phrase="Лайки закончились?"),
                                   clock=lambda: chat.time, sleep=chat.sleep, on_manual_check=prompt)
        self.assertEqual((report.status, report.matches), (RunStatus.RATE_LIMITED, 1))
        self.assertEqual((prompts, chat.confirmations, chat.attempts), ([], 0, []))

    async def test_stop_phrase_attached_to_poll_error_preserves_notifications(self):
        chat = ScriptedChat(AdapterError("Состояние изменилось", messages=(
            Message("limit", "Лайки закончились?"), Message("n", "Вы понравились"))))
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, report.matches), (RunStatus.RATE_LIMITED, 1))
        self.assertIn("Лайки закончились?", report.detail)
        self.assertEqual(chat.attempts, [])

    async def test_stop_phrase_after_uncertain_click_keeps_uncertainty_without_retry(self):
        photo = card("p")
        chat = ScriptedChat(
            Batch((), photo), Batch((), photo), Batch((), photo),
            Batch((Message("n", "Вы понравились"),), card("next")),
            reaction_errors=(ActionUncertain("Нет подтверждения", messages=(
                Message("limit", "Лайки закончились?"),)),),
        )
        report = await chat.run(like_limit=None, stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, report.likes, report.matches),
                         (RunStatus.UNCERTAIN, 0, 1))
        self.assertEqual(len(chat.attempts), 1)
        self.assertIn("Нет подтверждения", report.detail)
        self.assertIn("Лайки закончились?", report.detail)

    async def test_continuation_precedes_card_without_spending_reaction_budget(self):
        progress = Continuation("ad", "Анкеты в VK")
        old, new = card("old"), card("new")
        first = Message("n1", "Вы понравились")
        second = Message("n2", "Вы понравились")
        last = Message("n3", "Вы понравились")
        chat = ScriptedChat(
            Batch((first,), old, progress), Batch((first,), old, progress),
            Batch((), old, progress), Batch((second,), new), Batch((), new),
            Batch((), new), Batch((last,), None),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.COMPLETED, 1, 0, 3))
        self.assertEqual(chat.advances, [("ad", "Анкеты в VK", 1)])
        self.assertEqual(chat.attempts, [("new", Reaction.LIKE, 2)])

    async def test_confirmed_continuation_version_is_never_repeated(self):
        progress = Continuation("ad", "Анкеты в VK")
        chat = ScriptedChat(Batch((), card("old"), progress))
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.IDLE)
        self.assertEqual((report.likes, report.dislikes), (0, 0))
        self.assertEqual(chat.advances, [("ad", "Анкеты в VK", 1)])
        self.assertEqual(chat.attempts, [])

    async def test_new_continuation_version_waits_for_its_own_delay(self):
        first = Continuation("ad-v1", "Анкеты в VK")
        second = Continuation("ad-v2", "Анкеты в VK")
        chat = ScriptedChat(
            Batch((), None, first), Batch((), None, first), Batch((), None, first),
            Batch((), None, second),
        )
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.IDLE)
        self.assertEqual(chat.advances,
                         [("ad-v1", "Анкеты в VK", 1), ("ad-v2", "Анкеты в VK", 2)])

    async def test_uncertain_or_interrupted_continuation_drains_notifications_without_retry(self):
        progress = Continuation("ad", "Анкеты в VK")
        for error, expected in ((ActionUncertain("Нет подтверждения"), RunStatus.UNCERTAIN),
                                (asyncio.CancelledError(), RunStatus.INTERRUPTED)):
            with self.subTest(status=expected):
                chat = ScriptedChat(
                    Batch((), None, progress), Batch((), None, progress),
                    Batch((), None, progress), Batch((Message("n", "Вы понравились"),), card("next")),
                    advance_errors=(error,),
                )
                report = await chat.run()
                self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                                 (expected, 0, 0, 1))
                self.assertEqual(len(chat.advances), 1)
                self.assertEqual(chat.attempts, [])

    async def test_completed_like_budget_ends_before_an_advertisement_transition(self):
        photo = card("p")
        progress = Continuation("ad", "Анкеты в VK")
        chat = ScriptedChat(
            Batch((), photo), Batch((), photo), Batch((), photo),
            Batch((Message("n", "Вы понравились"),), None, progress),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.matches),
                         (RunStatus.COMPLETED, 1, 1))
        self.assertEqual(chat.advances, [])

    async def test_text_only_profiles_follow_the_same_word_filter_and_like_budget(self):
        excluded = Message("text1", "Ирина, 25, Москва. КУРЮ", actionable=True)
        accepted = Message("text2", "Ян, 100, Казань. Читаю", actionable=True)
        chat = ScriptedChat(
            Batch((), excluded), Batch((), excluded), Batch((), excluded),
            Batch((), accepted), Batch((), accepted), Batch((), accepted),
            Batch((), None),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.dislikes),
                         (RunStatus.COMPLETED, 1, 1))
        self.assertEqual(chat.attempts, [("text1", Reaction.DISLIKE, 1),
                                        ("text2", Reaction.LIKE, 2)])

    async def test_notifications_delivered_with_limit_still_count_once(self):
        notice = Message("n", "Вы понравились")
        chat = ScriptedChat(RateLimited("Лимит", messages=(notice, notice)))
        report = await chat.run()
        self.assertEqual((report.status, report.matches), (RunStatus.RATE_LIMITED, 1))
        self.assertEqual(chat.attempts, [])

    async def test_notifications_delivered_with_manual_check_are_preserved(self):
        notice = Message("n", "Вы понравились")
        chat = ScriptedChat(ManualCheckRequired("Проверка", messages=(notice,)),
                            Batch((notice,), card("p")))
        report = await chat.run()
        self.assertEqual((report.status, report.matches), (RunStatus.COMPLETED, 1))
        self.assertEqual(chat.confirmations, 1)

    async def test_notifications_attached_to_uncertain_click_survive_disconnect(self):
        notice = Message("n", "Вы понравились")
        chat = ScriptedChat(Batch((), card("p")), Batch((), card("p")),
                            Batch((), card("p")), AdapterError("Связь потеряна"),
                            reaction_errors=(ActionUncertain("Не подтверждено", messages=(notice,)),))
        report = await chat.run()
        self.assertEqual((report.status, report.matches), (RunStatus.UNCERTAIN, 1))
        self.assertEqual(len(chat.attempts), 1)

    async def test_edits_during_delay_and_notifications_through_last_click(self):
        first = card("p1", "Путешествую")
        first_edit = card("p1", "Ищу   спонсора!")
        second = card("p2", "Слова перекурю и ищу друзей")
        notice = Message("n1", "Ане Вы ПОНРАВИЛИСЬ.")
        second_notice = Message("n2", "Вы\nпонравились!")
        chat = ScriptedChat(
            Batch((first,), first),
            Batch((notice,), first),
            Batch((first_edit,), first_edit),
            Batch((notice, Message("out", notice.text, incoming=False)), first_edit),
            Batch((second,), second),
            Batch((), second),
            Batch((), second),
            Batch((second_notice,), None),
        )
        report = await chat.run()
        self.assertEqual(chat.attempts, [("p1", Reaction.DISLIKE, 1),
                                        ("p2", Reaction.LIKE, 2.5)])
        self.assertEqual((report.likes, report.dislikes, report.matches), (1, 1, 2))
        self.assertEqual(report.status, RunStatus.COMPLETED)

    async def test_idle_with_repeated_or_unrelated_messages_does_not_act(self):
        notice = card("n", "Вы понравились 1 человеку")
        chat = ScriptedChat(
            Batch((notice,), notice),
            Batch((Message("out", "Вы понравились", incoming=False),),
                  Message("out", "", has_photo=True, actionable=True, incoming=False)),
            Batch((), Message("t", "Обычный текст")),
            Batch((), Message("p", "Фото", has_photo=True)),
            Batch((notice,), None),
        )
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.IDLE)
        self.assertEqual(report.matches, 1)
        self.assertEqual(chat.attempts, [])
        self.assertEqual(chat.time, 2)

    async def test_repaint_of_accepted_card_does_not_repeat_action(self):
        photo = card("photo")
        chat = ScriptedChat(Batch((), photo))
        report = await chat.run(like_limit=2)
        self.assertEqual(report.status, RunStatus.IDLE)
        self.assertEqual(report.likes, 1)
        self.assertEqual(chat.attempts, [("photo", Reaction.LIKE, 1)])

    async def test_new_and_replaced_cards_wait_from_first_appearance(self):
        chat = ScriptedChat(Batch((), None), Batch((), None), Batch((), None),
                            Batch((), card("initial")), Batch((), card("replacement")))
        report = await chat.run(idle_timeout=3)
        self.assertEqual(report.status, RunStatus.COMPLETED)
        self.assertEqual(chat.attempts, [("replacement", Reaction.LIKE, 3)])

    async def test_manual_check_before_click_rechecks_current_card(self):
        old, new = card("old"), card("new", "КУРЮ.")
        chat = ScriptedChat(
            Batch((), old), Batch((), old), Batch((), old),
            Batch((), new), reaction_errors=(ManualCheckRequired(),),
        )
        report = await chat.run()
        self.assertEqual(chat.confirmations, 1)
        self.assertEqual([attempt[:2] for attempt in chat.attempts],
                         [("old", Reaction.LIKE), ("new", Reaction.DISLIKE)])
        self.assertEqual((report.likes, report.dislikes), (0, 1))
        self.assertEqual(report.status, RunStatus.IDLE)

    async def test_check_still_present_after_manual_confirmation_stops(self):
        chat = ScriptedChat(ManualCheckRequired(),
                            verification_error=ManualCheckRequired("Проверка осталась"))
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.ERROR)
        self.assertEqual(chat.confirmations, 1)
        self.assertEqual(chat.attempts, [])

    async def test_cli_receives_challenge_before_adapter_rechecks(self):
        chat = ScriptedChat(ManualCheckRequired("Подтвердите вход"), Batch((), card("p")))
        prompts = []

        async def prompt(reason):
            self.assertEqual(chat.confirmations, 0)
            prompts.append(reason)

        report = await run_session(chat, settings(), clock=lambda: chat.time,
                                   sleep=chat.sleep, on_manual_check=prompt)
        self.assertEqual(report.status, RunStatus.COMPLETED)
        self.assertEqual(prompts, ["Подтвердите вход"])

    async def test_uncertain_click_reads_new_notifications_once_without_reacting(self):
        photo = card("p")
        chat = ScriptedChat(Batch((), photo), Batch((), photo), Batch((), photo),
                            Batch((Message("n", "Вы понравились"),), card("next")),
                            reaction_errors=(ActionUncertain("Нет подтверждения"),))
        report = await chat.run()
        self.assertEqual((report.status, report.matches), (RunStatus.UNCERTAIN, 1))
        self.assertEqual(report.likes, 0)
        self.assertEqual(chat.attempts, [("p", Reaction.LIKE, 1)])

    async def test_proven_unsent_action_reobserves_replacement_with_full_delay_and_preserves_captures(self):
        old, replacement = card("old"), card("replacement")
        initial = IncomingLikeProfile("liker", text="Анна", photo_paths=("/tmp/first.jpg",))
        update = IncomingLikeProfile("liker", telegram_url="https://t.me/anna",
                                     photo_paths=("/tmp/second.jpg",))
        notice = Message("match", "Вы понравились")
        chat = ScriptedChat(
            Batch((), old, incoming_likes=(initial,)), Batch((), old), Batch((), old),
            Batch((notice,), replacement), Batch((), replacement), Batch((), replacement),
            reaction_errors=(ActionNotSent("Устаревшая карточка заблокирована",
                                          messages=(notice,), incoming_likes=(update,)),),
        )
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.dislikes, report.matches),
                         (RunStatus.COMPLETED, 1, 0, 1))
        self.assertEqual(chat.attempts, [("old", Reaction.LIKE, 1),
                                         ("replacement", Reaction.LIKE, 2.5)])
        self.assertEqual(report.incoming_likes,
                         (IncomingLikeProfile("liker", text="Анна", telegram_url="https://t.me/anna",
                                              photo_paths=("/tmp/first.jpg", "/tmp/second.jpg")),))

    async def test_repeated_proven_unsent_actions_stop_after_three_attempts(self):
        chat = ScriptedChat(Batch((), card("p")), reaction_errors=tuple(
            ActionNotSent("Устаревшая карточка заблокирована") for _ in range(3)))
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.ERROR, 0, 0))
        self.assertEqual(chat.attempts, [("p", Reaction.LIKE, 1),
                                         ("p", Reaction.LIKE, 2.5), ("p", Reaction.LIKE, 4)])
        self.assertIn("3", report.detail)
        self.assertIn("не отправлено", report.detail)
        self.assertIn("Устаревшая карточка заблокирована", report.detail)

    async def test_confirmed_action_resets_proven_unsent_retry_count(self):
        first = Batch((), card("first"))
        second = Batch((), card("second"))
        chat = ScriptedChat(*([first] * 9), second, reaction_errors=(
            ActionNotSent("Заблокировано"), ActionNotSent("Заблокировано"), None,
            ActionNotSent("Заблокировано"), ActionNotSent("Заблокировано"), None,
        ))
        report = await chat.run(like_limit=2)
        self.assertEqual((report.status, report.likes), (RunStatus.COMPLETED, 2))
        self.assertEqual([target for target, _, _ in chat.attempts],
                         ["first", "first", "first", "second", "second", "second"])

    async def test_proven_unsent_continuation_is_reobserved_without_marking_it_complete(self):
        continuation = Continuation("next", "Продолжить")
        chat = ScriptedChat(Batch((), None, continuation),
                            advance_errors=(ActionNotSent("Устаревшая кнопка заблокирована"),))
        report = await chat.run()
        self.assertEqual((report.status, report.likes, report.dislikes), (RunStatus.IDLE, 0, 0))
        self.assertEqual(chat.advances, [("next", "Продолжить", 1), ("next", "Продолжить", 2.5)])

    async def test_stop_attached_to_proven_unsent_action_prevents_resync(self):
        stop = Message("stop", "Лайки закончились?")
        chat = ScriptedChat(Batch((), card("p")), reaction_errors=(
            ActionNotSent("Устаревшая карточка заблокирована", messages=(stop,)),))
        report = await chat.run(stop_phrase="Лайки закончились?")
        self.assertEqual((report.status, report.likes), (RunStatus.RATE_LIMITED, 0))
        self.assertEqual(chat.attempts, [("p", Reaction.LIKE, 1)])

    async def test_unreadable_notifications_do_not_erase_original_click_uncertainty(self):
        photo = card("p")
        chat = ScriptedChat(Batch((), photo), Batch((), photo), Batch((), photo),
                            AdapterError("Диалог закрыт"),
                            reaction_errors=(ActionUncertain("Нет подтверждения"),))
        report = await chat.run()
        self.assertEqual((report.status, report.likes), (RunStatus.UNCERTAIN, 0))
        self.assertIn("Нет подтверждения", report.detail)
        self.assertEqual(len(chat.attempts), 1)

    async def test_limit_uncertain_result_and_adapter_errors_stop_without_retry(self):
        photo = card("p")
        for error, expected in ((RateLimited("Лимит"), RunStatus.RATE_LIMITED),
                                (ActionUncertain("Нет подтверждения"), RunStatus.UNCERTAIN),
                                (AdapterError("Диалог закрыт"), RunStatus.ERROR)):
            with self.subTest(error=error):
                chat = ScriptedChat(Batch((Message("n", "Вы понравились"),), photo),
                                    reaction_errors=(error,))
                report = await chat.run()
                self.assertEqual(report.status, expected)
                self.assertEqual((report.likes, report.matches), (0, 1))
                self.assertEqual(len(chat.attempts), 1)
                self.assertIn(str(error), report.detail)

    async def test_interrupt_returns_counts_already_collected(self):
        photo = card("p")
        chat = ScriptedChat(Batch((Message("n", "Вы понравились"),), photo),
                            Batch((), photo), Batch((), photo), asyncio.CancelledError())
        report = await chat.run(like_limit=2)
        self.assertEqual(report.status, RunStatus.INTERRUPTED)
        self.assertEqual((report.likes, report.dislikes, report.matches), (1, 0, 1))

    async def test_interrupt_during_click_drains_notifications_without_another_reaction(self):
        photo = card("p")
        notice = Message("n", "Вы понравились")
        chat = ScriptedChat(Batch((), photo), Batch((), photo), Batch((), photo),
                            Batch((notice,), card("next")),
                            reaction_errors=(asyncio.CancelledError(),))
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.INTERRUPTED)
        self.assertEqual((report.likes, report.dislikes, report.matches), (0, 0, 1))
        self.assertEqual(chat.attempts, [("p", Reaction.LIKE, 1)])
        self.assertIn("Подтверждение последней реакции не получено", report.detail)

    async def test_final_drain_preserves_notifications_attached_to_an_error(self):
        photo = card("p")
        first_notice = Message("n0", "Вы понравились")
        last_notice = Message("n1", "Вы понравились")
        for click_error, expected_status in (
            (asyncio.CancelledError(), RunStatus.INTERRUPTED),
            (ActionUncertain("Нет подтверждения"), RunStatus.UNCERTAIN),
        ):
            with self.subTest(status=expected_status):
                chat = ScriptedChat(
                    Batch((first_notice,), photo), Batch((), photo), Batch((), photo),
                    AdapterError("Связь потеряна", messages=(first_notice, last_notice)),
                    reaction_errors=(click_error,),
                )
                report = await chat.run()
                self.assertEqual(report.status, expected_status)
                self.assertEqual((report.likes, report.matches), (0, 2))
                self.assertEqual(len(chat.attempts), 1)
                self.assertIn("Не удалось дочитать последние уведомления", report.detail)

    async def test_second_interrupt_during_final_drain_keeps_interrupted_report(self):
        photo = card("p")
        notice = Message("n", "Вы понравились")
        chat = ScriptedChat(
            Batch((notice,), photo), Batch((), photo), Batch((), photo),
            asyncio.CancelledError(), reaction_errors=(asyncio.CancelledError(),),
        )
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.INTERRUPTED)
        self.assertEqual((report.likes, report.dislikes, report.matches), (0, 0, 1))
        self.assertEqual(len(chat.attempts), 1)
        self.assertIn("Не удалось дочитать последние уведомления", report.detail)

    async def test_browser_disconnect_during_poll_keeps_partial_report(self):
        photo = card("p")
        chat = ScriptedChat(Batch((Message("n", "Вы понравились"),), photo),
                            Batch((), photo), Batch((), photo), ConnectionError())
        report = await chat.run(like_limit=2)
        self.assertEqual(report.status, RunStatus.ERROR)
        self.assertEqual((report.likes, report.matches), (1, 1))

    async def test_browser_disconnect_during_click_does_not_repeat_it(self):
        chat = ScriptedChat(Batch((), card("p")), reaction_errors=(ConnectionError(),))
        report = await chat.run()
        self.assertEqual(report.status, RunStatus.UNCERTAIN)
        self.assertEqual(report.likes, 0)
        self.assertEqual(chat.attempts, [("p", Reaction.LIKE, 1)])
