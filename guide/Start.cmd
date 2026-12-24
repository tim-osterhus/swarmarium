@echo off
rem Runs setup.py with an installed Python that this kit fits, and passes every argument on. Changes nothing itself.
rem Waits for a key only when opened by double-click, without arguments.
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
rem A program in this folder is never taken for an installed one.
set "NoDefaultCurrentDirectoryInExePath=1"
set "found="
set "fits="
call :try py -3
for /d %%D in (
  "%LOCALAPPDATA%\Programs\Python\Python3*"
  "%ProgramFiles%\Python3*"
  "%LOCALAPPDATA%\Python\pythoncore-3.*"
  "%SystemDrive%\Python3*"
) do call :try "%%~D\python.exe"
for /f "delims=" %%P in ('where $PATH:python.exe 2^>nul') do call :try "%%P"
if defined found goto open
echo Python was not found. Nothing was installed or changed.
echo Get it from https://www.python.org/downloads/ and run Start again. GUIDE.md lists the versions that fit.
if "%~1"=="" pause
exit /b 1
:open
%found% -IB setup.py %*
set "result=%errorlevel%"
if "%~1"=="" pause
exit /b %result%

rem Keeps the first Python that fits, or else the last one that runs, so setup.py can say why it does not fit.
:try
if defined fits exit /b
%* -IB -c "" >nul 2>nul || exit /b
set found=%*
%* -IB setup.py verify >nul 2>nul && set "fits=1"
exit /b
