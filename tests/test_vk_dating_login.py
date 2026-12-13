"""URL and request-target validation without opening a browser or an account."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from auto_liker.adapters.vk_dating import DATING_URL, VkDatingAdapter, _target
from auto_liker.domain import AdapterError


def page_with_continue(url):
    observer = SimpleNamespace(evaluate=AsyncMock(return_value=None))
    frame = SimpleNamespace(
        url="https://miniapp.vkdating-app.ru/index.html#/",
        locator=Mock(return_value=SimpleNamespace(count=AsyncMock(return_value=1))),
        evaluate_handle=AsyncMock(return_value=observer),
        is_detached=Mock(return_value=False),
    )
    button = SimpleNamespace(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True),
                             click=AsyncMock())
    page = SimpleNamespace(url=url, frames=[frame], goto=AsyncMock(), get_by_role=Mock(return_value=button))

    async def leave_challenge(*args, **kwargs):
        page.url = DATING_URL

    page.wait_for_url = AsyncMock(side_effect=leave_challenge)
    return page, button


class DatingUrlTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsafe_dating_links_are_rejected_before_navigation(self):
        for link in (
            "http://vk.ru/dating", "https://vk.ru.evil.invalid/dating",
            "https://evil.invalid/vk.ru/dating", "https://user:password@vk.ru/dating",
            "https://vk.ru:444/dating", "https://vk.ru/dating?token=fixture",
            "https://vk.ru/dating#/likes", "https://vk.ru/dating/feed",
            "https://vk.ru//dating", "https://vk.ru/dating%2ffeed",
        ):
            with self.subTest(link=link):
                page, button = page_with_continue(DATING_URL)
                adapter = VkDatingAdapter(page)
                with self.assertRaises(AdapterError):
                    await adapter.open_chat(link)
                page.goto.assert_not_awaited()
                button.click.assert_not_awaited()

    async def test_unsupported_landing_contexts_never_activate_continue(self):
        for url in (
            "https://evil.invalid/challenge.html", "https://vk.ru.evil.invalid/challenge.html",
            "https://vk.ru/feed", "http://vk.ru/challenge.html",
            "https://user:password@vk.ru/challenge.html", "https://vk.ru:444/challenge.html",
        ):
            with self.subTest(url=url):
                page, button = page_with_continue(url)
                adapter = VkDatingAdapter(page)
                with self.assertRaises(AdapterError):
                    await adapter._ready(allow_continue=True, timeout=0.01)
                button.click.assert_not_awaited()
                page.wait_for_url.assert_not_awaited()


def request(content_type, body):
    return SimpleNamespace(headers={"content-type": content_type}, post_data_buffer=body)


def multipart(*values):
    boundary = "fixture-boundary"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="user_id"\r\n\r\n{value}\r\n'
        for value in values
    ]
    body = ("".join(parts) + f"--{boundary}--\r\n").encode()
    return request(f"multipart/form-data; boundary={boundary}", body)


class TargetTests(unittest.TestCase):
    def test_single_positive_target_is_read_in_supported_formats(self):
        for payload in (
            multipart("101"), request("application/x-www-form-urlencoded", b"user_id=101"),
            request("application/json", b'{"user_id":101}'),
            request("application/json", b'{"user_id":"101"}'),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(_target(payload), "101")

    def test_duplicate_multipart_and_urlencoded_targets_are_rejected(self):
        for payload in (multipart("101", "202"), multipart("101", "101"),
                        request("application/x-www-form-urlencoded", b"user_id=101&user_id=202")):
            with self.subTest(payload=payload):
                self.assertIsNone(_target(payload))

    def test_json_boolean_float_and_nonpositive_targets_are_rejected(self):
        for value in (True, False, 101.0, 0, -1, None, [], {}, "", "other", "１０１"):
            with self.subTest(value=value):
                self.assertIsNone(_target(request("application/json", json.dumps({"user_id": value}).encode())))

    def test_missing_malformed_and_unsupported_payloads_are_rejected(self):
        for payload in (request("application/json", b"not-json"), request("application/json", b"{}"),
                        request("application/json", b"[]"), request("text/plain", b"user_id=101"),
                        request("application/x-www-form-urlencoded", b"user_id=")):
            with self.subTest(payload=payload):
                self.assertIsNone(_target(payload))
