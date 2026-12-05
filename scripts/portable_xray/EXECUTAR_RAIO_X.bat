@echo off
chcp 65001 >nul
echo Iniciando Raio-X Portatil (100%% somente leitura)...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0RaioX_Pastas_Sufixos.ps1"
echo.
pause
