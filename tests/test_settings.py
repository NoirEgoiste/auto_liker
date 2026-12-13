import unittest
from unittest.mock import AsyncMock

from auto_liker.application import run_session
from auto_liker.domain import Batch, Message, RateLimited, Reaction, RunStatus, Settings


class NonBotSettingsTests(unittest.TestCase):
    def test_explicit_nonbot_mode_allows_adapter_managed_limits_without_bot_phrases(self):
        settings = Settings(match_phrase="", require_bot_phrases=False)
        self.assertIsNone(settings.like_limit)
        self.assertFalse(settings.is_match("Описание анкеты"))
        self.assertFalse(settings.is_match(""))
        self.assertFalse(settings.is_stop("Лайки закончились?"))
        self.assertEqual(settings.reaction_delay, 3)

    def test_nonbot_mode_keeps_filters_and_explicit_notification_phrases(self):
        settings = Settings(match_phrase="Взаимно", stop_phrase="Лимит",
                            require_bot_phrases=False, excluded_words=("курю",))
        self.assertTrue(settings.is_match("Это ВЗАИМНО!"))
        self.assertTrue(settings.is_stop("Дневной лимит"))
        self.assertEqual(settings.reaction_for("Иногда курю"), Reaction.DISLIKE)

    def test_bot_mode_remains_default_and_requires_notification_and_stop_condition(self):
        with self.assertRaises(ValueError):
            Settings(match_phrase="", like_limit=1)
        with self.assertRaises(ValueError):
            Settings(match_phrase="Взаимно")
        self.assertIs(Settings(match_phrase="Взаимно", like_limit=1).require_bot_phrases, True)

    def test_only_boolean_false_disables_bot_requirements(self):
        for value in (0, 1, None, "false", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings(match_phrase="", require_bot_phrases=value)

    def test_nonbot_mode_does_not_relax_other_validation(self):
        for values in ({"match_phrase": None}, {"stop_phrase": None}, {"like_limit": 0},
                       {"reaction_delay": 0}, {"timezone_name": "Unknown/Timezone"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                Settings(**{"match_phrase": "", "require_bot_phrases": False, **values})


class NonBotSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_nonbot_session_waits_default_delay_likes_and_stops_on_adapter_limit(self):
        port = AsyncMock()
        elapsed = 0
        card = Message("profile1", "Описание анкеты", has_photo=True, actionable=True)

        async def poll():
            if port.react.await_count:
                raise RateLimited("Дневной лимит VK Dating")
            return Batch((card,), card)

        async def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        port.poll.side_effect = poll
        report = await run_session(port, Settings(match_phrase="", require_bot_phrases=False),
                                   clock=lambda: elapsed, sleep=sleep)
        port.react.assert_awaited_once_with("profile1", Reaction.LIKE)
        self.assertEqual(elapsed, 3)
        self.assertEqual((report.status, report.likes, report.matches), (RunStatus.RATE_LIMITED, 1, 0))
        self.assertEqual(report.detail, "Дневной лимит VK Dating")
