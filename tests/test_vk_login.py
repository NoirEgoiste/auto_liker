"""Official VK login fixtures; no account, credential, or external requests."""

import asyncio
import base64
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import qrcode
from playwright.async_api import TimeoutError as BrowserTimeout, async_playwright

from auto_liker.adapters.vk import VkAdapter
from auto_liker.adapters.vk_dating import DATING_URL, VkDatingAdapter
from auto_liker.domain import AdapterError, ManualCheckRequired


async def passthrough(_page, login_wait, **_kwargs):
    return await login_wait


class VkLoginWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_messenger_saved_login_is_awaited_with_qr_presentation(self):
        ready = AsyncMock()
        page = SimpleNamespace(url="https://m.vk.ru/mail", goto=AsyncMock(),
                               locator=Mock(return_value=SimpleNamespace(first=SimpleNamespace(wait_for=ready))))
        with patch("auto_liker.adapters.vk.wait_with_qr", side_effect=passthrough, create=True) as qr:
            await VkAdapter(page,"Да","Нет").login()
        ready.assert_awaited_once_with(timeout=300_000)
        self.assertEqual(qr.call_args.kwargs["platform"],"vk")
        self.assertTrue(qr.call_args.kwargs["qr_selectors"])

    async def test_messenger_timeout_remains_a_clear_adapter_error(self):
        ready = AsyncMock(side_effect=BrowserTimeout("fixture timeout"))
        page = SimpleNamespace(url="https://id.vk.ru/auth", goto=AsyncMock(),
                               locator=Mock(return_value=SimpleNamespace(first=SimpleNamespace(wait_for=ready))))
        with patch("auto_liker.adapters.vk.wait_with_qr", side_effect=passthrough, create=True):
            with self.assertRaisesRegex(AdapterError,"подтвердить вход"):
                await VkAdapter(page,"Да","Нет").login()

    async def test_dating_manual_resume_also_presents_qr_without_reenabling_continue(self):
        page=SimpleNamespace()
        adapter=VkDatingAdapter(page)
        adapter._ready=AsyncMock(side_effect=ManualCheckRequired("fixture check"))
        with patch("auto_liker.adapters.vk_dating.wait_with_qr", side_effect=passthrough, create=True) as qr:
            with self.assertRaises(ManualCheckRequired):
                await adapter.confirm_manual_check()
        adapter._ready.assert_awaited_once_with(allow_continue=False)
        self.assertEqual(qr.call_args.kwargs["platform"],"vk")


class VkTerminalQrFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw=await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        executable=os.environ.get("AUTO_LIKER_CHROMIUM") or shutil.which("chromium")
        if not executable and not Path(self.pw.chromium.executable_path).is_file():
            self.skipTest("Для проверки входа VK нужен Chromium")
        self.browser=await self.pw.chromium.launch(executable_path=executable)
        self.addAsyncCleanup(self.browser.close)
        self.page=await self.browser.new_page()
        self.output=StringIO()
        self.unexpected=[]
        self.auth_confirmed=False
        self.saved=False
        image=BytesIO()
        qrcode.make("https://qr.vk.ru/ca?q=fixture-vk-qr-token").save(image,format="PNG")
        self.qr_data=base64.b64encode(image.getvalue()).decode()
        await self.page.route("**/*",self.route)

    async def route(self,route):
        from urllib.parse import urlsplit
        url=urlsplit(route.request.url)
        if url.hostname=="m.vk.ru" and url.path=="/mail":
            if self.saved or self.auth_confirmed:
                await route.fulfill(content_type="text/html; charset=utf-8",body="<div class=uMessenger>Сообщения</div>")
            else:
                # A document navigation ensures Playwright routes the new URL;
                # a fulfilled HTTP redirect can bypass page.route interception.
                await route.fulfill(content_type="text/html; charset=utf-8",body=(
                    '<script>location.replace("https://id.vk.ru/auth")</script>'))
        elif url.hostname=="id.vk.ru" and url.path in {"/auth","/qr_auth"}:
            await route.fulfill(content_type="text/html; charset=utf-8",body=(
                '<button onclick="document.querySelector(\'.vkc__QRCode-module__qr\').hidden=false">QR-код</button>'
                '<div class="vkc__QRCode-module__qr" hidden>'
                f'<img alt="QR-код" width="370" height="370" src="data:image/png;base64,{self.qr_data}"></div>'))
        elif url.hostname=="vk.ru" and url.path=="/dating":
            if self.auth_confirmed or self.saved:
                await route.fulfill(content_type="text/html; charset=utf-8",body=(
                    '<iframe src="https://miniapp.vkdating-app.ru/index.html#/"></iframe>'))
            else:
                await route.fulfill(content_type="text/html; charset=utf-8",body=(
                    '<button data-testid="left_menu_login_button" '
                    'onclick="location.href=\'https://vk.ru/\'">Войти</button>'))
        elif url.hostname=="vk.ru" and url.path=="/":
            await route.fulfill(content_type="text/html; charset=utf-8",body=(
                '<h1 data-testid="qr_title">Вход ВКонтакте</h1>'
                '<div data-testid="qr_container"><iframe width="430" height="430" '
                'src="https://id.vk.ru/qr_auth"></iframe></div>'
                '<button data-test-id="enter-another-way">Войти другим способом</button>'))
        elif url.hostname=="miniapp.vkdating-app.ru" and url.path=="/index.html":
            await route.fulfill(content_type="text/html; charset=utf-8",body='<div role="tab">Анкеты</div>')
        else:
            self.unexpected.append(f"{url.scheme}://{url.netloc}{url.path}")
            await route.abort()

    async def wait_for_terminal_qr(self,task):
        try:
            for _ in range(150):
                if any(char in self.output.getvalue() for char in "█▀▄"):
                    return
                if task.done():
                    await task
                    self.fail("Вход завершился до вывода QR")
                await asyncio.sleep(.05)
            self.fail("QR-код не появился в терминале")
        except BaseException:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            raise

    async def test_messenger_prints_official_qr_then_confirms_original_login_wait(self):
        adapter=VkAdapter(self.page,"Да","Нет")
        with redirect_stdout(self.output):
            task=asyncio.create_task(adapter.login())
            await self.wait_for_terminal_qr(task)
            self.auth_confirmed=True
            await self.page.goto("https://m.vk.ru/mail")
            await asyncio.wait_for(task,5)
        self.assertNotIn("fixture-vk-qr-token",self.output.getvalue())
        self.assertEqual(self.unexpected,[])

    async def test_saved_messenger_session_prints_no_qr(self):
        self.saved=True
        with redirect_stdout(self.output):
            await asyncio.wait_for(VkAdapter(self.page,"Да","Нет").login(),5)
        self.assertEqual(self.output.getvalue(),"")
        self.assertEqual(self.unexpected,[])

    async def test_dating_initiates_official_login_once_and_prints_nested_qr(self):
        adapter=VkDatingAdapter(self.page)
        with redirect_stdout(self.output):
            task=asyncio.create_task(adapter.login())
            await self.wait_for_terminal_qr(task)
            self.assertEqual(self.page.url,"https://vk.ru/")
            self.auth_confirmed=True
            await self.page.goto(DATING_URL)
            await asyncio.wait_for(task,5)
        self.assertNotIn("fixture-vk-qr-token",self.output.getvalue())
        self.assertEqual(self.unexpected,[])

    async def test_saved_dating_session_preserves_readiness_and_prints_no_qr(self):
        self.saved=True
        with redirect_stdout(self.output):
            await asyncio.wait_for(VkDatingAdapter(self.page).login(),5)
        self.assertEqual(self.output.getvalue(),"")
        self.assertEqual(self.unexpected,[])
