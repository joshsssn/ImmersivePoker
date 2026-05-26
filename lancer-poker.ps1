# ============================================================
#  Orchestrateur Poker LAN + Cloudflare Tunnel
# ============================================================

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptDir

Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
Write-Host "   POKER LAN + CLOUDFLARE TUNNEL" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""

# ------------------------------------------------------------
# 1. Élévation en admin (nécessaire pour la règle firewall)
# ------------------------------------------------------------
$currentUser = New-Object Security.Principal.WindowsPrincipal(
    [Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $currentUser.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
    Write-Host "[i] Relance en mode administrateur..." -ForegroundColor Yellow
    Start-Process powershell.exe -Verb RunAs -ArgumentList @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`""
    )
    exit
}

# ------------------------------------------------------------
# 2. Vérification des fichiers requis
# ------------------------------------------------------------
$pokerScript = Join-Path $scriptDir "poker.py"
$cloudflared = Join-Path $scriptDir "cloudflared.exe"
$venvDir     = Join-Path $scriptDir ".venv"
$venvPython  = Join-Path $venvDir   "Scripts\python.exe"

if (-not (Test-Path $pokerScript)) {
    Write-Host "[X] poker.py introuvable dans $scriptDir" -ForegroundColor Red
    Read-Host "Appuie sur Entree pour quitter"; exit 1
}
if (-not (Test-Path $cloudflared)) {
    Write-Host "[X] cloudflared.exe introuvable dans $scriptDir" -ForegroundColor Red
    Read-Host "Appuie sur Entree pour quitter"; exit 1
}

# ------------------------------------------------------------
# 3. Verification du venv + dependances
# ------------------------------------------------------------
Write-Host "[1/5] Preparation du venv (.venv)..." -ForegroundColor Green
if (-not (Test-Path $venvPython)) {
    Write-Host "      -> .venv inexistant ou incomplet, creation..."
    try {
        & python -m venv $venvDir
    } catch {
        Write-Host "[X] Impossible de creer le venv. Python est-il dans le PATH ?" -ForegroundColor Red
        Read-Host "Appuie sur Entree pour quitter"; exit 1
    }
    if (-not (Test-Path $venvPython)) {
        Write-Host "[X] Le venv n'a pas ete cree correctement." -ForegroundColor Red
        Read-Host "Appuie sur Entree pour quitter"; exit 1
    }
    Write-Host "      -> Mise a jour de pip..."
    & $venvPython -m pip install --upgrade pip --quiet
    Write-Host "      -> Installation des dependances..."
    & $venvPython -m pip install --quiet "uvicorn[standard]" fastapi treys websockets
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[X] Echec installation dependances." -ForegroundColor Red
        Read-Host "Appuie sur Entree pour quitter"; exit 1
    }
    Write-Host "      -> .venv pret" -ForegroundColor Green
} else {
    Write-Host "      -> .venv deja present, OK"
    & $venvPython -c "import uvicorn, fastapi, treys, websockets" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "      -> Dependances manquantes, reinstallation..."
        & $venvPython -m pip install --quiet "uvicorn[standard]" fastapi treys websockets
    }
}

# ------------------------------------------------------------
# 4. Regle firewall
# ------------------------------------------------------------
Write-Host "[2/5] Verification de la regle firewall..." -ForegroundColor Green
$rule = Get-NetFirewallRule -DisplayName "Poker LAN 8000" -ErrorAction SilentlyContinue
if (-not $rule) {
    Write-Host "      -> Creation de la regle 'Poker LAN 8000'"
    New-NetFirewallRule -DisplayName "Poker LAN 8000" `
        -Direction Inbound -Protocol TCP -LocalPort 8000 `
        -Action Allow | Out-Null
} else {
    Write-Host "      -> Deja presente, OK"
}

# ------------------------------------------------------------
# 5. Nettoyage des anciennes instances
# ------------------------------------------------------------
Write-Host "[3/5] Nettoyage des anciennes instances..." -ForegroundColor Green
$portUsers = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($portUsers) {
    foreach ($conn in $portUsers) {
        try {
            Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
            Write-Host "      -> PID $($conn.OwningProcess) tue (occupait le port 8000)"
        } catch {}
    }
    Start-Sleep -Seconds 1
}
Get-Process cloudflared -ErrorAction SilentlyContinue | ForEach-Object {
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    Write-Host "      -> ancien cloudflared (PID $($_.Id)) tue"
}

# ------------------------------------------------------------
# 6. Warm-up + lancement reel
# ------------------------------------------------------------
Write-Host "[4/5] Demarrage du serveur poker..." -ForegroundColor Green
Write-Host "      -> Warm-up (1er lancement silencieux)..."
$warmup = Start-Process -FilePath $venvPython -ArgumentList "`"$pokerScript`"" `
    -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 3
if (-not $warmup.HasExited) {
    Stop-Process -Id $warmup.Id -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

Write-Host "      -> Lancement reel du serveur"
$pokerProc = Start-Process -FilePath $venvPython -ArgumentList "`"$pokerScript`"" `
    -WorkingDirectory $scriptDir -PassThru

Write-Host "      -> Attente que le port 8000 reponde..."
$ready = $false
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    $listen = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
    if ($listen) { $ready = $true; break }
}
if (-not $ready) {
    Write-Host "[X] Le serveur poker n'a pas demarre dans les temps." -ForegroundColor Red
    Read-Host "Appuie sur Entree pour quitter"; exit 1
}
Write-Host "      -> Serveur pret" -ForegroundColor Green

# ------------------------------------------------------------
# 7. Tunnel Cloudflare
# ------------------------------------------------------------
Write-Host "[5/5] Demarrage du tunnel Cloudflare..." -ForegroundColor Green
$logFile = Join-Path $env:TEMP "cloudflared-poker.log"
if (Test-Path $logFile)       { Remove-Item $logFile -Force }
if (Test-Path "$logFile.err") { Remove-Item "$logFile.err" -Force }

$tunnelProc = Start-Process -FilePath $cloudflared `
    -ArgumentList "tunnel", "--url", "http://localhost:8000" `
    -RedirectStandardOutput $logFile `
    -RedirectStandardError "$logFile.err" `
    -WindowStyle Hidden -PassThru

Write-Host "      -> Recuperation de l'URL publique..."
$publicUrl = $null
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 700
    $content = ""
    if (Test-Path $logFile)       { $content  = Get-Content $logFile       -Raw -ErrorAction SilentlyContinue }
    if (Test-Path "$logFile.err") { $content += Get-Content "$logFile.err" -Raw -ErrorAction SilentlyContinue }
    if ($content -match "https://[a-zA-Z0-9\-]+\.trycloudflare\.com") {
        $publicUrl = $matches[0]
        break
    }
}

# ------------------------------------------------------------
# 8. Recap
# ------------------------------------------------------------
$localIp = (Get-NetIPAddress -AddressFamily IPv4 `
    | Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.*" -and $_.PrefixOrigin -ne "WellKnown" } `
    | Select-Object -First 1).IPAddress

Clear-Host
Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
Write-Host "   POKER EN LIGNE !" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "  LAN  (PC table) : " -NoNewline; Write-Host "http://$localIp`:8000/table" -ForegroundColor Yellow
Write-Host "  LAN  (joueurs)  : " -NoNewline; Write-Host "http://$localIp`:8000/join"  -ForegroundColor Yellow
Write-Host ""
if ($publicUrl) {
    Write-Host "  WEB  (table)    : " -NoNewline; Write-Host "$publicUrl/table" -ForegroundColor Green
    Write-Host "  WEB  (joueurs)  : " -NoNewline; Write-Host "$publicUrl/join"  -ForegroundColor Green
} else {
    Write-Host "  [!] URL Cloudflare non recuperee -- regarde $logFile" -ForegroundColor Red
}
Write-Host ""
Write-Host "  Le SESSION CODE est visible dans la fenetre du serveur poker."
Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
Write-Host "  Appuie sur Entree pour TOUT ARRETER" -ForegroundColor Magenta
Write-Host "============================================" -ForegroundColor Cyan
Read-Host

# ------------------------------------------------------------
# 9. Arret propre
# ------------------------------------------------------------
Write-Host ""
Write-Host "Arret en cours..." -ForegroundColor Yellow
try { Stop-Process -Id $tunnelProc.Id -Force -ErrorAction SilentlyContinue } catch {}
try { Stop-Process -Id $pokerProc.Id  -Force -ErrorAction SilentlyContinue } catch {}
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*poker.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Write-Host "Tout est arrete. A la prochaine !" -ForegroundColor Green
Start-Sleep -Seconds 2
