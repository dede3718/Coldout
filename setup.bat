@echo off
rem One-time setup: installs what Coldout needs and puts a Coldout shortcut on the Desktop.
rem Safe to run again (for example after an update).
title Coldout setup
cd /d "%~dp0"

echo.
echo  Coldout setup
echo  =============
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo  Python was not found.
    echo  Install Python 3.13 from https://www.python.org/downloads/ and tick
    echo  "Add python.exe to PATH" on the first screen of the installer. Then run this file again.
    echo.
    pause
    exit /b 1
)

python -c "import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)"
if errorlevel 1 (
    echo  Coldout needs Python 3.13 or newer. This PC has:
    python --version
    echo  Install Python 3.13 from https://www.python.org/downloads/ and run this file again.
    echo.
    pause
    exit /b 1
)

echo  Installing the libraries Coldout uses (this can take a minute)...
python -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo.
    echo  The installation failed. Check your internet connection and run this file again.
    echo.
    pause
    exit /b 1
)

echo.
echo  Creating the Coldout shortcut...
rem COLDOUT_SHORTCUT_DIR lets a test put the shortcut somewhere else than the Desktop.
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$dir = if ($env:COLDOUT_SHORTCUT_DIR) { $env:COLDOUT_SHORTCUT_DIR } else { [Environment]::GetFolderPath('Desktop') };" ^
  "$s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $dir 'Coldout.lnk'));" ^
  "$s.TargetPath = (python -c 'import sys; print(sys.base_prefix)') + '\pythonw.exe';" ^
  "$s.Arguments = [char]34 + (Join-Path '%~dp0' 'Coldout.pyw') + [char]34; $s.WorkingDirectory = '%~dp0';" ^
  "$s.IconLocation = (Join-Path '%~dp0' 'coldout.ico') + ',0'; $s.WindowStyle = 1; $s.Save()"
if errorlevel 1 (
    echo  Couldn't create the shortcut. You can start Coldout by double-clicking run.bat instead.
)

echo.
echo  Done. Start Coldout with the "Coldout" shortcut on your Desktop (or run.bat).
echo  It opens in its own window. Then go to Settings to add your API keys.
echo.
pause
