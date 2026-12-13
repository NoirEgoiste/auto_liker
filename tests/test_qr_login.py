import asyncio
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import re
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import qrcode
import zxingcpp

from auto_liker.adapters.qr_login import (
    _QrConsole, _ansi_available, _authentication_payload, _decode_qr, _qr_matrix, _render_matrix, wait_with_qr,
)


TG_TOKEN = b"tg://login?token=local-test-token-A"


def png(payload):
    output = BytesIO()
    qrcode.make(payload).save(output, format="PNG")
    return output.getvalue()


class Output(StringIO):
    def __init__(self, *, tty=False, encoding="utf-8"):
        super().__init__()
        self.tty = tty
        self._encoding = encoding

    @property
    def encoding(self):
        return self._encoding

    def isatty(self):
        return self.tty


class Element:
    def __init__(self, screenshots=(), *, visible=True, on_screenshot=None):
        self.screenshots = list(screenshots)
        self.visible = visible
        self.on_screenshot = on_screenshot
        self.reads = self.clicks = 0

    async def is_visible(self):
        return self.visible

    async def screenshot(self, **kwargs):
        self.reads += 1
        if self.on_screenshot:
            await self.on_screenshot()
        if len(self.screenshots) > 1:
            return self.screenshots.pop(0)
        return self.screenshots[0]

    async def click(self, **kwargs):
        self.clicks += 1


class Locator:
    def __init__(self, elements=()):
        self.elements = list(elements)

    async def count(self):
        return len(self.elements)

    def nth(self, index):
        return self.elements[index]


class Frame:
    def __init__(self, url, *, element=None, button=None):
        self.url = url
        self.element = element
        self.button = button
        self.button_lookups = []
        self.scans = 0

    def locator(self, selector):
        self.scans += 1
        return Locator([self.element] if selector == "canvas.qr" and self.element else [])

    def get_by_role(self, role, *, name, exact):
        self.button_lookups.append((role, name, exact))
        return Locator([self.button] if name == "Войти по QR-коду" and self.button else [])


class QrRenderingTests(unittest.TestCase):
    def test_windows_ansi_requires_enabling_virtual_terminal_processing(self):
        output = Output(tty=True)
        output.fileno = lambda: 1
        kernel = SimpleNamespace(GetConsoleMode=Mock(return_value=1), SetConsoleMode=Mock(return_value=1))
        fake_ctypes = SimpleNamespace(
            c_ulong=lambda: SimpleNamespace(value=0), c_void_p=lambda handle: handle, byref=lambda mode: mode,
            windll=SimpleNamespace(kernel32=kernel),
        )
        with patch("auto_liker.adapters.qr_login.os.name", "nt"), \
                patch.dict("sys.modules", {"ctypes": fake_ctypes, "msvcrt": SimpleNamespace(get_osfhandle=lambda fd: 42)}), \
                patch.dict("os.environ", {"TERM": "xterm"}):
            self.assertTrue(_ansi_available(output))
            kernel.SetConsoleMode.assert_called_once_with(42, 4)
            kernel.GetConsoleMode.return_value = 0
            self.assertFalse(_ansi_available(output))

    def test_only_official_login_payload_shapes_are_accepted(self):
        self.assertTrue(_authentication_payload(TG_TOKEN, "telegram"))
        self.assertTrue(_authentication_payload(b"https://qr.vk.ru/ca?q=synthetic_token", "vk"))
        for payload in (b"https://qr.vk.ru.evil.invalid/ca?q=secret", b"https://qr.vk.ru/other?q=secret",
                        b"https://qr.vk.ru/ca?q=", b"https://qr.vk.ru/ca?q=one&q=two",
                        b"https://qr.vk.ru/ca?q=one&other=two", b"http://qr.vk.ru/ca?q=one",
                        b"https://qr.vk.ru/ca?q=one#fragment", b"https://vk.ru/advert"):
            with self.subTest(payload=payload):
                self.assertFalse(_authentication_payload(payload, "vk"))
        self.assertFalse(_authentication_payload(b"tg://login?token=one&token=two", "telegram"))
        self.assertFalse(_authentication_payload(b"tg://resolve?domain=bot", "telegram"))

    def test_real_png_decodes_exact_bytes_without_files(self):
        self.assertEqual(_decode_qr(png(TG_TOKEN)), TG_TOKEN)

    def test_halfblock_terminal_roundtrip_is_scannable_and_has_quiet_zone(self):
        matrix = _qr_matrix(TG_TOKEN)
        rendered = _render_matrix(matrix, half_blocks=True, ansi=True)
        self.assertIn("\x1b[30;47m", rendered)
        rows = re.sub(r"\x1b\[[0-9;]*m", "", rendered).splitlines()
        expanded = []
        bits = {" ": (False, False), "▀": (True, False), "▄": (False, True), "█": (True, True)}
        for row in rows:
            expanded.extend([[bits[char][offset] for char in row] for offset in (0, 1)])
        self.assertTrue(all(not cell for row in expanded[:4] for cell in row))
        image = Image.new("L", (len(expanded[0]), len(expanded)), 255)
        image.putdata([0 if value else 255 for row in expanded for value in row])
        decoded = zxingcpp.read_barcode(image.resize((image.width*8, image.height*8), Image.Resampling.NEAREST))
        self.assertEqual(decoded.bytes, TG_TOKEN)

    def test_ascii_fallback_roundtrip_contains_no_ansi_or_unicode(self):
        rendered = _render_matrix(_qr_matrix(TG_TOKEN), half_blocks=False, ansi=False, unicode=False)
        rendered.encode("ascii")
        self.assertNotIn("\x1b", rendered)
        rows = rendered.splitlines()
        image = Image.new("L", (len(rows[0])//2, len(rows)), 255)
        image.putdata([0 if row[index:index+2] == "##" else 255 for row in rows for index in range(0, len(row), 2)])
        decoded = zxingcpp.read_barcode(image.resize((image.width*8, image.height*8), Image.Resampling.NEAREST))
        self.assertEqual(decoded.bytes, TG_TOKEN)

    def test_tty_refresh_erases_old_code_and_auth_cleanup_erases_current(self):
        output = Output(tty=True)
        with patch("auto_liker.adapters.qr_login.shutil.get_terminal_size", return_value=(120, 60)):
            console = _QrConsole("telegram", output)
            console.show(TG_TOKEN)
            first = output.getvalue()
            console.show(TG_TOKEN)
            self.assertEqual(output.getvalue(), first)
            console.show(b"tg://login?token=local-test-token-B")
            console.finish(success=True)
        self.assertGreaterEqual(output.getvalue().count("\x1b[2K"), 2)
        self.assertIn("QR больше не используется", output.getvalue())
        self.assertNotIn(TG_TOKEN.decode(), output.getvalue())

    def test_narrow_terminal_warns_instead_of_wrapping_code(self):
        output = Output(tty=True)
        with patch("auto_liker.adapters.qr_login.shutil.get_terminal_size", return_value=(10, 20)):
            _QrConsole("telegram", output).show(TG_TOKEN)
        self.assertIn("расширьте", output.getvalue().lower())
        self.assertNotIn("▀", output.getvalue())

    def test_short_terminal_warns_and_retries_same_payload_after_resize(self):
        output = Output(tty=True)
        required_rows = (len(_qr_matrix(TG_TOKEN))+1)//2 + 1
        with patch("auto_liker.adapters.qr_login.shutil.get_terminal_size", return_value=(120, 5)) as size:
            console = _QrConsole("telegram", output)
            console.show(TG_TOKEN)
            self.assertIn(f"{required_rows} строк", output.getvalue())
            self.assertNotIn("Отсканируйте", output.getvalue())
            size.return_value = (120, required_rows)
            console.show(TG_TOKEN)
            self.assertIn("Отсканируйте", output.getvalue())
            self.assertEqual(console.lines, required_rows-1)

    def test_shrinking_terminal_invalidates_same_payload_before_deduplication(self):
        output = Output(tty=True)
        with patch("auto_liker.adapters.qr_login.shutil.get_terminal_size", return_value=(120, 60)) as size:
            console = _QrConsole("telegram", output)
            console.show(TG_TOKEN)
            first = output.getvalue()
            console.show(TG_TOKEN)
            self.assertEqual(output.getvalue(), first)
            size.return_value = (10, 5)
            console.show(TG_TOKEN)
            self.assertFalse(console.shown)
            self.assertIn("расширьте", output.getvalue())
            self.assertIn("\x1b[2K", output.getvalue())
            size.return_value = (120, 60)
            console.show(TG_TOKEN)
        self.assertEqual(output.getvalue().count("Отсканируйте"), 2)

    def test_tty_erases_only_qr_rows_and_retains_scanner_instructions(self):
        output = Output(tty=True)
        qr_rows = (len(_qr_matrix(TG_TOKEN))+1)//2
        with patch("auto_liker.adapters.qr_login.shutil.get_terminal_size", return_value=(120, qr_rows+1)):
            console = _QrConsole("telegram", output)
            console.show(TG_TOKEN)
            self.assertEqual(console.lines, qr_rows)
            console.finish(success=True)
        self.assertEqual(output.getvalue().count("\x1b[2K"), qr_rows)
        self.assertIn("Устройства", output.getvalue())

    def test_redirected_output_uses_plain_ascii_when_stream_cannot_encode_blocks(self):
        output = Output(encoding="ascii")
        console = _QrConsole("telegram", output)
        console.show(TG_TOKEN)
        console.finish(success=True)
        self.assertNotIn("\x1b", output.getvalue())
        self.assertIn("##", output.getvalue())
        self.assertNotIn(TG_TOKEN.decode(), output.getvalue())


class QrLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_output_stream_does_not_abort_browser_login(self):
        output = StringIO()
        output.close()
        page = type("Page", (), {"frames": []})()

        async def ready():
            await asyncio.sleep(0)
            return "browser login succeeded"

        with redirect_stdout(output):
            self.assertEqual(await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)),
                             "browser login succeeded")

    async def test_saved_session_finishes_without_reading_or_printing_qr(self):
        element = Element([png(TG_TOKEN)])
        page = type("Page", (), {"frames": [Frame("https://web.telegram.org/k/", element=element)]})()

        async def ready():
            return "logged-in"

        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)),
                             "logged-in")
        self.assertEqual(element.reads, 0)
        self.assertEqual(output.getvalue(), "")

    async def test_refresh_is_printed_once_and_login_stops_observation(self):
        finished = asyncio.Event()
        element = Element([png(TG_TOKEN), png(TG_TOKEN), png(b"tg://login?token=local-test-token-B")])
        page = type("Page", (), {"frames": [Frame("https://web.telegram.org/k/", element=element)]})()
        output = StringIO()

        async def ready():
            while output.getvalue().count("Отсканируйте") < 2:
                await asyncio.sleep(0)
            finished.set()
            return 42

        with redirect_stdout(output), patch("auto_liker.adapters.qr_login._POLL_INTERVAL", 0.001):
            self.assertEqual(await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)), 42)
        self.assertTrue(finished.is_set())
        self.assertEqual(output.getvalue().count("Отсканируйте"), 2)
        self.assertIn("QR больше не используется", output.getvalue())
        self.assertNotIn("tg://login", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())

    async def test_disappeared_qr_is_invalidated_during_password_wait(self):
        element = Element([png(TG_TOKEN)])
        frame = Frame("https://web.telegram.org/k/", element=element)
        page = type("Page", (), {"frames": [frame]})()
        output = StringIO()

        async def ready():
            while "Отсканируйте" not in output.getvalue():
                await asyncio.sleep(0)
            frame.element = None
            while "QR больше не используется" not in output.getvalue():
                await asyncio.sleep(0)
            return "password accepted"

        with redirect_stdout(output), patch("auto_liker.adapters.qr_login._POLL_INTERVAL", 0.001):
            self.assertEqual(await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)),
                             "password accepted")
        self.assertEqual(output.getvalue().count("Отсканируйте"), 1)

    async def test_only_bound_auth_popup_is_observed(self):
        unrelated = Element([png(TG_TOKEN)])
        popup_element = Element([png(TG_TOKEN)])
        page = type("Page", (), {"frames": []})()
        popup = type("Popup", (), {"frames": [Frame("https://web.telegram.org/k/", element=popup_element)]})()
        foreign = type("Popup", (), {"frames": [Frame("https://web.telegram.org/k/", element=unrelated)]})()

        async def opener():
            return page

        async def no_opener():
            return None

        popup.opener = opener
        foreign.opener = no_opener
        page.context = type("Context", (), {"pages": [page, foreign, popup]})()
        output = StringIO()

        async def ready():
            while "Отсканируйте" not in output.getvalue():
                await asyncio.sleep(0)

        with redirect_stdout(output):
            await asyncio.wait_for(wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)), 1)
        self.assertEqual(popup_element.reads, 1)
        self.assertEqual(unrelated.reads, 0)

    async def test_untrusted_frames_and_non_authentication_payload_are_not_printed(self):
        unsafe = Element([png(TG_TOKEN)])
        marketing = Element([png(b"https://example.invalid/advert")])
        page = type("Page", (), {"frames": [Frame("https://web.telegram.org.evil.invalid/k/", element=unsafe),
                                              Frame("https://web.telegram.org/k/", element=marketing)]})()

        async def ready():
            while marketing.reads < 1:
                await asyncio.sleep(0)

        output = StringIO()
        with redirect_stdout(output):
            await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",))
        self.assertEqual(unsafe.reads, 0)
        self.assertNotIn("Отсканируйте", output.getvalue())
        self.assertNotIn("example.invalid", output.getvalue())

    async def test_exact_switch_button_is_clicked_only_once(self):
        button = Element()
        frame = Frame("https://web.telegram.org/k/", button=button)
        page = type("Page", (), {"frames": [frame]})()

        async def ready():
            while frame.scans < 3:
                await asyncio.sleep(0)

        with redirect_stdout(StringIO()), patch("auto_liker.adapters.qr_login._POLL_INTERVAL", 0.001):
            await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",),
                               qr_button_names=("Войти по QR-коду",))
        self.assertEqual(button.clicks, 1)
        self.assertTrue(all(exact for _, _, exact in frame.button_lookups))

    async def test_login_exception_identity_is_preserved(self):
        error = RuntimeError("manual check required")

        async def failed():
            await asyncio.sleep(0)
            raise error

        page = type("Page", (), {"frames": []})()
        with redirect_stdout(StringIO()), self.assertRaises(RuntimeError) as caught:
            await wait_with_qr(page, failed(), platform="telegram", qr_selectors=("canvas.qr",))
        self.assertIs(caught.exception, error)

    async def test_cancel_cancels_login_wait_and_inflight_screenshot(self):
        login_cancelled = asyncio.Event()
        screenshot_started = asyncio.Event()
        screenshot_cancelled = asyncio.Event()

        async def ready():
            try:
                await asyncio.Future()
            finally:
                login_cancelled.set()

        async def screenshot():
            screenshot_started.set()
            try:
                await asyncio.Future()
            finally:
                screenshot_cancelled.set()

        page = type("Page", (), {"frames": [Frame("https://web.telegram.org/k/",
                                                 element=Element([png(TG_TOKEN)], on_screenshot=screenshot))]})()
        with redirect_stdout(StringIO()):
            task = asyncio.create_task(wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)))
            await asyncio.wait_for(screenshot_started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(login_cancelled.is_set())
        self.assertTrue(screenshot_cancelled.is_set())

    async def test_qr_decode_failure_does_not_fail_manual_login(self):
        element = Element([b"invalid png"])
        page = type("Page", (), {"frames": [Frame("https://web.telegram.org/k/", element=element)]})()

        async def ready():
            while element.reads < 2:
                await asyncio.sleep(0)
            return "manual success"

        output = StringIO()
        with redirect_stdout(output), patch("auto_liker.adapters.qr_login._POLL_INTERVAL", 0.001):
            self.assertEqual(await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)),
                             "manual success")
        self.assertEqual(output.getvalue().count("браузере"), 1)

    async def test_unreadable_qr_candidate_warns_once_without_decoding_exception(self):
        buffer = BytesIO()
        Image.new("RGB", (80, 80), "white").save(buffer, format="PNG")
        element = Element([buffer.getvalue()])
        page = type("Page", (), {"frames": [Frame("https://web.telegram.org/k/", element=element)]})()

        async def ready():
            while element.reads < 3:
                await asyncio.sleep(0)

        output = StringIO()
        with redirect_stdout(output), patch("auto_liker.adapters.qr_login._POLL_INTERVAL", 0.001):
            await wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",))
        self.assertEqual(output.getvalue().count("QR пока не удалось прочитать"), 1)

    async def test_vk_official_iframe_authentication_qr_is_printed_without_raw_url(self):
        token = b"https://qr.vk.ru/ca?q=SYNTHETIC_TEST_TOKEN"
        page = type("Page", (), {"frames": [Frame("https://id.vk.ru/qr_auth", element=Element([png(token)]))]})()
        output = StringIO()

        async def ready():
            while "Отсканируйте" not in output.getvalue():
                await asyncio.sleep(0)

        with redirect_stdout(output):
            await asyncio.wait_for(wait_with_qr(page, ready(), platform="vk", qr_selectors=("canvas.qr",)), 1)
        self.assertNotIn(token.decode(), output.getvalue())
        self.assertIn("Отсканируйте QR VK", output.getvalue())

    async def test_qr_renderer_failure_does_not_mask_login_exception(self):
        error = RuntimeError("original authentication diagnostic")
        element = Element([png(TG_TOKEN)])
        page = type("Page", (), {"frames": [Frame("https://web.telegram.org/k/", element=element)]})()
        output = StringIO()

        async def ready():
            while "браузере" not in output.getvalue():
                await asyncio.sleep(0)
            raise error

        with redirect_stdout(output), patch("auto_liker.adapters.qr_login._qr_matrix", side_effect=ValueError), \
                self.assertRaises(RuntimeError) as caught:
            await asyncio.wait_for(wait_with_qr(page, ready(), platform="telegram", qr_selectors=("canvas.qr",)), 1)
        self.assertIs(caught.exception, error)

