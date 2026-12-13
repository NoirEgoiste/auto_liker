"""Telegram login UI fixtures use synthetic QR tokens and never contact Telegram."""

import asyncio
import base64
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import qrcode
from PIL import Image
from playwright.async_api import TimeoutError as BrowserTimeout, async_playwright
import zxingcpp

from auto_liker.adapters.telegram import TelegramAdapter, WEB
from auto_liker.domain import AdapterError


def qr_data_url(token: str = "SYNTHETIC_TEST_TOKEN") -> str:
    image = qrcode.make("tg://login?token=" + token)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def printed_payloads(output: str) -> list[str]:
    """Decode the actual console glyphs, independently of the helper's QR matrix."""
    glyphs = {" ": (False, False), "▀": (True, False), "▄": (False, True), "█": (True, True)}
    groups, current = [], []
    for line in output.splitlines() + ["end"]:
        if line and set(line) <= glyphs.keys():
            current.append(line)
        elif current:
            groups.append(current)
            current = []
    payloads = []
    for lines in groups:
        image = Image.new("RGB", (len(lines[0]), len(lines)*2), "white")
        for y, line in enumerate(lines):
            for x, glyph in enumerate(line):
                for offset, dark in enumerate(glyphs[glyph]):
                    if dark:
                        image.putpixel((x, y*2+offset), (0, 0, 0))
        decoded = zxingcpp.read_barcode(image.resize((image.width*8, image.height*8), Image.Resampling.NEAREST),
                                       formats=zxingcpp.BarcodeFormat.QRCode)
        if decoded:
            payloads.append(decoded.text)
    return payloads


READY = '<div id="column-left"><div class="chatlist-container">Fixture chats</div></div>'
MODERN_QR = ('<div class="_pageSignQR_fixture"><div class="_qrContainer_fixture">'
             '<canvas class="_qrCanvas_fixture" width="240" height="240"></canvas></div></div>')


def qr_document(*, phone: bool = False, legacy: bool = False) -> str:
    qr = qr_data_url()
    body = ('<div id="phone"><input type="tel"><button id="switch">Log in by QR Code &gt;</button></div>'
            if phone else '<div id="auth-pages"><div class="page-signQR"><div class="qr-container">'
                          '<canvas width="240" height="240"></canvas></div></div></div>' if legacy else MODERN_QR)
    return f"""<!doctype html><html><body>{body}<script>
        const fixtureQR={qr!r};
        window.paintFixtureQR=()=>{{
            const image=new Image();
            image.onload=()=>{{
                const canvas=document.querySelector('canvas');
                canvas.width=image.width;canvas.height=image.height;
                canvas.getContext('2d').drawImage(image,0,0);
                window.qrReady=true;
            }};
            image.src=fixtureQR;
        }};
        {'document.querySelector("#switch").onclick=()=>{document.body.innerHTML=' + repr(MODERN_QR) + ';window.paintFixtureQR();};' if phone else 'window.paintFixtureQR();'}
    </script></body></html>"""


class TelegramLoginWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_passes_official_qr_selectors_while_waiting_for_chat(self):
        ready = SimpleNamespace(wait_for=AsyncMock())
        page = SimpleNamespace(goto=AsyncMock(), locator=Mock(return_value=SimpleNamespace(first=ready)))
        calls = []

        async def qr_wait(observed_page, login_wait, **options):
            calls.append((observed_page, options))
            return await login_wait

        with patch("auto_liker.adapters.telegram.wait_with_qr", side_effect=qr_wait, create=True):
            await TelegramAdapter(page, "❤️", "👎").login()
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][0], page)
        self.assertEqual(calls[0][1]["platform"], "telegram")
        self.assertTrue(any("qrCanvas" in selector for selector in calls[0][1]["qr_selectors"]))
        self.assertIn("Log in by QR Code >", calls[0][1]["qr_button_names"])
        ready.wait_for.assert_awaited_once_with(timeout=300_000)
        page.goto.assert_awaited_once_with(WEB, wait_until="domcontentloaded")

    async def test_original_login_timeout_keeps_operator_diagnostic(self):
        ready = SimpleNamespace(wait_for=AsyncMock(side_effect=BrowserTimeout("fixture timeout")))
        page = SimpleNamespace(goto=AsyncMock(), locator=Mock(return_value=SimpleNamespace(first=ready)))

        async def qr_wait(observed_page, login_wait, **options):
            return await login_wait

        with patch("auto_liker.adapters.telegram.wait_with_qr", side_effect=qr_wait, create=True):
            with self.assertRaises(AdapterError) as caught:
                await TelegramAdapter(page, "❤️", "👎").login()
        self.assertIn("Telegram не подтвердил вход", str(caught.exception))


class TelegramLoginFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(executable_path=shutil.which("chromium"))
        self.page = await self.browser.new_page()
        self.html = READY
        await self.page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=self.html))
        self.adapter = TelegramAdapter(self.page, "❤️", "👎")
        self.login_task = None

    async def asyncTearDown(self):
        if self.login_task and not self.login_task.done():
            self.login_task.cancel()
            await asyncio.gather(self.login_task, return_exceptions=True)
        await self.browser.close()
        await self.pw.stop()

    async def finish_login(self):
        await self.page.evaluate("html=>document.body.insertAdjacentHTML('beforeend',html)", READY)
        await asyncio.wait_for(self.login_task, timeout=3)

    async def wait_for_output(self, output):
        async with asyncio.timeout(4):
            while not output.getvalue():
                await asyncio.sleep(0.02)

    async def test_saved_session_needs_no_qr_or_mode_switch(self):
        output = StringIO()
        with redirect_stdout(output):
            await self.adapter.login()
        self.assertEqual(output.getvalue(), "")

    async def test_modern_login_canvas_is_rendered_while_authentication_remains_pending(self):
        self.html = qr_document()
        output = StringIO()
        with redirect_stdout(output):
            self.login_task = asyncio.create_task(self.adapter.login())
            await self.wait_for_output(output)
            self.assertFalse(self.login_task.done())
            await self.finish_login()
        self.assertNotIn("SYNTHETIC_TEST_TOKEN", output.getvalue())
        self.assertEqual(printed_payloads(output.getvalue()), ["tg://login?token=SYNTHETIC_TEST_TOKEN"])

    async def test_phone_mode_can_switch_to_official_qr_login_control(self):
        self.html = qr_document(phone=True)
        output = StringIO()
        with redirect_stdout(output):
            self.login_task = asyncio.create_task(self.adapter.login())
            await self.wait_for_output(output)
            self.assertEqual(await self.page.locator("input[type=tel]").count(), 0)
            self.assertFalse(self.login_task.done())
            await self.finish_login()
        self.assertNotIn("SYNTHETIC_TEST_TOKEN", output.getvalue())
        self.assertEqual(printed_payloads(output.getvalue()), ["tg://login?token=SYNTHETIC_TEST_TOKEN"])

    async def test_legacy_login_canvas_is_supported(self):
        self.html = qr_document(legacy=True)
        output = StringIO()
        with redirect_stdout(output):
            self.login_task = asyncio.create_task(self.adapter.login())
            await self.wait_for_output(output)
            self.assertFalse(self.login_task.done())
            await self.finish_login()
        self.assertNotIn("SYNTHETIC_TEST_TOKEN", output.getvalue())
        self.assertEqual(printed_payloads(output.getvalue()), ["tg://login?token=SYNTHETIC_TEST_TOKEN"])

    async def test_refreshed_canvas_updates_scannable_console_qr(self):
        self.html = qr_document()
        output = StringIO()
        with redirect_stdout(output):
            self.login_task = asyncio.create_task(self.adapter.login())
            await self.wait_for_output(output)
            await self.page.evaluate("""url=>new Promise(resolve=>{
                const image=new Image();
                image.onload=()=>{
                    const canvas=document.querySelector('canvas');
                    canvas.width=image.width;canvas.height=image.height;
                    canvas.getContext('2d').drawImage(image,0,0);
                    resolve();
                };image.src=url;
            })""", qr_data_url("SYNTHETIC_REFRESH_TOKEN"))
            async with asyncio.timeout(4):
                while len(printed_payloads(output.getvalue())) < 2:
                    await asyncio.sleep(0.05)
            await self.finish_login()
        self.assertEqual(printed_payloads(output.getvalue()), [
            "tg://login?token=SYNTHETIC_TEST_TOKEN", "tg://login?token=SYNTHETIC_REFRESH_TOKEN"])
        self.assertNotIn("SYNTHETIC_", output.getvalue())

    async def test_two_factor_password_remains_manual_after_qr_disappears(self):
        self.html = qr_document()
        output = StringIO()
        with redirect_stdout(output):
            self.login_task = asyncio.create_task(self.adapter.login())
            await self.wait_for_output(output)
            await self.page.evaluate("document.body.innerHTML='<h1>Enter Your Password</h1><input type=password>'")
            async with asyncio.timeout(4):
                while "QR больше не используется" not in output.getvalue():
                    await asyncio.sleep(0.02)
            self.assertFalse(self.login_task.done())
            self.assertEqual(await self.page.locator("input[type=password]").input_value(), "")
            await self.finish_login()

