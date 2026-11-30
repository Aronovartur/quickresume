@echo off
rem deploy-local-windows.bat — double-click this file in File Explorer to
rem run QuickResume on Windows. It just hands off to the PowerShell script
rem next to it, bypassing execution-policy restrictions for this run only
rem (nothing is changed system-wide).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy-local-windows.ps1"
pause
