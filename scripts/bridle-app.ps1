[CmdletBinding()]
param(
    [string]$Workspace = "",
    [switch]$ValidateOnly,
    [switch]$NoBrowser,
    [switch]$ExitAfterReady,
    [int]$BackendPort = 8900,
    [int]$FrontendPort = 5173,
    [int]$StartupTimeoutSeconds = 120
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Repair-DuplicateProcessPath {
    $entries = @(& $env:ComSpec /d /c set 2>$null | ForEach-Object {
        $separator = $_.IndexOf("=")
        if ($separator -gt 0) {
            [pscustomobject]@{
                Name = $_.Substring(0, $separator)
                Value = $_.Substring($separator + 1)
            }
        }
    })
    $pathEntries = @($entries | Where-Object { $_.Name -ieq "PATH" })
    $variantNames = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($entry in $pathEntries) {
        $null = $variantNames.Add($entry.Name)
    }
    if ($variantNames.Count -le 1) {
        return $false
    }

    $seenSegments = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::OrdinalIgnoreCase
    )
    $mergedSegments = [System.Collections.Generic.List[string]]::new()
    foreach ($entry in $pathEntries | Sort-Object -Property @{
        Expression = { $_.Value.Length }
        Descending = $true
    }) {
        foreach ($segment in $entry.Value -split ";") {
            $normalized = $segment.Trim()
            if ($normalized -and $seenSegments.Add($normalized)) {
                $mergedSegments.Add($normalized)
            }
        }
    }
    foreach ($entry in $pathEntries) {
        [Environment]::SetEnvironmentVariable(
            $entry.Name,
            $null,
            [EnvironmentVariableTarget]::Process
        )
    }
    [Environment]::SetEnvironmentVariable(
        "Path",
        ($mergedSegments -join ";"),
        [EnvironmentVariableTarget]::Process
    )
    try {
        Get-ChildItem Env: -ErrorAction Stop | Out-Null
    } catch {
        throw "duplicate_path_environment_repair_failed"
    }
    return $true
}

$pathEnvironmentRepaired = Repair-DuplicateProcessPath
$env:PYTHONIOENCODING = "utf-8"
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($Workspace)) {
    $workspacePath = $projectRoot
} else {
    $workspacePath = (Resolve-Path -LiteralPath $Workspace).Path
}

$frontendDir = Join-Path $projectRoot "frontend"
$bridleExe = Join-Path $projectRoot ".venv\Scripts\bridle.exe"
$logRoot = Join-Path $projectRoot ".ai-dev-runtime\startup"
$backendUrl = "http://127.0.0.1:$BackendPort/api/v1/health"
$appUrl = "http://127.0.0.1:$FrontendPort/"
$npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue | Select-Object -First 1
$npmPath = if ($null -ne $npmCommand) { $npmCommand.Source } else { $null }

$backendArgv = @(
    $bridleExe,
    "serve",
    "--workspace",
    $workspacePath,
    "--host",
    "127.0.0.1",
    "--port",
    $BackendPort.ToString(),
    "--no-reload"
)
$frontendArgv = @(
    $npmPath,
    "run",
    "dev",
    "--",
    "--host",
    "127.0.0.1",
    "--port",
    $FrontendPort.ToString(),
    "--strictPort"
)

function Get-ActiveProjectLauncherSession {
    if (-not (Test-Path -LiteralPath $logRoot -PathType Container)) {
        return $null
    }

    foreach ($directory in Get-ChildItem -LiteralPath $logRoot -Directory -ErrorAction SilentlyContinue) {
        $candidateState = Join-Path $directory.FullName "state.json"
        if (-not (Test-Path -LiteralPath $candidateState -PathType Leaf)) {
            continue
        }
        try {
            $state = Get-Content -LiteralPath $candidateState -Raw -Encoding utf8 |
                ConvertFrom-Json
            $propertyNames = @($state.PSObject.Properties.Name)
            if (
                -not ($propertyNames -contains "project_root") -or
                -not ($propertyNames -contains "launcher_pid") -or
                -not ($propertyNames -contains "status") -or
                $state.status -eq "stopped"
            ) {
                continue
            }
            $candidateProjectRoot = [System.IO.Path]::GetFullPath([string]$state.project_root)
            if (-not $candidateProjectRoot.Equals($projectRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
                continue
            }
            $launcherPid = [int]$state.launcher_pid
            if ($launcherPid -le 0) {
                continue
            }
            $launcherProcess = Get-Process -Id $launcherPid -ErrorAction SilentlyContinue
            if ($null -ne $launcherProcess) {
                return [pscustomobject]@{
                    Directory = $directory
                    State = $state
                    LauncherPid = $launcherPid
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

function Write-DuplicateLaunchLog {
    param([pscustomobject]$ActiveSession)

    try {
        $activeLog = Join-Path $ActiveSession.Directory.FullName "launcher.jsonl"
        $activeSessionId = if ($ActiveSession.State.PSObject.Properties.Name -contains "session_id") {
            [string]$ActiveSession.State.session_id
        } else {
            $ActiveSession.Directory.Name
        }
        [ordered]@{
            timestamp = [DateTime]::UtcNow.ToString("o")
            level = "warn"
            session_id = $activeSessionId
            launcher_pid = $ActiveSession.LauncherPid
            event = "duplicate_launch_blocked"
            detail = [ordered]@{
                attempted_launcher_pid = $PID
                project_root = $projectRoot
                workspace = $workspacePath
            }
        } | ConvertTo-Json -Depth 5 -Compress |
            Add-Content -LiteralPath $activeLog -Encoding utf8
    } catch {
        [Console]::Error.WriteLine("duplicate_launch_log_failed error_type=$($_.Exception.GetType().Name)")
    }
}

function Resolve-AppBrowser {
    foreach ($name in @("chrome.exe", "msedge.exe")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $command -and (Test-Path -LiteralPath $command.Source)) {
            return $command.Source
        }
    }

    $candidates = @()
    if ($env:ProgramFiles) {
        $candidates += Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"
        $candidates += Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe"
    }
    $programFilesX86 = [Environment]::GetFolderPath("ProgramFilesX86")
    if ($programFilesX86) {
        $candidates += Join-Path $programFilesX86 "Google\Chrome\Application\chrome.exe"
        $candidates += Join-Path $programFilesX86 "Microsoft\Edge\Application\msedge.exe"
    }
    foreach ($candidate in $candidates | Select-Object -Unique) {
        if (Test-Path -LiteralPath $candidate) {
            return $candidate
        }
    }
    return $null
}

function Test-LocalPortAvailable {
    param([int]$Port)

    $listener = [System.Net.Sockets.TcpListener]::new(
        [System.Net.IPAddress]::Loopback,
        $Port
    )
    try {
        $listener.Server.ExclusiveAddressUse = $true
        $listener.Start()
        return $true
    } catch [System.Net.Sockets.SocketException] {
        return $false
    } finally {
        try { $listener.Stop() } catch {}
    }
}

function Get-PortOwnerSummary {
    param([int]$Port)

    try {
        $connection = Get-NetTCPConnection `
            -LocalPort $Port `
            -State Listen `
            -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($null -eq $connection) {
            return "owner=unknown"
        }
        $owner = Get-Process -Id $connection.OwningProcess -ErrorAction SilentlyContinue
        $name = if ($null -ne $owner) { $owner.ProcessName } else { "unknown" }
        return "owner_pid=$($connection.OwningProcess) owner_name=$name"
    } catch {
        return "owner=unknown"
    }
}

function Assert-LauncherPrerequisites {
    param([string]$BrowserPath)

    if (-not (Test-Path -LiteralPath $workspacePath -PathType Container)) {
        throw "workspace_missing path=$workspacePath"
    }
    if (-not (Test-Path -LiteralPath $bridleExe -PathType Leaf)) {
        throw "backend_cli_missing path=$bridleExe"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $frontendDir "package.json") -PathType Leaf)) {
        throw "frontend_project_missing path=$frontendDir"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $frontendDir "node_modules\.bin\vite.cmd") -PathType Leaf)) {
        throw "frontend_dependencies_missing run=npm_ci"
    }
    if ([string]::IsNullOrWhiteSpace($npmPath)) {
        throw "npm_missing"
    }
    if (-not $NoBrowser -and -not $ExitAfterReady -and [string]::IsNullOrWhiteSpace($BrowserPath)) {
        throw "app_browser_missing expected=chrome_or_edge"
    }
    if (-not (Test-LocalPortAvailable -Port $BackendPort)) {
        $owner = Get-PortOwnerSummary -Port $BackendPort
        throw "backend_port_in_use port=$BackendPort $owner"
    }
    if (-not (Test-LocalPortAvailable -Port $FrontendPort)) {
        $owner = Get-PortOwnerSummary -Port $FrontendPort
        throw "frontend_port_in_use port=$FrontendPort $owner"
    }
}

$browserPath = if ($NoBrowser -or $ExitAfterReady) {
    $null
} else {
    Resolve-AppBrowser
}

$activeLauncherSession = Get-ActiveProjectLauncherSession
if ($null -ne $activeLauncherSession) {
    Write-DuplicateLaunchLog -ActiveSession $activeLauncherSession
    [Console]::Error.WriteLine((
        [ordered]@{
            schema_version = 1
            status = "invalid"
            starts_processes = $false
            error_code = "duplicate_launch_blocked"
            detail = "duplicate_launch_blocked active_launcher_pid=$($activeLauncherSession.LauncherPid)"
        } | ConvertTo-Json -Compress
    ))
    exit 1
}

if ($ValidateOnly) {
    try {
        Assert-LauncherPrerequisites -BrowserPath $browserPath
        [ordered]@{
            schema_version = 1
            status = "validated"
            starts_processes = $false
            project_root = $projectRoot
            workspace = $workspacePath
            log_root = $logRoot
            backend_working_directory = $projectRoot
            frontend_working_directory = $frontendDir
            backend_health_url = $backendUrl
            frontend_url = $appUrl
            backend_argv = $backendArgv
            frontend_argv = $frontendArgv
            browser = $browserPath
            path_environment_repaired = $pathEnvironmentRepaired
        } | ConvertTo-Json -Depth 5
        exit 0
    } catch {
        [Console]::Error.WriteLine((
            [ordered]@{
                schema_version = 1
                status = "invalid"
                starts_processes = $false
                error_code = ($_.Exception.Message -split " ", 2)[0]
                detail = $_.Exception.Message
            } | ConvertTo-Json -Compress
        ))
        exit 1
    }
}

$sessionId = "{0}-{1}-{2}" -f (
    [DateTime]::Now.ToString("yyyyMMdd-HHmmss")
), $PID, ([Guid]::NewGuid().ToString("N").Substring(0, 8))
$sessionDir = Join-Path $logRoot $sessionId
$launcherLog = Join-Path $sessionDir "launcher.jsonl"
$backendOut = Join-Path $sessionDir "backend.out.log"
$backendErr = Join-Path $sessionDir "backend.err.log"
$frontendOut = Join-Path $sessionDir "frontend.out.log"
$frontendErr = Join-Path $sessionDir "frontend.err.log"
$stateFile = Join-Path $sessionDir "state.json"
$browserProfile = Join-Path $sessionDir "browser-profile"

New-Item -ItemType Directory -Path $sessionDir -Force | Out-Null

function Write-LauncherLog {
    param(
        [string]$Level,
        [string]$EventName,
        [hashtable]$Detail = @{}
    )

    $record = [ordered]@{
        timestamp = [DateTime]::UtcNow.ToString("o")
        level = $Level
        session_id = $sessionId
        launcher_pid = $PID
        event = $EventName
        detail = $Detail
    }
    $record | ConvertTo-Json -Depth 5 -Compress |
        Add-Content -LiteralPath $launcherLog -Encoding utf8
    Write-Host ("[{0}] {1}" -f $Level.ToUpperInvariant(), $EventName)
}

function Remove-OldCompletedSessions {
    $completed = @()
    foreach ($directory in Get-ChildItem -LiteralPath $logRoot -Directory -ErrorAction SilentlyContinue) {
        $candidateState = Join-Path $directory.FullName "state.json"
        if (-not (Test-Path -LiteralPath $candidateState -PathType Leaf)) {
            continue
        }
        try {
            $state = Get-Content -LiteralPath $candidateState -Raw -Encoding utf8 |
                ConvertFrom-Json
            if ($state.status -eq "stopped") {
                $completed += $directory
            }
        } catch {}
    }
    $completed |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 10 |
        ForEach-Object {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }
}

function ConvertTo-ProcessArgument {
    param([string]$Value)

    if ($Value -notmatch '[\s"]') {
        return $Value
    }
    return '"{0}"' -f $Value.Replace('"', '\"')
}

function Test-HttpReady {
    param([string]$Url)

    $response = $null
    try {
        $request = [System.Net.HttpWebRequest]::Create($Url)
        $request.Method = "GET"
        $request.Proxy = $null
        $request.Timeout = 1000
        $request.ReadWriteTimeout = 1000
        $response = [System.Net.HttpWebResponse]$request.GetResponse()
        $status = [int]$response.StatusCode
        return $status -ge 200 -and $status -lt 400
    } catch {
        return $false
    } finally {
        if ($null -ne $response) {
            $response.Close()
        }
    }
}

function Get-OwnedProcessExitCode {
    param([System.Diagnostics.Process]$OwnedProcess)

    try {
        $OwnedProcess.WaitForExit()
        $OwnedProcess.Refresh()
        $value = $OwnedProcess.ExitCode
        if ($null -eq $value) {
            return "unknown"
        }
        return $value.ToString()
    } catch {
        return "unknown"
    }
}

function Wait-HttpReady {
    param(
        [string]$Url,
        [DateTime]$Deadline,
        [System.Diagnostics.Process[]]$OwnedProcesses,
        [string]$ErrorPrefix
    )

    while ([DateTime]::UtcNow -lt $Deadline) {
        foreach ($owned in $OwnedProcesses) {
            if ($null -eq $owned) { continue }
            $owned.Refresh()
            if ($owned.HasExited) {
                $ownedExitCode = Get-OwnedProcessExitCode -OwnedProcess $owned
                throw "${ErrorPrefix}_process_exited exit_code=$ownedExitCode"
            }
        }
        if (Test-HttpReady -Url $Url) {
            return
        }
        Start-Sleep -Milliseconds 250
    }
    throw "${ErrorPrefix}_startup_timeout url=$Url"
}

function Stop-OwnedProcessTree {
    param(
        [System.Diagnostics.Process]$OwnedProcess,
        [string]$Name
    )

    if ($null -eq $OwnedProcess) { return }
    try {
        $OwnedProcess.Refresh()
        if ($OwnedProcess.HasExited) {
            Write-LauncherLog -Level "info" -EventName "cleanup_already_stopped" -Detail @{
                process = $Name
                pid = $OwnedProcess.Id
            }
            return
        }
        $taskkill = Join-Path $env:SystemRoot "System32\taskkill.exe"
        $output = @(& $taskkill /PID $OwnedProcess.Id /T /F 2>&1)
        $exitCode = $LASTEXITCODE
        Write-LauncherLog -Level $(if ($exitCode -eq 0) { "info" } else { "warn" }) `
            -EventName "cleanup_process_tree" `
            -Detail @{
                process = $Name
                pid = $OwnedProcess.Id
                exit_code = $exitCode
                output = ($output -join " ")
            }
    } catch {
        Write-LauncherLog -Level "warn" -EventName "cleanup_process_tree_failed" -Detail @{
            process = $Name
            pid = $OwnedProcess.Id
            error_type = $_.Exception.GetType().Name
            error_message = $_.Exception.Message
        }
    }
}

$backendProcess = $null
$frontendProcess = $null
$browserProcess = $null
$exitCode = 0
$failureCode = $null
$startedAt = [DateTime]::UtcNow.ToString("o")

function Write-SessionState {
    param([string]$Status)

    [ordered]@{
        schema_version = 1
        session_id = $sessionId
        status = $Status
        project_root = $projectRoot
        workspace = $workspacePath
        launcher_pid = $PID
        backend_pid = if ($null -ne $backendProcess) { $backendProcess.Id } else { $null }
        frontend_pid = if ($null -ne $frontendProcess) { $frontendProcess.Id } else { $null }
        browser_pid = if ($null -ne $browserProcess) { $browserProcess.Id } else { $null }
        backend_port = $BackendPort
        frontend_port = $FrontendPort
        started_at = $startedAt
        updated_at = [DateTime]::UtcNow.ToString("o")
        failure_code = $failureCode
    } | ConvertTo-Json -Depth 4 |
        Set-Content -LiteralPath $stateFile -Encoding utf8
}

try {
    Remove-OldCompletedSessions
    Write-LauncherLog -Level "info" -EventName "launcher_start" -Detail @{
        project_root = $projectRoot
        workspace = $workspacePath
        log_dir = $sessionDir
    }
    Assert-LauncherPrerequisites -BrowserPath $browserPath
    Write-LauncherLog -Level "info" -EventName "preflight_passed" -Detail @{
        backend_port = $BackendPort
        frontend_port = $FrontendPort
        browser = $browserPath
        path_environment_repaired = $pathEnvironmentRepaired
    }

    $backendArgumentLine = (($backendArgv | Select-Object -Skip 1 | ForEach-Object {
        ConvertTo-ProcessArgument -Value $_
    }) -join " ")
    $backendProcess = Start-Process `
        -FilePath $bridleExe `
        -ArgumentList $backendArgumentLine `
        -WorkingDirectory $projectRoot `
        -WindowStyle Hidden `
        -PassThru `
        -RedirectStandardOutput $backendOut `
        -RedirectStandardError $backendErr
    Write-SessionState -Status "starting_backend"
    Write-LauncherLog -Level "info" -EventName "backend_started" -Detail @{
        pid = $backendProcess.Id
        health_url = $backendUrl
    }

    $deadline = [DateTime]::UtcNow.AddSeconds($StartupTimeoutSeconds)
    Wait-HttpReady `
        -Url $backendUrl `
        -Deadline $deadline `
        -OwnedProcesses @($backendProcess) `
        -ErrorPrefix "backend"
    Write-LauncherLog -Level "info" -EventName "backend_ready" -Detail @{
        pid = $backendProcess.Id
    }

    $frontendCommandLine = '""{0}" run dev -- --host 127.0.0.1 --port {1} --strictPort"' -f (
        $npmPath,
        $FrontendPort
    )
    $frontendProcess = Start-Process `
        -FilePath $env:ComSpec `
        -ArgumentList ("/d /s /c {0}" -f $frontendCommandLine) `
        -WorkingDirectory $frontendDir `
        -WindowStyle Hidden `
        -PassThru `
        -RedirectStandardOutput $frontendOut `
        -RedirectStandardError $frontendErr
    Write-SessionState -Status "starting_frontend"
    Write-LauncherLog -Level "info" -EventName "frontend_started" -Detail @{
        pid = $frontendProcess.Id
        url = $appUrl
    }

    Wait-HttpReady `
        -Url $appUrl `
        -Deadline $deadline `
        -OwnedProcesses @($backendProcess, $frontendProcess) `
        -ErrorPrefix "frontend"
    Write-SessionState -Status "ready"
    Write-LauncherLog -Level "info" -EventName "application_ready" -Detail @{
        backend_pid = $backendProcess.Id
        frontend_pid = $frontendProcess.Id
        url = $appUrl
    }

    if ($ExitAfterReady) {
        Write-LauncherLog -Level "info" -EventName "exit_after_ready"
    } elseif ($NoBrowser) {
        Write-Host "Bridle is ready: $appUrl"
        Write-Host "Press Ctrl+C to stop this launch."
        while ($true) {
            $backendProcess.Refresh()
            $frontendProcess.Refresh()
            if ($backendProcess.HasExited) {
                $backendExitCode = Get-OwnedProcessExitCode -OwnedProcess $backendProcess
                throw "backend_process_exited exit_code=$backendExitCode"
            }
            if ($frontendProcess.HasExited) {
                $frontendExitCode = Get-OwnedProcessExitCode -OwnedProcess $frontendProcess
                throw "frontend_process_exited exit_code=$frontendExitCode"
            }
            Start-Sleep -Seconds 1
        }
    } else {
        New-Item -ItemType Directory -Path $browserProfile -Force | Out-Null
        $browserArguments = @(
            "--app=$appUrl",
            ('--user-data-dir="{0}"' -f $browserProfile),
            "--no-first-run",
            "--disable-background-mode"
        ) -join " "
        $browserProcess = Start-Process `
            -FilePath $browserPath `
            -ArgumentList $browserArguments `
            -PassThru
        Write-SessionState -Status "running"
        Write-LauncherLog -Level "info" -EventName "browser_started" -Detail @{
            pid = $browserProcess.Id
            executable = $browserPath
        }
        $browserProcess.WaitForExit()
        Write-LauncherLog -Level "info" -EventName "browser_closed"
    }
} catch {
    $exitCode = 1
    $failureCode = ($_.Exception.Message -split " ", 2)[0]
    Write-LauncherLog -Level "error" -EventName "launcher_failed" -Detail @{
        error_code = $failureCode
        error_type = $_.Exception.GetType().Name
        backend_error_log = $backendErr
        frontend_error_log = $frontendErr
        error_message = $_.Exception.Message
    }
    Write-Host "Bridle startup failed [$failureCode]" -ForegroundColor Red
    Write-Host "Logs: $sessionDir"
} finally {
    Write-LauncherLog -Level "info" -EventName "cleanup_started"
    Stop-OwnedProcessTree -OwnedProcess $browserProcess -Name "browser"
    Stop-OwnedProcessTree -OwnedProcess $frontendProcess -Name "frontend"
    Stop-OwnedProcessTree -OwnedProcess $backendProcess -Name "backend"
    Write-SessionState -Status "stopped"
    Write-LauncherLog -Level "info" -EventName "launcher_exit" -Detail @{
        exit_code = $exitCode
        failure_code = $failureCode
    }
}

exit $exitCode
