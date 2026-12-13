"""Mirror the official login QR in the console while browser login is pending."""

import asyncio
from collections.abc import Awaitable
from contextlib import suppress
from io import BytesIO
import os
import re
import shutil
import sys
import textwrap
from typing import TextIO, TypeVar
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from playwright.async_api import Error as BrowserError
import qrcode
import zxingcpp


_T = TypeVar("_T")
_POLL_INTERVAL = 0.5
_HOSTS = {
    "telegram": {"web.telegram.org"},
    "vk": {"vk.ru", "vk.com", "m.vk.ru", "m.vk.com", "id.vk.ru", "id.vk.com",
           "login.vk.ru", "login.vk.com"},
}


def _official_frame(url: str, platform: str) -> bool:
    try:
        address = urlsplit(url)
        return address.scheme == "https" and address.netloc.lower() in _HOSTS.get(platform, set())
    except ValueError:
        return False


def _authentication_payload(payload: bytes, platform: str) -> bool:
    try:
        address = urlsplit(payload.decode("ascii"))
        if platform == "telegram":
            query = parse_qs(address.query, keep_blank_values=True)
            return (address.scheme == "tg" and address.netloc == "login" and not address.path
                    and not address.fragment and set(query) == {"token"} and len(query["token"]) == 1
                    and re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", query["token"][0]) is not None)
        if platform == "vk":
            query = parse_qs(address.query, keep_blank_values=True)
            return (address.scheme == "https" and address.netloc == "qr.vk.ru" and address.path == "/ca"
                    and not address.fragment and set(query) == {"q"} and len(query["q"]) == 1
                    and bool(query["q"][0].strip()) and len(query["q"][0]) <= 4096)
        return False
    except (ValueError, UnicodeDecodeError):
        return False


def _decode_qr(png: bytes) -> bytes | None:
    """Decode a rendered screenshot entirely in memory, without logging its token."""
    with Image.open(BytesIO(png)) as source:
        image = source.convert("RGB")
        results = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    return results[0].bytes if len(results) == 1 else None


def _qr_matrix(payload: bytes) -> list[list[bool]]:
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
    code.add_data(payload)
    code.make(fit=True)
    return code.get_matrix()


def _render_matrix(matrix: list[list[bool]], *, half_blocks: bool,
                   ansi: bool, unicode: bool = True) -> str:
    rows = []
    if half_blocks and unicode:
        glyph = {(False, False): " ", (True, False): "▀", (False, True): "▄", (True, True): "█"}
        for index in range(0, len(matrix), 2):
            lower = matrix[index+1] if index+1 < len(matrix) else [False]*len(matrix[index])
            rows.append("".join(glyph[(bool(upper), bool(bottom))]
                                for upper, bottom in zip(matrix[index], lower)))
    else:
        dark = "██" if unicode else "##"
        rows = ["".join(dark if cell else "  " for cell in row) for row in matrix]
    if ansi:
        rows = ["\x1b[30;47m" + row + "\x1b[0m" for row in rows]
    return "\n".join(rows)


def _ansi_available(stream: TextIO) -> bool:
    if not getattr(stream, "isatty", lambda: False)() or os.environ.get("TERM") == "dumb":
        return False
    if os.name != "nt":
        return True
    # Classic Windows consoles need virtual-terminal processing explicitly enabled.
    try:
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_ulong()
        kernel = ctypes.windll.kernel32
        return bool(kernel.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode))
                    and kernel.SetConsoleMode(ctypes.c_void_p(handle), mode.value | 0x0004))
    except (AttributeError, OSError, ValueError):
        return False


class _QrConsole:
    def __init__(self, platform: str, stream: TextIO | None = None):
        self.stream = sys.stdout if stream is None else stream
        self.platform = "Telegram" if platform == "telegram" else "VK"
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.ansi = _ansi_available(self.stream)
        try:
            "▀▄█".encode(getattr(self.stream, "encoding", None) or "utf-8")
            self.unicode = True
        except (LookupError, UnicodeEncodeError):
            self.unicode = False
        self.payload: bytes | None = None
        self.lines = 0
        self.shown = False
        self.had_qr = False
        self.warned = False
        self.decode_warned = False
        self.issue: tuple | None = None
        self.writable = True

    def _write(self, text: str) -> None:
        if not self.writable:
            return
        encoding = getattr(self.stream, "encoding", None) or "utf-8"
        try:
            text = text.encode(encoding, errors="backslashreplace").decode(encoding)
        except LookupError:
            pass
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError, UnicodeEncodeError):
            # A closed/legacy IDE output stream must not abort browser login.
            self.writable = False

    def _erase(self) -> None:
        if self.shown and self.ansi:
            self._write("".join("\x1b[1A\r\x1b[2K" for _ in range(self.lines)))
        self.shown = False
        self.lines = 0
        self.payload = None

    def show(self, payload: bytes) -> None:
        matrix = _qr_matrix(payload)
        half = self.unicode
        width = len(matrix[0]) * (1 if half else 2)
        qr_rows = (len(matrix)+1)//2 if half else len(matrix)
        columns, terminal_rows = shutil.get_terminal_size(fallback=(80, 24))
        if self.tty and (width >= columns or qr_rows+1 > terminal_rows):
            self._erase()
            issue = ("size", width, qr_rows, columns, terminal_rows)
            if self.issue != issue:
                self._write(f"QR {self.platform} не помещается: расширьте консоль минимум до {width+1} столбцов "
                            f"и {qr_rows+1} строк или сканируйте код в браузере.\n")
                self.issue = issue
            return
        if self.shown and self.payload == payload:
            return
        self._erase()
        self.issue = None
        if not self.ansi and not self.warned:
            self._write("Для сканирования QR нужен моноширинный шрифт и светлый фон консоли. "
                        "В этом выводе предыдущие коды нельзя стереть; используйте последний.\n")
            self.warned = True
        instructions = ("На телефоне: Telegram → Настройки → Устройства → Подключить устройство."
                        if self.platform == "Telegram" else "Откройте сканер QR в приложении VK на телефоне.")
        header = f"Отсканируйте QR {self.platform}.\n" + instructions
        if self.tty:
            header = "\n".join(textwrap.fill(line, width=max(1, columns-1)) for line in header.splitlines())
        rendered = _render_matrix(matrix, half_blocks=half, ansi=self.ansi, unicode=self.unicode)
        # Instructions may scroll above the QR in a short terminal. Erase only
        # the QR rows later, preserving instructions and earlier application logs.
        self._write(header + "\n")
        block = rendered + "\n"
        self._write(block)
        self.lines = block.count("\n")
        self.shown = self.had_qr = True
        self.payload = payload

    def hide(self) -> None:
        if self.shown:
            self._erase()
            self._write("QR больше не используется. Продолжите вход в браузере.\n")

    def warn(self) -> None:
        if not self.decode_warned:
            self._write("QR пока не удалось прочитать. Продолжите вход в браузере.\n")
            self.decode_warned = True

    def finish(self, *, success: bool) -> None:
        if self.had_qr:
            self._erase()
            self._write(("Вход завершён. " if success else "Ожидание входа завершено. ")
                        + "QR больше не используется.\n")


async def _read_official_qr(page, platform: str, selectors: tuple[str, ...],
                            button_names: tuple[str, ...], switched: set[tuple[int, str]]) -> tuple[bytes | None, bool]:
    failed = False
    frames = list(page.frames)
    # VK ID may open in a separate window. Inspect only popups bound to this
    # login page; another previously opened account tab is outside this login.
    for candidate in tuple(getattr(getattr(page, "context", None), "pages", ())):
        if candidate is page:
            continue
        ancestor = candidate
        for _ in range(4):
            try:
                ancestor = await ancestor.opener()
            except (BrowserError, AttributeError):
                break
            if ancestor is page:
                frames.extend(candidate.frames)
                break
            if ancestor is None:
                break
    for frame in frames:
        if not _official_frame(frame.url, platform):
            continue
        for selector in selectors:
            try:
                matches = frame.locator(selector)
                for index in range(min(await matches.count(), 6)):
                    element = matches.nth(index)
                    if not await element.is_visible():
                        continue
                    screenshot = await element.screenshot(type="png", timeout=1500)
                    try:
                        payload = _decode_qr(screenshot)
                    except (ValueError, OSError, RuntimeError):
                        failed = True
                        continue
                    if payload is not None and _authentication_payload(payload, platform):
                        return payload, failed
                    failed = True
            except BrowserError:
                # Auth navigations detach frames and QR nodes while this poll is running.
                continue
        for name in button_names:
            switch_key = (id(frame), name)
            if switch_key in switched:
                continue
            try:
                matches = frame.get_by_role("button", name=name, exact=True)
                if await matches.count() == 1 and await matches.nth(0).is_visible():
                    # Mark before clicking: a lost receipt must never cause a toggle retry.
                    switched.add(switch_key)
                    await matches.nth(0).click(timeout=1500)
                    break
            except BrowserError:
                continue
    return None, failed


async def wait_with_qr(page, login_wait: Awaitable[_T], *, platform: str,
                       qr_selectors: tuple[str, ...], qr_button_names: tuple[str, ...] = ()) -> _T:
    """Wait for the existing login condition, mirroring only official authentication QR."""
    login_task = asyncio.ensure_future(login_wait)
    scan_task: asyncio.Task | None = None
    console = None
    switched: set[tuple[int, str]] = set()
    success = False
    try:
        try:
            console = _QrConsole(platform)
        except Exception:
            # Closed or unusual IDE streams still permit normal browser login.
            pass
        # Restored sessions often satisfy their login condition without any UI work.
        await asyncio.sleep(0)
        while not login_task.done():
            scan_task = asyncio.create_task(_read_official_qr(page, platform, qr_selectors,
                                                            qr_button_names, switched))
            done, _ = await asyncio.wait((login_task, scan_task), return_when=asyncio.FIRST_COMPLETED)
            if login_task in done:
                break
            try:
                payload, failed = scan_task.result()
            except Exception:
                # QR mirroring is optional. Authentication's own result wins.
                payload, failed = None, True
            scan_task = None
            if console is not None:
                if payload is not None:
                    try:
                        console.show(payload)
                    except Exception:
                        with suppress(Exception):
                            console.hide()
                            console.warn()
                else:
                    with suppress(Exception):
                        console.hide()
                        if failed:
                            console.warn()
            await asyncio.wait((login_task,), timeout=_POLL_INTERVAL)
        result = await login_task
        success = True
        return result
    finally:
        for task in (scan_task, login_task):
            if task is not None:
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        if console is not None:
            with suppress(Exception):
                console.finish(success=success)
