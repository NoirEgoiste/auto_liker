import asyncio
from dataclasses import FrozenInstanceError, replace
import hashlib
import importlib.util
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from auto_liker import android as android_module
from auto_liker.android import AndroidSession, AndroidSettings, _create_driver, open_android_session, parse_ui
from auto_liker.domain import ActionNotSent, ActionUncertain, AdapterError, ManualCheckRequired


# Synthetic transport fixtures: these labels and IDs are not real Twinby selectors.
UI = '''<hierarchy rotation="0"><android.widget.FrameLayout package="com.twinby" class="android.widget.FrameLayout" bounds="[0,0][400,800]">
<android.widget.Button package="com.twinby" class="android.widget.Button" text="Лайк" content-desc="Обычный лайк" resource-id="com.twinby:id/like" clickable="true" enabled="true" displayed="true" bounds="[280,600][380,700]"/>
<node package="com.twinby" class="android.widget.Button" text="Пропустить" clickable="true" enabled="false" bounds="[10,600][100,700]"/>
<node package="com.twinby" class="android.widget.EditText" resource-id="com.twinby:id/password" text="SECRET-PASSWORD" content-desc="SECRET-PASSWORD" password="true" clickable="true" bounds="[10,200][300,240]"/>
<node package="com.twinby" class="android.widget.EditText" text="PRIVATE-PHONE" clickable="true" bounds="[10,250][300,290]"/>
<node package="com.android.systemui" class="android.widget.Button" text="Системная кнопка" clickable="true" bounds="[10,750][100,790]"/>
<node package="com.twinby" class="android.widget.Button" text="Скрытая" clickable="true" displayed="false" bounds="[0,0][10,10]"/>
</android.widget.FrameLayout></hierarchy>'''


class AndroidSettingsTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('appium'), 'Optional Twinby dependency is not installed')
    def test_session_creation_has_more_time_without_slowing_later_commands(self):
        settings = AndroidSettings(connection_timeout=240, command_timeout=17.5)
        creation_timeouts = []
        driver = object()

        def remote_session(*, options, client_config):
            creation_timeouts.append(client_config.timeout)
            return driver

        with patch('appium.webdriver.Remote', side_effect=remote_session) as remote:
            self.assertIs(_create_driver(settings), driver)

        self.assertEqual(creation_timeouts, [240])
        self.assertEqual(remote.call_args.kwargs['client_config'].timeout, 17.5)

    def test_cold_session_defaults_allow_helper_install_and_keep_commands_responsive(self):
        settings = AndroidSettings()
        self.assertEqual(settings.connection_timeout, 240)
        self.assertEqual(settings.command_timeout, 30)
        caps = settings.capabilities()
        self.assertEqual(caps['appium:uiautomator2ServerInstallTimeout'], 120_000)
        self.assertEqual(caps['appium:uiautomator2ServerLaunchTimeout'], 60_000)

    def test_connection_timeout_is_finite_positive_and_bounded(self):
        for value in (0.5, 300):
            with self.subTest(value=value):
                self.assertEqual(AndroidSettings(connection_timeout=value).connection_timeout, value)
        for value in (0, -1, 301, float('inf'), float('nan'), True, '240', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                AndroidSettings(connection_timeout=value)

    @unittest.skipUnless(importlib.util.find_spec('appium'), 'Optional Twinby dependency is not installed')
    def test_real_sdk_receives_supported_options_without_connecting_to_a_device(self):
        driver = object()
        with patch('appium.webdriver.Remote', return_value=driver) as remote:
            self.assertIs(_create_driver(AndroidSettings(udid='emulator-5554')), driver)
        options = remote.call_args.kwargs['options'].to_capabilities()
        self.assertEqual(options['appium:udid'], 'emulator-5554')
        self.assertTrue(options['appium:noReset'])
        self.assertFalse(options['appium:autoLaunch'])
        self.assertEqual(remote.call_args.kwargs['client_config'].remote_server_addr,
                         'http://127.0.0.1:4723')

    def test_local_defaults_preserve_installed_app_and_require_no_credentials(self):
        settings = AndroidSettings()
        self.assertEqual(settings.server_url, 'http://127.0.0.1:4723')
        self.assertEqual(settings.app_package, 'com.twinby')
        caps = settings.capabilities()
        self.assertEqual(caps['platformName'], 'Android')
        self.assertEqual(caps['appium:automationName'], 'UiAutomator2')
        self.assertTrue(caps['appium:noReset'])
        self.assertFalse(caps['appium:autoLaunch'])
        self.assertFalse(caps['appium:autoGrantPermissions'])
        self.assertNotIn('appium:app', caps)
        with self.assertRaises(FrozenInstanceError):
            settings.udid = 'other'

    def test_windows_host_private_ip_and_explicit_device_are_supported(self):
        settings = AndroidSettings(server_url='http://172.25.0.1:4723/wd/hub', udid='emulator-5554')
        self.assertEqual(settings.capabilities()['appium:udid'], 'emulator-5554')
        for url in ('http://localhost:4723', 'http://[::1]:4723', 'https://192.168.1.2:4723'):
            with self.subTest(url=url):
                self.assertEqual(AndroidSettings(server_url=url).server_url, url)

    def test_documented_docker_appium_addresses_are_supported(self):
        for url in ('http://appium:4723', 'http://APPIUM:4723/wd/hub',
                    'http://host.docker.internal:4723', 'https://host.docker.internal:4723'):
            with self.subTest(url=url):
                self.assertEqual(AndroidSettings(server_url=url).server_url, url)

    def test_docker_lookalikes_and_credential_bearing_addresses_are_rejected(self):
        for url in ('http://appium.example.com:4723', 'http://appium.:4723',
                    'http://host.docker.internal.example.com:4723',
                    'http://user:secret@appium:4723',
                    'http://host.docker.internal:4723?token=secret',
                    'http://appium:4723/#secret'):
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                AndroidSettings(server_url=url)
            self.assertNotIn('secret', str(caught.exception))

    def test_unsafe_or_invalid_configuration_is_rejected_without_echoing_credentials(self):
        for url in ('file:///tmp/appium', 'http://user:secret@localhost:4723',
                    'http://localhost:4723?token=secret', 'http://localhost:4723/#secret',
                    'http://8.8.8.8:4723', 'http://0.0.0.0:4723', 'http://localhost:99999',
                    'http://localhost:4723/../secret', 'https://example.com:4723', ''):
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                AndroidSettings(server_url=url)
            self.assertNotIn('secret', str(caught.exception))
        for values in ({'command_timeout': 0}, {'command_timeout': float('inf')},
                       {'command_timeout': True}, {'udid': ''}, {'device_name': ''},
                       {'app_package': 'not a package'}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                AndroidSettings(**values)


class AndroidXmlTests(unittest.TestCase):
    def test_excessive_depth_and_invalid_unicode_use_an_adapter_diagnostic(self):
        for xml in ('<hierarchy>'+'<node>'*300+'</node>'*300+'</hierarchy>', '<hierarchy>\ud800</hierarchy>'):
            with self.subTest(size=len(xml)), self.assertRaises(AdapterError):
                parse_ui(xml)

    def test_parses_uiautomator_class_tags_and_legacy_nodes_with_native_selectors(self):
        nodes = parse_ui(UI)
        like = next(node for node in nodes if node.resource_id == 'com.twinby:id/like')
        self.assertEqual((like.content_desc, like.text, like.class_name),
                         ('Обычный лайк', 'Лайк', 'android.widget.Button'))
        self.assertTrue(like.clickable and like.enabled and like.displayed)
        self.assertEqual(like.bounds, (280, 600, 380, 700))
        self.assertFalse(next(node for node in nodes if node.text == 'Пропустить').enabled)

    def test_editable_and_password_values_are_redacted(self):
        nodes = parse_ui(UI)
        password = next(node for node in nodes if node.resource_id == 'com.twinby:id/password')
        self.assertTrue(password.password)
        self.assertTrue(password.editable)
        self.assertEqual((password.text, password.content_desc), ('', ''))
        self.assertTrue(all('SECRET' not in repr(node) and 'PRIVATE-PHONE' not in repr(node) for node in nodes))

    def test_editable_descriptions_and_descendants_are_redacted_with_selectors_preserved(self):
        xml = '''<hierarchy><node package="com.twinby" class="android.widget.EditText"
            text="PRIVATE-PHONE" content-desc="PRIVATE-PHONE" resource-id="com.twinby:id/phone">
            PRIVATE-PHONE<node class="android.widget.TextView" text="PRIVATE-CODE"
                content-desc="PRIVATE-CODE" resource-id="com.twinby:id/code" clickable="true"/>PRIVATE-TAIL
            </node></hierarchy>'''
        nodes = parse_ui(xml)
        self.assertEqual([node.resource_id for node in nodes], ['com.twinby:id/phone', 'com.twinby:id/code'])
        self.assertTrue(all(node.editable for node in nodes))
        self.assertTrue(all(node.text == '' and node.content_desc == '' for node in nodes))
        self.assertTrue(all('PRIVATE' not in repr(node) for node in nodes))

    def test_malformed_entity_and_oversized_xml_fail_closed(self):
        samples = ('', '<hierarchy>', '<!DOCTYPE x [<!ENTITY y "bad">]><hierarchy/>',
                   '<hierarchy>' + 'x'*2_100_000 + '</hierarchy>',
                   '<hierarchy><node bounds="invalid"/></hierarchy>')
        for xml in samples:
            with self.subTest(size=len(xml)), self.assertRaises(AdapterError):
                parse_ui(xml)


class Driver:
    def __init__(self):
        self.packages = ['com.twinby']
        self.xml = UI
        self.calls = []
        self.quit_count = 0

    def execute_script(self, script):
        self.calls.append(script)
        self.assert_script = script
        return self.packages.pop(0) if len(self.packages)>1 else self.packages[0]

    @property
    def page_source(self):
        self.calls.append('source')
        return self.xml

    def get_screenshot_as_png(self):
        self.calls.append('screenshot')
        return b'fixture-png'

    def activate_app(self, package):
        self.calls.append(('activate', package))

    def is_app_installed(self, package):
        return package == 'com.twinby'

    def quit(self):
        self.quit_count += 1


class AndroidSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_checks_focused_package_before_and_after_xml_read(self):
        driver = Driver()
        session = AndroidSession(driver, AndroidSettings())
        snapshot = await session.snapshot()
        self.assertEqual(snapshot.package, 'com.twinby')
        self.assertEqual(driver.calls, ['mobile: getCurrentPackage', 'source', 'mobile: getCurrentPackage'])
        self.assertNotIn('SECRET-PASSWORD', snapshot.xml)
        self.assertNotIn('PRIVATE-PHONE', snapshot.xml)
        buttons = await session.inspect_buttons()
        self.assertEqual([(button.label, button.disabled) for button in buttons],
                         [('Обычный лайк', False), ('Пропустить', True)])

    async def test_snapshot_and_bundle_redact_editable_subtree_attributes_and_text_content(self):
        driver = Driver()
        driver.xml = '''<hierarchy><node package="com.twinby" class="android.widget.EditText"
            text="PRIVATE-PHONE" content-desc="PRIVATE-PHONE" resource-id="com.twinby:id/phone">
            PRIVATE-PHONE<node class="android.widget.TextView" text="PRIVATE-CODE"
                content-desc="PRIVATE-CODE" resource-id="com.twinby:id/code" clickable="true"/>PRIVATE-TAIL
            </node></hierarchy>'''
        session = AndroidSession(driver, AndroidSettings())
        snapshot = await session.snapshot()
        self.assertNotIn('PRIVATE', snapshot.xml)
        self.assertIn('com.twinby:id/code', snapshot.xml)
        self.assertEqual(await session.inspect_buttons(), ())
        with TemporaryDirectory() as directory:
            artifact = await session.capture_inspection(Path(directory))
            self.assertNotIn('PRIVATE', artifact.xml_path.read_text(encoding='utf-8'))
            self.assertNotIn('PRIVATE', artifact.nodes_path.read_text(encoding='utf-8'))

    async def test_another_app_or_mid_capture_package_change_is_rejected(self):
        for packages in (['com.android.settings'], ['com.twinby', 'com.android.settings']):
            with self.subTest(packages=packages):
                driver = Driver()
                driver.packages = packages
                with self.assertRaises(AdapterError):
                    await AndroidSession(driver, AndroidSettings()).snapshot()

    async def test_foreign_foreground_requires_operator_check_instead_of_transport_failure(self):
        driver = Driver()
        driver.packages = ['com.android.settings']
        with self.assertRaises(ManualCheckRequired):
            await AndroidSession(driver, AndroidSettings()).snapshot()
        self.assertNotIn('source', driver.calls)

    async def test_explicit_inspection_captures_private_bundle_without_stdout_data(self):
        driver = Driver()
        session = AndroidSession(driver, AndroidSettings())
        with TemporaryDirectory() as directory:
            artifact = await session.capture_inspection(Path(directory), include_screenshot=True)
            self.assertEqual(artifact.screenshot_path.read_bytes(), b'fixture-png')
            xml = artifact.xml_path.read_text(encoding='utf-8')
            self.assertNotIn('SECRET-PASSWORD', xml)
            self.assertNotIn('PRIVATE-PHONE', xml)
            self.assertTrue(artifact.nodes_path.is_file())
            second = await session.capture_inspection(Path(directory))
            self.assertNotEqual(artifact.directory, second.directory)
            self.assertIsNone(second.screenshot_path)

    async def test_session_opens_existing_installed_app_and_quits_even_after_error(self):
        driver = Driver()
        with patch('auto_liker.android._create_driver', return_value=driver):
            with self.assertRaisesRegex(RuntimeError, 'fixture'):
                async with open_android_session(AndroidSettings()) as session:
                    await session.activate_app()
                    raise RuntimeError('fixture')
        self.assertEqual(driver.quit_count, 1)
        self.assertIn(('activate', 'com.twinby'), driver.calls)

    async def test_missing_app_stops_with_install_hint_and_closes_session(self):
        driver = Driver()
        driver.is_app_installed = Mock(return_value=False)
        with patch('auto_liker.android._create_driver', return_value=driver):
            with self.assertRaisesRegex(AdapterError, 'Установите'):
                async with open_android_session(AndroidSettings()):
                    self.fail('must not yield uninstalled Twinby')
        self.assertEqual(driver.quit_count, 1)

    async def test_transport_error_uses_our_diagnostic_without_server_payload(self):
        driver = Driver()
        driver.execute_script = Mock(side_effect=RuntimeError('SECRET-SERVER-PAYLOAD'))
        with self.assertRaises(AdapterError) as caught:
            await AndroidSession(driver, AndroidSettings()).snapshot()
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertNotIsInstance(caught.exception, ManualCheckRequired)

    async def test_cancelled_connect_still_quits_driver_when_creation_finishes(self):
        driver = Driver()
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def create(_settings):
            entered.set()
            release.wait(timeout=2)
            return driver

        async def connect():
            async with open_android_session(AndroidSettings()):
                self.fail('cancelled connect must not yield')

        with patch('auto_liker.android._create_driver', side_effect=create):
            task = asyncio.create_task(connect())
            while not entered.is_set():
                await asyncio.sleep(.001)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(driver.quit_count, 1)

    async def test_cancellation_waits_for_inflight_command_before_quit(self):
        driver = Driver()
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        self.addCleanup(release.set)

        def slow_package(_script):
            entered.set()
            release.wait(timeout=2)
            finished.set()
            return 'com.twinby'

        original_quit = driver.quit

        def quit_after_command():
            self.assertTrue(finished.is_set(), 'quit raced an active webdriver command')
            original_quit()

        driver.execute_script = slow_package
        driver.quit = quit_after_command
        with patch('auto_liker.android._create_driver', return_value=driver):
            async with open_android_session(AndroidSettings()) as session:
                task = asyncio.create_task(session.snapshot())
                while not entered.is_set():
                    await asyncio.sleep(.001)
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(driver.quit_count, 1)


class ClickElement:
    def __init__(self, driver):
        self.driver = driver
        self.enabled = True
        self.displayed = True
        self.click_error = None

    def is_enabled(self):
        self.driver.calls.append('element-enabled')
        return self.enabled

    def is_displayed(self):
        self.driver.calls.append('element-displayed')
        return self.displayed

    def click(self):
        self.driver.calls.append('click')
        if self.click_error:
            raise self.click_error


class ClickDriver(Driver):
    def __init__(self):
        super().__init__()
        self.element = ClickElement(self)
        self.elements = [self.element]
        self.sources = []

    @property
    def page_source(self):
        self.calls.append('source')
        return self.sources.pop(0) if self.sources else self.xml

    def find_elements(self, by, value):
        self.calls.append(('find', by, value))
        return self.elements


class AndroidGuardedClickTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = ClickDriver()
        self.session = AndroidSession(self.driver, AndroidSettings())
        self.expected = await self.session.snapshot()
        self.target = next(node for node in self.expected.nodes
                           if node.resource_id == 'com.twinby:id/like')
        self.driver.calls.clear()

    async def test_current_unique_target_gets_one_sdk_click_after_final_snapshot(self):
        result = await self.session.click_if_unchanged(self.expected, self.target)
        self.assertIsNone(result)  # SDK acknowledgement, not a server receipt.
        self.assertEqual(self.driver.calls.count('click'), 1)
        self.assertEqual(self.driver.calls.count('source'), 2)
        self.assertEqual(self.driver.calls[-1], 'click')
        selection = next(call for call in self.driver.calls if isinstance(call, tuple))
        self.assertEqual(selection[1], 'xpath')
        self.assertIn("@resource-id='com.twinby:id/like'", selection[2])
        self.assertIn("@bounds='[280,600][380,700]'", selection[2])

    async def test_stale_snapshot_blocks_before_element_resolution(self):
        self.driver.xml = UI.replace('rotation="0"', 'rotation="1"')
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertFalse(any(isinstance(call, tuple) for call in self.driver.calls))
        self.assertNotIn('click', self.driver.calls)

    async def test_custom_guard_allows_unrelated_changes_and_runs_again_before_click(self):
        self.driver.xml = UI.replace('rotation="0"', 'rotation="1"')
        verify = Mock(return_value=True)
        await self.session.click_if_unchanged(self.expected, self.target, verify=verify)
        self.assertEqual(verify.call_count, 2)
        self.assertTrue(all('rotation="1"' in call.args[0].xml for call in verify.call_args_list))
        self.assertEqual(self.driver.calls.count('click'), 1)

    async def test_unsafe_observed_targets_are_rejected_without_click(self):
        # Each target really occurs in its expected snapshot: rejection must be
        # based on its safety attributes rather than failure of membership.
        values = (
            {'package': 'com.android.settings'}, {'enabled': False},
            {'clickable': False}, {'displayed': False}, {'editable': True},
            {'password': True}, {'bounds': None}, {'bounds': (1, 2, 1, 4)},
            {'resource_id': '', 'content_desc': '', 'text': ''},
        )
        for changes in values:
            with self.subTest(changes=changes):
                target = replace(self.target, **changes)
                expected = replace(self.expected, nodes=(target,))
                with self.assertRaises(ActionNotSent):
                    await self.session.click_if_unchanged(expected, target, verify=lambda _: True)
        self.assertNotIn('click', self.driver.calls)

    async def test_foreign_expected_package_and_unobserved_target_are_rejected(self):
        for expected, target in (
            (replace(self.expected, package='com.android.settings'), self.target),
            (self.expected, replace(self.target, text='unobserved')),
        ):
            with self.subTest(package=expected.package, text=target.text), self.assertRaises(ActionNotSent):
                await self.session.click_if_unchanged(expected, target)
        self.assertNotIn('click', self.driver.calls)

    async def test_foreign_focus_during_checked_click_is_unsent_without_activation(self):
        self.driver.packages = ['com.android.settings']
        with self.assertRaises(ActionNotSent) as caught:
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertIsInstance(caught.exception.__cause__, ManualCheckRequired)
        self.assertNotIn('click', self.driver.calls)
        self.assertFalse(any(isinstance(call, tuple) for call in self.driver.calls))

    async def test_duplicate_target_in_expected_or_fresh_snapshot_is_rejected(self):
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(
                replace(self.expected, nodes=(self.target, self.target)), self.target)
        button_xml = UI[UI.index('<android.widget.Button'):UI.index('/>') + 2]
        self.driver.xml = UI.replace('</hierarchy>', button_xml + '</hierarchy>')
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target, verify=lambda _: True)
        self.assertNotIn('click', self.driver.calls)

    async def test_selector_ambiguity_is_rejected_even_if_other_node_has_extra_attributes(self):
        # Empty optional attributes are not XPath predicates. A second node with
        # an extra label can therefore match the observed target's selector.
        self.driver.xml = UI.replace('text="Лайк" content-desc="Обычный лайк" ', '')
        self.expected = await self.session.snapshot()
        self.target = next(node for node in self.expected.nodes
                           if node.resource_id == 'com.twinby:id/like')
        duplicate = replace(self.target, text='second label')
        self.expected = replace(self.expected, nodes=self.expected.nodes + (duplicate,))
        self.driver.calls.clear()
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertFalse(any(isinstance(call, tuple) for call in self.driver.calls))
        self.assertNotIn('click', self.driver.calls)

    async def test_custom_guard_cannot_allow_a_changed_or_missing_target(self):
        self.driver.xml = UI.replace('text="Лайк"', 'text="changed"')
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target, verify=lambda _: True)
        self.assertNotIn('click', self.driver.calls)

    async def test_zero_or_ambiguous_sdk_selection_is_never_clicked(self):
        for elements in ([], [self.driver.element, self.driver.element]):
            with self.subTest(count=len(elements)):
                self.driver.elements = elements
                with self.assertRaises(ActionNotSent):
                    await self.session.click_if_unchanged(self.expected, self.target)
        self.assertNotIn('click', self.driver.calls)

    async def test_runtime_disabled_or_hidden_element_is_never_clicked(self):
        for enabled, displayed in ((False, True), (True, False)):
            with self.subTest(enabled=enabled, displayed=displayed):
                self.driver.element.enabled, self.driver.element.displayed = enabled, displayed
                with self.assertRaises(ActionNotSent):
                    await self.session.click_if_unchanged(self.expected, self.target)
        self.assertNotIn('click', self.driver.calls)

    async def test_late_snapshot_or_package_change_blocks_after_element_resolution(self):
        self.driver.sources = [UI, UI.replace('rotation="0"', 'rotation="1"')]
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertIn('element-enabled', self.driver.calls)
        self.driver.sources.clear()
        self.driver.packages = ['com.twinby', 'com.twinby', 'com.android.settings']
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertNotIn('click', self.driver.calls)

    async def test_late_custom_guard_rejection_blocks_click(self):
        verify = Mock(side_effect=[True, False])
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target, verify=verify)
        self.assertEqual(verify.call_count, 2)
        self.assertNotIn('click', self.driver.calls)

    async def test_sdk_failure_before_activation_is_not_sent_and_payload_is_hidden(self):
        self.driver.find_elements = Mock(side_effect=RuntimeError('SECRET-SERVER-PAYLOAD'))
        with self.assertRaises(ActionNotSent) as caught:
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertNotIn('click', self.driver.calls)

    async def test_guard_exception_and_closed_session_do_not_start_a_click(self):
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target,
                                                 verify=Mock(side_effect=RuntimeError('guard failed')))
        await self.session.close()
        with self.assertRaises(ActionNotSent):
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertNotIn('click', self.driver.calls)

    async def test_sdk_click_failure_is_uncertain_and_is_not_retried(self):
        self.driver.element.click_error = RuntimeError('SECRET-SERVER-PAYLOAD')
        with self.assertRaises(ActionUncertain) as caught:
            await self.session.click_if_unchanged(self.expected, self.target)
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertEqual(self.driver.calls.count('click'), 1)

    async def test_xpath_literals_preserve_both_quote_types_without_index_selection(self):
        self.driver.xml = UI.replace('text="Лайк"', 'text="A &quot;quote&quot; and &apos;apostrophe&apos;"')
        self.expected = await self.session.snapshot()
        self.target = next(node for node in self.expected.nodes
                           if node.resource_id == 'com.twinby:id/like')
        await self.session.click_if_unchanged(self.expected, self.target)
        selection = next(call for call in self.driver.calls if isinstance(call, tuple))
        self.assertIn('''@text=concat('A "quote" and ', "'", 'apostrophe', "'", '')''', selection[2])
        self.assertNotIn('[1]', selection[2])
        self.assertEqual(self.driver.calls.count('click'), 1)

    async def test_cancelled_click_finishes_before_session_quit(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def click():
            entered.set()
            release.wait(timeout=2)
            finished.set()

        original_quit = self.driver.quit

        def quit_after_click():
            self.assertTrue(finished.is_set(), 'quit raced an active click')
            original_quit()

        self.driver.element.click = click
        self.driver.quit = quit_after_click
        task = asyncio.create_task(self.session.click_if_unchanged(self.expected, self.target))
        while not entered.is_set() and not task.done():
            await asyncio.sleep(.001)
        self.assertTrue(entered.is_set(), 'click did not begin')
        task.cancel()
        close = asyncio.create_task(self.session.close())
        await asyncio.sleep(.005)
        self.assertEqual(self.driver.quit_count, 0)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await close
        self.assertEqual(self.driver.quit_count, 1)


IMAGE_BOUNDS = (20, 40, 380, 540)
IMAGE_UI = UI.replace('</android.widget.FrameLayout>', '''
<node package="com.twinby" class="android.widget.ImageView" resource-id="fixture-photo" bounds="[20,40][380,540]"/>
<node package="com.android.systemui" class="android.widget.ImageView" bounds="[0,0][400,800]"/>
<node package="com.twinby" class="android.widget.ImageView" displayed="false" bounds="[0,0][400,800]"/>
<node package="com.twinby" class="android.widget.ImageView" bounds="[-10,0][20,20]"/>
<node package="com.twinby" class="android.widget.ImageView" bounds="[0,0][401,800]"/>
<node package="com.twinby" class="android.widget.TextView" bounds="[0,0][400,800]"/>
</android.widget.FrameLayout>''')


def synthetic_png(color='red', *, outside_roi=False):
    image = Image.new('RGB', (400, 800), color)
    if outside_roi:
        image.paste('green', (0, 0, 80, 800))
    data = BytesIO()
    image.save(data, format='PNG')
    return data.getvalue()


class ImageDriver(ClickDriver):
    def __init__(self):
        super().__init__()
        self.xml = IMAGE_UI
        self.png = synthetic_png()
        self.pngs = []

    def get_screenshot_as_png(self):
        self.calls.append('screenshot')
        return self.pngs.pop(0) if self.pngs else self.png


class AndroidImageSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def test_image_capture_setting_is_strict_bool_and_does_not_enter_capabilities(self):
        self.assertFalse(AndroidSettings().capture_images)
        self.assertTrue(AndroidSettings(capture_images=True).capture_images)
        self.assertEqual(AndroidSettings(capture_images=True).capabilities(), AndroidSettings().capabilities())
        for value in (None, 0, 1, 'true'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                AndroidSettings(capture_images=value)

    async def test_default_snapshot_keeps_backward_compatibility_and_never_reads_pixels(self):
        driver = ImageDriver()
        snapshot = await AndroidSession(driver, AndroidSettings()).snapshot()
        self.assertEqual(snapshot.image_digests, ())
        self.assertNotIn('screenshot', driver.calls)

    async def test_only_visible_image_views_in_the_expected_package_have_rgb_roi_digests(self):
        driver = ImageDriver()
        snapshot = await AndroidSession(driver, AndroidSettings(capture_images=True)).snapshot()
        self.assertEqual(len(snapshot.image_digests), 1)
        self.assertEqual(snapshot.image_digests[0].bounds, IMAGE_BOUNDS)
        self.assertEqual(snapshot.image_digests[0].digest,
                         hashlib.sha256(bytes((255, 0, 0))*64*64).hexdigest())
        self.assertIsInstance(snapshot.image_digests[0], android_module.AndroidImageDigest)
        self.assertEqual(driver.calls.count('screenshot'), 1)
        self.assertEqual(driver.calls.count('source'), 2)

    async def test_photo_change_changes_digest_while_changes_outside_roi_do_not(self):
        driver = ImageDriver()
        session = AndroidSession(driver, AndroidSettings(capture_images=True))
        original = await session.snapshot()
        driver.png = synthetic_png(outside_roi=True)
        outside = await session.snapshot()
        self.assertEqual(original.image_digests, outside.image_digests)
        driver.png = synthetic_png('blue')
        changed = await session.snapshot()
        self.assertEqual(original.xml, changed.xml)
        self.assertNotEqual(original.image_digests, changed.image_digests)

    async def test_invalid_corrupt_or_oversized_png_fails_without_echoing_content(self):
        driver = ImageDriver()
        session = AndroidSession(driver, AndroidSettings(capture_images=True))
        for png in (b'', b'SECRET-NOT-A-PNG', None, synthetic_png()[:80]):
            with self.subTest(kind=type(png).__name__, size=len(png) if png else 0):
                driver.png = png
                with self.assertRaises(AdapterError) as caught:
                    await session.snapshot()
                self.assertNotIn('SECRET', str(caught.exception))
        driver.png = synthetic_png()
        with patch('auto_liker.android._MAX_PNG_BYTES', 10), self.assertRaises(AdapterError):
            await session.snapshot()
        with patch('auto_liker.android._MAX_IMAGE_PIXELS', 100), self.assertRaises(AdapterError):
            await session.snapshot()

    async def test_xml_changed_during_screenshot_is_a_retryable_snapshot_change(self):
        driver = ImageDriver()
        driver.sources = [IMAGE_UI, IMAGE_UI.replace('rotation="0"', 'rotation="1"')]
        with self.assertRaises(android_module.AndroidSnapshotChanged):
            await AndroidSession(driver, AndroidSettings(capture_images=True)).snapshot()
        self.assertEqual(driver.calls.count('screenshot'), 1)

    async def test_changes_only_to_redacted_input_do_not_invalidate_image_snapshot(self):
        driver = ImageDriver()
        driver.sources = [IMAGE_UI, IMAGE_UI.replace('SECRET-PASSWORD', 'OTHER-SECRET')]
        snapshot = await AndroidSession(driver, AndroidSettings(capture_images=True)).snapshot()
        self.assertEqual(len(snapshot.image_digests), 1)

    async def test_package_change_during_screenshot_fails_before_using_pixels(self):
        driver = ImageDriver()
        # Initial XML checks pass, then the screenshot's post-check sees another app.
        driver.packages = ['com.twinby', 'com.twinby', 'com.twinby', 'com.android.settings']
        with self.assertRaises(AdapterError):
            await AndroidSession(driver, AndroidSettings(capture_images=True)).snapshot()
        self.assertIn('screenshot', driver.calls)

    async def test_default_click_guard_blocks_changed_photo_with_identical_xml(self):
        driver = ImageDriver()
        session = AndroidSession(driver, AndroidSettings(capture_images=True))
        expected = await session.snapshot()
        target = next(node for node in expected.nodes if node.resource_id == 'com.twinby:id/like')
        driver.png = synthetic_png('blue')
        with self.assertRaises(ActionNotSent):
            await session.click_if_unchanged(expected, target)
        self.assertNotIn('click', driver.calls)

    async def test_custom_click_guard_receives_new_image_digests_on_both_reads(self):
        driver = ImageDriver()
        session = AndroidSession(driver, AndroidSettings(capture_images=True))
        expected = await session.snapshot()
        target = next(node for node in expected.nodes if node.resource_id == 'com.twinby:id/like')
        driver.png = synthetic_png('blue')
        verify = Mock(return_value=True)
        await session.click_if_unchanged(expected, target, verify=verify)
        self.assertEqual(verify.call_count, 2)
        self.assertTrue(all(call.args[0].image_digests != expected.image_digests
                            for call in verify.call_args_list))
        self.assertEqual(driver.calls.count('click'), 1)

    async def test_photo_change_only_during_final_click_guard_prevents_activation(self):
        driver = ImageDriver()
        session = AndroidSession(driver, AndroidSettings(capture_images=True))
        expected = await session.snapshot()
        target = next(node for node in expected.nodes if node.resource_id == 'com.twinby:id/like')
        driver.pngs = [synthetic_png(), synthetic_png('blue')]
        with self.assertRaises(ActionNotSent):
            await session.click_if_unchanged(expected, target)
        self.assertIn('element-enabled', driver.calls)
        self.assertNotIn('click', driver.calls)


if __name__ == '__main__':
    unittest.main()
