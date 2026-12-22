# MixAmp Control installer. Run Install.cmd (double-click). -Uninstall removes the app but keeps your data.
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$src      = Split-Path -Parent $MyInvocation.MyCommand.Path
$dest     = Join-Path $env:LOCALAPPDATA 'MixAmpApp'
$data     = Join-Path $env:LOCALAPPDATA 'KnobController\MixAmpA50'
$startup  = [Environment]::GetFolderPath('Startup')
$programs = [Environment]::GetFolderPath('Programs')
$appLink  = Join-Path $programs 'MixAmp Control.lnk'
$runLink  = Join-Path $startup 'MixAmp Control.lnk'
$oldKnob  = Join-Path $startup 'KnobController.lnk'
$oldKeep  = Join-Path $dest 'old-startup'

function Say($t) { Write-Host $t }
function Stop-Matching([string]$name, [string]$pattern) {
    foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='$name'")) {
        if ($p.ProcessId -ne $PID -and $p.CommandLine -match $pattern) {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
}
function Stop-All {
    # This app, the old MixAmp script, and the old USB dial scripts.
    Stop-Matching 'pythonw.exe' 'MixAmpApp\.pyw'
    Stop-Matching 'python.exe'  'MixAmpApp\.pyw'
    Stop-Matching 'pythonw.exe' 'mixamp_host\.py'
    Stop-Matching 'python.exe'  'mixamp_host\.py'
    Stop-Matching 'powershell.exe' '(?i)knob\.ps1|A50-Clock\.ps1|Knob-Personal\.ps1|A50-Background\.ps1'
    New-Item -ItemType Directory -Path $data -Force | Out-Null
    $stop = Join-Path $data 'stop'
    Set-Content -LiteralPath $stop -Value 'stop'          # asks a running MixAmp-Calibrated.py to exit
    Start-Sleep -Seconds 2
    Stop-Matching 'pythonw.exe' 'MixAmp-Calibrated\.py'
    Stop-Matching 'python.exe'  'MixAmp-Calibrated\.py'
    Remove-Item -LiteralPath $stop -ErrorAction SilentlyContinue
}

if ($Uninstall) {
    Stop-All
    Remove-Item -LiteralPath $appLink, $runLink -ErrorAction SilentlyContinue
    Say "MixAmp Control removed. Your data is kept in $data."
    return
}

Say 'MixAmp Control: installing.'
# 1. Python (installs it for this user if missing).
$py = $null
try { $py = (& py -3 -c "import sys;print(sys.executable)" 2>$null) } catch {}
if (-not $py) {
    Say 'Python not found. Installing Python 3.13 for this user with winget...'
    winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable('Path','User') + ';' + [Environment]::GetEnvironmentVariable('Path','Machine')
    $py = (& py -3 -c "import sys;print(sys.executable)")
}
if (-not $py) { throw 'Python could not be found or installed.' }
$py = $py.Trim()
$pyw = Join-Path (Split-Path $py) 'pythonw.exe'

# 2. Packages.
Say 'Installing the Python packages (numpy, sounddevice, hidapi, pycaw, comtypes, pillow, PySide6). The last one is large, so this can take a few minutes...'
$ErrorActionPreference = 'Continue'
& $py -m pip install --upgrade --disable-pip-version-check numpy sounddevice hidapi pycaw comtypes pillow PySide6-Essentials
$pipOk = ($LASTEXITCODE -eq 0)
& $py -c "import sys; sys.path.insert(0, r'$src'); import mixamp_engine, mixamp_dial, mixamp_popup, PySide6.QtNetwork"
$loadOk = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = 'Stop'
if (-not $pipOk) { throw 'Package install failed.' }
if (-not $loadOk) { throw 'The app files did not load.' }

# 3. Stop old copies; take over from the old startup entries.
Stop-All
New-Item -ItemType Directory -Path $dest -Force | Out-Null
if (Test-Path -LiteralPath $oldKnob) {
    New-Item -ItemType Directory -Path $oldKeep -Force | Out-Null
    Move-Item -LiteralPath $oldKnob -Destination (Join-Path $oldKeep 'KnobController.lnk') -Force
    Say 'Old USB dial startup entry moved into the app folder (old-startup). The app runs the dial now.'
}
$run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
if (Get-ItemProperty -Path $run -Name 'MixAmpA50Bridge' -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $run -Name 'MixAmpA50Bridge'
    Say 'Old MixAmp startup entry removed. The app replaces it.'
}

# 4. Copy the app.
foreach ($f in 'MixAmpApp.pyw', 'mixamp_host.py', 'mixamp_dial.py', 'mixamp_popup.py', 'mixamp_engine.py', 'knob.ps1', 'install.ps1', 'Install.cmd', 'Uninstall.cmd', 'README.txt', 'mixamp.ico', 'mixamp.png') {
    $p = Join-Path $src $f
    if (Test-Path -LiteralPath $p) { if ((Resolve-Path $p).Path -ne (Join-Path $dest $f)) { Copy-Item -LiteralPath $p -Destination $dest -Force } }
}
foreach ($d in 'art', 'fonts') {
    $p = Join-Path $src $d
    if ((Test-Path -LiteralPath $p) -and ($src.TrimEnd('\') -ne $dest)) { Copy-Item -LiteralPath $p -Destination $dest -Recurse -Force }
}

# 5. Shortcuts: Start menu, and start with Windows (hidden by the clock).
$shell = New-Object -ComObject WScript.Shell
foreach ($pair in @(@($appLink, ''), @($runLink, ' --background'))) {
    $l = $shell.CreateShortcut($pair[0])
    $l.TargetPath = $pyw
    $l.Arguments = '"' + (Join-Path $dest 'MixAmpApp.pyw') + '"' + $pair[1]
    $l.WorkingDirectory = $dest
    $l.Description = 'MixAmp Control'
    $l.IconLocation = (Join-Path $dest 'mixamp.ico') + ',0'
    $l.Save()
}
Say "Installed in $dest. Your data stays in $data."
Start-Process -FilePath $pyw -ArgumentList ('"' + (Join-Path $dest 'MixAmpApp.pyw') + '"') -WorkingDirectory $dest
Say 'MixAmp Control is starting.'
