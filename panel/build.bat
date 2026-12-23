@echo off
rem Requires Visual Studio (C++) and the Windows SDK
setlocal
for /f "usebackq delims=" %%i in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -property installationPath`) do set VS=%%i
set "PATH=%PATH%;%ProgramFiles(x86)%\Microsoft Visual Studio\Installer"
call "%VS%\VC\Auxiliary\Build\vcvars64.bat" >nul || exit /b 1
cd /d "%~dp0"
if not exist build mkdir build
set OPT=/nologo /utf-8 /std:c++17 /O2 /W4 /wd4100 /EHsc /MT /DUNICODE /D_UNICODE
cl %OPT% /LD panel.cpp /Fobuild\ /Fe:build\SelectCutoutPanel.aux2 /link user32.lib gdi32.lib ole32.lib comctl32.lib || exit /b 1
if exist test_panel.cpp cl %OPT% test_panel.cpp /Fobuild\ /Fe:build\test_panel.exe /link user32.lib gdi32.lib gdiplus.lib ole32.lib || exit /b 1
