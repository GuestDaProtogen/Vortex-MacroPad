@echo off
rem Builds "Vortex Macro Pad.exe" next to this file, using VortexMacroPad.spec.
rem Needs the packages listed at the top of App.py, plus:  python -m pip install pyinstaller discord.py
rem Build files go to %TEMP%\vortex-build so the repo stays clean.
rem   build_exe.bat            build and replace "Vortex Macro Pad.exe"
rem   build_exe.bat --no-copy  build only (result in %TEMP%\vortex-build\dist)
setlocal
set "HERE=%~dp0"
set "OUT=%TEMP%\vortex-build"

python -m PyInstaller --noconfirm --clean --distpath "%OUT%\dist" --workpath "%OUT%\work" "%HERE%VortexMacroPad.spec"
if errorlevel 1 (
  echo Build failed.
  exit /b 1
)
if /i "%~1"=="--no-copy" (
  echo Built: %OUT%\dist\Vortex Macro Pad.exe
  exit /b 0
)
copy /y "%OUT%\dist\Vortex Macro Pad.exe" "%HERE%Vortex Macro Pad.exe" >nul || exit /b 1
echo Built: %HERE%Vortex Macro Pad.exe
