# Installs pull_notes.py on this computer: the bot (Cloudflare Worker radar-bot) queues notes, this
# script writes them into the vault every 10 minutes (Windows Task Scheduler, task "Obsidian pull").
# Re-run it after changes in apps/obsidian-bot: it copies the files again and keeps .env.
#
#   powershell -ExecutionPolicy Bypass -File deploy\install-vault-puller.ps1
param(
    [string]$Dest = "$env:USERPROFILE\Documents\vault-tools\obsidian-pull",
    [string]$Vault = "$env:USERPROFILE\Documents\Post",
    [string]$RadarUrl = "https://radar-bot.mytodofloopi.workers.dev",
    [string]$Ledger = "$env:USERPROFILE\Documents\vault-tools\bot-queue\processed.txt",
    [string]$PullToken = "",
    [string]$OpenRouterKey = ""
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$Source = Join-Path $Repo "apps\obsidian-bot"

if (-not (Test-Path $Vault)) { throw "Vault не найден: $Vault (укажи -Vault)" }
New-Item -ItemType Directory -Force $Dest | Out-Null
Get-ChildItem $Source -Filter *.py | Where-Object { $_.Name -ne "bot.py" } | Copy-Item -Destination $Dest -Force

# .env: keep what is there, set only what was given
$envFile = Join-Path $Dest ".env"
$values = [ordered]@{}
if (Test-Path $envFile) {
    foreach ($line in [IO.File]::ReadAllLines($envFile)) {
        if ($line -match '^\s*([A-Z_]+)=(.*)$') { $values[$Matches[1]] = $Matches[2] }
    }
}
$values["VAULT_PATH"] = $Vault
$values["INBOX_FOLDER"] = "Telegram"
$values["RADAR_URL"] = $RadarUrl
$values["LEDGER"] = $Ledger
if (-not $values.Contains("OPENROUTER_MODEL")) { $values["OPENROUTER_MODEL"] = "openrouter/free" }
if ($PullToken) { $values["PULL_TOKEN"] = $PullToken }
if ($OpenRouterKey) { $values["OPENROUTER_API_KEY"] = $OpenRouterKey }
$text = ($values.Keys | ForEach-Object { "$_=$($values[$_])" }) -join "`n"
[IO.File]::WriteAllText($envFile, $text + "`n", (New-Object System.Text.UTF8Encoding($false)))
foreach ($name in "PULL_TOKEN", "OPENROUTER_API_KEY") {
    if (-not $values.Contains($name) -or -not $values[$name]) { Write-Warning "$name не задан в $envFile" }
}

# virtual environment with the bot's libraries, without aiogram
$python = Join-Path $Dest ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { python -m venv (Join-Path $Dest ".venv"); if (-not $?) { throw "python -m venv не удался" } }
& $python -m pip install -q --disable-pip-version-check "openai>=1.61.0" "httpx>=0.27,<0.29" "python-dotenv==1.0.1" "aiofiles==24.1.0" "python-slugify==8.0.4" "tzdata"
if (-not $?) { throw "pip install не удался" }

$pythonw = Join-Path $Dest ".venv\Scripts\pythonw.exe"
$script = Join-Path $Dest "pull_notes.py"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`"" -WorkingDirectory $Dest
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "Obsidian pull" -Action $action -Trigger $trigger -Settings $settings -Description "Пишет заметки Telegram-бота radar-bot в vault (pull_notes.py)" -Force | Out-Null
Write-Host "Готово: задача «Obsidian pull» каждые 10 минут, журнал $Dest\pull_notes.log"
