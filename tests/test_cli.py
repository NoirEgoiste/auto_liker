import unittest
from contextlib import asynccontextmanager, chdir, redirect_stdout
from io import StringIO
from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import Error as BrowserError

from auto_liker import browser, cli
from auto_liker.domain import Batch, ButtonInfo, IncomingLikeProfile, ManualCheckRequired, Message, Platform, RunReport, RunStatus


class ReportTests(unittest.TestCase):
    def test_uncertain_report_labels_confirmed_counts_and_excludes_the_pending_click(self):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(cli.show_report(RunReport(0, 0, 0, RunStatus.UNCERTAIN),
                                             include_notifications=False), 1)
        self.assertIn("Лайков подтверждено: 0", output.getvalue())
        self.assertIn("Последнее нажатие в счётчики не включено", output.getvalue())
        self.assertNotIn("Лайков отправлено", output.getvalue())

    def test_exhausted_feed_report_does_not_claim_requested_like_count_was_reached(self):
        with redirect_stdout(StringIO()) as output:
            result = cli.show_report(RunReport(0, 0, 0, RunStatus.EXHAUSTED, "Twinby: измените радиус."),
                                     include_notifications=False)
        self.assertEqual(result, 0)
        self.assertIn("Доступные анкеты закончились", output.getvalue())
        self.assertIn("радиус", output.getvalue())
        self.assertNotIn("Достигнуто", output.getvalue())

    def test_nonbot_report_can_hide_bot_notification_count(self):
        output = StringIO()
        with redirect_stdout(output):
            result = cli.show_report(RunReport(1, 0, 0, RunStatus.COMPLETED), include_notifications=False)
        self.assertEqual(result, 0)
        self.assertIn("Лайков подтверждено: 1", output.getvalue())
        self.assertNotIn("Входящих уведомлений", output.getvalue())

    def test_report_prints_liker_photo_paths_and_actual_telegram_links_on_every_exit(self):
        profiles = (
            IncomingLikeProfile("person1", "Анна, 25\nОписание", "https://t.me/example_person",
                                ("/tmp/report/photo1.jpg", "/tmp/report/photo2.jpg")),
            IncomingLikeProfile("person2", "Мария, 24", "tg://user?id=12345", ("/tmp/report/photo3.png",)),
        )
        for status, exit_code in ((RunStatus.COMPLETED, 0), (RunStatus.RATE_LIMITED, 1),
                                  (RunStatus.INTERRUPTED, 130), (RunStatus.UNCERTAIN, 1)):
            with self.subTest(status=status):
                output = StringIO()
                with redirect_stdout(output):
                    result = cli.show_report(RunReport(8, 0, 1, status, incoming_likes=profiles))
                self.assertEqual(result, exit_code)
                rendered = output.getvalue()
                self.assertIn("Анна, 25", rendered)
                self.assertIn("Мария, 24", rendered)
                for profile in profiles:
                    self.assertIn(profile.telegram_url, rendered)
                    for path in profile.photo_paths:
                        self.assertEqual(rendered.count(path), 1)

    def test_report_preserves_partial_liker_without_inventing_contact_or_photo(self):
        output = StringIO()
        with redirect_stdout(output):
            cli.show_report(RunReport(8, 0, 0, RunStatus.ERROR,
                                      incoming_likes=(IncomingLikeProfile("partial", "Анна, 25"),)))
        rendered = output.getvalue()
        self.assertIn("Анна, 25", rendered)
        self.assertIn("не предоставлена", rendered)
        self.assertIn("недоступно", rendered)
        self.assertNotIn("https://t.me/", rendered)

    def test_report_without_captured_likers_remains_compatible(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.show_report(RunReport(1, 0, 0, RunStatus.COMPLETED)), 0)
        self.assertIn("Лайков подтверждено: 1", output.getvalue())
        self.assertNotIn("Фото:", output.getvalue())


class CliTests(unittest.IsolatedAsyncioTestCase):
    async def test_twinby_native_button_inspection_never_opens_browser_or_reacts(self):
        native = AsyncMock()
        native.inspect_buttons.return_value = (ButtonInfo("Войти", "android"),)
        captured = []

        @asynccontextmanager
        async def session(settings):
            captured.append(settings)
            yield native

        settings = Mock(return_value=SimpleNamespace())
        android = SimpleNamespace(AndroidSettings=settings, open_android_session=session)
        with patch.dict(sys.modules, {"auto_liker.android": android}), \
                patch.object(cli, "open_session") as browser_session, \
                patch.object(cli, "run_session") as run, patch.object(cli, "ask", AsyncMock()) as ask, \
                redirect_stdout(StringIO()) as output:
            args = cli.parse_args(["--platform", "twinby", "--inspect-buttons",
                                   "--appium-url", "http://127.0.0.1:4725", "--android-udid", "emulator-5554"])
            with patch.object(cli, "MATCH_PHRASE", ""):
                self.assertEqual(await cli.execute(args), 0)
        settings.assert_called_once_with(server_url="http://127.0.0.1:4725", udid="emulator-5554")
        native.activate_app.assert_awaited_once()
        native.inspect_buttons.assert_awaited_once()
        native.capture_inspection.assert_not_awaited()
        native.click.assert_not_awaited()
        browser_session.assert_not_called()
        run.assert_not_called()
        ask.assert_not_awaited()
        self.assertIn("Войти | android | доступна", output.getvalue())

    async def test_twinby_reactions_use_native_adapter_and_common_run_settings(self):
        native, adapter = AsyncMock(), Mock()
        native_settings = Mock(return_value=SimpleNamespace())
        adapter_factory = Mock(return_value=adapter)
        closed = []

        @asynccontextmanager
        async def session(settings):
            try:
                yield native
            finally:
                closed.append(True)

        android = SimpleNamespace(AndroidSettings=native_settings, open_android_session=session)
        twinby = SimpleNamespace(TwinbyAdapter=adapter_factory)
        run = AsyncMock(return_value=RunReport(2, 1, 0, RunStatus.COMPLETED))
        args = cli.parse_args(["--platform", "twinby", "--likes", "2", "--exclude", "слово",
                               "--delay", "4", "--idle-timeout", "30"])
        with patch.dict(sys.modules, {"auto_liker.android": android, "auto_liker.adapters.twinby": twinby}), \
                patch.object(cli, "open_session") as browser_session, patch.object(cli, "run_session", run), \
                patch.object(cli, "MATCH_PHRASE", "Фраза только бота"), \
                patch.object(cli, "STOP_PHRASE", "Лимит только бота"), redirect_stdout(StringIO()) as output:
            self.assertEqual(await cli.execute(args), 0)
        native_settings.assert_called_once_with(server_url="http://127.0.0.1:4723", udid=None,
                                                capture_images=True)
        native.activate_app.assert_awaited_once()
        adapter_factory.assert_called_once_with(native, match_phrase="", stop_phrase="")
        self.assertIs(run.await_args.args[0], adapter)
        settings = run.await_args.args[1]
        self.assertEqual((settings.like_limit, settings.reaction_delay, settings.idle_timeout), (2, 4, 30))
        self.assertEqual(settings.excluded_words, ("слово",))
        self.assertFalse(settings.require_bot_phrases)
        self.assertEqual((settings.match_phrase, settings.stop_phrase), ("", ""))
        self.assertEqual(closed, [True])
        browser_session.assert_not_called()
        self.assertNotIn("Входящих уведомлений", output.getvalue())
        self.assertNotIn("Взаимных симпатий", output.getvalue())

    async def test_twinby_custom_notification_phrases_and_android_manual_prompt(self):
        native = AsyncMock()

        @asynccontextmanager
        async def session(settings):
            yield native

        async def run(adapter, settings, *, on_manual_check):
            self.assertEqual(settings.match_phrase, "Совпадение")
            self.assertEqual(settings.stop_phrase, "Дневной лимит")
            await on_manual_check("Неизвестное окно")
            return RunReport(0, 0, 0, RunStatus.IDLE)

        factory = Mock()
        android = SimpleNamespace(AndroidSettings=Mock(), open_android_session=session)
        twinby = SimpleNamespace(TwinbyAdapter=factory)
        args = cli.parse_args(["--platform", "twinby", "--likes", "1", "--match-phrase", "Совпадение",
                               "--stop-phrase", "Дневной лимит"])
        with patch.dict(sys.modules, {"auto_liker.android": android, "auto_liker.adapters.twinby": twinby}), \
                patch.object(cli, "run_session", run), patch.object(cli, "ask", AsyncMock()) as ask, \
                redirect_stdout(StringIO()) as output:
            self.assertEqual(await cli.execute(args), 1)
        factory.assert_called_once_with(native, match_phrase="Совпадение", stop_phrase="Дневной лимит")
        self.assertIn("Android", ask.await_args.args[0])
        self.assertNotIn("браузер", ask.await_args.args[0])
        self.assertIn("Взаимных симпатий", output.getvalue())

    async def test_twinby_invalid_run_settings_fail_before_android_connection(self):
        for argv in (["--likes", "0"], ["--delay", "0"], ["--idle-timeout", "nan"]):
            with self.subTest(argv=argv), patch.dict(sys.modules, {"auto_liker.android": SimpleNamespace()}):
                with self.assertRaises(ValueError):
                    await cli.execute(cli.parse_args(["--platform", "twinby", *argv]))

    async def test_twinby_explicit_ui_capture_reuses_source_project_root_across_ide_directories(self):
        for include_screenshot in (False, True):
            with self.subTest(include_screenshot=include_screenshot), TemporaryDirectory() as directory:
                root = Path(directory) / "project"
                root.mkdir()
                (root / "pyproject.toml").write_text("", encoding="utf-8")
                native = AsyncMock()
                artifacts = SimpleNamespace(directory=root / ".private" / "result",
                                            xml_path=root / ".private" / "result" / "ui.xml",
                                            nodes_path=root / ".private" / "result" / "nodes.json",
                                            screenshot_path=root / ".private" / "result" / "screen.png"
                                            if include_screenshot else None)
                native.capture_inspection.return_value = artifacts

                @asynccontextmanager
                async def session(settings):
                    yield native

                android = SimpleNamespace(AndroidSettings=Mock(), open_android_session=session)
                argv = ["--platform", "twinby", "--inspect-ui"]
                if include_screenshot:
                    argv.append("--include-screenshot")
                with chdir(directory), patch.object(cli, "__file__", str(root / "src" / "auto_liker" / "cli.py")), \
                        patch.dict(sys.modules, {"auto_liker.android": android}), \
                        patch.object(cli, "open_session") as browser_session, redirect_stdout(StringIO()) as output:
                    self.assertEqual(await cli.execute(cli.parse_args(argv)), 0)
                native.activate_app.assert_awaited_once()
                native.capture_inspection.assert_awaited_once_with(root / ".private" / "twinby" / "inspection",
                                                                 include_screenshot=include_screenshot)
                browser_session.assert_not_called()
                self.assertIn(str(artifacts.xml_path), output.getvalue())
                self.assertIn(str(artifacts.nodes_path), output.getvalue())
                self.assertEqual("screen.png" in output.getvalue(), include_screenshot)

    async def test_twinby_menu_choice_four_uses_native_inspection_only(self):
        native = AsyncMock()
        native.inspect_buttons.return_value = (ButtonInfo("Продолжить", "android"),)

        @asynccontextmanager
        async def session(settings):
            yield native

        android = SimpleNamespace(AndroidSettings=Mock(), open_android_session=session)
        with patch.dict(sys.modules, {"auto_liker.android": android}), \
                patch.object(cli, "ask", AsyncMock(return_value="4")) as ask, redirect_stdout(StringIO()):
            self.assertEqual(await cli.execute(cli.parse_args(["--inspect-buttons"])), 0)
        ask.assert_awaited_once()
        self.assertIn("Twinby", ask.await_args.args[0])

    async def test_twinby_rejects_chat_and_native_capture_flags_cannot_leak_to_browser_modes(self):
        for argv in (
            ["--platform", "twinby", "--inspect-buttons", "--chat", "https://t.me/leomatchbot"],
            ["--platform", "vk", "--inspect-ui"],
            ["--platform", "telegram", "--include-screenshot"],
            ["--platform", "twinby", "--inspect-buttons", "--include-screenshot"],
            ["--platform", "vk", "--android-udid", "emulator-5554"],
        ):
            with self.subTest(argv=argv), patch.object(cli, "open_session") as browser_session:
                with self.assertRaises(ValueError):
                    await cli.execute(cli.parse_args(argv))
                browser_session.assert_not_called()

    def test_appium_server_environment_default_can_be_overridden_explicitly(self):
        with patch.dict(os.environ, {"APPIUM_SERVER_URL": "http://127.0.0.1:4730"}):
            self.assertEqual(cli.parse_args([]).appium_url, "http://127.0.0.1:4730")
            self.assertEqual(cli.parse_args(["--appium-url", "http://127.0.0.1:4723"]).appium_url,
                             "http://127.0.0.1:4723")

    async def test_bots_open_default_communities_without_asking_for_link(self):
        for platform, target in (("vk", "https://vk.ru/dayvinchik"),
                                 ("telegram", "https://t.me/leomatchbot")):
            with self.subTest(platform=platform):
                adapter = AsyncMock()

                @asynccontextmanager
                async def session(*args, **kwargs):
                    yield adapter

                args = cli.parse_args(["--platform", platform])
                run = AsyncMock(return_value=RunReport(0, 0, 0, RunStatus.RATE_LIMITED))
                with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                        patch.object(cli, "ask", AsyncMock()) as ask, redirect_stdout(StringIO()):
                    self.assertEqual(await cli.execute(args), 1)
                adapter.open_chat.assert_awaited_once_with(target)
                ask.assert_not_awaited()

    async def test_bot_button_inspection_uses_default_community_without_link_prompt(self):
        adapter = AsyncMock()
        adapter.inspect_buttons.return_value = (ButtonInfo("❤️", "reply"),)

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield adapter

        args = cli.parse_args(["--platform", "telegram", "--inspect-buttons"])
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session") as run, \
                patch.object(cli, "ask", AsyncMock()) as ask, redirect_stdout(StringIO()):
            self.assertEqual(await cli.execute(args), 0)
        adapter.open_chat.assert_awaited_once_with("https://t.me/leomatchbot")
        ask.assert_not_awaited()
        run.assert_not_called()

    async def test_explicit_chat_overrides_bot_default_without_link_prompt(self):
        for platform, target in (("vk", "https://vk.me/example"),
                                 ("telegram", "https://t.me/example_bot")):
            with self.subTest(platform=platform):
                adapter = AsyncMock()

                @asynccontextmanager
                async def session(*args, **kwargs):
                    yield adapter

                args = cli.parse_args(["--platform", platform, "--chat", target])
                run = AsyncMock(return_value=RunReport(0, 0, 0, RunStatus.RATE_LIMITED))
                with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                        patch.object(cli, "ask", AsyncMock()) as ask, redirect_stdout(StringIO()):
                    self.assertEqual(await cli.execute(args), 1)
                adapter.open_chat.assert_awaited_once_with(target)
                ask.assert_not_awaited()

    async def test_vk_dating_rejects_chat_override_before_browser(self):
        args = cli.parse_args(["--platform", "vk_dating", "--chat", "https://vk.ru/dayvinchik"])
        with patch.object(cli, "open_session") as session:
            with self.assertRaisesRegex(ValueError, "--chat"):
                await cli.execute(args)
        session.assert_not_called()

    async def test_blank_chat_override_is_rejected_before_browser(self):
        args = cli.parse_args(["--platform", "vk", "--chat", " \t"])
        with patch.object(cli, "open_session") as session:
            with self.assertRaisesRegex(ValueError, "--chat"):
                await cli.execute(args)
        session.assert_not_called()

    async def test_vk_dating_login_challenge_is_completed_in_same_browser_before_opening_feed(self):
        events = []
        adapter = AsyncMock()

        async def login():
            events.append("login")
            raise ManualCheckRequired("Подтверждение при входе")

        adapter.login.side_effect = login
        adapter.confirm_manual_check.side_effect = lambda: events.append("confirmed")
        adapter.open_chat.side_effect = lambda link: events.append(link)
        adapter.inspect_buttons.return_value = (ButtonInfo("Лайк", "dating"),)

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield adapter
            events.append("closed")

        manual = AsyncMock(side_effect=lambda reason: events.append("manual"))
        args = cli.parse_args(["--platform", "vk_dating", "--inspect-buttons"])
        with patch.object(cli, "open_session", session), patch.object(cli, "manual_check", manual), \
                patch.object(cli, "ask", AsyncMock()) as ask, redirect_stdout(StringIO()):
            self.assertEqual(await cli.execute(args), 0)
        manual.assert_awaited_once_with("Подтверждение при входе")
        ask.assert_not_awaited()
        self.assertEqual(events, ["login", "manual", "confirmed", "https://vk.ru/dating", "closed"])
        adapter.login.assert_awaited_once()
        adapter.confirm_manual_check.assert_awaited_once()
        adapter.react.assert_not_awaited()

    async def test_vk_dating_opens_fixed_page_without_bot_phrases_or_chat_prompt(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured["args"], captured["kwargs"] = args, kwargs
            yield adapter

        args = cli.parse_args(["--platform", "vk_dating"])
        run = AsyncMock(return_value=RunReport(4, 0, 0, RunStatus.RATE_LIMITED))
        ask = AsyncMock()
        output = StringIO()
        with patch.object(cli, "MATCH_PHRASE", ""), patch.object(cli, "STOP_PHRASE", ""), \
                patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                patch.object(cli, "ask", ask), redirect_stdout(output):
            result = await cli.execute(args)
        self.assertEqual(result, 1)
        self.assertEqual(captured["args"][0], Platform.VK_DATING)
        self.assertEqual(captured["args"][3], "Это мэтч!")
        self.assertEqual(captured["kwargs"]["stop_phrase"], "")
        adapter.login.assert_awaited_once()
        adapter.open_chat.assert_awaited_once_with("https://vk.ru/dating")
        ask.assert_not_awaited()
        settings = run.await_args.args[1]
        self.assertFalse(settings.require_bot_phrases)
        self.assertEqual(settings.match_phrase, "Это мэтч!")
        self.assertEqual(settings.reaction_delay, 3)
        self.assertIsNone(settings.like_limit)
        self.assertNotIn("Входящих уведомлений", output.getvalue())
        self.assertNotIn("Лайки закончились?", output.getvalue())

    async def test_vk_dating_reports_mutual_likes_on_every_session_exit(self):
        adapter = AsyncMock()

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield adapter

        args = cli.parse_args(["--platform", "vk_dating"])
        for status in RunStatus:
            with self.subTest(status=status):
                exit_code = (130 if status is RunStatus.INTERRUPTED else int(
                    status not in (RunStatus.COMPLETED, RunStatus.EXHAUSTED)))
                output = StringIO()
                run = AsyncMock(return_value=RunReport(4, 1, 2, status))
                with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                        redirect_stdout(output):
                    self.assertEqual(await cli.execute(args), exit_code)
                self.assertIn("Взаимных симпатий: 2", output.getvalue())
                self.assertNotIn("Входящих уведомлений", output.getvalue())

    async def test_vk_dating_explicit_empty_match_phrase_disables_counting_without_bot_requirement(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured["phrase"] = args[3]
            yield adapter

        args = cli.parse_args(["--platform", "vk_dating", "--match-phrase", ""])
        run = AsyncMock(return_value=RunReport(1, 0, 0, RunStatus.COMPLETED))
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                redirect_stdout(StringIO()):
            self.assertEqual(await cli.execute(args), 0)
        self.assertEqual(captured["phrase"], "")
        settings = run.await_args.args[1]
        self.assertEqual(settings.match_phrase, "")
        self.assertFalse(settings.require_bot_phrases)

    async def test_bots_reject_explicit_empty_match_phrase_before_opening_browser(self):
        for platform in ("telegram", "vk"):
            with self.subTest(platform=platform):
                args = cli.parse_args(["--platform", platform, "--match-phrase", ""])
                with patch.object(cli, "open_session") as session:
                    with self.assertRaisesRegex(ValueError, "MATCH_PHRASE"):
                        await cli.execute(args)
                session.assert_not_called()

    async def test_vk_dating_menu_choice_keeps_numeric_cap_delay_and_filters(self):
        adapter = AsyncMock()

        @asynccontextmanager
        async def session(*args, **kwargs):
            self.assertEqual(args[0], Platform.VK_DATING)
            yield adapter

        args = cli.parse_args(["--likes", "1", "--delay", "4", "--exclude", "курю"])
        ask = AsyncMock(return_value="3")
        run = AsyncMock(return_value=RunReport(1, 0, 0, RunStatus.COMPLETED))
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                patch.object(cli, "ask", ask), redirect_stdout(StringIO()):
            self.assertEqual(await cli.execute(args), 0)
        ask.assert_awaited_once()
        settings = run.await_args.args[1]
        self.assertEqual((settings.like_limit, settings.reaction_delay, settings.excluded_words),
                         (1, 4, ("курю",)))
        adapter.open_chat.assert_awaited_once_with("https://vk.ru/dating")

    async def test_vk_dating_inspection_never_runs_reactions_or_requests_bot_link(self):
        adapter = AsyncMock()
        adapter.inspect_buttons.return_value = (ButtonInfo("Лайк", "dating"),)

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield adapter

        args = cli.parse_args(["--platform", "vk_dating", "--inspect-buttons"])
        ask = AsyncMock()
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session") as run, \
                patch.object(cli, "ask", ask), redirect_stdout(StringIO()):
            self.assertEqual(await cli.execute(args), 0)
        run.assert_not_called()
        ask.assert_not_awaited()
        adapter.inspect_buttons.assert_awaited_once()
        adapter.poll.assert_not_awaited()
        adapter.react.assert_not_awaited()

    async def test_vk_dating_bot_button_overrides_cannot_select_another_dating_action(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured["labels"] = args[1:3]
            yield adapter

        args = cli.parse_args(["--platform", "vk_dating", "--like-label", "🔥", "--dislike-label", "🔥"])
        run = AsyncMock(return_value=RunReport(1, 0, 0, RunStatus.RATE_LIMITED))
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run), \
                patch.object(cli, "ask", AsyncMock()) as ask, redirect_stdout(StringIO()):
            await cli.execute(args)
        self.assertEqual(captured["labels"], ("❤️", "👎"))
        ask.assert_not_awaited()

    async def test_telegram_defaults_to_nonpremium_and_forwards_variant(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured.update(kwargs)
            yield adapter

        args = cli.parse_args(["--platform", "telegram", "--likes", "1"])
        self.assertIs(args.is_premium, False)
        run = AsyncMock(return_value=RunReport(1, 0, 0, RunStatus.COMPLETED))
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run):
            with patch.object(cli, "ask", AsyncMock(return_value="https://t.me/leomatchbot")):
                with redirect_stdout(StringIO()):
                    result = await cli.execute(args)
        self.assertEqual(result, 0)
        self.assertIs(captured["is_premium"], False)

    async def test_premium_telegram_actions_are_rejected_before_browser(self):
        args = cli.parse_args(["--platform", "telegram", "--is-premium"])
        with patch.object(cli, "open_session") as session, patch.object(cli, "run_session") as run:
            with self.assertRaisesRegex(ValueError, "Premium"):
                await cli.execute(args)
            session.assert_not_called()
            run.assert_not_called()

    async def test_premium_button_inspection_is_read_only(self):
        adapter = AsyncMock()
        adapter.inspect_buttons.return_value = (ButtonInfo("❤️⭐", "reply"),)
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured.update(kwargs)
            yield adapter

        args = cli.parse_args(["--platform", "telegram", "--is-premium", "--inspect-buttons"])
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session") as run:
            with patch.object(cli, "ask", AsyncMock(return_value="https://t.me/leomatchbot")):
                with redirect_stdout(StringIO()):
                    result = await cli.execute(args)
        self.assertEqual(result, 0)
        self.assertIs(captured["is_premium"], True)
        adapter.inspect_buttons.assert_awaited_once()
        adapter.poll.assert_not_awaited()
        adapter.react.assert_not_awaited()
        adapter.advance.assert_not_awaited()
        run.assert_not_called()

    async def test_premium_config_requires_a_bool_and_can_be_overridden(self):
        for value in (0, 1, "false", None):
            with self.subTest(value=value), patch.object(cli, "IS_PREMIUM", value):
                args = cli.parse_args(["--platform", "telegram"])
                with patch.object(cli, "open_session") as session:
                    with self.assertRaisesRegex(ValueError, "IS_PREMIUM"):
                        await cli.execute(args)
                    session.assert_not_called()
        with patch.object(cli, "IS_PREMIUM", True):
            self.assertIs(cli.parse_args(["--no-premium"]).is_premium, False)

    async def test_default_mode_has_no_numeric_quota_and_passes_daily_limit_phrase(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured.update(kwargs)
            yield adapter

        args = cli.parse_args(["--platform", "vk"])
        self.assertIsNone(args.likes)
        output = StringIO()
        report = RunReport(12, 0, 1, RunStatus.RATE_LIMITED, "Лайки закончились?")
        run = AsyncMock(return_value=report)
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run):
            with patch.object(cli, "ask", AsyncMock(return_value="https://vk.com/dayvinchik")):
                with redirect_stdout(output):
                    result = await cli.execute(args)
        settings = run.await_args.args[1]
        self.assertIsNone(settings.like_limit)
        self.assertEqual(settings.stop_phrase, "Лайки закончились?")
        self.assertEqual(settings.timezone_name, "Europe/Moscow")
        self.assertEqual(captured, {"stop_phrase": "Лайки закончились?", "timezone_name": "Europe/Moscow",
                                    "is_premium": False})
        self.assertEqual(result, 1)
        self.assertIn("Лайки закончились?", output.getvalue())
        self.assertIn("Лайков подтверждено: 12", output.getvalue())
        self.assertNotIn("Цель —", output.getvalue())

    async def test_explicit_numeric_quota_and_custom_stop_phrase_remain_available(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured.update(kwargs)
            yield adapter

        args = cli.parse_args(["--platform", "vk", "--likes", "20", "--stop-phrase", "На сегодня всё"])
        run = AsyncMock(return_value=RunReport(20, 0, 0, RunStatus.COMPLETED))
        output = StringIO()
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run):
            with patch.object(cli, "ask", AsyncMock(return_value="https://vk.com/dayvinchik")):
                with redirect_stdout(output):
                    result = await cli.execute(args)
        self.assertEqual(result, 0)
        self.assertEqual(run.await_args.args[1].like_limit, 20)
        self.assertEqual(run.await_args.args[1].stop_phrase, "На сегодня всё")
        self.assertEqual(captured, {"stop_phrase": "На сегодня всё", "timezone_name": "Europe/Moscow",
                                    "is_premium": False})
        self.assertIn("Цель — 20", output.getvalue())

    async def test_configured_timezone_reaches_settings_and_vk_browser(self):
        adapter = AsyncMock()
        captured = {}

        @asynccontextmanager
        async def session(*args, **kwargs):
            captured.update(kwargs)
            yield adapter

        args = cli.parse_args(["--platform", "vk", "--timezone", "Asia/Tokyo"])
        run = AsyncMock(return_value=RunReport(0, 0, 0, RunStatus.RATE_LIMITED))
        with patch.object(cli, "open_session", session), patch.object(cli, "run_session", run):
            with patch.object(cli, "ask", AsyncMock(return_value="https://vk.com/dayvinchik")):
                with redirect_stdout(StringIO()):
                    await cli.execute(args)
        self.assertEqual(run.await_args.args[1].timezone_name, "Asia/Tokyo")
        self.assertEqual(captured["timezone_name"], "Asia/Tokyo")

    async def test_invalid_timezone_stops_before_opening_browser(self):
        args = cli.parse_args(["--platform", "vk", "--timezone", "NoSuch/Timezone"])
        with patch.object(cli, "open_session") as session:
            with self.assertRaises(ValueError):
                await cli.execute(args)
            session.assert_not_called()

    async def test_until_phrase_mode_rejects_empty_stop_phrase_before_browser(self):
        args = cli.parse_args(["--platform", "vk", "--stop-phrase", " \t"])
        with patch.object(cli, "open_session") as session:
            with self.assertRaises(ValueError):
                await cli.execute(args)
            session.assert_not_called()

    async def test_button_inspection_works_without_match_phrase_and_never_runs_reactions(self):
        adapter = AsyncMock()
        adapter.inspect_buttons.return_value = tuple(
            ButtonInfo(label, "reply") for label in ("❤️", "💌", "👎", "💤")
        )

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield adapter

        args = cli.parse_args(["--platform", "vk", "--inspect-buttons"])
        output = StringIO()
        with patch.object(cli, "MATCH_PHRASE", ""), patch.object(cli, "open_session", session):
            with patch.object(cli, "ask", AsyncMock(return_value="https://vk.com/dayvinchik")):
                with patch.object(cli, "run_session") as liking, redirect_stdout(output):
                    result = await cli.execute(args)
        self.assertEqual(result, 0)
        adapter.login.assert_awaited_once()
        adapter.open_chat.assert_awaited_once_with("https://vk.ru/dayvinchik")
        adapter.inspect_buttons.assert_awaited_once()
        adapter.react.assert_not_awaited()
        liking.assert_not_called()
        for label in ("❤️", "💌", "👎", "💤"):
            self.assertIn(label, output.getvalue())

    async def test_missing_phrase_stops_before_starting_browser(self):
        with patch.object(cli, "MATCH_PHRASE", ""), patch.object(cli, "open_session") as browser:
            with self.assertRaisesRegex(ValueError, "MATCH_PHRASE"):
                await cli.execute(cli.parse_args(["--platform", "vk"]))
            browser.assert_not_called()

    async def test_both_button_labels_must_be_distinct_and_nonempty(self):
        for dislike in (" ❤ ", "  "):
            args = cli.parse_args(["--platform", "telegram", "--match-phrase", "взаимно",
                                   "--like-label", "❤", "--dislike-label", dislike])
            with self.subTest(dislike=dislike), patch.object(cli, "open_session") as browser:
                with self.assertRaisesRegex(ValueError, "кнопок"):
                    await cli.execute(args)
                browser.assert_not_called()

    async def test_equivalent_visible_labels_are_rejected_before_login(self):
        for like, dislike in (("❤", "❤️"), ("A", "Ａ"), ("Хочу   знакомиться", "Хочу знакомиться"),
                              ("\ufe0f", "👎")):
            with self.subTest(like=like, dislike=dislike):
                args = cli.parse_args(["--platform", "telegram", "--match-phrase", "мэтч",
                                       "--like-label", like, "--dislike-label", dislike])
                with patch.object(cli, "open_session") as session:
                    with self.assertRaisesRegex(ValueError, "кнопок"):
                        await cli.execute(args)
                    session.assert_not_called()

    async def test_open_chat_challenge_is_resolved_in_existing_window(self):
        events = []
        adapter = AsyncMock()
        adapter.open_chat.side_effect = ManualCheckRequired("Проверка при открытии")
        adapter.confirm_manual_check.side_effect = lambda: events.append("confirmed")
        adapter.poll.return_value = Batch((), None)

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield adapter
            events.append("closed")

        async def answer(prompt):
            events.append("manual_input")
            return ""

        args = cli.parse_args(["--platform", "vk", "--match-phrase", "взаимно",
                               "--idle-timeout", "0.001"])
        output = StringIO()
        with patch.object(cli, "open_session", session), patch.object(cli, "ask", answer):
            with redirect_stdout(output):
                result = await cli.execute(args)
        self.assertEqual(result, 1)
        self.assertEqual(events, ["manual_input", "confirmed", "closed"])
        adapter.open_chat.assert_awaited_once()
        self.assertIn("Лайков подтверждено: 0", output.getvalue())

    async def test_browser_cleanup_failure_keeps_completed_session_result(self):
        context = SimpleNamespace(pages=[object()], close=AsyncMock(side_effect=BrowserError("closed")))
        chromium = SimpleNamespace(executable_path="/missing/chromium",
                                   launch_persistent_context=AsyncMock(return_value=context))
        adapter = object()

        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=chromium)

        with TemporaryDirectory() as profile_dir, chdir(profile_dir):
            with patch.object(browser, "async_playwright", playwright), patch.object(browser, "which", return_value="/usr/bin/chromium"):
                with patch.object(browser, "__file__", str(Path(profile_dir) / "lib" / "auto_liker" / "browser.py")):
                    with patch("auto_liker.adapters.telegram.TelegramAdapter", return_value=adapter):
                        async with browser.open_session(Platform.TELEGRAM, "❤️", "👎", "мэтч") as messenger:
                            self.assertIs(messenger, adapter)
        context.close.assert_awaited_once()

    async def test_chooses_platform_then_logs_in_then_opens_default_chat_and_reports(self):
        events = []
        msg = Message("1", "Описание", has_photo=True, actionable=True)
        match = Message("2", "Это взаимно!")
        adapter = AsyncMock()
        adapter.login.side_effect = lambda: events.append("login")
        adapter.open_chat.side_effect = lambda link: events.append(link)
        adapter.poll.side_effect = lambda: (Batch((match,), None) if adapter.react.await_count
                                            else Batch((), msg))

        @asynccontextmanager
        async def open_session(platform, like_label, dislike_label, match_phrase, *, stop_phrase, timezone_name,
                               is_premium):
            events.append(platform)
            self.assertEqual(match_phrase, "взаимно")
            self.assertEqual(stop_phrase, "Лайки закончились?")
            self.assertEqual(timezone_name, "Europe/Moscow")
            self.assertIs(is_premium, False)
            yield adapter
            events.append("close")

        async def answer(prompt):
            if "площадку" in prompt:
                events.append("choose")
                return "2"
            self.fail(f"Неожиданный вопрос после выбора площадки: {prompt}")

        args = cli.parse_args(["--match-phrase", "взаимно", "--likes", "1", "--delay", "0.001"])
        output = StringIO()
        with patch.object(cli, "open_session", open_session), patch.object(cli, "ask", answer):
            with redirect_stdout(output):
                result = await cli.execute(args)
        self.assertEqual(result, 0)
        self.assertEqual(events, ["choose", Platform.VK, "login", "https://vk.ru/dayvinchik", "close"])
        self.assertEqual(adapter.react.await_count, 1)
        self.assertIn("Лайков подтверждено: 1", output.getvalue())
        self.assertIn("Входящих уведомлений по фразе: 1", output.getvalue())
        self.assertIn("Работа завершена", output.getvalue())


class TwinbyInteractiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.native = AsyncMock()
        self.native.activate_app.side_effect = lambda: self.events.append("activate")
        self.captures = 0

        async def capture(base, *, include_screenshot):
            self.events.append("capture")
            self.captures += 1
            directory = Path(base) / f"generated-{self.captures}"
            return SimpleNamespace(xml_path=directory / "ui.xml", nodes_path=directory / "nodes.json",
                                   screenshot_path=directory / "screen.png" if include_screenshot else None)

        self.native.capture_inspection.side_effect = capture

        @asynccontextmanager
        async def session(settings):
            self.events.append("open")
            try:
                yield self.native
            finally:
                self.events.append("close")

        self.android = SimpleNamespace(AndroidSettings=Mock(), open_android_session=session)
        self.enterContext(patch.dict(sys.modules, {"auto_liker.android": self.android}))
        self.browser = self.enterContext(patch.object(cli, "open_session"))
        self.runner = self.enterContext(patch.object(cli, "run_session"))
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def args(self, *extra):
        args = cli.parse_args(["--platform", "twinby", "--inspect-ui", *extra])
        # Set directly so the original behavior, rather than only a missing parser
        # option, reproduces an unwanted immediate capture in the red tests.
        args.inspect_interactive = True
        return args

    async def test_interactive_waits_for_operator_and_captures_multiple_screens_in_one_session(self):
        answers = iter(("", "", "q"))

        async def answer(prompt):
            self.events.append("input")
            return next(answers)

        with patch.object(cli, "ask", answer):
            self.assertEqual(await cli.execute(self.args()), 0)
        self.assertEqual(self.events, ["open", "activate", "input", "capture", "input", "capture", "input", "close"])
        self.assertEqual(self.captures, 2)
        self.assertEqual([call.kwargs["include_screenshot"]
                          for call in self.native.capture_inspection.await_args_list], [False, False])
        self.native.activate_app.assert_awaited_once()
        self.native.click.assert_not_awaited()
        self.browser.assert_not_called()
        self.runner.assert_not_called()
        self.assertIn("generated-1", self.output.getvalue())
        self.assertIn("generated-2", self.output.getvalue())

    async def test_interactive_quit_and_eof_close_without_capturing(self):
        for reply in ("q", EOFError()):
            with self.subTest(reply=type(reply).__name__):
                self.events.clear()
                with patch.object(cli, "ask", AsyncMock(side_effect=[reply])):
                    self.assertEqual(await cli.execute(self.args()), 0)
                self.assertEqual(self.events, ["open", "activate", "close"])
        self.native.capture_inspection.assert_not_awaited()

    async def test_interactive_unknown_input_is_not_a_path_or_capture_request(self):
        with patch.object(cli, "ask", AsyncMock(side_effect=["../../screen", "q"])):
            self.assertEqual(await cli.execute(self.args()), 0)
        self.native.capture_inspection.assert_not_awaited()
        self.assertIn("Enter", self.output.getvalue())

    async def test_interactive_screenshot_is_captured_only_with_explicit_flag(self):
        with patch.object(cli, "ask", AsyncMock(side_effect=["", "q"])):
            self.assertEqual(await cli.execute(self.args("--include-screenshot")), 0)
        self.native.capture_inspection.assert_awaited_once()
        self.assertTrue(self.native.capture_inspection.await_args.kwargs["include_screenshot"])
        self.assertIn("screen.png", self.output.getvalue())

    async def test_interactive_capture_error_preserves_cleanup_and_diagnostic(self):
        self.native.capture_inspection.side_effect = cli.AdapterError("fixture capture failed")
        with patch.object(cli, "ask", AsyncMock(return_value="")):
            with self.assertRaisesRegex(cli.AdapterError, "fixture capture failed"):
                await cli.execute(self.args())
        self.assertEqual(self.events, ["open", "activate", "close"])
        self.native.capture_inspection.assert_awaited_once()

    async def test_interactive_requires_ui_capture_and_twinby_before_connecting(self):
        for argv in (["--platform", "twinby"], ["--platform", "twinby", "--inspect-buttons"],
                     ["--platform", "vk", "--inspect-ui"], ["--platform", "telegram", "--inspect-ui"]):
            with self.subTest(argv=argv):
                args = cli.parse_args(argv)
                args.inspect_interactive = True
                with self.assertRaisesRegex(ValueError, "inspect-interactive"):
                    await cli.execute(args)
        self.assertEqual(self.events, [])
        self.browser.assert_not_called()

    def test_interactive_parser_option_is_available(self):
        args = cli.parse_args(["--platform", "twinby", "--inspect-ui", "--inspect-interactive"])
        self.assertTrue(args.inspect_interactive)


class TwinbyInteractiveInterruptTest(unittest.TestCase):
    def test_keyboard_interrupt_returns_130_after_closing_android_session(self):
        events = []
        native = AsyncMock()

        @asynccontextmanager
        async def session(settings):
            try:
                yield native
            finally:
                events.append("close")

        android = SimpleNamespace(AndroidSettings=Mock(), open_android_session=session)
        args = cli.parse_args(["--platform", "twinby", "--inspect-ui"])
        args.inspect_interactive = True
        with patch.dict(sys.modules, {"auto_liker.android": android}), \
                patch.object(cli, "parse_args", return_value=args), \
                patch.object(cli, "ask", AsyncMock(side_effect=KeyboardInterrupt)), redirect_stdout(StringIO()):
            self.assertEqual(cli.main([]), 130)
        self.assertEqual(events, ["close"])
        native.capture_inspection.assert_not_awaited()
