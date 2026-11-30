# -*- coding: utf-8 -*-
"""RTSP Viewer ligero para Raspberry (Tkinter + OpenCV).

Pensado para Raspbian/Debian:
- No mete parametros en la URL (evita 404 del servidor RTSP).
- En Linux solo fuerza transporte via OPENCV_FFMPEG_CAPTURE_OPTIONS con formato simple.
- Reduce lag: buffer minimo, descarta frames viejos, limita FPS de pintado y baja resolucion.
- Mantiene heartbeat y overlays del detector.

Requisitos:
  sudo apt install python3-opencv python3-tk
  (en tu venv) pip install pillow numpy
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import logging
import os
import sys
import socket
import threading
import time
import uuid
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from itertools import cycle
from tkinter import messagebox, ttk
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageTk
from rtsp_ipc import (
    DISCOVERY_TTL_SEC,
    DiscoveryListener,
    HB_ACK_MAX_LAG,
    HB_PROTO_VERSION,
    HB_ROLE_DETECTOR,
    HB_WARN_STALE_SEC,
    HeartbeatBridge as IPCHeartbeatBridge,
    find_heartbeat_ack,
    parse_heartbeat_payload,
    parse_discovery_payload,
    pick_round_robin,
)


# Cambia esto si cambia el stream en el detector
RTSP_STREAM_URL = "rtsp://127.0.0.1:8554/example"

# Heartbeat
HEARTBEAT_DETECTOR_PORT = 9101
HEARTBEAT_VIEWER_PORT = 9102
HEARTBEAT_INTERVAL_SEC = 5.0
_HEARTBEAT_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DISCOVERY_SCAN_INTERVAL_MS = 1000

# Latencia / watchdog
STREAM_STALE_SEC = 2.0   # si no llega frame nuevo en este tiempo, muestra placeholder
RECONNECT_BACKOFF_MAX = 8.0

# Ajustes de rendimiento para Raspberry
IS_POSIX = os.name == "posix"
MAX_FRAME_WIDTH_POSIX = 800           # baja resolucion antes de pintar
DISPLAY_FPS_POSIX = 30            # limite de FPS de refresco en pantalla
DISPLAY_FPS_WINDOWS = 25
STATUS_SYNC_INTERVAL_POSIX_SEC = 0.20

# UI
UI_BG = "#f5f3ef"
UI_PANEL_BG = "#ffffff"
UI_HEADER_BG = "#18333d"
UI_HEADER_FG = "#f6f2ea"
UI_ACCENT = "#1f7a8c"
UI_ACCENT_DARK = "#145a67"
UI_BORDER = "#d7d2c9"
UI_TEXT = "#1f2933"
UI_MUTED = "#5f6c7b"
PLACEHOLDER_BG = "#111417"
PLACEHOLDER_FG = "#f6f2ea"
PLACEHOLDER_MUTED = "#9aa3ad"
STATUS_COLORS = {
    "idle": "#8a8f98",
    "connecting": "#f0a202",
    "live": "#2d936c",
    "warning": "#e07a5f",
    "error": "#c44536",
}
MAX_LOG_LINES = 400
MESSAGE_HISTORY_RETENTION_SEC = 5 * 60 * 60
MAX_VISIBLE_ACTIVE_MESSAGES = 3
ACTIVE_MESSAGES_REFRESH_INTERVAL_SEC = 0.25

if getattr(sys, 'frozen', False):
    # Si esta "congelado" (PyInstaller), usamos la carpeta del .exe
    SETTINGS_DIR = os.path.dirname(sys.executable)
else:
    # Si es script normal, usamos la carpeta del .py
    SETTINGS_DIR = os.path.dirname(__file__)

SETTINGS_FILE = os.path.join(SETTINGS_DIR, "rtsp_viewer_settings.json")
BRIGHTNESS_MIN = -20
BRIGHTNESS_MAX = 80
BRIGHTNESS_STEP = 3
CONTRAST_MIN = 80
CONTRAST_MAX = 140
CONTRAST_STEP = 5
DEFAULT_BRIGHTNESS = 0
DEFAULT_CONTRAST = 100


# Logger simple
LOGGER = logging.getLogger("RTSPViewer")
if not LOGGER.handlers:
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("[%(asctime)s][%(levelname)s] %(message)s", "%H:%M:%S"))
    LOGGER.addHandler(h)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


@dataclass
class ViewerCLIArgs:
    auto_discovery: bool = True
    preferred_session: str = ""
    preferred_url: str = ""
    legacy_heartbeat: bool = False


def _parse_cli_args(argv: list[str] | None = None) -> ViewerCLIArgs:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--auto-discovery", choices=("on", "off"), default="on")
    parser.add_argument("--preferred-session", default="")
    parser.add_argument("--preferred-url", default="")
    parser.add_argument("--legacy-heartbeat", action="store_true")
    ns = parser.parse_args(argv)
    return ViewerCLIArgs(
        auto_discovery=str(ns.auto_discovery).strip().lower() != "off",
        preferred_session=str(ns.preferred_session or "").strip(),
        preferred_url=str(ns.preferred_url or "").strip(),
        legacy_heartbeat=bool(ns.legacy_heartbeat),
    )


def _normalize_rtsp_url(url: str, transport: str) -> str:
    """En Windows mantenemos rtsp_transport en query.
    En Linux no tocamos la URL para evitar 404.
    """
    if IS_POSIX:
        return url

    if not isinstance(url, str) or not url.startswith("rtsp://"):
        return url
    try:
        parsed = urlparse(url)
    except Exception:
        return url
    if parsed.scheme.lower() != "rtsp":
        return url

    normalized = (transport or "").strip().lower()
    if normalized not in {"tcp", "udp"}:
        normalized = "tcp"

    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.lower() != "rtsp_transport"]
    params.append(("rtsp_transport", normalized))
    return urlunparse(parsed._replace(query=urlencode(params, doseq=True)))


def _set_ffmpeg_transport(transport: str) -> None:
    """Fuerza TCP/UDP usando OPENCV_FFMPEG_CAPTURE_OPTIONS.
    Formato recomendado por OpenCV: key;value|key;value.
    En Linux solo usamos rtsp_transport para no romper FFmpeg de Debian.
    """
    t = (transport or "").strip().lower()
    if t not in {"tcp", "udp"}:
        t = "tcp"

    if IS_POSIX:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = f"rtsp_transport;{t}"
    else:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = f"rtsp_transport;{t}|timeout;15000000|stimeout;15000000"


def _load_font(size: int = 22) -> ImageFont.ImageFont:
    candidates = (
        "DejaVuSans.ttf",
        "LiberationSans-Regular.ttf",
        "NotoSans-Regular.ttf",
        "segoeui.ttf",
        "arial.ttf",
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


_OVERLAY_FONT = _load_font(22)
_PLACEHOLDER_FONT = _load_font(28)
_PLACEHOLDER_SUB_FONT = _load_font(16)


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    color = (color or "#ffffff").strip()
    if color.startswith("#") and len(color) == 7:
        try:
            return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
        except ValueError:
            pass
    return (255, 255, 255)


@dataclass
class _OverlayMessage:
    event_id: str
    text: str
    color: tuple[int, int, int]
    duration_sec: float
    duration_ms: int
    opacity: float
    created_ts: float
    emitted_ts: float
    rule_id: str
    rule_name: str
    profile_id: str


class _HeartbeatBridge:
    def __init__(
        self,
        name: str,
        listen_port: int,
        tk_root: tk.Tk,
        on_message: Callable[[dict, tuple[str, int]], None],
        default_targets: Optional[list[tuple[str, int]]] = None,
    ) -> None:
        self.name = name
        self.listen_port = listen_port
        self.root = tk_root
        self._on_message = on_message
        self._targets_lock = threading.Lock()
        self._targets: set[tuple[str, int]] = set(default_targets or [])
        self._running = False
        self._recv_sock: socket.socket | None = None
        self._listen_thread: threading.Thread | None = None
        self._send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def start(self) -> bool:
        if self._running:
            return True
        try:
            self._recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._recv_sock.bind(("", self.listen_port))
            self._recv_sock.settimeout(0.5)
        except OSError as exc:
            LOGGER.warning("Heartbeat %s: no se pudo abrir el puerto %s (%s)", self.name, self.listen_port, exc)
            self._recv_sock = None
            return False
        self._running = True
        self._listen_thread = threading.Thread(target=self._recv_loop, daemon=True)
        self._listen_thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        if self._recv_sock is not None:
            try:
                self._recv_sock.close()
            except OSError:
                pass
            self._recv_sock = None
        if self._listen_thread and self._listen_thread.is_alive():
            self._listen_thread.join(timeout=1.0)
        self._listen_thread = None
        try:
            self._send_sock.close()
        except OSError:
            pass

    def add_target(self, target: tuple[str, int]) -> None:
        host, port = target
        if not host:
            return
        if not isinstance(port, int) or not (0 < port <= 65535):
            return
        with self._targets_lock:
            self._targets.add((host, port))

    def send_message(self, text: str) -> None:
        payload = {
            "sender": self.name,
            "text": text,
            "ts": time.time(),
            "reply_port": self.listen_port,
        }
        encoded = json.dumps(payload).encode("utf-8")
        with self._targets_lock:
            targets = list(self._targets)
        for host, port in targets:
            try:
                self._send_sock.sendto(encoded, (host, port))
            except OSError:
                continue

    def _recv_loop(self) -> None:
        while self._running and self._recv_sock is not None:
            try:
                data, addr = self._recv_sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            try:
                payload = json.loads(data.decode("utf-8"))
            except Exception:
                continue

            reply_port = payload.get("reply_port")
            if isinstance(reply_port, int) and 0 < reply_port <= 65535:
                self.add_target((addr[0], reply_port))
            else:
                self.add_target((addr[0], addr[1]))

            try:
                self.root.after(0, lambda p=payload, a=addr: self._on_message(p, a))
            except Exception:
                pass


class RTSPViewerApp:
    def __init__(self, root: tk.Tk, cli_args: ViewerCLIArgs | None = None) -> None:
        self.root = root
        self._cli = cli_args or ViewerCLIArgs()
        self._auto_discovery_enabled = bool(self._cli.auto_discovery)
        self._preferred_session = str(self._cli.preferred_session or "").strip()
        self._preferred_url = str(self._cli.preferred_url or "").strip()
        self._legacy_heartbeat = bool(self._cli.legacy_heartbeat)
        self.root.title("Detector de Manchas")
        self.root.configure(bg=UI_BG)
        self.root.minsize(960, 600)
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._configure_fonts()
        self._configure_styles()

        self.status_var = tk.StringVar(value="Detenido")
        self.transport_var = tk.StringVar(value="TCP")
        initial_url = self._preferred_url if self._preferred_url else RTSP_STREAM_URL
        self.rtsp_url_var = tk.StringVar(value=initial_url)
        self.rtsp_url_var.trace_add("write", self._on_rtsp_url_changed)
        self._transport_info_var = tk.StringVar(value="Transporte: TCP")
        self._fps_var = tk.StringVar(value="FPS: --")
        self._age_var = tk.StringVar(value="Ultimo frame: --")
        self._res_var = tk.StringVar(value="Resolucion: --")

        self._brightness_var = tk.IntVar(value=DEFAULT_BRIGHTNESS)
        self._contrast_var = tk.IntVar(value=DEFAULT_CONTRAST)
        self._brightness_label_var = tk.StringVar(value="")
        self._contrast_label_var = tk.StringVar(value="")
        self._brightness_scale: ttk.Scale | None = None
        self._contrast_scale: ttk.Scale | None = None

        self._settings_path = SETTINGS_FILE
        self._presets: list[dict[str, str]] = []
        self._last_url: str | None = None
        self._preset_var = tk.StringVar(value="")
        self._preset_combo: ttk.Combobox | None = None

        self._status_level = "idle"
        self._status_last_applied: tuple[str, str] = ("", "")
        self._status_colors = dict(STATUS_COLORS)
        self._status_canvas: tk.Canvas | None = None
        self._status_dot: int | None = None
        self._details_frame: ttk.Frame | None = None
        self._details_window: tk.Toplevel | None = None
        self._details_visible = False
        self._fullscreen = False
        self._geometry_locked = False
        self._placeholder_key: tuple[int, int, str, str] | None = None
        self._placeholder_img: Image.Image | None = None
        self._placeholder_photo_key: tuple[int, int, str, str] | None = None
        self._placeholder_photo: ImageTk.PhotoImage | None = None
        self._photo: ImageTk.PhotoImage | None = None
        self._frame_photo: ImageTk.PhotoImage | None = None
        self._frame_photo_size: tuple[int, int] | None = None
        self._last_display_mode: str = "none"
        self._last_placeholder_display_key: tuple[int, int, str, str] | None = None
        self._video_label_size_cache: tuple[int, int] = (200, 200)
        self._rgb_buffer: np.ndarray | None = None
        self._rgb_buffer_shape: tuple[int, int, int] | None = None

        self._fps_counter = 0
        self._fps_last_ts = time.monotonic()
        self._last_age_update = 0.0
        self._last_res: str | None = None
        self._last_link_status_sync = 0.0
        self._last_frame_fresh: bool | None = None

        # Estado del stream
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._cap: cv2.VideoCapture | None = None

        self._frame_lock = threading.Lock()
        self._latest_frame: np.ndarray | None = None
        self._latest_frame_ts = 0.0
        self._last_display_ts = 0.0

        # Heartbeat + overlays
        self._hb_bridge: IPCHeartbeatBridge | None = None
        self._hb_cycle = cycle(_HEARTBEAT_ALPHABET)
        self._hb_job: str | None = None
        self._hb_local_box: tk.Text | None = None
        self._hb_remote_box: tk.Text | None = None
        self.viewer_instance_id: str = f"vis-{uuid.uuid4().hex[:8]}-{os.getpid()}"
        self._session_id: str = self._preferred_session
        self._detector_hb_port: int | None = None
        self._vis_beat_seq: int = 0
        self._det_seq_echo: int = 0
        self._det_beat_echo: str = ""
        self._last_detector_seq: int = 0
        self._last_detector_beat: str = ""
        self._last_detector_hb_ts: float = 0.0
        self._ack_from_detector_ok: bool = False
        self._ack_source_legacy: bool = True
        self._hb_ack_max_lag: int = int(HB_ACK_MAX_LAG)
        self._hb_warn_sec: float = float(HB_WARN_STALE_SEC)

        self._discovery_listener: DiscoveryListener | None = None
        self._discovery_sessions: dict[str, dict[str, object]] = {}
        self._discovery_job: str | None = None
        self._round_robin_counter_file = os.path.join(SETTINGS_DIR, "rtsp_viewer_rr_counter.txt")
        self._suppress_manual_override = False
        self._hb_listen_mode = "uninitialized"
        self._restart_pending_until: float = 0.0
        self._restart_request_cooldown_job: str | None = None
        self._restart_request_cooldown_until: float = 0.0
        self._last_restart_request_id: str = ""
        self.btn_restart_detector: ttk.Button | None = None

        self._overlay_messages: list[_OverlayMessage] = []
        self._overlay_history: deque[_OverlayMessage] = deque()
        self._overlay_seen_event_ids: dict[str, float] = {}
        self._messages_text_widget: tk.Text | None = None
        self._history_tree: ttk.Treeview | None = None
        self._messages_dirty = True
        self._messages_last_render_mono = 0.0
        self._messages_last_signature: tuple[object, ...] | None = None
        self._messages_line_colors: dict[str, str] = {}
        self._text_last_applied: dict[str, str] = {}
        self._hb_styles_ready_widgets: set[str] = set()

        self.root.bind("<F11>", lambda _: self._toggle_fullscreen())
        self.root.bind("<Escape>", lambda _: self._exit_fullscreen())
        self._locked_geometry_size: tuple[int, int] | None = None
        self._ignore_configure = False
        self.root.bind("<Configure>", self._on_root_configure)

        self._load_settings()
        if self._preferred_url:
            self._set_rtsp_url(self._preferred_url, auto=True)
        elif self._last_url:
            self._set_rtsp_url(self._last_url, auto=self._auto_discovery_enabled)

        self._build_layout()
        self._sync_adjust_labels()
        self._refresh_presets()
        self._update_restart_button_state()
        self._set_status("Detenido", "idle")
        self._init_heartbeat()
        self._init_discovery()
        self._schedule_refresh()

    # UI
    def _configure_fonts(self) -> None:
        families = set(tkfont.families(self.root))

        def _pick(candidates: list[str], fallback: str) -> str:
            for name in candidates:
                if name in families:
                    return name
            return fallback

        base_fallback = tkfont.nametofont("TkDefaultFont").actual("family")
        mono_fallback = tkfont.nametofont("TkFixedFont").actual("family")

        base_family = _pick(
            ["Segoe UI", "Noto Sans", "DejaVu Sans", "Liberation Sans", "Helvetica"],
            base_fallback,
        )
        mono_family = _pick(
            ["Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Liberation Mono"],
            mono_fallback,
        )

        tkfont.nametofont("TkDefaultFont").configure(family=base_family, size=9)
        tkfont.nametofont("TkTextFont").configure(family=base_family, size=9)
        tkfont.nametofont("TkHeadingFont").configure(family=base_family, size=10, weight="bold")
        tkfont.nametofont("TkFixedFont").configure(family=mono_family, size=9)

        self._title_font = tkfont.Font(family=base_family, size=14, weight="bold")
        self._subtitle_font = tkfont.Font(family=base_family, size=9)
        self._mono_font = tkfont.Font(family=mono_family, size=9)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        style.configure("Main.TFrame", background=UI_BG)
        style.configure("Card.TFrame", background=UI_PANEL_BG, borderwidth=1, relief="solid")
        style.configure("Header.TFrame", background=UI_HEADER_BG)
        style.configure("TLabel", background=UI_BG, foreground=UI_TEXT)
        style.configure("Muted.TLabel", background=UI_BG, foreground=UI_MUTED)
        style.configure("HeaderTitle.TLabel", background=UI_HEADER_BG, foreground=UI_HEADER_FG, font=self._title_font)
        style.configure("HeaderSub.TLabel", background=UI_HEADER_BG, foreground=UI_HEADER_FG, font=self._subtitle_font)
        style.configure("HeaderStatus.TLabel", background=UI_HEADER_BG, foreground=UI_HEADER_FG, font=self._subtitle_font)
        style.configure("Stats.TFrame", background=UI_BG)
        style.configure("Stats.TLabel", background=UI_BG, foreground=UI_TEXT)
        style.configure("Primary.TButton", background=UI_ACCENT, foreground="#ffffff", padding=(8, 3), borderwidth=0)
        style.map("Primary.TButton", background=[("active", UI_ACCENT_DARK), ("pressed", UI_ACCENT_DARK)])
        style.configure("TButton", padding=(6, 3))
        style.configure("TEntry", fieldbackground=UI_PANEL_BG, background=UI_PANEL_BG)
        style.configure("TCombobox", fieldbackground=UI_PANEL_BG, background=UI_PANEL_BG)
        style.configure("TNotebook", background=UI_BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(12, 6), background=UI_PANEL_BG)
        style.map("TNotebook.Tab", background=[("selected", UI_BG)])

    def _load_settings(self) -> None:
        self._presets = []
        self._last_url = None

        data = None
        if os.path.exists(self._settings_path):
            try:
                with open(self._settings_path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception:
                data = None

        if isinstance(data, dict):
            presets = data.get("presets")
            if isinstance(presets, list):
                for item in presets:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name", "")).strip()
                    url = str(item.get("url", "")).strip()
                    if name and url:
                        self._presets.append({"name": name, "url": url})

            last_url = data.get("last_url")
            if isinstance(last_url, str) and last_url.strip():
                self._last_url = last_url.strip()

        if not self._presets:
            self._presets.append({"name": "Detector", "url": RTSP_STREAM_URL})

        if not self._last_url:
            self._last_url = self._presets[0]["url"]

    def _save_settings(self) -> None:
        payload = {"presets": self._presets, "last_url": self._last_url}
        try:
            with open(self._settings_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=True)
        except Exception as exc:
            LOGGER.warning("No se pudo guardar settings: %s", exc)

    def _build_layout(self) -> None:
        main = ttk.Frame(self.root, style="Main.TFrame", padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(main, style="Header.TFrame", padding=(10, 5))
        header.pack(fill=tk.X, pady=(0, 8))

        title_block = ttk.Frame(header, style="Header.TFrame")
        title_block.pack(side=tk.LEFT, anchor="w")
        title_line = ttk.Frame(title_block, style="Header.TFrame")
        title_line.pack(anchor="w")
        ttk.Label(title_line, text="Detector de Manchas", style="HeaderTitle.TLabel").pack(side=tk.LEFT)
        ttk.Label(title_line, text="Vista en tiempo real", style="HeaderSub.TLabel").pack(
            side=tk.LEFT, padx=(10, 0)
        )

        status_block = ttk.Frame(header, style="Header.TFrame")
        status_block.pack(side=tk.RIGHT, anchor="e")
        self._status_canvas = tk.Canvas(
            status_block, width=12, height=12, highlightthickness=0, bg=UI_HEADER_BG
        )
        self._status_dot = self._status_canvas.create_oval(2, 2, 10, 10, fill=STATUS_COLORS["idle"], outline="")
        self._status_canvas.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Label(status_block, textvariable=self.status_var, style="HeaderStatus.TLabel").pack(side=tk.LEFT)

        toolbar = ttk.Frame(main, style="Main.TFrame")
        toolbar.pack(fill=tk.X, pady=(0, 8))
        toolbar.columnconfigure(0, weight=1)
        toolbar.columnconfigure(1, weight=0)
        toolbar.columnconfigure(2, weight=1)

        toolbar_left = ttk.Frame(toolbar, style="Main.TFrame")
        toolbar_left.grid(row=0, column=0, sticky="w")
        toolbar_right = ttk.Frame(toolbar, style="Main.TFrame")
        toolbar_right.grid(row=0, column=2, sticky="e")
        toolbar_left_bottom = ttk.Frame(toolbar, style="Main.TFrame")
        toolbar_left_bottom.grid(row=1, column=0, sticky="we", pady=(6, 0))
        toolbar_left_bottom.columnconfigure(1, weight=1)
        toolbar_middle_bottom = ttk.Frame(toolbar, style="Main.TFrame")
        toolbar_middle_bottom.grid(row=1, column=1, sticky="ew", padx=12, pady=(6, 0))
        toolbar_middle_bottom.columnconfigure(0, weight=1)
        toolbar_right_bottom = ttk.Frame(toolbar, style="Main.TFrame")
        toolbar_right_bottom.grid(row=1, column=2, sticky="e", pady=(6, 0))

        self.btn_start = ttk.Button(toolbar_left, text="Iniciar", command=self._toggle_stream, style="Primary.TButton")
        self.btn_start.pack(side=tk.LEFT)

        self.btn_restart_detector = ttk.Button(
            toolbar_left,
            text="Reiniciar detector",
            command=self._on_restart_detector_click,
            state="disabled",
        )
        self.btn_restart_detector.pack(side=tk.LEFT, padx=(8, 0))

        self.btn_fullscreen = ttk.Button(toolbar_left, text="Pantalla completa", command=self._toggle_fullscreen)
        self.btn_fullscreen.pack(side=tk.LEFT, padx=(8, 0))

        self.btn_details = ttk.Button(toolbar_left, text="Detalles", command=self._toggle_details)
        self.btn_details.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Label(toolbar_right, text="Transporte:", style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        combo_transport = ttk.Combobox(
            toolbar_right, textvariable=self.transport_var, values=("TCP", "UDP"), state="readonly", width=6
        )
        combo_transport.pack(side=tk.LEFT)
        combo_transport.bind("<<ComboboxSelected>>", lambda *_: self._on_transport_change())

        ttk.Label(toolbar_right, text="Presets:", style="Muted.TLabel").pack(side=tk.LEFT, padx=(12, 4))
        self._preset_combo = ttk.Combobox(
            toolbar_right,
            textvariable=self._preset_var,
            state="readonly",
            width=22,
        )
        self._preset_combo.pack(side=tk.LEFT)
        self._preset_combo.bind("<<ComboboxSelected>>", lambda *_: self._apply_preset())
        ttk.Button(toolbar_right, text="Guardar", command=self._save_current_preset).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(toolbar_right, text="Eliminar", command=self._delete_preset).pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(toolbar_left_bottom, text="RTSP URL:", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Entry(toolbar_left_bottom, textvariable=self.rtsp_url_var).grid(
            row=0, column=1, sticky="we", padx=(6, 0)
        )

        ttk.Label(toolbar_right_bottom, text="Brillo:", style="Muted.TLabel").pack(side=tk.LEFT)
        self._brightness_scale = ttk.Scale(
            toolbar_right_bottom,
            from_=BRIGHTNESS_MIN,
            to=BRIGHTNESS_MAX,
            command=self._on_brightness_change,
            length=150,
        )
        self._brightness_scale.pack(side=tk.LEFT, padx=(6, 6))
        ttk.Label(toolbar_right_bottom, textvariable=self._brightness_label_var, style="Muted.TLabel").pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(toolbar_right_bottom, text="Reset", command=self._reset_brightness).pack(side=tk.LEFT)

        ttk.Label(toolbar_right_bottom, text="Contraste:", style="Muted.TLabel").pack(side=tk.LEFT, padx=(12, 0))
        self._contrast_scale = ttk.Scale(
            toolbar_right_bottom,
            from_=CONTRAST_MIN,
            to=CONTRAST_MAX,
            command=self._on_contrast_change,
            length=150,
        )
        self._contrast_scale.pack(side=tk.LEFT, padx=(6, 6))
        ttk.Label(toolbar_right_bottom, textvariable=self._contrast_label_var, style="Muted.TLabel").pack(
            side=tk.LEFT
        )

        msg_card = tk.Frame(
            toolbar_middle_bottom,
            bg="#edf1f6",
            bd=1,
            relief="ridge",
            highlightthickness=1,
            highlightbackground="#c8d0db",
            highlightcolor="#c8d0db",
        )
        msg_card.grid(row=0, column=0, sticky="ew")
        msg_font_size = max(8, int(self._mono_font.actual("size")) + 1)
        self._messages_text_widget = tk.Text(
            msg_card,
            height=4,
            width=42,
            wrap="word",
            state="disabled",
            bg="#f8fafc",
            fg=UI_TEXT,
            relief="flat",
            highlightthickness=0,
            padx=8,
            pady=4,
            font=(self._mono_font.actual("family"), msg_font_size),
        )
        self._messages_text_widget.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self._messages_text_widget.tag_configure("msg_more", foreground=UI_MUTED)
        self._messages_text_widget.tag_configure("msg_empty", foreground=UI_MUTED)
        self._render_active_messages_box()

        video_card = ttk.Frame(main, style="Card.TFrame", padding=6)
        video_card.pack(fill=tk.BOTH, expand=True)
        self.video_label = tk.Label(
            video_card,
            bg="#101114",
            bd=0,
            highlightthickness=0,
            anchor="center",
        )
        self.video_label.pack(fill=tk.BOTH, expand=True)
        self.video_label.bind("<Configure>", self._on_video_label_configure)
        self.root.after(0, self._on_video_label_configure)

        stats_frame = ttk.Frame(main, style="Stats.TFrame")
        stats_frame.pack(fill=tk.X, pady=(8, 0))
        stats_frame.columnconfigure(0, weight=1)
        stats_frame.columnconfigure(1, weight=1)

        stats_left = ttk.Frame(stats_frame, style="Stats.TFrame")
        stats_left.grid(row=0, column=0, sticky="we")
        ttk.Label(stats_left, textvariable=self._fps_var, style="Stats.TLabel").pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(stats_left, textvariable=self._age_var, style="Stats.TLabel").pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(stats_left, textvariable=self._res_var, style="Stats.TLabel").pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(stats_left, textvariable=self._transport_info_var, style="Stats.TLabel").pack(side=tk.LEFT)

        self._build_details_window()

    def _build_details_window(self) -> None:
        details = tk.Toplevel(self.root)
        details.title("Detalles - Detector de Manchas")
        details.configure(bg=UI_BG)
        details.geometry("760x320")
        details.minsize(620, 240)
        details.protocol("WM_DELETE_WINDOW", self._hide_details_window)
        details.withdraw()

        self._details_window = details
        self._details_frame = ttk.Frame(details, style="Main.TFrame", padding=8)
        self._details_frame.pack(fill=tk.BOTH, expand=True)
        notebook = ttk.Notebook(self._details_frame)
        notebook.pack(fill=tk.BOTH, expand=True)

        logs_frame = ttk.Frame(notebook, style="Main.TFrame")
        notebook.add(logs_frame, text="Logs")
        self.log_text = tk.Text(
            logs_frame,
            height=8,
            wrap="word",
            state="disabled",
            bg=UI_PANEL_BG,
            fg=UI_TEXT,
            relief="flat",
            font=self._mono_font,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        hb_frame = ttk.Frame(notebook, style="Main.TFrame", padding=8)
        notebook.add(hb_frame, text="Heartbeat")
        hb_frame.columnconfigure(1, weight=1)

        ttk.Label(hb_frame, text="Enviado (visor):", style="Muted.TLabel").grid(row=0, column=0, sticky="nw", padx=6)
        self._hb_local_box = tk.Text(
            hb_frame,
            height=8,
            width=56,
            wrap="word",
            state="disabled",
            bg="#ffffff",
            fg=UI_TEXT,
            relief="flat",
            font=self._mono_font,
            padx=8,
            pady=6,
            highlightthickness=1,
            highlightbackground="#d6dce6",
            highlightcolor="#d6dce6",
        )
        self._hb_local_box.grid(row=0, column=1, sticky="we", padx=(0, 6), pady=(0, 6))

        ttk.Label(hb_frame, text="Recibido (detector):", style="Muted.TLabel").grid(
            row=1, column=0, sticky="nw", padx=6
        )
        self._hb_remote_box = tk.Text(
            hb_frame,
            height=8,
            width=56,
            wrap="word",
            state="disabled",
            bg="#ffffff",
            fg=UI_TEXT,
            relief="flat",
            font=self._mono_font,
            padx=8,
            pady=6,
            highlightthickness=1,
            highlightbackground="#d6dce6",
            highlightcolor="#d6dce6",
        )
        self._hb_remote_box.grid(row=1, column=1, sticky="we", padx=(0, 6), pady=(0, 6))

        ttk.Label(
            hb_frame,
            text="Semaforo: VERDE = OK | AMBAR = atencion | ROJO = error. Se envia cada 5s.",
            style="Muted.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=6)

        history_frame = ttk.Frame(notebook, style="Main.TFrame", padding=8)
        notebook.add(history_frame, text="Historial")
        history_frame.columnconfigure(0, weight=1)
        history_frame.rowconfigure(1, weight=1)
        ttk.Label(
            history_frame,
            text="Mensajes recibidos (últimas 5 horas, sin persistencia al cerrar visor).",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))
        history_tree = ttk.Treeview(
            history_frame,
            columns=("time", "message", "rule", "profile", "duration"),
            show="headings",
            height=10,
        )
        history_tree.heading("time", text="Hora")
        history_tree.heading("message", text="Mensaje")
        history_tree.heading("rule", text="Regla")
        history_tree.heading("profile", text="Perfil")
        history_tree.heading("duration", text="Duración (s)")
        history_tree.column("time", width=130, anchor="center", stretch=False)
        history_tree.column("message", width=340, anchor="w", stretch=True)
        history_tree.column("rule", width=180, anchor="w", stretch=False)
        history_tree.column("profile", width=150, anchor="w", stretch=False)
        history_tree.column("duration", width=95, anchor="center", stretch=False)
        history_tree.grid(row=1, column=0, sticky="nsew")
        history_scroll = ttk.Scrollbar(history_frame, orient="vertical", command=history_tree.yview)
        history_scroll.grid(row=1, column=1, sticky="ns")
        history_tree.configure(yscrollcommand=history_scroll.set)
        self._history_tree = history_tree

    def _refresh_presets(self) -> None:
        if self._preset_combo is None:
            return
        names = [p["name"] for p in self._presets]
        self._preset_combo.configure(values=names)
        if not names:
            self._preset_var.set("")
            return

        current = self._preset_var.get()
        if current in names:
            return

        url = (self.rtsp_url_var.get() or "").strip()
        for item in self._presets:
            if item["url"] == url:
                self._preset_var.set(item["name"])
                return

        self._preset_var.set("")

    def _update_restart_button_state(self) -> None:
        btn = self.btn_restart_detector
        if btn is None:
            return
        now = time.monotonic()
        on_cooldown = now < self._restart_request_cooldown_until
        has_session = bool(str(self._session_id or "").strip())
        hb_ready = self._hb_bridge is not None
        enabled = bool(hb_ready and has_session and not on_cooldown)
        text = "Reiniciar detector"
        if on_cooldown:
            remain = max(0, int(round(self._restart_request_cooldown_until - now)))
            text = f"Reinicio enviado ({remain}s)"
        try:
            btn.configure(text=text, state=("normal" if enabled else "disabled"))
        except Exception:
            pass

    def _start_restart_button_cooldown(self, seconds: float = 5.0) -> None:
        self._restart_request_cooldown_until = time.monotonic() + max(1.0, float(seconds))
        if self._restart_request_cooldown_job is not None:
            try:
                self.root.after_cancel(self._restart_request_cooldown_job)
            except Exception:
                pass
            self._restart_request_cooldown_job = None

        def _tick() -> None:
            self._update_restart_button_state()
            if time.monotonic() < self._restart_request_cooldown_until:
                self._restart_request_cooldown_job = self.root.after(250, _tick)
            else:
                self._restart_request_cooldown_job = None
                self._update_restart_button_state()

        _tick()

    def _on_restart_detector_click(self) -> None:
        if self._hb_bridge is None:
            messagebox.showwarning("Reinicio", "Heartbeat no disponible. No se puede enviar reinicio.")
            return
        session_id = str(self._session_id or "").strip()
        if not session_id:
            try:
                current_url = (self.rtsp_url_var.get() or "").strip()
            except Exception:
                current_url = ""
            if current_url and self._auto_discovery_enabled:
                self._bind_session_from_url(current_url, update_targets=True)
                session_id = str(self._session_id or "").strip()
        if not session_id:
            messagebox.showwarning("Reinicio", "No hay sesion enlazada con detector.")
            return

        answer = messagebox.askyesno(
            "Reiniciar detector",
            "Esto cerrara y relanzara el detector remoto.\n\n¿Deseas continuar?",
            icon="warning",
        )
        if not answer:
            return

        request_id = f"rst-{uuid.uuid4().hex[:10]}-{int(time.time())}"
        self._last_restart_request_id = request_id
        control = {
            "cmd": "restart_process",
            "request_id": request_id,
            "target_session_id": session_id,
            "auto_start": True,
            "issued_at": time.time(),
        }
        payload = self._heartbeat_payload(beat_token="VIS-RST", control=control)
        payload["type"] = "control_request"
        text = json.dumps(payload, ensure_ascii=False)
        self._log(
            f"Reinicio solicitado a detector (session={session_id}, request_id={request_id})",
            logging.WARNING,
        )
        self._restart_pending_until = time.monotonic() + 90.0
        self._set_status("Reinicio solicitado...", "warning")

        bridge = self._hb_bridge

        def _send_burst(remaining: int) -> None:
            if bridge is None or self._hb_bridge is None or bridge is not self._hb_bridge:
                return
            bridge.send_message(text)
            if remaining > 1:
                self.root.after(200, lambda: _send_burst(remaining - 1))

        _send_burst(3)
        self._start_restart_button_cooldown(seconds=5.0)

    def _set_rtsp_url(self, url: str, *, auto: bool) -> None:
        normalized = (url or "").strip()
        if not normalized:
            return
        current = (self.rtsp_url_var.get() or "").strip()
        if normalized == current:
            return
        self._suppress_manual_override = auto
        try:
            self.rtsp_url_var.set(normalized)
        finally:
            self._suppress_manual_override = False
        self._last_url = normalized
        self._save_settings()

    def _on_rtsp_url_changed(self, *_args) -> None:
        self._sync_preset_to_url()
        if self._suppress_manual_override:
            return
        # Siempre intentamos emparejar por URL para mantener sesion/puerto heartbeat
        # sincronizados sin intervención del operario.
        try:
            current_url = (self.rtsp_url_var.get() or "").strip()
        except Exception:
            current_url = ""
        self._bind_session_from_url(current_url, update_targets=True)

    def _sync_preset_to_url(self) -> None:
        if self._preset_combo is None:
            return
        url = (self.rtsp_url_var.get() or "").strip()
        for item in self._presets:
            if item["url"] == url:
                self._preset_var.set(item["name"])
                return
        self._preset_var.set("")

    def _apply_preset(self) -> None:
        name = (self._preset_var.get() or "").strip()
        if not name:
            return
        preset = next((p for p in self._presets if p["name"] == name), None)
        if not preset:
            return
        self._set_rtsp_url(preset["url"], auto=False)
        self._log(f"Preset seleccionado: {name}", logging.INFO)

    def _generate_preset_name(self, url: str) -> str:
        parsed = urlparse(url)
        host = parsed.hostname or "Stream"
        path = parsed.path.strip("/")
        suffix = path.split("/")[-1] if path else ""

        base = host
        if suffix and suffix.lower() not in {host.lower(), ""}:
            base = f"{host}-{suffix}"
        base = base.replace("_", "-")

        existing = {p["name"] for p in self._presets}
        if base not in existing:
            return base

        idx = 2
        while f"{base} ({idx})" in existing:
            idx += 1
        return f"{base} ({idx})"

    def _save_current_preset(self) -> None:
        url = (self.rtsp_url_var.get() or "").strip()
        if not url:
            messagebox.showwarning("RTSP", "Introduce una URL RTSP valida.")
            return

        for item in self._presets:
            if item["url"] == url:
                self._preset_var.set(item["name"])
                self._save_settings()
                self._log(f"Preset ya guardado: {item['name']}", logging.INFO)
                return

        name = self._generate_preset_name(url)
        self._presets.append({"name": name, "url": url})
        self._preset_var.set(name)
        self._last_url = url
        self._refresh_presets()
        self._save_settings()
        self._log(f"Preset guardado: {name}", logging.INFO)

    def _delete_preset(self) -> None:
        name = (self._preset_var.get() or "").strip()
        if not name:
            return
        confirm = messagebox.askyesno("Presets", f"Eliminar preset '{name}'?")
        if not confirm:
            return

        self._presets = [p for p in self._presets if p["name"] != name]
        if not self._presets:
            self._presets.append({"name": "Detector", "url": RTSP_STREAM_URL})
        self._refresh_presets()
        self._last_url = (self.rtsp_url_var.get() or "").strip()
        self._save_settings()
        self._log(f"Preset eliminado: {name}", logging.INFO)

    def _sync_adjust_labels(self) -> None:
        self._brightness_label_var.set(self._format_brightness(self._brightness_var.get()))
        self._contrast_label_var.set(f"{self._contrast_var.get()}%")
        if self._brightness_scale is not None:
            self._brightness_scale.set(self._brightness_var.get())
        if self._contrast_scale is not None:
            self._contrast_scale.set(self._contrast_var.get())

    def _format_brightness(self, value: int) -> str:
        sign = "+" if value > 0 else ""
        return f"{sign}{value}"

    def _on_brightness_change(self, value: str) -> None:
        snapped = int(round(float(value) / BRIGHTNESS_STEP) * BRIGHTNESS_STEP)
        snapped = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, snapped))
        if self._brightness_var.get() != snapped:
            self._brightness_var.set(snapped)
        if self._brightness_scale is not None and abs(float(value) - snapped) > 0.1:
            self._brightness_scale.set(snapped)
        self._brightness_label_var.set(self._format_brightness(snapped))

    def _on_contrast_change(self, value: str) -> None:
        snapped = int(round(float(value) / CONTRAST_STEP) * CONTRAST_STEP)
        snapped = max(CONTRAST_MIN, min(CONTRAST_MAX, snapped))
        if self._contrast_var.get() != snapped:
            self._contrast_var.set(snapped)
        if self._contrast_scale is not None and abs(float(value) - snapped) > 0.1:
            self._contrast_scale.set(snapped)
        self._contrast_label_var.set(f"{snapped}%")

    def _reset_brightness(self) -> None:
        self._brightness_var.set(DEFAULT_BRIGHTNESS)
        self._brightness_label_var.set(self._format_brightness(DEFAULT_BRIGHTNESS))
        if self._brightness_scale is not None:
            self._brightness_scale.set(DEFAULT_BRIGHTNESS)

    def _apply_adjustments(self, bgr: np.ndarray) -> np.ndarray:
        brightness = self._brightness_var.get()
        contrast = self._contrast_var.get() / 100.0
        if brightness == DEFAULT_BRIGHTNESS and abs(contrast - 1.0) < 0.001:
            return bgr
        return cv2.convertScaleAbs(bgr, alpha=contrast, beta=brightness)

    def _lock_geometry(self) -> None:
        # Geometry lock disabled: viewer window must remain resizable.
        return

    def _on_root_configure(self, event: tk.Event) -> None:
        _ = event
        # Geometry lock disabled: viewer window must remain resizable.
        return

    def _on_video_label_configure(self, event: tk.Event | None = None) -> None:
        if self.video_label is None:
            return
        width = 0
        height = 0
        try:
            if event is not None:
                width = int(getattr(event, "width", 0) or 0)
                height = int(getattr(event, "height", 0) or 0)
            if width <= 0 or height <= 0:
                width = int(self.video_label.winfo_width() or 0)
                height = int(self.video_label.winfo_height() or 0)
        except tk.TclError:
            return
        if width > 0 and height > 0:
            self._video_label_size_cache = (max(200, width), max(200, height))

    def _toggle_details(self) -> None:
        if self._details_window is None:
            self._build_details_window()
        if self._details_visible:
            self._hide_details_window()
            return
        try:
            self._details_window.deiconify()
            self._details_window.lift()
            self._details_window.focus_force()
        except tk.TclError:
            pass
        self._details_visible = True
        self.btn_details.configure(text="Ocultar detalles")

    def _hide_details_window(self) -> None:
        if self._details_window is None:
            return
        try:
            self._details_window.withdraw()
        except tk.TclError:
            pass
        self._details_visible = False
        self.btn_details.configure(text="Detalles")

    def _toggle_fullscreen(self) -> None:
        self._fullscreen = not self._fullscreen
        try:
            self.root.attributes("-fullscreen", self._fullscreen)
        except tk.TclError:
            pass
        if self._fullscreen:
            self.btn_fullscreen.configure(text="Salir pantalla completa")
        else:
            self.btn_fullscreen.configure(text="Pantalla completa")

    def _exit_fullscreen(self) -> None:
        if not self._fullscreen:
            return
        self._fullscreen = False
        try:
            self.root.attributes("-fullscreen", False)
        except tk.TclError:
            pass
        self.btn_fullscreen.configure(text="Pantalla completa")

    def _enforce_locked_geometry_later(self) -> None:
        # Geometry lock disabled: viewer window must remain resizable.
        return

    def _enforce_locked_geometry(self) -> None:
        # Geometry lock disabled: viewer window must remain resizable.
        return

    def _set_status(self, text: str, level: str) -> None:
        if (text, level) == self._status_last_applied:
            return
        self._status_last_applied = (text, level)

        def _apply() -> None:
            self.status_var.set(text)
            self._status_level = level
            if self._status_canvas is None or self._status_dot is None:
                return
            color = self._status_colors.get(level, self._status_colors["idle"])
            try:
                self._status_canvas.itemconfigure(self._status_dot, fill=color)
            except tk.TclError:
                pass

        try:
            self.root.after(0, _apply)
        except tk.TclError:
            pass

    def _trim_log_lines(self) -> None:
        try:
            line_count = int(self.log_text.index("end-1c").split(".")[0])
        except Exception:
            return
        excess = line_count - MAX_LOG_LINES
        if excess > 0:
            try:
                self.log_text.delete("1.0", f"{excess + 1}.0")
            except tk.TclError:
                pass

    def _record_display_stats(self, frame_shape: tuple[int, int]) -> None:
        self._fps_counter += 1
        now = time.monotonic()
        if now - self._fps_last_ts >= 1.0:
            fps = self._fps_counter / max(0.1, now - self._fps_last_ts)
            self._fps_var.set(f"FPS: {fps:.1f}")
            self._fps_counter = 0
            self._fps_last_ts = now

        h, w = frame_shape[:2]
        res = f"{w}x{h}"
        if res != self._last_res:
            self._res_var.set(f"Resolucion: {res}")
            self._last_res = res

    def _update_frame_age(self, ts: float) -> None:
        now = time.monotonic()
        if now - self._last_age_update < 0.5:
            return
        self._last_age_update = now
        if ts > 0:
            age = max(0.0, now - ts)
            self._age_var.set(f"Ultimo frame: {age:.1f}s")
        else:
            self._age_var.set("Ultimo frame: --")

    def _detector_heartbeat_fresh(self) -> bool:
        if self._last_detector_hb_ts <= 0.0:
            return False
        return (time.monotonic() - self._last_detector_hb_ts) <= self._hb_warn_sec

    def _sync_main_link_status(self, *, frame_fresh: bool) -> None:
        running = bool(self._thread and self._thread.is_alive())
        hb_fresh = self._detector_heartbeat_fresh()
        ack_ok = bool(hb_fresh and self._ack_from_detector_ok)
        if frame_fresh and ack_ok:
            self._set_status("Transmitiendo (ACK OK)", "live")
            return
        if frame_fresh and not ack_ok:
            if hb_fresh:
                self._set_status("Video sin ACK", "warning")
            else:
                self._set_status("Video sin heartbeat", "warning")
            return
        if running:
            self._set_status("Conectando...", "connecting")
            return
        self._set_status("Detenido", "idle")

    def _placeholder_message(self, has_frame: bool, is_running: bool) -> tuple[str, str]:
        if not is_running:
            return ("DETENIDO", "Pulsa Iniciar para conectar")
        if not has_frame:
            return ("CONECTANDO", "Esperando stream...")
        return ("SIN SENAL", "Reintentando conexion...")

    def _render_placeholder(self, width: int, height: int, title: str, subtitle: str) -> Image.Image:
        key = (width, height, title, subtitle)
        if self._placeholder_key == key and self._placeholder_img is not None:
            return self._placeholder_img

        img = Image.new("RGB", (width, height), PLACEHOLDER_BG)
        draw = ImageDraw.Draw(img)
        draw.rectangle((0, 0, width, 4), fill=UI_ACCENT)

        title = (title or "").strip().upper()
        subtitle = (subtitle or "").strip()

        title_box = draw.textbbox((0, 0), title, font=_PLACEHOLDER_FONT)
        title_w = title_box[2] - title_box[0]
        title_h = title_box[3] - title_box[1]

        sub_box = draw.textbbox((0, 0), subtitle, font=_PLACEHOLDER_SUB_FONT) if subtitle else (0, 0, 0, 0)
        sub_w = sub_box[2] - sub_box[0]
        sub_h = sub_box[3] - sub_box[1]

        total_h = title_h + (sub_h + 6 if subtitle else 0)
        base_y = max(10, (height - total_h) // 2)
        title_x = max(10, (width - title_w) // 2)
        draw.text((title_x, base_y), title, font=_PLACEHOLDER_FONT, fill=PLACEHOLDER_FG)

        if subtitle:
            sub_x = max(10, (width - sub_w) // 2)
            draw.text((sub_x, base_y + title_h + 6), subtitle, font=_PLACEHOLDER_SUB_FONT, fill=PLACEHOLDER_MUTED)

        self._placeholder_key = key
        self._placeholder_img = img
        return img

    def _set_textarea(self, widget: tk.Text | None, text: str) -> None:
        if widget is None:
            return
        widget_key = str(widget)
        if self._text_last_applied.get(widget_key) == text:
            return
        try:
            widget.configure(state="normal")
            widget.delete("1.0", tk.END)
            widget.insert(tk.END, text)
            self._ensure_hb_text_styles(widget)
            self._apply_hb_text_styles(widget, text)
            widget.configure(state="disabled")
            self._text_last_applied[widget_key] = text
        except tk.TclError:
            pass

    def _log(self, msg: str, level: int = logging.INFO) -> None:
        try:
            LOGGER.log(level, msg)
        except Exception:
            print(msg, flush=True)

        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}\n"

        def _append() -> None:
            self.log_text.configure(state="normal")
            self.log_text.insert(tk.END, line)
            self._trim_log_lines()
            self.log_text.see(tk.END)
            self.log_text.configure(state="disabled")

        self.root.after(0, _append)

    # Stream control
    def _toggle_stream(self) -> None:
        if self._thread and self._thread.is_alive():
            self._stop_stream()
        else:
            if self._auto_discovery_enabled:
                self._auto_pair_from_discovery()
            url = (self.rtsp_url_var.get() or "").strip()
            if not url:
                messagebox.showwarning("RTSP", "Introduce una URL RTSP valida.")
                return
            if self._auto_discovery_enabled:
                self._bind_session_from_url(url, update_targets=True)
            self._start_stream(url)

    def _on_transport_change(self) -> None:
        t = (self.transport_var.get() or "TCP").strip().upper()
        if t not in {"TCP", "UDP"}:
            t = "TCP"
            self.transport_var.set(t)
        _set_ffmpeg_transport(t)
        self._transport_info_var.set(f"Transporte: {t}")

        current_url = (self.rtsp_url_var.get() or "").strip()
        updated = _normalize_rtsp_url(current_url, t)
        if updated != current_url:
            self._suppress_manual_override = True
            try:
                self.rtsp_url_var.set(updated)
            finally:
                self._suppress_manual_override = False

    def _start_stream(self, url: str) -> None:
        self._on_transport_change()

        self._stop_event.clear()
        self._latest_frame = None
        self._latest_frame_ts = 0.0
        self._last_display_ts = 0.0
        self._fps_counter = 0
        self._fps_last_ts = time.monotonic()
        self._last_res = None
        self._last_link_status_sync = 0.0
        self._last_frame_fresh = None
        self._rgb_buffer = None
        self._rgb_buffer_shape = None
        self._vis_beat_seq = 0
        self._det_seq_echo = 0
        self._det_beat_echo = ""
        self._last_detector_seq = 0
        self._last_detector_beat = ""
        self._last_detector_hb_ts = 0.0
        self._ack_from_detector_ok = False
        self._ack_source_legacy = True
        self._fps_var.set("FPS: --")
        self._age_var.set("Ultimo frame: --")
        self._res_var.set("Resolucion: --")
        self._last_url = url
        self._save_settings()

        self.btn_start.config(text="Detener")
        self._set_status("Conectando...", "connecting")
        self._log(f"Intentando conectar a {url}...", logging.INFO)

        self._refresh_heartbeat_targets(url)
        self._update_restart_button_state()

        self._thread = threading.Thread(target=self._video_loop, args=(url,), daemon=True)
        self._thread.start()

    def _stop_stream(self) -> None:
        self._stop_event.set()
        self._set_status("Deteniendo...", "warning")
        self.btn_start.config(text="Iniciar")

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None

        self._fps_var.set("FPS: --")
        self._age_var.set("Ultimo frame: --")
        self._res_var.set("Resolucion: --")
        self._last_res = None
        self._last_link_status_sync = 0.0
        self._last_frame_fresh = None

        self._set_status("Detenido", "idle")
        self._log("Stream detenido.", logging.INFO)
        self._update_restart_button_state()

    def _video_loop(self, base_url: str) -> None:
        if IS_POSIX:
            try:
                cv2.setNumThreads(1)
            except Exception:
                pass

        backoff = 1.0
        avisado = False

        while not self._stop_event.is_set():
            t = (self.transport_var.get() or "TCP").strip().upper()
            _set_ffmpeg_transport(t)

            url = _normalize_rtsp_url(base_url, t)
            self._set_status("Conectando...", "connecting")
            LOGGER.info("Intentando abrir RTSP con OpenCV: %s", url)

            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass

            if not cap.isOpened():
                if not avisado:
                    self._log(f"No se pudo abrir el stream ({url}). Reintentando...", logging.WARNING)
                    avisado = True
                self._set_status("Reintentando...", "warning")
                time.sleep(backoff)
                backoff = min(backoff * 1.5, RECONNECT_BACKOFF_MAX)
                continue

            avisado = False
            backoff = 1.0
            self._cap = cap
            try:
                backend = getattr(cap, "getBackendName", lambda: "ffmpeg")()
            except Exception:
                backend = "ffmpeg"

            self._log(f"Stream abierto con backend {backend}.", logging.INFO)
            self._set_status("Transmitiendo", "live")

            # Mantiene baja latencia: el hilo siempre sobrescribe _latest_frame con el frame mas nuevo.
            # El refresco de UI se encarga de "saltar" frames viejos si no puede pintar todos.
            # Cuando grab_n=0 usamos cap.read() para evitar retrieve() sin grab().
            grab_n = 0

            while not self._stop_event.is_set():
                if grab_n <= 0:
                    ok, frame = cap.read()
                else:
                    # Descarta algunos frames para reducir latencia
                    for _ in range(grab_n):
                        if not cap.grab():
                            break
                    ok, frame = cap.retrieve()
                if not ok or frame is None:
                    self._log("Sin senal RTSP. Reintentando...", logging.WARNING)
                    self._set_status("Sin senal", "warning")
                    break

                if IS_POSIX:
                    # Baja resolucion para pintar mas ligero
                    try:
                        h, w = frame.shape[:2]
                        if w > MAX_FRAME_WIDTH_POSIX:
                            scale = MAX_FRAME_WIDTH_POSIX / float(w)
                            frame = cv2.resize(
                                frame,
                                (MAX_FRAME_WIDTH_POSIX, max(1, int(h * scale))),
                                interpolation=cv2.INTER_LINEAR,
                            )
                    except Exception:
                        pass

                ts = time.monotonic()
                with self._frame_lock:
                    self._latest_frame = frame
                    self._latest_frame_ts = ts

            try:
                cap.release()
            except Exception:
                pass
            if self._cap is cap:
                self._cap = None

        LOGGER.info("Loop de video finalizado.")

    # Display refresh
    def _schedule_refresh(self) -> None:
        target_fps = DISPLAY_FPS_POSIX if IS_POSIX else DISPLAY_FPS_WINDOWS
        target_interval = 1.0 / max(1, target_fps)
        start_ts = time.monotonic()

        try:
            frame = None
            ts = 0.0
            with self._frame_lock:
                if self._latest_frame is not None:
                    frame = self._latest_frame
                    ts = self._latest_frame_ts

            now = time.monotonic()
            label_w, label_h = self._video_label_size_cache

            if frame is not None and ts > self._last_display_ts:
                self._last_display_ts = ts
                img = self._render_for_display(frame, label_w, label_h)
                if IS_POSIX:
                    reused = False
                    if self._frame_photo is not None and self._frame_photo_size == img.size:
                        try:
                            self._frame_photo.paste(img)
                            reused = True
                        except Exception:
                            reused = False
                    if not reused:
                        self._frame_photo = ImageTk.PhotoImage(img)
                        self._frame_photo_size = img.size
                    if self._photo is not self._frame_photo or self._last_display_mode != "frame":
                        self._photo = self._frame_photo
                        self.video_label.configure(image=self._photo)
                else:
                    self._photo = ImageTk.PhotoImage(img)
                    self.video_label.configure(image=self._photo)
                self._last_display_mode = "frame"
                self._last_placeholder_display_key = None
                self._record_display_stats(frame.shape)
            elif frame is None or (now - ts) > STREAM_STALE_SEC:
                title, subtitle = self._placeholder_message(
                    frame is not None,
                    bool(self._thread and self._thread.is_alive()),
                )
                placeholder = self._render_placeholder(label_w, label_h, title, subtitle)
                if self._placeholder_photo is None or self._placeholder_photo_key != self._placeholder_key:
                    self._placeholder_photo = ImageTk.PhotoImage(placeholder)
                    self._placeholder_photo_key = self._placeholder_key
                if (
                    self._photo is not self._placeholder_photo
                    or self._last_display_mode != "placeholder"
                    or self._last_placeholder_display_key != self._placeholder_key
                ):
                    self._photo = self._placeholder_photo
                    self.video_label.configure(image=self._photo)
                self._last_display_mode = "placeholder"
                self._last_placeholder_display_key = self._placeholder_key

            messages_changed = self._cleanup_overlay_messages()
            if messages_changed:
                self._messages_dirty = True
            if IS_POSIX:
                if self._messages_dirty or (now - self._messages_last_render_mono) >= ACTIVE_MESSAGES_REFRESH_INTERVAL_SEC:
                    self._render_active_messages_box(now_mono=now)
            else:
                self._render_active_messages_box(now_mono=now)
            self._update_frame_age(ts)
            frame_fresh = bool(ts > 0.0 and (now - ts) <= STREAM_STALE_SEC and self._thread and self._thread.is_alive())
            if (
                not IS_POSIX
                or self._last_frame_fresh is None
                or frame_fresh != self._last_frame_fresh
                or (now - self._last_link_status_sync) >= STATUS_SYNC_INTERVAL_POSIX_SEC
            ):
                self._sync_main_link_status(frame_fresh=frame_fresh)
                self._last_link_status_sync = now
                self._last_frame_fresh = frame_fresh
        finally:
            elapsed = time.monotonic() - start_ts
            delay_ms = max(1, int((target_interval - elapsed) * 1000))
            self.root.after(delay_ms, self._schedule_refresh)

    def _render_for_display(self, bgr: np.ndarray, label_w: int, label_h: int) -> Image.Image:
        # Resize a la etiqueta, manteniendo aspecto, sin canvas extra
        h, w = bgr.shape[:2]
        scale = min(label_w / w, label_h / h)
        new_w = max(1, int(w * scale))
        new_h = max(1, int(h * scale))

        if new_w == w and new_h == h:
            resized = bgr
        else:
            interp = cv2.INTER_LINEAR if IS_POSIX else cv2.INTER_AREA
            resized = cv2.resize(bgr, (new_w, new_h), interpolation=interp)
        adjusted = self._apply_adjustments(resized)
        if self._rgb_buffer_shape != adjusted.shape:
            self._rgb_buffer = np.empty_like(adjusted)
            self._rgb_buffer_shape = adjusted.shape
        cv2.cvtColor(adjusted, cv2.COLOR_BGR2RGB, dst=self._rgb_buffer)
        rgb = self._rgb_buffer
        return Image.fromarray(rgb)

    # Overlay management
    def _add_overlay_message(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        text = str(payload.get("text", "")).strip()
        if not text:
            return
        emitted_ts_raw = payload.get("emitted_ts")
        try:
            emitted_ts = float(emitted_ts_raw) if emitted_ts_raw is not None else time.time()
        except Exception:
            emitted_ts = time.time()
        try:
            duration_sec = float(payload.get("duration_sec") or 0.0)
        except Exception:
            duration_sec = 0.0
        if duration_sec <= 0.0:
            try:
                duration_sec = float(payload.get("duration_ms") or 0.0) / 1000.0
            except Exception:
                duration_sec = 0.0
        if duration_sec <= 0.0:
            duration_sec = 4.0
        duration_sec = max(0.5, duration_sec)
        duration_ms = max(500, int(round(duration_sec * 1000.0)))

        rule_id = str(payload.get("rule_id", "")).strip()
        rule_name = str(payload.get("rule_name", "")).strip()
        profile_id = str(payload.get("profile_id", "")).strip()

        event_id = str(payload.get("event_id", "")).strip()
        if not event_id:
            legacy_key = "|".join(
                [
                    text,
                    str(payload.get("color", "#ffbc00")),
                    str(duration_ms),
                    rule_id,
                    rule_name,
                    profile_id,
                    str(int(emitted_ts * 1000.0)),
                ]
            )
            event_id = uuid.uuid5(uuid.NAMESPACE_OID, legacy_key).hex
        if event_id in self._overlay_seen_event_ids:
            return

        color = _hex_to_rgb(str(payload.get("color", "#ffbc00")))
        try:
            opacity = float(payload.get("opacity", 0.8) or 0.8)
        except Exception:
            opacity = 0.8
        opacity = max(0.0, min(1.0, opacity))
        msg = _OverlayMessage(
            event_id=event_id,
            text=text,
            color=color,
            duration_sec=duration_sec,
            duration_ms=duration_ms,
            opacity=opacity,
            created_ts=time.time(),
            emitted_ts=emitted_ts,
            rule_id=rule_id,
            rule_name=rule_name,
            profile_id=profile_id,
        )
        self._overlay_seen_event_ids[event_id] = msg.created_ts
        self._overlay_messages.append(msg)
        self._overlay_history.append(msg)
        self._append_overlay_history_row(msg)
        self._messages_dirty = True
        self._cleanup_overlay_messages()

    def _append_overlay_history_row(self, msg: _OverlayMessage) -> None:
        tree = self._history_tree
        if tree is None:
            return
        # El historial debe reflejar la hora exacta de recepcion en este visor.
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(msg.created_ts))
        rule_label = msg.rule_name or msg.rule_id or "-"
        profile_label = msg.profile_id or "-"
        duration_label = f"{msg.duration_sec:.2f}"
        try:
            tree.insert(
                "",
                "end",
                iid=msg.event_id,
                values=(stamp, msg.text, rule_label, profile_label, duration_label),
            )
            tree.yview_moveto(1.0)
        except tk.TclError:
            pass

    def _render_active_messages_box(self, *, now_mono: float | None = None) -> None:
        widget = self._messages_text_widget
        if widget is None:
            return
        if now_mono is None:
            now_mono = time.monotonic()

        visible: list[_OverlayMessage] = []
        if self._overlay_messages:
            for msg in reversed(self._overlay_messages):
                visible.append(msg)
                if len(visible) >= MAX_VISIBLE_ACTIVE_MESSAGES:
                    break
        extra = max(0, len(self._overlay_messages) - len(visible))

        if not visible:
            signature: tuple[object, ...] = ("empty",)
        else:
            signature = tuple(
                (
                    msg.event_id,
                    msg.created_ts,
                    msg.text,
                    msg.rule_id,
                    msg.rule_name,
                    msg.color,
                )
                for msg in visible
            ) + (("extra", extra),)

        if signature == self._messages_last_signature and not self._messages_dirty:
            self._messages_last_render_mono = now_mono
            return

        try:
            widget.configure(state="normal")
            widget.delete("1.0", tk.END)
            if not visible:
                widget.insert("1.0", "Sin mensajes activos", "msg_empty")
            else:
                for idx, msg in enumerate(visible):
                    color_hex = f"#{msg.color[0]:02x}{msg.color[1]:02x}{msg.color[2]:02x}"
                    tag = f"msg_line_{idx}"
                    if self._messages_line_colors.get(tag) != color_hex:
                        widget.tag_configure(tag, foreground=color_hex)
                        self._messages_line_colors[tag] = color_hex
                    stamp = time.strftime("%H:%M:%S", time.localtime(msg.created_ts))
                    rule_suffix = f" ({msg.rule_name or msg.rule_id})" if (msg.rule_name or msg.rule_id) else ""
                    line = f"{stamp} | {msg.text}{rule_suffix}"
                    widget.insert(tk.END, line + "\n", tag)
                if extra > 0:
                    widget.insert(tk.END, f"+{extra} más activos", "msg_more")
            self._messages_last_signature = signature
            self._messages_dirty = False
            valid_tags = {f"msg_line_{idx}" for idx in range(len(visible))}
            for tag in list(self._messages_line_colors):
                if tag.startswith("msg_line_") and tag not in valid_tags:
                    self._messages_line_colors.pop(tag, None)
        except tk.TclError:
            pass
        finally:
            self._messages_last_render_mono = now_mono
            try:
                widget.configure(state="disabled")
            except tk.TclError:
                pass

    def _cleanup_overlay_messages(self) -> bool:
        changed = False
        now = time.time()
        if self._overlay_messages:
            prev_count = len(self._overlay_messages)
            self._overlay_messages = [m for m in self._overlay_messages if (now - m.created_ts) < m.duration_sec]
            if len(self._overlay_messages) != prev_count:
                changed = True

        cutoff = now - MESSAGE_HISTORY_RETENTION_SEC
        while self._overlay_history and self._overlay_history[0].created_ts < cutoff:
            old = self._overlay_history.popleft()
            self._overlay_seen_event_ids.pop(old.event_id, None)
            changed = True
            if self._history_tree is not None:
                try:
                    self._history_tree.delete(old.event_id)
                except tk.TclError:
                    pass
        return changed

    @staticmethod
    def _hb_safe_text(value: object, default: str = "-") -> str:
        if value is None:
            return default
        text = str(value).strip()
        return text if text else default

    @staticmethod
    def _hb_fmt_seconds(value: object) -> str:
        if value is None:
            return "-"
        try:
            return f"{float(value):.2f} s"
        except Exception:
            return "-"

    @staticmethod
    def _hb_fmt_stamp(value: object) -> str:
        try:
            return time.strftime("%H:%M:%S", time.localtime(float(value)))
        except Exception:
            return "-"

    @staticmethod
    def _hb_render_entries(entries: list[tuple[str, str | None]]) -> str:
        width = 16
        lines: list[str] = []
        for label, value in entries:
            if value is None:
                lines.append(label)
                continue
            lines.append(f"{label:<{width}}: {value}")
        return "\n".join(lines)

    @staticmethod
    def _hb_parse_rtsp(url_value: object) -> tuple[str, str, str]:
        url = str(url_value or "").strip()
        if not url:
            return "-", "-", "-"
        try:
            parsed = urlparse(url)
            host = parsed.netloc or "-"
            path = parsed.path or "/"
            transport = "-"
            for key, value in parse_qsl(parsed.query, keep_blank_values=True):
                if key.lower() == "rtsp_transport":
                    transport = (value or "").strip().lower() or "-"
                    break
            return host, path, transport
        except Exception:
            return url, "-", "-"

    @staticmethod
    def _hb_stream_key(url_value: object) -> tuple[str, int | None, str] | None:
        url = str(url_value or "").strip()
        if not url:
            return None
        try:
            parsed = urlparse(url)
            if parsed.scheme.lower() != "rtsp":
                return None
            host = (parsed.hostname or "").strip().lower()
            if not host:
                return None
            try:
                port = parsed.port
            except Exception:
                port = None
            if port is None:
                port = 554
            path = (parsed.path or "/").strip()
            if not path:
                path = "/"
            if not path.startswith("/"):
                path = "/" + path
            return host, int(port), path.lower()
        except Exception:
            return None

    @staticmethod
    def _hb_same_stream(url_a: object, url_b: object) -> bool:
        key_a = RTSPViewerApp._hb_stream_key(url_a)
        key_b = RTSPViewerApp._hb_stream_key(url_b)
        if key_a is None or key_b is None:
            return False
        return key_a == key_b

    @staticmethod
    def _hb_semaphore(state_value: object) -> str:
        state = str(state_value or "").strip().lower()
        if "transmitiendo" in state:
            return "VERDE (OK)"
        if "reintentando" in state or "conectando" in state:
            return "AMBAR (ATENCION)"
        if "detenido" in state or "error" in state:
            return "ROJO (ERROR)"
        return "-"

    @staticmethod
    def _hb_extract_float(value: str) -> float | None:
        try:
            token = (value or "").strip().split(" ", 1)[0]
            return float(token)
        except Exception:
            return None

    def _hb_value_tag(self, label: str, value: str) -> str:
        label_n = (label or "").strip().lower()
        value_n = (value or "").strip().lower()
        if not value_n or value_n in {"-", "n/d", "none", "null"}:
            return "hb_muted"
        if "estado" in label_n or "semaforo" in label_n:
            if "ok" in value_n or "transmitiendo" in value_n or "verde" in value_n:
                return "hb_ok"
            if (
                "atencion" in value_n
                or "reintentando" in value_n
                or "conectando" in value_n
                or "ambar" in value_n
            ):
                return "hb_warn"
            if (
                "error" in value_n
                or "detenido" in value_n
                or "sin senal" in value_n
                or "rojo" in value_n
                or "fallo" in value_n
            ):
                return "hb_err"
            return "hb_value"
        if "ultimo frame" in label_n:
            sec = self._hb_extract_float(value_n)
            if sec is None:
                return "hb_muted"
            if sec <= 0.50:
                return "hb_ok"
            if sec <= 2.00:
                return "hb_warn"
            return "hb_err"
        if "tiempo estado" in label_n:
            sec = self._hb_extract_float(value_n)
            if sec is None:
                return "hb_muted"
            if sec <= 10.0:
                return "hb_ok"
            if sec <= 60.0:
                return "hb_warn"
            return "hb_err"
        if "activo" in label_n or label_n == "running":
            if value_n in {"si", "true", "on"}:
                return "hb_ok"
            if value_n in {"no", "false", "off"}:
                return "hb_err"
        if "frames" in label_n:
            amount = self._hb_extract_float(value_n)
            if amount is None:
                return "hb_muted"
            return "hb_ok" if amount > 0 else "hb_warn"
        if "cola rtsp" in label_n:
            amount = self._hb_extract_float(value_n)
            if amount is None:
                return "hb_muted"
            if amount <= 2.0:
                return "hb_ok"
            if amount <= 8.0:
                return "hb_warn"
            return "hb_err"
        if "hb puerto" in label_n:
            return "hb_ok"
        if "transporte" in label_n:
            return "hb_info"
        if "url" in label_n or "host" in label_n or "ruta" in label_n:
            return "hb_info"
        return "hb_value"

    @staticmethod
    def _hb_row_tag(label: str, value_tag: str) -> str:
        label_n = (label or "").strip().lower()
        if "estado" not in label_n and "semaforo" not in label_n:
            return ""
        if value_tag == "hb_ok":
            return "hb_row_ok"
        if value_tag == "hb_warn":
            return "hb_row_warn"
        if value_tag == "hb_err":
            return "hb_row_err"
        return ""

    def _ensure_hb_text_styles(self, widget: tk.Text) -> None:
        widget_key = str(widget)
        if widget_key in self._hb_styles_ready_widgets:
            return
        widget.tag_configure("hb_header", foreground="#0f2d57", background="#eef4ff", font=("Consolas", 9, "bold"))
        widget.tag_configure("hb_label", foreground="#475467", font=("Consolas", 9, "bold"))
        widget.tag_configure("hb_value", foreground="#1f2933")
        widget.tag_configure("hb_info", foreground="#155eef")
        widget.tag_configure("hb_ok", foreground="#067647", font=("Consolas", 9, "bold"))
        widget.tag_configure("hb_warn", foreground="#b54708", font=("Consolas", 9, "bold"))
        widget.tag_configure("hb_err", foreground="#b42318", font=("Consolas", 9, "bold"))
        widget.tag_configure("hb_muted", foreground="#98a2b3")
        widget.tag_configure("hb_line", foreground="#d0d5dd")
        widget.tag_configure("hb_row_ok", background="#ecfdf3")
        widget.tag_configure("hb_row_warn", background="#fff7ed")
        widget.tag_configure("hb_row_err", background="#fef3f2")
        self._hb_styles_ready_widgets.add(widget_key)

    def _apply_hb_text_styles(self, widget: tk.Text, text: str) -> None:
        for tag in (
            "hb_header",
            "hb_label",
            "hb_value",
            "hb_info",
            "hb_ok",
            "hb_warn",
            "hb_err",
            "hb_muted",
            "hb_line",
            "hb_row_ok",
            "hb_row_warn",
            "hb_row_err",
        ):
            widget.tag_remove(tag, "1.0", tk.END)

        lines = text.splitlines()
        for idx, raw in enumerate(lines):
            row = idx + 1
            line = raw.rstrip("\n")
            start = f"{row}.0"
            end = f"{row}.end"
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                widget.tag_add("hb_header", start, end)
                continue
            if set(stripped) == {"-"}:
                widget.tag_add("hb_line", start, end)
                continue
            if ":" not in line:
                widget.tag_add("hb_value", start, end)
                continue

            col = line.find(":")
            label_start = start
            label_end = f"{row}.{col}"
            value_start = f"{row}.{col + 1}"
            value = line[col + 1 :].strip()
            tag = self._hb_value_tag(line[:col], value)
            row_tag = self._hb_row_tag(line[:col], tag)
            if row_tag:
                widget.tag_add(row_tag, start, end)
            widget.tag_add("hb_label", label_start, label_end)
            widget.tag_add(tag, value_start, end)

    def _format_hb_local_viewer(self, payload: dict) -> str:
        state = self._hb_safe_text(payload.get("state"))
        host, path, transport = self._hb_parse_rtsp(payload.get("rtsp_url"))
        ack_ok = bool(self._ack_from_detector_ok and self._detector_heartbeat_fresh())
        ack_text = "Si" if ack_ok else "No"
        state_raw = str(payload.get("state", "")).strip().lower()
        video_fresh = "transmitiendo" in state_raw
        if video_fresh and ack_ok:
            link_text = "VERDE (Video+ACK)"
        elif video_fresh and not ack_ok:
            link_text = "AMBAR (Video sin ACK)"
        elif ack_ok:
            link_text = "AMBAR (Sin video)"
        else:
            link_text = "AMBAR (Sin video+ACK)"
        entries: list[tuple[str, str | None]] = [
            ("[RESUMEN]", None),
            ("Estado", state),
            ("Semaforo", self._hb_semaphore(state)),
            ("Beat", self._hb_safe_text(payload.get("beat"))),
            ("Beat seq", self._hb_safe_text(payload.get("beat_seq"))),
            ("Hora", self._hb_fmt_stamp(payload.get("ts"))),
            ("", None),
            ("[SESION]", None),
            ("Sesion", self._hb_safe_text(payload.get("session_id"))),
            ("Instancia", self._hb_safe_text(payload.get("instance_id"))),
            ("DET eco", f"{self._det_beat_echo or '-'} / {self._det_seq_echo or '-'}"),
            ("ACK detector", ack_text),
            ("Enlace bidireccional", link_text),
            ("", None),
            ("[STREAM]", None),
            ("Host", host),
            ("Ruta", path),
            ("Transporte", transport),
            ("HB puerto", self._hb_safe_text(payload.get("hb_port"))),
            ("Ultimo frame", self._hb_fmt_seconds(payload.get("since_last_frame"))),
        ]
        return self._hb_render_entries(entries)

    def _format_hb_remote_viewer(self, envelope: dict, addr: tuple[str, int], info: dict | None) -> str:
        sender = self._hb_safe_text(envelope.get("sender"), addr[0])
        entries: list[tuple[str, str | None]] = [
            ("[ORIGEN]", None),
            ("Origen", f"{sender} @ {addr[0]}:{addr[1]}"),
            ("Hora", self._hb_fmt_stamp(envelope.get("ts"))),
        ]
        if isinstance(info, dict):
            state = self._hb_safe_text(info.get("state"))
            reason = self._hb_safe_text(info.get("state_reason"), "")
            state_view = state if not reason else f"{state} ({reason})"
            host, path, transport = self._hb_parse_rtsp(info.get("rtsp_url"))
            entries.extend(
                [
                    ("", None),
                    ("[SESION]", None),
                    ("Sesion", self._hb_safe_text(info.get("session_id"))),
                    ("Instancia", self._hb_safe_text(info.get("instance_id"))),
                    ("Beat", self._hb_safe_text(info.get("beat"))),
                    ("Beat seq", self._hb_safe_text(info.get("beat_seq"))),
                    ("", None),
                    ("[DETECTOR]", None),
                    ("Estado detector", state_view),
                    ("Semaforo", self._hb_semaphore(state)),
                    ("ACK a este visor", "Si" if self._ack_from_detector_ok else "No"),
                    ("Modo ACK", "Legacy sin ACK" if self._ack_source_legacy else "ACK v2"),
                    ("HB puerto det.", self._hb_safe_text(info.get("hb_port"))),
                    ("Frames enviados", self._hb_safe_text(info.get("frames_sent"))),
                    ("Cola RTSP", self._hb_safe_text(info.get("rtsp_queue_size"))),
                    ("Ultimo frame", self._hb_fmt_seconds(info.get("since_last_frame"))),
                    ("Tiempo estado", self._hb_fmt_seconds(info.get("state_since"))),
                    ("", None),
                    ("[STREAM]", None),
                    ("Host", host),
                    ("Ruta", path),
                    ("Transporte", transport),
                ]
            )
            return self._hb_render_entries(entries)

        raw_text = self._hb_safe_text(envelope.get("text"), "")
        rendered = self._hb_render_entries(entries)
        return f"{rendered}\nPayload:\n{raw_text}"

    # Discovery
    def _init_discovery(self) -> None:
        if not self._auto_discovery_enabled:
            return
        self._discovery_listener = DiscoveryListener(
            name="viewer",
            tk_root=self.root,
            on_message=self._on_discovery_message,
        )
        if not self._discovery_listener.start():
            self._log("Discovery inactivo (no se pudo abrir socket multicast).", logging.WARNING)
            self._discovery_listener = None
            return
        self._prune_discovery_sessions()
        self._auto_pair_from_discovery()

    def _on_discovery_message(self, payload: dict, _addr: tuple[str, int]) -> None:
        parsed = parse_discovery_payload(payload)
        if not parsed:
            return
        session_id = str(parsed.get("session_id", "")).strip()
        if not session_id:
            return

        event_type = str(parsed.get("type", "announce") or "announce").strip().lower()
        if event_type == "bye":
            self._discovery_sessions.pop(session_id, None)
        else:
            enriched = dict(parsed)
            enriched["last_seen_monotonic"] = time.monotonic()
            self._discovery_sessions[session_id] = enriched
        self._auto_pair_from_discovery()

    def _prune_discovery_sessions(self) -> None:
        now_mono = time.monotonic()
        to_remove: list[str] = []
        for sid, payload in self._discovery_sessions.items():
            ttl = float(payload.get("ttl_sec", DISCOVERY_TTL_SEC) or DISCOVERY_TTL_SEC)
            last_seen = float(payload.get("last_seen_monotonic", now_mono))
            if (now_mono - last_seen) > max(2.0, ttl):
                to_remove.append(sid)
        for sid in to_remove:
            self._discovery_sessions.pop(sid, None)

        if to_remove:
            self._auto_pair_from_discovery()
        self._discovery_job = self.root.after(DISCOVERY_SCAN_INTERVAL_MS, self._prune_discovery_sessions)

    def _bind_session_from_url(self, url: str, *, update_targets: bool = False) -> bool:
        target_key = self._hb_stream_key(url)
        if target_key is None:
            return False
        if not self._discovery_sessions:
            return False

        now_mono = time.monotonic()
        best_sid = ""
        best_payload: dict[str, object] | None = None
        best_score: tuple[int, float] | None = None

        for sid, payload in self._discovery_sessions.items():
            if not isinstance(payload, dict):
                continue
            p_url = str(payload.get("rtsp_url", "")).strip()
            p_key = self._hb_stream_key(p_url)
            if p_key is None or p_key != target_key:
                continue

            try:
                hb_port = int(payload.get("hb_port") or 0)
            except Exception:
                hb_port = 0
            if hb_port <= 0 or hb_port > 65535:
                continue

            ttl = float(payload.get("ttl_sec", DISCOVERY_TTL_SEC) or DISCOVERY_TTL_SEC)
            last_seen = float(payload.get("last_seen_monotonic", 0.0) or 0.0)
            if last_seen > 0.0 and (now_mono - last_seen) > max(2.0, ttl):
                continue

            state = str(payload.get("state", "")).strip().lower()
            alive = 0 if state == "detenido" else 1
            score = (alive, last_seen)
            if best_score is None or score > best_score:
                best_score = score
                best_sid = sid
                best_payload = payload

        if not best_sid or best_payload is None:
            return False

        changed = False
        if self._session_id != best_sid:
            self._session_id = best_sid
            changed = True
        try:
            hb_port_new = int(best_payload.get("hb_port") or 0)
        except Exception:
            hb_port_new = 0
        if hb_port_new > 0 and self._detector_hb_port != hb_port_new:
            self._detector_hb_port = hb_port_new
            changed = True

        if update_targets:
            self._refresh_heartbeat_targets(url)
        if changed:
            self._log(
                f"Heartbeat enlazado por URL: sesion {self._session_id} (hb_port={self._detector_hb_port})",
                logging.INFO,
            )
        return True

    def _select_auto_session(self) -> dict[str, object] | None:
        if not self._discovery_sessions:
            return None
        sessions = dict(self._discovery_sessions)
        active_sessions = {
            sid: payload
            for sid, payload in sessions.items()
            if str(payload.get("state", "")).strip().lower() != "detenido"
        }
        if active_sessions:
            sessions = active_sessions

        if self._preferred_session:
            preferred = sessions.get(self._preferred_session)
            if isinstance(preferred, dict):
                return preferred

        if self._preferred_url:
            for payload in sessions.values():
                if str(payload.get("rtsp_url", "")).strip() == self._preferred_url:
                    return payload

        if self._session_id:
            sticky = sessions.get(self._session_id)
            if isinstance(sticky, dict):
                return sticky

        selected_id = pick_round_robin(list(sessions.keys()), self._round_robin_counter_file)
        if selected_id is None:
            return None
        selected = sessions.get(selected_id)
        return selected if isinstance(selected, dict) else None

    def _auto_pair_from_discovery(self) -> None:
        if not self._auto_discovery_enabled:
            return

        selected = self._select_auto_session()
        if not isinstance(selected, dict):
            return

        session_id = str(selected.get("session_id", "")).strip()
        rtsp_url = str(selected.get("rtsp_url", "")).strip()
        hb_port = selected.get("hb_port")
        if not session_id or not rtsp_url:
            return
        if not isinstance(hb_port, int) or not (0 < hb_port <= 65535):
            return

        changed = (session_id != self._session_id) or (rtsp_url != (self.rtsp_url_var.get() or "").strip())
        self._session_id = session_id
        self._detector_hb_port = int(hb_port)
        self._set_rtsp_url(rtsp_url, auto=True)
        self._refresh_heartbeat_targets(rtsp_url)
        if changed:
            self._log(f"Emparejado auto con sesion {session_id} -> {rtsp_url}", logging.INFO)
            if self._thread and self._thread.is_alive():
                self._stop_stream()
                self._start_stream(rtsp_url)

    # Heartbeat
    def _init_heartbeat(self) -> None:
        self._hb_bridge = None
        self._hb_listen_mode = "uninitialized"
        listen_candidates = [HEARTBEAT_VIEWER_PORT, 0]
        for listen_port in listen_candidates:
            bridge = IPCHeartbeatBridge(
                name="visor",
                listen_port=listen_port,
                tk_root=self.root,
                on_message=self._on_heartbeat_message,
            )
            if bridge.start():
                self._hb_bridge = bridge
                if int(bridge.actual_listen_port or 0) == HEARTBEAT_VIEWER_PORT:
                    self._hb_listen_mode = "fixed_9102"
                else:
                    self._hb_listen_mode = "dynamic"
                break
        if self._hb_bridge is None:
            self._set_textarea(self._hb_local_box, "Heartbeat inactivo (puerto ocupado)")
            return
        if self._hb_listen_mode != "fixed_9102":
            self._log(
                f"Heartbeat visor en puerto dinamico {self._hb_bridge.actual_listen_port} (fallback).",
                logging.WARNING,
            )

        self._refresh_heartbeat_targets(self.rtsp_url_var.get())
        self._update_restart_button_state()
        self._schedule_heartbeat()

    def _refresh_heartbeat_targets(self, url: str | None) -> None:
        if self._hb_bridge is None:
            return
        url_value = str(url or "").strip()
        if not self._detector_hb_port and self._auto_discovery_enabled:
            self._bind_session_from_url(url_value, update_targets=False)
        bridge = self._hb_bridge
        bridge.clear_targets()
        target_ports: set[int] = {HEARTBEAT_DETECTOR_PORT}
        if isinstance(self._detector_hb_port, int) and (0 < self._detector_hb_port <= 65535):
            target_ports.add(int(self._detector_hb_port))

        for port in target_ports:
            bridge.add_target(("127.0.0.1", port))

        try:
            local_ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            local_ip = ""
        if local_ip:
            for port in target_ports:
                bridge.add_target((local_ip, port))

        if url_value:
            try:
                host = urlparse(url_value).hostname
                if host and host not in {"127.0.0.1", "localhost"}:
                    for port in target_ports:
                        bridge.add_target((host, port))
            except Exception:
                pass
        self._update_restart_button_state()

    def _schedule_heartbeat(self) -> None:
        letter = next(self._hb_cycle)
        self._vis_beat_seq += 1
        beat_token = f"VIS-{letter}"
        payload = self._heartbeat_payload(beat_token=beat_token)
        payload["stamp"] = time.strftime("%H:%M:%S")

        text = json.dumps(payload, ensure_ascii=False)
        self._set_textarea(self._hb_local_box, self._format_hb_local_viewer(payload))

        if self._hb_bridge is not None:
            self._hb_bridge.send_message(text)

        self._hb_job = self.root.after(int(HEARTBEAT_INTERVAL_SEC * 1000), self._schedule_heartbeat)

    def _on_heartbeat_message(self, payload: dict, addr: tuple[str, int]) -> None:
        text = payload.get("text") or ""
        try:
            raw_info = json.loads(text)
        except Exception:
            raw_info = None
        info = parse_heartbeat_payload(raw_info, expected_role=HB_ROLE_DETECTOR) if isinstance(raw_info, dict) else None
        if isinstance(raw_info, dict) and info is None:
            info = dict(raw_info)
        if isinstance(info, dict):
            incoming_session = str(info.get("session_id", "")).strip()
            incoming_url = str(info.get("rtsp_url", "")).strip()
            incoming_key = self._hb_stream_key(incoming_url)
            local_url = str(self.rtsp_url_var.get() or "").strip()
            local_key = self._hb_stream_key(local_url)
            expected_session = str(self._session_id or "").strip()

            if incoming_session:
                if expected_session and incoming_session != expected_session:
                    return
                # Si el visor no esta fijado por sesion, exigir coincidencia de stream.
                if not expected_session:
                    if incoming_key is None or local_key is None or incoming_key != local_key:
                        return
                # Incluso con sesion valida, si ambas URLs existen y difieren, no enlazar.
                elif incoming_key is not None and local_key is not None and incoming_key != local_key:
                    return
            else:
                if incoming_key is None or local_key is None or incoming_key != local_key:
                    return

            hydrate_changed = False
            try:
                incoming_hb_port = int(info.get("hb_port") or 0)
            except Exception:
                incoming_hb_port = 0
            if incoming_session and not expected_session:
                self._session_id = incoming_session
                expected_session = incoming_session
                hydrate_changed = True
            if (
                incoming_hb_port > 0
                and incoming_hb_port <= 65535
                and self._detector_hb_port != incoming_hb_port
            ):
                self._detector_hb_port = incoming_hb_port
                hydrate_changed = True
            if hydrate_changed:
                self._refresh_heartbeat_targets(local_url)
                self._update_restart_button_state()

            self._last_detector_hb_ts = time.monotonic()
            try:
                self._last_detector_seq = int(info.get("beat_seq") or 0)
            except Exception:
                self._last_detector_seq = 0
            self._last_detector_beat = str(info.get("beat", "")).strip()
            self._det_seq_echo = int(self._last_detector_seq or 0)
            self._det_beat_echo = self._last_detector_beat

            try:
                hb_proto = int(info.get("hb_proto") or 1)
            except Exception:
                hb_proto = 1
            self._ack_source_legacy = hb_proto < HB_PROTO_VERSION
            ack_ok = False
            if not self._ack_source_legacy:
                viewer_acks = info.get("viewer_acks") if isinstance(info.get("viewer_acks"), list) else []
                ack_entry = find_heartbeat_ack(viewer_acks, self.viewer_instance_id)
                if isinstance(ack_entry, dict):
                    try:
                        echoed_viewer_seq = int(ack_entry.get("viewer_seq") or 0)
                    except Exception:
                        echoed_viewer_seq = 0
                    min_expected = max(0, int(self._vis_beat_seq) - max(1, int(HB_ACK_MAX_LAG)))
                    ack_ok = bool(ack_entry.get("ack_ok")) and echoed_viewer_seq >= min_expected
            self._ack_from_detector_ok = ack_ok

        self._set_textarea(self._hb_remote_box, self._format_hb_remote_viewer(payload, addr, info))

        if isinstance(info, dict) and info.get("type") == "overlay_message":
            self._add_overlay_message(info.get("payload"))

    def _heartbeat_payload(self, *, beat_token: str, control: dict[str, object] | None = None) -> dict:
        now = time.time()
        with self._frame_lock:
            last_frame_wall = self._latest_frame_ts
        since_frame = None
        if last_frame_wall:
            since_frame = max(0.0, time.monotonic() - last_frame_wall)
        running = bool(self._thread and self._thread.is_alive())
        frame_fresh = bool(since_frame is not None and since_frame <= STREAM_STALE_SEC)
        if running and frame_fresh:
            state_value = "transmitiendo"
            state_reason = "frames_recibidos"
        elif running:
            state_value = "reintentando"
            state_reason = "sin_frames"
        else:
            state_value = "detenido"
            state_reason = "detenido"

        payload = {
            "hb_proto": HB_PROTO_VERSION,
            "role": "viewer",
            "session_id": self._session_id,
            "instance_id": self.viewer_instance_id,
            "beat": beat_token,
            "beat_seq": int(self._vis_beat_seq),
            "det_seq_echo": int(self._det_seq_echo),
            "det_beat_echo": str(self._det_beat_echo or ""),
            "state": state_value,
            "state_reason": state_reason,
            "rtsp_url": (self.rtsp_url_var.get() or "").strip(),
            "hb_port": int(self._hb_bridge.actual_listen_port) if self._hb_bridge is not None else 0,
            "since_last_frame": since_frame,
            "ts": now,
        }
        if isinstance(control, dict):
            payload["control"] = dict(control)
        return payload

    def _stop_heartbeat(self) -> None:
        if self._hb_job is not None:
            try:
                self.root.after_cancel(self._hb_job)
            except Exception:
                pass
            self._hb_job = None
        if self._hb_bridge is not None:
            try:
                self._hb_bridge.send_message("VIS-STOP")
            except Exception:
                pass
            self._hb_bridge.stop()
            self._hb_bridge = None
        if self._discovery_job is not None:
            try:
                self.root.after_cancel(self._discovery_job)
            except Exception:
                pass
            self._discovery_job = None
        if self._discovery_listener is not None:
            try:
                self._discovery_listener.stop()
            except Exception:
                pass
            self._discovery_listener = None
        if self._restart_request_cooldown_job is not None:
            try:
                self.root.after_cancel(self._restart_request_cooldown_job)
            except Exception:
                pass
            self._restart_request_cooldown_job = None
        self._update_restart_button_state()

    # Close
    def _on_close(self) -> None:
        self._last_url = (self.rtsp_url_var.get() or "").strip()
        self._save_settings()
        self._stop_stream()
        self._stop_heartbeat()
        if self._details_window is not None:
            try:
                self._details_window.destroy()
            except tk.TclError:
                pass
        self.root.destroy()


def main() -> None:
    cli_args = _parse_cli_args()
    root = tk.Tk()
    app = RTSPViewerApp(root, cli_args=cli_args)
    root.mainloop()


if __name__ == "__main__":
    main()
