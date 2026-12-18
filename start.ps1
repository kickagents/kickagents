# kickagents on Windows: start, stop and check the bot (start.sh does this on macOS/Linux).
#
#   .\start.ps1 start      start in the background (also runs at every login after install.ps1)
#   .\start.ps1 stop       stop the bot and everything its agents started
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
$PyFile = Join-Path $Root ".python-path"

function Get-Python {
    if (Test-Path -LiteralPath $PyFile) {
        $p = (Get-Content -LiteralPath $PyFile -Raw).Trim()
        if ($p -and (Test-Path -LiteralPath $p)) { return $p }
    }
    throw "Python not found. Run .\install.ps1 first."
}

function Get-Pythonw {
    $py = Get-Python
    $w = Join-Path (Split-Path -Parent $py) "pythonw.exe"
    if (Test-Path -LiteralPath $w) { return $w }
    return $py
}

function Get-SupervisorPid {
    if (-not (Test-Path -LiteralPath $PidFile)) { return $null }
    $id = (Get-Content -LiteralPath $PidFile -Raw).Trim()
    if (-not $id) { return $null }
    $proc = Get-Process -Id ([int]$id) -ErrorAction SilentlyContinue
    if ($proc) { return [int]$id }
    return $null
}

function Start-Bot {
    if (Get-SupervisorPid) { Write-Host "  kickagents is already running."; return }
    $w = Get-Pythonw
    Start-Process -FilePath $w -ArgumentList @("`"$Root\bin\supervise.py`"") -WorkingDirectory $Root -WindowStyle Hidden
    Start-Sleep -Seconds 2
    if (Get-SupervisorPid) { Write-Host "  kickagents is running in the background (logs: $Logs)." }
    else { Write-Host "  kickagents did not start. See $Logs\bot.err.log"; exit 1 }
}

function Stop-Bot {
    $id = Get-SupervisorPid
    if (-not $id) { Write-Host "  kickagents is not running."; return }
    # /T: the bot, its agents and every command they started
    & taskkill.exe /PID $id /T /F | Out-Null
    Remove-Item -LiteralPath $PidFile -ErrorAction SilentlyContinue
    Write-Host "  kickagents stopped."
}

switch ($Command.ToLower()) {
    "start"    { Start-Bot }
    "stop"     { Stop-Bot }
    "restart"  { Stop-Bot; Start-Sleep -Seconds 1; Start-Bot }
    "status"   {
        $id = Get-SupervisorPid
        if ($id) { Write-Host "  kickagents is running (pid $id). Logs: $Logs" }
        else { Write-Host "  kickagents is not running. Start it: .\start.ps1 start" }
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
        & $py "$Root\bin\supervise.py" --once --console
    }
    "uninstall" {
        Stop-Bot
        $task = if ($env:KICKAGENTS_TASK_NAME) { $env:KICKAGENTS_TASK_NAME } else { "kickagents" }
        Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "  Removed the login task. Delete $Root to remove kickagents completely."
    }
    default    { Get-Content -LiteralPath $PSCommandPath -TotalCount 9 | Select-Object -Skip 1; exit 2 }
}
