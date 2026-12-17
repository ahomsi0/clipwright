# Clipwright installer for Windows 10/11.
#
#   irm https://clipwright-ten.vercel.app/install.ps1 | iex
#
# Installs (or updates) Clipwright into %LOCALAPPDATA%\Clipwright, sets up what it needs
# (Python, ffmpeg, Deno, yt-dlp, Whisper) with winget, adds Start Menu and Desktop
# shortcuts, then starts it. Run it again any time to update; your videos and settings stay.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # makes downloads much faster in Windows PowerShell

$Repo   = if ($env:CLIPWRIGHT_REPO)   { $env:CLIPWRIGHT_REPO }   else { 'ahomsi0/clipwright' }
$Branch = if ($env:CLIPWRIGHT_BRANCH) { $env:CLIPWRIGHT_BRANCH } else { 'main' }
$Dest   = if ($env:CLIPWRIGHT_HOME)   { $env:CLIPWRIGHT_HOME }   else { Join-Path $env:LOCALAPPDATA 'Clipwright' }
$Links  = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'

function Say($m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Fail($m) { Write-Host "Error: $m" -ForegroundColor Red; throw $m }

function Refresh-Path {
  $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
              [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $Links
}

function Need-Winget {
  if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Fail "winget isn't available. Install 'App Installer' from the Microsoft Store, then run this again."
  }
}

function WinGet-Install($id, $label) {
  Need-Winget
  Say "Installing $label..."
  winget install -e --id $id --scope user --silent --accept-source-agreements --accept-package-agreements | Out-Null
  if ($LASTEXITCODE -ne 0) {
    # some packages only offer a machine-wide install
    winget install -e --id $id --silent --accept-source-agreements --accept-package-agreements | Out-Null
  }
  Refresh-Path
}

function Find-Python {
  $cands = @()
  if (Get-Command py -ErrorAction SilentlyContinue) {
    try { $cands += (& py -3 -c "import sys; print(sys.executable)" 2>$null) } catch {}
  }
  foreach ($n in 'python', 'python3') {
    $c = Get-Command $n -ErrorAction SilentlyContinue
    if ($c -and $c.Source -notlike '*WindowsApps*') { $cands += $c.Source }   # skip the Store stub
  }
  $cands += Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe') -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | ForEach-Object FullName
  foreach ($p in $cands) {
    if ($p -and (Test-Path $p)) {
      $ok = & $p -c "import sys, venv; print(sys.version_info >= (3, 9))" 2>$null
      if ($ok -eq 'True') { return $p }
    }
  }
  return $null
}

Write-Host "Installing Clipwright into $Dest" -ForegroundColor White
Refresh-Path

# ---------------------------------------------------------------- system tools
$Py = Find-Python
if (-not $Py) { WinGet-Install 'Python.Python.3.12' 'Python'; $Py = Find-Python }
if (-not $Py) { Fail "Python didn't install. Install Python 3.12 from python.org, then run this again." }

# Gyan's full ffmpeg build includes libass, needed to burn in subtitles
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { WinGet-Install 'Gyan.FFmpeg' 'ffmpeg' }
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { Fail "ffmpeg didn't install. Try: winget install Gyan.FFmpeg" }

# yt-dlp needs a JavaScript runtime to read YouTube
if (-not (Get-Command deno -ErrorAction SilentlyContinue)) { WinGet-Install 'DenoLand.Deno' 'Deno' }

# ---------------------------------------------------------------- app files
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$Tmp = Join-Path ([IO.Path]::GetTempPath()) ("clipwright-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
try {
  if ($env:CLIPWRIGHT_SRC) {
    $Src = $env:CLIPWRIGHT_SRC
  } else {
    Say "Downloading Clipwright..."
    $zip = Join-Path $Tmp 'clipwright.zip'
    Invoke-WebRequest -UseBasicParsing "https://codeload.github.com/$Repo/zip/refs/heads/$Branch" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $Tmp -Force
    $Src = (Get-ChildItem $Tmp -Directory | Select-Object -First 1).FullName
  }
  if (-not (Test-Path (Join-Path $Src 'server.py'))) { Fail "Download looks incomplete (no server.py)." }
  foreach ($f in 'server.py', 'captions.py', 'transcribe.py', 'requirements.txt') {
    Copy-Item (Join-Path $Src $f) $Dest -Force
  }
  Copy-Item (Join-Path $Src 'static') $Dest -Recurse -Force
} finally {
  Remove-Item $Tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# ---------------------------------------------------------------- python packages
$VPy = Join-Path $Dest '.venv\Scripts\python.exe'
if (-not (Test-Path $VPy)) {
  Say "Creating a private Python environment..."
  & $Py -m venv (Join-Path $Dest '.venv')
}
Say "Installing yt-dlp and Whisper (first time takes a few minutes)..."
& $VPy -m pip install --quiet --upgrade pip
& $VPy -m pip install --quiet --upgrade -r (Join-Path $Dest 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Fail "Installing the Python packages failed (see the messages above)." }

# ---------------------------------------------------------------- save folder (first install only)
$Settings = Join-Path $Dest 'settings.json'
if (-not (Test-Path $Settings)) {
  $Out = Join-Path ([Environment]::GetFolderPath('MyVideos')) 'Clipwright'
  New-Item -ItemType Directory -Force -Path $Out | Out-Null
  @{ out_dir = $Out } | ConvertTo-Json | Set-Content -Path $Settings -Encoding UTF8
}

# ---------------------------------------------------------------- launcher and shortcuts
$Launcher = Join-Path $Dest 'Clipwright.cmd'
@"
@echo off
title Clipwright - keep this window open while you use it
cd /d "%~dp0"
set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"
".venv\Scripts\python.exe" server.py %*
"@ | Set-Content -Path $Launcher -Encoding ASCII

$Shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
  $lnk = $Shell.CreateShortcut((Join-Path $dir 'Clipwright.lnk'))
  $lnk.TargetPath = $Launcher
  $lnk.WorkingDirectory = $Dest
  $lnk.WindowStyle = 7          # start minimised; the app opens in your browser
  $lnk.Description = 'Cut videos into shorts, with subtitles'
  $lnk.Save()
}

# ---------------------------------------------------------------- start it
if (-not $env:CLIPWRIGHT_NO_START) {
  Say "Starting Clipwright..."
  Start-Process -FilePath $Launcher -WorkingDirectory $Dest -WindowStyle Minimized
}

Write-Host ""
Write-Host "Clipwright is installed." -ForegroundColor Green
Write-Host "  It opens in your browser at http://127.0.0.1:8765"
Write-Host "  Next time, open it from the Start Menu or the Desktop shortcut."
Write-Host "  Update any time by running this installer again."
