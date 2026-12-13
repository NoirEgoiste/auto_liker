"""Exercise the Appium container startup without Docker or an Android device."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ENTRYPOINT = Path(__file__).resolve().parents[1] / "docker" / "appium" / "entrypoint.sh"


@unittest.skipUnless(os.name == "posix", "Container entrypoint checks require a POSIX shell")
class AppiumContainerStartupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.keys = self.root / "shared-keys"
        self.keys.mkdir()
        self.user = self.root / "android-user"
        self.adb_log = self.root / "adb.jsonl"
        self.appium_log = self.root / "appium.json"
        self.environment = os.environ | {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "ADB_KEY_DIRECTORY": str(self.keys),
            "ANDROID_USER_HOME": str(self.user),
            "ANDROID_READY_TIMEOUT": "0",
            "FIXTURE_ADB_LOG": str(self.adb_log),
            "FIXTURE_APPIUM_LOG": str(self.appium_log),
            "FIXTURE_DEVICE_STATE": "device",
            "FIXTURE_BOOT_COMPLETED": "1",
        }
        self.write_tool("adb", """import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['FIXTURE_ADB_LOG'], 'a') as output:
    output.write(json.dumps(args) + '\\n')
if args and args[0] == 'pubkey':
    print('public-fixture generated@container')
elif args and args[0] in ('start-server', 'connect'):
    pass
elif args == ['-s', 'android:5555', 'get-state']:
    print(os.environ['FIXTURE_DEVICE_STATE'])
elif args == ['-s', 'android:5555', 'shell', 'getprop', 'sys.boot_completed']:
    print(os.environ['FIXTURE_BOOT_COMPLETED'])
else:
    sys.exit(4)
""")
        self.write_tool("appium", """import json, os, sys
from pathlib import Path
Path(os.environ['FIXTURE_APPIUM_LOG']).write_text(json.dumps(sys.argv[1:]))
""")

    def write_tool(self, name, source):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + source)
        path.chmod(0o755)

    def key_pair(self, *, public="public-fixture generated@emulator"):
        (self.keys / "adbkey").write_text("private-fixture-do-not-print")
        (self.keys / "adbkey.pub").write_text(public + "\n")
        (self.keys / "adbkey").chmod(0o600)

    def run_entrypoint(self):
        self.assertTrue(ENTRYPOINT.is_file(), "The Appium startup entrypoint is missing")
        return subprocess.run(["/bin/sh", str(ENTRYPOINT)], env=self.environment,
                              capture_output=True, text=True, timeout=10)

    def test_waits_for_shared_keys_without_starting_adb_or_appium(self):
        result = self.run_entrypoint()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ADB", result.stderr)
        self.assertFalse(self.adb_log.exists())
        self.assertFalse(self.appium_log.exists())

    def test_incomplete_or_mismatched_keys_are_not_replaced_or_printed(self):
        (self.keys / "adbkey").write_text("private-fixture-do-not-print")
        incomplete = self.run_entrypoint()
        self.assertNotEqual(incomplete.returncode, 0)
        self.assertFalse((self.keys / "adbkey.pub").exists())
        self.key_pair(public="different-public-key")
        mismatched = self.run_entrypoint()
        self.assertNotEqual(mismatched.returncode, 0)
        self.assertFalse(self.appium_log.exists())
        self.assertNotIn("private-fixture-do-not-print", incomplete.stdout + incomplete.stderr
                         + mismatched.stdout + mismatched.stderr)

    def test_offline_or_unbooted_android_never_starts_appium(self):
        self.key_pair()
        for state, boot in (("offline", "1"), ("unauthorized", "1"), ("device", "0")):
            with self.subTest(state=state, boot=boot):
                self.environment.update(FIXTURE_DEVICE_STATE=state, FIXTURE_BOOT_COMPLETED=boot)
                result = self.run_entrypoint()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.appium_log.exists())

    def test_ready_android_uses_only_internal_serial_and_starts_restricted_server(self):
        self.key_pair()
        result = self.run_entrypoint()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in self.adb_log.read_text().splitlines()]
        self.assertIn(["connect", "android:5555"], calls)
        self.assertTrue(all(call[1] == "android:5555" for call in calls if call[:1] == ["-s"]))
        arguments = json.loads(self.appium_log.read_text())
        self.assertEqual(arguments[arguments.index("--address") + 1], "0.0.0.0")
        self.assertEqual(arguments[arguments.index("--port") + 1], "4723")
        self.assertEqual(arguments[arguments.index("--use-drivers") + 1], "uiautomator2")
        for unsafe in ("--relaxed-security", "--allow-insecure", "--allow-cors", "--session-override"):
            self.assertNotIn(unsafe, arguments)
        self.assertEqual((self.user / "adbkey").read_text(), "private-fixture-do-not-print")
        self.assertEqual((self.keys / "adbkey").read_text(), "private-fixture-do-not-print")
        self.assertNotIn("private-fixture-do-not-print", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
