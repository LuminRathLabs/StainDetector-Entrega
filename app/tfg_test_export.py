"""Export a 120-frame human-review sample from StainDetector's own render path.

Inference, class filtering, masks, and sector overlays remain the application's
normal local-mode pipeline. This module records frames already produced there.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import html
import importlib.metadata
import json
import os
import platform
import random
import sys
import time
import traceback
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk
from typing import Any

import cv2
import numpy as np

SAMPLE_COUNT = 120
SAMPLE_SEED = 20261017
SAMPLE_MANIFEST = Path(__file__).with_name("tfg_test_sample_120.json")
REVIEW_CATEGORIES = [
    ("correcta", "Todo correcto"),
    ("falso_positivo", "Hay falso positivo"),
    ("omision", "Falta una detección"),
    ("ambos", "Hay ambos errores"),
    ("clase_incorrecta", "Clase incorrecta"),
    ("indecidible", "No puedo decidir"),
]


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if hasattr(value, "__dict__"):
        return _jsonable(vars(value))
    try:
        return float(value)
    except Exception:
        return str(value)


def _write_json(path: Path, value: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(_jsonable(value), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return None


def _video_info(path: str | Path) -> dict[str, Any]:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        cap.release()
        raise RuntimeError(f"OpenCV no puede abrir el vídeo: {path}")
    info = {
        "width": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
        "height": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
        "fps_nominal": float(cap.get(cv2.CAP_PROP_FPS) or 0.0),
        "declared_frame_count": int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0),
    }
    cap.release()
    fps = info["fps_nominal"]
    info["duration_s_nominal"] = info["declared_frame_count"] / fps if fps > 0 else None
    return info


def _stratified_sample(total_frames: int, fps: float) -> list[dict[str, Any]]:
    total_frames = max(0, int(total_frames))
    if total_frames == 0:
        raise RuntimeError("El vídeo no declara fotogramas decodificables.")
    count = min(SAMPLE_COUNT, total_frames)
    rng = random.Random(SAMPLE_SEED)
    if total_frames <= count:
        indices = sorted(rng.sample(range(total_frames), total_frames))
    else:
        indices = []
        for stratum in range(count):
            lo = (stratum * total_frames) // count
            hi = ((stratum + 1) * total_frames) // count
            indices.append(rng.randrange(lo, max(lo + 1, hi)))
    return [
        {"sample_id": i + 1, "frame_index": int(idx),
         "time_s": round(idx / fps, 5) if fps > 0 else None, "stratum": i}
        for i, idx in enumerate(indices)
    ]


def _sample_plan(video_hash: str, info: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    try:
        manifest = json.loads(SAMPLE_MANIFEST.read_text(encoding="utf-8-sig"))
        ref_hash = str(manifest.get("reference_video", {}).get("sha256", "")).upper()
        frames = manifest.get("frames", [])
        if ref_hash and ref_hash == video_hash and len(frames) == SAMPLE_COUNT:
            rows = [
                {
                    "sample_id": int(row["sample_id"]),
                    "frame_index": int(row["frame_index"]),
                    "time_s": float(row["time_s"]),
                    "source_frame_index": int(row.get("source_frame_index", row["frame_index"])),
                    "stratum": int(row.get("stratum", int(row["sample_id"]) - 1)),
                }
                for row in frames
            ]
            if all(0 <= r["frame_index"] < int(info["declared_frame_count"]) for r in rows):
                method = str(manifest.get("method", "Muestra fija previa: se reutilizan exactamente sus 120 índices de fotograma."))
                return rows, method
    except Exception:
        pass
    return (
        _stratified_sample(info["declared_frame_count"], info["fps_nominal"]),
        "Muestreo temporal uniforme reproducible con random.Random y semilla 20261017.",
    )


def _config_snapshot(app: Any) -> dict[str, Any]:
    runtime = getattr(app, "_runtime_cfg", {}) or {}
    requested = (
        "conf", "iou", "imgsz1", "imgsz1_h", "imgsz2", "imgsz2_h", "max_det",
        "topk_draw", "filter_in_model", "agnostic_nms", "use_half", "use_retina_masks",
        "show_masks", "show_boxes", "show_names", "show_confidence", "masks_as_contours",
        "highlight_tiny", "auto_skip", "target_fps", "det_stride", "max_fps_video_file",
        "enable_m1", "enable_m2", "sector_logic_enabled", "sector_visual_enabled",
        "render_restriction_mode",
    )
    rt = {key: runtime.get(key) for key in requested if key in runtime}
    for attr, key in (("conf", "conf_ui"), ("iou", "iou_ui"), ("max_det", "max_det_ui")):
        try:
            value = getattr(app, attr)
            if key not in rt:
                rt[key] = value.get() if hasattr(value, "get") else value
        except Exception:
            pass
    model_path = ""
    try:
        model_path = str(app.model_path.get()).strip()
    except Exception:
        pass
    sector = getattr(app, "sectorizador", None)
    sector_cfg = {}
    if sector is not None:
        for key in ("config_bordes", "config_sectores"):
            value = getattr(sector, key, None)
            if value is not None:
                sector_cfg[key] = _jsonable(vars(value) if hasattr(value, "__dict__") else value)
    model_hash = None
    try:
        if model_path and Path(model_path).is_file():
            model_hash = _sha256(model_path)
    except Exception:
        pass
    return {
        "model_path": model_path,
        "model_sha256": model_hash,
        "runtime_settings": _jsonable(rt),
        "class_settings": _jsonable(getattr(app, "class_cfg", {})),
        "sectorizer": sector_cfg,
        "note": "Configuración actual de la aplicación; no se ajustaron parámetros para esta prueba.",
    }


def _hardware_snapshot(app: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "cpu": platform.processor() or platform.machine(),
        "logical_cpu_count": os.cpu_count(),
        "cuda_device": str(getattr(app, "device", None)),
        "gpu_name": None,
        "gpu_memory_total_bytes": None,
        "software": {
            "torch": _version("torch"),
            "ultralytics": _version("ultralytics"),
            "opencv_python": _version("opencv-python"),
            "pillow": _version("Pillow"),
            "numpy": np.__version__,
        },
    }
    try:
        import torch
        if torch.cuda.is_available():
            device = torch.cuda.current_device()
            props = torch.cuda.get_device_properties(device)
            result["gpu_name"] = props.name
            result["gpu_memory_total_bytes"] = int(props.total_memory)
            result["cuda_device"] = f"cuda:{device}"
    except Exception:
        pass
    return result


class TestExportSession:
    """Records results emitted by the app's own render thread."""

    def __init__(self, app: Any, video_path: str, output_parent: str | Path):
        self.app = app
        self.video_path = Path(video_path).resolve()
        self.output_parent = Path(output_parent).resolve()
        self.output_parent.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"Prueba_TFG_120_{stamp}"
        self.root = self.output_parent / name
        suffix = 1
        while self.root.exists():
            self.root = self.output_parent / f"{name}_{suffix:02d}"
            suffix += 1
        self.images_dir = self.root / "images"
        self.originals_dir = self.root / "originals"
        self.masks_dir = self.root / "masks"
        for directory in (self.images_dir, self.originals_dir, self.masks_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.video_info = _video_info(self.video_path)
        self.video_sha256 = _sha256(self.video_path)
        self.sample_frames, self.sample_method = _sample_plan(self.video_sha256, self.video_info)
        self.sample_by_index = {int(row["frame_index"]): row for row in self.sample_frames}
        self.sampled: dict[int, dict[str, Any]] = {}
        self.config = _config_snapshot(app)
        self.started_at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        self.started_perf = time.perf_counter()
        self.finished = False
        self.error: str | None = None
        self.processed_frames = 0
        self.raw_detection_total = 0
        self.detections_by_class: dict[str, int] = {}
        self._infer_ms: list[float] = []
        self._render_fps: list[float] = []
        self._last_render_perf: float | None = None
        self._csv_file = (self.root / "frame_performance.csv").open("w", newline="", encoding="utf-8-sig")
        self._csv = csv.DictWriter(self._csv_file, fieldnames=(
            "decoded_frame_index", "time_s", "inference_latency_m1_ms", "inference_latency_m2_ms",
            "draw_ms", "sectorizer_ms", "render_cycle_ms", "render_output_fps",
            "raw_detections_m1", "raw_detections_m2", "raw_class_counts_json",
        ))
        self._csv.writeheader()
        self.progress_window: tk.Toplevel | None = None
        self.progress_label: ttk.Label | None = None
        self.progress_bar: ttk.Progressbar | None = None
        self._last_flush = 0
        self._write_initial_files()

    def _write_initial_files(self) -> None:
        _write_json(self.root / "sample_manifest.json", {
            "seed": SAMPLE_SEED, "sample_size": len(self.sample_frames),
            "method": self.sample_method, "frames": self.sample_frames,
            "source_video_sha256": self.video_sha256,
        })
        _write_json(self.root / "run_config.json", {
            "started_at": self.started_at, "source_video": str(self.video_path),
            "source_video_sha256": self.video_sha256, "video": self.video_info,
            "model": self.config,
            "sampling": {"seed": SAMPLE_SEED, "count": len(self.sample_frames), "method": self.sample_method},
            "review_protocol": {
                "type": "revisión humana asistida por fotograma",
                "human_review_required": True,
                "object_precision_recall_f1": "pendiente; no se dibujan cajas o máscaras de referencia",
                "ratings": [key for key, _label in REVIEW_CATEGORIES],
            },
        })
        _write_json(self.root / "metrics_pending.json", {
            "status": "PENDIENTE DE REVISIÓN HUMANA",
            "tp_fp_fn_precision_recall_f1": None,
            "reason": "La valoración por fotograma no constituye anotación espacial de cada objeto.",
        })

    def wants_frame(self, frame_index: int) -> bool:
        return int(frame_index) in self.sample_by_index

    def _arrays(self, result: Any) -> tuple[Any, Any, Any, Any, Any]:
        if result is None:
            return None, None, None, {}, None
        try:
            boxes, confs, classes, names = self.app._result_arrays(result)
        except Exception:
            boxes, confs, classes, names = None, None, None, {}
        masks = None
        try:
            masks = result.masks_np() if callable(getattr(result, "masks_np", None)) else None
        except Exception:
            masks = None
        if masks is None:
            try:
                mask_obj = getattr(result, "masks", None)
                data = getattr(mask_obj, "data", None) if mask_obj is not None else None
                if data is not None:
                    masks = data.detach().cpu().numpy() if hasattr(data, "detach") else np.asarray(data)
            except Exception:
                masks = None
        return boxes, confs, classes, names or {}, masks

    def _predictions(self, frame_index: int, results: list[tuple[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, str]]:
        records: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        mask_files: dict[str, str] = {}
        sample = self.sample_by_index.get(int(frame_index))
        for tag, result in results:
            boxes, confs, classes, names, masks = self._arrays(result)
            if classes is None:
                continue
            if boxes is None:
                boxes = np.empty((0, 4), dtype=np.float32)
            mask_file = None
            if sample is not None and masks is not None and np.asarray(masks).ndim == 3:
                mask_path = self.masks_dir / f"{int(sample['sample_id']):03d}_{tag.lower()}_masks.npz"
                packed = np.packbits(np.asarray(masks, dtype=np.uint8) > 0, axis=2)
                np.savez_compressed(mask_path, packed_masks=packed, original_shape=np.asarray(masks.shape, dtype=np.int32))
                mask_file = mask_path.relative_to(self.root).as_posix()
                mask_files[tag] = mask_file
            for i in range(len(classes)):
                cid = int(classes[i])
                class_name = str(names.get(cid, cid)) if isinstance(names, dict) else str(cid)
                counts[class_name] = counts.get(class_name, 0) + 1
                box = [float(v) for v in boxes[i]] if i < len(boxes) else [None, None, None, None]
                confidence = float(confs[i]) if confs is not None and i < len(confs) else None
                row = {
                    "model_tag": tag, "class_id": cid, "class_name": class_name,
                    "confidence": confidence, "xyxy_pixels": box,
                    "prediction_stage": "salida posterior a NMS y anterior a filtros de visualización por clase",
                }
                if mask_file is not None and masks is not None and i < len(masks):
                    row["mask"] = {
                        "file": mask_file, "index": i,
                        "encoding": "numpy packbits sobre eje X; shape almacenado en el .npz",
                    }
                records.append(row)
        return records, counts, mask_files

    def record_frame(self, frame_index: int, original: np.ndarray | None, rendered: np.ndarray,
                     result1: Any, result2: Any, *, inference_ms_m1: float | None,
                     inference_ms_m2: float | None, draw_ms: float,
                     sectorizer_ms: float, render_cycle_ms: float) -> None:
        frame_index = int(frame_index)
        now = time.perf_counter()
        fps = 1.0 / max(1e-9, now - self._last_render_perf) if self._last_render_perf else None
        self._last_render_perf = now
        if fps is not None and np.isfinite(fps):
            self._render_fps.append(float(fps))
        for value in (inference_ms_m1, inference_ms_m2):
            if value is not None and np.isfinite(value) and value >= 0:
                self._infer_ms.append(float(value))
        nominal_fps = float(self.video_info["fps_nominal"])
        frame_time = frame_index / nominal_fps if nominal_fps > 0 else None
        results = [("M1", result1), ("M2", result2)]
        raw_counts: dict[str, int] = {}
        raw_by_tag: dict[str, int] = {}
        for tag, result in results:
            _boxes, _conf, classes, names, _masks = self._arrays(result)
            raw_by_tag[tag] = int(len(classes)) if classes is not None else 0
            if classes is not None:
                for cid in classes:
                    name = str(names.get(int(cid), int(cid))) if isinstance(names, dict) else str(int(cid))
                    raw_counts[name] = raw_counts.get(name, 0) + 1
        self.processed_frames += 1
        self.raw_detection_total += sum(raw_by_tag.values())
        for name, count in raw_counts.items():
            self.detections_by_class[name] = self.detections_by_class.get(name, 0) + count
        self._csv.writerow({
            "decoded_frame_index": frame_index,
            "time_s": f"{frame_time:.5f}" if frame_time is not None else "",
            "inference_latency_m1_ms": f"{inference_ms_m1:.4f}" if inference_ms_m1 is not None else "",
            "inference_latency_m2_ms": f"{inference_ms_m2:.4f}" if inference_ms_m2 is not None else "",
            "draw_ms": f"{float(draw_ms):.4f}", "sectorizer_ms": f"{float(sectorizer_ms):.4f}",
            "render_cycle_ms": f"{float(render_cycle_ms):.4f}", "render_output_fps": f"{fps:.4f}" if fps is not None else "",
            "raw_detections_m1": raw_by_tag.get("M1", 0), "raw_detections_m2": raw_by_tag.get("M2", 0),
            "raw_class_counts_json": json.dumps(raw_counts, ensure_ascii=False, sort_keys=True),
        })
        if self.processed_frames - self._last_flush >= 100:
            self._csv_file.flush()
            self._last_flush = self.processed_frames
        sample = self.sample_by_index.get(frame_index)
        if sample is not None:
            if original is None:
                original = rendered.copy()
            sample_id = int(sample["sample_id"])
            stem = f"{sample_id:03d}_frame_{frame_index:06d}"
            image_rel, original_rel = f"images/{stem}.png", f"originals/{stem}.png"
            if not cv2.imwrite(str(self.root / image_rel), rendered):
                raise RuntimeError(f"No se pudo guardar {image_rel}")
            if not cv2.imwrite(str(self.root / original_rel), original):
                raise RuntimeError(f"No se pudo guardar {original_rel}")
            predictions, counts, mask_files = self._predictions(frame_index, results)
            self.sampled[sample_id] = {
                **sample, "image": image_rel, "original_image": original_rel,
                "prediction_count_raw": len(predictions), "class_counts_raw": counts,
                "predictions": predictions, "mask_files": mask_files,
                "human_review": {"status": "pendiente", "notes": ""},
            }
        if self.progress_window is not None and self.processed_frames % 100 == 0:
            try:
                self.app.root.after(0, self._update_progress_ui)
            except Exception:
                pass

    def _update_progress_ui(self) -> None:
        try:
            if self.progress_label is not None:
                self.progress_label.configure(
                    text=f"Procesados: {self.processed_frames:,} · imágenes guardadas: {len(self.sampled)}/{len(self.sample_frames)}"
                )
            if self.progress_bar is not None and self.video_info["declared_frame_count"] > 0:
                self.progress_bar.configure(maximum=self.video_info["declared_frame_count"])
                self.progress_bar["value"] = min(self.processed_frames, self.video_info["declared_frame_count"])
        except Exception:
            pass

    def _performance_summary(self, elapsed: float) -> dict[str, Any]:
        infer = np.asarray(self._infer_ms, dtype=np.float64)
        fps = np.asarray(self._render_fps, dtype=np.float64)
        return {
            "wall_processing_s": round(elapsed, 4),
            "processed_frames": self.processed_frames,
            "throughput_fps_including_application_and_video_pacing": round(self.processed_frames / elapsed, 4) if elapsed > 0 else None,
            "inference_latency_ms_launch_to_result_cpu_sync_and_pack": {
                "samples": int(infer.size), "mean": float(np.mean(infer)) if infer.size else None,
                "median": float(np.median(infer)) if infer.size else None,
                "p95": float(np.percentile(infer, 95)) if infer.size else None,
            },
            "render_output_fps_between_consecutive_drawn_frames": {
                "samples": int(fps.size), "mean": float(np.mean(fps)) if fps.size else None,
                "median": float(np.median(fps)) if fps.size else None,
                "p05": float(np.percentile(fps, 5)) if fps.size else None,
            },
            "raw_detections_by_class_counted_per_frame": dict(sorted(self.detections_by_class.items())),
            "raw_detection_instances_total": self.raw_detection_total,
        }

    def finalize(self) -> None:
        if self.finished:
            return
        self.finished = True
        try:
            self._csv_file.flush()
            self._csv_file.close()
        except Exception:
            pass
        elapsed = max(0.0, time.perf_counter() - self.started_perf)
        missing = [r for r in self.sample_frames if int(r["sample_id"]) not in self.sampled]
        records = [self.sampled[k] for k in sorted(self.sampled)]
        summary = {
            "completed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "complete": not missing and self.error is None, "error": self.error,
            "video": self.video_info, "video_sha256": self.video_sha256,
            "model_sha256": self.config.get("model_sha256"),
            "hardware": _hardware_snapshot(self.app), "sampling_method": self.sample_method,
            "frames_requested": len(self.sample_frames), "frames_saved": len(self.sampled),
            "frames_missing_sample_ids": [int(r["sample_id"]) for r in missing],
            "performance": self._performance_summary(elapsed),
            "human_review_status": "PENDIENTE; no se han calculado métricas definitivas de detección",
            "object_level_metrics": None,
        }
        _write_json(self.root / "detections.json", {
            "schema_version": "staindetector-human-review-v1", "video_path": str(self.video_path),
            "video_sha256": self.video_sha256, "sample_seed": SAMPLE_SEED,
            "sample_method": self.sample_method, "metric_status": "PENDIENTE DE REVISIÓN HUMANA",
            "frames": records,
        })
        _write_json(self.root / "run_summary.json", summary)
        _write_json(self.root / "metrics_pending.json", {
            "status": "PENDIENTE DE REVISIÓN HUMANA", "frame_review_counts": None,
            "object_level_tp_fp_fn_precision_recall_f1": None,
            "reason": "La revisión por fotograma no contiene cajas o máscaras humanas de referencia; no permite TP, FP, FN ni métricas IoU por objeto.",
        })
        self._write_review_html(records)
        self._write_readme(summary)
        self._write_reports(summary, records)
        try:
            self.app.root.after(500, lambda: self._complete_ui(summary))
        except Exception:
            pass

    def _write_review_html(self, records: list[dict[str, Any]]) -> None:
        data = json.dumps(records, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        self.root.joinpath("revision.html").write_text(
            _REVIEW_HTML.replace("__DATA__", data).replace("__RUN_ID__", html.escape(self.root.name)).replace("__SAMPLE_SCOPE__", html.escape(self.sample_method)),
            encoding="utf-8",
        )

    def _write_readme(self, summary: dict[str, Any]) -> None:
        text = f"""PRUEBA DE STAINDETECTOR · MUESTRA DE 120 FOTOGRAMAS

1. Abre revision.html.
2. En cada imagen elige «Todo correcto», «Hay falso positivo», «Falta una detección», «Hay ambos errores», «Clase incorrecta» o «No puedo decidir».
3. El progreso se guarda en este navegador. Pulsa «Exportar revisión JSON» al terminar y comparte ese archivo.

Muestreo: {summary["sampling_method"]}

La inferencia y el dibujo proceden de la aplicación, con configuración actual y sin ajustar parámetros. TP/FP/FN y métricas por objeto permanecen pendientes: esta revisión no dibuja cajas ni máscaras de referencia.

Vídeo: {self.video_path}
Fotogramas procesados: {summary['performance']['processed_frames']}
Imágenes guardadas: {summary['frames_saved']}/{summary['frames_requested']}
"""
        (self.root / "LEEME.txt").write_text(text, encoding="utf-8")

    def _write_reports(self, summary: dict[str, Any], records: list[dict[str, Any]]) -> None:
        perf = summary["performance"]
        hardware = summary["hardware"]
        infer = perf["inference_latency_ms_launch_to_result_cpu_sync_and_pack"]
        render = perf["render_output_fps_between_consecutive_drawn_frames"]
        def esc(value: Any) -> str:
            return html.escape(str(value if value is not None else "No disponible"))
        def fmt(value: Any, digits: int = 2) -> str:
            return f"{float(value):.{digits}f}" if isinstance(value, (int, float)) else "—"
        class_rows = "".join(
            f"<tr><td>{esc(name)}</td><td>{count:,}</td></tr>"
            for name, count in sorted(perf["raw_detections_by_class_counted_per_frame"].items())
        ) or '<tr><td colspan="2">Sin detecciones contabilizadas</td></tr>'
        csv_rows = []
        try:
            with (self.root / "frame_performance.csv").open(encoding="utf-8-sig", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
        except Exception:
            pass
        def chart(field: str, title: str, color: str, unit: str) -> str:
            points=[]
            values=[]
            stride=max(1, len(csv_rows)//900)
            for row in csv_rows[::stride]:
                value=row.get(field, "")
                try:
                    v=float(value)
                    if np.isfinite(v):
                        values.append(v)
                except Exception:
                    continue
            if not values:
                return f'<div class="chart"><h3>{esc(title)}</h3><p>Sin muestras disponibles.</p></div>'
            lo=min(0.0,min(values)); hi=max(values)
            if hi<=lo: hi=lo+1.0
            for i,v in enumerate(values):
                x=40 + (920*i/max(1,len(values)-1))
                y=190 - 155*(v-lo)/(hi-lo)
                points.append(f"{x:.1f},{y:.1f}")
            return (f'<div class="chart"><h3>{esc(title)}</h3><svg viewBox="0 0 1000 240" role="img" aria-label="{esc(title)}">'
                    f'<line x1="40" y1="190" x2="960" y2="190" stroke="#9eafbd"/><polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(points)}"/>'
                    f'<text x="40" y="220">fotogramas procesados (muestra de {len(values):,})</text><text x="42" y="28">{fmt(hi)} {esc(unit)}</text></svg></div>')
        hardware_rows = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k,v in [
            ("CPU", hardware.get("cpu")), ("Núcleos lógicos", hardware.get("logical_cpu_count")),
            ("GPU", hardware.get("gpu_name") or hardware.get("cuda_device")), ("Python", hardware.get("python")),
            ("PyTorch", (hardware.get("software") or {}).get("torch")),
            ("Ultralytics", (hardware.get("software") or {}).get("ultralytics")),
        ])
        config = self.config.get("runtime_settings", {})
        config_line = ", ".join(f"{esc(k)}={esc(v)}" for k,v in config.items()) or "Configuración registrada en run_config.json"
        report = f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Informe preliminar StainDetector</title><style>
body{{font:15px/1.5 Arial,sans-serif;color:#1b2b3a;max-width:1100px;margin:30px auto;padding:0 22px}}h1,h2{{color:#123a56}}.banner{{background:#fff3cd;border:1px solid #e6cc75;padding:12px;border-radius:8px}}table{{border-collapse:collapse;width:100%;margin:12px 0 22px}}th,td{{border:1px solid #ccd6df;padding:8px;text-align:left}}th{{background:#edf3f7}}.charts{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}.chart{{border:1px solid #ccd6df;padding:10px;border-radius:8px}}svg{{width:100%;font:12px Arial;color:#52687a}}@media print{{body{{max-width:none;margin:0}}.charts{{break-inside:avoid}}}}@media(max-width:700px){{.charts{{grid-template-columns:1fr}}}}
</style></head><body><h1>Evaluación de StainDetector · informe preliminar</h1><p>Ensayo local de inferencia sobre vídeo no usado para entrenamiento, utilizando el flujo de StainDetector.</p><div class="banner"><strong>La evaluación humana está pendiente.</strong> Estas cifras describen ejecuciones y salidas del programa; no son métricas de exactitud. No se calculan TP, FP, FN, precision, recall, F1 ni IoU hasta disponer de referencia humana espacial.</div>
<h2>Vídeo y muestra</h2><table><tr><th>Vídeo</th><td>{esc(self.video_path.name)}</td></tr><tr><th>SHA-256</th><td>{esc(summary['video_sha256'])}</td></tr><tr><th>Resolución / FPS nominales</th><td>{self.video_info['width']}×{self.video_info['height']} / {fmt(self.video_info['fps_nominal'],1)}</td></tr><tr><th>Fotogramas declarados / procesados</th><td>{self.video_info['declared_frame_count']:,} / {perf['processed_frames']:,}</td></tr><tr><th>Muestra humana</th><td>{summary['frames_saved']}/{summary['frames_requested']} imágenes; {esc(summary['sampling_method'])}</td></tr></table>
<h2>Modelo y configuración</h2><p>Modelo: <code>{esc(self.config.get('model_path'))}</code><br>SHA-256: <code>{esc(self.config.get('model_sha256'))}</code></p><p>{config_line}</p><p>Los parámetros no se reajustaron. La imagen guardada procede del dibujado y la sectorización de la aplicación.</p>
<h2>Rendimiento computacional</h2><table><tr><th>Medida</th><th>Resultado</th><th>Interpretación</th></tr><tr><td>Tiempo total</td><td>{fmt(perf['wall_processing_s'])} s</td><td>Incluye inferencia, dibujo, colas y ritmo de lectura del vídeo</td></tr><tr><td>Rendimiento extremo a extremo</td><td>{fmt(perf['throughput_fps_including_application_and_video_pacing'])} FPS</td><td>Fotogramas procesados dividido por tiempo de pared</td></tr><tr><td>Latencia de inferencia M1 media / mediana / p95</td><td>{fmt(infer['mean'])} / {fmt(infer['median'])} / {fmt(infer['p95'])} ms</td><td>Lanzamiento hasta sincronización CPU y empaquetado del resultado</td></tr><tr><td>FPS entre fotogramas dibujados (media / mediana / p05)</td><td>{fmt(render['mean'])} / {fmt(render['median'])} / {fmt(render['p05'])}</td><td>Ritmo observado en el hilo de dibujo</td></tr></table>
<div class="charts">{chart('inference_latency_m1_ms','Latencia de inferencia M1',' #176b87'.strip(),'ms')}{chart('render_output_fps','FPS del hilo de dibujo','#26966f','FPS')}</div>
<h2>Detecciones por clase (instancias por fotograma)</h2><table><tr><th>Clase</th><th>Conteo</th></tr>{class_rows}<tr><th>Total de instancias por fotograma</th><td>{perf['raw_detection_instances_total']:,}</td></tr></table>
<h2>Estado de evaluación</h2><p>Revisiones de fotograma guardadas: {len(records)}. La revisión indica si en un instante se observa algún falso positivo, omisión, ambos errores, clase incorrecta o una salida correcta. No localiza cada objeto y, por tanto, no ofrece métricas por detección. Las imágenes etiquetadas y el JSON están disponibles en esta carpeta.</p>
<h2>Equipo y versiones</h2><table>{hardware_rows}</table><p>La prueba es local y evalúa únicamente el modelo y el procesamiento local de vídeo. No valida PLC, RTSP industrial, latencia de red ni la instalación completa en producción. Tiempos sujetos al hardware y a la carga durante esta ejecución.</p><p>Configuración íntegra y registros: <code>run_config.json</code>, <code>run_summary.json</code>, <code>frame_performance.csv</code>, <code>detections.json</code>.</p></body></html>"""
        (self.root / "informe_preliminar.html").write_text(report, encoding="utf-8")
        summary_html = f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Resumen TFT StainDetector</title><style>body{{font:12pt/1.35 Arial,sans-serif;color:#182b3c;max-width:850px;margin:24px auto}}h1,h2{{color:#13415d}}table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #9bacb8;padding:6px}}th{{background:#eaf0f4}}figure{{margin:12px 0}}figure svg{{width:100%;height:170px}}.pending{{background:#fff3cd;padding:8px;border:1px solid #e6cc75}}</style></head><body><h1>Prueba local de StainDetector</h1><p>Se evaluó el comportamiento de StainDetector con {perf['processed_frames']:,} fotogramas del vídeo {esc(self.video_path.name)}, empleando la configuración de inferencia y el renderizado propios de la aplicación. El procesamiento fue local y el vídeo no se utilizó durante el entrenamiento, según la información del proyecto.</p><table><tr><th>Indicador</th><th>Resultado</th></tr><tr><td>Fotogramas procesados</td><td>{perf['processed_frames']:,}</td></tr><tr><td>Imágenes seleccionadas para revisión</td><td>{summary['frames_saved']}/{summary['frames_requested']} · muestreo fijo y reproducible</td></tr><tr><td>Latencia media M1</td><td>{fmt(infer['mean'])} ms</td></tr><tr><td>Rendimiento extremo a extremo</td><td>{fmt(perf['throughput_fps_including_application_and_video_pacing'])} FPS</td></tr><tr><td>Recuento de detecciones</td><td>{perf['raw_detection_instances_total']:,} instancias por fotograma</td></tr></table><figure><figcaption>Variación de latencia de inferencia a lo largo de la secuencia</figcaption>{chart('inference_latency_m1_ms','Latencia M1',' #176b87'.strip(),'ms')}</figure><p class="pending"><strong>La valoración humana está pendiente.</strong> Este protocolo solicita señalar fotogramas correctos, con falsos positivos, omisiones o ambos errores. Como no crea cajas o máscaras de referencia, TP, FP, FN, precision, recall, F1 e IoU por objeto no se informan.</p><p>Los conteos representan instancias por fotograma; el mismo defecto físico puede aparecer en fotogramas consecutivos y no se ha agrupado como objeto único. El ensayo no valida comunicación con PLC, RTSP industrial, red ni producción.</p><p>La configuración, el hardware, los datos de salida y las coordenadas/máscaras se conservan en los JSON, CSV y archivos de la carpeta de resultados.</p></body></html>"""
        (self.root / "resumen_tft.html").write_text(summary_html, encoding="utf-8")

    def _complete_ui(self, summary: dict[str, Any]) -> None:
        try:
            restore = getattr(self.app, "_test_export_restore_state", {}) or {}
            old_suppress = getattr(self.app, "_suppress_config_save", False)
            self.app._suppress_config_save = True
            if restore.get("video_path") is not None:
                self.app.video_path.set(restore["video_path"])
            if restore.get("source_mode") is not None:
                self.app.source_mode.set(restore["source_mode"])
            self.app._suppress_config_save = old_suppress
            if "save_out" in restore:
                self.app.save_out = restore["save_out"]
            self.app._test_export_session = None
            self.app._test_export_restore_state = {}
            if self.progress_window is not None:
                try:
                    self.progress_window.destroy()
                except Exception:
                    pass
            messagebox.showinfo(
                "Prueba terminada",
                f"Imágenes guardadas: {summary['frames_saved']}/{summary['frames_requested']}.\n\n{self.root}",
                parent=self.app.root,
            )
            webbrowser.open((self.root / "revision.html").as_uri())
        except Exception:
            traceback.print_exc()


_REVIEW_HTML = r'''<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Revisión StainDetector · __RUN_ID__</title><style>
:root{color-scheme:dark;--bg:#0c1722;--panel:#162637;--panel2:#1b3043;--line:#314a60;--text:#e6eef5;--muted:#9eb2c3;--blue:#55b9ed;--green:#3fc18d;--amber:#efbd61}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 "Segoe UI",Arial,sans-serif}.wrap{max-width:1500px;margin:0 auto;padding:22px}.top{display:flex;gap:20px;align-items:flex-end;justify-content:space-between}.top h1{margin:0 0 4px;font-size:26px}.muted{color:var(--muted)}.pill{border:1px solid var(--line);border-radius:999px;padding:7px 12px;color:var(--muted)}.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px;margin-top:16px}.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.toolbar button,.rate button,.nav button,.notes button{font:inherit;color:var(--text);background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:9px 13px;cursor:pointer}.toolbar button:hover,.nav button:hover{border-color:var(--blue)}button.primary{background:#123c58;border-color:#286a91}.framehead{display:flex;justify-content:space-between;gap:12px;align-items:center;margin:14px 0 10px}.framehead h2{font-size:19px;margin:0}.viewer{background:#08111a;border:1px solid var(--line);border-radius:10px;min-height:300px;display:flex;align-items:center;justify-content:center;overflow:auto}.viewer img{max-width:100%;max-height:70vh;object-fit:contain}.rate{display:flex;gap:9px;flex-wrap:wrap;margin-top:13px}.rate button{flex:1 1 180px;min-height:50px;font-weight:600}.rate button.selected{border-color:var(--blue);box-shadow:0 0 0 2px #55b9ed33 inset}.rate button[data-value="correcta"].selected{border-color:var(--green)}.rate button[data-value="indecidible"].selected{border-color:var(--amber)}.notes{display:flex;gap:10px;margin-top:13px}.notes input{flex:1;background:#0d1a27;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:10px;font:inherit}.nav{display:flex;justify-content:space-between;align-items:center;margin-top:14px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(42px,1fr));gap:6px;margin-top:12px}.grid button{background:#e7edf2;color:#173047;border:0;border-radius:6px;padding:8px 4px;cursor:pointer;font-weight:600}.grid button.pending{background:#cbd5dd}.grid button.correcta{background:#298467;color:white}.grid button.error{background:#c88937;color:#172331}.grid button.indecidible{background:#697985;color:white}.grid button.current{outline:3px solid var(--blue);outline-offset:1px}.foot{font-size:13px;color:var(--muted);margin:14px 2px 0}.switch{display:inline-flex;align-items:center;gap:8px;color:var(--muted)}.switch input{accent-color:var(--blue);width:17px;height:17px}.hidden{display:none}@media(max-width:650px){.wrap{padding:12px}.top{align-items:flex-start;flex-direction:column}.notes{flex-direction:column}}
</style></head><body><div class="wrap">
<div class="top"><div><h1>Revisión de StainDetector</h1><div class="muted">Muestra de 120 fotogramas · __SAMPLE_SCOPE__ · __RUN_ID__</div></div><div class="pill" id="count">0 / 120 revisadas</div></div>
<div class="card"><div class="toolbar"><button id="export" class="primary">Exportar revisión JSON</button><button id="import">Cargar revisión guardada</button><input id="file" class="hidden" type="file" accept="application/json"><label class="switch"><input id="original" type="checkbox">Ver imagen original sin inferencia</label><span class="muted">La imagen etiquetada es la salida real de la aplicación.</span></div>
<div class="framehead"><h2 id="title"></h2><span class="muted" id="predCount"></span></div><div class="viewer"><img id="frame" alt="Fotograma de vídeo"></div>
<div class="rate" id="ratings"></div><div class="notes"><input id="note" type="text" placeholder="Nota opcional (por ejemplo, qué falta)"><button id="save">Guardar marca</button></div>
<div class="nav"><button id="prev">← Anterior</button><span class="muted" id="position"></span><button id="next" class="primary">Siguiente →</button></div></div>
<div class="card"><strong>Ir a una imagen</strong><div class="grid" id="grid"></div><div class="foot">Las marcas se guardan en este navegador. Exporta el JSON al terminar para conservarlas y compartirlas. Esta revisión es por fotograma; no produce TP/FP/FN ni métricas IoU por objeto.</div></div></div>
<script>
const DATA=__DATA__;const RUN="__RUN_ID__";const KEY="staindetector-review-"+RUN;const CATS=["correcta","falso_positivo","omision","ambos","clase_incorrecta","indecidible"];const LABELS={correcta:"Todo correcto",falso_positivo:"Hay falso positivo",omision:"Falta una detección",ambos:"Hay ambos errores",clase_incorrecta:"Clase incorrecta",indecidible:"No puedo decidir"};let reviews={},current=0;
try{reviews=JSON.parse(localStorage.getItem(KEY)||"{}")}catch(e){reviews={}}
function saveAll(){try{localStorage.setItem(KEY,JSON.stringify(reviews))}catch(e){}renderGrid();updateCount()}
function getReview(){let f=DATA[current];return reviews[String(f.sample_id)]||{status:"pendiente",notes:""}}
function updateCount(){let n=Object.values(reviews).filter(x=>x&&CATS.includes(x.status)).length;document.getElementById("count").textContent=n+" / "+DATA.length+" revisadas"}
function renderGrid(){let g=document.getElementById("grid");g.innerHTML="";DATA.forEach((f,i)=>{let b=document.createElement("button"),r=reviews[String(f.sample_id)]||{};b.textContent=f.sample_id;b.className=(r.status&&CATS.includes(r.status)?(r.status==="correcta"?"correcta":r.status==="indecidible"?"indecidible":"error"):"pending")+(i===current?" current":"");b.title="Imagen "+f.sample_id+" · "+(LABELS[r.status]||"Pendiente");b.onclick=()=>{current=i;render()};g.appendChild(b)})}
function render(){let f=DATA[current],r=getReview();document.getElementById("title").textContent="Imagen "+f.sample_id+" · fotograma "+f.frame_index+" · "+(f.time_s??"")+" s";document.getElementById("predCount").textContent=(f.prediction_count_raw||0)+" detecciones después de NMS";document.getElementById("position").textContent=(current+1)+" / "+DATA.length;document.getElementById("frame").src=document.getElementById("original").checked?f.original_image:f.image;document.getElementById("note").value=r.notes||"";let h=document.getElementById("ratings");h.innerHTML="";CATS.forEach(k=>{let b=document.createElement("button");b.textContent=LABELS[k];b.dataset.value=k;if(r.status===k)b.classList.add("selected");b.onclick=()=>{reviews[String(f.sample_id)]={status:k,notes:document.getElementById("note").value||""};saveAll();render();if(current<DATA.length-1){current++;render()}};h.appendChild(b)});renderGrid();updateCount()}
function saveCurrent(){let f=DATA[current],r=getReview();reviews[String(f.sample_id)]={status:r.status||"pendiente",notes:document.getElementById("note").value||""};saveAll()}
document.getElementById("save").onclick=saveCurrent;document.getElementById("note").oninput=saveCurrent;document.getElementById("original").onchange=render;document.getElementById("prev").onclick=()=>{saveCurrent();current=Math.max(0,current-1);render()};document.getElementById("next").onclick=()=>{saveCurrent();current=Math.min(DATA.length-1,current+1);render()};
document.getElementById("export").onclick=()=>{saveCurrent();let a=DATA.map(f=>({sample_id:f.sample_id,frame_index:f.frame_index,time_s:f.time_s,...(reviews[String(f.sample_id)]||{status:"pendiente",notes:""})})),counts={};a.forEach(x=>counts[x.status]=(counts[x.status]||0)+1);let out={schema_version:"staindetector-frame-review-v1",run_id:RUN,exported_at:new Date().toISOString(),review_method:"frame-level human assessment of actual application-rendered predictions",reviewed_frames:a.filter(x=>CATS.includes(x.status)).length,total_frames:DATA.length,counts,object_level_metrics:{status:"pending; no human box or mask reference"},annotations:a};let blob=new Blob([JSON.stringify(out,null,2)],{type:"application/json"}),link=document.createElement("a");link.href=URL.createObjectURL(blob);link.download="revision_humana_"+RUN+".json";link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000)};
document.getElementById("import").onclick=()=>document.getElementById("file").click();document.getElementById("file").onchange=async e=>{let f=e.target.files[0];if(!f)return;try{let x=JSON.parse(await f.text());for(let r of (x.annotations||[]))if(r.sample_id)reviews[String(r.sample_id)]={status:r.status||"pendiente",notes:r.notes||""};saveAll();render();alert("Revisión cargada.")}catch(err){alert("No se pudo cargar el JSON: "+err)}};
document.addEventListener("keydown",e=>{if(e.key==="ArrowRight"){current=Math.min(DATA.length-1,current+1);render()}if(e.key==="ArrowLeft"){current=Math.max(0,current-1);render()}});render();
</script></body></html>''';


def _new_progress_window(app: Any, session: TestExportSession) -> None:
    win = tk.Toplevel(app.root)
    win.title("Exportación de revisión")
    win.geometry("520x150")
    win.resizable(False, False)
    win.transient(app.root)
    ttk.Label(win, text="StainDetector procesa el vídeo completo con su configuración actual.", wraplength=480).pack(padx=18, pady=(18, 10), anchor="w")
    session.progress_label = ttk.Label(win, text="Fotogramas procesados: 0")
    session.progress_label.pack(padx=18, anchor="w")
    session.progress_bar = ttk.Progressbar(win, mode="determinate")
    session.progress_bar.pack(fill="x", padx=18, pady=12)
    ttk.Label(win, text="No cierres la aplicación hasta que aparezca el aviso de finalización.", foreground="#63788a").pack(padx=18, anchor="w")
    session.progress_window = win


def start_test_export(app: Any, video_path: str, output_parent: str | Path) -> TestExportSession:
    """Start the normal local-mode detector and attach this capture hook."""
    if os.environ.get("STAINDETECTOR_LOCAL", "").strip().lower() not in {"1", "true", "yes"}:
        raise RuntimeError("Disponible solo desde Iniciar_Detector_TFG.cmd (modo local, sin RTSP ni PLC).")
    if bool(getattr(app, "running", False)):
        raise RuntimeError("Detén primero la detección activa.")
    if not Path(video_path).is_file():
        raise FileNotFoundError(f"No existe el vídeo: {video_path}")
    session = TestExportSession(app, video_path, output_parent)
    app._test_export_restore_state = {
        "video_path": app.video_path.get(),
        "source_mode": app.source_mode.get(),
        "save_out": getattr(app, "save_out", False),
    }
    app._test_export_session = session
    app._test_export_reader_frame_index = 0
    app._test_export_draw_frame_index = 0
    old_suppress = getattr(app, "_suppress_config_save", False)
    app._suppress_config_save = True
    try:
        app.video_path.set(str(Path(video_path).resolve()))
        app.source_mode.set("Archivo")
        app.save_out = False
    finally:
        app._suppress_config_save = old_suppress
    try:
        _new_progress_window(app, session)
        app.start()
        if not bool(getattr(app, "running", False)):
            raise RuntimeError("La aplicación no pudo iniciar la prueba. Revisa el modelo, el vídeo y CUDA.")
    except Exception:
        app._test_export_session = None
        session.error = "No se pudo iniciar la inferencia."
        session.finalize()
        restore = app._test_export_restore_state
        old_suppress = getattr(app, "_suppress_config_save", False)
        app._suppress_config_save = True
        try:
            app.video_path.set(restore.get("video_path", ""))
            app.source_mode.set(restore.get("source_mode", "Archivo"))
        finally:
            app._suppress_config_save = old_suppress
        app.save_out = restore.get("save_out", False)
        app._test_export_restore_state = {}
        raise
    return session


def open_test_export_dialog(app: Any) -> None:
    if os.environ.get("STAINDETECTOR_LOCAL", "").strip().lower() not in {"1", "true", "yes"}:
        messagebox.showinfo(
            "Prueba local",
            "Abre StainDetector con Iniciar_Detector_TFG.cmd para usar esta herramienta.",
            parent=app.root,
        )
        return
    if bool(getattr(app, "running", False)):
        messagebox.showwarning("Prueba local", "Detén primero la detección en curso.", parent=app.root)
        return
    dlg = tk.Toplevel(app.root)
    dlg.title("Prueba del detector · 120 imágenes")
    dlg.geometry("760x300")
    dlg.minsize(650, 280)
    dlg.transient(app.root)
    dlg.grab_set()
    body = ttk.Frame(dlg, padding=18)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="Exportar revisión de 120 fotogramas", font=("Segoe UI", 15, "bold")).pack(anchor="w")
    ttk.Label(
        body,
        text=("Procesará el vídeo completo con el modelo, umbrales, máscaras y sectorización actuales. No cambia parámetros. "
              "La muestra de revisión se toma del primer minuto (o del clip completo si dura menos de 60 s). "
              "Guardará 120 imágenes originales y la salida real de StainDetector, además del JSON y los tiempos por fotograma."),
        wraplength=700, justify="left",
    ).pack(anchor="w", pady=(8, 14))
    video_var = tk.StringVar(value=str(app.video_path.get() or ""))
    project_root = Path(__file__).resolve().parents[1]
    output_var = tk.StringVar(value=str(project_root / "resultados" / "Pruebas_TFG_120"))
    ttk.Label(body, text="Vídeo").pack(anchor="w")
    video_row = ttk.Frame(body)
    video_row.pack(fill="x", pady=(3, 10))
    ttk.Entry(video_row, textvariable=video_var).pack(side="left", fill="x", expand=True)

    def choose_video() -> None:
        chosen = filedialog.askopenfilename(
            parent=dlg, title="Seleccionar vídeo",
            filetypes=[("Vídeos", "*.mp4 *.avi *.mkv *.mov"), ("Todos los archivos", "*.*")],
            initialdir=str(Path(video_var.get()).parent) if video_var.get() else str(project_root),
        )
        if chosen:
            video_var.set(chosen)

    ttk.Button(video_row, text="Examinar…", command=choose_video).pack(side="left", padx=(8, 0))
    ttk.Label(body, text="Carpeta local para los resultados").pack(anchor="w")
    output_row = ttk.Frame(body)
    output_row.pack(fill="x", pady=(3, 8))
    ttk.Entry(output_row, textvariable=output_var).pack(side="left", fill="x", expand=True)

    def choose_output() -> None:
        chosen = filedialog.askdirectory(parent=dlg, title="Carpeta local", initialdir=output_var.get())
        if chosen:
            output_var.set(chosen)

    ttk.Button(output_row, text="Examinar…", command=choose_output).pack(side="left", padx=(8, 0))
    ttk.Label(body, text="La revisión humana será por fotograma; no tendrás que dibujar máscaras.", foreground="#63788a").pack(anchor="w", pady=(0, 8))
    buttons = ttk.Frame(body)
    buttons.pack(fill="x", side="bottom", pady=(8, 0))

    def begin() -> None:
        try:
            start_test_export(app, video_var.get().strip(), output_var.get().strip())
        except Exception as exc:
            messagebox.showerror("No se pudo iniciar", str(exc), parent=dlg)
            return
        dlg.grab_release()
        dlg.destroy()

    ttk.Button(buttons, text="Cancelar", command=dlg.destroy).pack(side="right")
    ttk.Button(buttons, text="Generar muestra", command=begin).pack(side="right", padx=(0, 8))

