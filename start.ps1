# kickagents on Windows: start, stop and check the bot (start.sh does this on macOS/Linux).
#
#   .\start.ps1 start      start in the background (also runs at every login after install.ps1)
#   .\start.ps1 stop       stop the bot (until start); running agents may still finish
#   .\start.ps1 restart    stop, then start
#   .\start.ps1 status     running or not, and where the logs are
#   .\start.ps1 logs       show the last lines of the logs
#   .\start.ps1 terminal   run in this window (Ctrl+C stops it)
#   .\start.ps1 uninstall  stop it and remove the login task (files and settings stay)
param([string]$Command = "status")
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$Root = $PSScriptRoot
$Logs = Join-Path $Root "logs"
$PidFile = Join-Path $Logs "supervisor.pid"
$StopFile = Join-Path $Logs "stopped"    # supervise.py exits at once while this exists
$CrashFile = Join-Path $Logs "crash-state.json"   # agentbot/crashguard.py: crashes and its stops
$PyFile = Join-Path $Root ".python-path"
$Supervisor = Join-Path $Root "bin\supervise.py"
$TaskName = if ($env:KICKAGENTS_TASK_NAME) { $env:KICKAGENTS_TASK_NAME } else { "kickagents" }
# What to type in any new PowerShell window: ".\start.ps1" needs this folder and an
# execution policy that allows scripts (Windows clients default to Restricted).
$StartCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$Root\start.ps1`""

function Get-Python {
    if (Test-Path -LiteralPath $PyFile) {
        $p = (Get-Content -LiteralPath $PyFile -Raw).Trim()
        if ($p -and (Test-Path -LiteralPath $p)) { return $p }
    }
    throw "Python not found. Run the installer first: powershell -NoProfile -ExecutionPolicy Bypass -File `"$Root\install.ps1`""
}

function Get-Pythonw {
    $py = Get-Python
    $w = Join-Path (Split-Path -Parent $py) "pythonw.exe"
    if (Test-Path -LiteralPath $w) { return $w }
    return $py
}

# The pid in supervisor.pid counts only while that process is still this folder's
# supervisor: after a crash or a reboot Windows may give the number to any other program,
# and `stop` must never end someone else's process tree.
function Test-OurSupervisor([int]$id) {
    try {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction Stop
    } catch { return $false }
    if (-not $p -or -not $p.CommandLine) { return $false }
    return $p.CommandLine.ToLowerInvariant().Contains($Supervisor.ToLowerInvariant())
}

function Get-SupervisorPid {
    if (-not (Test-Path -LiteralPath $PidFile)) { return $null }
    $id = (Get-Content -LiteralPath $PidFile -Raw).Trim()
    $n = 0
    if (-not $id -or -not [int]::TryParse($id, [ref]$n)) { return $null }
    if (-not (Get-Process -Id $n -ErrorAction SilentlyContinue)) { return $null }
    if (Test-OurSupervisor $n) { return $n }
    return $null
}

function Get-LoginTask {
    return Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}

function Wait-Supervisor([int]$Seconds) {
    for ($i = 0; $i -lt $Seconds; $i++) {
        Start-Sleep -Seconds 1
        $id = Get-SupervisorPid
        if ($id) { return $id }
    }
    return $null
}

function Start-Bot {
    Remove-Item -LiteralPath $StopFile -ErrorAction SilentlyContinue
    # started by hand: forget earlier crashes and crashguard's stops (a wrong setting, a
    # rejected token, another copy, 8 crashes in a row)
    Remove-Item -LiteralPath $CrashFile -ErrorAction SilentlyContinue
    if (Get-SupervisorPid) { Write-Host "  kickagents is already running."; return }
    # Through the login task when there is one: it runs in the user's own session, so the
    # bot keeps running after this window (or an SSH session) closes. Without a desktop
    # login the task cannot run; then start it from here.
    $task = Get-LoginTask
    if ($task) {
        try { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop } catch { }
        if (Wait-Supervisor 5) { Write-Host "  kickagents is running in the background (logs: $Logs)."; return }
    }
    $w = Get-Pythonw
    Start-Process -FilePath $w -ArgumentList @("`"$Supervisor`"") -WorkingDirectory $Root -WindowStyle Hidden
    if (Wait-Supervisor 3) {
        Write-Host "  kickagents is running in the background (logs: $Logs)."
        if ($env:SSH_CONNECTION) { Write-Host "  Started from SSH without a desktop login: it stops when this SSH session closes." }
    }
    else { Write-Host "  kickagents did not start. See $Logs\bot.err.log"; exit 1 }
}

# The bot this supervisor started: python ...\bin\bot.py, and under a venv launcher the
# real python it starts in turn (same command line). Only processes with that command line
# are followed, so the agents the bot started are never in the list.
function Get-BotPids([int]$SupervisorId) {
    $bot = (Join-Path $Root "bin\bot.py").ToLowerInvariant()
    try { $all = @(Get-CimInstance Win32_Process -ErrorAction Stop) } catch { return @() }
    $found = @()
    $parents = @($SupervisorId)
    while ($parents.Count -gt 0) {
        $next = @()
        foreach ($p in $all) {
            if ($parents -contains [int]$p.ParentProcessId -and $p.CommandLine -and
                $p.CommandLine.ToLowerInvariant().Contains($bot) -and
                -not ($found -contains [int]$p.ProcessId)) {
                $found += [int]$p.ProcessId
                $next += [int]$p.ProcessId
            }
        }
        $parents = $next
    }
    return $found
}

function Stop-Bot {
    # first the marker, so the login task (at login, every 5 minutes) leaves it stopped
    New-Item -ItemType Directory -Force -Path $Logs | Out-Null
    Set-Content -LiteralPath $StopFile -Value "stopped by start.ps1 stop; start.ps1 start removes this" -Encoding ASCII
    $id = Get-SupervisorPid
    if (-not $id) { Write-Host "  kickagents is not running (it stays stopped until: $StartCmd start)."; return }
    # Only the supervisor and the bot, never with /T: agents that are still working keep
    # running and may finish, as on macOS and Linux (Stop in Telegram ends a run). The bot
    # is found before the supervisor goes: the parent link is how it is found. Not through
    # Stop-ScheduledTask either: that would end every process the task started.
    $bots = Get-BotPids $id
    # Stop-Process, not taskkill: the bot usually ends with the supervisor (its job), and
    # taskkill of a process that is gone prints an ERROR line (and fails under 2>&1)
    Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
    foreach ($b in $bots) { Stop-Process -Id $b -Force -ErrorAction SilentlyContinue }
    Remove-Item -LiteralPath $PidFile -ErrorAction SilentlyContinue
    Write-Host "  kickagents stopped (it stays stopped until: $StartCmd start)."
    Write-Host "  Agents that were still working keep running and may finish."
}

switch ($Command.ToLower()) {
    "start"    { Start-Bot }
    "stop"     { Stop-Bot }
    "restart"  { Stop-Bot; Start-Sleep -Seconds 1; Start-Bot }
    "status"   {
        $id = Get-SupervisorPid
        if ($id) { Write-Host "  kickagents is running (pid $id). Logs: $Logs"; Write-Host "  Stop it: $StartCmd stop" }
        elseif (Test-Path -LiteralPath $StopFile) { Write-Host "  kickagents is stopped (start.ps1 stop). Start it: $StartCmd start" }
        else {
            # why crashguard keeps it stopped, if it does
            try { & (Get-Python) (Join-Path $Root "bin\crashguard.py") status } catch { }
            Write-Host "  kickagents is not running. Start it: $StartCmd start"
        }
    }
    "logs"     {
        foreach ($f in @("bot.out.log", "bot.err.log")) {
            $path = Join-Path $Logs $f
            if (Test-Path -LiteralPath $path) {
                Write-Host "== $f"
                Get-Content -LiteralPath $path -Tail 30 -Encoding UTF8
            }
        }
    }
    "terminal" {
        $py = Get-Python
        & $py $Supervisor --once --console
    }
    "uninstall" {
        Stop-Bot
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "  Removed the login task. Delete $Root to remove kickagents completely."
    }
    default    {
        Get-Content -LiteralPath $PSCommandPath -TotalCount 9 | Select-Object -Skip 1
        Write-Host "From any PowerShell window: $StartCmd <command>"
        exit 2
    }
}
