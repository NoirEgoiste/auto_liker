from contextlib import asynccontextmanager, chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

from auto_liker import browser
from auto_liker.domain import AdapterError, Platform


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_twinby_rejects_browser_entry_before_startup_or_creating_profile(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "lib" / "auto_liker" / "browser.py"
            with chdir(directory), patch.object(browser, "__file__", str(source)), \
                    patch.object(browser, "async_playwright", side_effect=AssertionError("browser startup reached")) as launch:
                with self.assertRaisesRegex(AdapterError, "Android"):
                    async with browser.open_session(Platform.TWINBY, "❤️", "👎", ""):
                        self.fail("Twinby cannot use Chromium")
            launch.assert_not_called()
            self.assertFalse((Path(directory) / ".private").exists())

    async def test_vk_dating_uses_vk_login_profile_and_adapter_with_fixed_actions(self):
        with TemporaryDirectory() as directory:
            context = SimpleNamespace(pages=[object()], close=AsyncMock())
            chromium = SimpleNamespace(executable_path=sys.executable,
                                       launch_persistent_context=AsyncMock(return_value=context))
            adapter = Mock()

            @asynccontextmanager
            async def playwright():
                yield SimpleNamespace(chromium=chromium)

            source = Path(directory) / "lib" / "auto_liker" / "browser.py"
            fake_module = SimpleNamespace(VkDatingAdapter=adapter)
            with chdir(directory), patch.object(browser, "__file__", str(source)), \
                    patch.object(browser, "async_playwright", playwright), \
                    patch.dict(sys.modules, {"auto_liker.adapters.vk_dating": fake_module}):
                async with browser.open_session(Platform.VK_DATING, "🔥", "🔥", "",
                                                timezone_name="Asia/Tokyo") as messenger:
                    self.assertIs(messenger, adapter.return_value)
            adapter.assert_called_once_with(context.pages[0], timezone_name="Asia/Tokyo")
            self.assertEqual(chromium.launch_persistent_context.call_args.args[0],
                             Path(directory) / ".private" / "vk")
            self.assertEqual(chromium.launch_persistent_context.call_args.kwargs["timezone_id"], "Asia/Tokyo")
            context.close.assert_awaited_once()

    async def test_nonboolean_premium_flag_fails_before_browser_launch(self):
        for value in (0, 1, "false", None):
            with self.subTest(value=value), patch.object(browser, "async_playwright") as launch:
                with self.assertRaisesRegex(ValueError, "IS_PREMIUM"):
                    async with browser.open_session(Platform.TELEGRAM, "❤", "👎", "мэтч", is_premium=value):
                        pass
                launch.assert_not_called()

    async def test_timezone_is_forwarded_to_telegram_adapter(self):
        with TemporaryDirectory() as directory:
            context = SimpleNamespace(pages=[object()], close=AsyncMock())
            chromium = SimpleNamespace(executable_path=sys.executable,
                                       launch_persistent_context=AsyncMock(return_value=context))

            @asynccontextmanager
            async def playwright():
                yield SimpleNamespace(chromium=chromium)

            source = Path(directory) / "lib" / "auto_liker" / "browser.py"
            with chdir(directory), patch.object(browser, "__file__", str(source)), \
                    patch.object(browser, "async_playwright", playwright):
                with patch("auto_liker.adapters.telegram.TelegramAdapter") as adapter:
                    async with browser.open_session(Platform.TELEGRAM, "❤", "👎", "мэтч",
                                                    stop_phrase="Лайки закончились?",
                                                    timezone_name="Asia/Tokyo", is_premium=True):
                        pass
            adapter.assert_called_once_with(context.pages[0], "❤", "👎", "мэтч",
                                            stop_phrase="Лайки закончились?", timezone_name="Asia/Tokyo",
                                            is_premium=True, output_dir=ANY)
            report_dir = adapter.call_args.kwargs["output_dir"]
            self.assertEqual(report_dir.parent, Path(directory) / ".private" / "reports" / "telegram")
            self.assertTrue(report_dir.is_absolute())
            self.assertEqual(chromium.launch_persistent_context.call_args.kwargs["timezone_id"],
                             "Asia/Tokyo")

    async def test_daily_limit_phrase_is_forwarded_to_selected_adapter(self):
        with TemporaryDirectory() as directory:
            context = SimpleNamespace(pages=[object()], close=AsyncMock())
            chromium = SimpleNamespace(executable_path=sys.executable,
                                       launch_persistent_context=AsyncMock(return_value=context))

            @asynccontextmanager
            async def playwright():
                yield SimpleNamespace(chromium=chromium)

            source = Path(directory) / "lib" / "auto_liker" / "browser.py"
            with chdir(directory), patch.object(browser, "__file__", str(source)), \
                    patch.object(browser, "async_playwright", playwright):
                with patch("auto_liker.adapters.vk.VkAdapter") as adapter:
                    async with browser.open_session(Platform.VK, "❤", "👎", "мэтч",
                                                    stop_phrase="Лайки закончились?",
                                                    timezone_name="Asia/Tokyo", is_premium=True):
                        pass
            adapter.assert_called_once_with(context.pages[0], "❤", "👎", "мэтч",
                                            stop_phrase="Лайки закончились?", timezone_name="Asia/Tokyo")
            self.assertEqual(chromium.launch_persistent_context.call_args.kwargs["timezone_id"],
                             "Asia/Tokyo")

    async def test_source_checkout_reuses_profile_across_ide_working_directories(self):
        with TemporaryDirectory() as directory:
            project = Path(directory) / "Проект с пробелами"
            project.mkdir()
            (project / "pyproject.toml").write_text("", encoding="utf-8")
            source_file = project / "src" / "auto_liker" / "browser.py"
            await self.check_profile(source_file, Path(directory), project / ".private" / "telegram")
            await self.check_profile(source_file, project, project / ".private" / "telegram")

    async def test_installed_package_preserves_working_directory_profile(self):
        with TemporaryDirectory() as directory:
            working_directory = Path(directory)
            source_file = working_directory / "site-packages" / "auto_liker" / "browser.py"
            await self.check_profile(source_file, working_directory,
                                     working_directory / ".private" / "telegram")

    async def check_profile(self, source_file, working_directory, expected):
        context = SimpleNamespace(pages=[object()], close=AsyncMock())
        chromium = SimpleNamespace(executable_path=sys.executable,
                                   launch_persistent_context=AsyncMock(return_value=context))

        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=chromium)

        with chdir(working_directory), patch.object(browser, "__file__", str(source_file)):
            with patch.object(browser, "async_playwright", playwright):
                with patch("auto_liker.adapters.telegram.TelegramAdapter") as adapter:
                    async with browser.open_session(Platform.TELEGRAM, "❤", "👎", "мэтч"):
                        pass
        self.assertIs(adapter.call_args.kwargs["is_premium"], False)
        self.assertEqual(adapter.call_args.kwargs["output_dir"].parent,
                         expected.parent / "reports" / "telegram")
        self.assertEqual(chromium.launch_persistent_context.call_args.args[0], expected)
        self.assertTrue(expected.is_dir())
        context.close.assert_awaited_once()
