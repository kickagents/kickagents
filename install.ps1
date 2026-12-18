# kickagents installer for Windows: checks the machine, connects your Telegram bot, starts
# the bot in the background and at every login. The rest of the setup (owner, agent,
# folders) happens in Telegram. install.sh does the same on macOS and Linux.
#
#   .\install.ps1              interactive install
#   .\install.ps1 -NoStart     configure only, do not start the bot
#   .\install.ps1 -Brand       only (re)apply the kickagents name, avatar, texts and menu
#   .\install.ps1 -NoBrand     leave the bot's name, avatar and texts as they are
param([switch]$NoStart, [switch]$Brand, [switch]$NoBrand)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$Root = $PSScriptRoot
if ($env:KICKAGENTS_NO_BRAND -eq "1") { $NoBrand = $true }
# Commands to print: they must work from any new PowerShell window, which opens in the
# home folder with the Restricted execution policy (".\start.ps1" fails there).
$StartCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$Root\start.ps1`""
$InstallCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$Root\install.ps1`""

function Say-Bold($t) { Write-Host $t -ForegroundColor White }
function Say-Ok($t)   { Write-Host "  [ok] $t" -ForegroundColor Green }
function Say-Warn($t) { Write-Host "  [!]  $t" -ForegroundColor Yellow }
function Say-Fail($t) { Write-Host "  [x]  $t" -ForegroundColor Red }

# --- Python ----------------------------------------------------------------------------
# The Microsoft Store puts a "python.exe" stub in WindowsApps that only opens the Store, so
# every candidate is asked for its real path and version.
function Find-Python {
    $ErrorActionPreference = "Continue"     # a native command writing to stderr is not fatal
    $candidates = @()
    if (Get-Command py.exe -ErrorAction SilentlyContinue) { $candidates += ,@("py.exe", "-3") }
    foreach ($n in @("python.exe", "python3.exe")) {
        $c = Get-Command $n -ErrorAction SilentlyContinue
        if ($c) { $candidates += ,@($c.Source) }
    }
    foreach ($c in $candidates) {
        $exe = $c[0]; $pre = @($c | Select-Object -Skip 1)
        try {
            $out = & $exe @pre -c "import sys; print(sys.executable); print(int(sys.version_info >= (3, 8)))" 2>$null
        } catch { continue }
        if ($LASTEXITCODE -ne 0 -or -not $out) { continue }
        $lines = @($out)
        if ($lines.Count -ge 2 -and $lines[1].Trim() -eq "1" -and (Test-Path -LiteralPath $lines[0].Trim())) {
            return $lines[0].Trim()
        }
    }
    return $null
}

function Helper {
    param([string[]]$HelperArgs, [string]$Stdin = $null)
    $ErrorActionPreference = "Continue"
    if ($null -ne $Stdin) { $out = $Stdin | & $script:Py "$Root\bin\setup_helper.py" @HelperArgs }
    else { $out = & $script:Py "$Root\bin\setup_helper.py" @HelperArgs }
    $script:HelperExit = $LASTEXITCODE
    if ($null -eq $out) { return "" }
    return (@($out) -join "`n").Trim()
}

Say-Bold "kickagents installer"
Write-Host ""
# per-user install: run as admin, the bot and its files would belong to the wrong account
$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if ($me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -and $env:KICKAGENTS_ALLOW_ADMIN -ne "1") {
    Say-Fail "Please run this in a normal (not Administrator) PowerShell window."
    exit 1
}
Say-Bold "1/4 Checking the machine"
# Files under the user's profile are private to this user. Anywhere else (C:\kickagents)
# other local users may read secrets.env (the bot token) or change the code the bot runs.
$profileDir = [IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\') + '\'
if (-not ([IO.Path]::GetFullPath($Root) + '\').StartsWith($profileDir, [StringComparison]::OrdinalIgnoreCase)) {
    Say-Warn "kickagents is outside your user folder ($Root)."
    Write-Host "    Other users of this computer may be able to read its secrets.env or change its code."
    Write-Host "    Move it under $env:USERPROFILE, or make the folder yours only:"
    Write-Host "      icacls `"$Root`" /inheritance:r /grant:r `"${env:USERNAME}:(OI)(CI)F`" `"*S-1-5-18:(OI)(CI)F`""
}
$script:Py = Find-Python
if (-not $script:Py) {
    Say-Fail "Python 3.8+ not found."
    Write-Host "    Install it from https://www.python.org/downloads/windows/ or: winget install Python.Python.3.13"
    Write-Host "    Then open a new PowerShell window and run this again."
    exit 1
}
Set-Content -LiteralPath (Join-Path $Root ".python-path") -Value $script:Py -Encoding ASCII
$ver = & $script:Py -c "import platform; print(platform.python_version())"
Say-Ok "Python $ver ($script:Py)"
$env:PYTHONUTF8 = "1"

$found = 0
# PATH first (a window opened before an agent was installed has an old PATH), then where
# each installer puts it. Cursor: the same place the bot looks (config.default_cursor_bin).
function Check-Agent($label, $name, $hint, [string[]]$extra = @()) {
    $c = Get-Command $name -ErrorAction SilentlyContinue
    $path = if ($c) { $c.Source } else { $null }
    foreach ($p in (@(Join-Path $env:USERPROFILE ".local\bin\$name.exe") + $extra)) {
        if (-not $path -and $p -and (Test-Path -LiteralPath $p)) { $path = $p }
    }
    if ($path) { Say-Ok "${label}: $path"; $script:found++ }
    else { Say-Warn "$label not found ($hint)" }
}
$cursorCmd = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "cursor-agent\cursor-agent.cmd" } else { "" }
Check-Agent "Claude Code" "claude" "https://claude.com/claude-code"
Check-Agent "Cursor" "cursor-agent" "https://cursor.com/cli" @($cursorCmd)
Check-Agent "Codex" "codex" "https://developers.openai.com/codex/cli"
if ($found -eq 0 -and -not $Brand) {
    Say-Fail "No agent CLI found. Install and log in to at least one, then run the installer again:"
    Write-Host "    $InstallCmd"
    exit 1
}
Write-Host "    Make sure each agent is logged in on this computer (claude / cursor-agent login / codex login)."
Write-Host ""

# --- Telegram bot ----------------------------------------------------------------------
Say-Bold "2/4 Connecting your Telegram bot"
$secrets = Join-Path $Root "secrets.env"
if (-not (Test-Path -LiteralPath $secrets)) {
    Copy-Item -LiteralPath (Join-Path $Root "templates\secrets.env.example") -Destination $secrets
}

# The token goes to the helper on stdin, never as an argument. Exit 3: Telegram could not be
# reached (network, proxy): wait for Enter and retry the same token.
function Check-Token([string]$token) {
    while ($true) {
        $out = Helper -HelperArgs @("bot-username") -Stdin $token
        if ($script:HelperExit -eq 0) { return $out }
        if ($script:HelperExit -ne 3) { return "" }
        Say-Fail "Could not reach Telegram (network problem: $out)."
        Write-Host "    Check your connection or proxy (HTTPS_PROXY), then try again."
        Read-Host "    Press Enter to retry with the same token (Ctrl+C to quit)" | Out-Null
    }
}

# Python checks HTTPS with the root certificates Windows already has, but only Windows' own
# requests download a missing root. On a fresh machine the root behind api.telegram.org is
# often missing ("CERTIFICATE_VERIFY_FAILED"), so Windows fetches each host once first.
function Get-Roots {
    $old = $ProgressPreference; $ProgressPreference = "SilentlyContinue"
    foreach ($url in @("https://api.telegram.org", "https://license.kickagents.com")) {
        try { Invoke-WebRequest -UseBasicParsing -Uri $url -Method Head -TimeoutSec 15 | Out-Null } catch { }
    }
    $ProgressPreference = $old
}
Get-Roots

$username = ""
$newToken = $false
$current = Helper -HelperArgs @("get", "TG_BOT_TOKEN")
if ($current) {
    $username = Check-Token $current
    if ($username) { Say-Ok "Using your bot @$username (already in secrets.env)" }
    else { Say-Warn "Telegram rejected the token in secrets.env; let's set a new one." }
}
Remove-Variable current
while (-not $username) {
    Write-Host "    Create your own bot (2 minutes, it stays yours):"
    Write-Host "      1. Open Telegram and message @BotFather"
    Write-Host "      2. Send /newbot, choose a name and a username ending in `"bot`""
    Write-Host "      3. Copy the token it gives you (looks like 123456789:AA...)"
    $secure = Read-Host "    Paste the bot token (input is hidden)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    $username = Check-Token $token
    if ($username) {
        Helper -HelperArgs @("set", "TG_BOT_TOKEN") -Stdin $token | Out-Null
        $newToken = $true
        Say-Ok "Connected to @$username"
    } else {
        Say-Fail "Telegram did not accept this token. Check it and try again."
    }
    Remove-Variable token
}
if ($Brand -or ($newToken -and -not $NoBrand)) {
    $tok = Helper -HelperArgs @("get", "TG_BOT_TOKEN")
    $lines = Helper -HelperArgs @("brand") -Stdin $tok
    Remove-Variable tok
    foreach ($line in ($lines -split "`n")) {
        if ($line -like "ok *") { Say-Ok ("Bot " + $line.Substring(3) + ": set") }
        elseif ($line) { Say-Warn ("Bot " + ($line -replace "^warn ", "")) }
    }
}
Write-Host ""
if ($Brand) { exit 0 }

# --- Pairing code ----------------------------------------------------------------------
Say-Bold "3/4 Preparing the pairing link"
$owner = Helper -HelperArgs @("get", "TG_ALLOWED_USER_IDS")
$code = ""
if ($owner) {
    Say-Ok "Owner already set (TG_ALLOWED_USER_IDS). Skipping pairing."
} else {
    $code = Helper -HelperArgs @("get", "TG_AGENT_SETUP_CODE")
    if (-not $code) {
        $code = Helper -HelperArgs @("new-code")
        Helper -HelperArgs @("set", "TG_AGENT_SETUP_CODE") -Stdin $code | Out-Null
    }
    Say-Ok "One-time pairing code saved"
}
Write-Host ""

# --- Start -----------------------------------------------------------------------------
Say-Bold "4/4 Starting the bot"
if ($NoStart) {
    Say-Warn "Not started (-NoStart). Start it when ready: $StartCmd start"
} else {
    Helper -HelperArgs @("set", "TG_AGENT_START_MODE") -Stdin "daemon" | Out-Null
    # at every login, and every 5 minutes in case it ever died: a per-user scheduled task
    # (no admin rights). The supervisor runs once (a second copy exits at once) and restarts
    # the bot after a crash or a Pro update.
    $pyw = Join-Path (Split-Path -Parent $script:Py) "pythonw.exe"
    if (-not (Test-Path -LiteralPath $pyw)) { $pyw = $script:Py }
    $task = if ($env:KICKAGENTS_TASK_NAME) { $env:KICKAGENTS_TASK_NAME } else { "kickagents" }
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$Root\bin\supervise.py`"" -WorkingDirectory $Root
    $atLogon = New-ScheduledTaskTrigger -AtLogOn -User $user
    $every5 = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $task -Action $action -Trigger @($atLogon, $every5) `
        -Settings $settings -Principal $principal -Force | Out-Null
    & (Join-Path $Root "start.ps1") restart
    Say-Ok "Running in the background and at every login"
    Write-Host "    Stop it from any PowerShell window: $StartCmd stop"
    Write-Host "    (also: status, logs, restart, uninstall)"
}
Write-Host ""

if ($code) {
    Say-Bold "Last step: open this link on your phone and press Start"
    Write-Host ""
    Write-Host "    https://t.me/$username`?start=$code"
    Write-Host ""
    Write-Host "    The first account that opens it becomes the bot's only owner."
    Write-Host "    Then pick your agent and project folders right in Telegram."
} else {
    Say-Bold "Done. Message @$username in Telegram."
}
