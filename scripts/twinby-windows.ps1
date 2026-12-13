# Windows-local tools for the dedicated Twinby Android emulator.
# All environment changes below apply only to this PowerShell process.
[CmdletBinding()]
param(
    [ValidateSet('Inspect', 'InstallAppium', 'CreateAvd', 'StartEmulator', 'StartServer')]
    [string]$Action = 'Inspect',
    [string]$ToolRoot,
    [string]$SdkRoot,
    [string]$NodeExecutable,
    [string]$JavaHome,
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')]
    [string]$AvdName = 'AutoLiker_Twinby',
    [ValidateRange(1024, 8192)]
    [int]$MemoryMiB = 2048
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-TwinbyPinnedVersions {
    [pscustomobject]@{ Appium = '3.9.1'; UiAutomator2 = '8.7.3' }
}

function Test-TwinbyNodeVersion {
    param([string]$Version)
    if ($Version -notmatch '^v?(\d+)\.(\d+)\.(\d+)$') { return $false }
    $major = [int]$Matches[1]
    $minor = [int]$Matches[2]
    return (($major -eq 20 -and $minor -ge 19) -or
            ($major -eq 22 -and $minor -ge 12) -or $major -ge 24)
}

function Get-TwinbyServerArguments {
    @('--address', '127.0.0.1', '--port', '4723', '--base-path', '/',
      '--use-drivers', 'uiautomator2', '--log-level', 'warn')
}

function Get-TwinbyAvdPlan {
    param(
        [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')]
        [string]$Name = 'AutoLiker_Twinby',
        [string[]]$ExistingNames = @()
    )
    [pscustomobject]@{
        Create = $ExistingNames -notcontains $Name
        Arguments = @('create', 'avd', '--name', $Name, '--package',
            'system-images;android-35;google_apis_playstore;x86_64', '--device', 'pixel_5')
    }
}

function Find-TwinbyFile {
    param([string[]]$Candidates)
    foreach ($candidate in $Candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return [IO.Path]::GetFullPath($candidate)
        }
    }
    return $null
}

function Get-TwinbyCommandPath {
    param([string]$Name)
    $command = Get-Command -Name $Name -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    return $null
}

function Read-TwinbyPackageVersion {
    param([string]$PackageJson)
    if (Test-Path -LiteralPath $PackageJson -PathType Leaf) {
        return (Get-Content -LiteralPath $PackageJson -Raw | ConvertFrom-Json).version
    }
    return $null
}

function Get-TwinbyToolVersion {
    param([string]$Executable, [string[]]$Arguments = @('--version'))
    if (-not $Executable) { return $null }
    $previousPreference = $ErrorActionPreference
    try {
        # Java prints its version on stderr even when it succeeds in Windows PowerShell.
        $ErrorActionPreference = 'Continue'
        $result = (& $Executable @Arguments 2>&1 | Out-String).Trim()
        if ($LASTEXITCODE -ne 0) { return $null }
        return $result
    } finally { $ErrorActionPreference = $previousPreference }
}

function Invoke-TwinbyNative {
    param([string]$Executable, [string[]]$Arguments)
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $Executable @Arguments
        $nativeExit = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousPreference }
    if ($nativeExit -ne 0) { throw "The tool exited with code $nativeExit." }
}

function Get-TwinbySdkTool {
    param([string]$Root, [string]$Name)
    $candidates = @((Join-Path $Root "cmdline-tools\latest\bin\$Name.bat"))
    if (Test-Path -LiteralPath (Join-Path $Root 'cmdline-tools')) {
        $candidates += @(Get-ChildItem -LiteralPath (Join-Path $Root 'cmdline-tools') -Directory |
            Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName "bin\$Name.bat" })
    }
    return Find-TwinbyFile $candidates
}

function Get-TwinbyAvdNames {
    param([string]$Emulator)
    if (-not $Emulator) { return @() }
    $result = @(& $Emulator -list-avds)
    if ($LASTEXITCODE -ne 0) { throw 'The Android emulator could not list AVDs.' }
    return @($result | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}

function Invoke-TwinbyWindows {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        throw 'Run this helper in Windows PowerShell, not in the Linux shell.'
    }
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    if (-not $ToolRoot) { $ToolRoot = Join-Path $env:LOCALAPPDATA 'AutoLiker\Twinby' }
    $ToolRoot = [IO.Path]::GetFullPath($ToolRoot)
    if ($ToolRoot -notmatch '^[A-Za-z]:[\\/]') {
        throw 'ToolRoot must be on a local Windows drive; npm.cmd cannot use a WSL UNC working directory.'
    }
    if (-not $SdkRoot) {
        $SdkRoot = Join-Path $ToolRoot 'android-sdk'
        foreach ($candidate in @($env:ANDROID_HOME, $env:ANDROID_SDK_ROOT,
                (Join-Path $env:LOCALAPPDATA 'Android\Sdk'))) {
            if (-not (Test-Path -LiteralPath $SdkRoot) -and $candidate -and
                    (Test-Path -LiteralPath $candidate)) { $SdkRoot = $candidate }
        }
    }
    $SdkRoot = [IO.Path]::GetFullPath($SdkRoot)
    if ($NodeExecutable -and -not (Test-Path -LiteralPath $NodeExecutable -PathType Leaf)) {
        throw 'The explicit -NodeExecutable does not exist; another Node installation was not selected.'
    }
    if ($JavaHome -and -not (Test-Path -LiteralPath (Join-Path $JavaHome 'bin\java.exe') -PathType Leaf)) {
        throw 'The explicit -JavaHome does not contain bin\java.exe.'
    }
    $node = Find-TwinbyFile @($NodeExecutable, (Join-Path $ToolRoot 'node\node.exe'),
        (Get-TwinbyCommandPath 'node.exe'), (Join-Path $env:ProgramFiles 'nodejs\node.exe'))
    $npm = $null
    if ($node) { $npm = Find-TwinbyFile @((Join-Path (Split-Path $node -Parent) 'npm.cmd')) }
    $javaCandidates = @()
    foreach ($root in @($JavaHome, (Join-Path $ToolRoot 'java'), $env:JAVA_HOME,
            (Join-Path $env:ProgramFiles 'Android\Android Studio\jbr'))) {
        if ($root) { $javaCandidates += Join-Path $root 'bin\java.exe' }
    }
    $javaCandidates += Get-TwinbyCommandPath 'java.exe'
    $java = Find-TwinbyFile $javaCandidates
    $adb = Find-TwinbyFile @((Join-Path $SdkRoot 'platform-tools\adb.exe'))
    $emulator = Find-TwinbyFile @((Join-Path $SdkRoot 'emulator\emulator.exe'))
    $sdkmanager = Get-TwinbySdkTool $SdkRoot 'sdkmanager'
    $avdmanager = Get-TwinbySdkTool $SdkRoot 'avdmanager'
    $appiumRoot = Join-Path $ToolRoot 'appium'
    $appiumHome = Join-Path $ToolRoot 'appium-home'
    $appium = Join-Path $appiumRoot 'node_modules\.bin\appium.cmd'
    $pinned = Get-TwinbyPinnedVersions
    $previousEnv = @{}
    foreach ($name in @('Path', 'ANDROID_HOME', 'ANDROID_SDK_ROOT', 'JAVA_HOME', 'APPIUM_HOME', 'NPM_CONFIG_REGISTRY')) {
        $previousEnv[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    $workingDirectory = $env:TEMP
    if (Test-Path -LiteralPath $ToolRoot) { $workingDirectory = $ToolRoot }
    Push-Location -LiteralPath $workingDirectory
    try {
        $env:ANDROID_HOME = $SdkRoot
        $env:ANDROID_SDK_ROOT = $SdkRoot
        $env:APPIUM_HOME = $appiumHome
        $env:NPM_CONFIG_REGISTRY = 'https://registry.npmjs.org'
        $toolBins = @()
        if ($node) { $toolBins += Split-Path $node -Parent }
        if ($java) {
            $env:JAVA_HOME = Split-Path (Split-Path $java -Parent) -Parent
            $toolBins += Split-Path $java -Parent
        }
        if ($adb) { $toolBins += Split-Path $adb -Parent }
        $env:Path = ($toolBins + @($previousEnv['Path'])) -join ';'
        $nodeVersion = Get-TwinbyToolVersion $node
        $npmVersion = Get-TwinbyToolVersion $npm
        $appiumVersion = Read-TwinbyPackageVersion (Join-Path $appiumRoot 'node_modules\appium\package.json')
        $driverVersion = Read-TwinbyPackageVersion (Join-Path $appiumHome 'node_modules\appium-uiautomator2-driver\package.json')
        if ($Action -eq 'Inspect') {
            $whpx = 'unknown'
            $hypervisor = $null
            try {
                $feature = Get-CimInstance Win32_OptionalFeature -Filter "Name='HypervisorPlatform'"
                if ($feature) { $whpx = @{ 1 = 'enabled'; 2 = 'disabled' }[[int]$feature.InstallState] }
                $hypervisor = (Get-CimInstance Win32_ComputerSystem).HypervisorPresent
            } catch { }
            $names = @(Get-TwinbyAvdNames $emulator)
            [pscustomobject]@{
                ToolRoot = $ToolRoot
                Node = @{ Path = $node; Version = $nodeVersion; Compatible = (Test-TwinbyNodeVersion $nodeVersion) }
                Npm = @{ Path = $npm; Version = $npmVersion }
                Java = @{ Path = $java; Version = (Get-TwinbyToolVersion $java @('-version')) }
                AndroidSdk = @{ Path = $SdkRoot; Adb = $adb; Emulator = $emulator;
                    SdkManager = $sdkmanager; AvdManager = $avdmanager;
                    PlayImageInstalled = (Test-Path -LiteralPath (Join-Path $SdkRoot 'system-images\android-35\google_apis_playstore\x86_64\package.xml')) }
                Appium = @{ Path = $appium; Version = $appiumVersion; UiAutomator2Version = $driverVersion }
                Avd = @{ Name = $AvdName; Exists = ($names -contains $AvdName) }
                Virtualization = @{ WindowsHypervisorPlatform = $whpx; HypervisorPresent = $hypervisor;
                    Hint = 'If WHPX is disabled, review and enable it manually; this helper never changes Windows features or reboots.' }
                ServerUrl = 'http://127.0.0.1:4723'
            } | ConvertTo-Json -Depth 6
            return
        }
        if ($Action -eq 'InstallAppium' -or $Action -eq 'StartServer') {
            if (-not (Test-TwinbyNodeVersion $nodeVersion)) {
                throw 'A compatible Node is required: 20.19+, 22.12+, or 24+. Use portable Node 24 in ToolRoot\node, or pass -NodeExecutable. Global Node was not changed.'
            }
            if (-not $npm -or $npmVersion -notmatch '^(\d+)\.' -or [int]$Matches[1] -lt 10) {
                throw 'npm 10 or newer is required next to the selected Node executable.'
            }
        }
        if ($Action -eq 'InstallAppium') {
            New-Item -ItemType Directory -Path $appiumRoot, $appiumHome -Force | Out-Null
            Push-Location -LiteralPath $ToolRoot
            try {
                Invoke-TwinbyNative $npm @('install', '--prefix', $appiumRoot, '--save-exact',
                    '--no-audit', '--no-fund', '--registry=https://registry.npmjs.org', ('appium@' + $pinned.Appium))
                if ($driverVersion -and $driverVersion -ne $pinned.UiAutomator2) {
                    throw 'A different UiAutomator2 version already exists in this dedicated Appium home. It was preserved; choose another ToolRoot or review the existing installation.'
                }
                if (-not $driverVersion) {
                    Invoke-TwinbyNative $appium @('driver', 'install', ('uiautomator2@' + $pinned.UiAutomator2))
                }
            } finally { Pop-Location }
            return
        }
        if (-not $java -or -not $adb -or -not $emulator) {
            throw 'Install the Android SDK and a JDK first (portable JDK 21: ToolRoot\java, or -JavaHome). Inspect prints detected paths. SDK licenses must be reviewed and accepted manually.'
        }
        if ($Action -eq 'CreateAvd') {
            if (-not $avdmanager -or -not (Test-Path -LiteralPath (Join-Path $SdkRoot 'system-images\android-35\google_apis_playstore\x86_64\package.xml'))) {
                throw 'Install SDK command-line tools and the Google Play API 35 x86_64 image manually after reviewing SDK licenses. This helper does not download SDK packages or accept licenses.'
            }
            $plan = Get-TwinbyAvdPlan -Name $AvdName -ExistingNames @(Get-TwinbyAvdNames $emulator)
            if (-not $plan.Create) { Write-Host 'The named AVD already exists and was preserved.'; return }
            Invoke-TwinbyNative $avdmanager $plan.Arguments
            return
        }
        if ($Action -eq 'StartEmulator') {
            if (@(Get-TwinbyAvdNames $emulator) -notcontains $AvdName) {
                throw 'The dedicated AVD does not exist. Run CreateAvd after installing its system image.'
            }
            Invoke-TwinbyNative $emulator @('-avd', $AvdName, '-memory', [string]$MemoryMiB)
            return
        }
        if ($Action -eq 'StartServer') {
            if ($appiumVersion -ne $pinned.Appium -or $driverVersion -ne $pinned.UiAutomator2) {
                throw 'Install the pinned Appium and UiAutomator2 versions with InstallAppium first.'
            }
            Invoke-TwinbyNative $appium @(Get-TwinbyServerArguments)
        }
    } finally {
        foreach ($name in $previousEnv.Keys) {
            [Environment]::SetEnvironmentVariable($name, $previousEnv[$name], 'Process')
        }
        Pop-Location
    }
}

# Dot-sourcing exposes the pure plans for tests; it never starts an action.
if ($MyInvocation.InvocationName -ne '.') { Invoke-TwinbyWindows }
