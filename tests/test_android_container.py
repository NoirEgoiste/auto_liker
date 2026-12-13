"""Exercise emulator startup preservation without a Docker daemon or real device."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ENTRYPOINT = Path(__file__).resolve().parents[1] / "docker" / "android" / "entrypoint.sh"
HEALTHCHECK = ENTRYPOINT.with_name("healthcheck.sh")


@unittest.skipUnless(os.name == "posix", "Linux container startup checks require a POSIX host")
class AndroidContainerStartupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.tools = self.root / "bin"
        self.tools.mkdir()
        self.environment = dict(os.environ, HOME=str(self.root / "home"),
                                ANDROID_AVD_HOME=str(self.root / "avd"),
                                ADB_KEYS_DIR=str(self.root / "keys"),
                                PATH=f"{self.tools}:/usr/bin:/bin")

    def function(self, name):
        return subprocess.run(["bash", "-c", 'source "$1"; "$2"', "test", str(ENTRYPOINT), name],
                              env=self.environment, text=True, capture_output=True, timeout=5)

    def fake_tool(self, name, body):
        path = self.tools / name
        path.write_text("#!/usr/bin/env python3\n" + body)
        path.chmod(0o755)

    def saved_locks(self, pid=None):
        directory = Path(self.environment["ANDROID_AVD_HOME"]) / "AutoLiker_Twinby.avd"
        directory.mkdir(parents=True)
        (directory / "multiinstance.lock").touch()
        for name in ("snapshot.lock.lock", "hardware-qemu.ini.lock"):
            (directory / name).write_bytes(f"{pid or os.getpid()}".encode() + b"\0")
        return directory

    def test_runtime_recovery_handles_reused_non_emulator_pid_and_preserves_device(self):
        directory = self.saved_locks()
        keep = {"userdata-qemu.img": b"saved account", "encryptionkey.img": b"device key",
                "config.ini": b"identity", "unrelated.lock": b"leave alone"}
        for name, contents in keep.items():
            (directory / name).write_bytes(contents)
        (directory / "snapshots").mkdir()
        (directory / "snapshots" / "saved-state").write_bytes(b"snapshot")
        for name in ("snapshot.lock.lock", "hardware-qemu.ini.lock"):
            os.utime(directory / name, (1, 2))
        inode = (directory / "multiinstance.lock").stat().st_ino
        result = self.function("recover_runtime_locks")
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("snapshot.lock.lock", "hardware-qemu.ini.lock"):
            self.assertFalse((directory / name).exists())
            backups = list(directory.glob(name + ".stale-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), f"{os.getpid()}".encode() + b"\0")
        for name, contents in keep.items():
            self.assertEqual((directory / name).read_bytes(), contents)
        self.assertEqual((directory / "snapshots" / "saved-state").read_bytes(), b"snapshot")
        self.assertEqual((directory / "multiinstance.lock").stat().st_ino, inode)
        self.assertEqual((directory / "multiinstance.lock").read_bytes(), b"")

    def test_runtime_recovery_preserves_both_markers_when_kernel_guard_is_busy(self):
        directory = self.saved_locks()
        for locking, mode in (("flock", "LOCK_EX"), ("flock", "LOCK_SH"),
                              ("lockf", "LOCK_EX"), ("lockf", "LOCK_SH")):
            with self.subTest(locking=locking, mode=mode):
                holder = subprocess.Popen(
                    [sys.executable, "-c", "import fcntl, sys; f=open(sys.argv[1], 'r+b'); "
                     f"fcntl.{locking}(f, fcntl.{mode}); print('ready', flush=True); sys.stdin.read()",
                     str(directory / "multiinstance.lock")],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual(holder.stdout.readline().strip(), "ready")
                    result = self.function("recover_runtime_locks")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("running", result.stderr.lower())
                    self.assertTrue((directory / "snapshot.lock.lock").exists())
                    self.assertTrue((directory / "hardware-qemu.ini.lock").exists())
                finally:
                    holder.communicate(timeout=3)

    def test_runtime_recovery_refuses_a_live_emulator_even_before_its_kernel_lock(self):
        self.fake_tool("qemu-system-x86_64", "import time\ntime.sleep(30)\n")
        holder = subprocess.Popen([str(self.tools / "qemu-system-x86_64")])
        try:
            directory = self.saved_locks(holder.pid)
            result = self.function("recover_runtime_locks")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("running", result.stderr.lower())
            self.assertTrue((directory / "snapshot.lock.lock").exists())
            self.assertTrue((directory / "hardware-qemu.ini.lock").exists())
        finally:
            holder.terminate()
            holder.wait(timeout=3)

    def test_runtime_recovery_preserves_all_markers_on_ambiguous_metadata(self):
        for corrupt in (b"", b"not a pid", b"123\0extra", b"9" * 33):
            with self.subTest(corrupt=corrupt):
                directory = Path(self.environment["ANDROID_AVD_HOME"]) / "AutoLiker_Twinby.avd"
                if not directory.exists():
                    self.saved_locks()
                (directory / "hardware-qemu.ini.lock").write_bytes(corrupt)
                result = self.function("recover_runtime_locks")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((directory / "snapshot.lock.lock").exists())
                self.assertEqual((directory / "hardware-qemu.ini.lock").read_bytes(), corrupt)

    def test_runtime_recovery_refuses_symlinks_and_missing_kernel_guard(self):
        directory = self.saved_locks()
        marker = directory / "snapshot.lock.lock"
        target = self.root / "preserved"
        target.write_bytes(b"123\0")
        marker.unlink()
        marker.symlink_to(target)
        result = self.function("recover_runtime_locks")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(marker.is_symlink())
        self.assertEqual(target.read_bytes(), b"123\0")
        marker.unlink()
        marker.write_bytes(b"123\0")
        guard = directory / "multiinstance.lock"
        guard.unlink()
        guard.symlink_to(target)
        result = self.function("recover_runtime_locks")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(guard.is_symlink())
        self.assertEqual(target.read_bytes(), b"123\0")
        guard.unlink()
        result = self.function("recover_runtime_locks")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(marker.read_bytes(), b"123\0")

    def test_runtime_recovery_without_markers_changes_nothing(self):
        directory = Path(self.environment["ANDROID_AVD_HOME"]) / "AutoLiker_Twinby.avd"
        directory.mkdir(parents=True)
        result = self.function("recover_runtime_locks")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(directory.iterdir()), [])

    def test_viewer_accepts_only_vnc_or_scrcpy(self):
        for viewer in ("vnc", "scrcpy"):
            self.environment["ANDROID_VIEWER"] = viewer
            self.assertEqual(self.function("validate_settings").returncode, 0)
        self.environment["ANDROID_VIEWER"] = "unknown-viewer"
        result = self.function("validate_settings")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ANDROID_VIEWER", result.stderr)

    def test_scrcpy_uses_headless_emulator_and_preserves_device_and_authentication(self):
        log = self.root / "emulator.json"
        self.environment["EMULATOR_TEST_LOG"] = str(log)
        self.fake_tool("emulator", "import json, os, pathlib, sys\n"
                       "pathlib.Path(os.environ['EMULATOR_TEST_LOG']).write_text(json.dumps(sys.argv[1:]))\n")
        self.environment["ANDROID_VIEWER"] = "scrcpy"
        result = self.function("run_emulator")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = json.loads(log.read_text())
        self.assertIn("-no-window", args)
        self.assertEqual(args[args.index("-port") + 1], "5556")
        self.assertEqual(args[args.index("-accel") + 1], "on")
        self.assertIn("-no-snapshot", args)
        self.assertNotIn("-wipe-data", args)
        self.assertFalse(any("skip-adb-auth" in arg for arg in args))
        del self.environment["ANDROID_VIEWER"]
        result = self.function("run_emulator")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("-no-window", json.loads(log.read_text()))

    def test_scrcpy_starts_no_desktop_services_but_vnc_keeps_all_four(self):
        log = self.root / "desktop.jsonl"
        self.environment.update(DESKTOP_TEST_LOG=str(log), DISPLAY=":test")
        for name in ("Xvfb", "openbox", "x11vnc", "websockify"):
            self.fake_tool(name, "import json, os, pathlib, sys\n"
                           "with open(os.environ['DESKTOP_TEST_LOG'], 'a') as output:\n"
                           " output.write(json.dumps(pathlib.Path(sys.argv[0]).name)+'\\n')\n")
        self.fake_tool("xdpyinfo", "pass\n")
        for viewer, expected in (("scrcpy", set()),
                                 ("vnc", {"Xvfb", "openbox", "x11vnc", "websockify"})):
            with self.subTest(viewer=viewer):
                self.environment["ANDROID_VIEWER"] = viewer
                if log.exists():
                    log.unlink()
                result = subprocess.run(["bash", "-c", 'source "$1"; children=(); start_viewer; wait',
                                         "test", str(ENTRYPOINT)], env=self.environment,
                                        text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                actual = {json.loads(row) for row in log.read_text().splitlines()} if log.exists() else set()
                self.assertEqual(actual, expected)

    def test_scrcpy_health_requires_a_booted_device_without_requesting_vnc(self):
        curl_log = self.root / "curl-called"
        self.environment.update(ANDROID_VIEWER="scrcpy", HEALTH_CURL_LOG=str(curl_log),
                                HEALTH_STATE="device", HEALTH_BOOT="1")
        self.fake_tool("adb", "import os, sys\n"
                       "print(os.environ['HEALTH_STATE'] if sys.argv[-1]=='get-state' else os.environ['HEALTH_BOOT'])\n")
        self.fake_tool("curl", "import os, pathlib, sys\n"
                       "pathlib.Path(os.environ['HEALTH_CURL_LOG']).touch(); sys.exit(28)\n")
        def health():
            return subprocess.run(["bash", str(HEALTHCHECK)], env=self.environment,
                                  capture_output=True, text=True, timeout=5)
        self.assertEqual(health().returncode, 0)
        self.assertFalse(curl_log.exists())
        for state, boot in (("offline", "1"), ("device", "0")):
            self.environment.update(HEALTH_STATE=state, HEALTH_BOOT=boot)
            self.assertNotEqual(health().returncode, 0)
            self.assertFalse(curl_log.exists())
        self.environment.update(ANDROID_VIEWER="vnc", HEALTH_STATE="device", HEALTH_BOOT="1")
        self.assertNotEqual(health().returncode, 0)
        self.assertTrue(curl_log.exists())

    def test_existing_avd_is_reused_without_creation_or_wipe(self):
        avd = self.root / "avd"
        (avd / "AutoLiker_Twinby.avd").mkdir(parents=True)
        (avd / "AutoLiker_Twinby.ini").write_text("preserve=yes\n")
        (avd / "AutoLiker_Twinby.avd" / "userdata-qemu.img").write_bytes(b"saved account")
        fake = self.tools / "avdmanager"
        fake.write_text("#!/bin/sh\nexit 91\n")
        fake.chmod(0o755)
        result = self.function("ensure_avd")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((avd / "AutoLiker_Twinby.avd" / "userdata-qemu.img").read_bytes(), b"saved account")

    def test_new_avd_uses_only_the_selected_play_image(self):
        fake = self.tools / "avdmanager"
        log = self.root / "arguments.json"
        self.environment["AVD_TEST_LOG"] = str(log)
        fake.write_text("#!/usr/bin/env python3\nimport json, os, pathlib, sys\n"
                        "pathlib.Path(os.environ['AVD_TEST_LOG']).write_text(json.dumps(sys.argv[1:]))\n"
                        "root=pathlib.Path(os.environ['ANDROID_AVD_HOME']); name=sys.argv[sys.argv.index('--name')+1]\n"
                        "(root/(name+'.avd')).mkdir(); (root/(name+'.ini')).write_text('created=yes')\n")
        fake.chmod(0o755)
        result = self.function("ensure_avd")
        self.assertEqual(result.returncode, 0, result.stderr)
        arguments = json.loads(log.read_text())
        self.assertIn("system-images;android-35;google_apis_playstore;x86_64", arguments)
        self.assertNotIn("--force", arguments)
        self.assertNotIn("-f", arguments)

    def test_missing_shared_key_does_not_rekey_an_existing_avd(self):
        avd = self.root / "avd"
        (avd / "AutoLiker_Twinby.avd").mkdir(parents=True)
        (avd / "AutoLiker_Twinby.ini").write_text("preserve=yes\n")
        result = self.function("ensure_adb_keys")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ADB", result.stderr)
        self.assertFalse((self.root / "keys" / "adbkey").exists())

    def test_invalid_avd_name_is_rejected_before_running_tools(self):
        self.environment["AVD_NAME"] = "../another-device"
        result = self.function("validate_settings")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AVD_NAME", result.stderr)


if __name__ == "__main__":
    unittest.main()
