@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" py -3.12 -m venv .venv
if errorlevel 1 goto error
".venv\Scripts\python.exe" -m pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu124
if errorlevel 1 goto error
".venv\Scripts\python.exe" -m pip install -r requirements-local.txt
if errorlevel 1 goto error
".venv\Scripts\python.exe" -m pip check
if errorlevel 1 goto error
echo Instalacion terminada. Ejecuta Iniciar_Detector_TFG.cmd.
pause
exit /b 0
:error
echo La instalacion no ha terminado. Revisa el error anterior.
pause
exit /b 1
