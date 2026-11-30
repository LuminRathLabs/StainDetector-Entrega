# -*- coding: utf-8 -*-
"""
Garbage Collector para ManchasGuida.

Este módulo se encarga de la limpieza automática de archivos obsoletos o temporales
generados por la aplicación para evitar el crecimiento indefinido del uso de disco.

Archivos y directorios gestionados:
1. data/runtime/ (captures, metadata, snapshots)
2. config/logs/ (archivos de traza de rendimiento)
3. runs/ (salidas de YOLO) -> ¡NO SE BORRAN! (Gestionado externamente o críticos)

Configuración:
Las variables globales al inicio del archivo definen los tiempos de retención.
"""

import os
import json
import shutil
import time
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path

# ==============================================================================
# CONFIGURACIÓN DE RETENCIÓN (CONFIGURABLE POR EL USUARIO)
# ==============================================================================

# Días para retener carpetas de 'runs/' (YOLO ultralytics)
# Se borrarán las carpetas de entrenamiento/inferencia más antiguas que esto.
# RETENTION_DAYS_RUNS = 7  <-- DESACTIVADO POR PETICIÓN DE USUARIO

# Días para retener datos de tiempo de ejecución en 'data/runtime/'
# REDUCIDO A 3 DÍAS POR DEFECTO + LIMITE DE TAMAÑO
RETENTION_DAYS_RUNTIME = 3

# Minutos para retener archivos temporales en data/runtime/rtsp_sessions/
RETENTION_MINUTES_RTSP_TMP = 2

# Ventana de gracia antes de borrar sesiones cuyo PID ya no existe
RTSP_ORPHAN_GRACE_SECONDS = 5 * 60

# Tamaño máximo permitido para 'data/runtime/' en GB
MAX_RUNTIME_SIZE_GB = 6.0

# Días para retener logs de rendimiento en 'config/logs/'
RETENTION_DAYS_LOGS = 7

# Intervalo de ejecución del recolector de basura (en minutos)
GARBAGE_COLLECTOR_INTERVAL_MINUTES = 10

# ==============================================================================
# LOGGER INTERNO
# ==============================================================================

LOGGER = logging.getLogger("GarbageCollector")
if not LOGGER.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(asctime)s][GC] %(message)s", "%H:%M:%S"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)

# ==============================================================================
# LÓGICA DE LIMPIEZA
# ==============================================================================

def get_base_dir() -> Path:
    """Obtiene el directorio base del proyecto (asumiendo que este script está en app/)."""
    # Este script está en app/garbage_collector.py -> base del proyecto es app/../
    return Path(__file__).parent.parent.resolve()

# def cleanup_runs_folder(base_dir: Path, retention_days: int) -> int:
#     """Limpia carpetas antiguas generadas por YOLO en runs/."""
#     # ... (ELIMINADO: Los runs son críticos y no deben borrarse)
#     return 0

def get_dir_size(path: Path) -> int:
    """Calcula el tamaño total de un directorio en bytes."""
    total_size = 0
    try:
        for p in path.rglob('*'):
            if p.is_file():
                total_size += p.stat().st_size
    except Exception:
        pass
    return total_size

def get_dir_size_gb(path: Path) -> float:
    return get_dir_size(path) / (1024 * 1024 * 1024)

def _coerce_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)

def _read_json_dict(path: Path) -> dict | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict):
            return payload
    except Exception:
        return None
    return None

def _is_process_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    except Exception:
        return True
    return True

def cleanup_rtsp_sessions(base_dir: Path, retention_days: int) -> int:
    """Limpia archivos huérfanos/obsoletos en data/runtime/rtsp_sessions/."""
    sessions_dir = base_dir / "data" / "runtime" / "rtsp_sessions"
    if not sessions_dir.exists() or not sessions_dir.is_dir():
        return 0

    count = 0
    now = time.time()
    cutoff_old_json = now - (retention_days * 86400)
    cutoff_tmp = now - (RETENTION_MINUTES_RTSP_TMP * 60)
    cutoff_orphan = now - RTSP_ORPHAN_GRACE_SECONDS

    for file_path in sessions_dir.iterdir():
        if not file_path.is_file():
            continue

        try:
            mtime = file_path.stat().st_mtime
        except Exception:
            continue

        suffix = file_path.suffix.lower()
        delete_reason = ""

        if suffix == ".tmp":
            # Deben ser efimeros; si quedaron, son residuos de escritura atomica fallida.
            if mtime < cutoff_tmp:
                delete_reason = f"tmp huerfano (>{RETENTION_MINUTES_RTSP_TMP} min)"

        elif suffix == ".json":
            if mtime < cutoff_old_json:
                delete_reason = f"sesion obsoleta (>{retention_days} dias)"
            else:
                payload = _read_json_dict(file_path)
                if payload is None:
                    if mtime < cutoff_tmp:
                        delete_reason = "json invalido"
                else:
                    try:
                        pid = int(payload.get("pid", 0))
                    except Exception:
                        pid = 0
                    if pid > 0 and not _is_process_alive(pid):
                        updated_at = _coerce_float(payload.get("updated_at", 0.0), 0.0)
                        last_touch = max(mtime, updated_at)
                        if last_touch < cutoff_orphan:
                            delete_reason = f"sesion huerfana (pid={pid})"

        if not delete_reason:
            continue

        try:
            file_path.unlink()
            count += 1
            LOGGER.info(f"Eliminando rtsp_sessions/{file_path.name}: {delete_reason}")
        except Exception as e:
            LOGGER.error(f"Error borrando {file_path}: {e}")

    return count

def cleanup_runtime_data(base_dir: Path, retention_days: int) -> int:
    """
    Limpia carpetas de sesión antiguas en data/runtime/.
    Aplica dos criterios:
    1. Antigüedad: Elimina todo lo mayor a retention_days.
    2. Tamaño: Si tras el paso 1 sigue superando MAX_RUNTIME_SIZE_GB,
       elimina las sesiones más antiguas hasta entrar en cuota.
    """
    runtime_dir = base_dir / "data" / "runtime"
    if not runtime_dir.exists():
        return 0

    count = 0
    cutoff_time = time.time() - (retention_days * 86400)
    
    # 1. Recopilar todas las carpetas de sesión candidatas a eliminación
    #    Estructura: data/runtime/{subdir}/{instance_id}
    subdirs = ["captures", "metadata", "snapshots"]
    
    # Mapeo: instance_path -> mtime
    # Nota: Una misma sesión puede tener carpetas en captures, metadata, etc.
    # Pero aquí vamos a tratar cada carpeta individualmente por simplicidad y seguridad.
    all_session_folders = []

    for subdir_name in subdirs:
        subdir_path = runtime_dir / subdir_name
        if subdir_path.exists() and subdir_path.is_dir():
            for instance_path in subdir_path.iterdir():
                if instance_path.is_dir():
                    try:
                        mtime = instance_path.stat().st_mtime
                        all_session_folders.append((instance_path, mtime))
                    except Exception:
                        pass

    # 2. Paso 1: Eliminar por antigüedad
    remaining_folders = []
    for instance_path, mtime in all_session_folders:
        if mtime < cutoff_time:
            try:
                LOGGER.info(f"Eliminando sesión caducada (>{retention_days}d): {instance_path.name}")
                shutil.rmtree(instance_path)
                count += 1
            except Exception as e:
                LOGGER.error(f"Error limpiando {instance_path}: {e}")
        else:
            remaining_folders.append((instance_path, mtime))

    # 3. Paso 2: Verificar tamaño total y limpiar por cuota si es necesario
    try:
        current_size_gb = get_dir_size_gb(runtime_dir)
        if current_size_gb > MAX_RUNTIME_SIZE_GB:
            LOGGER.warning(f"Tamaño de runtime ({current_size_gb:.2f} GB) excede el límite ({MAX_RUNTIME_SIZE_GB} GB). Iniciando limpieza por cuota...")
            
            # Ordenar por antigüedad (más viejo primero)
            remaining_folders.sort(key=lambda x: x[1])
            
            for instance_path, mtime in remaining_folders:
                if current_size_gb <= MAX_RUNTIME_SIZE_GB:
                    break
                
                # Calcular tamaño de esta carpeta para restar
                folder_size_gb = get_dir_size_gb(instance_path)
                
                try:
                    LOGGER.info(f"Eliminando sesión por cuota: {instance_path.name} ({folder_size_gb:.4f} GB)")
                    shutil.rmtree(instance_path)
                    count += 1
                    current_size_gb -= folder_size_gb
                except Exception as e:
                    LOGGER.error(f"Error limiando {instance_path}: {e}")
            
            LOGGER.info(f"Tamaño final tras limpieza: {current_size_gb:.2f} GB")
    
    except Exception as e:
        LOGGER.error(f"Error en limpieza por tamaño: {e}")

    return count

def cleanup_logs(base_dir: Path, retention_days: int) -> int:
    """Limpia logs antiguos en config/logs/."""
    # Intentar ubicar config/logs relative a la estructura
    # Si este script está en app/, config/ está en ../config
    logs_dir = base_dir / "config" / "logs"
    
    if not logs_dir.exists():
        return 0

    count = 0
    cutoff_time = time.time() - (retention_days * 86400)

    for log_file in logs_dir.glob("*.log"):
        try:
            mtime = log_file.stat().st_mtime
            if mtime < cutoff_time:
                LOGGER.info(f"Eliminando log obsoleto: {log_file}")
                log_file.unlink()
                count += 1
        except Exception as e:
            LOGGER.error(f"Error borrando log {log_file}: {e}")
            
    return count

def run_garbage_collection() -> None:
    """Ejecuta todos los procesos de limpieza."""
    LOGGER.info("Iniciando Garbage Collector...")
    base_dir = get_base_dir()
    cwd = Path.cwd()
    
    try:
        # Limpiar runs/ -> DESACTIVADO
        # deleted_runs = cleanup_runs_folder(base_dir, RETENTION_DAYS_RUNS)
        # if cwd != base_dir:
        #     deleted_runs += cleanup_runs_folder(cwd, RETENTION_DAYS_RUNS)

        # if deleted_runs > 0:
        #     LOGGER.info(f"Limpieza de runs/: {deleted_runs} carpetas eliminadas (>{RETENTION_DAYS_RUNS} días).")
        
        deleted_rtsp_sessions = cleanup_rtsp_sessions(base_dir, RETENTION_DAYS_RUNTIME)
        if deleted_rtsp_sessions > 0:
            LOGGER.info(f"Limpieza de rtsp_sessions/: {deleted_rtsp_sessions} archivos eliminados.")

        deleted_runtime = cleanup_runtime_data(base_dir, RETENTION_DAYS_RUNTIME)
        if deleted_runtime > 0:
            LOGGER.info(f"Limpieza de data/runtime/: {deleted_runtime} carpetas de sesión eliminadas (>{RETENTION_DAYS_RUNTIME} días).")
        
        deleted_logs = cleanup_logs(base_dir, RETENTION_DAYS_LOGS)
        if deleted_logs > 0:
            LOGGER.info(f"Limpieza de config/logs/: {deleted_logs} archivos eliminados (>{RETENTION_DAYS_LOGS} días).")
            
    except Exception as e:
        LOGGER.error(f"Excepción general en Garbage Collector: {e}")
        
    LOGGER.info("Garbage Collector finalizado.")

# ==============================================================================
# GESTIÓN DE HILO Y PROGRAMACIÓN
# ==============================================================================

_GC_THREAD: threading.Thread | None = None
_STOP_EVENT = threading.Event()

def _gc_loop():
    """Bucle del hilo que ejecuta el GC periódicamente."""
    # Ejecutar inmediatamente al inicio (dar unos segundos de cortesía para no competir en arranque)
    if not _STOP_EVENT.wait(5.0):
        # Ejecución inicial
        run_garbage_collection()
    
    while not _STOP_EVENT.is_set():
        # Esperar intervalo
        if _STOP_EVENT.wait(GARBAGE_COLLECTOR_INTERVAL_MINUTES * 60):
            break
        # Ejecutar periódicamente
        run_garbage_collection()

def start_garbage_collector():
    """Inicia el Garbage Collector en un hilo en segundo plano."""
    global _GC_THREAD
    if _GC_THREAD is not None and _GC_THREAD.is_alive():
        LOGGER.warning("Garbage Collector ya está en ejecución.")
        return

    _STOP_EVENT.clear()
    _GC_THREAD = threading.Thread(target=_gc_loop, name="GarbageCollectorThread", daemon=True)
    _GC_THREAD.start()
    LOGGER.info(f"Garbage Collector iniciado (hilo secundario). Intervalo: {GARBAGE_COLLECTOR_INTERVAL_MINUTES} min.")

def stop_garbage_collector():
    """Detiene el hilo del Garbage Collector."""
    global _GC_THREAD
    if _GC_THREAD:
        _STOP_EVENT.set()
        _GC_THREAD.join(timeout=2.0)
        _GC_THREAD = None
        LOGGER.info("Garbage Collector detenido.")

if __name__ == "__main__":
    # Prueba manual
    print("Modo prueba manual de Garbage Collector")
    logging.basicConfig(level=logging.INFO)
    run_garbage_collection()
