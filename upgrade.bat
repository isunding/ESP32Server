@echo off
chcp 65001 >nul
rem 批量升级 S3 板，参数原样传给 upgrade.py
rem 例：upgrade.bat 10.0.0.216  /  upgrade.bat --dry-run
python "%~dp0esp32-s3\scripts\upgrade.py" %*
if "%~1"=="" pause
