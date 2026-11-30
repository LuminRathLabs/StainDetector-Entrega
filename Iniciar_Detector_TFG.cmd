@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo No se encuentra el entorno Python. Ejecuta Instalar_Dependencias_TFG.cmd.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" "app\launch_local.py" %*
if errorlevel 1 (
  echo El detector se ha cerrado con un error. Conserva esta ventana para ver el detalle.
  pause
)
