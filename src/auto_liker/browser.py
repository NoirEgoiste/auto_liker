from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from shutil import which
from typing import Protocol
from uuid import uuid4

from playwright.async_api import Error as BrowserError, async_playwright

from .application import ChatPort
from .config import TIMEZONE_NAME
from .domain import AdapterError, ButtonInfo, Platform


class Messenger(ChatPort, Protocol):
    async def login(self) -> None: ...

    async def open_chat(self, link: str) -> None: ...

    async def inspect_buttons(self) -> tuple[ButtonInfo, ...]: ...


@asynccontextmanager
async def open_session(
    platform: Platform, like_label: str, dislike_label: str, match_phrase: str,
    *, stop_phrase: str = "", timezone_name: str = TIMEZONE_NAME, is_premium: bool = False,
) -> AsyncIterator[Messenger]:
    if platform is Platform.TWINBY:
        raise AdapterError("Twinby использует Android: подключитесь через open_android_session или --platform twinby --inspect-ui.")
    if type(is_premium) is not bool:
        raise ValueError("IS_PREMIUM должен быть True или False.")
    from .adapters.telegram import TelegramAdapter
    from .adapters.vk import VkAdapter

    project = Path(__file__).resolve().parents[2]
    # Keep source checkouts on the same login profile when an IDE changes cwd.
    profile_root = project if (project / "pyproject.toml").is_file() else Path.cwd()
    profile_name = Platform.VK.value if platform is Platform.VK_DATING else platform.value
    profile = profile_root / ".private" / profile_name
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    async with async_playwright() as playwright:
        browser = playwright.chromium
        executable = None
        if not Path(browser.executable_path).is_file():
            executable = which("chromium") or which("chromium-browser")
            if executable is None:
                raise AdapterError("Установите Chromium командой uv run playwright install chromium.")
        try:
            context = await browser.launch_persistent_context(
                profile, headless=False, executable_path=executable, accept_downloads=False,
                timezone_id=timezone_name,
            )
        except BrowserError as exc:
            raise AdapterError(
                "Не удалось запустить Chromium. Нужен графический сеанс и свободный "
                f"профиль браузера {profile}."
            ) from exc
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            if platform is Platform.TELEGRAM:
                report_dir = profile_root / ".private" / "reports" / "telegram" / uuid4().hex
                yield TelegramAdapter(page, like_label, dislike_label, match_phrase, stop_phrase=stop_phrase,
                                      timezone_name=timezone_name, is_premium=is_premium, output_dir=report_dir)
            elif platform is Platform.VK_DATING:
                from .adapters.vk_dating import VkDatingAdapter

                yield VkDatingAdapter(page, timezone_name=timezone_name)
            else:
                yield VkAdapter(page, like_label, dislike_label, match_phrase, stop_phrase=stop_phrase,
                                timezone_name=timezone_name)
        finally:
            # A browser closed by the user must not replace the session report.
            with suppress(BrowserError):
                await context.close()
