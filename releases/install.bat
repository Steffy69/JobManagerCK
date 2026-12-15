@echo off
setlocal
echo ============================================
echo  Installing Job Manager CK
echo ============================================
echo.

set "BASE_URL=https://github.com/Steffy69/JobManagerCK/releases/latest/download"
set "INSTALL_DIR=%LOCALAPPDATA%\JobManagerCK"
set "EXE=%INSTALL_DIR%\JobManager.exe"
set "BACKUP=%INSTALL_DIR%\JobManager.exe.bak"
set "LEGACY_DIR=C:\Program Files\JobManagerCK"
set "DESKTOP=%USERPROFILE%\Desktop"
set "SHORTCUT=%DESKTOP%\Job Manager CK.lnk"
set "TEMP_DOWNLOAD=%TEMP%\JobManager_v21_download.exe"
set "TEMP_MANIFEST=%TEMP%\jobmanager-manifest.json"
set "SOURCE="

rem Always the latest GitHub release. The exe must match the SHA-256 in the
rem release manifest (the app itself also checks the Ed25519 signature on updates).
echo Downloading the latest release from GitHub...
if exist "%TEMP_DOWNLOAD%" del /f /q "%TEMP_DOWNLOAD%" >nul 2>&1
if exist "%TEMP_MANIFEST%" del /f /q "%TEMP_MANIFEST%" >nul 2>&1
powershell -NoProfile -Command "try { $ProgressPreference='SilentlyContinue'; Invoke-WebRequest -Uri '%BASE_URL%/jobmanager-manifest.json' -OutFile '%TEMP_MANIFEST%' -UseBasicParsing; Invoke-WebRequest -Uri '%BASE_URL%/JobManager.exe' -OutFile '%TEMP_DOWNLOAD%' -UseBasicParsing; $m = Get-Content -Raw '%TEMP_MANIFEST%' | ConvertFrom-Json; $h = (Get-FileHash '%TEMP_DOWNLOAD%' -Algorithm SHA256).Hash.ToLower(); if ($m.product -ne 'jobmanagerck' -or $h -ne $m.sha256) { Write-Host 'The download does not match the release manifest.'; exit 2 }; Write-Host ('Version ' + $m.version + ', SHA-256 checked.'); exit 0 } catch { Write-Host $_.Exception.Message; exit 1 }"
if errorlevel 1 (
    if exist "%TEMP_DOWNLOAD%" del /f /q "%TEMP_DOWNLOAD%" >nul 2>&1
    echo.
    echo ERROR: Could not get a checked JobManager.exe from GitHub.
    echo Check the internet connection and try again. If it stays, tell Stefan.
    pause
    exit /b 1
)
set "SOURCE=%TEMP_DOWNLOAD%"
echo Download complete.

echo.

echo Stopping any running Job Manager CK instances...
taskkill /IM JobManager.exe /F >nul 2>&1
timeout /t 1 /nobreak >nul

if exist "%LEGACY_DIR%\JobManager.exe" (
    echo Found old install in Program Files - removing...
    rmdir /s /q "%LEGACY_DIR%" >nul 2>&1
    if exist "%LEGACY_DIR%" (
        echo WARNING: Could not remove %LEGACY_DIR%
        echo You may need to delete it manually ^(requires admin^).
    )
)

echo Creating install directory at %INSTALL_DIR%...
if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"

if exist "%EXE%" (
    echo Backing up previous version to JobManager.exe.bak...
    copy /y "%EXE%" "%BACKUP%" >nul
)

echo Copying JobManager.exe to %INSTALL_DIR%...
copy /y "%SOURCE%" "%EXE%"
if errorlevel 1 (
    echo.
    echo ERROR: Copy failed.
    echo - If the file is locked, close Job Manager CK and try again.
    echo - If permission denied, right-click install.bat and Run as Administrator.
    pause
    exit /b 1
)

if exist "%TEMP_DOWNLOAD%" del /f /q "%TEMP_DOWNLOAD%" >nul 2>&1
if exist "%TEMP_MANIFEST%" del /f /q "%TEMP_MANIFEST%" >nul 2>&1

echo Removing stale desktop shortcut...
if exist "%SHORTCUT%" del /f /q "%SHORTCUT%"

echo Creating desktop shortcut...
powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut('%SHORTCUT%'); $sc.TargetPath = '%EXE%'; $sc.WorkingDirectory = '%INSTALL_DIR%'; $sc.Description = 'Job Manager CK v2.1'; $sc.Save()"
if errorlevel 1 (
    echo WARNING: Shortcut creation failed. You can launch manually from %EXE%
)

echo.
echo ============================================
echo  Job Manager CK v2.1 installed successfully
echo  Location: %EXE%
echo  Shortcut: %SHORTCUT%
echo ============================================
echo.
pause
endlocal
