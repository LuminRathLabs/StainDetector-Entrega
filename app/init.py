# -*- coding: utf-8 -*-
"""
init.py - Punto de entrada principal para el Software MRB - Manchas Guida.
Versión V4 - Diseño Premium State-of-the-Art con Splash Screen.
"""

import os
import sys
import argparse
import queue
import threading
import signal
import tkinter as tk
from tkinter import ttk
import logging
import traceback
import time
import math
import atexit
import faulthandler
from PIL import Image, ImageTk

# Configuración de logging
logging.basicConfig(level=logging.INFO)
LOGGER = logging.getLogger("Launcher")
RESTART_REQUEST_ENV_KEY = "MRB_RESTART_REQUEST_ID"

# Asegurar que el directorio 'app' esté en el path para importaciones relativas
current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.append(current_dir)


def _parse_cli_args(argv=None):
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--autostart-detector", action="store_true")
    parser.add_argument("--autostart-delay-ms", type=int, default=1500)
    parser.add_argument("--restart-request-id", default="")
    ns, _unknown = parser.parse_known_args(argv)
    delay_ms = int(ns.autostart_delay_ms if ns.autostart_delay_ms is not None else 1500)
    if delay_ms < 0:
        delay_ms = 0
    return {
        "autostart_detector": bool(ns.autostart_detector),
        "autostart_delay_ms": delay_ms,
        "restart_request_id": str(ns.restart_request_id or "").strip(),
    }

class SplashScreen:
    """Pantalla de carga con estética ultra-premium y detalles granulares."""
    def __init__(self, root):
        self.root = root
        self.window = tk.Toplevel(root)
        self.window.attributes("-topmost", True)
        self.window.attributes("-alpha", 0.0) 
        self.window.overrideredirect(True)
        
        self.current_val = 0 # Para animación fluida
        self.target_val = 0
        self._progress_job = None
        
        # Dimensiones masivas con altura extra para visibilidad total
        self.width, self.height = 1000, 900
        sw = self.window.winfo_screenwidth()
        sh = self.window.winfo_screenheight()
        x = (sw - self.width) // 2
        y = (sh - self.height) // 2
        self.window.geometry(f"{self.width}x{self.height}+{x}+{y}")
        self.window.configure(bg="#020617") # Slate 950 (Oscuro profundo)

        # Contenedor principal con borde de cristal (Glassmorphism sutil)
        self.container = tk.Frame(self.window, bg="#020617", 
                                  highlightthickness=1, 
                                  highlightbackground="#1e293b")
        self.container.pack(fill=tk.BOTH, expand=True)

        # Línea de acento superior (Sutil detalle de diseño)
        self.accent_line = tk.Frame(self.container, bg="#3b82f6", height=2)
        self.accent_line.pack(fill=tk.X)

        # Botones de control (Cerrar / Minimizar) - Estética Premium
        self.control_frame = tk.Frame(self.container, bg="#020617")
        self.control_frame.place(relx=1.0, y=5, x=-5, anchor="ne")

        def on_hover_min(e): self.min_btn.config(bg="#1e293b", fg="white")
        def on_leave_min(e): self.min_btn.config(bg="#020617", fg="#94a3b8")
        def on_hover_close(e): self.close_btn.config(bg="#e11d48", fg="white")
        def on_leave_close(e): self.close_btn.config(bg="#020617", fg="#94a3b8")

        # Botón Minimizar
        self.min_btn = tk.Label(self.control_frame, text=" ─ ", fg="#94a3b8", bg="#020617", 
                                font=("Segoe UI", 10, "bold"), cursor="hand2", padx=8, pady=2)
        self.min_btn.pack(side=tk.LEFT, padx=1)
        self.min_btn.bind("<Enter>", on_hover_min)
        self.min_btn.bind("<Leave>", on_leave_min)
        self.min_btn.bind("<Button-1>", lambda e: self.root.iconify())

        # Botón Cerrar
        self.close_btn = tk.Label(self.control_frame, text=" ✕ ", fg="#94a3b8", bg="#020617", 
                                  font=("Segoe UI", 10, "bold"), cursor="hand2", padx=10, pady=2)
        self.close_btn.pack(side=tk.LEFT, padx=1)
        self.close_btn.bind("<Enter>", on_hover_close)
        self.close_btn.bind("<Leave>", on_leave_close)
        self.close_btn.bind("<Button-1>", lambda e: sys.exit(0))

        # Logo central (Masivo y Ultra-Premium)
        try:
            # Intentar cargar la nueva imagen premium (generada localmente)
            logo_path = os.path.join(current_dir, "..", "resources", "icons", "ImagenParaInit3.png")
            if not os.path.exists(logo_path):
                # Fallback secundario por si acaso
                logo_path = os.path.join(current_dir, "..", "resources", "icons", "ImagenParaInit3.png")

            if os.path.exists(logo_path):
                img = Image.open(logo_path)
                # Cálculo de tamaño manteniendo proporción (Formato Gigante)
                base_width = 850
                w_percent = (base_width / float(img.size[0]))
                h_size = int((float(img.size[1]) * float(w_percent)))
                img = img.resize((base_width, h_size), Image.LANCZOS)
                
                self.logo_img = ImageTk.PhotoImage(img)
                self.logo_label = tk.Label(self.container, image=self.logo_img, bg="#020617")
                self.logo_label.pack(pady=(30, 5))
            else:
                # Fallback extremo: Texto premium directo
                tk.Label(self.container, text="StainDetector", fg="#3b82f6", bg="#020617", 
                         font=("Segoe UI", 52, "bold")).pack(pady=40)
        except Exception as e:
            LOGGER.error(f"Error en el logo del splash: {e}")
            tk.Label(self.container, text="StainDetector", fg="white", bg="#020617", 
                     font=("Segoe UI", 32)).pack(pady=50)

        # Subtítulo Industrial
        tk.Label(self.container, text="SOFTWARE DE INSPECCIÓN MRB • IA VISION", 
                 fg="#475569", bg="#020617", font=("Segoe UI Semibold", 9)).pack()
        # Mensaje de estado principal (Tipografía nítida)
        self.status_text = tk.StringVar(value="Inicializando Sistema...")
        self.status_label = tk.Label(self.container, textvariable=self.status_text, 
                                     fg="#f1f5f9", bg="#020617", 
                                     font=("Segoe UI", 16, "bold"))
        self.status_label.pack(pady=(20, 2))

        # Detalle granular (Sub-estado en color slate-400)
        self.detail_text = tk.StringVar(value="Preparando motores de detección...")
        self.detail_label = tk.Label(self.container, textvariable=self.detail_text, 
                                     fg="#94a3b8", bg="#020617", 
                                     font=("Segoe UI", 10, "italic"))
        self.detail_label.pack(pady=(0, 15))

        # Progress bar temática: Bobina de acero (Versión Artística)
        self.progress_width = 850
        self.canvas_height = 120
        self.progress_canvas = tk.Canvas(self.container, width=self.progress_width + 100, height=self.canvas_height, 
                                         bg="#020617", highlightthickness=0, bd=0)
        self.progress_canvas.pack(pady=0)
        
        # Pista de fondo (Sombra interna)
        self.progress_canvas.create_rectangle(110, 85, self.progress_width + 50, 95, fill="#0f172a", outline="")

        # Chapa/Lámina con capas de detalle
        self.sheet_start_x = 110
        # 1. Glow exterior (más potente para banda ancha)
        self.sheet_glow = self.progress_canvas.create_rectangle(self.sheet_start_x, 75, self.sheet_start_x, 105, fill="#1d4ed8", outline="", stipple="gray25")
        # 2. Sombra proyectada profunda
        self.sheet_shadow = self.progress_canvas.create_rectangle(self.sheet_start_x, 101, self.sheet_start_x, 108, fill="#000000", outline="", stipple="gray50")
        # 3. Cuerpo metálico ancha (Banda Industrial)
        self.sheet = self.progress_canvas.create_rectangle(self.sheet_start_x, 80, self.sheet_start_x, 100, fill="#94a3b8", outline="#cbd5e1")
        # 3.1. Brillo central (Efecto cromo)
        self.sheet_glare = self.progress_canvas.create_rectangle(self.sheet_start_x, 82, self.sheet_start_x, 84, fill="#f8fafc", outline="")
        self.sheet_shade = self.progress_canvas.create_rectangle(self.sheet_start_x, 96, self.sheet_start_x, 99, fill="#475569", outline="")
        
        # 4. Capas para texturizado y manchas
        self.manchas = [] 
        self.detecciones = [] 
        self.labels = [] # Etiquetas de texto (Aceite/Óxido...)
        
        # 5. Escáner Láser (Efecto neón)
        self.laser_ray = self.progress_canvas.create_line(150, 80, 150, 100, fill="#60a5fa", width=2)
        self.laser_glow = self.progress_canvas.create_line(150, 80, 150, 100, fill="#3b82f6", width=4, stipple="gray50")
        
        # 6. Telemetría de Inspección (Ficticia pero realista)
        self.telemetry_text = self.progress_canvas.create_text(self.progress_width - 100, 110, text="SCAN_READY", 
                                                              fill="#475569", font=("Consolas", 8))
        
        # Cargar imagen de bobina (Circular Frontal)
        try:
            coil_path = os.path.join(current_dir, "..", "resources", "icons", "steel_coil_circular.png")
            if os.path.exists(coil_path):
                img = Image.open(coil_path).convert("RGBA")
                # Limpieza inteligente del checkerboard (píxeles blancos y grises claros)
                datas = img.getdata()
                newData = []
                for item in datas:
                    # Si el pixel es muy transparente
                    if item[3] < 20:
                        newData.append((0, 0, 0, 0))
                        continue
                    
                    # Detectar si es un color de "checkerboard" (R, G y B son muy similares y brillantes)
                    r, g, b = item[0], item[1], item[2]
                    is_checker = False
                    if r > 180 and g > 180 and b > 180:
                        # Si R, G y B están muy cerca entre sí (es un blanco/gris neutro)
                        if abs(r - g) < 5 and abs(g - b) < 5:
                            is_checker = True
                    
                    if is_checker:
                        newData.append((0, 0, 0, 0))
                    else:
                        newData.append(item)
                
                img.putdata(newData)
                self.coil_orig = img.resize((100, 100), Image.LANCZOS)
                self.coil_img = ImageTk.PhotoImage(self.coil_orig)
                # Centrado perfecto
                self.coil_sprite = self.progress_canvas.create_image(75, 55, image=self.coil_img)
                
                # EJE CENTRAL (Estático) - Le da el realismo de giro sobre un punto fijo
                self.progress_canvas.create_oval(70, 50, 80, 60, fill="#1e293b", outline="#334155")
                self.progress_canvas.create_oval(73, 53, 77, 57, fill="#475569", outline="")
            else:
                self.coil_sprite = self.progress_canvas.create_oval(25, 5, 125, 105, fill="#64748b")
        except Exception as e:
            LOGGER.error(f"Error cargando bobina: {e}")
            self.coil_sprite = self.progress_canvas.create_oval(25, 5, 125, 105, fill="#64748b")
        
        # Punto de luz en el origen (donde se dobla la chapa) - Ajustado al centro de la nueva banda
        self.origin_light = self.progress_canvas.create_oval(105, 85, 115, 95, fill="#3b82f6", outline="")

        # Porcentaje estilizado
        self.percent_text = tk.StringVar(value="0%")
        self.percent_label = tk.Label(self.container, textvariable=self.percent_text, 
                                      fg="#3b82f6", bg="#020617", 
                                      font=("Segoe UI", 14, "bold"))
        self.percent_label.pack(pady=(0, 10))

        # Footer sutil
        tk.Label(self.container, text="v1.2.0 • Proceso de Inspección Activo", 
                 fg="#1e293b", bg="#020617", font=("Segoe UI", 8)).pack(side=tk.BOTTOM, pady=10)

        # Iniciar fundido de entrada
        self.fade_in()

    def fade_in(self):
        alpha = self.window.attributes("-alpha")
        if alpha < 1.0:
            self.window.attributes("-alpha", alpha + 0.1)
            self.window.after(15, self.fade_in)

    def update_progress(self, val, msg, detail=""):
        """Actualiza objetivo de progreso y anima en segundo plano (sin bloquear UI)."""
        self.status_text.set(msg)
        if detail:
            self.detail_text.set(detail)

        try:
            target = float(val)
        except Exception:
            return
        target = max(0.0, min(100.0, target))
        if target > self.target_val:
            self.target_val = target
        if self._progress_job is None:
            self._animate_progress()

    def _animate_progress(self):
        diff = self.target_val - self.current_val
        if diff <= 0.01:
            self.current_val = self.target_val
            self._draw_frame(self.current_val)
            self.percent_text.set(f"{int(self.current_val)}%")
            self._progress_job = None
            return

        step = max(0.2, min(2.5, diff * 0.25))
        self.current_val = min(self.target_val, self.current_val + step)
        self._draw_frame(self.current_val)
        self.percent_text.set(f"{int(self.current_val)}%")
        self._progress_job = self.window.after(16, self._animate_progress)

    def _draw_frame(self, val):
        """Renderiza un frame con telemetría y clasificación de manchas."""
        import random
        target_x = self.sheet_start_x + (val / 100) * (self.progress_width - 80)
        
        # 1. Actualizar Lámina y Elementos Base (Banda Ancha)
        self.progress_canvas.coords(self.sheet_glow, self.sheet_start_x, 75, target_x, 105)
        self.progress_canvas.coords(self.sheet_shadow, self.sheet_start_x, 102, target_x, 108)
        self.progress_canvas.coords(self.sheet, self.sheet_start_x, 80, target_x, 100)
        self.progress_canvas.coords(self.sheet_glare, self.sheet_start_x, 82, target_x, 84)
        self.progress_canvas.coords(self.sheet_shade, self.sheet_start_x, 96, target_x, 99)
        
        # 2. Mover Escáner Láser (Ajustado al nuevo ancho)
        laser_pos = min(target_x, self.sheet_start_x + 150)
        self.progress_canvas.coords(self.laser_ray, laser_pos, 78, laser_pos, 102)
        self.progress_canvas.coords(self.laser_glow, laser_pos, 75, laser_pos, 105)
        
        # 3. Generar "Defectos Clasificados"
        if random.random() < 0.05 and target_x > self.sheet_start_x + 30:
            m_x = target_x - 5
            m_y = random.randint(82, 95) # Más área para aparecer
            tipo = random.choice(["ACEITE", "ÓXIDO", "RAYA"])
            color = "#f59e0b" if tipo == "ÓXIDO" else "#ef4444"
            
            # Dibujar mancha
            mancha = self.progress_canvas.create_oval(m_x, m_y, m_x+3, m_y+2, fill="#1e293b", outline="")
            self.manchas.append(mancha)
            
            # Detección e ID de la IA
            box = self.progress_canvas.create_rectangle(m_x-3, m_y-3, m_x+6, m_y+4, outline=color, width=1)
            lbl = self.progress_canvas.create_text(m_x, m_y-8, text=tipo, fill=color, font=("Consolas", 7, "bold"))
            
            self.detecciones.append(box)
            self.labels.append(lbl)
            
            # Desvanecer detección
            self.window.after(400, lambda b=box, l=lbl: [self.progress_canvas.delete(b), self.progress_canvas.delete(l)])

        # 4. Rotar y CONSUMIR Bobina (Efecto físico de vaciado)
        if hasattr(self, 'coil_orig'):
            angle = -(val * 45)
            # Reducir tamaño sutilmente (de 100px a 92px al 100%)
            scale = 100 - (val * 0.08)
            resized = self.coil_orig.resize((int(scale), int(scale)), Image.LANCZOS)
            rotated = resized.rotate(angle, resample=Image.BICUBIC)
            self.coil_img = ImageTk.PhotoImage(rotated)
            self.progress_canvas.itemconfig(self.coil_sprite, image=self.coil_img)
        
        # 5. Telemetría dinámica
        metraje = val * 5.2 # Simulación de metros inspeccionados
        self.progress_canvas.itemconfig(self.telemetry_text, text=f"SCAN_POS: {metraje:.1f}m | T: {time.time()%60:.2f}s")
        
        # 6. Efecto de "Pulso" en la luz de detección
        pulse = 1.0 + 0.3 * math.sin(time.time() * 12)
        self.progress_canvas.coords(self.origin_light, 110 - (4 * pulse), 90 - (4 * pulse), 110 + (4 * pulse), 90 + (4 * pulse))
        
        # Mantener jerarquía visual
        for m in self.manchas: self.progress_canvas.tag_raise(m)
        self.progress_canvas.tag_raise(self.coil_sprite)

    def close(self):
        """Cierre elegante con fundido de salida."""
        self.fade_out()

    def fade_out(self):
        if self._progress_job is not None:
            try:
                self.window.after_cancel(self._progress_job)
            except Exception:
                pass
            self._progress_job = None
        alpha = self.window.attributes("-alpha")
        if alpha > 0.0:
            self.window.attributes("-alpha", alpha - 0.1)
            self.window.after(10, self.fade_out)
        else:
            self.window.destroy()

def load_application(splash, root, startup_opts=None, lifecycle_log=None):
    """Arranque no bloqueante: trabajo pesado en hilo y UI actualizada por eventos."""
    events = queue.Queue()
    startup_opts = startup_opts if isinstance(startup_opts, dict) else {}

    def _push_progress(val, msg, detail=""):
        events.put(("progress", val, msg, detail))

    def _worker_legacy():
        try:
            _push_progress(5, "Configurando Entorno", "Optimizando kernel de ejecución...")
            _push_progress(15, "Configurando Entorno", "Cargando bibliotecas de sistema C++...")

            _push_progress(25, "Enlazando Servicios", "Conectando con Servidor RTSP (MediaMTX)...")
            from utils import ensure_mediamtx_running
            ensure_mediamtx_running()
            _push_progress(35, "Enlazando Servicios", "Streaming Server activo y verificado.")

            _push_progress(40, "Cargando Motor de IA", "Vinculando NumPy y tensores matemáticos...")
            import numpy as np  # noqa: F401

            _push_progress(45, "Cargando Motor de IA", "Preparando visión artificial OpenCV...")
            import cv2  # noqa: F401

            _push_progress(55, "Cargando Motor de IA", "Inicializando PyTorch & CUDA Cores...")
            import torch  # noqa: F401

            _push_progress(65, "Cargando Motor de IA", "Desplegando redes YOLO (Ultralytics)...")
            from ultralytics import YOLO  # noqa: F401

            _push_progress(75, "Cargando Motor de IA", "Cargando lógica de detección MRB...")
            from detect_manchas_gui_rtsp import DetectorGUI, get_resource_path
            events.put(("ready", DetectorGUI, get_resource_path))
        except Exception as exc:
            events.put(("error", exc, traceback.format_exc()))

    def _worker():
        try:
            _push_progress(5, "Configurando Entorno", "Optimizando kernel de ejecucion...")
            _push_progress(15, "Configurando Entorno", "Cargando bibliotecas de sistema C++...")

            _push_progress(25, "Enlazando Servicios", "Conectando con Servidor RTSP (MediaMTX)...")
            from utils import ensure_mediamtx_running
            ensure_mediamtx_running()
            _push_progress(35, "Enlazando Servicios", "Streaming Server activo y verificado.")

            # Optimizado: evitar imports pesados duplicados.
            # detect_manchas_gui_rtsp ya importa NumPy/OpenCV/PyTorch/Ultralytics.
            _push_progress(45, "Cargando Motor de IA", "Inicializando dependencias de vision (NumPy/OpenCV/PyTorch/YOLO)...")
            _push_progress(75, "Cargando Motor de IA", "Cargando logica de deteccion MRB...")
            from detect_manchas_gui_rtsp import DetectorGUI, get_resource_path
            events.put(("ready", DetectorGUI, get_resource_path))
        except BaseException as exc:  # noqa: BLE001
            # Detect_manchas puede lanzar SystemExit si falta una dependencia.
            if isinstance(exc, SystemExit):
                message = str(exc).strip() or "El detector finalizo durante la carga."
                exc = RuntimeError(message)
            events.put(("error", exc, traceback.format_exc()))

    def _handle_boot_error(exc, trace):
        LOGGER.error(f"Error crítico en el arranque: {exc}\n{trace}")
        splash.status_text.set("ERROR CRÍTICO")
        splash.detail_text.set(str(exc)[:120])
        splash.window.configure(bg="#450a0a")
        root.after(4000, root.destroy)

    def _finalize_startup(detector_cls, resource_path_fn):
        try:
            splash.update_progress(85, "Construyendo Interfaz", "Cargando perfiles, iconos y estilos...")
            root.title("Software MRB - Manchas Guida")

            try:
                icon_path = resource_path_fn(os.path.join("..", "resources", "icons", "detectManchasLogo.png"), is_config=False)
                if os.path.exists(icon_path):
                    icon_img = Image.open(icon_path).resize((512, 512), Image.LANCZOS)
                    photo = ImageTk.PhotoImage(icon_img)
                    root.iconphoto(True, photo)
                    root._app_icon = photo
            except Exception:
                pass

            restart_request_id = str(startup_opts.get("restart_request_id", "") or "").strip()
            if restart_request_id:
                os.environ[RESTART_REQUEST_ENV_KEY] = restart_request_id
            else:
                os.environ.pop(RESTART_REQUEST_ENV_KEY, None)
            try:
                app = detector_cls(root)
            finally:
                os.environ.pop(RESTART_REQUEST_ENV_KEY, None)
            root._detector_app = app
            autostart = bool(startup_opts.get("autostart_detector", False))
            autostart_delay = int(startup_opts.get("autostart_delay_ms", 1500) or 1500)
            if restart_request_id:
                LOGGER.info("Launcher invocado con restart_request_id=%s", restart_request_id)
                if callable(lifecycle_log):
                    try:
                        lifecycle_log(f"Launcher restart_request_id={restart_request_id}")
                    except Exception:
                        pass
            if autostart:
                LOGGER.info(
                    "Auto-start detector habilitado (delay=%sms, restart_request_id=%s)",
                    autostart_delay,
                    restart_request_id or "-",
                )
                if callable(lifecycle_log):
                    try:
                        lifecycle_log(
                            f"Auto-start detector habilitado (delay={autostart_delay}ms, restart_request_id={restart_request_id or '-'})"
                        )
                    except Exception:
                        pass

                def _auto_start_detector() -> None:
                    try:
                        app.start()
                        LOGGER.info("Detector auto-iniciado por launcher.")
                        if callable(lifecycle_log):
                            try:
                                lifecycle_log("Detector auto-iniciado por launcher")
                            except Exception:
                                pass
                    except Exception as exc:
                        LOGGER.error("Fallo auto-start detector: %s", exc)
                        if callable(lifecycle_log):
                            try:
                                lifecycle_log(f"Fallo auto-start detector: {exc}")
                            except Exception:
                                pass

                root.after(max(0, autostart_delay), _auto_start_detector)
            splash.update_progress(95, "Finalizando", "Sincronizando PLC y telemetría...")
            splash.update_progress(100, "¡Todo Listo!", "Ejecutando aplicación principal...")

            def _show_main():
                splash.close()
                root.state('zoomed')
                root.deiconify()
                root.lift()
                root.focus_force()
                LOGGER.info(">>> Sistema iniciado exitosamente desde init.py")

            root.after(250, _show_main)
        except Exception as exc:
            _handle_boot_error(exc, traceback.format_exc())

    def _poll_events():
        try:
            while True:
                event = events.get_nowait()
                etype = event[0]
                if etype == "progress":
                    _, val, msg, detail = event
                    splash.update_progress(val, msg, detail)
                elif etype == "ready":
                    _, detector_cls, resource_path_fn = event
                    _finalize_startup(detector_cls, resource_path_fn)
                    return
                elif etype == "error":
                    _, exc, trace = event
                    _handle_boot_error(exc, trace)
                    return
        except queue.Empty:
            pass
        root.after(40, _poll_events)

    threading.Thread(target=_worker, name="AppBootstrap", daemon=True).start()
    _poll_events()

def main():
    """Arranque atomizado."""
    startup_opts = _parse_cli_args(sys.argv[1:])
    root = tk.Tk()
    root.withdraw() # Ocultar hasta que el splash termine
    root.protocol("WM_DELETE_WINDOW", root.destroy)

    runtime_dir = os.path.abspath(os.path.join(current_dir, "..", "data", "runtime"))
    os.makedirs(runtime_dir, exist_ok=True)
    crash_log_path = os.path.join(runtime_dir, "launcher_crash.log")
    life_log_path = os.path.join(runtime_dir, "launcher_lifecycle.log")

    def _append_life(msg: str) -> None:
        try:
            with open(life_log_path, "a", encoding="utf-8") as fh:
                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                fh.write(f"[{ts}] {msg}\n")
        except Exception:
            pass

    _append_life("Launcher main() start")
    try:
        _fh = open(crash_log_path, "a", encoding="utf-8")
        faulthandler.enable(_fh, all_threads=True)
        _append_life("faulthandler enabled")
    except Exception:
        _fh = None
        _append_life("faulthandler enable failed")

    def _log_unhandled(prefix: str, exc_type, exc_value, exc_tb) -> None:
        trace = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            LOGGER.error("%s\n%s", prefix, trace)
        except Exception:
            pass
        try:
            with open(crash_log_path, "a", encoding="utf-8") as fh:
                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                fh.write(f"\n[{ts}] {prefix}\n{trace}\n")
        except Exception:
            pass

    allow_sigint_exit = str(os.environ.get("MRB_ALLOW_SIGINT_EXIT", "0")).strip().lower() in {"1", "true", "yes", "on"}
    sigint_callback_last_ts = 0.0
    sigint_signal_last_ts = 0.0
    sigint_signal_warn_last_ts = 0.0

    def _tk_callback_exception(exc_type, exc_value, exc_tb) -> None:
        nonlocal sigint_callback_last_ts
        if exc_type is KeyboardInterrupt:
            if not allow_sigint_exit:
                _append_life("KeyboardInterrupt en callback Tk (ignorada por politica)")
                try:
                    LOGGER.warning(
                        "SIGINT recibido durante callback Tk, ignorado (MRB_ALLOW_SIGINT_EXIT=0)."
                    )
                except Exception:
                    pass
                return
            now = time.monotonic()
            if (now - sigint_callback_last_ts) <= 1.5:
                _append_life("KeyboardInterrupt en callback Tk (terminando)")
                try:
                    LOGGER.info("KeyboardInterrupt en callback Tk; cerrando proceso.")
                except Exception:
                    pass
                try:
                    if root.winfo_exists():
                        root.after(0, root.destroy)
                except Exception:
                    pass
                return

            sigint_callback_last_ts = now
            _append_life("KeyboardInterrupt en callback Tk (ignorada; repetir Ctrl+C para salir)")
            try:
                LOGGER.warning(
                    "SIGINT recibido durante un callback de UI. Pulsa Ctrl+C de nuevo (<=1.5s) para cerrar."
                )
            except Exception:
                pass
            try:
                if root.winfo_exists():
                    root.bell()
            except Exception:
                pass
            return

        _log_unhandled("Tk callback exception", exc_type, exc_value, exc_tb)

    def _sys_exception(exc_type, exc_value, exc_tb) -> None:
        if exc_type is KeyboardInterrupt:
            _append_life("KeyboardInterrupt capturada por sys.excepthook")
            try:
                LOGGER.info("KeyboardInterrupt capturada; cerrando proceso por solicitud de consola.")
            except Exception:
                pass
            return
        _log_unhandled("Unhandled exception", exc_type, exc_value, exc_tb)

    def _thread_exception(args) -> None:
        _log_unhandled("Thread exception", args.exc_type, args.exc_value, args.exc_traceback)

    def _handle_sigint(_signum, _frame) -> None:
        nonlocal sigint_signal_last_ts, sigint_signal_warn_last_ts
        now = time.monotonic()
        if not allow_sigint_exit:
            if (now - sigint_signal_warn_last_ts) >= 1.0:
                sigint_signal_warn_last_ts = now
                _append_life("SIGINT interceptada por handler (ignorada por politica)")
                try:
                    LOGGER.warning(
                        "SIGINT recibido por handler de consola, ignorado (MRB_ALLOW_SIGINT_EXIT=0)."
                    )
                except Exception:
                    pass
            return

        if (now - sigint_signal_last_ts) <= 1.5:
            _append_life("SIGINT interceptada por handler (terminando)")
            try:
                LOGGER.info("SIGINT recibida dos veces; cerrando proceso.")
            except Exception:
                pass
            try:
                if root.winfo_exists():
                    root.after(0, root.destroy)
            except Exception:
                pass
            return

        sigint_signal_last_ts = now
        _append_life("SIGINT interceptada por handler (esperando confirmacion)")
        try:
            LOGGER.warning(
                "SIGINT recibido en consola. Pulsa Ctrl+C de nuevo (<=1.5s) para cerrar el programa."
            )
        except Exception:
            pass
        try:
            if root.winfo_exists():
                root.after(0, root.bell)
        except Exception:
            pass

    root.report_callback_exception = _tk_callback_exception
    sys.excepthook = _sys_exception
    threading.excepthook = _thread_exception
    try:
        signal.signal(signal.SIGINT, _handle_sigint)
    except Exception:
        pass

    def _on_root_destroy(event):
        if event.widget is root:
            _append_life("Root destroyed")

    root.bind("<Destroy>", _on_root_destroy, add="+")

    def _on_exit():
        _append_life("Process exiting (atexit)")

    atexit.register(_on_exit)

    splash = SplashScreen(root)
    # Dar un pequeño margen para que el splash se dibuje antes de empezar la carga pesada
    root.after(400, lambda: load_application(splash, root, startup_opts=startup_opts, lifecycle_log=_append_life))
    
    sigint_last_ts = 0.0
    try:
        while True:
            try:
                root.mainloop()
                break
            except KeyboardInterrupt:
                if not allow_sigint_exit:
                    _append_life("KeyboardInterrupt durante mainloop (ignorada por politica)")
                    try:
                        LOGGER.warning(
                            "SIGINT recibido en mainloop, ignorado (MRB_ALLOW_SIGINT_EXIT=0)."
                        )
                    except Exception:
                        pass
                    continue
                now = time.monotonic()
                if (now - sigint_last_ts) <= 1.5:
                    _append_life("KeyboardInterrupt durante mainloop (terminando)")
                    try:
                        LOGGER.info("KeyboardInterrupt durante mainloop; terminando proceso.")
                    except Exception:
                        pass
                    raise SystemExit(130)

                sigint_last_ts = now
                _append_life("KeyboardInterrupt durante mainloop (ignorada; repetir Ctrl+C para salir)")
                try:
                    LOGGER.warning(
                        "SIGINT recibido en consola. Pulsa Ctrl+C de nuevo (<=1.5s) para cerrar el programa."
                    )
                except Exception:
                    pass
                try:
                    if root.winfo_exists():
                        root.bell()
                except Exception:
                    pass
                continue
    finally:
        try:
            if "_fh" in locals() and _fh is not None:
                _fh.flush()
                _fh.close()
        except Exception:
            pass

if __name__ == "__main__":
    main()
