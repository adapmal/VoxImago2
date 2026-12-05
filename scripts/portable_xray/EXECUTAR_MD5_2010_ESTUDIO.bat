@echo off
chcp 65001 >nul
echo Iniciando Conferencia de MD5 (2010 - 100%% somente leitura)...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0RaioX_MD5_Lista.ps1" -ListPath "%~dp0lista_extras_2010_PCPP_Estudio.txt"
echo.
pause
