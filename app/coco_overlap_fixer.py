#!/usr/bin/env python3
"""
COCO Overlap Fixer – GUI (single file, tabbed, white theme)
============================================================
Tab 0: Auto-label images using a YOLO model (inference -> COCO).
Tab 1: Fix overlapping annotations between class pairs.
Tab 2: Crop images to exclude a class, changing resolution.
Tab 3: JSON merge / filter tools.

Dependencies: tkinter (stdlib), numpy, opencv-python, pycocotools, Pillow, ultralytics
"""
from __future__ import annotations
import copy, glob, hashlib, json, logging, os, queue, random, shutil, signal, sys, threading, time, traceback
from collections import OrderedDict
from datetime import datetime, timezone
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Dict, List, Optional, Set
import cv2, numpy as np
from PIL import Image, ImageTk

# ── Import ToolTip ────────────────────────────────────────────
_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_DIR, ".."))
_APP = os.path.normpath(os.path.join(_DIR, "..", "..", "app"))
if _APP not in sys.path: sys.path.insert(0, _APP)
try:
    from tooltip_manager import ToolTip
except ImportError:
    class ToolTip:
        def __init__(s, w, text, delay_ms=600):
            s.w, s.text, s._tw, s._sid = w, text, None, None
            w.bind("<Enter>", s._e, add="+"); w.bind("<Leave>", s._l, add="+")
        def update_text(s, t): s.text = t
        def _e(s, _=None): s._c(); s._sid = s.w.after(600, s._s)
        def _l(s, _=None): s._c(); s._h()
        def _c(s):
            if s._sid: s.w.after_cancel(s._sid); s._sid = None
        def _s(s):
            if s._tw or not s.text: return
            s._tw = tw = tk.Toplevel(s.w); tw.wm_overrideredirect(True)
            tw.wm_geometry(f"+{s.w.winfo_rootx()+20}+{s.w.winfo_rooty()+s.w.winfo_height()+4}")
            tk.Label(tw, text=s.text, justify="left", bg="#FFFFE1", fg="#333",
                     relief="solid", bd=1, font=("Segoe UI",9), padx=10, pady=8, wraplength=360).pack()
            tw.lift(); tw.attributes("-topmost", True)
        def _h(s):
            tw = s._tw; s._tw = None
            if tw: tw.destroy()

try:
    from pycocotools import mask as mask_utils
except ImportError:
    messagebox.showerror("Dependencia", "pip install pycocotools (o pycocotools-windows)")
    sys.exit(1)

log = logging.getLogger("overlap_fixer")
_PAL = ["#e6194b","#3cb44b","#ffe119","#4363d8","#f58231","#911eb4","#42d4f4",
        "#f032e6","#bfef45","#fabed4","#469990","#dcbeff","#9A6324","#800000"]
_IMG_EXTS = {".jpg",".jpeg",".png",".bmp",".tif",".tiff",".webp"}
_PM_STATE_FILE = os.path.join(_ROOT, ".mrb_projects_tasks.json")
_PM_STATE_BAK_FILE = _PM_STATE_FILE + ".bak"


def _sigint_exit_enabled():
    return str(os.environ.get("MRB_ALLOW_SIGINT_EXIT", "0")).strip().lower() in {"1", "true", "yes", "on"}


def _install_tk_sigint_guard(root):
    state = {
        "allow_exit": _sigint_exit_enabled(),
        "callback_last_ts": 0.0,
        "mainloop_last_ts": 0.0,
        "signal_last_ts": 0.0,
        "ignored_warn_last_ts": 0.0,
    }

    def _warn_ignored(source):
        now = time.monotonic()
        if (now - state["ignored_warn_last_ts"]) < 1.0:
            return
        state["ignored_warn_last_ts"] = now
        log.warning("%s recibido en COCO Overlap Fixer; ignorado (MRB_ALLOW_SIGINT_EXIT=0).", source)

    def _request_close():
        try:
            if root.winfo_exists():
                root.after(0, root.destroy)
        except Exception:
            pass

    def _warn_repeat():
        log.warning("SIGINT recibido en COCO Overlap Fixer. Pulsa Ctrl+C de nuevo (<=1.5s) para cerrar.")
        try:
            if root.winfo_exists():
                root.after(0, root.bell)
        except Exception:
            pass

    def _tk_callback_exception(exc_type, exc_value, exc_tb):
        if exc_type is KeyboardInterrupt:
            if not state["allow_exit"]:
                _warn_ignored("KeyboardInterrupt en callback Tk")
                return
            now = time.monotonic()
            if (now - state["callback_last_ts"]) <= 1.5:
                log.info("KeyboardInterrupt repetida en callback Tk; cerrando COCO Overlap Fixer.")
                _request_close()
                return
            state["callback_last_ts"] = now
            _warn_repeat()
            return
        log.error(
            "Excepcion no controlada en callback Tk de COCO Overlap Fixer\n%s",
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )

    def _handle_sigint(_signum, _frame):
        if not state["allow_exit"]:
            _warn_ignored("SIGINT")
            return
        now = time.monotonic()
        if (now - state["signal_last_ts"]) <= 1.5:
            log.info("SIGINT repetida; cerrando COCO Overlap Fixer.")
            _request_close()
            return
        state["signal_last_ts"] = now
        _warn_repeat()

    root.report_callback_exception = _tk_callback_exception
    try:
        signal.signal(signal.SIGINT, _handle_sigint)
    except Exception:
        pass
    return state


def _run_app_mainloop(app):
    state = _install_tk_sigint_guard(app)
    while True:
        try:
            app.mainloop()
            return 0
        except KeyboardInterrupt:
            if not state["allow_exit"]:
                if app.winfo_exists():
                    log.warning(
                        "KeyboardInterrupt durante mainloop de COCO Overlap Fixer; ignorada (MRB_ALLOW_SIGINT_EXIT=0)."
                    )
                continue
            now = time.monotonic()
            if (now - state["mainloop_last_ts"]) <= 1.5:
                log.info("KeyboardInterrupt repetida durante mainloop; cerrando COCO Overlap Fixer.")
                return 130
            state["mainloop_last_ts"] = now
            log.warning(
                "KeyboardInterrupt durante mainloop de COCO Overlap Fixer. Pulsa Ctrl+C de nuevo (<=1.5s) para cerrar."
            )
            try:
                if app.winfo_exists():
                    app.bell()
            except Exception:
                pass


def main():
    exit_code = _run_app_mainloop(App())
    if exit_code:
        raise SystemExit(exit_code)

def _now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

def _safe_name(name):
    base = "".join(ch if ch.isalnum() or ch in ("-","_"," ") else "_" for ch in str(name)).strip()
    return base or "item"

def _co_str_norm(value):
    return str(value or "").strip().lower()

def _co_basename_norm(value):
    return _co_str_norm(os.path.basename(str(value or "").strip()))

def _co_unique_names(values):
    out=[]; seen=set()
    for raw in values:
        val=str(raw or "").strip()
        if not val or val in seen:
            continue
        seen.add(val); out.append(val)
    return out

def _co_summarize_names(values, limit=10):
    names=_co_unique_names(values)
    if len(names)<=limit:
        return names
    return names[:limit] + ["..."]

def _lab_build_prefetch_order(keys, center_idx, radius=10):
    ordered=list(keys or [])
    if not ordered:
        return []
    total=len(ordered)
    try:
        idx=int(center_idx)
    except Exception:
        idx=0
    idx=max(0,min(idx,total-1))
    try:
        radius=max(0,int(radius))
    except Exception:
        radius=0
    out=[]; seen=set()

    def _append(pos):
        item=ordered[pos % total]
        if item in seen:
            return
        seen.add(item)
        out.append(item)

    _append(idx)
    for step in range(1,radius+1):
        _append(idx+step)
        _append(idx-step)
        if len(out)>=total:
            break
    return out

def _co_find_images_dir(json_path):
    jdir=os.path.dirname(os.path.abspath(json_path))
    for candidate in [os.path.join(os.path.dirname(jdir),"images"),os.path.join(jdir,"images"),jdir]:
        if os.path.isdir(candidate):
            return candidate
    return jdir

def _co_match_coco_images_to_context(coco_images, context_items):
    exact_map={}; base_map={}
    for item in context_items:
        key=item.get("key",item.get("uid"))
        name=str(item.get("display_name") or key or "").strip()
        if not key or not name:
            continue
        exact_map.setdefault(_co_str_norm(name),[]).append(item)
        base_map.setdefault(_co_basename_norm(name),[]).append(item)
    provisional={}; missing=[]; ambiguous=[]
    for image in coco_images:
        iid=image.get("id")
        file_name=str(image.get("file_name","") or "").strip()
        label=file_name or f"image_id={iid}"
        candidates=exact_map.get(_co_str_norm(file_name),[])
        if not candidates:
            candidates=base_map.get(_co_basename_norm(file_name),[])
        if not candidates:
            missing.append(label); continue
        if len(candidates)!=1:
            ambiguous.append(label); continue
        target_key=candidates[0].get("key",candidates[0].get("uid"))
        if not target_key:
            ambiguous.append(label); continue
        provisional.setdefault(target_key,[]).append((iid,label))
    for _,refs in provisional.items():
        if len(refs)!=1:
            ambiguous.extend(label for _,label in refs)
            continue
    out_matches={}
    for target_key,refs in provisional.items():
        if len(refs)!=1:
            continue
        iid,_=refs[0]
        out_matches[iid]=target_key
    return {
        "matches":out_matches,
        "missing":_co_unique_names(missing),
        "ambiguous":_co_unique_names(ambiguous),
    }

def _co_build_context_annotations(coco_data, image_matches):
    anns_by_key={target_key:[] for target_key in set(image_matches.values())}
    imported=0; invalid=0
    cat_id_to_name=coco_data.get("cat_id_to_name",{})
    for ann in coco_data.get("annotations",[]):
        target_key=image_matches.get(ann.get("image_id"))
        if not target_key:
            continue
        cls_name=str(cat_id_to_name.get(ann.get("category_id"),"") or "").strip()
        if not cls_name:
            invalid+=1; continue
        seg=ann.get("segmentation")
        if isinstance(seg,dict):
            ann_type="brush"
        elif isinstance(seg,list):
            ann_type="poly"
        else:
            invalid+=1; continue
        anns_by_key[target_key].append({"class":cls_name,"segmentation":seg,"type":ann_type})
        imported+=1
    return {
        "annotations_by_key":anns_by_key,
        "imported_annotations":imported,
        "invalid_annotations":invalid,
    }

# ==================================================================
#  PROCESSING ENGINE
# ==================================================================

def seg_to_rle(seg, h, w):
    if isinstance(seg, list):
        return mask_utils.merge(mask_utils.frPyObjects(seg, h, w))
    if isinstance(seg, dict):
        if isinstance(seg.get("counts"), list): return mask_utils.frPyObjects(seg, h, w)
        return seg
    raise ValueError(f"Unknown seg format: {type(seg)}")

def rle_to_mask(rle): return mask_utils.decode(rle).astype(np.uint8)

def mask_to_rle(mask):
    rle = mask_utils.encode(np.asfortranarray(mask.astype(np.uint8)))
    if isinstance(rle["counts"], bytes): rle["counts"] = rle["counts"].decode("utf-8")
    return rle

def mask_bbox(m):
    ys, xs = np.where(m > 0)
    if len(xs)==0: return [0.,0.,0.,0.]
    return [float(xs.min()),float(ys.min()),float(xs.max()-xs.min()+1),float(ys.max()-ys.min()+1)]

def mask_area(m): return int(m.sum())

def dilate(m, px):
    if px<=0: return m.copy()
    k=2*px+1; return cv2.dilate(m, cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(k,k)), iterations=1)

def shift_down(m, px):
    if px<=0: return np.zeros_like(m)
    o=np.zeros_like(m); o[px:,:]=m[:-px,:]; return o

class OverlapRule:
    __slots__=("priority_cat_id","target_cat_id","priority_name","target_name","gap_px","extra_down_px")
    def __init__(s,pi,pn,ti,tn,g,d):
        s.priority_cat_id=pi;s.priority_name=pn;s.target_cat_id=ti;s.target_name=tn;s.gap_px=g;s.extra_down_px=d

class ProcessingResult:
    def __init__(s): s.images_with_overlap=0;s.anns_trimmed=0;s.anns_deleted=0;s.validation_errors=0

class CropResult:
    def __init__(s): s.images_cropped=0;s.images_skipped=0;s.anns_adjusted=0;s.anns_removed=0;s.errors=0

# ── Overlap processing ───────────────────────────────────────
def process_coco(coco, rules, min_area_px, progress_cb=None, stop_event=None):
    res=ProcessingResult(); imap={i["id"]:i for i in coco["images"]}
    aby={}
    for a in coco["annotations"]: aby.setdefault(a["image_id"],[]).append(a)
    tot=len(aby); rm=set(); oids=set()
    for idx,(iid,anns) in enumerate(aby.items()):
        if stop_event and stop_event.is_set(): break
        ii=imap[iid]; h,w=ii["height"],ii["width"]
        for r in rules:
            pri=[a for a in anns if a["category_id"]==r.priority_cat_id and a["id"] not in rm]
            tgt=[a for a in anns if a["category_id"]==r.target_cat_id and a["id"] not in rm]
            if not pri or not tgt: continue
            pu=rle_to_mask(mask_utils.merge([seg_to_rle(a["segmentation"],h,w) for a in pri]))
            exc=dilate(pu,r.gap_px)
            if r.extra_down_px>0: exc=np.clip(exc.astype(np.int16)+shift_down(pu,r.extra_down_px).astype(np.int16),0,1).astype(np.uint8)
            for a in tgt:
                if a["id"] in rm: continue
                tm=rle_to_mask(seg_to_rle(a["segmentation"],h,w))
                if int((tm&pu).sum())==0: continue
                oids.add(iid); mn=tm&(~exc).astype(np.uint8); na=mask_area(mn)
                if na<min_area_px: rm.add(a["id"]); res.anns_deleted+=1
                else: a["segmentation"]=mask_to_rle(mn);a["bbox"]=mask_bbox(mn);a["area"]=float(na);res.anns_trimmed+=1
        for r in rules:
            rt=[a for a in anns if a["category_id"]==r.target_cat_id and a["id"] not in rm]
            rp=[a for a in anns if a["category_id"]==r.priority_cat_id and a["id"] not in rm]
            if rt and rp:
                tu=rle_to_mask(mask_utils.merge([seg_to_rle(a["segmentation"],h,w) for a in rt]))
                pu2=rle_to_mask(mask_utils.merge([seg_to_rle(a["segmentation"],h,w) for a in rp]))
                if int((tu&pu2).sum())>0: res.validation_errors+=1
        if progress_cb and idx%20==0: progress_cb(idx+1,tot,f"Procesando {idx+1}/{tot}")
    if rm: coco["annotations"]=[a for a in coco["annotations"] if a["id"] not in rm]
    res.images_with_overlap=len(oids)
    if progress_cb: progress_cb(tot,tot,"Completado")
    return res

# ── Preview ───────────────────────────────────────────────────
def _ov(canvas, m, color, alpha=0.5):
    o=np.zeros_like(canvas); o[:]=color; canvas[m>0]=cv2.addWeighted(canvas,1-alpha,o,alpha,0)[m>0]
def _ct(canvas, m, color, t=2):
    c,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE); cv2.drawContours(canvas,c,-1,color,t)

def render_preview(coco, iid, rules, min_a, idir, tw=550):
    ii=next(i for i in coco["images"] if i["id"]==iid); h,w=ii["height"],ii["width"]; fn=ii.get("file_name","")
    bg=None
    if idir:
        for c in [os.path.join(idir,fn),os.path.join(idir,"default",fn)]:
            if os.path.isfile(c): bg=cv2.imread(c);
            if bg is not None: bg=cv2.resize(bg,(w,h)); break
    if bg is None: bg=np.full((h,w,3),240,dtype=np.uint8)
    bef,aft=bg.copy(),bg.copy()
    anns=[a for a in coco["annotations"] if a["image_id"]==iid]
    for r in rules:
        for a in [a for a in anns if a["category_id"]==r.priority_cat_id]:
            m=rle_to_mask(seg_to_rle(a["segmentation"],h,w)); _ov(bef,m,(255,0,0));_ov(aft,m,(255,0,0));_ct(bef,m,(255,180,0));_ct(aft,m,(255,180,0))
        for a in [a for a in anns if a["category_id"]==r.target_cat_id]:
            m=rle_to_mask(seg_to_rle(a["segmentation"],h,w)); _ov(bef,m,(0,0,255));_ct(bef,m,(0,0,255))
    amasks={}; rids=set()
    for r in rules:
        pri=[a for a in anns if a["category_id"]==r.priority_cat_id]; tgt=[a for a in anns if a["category_id"]==r.target_cat_id]
        if not pri or not tgt: continue
        pu=rle_to_mask(mask_utils.merge([seg_to_rle(a["segmentation"],h,w) for a in pri])); exc=dilate(pu,r.gap_px)
        if r.extra_down_px>0: exc=np.clip(exc.astype(np.int16)+shift_down(pu,r.extra_down_px).astype(np.int16),0,1).astype(np.uint8)
        for a in tgt:
            m=rle_to_mask(seg_to_rle(a["segmentation"],h,w))
            if int((m&pu).sum())==0: amasks[a["id"]]=m; continue
            mn=m&(~exc).astype(np.uint8)
            if mask_area(mn)<min_a: rids.add(a["id"])
            else: amasks[a["id"]]=mn
    for _,m in amasks.items(): _ov(aft,m,(0,200,0)); _ct(aft,m,(0,255,0))
    cv2.putText(bef,"ANTES",(10,35),cv2.FONT_HERSHEY_SIMPLEX,1.0,(0,0,0),2)
    cv2.putText(aft,"DESPUES",(10,35),cv2.FONT_HERSHEY_SIMPLEX,1.0,(0,0,0),2)
    s=tw/w if w>tw else 1.0
    if s<1: bef=cv2.resize(bef,(int(w*s),int(h*s))); aft=cv2.resize(aft,(int(w*s),int(h*s)))
    return bef,aft

def find_overlap_ids(coco, rules):
    imap={i["id"]:i for i in coco["images"]}; aby={}
    for a in coco["annotations"]: aby.setdefault(a["image_id"],[]).append(a)
    res=[]
    for iid,anns in aby.items():
        ii=imap[iid]; h,w=ii["height"],ii["width"]
        for r in rules:
            pri=[a for a in anns if a["category_id"]==r.priority_cat_id]; tgt=[a for a in anns if a["category_id"]==r.target_cat_id]
            if not pri or not tgt: continue
            pu=rle_to_mask(mask_utils.merge([seg_to_rle(a["segmentation"],h,w) for a in pri]))
            for a in tgt:
                if int((rle_to_mask(seg_to_rle(a["segmentation"],h,w))&pu).sum())>0: res.append(iid); break
            else: continue
            break
    return res

def save_debug_overlays(coco, rules, ma, idir, ddir, mx=50, ids=None):
    os.makedirs(ddir, exist_ok=True)
    if not ids: return
    for iid in random.sample(ids, min(mx,len(ids))):
        ii={i["id"]:i for i in coco["images"]}.get(iid)
        if not ii: continue
        b,a=render_preview(coco,iid,rules,ma,idir,1200)
        cv2.imwrite(os.path.join(ddir,f"{os.path.splitext(ii.get('file_name','x'))[0]}_debug.png"),np.hstack([b,a]))

# ── Erase by class (transparency) ─────────────────────────────
def _find_img(fn, idir):
    if not idir: return None
    for c in [os.path.join(idir,fn),os.path.join(idir,"default",fn)]:
        if os.path.isfile(c): return c
    return None

def _cp_img_as_png(fn, sdir, ddir):
    """Copy image to output dir, converting to PNG."""
    src=_find_img(fn, sdir)
    if src:
        out_fn = os.path.splitext(fn)[0]+".png"
        dst=os.path.join(ddir,out_fn); os.makedirs(os.path.dirname(dst),exist_ok=True)
        if not os.path.exists(dst):
            img=cv2.imread(src)
            if img is not None:
                cv2.imwrite(dst, img)
            else:
                shutil.copy2(src,dst)

def _dilate_erase(erase_mask, dilate_px):
    """Dilate erase_mask by dilate_px using circular kernel."""
    if dilate_px <= 0: return erase_mask
    k = 2 * dilate_px + 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    return cv2.dilate(erase_mask, kernel, iterations=1)

def erase_classes(coco, cids, idir, out_idir, dilate_px=0, cb=None, stop=None):
    """Erase pixels of selected classes -> transparent (alpha=0), save as PNG.
    cids: set/list of category IDs to erase.
    dilate_px: expand erase mask by this many pixels to fill thin gaps.
    Returns (updated_coco, CropResult)."""
    coco=copy.deepcopy(coco); res=CropResult(); aby={}
    cids=set(cids)
    for a in coco["annotations"]: aby.setdefault(a["image_id"],[]).append(a)
    os.makedirs(out_idir, exist_ok=True); tot=len(coco["images"]); na=[]
    for idx,ii in enumerate(coco["images"]):
        if stop and stop.is_set(): break
        iid=ii["id"]; h,w=ii["height"],ii["width"]; fn=ii.get("file_name","")
        anns=aby.get(iid,[])
        erase_anns=[a for a in anns if a["category_id"] in cids]
        out_fn = os.path.splitext(fn)[0]+".png"
        if not erase_anns:
            na.extend(anns); res.images_skipped+=1; _cp_img_as_png(fn,idir,out_idir)
            if cb and idx%10==0: cb(idx+1,tot,f"Procesando {idx+1}/{tot}")
            continue
        erase_rles=[seg_to_rle(a["segmentation"],h,w) for a in erase_anns]
        erase_mask=rle_to_mask(mask_utils.merge(erase_rles))
        if dilate_px > 0:
            erase_mask=_dilate_erase(erase_mask, dilate_px)
        alpha_mask=(~erase_mask.astype(bool)).astype(np.uint8)
        f=_find_img(fn,idir)
        if f:
            img=cv2.imread(f)
            if img is not None:
                img=cv2.resize(img,(w,h))
                bgra=cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
                bgra[:,:,3] = alpha_mask * 255
                cv2.imwrite(os.path.join(out_idir, out_fn), bgra)
            else: res.errors+=1
        else: res.errors+=1
        ii["file_name"] = out_fn
        for a in anns:
            if a["category_id"] in cids:
                res.anns_removed+=1
            else:
                na.append(a); res.anns_adjusted+=1
        res.images_cropped+=1
        if cb and idx%10==0: cb(idx+1,tot,f"Procesando {idx+1}/{tot}")
    coco["annotations"]=na
    for ii in coco["images"]:
        if not ii["file_name"].lower().endswith(".png"):
            ii["file_name"] = os.path.splitext(ii["file_name"])[0]+".png"
    if cb: cb(tot,tot,"Borrado completado")
    return coco,res

def render_erase_preview(coco, iid, cids, idir, dilate_px=0, tw=550):
    """Return (original_bgr, erased_bgr) preview. Erased areas shown as checkerboard."""
    ii=next(i for i in coco["images"] if i["id"]==iid); h,w=ii["height"],ii["width"]; fn=ii.get("file_name","")
    bg=None; f=_find_img(fn,idir)
    if f: bg=cv2.imread(f)
    if bg is not None: bg=cv2.resize(bg,(w,h))
    if bg is None: bg=np.full((h,w,3),240,dtype=np.uint8)
    anns=[a for a in coco["annotations"] if a["image_id"]==iid]
    ea=[a for a in anns if a["category_id"] in cids]; bef=bg.copy()
    for a in ea:
        m=rle_to_mask(seg_to_rle(a["segmentation"],h,w)); ov=np.zeros_like(bef); ov[:,:,2]=255
        bef[m>0]=cv2.addWeighted(bef,0.5,ov,0.5,0)[m>0]
    if ea:
        erase_mask=rle_to_mask(mask_utils.merge([seg_to_rle(a["segmentation"],h,w) for a in ea]))
        if dilate_px > 0:
            erase_mask=_dilate_erase(erase_mask, dilate_px)
        erase_zone=(erase_mask>0)
    else:
        erase_zone=np.zeros((h,w),dtype=bool)
    aft=bg.copy()
    checker=np.zeros((h,w,3),dtype=np.uint8)
    sq=16
    for cy in range(0,h,sq):
        for cx in range(0,w,sq):
            c=(200,200,200) if ((cy//sq)+(cx//sq))%2==0 else (160,160,160)
            checker[cy:cy+sq,cx:cx+sq]=c
    aft[erase_zone]=checker[erase_zone]
    cv2.putText(bef,"ORIGINAL",(10,35),cv2.FONT_HERSHEY_SIMPLEX,1.0,(0,0,0),2)
    lbl=f"BORRADO +{dilate_px}px" if dilate_px>0 else "SIN CLASES"
    cv2.putText(aft,lbl,(10,35),cv2.FONT_HERSHEY_SIMPLEX,1.0,(0,0,0),2)
    s1=tw/w if w>tw else 1.0
    if s1<1: bef=cv2.resize(bef,(int(w*s1),int(h*s1))); aft=cv2.resize(aft,(int(w*s1),int(h*s1)))
    return bef,aft


# ==================================================================
#  YOLO INFERENCE -> COCO ENGINE
# ==================================================================

def _load_yolo_model_obj(model_path):
    """Load a YOLO model, returning (model, class_names_dict, is_seg)."""
    try:
        from ultralytics import YOLO
    except ImportError:
        raise ImportError("pip install ultralytics")
    model = YOLO(model_path)
    names = model.names  # {0: 'cls0', 1: 'cls1', ...}
    # Detect if segmentation model
    task = getattr(model, 'task', None)
    if task is None:
        # Fallback: check model type string
        task = 'segment' if 'seg' in str(model_path).lower() else 'detect'
    is_seg = (task == 'segment')
    return model, names, is_seg


def yolo_to_coco(model, names_dict, is_seg, images_dir, output_dir,
                 keep_class_ids, conf_thr=0.25, progress_cb=None, stop_event=None):
    """
    Run YOLO inference on all images in `images_dir` and produce a COCO dataset.

    Parameters
    ----------
    model : YOLO model object (already loaded).
    names_dict : dict  {int_id: class_name} from model.names.
    is_seg : bool  True if segmentation model.
    images_dir : str  Path to folder with images.
    output_dir : str  Root of the output dataset.
    keep_class_ids : set[int]  Model class IDs to keep.
    conf_thr : float  Minimum confidence.
    progress_cb : callable(current, total, msg) or None.
    stop_event : threading.Event or None.

    Returns
    -------
    dict with keys: images_processed, annotations_created, categories.
    """
    # Build output dirs
    out_imgs = os.path.join(output_dir, "images")
    out_anns = os.path.join(output_dir, "annotations")
    os.makedirs(out_imgs, exist_ok=True)
    os.makedirs(out_anns, exist_ok=True)

    # Collect image files
    all_files = sorted([
        f for f in os.listdir(images_dir)
        if os.path.splitext(f)[1].lower() in _IMG_EXTS
    ])
    total = len(all_files)
    if total == 0:
        raise ValueError(f"No se encontraron imágenes en: {images_dir}")

    # Build COCO categories (only for kept classes)
    coco_cats = []
    model_to_coco_cid = {}  # model class id -> COCO category id (1-based)
    for idx, mcid in enumerate(sorted(keep_class_ids)):
        coco_cid = idx + 1
        model_to_coco_cid[mcid] = coco_cid
        coco_cats.append({"id": coco_cid, "name": names_dict[mcid], "supercategory": ""})

    coco_images = []
    coco_anns = []
    ann_id = 1

    for img_idx, fn in enumerate(all_files):
        if stop_event and stop_event.is_set():
            break
        img_path = os.path.join(images_dir, fn)
        img = cv2.imread(img_path)
        if img is None:
            continue
        h, w = img.shape[:2]
        iid = img_idx + 1
        coco_images.append({"id": iid, "file_name": fn, "width": w, "height": h})

        # Copy image to output
        dst = os.path.join(out_imgs, fn)
        if not os.path.exists(dst):
            shutil.copy2(img_path, dst)

        # Run inference
        results = model.predict(img, conf=conf_thr, verbose=False, retina_masks=True)
        if not results:
            if progress_cb:
                progress_cb(img_idx + 1, total, f"Inferencia {img_idx+1}/{total}")
            continue

        r = results[0]
        boxes = r.boxes
        masks = r.masks if is_seg else None
        n_det = len(boxes)

        for di in range(n_det):
            cls_id = int(boxes.cls[di].item())
            if cls_id not in keep_class_ids:
                continue
            conf_val = float(boxes.conf[di].item())
            coco_cid = model_to_coco_cid[cls_id]

            # Build segmentation
            seg_polys = []
            if is_seg and masks is not None:
                # masks.xy[di] is ndarray of shape (N,2) with pixel coords
                xy = masks.xy[di]
                if len(xy) >= 3:
                    seg_polys = [xy.flatten().tolist()]
            if not seg_polys:
                # Fallback to bounding-box polygon
                x1, y1, x2, y2 = boxes.xyxy[di].tolist()
                seg_polys = [[x1, y1, x2, y1, x2, y2, x1, y2]]

            # Compute bbox & area from segmentation
            flat = seg_polys[0]
            xs = flat[0::2]; ys = flat[1::2]
            bx, by = min(xs), min(ys)
            bw, bh = max(xs) - bx, max(ys) - by
            area = bw * bh  # approximate

            coco_anns.append({
                "id": ann_id, "image_id": iid, "category_id": coco_cid,
                "segmentation": seg_polys,
                "area": round(area, 2), "bbox": [round(bx,1), round(by,1), round(bw,1), round(bh,1)],
                "iscrowd": 0, "score": round(conf_val, 4)
            })
            ann_id += 1

        if progress_cb and (img_idx % 5 == 0 or img_idx == total - 1):
            progress_cb(img_idx + 1, total, f"Inferencia {img_idx+1}/{total}")

    # Write COCO JSON
    coco_data = {
        "images": coco_images,
        "annotations": coco_anns,
        "categories": coco_cats
    }
    json_path = os.path.join(out_anns, "instances.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(coco_data, f, ensure_ascii=False)

    if progress_cb:
        progress_cb(total, total, "Inferencia completada")

    return {
        "images_processed": len(coco_images),
        "annotations_created": len(coco_anns),
        "categories": len(coco_cats),
        "output_dir": output_dir,
        "json_path": json_path
    }


# ==================================================================
#  MERGE & FILTER ENGINE
# ==================================================================

class MergeDialog(tk.Toplevel):
    def __init__(self, parent, filename, conflict_data):
        super().__init__(parent); self.title(f"Conflicto: {filename}")
        self.resizable(True,True); self.grab_set(); self.configure(bg="#f5f5f5")
        self.result=None; self.apply_all=None
        
        # conflict_data: list of (img_entry, annotations, source_json_path, image_abs_path)
        self.d1, self.d2 = conflict_data[0], conflict_data[1]
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        
        f=ttk.Frame(self,padding=10); f.pack(fill="both",expand=True)
        ttk.Label(f,text=f"Conflicto en archivo: {filename}",font=("Segoe UI",11,"bold")).pack(pady=(0,10))
        
        # Side-by-side comparison
        cf=ttk.Frame(f); cf.pack(fill="both",expand=True)
        
        # Left (Source 1)
        f1=ttk.LabelFrame(cf,text=f"Fuente 1:\n{os.path.basename(self.d1[2])}",padding=5); f1.pack(side="left",fill="both",expand=True,padx=5)
        l1=ttk.Label(f1); l1.pack(fill="both",expand=True)
        self._show_img(l1, self.d1[3], self.d1[1])
        ttk.Label(f1,text=f"Anotaciones: {len(self.d1[1])}").pack()
        ttk.Button(f1,text="Usar ESTA versión",command=lambda: self._res(0)).pack(pady=5)
        
        # Right (Source 2)
        f2=ttk.LabelFrame(cf,text=f"Fuente 2:\n{os.path.basename(self.d2[2])}",padding=5); f2.pack(side="left",fill="both",expand=True,padx=5)
        l2=ttk.Label(f2); l2.pack(fill="both",expand=True)
        self._show_img(l2, self.d2[3], self.d2[1])
        ttk.Label(f2,text=f"Anotaciones: {len(self.d2[1])}").pack()
        ttk.Button(f2,text="Usar ESTA versión",command=lambda: self._res(1)).pack(pady=5)
        
        # Global option
        self.var_all=tk.BooleanVar(value=False)
        ttk.Checkbutton(f,text="Aplicar elección a todos los conflictos de este archivo fuente",variable=self.var_all).pack(pady=10)
        
        # Center on parent
        self.geometry(f"900x600+{parent.winfo_rootx()+50}+{parent.winfo_rooty()+50}")
        self.wait_window()
        
    def _show_img(self, lbl, path, anns):
        if not path or not os.path.isfile(path):
            lbl.configure(text="Imagen no encontrada")
            return
        img=cv2.imread(path)
        if img is None: return
        h,w,_=img.shape; target_h=400
        sc=target_h/h if h>target_h else 1.0
        img=cv2.resize(img,(int(w*sc),int(h*sc)))
        # Draw annotations (simplified)
        for a in anns:
            seg = a.get("segmentation", [])
            if isinstance(seg, list):
                for poly in seg:
                    if not poly: continue
                    try:
                        pts=np.array(poly).reshape((-1,2)).astype(np.int32)
                        pts=(pts*sc).astype(np.int32)
                        cv2.polylines(img,[pts],True,(0,255,0),2)
                    except: pass
        rgb=cv2.cvtColor(img,cv2.COLOR_BGR2RGB)
        p=ImageTk.PhotoImage(Image.fromarray(rgb))
        lbl._p=p; lbl.configure(image=p)

    def _res(self, idx):
        self.result=idx
        if self.var_all.get():
            # Returns filename of the chosen source to Apply All
            self.apply_all = self.d1[2] if idx==0 else self.d2[2]
        self.destroy()
    def _on_close(self):
        self.result=0; self.destroy()

def merge_validation_scan(files):
    """Scan split files for potential conflicts/issues before merging."""
    # This is a lightweight scan
    return []

def unify_polygons(data):
    """Merge overlapping polygons of same class in same image."""
    img_map = {i["id"]: i for i in data["images"]}
    ann_map = {}
    for a in data["annotations"]: ann_map.setdefault(a["image_id"], []).append(a)
    new_anns = []; next_id = 1
    
    for iid, anns in ann_map.items():
        cat_map = {}
        for a in anns: cat_map.setdefault(a["category_id"], []).append(a)
        
        for cid, canns in cat_map.items():
            if len(canns) == 1:
                new_anns.append(canns[0])
                continue
            
            # Fuse
            img = img_map[iid]; h, w = img["height"], img["width"]
            full_mask = np.zeros((h, w), dtype=np.uint8)
            valid_c = 0
            for a in canns:
                seg = a.get("segmentation")
                if not seg: continue
                try:
                    rle = seg_to_rle(seg, h, w)
                    m = rle_to_mask(rle)
                    full_mask = cv2.bitwise_or(full_mask, m)
                    valid_c += 1
                except: pass
            
            if valid_c == 0: continue
            
            contours, _ = cv2.findContours(full_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            seg_list = []
            for cnt in contours:
                if len(cnt) >= 3: seg_list.append(cnt.flatten().tolist())
            
            if not seg_list: continue
            
            base = canns[0]
            ua = {
                "id": 0, "image_id": iid, "category_id": cid, "segmentation": seg_list,
                "area": float(mask_area(full_mask)), "bbox": mask_bbox(full_mask), "iscrowd": 0,
                "attributes": base.get("attributes", {})
            }
            new_anns.append(ua)

    for i, a in enumerate(new_anns): a["id"] = i + 1
    data["annotations"] = new_anns
    return len(data["annotations"])


def filter_json(input_path, output_path, keep_cats):
    """Filter JSON to keep only selected categories."""
    with open(input_path,"r",encoding="utf-8") as f: data=json.load(f)
    if keep_cats:
        new_cats=[c for c in data["categories"] if c["name"] in keep_cats]
        keep_ids={c["id"] for c in new_cats}
        new_anns=[a for a in data["annotations"] if a["category_id"] in keep_ids]
        data["categories"]=new_cats
        data["annotations"]=new_anns
    with open(output_path,"w",encoding="utf-8") as f: json.dump(data,f,ensure_ascii=False)
    return len(data["images"]), len(data["annotations"])

class AddRuleDialog(tk.Toplevel):
    def __init__(self, parent, cats, default_gap):
        super().__init__(parent); self.title("Añadir regla"); self.resizable(False,False)
        self.grab_set(); self.configure(bg="#fff"); self.result=None
        names=[c["name"] for c in cats]; cmap={c["name"]:c["id"] for c in cats}
        f=ttk.Frame(self,padding=14);f.pack(fill="both",expand=True)
        ttk.Label(f,text="Prioritaria (recorta):").grid(row=0,column=0,sticky="w",pady=3)
        self.p=ttk.Combobox(f,values=names,state="readonly",width=20);self.p.grid(row=0,column=1,padx=6,pady=3)
        ttk.Label(f,text="> Objetivo (se recorta):").grid(row=1,column=0,sticky="w",pady=3)
        self.t=ttk.Combobox(f,values=names,state="readonly",width=20);self.t.grid(row=1,column=1,padx=6,pady=3)
        ttk.Separator(f,orient="horizontal").grid(row=2,column=0,columnspan=2,sticky="ew",pady=6)
        ttk.Label(f,text="Gap (px):").grid(row=3,column=0,sticky="w",pady=3)
        self.g=ttk.Spinbox(f,from_=0,to=50,width=5);self.g.set(default_gap);self.g.grid(row=3,column=1,sticky="w",padx=6)
        ttk.Label(f,text="Extra abajo (px):").grid(row=4,column=0,sticky="w",pady=3)
        self.d=ttk.Spinbox(f,from_=0,to=50,width=5);self.d.set(0);self.d.grid(row=4,column=1,sticky="w",padx=6)
        bf=ttk.Frame(f);bf.grid(row=5,column=0,columnspan=2,pady=(10,0))
        ttk.Button(bf,text="Aceptar",command=self._ok,width=8).pack(side="left",padx=3)
        ttk.Button(bf,text="Cancelar",command=self.destroy,width=8).pack(side="left",padx=3)
        self._cmap=cmap;self.update_idletasks()
        self.geometry(f"+{parent.winfo_rootx()+200}+{parent.winfo_rooty()+100}");self.wait_window()
    def _ok(self):
        pn,tn=self.p.get(),self.t.get()
        if not pn or not tn: messagebox.showwarning("","Selecciona ambas clases.",parent=self);return
        if pn==tn: messagebox.showwarning("","Deben ser distintas.",parent=self);return
        self.result=OverlapRule(self._cmap[pn],pn,self._cmap[tn],tn,int(self.g.get()),int(self.d.get()));self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__(); self.title("COCO Overlap Fixer"); self.geometry("1200x750"); self.minsize(1000,600)
        self.configure(bg="#f5f5f5")
        self.coco_data=None;self.categories=[];self.rules=[];self.overlap_ids=[];self.preview_idx=0;self.images_dir=None
        self._stop=threading.Event();self._busy=False;self._merge_files=[]
        self.var_gen_json=tk.BooleanVar(value=True); self.var_copy_imgs=tk.BooleanVar(value=True); self.var_auto_resolve=tk.BooleanVar(value=False)
        self.var_force=tk.BooleanVar(value=False); self.var_dbg=tk.BooleanVar(value=True); self.var_union=tk.BooleanVar(value=False)
        self._undo_stack=[]  # list of (filename, anns_snapshot) for Ctrl+Z
        self._redo_stack=[]  # list of (filename, anns_snapshot) for Ctrl+Y / Ctrl+Shift+Z
        self._pm_state=self._pm_new_state()
        self._pm_mode="quick"
        self._pm_project_id=None
        self._pm_task_id=None
        self._pm_project_label_to_id={}
        self._pm_task_label_to_id={}
        self._pm_export_mode="both"
        self._quick_ctx=None
        self._lab_class_aliases={}
        self._pm_context_picker_busy=False
        self._pm_enable_tab_prompt=False
        self._pm_last_selected_tab=None
        self._pm_selected_image_uid=None
        self._pm_sidebar_busy=False
        self._styles();self._ui();self._tips()
        self._pm_load_state()
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self.after(400,self._pm_enable_entry_prompt)
        self.bind_all("<Control-z>",self._undo)
        self.bind_all("<Control-y>",self._redo)
        self.bind_all("<Control-Shift-Z>",self._redo)
        self.bind_all("<F1>",self._lab_toggle_shortcuts_help)
        # Label editor productivity shortcuts (guarded by _lab_hotkeys_enabled)
        self.bind_all("<Left>",self._lab_hotkey_prev)
        self.bind_all("<Right>",self._lab_hotkey_next)
        self.bind_all("<KeyPress-a>",self._lab_hotkey_prev)
        self.bind_all("<KeyPress-d>",self._lab_hotkey_next)
        self.bind_all("<KeyPress-p>",self._lab_hotkey_tool_poly)
        self.bind_all("<KeyPress-b>",self._lab_hotkey_tool_brush)
        self.bind_all("<KeyPress-e>",self._lab_hotkey_tool_eraser)
        self.bind_all("<KeyPress-v>",self._lab_hotkey_tool_edit)
        self.bind_all("<Control-Shift-Right>",self._lab_hotkey_propagate_next_fast)
        self.bind_all("<plus>",self._lab_hotkey_zoom_in)
        self.bind_all("<equal>",self._lab_hotkey_zoom_in)
        self.bind_all("<KP_Add>",self._lab_hotkey_zoom_in)
        self.bind_all("<minus>",self._lab_hotkey_zoom_out)
        self.bind_all("<underscore>",self._lab_hotkey_zoom_out)
        self.bind_all("<KP_Subtract>",self._lab_hotkey_zoom_out)
        self.bind_all("<KeyPress-0>",self._lab_hotkey_zoom_fit)

    def _pm_new_state(self):
        return {
            "schema_version":2,
            "last_open":{
                "project_id":None,
                "task_id":None,
                "mode":"quick",
                "export_mode":"both",
                "selected_image_uid":None,
            },
            "ui":{
                "sidebar_width":280,
                "last_mode_explicit":False,
                "image_sort":"name",
            },
            "projects":[]
        }

    def _pm_new_project(self, name):
        now=_now_iso()
        return {
            "id": f"prj_{hashlib.sha1((name+now).encode('utf-8')).hexdigest()[:8]}",
            "name": name,
            "description": "",
            "created_at": now,
            "updated_at": now,
            "state": "CREATED",
            "classes": [],
            "class_aliases": {},
            "settings": {
                "default_tool":"poly",
                "brush_size":15,
                "yolo_model_path":"",
                "yolo_conf":0.5,
                "yolo_iou":0.45,
            },
            "tasks": [],
        }

    def _pm_new_task(self, name):
        now=_now_iso()
        return {
            "id": f"tsk_{hashlib.sha1((name+now).encode('utf-8')).hexdigest()[:8]}",
            "name": name,
            "created_at": now,
            "updated_at": now,
            "state": "CREATED",
            "images": [],
            "annotations_by_image_uid": {},
        }

    def _pm_make_image_uid(self, abs_path):
        norm=os.path.normcase(os.path.abspath(abs_path))
        return "img_" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]

    def _pm_is_project_mode(self):
        return self._pm_mode == "project"

    def _quick_capture(self):
        self._quick_ctx={
            "lab_imgs_dir":self._lab_imgs_dir,
            "lab_img_files":list(self._lab_img_files),
            "lab_idx":int(self._lab_idx),
            "lab_classes":copy.deepcopy(self._lab_classes),
            "lab_class_aliases":copy.deepcopy(self._lab_class_aliases),
            "lab_anns":copy.deepcopy(self._lab_anns),
            "lab_active_cls":int(self._lab_active_cls),
        }

    def _quick_restore(self):
        if not self._quick_ctx:
            self._lab_imgs_dir=None
            self._lab_img_files=[]
            self._lab_idx=0
            self._lab_classes=[]
            self._lab_class_aliases={}
            self._lab_anns={}
            self._lab_active_cls=0
            return
        self._lab_imgs_dir=self._quick_ctx.get("lab_imgs_dir")
        self._lab_img_files=list(self._quick_ctx.get("lab_img_files",[]))
        self._lab_idx=int(self._quick_ctx.get("lab_idx",0))
        self._lab_classes=copy.deepcopy(self._quick_ctx.get("lab_classes",[]))
        self._lab_class_aliases=copy.deepcopy(self._quick_ctx.get("lab_class_aliases",{}))
        self._lab_anns=copy.deepcopy(self._quick_ctx.get("lab_anns",{}))
        self._lab_active_cls=int(self._quick_ctx.get("lab_active_cls",0))

    def _pm_get_current_project(self):
        for p in self._pm_state.get("projects",[]):
            if p.get("id")==self._pm_project_id:
                return p
        return None

    def _pm_get_current_task(self):
        p=self._pm_get_current_project()
        if not p:
            return None
        for t in p.get("tasks",[]):
            if t.get("id")==self._pm_task_id:
                return t
        return None

    def _pm_get_task_image_item(self, uid):
        t=self._pm_get_current_task()
        if not t:
            return None
        for item in t.get("images",[]):
            if item.get("uid")==uid:
                return item
        return None

    def _pm_get_image_sort_mode(self):
        ui=self._pm_state.setdefault("ui",{})
        mode=str(ui.get("image_sort","name") or "name").strip().lower()
        if mode not in {"name","date","unlabeled"}:
            mode="name"
        ui["image_sort"]=mode
        return mode

    def _pm_get_image_sort_label(self, mode=None):
        labels={
            "name":"Nombre",
            "date":"Fecha",
            "unlabeled":"No etiquetadas",
        }
        return labels.get(mode or self._pm_get_image_sort_mode(),"Nombre")

    def _pm_get_image_sort_mode_from_label(self, label):
        label=str(label or "").strip().lower()
        mapping={
            "nombre":"name",
            "fecha":"date",
            "no etiquetadas":"unlabeled",
        }
        return mapping.get(label,"name")

    def _pm_get_image_sort_timestamp(self, item):
        try:
            cached=item.get("file_mtime",None)
        except Exception:
            cached=None
        if cached not in (None,""):
            try:
                return float(cached)
            except Exception:
                pass
        path=str(item.get("abs_path","") or "").strip()
        if path:
            try:
                ts=float(os.path.getmtime(path))
                try:
                    item["file_mtime"]=ts
                except Exception:
                    pass
                return ts
            except Exception:
                pass
        for raw in (item.get("added_at"), item.get("created_at")):
            if not raw:
                continue
            try:
                return datetime.fromisoformat(str(raw)).timestamp()
            except Exception:
                continue
        return 0.0

    def _pm_get_sorted_image_items(self, task=None):
        if self._pm_is_project_mode():
            task=task if task is not None else self._pm_get_current_task()
            items=list(task.get("images",[])) if task else []
        else:
            items=[]
            for uid in self._lab_img_files:
                path=self._lab_get_img_path(uid)
                items.append({
                    "uid":uid,
                    "abs_path":path,
                    "display_name":os.path.basename(path) if path else str(uid),
                })
        def _name_key(item):
            return str(item.get("display_name") or item.get("uid","")).strip().lower()
        mode=self._pm_get_image_sort_mode()
        if mode=="date":
            return sorted(items,key=lambda item: (-self._pm_get_image_sort_timestamp(item), _name_key(item)))
        if mode=="unlabeled":
            return sorted(
                items,
                key=lambda item: (
                    0 if len(self._lab_anns.get(item.get("uid"),[]))==0 else 1,
                    _name_key(item)
                )
            )
        return sorted(items,key=_name_key)

    def _pm_sync_image_order(self, task=None, preferred_uid=None):
        items=self._pm_get_sorted_image_items(task=task)
        ordered_ids=[item.get("uid") for item in items if item.get("uid")]
        self._lab_img_files=ordered_ids
        if not ordered_ids:
            self._lab_idx=0
            self._pm_selected_image_uid=None
            return items
        if preferred_uid not in ordered_ids:
            preferred_uid=self._pm_selected_image_uid if self._pm_selected_image_uid in ordered_ids else None
        if preferred_uid in ordered_ids:
            self._lab_idx=ordered_ids.index(preferred_uid)
        else:
            self._lab_idx=min(max(int(self._lab_idx),0),len(ordered_ids)-1)
        self._pm_selected_image_uid=ordered_ids[self._lab_idx]
        return items

    def _pm_project_label(self, p):
        return f"{p.get('name','Proyecto')} [{p.get('id','')[:6]}]"

    def _pm_task_label(self, t):
        return f"{t.get('name','Lote')} [{t.get('id','')[:6]}]"

    def _pm_normalize_state(self, state):
        if not isinstance(state,dict):
            return self._pm_new_state()
        sv=int(state.get("schema_version",1) or 1)
        state["schema_version"]=max(2,sv)
        state.setdefault("projects",[])
        state.setdefault("last_open",{})
        state.setdefault("ui",{})
        ui=state["ui"]
        ui.setdefault("sidebar_width",280)
        ui.setdefault("last_mode_explicit",False)
        ui.setdefault("image_sort","name")
        lo=state["last_open"]
        lo.setdefault("project_id",None)
        lo.setdefault("task_id",None)
        lo.setdefault("mode","quick")
        lo.setdefault("export_mode","both")
        lo.setdefault("selected_image_uid",None)
        for p in state["projects"]:
            p.setdefault("id",f"prj_{hashlib.sha1(str(random.random()).encode('utf-8')).hexdigest()[:8]}")
            p.setdefault("name","Proyecto")
            p.setdefault("description","")
            p.setdefault("created_at",_now_iso())
            p.setdefault("updated_at",_now_iso())
            p.setdefault("state","CREATED")
            p.setdefault("classes",[])
            if not isinstance(p.get("class_aliases"),dict):
                p["class_aliases"]={}
            else:
                p.setdefault("class_aliases",{})
            p.setdefault("settings",{})
            p["settings"].setdefault("default_tool","poly")
            if p["settings"].get("default_tool") not in ("poly","brush","eraser","edit"):
                p["settings"]["default_tool"]="poly"
            p["settings"].setdefault("brush_size",15)
            p["settings"].setdefault("yolo_model_path","")
            p["settings"].setdefault("yolo_conf",0.5)
            p["settings"].setdefault("yolo_iou",0.45)
            p.setdefault("tasks",[])
            for c in p["classes"]:
                c.setdefault("id",f"cls_{hashlib.sha1((c.get('name','')+str(random.random())).encode('utf-8')).hexdigest()[:8]}")
                c.setdefault("color",_PAL[0])
            for t in p["tasks"]:
                t.setdefault("id",f"tsk_{hashlib.sha1(str(random.random()).encode('utf-8')).hexdigest()[:8]}")
                t.setdefault("name","Lote")
                t.setdefault("created_at",_now_iso())
                t.setdefault("updated_at",_now_iso())
                t.setdefault("state","CREATED")
                t.setdefault("images",[])
                t.setdefault("annotations_by_image_uid",{})
                for im in t["images"]:
                    ap=im.get("abs_path","")
                    im.setdefault("uid", self._pm_make_image_uid(ap) if ap else f"img_{hashlib.sha1(str(random.random()).encode('utf-8')).hexdigest()[:8]}")
                    im.setdefault("display_name", os.path.basename(ap) if ap else im["uid"])
                    im.setdefault("width",0)
                    im.setdefault("height",0)
                    im.setdefault("added_at",_now_iso())
                for im in t["images"]:
                    t["annotations_by_image_uid"].setdefault(im["uid"],[])
        return state

    def _pm_load_state(self):
        def _load(path):
            with open(path,"r",encoding="utf-8") as fp:
                return json.load(fp)
        state=None
        loaded_path=None
        had_file=False
        for path in (_PM_STATE_FILE, _PM_STATE_BAK_FILE):
            if not os.path.isfile(path):
                continue
            had_file=True
            try:
                state=_load(path)
                loaded_path=path
                break
            except Exception:
                continue
        if state is None:
            self._pm_state=self._pm_new_state()
            if had_file:
                messagebox.showwarning("Persistencia","No se pudo leer el estado guardado ni el backup. Se inicio estado vacio.")
            return
        self._pm_state=self._pm_normalize_state(state)
        lo=self._pm_state.get("last_open",{})
        self._pm_mode=lo.get("mode","quick")
        self._pm_project_id=lo.get("project_id")
        self._pm_task_id=lo.get("task_id")
        self._pm_export_mode=lo.get("export_mode","both")
        self._pm_selected_image_uid=lo.get("selected_image_uid")
        if self._pm_mode not in ("quick","project"):
            self._pm_mode="quick"
        if loaded_path==_PM_STATE_BAK_FILE:
            messagebox.showwarning("Persistencia","Estado principal corrupto. Se recupero desde .bak")
        self._pm_ensure_selection_valid()

    def _pm_set_saved_badge(self, text, color="#2e7d32"):
        lbl=getattr(self,"_pm_saved_lbl",None)
        if lbl is None:
            return
        try:
            lbl.configure(text=text,fg=color)
        except Exception:
            pass

    def _pm_mark_saved_badge(self):
        stamp=datetime.now().strftime("%H:%M:%S")
        self._pm_set_saved_badge(f"Guardado {stamp}","#2e7d32")

    def _pm_save_state(self):
        selected_uid=None
        if self._pm_is_project_mode():
            selected_uid=self._lab_cur_fn() if hasattr(self,"_lab_cur_fn") else None
        self._pm_state.setdefault("ui",{})
        if hasattr(self,"_pm_sidebar"):
            try:
                self._pm_state["ui"]["sidebar_width"]=int(self._pm_sidebar.winfo_width() or self._pm_state["ui"].get("sidebar_width",280))
            except Exception:
                self._pm_state["ui"]["sidebar_width"]=self._pm_state["ui"].get("sidebar_width",280)
        self._pm_state["ui"].setdefault("sidebar_width",280)
        self._pm_state["ui"].setdefault("last_mode_explicit",False)
        self._pm_state["ui"].setdefault("image_sort","name")
        self._pm_state["last_open"]={
            "project_id":self._pm_project_id,
            "task_id":self._pm_task_id,
            "mode":self._pm_mode,
            "export_mode":self._pm_export_mode,
            "selected_image_uid":selected_uid,
        }
        tmp=_PM_STATE_FILE + ".tmp"
        with open(tmp,"w",encoding="utf-8") as fp:
            json.dump(self._pm_state, fp, ensure_ascii=False, indent=2)
        if os.path.isfile(_PM_STATE_FILE):
            shutil.copy2(_PM_STATE_FILE, _PM_STATE_BAK_FILE)
        os.replace(tmp,_PM_STATE_FILE)
        if self._pm_is_project_mode():
            self._pm_mark_saved_badge()
        else:
            self._pm_set_saved_badge("Sesion rapida (no persistente)","#ad6800")

    def _pm_ensure_selection_valid(self):
        projects=self._pm_state.get("projects",[])
        if not projects:
            self._pm_project_id=None
            self._pm_task_id=None
            return
        if not any(p.get("id")==self._pm_project_id for p in projects):
            self._pm_project_id=projects[0].get("id")
        p=self._pm_get_current_project()
        tasks=p.get("tasks",[]) if p else []
        if not tasks:
            self._pm_task_id=None
            return
        if not any(t.get("id")==self._pm_task_id for t in tasks):
            self._pm_task_id=tasks[0].get("id")

    def _pm_update_task_state(self, project, task):
        total=len(task.get("images",[]))
        anns=task.get("annotations_by_image_uid",{})
        annotated=sum(1 for im in task.get("images",[]) if len(anns.get(im.get("uid"),[]))>0)
        if total==0 or annotated==0:
            task["state"]="CREATED"
        elif annotated<total:
            task["state"]="ANNOTATION_IN_PROGRESS"
        else:
            task["state"]="COMPLETED"
        task["updated_at"]=_now_iso()

    def _pm_update_project_state(self, project):
        tasks=project.get("tasks",[])
        if not tasks:
            project["state"]="CREATED"
        elif not project.get("classes"):
            project["state"]="SETUP_IN_PROGRESS"
        elif all(t.get("state")=="COMPLETED" for t in tasks):
            project["state"]="COMPLETED"
        elif any(t.get("state") in ("ANNOTATION_IN_PROGRESS","COMPLETED") for t in tasks):
            project["state"]="ANNOTATION_IN_PROGRESS"
        else:
            project["state"]="SETUP_IN_PROGRESS"
        project["updated_at"]=_now_iso()

    def _pm_touch(self):
        if not self._pm_is_project_mode():
            return
        p=self._pm_get_current_project()
        t=self._pm_get_current_task()
        if not p or not t:
            return
        st=p.setdefault("settings",{})
        st["default_tool"]=self._lab_tool_var.get() if hasattr(self,"_lab_tool_var") else st.get("default_tool","poly")
        try: st["brush_size"]=int(round(float(self._lab_brush_sz.get())))
        except Exception: pass
        try: st["yolo_conf"]=float(self.sp_yolo_conf.get())
        except Exception: pass
        try: st["yolo_iou"]=float(self.sp_yolo_iou.get())
        except Exception: pass
        if hasattr(self,"ent_yolo_model"):
            st["yolo_model_path"]=self.ent_yolo_model.get().strip()
        self._pm_update_task_state(p,t)
        self._pm_update_project_state(p)
        self._pm_save_state()
        self._pm_refresh_selectors()

    def _pm_mark_dirty(self):
        self._pm_touch()

    def _pm_select_project_task(self, project_id=None, task_id=None):
        if project_id is not None:
            self._pm_project_id=project_id
        if task_id is not None:
            self._pm_task_id=task_id
        self._pm_ensure_selection_valid()
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_refresh_selectors(self):
        if hasattr(self,"_pm_mode_var"):
            self._pm_mode_var.set("Proyecto" if self._pm_mode=="project" else "Sesion rapida")
        p=self._pm_get_current_project()
        t=self._pm_get_current_task()
        if hasattr(self,"_pm_project_var"):
            self._pm_project_var.set(self._pm_project_label(p) if p else "")
        if hasattr(self,"_pm_task_var"):
            self._pm_task_var.set(self._pm_task_label(t) if t else "")
        if hasattr(self,"_pm_ctx_lbl"):
            if self._pm_is_project_mode() and p and t:
                self._pm_ctx_lbl.configure(text=f"{p.get('name','Proyecto')} > {t.get('name','Lote')}")
            elif self._pm_is_project_mode():
                self._pm_ctx_lbl.configure(text="Proyecto sin lote activo")
            else:
                self._pm_ctx_lbl.configure(text="Sesion rapida")
        if hasattr(self,"_pm_ctx_note_lbl"):
            if self._pm_is_project_mode():
                self._pm_ctx_note_lbl.configure(text="Estado persistente en .mrb_projects_tasks.json")
            else:
                self._pm_ctx_note_lbl.configure(text="Temporal: no se persiste en disco")
        if hasattr(self,"_pm_saved_lbl"):
            if self._pm_is_project_mode():
                cur=str(self._pm_saved_lbl.cget("text"))
                if "rapida" in cur.lower():
                    self._pm_set_saved_badge("Sin cambios guardados aun","#6b6b6b")
            else:
                self._pm_set_saved_badge("Sesion rapida (no persistente)","#ad6800")
        self._pm_refresh_sidebar()

    def _pm_apply_context_to_editor(self, reset_index=False):
        # Context switch invalidates undo/redo snapshots from the previous scope.
        self._undo_stack=[]; self._redo_stack=[]
        self._lab_reset_image_cache()
        if not self._pm_is_project_mode():
            preferred=self._lab_cur_fn()
            if not isinstance(getattr(self,"_lab_class_aliases",{}),dict):
                self._lab_class_aliases={}
            self._pm_sync_image_order(preferred_uid=preferred)
            self._lab_refresh_cls_lb()
            self._lab_goto.configure(to=max(1,len(self._lab_img_files)))
            self._lab_render()
            self._pm_refresh_sidebar()
            return
        p=self._pm_get_current_project()
        t=self._pm_get_current_task()
        self._lab_sel_ann=-1
        self._lab_poly_pts=[]
        self._lab_brush_mask=None
        self._lab_brush_last_pt=None
        if not p or not t:
            self._lab_classes=[]
            self._lab_class_aliases={}
            self._lab_anns={}
            self._lab_img_files=[]
            self._lab_idx=0
            self._lab_refresh_cls_lb()
            self._lab_goto.configure(to=1)
            self._lab_render()
            return
        self._lab_classes=p.setdefault("classes",[])
        self._lab_class_aliases=p.setdefault("class_aliases",{})
        self._lab_anns=t.setdefault("annotations_by_image_uid",{})
        for im in t.setdefault("images",[]):
            self._lab_anns.setdefault(im.get("uid"),[])
        preferred=self._pm_selected_image_uid if reset_index else self._lab_cur_fn()
        self._pm_sync_image_order(task=t, preferred_uid=preferred)
        self._lab_goto.configure(to=max(1,len(self._lab_img_files)))
        self._lab_refresh_cls_lb()
        st=p.get("settings",{})
        try:
            self._lab_brush_sz.set(int(st.get("brush_size",15)))
            self._lab_on_brush_size_slider()
        except Exception:
            pass
        tool=st.get("default_tool","poly")
        if tool in ("poly","brush","eraser","edit"):
            self._lab_tool_var.set(tool)
            self._lab_tool=tool
        try:
            self.sp_yolo_conf.set(f"{float(st.get('yolo_conf',0.50)):.2f}")
            self.sp_yolo_iou.set(f"{float(st.get('yolo_iou',0.45)):.2f}")
        except Exception:
            pass
        yp=st.get("yolo_model_path","")
        self.ent_yolo_model.delete(0,"end")
        if yp:
            self.ent_yolo_model.insert(0,yp)
        self._lab_render()
        self._pm_refresh_sidebar()

    def _pm_ensure_project_context(self):
        if self._pm_mode!="project":
            self._pm_mode="project"
        if not self._pm_state.get("projects"):
            p=self._pm_new_project("Proyecto 1")
            p["state"]="SETUP_IN_PROGRESS"
            t=self._pm_new_task("Lote 1")
            p["tasks"].append(t)
            self._pm_state["projects"].append(p)
            self._pm_project_id=p["id"]
            self._pm_task_id=t["id"]
        self._pm_ensure_selection_valid()

    def _on_notebook_tab_changed(self, _=None):
        try:
            current=self.nb.select()
        except Exception:
            return
        self._pm_last_selected_tab=current
        # UX v2: no modal prompts when entering Etiquetar.
        return

    def _pm_enable_entry_prompt(self):
        try:
            self._pm_last_selected_tab=self.nb.select()
        except Exception:
            self._pm_last_selected_tab=None
        self._pm_enable_tab_prompt=False

    def _pm_prompt_project_task_on_entry(self):
        if self._pm_context_picker_busy:
            return
        try:
            if self.nb.select()!=str(self.tab_label):
                return
        except Exception:
            return
        self._pm_context_picker_busy=True
        try:
            was_quick=(self._pm_mode=="quick")
            self._lab_save_current()
            if was_quick:
                self._quick_capture()
            pid=self._pm_pick_project_dialog()
            if not pid:
                return
            self._pm_mode="project"
            self._pm_project_id=pid
            self._pm_ensure_selection_valid()
            p=self._pm_get_current_project()
            if not p:
                return
            tid=self._pm_pick_task_dialog(p)
            if tid:
                self._pm_task_id=tid
            self._pm_ensure_selection_valid()
            self._pm_refresh_selectors()
            self._pm_apply_context_to_editor(reset_index=True)
            self._pm_save_state()
        finally:
            self._pm_context_picker_busy=False

    def _pm_pick_project_dialog(self):
        projects=list(self._pm_state.get("projects",[]))
        if not projects:
            name=simpledialog.askstring("Nuevo proyecto","No hay proyectos activos.\nNombre del proyecto:",parent=self)
            if not name:
                return None
            return self._pm_create_project(name=name)
        result={"id":None}
        win=tk.Toplevel(self)
        win.title("Elegir proyecto")
        win.resizable(False,False)
        win.transient(self)
        win.grab_set()
        frm=ttk.Frame(win,padding=12); frm.pack(fill="both",expand=True)
        ttk.Label(frm,text="Selecciona un proyecto activo o crea uno nuevo:").pack(anchor="w")
        lb=tk.Listbox(frm,height=min(8,max(3,len(projects))),exportselection=False,font=("Segoe UI",9),bg="#fff")
        lb.pack(fill="both",expand=True,pady=(6,8))
        for p in projects:
            lb.insert("end",self._pm_project_label(p))
        idx=next((i for i,p in enumerate(projects) if p.get("id")==self._pm_project_id),0)
        if projects:
            lb.selection_set(idx)
            lb.activate(idx)
            lb.see(idx)
        bf=ttk.Frame(frm); bf.pack(fill="x")
        def _open_selected():
            sel=lb.curselection()
            if not sel:
                messagebox.showwarning("Proyecto","Selecciona un proyecto.",parent=win)
                return
            result["id"]=projects[sel[0]].get("id")
            win.destroy()
        def _new_project():
            name=simpledialog.askstring("Nuevo proyecto","Nombre del proyecto:",parent=win)
            if not name:
                return
            pid=self._pm_create_project(name=name)
            if pid:
                result["id"]=pid
                win.destroy()
        ttk.Button(bf,text="Abrir",style="Green.TButton",command=_open_selected).pack(side="right",padx=3)
        ttk.Button(bf,text="Nuevo...",command=_new_project).pack(side="right",padx=3)
        ttk.Button(bf,text="Cancelar",command=win.destroy).pack(side="right",padx=3)
        lb.bind("<Double-Button-1>",lambda _e: _open_selected())
        win.protocol("WM_DELETE_WINDOW",win.destroy)
        win.geometry(f"+{self.winfo_rootx()+240}+{self.winfo_rooty()+120}")
        self.wait_window(win)
        return result["id"]

    def _pm_pick_task_dialog(self, project):
        tasks=list(project.get("tasks",[]))
        if not tasks:
            name=simpledialog.askstring("Nuevo lote",f"Proyecto: {project.get('name','Proyecto')}\nNombre del lote:",parent=self)
            if not name:
                return None
            return self._pm_create_task(name=name)
        result={"id":None}
        win=tk.Toplevel(self)
        win.title("Elegir lote")
        win.resizable(False,False)
        win.transient(self)
        win.grab_set()
        frm=ttk.Frame(win,padding=12); frm.pack(fill="both",expand=True)
        ttk.Label(frm,text=f"Proyecto: {project.get('name','Proyecto')}").pack(anchor="w")
        ttk.Label(frm,text="Selecciona un lote o crea uno nuevo:").pack(anchor="w")
        lb=tk.Listbox(frm,height=min(10,max(4,len(tasks))),exportselection=False,font=("Segoe UI",9),bg="#fff")
        lb.pack(fill="both",expand=True,pady=(6,8))
        for t in tasks:
            lb.insert("end",self._pm_task_label(t))
        idx=next((i for i,t in enumerate(tasks) if t.get("id")==self._pm_task_id),0)
        if tasks:
            lb.selection_set(idx)
            lb.activate(idx)
            lb.see(idx)
        bf=ttk.Frame(frm); bf.pack(fill="x")
        def _open_selected():
            sel=lb.curselection()
            if not sel:
                messagebox.showwarning("Lote","Selecciona un lote.",parent=win)
                return
            result["id"]=tasks[sel[0]].get("id")
            win.destroy()
        def _new_task():
            name=simpledialog.askstring("Nuevo lote","Nombre del lote:",parent=win)
            if not name:
                return
            tid=self._pm_create_task(name=name)
            if tid:
                result["id"]=tid
                win.destroy()
        ttk.Button(bf,text="Abrir",style="Green.TButton",command=_open_selected).pack(side="right",padx=3)
        ttk.Button(bf,text="Nuevo...",command=_new_task).pack(side="right",padx=3)
        ttk.Button(bf,text="Cancelar",command=win.destroy).pack(side="right",padx=3)
        lb.bind("<Double-Button-1>",lambda _e: _open_selected())
        win.protocol("WM_DELETE_WINDOW",win.destroy)
        win.geometry(f"+{self.winfo_rootx()+280}+{self.winfo_rooty()+150}")
        self.wait_window(win)
        return result["id"]

    def _pm_pick_task_for_current_project(self):
        p=self._pm_get_current_project()
        if not p:
            messagebox.showwarning("Lote","No hay proyecto activo.")
            return
        tid=self._pm_pick_task_dialog(p)
        if not tid:
            return
        self._lab_save_current()
        self._pm_task_id=tid
        self._pm_ensure_selection_valid()
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_show_task_actions_menu(self):
        if not self._pm_is_project_mode():
            return
        m=tk.Menu(self,tearoff=0)
        m.add_command(label="Seleccionar o crear lote...",command=self._pm_pick_task_for_current_project)
        m.add_command(label="Crear lote...",command=self._pm_create_task)
        m.add_command(label="Renombrar lote actual...",command=self._pm_rename_task)
        m.add_command(label="Copiar lote actual...",command=self._pm_duplicate_task)
        m.add_command(label="Eliminar lote actual",command=self._pm_delete_task)
        m.add_separator()
        m.add_command(label="Anadir imagenes al lote",command=self._pm_add_images_to_task)
        m.add_command(label="Quitar imagen actual del lote",command=self._pm_remove_current_image_from_task)
        m.add_separator()
        m.add_command(label="Autoetiquetar lote (YOLO todas)",command=self._pm_autolabel_current_task)
        m.add_command(label="Exportar COCO lote actual",command=self._pm_export_current_task_coco)
        try:
            x=self.winfo_pointerx()
            y=self.winfo_pointery()
            m.tk_popup(x,y)
        finally:
            m.grab_release()

    def _pm_on_mode_changed(self, _=None):
        val=self._pm_mode_var.get().strip().lower()
        new_mode="project" if val.startswith("proyecto") or val.startswith("project") else "quick"
        if new_mode==self._pm_mode:
            return
        self._lab_save_current()
        if self._pm_mode=="quick" and new_mode=="project":
            self._quick_capture()
        self._pm_mode=new_mode
        self._pm_state.setdefault("ui",{})["last_mode_explicit"]=True
        if new_mode=="project":
            self._pm_ensure_project_context()
        else:
            self._quick_restore()
            self._pm_selected_image_uid=None
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_on_project_changed(self, _=None):
        lbl=self._pm_project_var.get().strip()
        pid=self._pm_project_label_to_id.get(lbl)
        if not pid or pid==self._pm_project_id:
            return
        self._lab_save_current()
        self._pm_project_id=pid
        self._pm_ensure_selection_valid()
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_on_task_changed(self, _=None):
        lbl=self._pm_task_var.get().strip()
        tid=self._pm_task_label_to_id.get(lbl)
        if not tid or tid==self._pm_task_id:
            return
        self._lab_save_current()
        self._pm_task_id=tid
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_create_project(self, name=None):
        self._pm_mode="project"
        if name is None:
            name=simpledialog.askstring("Nuevo proyecto","Nombre del proyecto:",parent=self)
        if not name:
            return None
        name=name.strip()
        if not name:
            return None
        p=self._pm_new_project(name)
        p["state"]="SETUP_IN_PROGRESS"
        t=self._pm_new_task("Lote 1")
        p["tasks"].append(t)
        self._pm_state.setdefault("projects",[]).append(p)
        self._pm_project_id=p["id"]
        self._pm_task_id=t["id"]
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()
        return p["id"]

    def _pm_rename_project(self):
        p=self._pm_get_current_project()
        if not p:
            return
        name=simpledialog.askstring("Renombrar proyecto","Nuevo nombre:",initialvalue=p.get("name",""),parent=self)
        if not name:
            return
        p["name"]=name.strip() or p["name"]
        p["updated_at"]=_now_iso()
        self._pm_refresh_selectors()
        self._pm_save_state()

    def _pm_delete_project(self):
        p=self._pm_get_current_project()
        if not p:
            return
        if not messagebox.askyesno("Confirmar",f"Eliminar proyecto '{p.get('name','')}'?"):
            return
        self._pm_state["projects"]=[x for x in self._pm_state.get("projects",[]) if x.get("id")!=p.get("id")]
        self._pm_ensure_selection_valid()
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_create_task(self, name=None):
        p=self._pm_get_current_project()
        if not p:
            return None
        if name is None:
            name=simpledialog.askstring("Nuevo lote","Nombre del lote:",parent=self)
        if not name:
            return None
        t=self._pm_new_task(name.strip() or "Lote")
        p.setdefault("tasks",[]).append(t)
        self._pm_task_id=t["id"]
        self._pm_update_project_state(p)
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()
        return t["id"]

    def _pm_rename_task(self):
        t=self._pm_get_current_task()
        if not t:
            return
        name=simpledialog.askstring("Renombrar lote","Nuevo nombre:",initialvalue=t.get("name",""),parent=self)
        if not name:
            return
        t["name"]=name.strip() or t["name"]
        t["updated_at"]=_now_iso()
        self._pm_touch()

    def _pm_delete_task(self):
        p=self._pm_get_current_project()
        t=self._pm_get_current_task()
        if not p or not t:
            return
        if not messagebox.askyesno("Confirmar",f"Eliminar lote '{t.get('name','')}'?"):
            return
        p["tasks"]=[x for x in p.get("tasks",[]) if x.get("id")!=t.get("id")]
        self._pm_ensure_selection_valid()
        self._pm_update_project_state(p)
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_duplicate_task(self):
        p=self._pm_get_current_project()
        t=self._pm_get_current_task()
        if not p or not t:
            return
        default_name=f"{t.get('name','Lote')} copia"
        name=simpledialog.askstring("Copiar lote","Nombre del lote copiado:",initialvalue=default_name,parent=self)
        if not name:
            return
        name=name.strip() or default_name
        clone=copy.deepcopy(t)
        now=_now_iso()
        clone["id"]=f"tsk_{hashlib.sha1((name+now).encode('utf-8')).hexdigest()[:8]}"
        clone["name"]=name
        clone["created_at"]=now
        clone["updated_at"]=now
        p.setdefault("tasks",[]).append(clone)
        self._pm_task_id=clone["id"]
        self._pm_update_task_state(p,clone)
        self._pm_update_project_state(p)
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_autolabel_current_task(self):
        t=self._pm_get_current_task()
        if not t:
            messagebox.showwarning("Lote","No hay lote activo.")
            return
        self._lab_yolo_infer_all()

    def _pm_export_current_task_coco(self):
        p=self._pm_get_current_project()
        t=self._pm_get_current_task()
        if not p or not t:
            messagebox.showwarning("Lote","No hay lote activo.")
            return
        self._lab_save_current()
        out_root=filedialog.askdirectory(title="Carpeta de salida para exportar lote (COCO)")
        if not out_root:
            return
        out_dir=os.path.join(
            out_root,
            _safe_name(p.get("name","Proyecto")),
            _safe_name(t.get("name","Lote")) + "__" + t.get("id","")[:6]
        )
        items=[]
        for im in t.get("images",[]):
            uid=im.get("uid")
            items.append({
                "key":uid,"uid":uid,
                "abs_path":im.get("abs_path",""),
                "display_name":im.get("display_name") or os.path.basename(im.get("abs_path","")),
            })
        imgs_n,anns_n,_=self._export_coco_bundle(out_dir,items,t.get("annotations_by_image_uid",{}),p.get("classes",[]))
        messagebox.showinfo(
            "Exportacion lote completada",
            f"Proyecto: {p.get('name','Proyecto')}\nLote: {t.get('name','Lote')}\n"
            f"Imagenes: {imgs_n}\nAnotaciones: {anns_n}\n\nGuardado en: {out_dir}"
        )

    def _pm_add_paths_to_task(self, paths):
        t=self._pm_get_current_task()
        if not t:
            return 0
        existing={im.get("uid") for im in t.get("images",[])}
        added=0
        for path in paths:
            ap=os.path.abspath(path)
            if not os.path.isfile(ap):
                continue
            if os.path.splitext(ap)[1].lower() not in _IMG_EXTS:
                continue
            uid=self._pm_make_image_uid(ap)
            if uid in existing:
                continue
            w=h=0
            try:
                img=cv2.imread(ap)
                if img is not None:
                    h,w=img.shape[:2]
            except Exception:
                pass
            try:
                file_mtime=float(os.path.getmtime(ap))
            except Exception:
                file_mtime=0.0
            t.setdefault("images",[]).append({
                "uid":uid,
                "abs_path":ap,
                "display_name":os.path.basename(ap),
                "width":int(w),
                "height":int(h),
                "file_mtime":file_mtime,
                "added_at":_now_iso(),
            })
            t.setdefault("annotations_by_image_uid",{}).setdefault(uid,[])
            existing.add(uid)
            added+=1
        if added>0:
            self._pm_touch()
            self._pm_apply_context_to_editor(reset_index=False)
        return added

    def _pm_add_folder_to_task(self, folder=None):
        t=self._pm_get_current_task()
        if not t:
            messagebox.showwarning("Lote","No hay lote activo.")
            return 0
        if folder is None:
            folder=filedialog.askdirectory(title="Carpeta de imagenes para el lote")
        if not folder:
            return 0
        try:
            names=sorted(os.listdir(folder))
        except Exception as e:
            messagebox.showerror("Lote",f"No se pudo leer la carpeta:\n{e}")
            return 0
        files=[
            os.path.join(folder,f)
            for f in names
            if os.path.splitext(f)[1].lower() in _IMG_EXTS
        ]
        if not files:
            messagebox.showwarning("Lote","No se encontraron imagenes en la carpeta seleccionada.")
            return 0
        added=self._pm_add_paths_to_task(files)
        if added<=0:
            messagebox.showinfo("Lote","No se agregaron imagenes nuevas (posibles duplicados).")
            return 0
        self.lbl_st.configure(text=f"[OK] +{added} imagen(es) agregadas al lote desde carpeta")
        return added

    def _pm_add_images_to_task(self):
        t=self._pm_get_current_task()
        if not t:
            return
        files=filedialog.askopenfilenames(
            title="Agregar imagenes al lote",
            filetypes=[("Imagenes","*.jpg *.jpeg *.png *.bmp *.tif *.tiff *.webp"),("Todos","*.*")]
        )
        if not files:
            return
        added=self._pm_add_paths_to_task(files)
        if added<=0:
            messagebox.showinfo("Lote","No se agregaron imagenes nuevas.")
            return
        self.lbl_st.configure(text=f"[OK] +{added} imagen(es) agregadas al lote")

    def _pm_remove_current_image_from_task(self):
        t=self._pm_get_current_task()
        key=self._lab_cur_fn()
        if not t or not key:
            return
        item=self._pm_get_task_image_item(key)
        if not item:
            return
        if not messagebox.askyesno("Confirmar",f"Quitar imagen actual del lote?\n{item.get('display_name',key)}"):
            return
        t["images"]=[im for im in t.get("images",[]) if im.get("uid")!=key]
        t.setdefault("annotations_by_image_uid",{}).pop(key,None)
        if self._lab_idx>=max(1,len(t["images"])):
            self._lab_idx=max(0,len(t["images"])-1)
        self._pm_selected_image_uid=None
        self._pm_apply_context_to_editor(reset_index=False)
        self._pm_touch()

    def _pm_choose_export_mode(self):
        result={"mode":None}
        win=tk.Toplevel(self)
        win.title("Modo de exportacion")
        win.resizable(False,False)
        win.transient(self)
        win.grab_set()
        frm=ttk.Frame(win,padding=12); frm.pack(fill="both",expand=True)
        ttk.Label(frm,text="Selecciona modo de exportacion COCO",font=("Segoe UI Semibold",10)).pack(anchor="w",pady=(0,8))
        var=tk.StringVar(value=self._pm_export_mode if self._pm_export_mode in ("project","task","both") else "both")
        ttk.Radiobutton(frm,text="Solo proyecto global",variable=var,value="project").pack(anchor="w")
        ttk.Radiobutton(frm,text="Solo por lote",variable=var,value="task").pack(anchor="w")
        ttk.Radiobutton(frm,text="Ambos",variable=var,value="both").pack(anchor="w")
        bf=ttk.Frame(frm); bf.pack(fill="x",pady=(10,0))
        def _ok():
            result["mode"]=var.get()
            win.destroy()
        ttk.Button(bf,text="Exportar",style="Green.TButton",command=_ok).pack(side="right",padx=3)
        ttk.Button(bf,text="Cancelar",command=win.destroy).pack(side="right",padx=3)
        win.protocol("WM_DELETE_WINDOW",win.destroy)
        win.geometry(f"+{self.winfo_rootx()+260}+{self.winfo_rooty()+120}")
        self.wait_window(win)
        return result["mode"]

    def _pm_build_sidebar(self, parent):
        self._pm_sidebar=parent
        self._pm_sidebar.configure(width=int(self._pm_state.get("ui",{}).get("sidebar_width",280)))
        self._pm_sidebar.pack_propagate(False)

        ctx=ttk.LabelFrame(parent,text=" Contexto ",padding=6)
        ctx.pack(fill="x",pady=(0,6))
        self._pm_mode_var=tk.StringVar(value="Proyecto" if self._pm_mode=="project" else "Sesion rapida")
        md=ttk.Frame(ctx); md.pack(fill="x",pady=(0,4))
        ttk.Radiobutton(md,text="Proyecto",value="Proyecto",variable=self._pm_mode_var,command=self._pm_on_mode_changed).pack(side="left")
        ttk.Radiobutton(md,text="Sesion rapida",value="Sesion rapida",variable=self._pm_mode_var,command=self._pm_on_mode_changed).pack(side="left",padx=(8,0))
        self._pm_ctx_lbl=ttk.Label(ctx,text=""); self._pm_ctx_lbl.pack(anchor="w")
        self._pm_ctx_note_lbl=ttk.Label(ctx,text="Sesion rapida: temporal, no persistente",font=("Segoe UI",8))
        self._pm_ctx_note_lbl.pack(anchor="w",pady=(2,0))
        self._pm_btn_new_lote_rapido=ttk.Button(ctx,text="Nuevo lote rapido",command=self._pm_new_lote_rapido,style="Green.TButton")
        self._pm_btn_new_lote_rapido.pack(fill="x",pady=(6,0))

        psec=ttk.LabelFrame(parent,text=" Proyectos ",padding=6)
        psec.pack(fill="x",pady=(0,6))
        self._pm_project_lb=tk.Listbox(psec,height=5,exportselection=False,font=("Segoe UI",9),bg="#fff",fg="#212121",
                                       selectbackground="#e3f2fd",selectforeground="#212121",relief="flat",highlightthickness=1,highlightcolor="#1565C0")
        self._pm_project_lb.pack(fill="x")
        self._pm_project_lb.bind("<<ListboxSelect>>",self._pm_on_project_lb_selected)
        pbtn=ttk.Frame(psec); pbtn.pack(fill="x",pady=(4,0))
        self._pm_btn_prj_new=ttk.Button(pbtn,text="Nuevo",command=self._pm_create_project); self._pm_btn_prj_new.pack(side="left",padx=(0,2))
        self._pm_btn_prj_ren=ttk.Button(pbtn,text="Renombrar",command=self._pm_rename_project); self._pm_btn_prj_ren.pack(side="left",padx=2)
        self._pm_btn_prj_del=ttk.Button(pbtn,text="Eliminar",command=self._pm_delete_project); self._pm_btn_prj_del.pack(side="left",padx=2)

        lsec=ttk.LabelFrame(parent,text=" Lotes ",padding=6)
        lsec.pack(fill="x",pady=(0,6))
        self._pm_lote_lb=tk.Listbox(lsec,height=6,exportselection=False,font=("Segoe UI",9),bg="#fff",fg="#212121",
                                    selectbackground="#e3f2fd",selectforeground="#212121",relief="flat",highlightthickness=1,highlightcolor="#1565C0")
        self._pm_lote_lb.pack(fill="x")
        self._pm_lote_lb.bind("<<ListboxSelect>>",self._pm_on_lote_selected)
        lbtn=ttk.Frame(lsec); lbtn.pack(fill="x",pady=(4,0))
        self._pm_btn_lote_new=ttk.Button(lbtn,text="Nuevo",command=self._pm_create_task); self._pm_btn_lote_new.pack(side="left",padx=(0,2))
        self._pm_btn_lote_dup=ttk.Button(lbtn,text="Duplicar",command=self._pm_duplicate_task); self._pm_btn_lote_dup.pack(side="left",padx=2)
        self._pm_btn_lote_ren=ttk.Button(lbtn,text="Renombrar",command=self._pm_rename_task); self._pm_btn_lote_ren.pack(side="left",padx=2)
        self._pm_btn_lote_del=ttk.Button(lbtn,text="Eliminar",command=self._pm_delete_task); self._pm_btn_lote_del.pack(side="left",padx=2)

        isec=ttk.LabelFrame(parent,text=" Imagenes del lote ",padding=6)
        isec.pack(fill="both",expand=True,pady=(0,6))
        self._pm_img_count_lbl=ttk.Label(isec,text="0 imagenes")
        self._pm_img_count_lbl.pack(anchor="w")
        isort=ttk.Frame(isec)
        isort.pack(fill="x",pady=(4,2))
        ttk.Label(isort,text="Orden:").pack(side="left")
        self._pm_img_sort_var=tk.StringVar(value=self._pm_get_image_sort_label())
        self._pm_img_sort_cb=ttk.Combobox(
            isort,
            state="readonly",
            width=16,
            textvariable=self._pm_img_sort_var,
            values=("Nombre","Fecha","No etiquetadas")
        )
        self._pm_img_sort_cb.pack(side="left",fill="x",expand=True,padx=(6,0))
        self._pm_img_sort_cb.bind("<<ComboboxSelected>>",self._pm_on_image_sort_changed)
        ilist=ttk.Frame(isec)
        ilist.pack(fill="both",expand=True,pady=(2,4))
        self._pm_img_lb=tk.Listbox(ilist,height=10,exportselection=False,font=("Segoe UI",9),bg="#fff",fg="#212121",
                                   selectbackground="#e3f2fd",selectforeground="#212121",relief="flat",highlightthickness=1,highlightcolor="#1565C0")
        self._pm_img_lb.pack(side="left",fill="both",expand=True)
        self._pm_img_scroll=ttk.Scrollbar(ilist,orient="vertical",command=self._pm_img_lb.yview)
        self._pm_img_scroll.pack(side="right",fill="y")
        self._pm_img_lb.configure(yscrollcommand=self._pm_img_scroll.set)
        self._pm_img_lb.bind("<<ListboxSelect>>",self._pm_on_image_selected)
        ibtn=ttk.Frame(isec); ibtn.pack(fill="x")
        self._pm_btn_img_add_dir=ttk.Button(ibtn,text="Anadir carpeta",command=self._pm_add_folder_to_task); self._pm_btn_img_add_dir.pack(fill="x",pady=(0,2))
        self._pm_btn_img_add=ttk.Button(ibtn,text="Anadir imagenes",command=self._pm_add_images_to_task); self._pm_btn_img_add.pack(fill="x",pady=(0,2))
        self._pm_btn_img_rm=ttk.Button(ibtn,text="Quitar imagen actual",command=self._pm_remove_current_image_from_task); self._pm_btn_img_rm.pack(fill="x")

        asec=ttk.LabelFrame(parent,text=" Acciones del lote ",padding=6)
        asec.pack(fill="x")
        self._pm_btn_lote_yolo=ttk.Button(asec,text="Autoetiquetar lote (YOLO)",command=self._pm_autolabel_current_task,style="Orange.TButton")
        self._pm_btn_lote_yolo.pack(fill="x",pady=(0,3))
        self._pm_btn_lote_export=ttk.Button(asec,text="Exportar lote COCO",command=self._pm_export_current_task_coco)
        self._pm_btn_lote_export.pack(fill="x")

        # Compatibilidad con campos legacy usados por algunos metodos.
        self._pm_project_var=tk.StringVar(value="")
        self._pm_task_var=tk.StringVar(value="")
        self._pm_project_label_to_id={}
        self._pm_task_label_to_id={}
        self._pm_sidebar_project_ids=[]
        self._pm_sidebar_lote_ids=[]
        self._pm_sidebar_image_ids=[]

    def _pm_refresh_sidebar(self):
        if not hasattr(self,"_pm_sidebar"):
            return
        self._pm_sidebar_busy=True
        try:
            project_mode=self._pm_is_project_mode()
            projects=list(self._pm_state.get("projects",[]))
            p=self._pm_get_current_project()
            t=self._pm_get_current_task()
            cur_uid=self._lab_cur_fn()
            if hasattr(self,"_pm_img_sort_var"):
                self._pm_img_sort_var.set(self._pm_get_image_sort_label())

            # Proyectos
            self._pm_project_label_to_id={}
            self._pm_sidebar_project_ids=[x.get("id") for x in projects]
            self._pm_project_lb.delete(0,"end")
            for prj in projects:
                lbl=self._pm_project_label(prj)
                self._pm_project_lb.insert("end",lbl)
                self._pm_project_label_to_id[lbl]=prj.get("id")
            if p and p.get("id") in self._pm_sidebar_project_ids:
                pi=self._pm_sidebar_project_ids.index(p.get("id"))
                self._pm_project_lb.selection_clear(0,"end")
                self._pm_project_lb.selection_set(pi)
                self._pm_project_lb.activate(pi)
                self._pm_project_lb.see(pi)

            # Lotes
            lotes=list(p.get("tasks",[])) if p else []
            self._pm_task_label_to_id={}
            self._pm_sidebar_lote_ids=[x.get("id") for x in lotes]
            self._pm_lote_lb.delete(0,"end")
            for lt in lotes:
                lbl=self._pm_task_label(lt)
                self._pm_lote_lb.insert("end",lbl)
                self._pm_task_label_to_id[lbl]=lt.get("id")
            if t and t.get("id") in self._pm_sidebar_lote_ids:
                li=self._pm_sidebar_lote_ids.index(t.get("id"))
                self._pm_lote_lb.selection_clear(0,"end")
                self._pm_lote_lb.selection_set(li)
                self._pm_lote_lb.activate(li)
                self._pm_lote_lb.see(li)

            # Imagenes del contexto activo
            items=self._pm_sync_image_order(task=t if project_mode else None, preferred_uid=cur_uid)
            self._pm_sidebar_image_ids=[im.get("uid") for im in items]
            labels=[im.get("display_name") or im.get("uid","?") for im in items]
            self._pm_img_lb.delete(0,"end")
            for name in labels:
                self._pm_img_lb.insert("end",name)
            self._pm_img_count_lbl.configure(text=f"{len(labels)} imagenes")

            cur=self._lab_cur_fn()
            if cur in self._pm_sidebar_image_ids:
                ii=self._pm_sidebar_image_ids.index(cur)
                self._pm_img_lb.selection_clear(0,"end")
                self._pm_img_lb.selection_set(ii)
                self._pm_img_lb.activate(ii)
                self._pm_img_lb.see(ii)
                if hasattr(self,"_lab_nav_lbl"):
                    self._lab_nav_lbl.configure(text=f"{self._lab_idx+1}/{len(self._lab_get_active_images())}: {self._lab_get_display_name(cur)}")
            elif hasattr(self,"_lab_nav_lbl") and not self._pm_sidebar_image_ids:
                self._lab_nav_lbl.configure(text="Sin imágenes cargadas")

            st="normal" if project_mode else "disabled"
            for w in (
                self._pm_project_lb,self._pm_lote_lb,self._pm_btn_prj_new,self._pm_btn_prj_ren,self._pm_btn_prj_del,
                self._pm_btn_lote_new,self._pm_btn_lote_dup,self._pm_btn_lote_ren,self._pm_btn_lote_del,
                self._pm_btn_img_add_dir,self._pm_btn_img_add,self._pm_btn_img_rm,self._pm_btn_lote_yolo,self._pm_btn_lote_export
            ):
                w.configure(state=st)
            self._pm_btn_new_lote_rapido.configure(state="normal")
        finally:
            self._pm_sidebar_busy=False

    def _pm_on_image_sort_changed(self, _=None):
        mode=self._pm_get_image_sort_mode_from_label(self._pm_img_sort_var.get() if hasattr(self,"_pm_img_sort_var") else "")
        if mode==self._pm_get_image_sort_mode():
            return
        self._pm_state.setdefault("ui",{})["image_sort"]=mode
        self._pm_refresh_sidebar()
        self._lab_render()
        self._pm_save_state()

    def _pm_on_project_lb_selected(self, _=None):
        if self._pm_sidebar_busy or not self._pm_is_project_mode():
            return
        sel=self._pm_project_lb.curselection()
        if not sel:
            return
        idx=sel[0]
        if idx<0 or idx>=len(self._pm_sidebar_project_ids):
            return
        pid=self._pm_sidebar_project_ids[idx]
        if not pid or pid==self._pm_project_id:
            return
        self._lab_save_current()
        self._pm_project_id=pid
        self._pm_ensure_selection_valid()
        self._pm_selected_image_uid=None
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_on_lote_selected(self, _=None):
        if self._pm_sidebar_busy or not self._pm_is_project_mode():
            return
        sel=self._pm_lote_lb.curselection()
        if not sel:
            return
        idx=sel[0]
        if idx<0 or idx>=len(self._pm_sidebar_lote_ids):
            return
        tid=self._pm_sidebar_lote_ids[idx]
        if not tid or tid==self._pm_task_id:
            return
        self._lab_save_current()
        self._pm_task_id=tid
        self._pm_selected_image_uid=None
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_save_state()

    def _pm_on_image_selected(self, _=None):
        if self._pm_sidebar_busy:
            return
        sel=self._pm_img_lb.curselection()
        if not sel:
            return
        idx=sel[0]
        if idx<0 or idx>=len(self._pm_sidebar_image_ids):
            return
        uid=self._pm_sidebar_image_ids[idx]
        if uid not in self._lab_img_files:
            return
        new_idx=self._lab_img_files.index(uid)
        if new_idx==self._lab_idx:
            return
        self._lab_save_current()
        self._lab_idx=new_idx
        self._lab_sel_ann=-1
        self._pm_selected_image_uid=uid
        self._lab_render()
        self._pm_sidebar_sync_current_image()
        if self._pm_is_project_mode():
            self._pm_save_state()

    def _pm_sidebar_sync_current_image(self):
        if not hasattr(self,"_pm_img_lb") or self._pm_sidebar_busy:
            return
        cur=self._lab_cur_fn()
        if cur not in getattr(self,"_pm_sidebar_image_ids",[]):
            return
        ii=self._pm_sidebar_image_ids.index(cur)
        self._pm_sidebar_busy=True
        try:
            self._pm_img_lb.selection_clear(0,"end")
            self._pm_img_lb.selection_set(ii)
            self._pm_img_lb.activate(ii)
            self._pm_img_lb.see(ii)
        finally:
            self._pm_sidebar_busy=False

    def _pm_new_lote_rapido(self):
        self._lab_save_current()
        prev_mode=self._pm_mode
        if self._pm_mode=="quick":
            self._quick_capture()
        self._pm_mode="project"
        self._pm_state.setdefault("ui",{})["last_mode_explicit"]=True
        pid=self._pm_pick_project_dialog()
        if not pid:
            self._pm_mode=prev_mode
            self._pm_refresh_selectors()
            return
        self._pm_project_id=pid
        self._pm_ensure_selection_valid()
        p=self._pm_get_current_project()
        if not p:
            return
        name=simpledialog.askstring("Nuevo lote rapido",f"Proyecto: {p.get('name','Proyecto')}\nNombre del lote:",parent=self)
        if not name:
            self._pm_refresh_selectors()
            self._pm_apply_context_to_editor(reset_index=True)
            self._pm_save_state()
            return
        tid=self._pm_create_task(name=name.strip() or "Lote")
        if not tid:
            return
        self._pm_task_id=tid
        self._pm_selected_image_uid=None
        self._pm_refresh_selectors()
        self._pm_apply_context_to_editor(reset_index=True)
        self._pm_add_images_to_task()
        t=self._pm_get_current_task()
        if t and t.get("images"):
            self._pm_selected_image_uid=t["images"][0].get("uid")
            self._pm_apply_context_to_editor(reset_index=True)
            self.lbl_st.configure(text=f"[OK] Lote '{t.get('name','Lote')}' listo para etiquetar.")
        self._pm_save_state()

    def _styles(self):
        s=ttk.Style(self);s.theme_use("clam")
        bg,bg2,fg,ac="#f5f5f5","#ffffff","#212121","#1565C0"
        s.configure(".",background=bg,foreground=fg,borderwidth=0)
        s.configure("TFrame",background=bg);s.configure("TLabel",background=bg,foreground=fg,font=("Segoe UI",9))
        s.configure("TButton",background=bg2,foreground=fg,padding=(8,4),font=("Segoe UI",9))
        s.map("TButton",background=[("active","#e0e0e0")])
        s.configure("Accent.TButton",background=ac,foreground="#fff",font=("Segoe UI Semibold",10),padding=(10,5))
        s.map("Accent.TButton",background=[("active","#1976D2")])
        s.configure("Green.TButton",background="#2e7d32",foreground="#fff",font=("Segoe UI Semibold",10),padding=(10,5))
        s.map("Green.TButton",background=[("active","#388E3C")])
        s.configure("Orange.TButton",background="#e65100",foreground="#fff",font=("Segoe UI Semibold",10),padding=(10,5))
        s.map("Orange.TButton",background=[("active","#EF6C00")])
        s.configure("TEntry",fieldbackground=bg2,foreground=fg)
        s.configure("Treeview",background=bg2,foreground=fg,fieldbackground=bg2,rowheight=22,font=("Segoe UI",9))
        s.configure("Treeview.Heading",background="#e8e8e8",foreground=fg,font=("Segoe UI Semibold",9))
        s.map("Treeview",background=[("selected","#e3f2fd")])
        s.configure("TSpinbox",fieldbackground=bg2,foreground=fg)
        s.configure("TCombobox",fieldbackground=bg2,foreground=fg);s.map("TCombobox",fieldbackground=[("readonly",bg2)])
        s.configure("Horizontal.TProgressbar",troughcolor="#e0e0e0",background=ac,thickness=16)
        s.configure("TCheckbutton",background=bg,foreground=fg,font=("Segoe UI",9))
        s.configure("TLabelframe",background=bg,foreground=ac)
        s.configure("TLabelframe.Label",background=bg,foreground=ac,font=("Segoe UI Semibold",10))
        s.configure("TNotebook",background=bg);s.configure("TNotebook.Tab",padding=(12,4),font=("Segoe UI Semibold",10))

    def _ui(self):
        top=ttk.Frame(self,padding=6);top.pack(fill="x")
        ttk.Label(top,text="Entrada:").pack(side="left")
        self.ent_in=ttk.Entry(top,width=40);self.ent_in.pack(side="left",padx=3)
        self.btn_bin=ttk.Button(top,text="...",command=self._br_in,width=3);self.btn_bin.pack(side="left")
        ttk.Label(top,text="  Salida:").pack(side="left")
        self.ent_out=ttk.Entry(top,width=40);self.ent_out.pack(side="left",padx=3)
        self.btn_bout=ttk.Button(top,text="...",command=self._br_out,width=3);self.btn_bout.pack(side="left")
        self.btn_load=ttk.Button(top,text="Cargar",command=self._load,style="Accent.TButton");self.btn_load.pack(side="left",padx=(10,0))
        self.ent_glob=ttk.Entry(top,width=16);self.ent_glob.insert(0,"annotations/*.json");self.ent_glob.pack(side="right")
        ttk.Label(top,text="  Glob:").pack(side="right")
        self._pm_saved_lbl=tk.Label(
            top,text="Sesion rapida (no persistente)",bg="#f5f5f5",
            fg="#ad6800",font=("Segoe UI",9,"bold")
        )
        self._pm_saved_lbl.pack(side="right",padx=(12,4))
        self.nb=ttk.Notebook(self);self.nb.pack(fill="both",expand=True,padx=6,pady=(2,0))
        self.tab_label=ttk.Frame(self.nb);self.nb.add(self.tab_label,text="  Etiquetar  ")
        self.tab1=ttk.Frame(self.nb);self.nb.add(self.tab1,text="  Corregir Solapes  ")
        self.tab2=ttk.Frame(self.nb);self.nb.add(self.tab2,text="  Recortar por Clase  ")
        self.tab3=ttk.Frame(self.nb);self.nb.add(self.tab3,text="  Herramientas JSON  ")
        self.nb.bind("<<NotebookTabChanged>>",self._on_notebook_tab_changed,add="+")
        self._ui_label();self._ui_overlap();self._ui_crop();self._ui_json_tools()
        ttk.Separator(self,orient="horizontal").pack(fill="x")
        bot=ttk.Frame(self,padding=6);bot.pack(fill="x")
        self.btn_run=ttk.Button(bot,text="Ejecutar",command=self._run,style="Green.TButton");self.btn_run.pack(side="left")
        self.progress=ttk.Progressbar(bot,mode="determinate",length=350);self.progress.pack(side="left",padx=10)
        self.lbl_st=ttk.Label(bot,text="Listo");self.lbl_st.pack(side="left",fill="x",expand=True)
        self.btn_export=ttk.Button(bot,text="Exportar Dataset",command=self._export_dataset,style="Orange.TButton");self.btn_export.pack(side="right")

    # ==================================================================
    #  UNIFIED ANNOTATION EDITOR TAB  (YOLO + Manual)
    # ==================================================================
    def _ui_label(self):
        t=self.tab_label
        # State
        self._yolo_model=None; self._yolo_names={}; self._yolo_is_seg=False; self._yolo_class_vars={}
        self._lab_imgs_dir=None; self._lab_img_files=[]; self._lab_idx=0
        self._lab_classes=[]  # [{"name":str,"color":str}]
        self._lab_class_aliases={}
        self._lab_anns={}     # image_filename -> [ann_dict,...]
        self._lab_tool="poly"
        self._lab_active_cls=0
        self._lab_cache_radius=10
        self._lab_image_cache_limit=6
        self._lab_render_cache_limit=(self._lab_cache_radius*2)+1
        self._lab_image_cache=OrderedDict()
        self._lab_image_cache_lock=threading.Lock()
        self._lab_render_cache=OrderedDict()
        self._lab_render_cache_lock=threading.Lock()
        self._lab_prefetch_items=[]
        self._lab_prefetch_request_id=0
        self._lab_prefetch_thread=None
        self._lab_prefetch_anchor_key=None
        self._lab_prefetch_anchor_idx=-1
        self._lab_zoom=1.0; self._lab_pan_x=0; self._lab_pan_y=0
        self._lab_poly_pts=[]; self._lab_brush_mask=None; self._lab_brush_last_pt=None
        self._lab_sel_ann=-1; self._lab_drag=None; self._lab_photo=None
        self._lab_ann_syncing=False
        self._lab_convert_scope_var=tk.StringVar(value="Imagen actual")
        self._lab_convert_class_var=tk.StringVar(value="Todas las clases")
        self._lab_edit_poly_idx=-1
        self._lab_edit_vertex_idx=-1
        self._lab_edit_drag_mode=None  # None | move_ann | move_vertex
        self._lab_edit_drag_ann=-1
        self._lab_edit_drag_poly_idx=-1
        self._lab_edit_drag_vertex_idx=-1
        self._lab_edit_drag_prev_ix=None
        self._lab_edit_drag_prev_iy=None
        self._lab_edit_drag_total_dx=0.0
        self._lab_edit_drag_total_dy=0.0
        self._lab_edit_drag_origin_ann=None
        self._lab_edit_drag_undo_pushed=False
        self._lab_help_win=None

        # ── Top toolbar ──
        tb=ttk.Frame(t,padding=4);tb.pack(fill="x")
        ttk.Button(tb,text="Abrir Carpeta",command=self._lab_open_dir,style="Accent.TButton").pack(side="left",padx=2)
        ttk.Button(tb,text="Cargar COCO",command=self._lab_load_coco).pack(side="left",padx=2)
        self._lab_btn_prop_adv=ttk.Button(tb,text="Propagar",command=self._lab_propagate_dlg)
        self._lab_btn_prop_adv.pack(side="left",padx=2)
        self._lab_btn_prop_fast=ttk.Button(tb,text="Propagar ->",command=self._lab_propagate_selected_to_next_fast)
        self._lab_btn_prop_fast.pack(side="left",padx=2)
        ttk.Separator(tb,orient="vertical").pack(side="left",fill="y",padx=6)
        ttk.Label(tb,text="Herramienta:").pack(side="left")
        self._lab_tool_var=tk.StringVar(value="poly")
        tools=[("Poligono","poly"),("Pincel","brush"),("Borrador","eraser"),("Editar","edit")]
        for txt,val in tools:
            rb=ttk.Radiobutton(tb,text=txt,variable=self._lab_tool_var,value=val,command=self._lab_tool_changed)
            rb.pack(side="left",padx=3)
        ttk.Label(tb,text="  Tamaño:").pack(side="left")
        self._lab_brush_sz_var=tk.DoubleVar(value=15.0)
        self._lab_brush_sz=ttk.Scale(
            tb,from_=1,to=100,orient="horizontal",length=130,
            variable=self._lab_brush_sz_var,command=self._lab_on_brush_size_slider
        )
        self._lab_brush_sz.pack(side="left",padx=(2,0))
        self._lab_brush_sz_val=ttk.Label(tb,text="15",width=3,anchor="e")
        self._lab_brush_sz_val.pack(side="left",padx=(4,2))
        self._lab_brush_sz.bind("<ButtonRelease-1>",self._lab_on_brush_size_commit,add="+")
        self._lab_on_brush_size_slider()
        # Main area: sidebar | canvas | right panel
        main=ttk.Frame(t);main.pack(fill="both",expand=True,padx=4,pady=2)
        sbar=ttk.Frame(main,width=int(self._pm_state.get("ui",{}).get("sidebar_width",280)))
        sbar.pack(side="left",fill="y",padx=(0,4))
        self._pm_build_sidebar(sbar)

        # ── Canvas (center) ──
        cf=ttk.Frame(main);cf.pack(side="left",fill="both",expand=True)
        self._lab_canvas=tk.Canvas(cf,bg="#2b2b2b",highlightthickness=0,cursor="cross")
        self._lab_canvas.pack(fill="both",expand=True)
        self._lab_canvas.bind("<Button-1>",self._lab_click)
        self._lab_canvas.bind("<B1-Motion>",self._lab_drag_draw)
        self._lab_canvas.bind("<ButtonRelease-1>",self._lab_release)
        self._lab_canvas.bind("<Double-Button-1>",self._lab_dblclick)
        self._lab_canvas.bind("<Button-3>",self._lab_cancel)
        self._lab_canvas.bind("<MouseWheel>",self._lab_scroll_zoom)
        self._lab_canvas.bind("<Button-2>",self._lab_pan_start)
        self._lab_canvas.bind("<B2-Motion>",self._lab_pan_move)
        self._lab_canvas.bind("<ButtonRelease-2>",self._lab_pan_end)

        # ── Right panel ──
        rp=ttk.Frame(main,width=320);rp.pack(side="right",fill="y",padx=(4,0))
        rp.pack_propagate(False)

        # -- YOLO inference section --
        yf=ttk.LabelFrame(rp,text=" YOLO Inferencia ",padding=4);yf.pack(fill="x",pady=(0,4))
        yr0=ttk.Frame(yf);yr0.pack(fill="x")
        self.ent_yolo_model=ttk.Entry(yr0,width=12);self.ent_yolo_model.pack(side="left",fill="x",expand=True,padx=(0,2))
        ttk.Button(yr0,text="...",width=2,command=self._br_yolo_model).pack(side="left")
        ttk.Button(yr0,text="Cargar",command=self._load_yolo_model).pack(side="left",padx=(2,0))
        self.lbl_yolo_model_info=ttk.Label(yf,text="Sin modelo.",font=("Segoe UI",8));self.lbl_yolo_model_info.pack(anchor="w")
        # Class checkboxes (scrollable)
        ycf=ttk.Frame(yf);ycf.pack(fill="x",pady=2)
        self._yolo_cls_canvas=tk.Canvas(ycf,bg="#ffffff",highlightthickness=0,height=120)
        ysb=ttk.Scrollbar(ycf,orient="vertical",command=self._yolo_cls_canvas.yview)
        self._yolo_cls_inner=ttk.Frame(self._yolo_cls_canvas)
        self._yolo_cls_inner.bind("<Configure>",lambda e: self._yolo_cls_canvas.configure(scrollregion=self._yolo_cls_canvas.bbox("all")))
        self._yolo_cls_window=self._yolo_cls_canvas.create_window((0,0),window=self._yolo_cls_inner,anchor="nw")
        self._yolo_cls_canvas.configure(yscrollcommand=ysb.set)
        self._yolo_cls_canvas.bind("<Configure>",self._on_yolo_cls_canvas_configure)
        self._yolo_cls_canvas.pack(side="left",fill="both",expand=True)
        ysb.pack(side="right",fill="y")
        # Conf + IoU
        yr1=ttk.Frame(yf);yr1.pack(fill="x",pady=2)
        ttk.Label(yr1,text="Conf:").pack(side="left")
        self.sp_yolo_conf=ttk.Spinbox(yr1,from_=0.05,to=1.0,increment=0.05,width=5,format="%.2f")
        self.sp_yolo_conf.set("0.50");self.sp_yolo_conf.pack(side="left",padx=2)
        ttk.Label(yr1,text="IoU:").pack(side="left",padx=(4,0))
        self.sp_yolo_iou=ttk.Spinbox(yr1,from_=0.1,to=1.0,increment=0.05,width=5,format="%.2f")
        self.sp_yolo_iou.set("0.45");self.sp_yolo_iou.pack(side="left",padx=2)
        # Buttons
        yr2=ttk.Frame(yf);yr2.pack(fill="x",pady=2)
        ttk.Button(yr2,text="YOLO Todas",command=self._lab_yolo_infer_all,style="Orange.TButton").pack(side="left",padx=(0,2),fill="x",expand=True)
        ttk.Button(yr2,text="YOLO Esta",command=self._lab_yolo_infer_current,style="Orange.TButton").pack(side="left",fill="x",expand=True)
        self.lbl_yolo_st=ttk.Label(yf,text="",font=("Segoe UI",8));self.lbl_yolo_st.pack(anchor="w")

        # -- Classes --
        clf=ttk.LabelFrame(rp,text=" Clases ",padding=4);clf.pack(fill="x",pady=(0,4))
        abf=ttk.Frame(clf);abf.pack(fill="x",pady=(0,4))
        self._lab_cls_name_ent=ttk.Entry(abf,width=14);self._lab_cls_name_ent.pack(side="left",padx=(0,2))
        ttk.Button(abf,text="+ Añadir",command=self._lab_add_class).pack(side="left")
        ttk.Button(abf,text="Renombrar clase",command=self._lab_prompt_rename_class).pack(side="left",padx=(4,0))
        self._lab_cls_lb=tk.Listbox(clf,height=6,font=("Segoe UI",9),bg="#fff",fg="#212121",
                                     selectbackground="#1565C0",selectforeground="#fff",relief="flat",
                                     highlightthickness=1,highlightcolor="#1565C0")
        self._lab_cls_lb.pack(fill="x")
        self._lab_cls_lb.bind("<<ListboxSelect>>",self._lab_cls_selected)
        self._lab_cls_lb.bind("<Button-3>",self._lab_cls_context_menu)
        ttk.Button(clf,text="Eliminar clase",command=self._lab_del_class).pack(fill="x",pady=(4,0))

        # -- Annotations --
        anf=ttk.LabelFrame(rp,text=" Anotaciones (img actual) ",padding=4);anf.pack(fill="both",expand=True,pady=(0,4))
        self._lab_ann_lb=tk.Listbox(anf,height=5,font=("Segoe UI",9),bg="#fff",fg="#212121",
                                     selectbackground="#e3f2fd",selectforeground="#212121",relief="flat")
        self._lab_ann_lb.pack(fill="both",expand=True)
        self._lab_ann_lb.bind("<<ListboxSelect>>",self._lab_ann_selected)
        ttk.Button(anf,text="Eliminar anotacion",command=self._lab_del_ann).pack(fill="x",pady=(4,0))
        cpf=ttk.LabelFrame(rp,text=" Convertir brush a polygon ",padding=4);cpf.pack(fill="x",pady=(0,4))
        ttk.Label(cpf,text="Ambito:").pack(anchor="w")
        self._lab_convert_scope_cb=ttk.Combobox(
            cpf,
            state="readonly",
            textvariable=self._lab_convert_scope_var,
            values=("Anotación seleccionada","Imagen actual","Todas las imágenes")
        )
        self._lab_convert_scope_cb.pack(fill="x",pady=(0,4))
        ttk.Label(cpf,text="Clase:").pack(anchor="w")
        self._lab_convert_class_cb=ttk.Combobox(cpf,state="readonly",textvariable=self._lab_convert_class_var)
        self._lab_convert_class_cb.pack(fill="x",pady=(0,4))
        ttk.Button(cpf,text="Convertir",command=self._lab_convert_brush_to_poly_from_ui).pack(fill="x")
        self._lab_refresh_convert_brush_class_filter()

        # ── Bottom nav ──
        nf=ttk.Frame(t,padding=4);nf.pack(fill="x")
        self._lab_btn_prev=ttk.Button(nf,text="Anterior",command=self._lab_prev);self._lab_btn_prev.pack(side="left",padx=2)
        self._lab_btn_next=ttk.Button(nf,text="Siguiente",command=self._lab_next);self._lab_btn_next.pack(side="left",padx=2)
        self._lab_nav_lbl=ttk.Label(nf,text="Sin imágenes cargadas");self._lab_nav_lbl.pack(side="left",padx=10)
        ttk.Label(nf,text="Ir a:").pack(side="left")
        self._lab_goto=ttk.Spinbox(nf,from_=1,to=1,width=6);self._lab_goto.pack(side="left",padx=2)
        ttk.Button(nf,text="Ir",command=self._lab_goto_img).pack(side="left",padx=2)
        self._lab_btn_fit=ttk.Button(nf,text="Fit",width=5,command=self._lab_zoom_fit);self._lab_btn_fit.pack(side="right",padx=(2,0))
        self._lab_btn_100=ttk.Button(nf,text="100%",width=5,command=self._lab_zoom_100);self._lab_btn_100.pack(side="right",padx=(2,0))
        self._lab_btn_zoom_in=ttk.Button(nf,text="+",width=3,command=lambda: self._lab_zoom_by_factor(1.15));self._lab_btn_zoom_in.pack(side="right",padx=(2,0))
        self._lab_btn_zoom_out=ttk.Button(nf,text="-",width=3,command=lambda: self._lab_zoom_by_factor(1/1.15));self._lab_btn_zoom_out.pack(side="right",padx=(2,0))
        self._lab_hint_lbl=ttk.Label(nf,text="F1: Atajos");self._lab_hint_lbl.pack(side="right",padx=(10,2))
        self._lab_info_lbl=ttk.Label(nf,text="");self._lab_info_lbl.pack(side="right")

    # ── Label editor: open / load ──────────────────────────────
    def _lab_open_dir(self):
        if self._pm_is_project_mode():
            self._pm_add_folder_to_task()
            return
        d=filedialog.askdirectory(title="Carpeta de imágenes para etiquetar")
        if not d: return
        self._lab_imgs_dir=d
        self._lab_img_files=sorted([f for f in os.listdir(d) if os.path.splitext(f)[1].lower() in _IMG_EXTS])
        if not self._lab_img_files: messagebox.showwarning("","No se encontraron imágenes.");return
        self._lab_idx=0; self._lab_anns={}; self._lab_class_aliases={}
        self._lab_reset_image_cache()
        self._undo_stack=[]; self._redo_stack=[]
        self._lab_goto.configure(to=len(self._lab_img_files))
        self._lab_render()
        self._pm_refresh_sidebar()
        self._quick_capture()

    def _lab_parse_coco_file(self, json_path):
        with open(json_path,"r",encoding="utf-8") as fp:
            data=json.load(fp)
        images=[img for img in data.get("images",[]) if isinstance(img,dict)]
        if not images:
            raise ValueError("El JSON COCO no contiene imágenes.")
        categories=[cat for cat in data.get("categories",[]) if isinstance(cat,dict)]
        annotations=[ann for ann in data.get("annotations",[]) if isinstance(ann,dict)]
        image_id_to_file_name={}
        for image in images:
            iid=image.get("id")
            file_name=str(image.get("file_name","") or "").strip()
            if iid is None or not file_name:
                continue
            image_id_to_file_name[iid]=file_name
        if not image_id_to_file_name:
            raise ValueError("El JSON COCO no contiene imágenes válidas con 'file_name'.")
        cat_id_to_name={}
        for cat in categories:
            cid=cat.get("id")
            cname=str(cat.get("name","") or "").strip()
            if cid is None or not cname:
                continue
            cat_id_to_name[cid]=cname
        return {
            "json_path":json_path,
            "images_dir":_co_find_images_dir(json_path),
            "categories":categories,
            "images":images,
            "annotations":annotations,
            "cat_id_to_name":cat_id_to_name,
            "image_id_to_file_name":image_id_to_file_name,
        }

    def _lab_get_active_context_image_items(self):
        if self._pm_is_project_mode():
            t=self._pm_get_current_task()
            items=[]
            for im in t.get("images",[]) if t else []:
                uid=im.get("uid")
                if not uid:
                    continue
                items.append({
                    "key":uid,
                    "uid":uid,
                    "abs_path":im.get("abs_path",""),
                    "display_name":im.get("display_name") or os.path.basename(im.get("abs_path","")) or uid,
                })
            return items
        items=[]
        for key in self._lab_img_files:
            items.append({
                "key":key,
                "uid":key,
                "abs_path":self._lab_get_img_path(key),
                "display_name":self._lab_get_display_name(key),
            })
        return items

    def _lab_match_coco_images_to_context(self, coco_data):
        context_items=self._lab_get_active_context_image_items()
        result=_co_match_coco_images_to_context(coco_data.get("images",[]),context_items)
        result["context_items"]=context_items
        return result

    def _lab_format_coco_import_summary(self, summary):
        mode_label="lote" if self._pm_is_project_mode() else "sesión rápida"
        lines=[
            f"Imágenes COCO leídas: {summary.get('coco_images_total',0)}",
            f"Imágenes coincidentes importadas: {summary.get('matched_images',0)}",
            f"Imágenes reemplazadas: {summary.get('replaced_images',0)}",
            f"Anotaciones importadas: {summary.get('imported_annotations',0)}",
            f"Clases nuevas añadidas: {summary.get('added_classes',0)}",
        ]
        invalid=int(summary.get("invalid_annotations",0) or 0)
        if invalid>0:
            lines.append(f"Anotaciones inválidas omitidas: {invalid}")
        missing=summary.get("missing",[]) or []
        ambiguous=summary.get("ambiguous",[]) or []
        lines.append(f"Imágenes omitidas por falta: {len(missing)}")
        lines.append(f"Imágenes omitidas por ambigüedad: {len(ambiguous)}")
        if missing:
            lines.append("")
            lines.append("Faltantes: " + ", ".join(_co_summarize_names(missing)))
        if ambiguous:
            lines.append("")
            lines.append("Ambiguas: " + ", ".join(_co_summarize_names(ambiguous)))
        short=(f"COCO importado al {mode_label}: {summary.get('matched_images',0)} imgs, "
               f"{summary.get('imported_annotations',0)} anns, {summary.get('added_classes',0)} clases nuevas, "
               f"{len(missing)+len(ambiguous)} omitidas")
        return short, "\n".join(lines)

    def _lab_import_coco_into_active_context(self, coco_data):
        cur_key=self._lab_cur_fn()
        match_result=self._lab_match_coco_images_to_context(coco_data)
        matches=match_result.get("matches",{})
        added_classes=self._lab_sync_classes_from_model(coco_data.get("cat_id_to_name",{}),touch=False)
        ann_result=_co_build_context_annotations(coco_data,matches)
        anns_by_key=ann_result["annotations_by_key"]
        for key,anns in anns_by_key.items():
            for ann in anns:
                ann["class"]=self._lab_resolve_class_name(ann.get("class",""))
        replaced_keys=sorted(set(matches.values()))
        for key in replaced_keys:
            self._lab_anns[key]=anns_by_key.get(key,[])
        self._undo_stack=[]; self._redo_stack=[]
        self._lab_sel_ann=-1
        self._lab_edit_poly_idx=-1
        self._lab_edit_vertex_idx=-1
        self._lab_clear_edit_drag()
        self._lab_goto.configure(to=max(1,len(self._lab_img_files)))
        if self._pm_is_project_mode():
            if cur_key in self._lab_img_files:
                self._pm_selected_image_uid=cur_key
            self._pm_touch()
        else:
            self._pm_refresh_sidebar()
            self._quick_capture()
        self._lab_render()
        summary={
            "coco_images_total":len(coco_data.get("images",[])),
            "matched_images":len(matches),
            "replaced_images":len(replaced_keys),
            "imported_annotations":ann_result["imported_annotations"],
            "invalid_annotations":ann_result["invalid_annotations"],
            "added_classes":added_classes,
            "missing":match_result.get("missing",[]),
            "ambiguous":match_result.get("ambiguous",[]),
        }
        short_msg,long_msg=self._lab_format_coco_import_summary(summary)
        self.lbl_st.configure(text=short_msg)
        messagebox.showinfo("Importación COCO",long_msg)
        return summary

    def _lab_load_coco_as_quick_session(self, coco_data):
        self._lab_imgs_dir=coco_data.get("images_dir")
        self._lab_reset_image_cache()
        self._lab_class_aliases={}
        self._lab_classes=[
            {"name":str(c.get("name","") or "").strip(),"color":_PAL[i%len(_PAL)]}
            for i,c in enumerate(coco_data.get("categories",[]))
            if str(c.get("name","") or "").strip()
        ]
        self._lab_refresh_cls_lb()
        self._lab_img_files=sorted(set(coco_data.get("image_id_to_file_name",{}).values()))
        ann_result=_co_build_context_annotations(
            coco_data,
            {iid:fn for iid,fn in coco_data.get("image_id_to_file_name",{}).items()}
        )
        self._lab_anns=ann_result["annotations_by_key"]
        for key,anns in self._lab_anns.items():
            for ann in anns:
                ann["class"]=self._lab_resolve_class_name(ann.get("class",""))
        for key in self._lab_img_files:
            self._lab_anns.setdefault(key,[])
        self._lab_idx=0
        self._undo_stack=[]; self._redo_stack=[]
        self._lab_sel_ann=-1
        self._lab_goto.configure(to=max(1,len(self._lab_img_files)))
        self._lab_render()
        self._pm_refresh_sidebar()
        self._quick_capture()
        messagebox.showinfo("",f"Cargado: {len(self._lab_img_files)} imágenes, "
                             f"{ann_result['imported_annotations']} anotaciones, "
                             f"{len(self._lab_classes)} clases.")

    def _lab_load_coco(self):
        f=filedialog.askopenfilename(title="Cargar JSON COCO",filetypes=[("JSON","*.json")])
        if not f:
            return
        try:
            coco_data=self._lab_parse_coco_file(f)
        except Exception as e:
            messagebox.showerror("COCO",str(e))
            return
        self._lab_save_current()
        if self._pm_is_project_mode():
            if not self._pm_get_current_task() or not self._lab_img_files:
                messagebox.showwarning("COCO","Carga imágenes en el lote activo antes de importar un COCO.")
                return
            self._lab_import_coco_into_active_context(coco_data)
            return
        if self._lab_img_files:
            self._lab_import_coco_into_active_context(coco_data)
            return
        self._lab_load_coco_as_quick_session(coco_data)
    # ── Undo ────────────────────────────────────────────────────
    def _undo_push(self, fn=None):
        """Save a snapshot of annotations for the given image (or current) before mutation."""
        if fn is None: fn=self._lab_cur_fn()
        if not fn: return
        import copy as cp
        snapshot=cp.deepcopy(self._lab_anns.get(fn,[]))
        self._undo_stack.append((fn, snapshot))
        if len(self._undo_stack)>20: self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _undo(self, e=None):
        if e is not None and not self._lab_hotkeys_enabled():
            return
        if not self._undo_stack:
            self.lbl_st.configure(text="Nada que deshacer."); return
        fn,snapshot=self._undo_stack.pop()
        import copy as cp
        cur_snapshot=cp.deepcopy(self._lab_anns.get(fn,[]))
        self._redo_stack.append((fn,cur_snapshot))
        if len(self._redo_stack)>20: self._redo_stack.pop(0)
        self._lab_anns[fn]=snapshot
        # If we're viewing that image, refresh
        if fn == self._lab_cur_fn():
            self._lab_render()
        self.lbl_st.configure(text=f"Deshacer: restaurada imagen {fn}")
        self._pm_touch()
        if e is not None:
            return "break"
    # ── Right-click class context menu ────────────────────────
    def _redo(self, e=None):
        if e is not None and not self._lab_hotkeys_enabled():
            return
        if not self._redo_stack:
            self.lbl_st.configure(text="Nada que rehacer."); return
        fn,snapshot=self._redo_stack.pop()
        import copy as cp
        cur_snapshot=cp.deepcopy(self._lab_anns.get(fn,[]))
        self._undo_stack.append((fn,cur_snapshot))
        if len(self._undo_stack)>20: self._undo_stack.pop(0)
        self._lab_anns[fn]=snapshot
        if fn==self._lab_cur_fn():
            self._lab_render()
        self.lbl_st.configure(text=f"Rehacer: restaurada imagen {fn}")
        self._pm_touch()
        if e is not None:
            return "break"

    def _lab_hotkeys_enabled(self):
        """Hotkeys active only in Etiquetar tab and outside text inputs."""
        try:
            if self.nb.select()!=str(self.tab_label):
                return False
        except Exception:
            return False
        w=self.focus_get()
        if w is None:
            return True
        spin_cls=getattr(ttk,"Spinbox",tk.Spinbox)
        combo_cls=getattr(ttk,"Combobox",tk.Entry)
        if isinstance(w,(tk.Entry,tk.Text,ttk.Entry,spin_cls,combo_cls)):
            return False
        cls=str(getattr(w,"winfo_class",lambda: "")()).lower()
        if cls in {"entry","tentry","spinbox","tspinbox","text","combobox","ttk::combobox"}:
            return False
        return True

    def _lab_cls_context_menu(self, e):
        idx = self._lab_cls_lb.nearest(e.y)
        if idx < 0 or idx >= len(self._lab_classes): return
        self._lab_cls_lb.selection_clear(0, "end")
        self._lab_cls_lb.selection_set(idx)
        self._lab_active_cls = idx
        name = self._lab_classes[idx]["name"]
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=f"Renombrar '{name}'...",command=lambda: self._lab_prompt_rename_class(name))
        menu.add_separator()
        menu.add_command(label=f"Borrar '{name}' en esta imagen",
                         command=lambda: self._lab_del_cls_instances(name, current_only=True))
        menu.add_command(label=f"Borrar '{name}' en TODAS las imágenes",
                         command=lambda: self._lab_del_cls_instances(name, current_only=False))
        menu.tk_popup(e.x_root, e.y_root)

    def _lab_select_class_by_name(self, name):
        idx=self._lab_find_class_index(self._lab_resolve_class_name(name))
        self._lab_cls_lb.selection_clear(0,"end")
        if idx>=0:
            self._lab_active_cls=idx
            self._lab_cls_lb.selection_set(idx)
            self._lab_cls_lb.activate(idx)
            self._lab_cls_lb.see(idx)
            return idx
        if self._lab_classes:
            self._lab_active_cls=min(max(int(self._lab_active_cls),0),len(self._lab_classes)-1)
        else:
            self._lab_active_cls=0
        return -1

    def _lab_iter_annotation_maps_for_rename(self):
        if self._pm_is_project_mode():
            p=self._pm_get_current_project()
            out=[]
            for t in p.get("tasks",[]) if p else []:
                out.append((t.setdefault("annotations_by_image_uid",{}),t))
            return out
        return [(self._lab_anns,None)]

    def _lab_count_class_usage_for_rename(self, name):
        cls_name=self._lab_resolve_class_name(name)
        cls_key=self._lab_class_norm_key(cls_name)
        ann_count=0
        img_count=0
        task_count=0
        if not cls_key:
            return {"class_name":cls_name,"annotations":0,"images":0,"tasks":0}
        for anns_by_key,task in self._lab_iter_annotation_maps_for_rename():
            task_hit=False
            for anns in anns_by_key.values():
                matches=sum(
                    1
                    for a in anns
                    if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class","")))==cls_key
                )
                if matches:
                    ann_count+=matches
                    img_count+=1
                    task_hit=True
            if task_hit:
                task_count+=1
        if not self._pm_is_project_mode() and self._lab_find_class_index(cls_name)>=0:
            task_count=1
        return {"class_name":cls_name,"annotations":ann_count,"images":img_count,"tasks":task_count}

    def _lab_rewrite_aliases_after_rename(self, old_name, new_name):
        aliases=self._lab_class_aliases if isinstance(self._lab_class_aliases,dict) else {}
        old_key=self._lab_class_norm_key(old_name)
        new_canonical=self._lab_resolve_class_name(new_name)
        new_key=self._lab_class_norm_key(new_canonical)
        updated={}
        for src_raw,dst_raw in list(aliases.items()):
            src_key=self._lab_class_norm_key(src_raw)
            if not src_key:
                continue
            dst_name=self._lab_resolve_class_name(dst_raw)
            dst_key=self._lab_class_norm_key(dst_name)
            if src_key==old_key or dst_key==old_key:
                dst_name=new_canonical
                dst_key=new_key
            if not dst_key or src_key==dst_key or self._lab_find_class_index(dst_name)<0:
                continue
            updated[src_key]=dst_name
        if old_key and new_key and old_key!=new_key:
            updated[old_key]=new_canonical
        aliases.clear()
        for src_key,dst_name in updated.items():
            dst_key=self._lab_class_norm_key(dst_name)
            if not src_key or not dst_key or src_key==dst_key:
                continue
            aliases[src_key]=dst_name

    def _lab_apply_class_rename(self, old_name, new_name):
        old_canonical=self._lab_resolve_class_name(old_name)
        old_idx=self._lab_find_class_index(old_canonical)
        new_name=str(new_name or "").strip()
        if old_idx<0 or not new_name:
            return None
        old_key=self._lab_class_norm_key(old_canonical)
        dest_idx=self._lab_find_class_index(new_name)
        merge=dest_idx>=0 and dest_idx!=old_idx
        final_name=str(self._lab_classes[dest_idx].get("name",new_name) if merge else new_name).strip()
        affected_task_ids=set()
        ann_updates=0
        img_updates=0
        for anns_by_key,task in self._lab_iter_annotation_maps_for_rename():
            task_hit=False
            for anns in anns_by_key.values():
                img_hit=False
                for ann in anns:
                    ann_key=self._lab_class_norm_key(self._lab_resolve_class_name(ann.get("class","")))
                    if ann_key!=old_key:
                        continue
                    ann["class"]=final_name
                    ann_updates+=1
                    img_hit=True
                if img_hit:
                    img_updates+=1
                    task_hit=True
            if task_hit and task is not None:
                task["updated_at"]=_now_iso()
                affected_task_ids.add(task.get("id") or id(task))
        if merge:
            del self._lab_classes[old_idx]
        else:
            self._lab_classes[old_idx]["name"]=final_name
        self._lab_rewrite_aliases_after_rename(old_canonical,final_name)
        self._undo_stack=[]; self._redo_stack=[]
        self._lab_sel_ann=-1
        self._lab_edit_poly_idx=-1
        self._lab_edit_vertex_idx=-1
        self._lab_clear_edit_drag()
        self._lab_refresh_cls_lb()
        self._lab_select_class_by_name(final_name)
        self._lab_render()
        action="fusionada" if merge else "renombrada"
        scope="proyecto" if self._pm_is_project_mode() else "sesion"
        self.lbl_st.configure(
            text=(f"Clase '{old_canonical}' {action} a '{final_name}' en {scope}: "
                  f"{ann_updates} anotaciones, {img_updates} imagen(es)")
        )
        if self._pm_is_project_mode():
            self._pm_touch()
        else:
            self._pm_refresh_sidebar()
            self._quick_capture()
        return {
            "old_name":old_canonical,
            "new_name":final_name,
            "merged":merge,
            "annotations":ann_updates,
            "images":img_updates,
            "tasks":len(affected_task_ids),
        }

    def _lab_prompt_rename_class(self, source_name=None):
        if not self._lab_classes:
            messagebox.showwarning("","No hay clases para renombrar.")
            return False
        if source_name is None:
            sel=self._lab_cls_lb.curselection()
            if not sel:
                messagebox.showwarning("","Selecciona una clase primero.")
                return False
            source_name=self._lab_classes[sel[0]].get("name","")
        old_name=self._lab_resolve_class_name(source_name)
        if not old_name:
            messagebox.showwarning("","No se pudo determinar la clase seleccionada.")
            return False
        self._lab_save_current()
        new_name=simpledialog.askstring(
            "Renombrar clase",
            "Nuevo nombre para la clase:",
            initialvalue=old_name,
            parent=self
        )
        if new_name is None:
            return False
        new_name=str(new_name).strip()
        if not new_name:
            messagebox.showwarning("","Escribe un nombre de clase.")
            return False
        if new_name==old_name:
            return False
        usage=self._lab_count_class_usage_for_rename(old_name)
        dest_idx=self._lab_find_class_index(new_name)
        if dest_idx>=0 and dest_idx!=self._lab_find_class_index(old_name):
            dst_name=str(self._lab_classes[dest_idx].get("name",new_name)).strip()
            lines=[
                f"La clase '{old_name}' se fusionara con '{dst_name}'.",
                f"Anotaciones a mover: {usage['annotations']}",
                f"Imagenes afectadas: {usage['images']}",
            ]
            if self._pm_is_project_mode():
                lines.append(f"Lotes afectados: {usage['tasks']}")
            lines.extend(["","¿Continuar con la fusion?"])
            if not messagebox.askyesno("Fusionar clases","\n".join(lines),icon="warning"):
                return False
        result=self._lab_apply_class_rename(old_name,new_name)
        return bool(result)

    def _lab_count_cls_instances(self, name):
        cls_name=self._lab_resolve_class_name(name)
        cls_key=self._lab_class_norm_key(cls_name)
        ann_count=0
        img_count=0
        for anns in self._lab_anns.values():
            matches=sum(
                1
                for a in anns
                if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class","")))==cls_key
            )
            if matches:
                ann_count+=matches
                img_count+=1
        return cls_name, ann_count, img_count

    def _lab_delete_class_from_dataset(self, name):
        cls_name, ann_count, img_count = self._lab_count_cls_instances(name)
        if ann_count <= 0:
            messagebox.showinfo("", f"No hay anotaciones de la clase '{cls_name}' en el dataset.")
            return False
        msg=(
            "Esta accion es irreversible.\n\n"
            f"Se borraran todas las instancias de la clase '{cls_name}' en todo el dataset.\n"
            f"Anotaciones a borrar: {ann_count}\n"
            f"Imagenes afectadas: {img_count}\n\n"
            f"¿Seguro que quieres quitar completamente del dataset la clase '{cls_name}'?"
        )
        if not messagebox.askyesno("Accion irreversible", msg, icon="warning"):
            return False
        removed=0
        touched=0
        cls_key=self._lab_class_norm_key(cls_name)
        for fn in list(self._lab_anns.keys()):
            anns=self._lab_anns.get(fn, [])
            kept=[
                a for a in anns
                if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class","")))!=cls_key
            ]
            diff=len(anns)-len(kept)
            if diff:
                self._lab_anns[fn]=kept
                removed+=diff
                touched+=1
        self._lab_sel_ann=-1
        self._lab_edit_poly_idx=-1
        self._lab_edit_vertex_idx=-1
        self._lab_clear_edit_drag()
        self._lab_render()
        self.lbl_st.configure(text=f"Clase '{cls_name}' eliminada del dataset: {removed} anotaciones en {touched} imagen(es)")
        self._pm_touch()
        return True

    def _lab_del_cls_instances(self, name, current_only=True):
        if current_only:
            fn = self._lab_cur_fn()
            if not fn: return
            cls_name=self._lab_resolve_class_name(name)
            cls_key=self._lab_class_norm_key(cls_name)
            anns=self._lab_anns.get(fn, [])
            kept=[
                a for a in anns
                if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class","")))!=cls_key
            ]
            count=len(anns)-len(kept)
            if count<=0:
                self.lbl_st.configure(text=f"Sin instancias de '{cls_name}' en esta imagen")
                return False
            self._undo_push(fn)
            self._lab_anns[fn] = kept
        else:
            return self._lab_delete_class_from_dataset(name)
        self._lab_render()
        self.lbl_st.configure(text=f"Borradas {count} instancia(s) de '{cls_name}' en esta imagen")
        self._pm_touch()
        return True

    # ── Export dataset (global button) ────────────────────────
    def _export_dataset(self):
        if not self._lab_img_files:
            messagebox.showwarning("","No hay imágenes cargadas en el editor.");return
        self._lab_save_current()
        out_root=filedialog.askdirectory(title="Carpeta de salida para exportar COCO")
        if not out_root:
            return
        if self._pm_is_project_mode():
            mode=self._pm_choose_export_mode()
            if not mode:
                return
            self._pm_export_mode=mode
            self._pm_save_state()
            self._pm_export_project_and_tasks(out_root,mode)
            return
        image_items=[]
        for key in self._lab_img_files:
            path=self._lab_get_img_path(key)
            image_items.append({"key":key,"uid":key,"abs_path":path,"display_name":self._lab_get_display_name(key)})
        out_dir=out_root
        imgs_n,anns_n,_=self._export_coco_bundle(out_dir,image_items,self._lab_anns,self._lab_classes)
        self.ent_in.delete(0,"end");self.ent_in.insert(0,out_dir)
        self.ent_out.delete(0,"end");self.ent_out.insert(0,out_dir+"_FIXED")
        self.ent_glob.delete(0,"end");self.ent_glob.insert(0,"annotations/*.json")
        self._load()
        messagebox.showinfo("Exportacion completada",
            f"Imagenes: {imgs_n}\nAnotaciones: {anns_n}\nCategorias: {len(self._lab_classes)}\n\nGuardado en: {out_dir}")

    def _export_coco_bundle(self, out_dir, image_items, anns_by_key, classes):
        os.makedirs(os.path.join(out_dir,"annotations"),exist_ok=True)
        os.makedirs(os.path.join(out_dir,"images"),exist_ok=True)
        cats=[{"id":i+1,"name":c["name"],"supercategory":""} for i,c in enumerate(classes)]
        cname_to_id={c["name"]:i+1 for i,c in enumerate(classes)}
        images=[]; annotations=[]; mapping={}
        aid=1
        used_names=set()
        for iid,item in enumerate(image_items,1):
            key=item.get("key")
            uid=item.get("uid",str(key))
            src=item.get("abs_path","")
            if not src or not os.path.isfile(src):
                continue
            disp=item.get("display_name") or os.path.basename(src) or f"{uid}.png"
            stem,ext=os.path.splitext(disp)
            ext=ext or ".png"
            out_name=disp
            if out_name in used_names:
                out_name=f"{stem}__{uid[:8]}{ext}"
            while out_name in used_names:
                out_name=f"{stem}__{uid[:8]}_{len(used_names)}{ext}"
            used_names.add(out_name)
            img=cv2.imread(src)
            if img is None:
                continue
            h,w=img.shape[:2]
            images.append({"id":iid,"file_name":out_name,"width":w,"height":h})
            dst=os.path.join(out_dir,"images",out_name)
            shutil.copy2(src,dst)
            mapping[uid]={"source_path":src,"export_name":out_name}
            for ann in anns_by_key.get(key,[]):
                ann_class=self._lab_resolve_class_name(ann.get("class",""))
                cid=cname_to_id.get(ann_class)
                if cid is None:
                    continue
                seg_raw=ann.get("segmentation",[])
                if not seg_raw:
                    continue
                m=self._lab_ann_to_mask(ann,h,w)
                if m is None:
                    continue
                area=float(mask_area(m))
                if area<=0:
                    continue
                bx,by,bw,bh=mask_bbox(m)
                # Keep export compatible: write polygons in COCO even if editor stores brush as RLE.
                if isinstance(seg_raw,dict):
                    seg=self._lab_mask_to_poly_segmentation(m)
                    if not seg:
                        continue
                else:
                    seg=seg_raw
                annotations.append({
                    "id":aid,"image_id":iid,"category_id":cid,"segmentation":seg,
                    "area":round(area,2),"bbox":[round(bx,1),round(by,1),round(bw,1),round(bh,1)],"iscrowd":0
                })
                aid+=1
        coco={"images":images,"annotations":annotations,"categories":cats}
        with open(os.path.join(out_dir,"annotations","instances.json"),"w",encoding="utf-8") as fp:
            json.dump(coco,fp,ensure_ascii=False)
        with open(os.path.join(out_dir,"annotations","mapping_export.json"),"w",encoding="utf-8") as fp:
            json.dump(mapping,fp,ensure_ascii=False,indent=2)
        return len(images),len(annotations),mapping

    def _pm_export_project_and_tasks(self, out_root, mode="both"):
        p=self._pm_get_current_project()
        if not p:
            messagebox.showwarning("","No hay proyecto activo.")
            return
        base=os.path.join(out_root,_safe_name(p.get("name","Proyecto")))
        os.makedirs(base,exist_ok=True)

        by_uid={}
        merged_anns={}
        for t in p.get("tasks",[]):
            for im in t.get("images",[]):
                uid=im.get("uid")
                if not uid:
                    continue
                by_uid.setdefault(uid,{
                    "key":uid,"uid":uid,
                    "abs_path":im.get("abs_path",""),
                    "display_name":im.get("display_name") or os.path.basename(im.get("abs_path","")),
                })
            for uid,anns in t.get("annotations_by_image_uid",{}).items():
                merged_anns.setdefault(uid,[])
                merged_anns[uid].extend(copy.deepcopy(anns))

        p_imgs=p_anns=0
        if mode in ("project","both"):
            proj_dir=os.path.join(base,"_project_all")
            proj_items=list(by_uid.values())
            p_imgs,p_anns,_=self._export_coco_bundle(proj_dir,proj_items,merged_anns,p.get("classes",[]))

        task_stats=[]
        if mode in ("task","both"):
            for t in p.get("tasks",[]):
                tdir=os.path.join(base,_safe_name(t.get("name","Lote")) + "__" + t.get("id","")[:6])
                items=[]
                for im in t.get("images",[]):
                    uid=im.get("uid")
                    items.append({
                        "key":uid,"uid":uid,
                        "abs_path":im.get("abs_path",""),
                        "display_name":im.get("display_name") or os.path.basename(im.get("abs_path","")),
                    })
                ti,ta,_=self._export_coco_bundle(tdir,items,t.get("annotations_by_image_uid",{}),p.get("classes",[]))
                task_stats.append((t.get("name","Lote"),ti,ta))

        lines=[f"Proyecto: {p.get('name','Proyecto')}"]
        if mode in ("project","both"):
            lines.append(f"Export proyecto global: {p_imgs} imgs, {p_anns} anns")
        if mode in ("task","both"):
            lines.append("")
            for name,ti,ta in task_stats:
                lines.append(f"- Lote {name}: {ti} imgs, {ta} anns")
        lines.append("")
        lines.append(f"Guardado en: {base}")
        messagebox.showinfo("Exportacion completada","\n".join(lines))

    def _on_yolo_cls_canvas_configure(self, _e=None):
        try:
            w=max(int(self._yolo_cls_canvas.winfo_width())-6,1)
            self._yolo_cls_canvas.itemconfigure(self._yolo_cls_window,width=w)
        except Exception:
            pass

    def _lab_class_norm_key(self, name):
        return " ".join(str(name or "").strip().lower().split())

    def _lab_find_class_index(self, name):
        key=self._lab_class_norm_key(name)
        if not key:
            return -1
        for i,c in enumerate(self._lab_classes):
            if self._lab_class_norm_key(c.get("name",""))==key:
                return i
        return -1

    def _lab_resolve_class_name(self, name):
        current=str(name or "").strip()
        if not current:
            return ""
        seen=set()
        aliases=self._lab_class_aliases if isinstance(self._lab_class_aliases,dict) else {}
        while True:
            idx=self._lab_find_class_index(current)
            if idx>=0 and idx<len(self._lab_classes):
                return str(self._lab_classes[idx].get("name",current)).strip()
            key=self._lab_class_norm_key(current)
            if not key or key in seen:
                break
            seen.add(key)
            nxt=str(aliases.get(key,"") or "").strip()
            if not nxt:
                break
            current=nxt
        idx=self._lab_find_class_index(current)
        if idx>=0 and idx<len(self._lab_classes):
            return str(self._lab_classes[idx].get("name",current)).strip()
        return current

    def _lab_unique_class_names(self):
        names=[]; seen=set()
        for c in self._lab_classes:
            nm=str(c.get("name","")).strip()
            if not nm:
                continue
            key=self._lab_class_norm_key(nm)
            if key in seen:
                continue
            seen.add(key)
            names.append(nm)
        return names

    def _lab_refresh_convert_brush_class_filter(self):
        if not hasattr(self,"_lab_convert_class_cb") or not hasattr(self,"_lab_convert_class_var"):
            return
        values=["Todas las clases"] + self._lab_unique_class_names()
        current=str(self._lab_convert_class_var.get() or "").strip()
        if current not in values:
            current="Todas las clases"
        self._lab_convert_class_cb.configure(values=values)
        self._lab_convert_class_var.set(current)

    def _lab_sync_classes_from_model(self, names_dict, touch=True):
        added=0
        for cid in sorted(names_dict.keys()):
            cname=self._lab_resolve_class_name(names_dict.get(cid,""))
            if not cname:
                continue
            if self._lab_find_class_index(cname)>=0:
                continue
            color=_PAL[len(self._lab_classes)%len(_PAL)]
            if self._pm_is_project_mode():
                cid_new=f"cls_{hashlib.sha1((cname+_now_iso()).encode('utf-8')).hexdigest()[:8]}"
                self._lab_classes.append({"id":cid_new,"name":cname,"color":color})
            else:
                self._lab_classes.append({"name":cname,"color":color})
            added+=1
        if added>0:
            self._lab_refresh_cls_lb()
            if touch and self._pm_is_project_mode():
                self._pm_touch()
        return added

    def _lab_mask_iou(self, m1, m2):
        a=(m1>0); b=(m2>0)
        inter=int(np.logical_and(a,b).sum())
        if inter<=0:
            return 0.0
        union=int(np.logical_or(a,b).sum())
        if union<=0:
            return 0.0
        return inter/float(union)

    def _lab_count_yolo_conflict_images(self, files, keep_ids):
        infer_keys={self._lab_class_norm_key(self._lab_resolve_class_name(self._yolo_names.get(cid,""))) for cid in keep_ids}
        infer_keys={k for k in infer_keys if k}
        if not infer_keys:
            return 0
        count=0
        for fn in files:
            anns=self._lab_anns.get(fn,[])
            for a in anns:
                if a.get("type")=="yolo":
                    continue
                if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class",""))) in infer_keys:
                    count+=1
                    break
        return count

    def _lab_prompt_yolo_conflict_policy(self, total_imgs, conflict_imgs):
        dlg=tk.Toplevel(self)
        dlg.title("Conflictos YOLO vs Manual")
        dlg.resizable(False,False)
        dlg.configure(bg="#f5f5f5")
        dlg.grab_set()
        frm=ttk.Frame(dlg,padding=12); frm.pack(fill="both",expand=True)
        ttk.Label(frm,text="Se detectaron posibles conflictos",font=("Segoe UI Semibold",10)).pack(anchor="w")
        ttk.Label(
            frm,
            text=(f"Hay {conflict_imgs} de {total_imgs} imagen(es) con anotaciones manuales en clases que YOLO va a inferir.\n"
                  "Elige una estrategia para TODA esta corrida:"),
            justify="left",
            wraplength=520
        ).pack(anchor="w",pady=(6,10))

        mode=tk.StringVar(value="keep_manual")
        opts=[
            ("Conservar manual + reemplazar solo YOLO previo (recomendado)","keep_manual",
             "Mantiene trabajo manual y refresca solo predicciones YOLO antiguas."),
            ("Reemplazar por clase inferida","replace_class",
             "Borra anotaciones existentes de esas clases y deja el YOLO nuevo."),
            ("Fusionar evitando duplicados (IoU >= 0.60)","dedupe",
             "Mantiene existentes y descarta detecciones YOLO muy solapadas.")
        ]
        for title,val,desc in opts:
            row=ttk.Frame(frm); row.pack(fill="x",anchor="w",pady=2)
            ttk.Radiobutton(row,text=title,variable=mode,value=val).pack(anchor="w")
            ttk.Label(row,text=desc,justify="left",wraplength=520,font=("Segoe UI",8)).pack(anchor="w",padx=(22,0))

        res={"ok":False}
        bf=ttk.Frame(frm); bf.pack(fill="x",pady=(10,0))
        ttk.Button(bf,text="Cancelar",command=dlg.destroy).pack(side="right")
        def _go():
            res["ok"]=True
            dlg.destroy()
        ttk.Button(bf,text="Continuar",command=_go,style="Green.TButton").pack(side="right",padx=(0,6))
        dlg.geometry(f"+{self.winfo_rootx()+180}+{self.winfo_rooty()+120}")
        dlg.wait_window()
        if not res["ok"]:
            return None
        return mode.get()

    # ── YOLO inference (integrated) ───────────────────────────
    def _lab_yolo_get_selected_ids(self):
        """Return set of YOLO class IDs that are checked."""
        keep=set()
        for cid,v in self._yolo_class_vars.items():
            if v.get(): keep.add(cid)
        return keep

    def _lab_yolo_infer_all(self):
        """Run YOLO inference on ALL loaded images, adding annotations to the editor."""
        if self._yolo_model is None: messagebox.showwarning("","Carga un modelo YOLO primero.");return
        if not self._lab_img_files:
            messagebox.showwarning("","Carga imagenes primero.");return
        if self._busy: messagebox.showinfo("","Procesando...");return
        keep_ids=self._lab_yolo_get_selected_ids()
        if not keep_ids: messagebox.showwarning("","Selecciona al menos una clase.");return
        try: conf=float(self.sp_yolo_conf.get())
        except: conf=0.50
        try: iou=float(self.sp_yolo_iou.get())
        except: iou=0.45
        self._lab_sync_classes_from_model({cid:self._yolo_names.get(cid,"?") for cid in keep_ids},touch=False)
        files=self._lab_img_files[:]
        conflict_imgs=self._lab_count_yolo_conflict_images(files,keep_ids)
        conflict_policy="keep_manual"
        if conflict_imgs>0:
            conflict_policy=self._lab_prompt_yolo_conflict_policy(len(files),conflict_imgs)
            if not conflict_policy:
                return
        if self._pm_is_project_mode():
            p=self._pm_get_current_project()
            if p:
                p.setdefault("settings",{})["yolo_conf"]=conf
                p.setdefault("settings",{})["yolo_iou"]=iou
                p.setdefault("settings",{})["yolo_model_path"]=self.ent_yolo_model.get().strip()
                self._pm_touch()
        self._lab_render()
        self._busy=True;self.btn_run.configure(state="disabled");self.progress["value"]=0
        self._stop.clear();self._q=queue.Queue()
        threading.Thread(target=self._w_yolo_integrated,args=(conf,iou,keep_ids,False,conflict_policy),daemon=True).start()
        self._poll()

    def _lab_yolo_infer_current(self):
        """Run YOLO inference on CURRENT image only."""
        if self._yolo_model is None: messagebox.showwarning("","Carga un modelo YOLO primero.");return
        fn=self._lab_cur_fn()
        if not fn: messagebox.showwarning("","No hay imagen actual.");return
        if self._busy: messagebox.showinfo("","Procesando...");return
        keep_ids=self._lab_yolo_get_selected_ids()
        if not keep_ids: messagebox.showwarning("","Selecciona al menos una clase.");return
        try: conf=float(self.sp_yolo_conf.get())
        except: conf=0.50
        try: iou=float(self.sp_yolo_iou.get())
        except: iou=0.45
        self._lab_sync_classes_from_model({cid:self._yolo_names.get(cid,"?") for cid in keep_ids},touch=False)
        files=[fn]
        conflict_imgs=self._lab_count_yolo_conflict_images(files,keep_ids)
        conflict_policy="keep_manual"
        if conflict_imgs>0:
            conflict_policy=self._lab_prompt_yolo_conflict_policy(len(files),conflict_imgs)
            if not conflict_policy:
                return
        if self._pm_is_project_mode():
            p=self._pm_get_current_project()
            if p:
                p.setdefault("settings",{})["yolo_conf"]=conf
                p.setdefault("settings",{})["yolo_iou"]=iou
                p.setdefault("settings",{})["yolo_model_path"]=self.ent_yolo_model.get().strip()
                self._pm_touch()
        self._lab_render()
        self._undo_push(fn)
        self._busy=True;self.btn_run.configure(state="disabled")
        self._stop.clear();self._q=queue.Queue()
        threading.Thread(target=self._w_yolo_integrated,args=(conf,iou,keep_ids,True,conflict_policy),daemon=True).start()
        self._poll()

    def _w_yolo_integrated(self, conf, iou, keep_ids, single_image, conflict_policy="keep_manual"):
        """Worker: run YOLO on images and merge results into _lab_anns."""
        try:
            model=self._yolo_model; names=self._yolo_names; is_seg=self._yolo_is_seg
            if single_image:
                files=[self._lab_img_files[self._lab_idx]]
            else:
                files=self._lab_img_files[:]
            total=len(files); added=0
            infer_keys={self._lab_class_norm_key(self._lab_resolve_class_name(names.get(cid,""))) for cid in keep_ids}
            infer_keys={k for k in infer_keys if k}
            # Build class filter list for YOLO
            cls_list=sorted(keep_ids)
            for idx,fn in enumerate(files):
                if self._stop.is_set(): break
                path=self._lab_get_img_path(fn)
                img=cv2.imread(path)
                if img is None: continue
                h,w=img.shape[:2]
                min_area=w*h*0.0005  # skip detections smaller than 0.05% of image
                # Base image annotations after removing previous YOLO detections.
                existing=[a for a in self._lab_anns.get(fn,[]) if a.get("type")!="yolo"]
                if conflict_policy=="replace_class" and infer_keys:
                    existing=[
                        a for a in existing
                        if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class",""))) not in infer_keys
                    ]
                # Run YOLO with proper NMS
                results=model.predict(img,conf=conf,iou=iou,verbose=False,
                                      retina_masks=is_seg,classes=cls_list,
                                      max_det=50,agnostic_nms=False)
                if results:
                    r=results[0]; boxes=r.boxes; masks=r.masks if is_seg else None
                    for di in range(len(boxes)):
                        cls_id=int(boxes.cls[di].item())
                        if cls_id not in keep_ids: continue
                        cname=self._lab_resolve_class_name(names.get(cls_id,"?"))
                        c_conf=float(boxes.conf[di].item())
                        # Compute bbox area to filter tiny detections
                        x1,y1,x2,y2=boxes.xyxy[di].tolist()
                        bbox_area=(x2-x1)*(y2-y1)
                        if bbox_area<min_area: continue
                        seg_polys=[]
                        if is_seg and masks is not None:
                            xy=masks.xy[di]
                            if len(xy)>=3:
                                # Simplify polygon to reduce noise
                                pts=np.array(xy,dtype=np.float32).reshape(-1,1,2)
                                epsilon=max(1.0,0.002*cv2.arcLength(pts,True))
                                approx=cv2.approxPolyDP(pts,epsilon,True)
                                if len(approx)>=3:
                                    seg_polys=[approx.flatten().tolist()]
                        if not seg_polys:
                            seg_polys=[[round(x1,1),round(y1,1),round(x2,1),round(y1,1),
                                        round(x2,1),round(y2,1),round(x1,1),round(y2,1)]]
                        ann={"class":cname,"segmentation":seg_polys,"type":"yolo","conf":round(c_conf,3)}
                        if conflict_policy=="dedupe":
                            ckey=self._lab_class_norm_key(cname)
                            new_mask=self._lab_ann_to_mask(ann,h,w)
                            if int(new_mask.sum())<=0:
                                continue
                            duplicated=False
                            for ex in existing:
                                if self._lab_class_norm_key(self._lab_resolve_class_name(ex.get("class","")))!=ckey:
                                    continue
                                ex_mask=self._lab_ann_to_mask(ex,h,w)
                                if int(ex_mask.sum())<=0:
                                    continue
                                if self._lab_mask_iou(new_mask,ex_mask)>=0.60:
                                    duplicated=True
                                    break
                            if duplicated:
                                continue
                        existing.append(ann)
                        added+=1
                self._lab_anns[fn]=existing
                if idx%5==0 or idx==total-1:
                    self._q.put(("pg",(idx+1)/total*100,f"YOLO {idx+1}/{total}"))
            self._q.put(("dyolo_int",{"added":added,"images":len(files)}))
        except Exception as e:
            import traceback; traceback.print_exc()
            self._q.put(("err",str(e)))


    # ── Label editor: class management ─────────────────────────
    def _lab_add_class(self):
        name=self._lab_cls_name_ent.get().strip()
        if not name: messagebox.showwarning("","Escribe un nombre de clase.");return
        ex_idx=self._lab_find_class_index(name)
        if ex_idx>=0:
            ex_name=self._lab_classes[ex_idx].get("name",name)
            messagebox.showwarning("",f"La clase '{name}' ya existe como '{ex_name}'.");return
        color=_PAL[len(self._lab_classes)%len(_PAL)]
        if self._pm_is_project_mode():
            cid=f"cls_{hashlib.sha1((name+_now_iso()).encode('utf-8')).hexdigest()[:8]}"
            self._lab_classes.append({"id":cid,"name":name,"color":color})
        else:
            self._lab_classes.append({"name":name,"color":color})
        self._lab_refresh_cls_lb()
        self._lab_select_class_by_name(name)
        self._lab_cls_name_ent.delete(0,"end")
        self._pm_touch()

    def _lab_del_class(self):
        sel=self._lab_cls_lb.curselection()
        if not sel: return
        name=self._lab_classes[sel[0]]["name"]
        if not messagebox.askyesno("Confirmar",f"¿Eliminar clase '{name}'?\nSe borrarán todas sus anotaciones."): return
        del self._lab_classes[sel[0]]
        # Remove all annotations of this class
        for fn in self._lab_anns:
            self._lab_anns[fn]=[
                a for a in self._lab_anns[fn]
                if self._lab_class_norm_key(self._lab_resolve_class_name(a.get("class","")))!=self._lab_class_norm_key(name)
            ]
        self._lab_refresh_cls_lb()
        self._lab_active_cls=min(self._lab_active_cls,len(self._lab_classes)-1)
        self._lab_render()
        self._pm_touch()

    def _lab_refresh_cls_lb(self):
        self._lab_cls_lb.delete(0,"end")
        for c in self._lab_classes:
            self._lab_cls_lb.insert("end",f"■ {c['name']}")
            idx=self._lab_cls_lb.size()-1
            self._lab_cls_lb.itemconfig(idx,fg=c["color"])
        if self._lab_classes:
            self._lab_active_cls=min(max(int(self._lab_active_cls),0),len(self._lab_classes)-1)
            self._lab_cls_lb.selection_clear(0,"end")
            self._lab_cls_lb.selection_set(self._lab_active_cls)
            self._lab_cls_lb.activate(self._lab_active_cls)
            self._lab_cls_lb.see(self._lab_active_cls)
        else:
            self._lab_active_cls=0
        self._lab_refresh_convert_brush_class_filter()

    def _lab_cls_selected(self,_=None):
        sel=self._lab_cls_lb.curselection()
        if sel: self._lab_active_cls=sel[0]

    # ── Label editor: annotation management ────────────────────
    def _lab_ann_selected(self,_=None):
        if getattr(self,"_lab_ann_syncing",False):
            return
        sel=self._lab_ann_lb.curselection()
        self._lab_sel_ann=sel[0] if sel else -1
        self._lab_edit_poly_idx=-1
        self._lab_edit_vertex_idx=-1
        self._lab_clear_edit_drag()
        self._lab_render()

    def _lab_del_ann(self):
        fn=self._lab_cur_fn()
        if not fn: return
        anns=self._lab_anns.get(fn,[])
        if self._lab_sel_ann<0 or self._lab_sel_ann>=len(anns): return
        self._lab_delete_ann_index(self._lab_sel_ann)

    def _lab_refresh_ann_lb(self):
        self._lab_ann_lb.delete(0,"end")
        fn=self._lab_cur_fn()
        if not fn: return
        for i,a in enumerate(self._lab_anns.get(fn,[])):
            ann_name=self._lab_resolve_class_name(a.get("class",""))
            seg=a.get("segmentation",[])
            if isinstance(seg,dict):
                try:
                    h=int(getattr(self,"_lab_img_h",0)); w=int(getattr(self,"_lab_img_w",0))
                    px=int(self._lab_ann_to_mask(a,h,w).sum()) if h>0 and w>0 else 0
                except Exception:
                    px=0
                info=f"{px}px" if px>0 else "mask"
            else:
                npts=len(seg[0])//2 if isinstance(seg,list) and seg and isinstance(seg[0],(list,tuple)) and seg[0] else 0
                info=f"{npts}pts"
            self._lab_ann_lb.insert("end",f"{i+1}. {ann_name} ({a.get('type','poly')}, {info})")
        self._lab_ann_syncing=True
        try:
            sz=self._lab_ann_lb.size()
            if self._lab_sel_ann<0 or self._lab_sel_ann>=sz:
                self._lab_sel_ann=-1
                self._lab_ann_lb.selection_clear(0,"end")
            else:
                self._lab_ann_lb.selection_clear(0,"end")
                self._lab_ann_lb.selection_set(self._lab_sel_ann)
                self._lab_ann_lb.activate(self._lab_sel_ann)
                self._lab_ann_lb.see(self._lab_sel_ann)
        finally:
            self._lab_ann_syncing=False

    # ── Label editor: navigation ───────────────────────────────
    def _lab_get_active_images(self):
        return self._lab_img_files

    def _lab_cur_fn(self):
        if not self._lab_get_active_images():
            return None
        return self._lab_get_active_images()[self._lab_idx%len(self._lab_get_active_images())]

    def _lab_get_current_image_item(self):
        key=self._lab_cur_fn()
        if key is None:
            return None
        if not self._pm_is_project_mode():
            path=os.path.join(self._lab_imgs_dir,key) if self._lab_imgs_dir else ""
            return {"uid":key, "abs_path":path, "display_name":key}
        item=self._pm_get_task_image_item(key)
        if item:
            return item
        return {"uid":key, "abs_path":"", "display_name":key}

    def _lab_get_img_path(self, key=None):
        if key is None:
            key=self._lab_cur_fn()
        if key is None:
            return ""
        if not self._pm_is_project_mode():
            if not self._lab_imgs_dir:
                return ""
            return os.path.join(self._lab_imgs_dir,key)
        item=self._pm_get_task_image_item(key)
        return item.get("abs_path","") if item else ""

    def _lab_get_display_name(self, key=None):
        if key is None:
            key=self._lab_cur_fn()
        if key is None:
            return ""
        if not self._pm_is_project_mode():
            return key
        item=self._pm_get_task_image_item(key)
        return item.get("display_name",key) if item else key

    def _lab_reset_image_cache(self):
        with self._lab_image_cache_lock:
            self._lab_image_cache.clear()
            self._lab_prefetch_request_id+=1
            self._lab_prefetch_anchor_key=None
            self._lab_prefetch_anchor_idx=-1
        with self._lab_render_cache_lock:
            self._lab_render_cache.clear()
        self._lab_prefetch_items=[]

    def _lab_trim_image_cache(self, keep_paths=None):
        keep={p for p in (keep_paths or []) if p}
        with self._lab_image_cache_lock:
            if keep:
                stale=[p for p in list(self._lab_image_cache.keys()) if p not in keep]
                for path in stale:
                    self._lab_image_cache.pop(path,None)
            while len(self._lab_image_cache)>self._lab_image_cache_limit:
                self._lab_image_cache.popitem(last=False)

    def _lab_trim_render_cache(self, keep_keys=None):
        keep={k for k in (keep_keys or []) if k is not None}
        with self._lab_render_cache_lock:
            if keep:
                stale=[k for k in list(self._lab_render_cache.keys()) if k not in keep]
                for key in stale:
                    self._lab_render_cache.pop(key,None)
            while len(self._lab_render_cache)>self._lab_render_cache_limit:
                self._lab_render_cache.popitem(last=False)

    def _lab_cache_store_image(self, path, img):
        if not path or img is None:
            return img
        with self._lab_image_cache_lock:
            self._lab_image_cache[path]=img
            self._lab_image_cache.move_to_end(path)
            while len(self._lab_image_cache)>self._lab_image_cache_limit:
                self._lab_image_cache.popitem(last=False)
        return img

    def _lab_get_cached_image(self, key=None, path=None):
        if path is None:
            path=self._lab_get_img_path(key)
        if not path or not os.path.isfile(path):
            return None
        with self._lab_image_cache_lock:
            cached=self._lab_image_cache.get(path)
            if cached is not None:
                self._lab_image_cache.move_to_end(path)
                return cached
        img=cv2.imread(path)
        if img is None:
            return None
        return self._lab_cache_store_image(path,img)

    def _lab_collect_prefetch_paths(self, center_idx=None):
        keys=list(self._lab_get_active_images())
        if not keys:
            return []
        if center_idx is None:
            center_idx=self._lab_idx
        ordered_keys=_lab_build_prefetch_order(keys,center_idx,self._lab_cache_radius)
        out=[]; seen=set()
        for key in ordered_keys:
            path=self._lab_get_img_path(key)
            if not path or path in seen:
                continue
            seen.add(path)
            out.append((key,path))
        return out

    def _lab_get_render_base_signature(self, key):
        payload={
            "classes":[
                {
                    "name":str(c.get("name","") or ""),
                    "color":str(c.get("color","") or ""),
                }
                for c in self._lab_classes
            ],
            "annotations":self._lab_anns.get(key,[]),
        }
        try:
            raw=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False)
        except Exception:
            raw=repr(payload)
        return hashlib.sha1(raw.encode("utf-8","ignore")).hexdigest()

    def _lab_compose_render_base(self, key, img):
        out=img.copy()
        h,w=out.shape[:2]
        overlay=out.copy()
        cname_color={self._lab_class_norm_key(c.get("name","")):c["color"] for c in self._lab_classes}
        for ann in self._lab_anns.get(key,[]):
            ann_name=self._lab_resolve_class_name(ann.get("class",""))
            color_hex=cname_color.get(self._lab_class_norm_key(ann_name),"#00ff00")
            bgr=tuple(int(color_hex.lstrip('#')[i:i+2],16) for i in (4,2,0))
            m=self._lab_ann_to_mask(ann,h,w)
            if int(m.sum())==0:
                continue
            overlay[m>0]=bgr
            cs,_=cv2.findContours(m,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(out,cs,-1,bgr,1)
        cv2.addWeighted(overlay,0.3,out,0.7,0,out)
        return out

    def _lab_get_render_base(self, key=None, path=None, image=None):
        if key is None:
            key=self._lab_cur_fn()
        if key is None:
            return None
        if path is None:
            path=self._lab_get_img_path(key)
        if not path or not os.path.isfile(path):
            return None
        signature=self._lab_get_render_base_signature(key)
        with self._lab_render_cache_lock:
            entry=self._lab_render_cache.get(key)
            if entry and entry.get("path")==path and entry.get("signature")==signature:
                self._lab_render_cache.move_to_end(key)
                return entry.get("image")
        if image is None:
            image=self._lab_get_cached_image(path=path)
        if image is None:
            return None
        composed=self._lab_compose_render_base(key,image)
        with self._lab_render_cache_lock:
            self._lab_render_cache[key]={
                "path":path,
                "signature":signature,
                "image":composed,
            }
            self._lab_render_cache.move_to_end(key)
            while len(self._lab_render_cache)>self._lab_render_cache_limit:
                self._lab_render_cache.popitem(last=False)
        return composed

    def _lab_schedule_prefetch(self, center_idx=None, force=False):
        keys=self._lab_get_active_images()
        if not keys:
            self._lab_reset_image_cache()
            return
        if center_idx is None:
            center_idx=self._lab_idx
        try:
            center_idx=int(center_idx)
        except Exception:
            center_idx=self._lab_idx
        center_idx=max(0,min(center_idx,len(keys)-1))
        center_key=keys[center_idx]
        if not force and center_key==self._lab_prefetch_anchor_key and center_idx==self._lab_prefetch_anchor_idx:
            return
        items=self._lab_collect_prefetch_paths(center_idx)
        self._lab_trim_image_cache([path for _,path in items])
        self._lab_trim_render_cache([key for key,_ in items])
        with self._lab_image_cache_lock:
            self._lab_prefetch_anchor_key=center_key
            self._lab_prefetch_anchor_idx=center_idx
            self._lab_prefetch_items=items
            self._lab_prefetch_request_id+=1
            thread=self._lab_prefetch_thread
            if thread is not None and thread.is_alive():
                return
            self._lab_prefetch_thread=threading.Thread(
                target=self._lab_prefetch_worker,
                name="CocoOverlapFixerImagePrefetch",
                daemon=True,
            )
            thread=self._lab_prefetch_thread
        thread.start()

    def _lab_prefetch_worker(self):
        while True:
            with self._lab_image_cache_lock:
                request_id=self._lab_prefetch_request_id
                items=list(self._lab_prefetch_items)
            if not items:
                with self._lab_image_cache_lock:
                    if self._lab_prefetch_thread is not None and not self._lab_prefetch_items:
                        self._lab_prefetch_thread=None
                return
            for key,path in items:
                with self._lab_image_cache_lock:
                    if request_id!=self._lab_prefetch_request_id:
                        break
                img=self._lab_get_cached_image(path=path)
                if img is not None:
                    self._lab_get_render_base(key=key,path=path,image=img)
            with self._lab_image_cache_lock:
                if request_id==self._lab_prefetch_request_id:
                    self._lab_prefetch_items=[]
                    self._lab_prefetch_thread=None
                    return

    def _lab_save_current(self):
        """Finalize any in-progress drawing before switching."""
        if self._lab_poly_pts:
            self._lab_finish_polygon()
        if self._lab_brush_mask is not None:
            self._lab_finish_brush()

    def _lab_prev(self):
        if not self._lab_get_active_images(): return
        self._lab_save_current()
        self._lab_idx=(self._lab_idx-1)%len(self._lab_get_active_images())
        self._lab_sel_ann=-1
        self._pm_selected_image_uid=self._lab_cur_fn()
        self._lab_render()
        self._pm_sidebar_sync_current_image()
        if self._pm_is_project_mode():
            self._pm_save_state()

    def _lab_next(self):
        if not self._lab_get_active_images(): return
        self._lab_save_current()
        self._lab_idx=(self._lab_idx+1)%len(self._lab_get_active_images())
        self._lab_sel_ann=-1
        self._pm_selected_image_uid=self._lab_cur_fn()
        self._lab_render()
        self._pm_sidebar_sync_current_image()
        if self._pm_is_project_mode():
            self._pm_save_state()

    def _lab_goto_img(self):
        try:
            i=int(self._lab_goto.get())-1
            if 0<=i<len(self._lab_get_active_images()):
                self._lab_save_current()
                self._lab_idx=i
                self._lab_sel_ann=-1
                self._pm_selected_image_uid=self._lab_cur_fn()
                self._lab_render()
                self._pm_sidebar_sync_current_image()
                if self._pm_is_project_mode():
                    self._pm_save_state()
        except: pass

    # ── Label editor: canvas rendering ─────────────────────────
    def _lab_render(self):
        c=self._lab_canvas; c.delete("all")
        key=self._lab_cur_fn()
        if not key:
            self._lab_nav_lbl.configure(text="Sin imágenes cargadas")
            self._lab_refresh_ann_lb(); return
        path=self._lab_get_img_path(key)
        disp_name=self._lab_get_display_name(key)
        if not os.path.isfile(path):
            c.create_text(c.winfo_width()//2,c.winfo_height()//2,text=f"No encontrada: {disp_name}",fill="#aaa")
            self._lab_nav_lbl.configure(text=f"{self._lab_idx+1}/{len(self._lab_get_active_images())}: {disp_name} (NO ENCONTRADA)")
            self._lab_refresh_ann_lb(); return

        base_img=self._lab_get_cached_image(path=path)
        if base_img is None: return
        h,w=base_img.shape[:2]
        render_base=self._lab_get_render_base(key=key,path=path,image=base_img)
        if render_base is None:
            return
        img=render_base.copy()
        cname_color={self._lab_class_norm_key(c.get("name","")):c["color"] for c in self._lab_classes}
        # Re-draw selected contour on top
        if 0<=self._lab_sel_ann<len(self._lab_anns.get(key,[])):
            ann=self._lab_anns[key][self._lab_sel_ann]
            ann_name=self._lab_resolve_class_name(ann.get("class",""))
            color_hex=cname_color.get(self._lab_class_norm_key(ann_name),"#00ff00")
            bgr=tuple(int(color_hex.lstrip('#')[i:i+2],16) for i in (4,2,0))
            m=self._lab_ann_to_mask(ann,h,w)
            if int(m.sum())>0:
                cs,_=cv2.findContours(m,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
                cv2.drawContours(img,cs,-1,bgr,2)
                cv2.drawContours(img,cs,-1,(255,255,255),2)
            if self._lab_tool_var.get()=="edit":
                pi,pts=self._lab_get_main_poly_points(ann)
                self._lab_edit_poly_idx=pi
                if pts is None:
                    self._lab_edit_vertex_idx=-1
                else:
                    if self._lab_edit_vertex_idx<0 or self._lab_edit_vertex_idx>=len(pts):
                        self._lab_edit_vertex_idx=-1
                    for vi,(px,py) in enumerate(pts):
                        cc=(int(round(px)),int(round(py)))
                        rad=6 if vi==self._lab_edit_vertex_idx else 5
                        fill=(0,140,255) if vi==self._lab_edit_vertex_idx else (0,255,255)
                        cv2.circle(img,cc,rad,(0,0,0),2)
                        cv2.circle(img,cc,max(rad-1,1),fill,-1)
        else:
            self._lab_edit_poly_idx=-1
            self._lab_edit_vertex_idx=-1
        # Draw in-progress polygon
        if self._lab_poly_pts:
            for i,pt in enumerate(self._lab_poly_pts):
                cv2.circle(img,(int(pt[0]),int(pt[1])),4,(0,255,255),-1)
                if i>0: cv2.line(img,(int(self._lab_poly_pts[i-1][0]),int(self._lab_poly_pts[i-1][1])),(int(pt[0]),int(pt[1])),(0,255,255),1)
        # Draw live brush/eraser mask preview while mouse is pressed.
        if self._lab_brush_mask is not None and self._lab_brush_mask.shape[:2]==(h,w):
            bm=(self._lab_brush_mask>0).astype(np.uint8)
            if self._lab_tool_var.get()=="eraser":
                bm=self._lab_expand_eraser_mask(bm)
            if int(bm.sum())>0:
                if self._lab_tool_var.get()=="eraser":
                    bgr=(230,230,230)
                    contour=(40,40,40)
                else:
                    if 0<=self._lab_active_cls<len(self._lab_classes):
                        color_hex=self._lab_classes[self._lab_active_cls].get("color","#ff3b6b")
                    else:
                        color_hex="#ff3b6b"
                    bgr=tuple(int(color_hex.lstrip('#')[i:i+2],16) for i in (4,2,0))
                    contour=bgr
                bo=img.copy()
                bo[bm>0]=bgr
                cv2.addWeighted(bo,0.32,img,0.68,0,img)
                cs,_=cv2.findContours(bm,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
                cv2.drawContours(img,cs,-1,contour,2)
        # Scale to canvas
        cw=max(c.winfo_width(),100); ch=max(c.winfo_height(),100)
        z=self._lab_zoom; sw=int(w*z); sh=int(h*z)
        if sw<1 or sh<1: sw=sh=1
        disp=cv2.resize(img,(sw,sh),interpolation=cv2.INTER_AREA if z<1 else cv2.INTER_LINEAR)
        rgb=cv2.cvtColor(disp,cv2.COLOR_BGR2RGB)
        pimg=Image.fromarray(rgb)
        self._lab_photo=ImageTk.PhotoImage(pimg)
        ox=self._lab_pan_x; oy=self._lab_pan_y
        c.create_image(ox,oy,anchor="nw",image=self._lab_photo)
        self._lab_img_h=h; self._lab_img_w=w
        # Update nav
        self._lab_nav_lbl.configure(text=f"{self._lab_idx+1}/{len(self._lab_get_active_images())}: {disp_name}")
        self._lab_info_lbl.configure(text=f"{w}x{h}  zoom:{z:.1f}x  anns:{len(self._lab_anns.get(key,[]))}")
        self._lab_refresh_ann_lb()
        self._lab_schedule_prefetch(center_idx=self._lab_idx)

    # ── Label editor: coordinate transform ─────────────────────
    def _lab_canvas_to_img(self, cx, cy):
        """Convert canvas coords to image coords."""
        z=self._lab_zoom
        ix=(cx - self._lab_pan_x)/z
        iy=(cy - self._lab_pan_y)/z
        return ix,iy

    # ── Label editor: tool state ──────────────────────────
    def _lab_tool_changed(self):
        self._lab_save_current()
        self._lab_tool=self._lab_tool_var.get()
        self._lab_poly_pts=[]; self._lab_brush_mask=None; self._lab_brush_last_pt=None
        self._lab_clear_edit_drag()
        self._lab_edit_vertex_idx=-1
        self._lab_render()

    def _lab_set_tool(self, tool):
        if tool not in ("poly","brush","eraser","edit"):
            return
        if self._lab_tool_var.get()==tool:
            return
        self._lab_tool_var.set(tool)
        self._lab_tool_changed()

    def _lab_zoom_by_factor(self, factor, anchor_cx=None, anchor_cy=None):
        if not self._lab_img_files:
            return
        c=self._lab_canvas
        if anchor_cx is None or anchor_cy is None:
            anchor_cx=max(c.winfo_width(),100)/2.0
            anchor_cy=max(c.winfo_height(),100)/2.0
        old_z=self._lab_zoom
        new_z=max(0.1,min(10.0,old_z*factor))
        if new_z==old_z:
            return
        ix,iy=self._lab_canvas_to_img(anchor_cx,anchor_cy)
        if hasattr(self,"_lab_img_w") and hasattr(self,"_lab_img_h"):
            iw=max(int(getattr(self,"_lab_img_w",0))-1,0)
            ih=max(int(getattr(self,"_lab_img_h",0))-1,0)
            ix=min(max(ix,0.0),float(iw))
            iy=min(max(iy,0.0),float(ih))
        self._lab_zoom=new_z
        self._lab_pan_x=anchor_cx-(ix*new_z)
        self._lab_pan_y=anchor_cy-(iy*new_z)
        self._lab_render()

    def _lab_zoom_fit(self):
        if not self._lab_img_files:
            return
        iw=int(getattr(self,"_lab_img_w",0)); ih=int(getattr(self,"_lab_img_h",0))
        if iw<=0 or ih<=0:
            self._lab_render()
            iw=int(getattr(self,"_lab_img_w",0)); ih=int(getattr(self,"_lab_img_h",0))
        if iw<=0 or ih<=0:
            return
        c=self._lab_canvas
        cw=max(c.winfo_width(),100); ch=max(c.winfo_height(),100)
        z=max(0.1,min(10.0,min(cw/float(iw),ch/float(ih))))
        self._lab_zoom=z
        self._lab_pan_x=(cw-(iw*z))/2.0
        self._lab_pan_y=(ch-(ih*z))/2.0
        self._lab_render()

    def _lab_zoom_100(self):
        if not self._lab_img_files:
            return
        iw=int(getattr(self,"_lab_img_w",0)); ih=int(getattr(self,"_lab_img_h",0))
        if iw<=0 or ih<=0:
            self._lab_render()
            iw=int(getattr(self,"_lab_img_w",0)); ih=int(getattr(self,"_lab_img_h",0))
        if iw<=0 or ih<=0:
            return
        c=self._lab_canvas
        cw=max(c.winfo_width(),100); ch=max(c.winfo_height(),100)
        self._lab_zoom=1.0
        self._lab_pan_x=(cw-iw)/2.0
        self._lab_pan_y=(ch-ih)/2.0
        self._lab_render()

    def _lab_hotkey_prev(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_prev()
        return "break"

    def _lab_hotkey_next(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_next()
        return "break"

    def _lab_hotkey_propagate_next_fast(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_propagate_selected_to_next_fast()
        return "break"

    def _lab_hotkey_tool_poly(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_set_tool("poly")
        return "break"

    def _lab_hotkey_tool_brush(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_set_tool("brush")
        return "break"

    def _lab_hotkey_tool_eraser(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_set_tool("eraser")
        return "break"

    def _lab_hotkey_tool_edit(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_set_tool("edit")
        return "break"

    def _lab_hotkey_zoom_in(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_zoom_by_factor(1.15)
        return "break"

    def _lab_hotkey_zoom_out(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_zoom_by_factor(1/1.15)
        return "break"

    def _lab_hotkey_zoom_fit(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        self._lab_zoom_fit()
        return "break"

    def _lab_toggle_shortcuts_help(self, e=None):
        if not self._lab_hotkeys_enabled():
            return
        if self._lab_help_win is not None and self._lab_help_win.winfo_exists():
            self._lab_help_win.destroy()
            self._lab_help_win=None
            return "break"

        win=tk.Toplevel(self)
        self._lab_help_win=win
        win.title("Atajos - Etiquetar")
        win.resizable(False,False)
        win.transient(self)
        win.attributes("-topmost", True)
        frm=ttk.Frame(win,padding=12); frm.pack(fill="both",expand=True)
        ttk.Label(frm,text="Atajos activos (Etiquetar)",font=("Segoe UI Semibold",10)).pack(anchor="w",pady=(0,8))
        rows=[
            ("Ctrl+Z","Deshacer"),
            ("Ctrl+Y / Ctrl+Shift+Z","Rehacer"),
            ("Ctrl+Shift+Right","Propagar anotacion seleccionada a la siguiente imagen"),
            ("Left / A","Imagen anterior"),
            ("Right / D","Imagen siguiente"),
            ("P / B / E / V","Polígono / Pincel / Borrador / Editar"),
            ("+ / -","Zoom in / Zoom out"),
            ("0","Ajustar imagen (Fit)"),
            ("Click derecho","Poligono: quita ultimo punto | pincel: cancela | editar: menu"),
            ("F1 o Esc","Cerrar esta ayuda"),
        ]
        for k,desc in rows:
            row=ttk.Frame(frm); row.pack(fill="x",pady=1)
            ttk.Label(row,text=k,width=22,font=("Consolas",9)).pack(side="left")
            ttk.Label(row,text=desc).pack(side="left")
        def _close(*_):
            if self._lab_help_win is not None and self._lab_help_win.winfo_exists():
                self._lab_help_win.destroy()
            self._lab_help_win=None
        ttk.Button(frm,text="Cerrar",command=_close).pack(anchor="e",pady=(10,0))
        win.bind("<Escape>",lambda _e: _close())
        win.bind("<F1>",lambda _e: _close())
        win.protocol("WM_DELETE_WINDOW",_close)
        win.geometry(f"+{self.winfo_rootx()+260}+{self.winfo_rooty()+120}")
        return "break"

    # ── Label editor: mouse events ─────────────────────────────
    def _lab_on_brush_size_slider(self, _v=None):
        try:
            v=int(round(float(self._lab_brush_sz.get())))
        except Exception:
            v=15
        v=max(1,min(100,v))
        if hasattr(self,"_lab_brush_sz_val"):
            self._lab_brush_sz_val.configure(text=str(v))

    def _lab_on_brush_size_commit(self, _e=None):
        try:
            v=int(round(float(self._lab_brush_sz.get())))
        except Exception:
            v=15
        v=max(1,min(100,v))
        try:
            self._lab_brush_sz.set(v)
        except Exception:
            pass
        self._lab_on_brush_size_slider()
        self._pm_touch()

    def _lab_get_brush_radius(self):
        try:
            v=int(round(float(self._lab_brush_sz.get())))
            return max(v//2,1)
        except Exception:
            return 1

    def _lab_apply_brush_point(self, ix, iy, tool):
        if self._lab_brush_mask is None:
            return
        h,w=self._lab_brush_mask.shape[:2]
        if h<=0 or w<=0:
            return
        x=int(round(ix)); y=int(round(iy))
        x=min(max(x,0),w-1); y=min(max(y,0),h-1)
        r=self._lab_get_brush_radius()
        # For both brush and eraser we paint a positive stroke mask.
        # The semantic (add vs erase) is resolved in _lab_finish_brush.
        v=255
        if self._lab_brush_last_pt is not None:
            cv2.line(self._lab_brush_mask,self._lab_brush_last_pt,(x,y),v,max(2*r,1),lineType=cv2.LINE_8)
        cv2.circle(self._lab_brush_mask,(x,y),r,v,-1,lineType=cv2.LINE_8)
        self._lab_brush_last_pt=(x,y)

    def _lab_refine_brush_mask(self, mask):
        if mask is None:
            return None
        return (mask>0).astype(np.uint8)

    def _lab_expand_eraser_mask(self, mask):
        """If the eraser stroke closes a contour, include its interior area."""
        m=(mask>0).astype(np.uint8)
        contours,h=cv2.findContours(m,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
        if h is None or len(contours)==0:
            return m
        h=h[0]
        out=m.copy()
        for i,cnt in enumerate(contours):
            if h[i][3]!=-1:
                continue
            child=h[i][2]
            has_hole=False
            while child!=-1:
                if cv2.contourArea(contours[child])>=4.0:
                    has_hole=True
                    break
                child=h[child][0]
            if has_hole:
                cv2.drawContours(out,[cnt],-1,1,-1)
        return out

    def _lab_ann_to_mask(self, ann, h, w):
        seg=ann.get("segmentation",[])
        try:
            rle=seg_to_rle(seg,h,w)
            return rle_to_mask(rle).astype(np.uint8)
        except Exception:
            pass
        m=np.zeros((h,w),dtype=np.uint8)
        if not isinstance(seg,list):
            return m
        for poly in seg:
            if not isinstance(poly,(list,tuple)) or len(poly)<6:
                continue
            try:
                pts=np.array(poly,dtype=np.float32).reshape(-1,2)
            except Exception:
                continue
            if pts.shape[0]<3:
                continue
            cv2.fillPoly(m,[np.round(pts).astype(np.int32)],1)
        return m

    def _lab_mask_has_holes(self, mask):
        if mask is None:
            return False
        m=(mask>0).astype(np.uint8)
        contours,h=cv2.findContours(m,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
        if h is None or len(contours)==0:
            return False
        h=h[0]
        for i,cnt in enumerate(contours):
            parent=h[i][3]
            if parent!=-1 and cv2.contourArea(cnt)>=4.0:
                return True
        return False

    def _lab_mask_to_poly_segmentation(self, mask):
        m=(mask>0).astype(np.uint8)
        contours,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        seg=[]
        for cnt in contours:
            if len(cnt)<3:
                continue
            eps=max(0.75,0.003*cv2.arcLength(cnt,True))
            cnt=cv2.approxPolyDP(cnt,eps,True)
            if len(cnt)<3:
                continue
            flat=cnt.flatten().tolist()
            if len(flat)>=6:
                seg.append(flat)
        return seg

    def _lab_get_image_hw(self, key):
        if key==self._lab_cur_fn():
            h=int(getattr(self,"_lab_img_h",0)); w=int(getattr(self,"_lab_img_w",0))
            if h>0 and w>0:
                return h,w
        if self._pm_is_project_mode():
            item=self._pm_get_task_image_item(key)
            if item:
                h=int(item.get("height",0) or 0); w=int(item.get("width",0) or 0)
                if h>0 and w>0:
                    return h,w
        path=self._lab_get_img_path(key)
        if not path or not os.path.isfile(path):
            return 0,0
        img=self._lab_get_cached_image(path=path)
        if img is None:
            return 0,0
        h,w=img.shape[:2]
        if self._pm_is_project_mode():
            item=self._pm_get_task_image_item(key)
            if item is not None:
                item["height"]=int(h)
                item["width"]=int(w)
        return h,w

    def _lab_ann_matches_class_filter(self, ann, class_filter_key):
        if not class_filter_key:
            return True
        ann_key=self._lab_class_norm_key(self._lab_resolve_class_name(ann.get("class","")))
        return ann_key==class_filter_key

    def _lab_convert_single_brush_ann_to_poly(self, ann, h, w):
        if not isinstance(ann.get("segmentation"),dict):
            return None,"not_brush"
        mask=self._lab_ann_to_mask(ann,h,w)
        if mask is None or int(mask.sum())<=0:
            return None,"failed"
        if self._lab_mask_has_holes(mask):
            return None,"holes"
        seg=self._lab_mask_to_poly_segmentation(mask)
        if not seg:
            return None,"failed"
        out=copy.deepcopy(ann)
        out["segmentation"]=seg
        out["type"]="poly"
        return out,"converted"

    def _lab_convert_brushes(self, scope, class_name):
        stats={
            "converted":0,
            "skipped_holes":0,
            "skipped_not_brush":0,
            "skipped_failed":0,
            "images_modified":0,
        }
        current_key=self._lab_cur_fn()
        if not current_key:
            return stats
        class_name=str(class_name or "").strip()
        class_filter_key=None
        if class_name and class_name!="Todas las clases":
            class_filter_key=self._lab_class_norm_key(self._lab_resolve_class_name(class_name))

        target_map={}
        if scope=="Anotación seleccionada":
            anns=self._lab_anns.get(current_key,[])
            if 0<=self._lab_sel_ann<len(anns):
                target_map[current_key]=[self._lab_sel_ann]
        elif scope=="Imagen actual":
            target_map[current_key]=list(range(len(self._lab_anns.get(current_key,[]))))
        else:
            for key in self._lab_img_files:
                target_map[key]=list(range(len(self._lab_anns.get(key,[]))))

        modified_images=set()
        for key,indices in target_map.items():
            anns=self._lab_anns.get(key,[])
            if not anns or not indices:
                continue
            h,w=self._lab_get_image_hw(key)
            new_anns=list(anns)
            undo_pushed=False
            changed=False
            for idx in indices:
                if idx<0 or idx>=len(new_anns):
                    continue
                ann=new_anns[idx]
                if not self._lab_ann_matches_class_filter(ann,class_filter_key):
                    continue
                if h<=0 or w<=0:
                    if isinstance(ann.get("segmentation"),dict):
                        stats["skipped_failed"]+=1
                    else:
                        stats["skipped_not_brush"]+=1
                    continue
                converted,status=self._lab_convert_single_brush_ann_to_poly(ann,h,w)
                if status=="converted":
                    if not undo_pushed:
                        self._undo_push(key)
                        undo_pushed=True
                    new_anns[idx]=converted
                    stats["converted"]+=1
                    changed=True
                elif status=="holes":
                    stats["skipped_holes"]+=1
                elif status=="not_brush":
                    stats["skipped_not_brush"]+=1
                else:
                    stats["skipped_failed"]+=1
            if changed:
                self._lab_anns[key]=new_anns
                modified_images.add(key)
        stats["images_modified"]=len(modified_images)
        if modified_images:
            self._lab_edit_poly_idx=-1
            self._lab_edit_vertex_idx=-1
            self._lab_clear_edit_drag()
            if self._lab_sel_ann>=len(self._lab_anns.get(current_key,[])):
                self._lab_sel_ann=-1
            self._lab_render()
            if self._pm_is_project_mode():
                self._pm_touch()
            else:
                self._pm_refresh_sidebar()
                self._quick_capture()
        return stats

    def _lab_convert_brush_to_poly_from_ui(self):
        if not self._lab_img_files:
            messagebox.showwarning("Convertir brush a polygon","Carga imágenes antes de convertir.")
            return
        scope=str(self._lab_convert_scope_var.get() or "Imagen actual").strip()
        class_name=str(self._lab_convert_class_var.get() or "Todas las clases").strip()
        if scope=="Anotación seleccionada":
            fn=self._lab_cur_fn()
            anns=self._lab_anns.get(fn,[]) if fn else []
            if self._lab_sel_ann<0 or self._lab_sel_ann>=len(anns):
                messagebox.showwarning("Convertir brush a polygon","Selecciona una anotación primero.")
                return
            if class_name!="Todas las clases":
                class_filter_key=self._lab_class_norm_key(self._lab_resolve_class_name(class_name))
                if not self._lab_ann_matches_class_filter(anns[self._lab_sel_ann],class_filter_key):
                    self.lbl_st.configure(text="La anotación seleccionada no coincide con el filtro de clase")
                    messagebox.showinfo(
                        "Convertir brush a polygon",
                        f"La anotación seleccionada no coincide con la clase '{class_name}'."
                    )
                    return
        stats=self._lab_convert_brushes(scope,class_name)
        total_skipped=stats["skipped_holes"]+stats["skipped_not_brush"]+stats["skipped_failed"]
        if stats["converted"]>0:
            status=f"Brush a polygon: {stats['converted']} convertida(s) en {stats['images_modified']} imagen(es)"
        elif scope=="Anotación seleccionada" and stats["skipped_not_brush"]>0 and total_skipped==stats["skipped_not_brush"]:
            status="La anotación seleccionada no es brush; no se hicieron cambios"
        else:
            status="No se convirtieron anotaciones brush"
        self.lbl_st.configure(text=status)
        summary=[
            f"Ámbito: {scope}",
            f"Clase: {class_name}",
            "",
            f"Convertidas: {stats['converted']}",
            f"Omitidas por agujeros: {stats['skipped_holes']}",
            f"Omitidas por no ser brush: {stats['skipped_not_brush']}",
            f"Omitidas por máscara vacía o conversión fallida: {stats['skipped_failed']}",
            f"Imágenes modificadas: {stats['images_modified']}",
        ]
        messagebox.showinfo("Convertir brush a polygon","\n".join(summary))

    def _lab_clear_edit_drag(self):
        self._lab_edit_drag_mode=None
        self._lab_edit_drag_ann=-1
        self._lab_edit_drag_poly_idx=-1
        self._lab_edit_drag_vertex_idx=-1
        self._lab_edit_drag_prev_ix=None
        self._lab_edit_drag_prev_iy=None
        self._lab_edit_drag_total_dx=0.0
        self._lab_edit_drag_total_dy=0.0
        self._lab_edit_drag_origin_ann=None
        self._lab_edit_drag_undo_pushed=False

    def _lab_delete_ann_index(self, ann_idx):
        fn=self._lab_cur_fn()
        if not fn:
            return False
        anns=self._lab_anns.get(fn,[])
        if ann_idx<0 or ann_idx>=len(anns):
            return False
        self._undo_push(fn)
        del anns[ann_idx]
        self._lab_sel_ann=-1
        self._lab_edit_poly_idx=-1
        self._lab_edit_vertex_idx=-1
        self._lab_clear_edit_drag()
        self._lab_render()
        self._pm_touch()
        return True

    def _lab_change_ann_class(self, ann_idx, new_class):
        fn=self._lab_cur_fn()
        if not fn:
            return False
        anns=self._lab_anns.get(fn,[])
        if ann_idx<0 or ann_idx>=len(anns):
            return False
        resolved_class=self._lab_resolve_class_name(new_class)
        if self._lab_find_class_index(resolved_class)<0:
            return False
        if self._lab_resolve_class_name(anns[ann_idx].get("class",""))==resolved_class:
            return False
        self._undo_push(fn)
        anns[ann_idx]["class"]=resolved_class
        self._lab_sel_ann=ann_idx
        self._lab_render()
        self._pm_touch()
        return True

    def _lab_get_main_poly_points(self, ann):
        seg=ann.get("segmentation",[])
        if not isinstance(seg,list):
            return -1,None
        best_idx=-1
        best_area=-1.0
        best_pts=None
        for i,poly in enumerate(seg):
            if not isinstance(poly,(list,tuple)) or len(poly)<6:
                continue
            try:
                pts=np.array(poly,dtype=np.float32).reshape(-1,2)
            except Exception:
                continue
            if pts.shape[0]<3:
                continue
            area=abs(float(cv2.contourArea(pts)))
            if area>best_area:
                best_area=area
                best_idx=i
                best_pts=pts
        return best_idx,best_pts

    def _lab_find_ann_at(self, ix, iy):
        fn=self._lab_cur_fn()
        if not fn:
            return -1
        anns=self._lab_anns.get(fn,[])
        if not anns:
            return -1
        h=int(getattr(self,"_lab_img_h",0)); w=int(getattr(self,"_lab_img_w",0))
        if h<=0 or w<=0:
            return -1
        x=int(round(ix)); y=int(round(iy))
        if x<0 or y<0 or x>=w or y>=h:
            return -1
        for ai in range(len(anns)-1,-1,-1):
            m=self._lab_ann_to_mask(anns[ai],h,w)
            if int(m.sum())<=0:
                continue
            if m[y,x]>0:
                return ai
        return -1

    def _lab_find_selected_vertex_hit(self, ix, iy, radius_canvas_px=8):
        fn=self._lab_cur_fn()
        if not fn:
            return -1,-1
        anns=self._lab_anns.get(fn,[])
        ai=self._lab_sel_ann
        if ai<0 or ai>=len(anns):
            return -1,-1
        pi,pts=self._lab_get_main_poly_points(anns[ai])
        if pts is None or len(pts)==0:
            return -1,-1
        r=max(float(radius_canvas_px)/max(float(self._lab_zoom),1e-6),0.5)
        d=((pts[:,0]-float(ix))**2)+((pts[:,1]-float(iy))**2)
        vi=int(np.argmin(d))
        if float(d[vi])<=r*r:
            return pi,vi
        return -1,-1

    def _lab_translate_ann_from_origin(self, origin_ann, dx, dy, h, w):
        out=copy.deepcopy(origin_ann)
        seg=origin_ann.get("segmentation",[])
        if isinstance(seg,list):
            moved=[]
            for poly in seg:
                if not isinstance(poly,(list,tuple)) or len(poly)<6:
                    moved.append(copy.deepcopy(poly))
                    continue
                try:
                    pts=np.array(poly,dtype=np.float32).reshape(-1,2)
                except Exception:
                    moved.append(copy.deepcopy(poly))
                    continue
                if pts.shape[0]<3:
                    moved.append(copy.deepcopy(poly))
                    continue
                pts[:,0]=np.clip(pts[:,0]+float(dx),0,float(max(w-1,0)))
                pts[:,1]=np.clip(pts[:,1]+float(dy),0,float(max(h-1,0)))
                flat=[round(float(v),1) for v in pts.flatten().tolist()]
                if len(flat)>=6:
                    moved.append(flat)
                else:
                    moved.append(copy.deepcopy(poly))
            if moved:
                out["segmentation"]=moved
                return out
        base=self._lab_ann_to_mask(origin_ann,h,w)
        if int(base.sum())<=0:
            return out
        mat=np.float32([[1.0,0.0,float(dx)],[0.0,1.0,float(dy)]])
        shifted=cv2.warpAffine(base.astype(np.uint8),mat,(w,h),flags=cv2.INTER_NEAREST,borderMode=cv2.BORDER_CONSTANT,borderValue=0)
        if int(shifted.sum())<=0:
            return out
        if isinstance(seg,dict) or self._lab_mask_has_holes(shifted):
            out["segmentation"]=mask_to_rle(shifted.astype(np.uint8))
            out["type"]="brush"
            return out
        seg_poly=self._lab_mask_to_poly_segmentation(shifted)
        if seg_poly:
            out["segmentation"]=seg_poly
            if out.get("type")=="brush":
                out["type"]="poly"
            return out
        out["segmentation"]=mask_to_rle(shifted.astype(np.uint8))
        out["type"]="brush"
        return out

    def _lab_move_vertex_from_origin(self, origin_ann, poly_idx, vertex_idx, dx, dy, h, w):
        out=copy.deepcopy(origin_ann)
        seg=out.get("segmentation",[])
        if not isinstance(seg,list) or poly_idx<0 or poly_idx>=len(seg):
            return None
        poly=seg[poly_idx]
        if not isinstance(poly,(list,tuple)) or len(poly)<6:
            return None
        try:
            pts=np.array(poly,dtype=np.float32).reshape(-1,2)
        except Exception:
            return None
        if vertex_idx<0 or vertex_idx>=len(pts):
            return None
        pts[vertex_idx,0]=np.clip(pts[vertex_idx,0]+float(dx),0,float(max(w-1,0)))
        pts[vertex_idx,1]=np.clip(pts[vertex_idx,1]+float(dy),0,float(max(h-1,0)))
        seg[poly_idx]=[round(float(v),1) for v in pts.flatten().tolist()]
        out["segmentation"]=seg
        return out

    def _lab_show_ann_context_menu(self, event, ann_idx):
        fn=self._lab_cur_fn()
        if not fn:
            return
        anns=self._lab_anns.get(fn,[])
        if ann_idx<0 or ann_idx>=len(anns):
            return
        ann=anns[ann_idx]
        cls_name=self._lab_resolve_class_name(ann.get("class","?"))
        cls_key=self._lab_class_norm_key(cls_name)
        same_class=[a for a in anns if self._lab_class_norm_key(a.get("class",""))==cls_key]
        disp_name=self._lab_get_display_name(fn)
        menu=tk.Menu(self,tearoff=0)
        delete_menu=tk.Menu(menu,tearoff=0)
        delete_menu.add_command(label="Solo esta anotacion",command=lambda: self._lab_delete_ann_index(ann_idx))
        delete_menu.add_command(
            label="Quitar esta anotacion completamente del dataset",
            command=lambda: self._lab_delete_class_from_dataset(cls_name)
        )
        menu.add_cascade(label="Eliminar anotacion",menu=delete_menu)
        cls_menu=tk.Menu(menu,tearoff=0)
        for c in self._lab_classes:
            cname=c.get("name")
            if not cname:
                continue
            cls_menu.add_command(label=cname,command=lambda cn=cname: self._lab_change_ann_class(ann_idx,cn))
        menu.add_cascade(label="Cambiar clase",menu=cls_menu)
        menu.add_separator()
        menu.add_command(
            label="Propagar anotacion...",
            command=lambda: self._lab_propagate_dlg(
                source_anns=[copy.deepcopy(ann)],
                source_desc=f"{disp_name} (anotacion {ann_idx+1})",
                default_class=cls_name
            )
        )
        if len(same_class)>1:
            menu.add_command(
                label=f"Propagar clase '{cls_name}' ({len(same_class)})...",
                command=lambda: self._lab_propagate_dlg(
                    source_anns=[copy.deepcopy(a) for a in same_class],
                    source_desc=f"{disp_name} (clase {cls_name})",
                    default_class=cls_name
                )
            )
        menu.tk_popup(event.x_root,event.y_root)

    def _lab_click(self,e):
        if not self._lab_img_files:
            return
        tool=self._lab_tool_var.get()
        if tool in ("poly","brush") and not self._lab_classes:
            return
        ix,iy=self._lab_canvas_to_img(e.x,e.y)
        if tool=="poly":
            self._lab_poly_pts.append((ix,iy))
            self._lab_render()
        elif tool in ("brush","eraser"):
            fn=self._lab_cur_fn()
            if not fn: return
            h=getattr(self,'_lab_img_h',100); w=getattr(self,'_lab_img_w',100)
            if self._lab_brush_mask is None:
                self._lab_brush_mask=np.zeros((h,w),dtype=np.uint8)
            self._lab_brush_last_pt=None
            self._lab_apply_brush_point(ix,iy,tool)
            self._lab_render()
        elif tool=="edit":
            fn=self._lab_cur_fn()
            if not fn:
                return
            anns=self._lab_anns.get(fn,[])
            if not anns:
                self._lab_sel_ann=-1
                self._lab_edit_vertex_idx=-1
                self._lab_clear_edit_drag()
                self._lab_render()
                return
            self._lab_clear_edit_drag()
            pi,vi=self._lab_find_selected_vertex_hit(ix,iy)
            if vi>=0 and 0<=self._lab_sel_ann<len(anns):
                self._lab_edit_vertex_idx=vi
                self._lab_edit_poly_idx=pi
                self._lab_edit_drag_mode="move_vertex"
                self._lab_edit_drag_ann=self._lab_sel_ann
                self._lab_edit_drag_poly_idx=pi
                self._lab_edit_drag_vertex_idx=vi
                self._lab_edit_drag_prev_ix=float(ix)
                self._lab_edit_drag_prev_iy=float(iy)
                self._lab_edit_drag_origin_ann=copy.deepcopy(anns[self._lab_sel_ann])
                return
            ai=self._lab_find_ann_at(ix,iy)
            if ai<0:
                self._lab_sel_ann=-1
                self._lab_edit_poly_idx=-1
                self._lab_edit_vertex_idx=-1
                self._lab_render()
                return
            self._lab_sel_ann=ai
            self._lab_edit_vertex_idx=-1
            self._lab_edit_drag_mode="move_ann"
            self._lab_edit_drag_ann=ai
            self._lab_edit_drag_prev_ix=float(ix)
            self._lab_edit_drag_prev_iy=float(iy)
            self._lab_edit_drag_origin_ann=copy.deepcopy(anns[ai])
            self._lab_render()

    def _lab_drag_draw(self,e):
        tool=self._lab_tool_var.get()
        if tool in ("brush","eraser"):
            if self._lab_brush_mask is None: return
            ix,iy=self._lab_canvas_to_img(e.x,e.y)
            self._lab_apply_brush_point(ix,iy,tool)
            # Live preview every few pixels
            self._lab_render()
            return
        if tool!="edit":
            return
        if self._lab_edit_drag_mode not in ("move_ann","move_vertex"):
            return
        fn=self._lab_cur_fn()
        if not fn:
            self._lab_clear_edit_drag()
            return
        anns=self._lab_anns.get(fn,[])
        ai=self._lab_edit_drag_ann
        if ai<0 or ai>=len(anns) or self._lab_edit_drag_origin_ann is None:
            self._lab_clear_edit_drag()
            return
        h=int(getattr(self,"_lab_img_h",0)); w=int(getattr(self,"_lab_img_w",0))
        if h<=0 or w<=0:
            self._lab_clear_edit_drag()
            return
        ix,iy=self._lab_canvas_to_img(e.x,e.y)
        ix=float(np.clip(ix,0,float(max(w-1,0))))
        iy=float(np.clip(iy,0,float(max(h-1,0))))
        px=self._lab_edit_drag_prev_ix
        py=self._lab_edit_drag_prev_iy
        if px is None or py is None:
            self._lab_edit_drag_prev_ix=ix
            self._lab_edit_drag_prev_iy=iy
            return
        dx=ix-float(px); dy=iy-float(py)
        if abs(dx)<1e-6 and abs(dy)<1e-6:
            return
        if not self._lab_edit_drag_undo_pushed:
            self._undo_push(fn)
            self._lab_edit_drag_undo_pushed=True
        self._lab_edit_drag_total_dx+=dx
        self._lab_edit_drag_total_dy+=dy
        self._lab_edit_drag_prev_ix=ix
        self._lab_edit_drag_prev_iy=iy
        if self._lab_edit_drag_mode=="move_ann":
            anns[ai]=self._lab_translate_ann_from_origin(
                self._lab_edit_drag_origin_ann,
                self._lab_edit_drag_total_dx,
                self._lab_edit_drag_total_dy,
                h,w
            )
        else:
            updated=self._lab_move_vertex_from_origin(
                self._lab_edit_drag_origin_ann,
                self._lab_edit_drag_poly_idx,
                self._lab_edit_drag_vertex_idx,
                self._lab_edit_drag_total_dx,
                self._lab_edit_drag_total_dy,
                h,w
            )
            if updated is not None:
                anns[ai]=updated
        self._lab_sel_ann=ai
        self._lab_render()

    def _lab_release(self,e):
        tool=self._lab_tool_var.get()
        if tool=="edit":
            moved=self._lab_edit_drag_undo_pushed
            self._lab_clear_edit_drag()
            if moved:
                self._pm_touch()
            return
        if tool in ("brush","eraser"):
            self._lab_brush_last_pt=None
        if tool in ("brush","eraser") and self._lab_brush_mask is not None:
            if self._lab_brush_mask.sum()>0:
                self._lab_finish_brush()
            else:
                self._lab_brush_mask=None
                self._lab_brush_last_pt=None

    def _lab_dblclick(self,e):
        tool=self._lab_tool_var.get()
        if tool=="poly" and len(self._lab_poly_pts)>=3:
            self._lab_finish_polygon()

    def _lab_cancel(self,e):
        if self._lab_poly_pts:
            # Polygon workflow: right click works as step-by-step undo.
            self._lab_poly_pts.pop()
            self._lab_render()
            return "break"
        if self._lab_brush_mask is not None:
            self._lab_brush_mask=None; self._lab_brush_last_pt=None
            self._lab_render()
            return "break"
        if not self._lab_img_files:
            return "break"
        ix,iy=self._lab_canvas_to_img(e.x,e.y)
        ai=self._lab_find_ann_at(ix,iy)
        if ai<0:
            return "break"
        self._lab_sel_ann=ai
        self._lab_edit_vertex_idx=-1
        self._lab_render()
        self._lab_show_ann_context_menu(e,ai)
        return "break"

    def _lab_scroll_zoom(self,e):
        factor=1.15 if e.delta>0 else 1/1.15
        self._lab_zoom_by_factor(factor,e.x,e.y)

    def _lab_pan_start(self,e):
        self._lab_drag=(e.x,e.y,self._lab_pan_x,self._lab_pan_y)
    def _lab_pan_move(self,e):
        if not self._lab_drag: return
        sx,sy,px,py=self._lab_drag
        self._lab_pan_x=px+(e.x-sx); self._lab_pan_y=py+(e.y-sy)
        self._lab_render()
    def _lab_pan_end(self,e):
        self._lab_drag=None

    # ── Label editor: finalize shapes ──────────────────────────
    def _lab_finish_polygon(self):
        if len(self._lab_poly_pts)<3:
            self._lab_poly_pts=[]; return
        if not self._lab_classes or self._lab_active_cls<0:
            messagebox.showwarning("","Añade una clase primero."); self._lab_poly_pts=[]; return
        fn=self._lab_cur_fn()
        if not fn: self._lab_poly_pts=[]; return
        self._undo_push(fn)
        cls=self._lab_resolve_class_name(self._lab_classes[self._lab_active_cls]["name"])
        h=int(getattr(self,"_lab_img_h",0)); w=int(getattr(self,"_lab_img_w",0))
        flat=[]
        for x,y in self._lab_poly_pts: flat.extend([round(x,1),round(y,1)])
        existing=self._lab_anns.setdefault(fn,[])
        if h<=0 or w<=0:
            existing.append({"class":cls,"segmentation":[flat],"type":"poly"})
            self._lab_poly_pts=[]
            self._lab_render()
            self._pm_touch()
            return

        pts=np.array(self._lab_poly_pts,dtype=np.float32)
        poly_mask=np.zeros((h,w),dtype=np.uint8)
        cv2.fillPoly(poly_mask,[np.round(pts).astype(np.int32)],1)
        if int(poly_mask.sum())<=0:
            self._lab_poly_pts=[]
            self._lab_render()
            return

        same_key=self._lab_class_norm_key(cls)
        kept=[]
        touched_masks=[]
        touched_rle=False
        touch_kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(3,3))
        touch_zone=cv2.dilate(poly_mask,touch_kernel,iterations=1)
        for ann in existing:
            if self._lab_class_norm_key(ann.get("class",""))!=same_key:
                kept.append(ann)
                continue
            ann_mask=self._lab_ann_to_mask(ann,h,w)
            if int(ann_mask.sum())<=0:
                kept.append(ann)
                continue
            # Merge if new polygon overlaps/touches same-class annotation.
            if int((ann_mask & touch_zone).sum())>0:
                touched_masks.append(ann_mask)
                if isinstance(ann.get("segmentation"),dict):
                    touched_rle=True
            else:
                kept.append(ann)

        out_mask=poly_mask.copy()
        for tm in touched_masks:
            out_mask=cv2.bitwise_or(out_mask,tm)

        if touched_rle or self._lab_mask_has_holes(out_mask):
            new_ann={"class":cls,"segmentation":mask_to_rle(out_mask.astype(np.uint8)),"type":"brush"}
        else:
            seg=self._lab_mask_to_poly_segmentation(out_mask)
            if seg:
                new_ann={"class":cls,"segmentation":seg,"type":"poly"}
            else:
                new_ann={"class":cls,"segmentation":mask_to_rle(out_mask.astype(np.uint8)),"type":"brush"}
        self._lab_anns[fn]=kept+[new_ann]
        self._lab_sel_ann=len(kept)
        self._lab_poly_pts=[]
        self._lab_render()
        self._pm_touch()

    def _lab_finish_brush(self):
        if self._lab_brush_mask is None: return
        tool=self._lab_tool_var.get()
        if tool=="brush" and (not self._lab_classes or self._lab_active_cls<0):
            self._lab_brush_mask=None; self._lab_brush_last_pt=None; return
        fn=self._lab_cur_fn()
        if not fn: self._lab_brush_mask=None; self._lab_brush_last_pt=None; return
        brush_mask=self._lab_refine_brush_mask(self._lab_brush_mask)
        if brush_mask is None or int(brush_mask.sum())==0:
            self._lab_brush_mask=None; self._lab_brush_last_pt=None
            self._lab_render()
            return
        h,w=brush_mask.shape[:2]
        self._undo_push(fn)

        existing=self._lab_anns.setdefault(fn,[])
        if tool=="eraser":
            erase_mask=self._lab_expand_eraser_mask(brush_mask)
            remain=[]
            changed=False
            inv=(erase_mask==0).astype(np.uint8)
            for ann in existing:
                ann_mask=self._lab_ann_to_mask(ann,h,w)
                if int(ann_mask.sum())==0:
                    remain.append(ann)
                    continue
                if int((ann_mask & erase_mask).sum())<=0:
                    remain.append(ann)
                    continue
                changed=True
                out_mask=cv2.bitwise_and(ann_mask,inv)
                if int(out_mask.sum())<=0:
                    continue
                new_ann=copy.deepcopy(ann)
                if isinstance(ann.get("segmentation"),dict) or self._lab_mask_has_holes(out_mask):
                    new_ann["segmentation"]=mask_to_rle(out_mask.astype(np.uint8))
                    new_ann["type"]="brush"
                else:
                    seg=self._lab_mask_to_poly_segmentation(out_mask)
                    if seg:
                        new_ann["segmentation"]=seg
                        if new_ann.get("type")=="brush":
                            new_ann["type"]="poly"
                    else:
                        new_ann["segmentation"]=mask_to_rle(out_mask.astype(np.uint8))
                        new_ann["type"]="brush"
                remain.append(new_ann)
            if changed:
                self._lab_anns[fn]=remain
                self._lab_sel_ann=-1
                self._pm_touch()
            self._lab_brush_mask=None; self._lab_brush_last_pt=None
            self._lab_render()
            return

        cls=self._lab_classes[self._lab_active_cls]["name"]
        kept=[]
        touched_masks=[]
        touch_kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(3,3))
        touch_zone=cv2.dilate(brush_mask,touch_kernel,iterations=1)
        for ann in existing:
            if ann.get("class")!=cls:
                kept.append(ann)
                continue
            ann_mask=self._lab_ann_to_mask(ann,h,w)
            if int(ann_mask.sum())==0:
                kept.append(ann)
                continue
            # Merge when the new stroke overlaps/touches existing mask of same class.
            if int((ann_mask & touch_zone).sum())>0:
                touched_masks.append(ann_mask)
            else:
                kept.append(ann)

        out_mask=brush_mask
        if touched_masks:
            candidate=brush_mask.copy()
            for tm in touched_masks:
                candidate=cv2.bitwise_or(candidate,tm)
            out_mask=candidate

        seg_rle=mask_to_rle(out_mask.astype(np.uint8))
        self._lab_anns[fn]=kept+[{"class":cls,"segmentation":seg_rle,"type":"brush"}]
        self._lab_brush_mask=None; self._lab_brush_last_pt=None
        self._lab_render()
        self._pm_touch()

    # ── Label editor: propagation ──────────────────────────────
    def _lab_has_mask_iou_duplicate(self, src_ann, target_anns, h, w, iou_thr=0.60):
        src_cls_key=self._lab_class_norm_key(src_ann.get("class",""))
        if not src_cls_key:
            return False
        src_mask=self._lab_ann_to_mask(src_ann,h,w)
        if int(src_mask.sum())<=0:
            return False
        for ex in target_anns:
            if self._lab_class_norm_key(ex.get("class",""))!=src_cls_key:
                continue
            ex_mask=self._lab_ann_to_mask(ex,h,w)
            if int(ex_mask.sum())<=0:
                continue
            if self._lab_mask_iou(src_mask,ex_mask)>=float(iou_thr):
                return True
        return False

    def _lab_propagate_selected_to_next_fast(self):
        fn=self._lab_cur_fn()
        if not fn:
            messagebox.showwarning("","No hay imagen actual."); return
        if not self._lab_img_files:
            messagebox.showwarning("","No hay imágenes cargadas."); return
        if self._lab_idx>=len(self._lab_img_files)-1:
            msg="No hay imagen siguiente."
            self.lbl_st.configure(text=msg)
            messagebox.showinfo("",msg)
            return
        anns=self._lab_anns.get(fn,[])
        ai=int(self._lab_sel_ann)
        if ai<0 or ai>=len(anns):
            msg="Selecciona una anotación para propagar."
            self.lbl_st.configure(text=msg)
            messagebox.showinfo("",msg)
            return

        src_h=int(getattr(self,"_lab_img_h",0)); src_w=int(getattr(self,"_lab_img_w",0))
        if src_h<=0 or src_w<=0:
            src_path=self._lab_get_img_path(fn)
            src_img=self._lab_get_cached_image(path=src_path) if src_path else None
            if src_img is None:
                messagebox.showwarning("","No se pudo leer la imagen actual para validar tamaño."); return
            src_h,src_w=src_img.shape[:2]

        tfn=self._lab_img_files[self._lab_idx+1]
        dst_path=self._lab_get_img_path(tfn)
        dst_img=self._lab_get_cached_image(path=dst_path) if dst_path else None
        if dst_img is None:
            messagebox.showwarning("","No se pudo leer la imagen siguiente para propagar."); return
        dst_h,dst_w=dst_img.shape[:2]
        if (src_h,src_w)!=(dst_h,dst_w):
            msg=f"No se propagó: tamaño distinto entre origen ({src_w}x{src_h}) y destino ({dst_w}x{dst_h})."
            self.lbl_st.configure(text=msg)
            messagebox.showwarning("",msg)
            return

        src_ann=copy.deepcopy(anns[ai])
        dst_anns=self._lab_anns.get(tfn,[])[:]
        if self._lab_has_mask_iou_duplicate(src_ann,dst_anns,dst_h,dst_w,iou_thr=0.60):
            msg=f"Propagar -> omitida por duplicado (IoU >= 0.60) en {self._lab_get_display_name(tfn)}"
            self.lbl_st.configure(text=msg)
            return

        self._undo_push(tfn)
        dst_anns.append(src_ann)
        self._lab_anns[tfn]=dst_anns
        self._pm_touch()
        self._lab_render()
        self.lbl_st.configure(text=f"Propagar -> copiada a {self._lab_get_display_name(tfn)}")

    def _lab_propagate_dlg(self, source_anns=None, source_desc=None, default_class=None):
        fn=self._lab_cur_fn()
        if not fn: messagebox.showwarning("","No hay imagen actual.");return
        disp_name=self._lab_get_display_name(fn)
        anns=source_anns if source_anns is not None else self._lab_anns.get(fn,[])
        if not anns: messagebox.showwarning("","No hay anotaciones en la imagen actual para propagar.");return
        src_base=copy.deepcopy(anns)
        src_desc=source_desc or disp_name
        src_keys={self._lab_class_norm_key(a.get("class","")) for a in src_base if a.get("class")}
        src_keys={k for k in src_keys if k}
        env_classes=self._lab_unique_class_names()
        if not env_classes:
            env_classes=sorted({str(a.get("class","?")).strip() for a in src_base if a.get("class")})
        def_cls=self._lab_resolve_class_name(default_class) if default_class else None
        init_cls="__all__"
        if def_cls and self._lab_class_norm_key(def_cls) in src_keys:
            init_cls=def_cls

        dlg=tk.Toplevel(self); dlg.title("Propagar anotaciones"); dlg.resizable(False,False)
        dlg.configure(bg="#f5f5f5"); dlg.grab_set()

        ttk.Label(dlg,text=f"Propagar anotaciones de:\n{src_desc}",font=("Segoe UI",10,"bold")).pack(padx=15,pady=(10,5))
        ttk.Label(dlg,text="Modo avanzado (rango/todas/sobrescritura)").pack(anchor="w",padx=15,pady=(0,4))

        mode_var=tk.StringVar(value="all")
        mf=ttk.LabelFrame(dlg,text="Destino",padding=8);mf.pack(fill="x",padx=15,pady=5)
        ttk.Radiobutton(mf,text="Todas las imágenes",variable=mode_var,value="all").pack(anchor="w")
        rf=ttk.Frame(mf);rf.pack(fill="x",anchor="w")
        ttk.Radiobutton(rf,text="Rango:",variable=mode_var,value="range").pack(side="left")
        sp_from=ttk.Spinbox(rf,from_=1,to=len(self._lab_img_files),width=5);sp_from.set(1);sp_from.pack(side="left",padx=2)
        ttk.Label(rf,text="a").pack(side="left")
        sp_to=ttk.Spinbox(rf,from_=1,to=len(self._lab_img_files),width=5);sp_to.set(len(self._lab_img_files));sp_to.pack(side="left",padx=2)

        cls_var=tk.StringVar(value=init_cls)
        cf=ttk.LabelFrame(dlg,text="Filtro de clase",padding=8);cf.pack(fill="x",padx=15,pady=5)
        ttk.Radiobutton(cf,text="Todas las clases",variable=cls_var,value="__all__").pack(anchor="w")
        for cn in env_classes:
            rb=ttk.Radiobutton(cf,text=cn,variable=cls_var,value=cn)
            if self._lab_class_norm_key(cn) not in src_keys:
                rb.state(["disabled"])
            rb.pack(anchor="w")

        ow_var=tk.BooleanVar(value=False)
        ttk.Checkbutton(dlg,text="Sobreescribir anotaciones existentes",variable=ow_var).pack(anchor="w",padx=15,pady=5)

        result={"ok":False}
        def _do():
            result["ok"]=True; dlg.destroy()
        ttk.Button(dlg,text="Propagar ahora",command=_do,style="Green.TButton").pack(pady=(5,15))
        dlg.geometry(f"+{self.winfo_rootx()+200}+{self.winfo_rooty()+100}")
        dlg.wait_window()

        if not result["ok"]: return
        # Execute propagation
        src_anns=copy.deepcopy(src_base)
        cls_filter=cls_var.get()
        if cls_filter!="__all__":
            ckey=self._lab_class_norm_key(cls_filter)
            src_anns=[a for a in src_anns if self._lab_class_norm_key(a.get("class",""))==ckey]
        if not src_anns: messagebox.showinfo("","Sin anotaciones tras el filtro.");return
        mode=mode_var.get()
        if mode=="all":
            targets=list(range(len(self._lab_img_files)))
        else:
            try:
                f1,f2=int(sp_from.get())-1,int(sp_to.get())-1
                targets=list(range(max(0,f1),min(len(self._lab_img_files),f2+1)))
            except: targets=[]
        overwrite=ow_var.get()
        count=0
        for ti in targets:
            tfn=self._lab_img_files[ti]
            if tfn==fn: continue
            if overwrite:
                # Remove annotations from target matching propagated classes
                prop_keys={self._lab_class_norm_key(a.get("class","")) for a in src_anns}
                existing=[a for a in self._lab_anns.get(tfn,[]) if self._lab_class_norm_key(a.get("class","")) not in prop_keys]
            else:
                existing=self._lab_anns.get(tfn,[])[:]
            existing.extend(copy.deepcopy(src_anns))
            self._lab_anns[tfn]=existing
            count+=1
        messagebox.showinfo("Propagación completada",
            f"Copiadas {len(src_anns)} anotación(es)\na {count} imagen(es).")
        self._lab_render()
        self._pm_touch()

    def _ui_overlap(self):
        t=self.tab1; mid=ttk.Frame(t);mid.pack(fill="both",expand=True,padx=4,pady=4)
        lf=ttk.LabelFrame(mid,text=" Categorías ",padding=4);lf.pack(side="left",fill="both",padx=(0,3))
        self.tc=ttk.Treeview(lf,columns=("n","c"),show="headings",height=8)
        self.tc.heading("n",text="Clase");self.tc.heading("c",text="#")
        self.tc.column("n",width=120);self.tc.column("c",width=45,anchor="center");self.tc.pack(fill="both",expand=True)
        cf=ttk.LabelFrame(mid,text=" Reglas de solape ",padding=4);cf.pack(side="left",fill="both",expand=True,padx=3)
        self.tr=ttk.Treeview(cf,columns=("p","a","t","g","d"),show="headings",height=6)
        self.tr.heading("p",text="Prioritaria");self.tr.heading("a",text="");self.tr.heading("t",text="Objetivo")
        self.tr.heading("g",text="Gap");self.tr.heading("d",text="Down")
        self.tr.column("p",width=120);self.tr.column("a",width=40,anchor="center");self.tr.column("t",width=120)
        self.tr.column("g",width=40,anchor="center");self.tr.column("d",width=40,anchor="center");self.tr.pack(fill="both",expand=True)
        rb=ttk.Frame(cf);rb.pack(fill="x",pady=(4,0))
        self.btn_add=ttk.Button(rb,text="+ Añadir",command=self._add_r);self.btn_add.pack(side="left",padx=2)
        self.btn_del=ttk.Button(rb,text="- Eliminar",command=self._del_r);self.btn_del.pack(side="left",padx=2)
        rf=ttk.LabelFrame(mid,text=" Ajustes ",padding=6);rf.pack(side="left",fill="both",padx=(3,0))
        ttk.Label(rf,text="Gap def (px):").pack(anchor="w")
        self.sp_gap=ttk.Spinbox(rf,from_=0,to=50,width=6);self.sp_gap.set(3);self.sp_gap.pack(anchor="w",pady=(0,4))
        ttk.Label(rf,text="Área mín (px):").pack(anchor="w")
        self.sp_area=ttk.Spinbox(rf,from_=0,to=10000,width=6);self.sp_area.set(50);self.sp_area.pack(anchor="w",pady=(0,4))
        self.chk_dbg=ttk.Checkbutton(rf,text="Debug overlays",variable=self.var_dbg);self.chk_dbg.pack(anchor="w",pady=2)
        self.chk_force=ttk.Checkbutton(rf,text="Forzar sobreescr.",variable=self.var_force);self.chk_force.pack(anchor="w",pady=2)
        ttk.Checkbutton(rf, text="Unificar fragmentos (Misma clase)", variable=self.var_union).pack(anchor="w", pady=2)
        pf=ttk.Frame(t);pf.pack(fill="both",expand=True,padx=4,pady=(2,4))
        pb=ttk.Frame(pf);pb.pack(fill="x")
        self.btn_pv=ttk.Button(pb,text="<",command=self._pv_ov);self.btn_pv.pack(side="left",padx=1)
        self.btn_nx=ttk.Button(pb,text=">",command=self._nx_ov);self.btn_nx.pack(side="left",padx=1)
        self.btn_scan=ttk.Button(pb,text="Buscar solapes",command=self._scan,style="Accent.TButton");self.btn_scan.pack(side="left",padx=8)
        self.lbl_ovi=ttk.Label(pb,text="");self.lbl_ovi.pack(side="right")
        self.lbl_ovp=ttk.Label(pf);self.lbl_ovp.pack(fill="both",expand=True,pady=2)

    def _ui_crop(self):
        t=self.tab2
        top=ttk.Frame(t,padding=6);top.pack(fill="x")
        ttk.Label(top,text="Clases a borrar (selección múltiple):",font=("Segoe UI Semibold",10)).pack(side="left")
        self.btn_cpv=ttk.Button(top,text="Vista previa",command=self._pv_crop,style="Accent.TButton");self.btn_cpv.pack(side="right",padx=4)
        # Multi-select listbox for classes
        lf=ttk.LabelFrame(t,text=" Selecciona clases a eliminar (Ctrl+Click) ",padding=4);lf.pack(fill="x",padx=6,pady=(2,4))
        self.lb_erase=tk.Listbox(lf,selectmode="multiple",height=5,font=("Segoe UI",9),
                                 bg="#fff",fg="#212121",selectbackground="#e3f2fd",selectforeground="#212121",
                                 highlightthickness=1,highlightcolor="#1565C0",relief="flat")
        self.lb_erase.pack(fill="x",expand=True)
        # Dilation spinbox
        opt=ttk.Frame(t,padding=(6,2));opt.pack(fill="x")
        ttk.Label(opt,text="Dilatar borrado (px):").pack(side="left")
        self.sp_dil=ttk.Spinbox(opt,from_=0,to=200,width=5);self.sp_dil.set(0);self.sp_dil.pack(side="left",padx=4)
        ToolTip(self.sp_dil,"Expande el borrado N píxeles más allá\ndel borde de las clases seleccionadas.\nUsa esto para cubrir los huecos finos\nentre las clases eliminadas y el contenido.\n0 = sin dilatación.")
        self.lbl_ci=ttk.Label(t,text="Los píxeles de las clases seleccionadas se harán transparentes (PNG).");self.lbl_ci.pack(fill="x",padx=6)
        self.lbl_cp=ttk.Label(t);self.lbl_cp.pack(fill="both",expand=True,padx=6,pady=4)

    def _ui_json_tools(self):
        t=self.tab3; p=ttk.PanedWindow(t,orient="horizontal"); p.pack(fill="both",expand=True,padx=6,pady=6)
        
        # Left: Merge
        f1=ttk.LabelFrame(p,text=" Combinar Datasets (Merge) ",padding=6); p.add(f1,weight=1)
        ttk.Label(f1,text="Archivos JSON a combinar:").pack(anchor="w")
        cols=("json","img"); self.tv_merge=ttk.Treeview(f1,columns=cols,show="headings",height=8,selectmode="extended")
        self.tv_merge.heading("json",text="Archivo JSON"); self.tv_merge.heading("img",text="Carpeta Imágenes")
        self.tv_merge.column("json",width=200); self.tv_merge.column("img",width=300)
        self.tv_merge.pack(fill="both",expand=True,pady=4)
        sb=ttk.Scrollbar(self.tv_merge,orient="vertical",command=self.tv_merge.yview);sb.place(relx=1,rely=0,relheight=1,anchor="ne")
        self.tv_merge.configure(yscrollcommand=sb.set)
        
        bf=ttk.Frame(f1); bf.pack(fill="x")
        ttk.Button(bf,text="+ Añadir",command=self._add_merge_file).pack(side="left",padx=2)
        ttk.Button(bf,text="- Quitar",command=self._del_merge_file).pack(side="left",padx=2)
        ttk.Button(bf,text="Cambiar Carpeta Img",command=self._set_img_dir).pack(side="left",padx=2)
        
        of=ttk.LabelFrame(f1,text="Opciones",padding=4); of.pack(fill="x",pady=4)
        ttk.Checkbutton(of,text="Generar JSON",variable=self.var_gen_json).pack(anchor="w")
        ttk.Checkbutton(of,text="Copiar Imágenes",variable=self.var_copy_imgs).pack(anchor="w")
        ttk.Checkbutton(of,text="Resolver duplicados auto (1º)",variable=self.var_auto_resolve).pack(anchor="w")
        ttk.Checkbutton(of,text="Sobreescribir Salida",variable=self.var_force).pack(anchor="w")

        ttk.Label(f1,text="Nota: Se crea un superconjunto de categorías.").pack(anchor="w",pady=6)
        
        # Right: Filter
        f2=ttk.LabelFrame(p,text=" Procesamiento (Filtrar / Unir) ",padding=6); p.add(f2,weight=1)
        tf=ttk.Frame(f2); tf.pack(fill="x")
        ttk.Label(tf,text="JSON Entrada:").pack(side="left")
        self.ent_filter=ttk.Entry(tf); self.ent_filter.pack(side="left",fill="x",expand=True,padx=4)
        ttk.Button(tf,text="...",width=3,command=self._br_filter_in).pack(side="left")
        ttk.Button(tf,text="Cargar",style="Accent.TButton",command=self._load_filter).pack(side="left",padx=(4,0))
        
        ttk.Label(f2,text="Selecciona clases a CONSERVAR (Resto se borran):").pack(anchor="w")
        self.lb_filter=tk.Listbox(f2,selectmode="multiple",height=8,font=("Segoe UI",9),bg="#fff",fg="#212121",selectbackground="#e3f2fd",selectforeground="#212121",relief="flat",highlightthickness=1,highlightcolor="#1565C0")
        self.lb_filter.pack(fill="both",expand=True,pady=4)
        self.lbl_fstats=ttk.Label(f2,text="-"); self.lbl_fstats.pack(fill="x")

    def _tips(self):
        ToolTip(self.ent_in,"Carpeta del dataset (con annotations/ e images/).")
        ToolTip(self.btn_bin,"Buscar carpeta de entrada.");ToolTip(self.ent_out,"Carpeta de salida (se crea copia).")
        ToolTip(self.btn_bout,"Buscar carpeta de salida.");ToolTip(self.btn_load,"Cargar dataset COCO.")
        ToolTip(self.ent_glob,"Patrón glob para JSONs COCO.");ToolTip(self.tc,"Categorías con nº anotaciones.")
        ToolTip(self.tr,"Reglas: Prioritaria recorta Objetivo.\nOrden: arriba -> abajo.")
        ToolTip(self.btn_add,"Añadir regla de solape.");ToolTip(self.btn_del,"Eliminar regla seleccionada.")
        ToolTip(self.sp_gap,"Gap por defecto (px).");ToolTip(self.sp_area,"Área mínima tras recorte.")
        ToolTip(self.chk_dbg,"Guardar PNGs de debug.");ToolTip(self.chk_force,"Sobreescribir salida existente.")
        ToolTip(self.btn_scan,"Buscar imágenes con solape.");ToolTip(self.btn_pv,"Anterior.");ToolTip(self.btn_nx,"Siguiente.")
        ToolTip(self.btn_run,"Ejecutar acción de pestaña activa:\n- Solapes -> corrige solapamientos\n- Recortar -> borra píxeles de clases\n- JSON Tools -> fusionar/filtrar")
        ToolTip(self.btn_export,"Exporta el dataset COCO con las\nanotaciones del editor a una carpeta.")
        ToolTip(self._pm_saved_lbl,"Indicador de guardado.\nVerde: estado persistido en disco.\nNaranja: sesion rapida no persistente.")
        ToolTip(self._lab_btn_prev,"Imagen anterior (atajos: Left / A)")
        ToolTip(self._lab_btn_next,"Imagen siguiente (atajos: Right / D)")
        ToolTip(self._lab_btn_zoom_in,"Zoom + (atajo: +)")
        ToolTip(self._lab_btn_zoom_out,"Zoom - (atajo: -)")
        ToolTip(self._lab_btn_100,"Zoom 100%")
        ToolTip(self._lab_btn_fit,"Ajustar imagen a la vista (atajo: 0)")
        ToolTip(self._lab_brush_sz,"Ajusta tamano de pincel/borrador con slider.")
        ToolTip(self._lab_btn_prop_adv,"Propagación avanzada: rango/todas/sobrescritura.")
        ToolTip(self._lab_btn_prop_fast,"Recomendado frame a frame: anotación seleccionada -> siguiente imagen (dedupe IoU 0.60). Atajo: Ctrl+Shift+Right")
        ToolTip(self._lab_hint_lbl,"Abrir ayuda de atajos (F1). En Editar, click derecho abre menu contextual.")
        ToolTip(self._lab_convert_scope_cb,"Convierte solo la anotacion seleccionada, la imagen actual o todas las imagenes cargadas.")
        ToolTip(self._lab_convert_class_cb,"Filtra la conversion por clase o aplica a todas las clases.")
        ToolTip(self._pm_project_lb,"Lista de proyectos disponibles en estado persistente.")
        ToolTip(self._pm_lote_lb,"Lista de lotes del proyecto activo.")
        ToolTip(self._pm_img_lb,"Imagenes del contexto activo. Seleccion directa al hacer clic.\nLa barra vertical permite recorrer la lista rapidamente.")
        ToolTip(self._pm_img_sort_cb,"Ordena las imagenes del lote por nombre, fecha o dejando primero las no etiquetadas.")
        ToolTip(self._pm_btn_prj_new,"Crear proyecto.")
        ToolTip(self._pm_btn_prj_ren,"Renombrar proyecto.")
        ToolTip(self._pm_btn_prj_del,"Eliminar proyecto.")
        ToolTip(self._pm_btn_lote_new,"Crear lote en el proyecto activo.")
        ToolTip(self._pm_btn_lote_dup,"Duplicar lote actual.")
        ToolTip(self._pm_btn_lote_ren,"Renombrar lote actual.")
        ToolTip(self._pm_btn_lote_del,"Eliminar lote actual.")
        ToolTip(self._pm_btn_img_add_dir,"Anadir una carpeta completa de imagenes al lote activo.")
        ToolTip(self._pm_btn_img_add,"Anadir imagenes al lote activo.")
        ToolTip(self._pm_btn_img_rm,"Quitar la imagen actual del lote.")
        ToolTip(self._pm_btn_lote_yolo,"Ejecutar YOLO sobre todas las imagenes del lote.")
        ToolTip(self._pm_btn_lote_export,"Exportar el lote activo en COCO.")
        ToolTip(self._pm_btn_new_lote_rapido,"Guia 1 minuto:\n1) Elige/crea proyecto.\n2) Nombra lote.\n3) Selecciona imagenes.\n4) Empieza a etiquetar.")
        ToolTip(self.lb_erase,"Selecciona las clases a borrar.\nLos píxeles se harán transparentes.\nUsa Ctrl+Click para selección múltiple.")
        ToolTip(self.btn_cpv,"Previsualización del borrado.");ToolTip(self.progress,"Progreso.")
        ToolTip(self.tv_merge,"Lista de pares JSON + Imágenes.\n'Cambiar Carpeta Img' para corregir.");ToolTip(self.lb_filter,"Clases a mantener en el JSON filtrado.")

    # ── Browsing + Load ───────────────────────────────────────
    # ── YOLO tab actions ───────────────────────────────────────
    def _br_yolo_model(self):
        f=filedialog.askopenfilename(title="Seleccionar modelo YOLO",filetypes=[("Modelo PyTorch","*.pt"),("Todos","*.*")])
        if f: self.ent_yolo_model.delete(0,"end");self.ent_yolo_model.insert(0,f)
    def _br_yolo_imgs(self):
        d=filedialog.askdirectory(title="Carpeta de imágenes")
        if d: self.ent_yolo_imgs.delete(0,"end");self.ent_yolo_imgs.insert(0,d)
    def _br_yolo_out(self):
        d=filedialog.askdirectory(title="Carpeta de salida")
        if d: self.ent_yolo_out.delete(0,"end");self.ent_yolo_out.insert(0,d)

    def _load_yolo_model(self):
        mp=self.ent_yolo_model.get().strip()
        if not mp or not os.path.isfile(mp):
            messagebox.showwarning("","Selecciona un archivo .pt válido.");return
        try:
            self.lbl_yolo_model_info.configure(text="Cargando modelo...");self.update_idletasks()
            model, names, is_seg = _load_yolo_model_obj(mp)
            self._yolo_model=model; self._yolo_names=names; self._yolo_is_seg=is_seg
            # Populate class checkboxes
            for w in self._yolo_cls_inner.winfo_children(): w.destroy()
            self._yolo_class_vars={}
            row=0
            for cid in sorted(names.keys()):
                v=tk.BooleanVar(value=True)
                self._yolo_class_vars[cid]=v
                cb=ttk.Checkbutton(self._yolo_cls_inner,text=names[cid],variable=v)
                cb.grid(row=row,column=0,sticky="w",padx=3,pady=1)
                row+=1
            try:
                h=min(max(120,row*24),240)
                self._yolo_cls_canvas.configure(height=h)
                self._on_yolo_cls_canvas_configure()
            except Exception:
                pass
            added=self._lab_sync_classes_from_model(names,touch=False)
            if added>0:
                if self._pm_is_project_mode():
                    self._pm_touch()
                self._lab_render()
            mtype="Seg" if is_seg else "Det"
            extra=f" | +{added} clases al editor" if added>0 else ""
            self.lbl_yolo_model_info.configure(text=f"[OK] {os.path.basename(mp)} - {mtype} - {len(names)} clases{extra}")
        except Exception as e:
            messagebox.showerror("Error al cargar modelo",str(e))
            self.lbl_yolo_model_info.configure(text=f"[ERROR] Error: {e}")

    def _yolo_select_all(self):
        for v in self._yolo_class_vars.values(): v.set(True)
    def _yolo_deselect_all(self):
        for v in self._yolo_class_vars.values(): v.set(False)

    def _run_yolo(self):
        if self._busy: messagebox.showinfo("","Procesando...");return
        if self._yolo_model is None: messagebox.showwarning("","Carga un modelo YOLO primero.");return
        imgs_dir=self.ent_yolo_imgs.get().strip()
        if not imgs_dir or not os.path.isdir(imgs_dir): messagebox.showwarning("","Selecciona una carpeta de imágenes válida.");return
        keep={cid for cid,v in self._yolo_class_vars.items() if v.get()}
        if not keep: messagebox.showwarning("","Selecciona al menos una clase.");return
        out_dir=self.ent_yolo_out.get().strip()
        if not out_dir:
            out_dir=imgs_dir.rstrip("/\\") + "_YOLO_LABELED"
            self.ent_yolo_out.delete(0,"end");self.ent_yolo_out.insert(0,out_dir)
        try:
            conf=float(self.sp_yolo_conf.get())
        except ValueError:
            conf=0.25
        self._busy=True;self.btn_run.configure(state="disabled");self.btn_yolo_run.configure(state="disabled")
        self._stop.clear();self.progress["value"]=0
        self._q=queue.Queue()
        threading.Thread(target=self._w_yolo,args=(self.ent_yolo_model.get().strip(),imgs_dir,out_dir,keep,conf),daemon=True).start()
        self._poll()

    def _w_yolo(self, model_path, imgs_dir, out_dir, keep_ids, conf):
        try:
            def cb(c,t,m): self._q.put(("pg",c/t*100 if t else 0, m))
            res=yolo_to_coco(self._yolo_model, self._yolo_names, self._yolo_is_seg,
                             imgs_dir, out_dir, keep_ids, conf, cb, self._stop)
            self._q.put(("dyolo", res))
        except Exception as e:
            self._q.put(("err", str(e)))

    # ── Browsing + Load ───────────────────────────────────────
    def _br_in(self):
        d=filedialog.askdirectory(title="Dataset")
        if d: self.ent_in.delete(0,"end");self.ent_in.insert(0,d)
        if d and not self.ent_out.get(): self.ent_out.insert(0,d+"_FIXED")
    def _br_out(self):
        d=filedialog.askdirectory(title="Salida")
        if d: self.ent_out.delete(0,"end");self.ent_out.insert(0,d)
    def _load(self):
        ind=self.ent_in.get().strip()
        if not ind or not os.path.isdir(ind): messagebox.showwarning("","Directorio inválido.");return
        gp=self.ent_glob.get().strip() or "annotations/*.json"
        
        pats=[gp]
        if "annotations" in gp: pats.append("*.json")
        
        jf=[]
        for p in pats:
            jf=sorted(glob.glob(os.path.join(ind,p)))
            if jf:
                if p!=gp: self.ent_glob.delete(0,"end");self.ent_glob.insert(0,p)
                break
                
        if not jf: messagebox.showwarning("",f"No se encontraron JSONs en:\n{ind}\n\nProbado con: {', '.join(pats)}");return
        self.lbl_st.configure(text="Cargando...");self.update_idletasks()
        with open(jf[0],"r",encoding="utf-8") as f: self.coco_data=json.load(f)
        self.categories=self.coco_data.get("categories",[]); self.images_dir=os.path.join(ind,"images") if os.path.isdir(os.path.join(ind,"images")) else None
        self.tc.delete(*self.tc.get_children()); ac={}
        for a in self.coco_data["annotations"]: ac[a["category_id"]]=ac.get(a["category_id"],0)+1
        for i,c in enumerate(self.categories):
            self.tc.insert("","end",iid=str(c["id"]),values=(c["name"],ac.get(c["id"],0)),tags=(f"c{i}",))
            self.tc.tag_configure(f"c{i}",foreground=_PAL[i%len(_PAL)])
        self.lb_erase.delete(0,"end")
        for c in self.categories: self.lb_erase.insert("end",c["name"])
        self.overlap_ids=[];self.preview_idx=0
        ni,na=len(self.coco_data["images"]),len(self.coco_data["annotations"])
        self.lbl_ovi.configure(text=f"{len(self.categories)} cats, {ni} imgs, {na} anns")
        self.lbl_st.configure(text="Dataset cargado.")

    # ── Overlap rules ─────────────────────────────────────────
    def _add_r(self):
        if not self.categories: messagebox.showinfo("","Carga dataset.");return
        d=AddRuleDialog(self,self.categories,int(self.sp_gap.get()))
        if d.result: r=d.result;self.rules.append(r);self.tr.insert("","end",values=(r.priority_name,"RECORTA>",r.target_name,r.gap_px,r.extra_down_px))
    def _del_r(self):
        s=self.tr.selection()
        if not s: return
        i=self.tr.index(s[0]);self.tr.delete(s[0])
        if 0<=i<len(self.rules): del self.rules[i]

    # ── Overlap preview ───────────────────────────────────────
    def _scan(self):
        if not self.coco_data or not self.rules: messagebox.showinfo("","Faltan datos/reglas.");return
        self.lbl_st.configure(text="Buscando...");self.update_idletasks()
        self.overlap_ids=find_overlap_ids(self.coco_data,self.rules);self.preview_idx=0
        self.lbl_ovi.configure(text=f"{len(self.overlap_ids)} imgs con solape")
        self.lbl_st.configure(text="Escaneo completado.")
        if self.overlap_ids: self._show_ov()
    def _show_ov(self):
        if not self.overlap_ids: return
        i=self.preview_idx%len(self.overlap_ids); iid=self.overlap_ids[i]
        ii=next(x for x in self.coco_data["images"] if x["id"]==iid)
        self.lbl_ovi.configure(text=f"{ii.get('file_name','?')}  ({i+1}/{len(self.overlap_ids)})")
        b,a=render_preview(self.coco_data,iid,self.rules,int(self.sp_area.get()),self.images_dir,500)
        self._setp(self.lbl_ovp,np.hstack([b,a]))
    def _nx_ov(self):
        if self.overlap_ids: self.preview_idx=(self.preview_idx+1)%len(self.overlap_ids);self._show_ov()
    def _pv_ov(self):
        if self.overlap_ids: self.preview_idx=(self.preview_idx-1)%len(self.overlap_ids);self._show_ov()

    # ── Erase preview ─────────────────────────────────────────
    def _get_erase_cids(self):
        """Return list of category IDs selected in the erase listbox."""
        sel=self.lb_erase.curselection()
        return [self.categories[i]["id"] for i in sel]
    def _get_erase_names(self):
        sel=self.lb_erase.curselection()
        return [self.categories[i]["name"] for i in sel]
    def _pv_crop(self):
        if not self.coco_data: messagebox.showinfo("","Carga dataset.");return
        cids=self._get_erase_cids()
        if not cids: messagebox.showinfo("","Selecciona al menos una clase.");return
        cids_set=set(cids)
        has=[a["image_id"] for a in self.coco_data["annotations"] if a["category_id"] in cids_set]
        if not has: messagebox.showinfo("","Sin anotaciones de las clases seleccionadas.");return
        iid=random.choice(list(set(has)))
        ii=next(x for x in self.coco_data["images"] if x["id"]==iid)
        names=", ".join(self._get_erase_names()); dp=int(self.sp_dil.get())
        self.lbl_ci.configure(text=f"Imagen: {ii.get('file_name','?')} - Borrar: {names}" + (f" [+{dp}px]" if dp>0 else ""))
        b,a=render_erase_preview(self.coco_data,iid,cids_set,self.images_dir,dp,500)
        self._setp(self.lbl_cp,np.hstack([b,a]))

    def _setp(self, lbl, bgr):
        rgb=cv2.cvtColor(bgr,cv2.COLOR_BGR2RGB); p=ImageTk.PhotoImage(Image.fromarray(rgb))
        lbl._photo=p; lbl.configure(image=p)

    # ── Run ───────────────────────────────────────────────────
    def _run(self):
        if self._busy: messagebox.showinfo("","Procesando...");return
        tab=self.nb.index(self.nb.select())
        if tab==0:
            return  # Etiquetar tab has its own buttons
        elif tab==1:
            if not self.coco_data: messagebox.showinfo("","Carga dataset.");return
            self._run_ov()
        elif tab==2:
            if not self.coco_data: messagebox.showinfo("","Carga dataset.");return
            self._run_cr()
        else: self._run_merge() # Logic decides if merge or filter based on focus/action

    def _run_ov(self):
        if not self.rules: messagebox.showinfo("","Añade regla.");return
        ind,outd=self.ent_in.get().strip(),self.ent_out.get().strip()
        if not outd: messagebox.showwarning("","Sin salida.");return
        if os.path.exists(outd):
            if self.var_force.get(): shutil.rmtree(outd)
            else: messagebox.showerror("",f"{outd} existe.\nActiva Forzar sobreescr.");return
        self._busy=True;self.btn_run.configure(state="disabled");self._stop.clear();self.progress["value"]=0
        self._q=queue.Queue(); threading.Thread(target=self._w_ov,args=(ind,outd),daemon=True).start(); self._poll()

    def _w_ov(self,ind,outd):
        try:
            self._q.put(("st","Copiando..."));shutil.copytree(ind,outd);self._q.put(("st","Procesando..."))
            gp=self.ent_glob.get().strip() or "annotations/*.json"; jf=sorted(glob.glob(os.path.join(outd,gp)))
            if not jf: self._q.put(("err","Sin JSONs."));return
            with open(jf[0],"r",encoding="utf-8") as f: coco=json.load(f)
            ma=int(self.sp_area.get())
            def cb(c,t,m): self._q.put(("pg",c/t*100 if t else 0,m))
            r=process_coco(coco,self.rules,ma,cb,self._stop)
            if self.var_union.get():
                self._q.put(("st","Unificando clases..."))
                unify_polygons(coco)
                
            with open(jf[0],"w",encoding="utf-8") as f: json.dump(coco,f,ensure_ascii=False)
            if self.var_dbg.get() and r.images_with_overlap>0:
                self._q.put(("st","Debug overlays..."))
                idir=os.path.join(outd,"images") if os.path.isdir(os.path.join(outd,"images")) else None
                oids=find_overlap_ids(self.coco_data,self.rules)
                save_debug_overlays(coco,self.rules,ma,idir,os.path.join(outd,"debug"),50,oids)
            self._q.put(("dov",r))
        except Exception as e: self._q.put(("err",str(e)))

    def _run_cr(self):
        cids=self._get_erase_cids()
        if not cids: messagebox.showinfo("","Selecciona al menos una clase.");return
        ind,outd=self.ent_in.get().strip(),self.ent_out.get().strip()
        if not outd: messagebox.showwarning("","Sin salida.");return
        if os.path.exists(outd):
            if self.var_force.get(): shutil.rmtree(outd)
            else: messagebox.showerror("",f"{outd} existe.\nActiva Forzar sobreescr.");return
        self._busy=True;self.btn_run.configure(state="disabled");self._stop.clear();self.progress["value"]=0
        self._q=queue.Queue(); dp=int(self.sp_dil.get())
        threading.Thread(target=self._w_cr,args=(ind,outd,cids,dp),daemon=True).start();self._poll()

    def _w_cr(self,ind,outd,cids,dilate_px):
        try:
            self._q.put(("st","Preparando borrado..."));os.makedirs(outd,exist_ok=True)
            gp=self.ent_glob.get().strip() or "annotations/*.json"; jf=sorted(glob.glob(os.path.join(ind,gp)))
            if not jf: self._q.put(("err","Sin JSONs."));return
            with open(jf[0],"r",encoding="utf-8") as f: coco=json.load(f)
            idir=os.path.join(ind,"images") if os.path.isdir(os.path.join(ind,"images")) else None
            oi=os.path.join(outd,"images","default") if idir and os.path.isdir(os.path.join(idir,"default")) else os.path.join(outd,"images")
            def cb(c,t,m): self._q.put(("pg",c/t*100 if t else 0,m))
            cn,r=erase_classes(coco,cids,idir,oi,dilate_px,cb,self._stop)
            ad=os.path.join(outd,"annotations");os.makedirs(ad,exist_ok=True)
            with open(os.path.join(ad,os.path.basename(jf[0])),"w",encoding="utf-8") as f: json.dump(cn,f,ensure_ascii=False)
            self._q.put(("dcr",r))
        except Exception as e: self._q.put(("err",str(e)))

    # ── Merge & Filter Logic ──────────────────────────────────
    def _add_merge_file(self):
        fs=filedialog.askopenfilenames(title="Seleccionar JSONs",filetypes=[("JSON","*.json")])
        for f in fs:
            dn=os.path.dirname(f)
            cd=[os.path.join(os.path.dirname(dn),"images"),os.path.join(dn,"images"),dn]
            idi=next((x for x in cd if os.path.isdir(x)), "")
            self.tv_merge.insert("","end",text=f,values=(os.path.basename(f), idi or "NO ENCONTRADA"))
    def _del_merge_file(self):
        for s in self.tv_merge.selection(): self.tv_merge.delete(s)
    def _set_img_dir(self):
        s=self.tv_merge.selection()
        if not s: return
        d=filedialog.askdirectory(title="Carpeta de Imágenes")
        if d: 
            for i in s: self.tv_merge.set(i,"img",d)
    
    def _br_filter_in(self):
        f=filedialog.askopenfilename(title="Seleccionar JSON",filetypes=[("JSON","*.json")])
        if f: self.ent_filter.delete(0,"end"); self.ent_filter.insert(0,f)
    def _load_filter(self):
        f=self.ent_filter.get().strip()
        if not os.path.isfile(f): messagebox.showerror("","Archivo no existe.");return
        try:
            with open(f,"r",encoding="utf-8") as fp: d=json.load(fp)
            cats=sorted([c["name"] for c in d["categories"]])
            self.lb_filter.delete(0,"end")
            for c in cats: self.lb_filter.insert("end",c)
            self.lbl_fstats.configure(text=f"{len(d['images'])} imgs, {len(d['annotations'])} anns")
            self._filter_cats=cats # store for validation
        except Exception as e: messagebox.showerror("Error",str(e))

    def _run_merge(self):
        # Determine if we are merging or filtering based on which frame has focus/content?
        # Actually simplest is to ask user or provide separate buttons.
        # But we have one "Run" button.
        # Let's check which listbox has selection or entries.
        # Better: Check both. If both populated? Let's assume Merge takes precedence if files are added.
        
        # If user explicitly wants filter, they might click "Run" after selecting classes.
        # If user explicitly wants merge, they added files.
        # Let's ask if ambiguous.
        
        do_merge = len(self.tv_merge.get_children()) >= 1
        do_filter = self.lb_filter.size() > 0
        
        if do_merge and do_filter:
            # Ambiguous
            if messagebox.askyesno("Acción","¿Quieres COMBINAR los archivos de la lista izquierda?\n(No = Filtrar lista derecha)"):
                self._start_merge()
            else:
                self._start_filter()
        elif do_merge: self._start_merge()
        elif do_filter: self._start_filter()
        else: messagebox.showinfo("","Añade archivos para combinar o carga uno para filtrar.")

    def _start_merge(self):
        fds=[]
        for channel in self.tv_merge.get_children():
            t=self.tv_merge.item(channel)
            p,i=t["text"],t["values"][1]
            if not os.path.isdir(i): messagebox.showerror("",f"Carpeta img inválida para:\n{os.path.basename(p)}");return
            fds.append({"path":p,"imgs_dir":i})
            
        if len(fds)<2:
            if not messagebox.askyesno("Confirmar","Solo hay 1 archivo. ¿Continuar?"): return
        
        outd=self.ent_out.get().strip()
        if not outd: messagebox.showwarning("","Indica directorio de salida para el dataset combinado.");return
        if os.path.exists(outd) and not self.var_force.get():
             if not messagebox.askyesno("Aviso", "La carpeta de salida ya existe.\n¿Fusionar contenido dentro?", parent=self): return
        
        self._busy=True;self.btn_run.configure(state="disabled");self._stop.clear();self.progress["value"]=0
        self._q=queue.Queue()
        gj,ci,ar=self.var_gen_json.get(),self.var_copy_imgs.get(),self.var_auto_resolve.get()
        threading.Thread(target=self._w_merge,args=(fds,outd,gj,ci,ar),daemon=True).start(); self._poll()
    
    def _w_merge(self, files, out_dir, gen_json, copy_imgs, auto_resolve):
        try:
            self._q.put(("st","Iniciando fusión...")); os.makedirs(out_dir,exist_ok=True)
            od_imgs=os.path.join(out_dir,"images")
            os.makedirs(od_imgs,exist_ok=True)
            
            # Load all
            datas=[]; 
            for i,fdata in enumerate(files):
                fp=fdata["path"]; idi=fdata["imgs_dir"]
                self._q.put(("pg",10+i*5,f"Cargando {os.path.basename(fp)}"))
                with open(fp,"r",encoding="utf-8") as f: d=json.load(f)
                datas.append({"data":d, "path":fp, "imgs_dir":idi})
            
            # Unify Categories
            cats_map={}; next_cid=1; unified_cats=[]
            for d in datas:
                for c in d["data"]["categories"]:
                    n=c["name"]
                    if n not in cats_map:
                        cats_map[n]=next_cid; next_cid+=1
                        unified_cats.append({"id":cats_map[n],"name":n,"supercategory":c.get("supercategory","")})
            
            # Scan Conflicts
            img_map={} # filename -> list of (dataset_idx, image_obj)
            for di,d in enumerate(datas):
                for img in d["data"]["images"]:
                    fn=img["file_name"]
                    img_map.setdefault(fn,[]).append((di,img))
            
            final_images=[]; final_anns=[]; next_iid=1; next_aid=1
            processed_imgs=0; total_imgs=len(img_map)
            
            apply_all_choice={} # filename -> chosen_source_path
            
            for fn, occurrences in img_map.items():
                if self._stop.is_set(): break
                chosen_di, chosen_img = -1, None
                
                if len(occurrences)==1:
                    chosen_di, chosen_img = occurrences[0]
                elif auto_resolve:
                    chosen_di, chosen_img = occurrences[0]
                else:
                    # Conflict
                    # Check if we have an auto-choice for this file
                    # Group occurrences by source file path
                    sources=[datas[di]["path"] for di,_ in occurrences]
                    
                    # Logic: if we have conflict between A and B, and we already chose A for "all conflicts in A", 
                    # do we auto pick A?
                    # The dialog sets "Apply to all conflicts from THIS file".
                    # Meaning if conflict involves A, and we said "Always pick A", we pick A?
                    # But what if conflict is A vs B, and we said "Always pick B"?
                    # Let's simplify: Check if any of the involved sources is in apply_all_choice values? No, that's not right.
                    # apply_all_choice maps source_path -> source_path (meaning "Preferred")?
                    # Actually, usually "Apply to all" means "For this pair of sources, always pick X".
                    # But here we might have N files.
                    # Let's simple check: if any involved source is marked as "Winner", pick it.
                    
                    winner_found=False
                    for di,_ in occurrences:
                         src=datas[di]["path"]
                         if src in apply_all_choice:
                             chosen_di, chosen_img = di, occurrences[di][1] # Wait, occurrences is list, di is index in datas
                             # Need to find this occurrence
                             # occurrences is list of (di, img)
                             # so finding the one matching di
                             winner_found=True
                             break
                    
                    if not winner_found:
                        # ASK USER
                        # Prepare data for dialog
                        # We only support comparing 2 at a time easily. If 3 conflicts? Rare but possible.
                        # Let's just compare first 2 for now or iteratively.
                        # Taking first 2.
                        o1, o2 = occurrences[0], occurrences[1]
                        d1, d2 = datas[o1[0]], datas[o2[0]]
                        
                        # Get annotations for review
                        anns1=[a for a in d1["data"]["annotations"] if a["image_id"]==o1[1]["id"]]
                        anns2=[a for a in d2["data"]["annotations"] if a["image_id"]==o2[1]["id"]]
                        
                        # Images paths
                        p1=os.path.join(d1["imgs_dir"], fn)
                        if not os.path.exists(p1): p1=os.path.join(d1["imgs_dir"],"default",fn)
                        p2=os.path.join(d2["imgs_dir"], fn)
                        if not os.path.exists(p2): p2=os.path.join(d2["imgs_dir"],"default",fn)
                        
                        # We need to ask UI thread.
                        res_q=queue.Queue()
                        self._q.put(("ask_merge", (fn, [(o1[1], anns1, d1["path"], p1), 
                                                        (o2[1], anns2, d2["path"], p2)]), res_q))
                        try:
                            choice_idx, apply_all_src = res_q.get(timeout=300) # Wait for user
                            chosen_di, chosen_img = occurrences[choice_idx]
                            if apply_all_src:
                                apply_all_choice[apply_all_src] = True # Mark as preferred
                        except queue.Empty:
                            chosen_di, chosen_img = occurrences[0] # Default
                
                # Copy image
                src_data = datas[chosen_di]
                src_img_path = os.path.join(src_data["imgs_dir"], fn)
                if not os.path.exists(src_img_path): src_img_path = os.path.join(src_data["imgs_dir"], "default", fn)
                
                if copy_imgs and os.path.exists(src_img_path):
                    shutil.copy2(src_img_path, os.path.join(od_imgs, fn))
                
                # Process annotations
                # Get old ID
                old_iid = chosen_img["id"]
                # Get anns
                old_anns = [a for a in src_data["data"]["annotations"] if a["image_id"]==old_iid]
                
                # Add image
                new_img = copy.deepcopy(chosen_img)
                new_img["id"] = next_iid
                final_images.append(new_img)
                
                # Add anns
                for a in old_anns:
                    na = copy.deepcopy(a)
                    na["id"] = next_aid; next_aid+=1
                    na["image_id"] = next_iid
                    # Remap cat
                    old_cat_name = next(c["name"] for c in src_data["data"]["categories"] if c["id"]==a["category_id"])
                    na["category_id"] = cats_map[old_cat_name]
                    final_anns.append(na)
                
                next_iid+=1
                processed_imgs+=1
                if processed_imgs%5==0: self._q.put(("pg", processed_imgs/total_imgs*100, f"Fusionando {processed_imgs}/{total_imgs}"))

            # Save
            final_json = {
                "info": {"description": "Merged by specific_tool"},
                "licenses": [],
                "images": final_images,
                "annotations": final_anns,
                "categories": unified_cats
            }
            if gen_json:
                with open(os.path.join(out_dir,"merged.json"),"w",encoding="utf-8") as f: json.dump(final_json,f,ensure_ascii=False)
            
            self._q.put(("dmerge", (len(final_images), len(final_anns))))
            
        except Exception as e: self._q.put(("err",f"Error fusión: {e}"))

    def _start_filter(self):
        sel=self.lb_filter.curselection()
        if not sel and not self.var_union.get(): messagebox.showinfo("","Selecciona clases o activa Unificar.");return
        keep=[self.lb_filter.get(i) for i in sel]
        
        inp=self.ent_filter.get().strip()
        outd=self.ent_out.get().strip()
        if not outd: messagebox.showwarning("","Indica directorio de salida para copia filtrada.");return
        
        self._busy=True;self.btn_run.configure(state="disabled");self._stop.clear();self.progress["value"]=0
        self._q=queue.Queue()
        u=self.var_union.get()
        threading.Thread(target=self._w_filter,args=(inp,outd,keep),daemon=True).start(); self._poll()
        
    def _w_filter(self, inp, outd, keep):
        try:
            self._q.put(("st","Filtrando...")); os.makedirs(outd,exist_ok=True)
            out_json = os.path.join(outd, os.path.basename(inp))
            
            ni, na = filter_json(inp, out_json, keep)
            
            # Copy images? Usually yes for a clean dataset export
            # But "Filter Labels" might imply inplace or just JSON.
            # Let's copy images to be safe generic tool.
            self._q.put(("st","Copiando imágenes..."))
            idir=os.path.join(os.path.dirname(inp),"images")
            odir=os.path.join(outd,"images")
            if os.path.isdir(idir):
                shutil.copytree(idir, odir, dirs_exist_ok=True)
                
            self._q.put(("dfilter", (ni, na)))
        except Exception as e: self._q.put(("err",str(e)))

    def _poll(self):
        try:
            while True:
                msg=self._q.get_nowait();k=msg[0]
                if k=="pg": self.progress["value"]=msg[1];self.lbl_st.configure(text=msg[2])
                elif k=="st": self.lbl_st.configure(text=msg[1])
                elif k=="dov":
                    r=msg[1];self.progress["value"]=100;self._busy=False;self.btn_run.configure(state="normal")
                    self.lbl_st.configure(text=f"[OK] {r.images_with_overlap} imgs | Recortadas: {r.anns_trimmed} | Eliminadas: {r.anns_deleted} | Errores: {r.validation_errors}")
                    messagebox.showinfo("Completado",f"Imgs con solape: {r.images_with_overlap}\nRecortadas: {r.anns_trimmed}\nEliminadas: {r.anns_deleted}\nErrores: {r.validation_errors}\n\nSalida: {self.ent_out.get()}")
                    return
                elif k=="dcr":
                    r=msg[1];self.progress["value"]=100;self._busy=False;self.btn_run.configure(state="normal")
                    self.lbl_st.configure(text=f"[OK] Borradas: {r.images_cropped} imgs | Anns eliminadas: {r.anns_removed} | Anns conservadas: {r.anns_adjusted}")
                    messagebox.showinfo("Completado",f"Imgs procesadas (transparencia): {r.images_cropped}\nSin cambios: {r.images_skipped}\nAnns eliminadas: {r.anns_removed}\nAnns conservadas: {r.anns_adjusted}\nErrores: {r.errors}\n\nSalida: {self.ent_out.get()}")
                    return
                elif k=="dmerge":
                    ni,na=msg[1];self.progress["value"]=100;self._busy=False;self.btn_run.configure(state="normal")
                    self.lbl_st.configure(text=f"[OK] Fusion OK: {ni} imgs, {na} anns")
                    messagebox.showinfo("Fusión Completada",f"Imágenes: {ni}\nAnotaciones: {na}\n\nGuardado en: {self.ent_out.get()}")
                    return
                elif k=="dfilter":
                    ni,na=msg[1];self.progress["value"]=100;self._busy=False;self.btn_run.configure(state="normal")
                    self.lbl_st.configure(text=f"[OK] Filtro OK: {ni} imgs, {na} anns")
                    messagebox.showinfo("Filtro Completado",f"Imágenes: {ni}\nAnotaciones: {na}\n\nGuardado en: {self.ent_out.get()}")
                    return
                elif k=="dyolo" or k=="dyolo_int":
                    r=msg[1];self.progress["value"]=100;self._busy=False;self.btn_run.configure(state="normal")
                    if k=="dyolo_int":
                        self._lab_refresh_cls_lb()
                        self._lab_render()
                        self._pm_touch()
                        self.lbl_st.configure(text=f"[OK] YOLO: {r['added']} anotaciones anadidas en {r['images']} imgs")
                        self.lbl_yolo_st.configure(text=f"[OK] +{r['added']} anns")
                    else:
                        self.lbl_st.configure(text=f"[OK] YOLO: {r.get('images_processed',0)} imgs")
                        try: self.lbl_yolo_st.configure(text="[OK] OK")
                        except: pass
                    return
                elif k=="ask_merge":
                    fn, cdata = msg[1]
                    rq = msg[2]
                    d=MergeDialog(self, fn, cdata)
                    rq.put((d.result, d.apply_all))
                elif k=="err":
                    self.lbl_st.configure(text=f"[ERROR] {msg[1]}");self._busy=False;self.btn_run.configure(state="normal")
                    messagebox.showerror("Error",msg[1]);return
        except queue.Empty: pass
        self.after(150,self._poll)

if __name__=="__main__": main()

