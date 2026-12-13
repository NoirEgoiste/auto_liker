"""Read-only PowerShell checks for the dedicated Docker Desktop viewer."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "twinby-desktop.ps1"


def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


class TwinbyDesktopTests(unittest.TestCase):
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
            self.skipTest("Windows PowerShell is unavailable")
        encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
        result = subprocess.run(
            [self.powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, timeout=45,
        )
        stderr = result.stderr.decode("utf-8-sig", "replace")
        if "UtilBindVsockAnyPort" in stderr:
            self.skipTest("Windows interop is unavailable in this sandbox")
        self.assertEqual(result.returncode, 0, stderr)
        return result.stdout.decode("utf-8-sig", "replace").strip()

    def plan(self, expression):
        # Load function definitions, never the entry point: no Docker, ADB or
        # scrcpy process is started by these tests.
        return json.loads(self.run_ps(
            "$ErrorActionPreference='Stop'; Set-StrictMode -Version Latest; "
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
            "$parseTokens=$null; $parseErrors=$null; "
            "$tree=[Management.Automation.Language.Parser]::ParseFile("
            + ps_quote(self.script_path) + ",[ref]$parseTokens,[ref]$parseErrors); "
            "if($parseErrors.Count){throw ($parseErrors | Out-String)}; "
            "$functions=$tree.FindAll({param($item) $item -is "
            "[Management.Automation.Language.FunctionDefinitionAst]},$true); "
            "foreach($definition in $functions){Set-Item -LiteralPath "
            "('Function:\\'+$definition.Name) -Value $definition.Body.GetScriptBlock()}; "
            "ConvertTo-Json -Depth 12 -Compress -InputObject (" + expression + ")"
        ))

    def test_helper_exists(self):
        self.assertTrue(SCRIPT.is_file())

    def test_windows_powershell_parser_accepts_script(self):
        result = self.run_ps(
            "$ErrorActionPreference='Stop'; $tokens=$null; $errors=$null; "
            "[void][Management.Automation.Language.Parser]::ParseFile(" + ps_quote(self.script_path)
            + ",[ref]$tokens,[ref]$errors); if($errors.Count){throw ($errors | Out-String)}; 'parsed'"
        )
        self.assertEqual(result, "parsed")

    def test_viewer_plan_uses_dedicated_local_device_and_low_latency_video(self):
        plan = self.plan("Get-TwinbyDesktopViewPlan")
        self.assertEqual(plan["DockerContext"], "desktop-linux")
        self.assertEqual(plan["ContainerName"], "auto-liker-twinby-android-1")
        self.assertEqual(plan["AdbArguments"], ["-H", "localhost", "-P", "5038"])
        arguments = plan["ScrcpyArguments"]
        for value in ("--serial=127.0.0.1:5558", "--max-size=1024", "--max-fps=15",
                      "--video-bit-rate=2M", "--video-codec=h264", "--no-audio"):
            self.assertIn(value, arguments)
        self.assertFalse(any(value.startswith("--record") for value in arguments))

    def test_viewer_plan_accepts_an_explicit_frame_rate(self):
        plans = self.plan("@((Get-TwinbyDesktopViewPlan -MaxFps 12), (Get-TwinbyDesktopViewPlan -MaxFps 30))")
        for plan, rate in zip(plans, (12, 30), strict=True):
            self.assertEqual([value for value in plan["ScrcpyArguments"] if value.startswith("--max-fps=")],
                             [f"--max-fps={rate}"])

    def test_frame_rate_is_validated_before_any_entry_point_body_runs(self):
        result = self.plan("& { $definitions=@{'script'=$tree.ParamBlock}; "
            "foreach($name in @('Get-TwinbyDesktopViewPlan','Invoke-TwinbyDesktop')) {"
            "$definition=$functions | Where-Object {$_.Name -eq $name}; "
            "$definitions[$name]=$definition.Body.ParamBlock }; "
            "@(foreach($name in $definitions.Keys) { $block=$definitions[$name]; "
            "$parameters=if($null -eq $block){'param()'}else{$block.Extent.Text}; "
            "$probe=[scriptblock]::Create($parameters+'; return $MaxFps'); "
            "[pscustomobject]@{Name=$name; Accepted=@(foreach($value in @(0,1,60,61)) { "
            "try { & $probe -MaxFps $value | Out-Null; $true } catch {$false} })} }) }")
        self.assertEqual({item["Name"] for item in result},
                         {"script", "Get-TwinbyDesktopViewPlan", "Invoke-TwinbyDesktop"})
        for item in result:
            self.assertEqual(item["Accepted"], [False, True, True, False], item["Name"])

    def test_explicit_frame_rate_reaches_production_plan_and_main_calls(self):
        result = self.plan("& { $MaxFps=12; $Action='Inspect'; "
            "$ToolRoot=$null; $DockerExecutable=$null; $ScrcpyExecutable=$null; $KeyDirectory=$null; "
            "function Get-TwinbyDesktopViewPlan {param([int]$MaxFps=15) $MaxFps}; "
            "function Invoke-TwinbyDesktop {param($Action,$ToolRoot,$DockerExecutable,"
            "$ScrcpyExecutable,$KeyDirectory,[int]$MaxFps=15) $MaxFps}; "
            "$planCall=@($tree.FindAll({param($node) $node -is [Management.Automation.Language.CommandAst] "
            "-and $node.GetCommandName() -eq 'Get-TwinbyDesktopViewPlan'},$true)); "
            "$mainCall=@($tree.FindAll({param($node) $node -is [Management.Automation.Language.CommandAst] "
            "-and $node.GetCommandName() -eq 'Invoke-TwinbyDesktop'},$true)); "
            "if($planCall.Count -ne 1 -or $mainCall.Count -ne 1){throw 'Expected production calls'}; "
            "@{Plan=(& ([scriptblock]::Create($planCall[0].Extent.Text))); "
            "Main=(& ([scriptblock]::Create($mainCall[0].Extent.Text)))} }")
        self.assertEqual(result, {"Plan": 12, "Main": 12})

    def test_cmd_wrapper_preserves_default_action_and_quoted_arguments(self):
        result = self.plan("& { "
            "$fixture=Join-Path ([IO.Path]::GetTempPath()) ('Twinby viewer test '+[guid]::NewGuid()); "
            "[void][IO.Directory]::CreateDirectory($fixture); "
            "try { $wrapper=Join-Path $fixture 'twinby-desktop.cmd'; "
            "Copy-Item -LiteralPath ([IO.Path]::ChangeExtension(" + ps_quote(self.script_path) + ",'cmd')) "
            "-Destination $wrapper; "
            "$stub=$tree.ParamBlock.Extent.Text + '; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); ' + "
            "'[pscustomobject]@{Action=$Action;MaxFps=$MaxFps;ToolRoot=$ToolRoot} | ConvertTo-Json -Compress'; "
            "[IO.File]::WriteAllText((Join-Path $fixture 'twinby-desktop.ps1'),$stub); "
            "@(foreach($tail in @('', 'Inspect', 'StartView -MaxFps 30 -ToolRoot \"C:\\Twinby Tools!\"')) { "
            "$start=[Diagnostics.ProcessStartInfo]::new(); $start.FileName=$env:ComSpec; "
            "$start.Arguments='/d /s /c \"\"'+$wrapper+'\" '+$tail+'\"'; "
            "$start.UseShellExecute=$false; $start.CreateNoWindow=$true; "
            "$start.RedirectStandardOutput=$true; $start.RedirectStandardError=$true; "
            "$start.StandardOutputEncoding=[Text.UTF8Encoding]::new($false); "
            "$process=[Diagnostics.Process]::Start($start); "
            "$output=$process.StandardOutput.ReadToEnd(); $errors=$process.StandardError.ReadToEnd(); "
            "$process.WaitForExit(); if($process.ExitCode -ne 0){throw $errors}; "
            "$output | ConvertFrom-Json }) "
            "} finally {Remove-Item -LiteralPath $fixture -Recurse -Force} }")
        self.assertEqual([(item["Action"], item["MaxFps"]) for item in result],
                         [("StartView", 15), ("Inspect", 15), ("StartView", 30)])
        self.assertEqual(result[2]["ToolRoot"], r"C:\Twinby Tools!")

    def test_every_adb_server_call_pins_local_host_even_with_inherited_remote_address(self):
        # Execute the production call expressions against a recording stub. No
        # executable is invoked; the rest of StartView (Docker, keys, GUI) is
        # deliberately not run. This catches a plan that is correct but unused.
        calls = self.plan("& {"
            "$plan=Get-TwinbyDesktopViewPlan; $adb='fixture-adb'; $script:recordedCalls=@(); "
            "$previous=[Environment]::GetEnvironmentVariable('ANDROID_ADB_SERVER_ADDRESS','Process'); "
            "try {[Environment]::SetEnvironmentVariable('ANDROID_ADB_SERVER_ADDRESS','198.51.100.17','Process'); "
            "function Invoke-TwinbyDesktopCapture {param([string]$Executable,[string[]]$Arguments) "
            "$script:recordedCalls+=,@($Arguments); if($Arguments[-1] -eq 'get-state'){'device'}}; "
            "$calls=@($tree.FindAll({param($node) $node -is [Management.Automation.Language.CommandAst] "
            "-and $node.GetCommandName() -eq 'Invoke-TwinbyDesktopCapture'},$true) | "
            "Where-Object {$_.Extent.Text -match \"'(start-server|connect|get-state)'\"}); "
            "foreach($call in $calls){& ([scriptblock]::Create($call.Extent.Text)) | Out-Null}; "
            "@($script:recordedCalls) "
            "} finally {[Environment]::SetEnvironmentVariable('ANDROID_ADB_SERVER_ADDRESS',$previous,'Process')}}")
        self.assertEqual(len(calls), 3)
        self.assertEqual({call[4] for call in calls if len(call) > 4},
                         {"start-server", "connect", "-s"})
        for call in calls:
            self.assertEqual(call[:4], ["-H", "localhost", "-P", "5038"])

    def test_only_healthy_project_android_with_one_loopback_binding_is_accepted(self):
        healthy = {
            "Name": "/auto-liker-twinby-android-1",
            "Config": {"Labels": {"com.docker.compose.project": "auto-liker-twinby",
                                  "com.docker.compose.service": "android"}},
            "State": {"Running": True, "Health": {"Status": "healthy"}},
            "NetworkSettings": {"Ports": {"5555/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5558"}]}},
        }
        variants = [healthy]
        for change in ("unhealthy", "stopped", "foreign", "wildcard", "missing", "extra"):
            value = json.loads(json.dumps(healthy))
            if change == "unhealthy":
                value["State"]["Health"]["Status"] = "starting"
            elif change == "stopped":
                value["State"]["Running"] = False
            elif change == "foreign":
                value["Config"]["Labels"]["com.docker.compose.project"] = "other"
            elif change == "wildcard":
                value["NetworkSettings"]["Ports"]["5555/tcp"][0]["HostIp"] = "0.0.0.0"
            elif change == "missing":
                value["NetworkSettings"]["Ports"]["5555/tcp"] = None
            elif change == "extra":
                value["NetworkSettings"]["Ports"]["5555/tcp"].append({"HostIp": "0.0.0.0", "HostPort": "5558"})
            variants.append(value)
        result = self.plan("& {$cases=" + ps_quote(json.dumps(variants))
                           + " | ConvertFrom-Json; @(foreach($case in $cases){"
                           "try {Assert-TwinbyDesktopContainer $case | Out-Null; $true} catch {$false}})}")
        self.assertEqual(result, [True, False, False, False, False, False, False])

    def test_docker_discovery_supports_user_and_machine_installs(self):
        result = self.plan("@(Get-TwinbyDesktopDockerCandidates -LocalAppData 'C:\\Users\\Example\\AppData\\Local' "
                           "-ProgramFiles 'C:\\Program Files' -CommandPath 'D:\\Docker\\docker.exe')")
        self.assertIn(r"C:\Users\Example\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe", result)
        self.assertIn(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe", result)
        self.assertIn(r"D:\Docker\docker.exe", result)

    def test_adb_environment_keeps_keys_and_server_separate_from_global_user_home(self):
        result = self.plan("Get-TwinbyDesktopAdbEnvironment -KeyDirectory 'C:\\Twinby Tools\\adb-keys'")
        self.assertEqual(result["ADB_SERVER_SOCKET"], "tcp:localhost:5038")
        self.assertEqual(result["ANDROID_USER_HOME"], r"C:\Twinby Tools\adb-keys")
        self.assertEqual(result["ADB_VENDOR_KEYS"], r"C:\Twinby Tools\adb-keys\adbkey")
        self.assertNotIn("HOME", result)
        self.assertNotIn("USERPROFILE", result)

    def test_existing_adb_server_must_belong_to_selected_portable_adb(self):
        result = self.plan("@((Test-TwinbyDesktopAdbOwner -OwnerPath 'C:\\Twinby\\adb.exe' "
                           "-ExpectedPath 'c:\\twinby\\adb.exe'),"
                           "(Test-TwinbyDesktopAdbOwner -OwnerPath 'C:\\Android\\adb.exe' "
                           "-ExpectedPath 'C:\\Twinby\\adb.exe'),"
                           "(Test-TwinbyDesktopAdbOwner -OwnerPath '' -ExpectedPath 'C:\\Twinby\\adb.exe'))")
        self.assertEqual(result, [True, False, False])


if __name__ == '__main__':
    unittest.main()
