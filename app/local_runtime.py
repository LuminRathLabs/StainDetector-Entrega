"""Explicit local-video mode; imported by the detector and PLC entry points."""
from __future__ import annotations

import copy
import os
import queue
import time
import subprocess
import threading


def is_local_mode() -> bool:
    return os.environ.get('STAINDETECTOR_LOCAL', '').strip().lower() in {'1', 'true', 'yes'}


def local_config_payload(data: object) -> dict:
    if not isinstance(data, dict):
        data = {}
    if not is_local_mode():
        return data
    result = copy.deepcopy(data)
    result.update(source_mode='Archivo', send_to_plc_enabled=False, rtsp_out_enable=False)
    # A loaded profile must not restart PLC polling through a dashboard widget.
    result['dashboard_widgets'] = [
        w for w in result.get('dashboard_widgets', [])
        if isinstance(w, dict) and w.get('type') != 'plc_value'
    ]
    return result


def put_frame_in_order(target, item, active, paused=lambda: False) -> bool:
    """Wait for the consumer without discarding a frame; Stop remains responsive."""
    while active():
        if paused():
            time.sleep(0.02)
            continue
        try:
            target.put(item, timeout=0.05)
            return True
        except queue.Full:
            continue
    return False


class LocalVideoWriter:
    """Synchronous H.264 export; backpressure keeps every annotated frame."""
    def __init__(self, path, width, height, fps, ffmpeg):
        self.lock = threading.RLock()
        self.proc = None
        self.log_path = str(path) + '.ffmpeg.log'
        self.log = open(self.log_path, 'wb')
        cmd = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
               '-f', 'rawvideo', '-vcodec', 'rawvideo', '-s', f'{width}x{height}',
               '-pix_fmt', 'bgr24', '-r', str(fps), '-i', '-', '-an',
               '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '23',
               '-threads', '2', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', str(path)]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=self.log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        except Exception:
            self.log.close()
            raise

    def isOpened(self):
        return self.proc is not None and self.proc.poll() is None

    def write(self, frame):
        with self.lock:
            if not self.isOpened():
                raise RuntimeError(f'El grabador de video no esta activo. Detalle: {self.log_path}')
            try:
                self.proc.stdin.write(frame.tobytes())
            except (OSError, ValueError) as exc:
                raise RuntimeError(f'No se pudo guardar el video. Detalle: {self.log_path}') from exc

    def release(self):
        with self.lock:
            proc, self.proc = self.proc, None
            if proc is None:
                return
            try:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    code = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    raise RuntimeError(f'El grabador no pudo finalizar. Detalle: {self.log_path}')
                if code:
                    raise RuntimeError(f'FFmpeg finalizo con error {code}. Detalle: {self.log_path}')
            finally:
                self.log.close()
