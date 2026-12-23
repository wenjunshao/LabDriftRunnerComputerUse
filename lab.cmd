@echo off
setlocal
python "%~dp0lab.py" %*
exit /b %errorlevel%
