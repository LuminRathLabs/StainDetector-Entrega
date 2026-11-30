import os, sys, json, threading, queue, shutil, glob, time, subprocess, gc, re, hashlib, uuid
import csv
import ast
import math
import signal
import base64
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timezone
from tkinter import simpledialog
from typing import Any

# Dependencias de graficas (opcionales en runtime).
PLOTS_AVAILABLE = True
PLOT_IMPORT_ERROR = ""
try:
    import pandas as pd
except Exception as exc:  # noqa: BLE001
    pd = None  # type: ignore[assignment]
    PLOTS_AVAILABLE = False
    PLOT_IMPORT_ERROR = f"pandas: {exc}"

try:
    import matplotlib
    matplotlib.use("TkAgg")
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
except Exception as exc:  # noqa: BLE001
    matplotlib = None  # type: ignore[assignment]
    Figure = None  # type: ignore[assignment]
    FigureCanvasTkAgg = None  # type: ignore[assignment]
    PLOTS_AVAILABLE = False
    PLOT_IMPORT_ERROR = f"{PLOT_IMPORT_ERROR} | matplotlib: {exc}".strip(" |")

try:
    import yaml
except Exception:  # noqa: BLE001
    yaml = None  # type: ignore[assignment]

# ConfiguraciÃ³n para reducir fragmentaciÃ³n de VRAM y permitir segmentos expandibles
os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"
import tkinter as tk
from tkinter import filedialog, ttk, messagebox

# Tooltips (mismo sistema que detect_manchas)
try:
    from tooltip_manager import InfoIcon, init_tooltips
except Exception:  # noqa: BLE001
    InfoIcon = None  # type: ignore[assignment]

    def init_tooltips(*_args, **_kwargs):  # type: ignore[no-redef]
        return None

# ====== Conversor directo Label Studio JSON -> YOLO-Seg ======

def build_yolo_seg_from_labelstudio(json_path: str, images_dir: str, out_dir: str, class_names: list,
                                    allowed_labels: list | set | None = None,
                                    allowed_geoms: list | set | None = None,
                                    val_split: float = 0.2,
                                    seed: int = 42,
                                    negatives_dir: str | None = None,
                                    split_mode: str = "random"):
    """
    Convierte un export JSON/NDJSON de Label Studio con anotaciones de segmentaciÃ³n a
    un dataset YOLO-Seg estÃ¡ndar, copiando las imÃ¡genes y creando un .txt por imagen
    con los polÃ­gonos normalizados. Soporta:
      - brush / brushlabels (RLE) -> contornos a polÃ­gonos
      - polygonlabels (lista de puntos)
      - rectanglelabels (se convierte a polÃ­gono de 4 vÃ©rtices, con rotaciÃ³n si aplica)

    Estructura salida:
      out_dir/
        images/train/*.jpg|png, images/val/*.jpg|png
        labels/train/*.txt, labels/val/*.txt
        data.yaml
    """
    from label_studio_converter import brush as brush_utils
    import numpy as np
    import cv2
    import random

    out = Path(out_dir)
    images_train = out / "images" / "train"
    labels_train = out / "labels" / "train"
    images_val = out / "images" / "val"
    labels_val = out / "labels" / "val"
    
    for d in [images_train, labels_train, images_val, labels_val]:
        d.mkdir(parents=True, exist_ok=True)

    # Lee JSON o NDJSON
    with open(json_path, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            f.seek(0)
            data = [json.loads(line) for line in f if line.strip()]

    # Lista de muestras vÃ¡lidas: [(src_img_path, content_lines, label_stem)]
    valid_samples = []

    images_dir_p = Path(images_dir) if images_dir else None

    # --- Indexado de imÃ¡genes y Reportes ---
    index_by_name = {}
    if images_dir_p and images_dir_p.exists():
        for p in images_dir_p.rglob("*"):
            if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}:
                index_by_name.setdefault(p.name.lower(), []).append(p)

    build_report = {
        "total_tasks": 0,
        "found": 0,
        "not_found": 0,
        "ambiguous": 0,
        "ambiguous_details": [],
        "coco_polygon_annotations": 0,
        "coco_rle_annotations": 0,
        "coco_conversion_errors": 0,
        "coco_bbox_fallback_used": 0,
        "coco_conversion_error_details": [],
    }
    mapping_src_to_dst = {}
    coco_conversion_errors: list[str] = []
    _coco_mask_utils = None

    def _write_reports() -> None:
        (out / "dataset_build_report.json").write_text(
            json.dumps(build_report, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        (out / "mapping_src_to_dst.json").write_text(
            json.dumps(mapping_src_to_dst, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def find_image_local(img_rel: str):
        if not images_dir_p: return None
        img_rel = img_rel.replace("\\", "/")
        build_report["total_tasks"] += 1
        
        # 1. Busqueda directa combinada
        cand = images_dir_p / img_rel
        if cand.exists(): 
            build_report["found"] += 1
            return cand
        
        # 2. BÃºsqueda en Ã­ndice por nombre
        name = Path(img_rel).name
        hits = index_by_name.get(name.lower(), [])
        
        if len(hits) == 1:
            build_report["found"] += 1
            return hits[0]
        elif len(hits) > 1:
            build_report["ambiguous"] += 1
            build_report["ambiguous_details"].append({"query": img_rel, "candidates": [str(x) for x in hits]})
            print(f"WARN: AmbigÃ¼edad para '{name}'. Omitiendo para evitar corrupciÃ³n.")
            return None # Skip modo estricto
            
        build_report["not_found"] += 1
        return None

    def _clip01(arr):
        return np.clip(arr, 0.0, 1.0)

    def _register_coco_error(message: str) -> None:
        build_report["coco_conversion_errors"] += 1
        if len(build_report["coco_conversion_error_details"]) < 50:
            build_report["coco_conversion_error_details"].append(message)
        coco_conversion_errors.append(message)

    def _get_coco_mask_utils():
        nonlocal _coco_mask_utils
        if _coco_mask_utils is not None:
            return _coco_mask_utils
        try:
            from pycocotools import mask as mask_utils  # type: ignore
        except Exception as exc:
            raise RuntimeError(
                "COCO-RLE detectado pero pycocotools no esta disponible. "
                "Instala 'pycocotools' o 'pycocotools-windows' antes de preparar el dataset."
            ) from exc
        _coco_mask_utils = mask_utils
        return _coco_mask_utils

    def _iter_coco_polygons(seg: Any) -> list[list[float]]:
        if not isinstance(seg, list) or not seg:
            return []
        first = seg[0]
        if isinstance(first, (int, float)):
            return [seg] if (len(seg) >= 6 and len(seg) % 2 == 0) else []
        polygons: list[list[float]] = []
        for poly in seg:
            if isinstance(poly, (list, tuple)) and len(poly) >= 6 and len(poly) % 2 == 0:
                polygons.append(list(poly))
        return polygons

    def _decode_coco_segmentation_to_mask(seg: Any, height: int, width: int):
        mask_utils = _get_coco_mask_utils()
        if isinstance(seg, list):
            polygons = _iter_coco_polygons(seg)
            if not polygons:
                raise ValueError("segmentacion poligonal COCO invalida o vacia.")
            rle = mask_utils.merge(mask_utils.frPyObjects(polygons, height, width))
        elif isinstance(seg, dict):
            counts = seg.get("counts")
            if counts is None:
                raise ValueError("segmentacion COCO-RLE invalida: falta 'counts'.")
            rle = mask_utils.frPyObjects(seg, height, width) if isinstance(counts, list) else seg
        else:
            raise ValueError(f"tipo de segmentacion COCO no soportado: {type(seg).__name__}")

        mask = np.asarray(mask_utils.decode(rle))
        if mask.ndim == 3:
            if mask.shape[2] == 1:
                mask = mask[:, :, 0]
            else:
                mask = np.any(mask > 0, axis=2).astype(np.uint8)
        return (mask > 0).astype(np.uint8)

    def _append_mask_contours_as_yolo_lines(
        lines: list[str],
        cls: int,
        mask: "np.ndarray",
        width: float,
        height: float,
    ) -> int:
        contour_count = 0
        mask_u8 = mask.astype(np.uint8, copy=False)
        contours, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        for cnt in contours:
            if cv2.contourArea(cnt) <= 0.0:
                continue
            pts = cnt.reshape(-1, 2).astype(np.float32)
            if pts.shape[0] < 3:
                continue
            xs = _clip01(pts[:, 0] / float(width))
            ys = _clip01(pts[:, 1] / float(height))
            coords = " ".join(f"{x:.6f} {y:.6f}" for x, y in zip(xs, ys))
            lines.append(f"{cls} {coords}")
            contour_count += 1
        return contour_count

    # --- BLOCK 1: COCO Format ---
    if isinstance(data, dict) and ('images' in data) and ('annotations' in data):
        images = data.get('images', []) or []
        annos = data.get('annotations', []) or []
        cats = data.get('categories', []) or []
        
        allowed_labels_set = set([str(x) for x in allowed_labels]) if allowed_labels else None
        allowed_labels_norm = set([str(x).strip().lower() for x in allowed_labels_set]) if allowed_labels_set else None
        allowed_geoms_set = set(allowed_geoms) if allowed_geoms else {"polygon"}
        if "polygon" not in allowed_geoms_set:
            raise ValueError("El export COCO de segmentacion requiere geometria Polygon o Both.")

        # Helpers helpers for COCO
        name_to_id = {}
        cat_id_to_name = {}
        target_class_names = list(class_names) if class_names else []
        for c in cats:
            nm = str(c.get('name', '')).strip()
            cid = int(c.get('id')) if isinstance(c.get('id'), (int, float)) else None
            if nm:
                cat_id_to_name[cid] = nm
                nm_norm = nm.lower()
                if (allowed_labels_norm is None) or (nm_norm in allowed_labels_norm):
                    if nm not in target_class_names:
                         target_class_names.append(nm)
                    name_to_id[nm] = target_class_names.index(nm)
        
        # update global class names reference
        class_names[:] = target_class_names 

        def _get_cls_by_catid(cid: int) -> int:
            nm = cat_id_to_name.get(cid)
            if not nm: return -1
            nm_norm = nm.strip().lower()
            if (allowed_labels_norm is not None) and (nm_norm not in allowed_labels_norm): return -1
            if nm not in name_to_id:
                name_to_id[nm] = len(class_names)
                class_names.append(nm)
            return name_to_id[nm]

        id_to_img_info = {int(im.get('id')): im for im in images}
        
        # First pass: group annotations by image_id
        annos_by_img = {}
        for a in annos:
            iid = a.get('image_id')
            if iid is not None:
                annos_by_img.setdefault(int(iid), []).append(a)

        for img_id, img_annos in annos_by_img.items():
            info = id_to_img_info.get(img_id)
            if not info: continue
            
            # Find file
            fname = str(info.get('file_name') or info.get('path') or '')
            # A veces viene codificado o con paths relativos largos
            fname = os.path.basename(fname.split('?')[0])
            
            src_img = find_image_local(fname)
            if not src_img:
                continue
            
            W = float(max(1, info.get('width', 1)))
            H = float(max(1, info.get('height', 1)))
            
            lines = []
            for a in img_annos:
                cls = _get_cls_by_catid(int(a.get('category_id'))) if a.get('category_id') is not None else -1
                if cls < 0: continue
                
                seg = a.get('segmentation')
                ann_id = a.get('id')
                cls_name = cat_id_to_name.get(a.get('category_id'), '?')
                if seg is None:
                    _register_coco_error(
                        f"img_id={img_id} ann_id={ann_id} clase={cls_name}: "
                        "falta 'segmentation' en anotacion COCO de segmentacion."
                    )
                    continue

                if isinstance(seg, list):
                    polygons = _iter_coco_polygons(seg)
                    if polygons:
                        build_report["coco_polygon_annotations"] += 1
                        made = False
                        for poly in polygons:
                            xs = np.array(poly[0::2], dtype=np.float32) / W
                            ys = np.array(poly[1::2], dtype=np.float32) / H
                            xs = _clip01(xs)
                            ys = _clip01(ys)
                            if xs.size >= 3:
                                coords = " ".join(f"{x:.6f} {y:.6f}" for x, y in zip(xs, ys))
                                lines.append(f"{cls} {coords}")
                                made = True
                        if not made:
                            _register_coco_error(
                                f"img_id={img_id} ann_id={ann_id} clase={cls_name}: "
                                "segmentacion poligonal vacia tras normalizar."
                            )
                        continue

                if isinstance(seg, dict):
                    build_report["coco_rle_annotations"] += 1
                    try:
                        mask = _decode_coco_segmentation_to_mask(seg, int(H), int(W))
                        contour_count = _append_mask_contours_as_yolo_lines(lines, cls, mask, W, H)
                        if contour_count <= 0:
                            raise ValueError("la mascara RLE no genero contornos validos.")
                    except Exception as exc:
                        _register_coco_error(
                            f"img_id={img_id} ann_id={ann_id} clase={cls_name}: {exc}"
                        )
                    continue

                _register_coco_error(
                    f"img_id={img_id} ann_id={ann_id} clase={cls_name}: "
                    f"tipo de segmentacion no soportado ({type(seg).__name__})."
                )

            if lines:
                valid_samples.append((src_img, list(set(lines)), src_img.stem))

        if coco_conversion_errors:
            _write_reports()
            preview = "\n".join(f"- {msg}" for msg in coco_conversion_errors[:8])
            extra = ""
            if len(coco_conversion_errors) > 8:
                extra = f"\n... y {len(coco_conversion_errors) - 8} errores mas."
            raise ValueError(
                "No se pudo preparar el dataset COCO de segmentacion sin degradar mascaras.\n\n"
                f"Errores de conversion: {len(coco_conversion_errors)}\n"
                f"Reporte: {(out / 'dataset_build_report.json').as_posix()}\n\n"
                f"{preview}{extra}"
            )

    # --- BLOCK 2: Label Studio Format ---
    else:
        tasks = data if isinstance(data, list) else [data]
        
        # Setup classes
        target_class_names = list(class_names) if class_names else []
        allowed_labels_set = set([str(x) for x in allowed_labels]) if allowed_labels else None
        allowed_labels_norm = set([str(x).strip().lower() for x in allowed_labels_set]) if allowed_labels_set else None
        if allowed_geoms:
            allowed_geoms_set = set(allowed_geoms)
        else:
            allowed_geoms_set = {"brush", "polygon"}
            
        name_to_id = {n: i for i, n in enumerate(target_class_names)}
        
        def _add_class(label: str) -> int:
            lab_norm = label.strip().lower()
            if allowed_labels_norm is not None and lab_norm not in allowed_labels_norm:
                return -1
            if label not in name_to_id:
                name_to_id[label] = len(target_class_names)
                target_class_names.append(label)
            return name_to_id[label]
        
        # update global reference
        class_names[:] = target_class_names
        
        for t in tasks:
            image_field = t.get("data", {}).get("image") or t.get("data", {}).get("img") or ""
            img_rel = image_field.split("/")[-1]
            if not img_rel:
                # Caso extremo: task sin imagen
                continue
                
            src_img = find_image_local(img_rel)
            if not src_img:
                continue
            
            lines = []
            anns = []
            anns.extend(t.get("annotations", []) or [])
            anns.extend(t.get("predictions", []) or [])
            
            for ann in anns:
                results_list = ann.get("result", []) or []
                labels_by_id = {}
                for r in results_list:
                    rt = r.get("type") or r.get("from_name")
                    v = r.get("value", {}) or {}
                    if rt in ("labels", "brushlabels", "polygonlabels", "rectanglelabels"):
                        labs = v.get("labels") or v.get("brushlabels") or v.get("polygonlabels") or v.get("rectanglelabels")
                        if labs:
                            labels_by_id[r.get("id")] = labs
                
                for res in results_list:
                    rtype = res.get("type") or res.get("from_name")
                    val = res.get("value", {}) or {}
                    
                    # Brush
                    if (rtype in ("brush", "brushlabels") or "rle" in val) and "rle" in val:
                        if "brush" not in allowed_geoms_set: continue
                        h = val.get("original_height") or val.get("height") or res.get("original_height") or res.get("height")
                        w = val.get("original_width") or val.get("width") or res.get("original_width") or res.get("width")
                        rle = val.get("rle")
                        if rle is None or not (h and w): continue
                        
                        labels_v = val.get("labels") or val.get("brushlabels") or labels_by_id.get(res.get("id"))
                        if not labels_v: continue
                        label = labels_v[0] if isinstance(labels_v, list) and labels_v else str(labels_v)
                        cls = _add_class(label.strip())
                        if cls < 0: continue
                        
                        try:
                            mask_flat = brush_utils.decode_rle(rle)
                            H, W = int(h), int(w)
                            mask = None
                            arr = np.asarray(mask_flat)
                            if arr.size == H*W*4: mask = arr.reshape(H,W,4)[:,:,3]
                            elif arr.size == H*W: mask = arr.reshape(H,W)
                            
                            if mask is not None:
                                bin_mask = (mask > 0).astype("uint8")
                                contours, _ = cv2.findContours(bin_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                                for cnt in contours:
                                    if cv2.contourArea(cnt) <= 0.0: continue
                                    peri = cv2.arcLength(cnt, True)
                                    eps = 0.0015 * peri
                                    approx = cv2.approxPolyDP(cnt, eps, True)
                                    if len(approx) < 3:
                                        box = cv2.boxPoints(cv2.minAreaRect(cnt)).astype(np.float32)
                                        approx = box.reshape(-1, 1, 2)
                                    pts = approx.reshape(-1, 2).astype(np.float32)
                                    xs = _clip01(pts[:,0] / float(w))
                                    ys = _clip01(pts[:,1] / float(h))
                                    coords = " ".join(f"{x:.6f} {y:.6f}" for x, y in zip(xs, ys))
                                    lines.append(f"{cls} {coords}")
                        except Exception:
                            pass

                    # Polygon
                    elif (rtype in ("polygonlabels", "polygon")) or ("points" in val):
                        if "polygon" not in allowed_geoms_set: continue
                        pts = val.get("points") or []
                        if len(pts) < 3: continue
                        labels_v = val.get("labels") or val.get("polygonlabels") or labels_by_id.get(res.get("id"))
                        if not labels_v: continue
                        label = (labels_v[0] if isinstance(labels_v, list) and labels_v else str(labels_v)).strip()
                        cls = _add_class(label)
                        if cls < 0: continue
                        
                        xs = np.array([float(p[0]) for p in pts], dtype=np.float32)
                        ys = np.array([float(p[1]) for p in pts], dtype=np.float32)
                        
                        # Normalize logic
                        m = float(max(np.max(xs), np.max(ys)))
                        if m > 100.0:
                             h = float(val.get("original_height") or val.get("height") or 1.0)
                             w = float(val.get("original_width") or val.get("width") or 1.0)
                             xs /= max(1.0, w)
                             ys /= max(1.0, h)
                        elif m > 1.0: # 0-100
                             xs /= 100.0
                             ys /= 100.0
                        
                        xs = _clip01(xs)
                        ys = _clip01(ys)
                        if xs.size >= 3:
                             coords = " ".join(f"{x:.6f} {y:.6f}" for x, y in zip(xs, ys))
                             lines.append(f"{cls} {coords}")
                    
                    # Rectangle
                    elif (rtype in ("rectanglelabels", "rectangle")) or (all(k in val for k in ("x", "y", "width", "height"))):
                         if "polygon" not in allowed_geoms_set: continue
                         labels_v = val.get("labels") or val.get("rectanglelabels") or labels_by_id.get(res.get("id"))
                         if not labels_v: continue
                         label = (labels_v[0] if isinstance(labels_v, list) and labels_v else str(labels_v)).strip()
                         cls = _add_class(label)
                         if cls < 0: continue
                         
                         x, y = float(val.get("x",0)), float(val.get("y",0))
                         wv, hv = float(val.get("width",0)), float(val.get("height",0))
                         rot = float(val.get("rotation") or 0.0)
                         
                         if max(x,y,wv,hv) > 1.5:
                             H = float(val.get("original_height") or val.get("height") or 1.0)
                             W = float(val.get("original_width") or val.get("width") or 1.0)
                             x/=max(1.0,W); y/=max(1.0,H); wv/=max(1.0,W); hv/=max(1.0,H)
                         else:
                             x/=100.0; y/=100.0; wv/=100.0; hv/=100.0
                             
                         cx, cy = x + wv/2.0, y + hv/2.0
                         rect = np.array([[x,y],[x+wv,y],[x+wv,y+hv],[x,y+hv]], dtype=np.float32)
                         
                         if abs(rot) > 1e-3:
                             ang = np.deg2rad(rot)
                             R = np.array([[np.cos(ang), -np.sin(ang)], [np.sin(ang), np.cos(ang)]], dtype=np.float32)
                             rect = (rect - [cx,cy]) @ R.T + [cx,cy]
                         
                         rect[:,0] = _clip01(rect[:,0])
                         rect[:,1] = _clip01(rect[:,1])
                         coords = " ".join(f"{xv:.6f} {yv:.6f}" for xv, yv in rect)
                         lines.append(f"{cls} {coords}")

            if lines:
                # Deduplicate lines
                uniq_lines = list(set(lines))
                valid_samples.append((src_img, uniq_lines, src_img.stem))

    if not valid_samples:
        _write_reports()
        raise ValueError(
            "No se pudo preparar el dataset: no se genero ninguna muestra valida.\n\n"
            f"Imagenes resueltas: {build_report.get('found', 0)} / {build_report.get('total_tasks', 0)}\n"
            f"No encontradas: {build_report.get('not_found', 0)} | Ambiguas: {build_report.get('ambiguous', 0)}\n"
            f"Reporte: {(out / 'dataset_build_report.json').as_posix()}"
        )

    # --- Processing: Group Split ---
    rng = random.Random(seed)
    
    target_val_count = int(len(valid_samples) * val_split)
    train_set, val_set = [], []

    if split_mode == "random":
        rng.shuffle(valid_samples)
        val_set = valid_samples[:target_val_count]
        train_set = valid_samples[target_val_count:]
    else:
        # valid_samples format: (src_img_path, content_lines, label_stem)
        # Agrupar por nombre de la carpeta madre para evitar Data Leakage
        groups = {}
        for sample in valid_samples:
            src = sample[0]
            parent_name = src.parent.name
            groups.setdefault(parent_name, []).append(sample)
            
        group_keys = list(groups.keys())
        if len(group_keys) <= 1:
            print("Warning: Only 1 group found for by_folder split. Falling back to random split.")
            rng.shuffle(valid_samples)
            val_set = valid_samples[:target_val_count]
            train_set = valid_samples[target_val_count:]
        else:
            rng.shuffle(group_keys)
            current_val_count = 0
            for gk in group_keys:
                grp_samples = groups[gk]
                if current_val_count < target_val_count:
                    val_set.extend(grp_samples)
                    current_val_count += len(grp_samples)
                else:
                    train_set.extend(grp_samples)
            
    def get_hashed_dst(src_path: Path):
        unique_id = hashlib.md5(str(src_path.resolve()).encode()).hexdigest()[:10]
        return f"{src_path.stem}_{unique_id}{src_path.suffix.lower()}"

    def write_dataset(subset, is_val=False):
        d_img = images_val if is_val else images_train
        d_lbl = labels_val if is_val else labels_train
        c = 0
        for (src, lines, _) in subset:
             dst_name = get_hashed_dst(src)
             dst = d_img / dst_name
             if not dst.exists():
                 shutil.copy2(src, dst)
             mapping_src_to_dst[str(src.resolve())] = dst_name
             (d_lbl / f"{Path(dst_name).stem}.txt").write_text("\n".join(lines), encoding="utf-8")
             c += 1
        return c

    print(f"Writing {len(train_set)} train images, {len(val_set)} val images.")
    write_dataset(train_set, False)
    write_dataset(val_set, True)
    
    if negatives_dir:
        neg_p = Path(negatives_dir)
        if neg_p.exists():
             exts = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
             all_negs = [p for p in neg_p.rglob("*") if p.is_file() and p.suffix.lower() in exts]
             rng.shuffle(all_negs)
             
             nn_val = int(len(all_negs) * val_split)
             neg_val = all_negs[:nn_val]
             neg_train = all_negs[nn_val:]
             
             def write_negs(subset, is_val=False):
                 d_img = images_val if is_val else images_train
                 d_lbl = labels_val if is_val else labels_train
                 for src in subset:
                     dst_name = get_hashed_dst(src)
                     dst = d_img / dst_name
                     if not dst.exists():
                         shutil.copy2(src, dst)
                     mapping_src_to_dst[str(src.resolve())] = dst_name
                     (d_lbl / f"{Path(dst_name).stem}.txt").write_text("", encoding="utf-8")
             
             write_negs(neg_train, False)
             write_negs(neg_val, True)
             print(f"Added {len(neg_train)} train negatives, {len(neg_val)} val negatives.")

    # Volcar reportes
    _write_reports()

    yaml_path = out / "data.yaml"
    yaml_text = (
        f"path: {out.as_posix()}\n"
        f"train: images/train\n"
        f"val: images/val\n"
        f"task: segment\n"
        f"nc: {len(class_names)}\n"
        f"names: {class_names}\n"
    )
    yaml_path.write_text(yaml_text, encoding="utf-8")
    return str(yaml_path)


# ====== Helpers catÃ¡logo/modelos ======

CATALOG_SCHEMA_VERSION = 2
SUPPORTED_TRAIN_TASKS = {"segment"}
SIZE_CANONICAL = ("n", "s", "m", "l", "x")
ARENA_SCHEMA_VERSION = 1
ARENA_TRAIN_IDLE_TIMEOUT_SEC = 45 * 60
ARENA_EXPORT_IDLE_TIMEOUT_SEC = 20 * 60
SIZE_TOKEN_ALIASES: dict[str, str] = {
    "n": "n",
    "nano": "n",
    "s": "s",
    "sm": "s",
    "small": "s",
    "m": "m",
    "md": "m",
    "med": "m",
    "medium": "m",
    "l": "l",
    "lg": "l",
    "large": "l",
    "x": "x",
    "xl": "x",
    "xxl": "x",
    "xlarge": "x",
    "xtra": "x",
    "extra": "x",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_task_name(task: str | None) -> str:
    _ = (task or "").strip().lower()
    return "segment"


def _normalize_size_label(size: str | None) -> str:
    s = (size or "").strip().lower()
    if not s:
        return ""
    if s in SIZE_TOKEN_ALIASES:
        return SIZE_TOKEN_ALIASES[s]
    return ""


def _infer_size_label_from_text(text: str | None) -> str:
    s = (text or "").strip().lower()
    if not s:
        return ""

    compact = re.sub(r"[^a-z0-9]+", "", s)
    if compact in SIZE_TOKEN_ALIASES:
        return SIZE_TOKEN_ALIASES[compact]

    tokenized = re.split(r"[^a-z0-9]+", s)
    for tok in tokenized:
        tok = tok.strip()
        if tok in SIZE_TOKEN_ALIASES:
            return SIZE_TOKEN_ALIASES[tok]

    # yolov11s / yolo11x / v8n
    m = re.search(r"(?:yolov?\d+|v\d+)(n|s|m|l|x)\b", compact)
    if m:
        return m.group(1)
    m2 = re.search(r"(?:^|[^a-z])(n|s|m|l|x)(?:[^a-z]|$)", s)
    if m2:
        return m2.group(1)
    return ""


def _infer_version_and_size_from_stem(stem: str) -> tuple[str, str]:
    s = stem.lower().strip()
    version = ""
    size = _infer_size_label_from_text(s)

    m_v = re.search(r"yolov?(\d+)", s)
    if m_v:
        version = f"v{m_v.group(1)}"
    return version, size


def _infer_architecture_name_from_stem(stem: str | None) -> str:
    raw = (stem or "").strip()
    if not raw:
        return "modelo"

    s = raw.lower()
    base = re.sub(r"[-_]?seg$", "", s)
    base = re.sub(r"[_-]\d+$", "", base)  # evita _1, _2 de renombrados locales
    m = re.match(r"^(.*?)(?:[-_]?)(nano|small|medium|large|xlarge|xl|xtra|extra|[nsmlx])$", base)
    if m and m.group(1):
        base = m.group(1)
    base = re.sub(r"[-_]+$", "", base)
    base = re.sub(r"[_\s]+", "-", base)
    if not base:
        base = "modelo"
    if base.startswith("yolo") and not base.endswith("-seg"):
        base = f"{base}-seg"
    return base


def _infer_task_from_filename(path: Path) -> str:
    _ = path
    return "segment"


def _safe_read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            if isinstance(payload, dict):
                return payload
    except Exception:
        pass
    return dict(default)


def _safe_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _stable_json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _infer_dataset_task_from_yaml(yaml_path: str) -> str:
    try:
        with open(yaml_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        m = re.search(r"^\s*task\s*:\s*([A-Za-z_]+)\s*$", text, flags=re.MULTILINE)
        if m:
            return _normalize_task_name(m.group(1))
    except Exception:
        pass
    # fallback conservador del trainer original
    return "segment"


def _convert_seg_labels_to_detect_inplace(labels_root: Path) -> None:
    for txt in labels_root.rglob("*.txt"):
        try:
            raw = txt.read_text(encoding="utf-8").splitlines()
        except Exception:
            raw = []
        out_lines: list[str] = []
        for line in raw:
            t = line.strip()
            if not t:
                continue
            parts = t.split()
            if len(parts) < 7:
                # si ya parece detect cls xc yc w h, lo conservamos
                if len(parts) == 5:
                    out_lines.append(" ".join(parts))
                continue
            cls = parts[0]
            try:
                vals = [float(x) for x in parts[1:]]
            except Exception:
                continue
            if len(vals) % 2 != 0:
                continue
            xs = vals[0::2]
            ys = vals[1::2]
            if not xs or not ys:
                continue
            x1, x2 = max(0.0, min(xs)), min(1.0, max(xs))
            y1, y2 = max(0.0, min(ys)), min(1.0, max(ys))
            w = max(0.0, x2 - x1)
            h = max(0.0, y2 - y1)
            xc = x1 + (w / 2.0)
            yc = y1 + (h / 2.0)
            out_lines.append(f"{cls} {xc:.6f} {yc:.6f} {w:.6f} {h:.6f}")
        txt.write_text("\n".join(out_lines), encoding="utf-8")


def _patch_yaml_task(yaml_path: Path, task: str) -> None:
    task = _normalize_task_name(task)
    try:
        text = yaml_path.read_text(encoding="utf-8")
    except Exception:
        return
    if re.search(r"^\s*task\s*:", text, flags=re.MULTILINE):
        text = re.sub(r"^\s*task\s*:\s*.*$", f"task: {task}", text, flags=re.MULTILINE)
    else:
        text += f"\ntask: {task}\n"
    yaml_path.write_text(text, encoding="utf-8")


def _parse_raw_task_name(task: Any) -> str:
    raw = str(task or "").strip().lower()
    if raw in {"segment", "detect"}:
        return raw
    return "unknown"


def _read_loaded_model_task(model: Any) -> str:
    task = _parse_raw_task_name(getattr(model, "task", None))
    if task != "unknown":
        return task
    try:
        model_args = getattr(getattr(model, "model", None), "args", None)
        if isinstance(model_args, dict):
            task = _parse_raw_task_name(model_args.get("task"))
            if task != "unknown":
                return task
    except Exception:
        pass
    return "unknown"


def _read_task_token_from_text(text: str) -> str:
    if not text:
        return "unknown"
    m = re.search(r"^\s*task\s*:\s*([A-Za-z_]+)\s*$", text, flags=re.MULTILINE)
    if not m:
        return "unknown"
    return _parse_raw_task_name(m.group(1))


def _is_segment_yaml_path(path: Path) -> bool:
    if path.suffix.lower() != ".yaml":
        return False
    stem = path.stem.lower()
    if re.search(r"(?:^|[-_])seg(?:$|[-_])", stem):
        return True
    try:
        return _read_task_token_from_text(path.read_text(encoding="utf-8")) == "segment"
    except Exception:
        return False


def _read_weight_task_from_sidecars(path: Path) -> str:
    args_sidecar = path.with_suffix(".args.yaml")
    if args_sidecar.exists():
        try:
            task = _read_task_token_from_text(args_sidecar.read_text(encoding="utf-8"))
        except Exception:
            task = "unknown"
        if task != "unknown":
            return task

    metadata_sidecar = path.with_suffix(".metadata.json")
    if metadata_sidecar.exists():
        try:
            payload = json.loads(metadata_sidecar.read_text(encoding="utf-8"))
        except Exception:
            payload = {}
        if isinstance(payload, dict):
            ultra = payload.get("ultralytics_args")
            if isinstance(ultra, dict):
                parsed = ultra.get("parsed")
                if isinstance(parsed, dict):
                    task = _parse_raw_task_name(parsed.get("task"))
                    if task != "unknown":
                        return task
                task = _parse_raw_task_name(ultra.get("task"))
                if task != "unknown":
                    return task
                task = _read_task_token_from_text(str(ultra.get("raw_text") or ""))
                if task != "unknown":
                    return task
            train_ctx = payload.get("training_context")
            if isinstance(train_ctx, dict):
                model = train_ctx.get("model")
                if isinstance(model, dict):
                    task = _parse_raw_task_name(model.get("task"))
                    if task != "unknown":
                        return task
    return "unknown"


@lru_cache(maxsize=256)
def _read_weight_task_from_model_cached(path_str: str) -> str:
    try:
        from ultralytics import YOLO
        model = YOLO(path_str)
    except Exception:
        return "unknown"
    return _read_loaded_model_task(model)


def _read_weight_task_from_model(path: Path) -> str:
    try:
        cache_key = str(path.resolve())
    except Exception:
        cache_key = str(path)
    return _read_weight_task_from_model_cached(cache_key)


def _read_weight_task_hint(path: Path) -> str:
    if path.suffix.lower() == ".yaml":
        return "segment" if _is_segment_yaml_path(path) else "unknown"
    if path.suffix.lower() != ".pt":
        return "unknown"

    task = _read_weight_task_from_sidecars(path)
    if task != "unknown":
        return task

    task = _read_weight_task_from_model(path)
    if task != "unknown":
        return task

    stem = path.stem.lower()
    if any(tag in stem for tag in ("-cls", "-pose", "-obb")):
        return "detect"
    if "-seg" in stem:
        return "segment"
    if stem.startswith("yolo") and "-seg" not in stem:
        return "detect"
    return "unknown"


def _is_yolo12_segment_pretrained_exception(model_entry: dict[str, Any], weight_path: Path) -> bool:
    if weight_path.suffix.lower() != ".pt":
        return False
    if str(model_entry.get("entrypoint_type") or "").lower() != "yaml":
        return False

    rel = str(model_entry.get("entrypoint_relpath") or "")
    if rel and not re.search(r"(?:^|[-_])seg(?:$|[-_])", Path(rel).stem.lower()):
        return False

    display_name = str(model_entry.get("display_name") or "").lower()
    version_label = str(model_entry.get("version_label") or "").lower()
    if "yolo12" not in display_name and version_label != "v12":
        return False

    stem = weight_path.stem.lower()
    if not stem.startswith("yolo12"):
        return False
    if any(tag in stem for tag in ("-seg", "-cls", "-pose", "-obb")):
        return False
    return True


def _is_catalog_weight_allowed_for_model(model_entry: dict[str, Any], weight_path: Path) -> bool:
    task = _read_weight_task_hint(weight_path)
    if task == "segment":
        return True
    if task == "detect":
        return _is_yolo12_segment_pretrained_exception(model_entry, weight_path)
    return _is_yolo12_segment_pretrained_exception(model_entry, weight_path)


def _is_model_entry_allowed_after_cleanup(model_entry: dict[str, Any], model_weights: list[dict[str, Any]]) -> bool:
    if model_weights:
        return True
    if str(model_entry.get("entrypoint_type") or "").lower() != "yaml":
        return False
    rel = str(model_entry.get("entrypoint_relpath") or "")
    if rel:
        return re.search(r"(?:^|[-_])seg(?:$|[-_])", Path(rel).stem.lower()) is not None
    return str(model_entry.get("display_name") or "").lower().endswith("-seg")

# ====== Utilidades de modelo ======

def _resolve_model_name(model_version: str, model_size: str) -> tuple[str, str, str]:
    ver = model_version.lower().strip()
    sz_full = model_size.lower().strip()
    sz = sz_full.split(" ")[0] if " " in sz_full else sz_full
    prefix = "yolov8"
    if ver == "v8":
        prefix = "yolov8"
    elif ver == "v9":
        prefix = "yolov9" 
    elif ver == "v10":
        # YOLOv10 no soporta segmentacion
        prefix = "yolov8" 
    elif ver == "v11":
        prefix = "yolo11"
    elif ver == "v12":
        prefix = "yolo12"
    return ver, sz, f"{prefix}{sz}-seg.pt"


def _default_gpu_workers() -> int:
    cpu_total = os.cpu_count() or 4
    if cpu_total <= 2:
        return 1
    return min(8, max(2, cpu_total // 2))


def _prepare_torch_runtime(device: str, workers: int, log_q: queue.Queue) -> tuple[str, int, bool]:
    requested_device = (str(device).strip() or "0")
    try:
        import torch
    except Exception as exc:
        log_q.put(f"WARN: no se pudo importar torch para validar CUDA ({exc}).")
        return requested_device, max(0, int(workers)), False

    requested_lower = requested_device.lower()
    if requested_lower in {"cpu", "mps"}:
        log_q.put(f"Entrenamiento en {requested_lower} (seleccionado manualmente).")
        return requested_lower, max(0, int(workers)), False

    if not torch.cuda.is_available():
        log_q.put("WARN: CUDA no esta disponible. El entrenamiento usara CPU.")
        return "cpu", max(0, int(workers)), False

    device_index = 0
    if requested_lower.startswith("cuda:"):
        try:
            device_index = int(requested_lower.split(":", 1)[1])
        except Exception:
            device_index = 0
    elif requested_lower.isdigit():
        device_index = int(requested_lower)
    elif "," in requested_lower:
        first = requested_lower.split(",", 1)[0].strip()
        if first.isdigit():
            device_index = int(first)

    try:
        torch.cuda.set_device(device_index)
        _ = torch.empty(1, device=f"cuda:{device_index}")
        props = torch.cuda.get_device_properties(device_index)
        gpu_name = getattr(props, "name", f"cuda:{device_index}")
        gpu_mem_gb = float(getattr(props, "total_memory", 0) or 0) / (1024 ** 3)
        log_q.put(f"CUDA OK: GPU {device_index} -> {gpu_name} ({gpu_mem_gb:.1f} GB VRAM).")
    except Exception as exc:
        log_q.put(f"WARN: no se pudo inicializar cuda:{device_index} ({exc}). Se usara CPU.")
        return "cpu", max(0, int(workers)), False

    try:
        torch.backends.cudnn.benchmark = True
        if hasattr(torch, "set_float32_matmul_precision"):
            torch.set_float32_matmul_precision("high")
        if hasattr(torch.backends, "cuda") and hasattr(torch.backends.cuda, "matmul"):
            torch.backends.cuda.matmul.allow_tf32 = True
        if hasattr(torch.backends, "cudnn"):
            torch.backends.cudnn.allow_tf32 = True
    except Exception:
        pass

    fixed_workers = max(0, int(workers))
    if fixed_workers == 0:
        fixed_workers = _default_gpu_workers()
        log_q.put(f"workers=0 detectado. Autoajustando workers a {fixed_workers} para alimentar la GPU.")
    return requested_device, fixed_workers, True


def _patch_ultralytics_amp_check(log_q: queue.Queue) -> None:
    try:
        import torch
        from ultralytics.engine import trainer as ul_trainer
        from ultralytics.utils import checks as ul_checks
    except Exception as exc:
        log_q.put(f"WARN: no se pudo preparar AMP local ({exc}).")
        return

    current = getattr(ul_trainer, "check_amp", None)
    if getattr(current, "__name__", "") == "_fast_local_amp_check":
        return

    gpu_blacklist = re.compile(
        r"(nvidia|geforce|quadro|tesla).*?(1660|1650|1630|t400|t550|t600|t1000|t1200|t2000|k40m)",
        re.IGNORECASE,
    )

    def _fast_local_amp_check(model):
        try:
            device_obj = next(model.parameters()).device
            if device_obj.type != "cuda":
                return False
            gpu_name = torch.cuda.get_device_name(device_obj)
            if bool(gpu_blacklist.search(gpu_name)):
                log_q.put(f"WARN: AMP desactivado automaticamente por compatibilidad de GPU ({gpu_name}).")
                return False
            return True
        except Exception:
            return False

    _fast_local_amp_check.__name__ = "_fast_local_amp_check"
    ul_trainer.check_amp = _fast_local_amp_check
    ul_checks.check_amp = _fast_local_amp_check
    log_q.put("AMP check local habilitado (sin descarga de modelos de prueba).")


_ULTRA_FIXED_TRAIN_RECT_SHAPE: tuple[int, int] | None = None
_ULTRA_FIXED_TRAIN_RECT_PATCHED = False


def _normalize_stride_imgsz_value(value: Any) -> int:
    return max(32, int(round(int(value) / 32) * 32))


def _normalize_train_imgsz(imgsz: Any, default: int = 1280) -> int | list[int]:
    if isinstance(imgsz, str):
        txt = imgsz.strip()
        if txt:
            try:
                parsed = ast.literal_eval(txt)
            except Exception:
                parsed = txt
            if parsed is not txt:
                return _normalize_train_imgsz(parsed, default=default)

    if isinstance(imgsz, (list, tuple)):
        values: list[int] = []
        for item in imgsz[:2]:
            try:
                values.append(_normalize_stride_imgsz_value(item))
            except Exception:
                pass
        if len(values) >= 2:
            return [values[0], values[1]]
        if len(values) == 1:
            return values[0]

    try:
        return _normalize_stride_imgsz_value(imgsz)
    except Exception:
        return _normalize_stride_imgsz_value(default)


def _extract_train_rect_shape(imgsz: Any) -> tuple[int, int] | None:
    normalized = _normalize_train_imgsz(imgsz)
    if isinstance(normalized, list) and len(normalized) >= 2:
        return normalized[0], normalized[1]
    return None


def _coerce_train_imgsz_for_mode(imgsz: Any, rect: bool, default: int = 1280) -> int | list[int]:
    normalized = _normalize_train_imgsz(imgsz, default=default)
    rect_shape = _extract_train_rect_shape(normalized)
    if rect:
        if rect_shape:
            return [rect_shape[0], rect_shape[1]]
        side = _imgsz_longest_side(normalized)
        return [side, side]
    if rect_shape:
        return _imgsz_longest_side(rect_shape)
    return normalized


def _format_train_imgsz(imgsz: Any) -> str:
    rect_shape = _extract_train_rect_shape(imgsz)
    if rect_shape:
        return f"{rect_shape[1]} x {rect_shape[0]}"
    return str(_normalize_train_imgsz(imgsz))


def _resolve_ultralytics_train_imgsz(imgsz: Any, rect: bool) -> tuple[int, tuple[int, int] | None]:
    normalized = _coerce_train_imgsz_for_mode(imgsz, rect=rect)
    rect_shape = _extract_train_rect_shape(normalized) if rect else None
    if rect_shape:
        return _imgsz_longest_side(rect_shape), rect_shape
    return _imgsz_longest_side(normalized), None


def _set_ultra_fixed_train_rect_shape(shape: tuple[int, int] | None) -> None:
    global _ULTRA_FIXED_TRAIN_RECT_SHAPE
    if shape is None:
        _ULTRA_FIXED_TRAIN_RECT_SHAPE = None
        return
    _ULTRA_FIXED_TRAIN_RECT_SHAPE = (
        _normalize_stride_imgsz_value(shape[0]),
        _normalize_stride_imgsz_value(shape[1]),
    )


def _patch_ultralytics_fixed_train_rect_support(log_q: queue.Queue) -> None:
    global _ULTRA_FIXED_TRAIN_RECT_PATCHED
    if _ULTRA_FIXED_TRAIN_RECT_PATCHED:
        return

    try:
        import cv2
        import numpy as np
        from ultralytics.data.base import BaseDataset
    except Exception as exc:
        log_q.put(f"WARN: no se pudo habilitar imgsz rectangular fijo ({exc}).")
        return

    original_load_image = BaseDataset.load_image
    original_set_rectangle = BaseDataset.set_rectangle

    if getattr(original_load_image, "__name__", "") == "_fixed_rect_load_image":
        _ULTRA_FIXED_TRAIN_RECT_PATCHED = True
        return

    def _fixed_rect_load_image(self, i: int, rect_mode: bool = True):
        rect_shape = _ULTRA_FIXED_TRAIN_RECT_SHAPE
        if not rect_shape:
            return original_load_image(self, i, rect_mode)

        target_h, target_w = rect_shape
        im, f, fn = self.ims[i], self.im_files[i], self.npy_files[i]
        if im is None:
            if fn.exists():
                try:
                    im = np.load(fn)
                except Exception as exc:
                    LOGGER.warning(f"{self.prefix}Removing corrupt *.npy image file {fn} due to: {exc}")
                    Path(fn).unlink(missing_ok=True)
                    im = imread(f, flags=self.cv2_flag)
            else:
                im = imread(f, flags=self.cv2_flag)
            if im is None:
                raise FileNotFoundError(f"Image Not Found {f}")

            h0, w0 = im.shape[:2]
            if rect_mode:
                r = min(target_h / max(h0, 1), target_w / max(w0, 1))
                if r != 1:
                    w = min(math.ceil(w0 * r), target_w)
                    h = min(math.ceil(h0 * r), target_h)
                    im = cv2.resize(im, (w, h), interpolation=cv2.INTER_LINEAR)
            elif not (h0 == target_h and w0 == target_w):
                im = cv2.resize(im, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
            if im.ndim == 2:
                im = im[..., None]

            if self.augment:
                self.ims[i], self.im_hw0[i], self.im_hw[i] = im, (h0, w0), im.shape[:2]
                self.buffer.append(i)
                if 1 < len(self.buffer) >= self.max_buffer_length:
                    j = self.buffer.pop(0)
                    if self.cache != "ram":
                        self.ims[j], self.im_hw0[j], self.im_hw[j] = None, None, None

            return im, (h0, w0), im.shape[:2]

        return self.ims[i], self.im_hw0[i], self.im_hw[i]

    def _fixed_rect_set_rectangle(self) -> None:
        rect_shape = _ULTRA_FIXED_TRAIN_RECT_SHAPE
        if not rect_shape:
            original_set_rectangle(self)
            return

        bi = np.floor(np.arange(self.ni) / self.batch_size).astype(int)
        nb = bi[-1] + 1 if len(bi) else 0

        if self.labels:
            shapes_src = [x.pop("shape") for x in self.labels]
            if shapes_src:
                s = np.array(shapes_src, dtype=np.float32)
                ar = s[:, 0] / np.clip(s[:, 1], 1.0, None)
                irect = ar.argsort()
                self.im_files = [self.im_files[i] for i in irect]
                self.labels = [self.labels[i] for i in irect]

        self.batch_shapes = (
            np.tile(np.array(rect_shape, dtype=int), (nb, 1)) if nb else np.zeros((0, 2), dtype=int)
        )
        self.batch = bi

    _fixed_rect_load_image.__name__ = "_fixed_rect_load_image"
    _fixed_rect_set_rectangle.__name__ = "_fixed_rect_set_rectangle"
    BaseDataset.load_image = _fixed_rect_load_image
    BaseDataset.set_rectangle = _fixed_rect_set_rectangle
    _ULTRA_FIXED_TRAIN_RECT_PATCHED = True
    log_q.put("Compatibilidad de imgsz rectangular fijo habilitada para entrenamiento.")


def _imgsz_longest_side(imgsz: "int | list[int]") -> int:
    try:
        if isinstance(imgsz, (list, tuple)):
            values = [int(x) for x in imgsz]
            values = [x for x in values if x > 0]
            return max(values) if values else 640
        return max(32, int(imgsz))
    except Exception:
        return 640


def _infer_runtime_size_hint(model_entry: dict[str, Any] | None = None) -> str:
    if not isinstance(model_entry, dict):
        return ""
    candidates: list[str] = []
    for key in ("pretrained_path", "entrypoint_path", "display_name", "default_size"):
        raw = str(model_entry.get(key) or "").strip()
        if not raw:
            continue
        candidates.append(Path(raw).stem if any(raw.lower().endswith(ext) for ext in (".pt", ".yaml", ".yml")) else raw)
    for item in candidates:
        size = _normalize_size_label(item) or _infer_size_label_from_text(item)
        if size:
            return size
    return ""


def _recommend_safe_batch_for_windows(size_hint: str, imgsz: "int | list[int]") -> int:
    side = _imgsz_longest_side(imgsz)
    size = _normalize_size_label(size_hint) or _infer_size_label_from_text(size_hint)
    if side >= 1280:
        return {"x": 1, "l": 1, "m": 2, "s": 4, "n": 4}.get(size, 2)
    if side >= 960:
        return {"x": 1, "l": 2, "m": 3, "s": 6, "n": 8}.get(size, 3)
    return {"x": 2, "l": 3, "m": 4, "s": 8, "n": 10}.get(size, 4)


def _apply_windows_safe_train_overrides(
    *,
    imgsz: "int | list[int]",
    batch: int | float | str,
    workers: int,
    model_entry: dict[str, Any] | None,
    log_q: queue.Queue,
) -> tuple[int | float | str, int]:
    if os.name != "nt":
        return batch, workers

    batch_is_auto = batch == -1
    safe_workers = max(0, int(workers))
    if safe_workers > 0 and (batch_is_auto or sys.version_info >= (3, 13)):
        log_q.put(
            "WARN: Windows detectado. Forzando workers=0 para evitar bloqueos del DataLoader "
            "con Ultralytics durante el arranque."
        )
        safe_workers = 0

    if batch_is_auto:
        size_hint = _infer_runtime_size_hint(model_entry)
        safe_batch = _recommend_safe_batch_for_windows(size_hint, imgsz)
        log_q.put(
            f"WARN: batch=-1 en Windows puede caer en un batch excesivo al iniciar. "
            f"Usando batch fijo seguro={safe_batch} (size={size_hint or '?'}, imgsz={_imgsz_longest_side(imgsz)})."
        )
        return safe_batch, safe_workers

    return batch, safe_workers

# ====== Entrenamiento YOLO-Seg ======

def train_yolo_seg(
    data_yaml: str,
    imgsz: "int | list[int]",
    epochs: int,
    device: str,
    model_version: str,
    model_size: str,
    batch: int | float | str,
    workers: int,
    log_q: queue.Queue,
    run_dir: str | None = None,
    mask_ratio: int = 2,
    overlap_mask: bool = False,
    aug_preset: str = "Industrial",
    early_stopping: bool = False,
    patience: int = 10,
):
    from ultralytics import YOLO
    from pathlib import Path

    # Parsing de versiÃ³n y tamaÃ±o
    ver = model_version.lower().strip()
    sz_full = model_size.lower().strip()
    sz = sz_full.split(" ")[0] if " " in sz_full else sz_full

    # ConstrucciÃ³n del nombre del modelo
    prefix = "yolov8"
    if ver == "v8": prefix = "yolov8"
    elif ver == "v9": prefix = "yolov9"
    elif ver == "v10": prefix = "yolov10"
    elif ver == "v11": prefix = "yolo11"
    elif ver == "v12": prefix = "yolo12"
    
    
    model_name = f"{prefix}{sz}-seg.pt"
    pretrained_weights = None
    use_seg_cfg = False

    try:
        # Batch puede ser int, float (0.70) o -1
        if str(batch) == "-1":
            batch = -1
        elif isinstance(batch, str) and "." in batch:
            batch = float(batch)
        else:
            batch = int(batch)
            if batch != -1:
                batch = max(1, batch)
    except Exception:
        batch = 8 # Fallback seguro

    try:
        workers = int(workers)
    except Exception:
        workers = 0
    workers = max(0, workers)
    device, workers, use_cuda = _prepare_torch_runtime(device, workers, log_q)
    batch, workers = _apply_windows_safe_train_overrides(
        imgsz=imgsz,
        batch=batch,
        workers=workers,
        model_entry=None,
        log_q=log_q,
    )
    log_q.put(f"Parametros efectivos train | batch={batch} | workers={workers} | imgsz={_imgsz_longest_side(imgsz)}")
    if use_cuda:
        _patch_ultralytics_amp_check(log_q)
    else:
        log_q.put("Entrenamiento sin CUDA: el rendimiento sera significativamente menor.")

    # Ruta a la carpeta local de modelos pre-descargados
    try:
        project_root = Path(__file__).resolve().parent.parent
        modelos_root = project_root / "models" / "YoloPresets"
        model_path = modelos_root / model_name
        log_q.put(f"Buscando modelo local: {model_path}")
    except Exception:
        modelos_root = None
        model_path = None
        log_q.put("No se pudo determinar la ruta local para los modelos. Se intentarÃ¡ descargar.")

    log_q.put(f"Cargando modelo: {model_name} (Version: {ver}, Tamano: {sz}, Device: {device})")

    try:
        if ver == "v12":
            if not modelos_root:
                log_q.put("ERROR: ruta de modelos no disponible para yolo12-seg.yaml.")
                return None
            yaml_local = modelos_root / "yolo12-seg.yaml"
            scale_yaml = modelos_root / f"yolo12{sz}-seg.yaml"
            if not scale_yaml.exists() and yaml_local.exists():
                try:
                    import shutil
                    shutil.copy2(yaml_local, scale_yaml)
                except Exception as e:
                    log_q.put(f"WARN: no se pudo crear {scale_yaml.name}: {e}")
            
            final_model_path = str(scale_yaml) if scale_yaml.exists() else str(yaml_local)
            use_seg_cfg = True
            log_q.put(f"YOLOv12 (segmentacion) usara config: {final_model_path} (size={sz})")
        else:
            final_model_path = str(model_path) if model_path and model_path.exists() else model_name
            if model_path and model_path.exists():
                log_q.put(f"Usando modelo local: {final_model_path}")
            else:
                log_q.put(f"Modelo no encontrado localmente. Ultralytics intentara descargar: {model_name}")

        if use_seg_cfg:
            model = YOLO(final_model_path, task="segment")
        else:
            model = YOLO(final_model_path)

    except Exception as e:
        log_q.put(f"ERROR crÃ­tico cargando modelo '{model_name}': {e}")
        log_q.put("AsegÃºrate de tener la librerÃ­a ultralytics actualizada (pip install -U ultralytics)")
        return None

    # Variables de estado para calcular el sumario de tiempos
    time_state = {
        'epoch_start': 0.0,
        'epoch_times': []
    }
    
    def on_train_epoch_start(trainer):
        time_state['epoch_start'] = time.time()

    # Callback minimo para enviar logs de progreso a la UI.
    def cb(trainer):
        try:
            loss_val = trainer.label_loss.item() if hasattr(trainer, "label_loss") else None
        except Exception:
            loss_val = None
            
        ep = getattr(trainer, 'epoch', 0)
        tot_ep = getattr(trainer, 'epochs', 0)
        log_q.put(f"epoch {ep + 1}/{tot_ep} | loss={loss_val if loss_val is not None else '...'}")
        
        if hasattr(trainer, 'save_dir'):
            log_q.put(f"EPOCH_BUMP:{trainer.save_dir}")
            
        # Calcular el tiempo transcurrido (Smooth de 15 epochs max para tendencia)
        if time_state['epoch_start'] > 0:
            elapsed = time.time() - time_state['epoch_start']
            time_state['epoch_times'].append(elapsed)
            if len(time_state['epoch_times']) > 15:
                time_state['epoch_times'].pop(0)  # Sliding window
                
            times = time_state['epoch_times']
            if len(times) > 0:
                avg_time = sum(times) / len(times)
                epochs_remaining = tot_ep - (ep + 1)
                
                # Regresion lineal simple para tendencia
                m = 0.0
                n = len(times)
                if n >= 3:
                    x = list(range(n))
                    sum_x = sum(x)
                    sum_y = sum(times)
                    sum_xy = sum(x[i] * times[i] for i in range(n))
                    sum_xx = sum(xi*xi for xi in x)
                    denom = (n * sum_xx - sum_x * sum_x)
                    if denom != 0:
                        m = (n * sum_xy - sum_x * sum_y) / denom
                
                eta_seconds = 0.0
                if abs(m) > 0.1: # si hay tendencia significativa (>0.1s de variacion por epoca)
                    last_time = times[-1]
                    for i in range(epochs_remaining):
                        next_time = last_time + m * (i + 1)
                        if next_time < 20.0: next_time = 20.0
                        eta_seconds += next_time
                else:
                    eta_seconds = avg_time * epochs_remaining
                
                target_timestamp = time.time() + eta_seconds
                log_q.put(f"ETA_UPDATE:{avg_time:.2f}:{target_timestamp}:{epochs_remaining}")

    train_kwargs = dict(
        data=data_yaml,
        imgsz=imgsz,
        epochs=epochs,
        device=device,
        val=True,  # Enable validation since we now have split
        workers=workers,
        batch=batch,
        cache=False,
        amp=bool(use_cuda),  # AMP para acelerar en CUDA; si falla, se desactiva y reintenta.
        deterministic=False,  # Mayor rendimiento en GPU.
        pretrained=True,  # Usar pesos pre-entrenados
        mosaic=1.0,
        close_mosaic=15,
        copy_paste=0.3,
        degrees=2.5,
        translate=0.05,
        scale=0.5,
        shear=1.0,
        fliplr=0.5,
        flipud=0.0,
        box=7.5,
        cls=0.5,
        dfl=1.0,
        mask_ratio=mask_ratio,
        overlap_mask=overlap_mask,
    )

    if early_stopping:
        train_kwargs["patience"] = int(patience)
        log_q.put(f"Early stopping: ON (patience={int(patience)})")
    else:
        train_kwargs["patience"] = 0
        log_q.put("Early stopping: OFF")

    if aug_preset == "Industrial":
        train_kwargs.update({
             "mosaic": 0.0,
             "copy_paste": 0.0,
             "scale": 0.15,
             "shear": 0.0
        })
        log_q.put("Modo Industrial activado: Ajustando augmentations para objetos realistas y contornos.")

    if use_seg_cfg and pretrained_weights:
        train_kwargs["pretrained"] = pretrained_weights

    if run_dir:
        run_path = Path(run_dir)
        if not run_path.name:
            run_path = run_path / time.strftime("run_%Y%m%d_%H%M%S")
        run_path.parent.mkdir(parents=True, exist_ok=True)
        train_kwargs["project"] = str(run_path.parent)
        train_kwargs["name"] = run_path.name

    # Bucle de intentos para recuperar OOM
    amp_retry_used = False
    while True:
        gc.collect()
        if use_cuda:
            try:
                import torch
                torch.cuda.empty_cache()
                log_q.put(
                    f"Intentando train con batch={train_kwargs['batch']}, workers={train_kwargs['workers']}, amp={train_kwargs.get('amp')}"
                )
            except Exception:
                pass

        try:
            # Reinstanciar modelo para evitar grafos corruptos si es reintento
            if use_seg_cfg and final_model_path.endswith(".yaml"):
                model = YOLO(final_model_path, task="segment")
            else:
                model = YOLO(final_model_path)
            try:
                model.add_callback("on_train_epoch_start", on_train_epoch_start)
                model.add_callback("on_fit_epoch_end", cb)
            except Exception:
                pass

            results = model.train(**train_kwargs)
            log_q.put(f"TRAIN_DONE:{results.save_dir}")
            return results.save_dir
            
        except Exception as e:
            e_str = str(e).lower()
            amp_related = any(token in e_str for token in ("amp", "float16", "half", "nan", "cublas", "cudnn"))
            if train_kwargs.get("amp") and amp_related and not amp_retry_used:
                log_q.put(f"WARN: fallo con AMP ({e}). Reintentando automaticamente con amp=False.")
                train_kwargs["amp"] = False
                amp_retry_used = True
                time.sleep(1)
                continue

            if "out of memory" in e_str or "cuda error" in e_str or "alloc" in e_str:
                log_q.put(f"âš ï¸ OOM DETECTADO: {e}")
                
                # Politica de reducciÃ³n
                current_batch = train_kwargs.get("batch", 8)
                
                # Si es AutoBatch (-1), primero probamos un valor fijo seguro
                if current_batch == -1:
                    new_batch = 4
                elif isinstance(current_batch, float):
                    # Si es float (0.7), bajamos a algo fijo
                    new_batch = 2
                else:
                    new_batch = max(1, int(current_batch) // 2)
                
                if new_batch < 1 or (current_batch != -1 and not isinstance(current_batch, float) and new_batch >= int(current_batch)):
                    # Ya no podemos bajar mÃ¡s
                    log_q.put("ERROR CRÃTICO: No se puede reducir mÃ¡s el batch. OOM persiste.")
                    return None
                
                log_q.put(f"â™»ï¸ RECUPERANDO: Reduciendo Batch de {current_batch} -> {new_batch}. Reiniciando...")
                train_kwargs["batch"] = new_batch
                train_kwargs["workers"] = 0 # Force 0 workers on retry
                
                # Espera breve
                time.sleep(2)
                continue
            else:
                # Error no relacionado con memoria
                log_q.put(f"ERROR EN ENTRENAMIENTO: {e}")
                return None


def train_ultralytics_model(
    data_yaml: str,
    imgsz: "int | list[int]",
    epochs: int,
    device: str,
    model_entry: dict[str, Any],
    batch: int | float | str,
    workers: int,
    log_q: queue.Queue,
    run_dir: str | None = None,
    mask_ratio: int = 2,
    overlap_mask: bool = False,
    aug_preset: str = "Industrial",
    early_stopping: bool = False,
    patience: int = 10,
    rect: bool = False,
):
    from ultralytics import YOLO

    requested_imgsz = _coerce_train_imgsz_for_mode(imgsz, rect=bool(rect))
    ultralytics_imgsz, fixed_rect_shape = _resolve_ultralytics_train_imgsz(requested_imgsz, rect=bool(rect))

    task = _normalize_task_name(model_entry.get("task"))
    if task not in SUPPORTED_TRAIN_TASKS:
        log_q.put(f"ERROR: task no soportada para entrenamiento: {task}")
        return None

    model_path = str(model_entry.get("entrypoint_path") or "").strip()
    if not model_path or not os.path.isfile(model_path):
        log_q.put("ERROR: el archivo principal del modelo no existe.")
        return None

    model_kind = str(model_entry.get("entrypoint_type") or Path(model_path).suffix.lower().lstrip("."))
    pretrained_path = str(model_entry.get("pretrained_path") or "").strip()
    if model_kind == "yaml" and not pretrained_path:
        log_q.put("ERROR: modelo YAML incompleto. Falta asociar pesos pretrained (.pt).")
        return None
    if pretrained_path and not os.path.isfile(pretrained_path):
        log_q.put("ERROR: pretrained .pt asociado no existe en disco.")
        return None

    try:
        if str(batch) == "-1":
            batch = -1
        elif isinstance(batch, str) and "." in batch:
            batch = float(batch)
        else:
            batch = int(batch)
            if batch != -1:
                batch = max(1, batch)
    except Exception:
        batch = 8

    try:
        workers = int(workers)
    except Exception:
        workers = 0
    workers = max(0, workers)
    device, workers, use_cuda = _prepare_torch_runtime(device, workers, log_q)
    batch, workers = _apply_windows_safe_train_overrides(
        imgsz=requested_imgsz,
        batch=batch,
        workers=workers,
        model_entry=model_entry,
        log_q=log_q,
    )
    if use_cuda:
        _patch_ultralytics_amp_check(log_q)
    else:
        log_q.put("Entrenamiento sin CUDA: el rendimiento sera significativamente menor.")

    model_name = str(model_entry.get("display_name") or Path(model_path).name)
    log_q.put(f"Modelo: {model_name} | task={task} | archivo={model_path}")

    try:
        model = YOLO(model_path, task=task)
    except Exception as e:
        log_q.put(f"ERROR critico cargando modelo: {e}")
        log_q.put("Revisa que el archivo sea un modelo Ultralytics valido (.pt/.yaml).")
        return None
    actual_task = _read_loaded_model_task(model)
    if actual_task not in {"unknown", task}:
        log_q.put(
            f"ERROR: el checkpoint '{Path(model_path).name}' reporta task={actual_task}, no {task}. "
            "Se aborta el entrenamiento para evitar generar un modelo incorrecto."
        )
        return None

    time_state = {"epoch_start": 0.0, "epoch_times": []}

    def on_train_epoch_start(_trainer):
        time_state["epoch_start"] = time.time()

    def cb(trainer):
        loss_val = None
        for attr in ("label_loss", "loss"):
            if hasattr(trainer, attr):
                try:
                    maybe = getattr(trainer, attr)
                    loss_val = maybe.item() if hasattr(maybe, "item") else float(maybe)
                    break
                except Exception:
                    pass

        ep = getattr(trainer, "epoch", 0)
        tot_ep = getattr(trainer, "epochs", 0)
        loss_txt = f"{loss_val:.5f}" if isinstance(loss_val, (int, float)) else "..."
        log_q.put(f"epoch {ep + 1}/{tot_ep} | loss={loss_txt}")

        if hasattr(trainer, "save_dir"):
            log_q.put(f"EPOCH_BUMP:{trainer.save_dir}")

        if time_state["epoch_start"] > 0:
            elapsed = time.time() - time_state["epoch_start"]
            time_state["epoch_times"].append(elapsed)
            if len(time_state["epoch_times"]) > 15:
                time_state["epoch_times"].pop(0)
            times = time_state["epoch_times"]
            if times:
                avg_time = sum(times) / len(times)
                epochs_remaining = tot_ep - (ep + 1)
                eta_seconds = avg_time * max(0, epochs_remaining)
                target_timestamp = time.time() + eta_seconds
                log_q.put(f"ETA_UPDATE:{avg_time:.2f}:{target_timestamp}:{epochs_remaining}")

    train_kwargs: dict[str, Any] = dict(
        data=data_yaml,
        imgsz=ultralytics_imgsz,
        rect=bool(rect),
        epochs=epochs,
        device=device,
        val=True,
        workers=workers,
        batch=batch,
        cache=False,
        amp=bool(use_cuda),
        deterministic=False,
        pretrained=True if model_kind == "pt" else pretrained_path,
        mosaic=1.0,
        close_mosaic=15,
        copy_paste=0.3,
        degrees=2.5,
        translate=0.05,
        scale=0.5,
        shear=1.0,
        fliplr=0.5,
        flipud=0.0,
        box=7.5,
        cls=0.5,
        dfl=1.0,
    )

    if task == "segment":
        train_kwargs["mask_ratio"] = int(mask_ratio)
        train_kwargs["overlap_mask"] = bool(overlap_mask)

    if early_stopping:
        train_kwargs["patience"] = int(patience)
        log_q.put(f"Early stopping: ON (patience={int(patience)})")
    else:
        train_kwargs["patience"] = 0
        log_q.put("Early stopping: OFF")

    if aug_preset == "Industrial":
        train_kwargs.update({"mosaic": 0.0, "copy_paste": 0.0, "scale": 0.15, "shear": 0.0})
        log_q.put("Modo Industrial activado.")

    if run_dir:
        run_path = Path(run_dir)
        if not run_path.name:
            run_path = run_path / time.strftime("run_%Y%m%d_%H%M%S")
        run_path.parent.mkdir(parents=True, exist_ok=True)
        train_kwargs["project"] = str(run_path.parent)
        train_kwargs["name"] = run_path.name

    amp_retry_used = False
    if fixed_rect_shape:
        _patch_ultralytics_fixed_train_rect_support(log_q)
        log_q.put(
            f"Entrenamiento rectangular fijo activo: {_format_train_imgsz(fixed_rect_shape)} "
            f"(lado largo Ultralytics={ultralytics_imgsz})."
        )
    while True:
        gc.collect()
        if use_cuda:
            try:
                import torch
                torch.cuda.empty_cache()
                log_q.put(
                    f"Intentando train | task={task} | batch={train_kwargs['batch']} | workers={train_kwargs['workers']} | amp={train_kwargs.get('amp')}"
                )
            except Exception:
                pass

        try:
            model = YOLO(model_path, task=task)
            try:
                model.add_callback("on_train_epoch_start", on_train_epoch_start)
                model.add_callback("on_fit_epoch_end", cb)
            except Exception:
                pass

            if fixed_rect_shape:
                _set_ultra_fixed_train_rect_shape(fixed_rect_shape)
            try:
                results = model.train(**train_kwargs)
            finally:
                if fixed_rect_shape:
                    _set_ultra_fixed_train_rect_shape(None)
            log_q.put(f"TRAIN_DONE:{results.save_dir}")
            return results.save_dir

        except Exception as e:
            e_str = str(e).lower()
            amp_related = any(token in e_str for token in ("amp", "float16", "half", "nan", "cublas", "cudnn"))
            if train_kwargs.get("amp") and amp_related and not amp_retry_used:
                log_q.put(f"WARN: fallo con AMP ({e}). Reintentando con amp=False.")
                train_kwargs["amp"] = False
                amp_retry_used = True
                time.sleep(1)
                continue

            if "out of memory" in e_str or "cuda error" in e_str or "alloc" in e_str:
                log_q.put(f"OOM detectado: {e}")
                current_batch = train_kwargs.get("batch", 8)
                if current_batch == -1:
                    new_batch = 4
                elif isinstance(current_batch, float):
                    new_batch = 2
                else:
                    new_batch = max(1, int(current_batch) // 2)
                if new_batch < 1 or (current_batch != -1 and not isinstance(current_batch, float) and new_batch >= int(current_batch)):
                    log_q.put("ERROR: OOM persiste y no se puede reducir mas el batch.")
                    return None
                log_q.put(f"Reintento por OOM: batch {current_batch} -> {new_batch}")
                train_kwargs["batch"] = new_batch
                train_kwargs["workers"] = 0
                time.sleep(2)
                continue

            log_q.put(f"ERROR EN ENTRENAMIENTO: {e}")
            return None


def export_trt(ckpt: str, imgsz: "int | list[int]", device: str, half: bool, dynamic: bool, log_q: queue.Queue):
    log_q.put(
        f"Exportando a TensorRT (FP16={half}, dynamic={dynamic}, imgsz={imgsz}, device={device})..."
    )
    # Representar imgsz como literal Python para el subprocess
    if isinstance(imgsz, (list, tuple)):
        imgsz_repr = repr(list(imgsz))
    else:
        imgsz_repr = repr(int(imgsz))
    # Ultralytics no siempre expone __main__; usar -c para mÃ¡xima compatibilidad.
    script = (
        "from ultralytics import YOLO\n"
        f"ckpt = r'''{ckpt}'''\n"
        f"imgsz = {imgsz_repr}\n"
        f"device = r'''{device}'''\n"
        f"half = {bool(half)}\n"
        f"dynamic = {bool(dynamic)}\n"
        "print(f'Exportando a TensorRT (FP16={half}, dynamic={dynamic}, imgsz={imgsz}, device={device})...', flush=True)\n"
        "model = YOLO(ckpt)\n"
        "task = getattr(model, 'task', None) or 'detect'\n"
        "if task not in ('segment', 'detect'):\n"
        "    task = 'detect'\n"
        "print(f'Task inferido para export: {task}', flush=True)\n"
        "res = model.export(format='engine', imgsz=imgsz, half=half, dynamic=dynamic, device=device)\n"
        "print(f'EXPORT_RESULT:{res}', flush=True)\n"
    )
    cmd = [sys.executable, "-u", "-c", script]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    export_path = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        if proc.stdout:
            for line in proc.stdout:
                text = line.rstrip()
                if text:
                    log_q.put(text)
                    print(text, flush=True)
                    match = re.search(r"([A-Za-z]:\\\\[^\\s]+\\.engine)", text)
                    if match:
                        export_path = match.group(1)
        rc = proc.wait()
        if rc != 0:
            log_q.put(f"EXPORT_ERROR: proceso termino con codigo {rc}")
            return
    except Exception as exc:
        log_q.put(f"EXPORT_ERROR:{exc}")
        return

    if not export_path:
        try:
            candidate = Path(ckpt).with_suffix(".engine")
            if candidate.exists():
                export_path = str(candidate)
        except Exception:
            export_path = None

    log_q.put(f"EXPORT_DONE:{export_path or ''}")


# ====== UI (Tkinter) ======

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Entrenador YOLOv8-Seg • Tkinter (v0.2)")
        self.geometry("1140x790")
        self.log_q = queue.Queue()
        self._eta_target_time = 0.0
        self._epochs_remaining = 0
        self._train_thread: threading.Thread | None = None
        self._training_in_progress = False
        self._train_had_success = False
        self._current_planned_run_dir = ""
        self._last_completed_run_dir = ""
        self._export_thread: threading.Thread | None = None
        self._export_in_progress = False
        self._json_label_counts: dict[str, int] = {}
        self._dataset_label_stats: dict[str, Any] = {}
        self._current_train_context: dict[str, Any] = {}
        self._arena_state: dict[str, Any] = {}
        self._arena_running = False
        self._arena_stop_requested = False
        self._arena_queue: list[dict[str, Any]] = []
        self._arena_active_pair_id = ""
        self._arena_active_pair_index = -1
        self._arena_active_phase = ""
        self._arena_proc: subprocess.Popen | None = None
        self._arena_proc_kind = ""
        self._arena_proc_pid = 0
        self._arena_proc_started_at = 0.0
        self._arena_last_progress_ts = 0.0
        self._arena_train_done_seen = False
        self._arena_export_done_seen = False
        self._arena_export_error_seen = False
        self._arena_export_error_msg = ""
        self._arena_proc_pair_id = ""
        self._arena_session_root = ""
        self._arena_session_id = ""
        self._arena_session_start = ""
        self._arena_summary_rows: list[dict[str, Any]] = []
        self._arena_metrics_cache: dict[str, dict[str, Any]] = {}

        self.project_root = Path(__file__).resolve().parent.parent
        self.config_root = self.project_root / "config"
        self.default_models_root = self.project_root / "models" / "YoloPresets"
        self.catalog_path = self.config_root / "trainer_model_catalog.json"
        self.catalog_lock_path = self.config_root / "trainer_model_catalog.lock"
        self.storage_override_path = self.config_root / "trainer_storage_override.json"
        self.ui_state_path = self.config_root / "trainer_ui_state.json"
        self.arena_state_path = self.config_root / "trainer_arena_state.json"
        self.catalog_data: dict[str, Any] = {"schema_version": CATALOG_SCHEMA_VERSION, "models": [], "weights": []}
        self.catalog_by_id: dict[str, dict[str, Any]] = {}
        self.weight_by_id: dict[str, dict[str, Any]] = {}
        self.model_view_to_id: dict[str, str] = {}
        self.weight_view_to_id: dict[str, str] = {}

        # Inicializa tooltips (si el módulo está disponible). No debe romper el trainer si falla.
        try:
            tooltips_path = self.config_root / "tooltips.json"
            init_tooltips(tooltips_path)
        except Exception:
            pass

        self._configure_styles()
        self._make_widgets()
        if not PLOTS_AVAILABLE:
            self._log(
                "WARN: graficas desactivadas por dependencias no disponibles. "
                f"Detalle: {PLOT_IMPORT_ERROR}"
            )
        self._load_or_migrate_catalog()
        self._refresh_model_selector()
        self._load_ui_state()
        self._sync_task_controls()
        self.after(100, self._drain_logs)
        self.after(1000, self._update_countdown)
        self._arena_try_resume_session()

    def _update_countdown(self):
        if hasattr(self, "var_eta"):
            if self._epochs_remaining > 0 and self._eta_target_time > 0:
                rem = self._eta_target_time - time.time()
                if rem > 0:
                    def format_time(s):
                        if s < 60: return f"{int(s)}s"
                        m, s = divmod(int(s), 60)
                        if m < 60: return f"{m}m {int(s)}s"
                        h, m = divmod(m, 60)
                        return f"{h}h {m}m"
                    self.var_eta.set(f"ETA: {format_time(rem)} (Rem: {self._epochs_remaining})")
                else:
                    self.var_eta.set(f"ETA: < 1s (Rem: {self._epochs_remaining})")
            elif self._epochs_remaining == 0 and self._eta_target_time > 0:
                self.var_eta.set("Completado")
        self.after(1000, self._update_countdown)

    def _configure_styles(self):
        try:
            style = ttk.Style(self)
            style.configure("TrainCTA.TButton", padding=(18, 10), font=("Segoe UI", 10, "bold"))
        except Exception:
            pass

    def _grid_label_with_tip(
        self,
        parent: tk.Misc,
        *,
        text: str,
        key: str,
        row: int,
        column: int,
        sticky: str = "w",
        padx: int | tuple[int, int] = 6,
        pady: int | tuple[int, int] = 2,
        label_style: str | None = None,
    ) -> ttk.Frame:
        """Crea un 'label + icono de info' en una celda grid sin romper el layout existente."""
        frm = ttk.Frame(parent)
        frm.grid(row=row, column=column, sticky=sticky, padx=padx, pady=pady)
        lbl_kwargs = {"text": text}
        if label_style:
            lbl_kwargs["style"] = label_style
        ttk.Label(frm, **lbl_kwargs).pack(side="left")
        if InfoIcon is not None and key:
            try:
                InfoIcon(frm, key=key).pack(side="left", padx=(6, 0))
            except Exception:
                pass
        return frm

    def _pack_label_with_tip(self, parent: tk.Misc, *, text: str, key: str) -> ttk.Frame:
        """Label + InfoIcon (pack). Crea el widget dentro del frame para evitar problemas de geometrÃ­a."""
        frm = ttk.Frame(parent)
        ttk.Label(frm, text=text).pack(side="left")
        if InfoIcon is not None and key:
            try:
                InfoIcon(frm, key=key).pack(side="left", padx=(6, 0))
            except Exception:
                pass
        return frm

    def _pack_button_with_tip(self, parent: tk.Misc, *, text: str, command, key: str) -> ttk.Frame:
        """Button + InfoIcon (pack)."""
        frm = ttk.Frame(parent)
        ttk.Button(frm, text=text, command=command).pack(side="left")
        if InfoIcon is not None and key:
            try:
                InfoIcon(frm, key=key).pack(side="left", padx=(6, 0))
            except Exception:
                pass
        return frm

    def _pack_check_with_tip(self, parent: tk.Misc, *, text: str, variable: tk.Variable, key: str) -> ttk.Frame:
        """Checkbutton + InfoIcon (pack)."""
        frm = ttk.Frame(parent)
        ttk.Checkbutton(frm, text=text, variable=variable).pack(side="left")
        if InfoIcon is not None and key:
            try:
                InfoIcon(frm, key=key).pack(side="left", padx=(6, 0))
            except Exception:
                pass
        return frm

    def _path_to_catalog_value(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.project_root.resolve())).replace("\\", "/")
        except Exception:
            return str(path.resolve())

    def _catalog_value_to_path(self, value: str | None) -> Path:
        if not value:
            return Path("")
        p = Path(str(value))
        if p.is_absolute():
            return p
        return self.project_root / p

    def _resolve_yaml_entrypoint_for_weight(
        self,
        model_entry: dict[str, Any],
        weight_entry: dict[str, Any],
    ) -> tuple[Path, str]:
        current_rel = str(model_entry.get("entrypoint_relpath") or "").strip()
        current = self._catalog_value_to_path(current_rel)
        size = _normalize_size_label(str(weight_entry.get("size_label") or ""))
        if not size:
            return current, ""

        current_size = _infer_size_label_from_text(current.stem)
        if current.is_file() and current_size == size:
            return current, ""

        arch_key = self._model_architecture_key(model_entry)
        search_roots: list[Path] = []
        if current_rel:
            search_roots.append(current.parent)
        models_root = self._get_models_root()
        if models_root not in search_roots:
            search_roots.append(models_root)

        matches: list[Path] = []
        seen: set[str] = set()
        for root in search_roots:
            if not root or not root.exists():
                continue
            for cand in root.glob("*.yaml"):
                if not _is_segment_yaml_path(cand):
                    continue
                if _infer_architecture_name_from_stem(cand.stem) != arch_key:
                    continue
                if _infer_size_label_from_text(cand.stem) != size:
                    continue
                key = str(cand.resolve()).replace("\\", "/").lower()
                if key in seen:
                    continue
                seen.add(key)
                matches.append(cand)

        if matches:
            matches.sort(key=lambda p: (len(p.name), p.name.lower()))
            chosen = matches[0]
            if current.is_file() and chosen.resolve() != current.resolve():
                return chosen, f"INFO: YAML ajustado al peso {size.upper()}: {current.name} -> {chosen.name}"
            return chosen, ""

        if current_size and current_size != size:
            return current, (
                f"WARN: no se encontró YAML específico {size.upper()} para {arch_key}. "
                f"Se usará {current.name}."
            )
        return current, ""

    def _load_storage_override(self) -> Path | None:
        payload = _safe_read_json(self.storage_override_path, {})
        root = str(payload.get("models_root") or "").strip()
        if not root:
            return None
        p = Path(root)
        return p if p.exists() else None

    def _save_storage_override(self, root: Path | None) -> None:
        payload = {"models_root": str(root.resolve()) if root else ""}
        _safe_write_json(self.storage_override_path, payload)

    def _get_models_root(self) -> Path:
        override_root = self._load_storage_override()
        if override_root is not None:
            return override_root
        return self.default_models_root

    def _ensure_models_root_writable(self) -> Path | None:
        root = self._get_models_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / ".write_test.tmp"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return root
        except Exception:
            messagebox.showwarning(
                "Permisos",
                "No se puede escribir en la carpeta de modelos actual.\n\nSelecciona una carpeta alternativa para guardar modelos.",
            )
            chosen = filedialog.askdirectory()
            if not chosen:
                return None
            alt = Path(chosen)
            try:
                alt.mkdir(parents=True, exist_ok=True)
                self._save_storage_override(alt)
                return alt
            except Exception as exc:
                messagebox.showerror("Permisos", f"No se pudo usar la carpeta elegida.\nDetalle: {exc}")
                return None

    def _acquire_catalog_lock(self, timeout_sec: float = 8.0) -> int:
        start = time.time()
        while True:
            try:
                return os.open(str(self.catalog_lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            except FileExistsError:
                if (time.time() - start) > timeout_sec:
                    raise TimeoutError("No se pudo adquirir lock del catalogo de modelos.")
                time.sleep(0.1)

    def _release_catalog_lock(self, fd: int) -> None:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            self.catalog_lock_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _write_catalog(self) -> None:
        self.config_root.mkdir(parents=True, exist_ok=True)
        try:
            fd = self._acquire_catalog_lock()
        except Exception as exc:
            messagebox.showerror("Catálogo", f"No se pudo bloquear el catálogo para guardar.\nDetalle: {exc}")
            return
        try:
            _safe_write_json(self.catalog_path, self.catalog_data)
        finally:
            self._release_catalog_lock(fd)

    def _infer_model_defaults(self, path: Path) -> dict[str, Any]:
        version_label, size_label = _infer_version_and_size_from_stem(path.stem)
        entrypoint_type = path.suffix.lower().lstrip(".")
        entrypoint_rel = self._path_to_catalog_value(path) if entrypoint_type == "yaml" else ""
        arch_name = _infer_architecture_name_from_stem(path.stem)
        status = "incomplete"
        if entrypoint_type == "pt" and _normalize_size_label(size_label):
            status = "active"
        return {
            "id": uuid.uuid4().hex,
            "display_name": arch_name,
            "task": "segment",
            "version_label": version_label,
            "entrypoint_type": entrypoint_type if entrypoint_type in {"yaml", "pt"} else "pt",
            "entrypoint_relpath": entrypoint_rel,
            "status": status,
            "default_size": _normalize_size_label(size_label),
            "last_used_at": "",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }

    def _normalize_catalog_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        e = dict(entry)
        e["id"] = str(e.get("id") or uuid.uuid4().hex)
        e["display_name"] = str(e.get("display_name") or "Modelo")
        e["task"] = "segment"
        e["version_label"] = str(e.get("version_label") or "")
        e["entrypoint_type"] = str(e.get("entrypoint_type") or "pt").lower()
        if e["entrypoint_type"] not in {"yaml", "pt"}:
            e["entrypoint_type"] = "pt"
        e["entrypoint_relpath"] = str(e.get("entrypoint_relpath") or "")
        e["status"] = str(e.get("status") or "incomplete")
        if e["status"] not in {"active", "incomplete"}:
            e["status"] = "incomplete"
        e["default_size"] = _normalize_size_label(str(e.get("default_size") or ""))
        e["last_used_at"] = str(e.get("last_used_at") or "")
        e["created_at"] = str(e.get("created_at") or _now_iso())
        e["updated_at"] = str(e.get("updated_at") or _now_iso())
        return e

    def _normalize_weight_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        e = dict(entry)
        e["id"] = str(e.get("id") or uuid.uuid4().hex)
        e["model_id"] = str(e.get("model_id") or "")
        e["size_label"] = _normalize_size_label(str(e.get("size_label") or ""))
        e["weight_relpath"] = str(e.get("weight_relpath") or "")
        e["created_at"] = str(e.get("created_at") or _now_iso())
        e["updated_at"] = str(e.get("updated_at") or _now_iso())
        return e

    def _build_weight_entry(self, model_id: str, size_label: str, relpath: str) -> dict[str, Any]:
        return self._normalize_weight_entry(
            {
                "id": uuid.uuid4().hex,
                "model_id": model_id,
                "size_label": size_label,
                "weight_relpath": relpath,
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
        )

    def _model_architecture_key(self, entry: dict[str, Any]) -> str:
        rel = str(entry.get("entrypoint_relpath") or "")
        stem_from_path = Path(rel).stem if rel else ""
        raw_name = stem_from_path or str(entry.get("display_name") or "")
        return _infer_architecture_name_from_stem(raw_name)

    def _model_preference_score(self, entry: dict[str, Any]) -> tuple[int, int, str]:
        entry_type = str(entry.get("entrypoint_type") or "")
        status = str(entry.get("status") or "")
        yaml_score = 1 if entry_type == "yaml" else 0
        active_score = 1 if status == "active" else 0
        freshness = str(entry.get("updated_at") or entry.get("last_used_at") or "")
        return (yaml_score, active_score, freshness)

    def _find_model_by_architecture(self, arch_name: str, models: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        key = _infer_architecture_name_from_stem(arch_name)
        source = models if models is not None else self._catalog_models()
        candidates = [m for m in source if self._model_architecture_key(m) == key]
        if not candidates:
            return None
        candidates.sort(key=self._model_preference_score, reverse=True)
        return candidates[0]

    def _merge_catalog_models_by_architecture(
        self,
        models: list[dict[str, Any]],
        weights: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        changed = False
        groups: dict[str, list[dict[str, Any]]] = {}
        for m in models:
            groups.setdefault(self._model_architecture_key(m), []).append(m)

        keep_models: list[dict[str, Any]] = []
        id_remap: dict[str, str] = {}
        for arch, group in groups.items():
            group.sort(key=self._model_preference_score, reverse=True)
            keeper = group[0]
            current_name = str(keeper.get("display_name") or "").strip()
            if arch.startswith("yolo") and current_name.lower() != arch:
                keeper["display_name"] = arch
                keeper["updated_at"] = _now_iso()
                changed = True
            keep_models.append(keeper)
            for extra in group[1:]:
                id_remap[str(extra.get("id"))] = str(keeper.get("id"))
                changed = True

        if not id_remap:
            return keep_models, weights, changed

        merged_weights_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for w in weights:
            ww = dict(w)
            old_mid = str(ww.get("model_id") or "")
            if old_mid in id_remap:
                ww["model_id"] = id_remap[old_mid]
                ww["updated_at"] = _now_iso()
                changed = True
            key = (str(ww.get("model_id") or ""), str(ww.get("size_label") or ""))
            if key in merged_weights_by_key:
                prev = merged_weights_by_key[key]
                prev_ts = str(prev.get("updated_at") or "")
                cur_ts = str(ww.get("updated_at") or "")
                if cur_ts > prev_ts:
                    merged_weights_by_key[key] = ww
                changed = True
            else:
                merged_weights_by_key[key] = ww

        return keep_models, list(merged_weights_by_key.values()), changed

    def _catalog_models(self) -> list[dict[str, Any]]:
        models = self.catalog_data.get("models", [])
        if not isinstance(models, list):
            return []
        return [self._normalize_catalog_entry(m) for m in models if isinstance(m, dict)]

    def _catalog_weights(self) -> list[dict[str, Any]]:
        weights = self.catalog_data.get("weights", [])
        if not isinstance(weights, list):
            return []
        return [self._normalize_weight_entry(w) for w in weights if isinstance(w, dict)]

    def _prune_catalog_to_segment_assets(self) -> bool:
        changed = False
        models = self._catalog_models()
        weights = self._catalog_weights()
        model_by_id = {str(m.get("id")): m for m in models}

        kept_weights: list[dict[str, Any]] = []
        weights_by_model: dict[str, list[dict[str, Any]]] = {}
        for weight in weights:
            model_id = str(weight.get("model_id") or "")
            model = model_by_id.get(model_id)
            if model is None:
                changed = True
                continue
            weight_path = self._catalog_value_to_path(str(weight.get("weight_relpath") or ""))
            if not weight_path.exists():
                changed = True
                continue
            if not _is_catalog_weight_allowed_for_model(model, weight_path):
                changed = True
                continue
            kept_weights.append(weight)
            weights_by_model.setdefault(model_id, []).append(weight)

        kept_models: list[dict[str, Any]] = []
        valid_model_ids: set[str] = set()
        for model in models:
            model_id = str(model.get("id") or "")
            model_weights = weights_by_model.get(model_id, [])
            if not _is_model_entry_allowed_after_cleanup(model, model_weights):
                changed = True
                continue
            kept_models.append(model)
            valid_model_ids.add(model_id)

        filtered_weights = [w for w in kept_weights if str(w.get("model_id") or "") in valid_model_ids]
        if len(filtered_weights) != len(kept_weights):
            changed = True

        if changed:
            self.catalog_data["models"] = kept_models
            self.catalog_data["weights"] = filtered_weights
            self.catalog_by_id = {str(e.get("id")): e for e in kept_models}
            self.weight_by_id = {str(e.get("id")): e for e in filtered_weights}
        return changed

    def _load_or_migrate_catalog(self) -> None:
        payload = _safe_read_json(self.catalog_path, {"schema_version": 1, "models": []})
        changed = False
        schema = 1
        try:
            schema = int(payload.get("schema_version") or 1)
        except Exception:
            schema = 1

        if schema >= CATALOG_SCHEMA_VERSION:
            models = payload.get("models")
            weights = payload.get("weights")
            if not isinstance(models, list):
                models = []
            if not isinstance(weights, list):
                weights = []
            self.catalog_data = {
                "schema_version": CATALOG_SCHEMA_VERSION,
                "models": [self._normalize_catalog_entry(x) for x in models if isinstance(x, dict)],
                "weights": [self._normalize_weight_entry(x) for x in weights if isinstance(x, dict)],
            }
        else:
            old_models = payload.get("models")
            if not isinstance(old_models, list):
                old_models = []
            models_v2: list[dict[str, Any]] = []
            weights_v2: list[dict[str, Any]] = []
            for raw in old_models:
                if not isinstance(raw, dict):
                    continue
                old_entry = dict(raw)
                old_entrypoint = str(old_entry.get("entrypoint_relpath") or "")
                old_type = str(old_entry.get("entrypoint_type") or Path(old_entrypoint).suffix.lower().lstrip(".") or "pt").lower()
                model_id = uuid.uuid4().hex
                arch_seed = Path(old_entrypoint).stem or str(old_entry.get("display_name") or "")
                size_hint = _normalize_size_label(str(old_entry.get("size_label") or "")) or _infer_size_label_from_text(Path(old_entrypoint).stem)
                model_entry = self._normalize_catalog_entry(
                    {
                        "id": model_id,
                        "display_name": _infer_architecture_name_from_stem(arch_seed),
                        "task": "segment",
                        "version_label": str(old_entry.get("version_label") or _infer_version_and_size_from_stem(str(old_entry.get("display_name") or ""))[0]),
                        "entrypoint_type": "yaml" if old_type == "yaml" else "pt",
                        "entrypoint_relpath": old_entrypoint if old_type == "yaml" else "",
                        "status": "incomplete",
                        "default_size": size_hint,
                        "last_used_at": str(old_entry.get("last_used_at") or ""),
                        "created_at": str(old_entry.get("created_at") or _now_iso()),
                        "updated_at": str(old_entry.get("updated_at") or _now_iso()),
                    }
                )

                if old_type == "yaml":
                    pre = str(old_entry.get("pretrained_relpath") or "")
                    if pre:
                        sz = _normalize_size_label(size_hint) or _infer_size_label_from_text(Path(pre).stem)
                        if sz:
                            weights_v2.append(self._build_weight_entry(model_id, sz, pre))
                            model_entry["status"] = "active"
                            model_entry["default_size"] = sz
                else:
                    if old_entrypoint:
                        sz = _normalize_size_label(size_hint) or _infer_size_label_from_text(Path(old_entrypoint).stem)
                        if sz:
                            weights_v2.append(self._build_weight_entry(model_id, sz, old_entrypoint))
                            model_entry["status"] = "active"
                            model_entry["default_size"] = sz
                models_v2.append(model_entry)

            self.catalog_data = {"schema_version": CATALOG_SCHEMA_VERSION, "models": models_v2, "weights": weights_v2}
            changed = True

        self.catalog_by_id = {str(e.get("id")): e for e in self.catalog_data.get("models", [])}
        self.weight_by_id = {str(e.get("id")): e for e in self.catalog_data.get("weights", [])}
        if self._prune_catalog_to_segment_assets():
            changed = True
        if self._refresh_catalog_from_disk():
            changed = True
        if changed or not self.catalog_path.exists():
            self._write_catalog()

    def _refresh_catalog_from_disk(self) -> bool:
        changed = False
        models = self.catalog_data.get("models", [])
        if not isinstance(models, list):
            models = []
        weights = self.catalog_data.get("weights", [])
        if not isinstance(weights, list):
            weights = []

        cleaned: list[dict[str, Any]] = []
        valid_model_ids: set[str] = set()
        tracked_yaml_paths: set[str] = set()
        for raw in models:
            entry = self._normalize_catalog_entry(raw)
            if entry.get("entrypoint_type") == "yaml":
                entry_path = self._catalog_value_to_path(entry.get("entrypoint_relpath"))
                if not entry_path.exists():
                    changed = True
                    continue
                if not _is_segment_yaml_path(entry_path):
                    changed = True
                    continue
                tracked_yaml_paths.add(str(entry.get("entrypoint_relpath")).replace("\\", "/").lower())
            cleaned.append(entry)
            valid_model_ids.add(str(entry.get("id")))

        cleaned_weights_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        tracked_weight_paths: set[str] = set()
        current_models_by_id = {str(m.get("id")): m for m in cleaned}
        for raw in weights:
            w = self._normalize_weight_entry(raw)
            model_id = str(w.get("model_id") or "")
            if model_id not in valid_model_ids:
                changed = True
                continue
            size = str(w.get("size_label") or "")
            if size not in SIZE_CANONICAL:
                changed = True
                continue
            weight_path = self._catalog_value_to_path(str(w.get("weight_relpath") or ""))
            if not weight_path.exists():
                changed = True
                continue
            model_entry = current_models_by_id.get(model_id)
            if model_entry is None or not _is_catalog_weight_allowed_for_model(model_entry, weight_path):
                changed = True
                continue
            cleaned_weights_by_key[(model_id, size)] = w
            tracked_weight_paths.add(str(w.get("weight_relpath") or "").replace("\\", "/").lower())
        if len(cleaned_weights_by_key) != len(weights):
            changed = True
        cleaned_weights = list(cleaned_weights_by_key.values())

        models_root = self._get_models_root()
        try:
            models_root.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

        def _find_cleaned_by_arch(arch_name: str) -> dict[str, Any] | None:
            key = _infer_architecture_name_from_stem(arch_name)
            candidates = [m for m in cleaned if self._model_architecture_key(m) == key]
            if not candidates:
                return None
            candidates.sort(key=self._model_preference_score, reverse=True)
            return candidates[0]

        allowed_ext = {".pt", ".yaml"}
        for p in sorted(models_root.glob("*")):
            if not p.is_file() or p.suffix.lower() not in allowed_ext:
                continue
            rel = self._path_to_catalog_value(p).replace("\\", "/").lower()
            if p.suffix.lower() == ".yaml":
                if not _is_segment_yaml_path(p):
                    continue
                if rel in tracked_yaml_paths:
                    continue
                arch_name = _infer_architecture_name_from_stem(p.stem)
                model_rel = self._path_to_catalog_value(p)
                m = _find_cleaned_by_arch(arch_name)
                if m is None:
                    m = self._normalize_catalog_entry(self._infer_model_defaults(p))
                    m["display_name"] = arch_name
                    cleaned.append(m)
                    valid_model_ids.add(str(m.get("id")))
                else:
                    if str(m.get("entrypoint_type")) != "yaml" or str(m.get("entrypoint_relpath") or "") != model_rel:
                        m["entrypoint_type"] = "yaml"
                        m["entrypoint_relpath"] = model_rel
                        m["updated_at"] = _now_iso()
                        changed = True
                tracked_yaml_paths.add(rel)
                for cand_name in (f"{p.stem.replace('-seg', '')}.pt", f"{p.stem}.pt"):
                    cand = p.with_name(cand_name)
                    if not cand.exists():
                        continue
                    cand_rel = self._path_to_catalog_value(cand).replace("\\", "/").lower()
                    if cand_rel in tracked_weight_paths:
                        continue
                    if not _is_catalog_weight_allowed_for_model(m, cand):
                        continue
                    sz = _infer_size_label_from_text(cand.stem) or _normalize_size_label(str(m.get("default_size") or ""))
                    if sz:
                        if not any(
                            str(w.get("model_id")) == str(m.get("id")) and str(w.get("size_label")) == sz
                            for w in cleaned_weights
                        ):
                            cleaned_weights.append(self._build_weight_entry(str(m.get("id")), sz, self._path_to_catalog_value(cand)))
                            changed = True
                        tracked_weight_paths.add(cand_rel)
                    break
                changed = True
                continue
            # .pt sin registrar como peso -> asociar a arquitectura existente o crear arquitectura única
            if rel in tracked_weight_paths:
                continue
            arch_name = _infer_architecture_name_from_stem(p.stem)
            m = _find_cleaned_by_arch(arch_name)
            if m is None:
                if _read_weight_task_hint(p) != "segment":
                    continue
            elif not _is_catalog_weight_allowed_for_model(m, p):
                continue
            if m is None:
                m = self._normalize_catalog_entry(self._infer_model_defaults(p))
                m["display_name"] = arch_name
                m["entrypoint_type"] = "pt"
                m["entrypoint_relpath"] = ""
                cleaned.append(m)
                valid_model_ids.add(str(m.get("id")))
                changed = True
            size = _infer_size_label_from_text(p.stem) or _normalize_size_label(str(m.get("default_size") or ""))
            if size:
                if not any(
                    str(w.get("model_id")) == str(m.get("id")) and str(w.get("size_label")) == size
                    for w in cleaned_weights
                ):
                    cleaned_weights.append(self._build_weight_entry(str(m.get("id")), size, self._path_to_catalog_value(p)))
                    changed = True
                tracked_weight_paths.add(rel)

        merged_models, merged_weights, merged_changed = self._merge_catalog_models_by_architecture(cleaned, cleaned_weights)
        if merged_changed:
            changed = True
        cleaned = merged_models
        cleaned_weights = merged_weights

        sizes_by_model: dict[str, list[str]] = {}
        for w in cleaned_weights:
            sizes_by_model.setdefault(str(w.get("model_id")), []).append(str(w.get("size_label")))

        for e in cleaned:
            mid = str(e.get("id"))
            sizes = sorted(set(sizes_by_model.get(mid, [])), key=lambda x: SIZE_CANONICAL.index(x) if x in SIZE_CANONICAL else 99)
            desired_status = "active" if sizes else "incomplete"
            if str(e.get("status")) != desired_status:
                e["status"] = desired_status
                e["updated_at"] = _now_iso()
                changed = True
            default_size = _normalize_size_label(str(e.get("default_size") or ""))
            if default_size not in sizes:
                new_default = sizes[0] if sizes else ""
                if default_size != new_default:
                    e["default_size"] = new_default
                    e["updated_at"] = _now_iso()
                    changed = True

        pruned_models: list[dict[str, Any]] = []
        valid_model_ids = set()
        for entry in cleaned:
            model_id = str(entry.get("id") or "")
            model_weights = [w for w in cleaned_weights if str(w.get("model_id") or "") == model_id]
            if not _is_model_entry_allowed_after_cleanup(entry, model_weights):
                changed = True
                continue
            pruned_models.append(entry)
            valid_model_ids.add(model_id)
        if len(pruned_models) != len(cleaned):
            cleaned = pruned_models
            cleaned_weights = [w for w in cleaned_weights if str(w.get("model_id") or "") in valid_model_ids]

        cleaned.sort(key=lambda e: str(e.get("last_used_at") or ""), reverse=True)
        self.catalog_data["models"] = cleaned
        self.catalog_data["weights"] = cleaned_weights
        self.catalog_by_id = {str(e.get("id")): e for e in cleaned}
        self.weight_by_id = {str(e.get("id")): e for e in cleaned_weights}
        return changed

    def _find_model_by_id(self, model_id: str | None) -> dict[str, Any] | None:
        if not model_id:
            return None
        return self.catalog_by_id.get(model_id)

    def _find_weight_by_id(self, weight_id: str | None) -> dict[str, Any] | None:
        if not weight_id:
            return None
        return self.weight_by_id.get(weight_id)

    def _get_weights_for_model(self, model_id: str) -> list[dict[str, Any]]:
        weights = [w for w in self.catalog_data.get("weights", []) if str(w.get("model_id")) == str(model_id)]
        weights = [self._normalize_weight_entry(w) for w in weights if isinstance(w, dict)]
        weights.sort(key=lambda w: SIZE_CANONICAL.index(str(w.get("size_label"))) if str(w.get("size_label")) in SIZE_CANONICAL else 99)
        return weights

    def _build_model_view_label(self, entry: dict[str, Any], duplicate_names: set[str]) -> str:
        base = str(entry.get("display_name") or "Modelo")
        if base in duplicate_names:
            base = f"{base} [{entry.get('version_label', '')}]"
        if str(entry.get("status")) != "active":
            base = f"{base} (incompleto)"
        return base

    def _refresh_model_selector(self) -> None:
        changed = self._refresh_catalog_from_disk()
        if changed:
            self._write_catalog()
        search = ""
        if hasattr(self, "var_model_search"):
            search = self.var_model_search.get().strip().lower()

        models = self._catalog_models()
        if search:
            models = [m for m in models if search in str(m.get("display_name", "")).lower()]

        name_counts: dict[str, int] = {}
        for m in models:
            name = str(m.get("display_name") or "Modelo")
            name_counts[name] = name_counts.get(name, 0) + 1
        duplicates = {k for k, v in name_counts.items() if v > 1}

        self.model_view_to_id = {}
        values: list[str] = []
        for m in models:
            label = self._build_model_view_label(m, duplicates)
            if label in self.model_view_to_id:
                label = f"{label} #{str(m.get('id', ''))[:6]}"
            values.append(label)
            self.model_view_to_id[label] = str(m.get("id"))

        if hasattr(self, "cb_model"):
            self.cb_model["values"] = values

        current = self.var_model_choice.get() if hasattr(self, "var_model_choice") else ""
        if current not in self.model_view_to_id:
            self.var_model_choice.set(values[0] if values else "")
        self._on_model_selected()

    def _refresh_weight_selector(self) -> None:
        self.weight_view_to_id = {}
        model = self._get_selected_model_entry()
        values: list[str] = []
        if model:
            for w in self._get_weights_for_model(str(model.get("id"))):
                label = str(w.get("size_label") or "").lower()
                if not label:
                    continue
                if label in self.weight_view_to_id:
                    continue
                values.append(label)
                self.weight_view_to_id[label] = str(w.get("id"))
        if hasattr(self, "cb_weight"):
            self.cb_weight["values"] = values

        current = self.var_weight_choice.get() if hasattr(self, "var_weight_choice") else ""
        if current not in self.weight_view_to_id:
            if model:
                default_size = _normalize_size_label(str(model.get("default_size") or ""))
                self.var_weight_choice.set(default_size if default_size in self.weight_view_to_id else (values[0] if values else ""))
            else:
                self.var_weight_choice.set("")
        self._on_weight_selected()

    def _get_selected_model_entry(self) -> dict[str, Any] | None:
        if not hasattr(self, "var_model_choice"):
            return None
        selected_label = self.var_model_choice.get().strip()
        model_id = self.model_view_to_id.get(selected_label)
        return self._find_model_by_id(model_id)

    def _get_selected_weight_entry(self) -> dict[str, Any] | None:
        if not hasattr(self, "var_weight_choice"):
            return None
        selected_label = self.var_weight_choice.get().strip()
        weight_id = self.weight_view_to_id.get(selected_label)
        return self._find_weight_by_id(weight_id)

    def _get_selected_model_task(self, default: str = "segment") -> str:
        _ = default
        return "segment"

    def _touch_model_last_used(self, model_id: str) -> None:
        changed = False
        for m in self.catalog_data.get("models", []):
            if str(m.get("id")) == model_id:
                m["last_used_at"] = _now_iso()
                m["updated_at"] = _now_iso()
                changed = True
                break
        if changed:
            self._write_catalog()
            self._refresh_catalog_from_disk()

    def _on_model_selected(self, _event=None):
        entry = self._get_selected_model_entry()
        if not entry:
            self.var_model_task_info.set("Modelo: (sin seleccionar)")
            self.var_version.set("")
            self.var_size.set("")
            if hasattr(self, "var_weight_choice"):
                self.var_weight_choice.set("")
            self._refresh_weight_selector()
            return
        self.var_model_task_info.set(f"Modelo activo: {entry.get('display_name')} | task=segment")
        self.var_version.set(str(entry.get("version_label") or "-"))
        self._refresh_weight_selector()
        self._sync_task_controls()
        self._save_ui_state()

    def _on_weight_selected(self, _event=None):
        weight = self._get_selected_weight_entry()
        if weight:
            self.var_size.set(str(weight.get("size_label") or "").upper())
        else:
            self.var_size.set("-")
        self._sync_task_controls()
        self._save_ui_state()

    def _sync_task_controls(self):
        state = "normal"

        if hasattr(self, "ent_mask_ratio"):
            try:
                self.ent_mask_ratio.configure(state=state)
            except Exception:
                pass
        if hasattr(self, "frm_overlap_mask"):
            for ch in self.frm_overlap_mask.winfo_children():
                try:
                    ch.configure(state=state)
                except Exception:
                    pass

    def _set_widgets_state_recursive(self, widget: tk.Misc, state: str) -> None:
        for child in widget.winfo_children():
            try:
                child.configure(state=state)
            except Exception:
                pass
            self._set_widgets_state_recursive(child, state)

    def _save_ui_state(self):
        if not hasattr(self, "var_model_choice"):
            return
        def _safe_int_var(v: tk.Variable, default: int) -> int:
            try:
                return int(v.get())
            except Exception:
                return default
        entry = self._get_selected_model_entry() or {}
        weight = self._get_selected_weight_entry() or {}
        payload = {
            "model_id": entry.get("id", ""),
            "weight_id": weight.get("id", ""),
            "json_path": self.var_json.get(),
            "images_path": self.var_imgs.get(),
            "negatives_path": self.var_negs.get(),
            "run_dir": self.var_run_dir.get(),
            "train_imgsz": _safe_int_var(self.var_imgsz, 1280),
            "train_imgsz_w": _safe_int_var(self.var_train_imgsz_w, 1280),
            "train_imgsz_h": _safe_int_var(self.var_train_imgsz_h, 1280),
            "train_rect": bool(self.var_train_rect.get()),
            "engine_auto_export": bool(self.var_engine_auto_export.get()),
            "engine_imgsz_mode": "rect" if "Rectangular" in self.var_engine_imgsz_mode.get() else "square",
            "engine_imgsz_w": _safe_int_var(self.var_engine_imgsz_w, 1280),
            "engine_imgsz_h": _safe_int_var(self.var_engine_imgsz_h, 1080),
            "engine_dynamic": bool(self.var_engine_dynamic.get()),
            "engine_fp16": bool(self.var_engine_fp16.get()),
            "engine_device": self.var_engine_device.get(),
            "engine_ckpt_path": self.var_engine_ckpt.get(),
            "arena_root_path": self.var_arena_root.get() if hasattr(self, "var_arena_root") else "",
            "arena_queue_pending": [
                {
                    "model_id": str(item.get("model_id") or ""),
                    "weight_id": str(item.get("weight_id") or ""),
                    "params_signature": str(item.get("params_signature") or ""),
                    "params_snapshot": dict(item.get("params_snapshot") or {}) if isinstance(item.get("params_snapshot"), dict) else {},
                }
                for item in getattr(self, "_arena_queue", [])
                if self._arena_is_pending_status(str(item.get("status") or "pending"))
            ],
        }
        _safe_write_json(self.ui_state_path, payload)

    def _load_ui_state(self):
        payload = _safe_read_json(self.ui_state_path, {})
        self.var_json.set(str(payload.get("json_path") or ""))
        self.var_imgs.set(str(payload.get("images_path") or ""))
        self.var_negs.set(str(payload.get("negatives_path") or ""))
        self.var_run_dir.set(str(payload.get("run_dir") or ""))
        train_rect = bool(payload.get("train_rect", False))
        train_imgsz_saved = _coerce_train_imgsz_for_mode(payload.get("train_imgsz"), rect=False, default=1280)
        train_imgsz_square = _imgsz_longest_side(train_imgsz_saved)
        try:
            self.var_imgsz.set(train_imgsz_square)
        except Exception:
            pass
        rect_shape = _extract_train_rect_shape(payload.get("train_imgsz"))
        try:
            self.var_train_imgsz_w.set(
                _normalize_stride_imgsz_value(
                    payload.get("train_imgsz_w", rect_shape[1] if rect_shape else train_imgsz_square)
                )
            )
        except Exception:
            self.var_train_imgsz_w.set(train_imgsz_square)
        try:
            self.var_train_imgsz_h.set(
                _normalize_stride_imgsz_value(
                    payload.get("train_imgsz_h", rect_shape[0] if rect_shape else train_imgsz_square)
                )
            )
        except Exception:
            self.var_train_imgsz_h.set(train_imgsz_square)
        self.var_train_rect.set(train_rect)
        self.var_engine_auto_export.set(bool(payload.get("engine_auto_export", False)))
        mode = str(payload.get("engine_imgsz_mode") or "square").strip().lower()
        self.var_engine_imgsz_mode.set("Rectangular (ancho x alto)" if mode == "rect" else "Cuadrado (lado largo)")
        try:
            self.var_engine_imgsz_w.set(int(payload.get("engine_imgsz_w")))
        except Exception:
            pass
        try:
            self.var_engine_imgsz_h.set(int(payload.get("engine_imgsz_h")))
        except Exception:
            pass
        self.var_engine_dynamic.set(bool(payload.get("engine_dynamic", False)))
        self.var_engine_fp16.set(bool(payload.get("engine_fp16", True)))
        engine_device = str(payload.get("engine_device") or "").strip()
        if engine_device:
            self.var_engine_device.set(engine_device)
        self.var_engine_ckpt.set(str(payload.get("engine_ckpt_path") or ""))
        if hasattr(self, "var_arena_root"):
            self.var_arena_root.set(str(payload.get("arena_root_path") or ""))
        model_id = str(payload.get("model_id") or "")
        if model_id:
            for view, mid in self.model_view_to_id.items():
                if mid == model_id:
                    self.var_model_choice.set(view)
                    break
        self._on_model_selected()
        weight_id = str(payload.get("weight_id") or "")
        if weight_id:
            for view, wid in self.weight_view_to_id.items():
                if wid == weight_id:
                    self.var_weight_choice.set(view)
                    break
        self._on_weight_selected()
        pending_pairs = payload.get("arena_queue_pending", [])
        if isinstance(pending_pairs, list):
            restored: list[dict[str, Any]] = []
            try:
                fallback_snapshot = self._arena_capture_queue_item_snapshot()
            except Exception:
                fallback_snapshot = {}
            for row in pending_pairs:
                if not isinstance(row, dict):
                    continue
                model = self._find_model_by_id(str(row.get("model_id") or ""))
                weight = self._find_weight_by_id(str(row.get("weight_id") or ""))
                if not model or not weight:
                    continue
                restored.append(
                    self._arena_build_queue_item(
                        {
                            "pair_id": uuid.uuid4().hex,
                            "model_id": str(model.get("id")),
                            "weight_id": str(weight.get("id")),
                            "model_name": str(model.get("display_name") or ""),
                            "size_label": str(weight.get("size_label") or ""),
                            "weight_path": str(weight.get("weight_relpath") or ""),
                            "status": "pending",
                            "train_attempts": 0,
                            "export_attempts": 0,
                            "run_dir": "",
                            "started_at": "",
                            "finished_at": "",
                            "error_last": "",
                            "engine_path": "",
                            "report_path": "",
                            "params_signature": str(row.get("params_signature") or ""),
                            "params_snapshot": dict(row.get("params_snapshot") or {}) if isinstance(row.get("params_snapshot"), dict) else {},
                        },
                        fallback_snapshot=fallback_snapshot,
                    )
                )
            self._arena_queue = restored
            self._arena_refresh_queue_view()
            self._arena_refresh_controls()

    def _validate_model_file(self, path: Path, task: str) -> tuple[bool, str]:
        try:
            from ultralytics import YOLO
            expected_task = _normalize_task_name(task)
            model = YOLO(str(path), task=expected_task)
            actual_task = _read_loaded_model_task(model)
            if actual_task not in {"unknown", expected_task}:
                return False, f"El archivo reporta task={actual_task}, no {expected_task}."
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def _import_models_local(self):
        models_root = self._ensure_models_root_writable()
        if models_root is None:
            return

        paths = filedialog.askopenfilenames(
            title="Asistente de importación (Modelos/Pesos)",
            filetypes=[("Modelos/Pesos", "*.pt;*.yaml"), ("PyTorch", "*.pt"), ("YAML", "*.yaml"), ("Todos", "*.*")],
        )
        if not paths:
            return

        def _copy_file(src: Path) -> Path | None:
            dst = models_root / src.name
            if dst.exists():
                choice = messagebox.askyesnocancel(
                    "Archivo duplicado",
                    f"Ya existe '{dst.name}'.\n\nSI = reemplazar\nNO = renombrar\nCANCELAR = omitir",
                )
                if choice is None:
                    return None
                if choice is False:
                    idx = 1
                    while True:
                        cand = models_root / f"{src.stem}_{idx}{src.suffix.lower()}"
                        if not cand.exists():
                            dst = cand
                            break
                        idx += 1
            try:
                shutil.copy2(src, dst)
                return dst
            except Exception as exc:
                messagebox.showerror("Importar", f"No se pudo copiar {src.name}.\nDetalle: {exc}")
                return None

        def _prompt_manual_size_dropdown(initial: str = "") -> str:
            size_names = {
                "n": "nano",
                "s": "small",
                "m": "medium",
                "l": "large",
                "x": "xlarge",
            }
            options = [f"{k.upper()} ({v})" for k, v in size_names.items()]
            initial_size = _normalize_size_label(initial) or "s"
            initial_label = f"{initial_size.upper()} ({size_names[initial_size]})"

            top = tk.Toplevel(self)
            top.title("Seleccionar tamano")
            top.transient(self)
            top.resizable(False, False)

            ttk.Label(
                top,
                text="Selecciona el tamano del peso para asociarlo al modelo:",
            ).pack(padx=12, pady=(10, 6), anchor="w")

            choice_var = tk.StringVar(value=initial_label if initial_label in options else options[0])
            cb = ttk.Combobox(top, textvariable=choice_var, values=options, state="readonly", width=20)
            cb.pack(padx=12, pady=(0, 10), anchor="w")
            cb.focus_set()

            result: dict[str, str] = {"size": ""}

            def _accept():
                pick = choice_var.get().strip()
                code = pick[:1].lower() if pick else ""
                result["size"] = _normalize_size_label(code)
                top.destroy()

            def _cancel():
                top.destroy()

            btns = ttk.Frame(top)
            btns.pack(fill="x", padx=12, pady=(0, 10))
            ttk.Button(btns, text="Aceptar", command=_accept).pack(side="left")
            ttk.Button(btns, text="Cancelar", command=_cancel).pack(side="left", padx=(8, 0))

            top.protocol("WM_DELETE_WINDOW", _cancel)
            top.grab_set()
            self.wait_window(top)
            return result["size"]

        def _prompt_size_for_weight(pt_path: Path, initial: str = "") -> str:
            size_names = {
                "n": "Nano",
                "s": "Small",
                "m": "Medium",
                "l": "Large",
                "x": "XLarge",
            }
            inferred_from_name = _infer_size_label_from_text(pt_path.stem)
            fallback_default = _normalize_size_label(initial)

            if inferred_from_name:
                human = size_names.get(inferred_from_name, inferred_from_name.upper())
                decision = messagebox.askyesnocancel(
                    "Paso 2/2",
                    f"Detecte tamaño {inferred_from_name.upper()} ({human}) en '{pt_path.name}'.\n\n"
                    "¿Quieres asociar este tamaño automaticamente?",
                )
                if decision is True:
                    return inferred_from_name
                if decision is None:
                    return ""
                return _prompt_manual_size_dropdown(inferred_from_name)

            if fallback_default:
                human = size_names.get(fallback_default, fallback_default.upper())
                decision = messagebox.askyesnocancel(
                    "Paso 2/2",
                    f"No detecte tamaño en '{pt_path.name}'.\n"
                    f"Puedo usar el tamaño por defecto {fallback_default.upper()} ({human}).\n\n"
                    "¿Quieres usarlo?",
                )
                if decision is True:
                    return fallback_default
                if decision is None:
                    return ""
                return _prompt_manual_size_dropdown(fallback_default)

            messagebox.showinfo(
                "Paso 2/2",
                "No pude detectar el tamaño del peso.\nSelecciona manualmente n/s/m/l/x.",
            )
            return _prompt_manual_size_dropdown("")

        def _prompt_target_model_dropdown(
            models: list[dict[str, Any]],
            suggested_arch: str,
            default_model_id: str = "",
        ) -> str:
            top = tk.Toplevel(self)
            top.title("Seleccionar modelo")
            top.transient(self)
            top.resizable(False, False)

            ttk.Label(
                top,
                text="Selecciona el modelo (arquitectura) para asociar el peso:",
            ).pack(padx=12, pady=(10, 6), anchor="w")

            label_to_id: dict[str, str] = {}
            options: list[str] = []
            create_label = f"Crear nuevo: {suggested_arch}"
            options.append(create_label)
            label_to_id[create_label] = "__new__"

            seen: set[str] = set()
            for m in models:
                base = str(m.get("display_name") or "Modelo").strip() or "Modelo"
                label = base
                if label in seen:
                    label = f"{base} #{str(m.get('id') or '')[:6]}"
                seen.add(label)
                options.append(label)
                label_to_id[label] = str(m.get("id") or "")

            initial_label = create_label
            if default_model_id:
                for lbl, mid in label_to_id.items():
                    if mid == default_model_id:
                        initial_label = lbl
                        break

            choice_var = tk.StringVar(value=initial_label)
            cb = ttk.Combobox(top, textvariable=choice_var, values=options, state="readonly", width=42)
            cb.pack(padx=12, pady=(0, 10), anchor="w")
            cb.focus_set()

            result: dict[str, str] = {"model_id": ""}

            def _accept():
                result["model_id"] = label_to_id.get(choice_var.get().strip(), "")
                top.destroy()

            def _cancel():
                top.destroy()

            btns = ttk.Frame(top)
            btns.pack(fill="x", padx=12, pady=(0, 10))
            ttk.Button(btns, text="Aceptar", command=_accept).pack(side="left")
            ttk.Button(btns, text="Cancelar", command=_cancel).pack(side="left", padx=(8, 0))

            top.protocol("WM_DELETE_WINDOW", _cancel)
            top.grab_set()
            self.wait_window(top)
            return result["model_id"]

        summary: list[str] = []
        for raw in paths:
            src = Path(raw)
            if not src.exists() or src.suffix.lower() not in {".pt", ".yaml"}:
                continue

            src_task_hint = "unknown"
            if src.suffix.lower() == ".yaml":
                if not _is_segment_yaml_path(src):
                    messagebox.showerror(
                        "Validación",
                        f"Solo se aceptan YAML de segmentación.\n\n'{src.name}' no parece un YAML segment.",
                    )
                    summary.append(f"{src.name}: rechazado (yaml no segment).")
                    continue
                ok_src, err_src = self._validate_model_file(src, "segment")
                if not ok_src:
                    messagebox.showerror("Validación", f"YAML no válido: {src.name}\n\nDetalle: {err_src}")
                    summary.append(f"{src.name}: rechazado (yaml inválido).")
                    continue
            else:
                src_task_hint = _read_weight_task_hint(src)
                if src_task_hint == "detect" and not src.stem.lower().startswith("yolo12"):
                    messagebox.showerror(
                        "Validación",
                        f"Solo se aceptan pesos de segmentación.\n\n'{src.name}' parece ser un peso de detect.",
                    )
                    summary.append(f"{src.name}: rechazado (peso detect).")
                    continue
                ok_src, err_src = self._validate_model_file(src, "segment")
                if not ok_src:
                    messagebox.showerror("Validación", f"Peso no válido: {src.name}\n\nDetalle: {err_src}")
                    summary.append(f"{src.name}: rechazado (peso inválido).")
                    continue

            dst = _copy_file(src)
            if dst is None:
                continue

            if dst.suffix.lower() == ".yaml":
                d_ver, d_size = _infer_version_and_size_from_stem(dst.stem)
                arch_name = _infer_architecture_name_from_stem(dst.stem)
                disp = simpledialog.askstring("Paso 1/2", "Nombre del modelo:", initialvalue=arch_name, parent=self)
                if disp is None:
                    summary.append(f"{dst.name}: cancelado.")
                    continue
                ver = simpledialog.askstring("Paso 1/2", "Versión sugerida (ej: v11):", initialvalue=d_ver, parent=self)
                if ver is None:
                    summary.append(f"{dst.name}: cancelado.")
                    continue

                models = self._catalog_models()
                model_entry = self._find_model_by_architecture(arch_name, models=models)
                model_rel = self._path_to_catalog_value(dst)
                if model_entry is None:
                    model_entry = self._normalize_catalog_entry(
                        {
                            "id": uuid.uuid4().hex,
                            "display_name": disp.strip() or arch_name,
                            "task": "segment",
                            "version_label": (ver or "").strip(),
                            "entrypoint_type": "yaml",
                            "entrypoint_relpath": model_rel,
                            "status": "incomplete",
                            "default_size": _normalize_size_label(d_size),
                            "last_used_at": "",
                            "created_at": _now_iso(),
                            "updated_at": _now_iso(),
                        }
                    )
                    models.append(model_entry)
                else:
                    for m in models:
                        if str(m.get("id")) == str(model_entry.get("id")):
                            m["display_name"] = disp.strip() or str(m.get("display_name") or arch_name)
                            m["version_label"] = (ver or "").strip()
                            m["entrypoint_type"] = "yaml"
                            m["entrypoint_relpath"] = model_rel
                            if not str(m.get("default_size") or ""):
                                m["default_size"] = _normalize_size_label(d_size)
                            m["updated_at"] = _now_iso()
                            model_entry = m
                            break
                self.catalog_data["models"] = models
                self.catalog_by_id = {str(e.get("id")): e for e in models}

                if messagebox.askyesno("Paso 2/2", "¿Quieres asociar ahora un peso (.pt) a este modelo?"):
                    p = filedialog.askopenfilename(filetypes=[("PyTorch", "*.pt"), ("Todos", "*.*")])
                    if p:
                        src_weight = Path(p)
                        ok_w, err_w = self._validate_model_file(src_weight, "segment")
                        if not ok_w:
                            messagebox.showerror("Validación", f"Peso no válido: {src_weight.name}\n\nDetalle: {err_w}")
                            summary.append(f"{dst.name}: peso rechazado ({src_weight.name}).")
                            continue
                        if not _is_catalog_weight_allowed_for_model(model_entry, src_weight):
                            messagebox.showerror(
                                "Validación",
                                "Solo se aceptan pesos de segmentación para este modelo.\n\n"
                                f"Peso: {src_weight.name}\nModelo: {model_entry.get('display_name')}",
                            )
                            summary.append(f"{dst.name}: peso rechazado ({src_weight.name}).")
                            continue
                        copied_weight = _copy_file(src_weight)
                        if copied_weight is not None:
                            if not _is_catalog_weight_allowed_for_model(model_entry, copied_weight):
                                messagebox.showerror(
                                    "Validación",
                                    "Solo se aceptan pesos de segmentación para este modelo.\n\n"
                                    f"Peso: {copied_weight.name}\nModelo: {model_entry.get('display_name')}",
                                )
                                summary.append(f"{dst.name}: peso rechazado ({copied_weight.name}).")
                            else:
                                size = _prompt_size_for_weight(copied_weight, str(model_entry.get("default_size") or ""))
                                if size:
                                    weights = self._catalog_weights()
                                    weights = [w for w in weights if not (str(w.get("model_id")) == str(model_entry.get("id")) and str(w.get("size_label")) == size)]
                                    weights.append(self._build_weight_entry(str(model_entry.get("id")), size, self._path_to_catalog_value(copied_weight)))
                                    self.catalog_data["weights"] = weights
                                    model_entry["status"] = "active"
                                    model_entry["default_size"] = size
                                    summary.append(f"{dst.name}: peso {size} asociado.")
                                else:
                                    summary.append(f"{dst.name}: pendiente de peso.")
                    else:
                        summary.append(f"{dst.name}: pendiente de peso.")
                else:
                    summary.append(f"{dst.name}: modelo creado, pendiente de peso.")
                continue

            # .pt (peso)
            d_ver, d_size = _infer_version_and_size_from_stem(dst.stem)
            arch_name = _infer_architecture_name_from_stem(dst.stem)
            detected_weight = _infer_size_label_from_text(dst.stem).upper()
            task_hint = src_task_hint if src_task_hint != "unknown" else _read_weight_task_hint(dst)
            models = self._catalog_models()
            inferred_model = self._find_model_by_architecture(arch_name, models=models)
            target_model = inferred_model

            if inferred_model is not None:
                choice = messagebox.askyesnocancel(
                    "Paso 1/2",
                    f"Peso detectado: {detected_weight or '-'}\n"
                    f"Arquitectura detectada: {arch_name}\n\n"
                    f"¿Asociar este peso al modelo '{inferred_model.get('display_name')}'?",
                )
                if choice is None:
                    summary.append(f"{dst.name}: cancelado.")
                    continue
                if choice is False:
                    picked = _prompt_target_model_dropdown(
                        models=models,
                        suggested_arch=arch_name,
                        default_model_id=str(inferred_model.get("id") or ""),
                    )
                    if not picked:
                        summary.append(f"{dst.name}: cancelado.")
                        continue
                    if picked == "__new__":
                        target_model = None
                    else:
                        target_model = self._find_model_by_id(picked)
            else:
                choice = messagebox.askyesnocancel(
                    "Paso 1/2",
                    f"Peso detectado: {detected_weight or '-'}\n"
                    f"Arquitectura detectada: {arch_name}\n\n"
                    "No existe ese modelo en el catálogo.\n"
                    "¿Quieres crearlo ahora?",
                )
                if choice is None:
                    summary.append(f"{dst.name}: cancelado.")
                    continue
                if choice is False:
                    picked = _prompt_target_model_dropdown(
                        models=models,
                        suggested_arch=arch_name,
                        default_model_id="",
                    )
                    if not picked:
                        summary.append(f"{dst.name}: cancelado.")
                        continue
                    if picked != "__new__":
                        target_model = self._find_model_by_id(picked)

            if target_model is None and task_hint == "detect":
                messagebox.showerror(
                    "Validación",
                    "Ese peso no es de segmentación.\n\n"
                    "Los pesos base detect solo pueden usarse como excepción con un modelo YAML segment ya existente de YOLO12.",
                )
                summary.append(f"{dst.name}: rechazado (peso detect sin modelo segment compatible).")
                continue

            if target_model is None:
                target_model = self._normalize_catalog_entry(
                    {
                        "id": uuid.uuid4().hex,
                        "display_name": arch_name,
                        "task": "segment",
                        "version_label": d_ver,
                        "entrypoint_type": "pt",
                        "entrypoint_relpath": "",
                        "status": "incomplete",
                        "default_size": _normalize_size_label(d_size),
                        "last_used_at": "",
                        "created_at": _now_iso(),
                        "updated_at": _now_iso(),
                    }
                )
                models.append(target_model)
                self.catalog_data["models"] = models
                self.catalog_by_id = {str(e.get("id")): e for e in models}
            else:
                # Garantiza persistencia de cambios previos cuando se reutiliza modelo existente.
                self.catalog_data["models"] = models
                self.catalog_by_id = {str(e.get("id")): e for e in models}

            if not _is_catalog_weight_allowed_for_model(target_model, dst):
                messagebox.showerror(
                    "Validación",
                    "Solo se aceptan pesos de segmentación para el modelo seleccionado.\n\n"
                    f"Peso: {dst.name}\nModelo: {target_model.get('display_name')}",
                )
                summary.append(f"{dst.name}: rechazado (incompatible con {target_model.get('display_name')}).")
                continue

            size = _prompt_size_for_weight(dst, str(target_model.get("default_size") or ""))
            if size:
                weights = self._catalog_weights()
                weights = [w for w in weights if not (str(w.get("model_id")) == str(target_model.get("id")) and str(w.get("size_label")) == size)]
                weights.append(self._build_weight_entry(str(target_model.get("id")), size, self._path_to_catalog_value(dst)))
                self.catalog_data["weights"] = weights
                for m in self.catalog_data.get("models", []):
                    if str(m.get("id")) == str(target_model.get("id")):
                        m["status"] = "active"
                        m["default_size"] = size
                        m["updated_at"] = _now_iso()
                        break
                summary.append(f"{dst.name}: peso {size} asociado.")
            else:
                summary.append(f"{dst.name}: pendiente (sin tamaño).")

        self._refresh_catalog_from_disk()
        self._write_catalog()
        self._refresh_model_selector()
        if summary:
            messagebox.showinfo("Importación completada", "\n".join(summary[:20]))
            for ln in summary:
                self._log(ln)
        else:
            self._log("No se importó ningún modelo.")

    def _rename_selected_model(self):
        entry = self._get_selected_model_entry()
        if not entry:
            messagebox.showwarning("Modelo", "Selecciona un modelo primero.")
            return
        new_name = simpledialog.askstring(
            "Editar nombre",
            "Nuevo nombre visible del modelo:",
            initialvalue=str(entry.get("display_name") or ""),
            parent=self,
        )
        if not new_name:
            return
        for m in self.catalog_data.get("models", []):
            if str(m.get("id")) == str(entry.get("id")):
                m["display_name"] = new_name.strip()
                m["updated_at"] = _now_iso()
                break
        self._write_catalog()
        self._refresh_model_selector()

    def _is_model_referenced_in_detect_config(self, model_path: Path) -> bool:
        cfg_path = self.config_root / "detect_manchas_config.json"
        payload = _safe_read_json(cfg_path, {})
        candidates = [str(payload.get("model_path") or ""), str(payload.get("model_path2") or "")]
        target = str(model_path.resolve()).replace("\\", "/").lower()
        for cand in candidates:
            cand = cand.strip()
            if not cand:
                continue
            try:
                cand_abs = str(Path(cand).resolve()).replace("\\", "/").lower()
            except Exception:
                cand_abs = cand.replace("\\", "/").lower()
            if cand_abs == target:
                return True
        return False

    def _delete_selected_model(self):
        entry = self._get_selected_model_entry()
        if not entry:
            messagebox.showwarning("Modelo", "Selecciona un modelo primero.")
            return

        model_id = str(entry.get("id") or "")
        model_name = str(entry.get("display_name") or "Modelo")
        model_weights = self._get_weights_for_model(model_id)
        if not model_weights:
            all_models = self._catalog_models()
            all_weights = self._catalog_weights()
            model_arch_key = self._model_architecture_key(entry)
            same_arch_models = [m for m in all_models if self._model_architecture_key(m) == model_arch_key]
            same_arch_ids = {str(m.get("id") or "") for m in same_arch_models}
            if not same_arch_ids:
                same_arch_ids = {model_id}

            weighted_model_ids = {str(w.get("model_id") or "") for w in all_weights}
            has_other_weighted = any(mid != model_id and mid in weighted_model_ids for mid in same_arch_ids)
            # Si hay otras entradas con pesos en la misma arquitectura, borramos solo la seleccionada.
            target_model_ids = {model_id} if has_other_weighted else set(same_arch_ids)

            if not messagebox.askyesno(
                "Eliminar",
                "Este modelo no tiene pesos asociados, deseas eliminarlo por completo?",
            ):
                return

            model_files: list[Path] = []
            target_models = [m for m in all_models if str(m.get("id") or "") in target_model_ids]
            for m in target_models:
                ep_rel = str(m.get("entrypoint_relpath") or "")
                if ep_rel:
                    model_files.append(self._catalog_value_to_path(ep_rel))

            referenced = []
            for fp in model_files:
                if fp.exists() and self._is_model_referenced_in_detect_config(fp):
                    referenced.append(fp.name)
            if referenced:
                if not messagebox.askyesno(
                    "Eliminar",
                    "ATENCION: el archivo de este modelo está referenciado en detect_manchas_config.json.\n\n"
                    f"{', '.join(referenced[:5])}\n\n¿Quieres continuar?",
                    ):
                    return

            models = [m for m in all_models if str(m.get("id") or "") not in target_model_ids]
            self.catalog_data["models"] = models
            self.catalog_data["weights"] = all_weights
            self._write_catalog()

            keep_model_paths = {
                str(m.get("entrypoint_relpath") or "").replace("\\", "/").lower()
                for m in models
                if str(m.get("entrypoint_type") or "") == "yaml"
            }

            # Si eliminamos toda la arquitectura, intenta borrar también archivos huérfanos por nombre.
            if target_model_ids == same_arch_ids:
                models_root = self._get_models_root()
                try:
                    for p in models_root.glob("*"):
                        if not p.is_file() or p.suffix.lower() not in {".pt", ".yaml"}:
                            continue
                        if _infer_architecture_name_from_stem(p.stem) == model_arch_key:
                            model_files.append(p)
                except Exception:
                    pass

            failed_files: list[str] = []
            seen_paths: set[str] = set()
            for fp in model_files:
                key = str(fp.resolve()) if fp.exists() else str(fp)
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                rel_norm = self._path_to_catalog_value(fp).replace("\\", "/").lower()
                if rel_norm in keep_model_paths:
                    continue
                if not fp.exists():
                    continue
                try:
                    fp.unlink(missing_ok=True)
                except Exception as exc:
                    self._log(f"WARN: no se pudo borrar {fp.name} ({exc})")
                    failed_files.append(str(fp))

            self._refresh_model_selector()
            if failed_files:
                preview = "\n".join(failed_files[:6])
                more = "\n..." if len(failed_files) > 6 else ""
                messagebox.showwarning(
                    "Eliminar",
                    "El modelo se borró del catálogo, pero no se pudo borrar algún archivo del disco.\n\n"
                    f"{preview}{more}",
                )
            return

        if not messagebox.askyesno(
            "Eliminar",
            f"¿Seguro que quieres eliminar pesos del modelo '{model_name}'?\n\nEn el siguiente paso eliges cuáles.",
        ):
            return

        top = tk.Toplevel(self)
        top.title("Eliminar pesos")
        top.transient(self)
        top.resizable(False, False)
        ttk.Label(top, text=f"Modelo: {model_name}").pack(anchor="w", padx=12, pady=(10, 4))
        ttk.Label(top, text="Marca los pesos a eliminar:").pack(anchor="w", padx=12, pady=(0, 6))

        sel_vars: list[tuple[str, tk.BooleanVar]] = []
        for w in model_weights:
            size = str(w.get("size_label") or "").upper()
            rel = str(w.get("weight_relpath") or "")
            wid = str(w.get("id") or "")
            label = f"{size}  ({Path(rel).name})"
            var = tk.BooleanVar(value=False)
            ttk.Checkbutton(top, text=label, variable=var).pack(anchor="w", padx=14, pady=2)
            sel_vars.append((wid, var))

        result: dict[str, list[str]] = {"weight_ids": []}

        def _accept():
            picked = [wid for wid, v in sel_vars if v.get()]
            result["weight_ids"] = picked
            top.destroy()

        def _cancel():
            top.destroy()

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=12, pady=(8, 10))
        ttk.Button(btns, text="Eliminar seleccionados", command=_accept).pack(side="left")
        ttk.Button(btns, text="Cancelar", command=_cancel).pack(side="left", padx=(8, 0))
        top.protocol("WM_DELETE_WINDOW", _cancel)
        top.grab_set()
        self.wait_window(top)

        selected_ids = set(result["weight_ids"])
        if not selected_ids:
            return

        all_weights = self._catalog_weights()
        to_remove = [w for w in all_weights if str(w.get("id")) in selected_ids and str(w.get("model_id")) == model_id]
        if not to_remove:
            messagebox.showwarning("Eliminar", "No se encontraron pesos seleccionados para eliminar.")
            return

        referenced = []
        for w in to_remove:
            fp = self._catalog_value_to_path(str(w.get("weight_relpath") or ""))
            if fp.exists() and self._is_model_referenced_in_detect_config(fp):
                referenced.append(fp.name)
        if referenced:
            if not messagebox.askyesno(
                "Eliminar",
                "ATENCION: alguno de los pesos seleccionados está referenciado en detect_manchas_config.json.\n\n"
                f"{', '.join(referenced[:5])}\n\n¿Quieres continuar?",
            ):
                return

        remain_weights = [w for w in all_weights if str(w.get("id")) not in selected_ids]
        keep_weight_paths = {str(w.get("weight_relpath") or "").replace("\\", "/").lower() for w in remain_weights}

        removed_ok_ids: set[str] = set()
        failed_files: list[str] = []
        for w in to_remove:
            wid = str(w.get("id") or "")
            rel = str(w.get("weight_relpath") or "")
            rel_norm = rel.replace("\\", "/").lower()
            fp = self._catalog_value_to_path(rel)
            if rel_norm in keep_weight_paths:
                removed_ok_ids.add(wid)
                continue
            if not fp.exists():
                removed_ok_ids.add(wid)
                continue
            try:
                fp.unlink(missing_ok=True)
                removed_ok_ids.add(wid)
            except Exception as exc:
                self._log(f"WARN: no se pudo borrar {fp.name} ({exc})")
                failed_files.append(str(fp))

        if removed_ok_ids:
            new_weights = [w for w in all_weights if str(w.get("id")) not in removed_ok_ids]
            self.catalog_data["weights"] = new_weights

            sizes_left = sorted(
                {
                    str(w.get("size_label") or "")
                    for w in new_weights
                    if str(w.get("model_id") or "") == model_id and str(w.get("size_label") or "") in SIZE_CANONICAL
                },
                key=lambda s: SIZE_CANONICAL.index(s),
            )
            for m in self.catalog_data.get("models", []):
                if str(m.get("id")) != model_id:
                    continue
                m["status"] = "active" if sizes_left else "incomplete"
                current_default = _normalize_size_label(str(m.get("default_size") or ""))
                if current_default not in sizes_left:
                    m["default_size"] = sizes_left[0] if sizes_left else ""
                m["updated_at"] = _now_iso()
                break

            self._write_catalog()

        self._refresh_model_selector()
        if failed_files:
            preview = "\n".join(failed_files[:6])
            more = "\n..." if len(failed_files) > 6 else ""
            messagebox.showwarning(
                "Eliminar",
                "Algunos pesos no se pudieron borrar del disco.\n"
                "Si siguen en la carpeta de modelos, pueden reaparecer al refrescar.\n\n"
                f"{preview}{more}",
            )

    def _register_best_to_catalog(self, model_id: str, size_label: str, best_path: Path, silent: bool = True) -> bool:
        if not model_id or not size_label or not best_path.exists():
            return False
        model_entry = self._find_model_by_id(model_id)
        if model_entry is None:
            return False
        ok, err = self._validate_model_file(best_path, "segment")
        if not ok:
            if not silent:
                messagebox.showerror("Validación estricta", f"No se pudo validar best.pt.\nDetalle: {err}")
            else:
                self._log(f"WARN: no se pudo validar best.pt para catálogo ({err})")
            return False
        if not _is_catalog_weight_allowed_for_model(model_entry, best_path):
            detail = (
                f"El checkpoint no es de segmentación para el modelo '{model_entry.get('display_name')}'."
            )
            if not silent:
                messagebox.showerror("Validación estricta", detail)
            else:
                self._log(f"WARN: best.pt excluido del catálogo ({detail})")
            return False

        size = _normalize_size_label(size_label)
        if not size:
            return False
        weights = self._catalog_weights()
        weights = [w for w in weights if not (str(w.get("model_id")) == model_id and str(w.get("size_label")) == size)]
        weights.append(self._build_weight_entry(model_id, size, self._path_to_catalog_value(best_path)))
        self.catalog_data["weights"] = weights
        for m in self.catalog_data.get("models", []):
            if str(m.get("id")) == model_id:
                m["status"] = "active"
                m["default_size"] = size
                m["updated_at"] = _now_iso()
                break
        self._write_catalog()
        self._refresh_model_selector()
        return True

    def _register_arena_result_model(
        self,
        source_model_id: str,
        source_model_name: str,
        size_label: str,
        best_path: Path,
        run_dir: str,
    ) -> str:
        if not best_path.exists():
            return ""
        ok, err = self._validate_model_file(best_path, "segment")
        if not ok:
            self._log(f"WARN: Arena no pudo registrar best.pt en catálogo ({err})")
            return ""

        size = _normalize_size_label(size_label)
        if not size:
            return ""
        rel_best = self._path_to_catalog_value(best_path)
        rel_best_norm = rel_best.replace("\\", "/").lower()
        for weight in self._catalog_weights():
            if str(weight.get("weight_relpath") or "").replace("\\", "/").lower() != rel_best_norm:
                continue
            model_entry = self._find_model_by_id(str(weight.get("model_id") or ""))
            if model_entry is not None:
                return str(model_entry.get("display_name") or "")
            return ""

        source_model = self._find_model_by_id(source_model_id) or {}
        version_label = str(source_model.get("version_label") or "")
        run_name = self._arena_sanitize_component(Path(run_dir).name or best_path.parent.parent.name or best_path.stem, 48)
        base_name = self._arena_sanitize_component(
            source_model_name or str(source_model.get("display_name") or "arena-model"),
            42,
        )
        display_name = f"{base_name}-arena-{run_name}"
        existing_names = {str(m.get("display_name") or "").lower() for m in self._catalog_models()}
        if display_name.lower() in existing_names:
            suffix = str(best_path.parent.parent.name or best_path.parent.name or uuid.uuid4().hex[:8]).lower()
            display_name = f"{display_name}-{self._arena_sanitize_component(suffix, 18)}"

        model_entry = self._normalize_catalog_entry(
            {
                "id": uuid.uuid4().hex,
                "display_name": display_name,
                "task": "segment",
                "version_label": version_label,
                "entrypoint_type": "pt",
                "entrypoint_relpath": "",
                "status": "active",
                "default_size": size,
                "last_used_at": "",
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
        )
        models = self._catalog_models()
        models.append(model_entry)
        weights = self._catalog_weights()
        weights.append(self._build_weight_entry(str(model_entry.get("id") or ""), size, rel_best))
        self.catalog_data["models"] = models
        self.catalog_data["weights"] = weights
        self.catalog_by_id = {str(e.get("id")): e for e in models}
        self.weight_by_id = {str(e.get("id")): e for e in weights}
        self._write_catalog()
        self._refresh_model_selector()
        return str(model_entry.get("display_name") or "")

    def _make_widgets(self):
        container = ttk.Frame(self)
        container.pack(fill="both", expand=True)
        self._main_scroll_canvas = tk.Canvas(container, highlightthickness=0)
        self._main_scroll_canvas.pack(side="left", fill="both", expand=True)
        self._main_scrollbar = ttk.Scrollbar(container, orient="vertical", command=self._main_scroll_canvas.yview)
        self._main_scrollbar.pack(side="right", fill="y")
        self._main_scroll_canvas.configure(yscrollcommand=self._main_scrollbar.set)
        self._main_scroll_inner = ttk.Frame(self._main_scroll_canvas)
        self._main_scroll_window = self._main_scroll_canvas.create_window((0, 0), window=self._main_scroll_inner, anchor="nw")
        self._main_scroll_inner.bind("<Configure>", lambda _e: self._main_scroll_canvas.configure(scrollregion=self._main_scroll_canvas.bbox("all")))
        self._main_scroll_canvas.bind(
            "<Configure>",
            lambda e: self._main_scroll_canvas.itemconfigure(self._main_scroll_window, width=e.width),
        )
        self._bind_main_mousewheel()

        nb = ttk.Notebook(self._main_scroll_inner)
        nb.pack(fill="both", expand=True)

        # --- Paso 1: Datos
        f1 = ttk.Frame(nb)
        nb.add(f1, text="1) Datos")

        self.var_json = tk.StringVar()
        self.var_imgs = tk.StringVar()
        self.var_negs = tk.StringVar()
        self.var_dataset_task = tk.StringVar(value="")
        self.var_yaml = tk.StringVar()
        self.var_classes = tk.StringVar(value="[]")
        self.var_val_split = tk.DoubleVar(value=0.2)
        import random
        self.var_seed = tk.IntVar(value=random.randint(1, 1000000))
        self.var_last_run = tk.StringVar(value="")

        # Modo de datos (unico)
        row = 0
        mode_frm = ttk.LabelFrame(f1, text="Modo de datos")
        mode_frm.grid(row=row, column=0, columnspan=2, sticky="ew", padx=6, pady=(8, 4))
        self._pack_label_with_tip(
            mode_frm,
            text="COCO",
            key="trainer.data.mode_coco",
        ).pack(side="left", padx=(8, 8), pady=4)

        # Bloque JSON + imagenes
        row += 1
        frm2 = ttk.LabelFrame(f1, text="Datos de Label Studio (JSON/NDJSON + carpeta de imagenes)")
        frm2.grid(row=row, column=0, columnspan=2, sticky="ew", padx=6, pady=10)
        frm2.columnconfigure(0, weight=1)
        self._grid_label_with_tip(frm2, text="JSON/NDJSON", key="trainer.data.json_path", row=0, column=0, sticky="w", padx=6, pady=2)
        ttk.Entry(frm2, textvariable=self.var_json, width=70).grid(row=1, column=0, padx=6, sticky="w")
        self._pack_button_with_tip(
            frm2,
            text="Examinar",
            command=lambda: self._pick_file(self.var_json),
            key="trainer.data.browse_json",
        ).grid(row=1, column=1, padx=4, sticky="w")
        self._pack_button_with_tip(
            frm2,
            text="Cargar etiquetas",
            command=self._load_labels_from_json,
            key="trainer.data.load_labels",
        ).grid(row=1, column=2, padx=4, sticky="w")
        
        self._grid_label_with_tip(frm2, text="Carpeta de imagenes", key="trainer.data.images_dir", row=2, column=0, sticky="w", padx=6, pady=2)
        ttk.Entry(frm2, textvariable=self.var_imgs, width=70).grid(row=3, column=0, padx=6, sticky="w")
        self._pack_button_with_tip(
            frm2,
            text="Examinar",
            command=lambda: self._pick_dir(self.var_imgs),
            key="trainer.data.browse_images",
        ).grid(row=3, column=1, padx=4, sticky="w")
        
        # New Negatives row
        self._grid_label_with_tip(frm2, text="Carpeta Negativos (Opcional)", key="trainer.data.negatives_dir", row=4, column=0, sticky="w", padx=6, pady=2)
        ttk.Entry(frm2, textvariable=self.var_negs, width=70).grid(row=5, column=0, padx=6, sticky="w")
        self._pack_button_with_tip(
            frm2,
            text="Examinar",
            command=lambda: self._pick_dir(self.var_negs),
            key="trainer.data.browse_negatives",
        ).grid(row=5, column=1, padx=4, sticky="w")

        # Filtros y Split
        row += 1
        filt = ttk.LabelFrame(f1, text="Configuracion Dataset")
        filt.grid(row=row, column=0, columnspan=2, sticky="ew", padx=6, pady=8)
        filt.columnconfigure(0, weight=1)
        
        self.var_geom_brush = tk.BooleanVar(value=False)
        self.var_geom_poly = tk.BooleanVar(value=True)
        self.var_geom_both = tk.BooleanVar(value=False)
        gfrm = ttk.Frame(filt)
        gfrm.grid(row=0, column=0, sticky="w", padx=6, pady=6)
        self._pack_label_with_tip(gfrm, text="Geometrias:", key="trainer.data.geoms").pack(side="left", padx=(0, 4))
        self._pack_check_with_tip(gfrm, text="Brush", variable=self.var_geom_brush, key="trainer.data.geoms_brush").pack(side="left", padx=4)
        self._pack_check_with_tip(gfrm, text="Polygon", variable=self.var_geom_poly, key="trainer.data.geoms_polygon").pack(side="left", padx=4)
        self._pack_check_with_tip(gfrm, text="Both", variable=self.var_geom_both, key="trainer.data.geoms_both").pack(side="left", padx=4)
        
        sfrm = ttk.Frame(filt)
        sfrm.grid(row=0, column=1, sticky="w", padx=20, pady=6)
        self._pack_label_with_tip(sfrm, text="Val Split:", key="trainer.data.val_split").pack(side="left")
        ttk.Entry(sfrm, textvariable=self.var_val_split, width=5).pack(side="left", padx=4)
        self._pack_label_with_tip(sfrm, text="Seed:", key="trainer.data.seed").pack(side="left", padx=(10, 0))
        ttk.Entry(sfrm, textvariable=self.var_seed, width=6).pack(side="left", padx=4)
        ttk.Label(sfrm, text="Split: random").pack(side="left", padx=(10, 0))

        # Labels checkbox
        self._grid_label_with_tip(filt, text="Etiquetas (selecciona):", key="trainer.data.labels_select", row=1, column=0, sticky="w", padx=6, pady=2)
        labwrap = ttk.Frame(filt)
        labwrap.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=6, pady=(0,6))
        self._labels_canvas = tk.Canvas(labwrap, height=120)
        self._labels_vsb = ttk.Scrollbar(labwrap, orient="vertical", command=self._labels_canvas.yview)
        self._labels_inner = ttk.Frame(self._labels_canvas)
        self._labels_inner.bind("<Configure>", lambda e: self._labels_canvas.configure(scrollregion=self._labels_canvas.bbox("all")))
        self._labels_canvas.create_window((0, 0), window=self._labels_inner, anchor="nw")
        self._labels_canvas.configure(yscrollcommand=self._labels_vsb.set)
        self._labels_canvas.pack(side="left", fill="both", expand=True)
        self._labels_vsb.pack(side="right", fill="y")
        self.lab_chk_vars = {}
        self.var_label_counts_json = tk.StringVar(value="Conteo etiquetas en JSON: -")
        self.var_label_counts_dataset = tk.StringVar(value="Conteo etiquetas en dataset YOLO: -")
        ttk.Label(
            filt,
            textvariable=self.var_label_counts_json,
            foreground="#1f6feb",
            justify="left",
            wraplength=1020,
        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=6, pady=(2, 1))
        ttk.Label(
            filt,
            textvariable=self.var_label_counts_dataset,
            foreground="#8b8000",
            justify="left",
            wraplength=1020,
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 4))
        
        row += 1
        self._pack_button_with_tip(
            f1,
            text="Preparar dataset",
            command=self._prepare_dataset,
            key="trainer.data.prepare_dataset",
        ).grid(row=row, column=0, sticky="w", padx=6, pady=8)
        row += 1
        ttk.Label(f1, textvariable=self.var_yaml, foreground="green").grid(row=row, column=0, sticky="w", padx=6)
        row += 1
        ttk.Label(f1, textvariable=self.var_dataset_task, foreground="#8b8000").grid(row=row, column=0, sticky="w", padx=6, pady=(0, 6))

        # --- Paso 2: Entrenar
        f2 = ttk.Frame(nb)
        nb.add(f2, text="2) Entrenar")
        self.var_imgsz = tk.IntVar(value=1280)
        self.var_train_imgsz_w = tk.IntVar(value=1280)
        self.var_train_imgsz_h = tk.IntVar(value=1280)
        self.var_train_rect = tk.BooleanVar(value=False)
        self.var_epochs = tk.IntVar(value=120)
        self.var_device = tk.StringVar(value="0")
        self.var_version = tk.StringVar(value="-")
        self.var_size = tk.StringVar(value="-")
        self.var_model_search = tk.StringVar(value="")
        self.var_model_choice = tk.StringVar(value="")
        self.var_model_task_info = tk.StringVar(value="Modelo: (sin seleccionar)")
        self.var_batch = tk.StringVar(value="-1") # Allow text
        self.var_workers = tk.IntVar(value=_default_gpu_workers())
        self.var_run_dir = tk.StringVar()
        self.var_mask_ratio = tk.IntVar(value=2)
        self.var_overlap_mask = tk.BooleanVar(value=False)
        self.var_aug_preset = tk.StringVar(value="Industrial")
        self.var_early_stop = tk.BooleanVar(value=False)
        self.var_patience = tk.IntVar(value=10)
        self.var_engine_auto_export = tk.BooleanVar(value=False)
        self.var_engine_imgsz_mode = tk.StringVar(value="Cuadrado (lado largo)")
        self.var_engine_imgsz_w = tk.IntVar(value=1280)
        self.var_engine_imgsz_h = tk.IntVar(value=1080)
        self.var_engine_dynamic = tk.BooleanVar(value=False)
        self.var_engine_fp16 = tk.BooleanVar(value=True)
        self.var_engine_device = tk.StringVar(value=self.var_device.get())
        self.var_engine_ckpt = tk.StringVar(value="")
        self.var_export_out = tk.StringVar(value="")
        self.var_arena_root = tk.StringVar(value="")
        self.var_arena_status = tk.StringVar(value="Arena: inactivo")
        self.var_arena_counts = tk.StringVar(value="Pendientes: 0 | Actual: - | OK: 0 | Fallos: 0")

        for i in range(6):
            f2.columnconfigure(i, weight=1 if i in (0, 1, 2) else 0)

        row = 0
        model_frm = ttk.LabelFrame(f2, text="Modelo")
        model_frm.grid(row=row, column=0, columnspan=6, sticky="ew", padx=6, pady=(6, 4))
        model_frm.columnconfigure(3, weight=1)
        self._grid_label_with_tip(model_frm, text="Buscar", key="trainer.train.model_search", row=0, column=0, sticky="w", padx=6, pady=2)
        ent_search = ttk.Entry(model_frm, textvariable=self.var_model_search, width=18)
        ent_search.grid(row=0, column=1, padx=4, pady=2, sticky="w")
        ent_search.bind("<KeyRelease>", lambda _e: self._refresh_model_selector())
        self._grid_label_with_tip(model_frm, text="Modelo", key="trainer.train.model_selector", row=0, column=2, sticky="w", padx=6, pady=2)
        self.cb_model = ttk.Combobox(model_frm, textvariable=self.var_model_choice, state="readonly", width=55)
        self.cb_model.grid(row=0, column=3, padx=4, pady=2, sticky="ew")
        self.cb_model.bind("<<ComboboxSelected>>", self._on_model_selected)
        self.var_weight_choice = tk.StringVar(value="")
        self._grid_label_with_tip(model_frm, text="Peso", key="trainer.train.weight_selector", row=0, column=4, sticky="w", padx=6, pady=2)
        self.cb_weight = ttk.Combobox(model_frm, textvariable=self.var_weight_choice, state="readonly", width=8)
        self.cb_weight.grid(row=0, column=5, padx=4, pady=2, sticky="w")
        self.cb_weight.bind("<<ComboboxSelected>>", self._on_weight_selected)

        actions_frm = ttk.Frame(model_frm)
        actions_frm.grid(row=1, column=0, columnspan=6, sticky="w", padx=6, pady=2)
        self._pack_button_with_tip(actions_frm, text="Refrescar", command=self._refresh_model_selector, key="trainer.train.model_refresh").pack(side="left", padx=(0, 4))
        self._pack_button_with_tip(actions_frm, text="Importar", command=self._import_models_local, key="trainer.train.model_import").pack(side="left", padx=4)
        self._pack_button_with_tip(actions_frm, text="Carpeta Modelos", command=self._open_models_folder, key="trainer.train.model_open_folder").pack(side="left", padx=4)
        self._pack_button_with_tip(actions_frm, text="Editar nombre", command=self._rename_selected_model, key="trainer.train.model_rename").pack(side="left", padx=4)
        self._pack_button_with_tip(actions_frm, text="Eliminar", command=self._delete_selected_model, key="trainer.train.model_delete").pack(side="left", padx=4)
        self._pack_button_with_tip(actions_frm, text="Instalar deps", command=self._install_deps_async, key="trainer.setup.install_deps").pack(side="left", padx=4)
        ttk.Label(model_frm, textvariable=self.var_model_task_info, foreground="#1f6feb").grid(row=2, column=0, columnspan=6, sticky="w", padx=6, pady=(0, 4))

        row = 1
        params_frm = ttk.LabelFrame(f2, text="Parametros de entrenamiento")
        params_frm.grid(row=row, column=0, columnspan=6, sticky="ew", padx=6, pady=(2, 4))
        params_frm.columnconfigure(0, weight=1)
        params_frm.columnconfigure(1, weight=1)
        params_frm.columnconfigure(2, weight=1)

        col_img = ttk.Frame(params_frm)
        col_img.grid(row=0, column=0, sticky="nsew", padx=8, pady=4)
        col_run = ttk.Frame(params_frm)
        col_run.grid(row=0, column=1, sticky="nsew", padx=8, pady=4)
        col_misc = ttk.Frame(params_frm)
        col_misc.grid(row=0, column=2, sticky="nsew", padx=8, pady=4)

        self._grid_label_with_tip(col_img, text="imgsz", key="trainer.train.imgsz", row=0, column=0, sticky="w", padx=2, pady=2)
        self._train_ent_imgsz = ttk.Entry(col_img, textvariable=self.var_imgsz, width=8)
        self._train_ent_imgsz.grid(row=0, column=1, padx=2, pady=2, sticky="w")
        self._train_lbl_w = ttk.Label(col_img, text="Ancho:")
        self._train_ent_w = ttk.Entry(col_img, textvariable=self.var_train_imgsz_w, width=7)
        self._train_lbl_h = ttk.Label(col_img, text="Alto:")
        self._train_ent_h = ttk.Entry(col_img, textvariable=self.var_train_imgsz_h, width=7)
        self._pack_check_with_tip(
            col_img,
            text="rect",
            variable=self.var_train_rect,
            key="trainer.train.rect_train",
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=2, pady=2)

        def _toggle_train_imgsz_mode(*_args):
            is_rect = bool(self.var_train_rect.get())
            if is_rect:
                self._train_ent_imgsz.grid_remove()
                self._train_lbl_w.grid(row=0, column=1, padx=(2, 2), pady=2, sticky="w")
                self._train_ent_w.grid(row=0, column=2, padx=(0, 4), pady=2, sticky="w")
                self._train_lbl_h.grid(row=0, column=3, padx=(2, 2), pady=2, sticky="w")
                self._train_ent_h.grid(row=0, column=4, padx=(0, 2), pady=2, sticky="w")
            else:
                self._train_lbl_w.grid_remove()
                self._train_ent_w.grid_remove()
                self._train_lbl_h.grid_remove()
                self._train_ent_h.grid_remove()
                self._train_ent_imgsz.grid(row=0, column=1, padx=2, pady=2, sticky="w")

        self.var_train_rect.trace_add("write", _toggle_train_imgsz_mode)
        _toggle_train_imgsz_mode()
        self._grid_label_with_tip(col_img, text="batch", key="trainer.train.batch", row=2, column=0, sticky="w", padx=2, pady=2)
        ttk.Entry(col_img, textvariable=self.var_batch, width=8).grid(row=2, column=1, padx=2, pady=2, sticky="w")
        ttk.Label(col_img, text="(int/-1/0.7)").grid(row=2, column=2, sticky="w", padx=(4, 0))

        self._grid_label_with_tip(col_run, text="epochs", key="trainer.train.epochs", row=0, column=0, sticky="w", padx=2, pady=2)
        ttk.Entry(col_run, textvariable=self.var_epochs, width=8).grid(row=0, column=1, padx=2, pady=2, sticky="w")
        self._grid_label_with_tip(col_run, text="workers", key="trainer.train.workers", row=1, column=0, sticky="w", padx=2, pady=2)
        ttk.Entry(col_run, textvariable=self.var_workers, width=8).grid(row=1, column=1, padx=2, pady=2, sticky="w")
        self._grid_label_with_tip(col_run, text="device", key="trainer.train.device", row=2, column=0, sticky="w", padx=2, pady=2)
        ttk.Entry(col_run, textvariable=self.var_device, width=8).grid(row=2, column=1, padx=2, pady=2, sticky="w")
        self.var_aug_preset.set("Industrial")
        self._pack_button_with_tip(
            col_run,
            text="Low VRAM",
            command=self._apply_low_vram,
            key="trainer.train.preset_low_vram",
        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=2, pady=(4, 2))

        self._grid_label_with_tip(col_misc, text="Ver.", key="trainer.train.version", row=0, column=0, sticky="w", padx=2, pady=2)
        self.ent_ver = ttk.Entry(col_misc, textvariable=self.var_version, width=8, state="readonly")
        self.ent_ver.grid(row=0, column=1, padx=2, pady=2, sticky="w")
        self._grid_label_with_tip(col_misc, text="Size", key="trainer.train.size", row=1, column=0, sticky="w", padx=2, pady=2)
        self.ent_size = ttk.Entry(col_misc, textvariable=self.var_size, width=8, state="readonly")
        self.ent_size.grid(row=1, column=1, padx=2, pady=2, sticky="w")
        self._grid_label_with_tip(col_misc, text="mask_ratio", key="trainer.train.mask_ratio", row=2, column=0, sticky="w", padx=2, pady=2)
        self.ent_mask_ratio = ttk.Entry(col_misc, textvariable=self.var_mask_ratio, width=8)
        self.ent_mask_ratio.grid(row=2, column=1, padx=2, pady=2, sticky="w")
        self.frm_overlap_mask = self._pack_check_with_tip(
            col_misc,
            text="overlap_mask",
            variable=self.var_overlap_mask,
            key="trainer.train.overlap_mask",
        )
        self.frm_overlap_mask.grid(row=3, column=0, columnspan=2, sticky="w", padx=2, pady=2)

        es_frm = ttk.Frame(col_misc)
        es_frm.grid(row=4, column=0, columnspan=2, sticky="w", padx=2, pady=2)
        self._pack_check_with_tip(es_frm, text="Early stop", variable=self.var_early_stop, key="trainer.train.early_stop").pack(side="left")
        ttk.Label(es_frm, text="Patience:").pack(side="left", padx=(6, 2))
        self.pat_ent = ttk.Entry(es_frm, textvariable=self.var_patience, width=5)
        self.pat_ent.pack(side="left")

        def on_es_toggle(*_args):
            try:
                self.pat_ent.config(state="normal" if self.var_early_stop.get() else "disabled")
            except Exception:
                pass

        self.var_early_stop.trace_add("write", on_es_toggle)
        on_es_toggle()

        row = 2
        control_frm = ttk.LabelFrame(f2, text="Salida y control")
        control_frm.grid(row=row, column=0, columnspan=6, sticky="ew", padx=6, pady=(2, 4))
        control_frm.columnconfigure(1, weight=1)
        control_frm.columnconfigure(3, weight=0)

        self._grid_label_with_tip(control_frm, text="Run dir", key="trainer.train.run_dir", row=0, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(control_frm, textvariable=self.var_run_dir).grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        self._pack_button_with_tip(
            control_frm,
            text="...",
            command=self._pick_run_dir,
            key="trainer.train.browse_run_dir",
        ).grid(row=0, column=2, sticky="w", padx=4, pady=2)

        train_wrap = ttk.Frame(control_frm)
        train_wrap.grid(row=0, column=3, rowspan=2, sticky="e", padx=(12, 6), pady=2)
        self.btn_train = ttk.Button(
            train_wrap,
            text="ENTRENAR MODELO",
            style="TrainCTA.TButton",
            command=self._train_async,
            width=20,
        )
        self.btn_train.pack(side="left")
        if InfoIcon is not None:
            try:
                InfoIcon(train_wrap, key="trainer.train.start").pack(side="left", padx=(6, 0))
            except Exception:
                pass

        self.var_time_epoch = tk.StringVar(value="")
        self.var_eta = tk.StringVar(value="")
        info_frm = ttk.Frame(control_frm)
        info_frm.grid(row=1, column=0, columnspan=3, sticky="ew", padx=8, pady=(2, 2))
        ttk.Label(info_frm, textvariable=self.var_last_run, foreground="green").pack(side="left")
        ttk.Label(info_frm, textvariable=self.var_time_epoch, foreground="blue", font=("", 9, "bold")).pack(side="left", padx=(20, 10))
        ttk.Label(info_frm, textvariable=self.var_eta, foreground="#6a1b9a", font=("", 9, "bold")).pack(side="left", padx=10)

        engine_frm = ttk.LabelFrame(control_frm, text="Export .engine")
        engine_frm.grid(row=2, column=0, columnspan=4, sticky="ew", padx=8, pady=(2, 4))

        engine_top = ttk.Frame(engine_frm)
        engine_top.pack(fill="x", padx=6, pady=(4, 2))
        self._pack_check_with_tip(
            engine_top,
            text="Exportar .engine al terminar",
            variable=self.var_engine_auto_export,
            key="trainer.train.engine_auto_export",
        ).pack(side="left", padx=(0, 8))
        self.btn_export_now = ttk.Button(engine_top, text="Exportar .engine ahora", command=self._export_engine_now)
        self.btn_export_now.pack(side="left", padx=(0, 8))
        if InfoIcon is not None:
            try:
                InfoIcon(engine_top, key="trainer.train.engine_export_now").pack(side="left", padx=(0, 10))
            except Exception:
                pass
        ttk.Label(engine_top, textvariable=self.var_export_out, foreground="green").pack(side="left", padx=(6, 0))

        engine_ckpt = ttk.Frame(engine_frm)
        engine_ckpt.pack(fill="x", padx=6, pady=(0, 2))
        self._pack_label_with_tip(engine_ckpt, text="Checkpoint .pt:", key="trainer.train.engine_ckpt_path").pack(side="left")
        ttk.Entry(engine_ckpt, textvariable=self.var_engine_ckpt).pack(side="left", fill="x", expand=True, padx=4)
        self._pack_button_with_tip(
            engine_ckpt,
            text="Examinar",
            command=self._pick_engine_ckpt,
            key="trainer.train.engine_ckpt_browse",
        ).pack(side="left", padx=(2, 0))

        engine_sz = ttk.Frame(engine_frm)
        engine_sz.pack(fill="x", padx=6, pady=2)
        self._pack_label_with_tip(engine_sz, text="imgsz engine:", key="trainer.train.engine_imgsz").pack(side="left")
        ttk.Combobox(
            engine_sz,
            textvariable=self.var_engine_imgsz_mode,
            values=["Cuadrado (lado largo)", "Rectangular (ancho x alto)"],
            state="readonly",
            width=22,
        ).pack(side="left", padx=4)
        ttk.Label(engine_sz, text="Ancho:").pack(side="left", padx=(6, 2))
        ttk.Entry(engine_sz, textvariable=self.var_engine_imgsz_w, width=7).pack(side="left")
        self._engine_lbl_h = ttk.Label(engine_sz, text="Alto:")
        self._engine_lbl_h.pack(side="left", padx=(6, 2))
        self._engine_ent_h = ttk.Entry(engine_sz, textvariable=self.var_engine_imgsz_h, width=7)
        self._engine_ent_h.pack(side="left")

        def _toggle_engine_imgsz_mode(*_args):
            is_rect = "Rectangular" in self.var_engine_imgsz_mode.get()
            if is_rect:
                self._engine_lbl_h.pack(side="left", padx=(6, 2))
                self._engine_ent_h.pack(side="left")
            else:
                self._engine_lbl_h.pack_forget()
                self._engine_ent_h.pack_forget()

        self.var_engine_imgsz_mode.trace_add("write", _toggle_engine_imgsz_mode)
        _toggle_engine_imgsz_mode()

        engine_opts = ttk.Frame(engine_frm)
        engine_opts.pack(fill="x", padx=6, pady=(2, 6))
        self._pack_check_with_tip(
            engine_opts,
            text="Dynamic shapes",
            variable=self.var_engine_dynamic,
            key="trainer.train.engine_dynamic",
        ).pack(side="left", padx=(0, 10))
        self._pack_check_with_tip(
            engine_opts,
            text="FP16",
            variable=self.var_engine_fp16,
            key="trainer.train.engine_fp16",
        ).pack(side="left", padx=(0, 10))
        self._pack_label_with_tip(engine_opts, text="device:", key="trainer.train.engine_device").pack(side="left")
        ttk.Entry(engine_opts, textvariable=self.var_engine_device, width=6).pack(side="left", padx=4)

        arena_frm = ttk.LabelFrame(control_frm, text="Modo Arena")
        arena_frm.grid(row=3, column=0, columnspan=4, sticky="ew", padx=8, pady=(2, 4))
        arena_frm.columnconfigure(1, weight=1)

        self._grid_label_with_tip(arena_frm, text="Ruta base", key="trainer.train.arena_root", row=0, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(arena_frm, textvariable=self.var_arena_root).grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        self._pack_button_with_tip(
            arena_frm,
            text="Examinar",
            command=self._arena_pick_root_dir,
            key="trainer.train.arena_root",
        ).grid(row=0, column=2, sticky="w", padx=4, pady=2)

        arena_btns = ttk.Frame(arena_frm)
        arena_btns.grid(row=1, column=0, columnspan=3, sticky="w", padx=4, pady=(0, 2))
        self.btn_arena_add = ttk.Button(arena_btns, text="Añadir par actual", command=self._arena_add_current_pair)
        self.btn_arena_add.pack(side="left", padx=(0, 4))
        if InfoIcon is not None:
            try:
                InfoIcon(arena_btns, key="trainer.train.arena_add_pair").pack(side="left", padx=(0, 10))
            except Exception:
                pass
        self.btn_arena_remove = ttk.Button(arena_btns, text="Quitar", command=self._arena_remove_selected_pairs)
        self.btn_arena_remove.pack(side="left", padx=2)
        self.btn_arena_up = ttk.Button(arena_btns, text="Subir", command=lambda: self._arena_move_selected(-1))
        self.btn_arena_up.pack(side="left", padx=2)
        self.btn_arena_down = ttk.Button(arena_btns, text="Bajar", command=lambda: self._arena_move_selected(1))
        self.btn_arena_down.pack(side="left", padx=2)
        self.btn_arena_clear = ttk.Button(arena_btns, text="Limpiar", command=self._arena_clear_queue)
        self.btn_arena_clear.pack(side="left", padx=2)
        self.btn_arena_start = ttk.Button(arena_btns, text="Iniciar Arena", command=self._arena_start_session)
        self.btn_arena_start.pack(side="left", padx=(10, 4))
        if InfoIcon is not None:
            try:
                InfoIcon(arena_btns, key="trainer.train.arena_start").pack(side="left", padx=(0, 10))
            except Exception:
                pass
        self.btn_arena_stop = ttk.Button(arena_btns, text="Detener al terminar iteración", command=self._arena_request_stop)
        self.btn_arena_stop.pack(side="left", padx=2)
        if InfoIcon is not None:
            try:
                InfoIcon(arena_btns, key="trainer.train.arena_stop").pack(side="left", padx=(6, 0))
            except Exception:
                pass

        arena_tbl_wrap = ttk.Frame(arena_frm)
        arena_tbl_wrap.grid(row=2, column=0, columnspan=3, sticky="nsew", padx=4, pady=(2, 2))
        arena_frm.rowconfigure(2, weight=1)
        self.arena_tree = ttk.Treeview(
            arena_tbl_wrap,
            columns=("idx", "model", "weight", "status", "attempts"),
            show="headings",
            height=5,
            selectmode="extended",
        )
        self.arena_tree.heading("idx", text="#")
        self.arena_tree.heading("model", text="Modelo")
        self.arena_tree.heading("weight", text="Peso")
        self.arena_tree.heading("status", text="Estado")
        self.arena_tree.heading("attempts", text="Intentos")
        self.arena_tree.column("idx", width=40, anchor="center")
        self.arena_tree.column("model", width=260, anchor="w")
        self.arena_tree.column("weight", width=70, anchor="center")
        self.arena_tree.column("status", width=110, anchor="center")
        self.arena_tree.column("attempts", width=90, anchor="center")
        self.arena_tree.pack(side="left", fill="both", expand=True)
        arena_scroll = ttk.Scrollbar(arena_tbl_wrap, orient="vertical", command=self.arena_tree.yview)
        arena_scroll.pack(side="right", fill="y")
        self.arena_tree.configure(yscrollcommand=arena_scroll.set)

        arena_info = ttk.Frame(arena_frm)
        arena_info.grid(row=3, column=0, columnspan=3, sticky="ew", padx=4, pady=(0, 2))
        ttk.Label(arena_info, textvariable=self.var_arena_status, foreground="#1f6feb").pack(side="left")
        ttk.Label(arena_info, textvariable=self.var_arena_counts, foreground="#8b8000").pack(side="left", padx=(20, 0))
        if InfoIcon is not None:
            try:
                InfoIcon(arena_info, key="trainer.train.arena_queue_edit").pack(side="left", padx=(8, 0))
                InfoIcon(arena_info, key="trainer.train.arena_watchdog").pack(side="left", padx=(8, 0))
                InfoIcon(arena_info, key="trainer.train.arena_ranking").pack(side="left", padx=(8, 0))
            except Exception:
                pass
        self._arena_refresh_queue_view()
        self._arena_refresh_controls()

        row = 3
        self.plot_frame = ttk.Frame(f2)
        self.plot_frame.grid(row=row, column=0, columnspan=6, sticky="nsew", padx=6, pady=6)
        f2.rowconfigure(row, weight=1)
        f2.columnconfigure(0, weight=1)
        f2.columnconfigure(1, weight=1)
        f2.columnconfigure(2, weight=1)
        self.fig = None
        self.ax_loss = None
        self.ax_map = None
        self.ax_pr = None
        self.canvas = None
        if PLOTS_AVAILABLE and Figure is not None and FigureCanvasTkAgg is not None:
            self.fig = Figure(figsize=(12, 3.5), dpi=90)
            self.ax_loss = self.fig.add_subplot(131)
            self.ax_map = self.fig.add_subplot(132)
            self.ax_pr = self.fig.add_subplot(133)
            self.fig.tight_layout(pad=3.0)

            self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot_frame)
            self.canvas.draw()
            try:
                hdr = ttk.Frame(self.plot_frame)
                hdr.pack(side=tk.TOP, fill=tk.X)
                hdr.columnconfigure(0, weight=1)
                hdr.columnconfigure(1, weight=1)
                hdr.columnconfigure(2, weight=1)
                self._grid_label_with_tip(hdr, text="Perdida (Overfitting)", key="trainer.train.plot_loss", row=0, column=0)
                self._grid_label_with_tip(hdr, text="Rendimiento (mAP)", key="trainer.train.plot_map", row=0, column=1)
                self._grid_label_with_tip(hdr, text="Balance (Falsas alarmas)", key="trainer.train.plot_pr", row=0, column=2)
                self.canvas.get_tk_widget().pack(side=tk.TOP, fill=tk.BOTH, expand=True)
            except Exception:
                pass
            self._reset_plots()
        else:
            warn_txt = "Graficas desactivadas: falta matplotlib/pandas o hay error en la instalacion."
            if PLOT_IMPORT_ERROR:
                warn_txt += f"\nDetalle: {PLOT_IMPORT_ERROR}"
            ttk.Label(
                self.plot_frame,
                text=warn_txt,
                foreground="#b45f06",
                justify="left",
                wraplength=980,
            ).pack(side=tk.TOP, anchor="w", padx=8, pady=8)

        # --- Consola / Logs
        logs_frm = ttk.LabelFrame(self._main_scroll_inner, text="Logs")
        logs_frm.pack(fill="both", expand=False, padx=6, pady=6)

        logs_toolbar = ttk.Frame(logs_frm)
        logs_toolbar.pack(fill="x", padx=4, pady=(4, 2))
        copy_wrap = ttk.Frame(logs_toolbar)
        copy_wrap.pack(side="right")
        ttk.Button(copy_wrap, text="Copiar logs", command=self._copy_logs_to_clipboard).pack(side="left")
        if InfoIcon is not None:
            try:
                InfoIcon(copy_wrap, key="trainer.train.copy_logs").pack(side="left", padx=(6, 0))
            except Exception:
                pass

        txt_wrap = ttk.Frame(logs_frm)
        txt_wrap.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        self.txt = tk.Text(txt_wrap, height=12, wrap="word")
        self.txt.pack(side="left", fill="both", expand=True)
        self.txt.bind("<MouseWheel>", self._on_log_mousewheel, add="+")
        y_scroll = ttk.Scrollbar(txt_wrap, orient="vertical", command=self.txt.yview)
        y_scroll.pack(side="right", fill="y")
        self.txt.configure(yscrollcommand=y_scroll.set)
        try:
            self.txt.tag_configure("log_time", foreground="#6b7280")
            self.txt.tag_configure("log_error", foreground="#b42318")
            self.txt.tag_configure("log_warn", foreground="#b54708")
            self.txt.tag_configure("log_ok", foreground="#067647")
        except Exception:
            pass
        self._refresh_export_button_state()

    def _log(self, s: str):
        if not hasattr(self, "txt"):
            return
        text = str(s).rstrip()
        ts = datetime.now().strftime("%H:%M:%S")
        tag = self._get_log_tag(text)
        try:
            self.txt.insert("end", f"[{ts}] ", ("log_time",))
            if tag:
                self.txt.insert("end", text + "\n", (tag,))
            else:
                self.txt.insert("end", text + "\n")
            self._trim_log_lines(max_lines=3000)
            self.txt.see("end")
        except Exception:
            pass

    def _get_log_tag(self, text: str) -> str:
        up = text.upper()
        if up.startswith("ERROR") or " ERROR" in up:
            return "log_error"
        if "WARN" in up or "OOM" in up:
            return "log_warn"
        if up.startswith("OK") or "TRAIN_DONE" in up or "EXPORT_DONE" in up:
            return "log_ok"
        return ""

    def _trim_log_lines(self, max_lines: int = 3000):
        try:
            total_lines = int(float(self.txt.index("end-1c").split(".")[0]))
            extra = total_lines - max_lines
            if extra > 0:
                self.txt.delete("1.0", f"{extra + 1}.0")
        except Exception:
            pass

    def _copy_logs_to_clipboard(self):
        if not hasattr(self, "txt"):
            return
        content = self.txt.get("1.0", "end-1c").strip()
        if not content:
            messagebox.showinfo("Logs", "No hay logs para copiar.")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(content)
            self.update_idletasks()
            self._log("OK: logs copiados al portapapeles.")
        except Exception as exc:
            messagebox.showerror("Logs", f"No se pudieron copiar los logs.\nDetalle: {exc}")

    def _bind_main_mousewheel(self):
        if not hasattr(self, "_main_scroll_canvas"):
            return
        if getattr(self, "_main_mousewheel_bound", False):
            return
        self.bind_all("<MouseWheel>", self._on_main_mousewheel, add="+")
        self._main_mousewheel_bound = True

    def _unbind_main_mousewheel(self):
        try:
            self.unbind_all("<MouseWheel>")
        except Exception:
            pass
        self._main_mousewheel_bound = False

    def _on_main_mousewheel(self, event):
        try:
            widget = event.widget
            if not widget or str(widget.winfo_toplevel()) != str(self):
                return
            w_class = widget.winfo_class()
            if w_class in ("Listbox", "Text", "Treeview"):
                return
            parent_id = widget.winfo_parent()
            if parent_id:
                parent = widget.nametowidget(parent_id)
                if parent.winfo_class() in ("Listbox", "Text", "Treeview"):
                    return
        except Exception:
            return
        delta = int(-1 * (event.delta / 120))
        if delta and hasattr(self, "_main_scroll_canvas"):
            self._main_scroll_canvas.yview_scroll(delta, "units")

    def _on_log_mousewheel(self, event):
        try:
            self.txt.yview_scroll(int(-1 * (event.delta / 120)), "units")
            return "break"
        except Exception:
            return None

    def _set_export_state(self, in_progress: bool):
        self._export_in_progress = bool(in_progress)
        self._refresh_export_button_state()

    def _refresh_export_button_state(self):
        if not hasattr(self, "btn_export_now"):
            return
        state = "normal"
        if self._training_in_progress or self._export_in_progress or self._arena_running:
            state = "disabled"
        try:
            self.btn_export_now.configure(state=state)
        except Exception:
            pass

    def _set_training_state(self, in_progress: bool):
        self._training_in_progress = bool(in_progress)
        if hasattr(self, "btn_train"):
            try:
                if in_progress:
                    self.btn_train.configure(state="disabled", text="ENTRENANDO...")
                else:
                    if self._arena_running:
                        self.btn_train.configure(state="disabled", text="ENTRENAR MODELO")
                    else:
                        self.btn_train.configure(state="normal", text="ENTRENAR MODELO")
            except Exception:
                pass
        self._arena_refresh_controls()
        self._refresh_export_button_state()

    def _extract_last_run_dir(self) -> str:
        last = self.var_last_run.get().strip()
        if last.lower().startswith("runs dir:"):
            return last.split(":", 1)[1].strip()
        return self._last_completed_run_dir.strip()

    def _build_next_run_dir(self) -> Path:
        base_raw = self.var_run_dir.get().strip()
        if base_raw:
            base_dir = Path(base_raw).expanduser()
        else:
            base_dir = self.project_root / "runs" / "segment"
        if base_dir.suffix:
            base_dir = base_dir.parent
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        stamp = datetime.now().strftime("train_%Y%m%d_%H%M%S")
        candidate = base_dir / stamp
        if not candidate.exists():
            return candidate
        idx = 2
        while True:
            alt = base_dir / f"{stamp}_{idx}"
            if not alt.exists():
                return alt
            idx += 1

    def _arena_pick_root_dir(self):
        p = filedialog.askdirectory()
        if p:
            self.var_arena_root.set(p)
            self._save_ui_state()

    def _arena_sanitize_component(self, value: str, max_len: int = 40) -> str:
        txt = re.sub(r"[<>:\"/\\|?*\x00-\x1F]+", "_", str(value or "").strip())
        txt = re.sub(r"\s+", "_", txt)
        txt = re.sub(r"_+", "_", txt).strip("._ ")
        if not txt:
            txt = "item"
        if len(txt) > max_len:
            txt = txt[:max_len].rstrip("._ ")
        return txt or "item"

    def _arena_capture_queue_item_snapshot(self) -> dict[str, Any]:
        snapshot = self._arena_snapshot_train_params()
        selected_classes = [str(x) for x in self._get_selected_classes() if str(x).strip()]
        snapshot.update(
            {
                "json_path": self.var_json.get().strip(),
                "images_path": self.var_imgs.get().strip(),
                "negatives_path": self.var_negs.get().strip(),
                "selected_classes": sorted(dict.fromkeys(selected_classes), key=lambda x: x.lower()),
                "json_label_counts": dict(self._json_label_counts) if isinstance(self._json_label_counts, dict) else {},
                "prepared_label_stats": dict(self._dataset_label_stats) if isinstance(self._dataset_label_stats, dict) else {},
                "val_split": self._safe_float(self.var_val_split.get(), 0.2),
                "seed": self._safe_int(self.var_seed.get(), 42),
                "geometries": {
                    "brush": bool(self.var_geom_brush.get()),
                    "polygon": bool(self.var_geom_poly.get()),
                    "both": bool(self.var_geom_both.get()),
                },
                "run_dir_requested": self.var_run_dir.get().strip(),
            }
        )
        return snapshot

    def _arena_normalize_item_snapshot(
        self,
        snapshot: dict[str, Any] | None,
        *,
        fallback_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base = dict(fallback_snapshot) if isinstance(fallback_snapshot, dict) else self._arena_capture_queue_item_snapshot()
        if isinstance(snapshot, dict):
            base.update(snapshot)
        geometries = base.get("geometries") if isinstance(base.get("geometries"), dict) else {}
        selected_classes_raw = base.get("selected_classes") if isinstance(base.get("selected_classes"), list) else []
        selected_classes = sorted(
            dict.fromkeys(str(x).strip() for x in selected_classes_raw if str(x).strip()),
            key=lambda x: x.lower(),
        )
        json_label_counts = base.get("json_label_counts") if isinstance(base.get("json_label_counts"), dict) else {}
        prepared_label_stats = base.get("prepared_label_stats") if isinstance(base.get("prepared_label_stats"), dict) else {}
        device_txt = str(base.get("device") or "0").strip()
        engine_device_txt = str(base.get("engine_device") or device_txt).strip()
        rect = bool(base.get("rect", False))
        return {
            "dataset_yaml": str(base.get("dataset_yaml") or "").strip(),
            "json_path": str(base.get("json_path") or "").strip(),
            "images_path": str(base.get("images_path") or "").strip(),
            "negatives_path": str(base.get("negatives_path") or "").strip(),
            "selected_classes": selected_classes,
            "json_label_counts": dict(json_label_counts),
            "prepared_label_stats": dict(prepared_label_stats),
            "val_split": self._safe_float(base.get("val_split"), 0.2),
            "seed": self._safe_int(base.get("seed"), 42),
            "geometries": {
                "brush": bool(geometries.get("brush", False)),
                "polygon": bool(geometries.get("polygon", False)),
                "both": bool(geometries.get("both", False)),
            },
            "imgsz": _coerce_train_imgsz_for_mode(base.get("imgsz"), rect=rect, default=1280),
            "epochs": self._safe_int(base.get("epochs"), 120),
            "device": device_txt,
            "batch": str(base.get("batch") or "-1").strip(),
            "workers": self._safe_int(base.get("workers"), 0),
            "mask_ratio": self._safe_int(base.get("mask_ratio"), 2),
            "overlap_mask": bool(base.get("overlap_mask", False)),
            "aug_preset": str(base.get("aug_preset") or "Industrial"),
            "early_stopping": bool(base.get("early_stopping", False)),
            "patience": self._safe_int(base.get("patience"), 10),
            "rect": rect,
            "engine_auto_export": bool(base.get("engine_auto_export", False)),
            "engine_imgsz_mode": str(base.get("engine_imgsz_mode") or "Cuadrado (lado largo)"),
            "engine_imgsz_w": self._safe_int(base.get("engine_imgsz_w"), 1280),
            "engine_imgsz_h": self._safe_int(base.get("engine_imgsz_h"), 1080),
            "engine_dynamic": bool(base.get("engine_dynamic", False)),
            "engine_fp16": bool(base.get("engine_fp16", True)),
            "engine_device": engine_device_txt,
            "engine_ckpt_path": str(base.get("engine_ckpt_path") or "").strip(),
            "run_dir_requested": str(base.get("run_dir_requested") or "").strip(),
        }

    def _arena_compute_pair_signature(self, model_id: str, weight_id: str, snapshot: dict[str, Any]) -> str:
        payload = {
            "model_id": str(model_id or ""),
            "weight_id": str(weight_id or ""),
            "snapshot": self._arena_normalize_item_snapshot(snapshot, fallback_snapshot={}),
        }
        return hashlib.sha1(_stable_json_dumps(payload).encode("utf-8")).hexdigest()

    def _arena_build_queue_item(
        self,
        raw_item: dict[str, Any],
        *,
        fallback_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = dict(raw_item) if isinstance(raw_item, dict) else {}
        model_id = str(item.get("model_id") or "")
        weight_id = str(item.get("weight_id") or "")
        model = self._find_model_by_id(model_id) if model_id else None
        weight = self._find_weight_by_id(weight_id) if weight_id else None
        snapshot_source = item.get("params_snapshot")
        if not isinstance(snapshot_source, dict):
            legacy_snapshot = item.get("snapshot")
            snapshot_source = legacy_snapshot if isinstance(legacy_snapshot, dict) else None
        snapshot = self._arena_normalize_item_snapshot(snapshot_source, fallback_snapshot=fallback_snapshot)
        signature = self._arena_compute_pair_signature(model_id, weight_id, snapshot)
        item["pair_id"] = str(item.get("pair_id") or uuid.uuid4().hex)
        item["model_id"] = model_id
        item["weight_id"] = weight_id
        item["model_name"] = str((model or {}).get("display_name") or item.get("model_name") or "")
        item["size_label"] = str((weight or {}).get("size_label") or item.get("size_label") or "")
        item["weight_path"] = str((weight or {}).get("weight_relpath") or item.get("weight_path") or "")
        item["status"] = str(item.get("status") or "pending")
        item["train_attempts"] = int(item.get("train_attempts") or 0)
        item["export_attempts"] = int(item.get("export_attempts") or 0)
        item["run_dir"] = str(item.get("run_dir") or "")
        item["started_at"] = str(item.get("started_at") or "")
        item["finished_at"] = str(item.get("finished_at") or "")
        item["error_last"] = str(item.get("error_last") or "")
        item["engine_path"] = str(item.get("engine_path") or "")
        item["report_path"] = str(item.get("report_path") or "")
        item["params_snapshot"] = snapshot
        item["params_signature"] = signature
        return item

    def _arena_sync_queue_item(
        self,
        item: dict[str, Any],
        *,
        fallback_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized = self._arena_build_queue_item(item, fallback_snapshot=fallback_snapshot)
        item.clear()
        item.update(normalized)
        return item

    def _arena_get_item_snapshot(self, item: dict[str, Any]) -> dict[str, Any]:
        fallback_snapshot = self._arena_state.get("snapshot", {}) if isinstance(self._arena_state, dict) else {}
        normalized = self._arena_sync_queue_item(item, fallback_snapshot=fallback_snapshot if isinstance(fallback_snapshot, dict) else None)
        return dict(normalized.get("params_snapshot") or {})

    def _arena_pair_key(self, model_id: str, weight_id: str, params_signature: str = "") -> str:
        return f"{model_id}::{weight_id}::{str(params_signature or '').strip()}"

    def _arena_is_pending_status(self, status: str) -> bool:
        return str(status or "").strip().lower() in {"pending", "pending_export"}

    def _arena_refresh_controls(self):
        is_running = bool(self._arena_running)
        stop_state = "normal" if is_running else "disabled"
        start_state = "disabled" if is_running else "normal"
        if hasattr(self, "btn_arena_start"):
            try:
                self.btn_arena_start.configure(state=start_state)
            except Exception:
                pass
        if hasattr(self, "btn_arena_stop"):
            try:
                self.btn_arena_stop.configure(state=stop_state)
            except Exception:
                pass
        if hasattr(self, "btn_train"):
            try:
                if is_running:
                    self.btn_train.configure(state="disabled", text="ENTRENAR MODELO")
                elif not self._training_in_progress:
                    self.btn_train.configure(state="normal", text="ENTRENAR MODELO")
            except Exception:
                pass
        for attr in ("btn_arena_remove", "btn_arena_up", "btn_arena_down", "btn_arena_clear"):
            btn = getattr(self, attr, None)
            if btn is None:
                continue
            try:
                btn.configure(state="normal")
            except Exception:
                pass
        self._refresh_export_button_state()

    def _arena_sync_status_labels(self):
        pending = sum(1 for it in self._arena_queue if self._arena_is_pending_status(str(it.get("status") or "pending")))
        ok = sum(1 for it in self._arena_queue if str(it.get("status") or "") == "completed")
        fails = sum(1 for it in self._arena_queue if str(it.get("status") or "").startswith("failed"))
        current_txt = "-"
        current = self._arena_get_active_pair()
        if current is not None:
            current_txt = f"{current.get('model_name')} [{str(current.get('size_label') or '').upper()}]"
        self.var_arena_counts.set(f"Pendientes: {pending} | Actual: {current_txt} | OK: {ok} | Fallos: {fails}")
        if self._arena_running:
            phase = self._arena_active_phase or "idle"
            self.var_arena_status.set(f"Arena: ejecutando ({phase})")
        elif self._arena_stop_requested:
            self.var_arena_status.set("Arena: detención solicitada")
        else:
            self.var_arena_status.set("Arena: inactivo")

    def _arena_refresh_queue_view(self):
        if hasattr(self, "arena_tree"):
            try:
                self.arena_tree.delete(*self.arena_tree.get_children())
            except Exception:
                pass
            for idx, item in enumerate(self._arena_queue, start=1):
                pair_id = str(item.get("pair_id") or uuid.uuid4().hex)
                item["pair_id"] = pair_id
                model = str(item.get("model_name") or "")
                weight = str(item.get("size_label") or "").upper()
                status = str(item.get("status") or "pending")
                tries = f"T{int(item.get('train_attempts') or 0)}/E{int(item.get('export_attempts') or 0)}"
                try:
                    self.arena_tree.insert("", "end", iid=pair_id, values=(idx, model, weight, status, tries))
                except Exception:
                    pass
        self._arena_sync_status_labels()

    def _arena_add_current_pair(self):
        model = self._get_selected_model_entry()
        weight = self._get_selected_weight_entry()
        if not model or not weight:
            messagebox.showwarning("Modo Arena", "Selecciona primero un modelo y un peso.")
            return
        try:
            snapshot = self._arena_capture_queue_item_snapshot()
        except Exception as exc:
            messagebox.showerror("Modo Arena", f"No se pudo capturar la configuración actual.\nDetalle: {exc}")
            return
        item = self._arena_build_queue_item(
            {
                "pair_id": uuid.uuid4().hex,
                "model_id": str(model.get("id") or ""),
                "weight_id": str(weight.get("id") or ""),
                "model_name": str(model.get("display_name") or ""),
                "size_label": str(weight.get("size_label") or ""),
                "weight_path": str(weight.get("weight_relpath") or ""),
                "status": "pending",
                "train_attempts": 0,
                "export_attempts": 0,
                "run_dir": "",
                "started_at": "",
                "finished_at": "",
                "error_last": "",
                "engine_path": "",
                "report_path": "",
                "params_snapshot": snapshot,
            },
            fallback_snapshot=snapshot,
        )
        pair_key = self._arena_pair_key(
            str(item.get("model_id") or ""),
            str(item.get("weight_id") or ""),
            str(item.get("params_signature") or ""),
        )
        normalized_queue: list[dict[str, Any]] = []
        for it in self._arena_queue:
            normalized = self._arena_build_queue_item(it, fallback_snapshot=snapshot)
            normalized_queue.append(normalized)
            if self._arena_pair_key(
                str(normalized.get("model_id") or ""),
                str(normalized.get("weight_id") or ""),
                str(normalized.get("params_signature") or ""),
            ) == pair_key:
                self._arena_queue = normalized_queue
                self._arena_refresh_queue_view()
                self._save_ui_state()
                messagebox.showwarning("Modo Arena", "Ese Modelo/Peso con la misma configuración ya está en la cola.")
                return
        self._arena_queue = normalized_queue
        self._arena_queue.append(item)
        self._arena_refresh_queue_view()
        self._save_ui_state()

    def _arena_remove_selected_pairs(self):
        if not hasattr(self, "arena_tree"):
            return
        sel = list(self.arena_tree.selection())
        if not sel:
            return
        sel_set = set(sel)
        new_queue: list[dict[str, Any]] = []
        for item in self._arena_queue:
            pair_id = str(item.get("pair_id") or "")
            status = str(item.get("status") or "pending")
            if pair_id in sel_set and self._arena_is_pending_status(status):
                continue
            new_queue.append(item)
        self._arena_queue = new_queue
        self._arena_refresh_queue_view()
        self._save_ui_state()

    def _arena_move_selected(self, delta: int):
        if not hasattr(self, "arena_tree"):
            return
        sel = list(self.arena_tree.selection())
        if len(sel) != 1:
            return
        target_id = str(sel[0])
        idx = next((i for i, it in enumerate(self._arena_queue) if str(it.get("pair_id") or "") == target_id), -1)
        if idx < 0:
            return
        status = str(self._arena_queue[idx].get("status") or "pending")
        if not self._arena_is_pending_status(status):
            return
        new_idx = idx + int(delta)
        if new_idx < 0 or new_idx >= len(self._arena_queue):
            return
        if not self._arena_is_pending_status(str(self._arena_queue[new_idx].get("status") or "pending")):
            return
        self._arena_queue[idx], self._arena_queue[new_idx] = self._arena_queue[new_idx], self._arena_queue[idx]
        self._arena_refresh_queue_view()
        try:
            self.arena_tree.selection_set(target_id)
        except Exception:
            pass
        self._save_ui_state()

    def _arena_clear_queue(self):
        if self._arena_running:
            self._arena_queue = [it for it in self._arena_queue if not self._arena_is_pending_status(str(it.get("status") or "pending"))]
        else:
            self._arena_queue = []
        self._arena_refresh_queue_view()
        self._save_ui_state()

    def _arena_request_stop(self):
        if not self._arena_running:
            return
        self._arena_stop_requested = True
        self._arena_save_state()
        self._arena_sync_status_labels()
        self._log("WARN: Arena se detendrá al finalizar la iteración actual.")

    def _arena_resolve_root(self) -> Path:
        raw = self.var_arena_root.get().strip()
        if not raw:
            fallback = self.var_run_dir.get().strip() if hasattr(self, "var_run_dir") else ""
            if fallback:
                candidate = Path(fallback).expanduser()
                if candidate.suffix or candidate.name.lower().startswith("train_"):
                    candidate = candidate.parent
                raw = str(candidate)
            else:
                raw = str(self.project_root / "runs")
            self.var_arena_root.set(raw)
        root = Path(raw).expanduser()
        if root.suffix or root.name.lower().startswith("train_"):
            root = root.parent
        return root

    def _arena_build_session_root(self) -> Path:
        now = datetime.now()
        return self._arena_resolve_root() / "entrenamientos" / now.strftime("%Y-%m-%d") / f"arena_{now.strftime('%H%M%S')}"

    def _arena_build_pair_run_dir(self, item: dict[str, Any]) -> Path:
        model_name = self._arena_sanitize_component(str(item.get("model_name") or "modelo"), 36)
        size_name = self._arena_sanitize_component(str(item.get("size_label") or "peso"), 12)
        model_id6 = str(item.get("model_id") or "")[:6]
        weight_id6 = str(item.get("weight_id") or "")[:6]
        cfg_sig = self._arena_sanitize_component(str(item.get("params_signature") or item.get("pair_id") or "cfg")[:10], 12)
        return Path(self._arena_session_root) / f"{model_name}__{model_id6}" / f"{size_name}__{weight_id6}__{cfg_sig}"

    def _arena_validate_before_start(self) -> tuple[bool, str]:
        if not self._arena_queue:
            return False, "La cola Arena está vacía."
        try:
            fallback_snapshot = self._arena_capture_queue_item_snapshot()
        except Exception:
            fallback_snapshot = {}
        normalized_queue: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        dataset_missing_cache: dict[str, list[str]] = {}
        for item in self._arena_queue:
            normalized = self._arena_build_queue_item(item, fallback_snapshot=fallback_snapshot)
            normalized_queue.append(normalized)
            model = self._find_model_by_id(str(normalized.get("model_id") or ""))
            weight = self._find_weight_by_id(str(normalized.get("weight_id") or ""))
            if not model or not weight:
                return False, "Hay pares inválidos en la cola (modelo/peso inexistente)."
            pair_key = self._arena_pair_key(
                str(normalized.get("model_id") or ""),
                str(normalized.get("weight_id") or ""),
                str(normalized.get("params_signature") or ""),
            )
            if pair_key in seen_keys:
                return False, "Hay pares duplicados con exactamente la misma configuración en la cola."
            seen_keys.add(pair_key)
            snapshot = dict(normalized.get("params_snapshot") or {})
            yaml = str(snapshot.get("dataset_yaml") or "").strip()
            if not yaml:
                return False, f"Falta data.yaml en el par {normalized.get('model_name')} [{str(normalized.get('size_label') or '').upper()}]."
            if not Path(yaml).is_file():
                return False, f"El data.yaml no existe para {normalized.get('model_name')} [{str(normalized.get('size_label') or '').upper()}]."
            if yaml not in dataset_missing_cache:
                dataset_missing_cache[yaml] = self._find_missing_dataset_images(yaml)
            missing_images = dataset_missing_cache.get(yaml, [])
            if missing_images:
                preview = "\n".join(f"- {x}" for x in missing_images[:5])
                extra = "" if len(missing_images) <= 5 else f"\n- ... y {len(missing_images) - 5} más"
                return False, (
                    "El dataset tiene labels sin imagen asociada. Corrige esto antes de iniciar Arena.\n\n"
                    f"{preview}{extra}"
                )
            weight_abs = self._catalog_value_to_path(str(weight.get("weight_relpath") or ""))
            if not weight_abs.is_file():
                return False, f"Falta archivo de peso: {weight_abs}"
            if str(model.get("entrypoint_type")) == "yaml":
                ep = self._catalog_value_to_path(str(model.get("entrypoint_relpath") or ""))
                if not ep.is_file():
                    return False, f"Falta YAML de arquitectura: {ep}"
        self._arena_queue = normalized_queue
        root = self._arena_resolve_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / ".arena_probe.tmp"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except Exception as exc:
            return False, f"No se puede escribir en ruta Arena.\nDetalle: {exc}"
        return True, ""

    def _arena_snapshot_train_params(self) -> dict[str, Any]:
        return {
            "dataset_yaml": self.var_yaml.get()[4:].strip() if self.var_yaml.get().startswith("OK: ") else "",
            "imgsz": self._build_train_imgsz(),
            "epochs": int(self.var_epochs.get()),
            "device": str(self.var_device.get()).strip(),
            "batch": str(self.var_batch.get()).strip(),
            "workers": int(self.var_workers.get()),
            "mask_ratio": int(self.var_mask_ratio.get()),
            "overlap_mask": bool(self.var_overlap_mask.get()),
            "aug_preset": str(self.var_aug_preset.get() or "Industrial"),
            "early_stopping": bool(self.var_early_stop.get()),
            "patience": int(self.var_patience.get()),
            "rect": bool(self.var_train_rect.get()),
            "engine_auto_export": bool(self.var_engine_auto_export.get()),
            "engine_imgsz_mode": str(self.var_engine_imgsz_mode.get()),
            "engine_imgsz_w": int(self.var_engine_imgsz_w.get()),
            "engine_imgsz_h": int(self.var_engine_imgsz_h.get()),
            "engine_dynamic": bool(self.var_engine_dynamic.get()),
            "engine_fp16": bool(self.var_engine_fp16.get()),
            "engine_device": str(self.var_engine_device.get()).strip() or str(self.var_device.get()).strip(),
            "engine_ckpt_path": self.var_engine_ckpt.get().strip(),
        }

    def _arena_build_state_payload(self) -> dict[str, Any]:
        snapshot = dict(self._arena_state.get("snapshot", {}))
        if not snapshot and self._arena_queue:
            snapshot = dict(self._arena_queue[0].get("params_snapshot") or {})
        train_snapshot = {
            "imgsz": snapshot.get("imgsz"),
            "epochs": snapshot.get("epochs"),
            "device": snapshot.get("device"),
            "batch": snapshot.get("batch"),
            "workers": snapshot.get("workers"),
            "mask_ratio": snapshot.get("mask_ratio"),
            "overlap_mask": snapshot.get("overlap_mask"),
            "aug_preset": snapshot.get("aug_preset"),
            "early_stopping": snapshot.get("early_stopping"),
            "patience": snapshot.get("patience"),
            "rect": snapshot.get("rect"),
        }
        engine_snapshot = {
            "engine_auto_export": snapshot.get("engine_auto_export"),
            "engine_imgsz_mode": snapshot.get("engine_imgsz_mode"),
            "engine_imgsz_w": snapshot.get("engine_imgsz_w"),
            "engine_imgsz_h": snapshot.get("engine_imgsz_h"),
            "engine_dynamic": snapshot.get("engine_dynamic"),
            "engine_fp16": snapshot.get("engine_fp16"),
            "engine_device": snapshot.get("engine_device"),
            "engine_ckpt_path": snapshot.get("engine_ckpt_path"),
        }
        return {
            "schema_version": ARENA_SCHEMA_VERSION,
            "status": (
                "stopping"
                if self._arena_running and self._arena_stop_requested
                else ("running" if self._arena_running else "idle")
            ),
            "session_id": self._arena_session_id,
            "session_root": self._arena_session_root,
            "current_index": int(self._arena_active_pair_index),
            "active_pair_id": self._arena_active_pair_id,
            "active_phase": self._arena_active_phase,
            "stop_requested": bool(self._arena_stop_requested),
            "arena_root": self.var_arena_root.get().strip() if hasattr(self, "var_arena_root") else "",
            "dataset_yaml_snapshot": str(snapshot.get("dataset_yaml") or ""),
            "train_params_snapshot": train_snapshot,
            "engine_snapshot": engine_snapshot,
            "snapshot": snapshot,
            "queue": [dict(x) for x in self._arena_queue],
            "active_process": {
                "kind": self._arena_proc_kind,
                "pid": int(self._arena_proc_pid or 0),
                "pair_id": str(self._arena_proc_pair_id or ""),
                "started_at": float(self._arena_proc_started_at or 0.0),
                "last_progress_at": float(self._arena_last_progress_ts or 0.0),
            },
            "updated_at": _now_iso(),
        }

    def _arena_save_state(self):
        try:
            payload = self._arena_build_state_payload()
            _safe_write_json(self.arena_state_path, payload)
        except Exception as exc:
            self._log(f"WARN: no se pudo persistir estado Arena ({exc})")

    def _arena_clear_state_file(self):
        try:
            self.arena_state_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _arena_kill_pid(self, pid: int):
        if pid <= 0:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    def _arena_try_resume_session(self):
        payload = _safe_read_json(self.arena_state_path, {})
        active_process = payload.get("active_process") if isinstance(payload, dict) and isinstance(payload.get("active_process"), dict) else {}
        stale_pid = int(active_process.get("pid") or 0)
        if stale_pid > 0:
            self._arena_kill_pid(stale_pid)
        pending_before = sum(
            1 for item in getattr(self, "_arena_queue", [])
            if self._arena_is_pending_status(str(item.get("status") or "pending"))
        )
        had_runtime_state = bool(payload) or bool(self._arena_queue)
        self._arena_running = False
        self._arena_stop_requested = False
        self._arena_queue = []
        self._arena_state = {}
        self._arena_active_pair_id = ""
        self._arena_active_pair_index = -1
        self._arena_active_phase = ""
        self._arena_proc = None
        self._arena_proc_kind = ""
        self._arena_proc_pid = 0
        self._arena_proc_pair_id = ""
        self._arena_proc_started_at = 0.0
        self._arena_last_progress_ts = 0.0
        self._arena_train_done_seen = False
        self._arena_export_done_seen = False
        self._arena_export_error_seen = False
        self._arena_export_error_msg = ""
        self._arena_session_root = ""
        self._arena_session_id = ""
        self._arena_session_start = ""
        self._arena_summary_rows = []
        self._arena_metrics_cache = {}
        self._arena_clear_state_file()
        self._arena_refresh_queue_view()
        self._arena_refresh_controls()
        self._save_ui_state()
        if had_runtime_state:
            self._log(
                f"INFO: inicio limpio del trainer. Se limpió el estado previo de Arena "
                f"({pending_before} pendientes descartados)."
            )

    def _arena_start_session(self):
        if self._arena_running:
            return
        if self._training_in_progress or self._export_in_progress:
            messagebox.showwarning("Modo Arena", "Espera a que finalice el entrenamiento/export actual antes de iniciar Arena.")
            return
        ok, reason = self._arena_validate_before_start()
        if not ok:
            messagebox.showerror("Modo Arena", reason)
            return
        snapshot = dict(self._arena_queue[0].get("params_snapshot") or {}) if self._arena_queue else {}
        self._arena_session_id = uuid.uuid4().hex
        self._arena_session_root = str(self._arena_build_session_root())
        self._arena_state = {"snapshot": snapshot}
        self._arena_summary_rows = []
        self._arena_metrics_cache = {}
        self._arena_stop_requested = False
        self._arena_running = True
        self._arena_active_pair_id = ""
        self._arena_active_pair_index = -1
        self._arena_active_phase = ""
        self._arena_proc_pair_id = ""
        self._arena_export_error_msg = ""
        for idx, item in enumerate(self._arena_queue):
            self._arena_queue[idx] = self._arena_build_queue_item(item, fallback_snapshot=snapshot)
            item = self._arena_queue[idx]
            item["status"] = "pending"
            item["train_attempts"] = 0
            item["export_attempts"] = 0
            item["run_dir"] = ""
            item["started_at"] = ""
            item["finished_at"] = ""
            item["error_last"] = ""
            item["engine_path"] = ""
            item["report_path"] = ""
        try:
            Path(self._arena_session_root).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self._arena_running = False
            messagebox.showerror("Modo Arena", f"No se pudo crear la carpeta de sesión.\nDetalle: {exc}")
            return
        self._arena_refresh_queue_view()
        self._arena_refresh_controls()
        self._save_ui_state()
        self._arena_save_state()
        self._log(f"OK: Arena iniciado. Sesión: {self._arena_session_root}")
        self._arena_start_next_if_possible()

    def _arena_get_active_pair(self) -> dict[str, Any] | None:
        if not self._arena_active_pair_id:
            return None
        for item in self._arena_queue:
            if str(item.get("pair_id") or "") == self._arena_active_pair_id:
                return item
        return None

    def _arena_kill_active_process(self):
        proc = self._arena_proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
                else:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        proc.kill()
        except Exception:
            pass
        self._arena_proc = None
        self._arena_proc_kind = ""
        self._arena_proc_pid = 0
        self._arena_proc_pair_id = ""
        self._arena_proc_started_at = 0.0
        self._arena_last_progress_ts = 0.0

    def _arena_start_next_if_possible(self):
        if not self._arena_running:
            return
        if self._arena_proc is not None:
            return
        pending_idx = next(
            (
                i
                for i, it in enumerate(self._arena_queue)
                if self._arena_is_pending_status(str(it.get("status") or "pending"))
            ),
            -1,
        )
        if pending_idx < 0:
            self._arena_finalize_session("aborted" if self._arena_stop_requested else "completed")
            return
        if self._arena_stop_requested:
            self._arena_finalize_session("aborted")
            return
        item = self._arena_queue[pending_idx]
        item_status = str(item.get("status") or "pending")
        self._arena_active_pair_index = pending_idx
        self._arena_active_pair_id = str(item.get("pair_id") or "")
        self._arena_active_phase = "waiting_export" if item_status == "pending_export" else "waiting_train"
        item["status"] = "running"
        item["started_at"] = item.get("started_at") or _now_iso()
        if hasattr(self, "txt"):
            try:
                self.txt.delete("1.0", "end")
            except Exception:
                pass
        self._arena_refresh_queue_view()
        if item_status == "pending_export":
            run_dir = str(item.get("run_dir") or "")
            ckpt = Path(run_dir) / "weights" / "best.pt" if run_dir else Path("")
            if ckpt.exists():
                self._arena_start_pair_export(item, str(ckpt))
            else:
                self._arena_retry_or_fail_export(item, "No se encontró best.pt para reanudar export.")
            return
        self._arena_start_pair_train(item)

    def _arena_resolve_runtime_entry(self, item: dict[str, Any]) -> tuple[dict[str, Any] | None, Path | None, str]:
        model = self._find_model_by_id(str(item.get("model_id") or ""))
        weight = self._find_weight_by_id(str(item.get("weight_id") or ""))
        if not model or not weight:
            return None, None, "Par inválido (modelo/peso)."
        weight_abs = self._catalog_value_to_path(str(weight.get("weight_relpath") or ""))
        if not weight_abs.is_file():
            return None, None, f"Peso inexistente: {weight_abs}"
        runtime_entry = dict(model)
        runtime_entry["task"] = "segment"
        if str(model.get("entrypoint_type")) == "yaml":
            entrypoint_abs, resolve_msg = self._resolve_yaml_entrypoint_for_weight(model, weight)
            if not entrypoint_abs.is_file():
                return None, None, f"YAML inexistente: {entrypoint_abs}"
            if resolve_msg:
                self._log(resolve_msg)
            runtime_entry["entrypoint_type"] = "yaml"
            runtime_entry["entrypoint_path"] = str(entrypoint_abs)
            runtime_entry["pretrained_path"] = str(weight_abs)
        else:
            runtime_entry["entrypoint_type"] = "pt"
            runtime_entry["entrypoint_path"] = str(weight_abs)
            runtime_entry["pretrained_path"] = ""
        return runtime_entry, weight_abs, ""

    def _arena_start_pair_train(self, item: dict[str, Any]):
        snapshot = self._arena_get_item_snapshot(item)
        item["train_attempts"] = int(item.get("train_attempts") or 0) + 1
        runtime_entry, weight_abs, err = self._arena_resolve_runtime_entry(item)
        if not runtime_entry or weight_abs is None:
            self._arena_retry_or_fail_train(item, err or "No se pudo resolver modelo/peso.")
            return
        run_dir = self._arena_build_pair_run_dir(item)
        item["run_dir"] = str(run_dir)
        self._current_train_context = self._build_train_context(
            model_entry=self._find_model_by_id(str(item.get("model_id") or "")) or {},
            weight_entry=self._find_weight_by_id(str(item.get("weight_id") or "")) or {},
            runtime_entry=runtime_entry,
            yaml_path=str(snapshot.get("dataset_yaml") or ""),
            run_dir=str(run_dir),
            imgsz=_coerce_train_imgsz_for_mode(snapshot.get("imgsz"), rect=bool(snapshot.get("rect", False)), default=1280),
            rect=bool(snapshot.get("rect", False)),
            dataset_task="segment",
            weight_abs=weight_abs,
            context_snapshot=snapshot,
        )
        payload = {
            "module_path": str(Path(__file__).resolve()),
            "mode": "train",
            "data_yaml": str(snapshot.get("dataset_yaml") or ""),
            "imgsz": _coerce_train_imgsz_for_mode(snapshot.get("imgsz"), rect=bool(snapshot.get("rect", False)), default=1280),
            "epochs": int(snapshot.get("epochs") or 120),
            "device": str(snapshot.get("device") or "0"),
            "model_entry": runtime_entry,
            "batch": str(snapshot.get("batch") or "-1"),
            "workers": int(snapshot.get("workers") or 0),
            "run_dir": str(run_dir),
            "mask_ratio": int(snapshot.get("mask_ratio") or 2),
            "overlap_mask": bool(snapshot.get("overlap_mask", False)),
            "aug_preset": str(snapshot.get("aug_preset") or "Industrial"),
            "early_stopping": bool(snapshot.get("early_stopping", False)),
            "patience": int(snapshot.get("patience") or 10),
            "rect": bool(snapshot.get("rect", False)),
        }
        self._arena_train_done_seen = False
        self._arena_export_done_seen = False
        self._arena_export_error_seen = False
        self._arena_export_error_msg = ""
        if not self._arena_spawn_subprocess("train", payload, str(item.get("pair_id") or "")):
            self._arena_retry_or_fail_train(item, "No se pudo iniciar subproceso de entrenamiento.")
            return
        self._arena_refresh_queue_view()
        self._arena_save_state()
        self._log(
            f"OK: Arena inicia train {item.get('model_name')} [{str(item.get('size_label') or '').upper()}] "
            f"(intento {item.get('train_attempts')}/2)"
        )

    def _arena_start_pair_export(self, item: dict[str, Any], ckpt_path: str):
        snapshot = self._arena_get_item_snapshot(item)
        item["export_attempts"] = int(item.get("export_attempts") or 0) + 1
        self._arena_export_done_seen = False
        self._arena_export_error_seen = False
        self._arena_export_error_msg = ""
        try:
            mode = str(snapshot.get("engine_imgsz_mode") or "")
            w = self._normalize_imgsz_value(int(snapshot.get("engine_imgsz_w") or 1280))
            if "Rectangular" in mode:
                h = self._normalize_imgsz_value(int(snapshot.get("engine_imgsz_h") or 1080))
                engine_imgsz = [h, w]
            else:
                engine_imgsz = w
        except Exception:
            engine_imgsz = 1280
        payload = {
            "module_path": str(Path(__file__).resolve()),
            "mode": "export",
            "ckpt": str(ckpt_path),
            "imgsz": engine_imgsz,
            "device": str(snapshot.get("engine_device") or snapshot.get("device") or "0"),
            "half": bool(snapshot.get("engine_fp16", True)),
            "dynamic": bool(snapshot.get("engine_dynamic", False)),
        }
        if not self._arena_spawn_subprocess("export", payload, str(item.get("pair_id") or "")):
            self._arena_retry_or_fail_export(item, "No se pudo iniciar subproceso de export.")
            return
        self._arena_active_phase = "waiting_export"
        self._arena_refresh_queue_view()
        self._arena_save_state()
        self._log(
            f"OK: Arena inicia export {item.get('model_name')} [{str(item.get('size_label') or '').upper()}] "
            f"(intento {item.get('export_attempts')}/2)"
        )

    def _arena_spawn_subprocess(self, kind: str, payload: dict[str, Any], pair_id: str) -> bool:
        if self._arena_proc is not None:
            return False
        script = (
            "import base64,json,sys,importlib.util\n"
            "p=json.loads(base64.b64decode(sys.argv[1]).decode('utf-8'))\n"
            "spec=importlib.util.spec_from_file_location('trainer_gui_subproc', p['module_path'])\n"
            "m=importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(m)\n"
            "class Q:\n"
            "  def put(self,msg):\n"
            "    try:\n"
            "      print(str(msg), flush=True)\n"
            "    except Exception:\n"
            "      pass\n"
            "q=Q()\n"
            "mode=p.get('mode')\n"
            "if mode=='train':\n"
            "  r=m.train_ultralytics_model(p['data_yaml'], p['imgsz'], int(p['epochs']), str(p['device']), p['model_entry'], p['batch'], int(p['workers']), q, p['run_dir'], int(p['mask_ratio']), bool(p['overlap_mask']), str(p['aug_preset']), bool(p['early_stopping']), int(p['patience']), bool(p['rect']))\n"
            "  print(f'ARENA_TRAIN_RETURN:{r}', flush=True)\n"
            "elif mode=='export':\n"
            "  m.export_trt(str(p['ckpt']), p['imgsz'], str(p['device']), bool(p['half']), bool(p['dynamic']), q)\n"
            "  print('ARENA_EXPORT_RETURN:done', flush=True)\n"
        )
        payload_b64 = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", "-c", script, payload_b64],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self.project_root),
                env=env,
            )
        except Exception as exc:
            self._log(f"ERROR: no se pudo crear subproceso Arena ({exc})")
            return False
        self._arena_proc = proc
        self._arena_proc_kind = kind
        self._arena_proc_pid = int(proc.pid or 0)
        self._arena_proc_pair_id = str(pair_id or "")
        self._arena_proc_started_at = time.time()
        self._arena_last_progress_ts = self._arena_proc_started_at
        self._arena_active_phase = f"waiting_{kind}"
        threading.Thread(
            target=self._arena_proc_reader_worker,
            args=(proc, kind, str(pair_id), int(proc.pid or 0)),
            daemon=True,
        ).start()
        return True

    def _arena_proc_reader_worker(self, proc: subprocess.Popen, kind: str, pair_id: str, proc_pid: int):
        log_file_path = ""
        try:
            item = next((x for x in self._arena_queue if str(x.get("pair_id") or "") == str(pair_id)), None)
            if item:
                run_dir = str(item.get("run_dir") or "")
                if run_dir:
                    log_file_path = str(Path(run_dir) / "arena_iteration.log")
        except Exception:
            log_file_path = ""
        session_log = str(Path(self._arena_session_root) / "arena_session.log") if self._arena_session_root else ""
        if proc.stdout:
            for line in proc.stdout:
                msg = str(line).rstrip()
                if not msg:
                    continue
                self._arena_last_progress_ts = time.time()
                if session_log:
                    try:
                        Path(session_log).parent.mkdir(parents=True, exist_ok=True)
                        with open(session_log, "a", encoding="utf-8") as fh:
                            fh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                    except Exception:
                        pass
                if log_file_path:
                    try:
                        Path(log_file_path).parent.mkdir(parents=True, exist_ok=True)
                        with open(log_file_path, "a", encoding="utf-8") as fh:
                            fh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                    except Exception:
                        pass
                self.log_q.put(msg)
        rc = -1
        try:
            rc = int(proc.wait(timeout=0.5))
        except Exception:
            try:
                rc = int(proc.poll() or -1)
            except Exception:
                rc = -1
        self.log_q.put(f"ARENA_PROC_EXIT:{kind}:{rc}:{pair_id}:{proc_pid}")

    def _arena_watchdog_tick(self):
        if not self._arena_running or self._arena_proc is None:
            return
        now = time.time()
        proc_kind = str(self._arena_proc_kind or "train")
        timeout = ARENA_EXPORT_IDLE_TIMEOUT_SEC if proc_kind == "export" else ARENA_TRAIN_IDLE_TIMEOUT_SEC
        if (now - float(self._arena_last_progress_ts or now)) < timeout:
            return
        pair = self._arena_get_active_pair()
        self._log(
            f"WARN: watchdog Arena ({proc_kind}) por inactividad > {int(timeout//60)} min. "
            "Se forzará reintento/continuación."
        )
        self._arena_kill_active_process()
        if pair is None:
            return
        if proc_kind == "export":
            self._arena_retry_or_fail_export(pair, "Watchdog export: inactividad prolongada")
        else:
            self._arena_retry_or_fail_train(pair, "Watchdog train: inactividad prolongada")

    def _arena_handle_train_done(self, run_dir: str):
        pair = self._arena_get_active_pair()
        if pair is None:
            return
        self._arena_train_done_seen = True
        pair["run_dir"] = str(run_dir).strip()
        self.var_last_run.set(f"runs dir: {run_dir}")
        self._last_completed_run_dir = str(run_dir).strip()
        self._train_had_success = True
        model_id = str(pair.get("model_id") or "")
        self._touch_model_last_used(model_id)
        size = str(pair.get("size_label") or "")
        best = Path(run_dir) / "weights" / "best.pt"
        if best.exists():
            registered_name = self._register_arena_result_model(
                source_model_id=model_id,
                source_model_name=str(pair.get("model_name") or ""),
                size_label=size,
                best_path=best,
                run_dir=run_dir,
            )
            if registered_name:
                self._log(f"OK: Arena registró modelo en catálogo -> {registered_name}")
        arena_meta = {
            "session_id": self._arena_session_id,
            "queue_index": int(self._arena_active_pair_index),
            "pair_id": str(pair.get("pair_id") or ""),
            "attempt_train": int(pair.get("train_attempts") or 0),
            "attempt_export": int(pair.get("export_attempts") or 0),
            "status": "train_ok",
        }
        try:
            report_path = self._write_training_report(str(run_dir), arena_meta=arena_meta)
            pair["report_path"] = report_path
            self._log(f"OK: reporte guardado en: {report_path}")
        except Exception as exc:
            self._log(f"WARN: no se pudo guardar training_report.json: {exc}")
        snapshot = self._arena_get_item_snapshot(pair)
        pair["_arena_export_required"] = bool(snapshot.get("engine_auto_export", False))
        ckpt = Path(run_dir) / "weights" / "best.pt"
        pair["_arena_export_ckpt"] = str(ckpt) if ckpt.exists() else ""
        self.var_export_out.set("")
        self._arena_save_state()

    def _arena_handle_export_done(self, out_path: str):
        pair = self._arena_get_active_pair()
        if pair is None:
            return
        self._arena_export_done_seen = True
        pair["engine_path"] = str(out_path or "").strip()
        self.var_export_out.set(f"OK: {out_path}" if out_path else "OK: export terminado")
        self._arena_save_state()

    def _arena_handle_export_error(self, err: str):
        pair = self._arena_get_active_pair()
        if pair is None:
            return
        self._arena_export_error_seen = True
        self._arena_export_error_msg = str(err or "")
        self.var_export_out.set(f"ERROR: {err}")
        self._arena_save_state()

    def _arena_handle_process_exit(self, kind: str, rc: int, pair_id: str, proc_pid: int = 0):
        if self._arena_proc is None:
            return
        current_pid = int(self._arena_proc_pid or 0)
        if int(proc_pid or 0) > 0 and current_pid > 0 and int(proc_pid) != current_pid:
            return
        active_pair_id = str(self._arena_active_pair_id or "")
        pair = self._arena_get_active_pair()
        self._arena_proc = None
        self._arena_proc_kind = ""
        self._arena_proc_pid = 0
        self._arena_proc_pair_id = ""
        self._arena_proc_started_at = 0.0
        self._arena_last_progress_ts = 0.0
        if str(pair_id) != active_pair_id or pair is None:
            return
        if kind == "train":
            if self._arena_train_done_seen:
                export_required = bool(pair.get("_arena_export_required", False))
                export_ckpt = str(pair.get("_arena_export_ckpt") or "")
                if export_required:
                    if export_ckpt and Path(export_ckpt).is_file():
                        self._arena_start_pair_export(pair, export_ckpt)
                    else:
                        self._arena_retry_or_fail_export(pair, "No se encontró best.pt para export.")
                else:
                    self._arena_mark_pair_completed(pair)
                    self._arena_start_next_if_possible()
                return
            self._arena_retry_or_fail_train(pair, f"Proceso train finalizó sin TRAIN_DONE (rc={rc}).")
            return
        if kind == "export":
            if self._arena_export_done_seen:
                self._arena_mark_pair_completed(pair)
                self._arena_start_next_if_possible()
                return
            if self._arena_export_error_seen:
                self._arena_retry_or_fail_export(pair, self._arena_export_error_msg or f"Proceso export finalizó con error (rc={rc}).")
                return
            self._arena_retry_or_fail_export(pair, f"Proceso export finalizó sin EXPORT_DONE (rc={rc}).")
            return

    def _arena_retry_or_fail_train(self, pair: dict[str, Any], reason: str):
        run_dir = str(pair.get("run_dir") or "")
        if int(pair.get("train_attempts") or 0) < 2:
            if run_dir:
                try:
                    shutil.rmtree(run_dir, ignore_errors=True)
                except Exception:
                    pass
            pair["status"] = "pending"
            pair["error_last"] = f"Reintento train: {reason}"
            self._arena_save_state()
            self._arena_refresh_queue_view()
            self._log(f"WARN: {reason} -> reintentando train de {pair.get('model_name')} [{str(pair.get('size_label') or '').upper()}].")
            self._arena_start_pair_train(pair)
            return
        self._arena_mark_pair_failed(pair, "failed_train", reason)
        self._arena_start_next_if_possible()

    def _arena_retry_or_fail_export(self, pair: dict[str, Any], reason: str):
        if int(pair.get("export_attempts") or 0) < 2:
            run_dir = str(pair.get("run_dir") or "")
            ckpt = Path(run_dir) / "weights" / "best.pt" if run_dir else Path("")
            if ckpt.exists():
                pair["status"] = "running"
                pair["error_last"] = f"Reintento export: {reason}"
                self._arena_save_state()
                self._arena_refresh_queue_view()
                self._log(f"WARN: {reason} -> reintentando export de {pair.get('model_name')} [{str(pair.get('size_label') or '').upper()}].")
                self._arena_start_pair_export(pair, str(ckpt))
                return
        self._arena_mark_pair_failed(pair, "failed_export", reason)
        self._arena_start_next_if_possible()

    def _arena_mark_pair_completed(self, pair: dict[str, Any]):
        pair["status"] = "completed"
        pair["finished_at"] = _now_iso()
        pair["error_last"] = ""
        self._arena_update_report_status(pair, "completed")
        pair.pop("_arena_export_required", None)
        pair.pop("_arena_export_ckpt", None)
        self._arena_active_pair_id = ""
        self._arena_active_pair_index = -1
        self._arena_active_phase = ""
        self._arena_export_error_msg = ""
        self._arena_save_state()
        self._arena_refresh_queue_view()

    def _arena_mark_pair_failed(self, pair: dict[str, Any], failed_status: str, reason: str):
        pair["status"] = failed_status
        pair["finished_at"] = _now_iso()
        pair["error_last"] = str(reason or "")
        self._arena_update_report_status(pair, failed_status)
        pair.pop("_arena_export_required", None)
        pair.pop("_arena_export_ckpt", None)
        self._arena_active_pair_id = ""
        self._arena_active_pair_index = -1
        self._arena_active_phase = ""
        self._arena_export_error_msg = ""
        self._arena_save_state()
        self._arena_refresh_queue_view()
        self._log(f"ERROR: Arena {failed_status} -> {pair.get('model_name')} [{str(pair.get('size_label') or '').upper()}] | {reason}")

    def _arena_update_report_status(self, pair: dict[str, Any], status: str):
        report_path = str(pair.get("report_path") or "")
        if not report_path:
            return
        p = Path(report_path)
        if not p.exists():
            return
        try:
            payload = _safe_read_json(p, {})
            arena = payload.get("arena") if isinstance(payload.get("arena"), dict) else {}
            arena["status"] = str(status or "")
            arena["attempt_train"] = int(pair.get("train_attempts") or 0)
            arena["attempt_export"] = int(pair.get("export_attempts") or 0)
            payload["arena"] = arena
            _safe_write_json(p, payload)
        except Exception as exc:
            self._log(f"WARN: no se pudo actualizar estado Arena en training_report ({exc})")

    def _arena_read_metrics_for_pair(self, run_dir: str) -> dict[str, Any]:
        if not run_dir:
            return {}
        cached = self._arena_metrics_cache.get(run_dir)
        if cached is not None:
            return dict(cached)
        try:
            metrics = self._read_results_csv_summary(Path(run_dir))
            final = metrics.get("final_metrics", {}) if isinstance(metrics, dict) else {}
            best = metrics.get("best_metrics", {}) if isinstance(metrics, dict) else {}
            row = {
                "mAP50_95": best.get("mAP50_95", final.get("mAP50_95")),
                "mAP50": best.get("mAP50", final.get("mAP50")),
                "precision": best.get("precision", final.get("precision")),
                "recall": best.get("recall", final.get("recall")),
                "val_loss": final.get("val_loss"),
            }
        except Exception:
            row = {}
        self._arena_metrics_cache[run_dir] = dict(row)
        return row

    def _arena_summary_sort_key(self, row: dict[str, Any]):
        def nf(v, default):
            try:
                f = float(v)
                if f != f:
                    return default
                return f
            except Exception:
                return default
        return (
            -nf(row.get("mAP50_95"), -1.0),
            -nf(row.get("mAP50"), -1.0),
            -nf(row.get("precision"), -1.0),
            -nf(row.get("recall"), -1.0),
            nf(row.get("val_loss"), 1e9),
        )

    def _arena_generate_summary_files(self, final_status: str):
        if not self._arena_session_root:
            return
        rows: list[dict[str, Any]] = []
        for idx, item in enumerate(self._arena_queue, start=1):
            run_dir = str(item.get("run_dir") or "")
            metrics = self._arena_read_metrics_for_pair(run_dir)
            rows.append(
                {
                    "index": idx,
                    "model": str(item.get("model_name") or ""),
                    "size": str(item.get("size_label") or "").upper(),
                    "status": str(item.get("status") or ""),
                    "train_attempts": int(item.get("train_attempts") or 0),
                    "export_attempts": int(item.get("export_attempts") or 0),
                    "run_dir": run_dir,
                    "best_pt": str((Path(run_dir) / "weights" / "best.pt").resolve()) if run_dir and (Path(run_dir) / "weights" / "best.pt").exists() else "",
                    "engine_path": str(item.get("engine_path") or ""),
                    "report_path": str(item.get("report_path") or ""),
                    "error_last": str(item.get("error_last") or ""),
                    "mAP50_95": metrics.get("mAP50_95"),
                    "mAP50": metrics.get("mAP50"),
                    "precision": metrics.get("precision"),
                    "recall": metrics.get("recall"),
                    "val_loss": metrics.get("val_loss"),
                }
            )
        ranked = sorted(rows, key=self._arena_summary_sort_key)
        for pos, row in enumerate(ranked, start=1):
            row["rank"] = pos

        session_root = Path(self._arena_session_root)
        json_path = session_root / "arena_summary.json"
        csv_path = session_root / "arena_summary.csv"
        _safe_write_json(
            json_path,
            {
                "schema_version": 1,
                "session_id": self._arena_session_id,
                "final_status": final_status,
                "generated_at": _now_iso(),
                "session_root": str(session_root),
                "rows": ranked,
            },
        )
        with open(csv_path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "rank",
                    "index",
                    "model",
                    "size",
                    "status",
                    "train_attempts",
                    "export_attempts",
                    "mAP50_95",
                    "mAP50",
                    "precision",
                    "recall",
                    "val_loss",
                    "run_dir",
                    "best_pt",
                    "engine_path",
                    "report_path",
                    "error_last",
                ],
            )
            writer.writeheader()
            for row in ranked:
                writer.writerow(row)
        self._log(f"OK: resumen Arena generado -> {json_path}")
        self._log(f"OK: resumen Arena generado -> {csv_path}")
        top = [r for r in ranked if str(r.get("status") or "") == "completed"][:3]
        for i, row in enumerate(top, start=1):
            self._log(
                f"TOP {i}: {row.get('model')} [{row.get('size')}] "
                f"mAP50-95={row.get('mAP50_95')} mAP50={row.get('mAP50')}"
            )

    def _arena_finalize_session(self, final_status: str):
        self._arena_running = False
        self._arena_stop_requested = False
        self._arena_kill_active_process()
        self._arena_active_pair_id = ""
        self._arena_active_pair_index = -1
        self._arena_active_phase = ""
        self._arena_train_done_seen = False
        self._arena_export_done_seen = False
        self._arena_export_error_seen = False
        self._arena_export_error_msg = ""
        try:
            self._arena_generate_summary_files(final_status)
        except Exception as exc:
            self._log(f"WARN: no se pudo generar resumen Arena ({exc})")
        self._arena_refresh_queue_view()
        self._arena_refresh_controls()
        self._arena_clear_state_file()
        self._save_ui_state()
        self._log(f"OK: Arena finalizado con estado: {final_status}")

    def _reset_plots(self):
        """Inicializa/Limpia los grÃ¡ficos de Matplotlib"""
        if self.ax_loss is None or self.ax_map is None or self.ax_pr is None or self.canvas is None:
            return
        self.ax_loss.clear()
        self.ax_map.clear()
        self.ax_pr.clear()
        
        # ConfiguraciÃ³n estÃ©tica "Premium" para todos los subplots
        for ax in [self.ax_loss, self.ax_map, self.ax_pr]:
            ax.spines['top'].set_visible(False)
            ax.spines['right'].set_visible(False)
            ax.spines['left'].set_color('#bdc3c7')
            ax.spines['bottom'].set_color('#bdc3c7')
            ax.grid(True, linestyle=":", alpha=0.6, color="#bdc3c7")
            ax.tick_params(axis='both', which='major', labelsize=8, colors='#7f8c8d')
            ax.xaxis.label.set_color('#34495e')
            ax.yaxis.label.set_color('#34495e')
            ax.title.set_color('#2c3e50')
            ax.title.set_fontweight('bold')
        
        self.ax_loss.set_title("Training vs Validation Loss")
        self.ax_loss.set_xlabel("Epochs")
        self.ax_loss.set_ylabel("Loss")
        
        self.ax_map.set_title("Metrics: mAP50")
        self.ax_map.set_xlabel("Epochs")
        self.ax_map.set_ylabel("mAP")
        self.ax_map.set_ylim(0, 1.05)

        self.ax_pr.set_title("Precision vs Recall")
        self.ax_pr.set_xlabel("Epochs")
        self.ax_pr.set_ylabel("Score")
        self.ax_pr.set_ylim(0, 1.05)
        
        self.fig.patch.set_facecolor('#f8f9fa')
        self.canvas.draw_idle()

    def _update_plots(self):
        """Lee el results.csv si existe en var_last_run / var_run_dir y dibuja"""
        if pd is None or self.ax_loss is None or self.ax_map is None or self.ax_pr is None or self.canvas is None:
            return
        run_dir_str = None
        last = self.var_last_run.get().strip()
        if last.lower().startswith("runs dir:"):
            run_dir_str = last.split(":", 1)[1].strip()
            
        if not run_dir_str:
            return
            
        csv_path = Path(run_dir_str) / "results.csv"
        if not csv_path.exists():
            return
            
        try:
            # Leer el CSV asegurando ignorar espacios
            df = pd.read_csv(csv_path)
            df.columns = df.columns.str.strip() 

            # Localizar columnas de Ã©poca, loss  y map
            if "epoch" not in df.columns: return
            
            epochs = df["epoch"].values
            
            self._reset_plots()

            # --- 1) GRÃFICO DE LOSS: Train vs Validation ---
            train_loss_col = next((c for c in ["train/box_loss", "train/seg_loss", "train/loss"] if c in df.columns), None)
            val_loss_col = next((c for c in ["val/box_loss", "val/seg_loss", "val/loss"] if c in df.columns), None)
            
            if train_loss_col:
                self.ax_loss.plot(epochs, df[train_loss_col].values, color="#3498db", linewidth=2.5, label="Train Loss")
                self.ax_loss.fill_between(epochs, df[train_loss_col].values, color="#3498db", alpha=0.1)
            if val_loss_col:
                self.ax_loss.plot(epochs, df[val_loss_col].values, color="#e74c3c", linestyle="--", linewidth=2.5, label="Val Loss")
                self.ax_loss.fill_between(epochs, df[val_loss_col].values, color="#e74c3c", alpha=0.05)
            
            if train_loss_col or val_loss_col:
                self.ax_loss.legend(loc="upper right", frameon=False, fontsize="small")

            # --- 2) GRÃFICO DE mAP: Box vs Mask ---
            map_box = "metrics/mAP50(B)" if "metrics/mAP50(B)" in df.columns else None
            map_mask = "metrics/mAP50(M)" if "metrics/mAP50(M)" in df.columns else None
            
            if map_box:
                self.ax_map.plot(epochs, df[map_box].values, color="#e67e22", linewidth=2.5, label="mAP(Cajas)")
                self.ax_map.fill_between(epochs, df[map_box].values, color="#e67e22", alpha=0.1)
            if map_mask:
                self.ax_map.plot(epochs, df[map_mask].values, color="#9b59b6", linewidth=2.5, label="mAP(Mascaras)")
                self.ax_map.fill_between(epochs, df[map_mask].values, color="#9b59b6", alpha=0.1)
                
            if map_box or map_mask:
                self.ax_map.legend(loc="lower right", frameon=False, fontsize="small")

            # --- 3) GRÃFICO DE PRECISION vs RECALL ---
            suffix = "(B)" if "metrics/precision(B)" in df.columns else "(M)" if "metrics/precision(M)" in df.columns else ""
            prec_col = f"metrics/precision{suffix}"
            rec_col = f"metrics/recall{suffix}"

            if prec_col in df.columns and rec_col in df.columns:
                self.ax_pr.plot(epochs, df[prec_col].values, color="#2ecc71", linewidth=2.5, label="Precision")
                self.ax_pr.fill_between(epochs, df[prec_col].values, color="#2ecc71", alpha=0.1)
                self.ax_pr.plot(epochs, df[rec_col].values, color="#f1c40f", linewidth=2.5, label="Recall")
                self.ax_pr.fill_between(epochs, df[rec_col].values, color="#f1c40f", alpha=0.1)
                self.ax_pr.legend(loc="lower right", frameon=False, fontsize="small")

            self.canvas.draw_idle()
        except Exception as e:
            self._log(f"Error actualizando graficos: {e}")

    def _apply_low_vram(self):
        self.var_batch.set(2)
        self.var_workers.set(0)
        self._log("Preset Low VRAM: Batch=2, Workers=0. Safe for 1280px.")

    def _resolve_last_best_ckpt(self, run_dir: str = "") -> Path | None:
        target_run = run_dir.strip() or self._extract_last_run_dir()
        if not target_run:
            return None
        best = Path(target_run) / "weights" / "best.pt"
        return best if best.is_file() else None

    def _safe_int(self, value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except Exception:
            return int(default)

    def _safe_float(self, value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except Exception:
            return float(default)

    def _format_label_counts(self, title: str, counts: dict[str, int]) -> str:
        if not counts:
            return f"{title}: -"
        parts = [f"{name}={int(val)}" for name, val in sorted(counts.items(), key=lambda kv: (-int(kv[1]), kv[0].lower()))]
        return f"{title}: " + " | ".join(parts)

    def _update_data_count_labels(self) -> None:
        if hasattr(self, "var_label_counts_json"):
            self.var_label_counts_json.set(self._format_label_counts("Conteo etiquetas en JSON", self._json_label_counts))
        if hasattr(self, "var_label_counts_dataset"):
            totals: dict[str, int] = {}
            if isinstance(self._dataset_label_stats, dict):
                raw = self._dataset_label_stats.get("total_annotations_by_class")
                if isinstance(raw, dict):
                    totals = {str(k): self._safe_int(v, 0) for k, v in raw.items()}
            line = self._format_label_counts("Conteo etiquetas en dataset YOLO", totals)
            if isinstance(self._dataset_label_stats, dict) and self._dataset_label_stats:
                files_total = self._safe_int(self._dataset_label_stats.get("label_files_total"), 0)
                empty_total = self._safe_int(self._dataset_label_stats.get("label_files_empty_total"), 0)
                ann_total = self._safe_int(self._dataset_label_stats.get("total_annotations"), 0)
                line += f" | anotaciones={ann_total} | txt={files_total} | vacios={empty_total}"
            self.var_label_counts_dataset.set(line)

    def _find_missing_dataset_images(self, yaml_path: str, sample_limit: int = 10) -> list[str]:
        dataset_root = Path(yaml_path).resolve().parent
        image_exts = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp")
        missing: list[str] = []

        for split in ("train", "val"):
            labels_dir = dataset_root / "labels" / split
            images_dir = dataset_root / "images" / split
            if not labels_dir.exists():
                continue
            for txt in labels_dir.rglob("*.txt"):
                rel_parent = txt.relative_to(labels_dir).parent
                stem = txt.stem
                found = False
                for ext in image_exts:
                    if (images_dir / rel_parent / f"{stem}{ext}").exists():
                        found = True
                        break
                if found:
                    continue
                missing.append(str((Path("images") / split / rel_parent / stem).as_posix()) + ".*")
                if len(missing) >= sample_limit:
                    return missing
        return missing

    def _collect_dataset_label_stats(self, yaml_path: str, class_names: list[str]) -> dict[str, Any]:
        dataset_root = Path(yaml_path).resolve().parent
        labels_train = dataset_root / "labels" / "train"
        labels_val = dataset_root / "labels" / "val"

        def _count_dir(folder: Path) -> tuple[dict[str, int], int, int]:
            counts: dict[str, int] = {}
            files_total = 0
            files_empty = 0
            if not folder.exists():
                return counts, files_total, files_empty
            for txt in folder.rglob("*.txt"):
                files_total += 1
                try:
                    raw_lines = txt.read_text(encoding="utf-8").splitlines()
                except Exception:
                    raw_lines = []
                non_empty = [ln.strip() for ln in raw_lines if ln.strip()]
                if not non_empty:
                    files_empty += 1
                    continue
                for line in non_empty:
                    parts = line.split()
                    if not parts:
                        continue
                    try:
                        cls_idx = int(float(parts[0]))
                    except Exception:
                        continue
                    if 0 <= cls_idx < len(class_names):
                        cls_name = class_names[cls_idx]
                    else:
                        cls_name = f"class_{cls_idx}"
                    counts[cls_name] = counts.get(cls_name, 0) + 1
            return counts, files_total, files_empty

        train_counts, train_files, train_empty = _count_dir(labels_train)
        val_counts, val_files, val_empty = _count_dir(labels_val)
        all_names = sorted(set(class_names) | set(train_counts.keys()) | set(val_counts.keys()), key=lambda x: x.lower())
        total_counts = {name: train_counts.get(name, 0) + val_counts.get(name, 0) for name in all_names}
        return {
            "dataset_root": str(dataset_root),
            "class_names": list(class_names),
            "train_annotations_by_class": train_counts,
            "val_annotations_by_class": val_counts,
            "total_annotations_by_class": total_counts,
            "label_files_train": train_files,
            "label_files_val": val_files,
            "label_files_total": train_files + val_files,
            "label_files_empty_train": train_empty,
            "label_files_empty_val": val_empty,
            "label_files_empty_total": train_empty + val_empty,
            "total_annotations": sum(total_counts.values()),
        }

    def _build_train_context(
        self,
        *,
        model_entry: dict[str, Any],
        weight_entry: dict[str, Any],
        runtime_entry: dict[str, Any],
        yaml_path: str,
        run_dir: str,
        imgsz: "int | list[int]",
        rect: bool,
        dataset_task: str,
        weight_abs: Path,
        context_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        snapshot = dict(context_snapshot) if isinstance(context_snapshot, dict) else {}
        selected_classes_raw = snapshot.get("selected_classes") if isinstance(snapshot.get("selected_classes"), list) else self._get_selected_classes()
        selected_classes = [str(x) for x in selected_classes_raw if str(x).strip()]
        json_label_counts = snapshot.get("json_label_counts") if isinstance(snapshot.get("json_label_counts"), dict) else self._json_label_counts
        prepared_label_stats = snapshot.get("prepared_label_stats") if isinstance(snapshot.get("prepared_label_stats"), dict) else self._dataset_label_stats
        geometries = snapshot.get("geometries") if isinstance(snapshot.get("geometries"), dict) else {}
        context = {
            "captured_at": _now_iso(),
            "model": {
                "id": str(model_entry.get("id") or ""),
                "display_name": str(model_entry.get("display_name") or ""),
                "task": "segment",
                "version_label": str(model_entry.get("version_label") or ""),
                "entrypoint_type": str(runtime_entry.get("entrypoint_type") or ""),
                "entrypoint_path": str(runtime_entry.get("entrypoint_path") or ""),
                "pretrained_path": str(runtime_entry.get("pretrained_path") or ""),
            },
            "weight": {
                "id": str(weight_entry.get("id") or ""),
                "size_label": str(weight_entry.get("size_label") or ""),
                "weight_path": str(weight_abs),
            },
            "dataset": {
                "yaml_path": str(yaml_path),
                "dataset_task": str(dataset_task),
                "json_path": str(snapshot.get("json_path") or self.var_json.get().strip()),
                "images_path": str(snapshot.get("images_path") or self.var_imgs.get().strip()),
                "negatives_path": str(snapshot.get("negatives_path") or self.var_negs.get().strip()),
                "selected_classes": list(selected_classes),
                "json_label_counts": dict(json_label_counts) if isinstance(json_label_counts, dict) else {},
                "prepared_label_stats": dict(prepared_label_stats) if isinstance(prepared_label_stats, dict) else {},
                "val_split": self._safe_float(snapshot.get("val_split"), self._safe_float(self.var_val_split.get(), 0.2)),
                "seed": self._safe_int(snapshot.get("seed"), self._safe_int(self.var_seed.get(), 42)),
                "geometries": {
                    "brush": bool(geometries.get("brush", self.var_geom_brush.get())),
                    "polygon": bool(geometries.get("polygon", self.var_geom_poly.get())),
                    "both": bool(geometries.get("both", self.var_geom_both.get())),
                },
            },
            "train_params": {
                "imgsz": _coerce_train_imgsz_for_mode(imgsz, rect=bool(rect), default=1280),
                "rect": bool(rect),
                "epochs": self._safe_int(snapshot.get("epochs"), self._safe_int(self.var_epochs.get(), 120)),
                "device": str(snapshot.get("device") or self.var_device.get().strip()),
                "batch": str(snapshot.get("batch") or self.var_batch.get()).strip(),
                "workers": self._safe_int(snapshot.get("workers"), self._safe_int(self.var_workers.get(), 0)),
                "mask_ratio": self._safe_int(snapshot.get("mask_ratio"), self._safe_int(self.var_mask_ratio.get(), 2)),
                "overlap_mask": bool(snapshot.get("overlap_mask", self.var_overlap_mask.get())),
                "aug_preset": str(snapshot.get("aug_preset") or self.var_aug_preset.get() or "Industrial"),
                "early_stop": bool(snapshot.get("early_stopping", self.var_early_stop.get())),
                "patience": self._safe_int(snapshot.get("patience"), self._safe_int(self.var_patience.get(), 10)),
                "run_dir_requested": str(snapshot.get("run_dir_requested") or self.var_run_dir.get().strip()),
                "planned_run_dir": str(run_dir),
            },
            "engine_export_options": {
                "auto_export": bool(snapshot.get("engine_auto_export", self.var_engine_auto_export.get())),
                "imgsz_mode": str(snapshot.get("engine_imgsz_mode") or self.var_engine_imgsz_mode.get().strip()),
                "imgsz_w": self._safe_int(snapshot.get("engine_imgsz_w"), self._safe_int(self.var_engine_imgsz_w.get(), 1280)),
                "imgsz_h": self._safe_int(snapshot.get("engine_imgsz_h"), self._safe_int(self.var_engine_imgsz_h.get(), 1080)),
                "dynamic": bool(snapshot.get("engine_dynamic", self.var_engine_dynamic.get())),
                "fp16": bool(snapshot.get("engine_fp16", self.var_engine_fp16.get())),
                "device": str(snapshot.get("engine_device") or self.var_engine_device.get().strip() or self.var_device.get().strip()),
                "selected_ckpt": str(snapshot.get("engine_ckpt_path") or self.var_engine_ckpt.get().strip()),
            },
        }
        return context

    def _read_results_csv_summary(self, run_dir: Path) -> dict[str, Any]:
        csv_path = run_dir / "results.csv"
        summary: dict[str, Any] = {"results_csv": str(csv_path), "exists": bool(csv_path.is_file())}
        if not csv_path.is_file():
            return summary

        def _pick_col(headers: list[str], candidates: list[str]) -> str:
            for c in candidates:
                if c in headers:
                    return c
            return ""

        def _to_float(value: Any) -> float | None:
            try:
                s = str(value).strip()
                if not s:
                    return None
                num = float(s)
                if num != num:
                    return None
                return num
            except Exception:
                return None

        def _to_int(value: Any) -> int | None:
            try:
                s = str(value).strip()
                if not s:
                    return None
                return int(float(s))
            except Exception:
                return None

        rows: list[dict[str, str]] = []
        with open(csv_path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            headers = [str(h).strip() for h in (reader.fieldnames or []) if h]
            for raw in reader:
                clean: dict[str, str] = {}
                for key, val in raw.items():
                    if key is None:
                        continue
                    clean[str(key).strip()] = str(val).strip() if val is not None else ""
                rows.append(clean)

        headers = list(rows[0].keys()) if rows else []
        summary["columns"] = headers
        summary["epochs_recorded"] = len(rows)
        if not rows:
            return summary

        train_loss_col = _pick_col(headers, ["train/seg_loss", "train/box_loss", "train/loss"])
        val_loss_col = _pick_col(headers, ["val/seg_loss", "val/box_loss", "val/loss"])
        precision_col = _pick_col(headers, ["metrics/precision(M)", "metrics/precision(B)", "metrics/precision"])
        recall_col = _pick_col(headers, ["metrics/recall(M)", "metrics/recall(B)", "metrics/recall"])
        map50_col = _pick_col(headers, ["metrics/mAP50(M)", "metrics/mAP50(B)", "metrics/mAP50"])
        map5095_col = _pick_col(headers, ["metrics/mAP50-95(M)", "metrics/mAP50-95(B)", "metrics/mAP50-95"])

        per_epoch: list[dict[str, Any]] = []
        for row in rows:
            item = {
                "epoch": _to_int(row.get("epoch")),
                "train_loss": _to_float(row.get(train_loss_col)) if train_loss_col else None,
                "val_loss": _to_float(row.get(val_loss_col)) if val_loss_col else None,
                "precision": _to_float(row.get(precision_col)) if precision_col else None,
                "recall": _to_float(row.get(recall_col)) if recall_col else None,
                "mAP50": _to_float(row.get(map50_col)) if map50_col else None,
                "mAP50_95": _to_float(row.get(map5095_col)) if map5095_col else None,
            }
            per_epoch.append(item)

        final_metrics = per_epoch[-1]
        best_metrics: dict[str, Any] = {}
        scored = [m for m in per_epoch if isinstance(m.get("mAP50"), float)]
        if scored:
            best_metrics = max(scored, key=lambda m: float(m.get("mAP50") or 0.0))
        else:
            best_metrics = final_metrics

        summary["metric_columns"] = {
            "train_loss": train_loss_col,
            "val_loss": val_loss_col,
            "precision": precision_col,
            "recall": recall_col,
            "mAP50": map50_col,
            "mAP50_95": map5095_col,
        }
        summary["final_metrics"] = final_metrics
        summary["best_metrics"] = best_metrics
        summary["per_epoch_key_metrics"] = per_epoch
        return summary

    def _read_run_args_yaml_summary(self, run_dir: Path) -> dict[str, Any]:
        args_path = run_dir / "args.yaml"
        summary: dict[str, Any] = {"args_yaml": str(args_path), "exists": bool(args_path.is_file())}
        if not args_path.is_file():
            return summary
        try:
            raw_text = args_path.read_text(encoding="utf-8")
        except Exception as exc:
            summary["read_error"] = str(exc)
            return summary
        summary["raw_text"] = raw_text
        if yaml is None:
            return summary
        try:
            parsed = yaml.safe_load(raw_text)
        except Exception as exc:
            summary["parse_error"] = str(exc)
            return summary
        summary["parsed"] = parsed if isinstance(parsed, (dict, list)) else parsed
        return summary

    def _write_best_metadata_sidecars(self, best_path: Path, report: dict[str, Any]) -> dict[str, str]:
        if not best_path.is_file():
            return {"metadata_json": "", "args_yaml_copy": ""}
        metadata_path = best_path.with_suffix(".metadata.json")
        _safe_write_json(metadata_path, report)
        args_src = Path(str(report.get("ultralytics_args", {}).get("args_yaml") or "")) if isinstance(report.get("ultralytics_args"), dict) else Path("")
        args_copy = best_path.with_suffix(".args.yaml")
        if args_src.is_file():
            shutil.copy2(args_src, args_copy)
            return {"metadata_json": str(metadata_path), "args_yaml_copy": str(args_copy)}
        return {"metadata_json": str(metadata_path), "args_yaml_copy": ""}

    def _write_training_report(self, run_dir: str, arena_meta: dict[str, Any] | None = None) -> str:
        run_path = Path(run_dir).expanduser()
        run_path.mkdir(parents=True, exist_ok=True)
        best_ckpt = run_path / "weights" / "best.pt"
        training_context = dict(self._current_train_context) if isinstance(self._current_train_context, dict) else {}
        dataset_ctx = training_context.get("dataset", {}) if isinstance(training_context.get("dataset"), dict) else {}
        dataset_stats = (
            dict(dataset_ctx.get("prepared_label_stats") or {})
            if isinstance(dataset_ctx.get("prepared_label_stats"), dict)
            else (dict(self._dataset_label_stats) if isinstance(self._dataset_label_stats, dict) else {})
        )
        json_source_counts = (
            dict(dataset_ctx.get("json_label_counts") or {})
            if isinstance(dataset_ctx.get("json_label_counts"), dict)
            else (dict(self._json_label_counts) if isinstance(self._json_label_counts, dict) else {})
        )
        train_by_class_raw = dataset_stats.get("train_annotations_by_class", {}) if isinstance(dataset_stats, dict) else {}
        val_by_class_raw = dataset_stats.get("val_annotations_by_class", {}) if isinstance(dataset_stats, dict) else {}
        total_by_class_raw = dataset_stats.get("total_annotations_by_class", {}) if isinstance(dataset_stats, dict) else {}
        train_by_class = {str(k): self._safe_int(v, 0) for k, v in (train_by_class_raw.items() if isinstance(train_by_class_raw, dict) else [])}
        val_by_class = {str(k): self._safe_int(v, 0) for k, v in (val_by_class_raw.items() if isinstance(val_by_class_raw, dict) else [])}
        total_by_class = {str(k): self._safe_int(v, 0) for k, v in (total_by_class_raw.items() if isinstance(total_by_class_raw, dict) else [])}

        selected_classes: list[str] = []
        try:
            selected_raw = (
                dataset_ctx.get("selected_classes", [])
                if isinstance(dataset_ctx, dict)
                else []
            )
            if isinstance(selected_raw, list):
                selected_classes = [str(x) for x in selected_raw if str(x).strip()]
        except Exception:
            selected_classes = []

        ordered_names = list(selected_classes)
        for name in sorted(set(total_by_class.keys()) | set(train_by_class.keys()) | set(val_by_class.keys()), key=lambda x: x.lower()):
            if name not in ordered_names:
                ordered_names.append(name)

        class_distribution: list[dict[str, Any]] = []
        for name in ordered_names:
            train_n = self._safe_int(train_by_class.get(name, 0), 0)
            val_n = self._safe_int(val_by_class.get(name, 0), 0)
            total_n = self._safe_int(total_by_class.get(name, train_n + val_n), 0)
            class_distribution.append(
                {
                    "class_name": name,
                    "train_annotations": train_n,
                    "val_annotations": val_n,
                    "total_annotations": total_n,
                }
            )

        classes_with_annotations = len([row for row in class_distribution if self._safe_int(row.get("total_annotations"), 0) > 0])

        report = {
            "schema_version": 1,
            "generated_at": _now_iso(),
            "run_dir": str(run_path),
            "best_pt": str(best_ckpt) if best_ckpt.is_file() else "",
            "training_context": training_context,
            "label_counts": {
                "json_source": json_source_counts,
                "dataset": dict(dataset_stats),
            },
            "training_classes": {
                "selected_classes_count": len(selected_classes),
                "classes_with_annotations_count": classes_with_annotations,
                "distribution": class_distribution,
            },
            "ultralytics_args": self._read_run_args_yaml_summary(run_path),
            "metrics": self._read_results_csv_summary(run_path),
        }
        if arena_meta:
            report["arena"] = {
                "session_id": str(arena_meta.get("session_id") or ""),
                "queue_index": int(arena_meta.get("queue_index") or 0),
                "pair_id": str(arena_meta.get("pair_id") or ""),
                "attempt_train": int(arena_meta.get("attempt_train") or 0),
                "attempt_export": int(arena_meta.get("attempt_export") or 0),
                "status": str(arena_meta.get("status") or ""),
            }
        report["best_sidecars"] = {
            "metadata_json": str(best_ckpt.with_suffix(".metadata.json")) if best_ckpt.is_file() else "",
            "args_yaml_copy": str(best_ckpt.with_suffix(".args.yaml")) if best_ckpt.is_file() and (run_path / "args.yaml").is_file() else "",
        }
        out_path = run_path / "training_report.json"
        _safe_write_json(out_path, report)
        if best_ckpt.is_file():
            report["best_sidecars"] = self._write_best_metadata_sidecars(best_ckpt, report)
            _safe_write_json(out_path, report)
        return str(out_path)

    def _pick_dir(self, var: tk.StringVar):
        p = filedialog.askdirectory()
        if p:
            var.set(p)
            self._save_ui_state()

    def _pick_run_dir(self):
        p = filedialog.askdirectory()
        if p:
            self.var_run_dir.set(p)
            self._save_ui_state()

    def _pick_engine_ckpt(self):
        p = filedialog.askopenfilename(
            title="Seleccionar checkpoint .pt",
            filetypes=[("PyTorch", "*.pt"), ("Todos", "*.*")],
        )
        if p:
            self.var_engine_ckpt.set(p)
            self._save_ui_state()

    def _open_models_folder(self):
        root = self._get_models_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror("Modelos", f"No se pudo preparar la carpeta de modelos.\nDetalle: {exc}")
            return
        try:
            if os.name == "nt":
                os.startfile(str(root))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(root)])
            else:
                subprocess.Popen(["xdg-open", str(root)])
        except Exception as exc:
            messagebox.showerror("Modelos", f"No se pudo abrir la carpeta de modelos.\nDetalle: {exc}")

    def _pick_file(self, var: tk.StringVar):
        p = filedialog.askopenfilename(filetypes=[("Todos", "*.*"), ("JSON", "*.json;*.ndjson"), ("YAML", "*.yaml;*.yml"), ("PyTorch", "*.pt")])
        if p:
            var.set(p)
            if var is self.var_json:
                try: self._load_labels_from_json()
                except: pass
            self._save_ui_state()

    def _load_labels_from_json(self):
        path = self.var_json.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showwarning("JSON", "Selecciona primero un JSON/NDJSON valido")
            return
        try:
            for w in self._labels_inner.winfo_children(): w.destroy()
        except: pass
        self.lab_chk_vars = {}
        labels_set: set[str] = set()
        label_counts: dict[str, int] = {}

        def _add_label(label_name: Any) -> None:
            name = str(label_name).strip()
            if not name:
                return
            labels_set.add(name)
            label_counts[name] = label_counts.get(name, 0) + 1

        try:
            with open(path, "r", encoding="utf-8") as f:
                try: data = json.load(f)
                except:
                    f.seek(0)
                    data = [json.loads(line) for line in f if line.strip()]
        except Exception as e:
            messagebox.showerror("JSON", f"Error leyendo: {e}")
            return
            
        if isinstance(data, dict) and 'categories' in data:
            cat_id_to_name: dict[int, str] = {}
            for c in data.get('categories', []) or []:
                if c.get('name'):
                    nm = str(c.get('name')).strip()
                    labels_set.add(nm)
                    try:
                        cat_id_to_name[int(c.get('id'))] = nm
                    except Exception:
                        pass
            for ann in data.get("annotations", []) or []:
                try:
                    cat_id = int(ann.get("category_id"))
                except Exception:
                    continue
                nm = cat_id_to_name.get(cat_id)
                if nm:
                    _add_label(nm)
        else:
            tasks = data if isinstance(data, list) else [data]
            for t in tasks:
                anns = (t.get("annotations") or []) + (t.get("predictions") or [])
                for ann in anns:
                    for res in ann.get("result", []) or []:
                        v = res.get("value", {}) or {}
                        labs = v.get("labels") or v.get("brushlabels") or v.get("polygonlabels") or v.get("rectanglelabels")
                        if labs:
                           if isinstance(labs, list): 
                               for l in labs: _add_label(l)
                           else: _add_label(labs)
                           
        for i, name in enumerate(sorted(labels_set)):
            var = tk.BooleanVar(value=True)
            self.lab_chk_vars[name] = var
            count = int(label_counts.get(name, 0))
            txt = f"{name} ({count})"
            ttk.Checkbutton(self._labels_inner, text=txt, variable=var).grid(row=i // 3, column=i % 3, sticky="w", padx=6, pady=2)
        try:
            self.var_classes.set(json.dumps(sorted(labels_set), ensure_ascii=False) if labels_set else "[]")
        except: self.var_classes.set("[]")
        self._json_label_counts = {name: int(label_counts.get(name, 0)) for name in sorted(labels_set)}
        self._update_data_count_labels()

    def _get_selected_classes(self) -> list[str]:
        if not getattr(self, "lab_chk_vars", None):
            return []
        return [name for name, var in self.lab_chk_vars.items() if var.get()]

    def _prepare_dataset(self):
        try:
            gb = self.var_geom_brush.get()
            gp = self.var_geom_poly.get()
            gboth = self.var_geom_both.get()
            if (gb and gp) and (not gboth):
                messagebox.showerror("Geo", "Activa 'Both' para usar Brush y Polygon a la vez.")
                return
            if (not gb) and (not gp):
                messagebox.showerror("Geo", "Selecciona al menos una geometria.")
                return
            geoms = {"brush", "polygon"} if (gboth or (gb and gp)) else ({"brush"} if gb else {"polygon"})
            
            if not getattr(self, "lab_chk_vars", None):
                messagebox.showerror("Etiquetas", "Carga JSON y etiquetas primero.")
                return
            classes = self._get_selected_classes()
            if not classes:
                messagebox.showerror("Etiquetas", "Marca al menos una etiqueta.")
                return
            self._dataset_label_stats = {}
            self._update_data_count_labels()

            target_task = "segment"
            out_dataset = self.project_root / "datasets" / "yolo_segment"
            if out_dataset.exists():
                try: shutil.rmtree(out_dataset)
                except: pass

            json_path = self.var_json.get().strip()
            imgs_path = self.var_imgs.get().strip()
            if not (json_path and imgs_path):
                messagebox.showerror("Rutas", "Falta JSON o carpeta de imagenes.")
                return
            
            # --- NEW PARAMS ---
            split = self.var_val_split.get()
            seed = self.var_seed.get()
            negs = self.var_negs.get().strip() or None
            s_mode = "random"

            yaml_path = build_yolo_seg_from_labelstudio(
                json_path,
                imgs_path,
                str(out_dataset),
                classes,
                allowed_labels=classes,
                allowed_geoms=geoms,
                val_split=split,
                seed=seed,
                negatives_dir=negs,
                split_mode=s_mode,
            )
            report_path = out_dataset / "dataset_build_report.json"
            report_payload = _safe_read_json(report_path, {})

            # Validar
            if not (Path(yaml_path).parent / "images" / "train").exists():
                 messagebox.showerror("Error", "No se genero images/train.")
                 return

            _patch_yaml_task(Path(yaml_path), "segment")

            dataset_task = _infer_dataset_task_from_yaml(yaml_path)
            try:
                self._dataset_label_stats = self._collect_dataset_label_stats(yaml_path, classes)
            except Exception as exc:
                self._dataset_label_stats = {}
                self._log(f"WARN: no se pudo calcular conteos de etiquetas del dataset: {exc}")
            self._update_data_count_labels()
            self.var_yaml.set(f"OK: {yaml_path}")
            self.var_dataset_task.set(f"Task dataset: {dataset_task} (generado)")
            self._log(f"Dataset preparado en {out_dataset} | task={dataset_task}")
            if report_payload:
                self._log(
                    "COCO->YOLO summary | "
                    f"polygon={self._safe_int(report_payload.get('coco_polygon_annotations'), 0)} | "
                    f"rle={self._safe_int(report_payload.get('coco_rle_annotations'), 0)} | "
                    f"errors={self._safe_int(report_payload.get('coco_conversion_errors'), 0)} | "
                    f"bbox_fallback={self._safe_int(report_payload.get('coco_bbox_fallback_used'), 0)}"
                )
            if isinstance(self._dataset_label_stats, dict) and self._dataset_label_stats:
                totals = self._dataset_label_stats.get("total_annotations_by_class", {})
                if isinstance(totals, dict):
                    self._log(self._format_label_counts("Conteo etiquetas dataset", {str(k): self._safe_int(v, 0) for k, v in totals.items()}))
            self._save_ui_state()
        except Exception as e:
            try:
                report_path = (self.project_root / "datasets" / "yolo_segment" / "dataset_build_report.json")
                if report_path.exists():
                    self._log(f"WARN: revisa el reporte de construccion del dataset: {report_path}")
            except Exception:
                pass
            messagebox.showerror("Error", str(e))

    def _auto_adjust_params(self, event=None):
        sz = self.var_size.get()
        if "l (" in sz or "x (" in sz:
             # Check if current batch is just a number > 2
             try:
                 val = float(self.var_batch.get())
                 if val > 2:
                     self.var_batch.set("2")
                     self._log("SMART: Batch reducido a 2 (Modelo L/X).")
             except: pass

    def _is_detection_running(self) -> bool:
        try:
            import psutil
            for p in psutil.process_iter(['name', 'cmdline']):
                if p.info['name'] and 'python' in p.info['name'].lower():
                    if p.info['cmdline'] and any("detect_manchas" in a for a in p.info['cmdline']):
                        return True
        except ImportError:
            try:
                cmd = ["wmic", "process", "where", "name='python.exe'", "get", "commandline"]
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="cp850")
                if "detect_manchas" in proc.stdout: return True
            except: pass
        return False

    def _normalize_imgsz_value(self, value: int) -> int:
        return _normalize_stride_imgsz_value(value)

    def _build_train_imgsz(self) -> "int | list[int]":
        if self.var_train_rect.get():
            try:
                w = self._normalize_imgsz_value(int(self.var_train_imgsz_w.get()))
            except Exception as exc:
                raise ValueError("Ancho de entrenamiento inválido.") from exc
            try:
                h = self._normalize_imgsz_value(int(self.var_train_imgsz_h.get()))
            except Exception as exc:
                raise ValueError("Alto de entrenamiento inválido.") from exc
            return [h, w]

        try:
            raw = int(self.var_imgsz.get())
        except Exception as exc:
            raise ValueError("imgsz de entrenamiento inválido.") from exc
        return self._normalize_imgsz_value(raw)

    def _build_engine_imgsz(self):
        try:
            w = self._normalize_imgsz_value(int(self.var_engine_imgsz_w.get()))
        except Exception as exc:
            raise ValueError("Ancho de export inválido.") from exc
        if "Rectangular" in self.var_engine_imgsz_mode.get():
            try:
                h = self._normalize_imgsz_value(int(self.var_engine_imgsz_h.get()))
            except Exception as exc:
                raise ValueError("Alto de export inválido.") from exc
            return [h, w]  # Ultralytics espera [height, width]
        return w

    def _train_async(self):
        if self._arena_running:
            messagebox.showinfo("Modo Arena", "Arena está ejecutándose. Usa 'Detener al terminar iteración' para finalizarlo antes de entrenar manualmente.")
            return
        if self._training_in_progress:
            messagebox.showinfo(
                "Entrenamiento en curso",
                "Ya hay un entrenamiento en progreso. Espera a que termine para iniciar uno nuevo.",
            )
            return

        if self._is_detection_running():
            messagebox.showwarning(
                "Deteccion activa",
                "Se detecto 'detect_manchas' corriendo. Se recomienda cerrarlo antes de entrenar."
            )

        model_entry = self._get_selected_model_entry()
        if not model_entry:
            messagebox.showwarning(
                "Modelo",
                "No hay modelo seleccionado.\n\nCómo resolverlo en 1 paso: pulsa 'Importar' y añade modelo + peso.",
            )
            return

        weight_entry = self._get_selected_weight_entry()
        if not weight_entry:
            messagebox.showwarning(
                "Peso no asociado",
                "El modelo seleccionado no tiene peso asociado.\n\nCómo resolverlo en 1 paso: pulsa 'Importar' y asocia un peso n/s/m/l/x.",
            )
            if messagebox.askyesno("Asistente", "¿Quieres abrir ahora el asistente de importación?"):
                self._import_models_local()
            return

        if not self.var_yaml.get().startswith("OK: "):
            messagebox.showwarning("Dataset", "Prepara el dataset primero.")
            return

        yaml = self.var_yaml.get()[4:]
        if not Path(yaml).is_file():
            messagebox.showwarning("Dataset", "El data.yaml seleccionado no existe en disco.")
            return

        dataset_task = _infer_dataset_task_from_yaml(yaml)
        self.var_dataset_task.set(f"Task dataset: {dataset_task} (entrenar)")
        model_task = "segment"
        if dataset_task != model_task:
            messagebox.showerror(
                "Task incompatible",
                f"Task del dataset: {dataset_task}\nTask requerido: segment\n\nCómo resolverlo en 1 paso: prepara el dataset en modo segment.",
            )
            return
        missing_images = self._find_missing_dataset_images(yaml)
        if missing_images:
            preview = "\n".join(f"- {x}" for x in missing_images[:5])
            extra = "" if len(missing_images) <= 5 else f"\n- ... y {len(missing_images) - 5} más"
            messagebox.showerror(
                "Dataset incompleto",
                "Hay labels sin imagen asociada dentro del dataset YOLO.\n\n"
                "Corrige esto antes de entrenar.\n\n"
                f"{preview}{extra}",
            )
            return

        weight_abs = self._catalog_value_to_path(str(weight_entry.get("weight_relpath") or ""))
        if not weight_abs.is_file():
            messagebox.showerror(
                "Peso",
                "El archivo de peso seleccionado no existe en disco.\n\nCómo resolverlo en 1 paso: reimporta el peso.",
            )
            return

        runtime_entry = dict(model_entry)
        runtime_entry["task"] = "segment"
        if str(model_entry.get("entrypoint_type")) == "yaml":
            entrypoint_abs, resolve_msg = self._resolve_yaml_entrypoint_for_weight(model_entry, weight_entry)
            if not entrypoint_abs.is_file():
                messagebox.showerror("Modelo", "La arquitectura YAML no existe en disco.")
                return
            if resolve_msg:
                self._log(resolve_msg)
            runtime_entry["entrypoint_type"] = "yaml"
            runtime_entry["entrypoint_path"] = str(entrypoint_abs)
            runtime_entry["pretrained_path"] = str(weight_abs)
        else:
            runtime_entry["entrypoint_type"] = "pt"
            runtime_entry["entrypoint_path"] = str(weight_abs)
            runtime_entry["pretrained_path"] = ""

        next_run_dir = self._build_next_run_dir()
        prev_run_dir = self._extract_last_run_dir()
        if prev_run_dir:
            if not messagebox.askyesno(
                "Nuevo entrenamiento",
                "El entrenamiento previo se guardo en:\n"
                f"{prev_run_dir}\n\n"
                "El nuevo entrenamiento se guardara en:\n"
                f"{next_run_dir}\n\n"
                "Quieres iniciar el nuevo entrenamiento?",
            ):
                return

        run_dir = str(next_run_dir)
        try:
            imgsz = self._build_train_imgsz()
        except ValueError as exc:
            messagebox.showwarning("Entrenamiento", str(exc))
            return
        rect = bool(self.var_train_rect.get())
        self.var_aug_preset.set("Industrial")
        self._log(
            f"Resolucion de entrenamiento: {_format_train_imgsz(imgsz)} | rect={rect} | task=segment | dataset_task={dataset_task} | peso={weight_entry.get('size_label')} | run={run_dir}"
        )
        self._current_train_context = self._build_train_context(
            model_entry=model_entry,
            weight_entry=weight_entry,
            runtime_entry=runtime_entry,
            yaml_path=yaml,
            run_dir=run_dir,
            imgsz=imgsz,
            rect=rect,
            dataset_task=dataset_task,
            weight_abs=weight_abs,
        )

        self._touch_model_last_used(str(model_entry.get("id")))
        t = threading.Thread(
            target=train_ultralytics_model,
            args=(
                yaml,
                imgsz,
                self.var_epochs.get(),
                self.var_device.get(),
                runtime_entry,
                self.var_batch.get(),
                self.var_workers.get(),
                self.log_q,
                run_dir,
                self.var_mask_ratio.get(),
                self.var_overlap_mask.get(),
                self.var_aug_preset.get(),
                self.var_early_stop.get(),
                self.var_patience.get(),
                rect,
            ),
            daemon=True,
        )
        self._train_had_success = False
        self._current_planned_run_dir = run_dir
        self._train_thread = t
        self._set_training_state(True)
        try:
            t.start()
        except Exception:
            self._set_training_state(False)
            self._train_thread = None
            self._current_planned_run_dir = ""
            raise
        self._save_ui_state()

    def _start_engine_export(self, ckpt_path: str, source: str = "manual") -> bool:
        ckpt = ckpt_path.strip()
        if not ckpt:
            return False
        if self._arena_running and source == "manual":
            messagebox.showinfo("Modo Arena", "No se puede exportar manualmente mientras Arena está activo.")
            return False
        if source == "manual" and self._training_in_progress:
            messagebox.showinfo("Exportar", "Espera a que termine el entrenamiento actual antes de exportar.")
            return False
        if self._export_in_progress:
            self._log("WARN: ya hay una exportación .engine en curso.")
            if source == "manual":
                messagebox.showinfo("Exportar", "Ya hay una exportación en curso. Espera a que termine.")
            return False
        if not os.path.isfile(ckpt):
            if source == "manual":
                messagebox.showwarning(
                    "Exportar",
                    "No se encontró checkpoint para exportar.\n\nCómo resolverlo en 1 paso: entrena un modelo y vuelve a pulsar 'Exportar .engine ahora'.",
                )
            self._log(f"WARN: checkpoint no existe para exportar: {ckpt}")
            return False
        if not ckpt.lower().endswith(".pt"):
            if source == "manual":
                messagebox.showwarning("Exportar", "El export a TensorRT requiere un modelo .pt (PyTorch).")
            return False

        try:
            imgsz = self._build_engine_imgsz()
        except ValueError as exc:
            if source == "manual":
                messagebox.showwarning("Exportar", str(exc))
            self._log(f"WARN: {exc}")
            return False
        device = self.var_engine_device.get().strip() or self.var_device.get().strip() or "0"
        fp16 = bool(self.var_engine_fp16.get())
        dynamic = bool(self.var_engine_dynamic.get())
        self.var_export_out.set("Exportando...")
        self._log(f"Export ({source}): ckpt={ckpt} | imgsz={imgsz} | dynamic={dynamic} | fp16={fp16} | device={device}")

        t = threading.Thread(
            target=export_trt,
            args=(ckpt, imgsz, device, fp16, dynamic, self.log_q),
            daemon=True,
        )
        self._export_thread = t
        self._set_export_state(True)
        try:
            t.start()
            return True
        except Exception:
            self._set_export_state(False)
            self._export_thread = None
            raise

    def _export_engine_now(self):
        selected_ckpt = self.var_engine_ckpt.get().strip()
        if selected_ckpt:
            self._start_engine_export(selected_ckpt, source="manual")
            return
        best = self._resolve_last_best_ckpt()
        if not best:
            messagebox.showwarning(
                "Exportar",
                "No hay checkpoint seleccionado ni best.pt reciente.\n\nCómo resolverlo en 1 paso: pulsa 'Examinar' y elige un .pt.",
            )
            return
        self._start_engine_export(str(best), source="manual")

    def _export_async(self):
        # Compatibilidad: redirige al nuevo flujo integrado en pestaña Entrenar.
        self._export_engine_now()

    def _drain_logs(self):
        need_plot_update = False
        try:
            while True:
                msg = self.log_q.get_nowait()
                if msg.startswith("ARENA_PROC_EXIT:"):
                    try:
                        parts = msg.split(":", 4)
                        if len(parts) >= 5:
                            _, kind, rc_txt, pair_id, pid_txt = parts
                            self._arena_handle_process_exit(
                                kind.strip(),
                                int(rc_txt.strip()),
                                pair_id.strip(),
                                int(pid_txt.strip() or "0"),
                            )
                        else:
                            _, kind, rc_txt, pair_id = msg.split(":", 3)
                            self._arena_handle_process_exit(kind.strip(), int(rc_txt.strip()), pair_id.strip(), 0)
                    except Exception:
                        self._log(f"WARN: mensaje ARENA_PROC_EXIT inválido: {msg}")
                    continue
                if self._arena_running and msg.startswith("TRAIN_DONE:"):
                    run_dir = msg.split(":", 1)[1]
                    self._log(f"OK: entrenamiento finalizado. Run guardado en: {run_dir}")
                    self._arena_handle_train_done(run_dir)
                    need_plot_update = True
                    continue
                if self._arena_running and msg.startswith("EXPORT_DONE:"):
                    out = msg.split(":", 1)[1].strip()
                    self._log(f"OK: export completado -> {out}" if out else "OK: export completado.")
                    self._arena_handle_export_done(out)
                    continue
                if self._arena_running and msg.startswith("EXPORT_ERROR:"):
                    err = msg.split(":", 1)[1].strip()
                    self._log(f"ERROR export: {err}")
                    self._arena_handle_export_error(err)
                    continue
                if msg.startswith("TRAIN_DONE:"):
                    run_dir = msg.split(":", 1)[1]
                    self.var_last_run.set(f"runs dir: {run_dir}")
                    self._last_completed_run_dir = run_dir.strip()
                    self._train_had_success = True
                    need_plot_update = True
                    self._log(f"OK: entrenamiento finalizado. Run guardado en: {run_dir}")
                    try:
                        report_path = self._write_training_report(run_dir)
                        self._log(f"OK: reporte guardado en: {report_path}")
                    except Exception as exc:
                        self._log(f"WARN: no se pudo guardar training_report.json: {exc}")
                    if self.var_engine_auto_export.get():
                        best = self._resolve_last_best_ckpt(run_dir)
                        if best:
                            self.after(100, lambda p=str(best): self._start_engine_export(p, source="auto"))
                        else:
                            self._log("WARN: auto-export activado, pero no se encontró best.pt en el run finalizado.")
                    continue
                elif msg.startswith("EPOCH_BUMP:"):
                    self.var_last_run.set(f"runs dir: {msg.split(':', 1)[1]}")
                    need_plot_update = True
                    continue  # No imprimir esta senal interna
                elif msg.startswith("ETA_UPDATE:"):
                    try:
                        _, avg_str, target_str, rem_str = msg.split(":")
                        avg_sec = float(avg_str)
                        self._eta_target_time = float(target_str)
                        self._epochs_remaining = int(rem_str)
                        
                        def format_time(s):
                            if s < 60: return f"{int(s)}s"
                            m, s = divmod(int(s), 60)
                            if m < 60: return f"{m}m {int(s)}s"
                            h, m = divmod(m, 60)
                            return f"{h}h {m}m"
                        
                        self.var_time_epoch.set(f"Media/Epoca: {format_time(avg_sec)}")
                        # ETA temporal var is updated by _update_countdown tick
                    except Exception:
                        pass
                    continue
                elif msg.startswith("EXPORT_DONE:"):
                    out = msg.split(":", 1)[1].strip()
                    self.var_export_out.set(f"OK: {out}" if out else "OK: export terminado")
                    self._log(f"OK: export completado -> {out}" if out else "OK: export completado.")
                    self._set_export_state(False)
                    self._export_thread = None
                    continue
                elif msg.startswith("EXPORT_ERROR:"):
                    err = msg.split(":", 1)[1].strip()
                    self.var_export_out.set(f"ERROR: {err}")
                    self._log(f"ERROR export: {err}")
                    self._set_export_state(False)
                    self._export_thread = None
                    continue
                self._log(msg)
        except queue.Empty:
            pass

        if self._training_in_progress and self._train_thread and not self._train_thread.is_alive():
            if not self._train_had_success:
                if self._current_planned_run_dir:
                    self._log(
                        "WARN: entrenamiento terminado sin exito. "
                        f"Revisa el log para detalles. Run planeado: {self._current_planned_run_dir}"
                    )
                else:
                    self._log("WARN: entrenamiento terminado sin exito. Revisa el log para detalles.")
            self._set_training_state(False)
            self._train_thread = None
            self._current_planned_run_dir = ""

        if self._export_in_progress and self._export_thread and not self._export_thread.is_alive():
            if not self.var_export_out.get().strip().startswith(("OK:", "ERROR:")):
                self.var_export_out.set("ERROR: export finalizada sin estado.")
                self._log("WARN: export .engine terminó sin mensaje de estado.")
            self._set_export_state(False)
            self._export_thread = None

        self._arena_watchdog_tick()

        if need_plot_update:
            self._update_plots()

        self.after(200, self._drain_logs)

    def _install_deps_async(self):
        def worker():
             self.log_q.put("Installing deps...")
             # ... simplified dep install command logic ...
             subprocess.run([sys.executable, "-m", "pip", "install", "-U", "pip", "ultralytics", "label-studio-converter", "opencv-python", "psutil", "pandas", "matplotlib"], capture_output=True)
             self.log_q.put("Deps OK (psutil, pandas, matplotlib included).")
        threading.Thread(target=worker, daemon=True).start()

    def _download_model_async(self):
        # Compatibilidad: el flujo nuevo es local/offline.
        self._import_models_local()

if __name__ == "__main__":
    App().mainloop()
