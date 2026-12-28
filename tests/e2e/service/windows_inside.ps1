# The service-manager tier on Windows (CORE-E2E-30, 32): the real install.ps1, the real
# scheduled task, a real taskkill /F. Run it INSIDE a fresh Windows VM snapshot (kick-win),
# never on your own machine: it registers a scheduled task. It refuses to run unless
# KICKAGENTS_SERVICE_VM=1. It is run separately from the other tiers (the VM is started
# by hand and stopped right after the run).
#
#   $env:KICKAGENTS_SERVICE_VM = "1"
#   powershell -NoProfile -ExecutionPolicy Bypass -File tests\e2e\service\windows_inside.ps1 install-and-crash
#   (sign out and in again)
#   powershell -NoProfile -ExecutionPolicy Bypass -File tests\e2e\service\windows_inside.ps1 after-login
#   powershell -NoProfile -ExecutionPolicy Bypass -File tests\e2e\service\windows_inside.ps1 uninstall
#
# It installs this checkout into %LOCALAPPDATA%\kickagents-e2e under its own task name, so
# a real install is not touched. The bot talks to the fake Bot API (fake_bot_api.py, in the
# background) and runs a fake claude CLI: no network, no tokens.
param([string]$Phase = "")
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"          # emoji in chat texts and button labels
if ($env:KICKAGENTS_SERVICE_VM -ne "1") {
    Write-Host "refusing to run: this registers a scheduled task. Use a Windows VM and set KICKAGENTS_SERVICE_VM=1"
    exit 2
}
$Src = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path
$Dir = Join-Path $env:LOCALAPPDATA "kickagents-e2e"
$Work = Join-Path $env:LOCALAPPDATA "kickagents-e2e-service"
$FakeBin = Join-Path $Work "bin"
$Task = "kickagents-e2e"
$env:KICKAGENTS_TASK_NAME = $Task
$Owner = 4242
$Api = "http://127.0.0.1:18081"
$Token = "4242:SERVICE-TIER-FAKE-TOKEN"
New-Item -ItemType Directory -Force -Path $Work, $FakeBin | Out-Null

function Say($t) { Write-Host ""; Write-Host "== $t" }
function Ok($t) { Write-Host "  ok: $t" }
function Die($t) { Write-Host "  FAIL: $t"; exit 1 }

function Find-Py {
    foreach ($c in @(@("py.exe", "-3"), @("python.exe"))) {
        $cmd = Get-Command $c[0] -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        $pre = @($c | Select-Object -Skip 1)
        $exe = & $cmd.Source @pre -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $exe) { return ($exe | Select-Object -First 1).Trim() }
    }
    Die "no Python 3 found"
}
$Py = Find-Py

function Ctl([string[]]$CtlArgs) {
    $ErrorActionPreference = "Continue"
    $out = & $Py (Join-Path $Src "tests\e2e\service\fake_bot_api.py") ctl @CtlArgs 2>&1
    $script:CtlExit = $LASTEXITCODE
    return (@($out) -join "`n")
}
function Wait-Until([int]$Seconds, [scriptblock]$Cond) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (& $Cond) { return $true }
        Start-Sleep -Milliseconds 200
    }
    return $false
}
function Helper([string[]]$HelperArgs, [string]$Stdin) {
    $ErrorActionPreference = "Continue"
    if ($PSBoundParameters.ContainsKey("Stdin")) { $out = $Stdin | & $Py (Join-Path $Dir "bin\setup_helper.py") @HelperArgs }
    else { $out = & $Py (Join-Path $Dir "bin\setup_helper.py") @HelperArgs }
    if ($null -eq $out) { return "" }
    return (@($out) -join "`n").Trim()
}
function Bot-Pids {
    $bot = (Join-Path $Dir "bin\bot.py").ToLowerInvariant()
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($bot) -and $_.Name -like "python*" -and
        -not (Get-CimInstance Win32_Process -Filter "ProcessId=$($_.ParentProcessId)" -ErrorAction SilentlyContinue |
              Where-Object { $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($bot) })
    } | ForEach-Object { [int]$_.ProcessId })
}
function Supervisor-Pids {
    $sup = (Join-Path $Dir "bin\supervise.py").ToLowerInvariant()
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($sup) } | ForEach-Object { [int]$_.ProcessId })
}
function One-Bot { (@(Bot-Pids).Count -eq 1) }
function Api-Up { Ctl @("polls") | Out-Null; return ($script:CtlExit -eq 0) }
function Start-Api {
    if (Api-Up) { return }
    Start-Process -FilePath $Py -ArgumentList @("`"$(Join-Path $Src 'tests\e2e\service\fake_bot_api.py')`"", "serve",
        "--state", "`"$(Join-Path $Work 'api-state.json')`"") -WindowStyle Hidden
    if (-not (Wait-Until 20 { Api-Up })) { Die "fake Bot API did not start" }
}
function Task-Answer([string]$Prompt) {
    Ctl @("push", "$Owner", $Prompt) | Out-Null
    $out = Ctl @("wait", "$Owner", "echo: $Prompt", "60")
    if ($script:CtlExit -ne 0) { Die "no answer to '$Prompt': $out" }
}
function Run-Install {
    $env:TG_AGENT_API_BASE = $Api
    $env:KICKAGENTS_NO_BRAND = "1"
    $env:Path = "$FakeBin;$env:Path"
    $log = Join-Path $Work "install.log"
    # KICKAGENTS_TEST_SHELL=pwsh runs the installer in PowerShell 7 (default: Windows PowerShell 5.1)
    $shell = if ($env:KICKAGENTS_TEST_SHELL) { $env:KICKAGENTS_TEST_SHELL } else { "powershell" }
    & $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Dir "install.ps1") *>&1 | Tee-Object -FilePath $log
    if ($LASTEXITCODE -ne 0) { Die "install.ps1 failed (exit $LASTEXITCODE)" }
}

function Phase-InstallAndCrash {
    Say "install with install.ps1 (task $Task)"
    Start-Api
    Copy-Item -LiteralPath (Join-Path $Src "tests\integration\fake_agent.py") -Destination (Join-Path $FakeBin "claude.py") -Force
    Set-Content -LiteralPath (Join-Path $FakeBin "claude.cmd") -Encoding ASCII -Value "@`"$Py`" `"%~dp0claude.py`" %*"
    [Environment]::GetEnvironmentVariable("Path", "User") | Set-Content -LiteralPath (Join-Path $Work "userpath.before") -Encoding UTF8
    # a fresh copy of the code, never the git metadata or a secrets.env
    & robocopy.exe $Src $Dir /E /NFL /NDL /NJH /NJS /NP /XD .git logs /XF secrets.env "*.state.json" | Out-Null
    if ($LASTEXITCODE -ge 8) { Die "copying the code failed" }
    if (-not (Test-Path -LiteralPath (Join-Path $Dir "secrets.env"))) {
        Copy-Item -LiteralPath (Join-Path $Dir "templates\secrets.env.example") -Destination (Join-Path $Dir "secrets.env")
        Helper @("set", "TG_BOT_TOKEN") $Token | Out-Null
        Helper @("set", "TG_AGENT_API_BASE") $Api | Out-Null
        Helper @("set", "TG_AGENT_CLAUDE_BIN") (Join-Path $FakeBin "claude.py") | Out-Null
        Helper @("set", "FAKE_AGENT_LOG") (Join-Path $Work "agent-calls.jsonl") | Out-Null
        # its own audit log and chat state: not the shared ~\.telegram-agent-bot-audit.log of a
        # real install, whose saved update id would make this run skip the fake API's updates
        Helper @("set", "TG_AGENT_LOG") (Join-Path $Work "audit.log") | Out-Null
    }
    Run-Install
    if (-not (Get-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue)) { Die "no scheduled task" }
    if (-not (Wait-Until 30 { One-Bot })) { Die "expected one bot: $(Bot-Pids)" }
    $code = Helper @("get", "TG_AGENT_SETUP_CODE")
    Ctl @("push", "$Owner", "/start $code") | Out-Null
    Ctl @("wait", "$Owner", "Paired", "30") | Out-Null; if ($script:CtlExit -ne 0) { Die "pairing failed" }
    Ctl @("click", "$Owner", "wz:agent:claude") | Out-Null
    Ctl @("wait", "$Owner", "2/4", "30") | Out-Null
    $proj = Join-Path $Work "proj"; New-Item -ItemType Directory -Force -Path $proj | Out-Null
    Ctl @("push", "$Owner", $proj) | Out-Null
    $ticked = "$([char]0x2611)$([char]0xFE0F) proj "      # the ticked project button (ASCII-only file)
    Ctl @("button", "$Owner", $ticked) | Out-Null; if ($script:CtlExit -ne 0) { Die "project not selected" }
    Ctl @("click", "$Owner", "wz:done") | Out-Null; Ctl @("wait", "$Owner", "3/4", "30") | Out-Null
    Ctl @("click", "$Owner", "wz:perm:ask") | Out-Null; Ctl @("wait", "$Owner", "4/4", "30") | Out-Null
    Ctl @("click", "$Owner", "wz:nav:off") | Out-Null
    Ctl @("wait", "$Owner", "Setup done", "30") | Out-Null; if ($script:CtlExit -ne 0) { Die "wizard" }
    Task-Answer "win-first-task"
    Ok "installed, paired, answered"

    Say "taskkill /F of the bot: the supervisor starts a new one"
    $old = @(Bot-Pids)[0]
    & taskkill.exe /PID $old /F | Out-Null
    # crashguard's first pause is 10 s; a VM that just booted starts Python slowly
    if (-not (Wait-Until 60 { $p = @(Bot-Pids); $p.Count -eq 1 -and $p[0] -ne $old })) { Die "no new bot after taskkill" }
    Ok "bot $old -> $(@(Bot-Pids)[0])"

    Say "taskkill /F of the supervisor, then the login task fires: still one bot"
    foreach ($s in Supervisor-Pids) { & taskkill.exe /PID $s /F | Out-Null }
    Start-ScheduledTask -TaskName $Task
    if (-not (Wait-Until 30 { @(Supervisor-Pids).Count -ge 1 })) { Die "the task did not start the supervisor" }
    if (-not (Wait-Until 30 { One-Bot })) { Die "two bots after the supervisor was killed: $(Bot-Pids)" }
    Task-Answer "win-after-supervisor-kill"
    Ok "one supervisor started by the task, one bot"

    Say "install.ps1 again: one task, one bot"
    Run-Install
    if (@(Get-ScheduledTask | Where-Object { $_.TaskName -eq $Task }).Count -ne 1) { Die "more than one task" }
    if (-not (Wait-Until 30 { One-Bot })) { Die "expected one bot after the re-install: $(Bot-Pids)" }
    Task-Answer "win-after-reinstall"
    Ok "re-install kept one task and one bot"
    Write-Host ""
    Write-Host "Next: sign out and in again, then run: $PSCommandPath after-login"
}

function StartPs1([string]$Cmd) {
    $shell = if ($env:KICKAGENTS_TEST_SHELL) { $env:KICKAGENTS_TEST_SHELL } else { "powershell" }
    $ErrorActionPreference = "Continue"
    $out = & $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Dir "start.ps1") $Cmd 2>&1
    return (@($out) -join "`n")
}
function No-Supervisor { (@(Supervisor-Pids).Count -eq 0) -and (@(Bot-Pids).Count -eq 0) }
function Tick-Stays-Stopped([string]$What) {
    # the login task's 5-minute run: it must leave a crashguard stop alone
    Start-ScheduledTask -TaskName $Task
    Start-Sleep -Seconds 8
    if (-not (No-Supervisor)) { Die "the task's run undid the stop ($What): $(Supervisor-Pids) $(Bot-Pids)" }
}

function Phase-Guard {
    Say "when restarting cannot help (crashguard under Task Scheduler)"
    Start-Api
    Helper @("set", "KICKAGENTS_CRASH_BASE_SEC") "1" | Out-Null
    Helper @("set", "KICKAGENTS_CRASH_MAX_SEC") "2" | Out-Null
    Helper @("set", "KICKAGENTS_CRASH_GIVE_UP") "3" | Out-Null
    # 1. a wrong setting: the supervisor stops, the task leaves it, the owner is told
    Helper @("set", "TG_AGENT_DEFAULT_AGENT") "bogus" | Out-Null
    StartPs1 "restart" | Out-Null
    if (-not (Wait-Until 40 { No-Supervisor })) { Die "a wrong setting left it running: $(Supervisor-Pids) $(Bot-Pids)" }
    Tick-Stays-Stopped "a wrong setting"
    if ((StartPs1 "status") -notlike "*a setting in secrets.env is wrong*") { Die "status does not say why" }
    $out = Ctl @("wait", "$Owner", "kickagents stopped: a setting in secrets.env is wrong", "30")
    if ($script:CtlExit -ne 0) { Die "the owner was not told in Telegram: $out" }
    Ok "exit 78: stays stopped (also through the 5-minute task), status and Telegram say why"
    # 2. fixed: the next run of the task starts it
    Helper @("set", "TG_AGENT_DEFAULT_AGENT") "" | Out-Null
    Start-ScheduledTask -TaskName $Task
    if (-not (Wait-Until 40 { One-Bot })) { Die "fixing secrets.env did not let the task start it" }
    Task-Answer "win-after-config-fix"
    Ok "fixed secrets.env: the task's next run starts it"
    # 3. a crash loop gives up after 3 crashes; the task leaves it stopped
    foreach ($n in 1..3) {
        if (-not (Wait-Until 60 { One-Bot })) { Die "no bot to crash ($n)" }
        $old = @(Bot-Pids)[0]
        & taskkill.exe /PID $old /F | Out-Null
        if (-not (Wait-Until 20 { -not (Get-Process -Id $old -ErrorAction SilentlyContinue) })) { Die "bot $old did not die" }
    }
    if (-not (Wait-Until 60 { No-Supervisor })) { Die "it kept restarting after 3 crashes" }
    Tick-Stays-Stopped "gave up"
    if ((StartPs1 "status") -notlike "*crashed 3 times in a row*") { Die "status does not say it gave up" }
    $out = Ctl @("wait", "$Owner", "crashed 3 times in a row", "30")
    if ($script:CtlExit -ne 0) { Die "the owner was not told it gave up: $out" }
    Ok "3 crashes in a row: gave up, the task leaves it stopped, the owner is told once"
    # 4. start.ps1 start: a fresh count
    StartPs1 "start" | Out-Null
    if (-not (Wait-Until 40 { One-Bot })) { Die "start.ps1 start did not start it after it gave up" }
    Task-Answer "win-after-gave-up"
    foreach ($k in @("KICKAGENTS_CRASH_BASE_SEC", "KICKAGENTS_CRASH_MAX_SEC", "KICKAGENTS_CRASH_GIVE_UP")) {
        Helper @("set", $k) "" | Out-Null
    }
    Ok "start.ps1 start: running again"
}

function Phase-AfterLogin {
    Say "after signing in again"
    Start-Api
    if (-not (Wait-Until 90 { One-Bot })) { Die "no single bot after the login: $(Bot-Pids)" }
    Task-Answer "win-after-login"
    Ok "the login task started the bot"
}

function Phase-Uninstall {
    Say "uninstall: start.ps1 uninstall (CORE-E2E-32)"
    & $(if ($env:KICKAGENTS_TEST_SHELL) { $env:KICKAGENTS_TEST_SHELL } else { "powershell" }) -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Dir "start.ps1") uninstall
    if (Get-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue) { Die "the task is still there" }
    if (-not (Wait-Until 20 { @(Bot-Pids).Count -eq 0 -and @(Supervisor-Pids).Count -eq 0 })) { Die "processes left: $(Bot-Pids) $(Supervisor-Pids)" }
    $before = (Get-Content -LiteralPath (Join-Path $Work "userpath.before") -Raw).Trim()
    $after = ([Environment]::GetEnvironmentVariable("Path", "User") | Out-String).Trim()
    if ($before -ne $after) { Die "the user PATH changed" }
    if (-not (Test-Path -LiteralPath (Join-Path $Dir "secrets.env"))) { Die "secrets.env is gone (the docs say files stay)" }
    Ok "no task, no bot, no PATH change; files and settings stay (as documented)"
    Write-Host "Remove the test install: Remove-Item -Recurse -Force `"$Dir`", `"$Work`""
}

switch ($Phase) {
    "install-and-crash" { Phase-InstallAndCrash }
    "guard" { Phase-Guard }
    "after-login" { Phase-AfterLogin }
    "uninstall" { Phase-Uninstall }
    default { Write-Host "usage: windows_inside.ps1 install-and-crash|guard|after-login|uninstall"; exit 2 }
}
