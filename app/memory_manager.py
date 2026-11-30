# -*- coding: utf-8 -*-
"""
Gestión ligera de presión de memoria (RAM/VRAM) para ManchasGuida.

Objetivo:
- Evitar degradación prolongada liberando caches de PyTorch cuando hay presión.
- No interfiere con el rendimiento salvo en umbrales de estrés.
"""

from __future__ import annotations

import gc
import os
import time
import logging

try:
    import psutil
except Exception:  # noqa: BLE001
    psutil = None  # type: ignore[assignment]

try:
    import torch
except Exception:  # noqa: BLE001
    torch = None  # type: ignore[assignment]


class MemoryManager:
    def __init__(
        self,
        *,
        preprocess_cache: object | None = None,
        logger: logging.Logger | None = None,
        interval_sec: float = 60.0,
        ram_pct: float = 88.0,
        gpu_pct: float = 90.0,
        min_rss_gb: float = 2.5,
        frag_ratio: float = 0.35,
        frag_reserved_gb: float = 0.75,
    ) -> None:
        self._preprocess_cache = preprocess_cache
        self._logger = logger or logging.getLogger("MemoryManager")
        self._interval_sec = float(max(5.0, interval_sec))
        self._ram_pct = float(max(0.0, min(100.0, ram_pct)))
        self._gpu_pct = float(max(0.0, min(100.0, gpu_pct)))
        self._min_rss_gb = float(max(0.0, min_rss_gb))
        self._frag_ratio = float(max(0.0, min(1.0, frag_ratio)))
        self._frag_reserved_gb = float(max(0.0, frag_reserved_gb))
        self._last_trim_ts = 0.0
        self._cuda_total_mem: int | None = None

    def tick(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_trim_ts) < self._interval_sec:
            return

        should_trim = bool(force)
        ram_pct = None
        rss_gb = None
        if psutil is not None:
            try:
                vm = psutil.virtual_memory()
                ram_pct = float(vm.percent)
                if ram_pct >= self._ram_pct:
                    should_trim = True
                proc = psutil.Process(os.getpid())
                rss_gb = proc.memory_info().rss / (1024 ** 3)
                if rss_gb < self._min_rss_gb and not force:
                    # Evitar recortes agresivos si el proceso es pequeño.
                    should_trim = False
            except Exception:
                pass

        gpu_pct = None
        frag_ratio = None
        if torch is not None:
            try:
                if torch.cuda.is_available():
                    if self._cuda_total_mem is None:
                        props = torch.cuda.get_device_properties(0)
                        self._cuda_total_mem = int(getattr(props, "total_memory", 0) or 0)
                    total_mem = self._cuda_total_mem or 0
                    reserved = int(torch.cuda.memory_reserved(0))
                    allocated = int(torch.cuda.memory_allocated(0))
                    if total_mem > 0:
                        gpu_pct = (reserved / total_mem) * 100.0
                        if gpu_pct >= self._gpu_pct:
                            should_trim = True
                    if reserved > 0:
                        frag_ratio = (reserved - allocated) / reserved
                        if (
                            frag_ratio >= self._frag_ratio
                            and (reserved / (1024 ** 3)) >= self._frag_reserved_gb
                        ):
                            should_trim = True
            except Exception:
                pass

        if not should_trim:
            return

        self._last_trim_ts = now
        self._trim_torch_caches()
        try:
            self._logger.info(
                "MemTrim ejecutado (RAM=%.1f%% RSS=%.2f GB VRAM=%.1f%% FRAG=%.2f).",
                ram_pct if ram_pct is not None else -1.0,
                rss_gb if rss_gb is not None else -1.0,
                gpu_pct if gpu_pct is not None else -1.0,
                frag_ratio if frag_ratio is not None else -1.0,
            )
        except Exception:
            pass

    def _trim_torch_caches(self) -> None:
        try:
            gc.collect()
        except Exception:
            pass
        self._clear_preprocess_cache()
        if torch is not None:
            try:
                if torch.cuda.is_available():
                    try:
                        torch.cuda.synchronize()
                    except Exception:
                        pass
                    try:
                        torch.cuda.empty_cache()
                    except Exception:
                        pass
                    try:
                        torch.cuda.ipc_collect()
                    except Exception:
                        pass
            except Exception:
                pass

    def _clear_preprocess_cache(self) -> None:
        cache = self._preprocess_cache
        if cache is None:
            return
        try:
            clear_fn = getattr(cache, "clear", None)
            if callable(clear_fn):
                clear_fn()
                return
        except Exception:
            pass
        try:
            cpu_pool = getattr(cache, "cpu_pool", None)
            if isinstance(cpu_pool, dict):
                cpu_pool.clear()
        except Exception:
            pass
        try:
            gpu_pool = getattr(cache, "gpu_pool", None)
            if isinstance(gpu_pool, list):
                gpu_pool.clear()
        except Exception:
            pass
        try:
            event_pool = getattr(cache, "event_pool", None)
            if isinstance(event_pool, list):
                event_pool.clear()
        except Exception:
            pass
