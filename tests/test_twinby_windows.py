"""Check the Windows bootstrap parser and pure command plans, without installs."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "twinby-windows.ps1"


def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


class TwinbyWindowsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if cls.powershell is None:
            candidate = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
            if candidate.is_file():
                cls.powershell = str(candidate)
        cls.script_path = str(SCRIPT)
        if cls.powershell and cls.powershell.lower().endswith(".exe") and os.name != "nt":
            cls.script_path = subprocess.check_output(["wslpath", "-w", str(SCRIPT)], text=True).strip()

    def run_ps(self, command):
        if not self.powershell:
            self.skipTest("PowerShell is unavailable; Windows bootstrap cannot run here")
        encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
        try:
            # Cold Windows PowerShell/WSL UNC startup can exceed 15 seconds while
            # the browser regression suite is also using the host. Keep a finite
            # deadline and still fail if the read-only check cannot complete.
            result = subprocess.run(
                [self.powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True, timeout=45,
            )
        except subprocess.TimeoutExpired as error:
            stderr = (error.stderr or b"").decode("utf-8-sig", "replace")
            self.fail("Windows PowerShell did not finish the read-only helper check within 45 seconds. "
                      "No install/start action was requested. Partial stderr: " + stderr[:500])
        stdout = result.stdout.decode("utf-8-sig", "replace").strip()
        stderr = result.stderr.decode("utf-8-sig", "replace")
        if "UtilBindVsockAnyPort" in stderr:
            self.skipTest("Windows interop is unavailable in this sandbox")
        self.assertEqual(result.returncode, 0, stderr)
        return stdout

    def plan(self, expression):
        # Read only four pure functions from the AST. Do not execute the helper's
        # entry point, change execution policy, or run install/start actions.
        return json.loads(self.run_ps(
            "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
            + "$parseTokens=$null; $parseErrors=$null; $tree=[Management.Automation.Language.Parser]::ParseFile("
            + ps_quote(self.script_path) + ",[ref]$parseTokens,[ref]$parseErrors); "
            + "if($parseErrors.Count){throw ($parseErrors | Out-String)}; "
            + "$pure=@('Get-TwinbyPinnedVersions','Test-TwinbyNodeVersion','Get-TwinbyServerArguments','Get-TwinbyAvdPlan'); "
            + "$functions=$tree.FindAll({param($item) $item -is [Management.Automation.Language.FunctionDefinitionAst]},$true); "
            + "foreach($definition in $functions){if($pure -contains $definition.Name){"
            + "Set-Item -LiteralPath ('Function:\\'+$definition.Name) -Value $definition.Body.GetScriptBlock()}}; "
            + "ConvertTo-Json -Depth 8 -Compress -InputObject (" + expression + ")"
        ))

    def test_helper_exists(self):
        self.assertTrue(SCRIPT.is_file())

    def test_windows_powershell_parser_accepts_script(self):
        output = self.run_ps(
            "$ErrorActionPreference='Stop'; $parseTokens=$null; $parseErrors=$null; "
            "[void][Management.Automation.Language.Parser]::ParseFile(" + ps_quote(self.script_path)
            + ",[ref]$parseTokens,[ref]$parseErrors); "
            "if($parseErrors.Count){throw ($parseErrors | Out-String)}; 'parsed'"
        )
        self.assertEqual(output, "parsed")

    def test_server_plan_is_loopback_only_with_no_insecure_features(self):
        arguments = self.plan("@(Get-TwinbyServerArguments)")
        self.assertEqual(arguments[arguments.index("--address") + 1], "127.0.0.1")
        self.assertEqual(arguments[arguments.index("--port") + 1], "4723")
        self.assertEqual(arguments[arguments.index("--use-drivers") + 1], "uiautomator2")
        for unsafe in ("--relaxed-security", "--allow-insecure", "--allow-cors", "--session-override"):
            self.assertNotIn(unsafe, arguments)

    def test_pins_appium3_compatible_driver_and_rejects_older_node(self):
        versions = self.plan("Get-TwinbyPinnedVersions")
        self.assertEqual(versions, {"Appium": "3.9.1", "UiAutomator2": "8.7.3"})
        for version, expected in (("v20.18.1", False), ("v20.19.0", True),
                                  ("v22.11.0", False), ("v22.12.0", True),
                                  ("v23.0.0", False), ("v24.0.0", True)):
            with self.subTest(version=version):
                self.assertIs(self.plan("Test-TwinbyNodeVersion " + ps_quote(version)), expected)

    def test_avd_plan_uses_play_image_and_does_not_overwrite_existing_avd(self):
        plan = self.plan("Get-TwinbyAvdPlan -ExistingNames @()")
        self.assertTrue(plan["Create"])
        self.assertIn("system-images;android-35;google_apis_playstore;x86_64", plan["Arguments"])
        self.assertNotIn("--force", plan["Arguments"])
        self.assertNotIn("-f", plan["Arguments"])
        existing = self.plan("Get-TwinbyAvdPlan -ExistingNames @('AutoLiker_Twinby')")
        self.assertFalse(existing["Create"])

    def test_invalid_avd_name_cannot_become_command_arguments(self):
        for name in ("test & whoami", "-wipe-data", ".."):
            with self.subTest(name=name):
                result = self.plan("& {try {Get-TwinbyAvdPlan -Name " + ps_quote(name)
                                   + "; $false} catch {$true}}")
                self.assertTrue(result)

