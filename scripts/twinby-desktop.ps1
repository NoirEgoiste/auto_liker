# A dedicated scrcpy view of the Twinby Android device in Docker Desktop.
# This helper never installs tools, switches contexts, or changes user settings.
[CmdletBinding()]
param(
    [ValidateSet('Inspect', 'StartView')]
    [string]$Action = 'Inspect',
    [string]$ToolRoot,
    [string]$DockerExecutable,
    [string]$ScrcpyExecutable,
    [string]$KeyDirectory,
    [ValidateRange(1, 60)]
    [int]$MaxFps = 15
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-TwinbyDesktopViewPlan {
    param([ValidateRange(1, 60)][int]$MaxFps = 15)
    [pscustomobject]@{
        DockerContext = 'desktop-linux'
        ContainerName = 'auto-liker-twinby-android-1'
        Serial = '127.0.0.1:5558'
        AdbServerPort = 5038
        # ADB treats an IP host as remote and refuses to auto-start its server.
        AdbArguments = @('-H', 'localhost', '-P', '5038')
        ScrcpyArguments = @('--serial=127.0.0.1:5558', '--max-size=1024',
            "--max-fps=$MaxFps", '--video-bit-rate=2M', '--video-codec=h264',
            '--no-audio', '--window-title=Twinby - Docker Desktop')
    }
}

function Get-TwinbyDesktopDockerCandidates {
    param([string]$LocalAppData, [string]$ProgramFiles, [string]$CommandPath)
    $candidates = @()
    if ($LocalAppData) {
        $candidates += Join-Path $LocalAppData 'Programs\DockerDesktop\resources\bin\docker.exe'
        $candidates += Join-Path $LocalAppData 'Programs\Docker\Docker\resources\bin\docker.exe'
    }
    if ($ProgramFiles) {
        $candidates += Join-Path $ProgramFiles 'Docker\Docker\resources\bin\docker.exe'
    }
    if ($CommandPath) { $candidates += $CommandPath }
    @($candidates | ForEach-Object { [IO.Path]::GetFullPath($_) } | Select-Object -Unique)
}

function Get-TwinbyDesktopAdbEnvironment {
    param([Parameter(Mandatory = $true)][string]$KeyDirectory)
    $directory = [IO.Path]::GetFullPath($KeyDirectory)
    @{
        ADB_SERVER_SOCKET = 'tcp:localhost:5038'
        ANDROID_USER_HOME = $directory
        ADB_VENDOR_KEYS = Join-Path $directory 'adbkey'
    }
}

function Test-TwinbyDesktopAdbOwner {
    param([string]$OwnerPath, [string]$ExpectedPath)
    if (-not $OwnerPath -or -not $ExpectedPath) { return $false }
    [string]::Equals([IO.Path]::GetFullPath($OwnerPath),
        [IO.Path]::GetFullPath($ExpectedPath), [StringComparison]::OrdinalIgnoreCase)
}

function Assert-TwinbyDesktopContainer {
    param([Parameter(Mandatory = $true)]$Container)
    if ($Container.Name -ne '/auto-liker-twinby-android-1' -or
            $Container.Config.Labels.'com.docker.compose.project' -ne 'auto-liker-twinby' -or
            $Container.Config.Labels.'com.docker.compose.service' -ne 'android') {
        throw 'The container is not the dedicated Twinby Android device.'
    }
    if (-not $Container.State.Running -or $Container.State.Health.Status -ne 'healthy') {
        throw 'The Twinby Android container is not healthy. Wait for Android to finish booting.'
    }
    $bindings = @($Container.NetworkSettings.Ports.'5555/tcp')
    if ($bindings.Count -ne 1 -or $null -eq $bindings[0] -or
            $bindings[0].HostIp -ne '127.0.0.1' -or $bindings[0].HostPort -ne '5558') {
        throw 'Enable the scrcpy Compose override: Android ADB must be published only at 127.0.0.1:5558.'
    }
}

function Find-TwinbyDesktopExecutable {
    param([string]$ExplicitPath, [string[]]$Candidates, [string]$Description)
    if ($ExplicitPath) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "The explicit $Description executable does not exist; no fallback was selected."
        }
        return [IO.Path]::GetFullPath($ExplicitPath)
    }
    foreach ($candidate in $Candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return [IO.Path]::GetFullPath($candidate)
        }
    }
    return $null
}

function Invoke-TwinbyDesktopCapture {
    param([string]$Executable, [string[]]$Arguments)
    $previousPreference = $ErrorActionPreference
    try {
        # Native tools may write normal progress to stderr in Windows PowerShell.
        $ErrorActionPreference = 'Continue'
        $output = (& $Executable @Arguments 2>&1 | Out-String).Trim()
        $nativeExit = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousPreference }
    if ($nativeExit -ne 0) { throw "The tool exited with code $nativeExit. $output" }
    return $output
}

function Assert-TwinbyDesktopAdbPort {
    param([string]$AdbExecutable)
    $listeners = @(Get-NetTCPConnection -LocalPort 5038 -State Listen -ErrorAction SilentlyContinue)
    foreach ($listener in $listeners) {
        $owner = Get-Process -Id $listener.OwningProcess -ErrorAction Stop
        if ($listener.LocalAddress -notin @('127.0.0.1', '::1') -or
                -not (Test-TwinbyDesktopAdbOwner -OwnerPath $owner.Path -ExpectedPath $AdbExecutable)) {
            throw 'Port 5038 is already used by another process or a non-local ADB server. It was not stopped.'
        }
    }
}

function Invoke-TwinbyDesktop {
    param(
        [ValidateSet('Inspect', 'StartView')][string]$Action = 'Inspect',
        [string]$ToolRoot, [string]$DockerExecutable,
        [string]$ScrcpyExecutable, [string]$KeyDirectory,
        [ValidateRange(1, 60)][int]$MaxFps = 15
    )
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        throw 'Run this helper in Windows PowerShell.'
    }
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    if (-not $ToolRoot) { $ToolRoot = Join-Path $env:LOCALAPPDATA 'AutoLiker\Twinby' }
    $ToolRoot = [IO.Path]::GetFullPath($ToolRoot)
    if ($ToolRoot -notmatch '^[A-Za-z]:[\\/]') {
        throw 'ToolRoot must be a local Windows directory.'
    }
    if (-not $KeyDirectory) { $KeyDirectory = Join-Path $ToolRoot 'adb-keys' }
    $KeyDirectory = [IO.Path]::GetFullPath($KeyDirectory)
    if ($KeyDirectory -notmatch '^[A-Za-z]:[\\/]') {
        throw 'The dedicated ADB keys must be in a local Windows directory.'
    }
    $plan = Get-TwinbyDesktopViewPlan -MaxFps $MaxFps
    $dockerCommand = Get-Command docker.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    $commandPath = $null
    if ($dockerCommand) { $commandPath = $dockerCommand.Source }
    $docker = Find-TwinbyDesktopExecutable -ExplicitPath $DockerExecutable -Description 'Docker' `
        -Candidates @(Get-TwinbyDesktopDockerCandidates -LocalAppData $env:LOCALAPPDATA `
            -ProgramFiles $env:ProgramFiles -CommandPath $commandPath)
    $scrcpy = Find-TwinbyDesktopExecutable -ExplicitPath $ScrcpyExecutable -Description 'scrcpy' `
        -Candidates @((Join-Path $ToolRoot 'scrcpy\scrcpy-win64-v5.0.1\scrcpy.exe'))
    $adb = $null
    if ($scrcpy) {
        $adb = Find-TwinbyDesktopExecutable -Description 'ADB' `
            -Candidates @((Join-Path (Split-Path $scrcpy -Parent) 'adb.exe'))
    }
    $keyFile = Join-Path $KeyDirectory 'adbkey'
    $publicKeyFile = Join-Path $KeyDirectory 'adbkey.pub'
    $hasKeys = (Test-Path -LiteralPath $keyFile -PathType Leaf) -and
        (Test-Path -LiteralPath $publicKeyFile -PathType Leaf)
    $container = $null
    $containerIssue = $null
    if ($docker) {
        try {
            $raw = Invoke-TwinbyDesktopCapture $docker @('--context', $plan.DockerContext,
                'inspect', '--type', 'container', $plan.ContainerName)
            $containers = @($raw | ConvertFrom-Json)
            if ($containers.Count -ne 1) { throw 'Expected exactly one Twinby Android container.' }
            $container = $containers[0]
            Assert-TwinbyDesktopContainer $container
        } catch { $containerIssue = $_.Exception.Message }
    } else { $containerIssue = 'Docker Desktop CLI was not found.' }
    if ($Action -eq 'Inspect') {
        $health = $null
        if ($container -and $container.State.PSObject.Properties['Health']) {
            $health = $container.State.Health.Status
        }
        [pscustomobject]@{
            Docker = $docker; Context = $plan.DockerContext; Container = $plan.ContainerName
            AndroidHealth = $health; DeviceIssue = $containerIssue
            Scrcpy = $scrcpy; Adb = $adb; KeyDirectory = $KeyDirectory
            HasDedicatedKeys = $hasKeys; Serial = $plan.Serial; AdbServerPort = $plan.AdbServerPort
            ScrcpyArguments = $plan.ScrcpyArguments
        } | ConvertTo-Json -Depth 5
        return
    }
    if ($containerIssue) { throw $containerIssue }
    if (-not $scrcpy -or -not $adb) {
        throw 'Extract the official scrcpy Windows zip into ToolRoot\scrcpy\scrcpy-win64-v5.0.1, or pass -ScrcpyExecutable with its adjacent adb.exe.'
    }
    if (-not $hasKeys) {
        throw 'The dedicated ADB key pair is missing. Restore the Twinby ADB keys; global Windows keys were not used.'
    }
    Assert-TwinbyDesktopAdbPort $adb
    $environment = Get-TwinbyDesktopAdbEnvironment $KeyDirectory
    $environment['ADB'] = $adb
    $previousEnvironment = @{}
    foreach ($name in $environment.Keys) {
        $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    try {
        foreach ($name in $environment.Keys) {
            [Environment]::SetEnvironmentVariable($name, $environment[$name], 'Process')
        }
        $derivedPublic = ((Invoke-TwinbyDesktopCapture $adb @('pubkey', $keyFile)) -split '\s+')[0]
        $expectedPublic = ((Get-Content -LiteralPath $publicKeyFile -Raw).Trim() -split '\s+')[0]
        if (-not $derivedPublic -or $derivedPublic -ne $expectedPublic) {
            throw 'The dedicated ADB key pair does not match; existing keys were preserved.'
        }
        [void](Invoke-TwinbyDesktopCapture $adb @($plan.AdbArguments + @('start-server')))
        [void](Invoke-TwinbyDesktopCapture $adb @($plan.AdbArguments + @('connect', $plan.Serial)))
        $state = Invoke-TwinbyDesktopCapture $adb @($plan.AdbArguments + @('-s', $plan.Serial, 'get-state'))
        if ($state -ne 'device') {
            throw 'ADB authorization is pending. Confirm the RSA prompt in Android, then run StartView again.'
        }
        $previousPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            & $scrcpy @($plan.ScrcpyArguments)
            $nativeExit = $LASTEXITCODE
        } finally { $ErrorActionPreference = $previousPreference }
        if ($nativeExit -ne 0) { throw "scrcpy exited with code $nativeExit." }
    } finally {
        foreach ($name in $previousEnvironment.Keys) {
            [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], 'Process')
        }
    }
}

# Dot-sourcing exposes functions without connecting or opening a window.
if ($MyInvocation.InvocationName -ne '.') {
    Invoke-TwinbyDesktop -Action $Action -ToolRoot $ToolRoot -DockerExecutable $DockerExecutable `
        -ScrcpyExecutable $ScrcpyExecutable -KeyDirectory $KeyDirectory -MaxFps $MaxFps
}
