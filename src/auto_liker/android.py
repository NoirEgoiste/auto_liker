"""Android inspection and guarded native clicks through an existing Appium server."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import ipaddress
import json
import math
import os
from pathlib import Path
import re
from typing import Any, TypeVar
from urllib.parse import unquote, urlsplit
from uuid import uuid4
import warnings
import xml.etree.ElementTree as ET

from PIL import Image

from .domain import ActionNotSent, ActionUncertain, AdapterError, ButtonInfo, ManualCheckRequired


_T = TypeVar('_T')
_MAX_XML_BYTES = 2_000_000
_MAX_NODES = 10_000
_MAX_PNG_BYTES = 20_000_000
_MAX_IMAGE_PIXELS = 20_000_000
_BOUNDS = re.compile(r'\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]')
_LOCAL_APPIUM_HOSTS = frozenset({'localhost', 'appium', 'host.docker.internal'})


@dataclass(frozen=True)
class AndroidSettings:
    server_url: str = 'http://127.0.0.1:4723'
    udid: str | None = None
    device_name: str = 'Android'
    app_package: str = 'com.twinby'
    command_timeout: float = 30.0
    connection_timeout: float = 240.0
    capture_images: bool = False

    def __post_init__(self) -> None:
        if type(self.capture_images) is not bool:
            raise ValueError('Параметр capture_images должен быть True или False.')
        valid = False
        try:
            address = urlsplit(self.server_url)
            host = address.hostname or ''
            port = address.port
            if host.lower() in _LOCAL_APPIUM_HOSTS:
                local = True
            else:
                ip = ipaddress.ip_address(host)
                local = (ip.is_loopback or ((ip.is_private or ip.is_link_local)
                         and not (ip.is_unspecified or ip.is_multicast or ip.is_reserved)))
            path = unquote(address.path)
            valid = (address.scheme in {'http', 'https'} and local
                     and address.username is None and address.password is None
                     and not address.query and not address.fragment
                     and (port is None or 1 <= port <= 65535)
                     and '\\' not in path and all(part not in {'.', '..'} for part in path.split('/')))
        except (TypeError, ValueError, AttributeError):
            pass
        if not valid:
            raise ValueError('Укажите URL локального Appium: HTTP(S), localhost, appium, host.docker.internal или частный IP, без логина и параметров.')
        if self.udid is not None and (not isinstance(self.udid, str)
                or re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', self.udid) is None):
            raise ValueError('Укажите непустой идентификатор Android-устройства из adb devices.')
        if (not isinstance(self.device_name, str) or not self.device_name.strip()
                or len(self.device_name) > 200 or not self.device_name.isprintable()):
            raise ValueError('Укажите непустое имя Android-устройства.')
        if (not isinstance(self.app_package, str)
                or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+', self.app_package) is None):
            raise ValueError('Укажите корректное имя пакета Android-приложения.')
        if (type(self.command_timeout) not in (int, float)
                or not 0 < self.command_timeout <= 300 or not math.isfinite(self.command_timeout)):
            raise ValueError('Тайм-аут Android-команды должен быть числом от 0 до 300 секунд, не включая 0.')
        if (type(self.connection_timeout) not in (int, float)
                or not 0 < self.connection_timeout <= 300 or not math.isfinite(self.connection_timeout)):
            raise ValueError('Тайм-аут подключения Android должен быть числом от 0 до 300 секунд, не включая 0.')

    def capabilities(self) -> dict[str, Any]:
        values = {
            'platformName': 'Android',
            'appium:automationName': 'UiAutomator2',
            'appium:deviceName': self.device_name,
            'appium:appPackage': self.app_package,
            'appium:noReset': True,
            'appium:autoLaunch': False,
            'appium:autoGrantPermissions': False,
            'appium:dontStopAppOnReset': True,
            'appium:skipUnlock': True,
            'appium:skipLogcatCapture': True,
            'appium:newCommandTimeout': 600,
            'appium:uiautomator2ServerInstallTimeout': 120_000,
            'appium:uiautomator2ServerLaunchTimeout': 60_000,
        }
        if self.udid is not None:
            values['appium:udid'] = self.udid
        return values


@dataclass(frozen=True)
class AndroidNode:
    resource_id: str
    content_desc: str
    text: str
    class_name: str
    package: str
    clickable: bool
    enabled: bool
    bounds: tuple[int, int, int, int] | None
    displayed: bool
    password: bool
    editable: bool


@dataclass(frozen=True)
class AndroidImageDigest:
    bounds: tuple[int, int, int, int]
    digest: str


@dataclass(frozen=True)
class AndroidSnapshot:
    package: str
    xml: str
    nodes: tuple[AndroidNode, ...]
    image_digests: tuple[AndroidImageDigest, ...] = ()


class AndroidSnapshotChanged(AdapterError):
    """The XML changed while pixels were captured; observe again without acting."""


@dataclass(frozen=True)
class InspectionArtifacts:
    directory: Path
    xml_path: Path
    nodes_path: Path
    screenshot_path: Path | None


def _ui_tree(xml: str) -> ET.Element:
    try:
        size = len(xml.encode('utf-8')) if isinstance(xml, str) else 0
    except UnicodeError as exc:
        raise AdapterError('Android вернул повреждённую кодировку структуры экрана.') from exc
    if (not isinstance(xml, str) or not xml.strip() or size > _MAX_XML_BYTES
            or re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', xml, re.IGNORECASE)):
        raise AdapterError('Android вернул пустую, небезопасную или слишком большую структуру экрана.')
    try:
        tree = ET.fromstring(xml)
    except (ET.ParseError, ValueError) as exc:
        raise AdapterError('Не удалось прочитать XML-структуру Android-экрана.') from exc
    pending = [(tree, 0)]
    count = 0
    while pending:
        element, depth = pending.pop()
        count += 1
        if count > _MAX_NODES or depth > 256:
            raise AdapterError('Структура Android-экрана содержит слишком много вложенных элементов.')
        pending.extend((child, depth+1) for child in element)
    return tree


def _editable(element: ET.Element) -> bool:
    values = element.attrib
    return (values.get('password') == 'true' or values.get('editable') == 'true'
            or 'EditText' in values.get('class', element.tag))


def _redact_tree(tree: ET.Element) -> None:
    pending = [(tree, False)]
    while pending:
        element, parent_editable = pending.pop()
        editable = parent_editable or _editable(element)
        if editable:
            element.set('text', '')
            element.set('content-desc', '')
            element.text = None
            element.tail = None
        pending.extend((child, editable) for child in element)


def _nodes(tree: ET.Element) -> tuple[AndroidNode, ...]:
    rows = []

    def visit(element: ET.Element, inherited_package: str = '', inherited_visible: bool = True,
              inherited_editable: bool = False) -> None:
        values = element.attrib
        package = values.get('package', inherited_package)
        visible = inherited_visible and values.get('displayed', values.get('visible-to-user', 'true')) == 'true'
        editable = inherited_editable or _editable(element)
        if values and any(key in values for key in ('class', 'package', 'resource-id', 'content-desc', 'bounds')):
            bounds = None
            raw_bounds = values.get('bounds', '')
            if raw_bounds:
                match = _BOUNDS.fullmatch(raw_bounds)
                if match is None:
                    raise AdapterError('Android вернул некорректные границы элемента экрана.')
                bounds = tuple(int(value) for value in match.groups())
                if bounds[2] < bounds[0] or bounds[3] < bounds[1]:
                    raise AdapterError('Android вернул некорректные границы элемента экрана.')
                visible = visible and bounds[2] > bounds[0] and bounds[3] > bounds[1]
            rows.append(AndroidNode(
                resource_id=values.get('resource-id', ''), content_desc=values.get('content-desc', ''),
                text=values.get('text', ''), class_name=values.get('class', element.tag), package=package,
                clickable=values.get('clickable') == 'true', enabled=values.get('enabled', 'true') == 'true',
                bounds=bounds, displayed=visible, password=values.get('password') == 'true',
                editable=editable,
            ))
        for child in element:
            visit(child, package, visible, editable)

    visit(tree)
    return tuple(rows)


def parse_ui(xml: str) -> tuple[AndroidNode, ...]:
    """Inspect native attributes, suppressing values of editable authentication fields."""
    tree = _ui_tree(xml)
    _redact_tree(tree)
    return _nodes(tree)


def _xpath_literal(value: str) -> str:
    if "'" not in value:
        return "'" + value + "'"
    if '"' not in value:
        return '"' + value + '"'
    return 'concat(' + ', "\'", '.join("'" + part + "'" for part in value.split("'")) + ')'


def _target_attributes(target: AndroidNode) -> tuple[tuple[str, str], ...]:
    left, top, right, bottom = target.bounds
    return tuple((name, value) for name, value in (
        ('package', target.package), ('class', target.class_name),
        ('resource-id', target.resource_id), ('content-desc', target.content_desc),
        ('text', target.text), ('bounds', f'[{left},{top}][{right},{bottom}]'),
    ) if value)


def _image_digests(png: bytes, nodes: tuple[AndroidNode, ...], package: str) -> tuple[AndroidImageDigest, ...]:
    """Hash a stable central image region in memory; never persist the pixels."""
    try:
        if not isinstance(png, bytes) or not 0 < len(png) <= _MAX_PNG_BYTES:
            raise ValueError('invalid screenshot size')
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(png)) as image:
                width, height = image.size
                if image.format != 'PNG' or not 0 < width*height <= _MAX_IMAGE_PIXELS:
                    raise ValueError('invalid screenshot dimensions or format')
                image.verify()
            with Image.open(BytesIO(png)) as image:
                image.load()
                digests = []
                for node in nodes:
                    if (node.package != package or not node.displayed or node.editable
                            or not node.class_name.endswith('ImageView') or node.bounds is None):
                        continue
                    left, top, right, bottom = node.bounds
                    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                        continue
                    crop = (left + (right-left)*20//100, top + (bottom-top)*12//100,
                            left + (right-left)*80//100, top + (bottom-top)*50//100)
                    if crop[2] <= crop[0] or crop[3] <= crop[1]:
                        continue
                    region = image.crop(crop).convert('RGB').resize((64, 64), Image.Resampling.BILINEAR)
                    digests.append(AndroidImageDigest(node.bounds, hashlib.sha256(region.tobytes()).hexdigest()))
                return tuple(digests)
    except Exception as exc:
        raise AdapterError('Не удалось проверить изображение Android-экрана.') from exc


def _create_driver(settings: AndroidSettings):
    try:
        from appium import webdriver
        from appium.options.android import UiAutomator2Options
        from appium.webdriver.client_config import AppiumClientConfig
    except ImportError as exc:
        raise AdapterError('Установите поддержку Twinby командой uv sync --extra twinby.') from exc
    options = UiAutomator2Options().load_capabilities(settings.capabilities())
    config = AppiumClientConfig(remote_server_addr=settings.server_url, timeout=settings.connection_timeout)
    driver = webdriver.Remote(options=options, client_config=config)
    config.timeout = settings.command_timeout
    return driver


async def _settle(task: asyncio.Task[_T]) -> _T:
    """A cancelled HTTP caller must not leave a background driver operation running."""
    while not task.done():
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


class AndroidSession:
    def __init__(self, driver, settings: AndroidSettings):
        self._driver = driver
        self.settings = settings
        self._lock = asyncio.Lock()
        self._closed = False

    async def _run(self, operation: Callable[[], _T], detail: str) -> _T:
        task = asyncio.create_task(asyncio.to_thread(operation))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            with suppress(Exception):
                await _settle(task)
            raise
        except Exception as exc:
            raise AdapterError(detail) from exc

    def _ensure_open(self) -> None:
        if self._closed:
            raise AdapterError('Android-сессия уже закрыта.')

    async def activate_app(self) -> None:
        async with self._lock:
            self._ensure_open()
            await self._run(lambda: self._driver.activate_app(self.settings.app_package),
                            'Не удалось открыть Twinby. Проверьте установленное приложение и Android-устройство.')

    async def _focused_package(self) -> str:
        package = await self._run(lambda: self._driver.execute_script('mobile: getCurrentPackage'),
                                  'Не удалось определить открытое Android-приложение. Проверьте Appium и устройство.')
        if package != self.settings.app_package:
            raise ManualCheckRequired('Открыто другое Android-приложение. Вернитесь в Twinby и завершите ручные проверки.')
        return package

    async def snapshot(self) -> AndroidSnapshot:
        async with self._lock:
            return await self._snapshot_locked()

    async def _snapshot_locked(self) -> AndroidSnapshot:
        self._ensure_open()
        package = await self._focused_package()
        xml = await self._run(lambda: self._driver.page_source,
                              'Не удалось прочитать Android-экран. Проверьте Appium и устройство.')
        await self._focused_package()
        tree = _ui_tree(xml)
        _redact_tree(tree)
        nodes = _nodes(tree)
        redacted_xml = ET.tostring(tree, encoding='unicode')
        digests = ()
        if self.settings.capture_images:
            await self._focused_package()
            png = await self._run(lambda: self._driver.get_screenshot_as_png(),
                                  'Не удалось прочитать изображение Android-экрана.')
            await self._focused_package()
            after_xml = await self._run(lambda: self._driver.page_source,
                                        'Не удалось перепроверить Android-экран после чтения изображения.')
            await self._focused_package()
            after_tree = _ui_tree(after_xml)
            _redact_tree(after_tree)
            if ET.tostring(after_tree, encoding='unicode') != redacted_xml:
                raise AndroidSnapshotChanged('Экран Android изменился при чтении изображения. Дождитесь завершения перехода.')
            digests = await self._run(lambda: _image_digests(png, nodes, package),
                                      'Не удалось проверить изображение Android-экрана.')
        return AndroidSnapshot(package, redacted_xml, nodes, digests)

    async def click_if_unchanged(
        self, expected: AndroidSnapshot, target: AndroidNode, *,
        verify: Callable[[AndroidSnapshot], bool] | None = None,
    ) -> None:
        """Click one observed native target, returning only the SDK acknowledgement.

        The adapter must separately confirm the resulting UI transition. The
        default guard requires identical redacted XML and image fingerprints.
        A custom guard can permit unrelated changes but must still identify the
        intended card or prompt.
        Appium cannot make the final screen read and click atomic on the device.
        """
        async with self._lock:
            activation_started = False
            try:
                self._ensure_open()
                bounds = target.bounds
                if (expected.package != self.settings.app_package
                        or target.package != self.settings.app_package
                        or target.editable or target.password
                        or not (target.enabled and target.clickable and target.displayed)
                        or not (target.resource_id or target.content_desc or target.text)
                        or bounds is None or bounds[2] <= bounds[0] or bounds[3] <= bounds[1]):
                    raise AdapterError('Элемент Android не подходит для проверенного нажатия.')
                attributes = _target_attributes(target)

                def guard(snapshot: AndroidSnapshot, *, initial: bool = False) -> None:
                    def matches_selector(node: AndroidNode) -> bool:
                        if node.bounds is None:
                            return False
                        observed = dict(_target_attributes(node))
                        return all(observed.get(name) == value for name, value in attributes)

                    if (snapshot.package != self.settings.app_package
                            or snapshot.nodes.count(target) != 1
                            or sum(matches_selector(node) for node in snapshot.nodes) != 1):
                        raise AdapterError('Элемент Android изменился или не является единственным.')
                    if not initial and not (verify(snapshot) is True if verify is not None
                                            else (snapshot.xml == expected.xml
                                                  and snapshot.image_digests == expected.image_digests)):
                        raise AdapterError('Экран Android изменился до нажатия.')

                guard(expected, initial=True)
                guard(await self._snapshot_locked())
                xpath = '//*[' + ' and '.join(f'@{name}={_xpath_literal(value)}'
                                              for name, value in attributes) + ']'
                elements = await self._run(lambda: self._driver.find_elements('xpath', xpath),
                                           'Не удалось найти проверенный элемент Android.')
                if len(elements) != 1:
                    raise AdapterError('Проверенный элемент Android отсутствует или неоднозначен.')
                element = elements[0]
                enabled = await self._run(element.is_enabled, 'Не удалось проверить доступность элемента Android.')
                displayed = await self._run(element.is_displayed, 'Не удалось проверить видимость элемента Android.')
                if enabled is not True or displayed is not True:
                    raise AdapterError('Проверенный элемент Android недоступен или скрыт.')
                # Resolving an element and checking its state can themselves take
                # time. Re-read the card/prompt and foreground package last.
                guard(await self._snapshot_locked())
                activation_started = True
                await self._run(element.click, 'Android не подтвердил выполнение команды нажатия.')
            except Exception as exc:
                if activation_started:
                    raise ActionUncertain('Команда нажатия Android началась, но её результат неизвестен. Повтор отключён.') from exc
                raise ActionNotSent('Нажатие Android заблокировано до отправки: экран или элемент не подтверждён.') from exc

    async def inspect_buttons(self) -> tuple[ButtonInfo, ...]:
        snapshot = await self.snapshot()
        return tuple(ButtonInfo(node.content_desc or node.text or node.resource_id or node.class_name,
                                'android', not node.enabled)
                     for node in snapshot.nodes if node.clickable and node.displayed and not node.editable
                     and node.package == self.settings.app_package)

    async def capture_inspection(self, base_directory: Path, *, include_screenshot: bool = False) -> InspectionArtifacts:
        snapshot = await self.snapshot()
        png = None
        if include_screenshot:
            async with self._lock:
                self._ensure_open()
                await self._focused_package()
                png = await self._run(lambda: self._driver.get_screenshot_as_png(),
                                      'Не удалось сохранить снимок Android-экрана.')
                await self._focused_package()
        base = Path(base_directory)
        base.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory = base / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:12])
        directory.mkdir(mode=0o700)
        xml_path, nodes_path = directory / 'ui.xml', directory / 'nodes.json'
        screenshot_path = directory / 'screen.png' if png is not None else None
        values = [(xml_path, snapshot.xml.encode('utf-8')),
                  (nodes_path, json.dumps([asdict(node) for node in snapshot.nodes],
                                          ensure_ascii=False, indent=2).encode('utf-8'))]
        if screenshot_path is not None:
            values.append((screenshot_path, png))
        created = []
        try:
            for path, data in values:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                created.append(path)
                with os.fdopen(descriptor, 'wb') as output:
                    output.write(data)
        except (OSError, TypeError) as exc:
            for path in created:
                with suppress(OSError):
                    path.unlink()
            with suppress(OSError):
                directory.rmdir()
            raise AdapterError('Не удалось записать локальную диагностику Twinby.') from exc
        return InspectionArtifacts(directory, xml_path, nodes_path, screenshot_path)

    async def close(self) -> None:
        async with self._lock:
            if not self._closed:
                self._closed = True
                await self._run(self._driver.quit, 'Не удалось завершить Android-сессию Appium.')


@asynccontextmanager
async def open_android_session(settings: AndroidSettings) -> AsyncIterator[AndroidSession]:
    """Connect to one already configured device; never install/reset the target application."""
    creation = asyncio.create_task(asyncio.to_thread(_create_driver, settings))
    driver = None
    try:
        driver = await asyncio.shield(creation)
    except asyncio.CancelledError:
        with suppress(Exception):
            driver = await _settle(creation)
            await _settle(asyncio.create_task(asyncio.to_thread(driver.quit)))
        raise
    except AdapterError:
        raise
    except Exception as exc:
        raise AdapterError('Не удалось подключиться к Appium. Проверьте адрес сервера, UiAutomator2 и adb devices.') from exc
    session = AndroidSession(driver, settings)
    try:
        async with session._lock:
            installed = await session._run(lambda: driver.is_app_installed(settings.app_package),
                                           'Не удалось проверить наличие Twinby на Android-устройстве.')
        if installed is not True:
            raise AdapterError('Установите официальное приложение Twinby на выбранное Android-устройство.')
        yield session
    finally:
        with suppress(Exception):
            await session.close()
