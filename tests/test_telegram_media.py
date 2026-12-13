import os
from pathlib import Path
import shutil
import struct
from tempfile import TemporaryDirectory
import unittest
import zlib

from playwright.async_api import async_playwright

from auto_liker.adapters.telegram_media import capture_profile_photos
from auto_liker.domain import AdapterError


def png_bytes():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00\xff\x00\x00\xff')) + chunk(b'IEND', b''))


class TelegramMediaTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        executable = os.environ.get('AUTO_LIKER_CHROMIUM') or shutil.which('chromium')
        if not executable and not Path(self.pw.chromium.executable_path).is_file():
            self.skipTest('Нужен Chromium для локальных примеров.')
        self.browser = await self.pw.chromium.launch(headless=True, executable_path=executable)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()
        html = ('<div class="chat active"><div class="chat-info"><span class="peer-title" data-peer-id="42"></span></div>'
                '<div class="bubbles-inner"><div class="bubble is-in photo" data-mid="10" data-peer-id="42" '
                'data-timestamp="1795121567"><div class="message">Анна, 25</div><div class="attachment">'
                '<img class="media-photo"><img class="media-photo"></div></div></div></div>')
        await self.page.route('https://web.telegram.org/**', lambda route: route.fulfill(body=html, content_type='text/html; charset=utf-8'))
        await self.page.goto('https://web.telegram.org/k/#42')
        await self.page.evaluate("""bytes => {
            const source=URL.createObjectURL(new Blob([new Uint8Array(bytes)],{type:'image/png'}));
            for(const image of document.querySelectorAll('img'))image.src=source;
        }""", list(png_bytes()))
        await self.page.wait_for_function("[...document.images].every(img=>img.complete&&img.naturalWidth>0)")

    async def test_save_actual_blob_photo_deduplicates_same_media_and_returns_durable_path(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / 'private' / 'photos'
            photos = await capture_profile_photos(self.page, '42', '#42', '10', output)
            self.assertEqual(len(photos), 1)
            saved = Path(photos[0])
            self.assertTrue(saved.is_absolute())
            self.assertEqual(saved.parent, output.resolve())
            self.assertEqual(saved.suffix, '.png')
            self.assertEqual(saved.read_bytes(), png_bytes())
            again = await capture_profile_photos(self.page, '42', '#42', '10', output)
            self.assertEqual(again, photos)
            self.assertEqual(len(list(output.iterdir())), 1)

    async def test_disabled_storage_and_text_only_profiles_return_no_files(self):
        self.assertEqual(await capture_profile_photos(object(), '42', '#42', '10', None), ())
        await self.page.locator('.bubble').evaluate("el=>{el.classList.remove('photo');el.querySelector('.attachment').remove()}")
        with TemporaryDirectory() as directory:
            self.assertEqual(await capture_profile_photos(self.page, '42', '#42', '10', Path(directory)), ())
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_wrong_chat_or_changed_source_cannot_save_another_person(self):
        for mutation in ("location.hash='#99'", "document.querySelector('.peer-title').dataset.peerId='99'"):
            with self.subTest(mutation=mutation), TemporaryDirectory() as directory:
                await self.page.evaluate(mutation)
                with self.assertRaises(AdapterError):
                    await capture_profile_photos(self.page, '42', '#42', '10', Path(directory))
                self.assertEqual(list(Path(directory).iterdir()), [])
                await self.page.evaluate("location.hash='#42';document.querySelector('.peer-title').dataset.peerId='42'")
        with TemporaryDirectory() as directory:
            await self.page.evaluate("""() => {
                const original=window.fetch;
                window.fetch=async(...args)=>{const response=await original(...args);location.hash='#99';return response};
            }""")
            with self.assertRaises(AdapterError):
                await capture_profile_photos(self.page, '42', '#42', '10', Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_capture_never_fetches_an_external_profile_text_image(self):
        await self.page.route('https://example.com/**', lambda route: route.abort())
        await self.page.locator('img').evaluate_all("images=>images.forEach(img=>img.src='https://example.com/tracker.jpg')")
        with TemporaryDirectory() as directory:
            with self.assertRaises(AdapterError):
                await capture_profile_photos(self.page, '42', '#42', '10', Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_observed_caption_and_timestamp_are_checked_before_capture(self):
        for expected_text, expected_time in (("Другая анкета", 1795121567000), ("Анна, 25", 1795121568000)):
            with self.subTest(text=expected_text, timestamp=expected_time), TemporaryDirectory() as directory:
                with self.assertRaises(AdapterError):
                    await capture_profile_photos(self.page, '42', '#42', '10', Path(directory),
                                                 expected_text=expected_text, expected_timestamp=expected_time)
                self.assertEqual(list(Path(directory).iterdir()), [])
        with TemporaryDirectory() as directory:
            photos = await capture_profile_photos(self.page, '42', '#42', '10', Path(directory),
                                                 expected_text="Анна, 25", expected_timestamp=1795121567000)
            self.assertEqual(len(photos), 1)

    async def test_capture_returns_the_selected_chat_to_the_latest_message(self):
        await self.page.evaluate("""() => {
            const history=document.querySelector('.bubbles-inner');
            history.style.cssText='height:160px;overflow:auto';
            document.querySelector('.bubble').style.height='600px';
            history.insertAdjacentHTML('beforeend','<div style="height:80px">Вернуться к анкетам</div>');
            history.scrollTop=0;
        }""")
        with TemporaryDirectory() as directory:
            await capture_profile_photos(self.page, '42', '#42', '10', Path(directory))
        await self.page.wait_for_function("""() => {
            const history=document.querySelector('.bubbles-inner');
            return history.scrollTop+history.clientHeight>=history.scrollHeight-2;
        }""", timeout=1000)
