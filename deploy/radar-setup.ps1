# One-time setup of the Radar mini app and the Obsidian bot on Cloudflare (cloudflare/radar).
# Asks for the bot token, your Telegram ID and the OpenRouter key (input is hidden), makes the
# shared tokens itself and puts every value where it belongs; nothing is printed or saved in the repo:
#   Worker secrets (wrangler), GitHub secret RADAR_INGEST_TOKEN + variable RADAR_URL (gh),
#   .env of pull_notes.py on this computer. Then deploys the Worker, points the bot at it and
#   installs pull_notes.py into Task Scheduler.
#
#   powershell -ExecutionPolicy Bypass -File deploy\radar-setup.ps1
param(
    [string]$GitHubRepo = "Floopi10/telegram-intelligence-system",
    [string]$WorkerUrl = "https://radar-bot.mytodofloopi.workers.dev"
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$WorkerDir = Join-Path $Repo "cloudflare\radar"

function Read-Secret([string]$prompt) {
    $secure = Read-Host -Prompt $prompt -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr).Trim() } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
function New-Token {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return ([BitConverter]::ToString($bytes) -replace "-", "").ToLower()
}

$botToken = Read-Secret "Токен Obsidian-бота из @BotFather"
if ($botToken -notmatch '^\d+:[A-Za-z0-9_-]{30,}$') { throw "Это не похоже на токен бота" }
$ownerId = (Read-Host "Твой Telegram ID (число; не знаешь — оставь пустым, бот скажет его на /start)").Trim()
if ($ownerId -and $ownerId -notmatch '^\d+(,\d+)*$') { throw "ID — это число" }
$openRouter = Read-Secret "OpenRouter API key (sk-or-...)"

$secrets = [ordered]@{
    TELEGRAM_BOT_TOKEN = $botToken
    ALLOWED_USER_IDS   = $(if ($ownerId) { $ownerId } else { "0" })
    WEBHOOK_SECRET     = New-Token
    RADAR_INGEST_TOKEN = New-Token
    PULL_TOKEN         = New-Token
}

$tmp = Join-Path $env:TEMP ("radar-secrets-" + [guid]::NewGuid() + ".json")
try {
    [IO.File]::WriteAllText($tmp, ($secrets | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))
    Push-Location $WorkerDir
    try {
        npx wrangler deploy
        if (-not $?) { throw "wrangler deploy не удался" }
        npx wrangler secret bulk $tmp
        if (-not $?) { throw "wrangler secret bulk не удался" }
    } finally { Pop-Location }
} finally { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }

gh secret set RADAR_INGEST_TOKEN -R $GitHubRepo --body $secrets.RADAR_INGEST_TOKEN
if (-not $?) { throw "gh secret set не удался" }
gh variable set RADAR_URL -R $GitHubRepo --body $WorkerUrl
if (-not $?) { throw "gh variable set не удался" }

& (Join-Path $PSScriptRoot "install-vault-puller.ps1") -RadarUrl $WorkerUrl -PullToken $secrets.PULL_TOKEN -OpenRouterKey $openRouter

$setup = Invoke-RestMethod "$WorkerUrl/setup"
Write-Host "Бот: webhook=$($setup.webhook) menu=$($setup.menu) commands=$($setup.commands)"
if (-not $ownerId) {
    Write-Host "Напиши боту /start: он ответит твоим ID. Затем: cd cloudflare\radar; npx wrangler secret put ALLOWED_USER_IDS"
}
Write-Host "Готово. Radar откроется кнопкой меню бота; данные придут после ближайшего запуска парсера (до 10 минут)."
