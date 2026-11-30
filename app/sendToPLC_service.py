# -*- coding: utf-8 -*-
"""Servicio y UI opcional para supervisar las órdenes hacia el PLC."""

from __future__ import annotations

import copy
import json
import logging
from local_runtime import is_local_mode
import os
import platform
import re
import sys

# Agrupar iconos en la barra de tareas de Windows
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SoftwareMRB.ManchasGuida.App.v1")
    except Exception:
        pass

import queue
import random
import shutil
import string
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections import Counter, deque
from contextlib import suppress
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Optional, Sequence

try:
    import tkinter as tk
    from tkinter import colorchooser, messagebox, ttk, simpledialog
    try:
        from tkinter.scrolledtext import ScrolledText
    except Exception:  # noqa: BLE001
        ScrolledText = None  # type: ignore[assignment]
except Exception:  # noqa: BLE001
    tk = None  # type: ignore[assignment]
    colorchooser = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]
    ScrolledText = None  # type: ignore[assignment]

try:
    from tooltip_manager import InfoIcon, init_tooltips, TooltipManager
except Exception:  # noqa: BLE001
    InfoIcon = None  # type: ignore[assignment]
    init_tooltips = None  # type: ignore[assignment]
    TooltipManager = None  # type: ignore[assignment]

from sendtoplc_condition_tree import (
    none_of_condition_nodes,
    none_of_condition_payloads,
)
from sendtoplc_rule_activation import (
    RuleEvalCandidateContext,
    find_latest_unconsumed_activation,
    make_activation_condition_key,
)
from sendtoplc_rule_refs import (
    RuleReferenceCatalog,
    build_rule_reference_catalog,
    get_condition_rule_label,
    get_rule_reference_label,
)
from sendtoplc_rule_timing import apply_deactivation_hold

try:
    import snap7
    from snap7.types import Areas
    import snap7.util as snap7_util
    SNAP7_IMPORT_ERROR: Exception | None = None
    SNAP7_AVAILABLE = True
except Exception as exc:  # noqa: BLE001
    SNAP7_AVAILABLE = False
    SNAP7_IMPORT_ERROR = exc
    snap7 = None  # type: ignore[assignment]
    Areas = None  # type: ignore[assignment]
    snap7_util = None  # type: ignore[assignment]

try:
    from fpdf import FPDF
except ImportError:  # pragma: no cover - dependencia opcional
    FPDF = None  # type: ignore[assignment]

_RULES_IMPORT_ERROR: Exception | None = None
_RULES_IMPORT_TRACE: str | None = None

LOGGER = logging.getLogger("SendToPLC")
if not LOGGER.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(asctime)s][%(levelname)s] %(message)s", "%H:%M:%S"))
    LOGGER.addHandler(handler)
LOGGER.setLevel(logging.WARNING)

LOGGER.propagate = False


def _enable_windows_maximize_button(window: tk.Misc) -> None:
    """Recupera la caja de maximizar en Toplevels transient sobre Windows."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = int(window.winfo_id())
        if hwnd <= 0:
            return

        GWL_STYLE = -16
        WS_MAXIMIZEBOX = 0x00010000
        WS_THICKFRAME = 0x00040000
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOZORDER = 0x0004
        SWP_FRAMECHANGED = 0x0020

        style = int(user32.GetWindowLongW(hwnd, GWL_STYLE))
        new_style = style | WS_MAXIMIZEBOX | WS_THICKFRAME
        if new_style == style:
            return

        user32.SetWindowLongW(hwnd, GWL_STYLE, new_style)
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("No se pudo habilitar el boton maximizar en Windows: %s", exc)


CONDITION_KIND_VISION = "vision"
CONDITION_KIND_PLC_BIT = "plc_bit"
CONDITION_KIND_RULE = "rule"  # Meta-regla: disparo basado en otras reglas
AREA_UNIT_PX = "px"
AREA_UNIT_CM = "cm"
WINDOW_SHORT_SEC = 3.0
WINDOW_LONG_SEC = 30.0
SNAPSHOT_POLL_INTERVAL_SEC = 0.2
PLC_CONDITION_CACHE_TTL_SEC = 1.0
PLC_NUMERIC_CACHE_TTL_SEC = 0.3
PLC_CONDITION_POLL_INTERVAL_SEC = 0.1
PLC_NUMERIC_TYPES = ("BYTE", "WORD", "DWORD", "INT", "DINT", "REAL")
SNAPSHOT_SHORT_WINDOW_SEC = WINDOW_SHORT_SEC
SNAPSHOT_LONG_WINDOW_SEC = WINDOW_LONG_SEC
SNAPSHOT_DEFAULT_WRITE_INTERVAL_MS = 1500
SNAPSHOT_MIN_WRITE_INTERVAL_MS = 200
SNAPSHOT_DEFAULT_CLEAN_INTERVAL_SEC = 60.0
DEFAULT_TRIGGER_CLASS = ""
DEFAULT_MESSAGE_COLOR = "#000000"
MESSAGE_COLOR_SWATCHES: tuple[str, ...] = (
    "#000000",
    "#ffffff",
    "#ff0000",
    "#ffbc00",
    "#00a651",
    "#1f6feb",
    "#8b5cf6",
    "#ff4d8d",
)
DEFAULT_RESUME_DELAY_SEC = 10
MANUAL_LEVELS = ("NORMAL", "SLOW1", "SLOW2", "SLOW3")
SECTORIZER_GUARD_REASON_OFF = "sectorizer_off"
SECTORIZER_GUARD_REASON_UNKNOWN = "sectorizer_unknown"

try:  # pylint: disable=ungrouped-imports
    from detect_manchas_rules import Rule, RuleEngine, RuleEvaluation, RuleEffects
    _ExternalRuleEngine = RuleEngine
    _EXTERNAL_RULE_ENGINE = True
except ImportError as exc:  # pragma: no cover - fallback
    _EXTERNAL_RULE_ENGINE = False
    _ExternalRuleEngine = None
    _RULES_IMPORT_ERROR = exc
    _RULES_IMPORT_TRACE = traceback.format_exc()

    @dataclass
    class RuleEffects:  # type: ignore[override]
        blocked_classes: set[str] = field(default_factory=set)
        muted_triggers: list[dict[str, object]] = field(default_factory=list)
        forced_level: Optional[str] = None
        resume_level: Optional[str] = None
        overlay_messages: list[dict[str, object]] = field(default_factory=list)
        snapshot_requests: list[dict[str, object]] = field(default_factory=list)
        plc_orders: list[dict[str, Any]] = field(default_factory=list)

    @dataclass
    class RuleEvaluation:  # type: ignore[override]
        effects: RuleEffects
        matches: list = field(default_factory=list)

    @dataclass
    class Rule:  # type: ignore[override]
        rule_id: str
        name: str = "Regla"
        enabled: bool = True
        priority: int = 0
        trigger_mode: str = "level"  # "level" | "edge"
        fire_debounce_ms: int = 0
        deactivation_hold_sec: float = 0.0
        condition: dict[str, object] = field(default_factory=dict)
        actions: list[dict[str, object]] = field(default_factory=list)
        condition_tree: dict[str, object] | None = None

        @classmethod
        def from_dict(cls, payload: dict[str, object]) -> "Rule":
            condition_payload = _normalize_rule_condition(payload.get("condition"))
            tree_payload = _normalize_condition_tree(payload.get("condition_tree"))
            if tree_payload is None and condition_payload:
                tree_payload = _wrap_condition_as_tree(condition_payload)
            primary_condition = _extract_primary_condition(tree_payload) or condition_payload
            try:
                deactivation_hold_sec = max(0.0, float(payload.get("deactivation_hold_sec", 0.0) or 0.0))
            except (TypeError, ValueError):
                deactivation_hold_sec = 0.0

            rule = cls(
                rule_id=str(payload.get("rule_id", uuid.uuid4().hex)),
                name=str(payload.get("name", "Regla")),
                enabled=bool(payload.get("enabled", True)),
                priority=int(payload.get("priority", 0)),
                trigger_mode=str(payload.get("trigger_mode", "level") or "level").strip().lower(),
                fire_debounce_ms=int(payload.get("fire_debounce_ms", 0) or 0),
                deactivation_hold_sec=deactivation_hold_sec,
                condition=primary_condition or {},
                actions=[copy.deepcopy(a) for a in payload.get("actions", []) if isinstance(a, dict)],
            )
            if rule.trigger_mode not in {"level", "edge"}:
                rule.trigger_mode = "level"
            if rule.fire_debounce_ms < 0:
                rule.fire_debounce_ms = 0
            rule.condition_tree = tree_payload
            return rule

        def to_dict(self) -> dict[str, object]:
            payload = {
                "rule_id": self.rule_id,
                "name": self.name,
                "enabled": self.enabled,
                "priority": self.priority,
                "trigger_mode": self.trigger_mode,
                "fire_debounce_ms": int(self.fire_debounce_ms or 0),
                "deactivation_hold_sec": float(self.deactivation_hold_sec or 0.0),
                "condition": copy.deepcopy(self.condition),
                "actions": [copy.deepcopy(a) for a in self.actions],
            }
            tree = getattr(self, "condition_tree", None)
            if tree:
                payload["condition_tree"] = copy.deepcopy(tree)
            return payload



if _EXTERNAL_RULE_ENGINE and not all(
    hasattr(RuleEngine, attr) for attr in ("_matches", "_actions_to_effects")
):
    LOGGER.warning(
        "RuleEngine externo sin soporte de interfaz extendida; se usará motor interno con prioridades."
    )
    _EXTERNAL_RULE_ENGINE = False


def get_resource_path(relative_path: str, is_config: bool = False) -> str:
    """
    Obtiene la ruta absoluta de un recurso, compatible con PyInstaller.
    Para archivos de configuración o datos que deben ser editables (fuera del .exe),
    busca en el directorio del ejecutable o del script.
    """
    if getattr(sys, 'frozen', False):
        # Estamos en un ejecutable empaquetado
        base_dir = os.path.dirname(sys.executable)
        if not is_config:
            # Recursos internos si los hubiera (ej: iconos empaquetados)
            meipass = getattr(sys, '_MEIPASS', base_dir)
            return os.path.join(meipass, relative_path)
    else:
        # Estamos en entorno de desarrollo
        base_dir = os.path.dirname(os.path.abspath(__file__))

    return os.path.abspath(os.path.join(base_dir, relative_path))


# ---------------------------------------------------------------------------
# RuleFiringHistory: Historial de activaciones de reglas para meta-reglas
# ---------------------------------------------------------------------------

@dataclass
class RuleFiringRecord:
    """Registro individual de un disparo de regla."""
    rule_id: str
    timestamp: float  # time.monotonic()


class RuleFiringHistory:
    """
    Buffer circular que registra disparos de reglas con soporte para:
    - Ventana temporal configurable
    - Debounce por regla
    - Limpieza automática de registros antiguos
    """

    def __init__(self, max_window_sec: float = 7200.0) -> None:
        self._records: deque[RuleFiringRecord] = deque()
        self._max_window = max_window_sec
        self._last_firing_by_rule: dict[str, float] = {}  # Para debounce
        self._cooldown_until: dict[str, float] = {}  # Para cooldown de meta-reglas
        self._lock = threading.Lock()

    def record_firing(self, rule_id: str, debounce_ms: int = 0) -> bool:
        """
        Registra un disparo de regla.
        
        Args:
            rule_id: ID de la regla que disparó
            debounce_ms: Tiempo mínimo entre disparos para contar (0 = sin debounce)
        
        Returns:
            True si se registró, False si fue ignorado por debounce
        """
        now = time.monotonic()
        with self._lock:
            # Verificar debounce
            if debounce_ms > 0:
                last = self._last_firing_by_rule.get(rule_id, 0.0)
                if (now - last) * 1000 < debounce_ms:
                    return False
            
            self._records.append(RuleFiringRecord(rule_id, now))
            self._last_firing_by_rule[rule_id] = now
            self._cleanup(now)
        return True

    def get_last_firing_ts(self, rule_id: str) -> float | None:
        """Retorna el timestamp del ultimo disparo de una regla."""
        with self._lock:
            for record in reversed(self._records):
                if record.rule_id == rule_id:
                    return record.timestamp
        return None

    def get_first_firing_after(self, rule_id: str, t0: float) -> float | None:
        """Retorna el primer disparo de la regla posterior a t0."""
        with self._lock:
            for record in self._records:
                if record.rule_id == rule_id and record.timestamp > t0:
                    return record.timestamp
        return None

    def has_fired_between(
        self,
        rule_id: str,
        t0: float,
        t1: float,
        *,
        start_exclusive: bool = False,
    ) -> bool:
        """Devuelve True si hay algun disparo entre [t0, t1] o (t0, t1] si start_exclusive."""
        if t1 < t0:
            return False
        with self._lock:
            for record in self._records:
                if record.rule_id != rule_id:
                    continue
                if start_exclusive:
                    if record.timestamp <= t0:
                        continue
                else:
                    if record.timestamp < t0:
                        continue
                if record.timestamp <= t1:
                    return True
        return False

    def count_between(
        self,
        rule_id: str,
        t0: float,
        t1: float,
        *,
        min_interval_sec: float = 0.0,
        start_exclusive: bool = False,
    ) -> int:
        """Cuenta disparos entre [t0, t1] o (t0, t1] si start_exclusive, con separacion minima."""
        if t1 < t0:
            return 0
        last_counted: float | None = None
        count = 0
        with self._lock:
            for record in self._records:
                if record.rule_id != rule_id:
                    continue
                if start_exclusive:
                    if record.timestamp <= t0:
                        continue
                else:
                    if record.timestamp < t0:
                        continue
                if record.timestamp > t1:
                    continue
                if min_interval_sec and last_counted is not None:
                    if record.timestamp - last_counted < min_interval_sec:
                        continue
                count += 1
                last_counted = record.timestamp
        return count

    def get_firing_count(self, rule_id: str, window_sec: float) -> int:
        """
        Cuenta disparos de una regla en los últimos window_sec segundos.
        
        Args:
            rule_id: ID de la regla a contar
            window_sec: Ventana de tiempo en segundos
            
        Returns:
            Número de disparos en la ventana
        """
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            return sum(1 for r in self._records if r.rule_id == rule_id and r.timestamp >= cutoff)

    def get_firing_count_multi(self, rule_ids: list[str], window_sec: float) -> int:
        """
        Cuenta disparos de múltiples reglas combinadas en los últimos window_sec segundos.
        """
        now = time.monotonic()
        cutoff = now - window_sec
        rule_id_set = set(rule_ids)
        with self._lock:
            return sum(1 for r in self._records if r.rule_id in rule_id_set and r.timestamp >= cutoff)

    def set_cooldown(self, rule_id: str, cooldown_sec: float) -> None:
        """Establece un cooldown para una meta-regla."""
        if cooldown_sec <= 0:
            return
        now = time.monotonic()
        with self._lock:
            self._cooldown_until[rule_id] = now + cooldown_sec

    def is_in_cooldown(self, rule_id: str) -> bool:
        """Verifica si una meta-regla está en período de cooldown."""
        now = time.monotonic()
        with self._lock:
            until = self._cooldown_until.get(rule_id, 0.0)
            if now >= until:
                # Limpiar cooldown expirado
                self._cooldown_until.pop(rule_id, None)
                return False
            return True

    def _cleanup(self, now: float) -> None:
        """Limpia registros más antiguos que la ventana máxima."""
        cutoff = now - self._max_window
        while self._records and self._records[0].timestamp < cutoff:
            self._records.popleft()
        # Limpiar cooldowns expirados ocasionalmente
        if len(self._records) % 100 == 0:
            expired = [k for k, v in self._cooldown_until.items() if now >= v]
            for k in expired:
                del self._cooldown_until[k]


class RuleStateHistory:
    """Historial simple de estados de regla (para sostenido real)."""

    def __init__(self) -> None:
        self._state_by_rule: dict[str, bool] = {}
        self._last_change_by_rule: dict[str, float] = {}
        self._lock = threading.Lock()

    def record_state(self, rule_id: str, state: bool) -> None:
        now = time.monotonic()
        with self._lock:
            previous = self._state_by_rule.get(rule_id)
            if previous is None or previous != state:
                self._last_change_by_rule[rule_id] = now
            self._state_by_rule[rule_id] = state

    def is_sustained(self, rule_id: str, sustain_sec: float) -> bool:
        if sustain_sec <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            if not self._state_by_rule.get(rule_id, False):
                return False
            last_change = self._last_change_by_rule.get(rule_id, now)
        return (now - last_change) >= sustain_sec


_TemporalEvalContext = RuleEvalCandidateContext


# Instancia global del historial de disparos
_rule_firing_history = RuleFiringHistory()


if not _EXTERNAL_RULE_ENGINE:

    class RuleEngine:  # type: ignore[override]
        def __init__(
            self,
            rules_path: Path | None = None,
            *,
            plc_condition_provider: Callable[[dict[str, object]], bool] | None = None,
            vision_diag_callback: Callable[[dict[str, object]], None] | None = None,
        ) -> None:
            if rules_path is None:
                # Ruta por defecto robusta para empaquetado
                rules_path = Path(get_resource_path(os.path.join("..", "config", "sendToPLC_config.json"), is_config=True))
            
            self.rules_path = rules_path
            self._rules: list[Rule] = []
            self._available_classes: set[str] = set()
            self._plc_condition_provider = plc_condition_provider
            self._vision_diag_callback = vision_diag_callback
            self._muted_rule_ids: set[str] = set()
            self._last_match_by_rule_id: dict[str, bool] = {}
            self._hold_until_by_rule_id: dict[str, float] = {}
            self._last_anchor_consumed: dict[tuple, float] = {}
            self._last_rule_activation_seq_by_rule_id: dict[str, int] = {}
            self._last_rule_activation_consumed_by_condition: dict[tuple[str, str], int] = {}
            self._rule_activation_seq_counter = 0
            self._rule_state_history = RuleStateHistory()
            self._load_from_disk()

        def set_muted_rules(self, rule_ids: Iterable[str]) -> None:
            self._muted_rule_ids = {str(rid) for rid in rule_ids if rid}

        # ------------------------------------------------------------------
        def _load_from_disk(self) -> None:
            if self.rules_path is None or not self.rules_path.is_file():
                return
            try:
                with self.rules_path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudieron cargar reglas desde disco: %s", exc)
                return
            if isinstance(data, list):
                try:
                    self._rules = [Rule.from_dict(item) for item in data if isinstance(item, dict)]
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("No se pudieron interpretar algunas reglas: %s", exc)

        # ------------------------------------------------------------------
        def save_to_disk(self) -> None:
            if self.rules_path is None:
                return
            try:
                self.rules_path.parent.mkdir(parents=True, exist_ok=True)
                with self.rules_path.open("w", encoding="utf-8") as fh:
                    json.dump([rule.to_dict() for rule in self._rules], fh, ensure_ascii=False, indent=2)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudieron guardar reglas: %s", exc)

        # ------------------------------------------------------------------
        def process(self, snapshot: SnapshotState | None) -> RuleEvaluation:
            enabled_rules = [r for r in self._rules if r.enabled]
            # Ordenar por prioridad descendente: las reglas más importantes se evalúan primero.
            # En _merge_effects, los valores escalares (como forced_level) ya establecidos en 'base' (alta prio)
            # tienen preferencia sobre los nuevos 'new' (baja prio).
            # Las listas (mensajes, acciones PLC) se concatenan.
            enabled_rules.sort(key=lambda r: r.priority, reverse=True)

            if not enabled_rules:
                return RuleEvaluation(effects=RuleEffects(), matches=[])

            # `matches` se usa también para la UI (reglas "activas").
            # Con trigger_mode="edge", una regla puede estar cumpliéndose (condición True)
            # sin "disparar" (edge ya consumido). El usuario espera ver esa regla como activa
            # mientras su condición siga siendo verdadera. Por eso, devolvemos en `matches`
            # las reglas cuyo match_result es True, aunque no hayan generado efectos en este ciclo.
            matched_rules_state: list[Rule] = []
            aggregated_effects = RuleEffects()

            for rule in enabled_rules:
                rule_id = str(getattr(rule, "rule_id", "") or "")
                
                # 1. Verificar si está muteada
                if rule_id in self._muted_rule_ids:
                    self._hold_until_by_rule_id.pop(rule_id, None)
                    self._last_match_by_rule_id[rule_id] = False
                    # LOGGER.debug("Regla %s ignorada por estar deshabilitada temporalmente", rule_id)
                    continue

                # 2. Verificar coincidencia (Condición)
                ctx = _TemporalEvalContext()
                raw_match = self._matches(rule, snapshot, ctx)
                trigger_mode = str(getattr(rule, "trigger_mode", "level") or "level").strip().lower()
                if trigger_mode not in {"level", "edge"}:
                    trigger_mode = "level"
                now = time.monotonic()
                match_result = apply_deactivation_hold(
                    raw_match,
                    trigger_mode=trigger_mode,
                    hold_sec=float(getattr(rule, "deactivation_hold_sec", 0.0) or 0.0),
                    now=now,
                    rule_id=rule_id,
                    hold_until_by_rule=self._hold_until_by_rule_id,
                )
                if rule_id:
                    self._rule_state_history.record_state(rule_id, bool(match_result))
                if match_result:
                    matched_rules_state.append(rule)
                last_match = self._last_match_by_rule_id.get(rule_id, False)
                activated_now = bool(match_result and not last_match)
                if rule_id and activated_now:
                    self._rule_activation_seq_counter += 1
                    self._last_rule_activation_seq_by_rule_id[rule_id] = self._rule_activation_seq_counter
                effective_match = match_result if trigger_mode == "level" else (match_result and not last_match)
                if rule_id:
                    self._last_match_by_rule_id[rule_id] = bool(match_result)

                if not effective_match:
                    continue
                
                # 3. Registrar disparo (Crucial para Meta-Reglas)
                # Se registra ANTES de verificar si tiene efectos, porque una regla 
                # podría existir solo para ser contada por otra regla (meta-regla).
                if rule_id:
                    fire_debounce_ms = int(getattr(rule, "fire_debounce_ms", 0) or 0)
                    _rule_firing_history.record_firing(rule_id, debounce_ms=fire_debounce_ms)
                    cooldown_sec = self._get_rule_cooldown(rule)
                    if cooldown_sec > 0:
                        _rule_firing_history.set_cooldown(rule_id, cooldown_sec)
                self._consume_temporal_candidates(ctx)

                # 4. Obtener efectos
                effects = self._actions_to_effects(rule.actions)
                has_payload = self._effects_has_payload(effects)

                # Logs a nivel debug solo si es relevante
                # LOGGER.info("Regla %s coincide. Efectos: %s", getattr(rule, "name", ""), has_payload)

                if has_payload:
                    aggregated_effects = self._merge_effects(aggregated_effects, effects)
                # else:
                #     matched_no_effect.append(rule)

            # Retornamos la evaluación combinada de efectos (solo de reglas que dispararon en este ciclo)
            # y el estado de reglas activas (condición True), para que la UI pueda mostrarlo de forma estable.
            return RuleEvaluation(effects=aggregated_effects, matches=matched_rules_state)

        @staticmethod
        def _merge_effects(base: RuleEffects, new: RuleEffects) -> RuleEffects:
            return _merge_rule_effects(base, new)

        def get_rules(self) -> Sequence[Rule]:
            return tuple(self._rules)

        def update_rules(self, rules: Iterable[Rule]) -> None:
            self._rules = [copy.deepcopy(rule) for rule in rules]
            self._last_anchor_consumed.clear()
            self._last_match_by_rule_id.clear()
            self._hold_until_by_rule_id.clear()
            self._last_rule_activation_seq_by_rule_id.clear()
            self._last_rule_activation_consumed_by_condition.clear()
            self._rule_activation_seq_counter = 0
            self._rule_state_history = RuleStateHistory()
            self.save_to_disk()

        def set_available_classes(self, classes: Iterable[str]) -> None:
            self._available_classes = {str(c).strip() for c in classes if c}

        def _get_rule_cooldown(self, rule: Rule) -> float:
            """
            Extrae el cooldown de una regla si contiene condiciones de tipo 'rule'.
            Retorna el cooldown máximo encontrado o 0.
            """
            tree = getattr(rule, "condition_tree", None)
            if not isinstance(tree, dict):
                return 0.0
            
            def extract_cooldown(node: dict[str, object]) -> float:
                max_cooldown = 0.0
                if node.get("type") == "group":
                    children = node.get("children") or []
                    for child in children:
                        if isinstance(child, dict):
                            max_cooldown = max(max_cooldown, extract_cooldown(child))
                elif node.get("condition"):
                    cond = node.get("condition")
                    if (
                        isinstance(cond, dict)
                        and cond.get("kind") == CONDITION_KIND_RULE
                        and not bool(cond.get("activation_only"))
                    ):
                        try:
                            max_cooldown = float(cond.get("cooldown_sec", 0) or 0)
                        except (TypeError, ValueError):
                            pass
                return max_cooldown
            
            return extract_cooldown(tree)

        def _consume_temporal_candidates(self, ctx: _TemporalEvalContext | None) -> None:
            if ctx is None:
                return
            for kind, key, value in ctx.candidates:
                if kind == "temporal":
                    self._last_anchor_consumed[key] = float(value)
                elif kind == "activation":
                    self._last_rule_activation_consumed_by_condition[key] = int(value)

        def _matches(
            self,
            rule: Rule,
            snapshot: SnapshotState | None,
            ctx: _TemporalEvalContext | None = None,
        ) -> bool:
            # Prioridad: condition_tree > condition
            tree = rule.condition_tree
            if isinstance(tree, dict) and tree.get("type") == "group":
                return self._matches_tree(tree, snapshot, rule, ctx)
            
            # Fallback a condición simple (legado)
            condition = rule.condition if isinstance(rule.condition, dict) else {}
            kind = str(condition.get("kind") or CONDITION_KIND_VISION).strip().lower()
            if kind == CONDITION_KIND_PLC_BIT:
                return self._matches_plc_bit(condition, rule)
            if kind == CONDITION_KIND_RULE:
                return self._matches_rule(condition, rule, ctx=ctx)
            return self._matches_vision(condition, snapshot, rule)

        def _matches_tree(
            self,
            node: dict[str, object],
            snapshot: SnapshotState | None,
            rule: Rule,
            ctx: _TemporalEvalContext | None = None,
        ) -> bool:
            node_type = str(node.get("type", "")).lower()
            negated = bool(node.get("negated"))
            result = False
            ctx_len = ctx.checkpoint() if ctx is not None else None

            if node_type == "group":
                none_of_children = none_of_condition_nodes(node)
                if none_of_children:
                    final_result = True
                    for child in none_of_children:
                        cond_payload = child.get("condition") if isinstance(child.get("condition"), dict) else {}
                        kind = str(cond_payload.get("kind") or CONDITION_KIND_VISION).strip().lower()
                        temporal_payload = (
                            cond_payload.get("temporal") if isinstance(cond_payload.get("temporal"), dict) else None
                        )
                        child_match = False
                        if temporal_payload and bool(temporal_payload.get("enabled")):
                            child_match = self._matches_temporal_condition(
                                cond_payload,
                                {"type": "condition", "condition": cond_payload, "negated": False},
                                rule,
                                ctx,
                            )
                        elif kind == CONDITION_KIND_PLC_BIT:
                            child_match = self._matches_plc_bit(cond_payload, rule)
                        elif kind == CONDITION_KIND_RULE:
                            child_match = self._matches_rule(cond_payload, rule, node=child, ctx=ctx)
                        else:
                            child_match = self._matches_vision(cond_payload, snapshot, rule)
                        if child_match:
                            final_result = False
                            break
                    if ctx is not None and ctx_len is not None and not final_result:
                        ctx.rollback(ctx_len)
                    return final_result
                else:
                    operator = str(node.get("operator", "and")).lower()
                    children = node.get("children")
                    if not isinstance(children, list) or not children:
                        # Grupo vacío: ¿se considera true o false? 
                        # Asumimos True para AND (identidad) y False para OR.
                        # Pero si es el root y está vacío, mejor False (sin condiciones).
                        result = True if operator == "and" else False
                    else:
                        if operator == "or":
                            result = False
                            for child in children:
                                if isinstance(child, dict) and self._matches_tree(child, snapshot, rule, ctx):
                                    result = True
                                    break
                        else:  # AND
                            result = True
                            for child in children:
                                if isinstance(child, dict) and not self._matches_tree(child, snapshot, rule, ctx):
                                    result = False
                                    break
            
            elif node_type == "condition" or node.get("condition"):
                cond_payload = node.get("condition")
                if isinstance(cond_payload, dict):
                    kind = str(cond_payload.get("kind") or CONDITION_KIND_VISION).strip().lower()
                    temporal_payload = cond_payload.get("temporal") if isinstance(cond_payload.get("temporal"), dict) else None
                    if temporal_payload and bool(temporal_payload.get("enabled")):
                        result = self._matches_temporal_condition(cond_payload, node, rule, ctx)
                    else:
                        if kind == CONDITION_KIND_PLC_BIT:
                            result = self._matches_plc_bit(cond_payload, rule)
                        elif kind == CONDITION_KIND_RULE:
                            result = self._matches_rule(cond_payload, rule, node=node, ctx=ctx)
                        else:
                            result = self._matches_vision(cond_payload, snapshot, rule)
                else:
                    result = False
            
            else:
                # Nodo desconocido
                result = False

            final_result = not result if negated else result
            if ctx is not None and ctx_len is not None and not final_result:
                ctx.rollback(ctx_len)
            return final_result

        @staticmethod
        def _effects_has_payload(effects: RuleEffects) -> bool:
            return _effects_has_payload_fallback(effects)

        def _matches_vision(
            self,
            condition: dict[str, object],
            snapshot: SnapshotState | None,
            rule: Rule | None = None,
        ) -> bool:
            rule_id = getattr(rule, "rule_id", None)
            # NUEVO: Parsear filtro de sector opcional (int, list[int], o None)
            sector_filter_raw = condition.get("sector")
            if sector_filter_raw is None:
                sector_filter = None
            elif isinstance(sector_filter_raw, list):
                sector_filter = [int(s) for s in sector_filter_raw if s is not None]
            else:
                try:
                    sector_filter = int(sector_filter_raw)
                except (TypeError, ValueError):
                    sector_filter = None
            
            info: dict[str, object] = {
                "rule_id": rule_id,
                "class_name": condition.get("class_name"),
                "sector": sector_filter,
                "condition": condition,
            }

            if snapshot is None:
                info["reason"] = "snapshot_none"
                self._log_vision_debug(info)
                return False

            class_name = str(condition.get("class_name", "")).strip()
            if not class_name:
                info["reason"] = "class_empty"
                self._log_vision_debug(info)
                return False

            window_sec_raw = condition.get("window_sec", WINDOW_SHORT_SEC)
            try:
                window_sec = int(window_sec_raw or WINDOW_SHORT_SEC)
            except (TypeError, ValueError):
                window_sec = int(WINDOW_SHORT_SEC)
            window_key = WINDOW_SHORT_SEC if window_sec <= WINDOW_SHORT_SEC else WINDOW_LONG_SEC
            window = "short" if window_key == WINDOW_SHORT_SEC else "long"
            info.update({"window_sec": window_sec, "window": window})

            # NUEVO: Modo de evaluación de sectores (aggregate vs any)
            sector_mode = str(condition.get("sector_mode", "aggregate")).lower()
            if sector_mode == "any":
                # Determinar lista de sectores a evaluar
                if sector_filter is not None:
                    sectors_to_check = sector_filter if isinstance(sector_filter, list) else [sector_filter]
                else:
                    # "Todos los sectores" con "por sector": usar sectores disponibles del snapshot
                    sectors_data = snapshot.sectors_short if window == "short" else snapshot.sectors_long
                    sectors_to_check = sorted(sectors_data.keys()) if sectors_data else []
                
                if sectors_to_check:
                    # Evaluar cada sector independientemente (OR)
                    for single_sector in sectors_to_check:
                        # Crear condición modificada para un solo sector
                        single_condition = dict(condition)
                        single_condition["sector"] = single_sector
                        single_condition["sector_mode"] = "aggregate"  # Evitar recursión
                        if self._matches_vision(single_condition, snapshot, rule):
                            info["reason"] = f"ok_any_sector_{single_sector}"
                            self._log_vision_debug(info)
                            return True
                    info["reason"] = "no_sector_matched_any"
                    self._log_vision_debug(info)
                    return False

            # NUEVO: Usar estadísticas por sector si se especifica filtro
            if sector_filter is not None:
                stats_raw = snapshot.get_sector_class_stats(sector_filter, class_name, window)
            else:
                stats_raw = snapshot.get_class_stats(class_name, window)
            stats = stats_raw if isinstance(stats_raw, dict) else None
            stats_count = int(stats.get("count", 0) or 0) if stats else 0
            stats_area_avg = _ensure_float(stats.get("area_avg")) if stats else None
            stats_area_max = _ensure_float(stats.get("area_max")) if stats else None
            stats_area_avg_cm2 = _ensure_float(stats.get("area_avg_cm2")) if stats else None
            stats_area_max_cm2 = _ensure_float(stats.get("area_max_cm2")) if stats else None
            stats_conf_raw = stats.get("conf_avg") if stats else None
            stats_conf_avg = _ensure_float(stats_conf_raw) if stats else None
            info.update(
                {
                    "stats_count": stats_count,
                    "stats_area_avg": stats_area_avg,
                    "stats_area_max": stats_area_max,
                    "stats_area_avg_cm2": stats_area_avg_cm2,
                    "stats_area_max_cm2": stats_area_max_cm2,
                    "conf_avg": stats_conf_avg,
                    "conf_raw": stats_conf_raw,
                }
            )

            min_count_raw = condition.get("min_count", 1)
            try:
                count_required = int(min_count_raw or 0)
            except (TypeError, ValueError):
                count_required = 0 if min_count_raw in {0, "0"} else 1
            if count_required < 0:
                count_required = 0
            info["min_count"] = count_required

            max_count_raw = condition.get("max_count")
            try:
                max_allowed = int(max_count_raw) if max_count_raw not in {None, ""} else None
            except (TypeError, ValueError):
                max_allowed = None
            if isinstance(max_allowed, int) and max_allowed < 0:
                max_allowed = None
            info["max_count"] = max_allowed

            actual_count = stats_count if stats is not None else snapshot.get_count(class_name, window)
            info["actual_count"] = actual_count

            # Modo simple: solo detectar presencia (ignorar el resto de filtros)
            detection_only = bool(condition.get("detection_only"))
            info["detection_only"] = detection_only
            if detection_only:
                if actual_count >= 1:
                    info["reason"] = "ok_detection_only"
                    self._log_vision_debug(info)
                    return True
                else:
                    info["reason"] = "not_detected"
                    self._log_vision_debug(info)
                    return False

            if count_required > 0 and actual_count < count_required:
                info["reason"] = "count_below_min"
                self._log_vision_debug(info)
                return False
            if max_allowed is not None and actual_count > max_allowed:
                info["reason"] = "count_above_max"
                self._log_vision_debug(info)
                return False
            if count_required == 0:
                if max_allowed == 0 and actual_count != 0:
                    info["reason"] = "count_not_zero"
                    self._log_vision_debug(info)
                    return False
                if max_allowed is None and actual_count != 0:
                    info["reason"] = "count_positive_when_zero_expected"
                    self._log_vision_debug(info)
                    return False

            area_unit = str(condition.get("area_unit", AREA_UNIT_PX)).strip().lower() or AREA_UNIT_PX
            min_area = _ensure_float(condition.get("min_area"))
            max_area = _ensure_float(condition.get("max_area"))
            metric = None
            metric_available = True
            metric_source = "area_avg_cm2" if area_unit == AREA_UNIT_CM else "area_avg_px"
            if area_unit == AREA_UNIT_CM:
                metric = _extract_area_cm(snapshot, class_name, window)
                if metric is None:
                    metric_available = False
            else:
                metric = _extract_area_px(snapshot, class_name, window)
                if metric is None:
                    metric_available = False
            info.update(
                {
                    "area_unit": area_unit,
                    "metric": metric,
                    "metric_available": metric_available,
                    "min_area": min_area,
                    "max_area": max_area,
                    "metric_source": metric_source,
                }
            )
            if metric_available:
                if min_area is not None and metric < min_area:
                    info["reason"] = "area_below_min"
                    self._log_vision_debug(info)
                    return False
                if max_area is not None and metric > max_area:
                    info["reason"] = "area_above_max"
                    self._log_vision_debug(info)
                    return False
            elif area_unit == AREA_UNIT_CM and (min_area is not None or max_area is not None):
                temp_info = info.copy()
                temp_info["reason"] = "area_metric_unavailable"
                self._log_vision_debug(temp_info)

            min_conf = _ensure_float(condition.get("min_conf"))
            if min_conf is None:
                min_conf = 0.0
            info["min_conf"] = min_conf
            if min_conf > 0:
                if stats is None:
                    info["reason"] = "stats_missing"
                    self._log_vision_debug(info)
                    return False
                conf_avg = info.get("conf_avg")
                if conf_avg is None:
                    reason = "conf_invalid" if info.get("conf_raw") is not None else "conf_missing"
                    info["reason"] = reason
                    self._log_vision_debug(info)
                    return False
                if float(conf_avg) < float(min_conf):
                    info["reason"] = "conf_below_min"
                    self._log_vision_debug(info)
                    return False

            info["reason"] = "ok"
            self._log_vision_debug(info)
            return True

        def _log_vision_debug(self, info: dict[str, object]) -> None:
            if LOGGER.isEnabledFor(logging.DEBUG):
                match_status = "OK" if str(info.get("reason", "")).lower() == "ok" else "FAIL"
                message = (
                    "Visión %s | rule=%s class=%s window=%ss count=%s (min=%s max=%s) "
                    "area=%s (min=%s max=%s unit=%s src=%s avail=%s) conf=%s (min=%s) reason=%s"
                )
                LOGGER.debug(
                    message,
                    match_status,
                    info.get("rule_id") or "?",
                    info.get("class_name") or "?",
                    info.get("window_sec"),
                    info.get("actual_count"),
                    info.get("min_count"),
                    info.get("max_count"),
                    info.get("metric"),
                    info.get("min_area"),
                    info.get("max_area"),
                    info.get("area_unit"),
                    info.get("metric_source"),
                    info.get("metric_available"),
                    info.get("conf_avg"),
                    info.get("min_conf"),
                    info.get("reason"),
                )
                extra_parts: list[str] = []
                for key in ("stats_area_avg", "stats_area_max", "stats_area_avg_cm2", "stats_area_max_cm2"):
                    value = info.get(key)
                    if value is not None:
                        extra_parts.append(f"{key}={value}")
                if extra_parts:
                    LOGGER.debug("Visión extra -> %s", ", ".join(extra_parts))
            callback = self._vision_diag_callback
            if callback is not None:
                try:
                    callback(info.copy())
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("Callback diagnóstico de visión falló: %s", exc)

        def _matches_plc_bit(self, condition: dict[str, object], rule: Rule | None = None) -> bool:
            if self._plc_condition_provider is None:
                return False
            payload = copy.deepcopy(condition) if isinstance(condition, dict) else {}
            try:
                return bool(self._plc_condition_provider(payload))
            except Exception:  # noqa: BLE001
                return False

        def _matches_rule(
            self,
            condition: dict[str, object],
            rule: Rule | None = None,
            *,
            node: dict[str, object] | None = None,
            ctx: _TemporalEvalContext | None = None,
        ) -> bool:
            """
            Evalúa una condición de meta-regla: si otra regla ha disparado X veces en Y segundos.
            
            Campos de condition:
                - rule_id: ID de la regla a monitorear (o lista de IDs)
                - min_firings: Mínimo de disparos requeridos
                - max_firings: Máximo de disparos (opcional)
                - window_sec: Ventana de tiempo en segundos
                - debounce_ms: Tiempo mínimo entre disparos para contar (opcional)
                - cooldown_sec: Cooldown después de activarse (opcional)
            """
            current_rule_id = getattr(rule, "rule_id", None) if rule else None
            
            target_ids_raw = condition.get("rule_id") or condition.get("target_rule_id")
            if not target_ids_raw:
                LOGGER.debug("Condición de regla ignorada: no se especificó rule_id")
                return False
            
            # Soportar múltiples reglas
            if isinstance(target_ids_raw, list):
                target_ids = [str(rid) for rid in target_ids_raw if rid]
            else:
                target_ids = [str(target_ids_raw)]
            
            # Evitar auto-referencia
            if current_rule_id and current_rule_id in target_ids:
                LOGGER.warning(
                    "Meta-regla %s intenta monitorearse a sí misma, ignorando",
                    current_rule_id
                )
                target_ids = [tid for tid in target_ids if tid != current_rule_id]
                if not target_ids:
                    return False

            if bool(condition.get("activation_only")):
                condition_key = make_activation_condition_key(
                    current_rule_id,
                    node.get("node_id") if isinstance(node, dict) else "",
                )
                if condition_key is None:
                    LOGGER.debug(
                        "Condición simple de regla ignorada: falta owner_rule_id o node_id (rule=%s)",
                        current_rule_id,
                    )
                    return False
                consumed_seq = int(
                    self._last_rule_activation_consumed_by_condition.get(condition_key, 0) or 0
                )
                candidate = find_latest_unconsumed_activation(
                    target_ids,
                    self._last_rule_activation_seq_by_rule_id,
                    consumed_seq,
                )
                if candidate is None:
                    return False
                _, activation_seq = candidate
                if ctx is not None:
                    ctx.add_activation_candidate(condition_key, activation_seq)
                else:
                    self._last_rule_activation_consumed_by_condition[condition_key] = activation_seq
                return True

            # Verificar cooldown
            if current_rule_id and _rule_firing_history.is_in_cooldown(current_rule_id):
                LOGGER.debug("Meta-regla %s en cooldown, ignorando", current_rule_id)
                return False
            
            # Obtener parámetros
            try:
                min_firings = int(condition.get("min_firings", 1) or 1)
            except (TypeError, ValueError):
                min_firings = 1
            
            max_firings_raw = condition.get("max_firings")
            try:
                max_firings = int(max_firings_raw) if max_firings_raw not in {None, ""} else None
            except (TypeError, ValueError):
                max_firings = None
            
            try:
                window_sec = float(condition.get("window_sec", 60) or 60)
            except (TypeError, ValueError):
                window_sec = 60.0
            
            # Contar disparos
            now = time.monotonic()
            start_ts = now - window_sec
            min_interval_sec = max(0.0, float(condition.get("debounce_ms", 0) or 0) / 1000.0)
            if len(target_ids) == 1:
                count = _rule_firing_history.count_between(
                    target_ids[0],
                    start_ts,
                    now,
                    min_interval_sec=min_interval_sec,
                    start_exclusive=False,
                )
            else:
                if min_interval_sec <= 0:
                    count = _rule_firing_history.get_firing_count_multi(target_ids, window_sec)
                else:
                    count = sum(
                        _rule_firing_history.count_between(
                            rid,
                            start_ts,
                            now,
                            min_interval_sec=min_interval_sec,
                            start_exclusive=False,
                        )
                        for rid in target_ids
                    )
            
            # Evaluar condición
            if count < min_firings:
                LOGGER.debug(
                    "Meta-regla: regla(s) %s tiene %d disparos (min=%d) en %.1fs -> False",
                    target_ids, count, min_firings, window_sec
                )
                return False
            
            if max_firings is not None and count > max_firings:
                LOGGER.debug(
                    "Meta-regla: regla(s) %s tiene %d disparos (max=%d) en %.1fs -> False",
                    target_ids, count, max_firings, window_sec
                )
                return False
            
            LOGGER.info(
                "Meta-regla: regla(s) %s tiene %d disparos (min=%d, max=%s) en %.1fs -> True",
                target_ids, count, min_firings, max_firings, window_sec
            )
            return True

        def _matches_temporal_condition(
            self,
            condition: dict[str, object],
            node: dict[str, object],
            rule: Rule,
            ctx: _TemporalEvalContext | None = None,
        ) -> bool:
            kind = str(condition.get("kind") or "").strip().lower()
            if kind != CONDITION_KIND_RULE:
                return False

            temporal = condition.get("temporal") if isinstance(condition.get("temporal"), dict) else {}
            if not temporal or not bool(temporal.get("enabled")):
                return False

            target_ids_raw = condition.get("rule_id") or condition.get("target_rule_id")
            if isinstance(target_ids_raw, list):
                target_ids = [str(rid) for rid in target_ids_raw if rid]
                target_rule_id = target_ids[0] if target_ids else ""
            else:
                target_rule_id = str(target_ids_raw or "").strip()
            if not target_rule_id:
                return False

            mode = str(temporal.get("mode", "any")).strip().lower() or "any"
            if mode not in {"any", "none", "count_gte", "sustained"}:
                mode = "any"

            anchor_rule_id = str(temporal.get("anchor_rule_id", "")).strip()
            if mode != "sustained" and not anchor_rule_id:
                return False

            until_rule_id = str(temporal.get("until_rule_id", "")).strip()

            try:
                window_sec = float(temporal.get("window_sec", 0) or 0)
            except (TypeError, ValueError):
                window_sec = 0.0
            if window_sec < 0:
                window_sec = 0.0

            try:
                count_needed = int(temporal.get("count", 1) or 1)
            except (TypeError, ValueError):
                count_needed = 1
            count_needed = max(1, count_needed)

            try:
                min_interval_sec = float(temporal.get("min_interval_sec", 0) or 0)
            except (TypeError, ValueError):
                min_interval_sec = 0.0
            if min_interval_sec < 0:
                min_interval_sec = 0.0

            one_shot = True if "one_shot" not in temporal else bool(temporal.get("one_shot"))

            if mode == "sustained":
                try:
                    sustain_sec = float(temporal.get("sustain_sec", 0) or 0)
                except (TypeError, ValueError):
                    sustain_sec = 0.0
                if sustain_sec <= 0:
                    sustain_sec = 1.0
                return self._rule_state_history.is_sustained(target_rule_id, sustain_sec)

            t_anchor = _rule_firing_history.get_last_firing_ts(anchor_rule_id)
            if t_anchor is None:
                return False

            now = time.monotonic()
            window_closed = False
            if until_rule_id:
                first_after = _rule_firing_history.get_first_firing_after(until_rule_id, t_anchor)
                if first_after is not None:
                    t_end = first_after
                    window_closed = True
                else:
                    t_end = now
            else:
                if window_sec <= 0:
                    return False
                t_end = min(now, t_anchor + window_sec)
                window_closed = now >= t_anchor + window_sec

            if t_end < t_anchor:
                return False

            if mode == "any":
                matched = _rule_firing_history.has_fired_between(
                    target_rule_id,
                    t_anchor,
                    t_end,
                    start_exclusive=True,
                )
            elif mode == "none":
                if not window_closed:
                    return False
                matched = not _rule_firing_history.has_fired_between(
                    target_rule_id,
                    t_anchor,
                    t_end,
                    start_exclusive=True,
                )
            elif mode == "count_gte":
                count_val = _rule_firing_history.count_between(
                    target_rule_id,
                    t_anchor,
                    t_end,
                    min_interval_sec=min_interval_sec,
                    start_exclusive=True,
                )
                matched = count_val >= count_needed
            else:
                matched = False

            if not matched:
                return False

            if one_shot and mode != "sustained":
                rule_id = str(getattr(rule, "rule_id", "") or "")
                node_id = str(node.get("node_id", "") or "")
                key = (rule_id, node_id, anchor_rule_id, target_rule_id, mode)
                if self._last_anchor_consumed.get(key) == t_anchor:
                    return False
                if ctx is not None:
                    ctx.add_temporal_candidate(key, t_anchor)
            return True

        def _actions_to_effects(self, actions: Iterable[dict[str, object]]) -> RuleEffects:
            effects = RuleEffects()
            for action in actions:
                if not isinstance(action, dict):
                    continue
                kind = action.get("kind")
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                if kind == "block_classes":
                    targets = params.get("triggers") if isinstance(params, dict) else []
                    if isinstance(targets, (list, tuple, set)) and targets:
                        duration = params.get("duration_sec") if isinstance(params, dict) else None
                        try:
                            duration_val = int(duration) if duration is not None else 0
                        except Exception:
                            duration_val = 0
                        for item in targets:
                            rule_id = ""
                            label = ""
                            if isinstance(item, dict):
                                rule_id = str(item.get("rule_id", ""))
                                label = str(item.get("label", ""))
                            else:
                                rule_id = str(item)
                            if not rule_id:
                                continue
                            _append_muted_target(effects, rule_id, duration_val, label)
                    else:
                        classes = params.get("classes") if isinstance(params, dict) else []
                        if isinstance(classes, (list, tuple, set)):
                            effects.blocked_classes.update(str(c) for c in classes if c)
                elif kind in {"mute_triggers", "block_triggers"}:
                    targets = params.get("triggers") if isinstance(params, dict) else []
                    duration = params.get("duration_sec") if isinstance(params, dict) else None
                    until_rule_id_raw = params.get("until_rule_id") if isinstance(params, dict) else None
                    until_rule_id = str(until_rule_id_raw).strip() if until_rule_id_raw else None
                    try:
                        duration_val = int(duration) if duration is not None else 0
                    except Exception:
                        duration_val = 0
                    for item in targets if isinstance(targets, (list, tuple, set)) else []:
                        rule_id = ""
                        label = ""
                        if isinstance(item, dict):
                            rule_id = str(item.get("rule_id", ""))
                            label = str(item.get("label", ""))
                        else:
                            rule_id = str(item)
                        if not rule_id:
                            continue
                        _append_muted_target(
                            effects,
                            rule_id,
                            duration_val,
                            label,
                            until_rule_id=until_rule_id,
                        )
                elif kind in {"mute_triggers", "block_triggers"}:
                    targets = params.get("triggers") if isinstance(params, dict) else []
                    duration = params.get("duration_sec") if isinstance(params, dict) else None
                    until_rule_id_raw = params.get("until_rule_id") if isinstance(params, dict) else None
                    until_rule_id = str(until_rule_id_raw).strip() if until_rule_id_raw else None
                    try:
                        duration_val = int(duration) if duration is not None else 0
                    except Exception:
                        duration_val = 0
                    for item in targets if isinstance(targets, (list, tuple, set)) else []:
                        rule_id = ""
                        label = ""
                        if isinstance(item, dict):
                            rule_id = str(item.get("rule_id", ""))
                            label = str(item.get("label", ""))
                        else:
                            rule_id = str(item)
                        if not rule_id:
                            continue
                        _append_muted_target(
                            effects,
                            rule_id,
                            duration_val,
                            label,
                            until_rule_id=until_rule_id,
                        )
                elif kind in {"mute_triggers", "block_triggers"}:
                    targets = params.get("triggers") if isinstance(params, dict) else []
                    duration = params.get("duration_sec") if isinstance(params, dict) else None
                    try:
                        duration_val = int(duration) if duration is not None else 0
                    except Exception:
                        duration_val = 0
                    for item in targets if isinstance(targets, (list, tuple, set)) else []:
                        rule_id = ""
                        label = ""
                        if isinstance(item, dict):
                            rule_id = str(item.get("rule_id", ""))
                            label = str(item.get("label", ""))
                        else:
                            rule_id = str(item)
                        if not rule_id:
                            continue
                        _append_muted_target(effects, rule_id, duration_val, label)
                elif kind == "force_manual_level":
                    level = params.get("level") if isinstance(params, dict) else None
                    if isinstance(level, str) and level:
                        effects.forced_level = level
                elif kind == "resume_level":
                    level = params.get("level") if isinstance(params, dict) else None
                    if isinstance(level, str) and level:
                        effects.resume_level = level
                elif kind == "show_message":
                    text = str(params.get("text", "")).strip()
                    if not text:
                        continue
                    color = str(params.get("color", "#ffbc00")).strip()
                    duration_sec = _coerce_message_duration_sec(params, default_sec=4.0)
                    payload = {
                        "text": text,
                        "color": color,
                        "duration_sec": duration_sec,
                        "duration_ms": _duration_ms_from_sec(duration_sec),
                    }
                    opacity = params.get("opacity")
                    if isinstance(opacity, (int, float)):
                        payload["opacity"] = max(0.0, min(1.0, float(opacity)))
                    effects.overlay_messages.append(payload)
                elif kind == "take_snapshot":
                    label = str(params.get("label", "")).strip()
                    annotate = bool(params.get("annotate", False))
                    effects.snapshot_requests.append({
                        "label": label,
                        "annotate": annotate,
                    })
                elif kind == "send_plc":
                    try:
                        payload = _coerce_plc_action_params(params)
                    except ValueError as exc:  # noqa: PERF203
                        LOGGER.warning("Acción send_plc ignorada por error de datos: %s", exc)
                        continue
                    effects.plc_orders.append(payload)
            return effects


def _merge_rule_effects(base: RuleEffects, new: RuleEffects) -> RuleEffects:
    if base is new:
        return base
    merged = RuleEffects()
    merged.blocked_classes = set(getattr(base, "blocked_classes", set()))
    merged.blocked_classes.update(getattr(new, "blocked_classes", set()))

    merged.muted_triggers = [*getattr(base, "muted_triggers", []), *getattr(new, "muted_triggers", [])]

    merged.forced_level = getattr(base, "forced_level", None) or getattr(new, "forced_level", None)
    merged.resume_level = getattr(base, "resume_level", None) or getattr(new, "resume_level", None)

    merged.overlay_messages = [*getattr(base, "overlay_messages", []), *getattr(new, "overlay_messages", [])]
    merged.snapshot_requests = [*getattr(base, "snapshot_requests", []), *getattr(new, "snapshot_requests", [])]
    merged.plc_orders = [*getattr(base, "plc_orders", []), *getattr(new, "plc_orders", [])]
    return merged


def _effects_has_payload_fallback(effects: RuleEffects | None) -> bool:
    if effects is None:
        return False
    if getattr(effects, "blocked_classes", None):
        return True
    if getattr(effects, "muted_triggers", None):
        return bool(getattr(effects, "muted_triggers", []))
    if getattr(effects, "forced_level", None) or getattr(effects, "resume_level", None):
        return True
    if getattr(effects, "overlay_messages", None):
        return bool(effects.overlay_messages)
    if getattr(effects, "snapshot_requests", None):
        return bool(effects.snapshot_requests)
    if getattr(effects, "plc_orders", None):
        return bool(effects.plc_orders)
    return False


def _normalize_condition_tree(node: object) -> dict[str, object] | None:
    if not isinstance(node, dict):
        return None
    node_type = str(node.get("type") or node.get("node_type") or "").strip().lower()
    negated = bool(node.get("negated"))

    if node_type == "group":
        operator = str(node.get("operator", "and")).strip().lower()
        if operator not in {"and", "or"}:
            operator = "and"
        raw_children = node.get("children") if isinstance(node.get("children"), list) else []
        children = [child for child in (_normalize_condition_tree(child) for child in raw_children) if child]
        if not children:
            return None
        payload = {
            "type": "group",
            "operator": operator,
            "children": children,
            "negated": negated,
        }
        _assign_node_ids(payload)
        return payload

    if node_type in {"leaf", "condition"} or node.get("condition") or node.get("kind"):
        cond_payload = node.get("condition") if isinstance(node.get("condition"), dict) else node
        normalized = _normalize_rule_condition(cond_payload)
        if not normalized:
            return None
        payload = {"type": "condition", "condition": normalized, "negated": negated}
        _assign_node_ids(payload)
        return payload

    return None


def _wrap_condition_as_tree(condition: dict[str, object]) -> dict[str, object]:
    normalized = _normalize_rule_condition(condition) or {}
    group = _make_condition_group("and")
    group["children"].append(_make_condition_leaf(normalized))
    return group


def _make_condition_group(operator: str = "and", *, negated: bool = False) -> dict[str, object]:
    payload = {
        "type": "group",
        "operator": operator if operator in {"and", "or"} else "and",
        "negated": bool(negated),
        "children": [],
    }
    _assign_node_ids(payload)
    return payload


def _make_condition_leaf(condition: dict[str, object], *, negated: bool = False) -> dict[str, object]:
    payload = {
        "type": "condition",
        "condition": copy.deepcopy(condition),
        "negated": bool(negated),
    }
    _assign_node_ids(payload)
    return payload


def _extract_primary_condition(tree: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(tree, dict):
        return None
    if tree.get("type") == "condition" and isinstance(tree.get("condition"), dict):
        return copy.deepcopy(tree["condition"])
    if tree.get("type") == "group":
        children = tree.get("children") if isinstance(tree.get("children"), list) else []
        for child in children:
            result = _extract_primary_condition(child)
            if result:
                return result
    return None


def _assign_node_ids(node: dict[str, object]) -> None:
    if "node_id" not in node:
        node["node_id"] = uuid.uuid4().hex
    if node.get("type") == "group":
        children = node.get("children") if isinstance(node.get("children"), list) else []
        for child in children:
            if isinstance(child, dict):
                _assign_node_ids(child)


def _clone_condition_tree(tree: dict[str, object] | None) -> dict[str, object] | None:
    if tree is None:
        return None
    cloned = copy.deepcopy(tree)
    _assign_node_ids(cloned)
    return cloned


def _coerce_rule_reference_catalog(
    rule_ref_catalog: RuleReferenceCatalog | None,
) -> RuleReferenceCatalog | None:
    return rule_ref_catalog if isinstance(rule_ref_catalog, RuleReferenceCatalog) else None


def _resolve_rule_target_label(
    rule_id: object,
    rule_ref_catalog: RuleReferenceCatalog | None = None,
    *,
    missing_prefix: str = "Regla eliminada",
) -> str:
    return get_rule_reference_label(
        rule_id,
        _coerce_rule_reference_catalog(rule_ref_catalog),
        missing_prefix=missing_prefix,
    )


def _resolve_condition_rule_target_label(
    condition: Mapping[str, object] | dict[str, object] | None,
    rule_ref_catalog: RuleReferenceCatalog | None = None,
    *,
    prefer_alias: bool = True,
    missing_prefix: str = "Regla eliminada",
) -> str:
    return get_condition_rule_label(
        condition,
        _coerce_rule_reference_catalog(rule_ref_catalog),
        prefer_alias=prefer_alias,
        missing_prefix=missing_prefix,
    )



class _Tooltip:
    """Clase auxiliar para mostrar tooltips con retardo al hacer hover."""
    def __init__(self, widget: tk.Widget, text: str, delay_ms: int = 1500) -> None:
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self.tip_window: tk.Toplevel | None = None
        self.id: str | None = None
        
        self.widget.bind("<Enter>", self._on_enter, add="+")
        self.widget.bind("<Leave>", self._on_leave, add="+")
        self.widget.bind("<ButtonPress>", self._on_leave, add="+")

    def _on_enter(self, event: tk.Event | None = None) -> None:
        self._unschedule()
        self.id = self.widget.after(self.delay_ms, self.show_tip)

    def _on_leave(self, event: tk.Event | None = None) -> None:
        self._unschedule()
        self.hide_tip()

    def _unschedule(self) -> None:
        if self.id:
            self.widget.after_cancel(self.id)
            self.id = None

    def show_tip(self, event: tk.Event | None = None) -> None:
        if self.tip_window or not self.text:
            return
        
        # Crear ventana sin bordes
        self.tip_window = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        
        # Posicionamiento absoluto relativo al widget
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + 20
        tw.wm_geometry(f"+{x}+{y}")
        
        # Estilo premium: fondo amarillento suave, borde fino
        label = tk.Label(
            tw, text=self.text, justify=tk.LEFT,
            background="#FFFFE1", foreground="#333333",
            relief=tk.SOLID, borderwidth=1,
            font=("Segoe UI", 9), padx=8, pady=6,
            wraplength=300 # Evitar tooltips excesivamente anchos
        )
        label.pack()
        
        # Elevar la ventana para asegurar que sea visible
        tw.lift()
        tw.attributes("-topmost", True)

    def hide_tip(self, event: tk.Event | None = None) -> None:
        tw = self.tip_window
        self.tip_window = None
        if tw:
            tw.destroy()


def _describe_condition_human(
    condition: dict[str, object],
    rule_ref_catalog: RuleReferenceCatalog | None = None,
) -> str:
    kind = str(condition.get("kind") or CONDITION_KIND_VISION)
    if kind == CONDITION_KIND_PLC_BIT:
        plc_mode = str(condition.get("plc_mode", "bit")).strip().lower()
        label = condition.get("label") or condition.get("preset_id") or "PLC"
        if plc_mode == "numeric":
            address = condition.get("address", "?")
            operator = condition.get("operator", "=")
            v1 = condition.get("value1", "0")
            if operator == "between":
                v2 = condition.get("value2", "0")
                return f"PLC {label} {address} entre {v1} y {v2}"
            return f"PLC {label} {address} {operator} {v1}"
        
        expected = condition.get("expected_value")
        if expected is None:
            expected = condition.get("expected", 1)
        area = condition.get("area", "?")
        byte = condition.get("byte_index", "?")
        bit = condition.get("bit_index", "?")
        val_desc = "1" if expected in {1, "1", True} else "0"
        return f"PLC {label} {area}{byte}.{bit}={val_desc}"

    if kind == CONDITION_KIND_RULE:
        label = _resolve_condition_rule_target_label(condition, rule_ref_catalog, prefer_alias=True)
        if bool(condition.get("activation_only")):
            return f"Regla '{label}' se activó"
        temporal = condition.get("temporal") if isinstance(condition.get("temporal"), dict) else None
        if temporal and bool(temporal.get("enabled")):
            anchor_id = str(temporal.get("anchor_rule_id", "")).strip()
            anchor_label = _resolve_rule_target_label(anchor_id, rule_ref_catalog) if anchor_id else "?"
            target_label = _resolve_condition_rule_target_label(condition, rule_ref_catalog, prefer_alias=True)
            until_rule_id = str(temporal.get("until_rule_id", "")).strip()
            until_label = _resolve_rule_target_label(until_rule_id, rule_ref_catalog) if until_rule_id else ""
            window_sec = temporal.get("window_sec")
            mode = str(temporal.get("mode", "any")).strip().lower() or "any"

            window_text = ""
            if until_label:
                window_text = f"HASTA {until_label}"
            elif isinstance(window_sec, (int, float)) and window_sec:
                window_text = f"DURANTE {int(window_sec)}s"

            base = f"DESDE {anchor_label}"
            if mode == "none":
                text = f"{base} {window_text} NO {target_label}"
            elif mode == "count_gte":
                count = temporal.get("count", 1)
                text = f"{base} {window_text} CONTAR {target_label} >= {count}"
            elif mode == "sustained":
                sustain_sec = temporal.get("sustain_sec", 0)
                text = f"{base} {window_text} SE MANTIENE {target_label} {int(sustain_sec)}s"
            else:
                text = f"{base} {window_text} APARECE {target_label}"
            return " ".join(text.split())

        min_f = condition.get("min_firings", 1)
        max_f = condition.get("max_firings")
        win = condition.get("window_sec", 60)
        
        count_str = f">={min_f}"
        if max_f:
            count_str += f"-{max_f}"
            
        return f"Regla '{label}' {count_str}veces/{win}s"
    
    class_name = condition.get("class_name") or condition.get("class") or "Clase"
    
    # Preparar texto de sector
    sector_text = ""
    sector = condition.get("sector")
    sector_mode = str(condition.get("sector_mode", "aggregate")).lower()
    if sector is not None:
        if isinstance(sector, list):
            sector_text = f" | S:{','.join(str(s) for s in sector)}"
        else:
            sector_text = f" | S:{sector}"
    elif sector_mode == "any":
        sector_text = " | S:todos"
    if sector_mode == "any":
        sector_text += " | por-sector"
    
    # Modo simple: solo detectar presencia
    if bool(condition.get("detection_only")):
        return f"Visión {class_name} (presencia){sector_text}"
    
    min_count = condition.get("min_count", 1)
    max_count = condition.get("max_count")
    parts = [f"Visión {class_name}"]
    if min_count:
        parts.append(f"≥{min_count}")
    if isinstance(max_count, (int, float)):
        parts.append(f"≤{int(max_count)}")
    window = condition.get("window_sec")
    if window:
        parts.append(f"{window}s")
    return " ".join(parts) + sector_text


def _format_condition_payload_list_text(
    conditions: Sequence[dict[str, object]],
    rule_ref_catalog: RuleReferenceCatalog | None = None,
) -> str:
    parts = [
        _describe_condition_human(condition, rule_ref_catalog)
        for condition in conditions
        if isinstance(condition, dict)
    ]
    return "; ".join(part for part in parts if part)


def _condition_tree_to_text(
    node: dict[str, object] | None,
    rule_ref_catalog: RuleReferenceCatalog | None = None,
) -> str:
    if not node:
        return "Sin condiciones"
    none_of_conditions = none_of_condition_payloads(node)
    if none_of_conditions:
        return f"NINGUNA de: {_format_condition_payload_list_text(none_of_conditions, rule_ref_catalog)}"
    node_type = node.get("type")
    negated = bool(node.get("negated"))
    if node_type == "condition":
        text = _describe_condition_human(node.get("condition", {}), rule_ref_catalog)
        return f"NO ({text})" if negated else text
    if node_type == "group":
        operator = node.get("operator", "and")
        glue = " Y " if operator == "and" else " O "
        children = [
            _condition_tree_to_text(child, rule_ref_catalog)
            for child in node.get("children", [])
            if isinstance(child, dict)
        ]
        if not children:
            return "(vacío)"
        text = glue.join(children)
        text = f"({text})"
        if negated:
            text = f"NO {text}"
        return text
    return "(desconocido)"


if _EXTERNAL_RULE_ENGINE:
    _ExternalRuleEngineBase = RuleEngine

    class RuleEngine(_ExternalRuleEngineBase):  # type: ignore[misc]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._muted_rule_ids: set[str] = set()

        def set_muted_rules(self, rule_ids: Iterable[str]) -> None:
            self._muted_rule_ids = {str(rid) for rid in rule_ids if rid}

        def process(self, snapshot: SnapshotState | None) -> RuleEvaluation:  # type: ignore[override]
            try:
                rules_attr = getattr(self, "_rules", None)
                matches_fn = getattr(self, "_matches", None)
                actions_to_effects = getattr(self, "_actions_to_effects", None)
                if rules_attr is None or not callable(matches_fn) or not callable(actions_to_effects):
                    return super().process(snapshot)
                effects_has_payload = getattr(self, "_effects_has_payload", None)
                if not callable(effects_has_payload):
                    effects_has_payload = _effects_has_payload_fallback

                matched_no_effect: list = []
                aggregated_effects = RuleEffects()
                matched_rules: list = []
                current_priority: int | None = None

                for rule in sorted(
                    (r for r in rules_attr if getattr(r, "enabled", True)),
                    key=lambda r: getattr(r, "priority", 0),
                    reverse=True,
                ):
                    LOGGER.debug(
                        "Evaluando regla %s (%s) prioridad=%s",
                        getattr(rule, "rule_id", "?"),
                        getattr(rule, "name", ""),
                        getattr(rule, "priority", ""),
                    )
                    if str(getattr(rule, "rule_id", "")) in getattr(self, "_muted_rule_ids", set()):
                        LOGGER.debug(
                            "Regla %s ignorada por deshabilitacion temporal",
                            getattr(rule, "rule_id", "?"),
                        )
                        continue
                    if not matches_fn(rule, snapshot):
                        LOGGER.debug("Regla %s no coincide con el snapshot", getattr(rule, "rule_id", "?"))
                        continue
                    try:
                        effects = actions_to_effects(rule.actions)
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.debug(
                            "Acciones de la regla %s no se pudieron evaluar (%s)",
                            getattr(rule, "rule_id", "?"),
                            exc,
                        )
                        continue

                    if not effects_has_payload(effects):
                        LOGGER.debug(
                            "Regla %s coincide pero no produce efectos (acciones vacías o sin resultado)",
                            getattr(rule, "rule_id", "?"),
                        )
                        matched_no_effect.append(rule)
                        continue

                    rule_priority = getattr(rule, "priority", 0)
                    if current_priority is None:
                        current_priority = rule_priority
                    if rule_priority != current_priority:
                        LOGGER.debug(
                            "Regla %s ignorada por prioridad menor (%s < %s)",
                            getattr(rule, "rule_id", "?"),
                            rule_priority,
                            current_priority,
                        )
                        break

                    blocked_len = len(getattr(effects, "blocked_classes", []) or [])
                    overlay_len = len(getattr(effects, "overlay_messages", []) or [])
                    snapshot_len = len(getattr(effects, "snapshot_requests", []) or [])
                    plc_len = len(getattr(effects, "plc_orders", []) or [])
                    LOGGER.info(
                        "Regla %s activada con efectos: bloqueos=%s, forzado=%s, resume=%s, mensajes=%s, snapshots=%s, plc=%s",
                        getattr(rule, "rule_id", "?"),
                        blocked_len,
                        getattr(effects, "forced_level", None),
                        getattr(effects, "resume_level", None),
                        overlay_len,
                        snapshot_len,
                        plc_len,
                    )
                    aggregated_effects = _merge_rule_effects(aggregated_effects, effects)
                    matched_rules.append(rule)

                if matched_rules:
                    return RuleEvaluation(effects=aggregated_effects, matches=matched_rules)

                if matched_no_effect:
                    LOGGER.debug(
                        "Reglas coincidentes sin efecto: %s",
                        [getattr(rule, "rule_id", "?") for rule in matched_no_effect],
                    )
                    return RuleEvaluation(effects=RuleEffects(), matches=matched_no_effect)

                LOGGER.debug("Ninguna regla coincidió con el snapshot actual")
                return RuleEvaluation(effects=RuleEffects(), matches=[])
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("RuleEngine externo: se delega en implementación original (%s)", exc)
                return super().process(snapshot)

        def _matches(self, rule: Rule, snapshot: SnapshotState | None) -> bool:
            tree = getattr(rule, "condition_tree", None)
            if tree:
                return self._matches_condition_tree(tree, snapshot, rule)
            condition = rule.condition if isinstance(rule.condition, dict) else {}
            return self._matches_single_condition(condition, snapshot, rule)

        def _matches_single_condition(
            self,
            condition: dict[str, object],
            snapshot: SnapshotState | None,
            rule: Rule | None,
        ) -> bool:
            kind = str(condition.get("kind") or CONDITION_KIND_VISION).strip().lower()
            if kind == CONDITION_KIND_PLC_BIT:
                return self._matches_plc_bit(condition, rule)
            return self._matches_vision(condition, snapshot, rule)

        def _matches_condition_tree(
            self,
            node: dict[str, object],
            snapshot: SnapshotState | None,
            rule: Rule | None,
        ) -> bool:
            none_of_conditions = none_of_condition_payloads(node)
            if none_of_conditions:
                return not any(self._matches_single_condition(condition, snapshot, rule) for condition in none_of_conditions)
            result = self._evaluate_tree_node(node, snapshot, rule)
            negated = bool(node.get("negated"))
            return (not result) if negated else result

        def _evaluate_tree_node(
            self,
            node: dict[str, object],
            snapshot: SnapshotState | None,
            rule: Rule | None,
        ) -> bool:
            node_type = str(node.get("type", "")).strip().lower()
            if node_type == "group":
                operator = str(node.get("operator", "and")).strip().lower()
                children = [child for child in node.get("children", []) if isinstance(child, dict)]
                if not children:
                    return False
                results = [self._matches_condition_tree(child, snapshot, rule) for child in children]
                return all(results) if operator == "and" else any(results)
            if node_type in {"leaf", "condition"}:
                condition = node.get("condition") if isinstance(node.get("condition"), dict) else {}
                return self._matches_single_condition(condition, snapshot, rule)
            # Fallback: si el nodo parece una condición plana
            if node.get("kind"):
                return self._matches_single_condition(node, snapshot, rule)
            return False

        def _log_vision_debug(self, info: dict[str, object]) -> None:
            if LOGGER.isEnabledFor(logging.DEBUG):
                match_status = "OK" if str(info.get("reason", "")).lower() == "ok" else "FAIL"
                message = (
                    "Visión %s | rule=%s class=%s window=%ss count=%s (min=%s max=%s) "
                    "area=%s (min=%s max=%s unit=%s src=%s avail=%s) conf=%s (min=%s) reason=%s"
                )
                LOGGER.debug(
                    message,
                    match_status,
                    info.get("rule_id") or "?",
                    info.get("class_name") or "?",
                    info.get("window_sec"),
                    info.get("actual_count"),
                    info.get("min_count"),
                    info.get("max_count"),
                    info.get("metric"),
                    info.get("min_area"),
                    info.get("max_area"),
                    info.get("area_unit"),
                    info.get("metric_source"),
                    info.get("metric_available"),
                    info.get("conf_avg"),
                    info.get("min_conf"),
                    info.get("reason"),
                )
                extra_parts: list[str] = []
                for key in ("stats_area_avg", "stats_area_max", "stats_area_avg_cm2", "stats_area_max_cm2"):
                    value = info.get(key)
                    if value is not None:
                        extra_parts.append(f"{key}={value}")
                if extra_parts:
                    LOGGER.debug("Visión extra -> %s", ", ".join(extra_parts))
            callback = self._vision_diag_callback
            if callback is not None:
                try:
                    callback(info.copy())
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("Callback diagnóstico de visión falló: %s", exc)

        def _matches_vision(
            self,
            condition: dict[str, object],
            snapshot: SnapshotState | None,
            rule: Rule | None = None,
        ) -> bool:
            rule_id = getattr(rule, "rule_id", None)
            info: dict[str, object] = {
                "rule_id": rule_id,
                "class_name": condition.get("class_name"),
                "condition": condition,
            }

            if snapshot is None:
                info["reason"] = "snapshot_none"
                self._log_vision_debug(info)
                return False

            if snapshot is None:
                return False
            class_name = str(condition.get("class_name", "")).strip()
            if not class_name:
                info["reason"] = "class_empty"
                self._log_vision_debug(info)
                return False
            window_sec_raw = condition.get("window_sec", WINDOW_SHORT_SEC)
            try:
                window_sec = int(window_sec_raw or WINDOW_SHORT_SEC)
            except (TypeError, ValueError):
                window_sec = int(WINDOW_SHORT_SEC)
            window_key = WINDOW_SHORT_SEC if window_sec <= WINDOW_SHORT_SEC else WINDOW_LONG_SEC
            window = "short" if window_key == WINDOW_SHORT_SEC else "long"
            info.update({
                "window_sec": window_sec,
                "window": window,
            })

            # Parsear filtro de sector opcional (int, list[int], o None)
            sector_filter_raw = condition.get("sector")
            if sector_filter_raw is None:
                sector_filter = None
            elif isinstance(sector_filter_raw, list):
                sector_filter = [int(s) for s in sector_filter_raw if s is not None]
            else:
                try:
                    sector_filter = int(sector_filter_raw)
                except (TypeError, ValueError):
                    sector_filter = None
            info["sector"] = sector_filter

            # Modo de evaluación de sectores (aggregate vs any)
            sector_mode = str(condition.get("sector_mode", "aggregate")).lower()
            if sector_mode == "any":
                # Determinar lista de sectores a evaluar
                if sector_filter is not None:
                    sectors_to_check = sector_filter if isinstance(sector_filter, list) else [sector_filter]
                else:
                    # "Todos los sectores" con "por sector": usar sectores disponibles del snapshot
                    sectors_data = snapshot.sectors_short if window == "short" else snapshot.sectors_long
                    sectors_to_check = sorted(sectors_data.keys()) if sectors_data else []
                
                if sectors_to_check:
                    # Evaluar cada sector independientemente (OR)
                    for single_sector in sectors_to_check:
                        # Crear condición modificada para un solo sector
                        single_condition = dict(condition)
                        single_condition["sector"] = single_sector
                        single_condition["sector_mode"] = "aggregate"  # Evitar recursión
                        if self._matches_vision(single_condition, snapshot, rule):
                            info["reason"] = f"ok_any_sector_{single_sector}"
                            self._log_vision_debug(info)
                            return True
                    info["reason"] = "no_sector_matched_any"
                    self._log_vision_debug(info)
                    return False

            # Usar estadísticas por sector si se especifica filtro
            if sector_filter is not None:
                stats_raw = snapshot.get_sector_class_stats(sector_filter, class_name, window)
            else:
                stats_raw = snapshot.get_class_stats(class_name, window)
            stats = stats_raw if isinstance(stats_raw, dict) else None
            stats_count = int(stats.get("count", 0) or 0) if stats else 0
            stats_area_avg = _ensure_float(stats.get("area_avg")) if stats else None
            stats_area_max = _ensure_float(stats.get("area_max")) if stats else None
            stats_area_avg_cm2 = _ensure_float(stats.get("area_avg_cm2")) if stats else None
            stats_area_max_cm2 = _ensure_float(stats.get("area_max_cm2")) if stats else None
            stats_conf_raw = stats.get("conf_avg") if stats else None
            stats_conf_avg = _ensure_float(stats_conf_raw) if stats else None
            info.update(
                {
                    "stats_count": stats_count,
                    "stats_area_avg": stats_area_avg,
                    "stats_area_max": stats_area_max,
                    "stats_area_avg_cm2": stats_area_avg_cm2,
                    "stats_area_max_cm2": stats_area_max_cm2,
                    "conf_avg": stats_conf_avg,
                    "conf_raw": stats_conf_raw,
                }
            )

            min_count_raw = condition.get("min_count", 1)
            try:
                count_required = int(min_count_raw or 0)
            except (TypeError, ValueError):
                count_required = 0 if min_count_raw in {0, "0"} else 1
            if count_required < 0:
                count_required = 0
            info["min_count"] = count_required

            max_count_raw = condition.get("max_count")
            try:
                max_allowed = int(max_count_raw) if max_count_raw not in {None, ""} else None
            except (TypeError, ValueError):
                max_allowed = None
            if isinstance(max_allowed, int) and max_allowed < 0:
                max_allowed = None
            info["max_count"] = max_allowed

            actual_count = stats_count if stats is not None else snapshot.get_count(class_name, window)
            info["actual_count"] = actual_count

            # Modo simple: solo detectar presencia (ignorar el resto de filtros)
            detection_only = bool(condition.get("detection_only"))
            info["detection_only"] = detection_only
            if detection_only:
                if actual_count >= 1:
                    info["reason"] = "ok_detection_only"
                    self._log_vision_debug(info)
                    return True
                else:
                    info["reason"] = "not_detected"
                    self._log_vision_debug(info)
                    return False

            if count_required > 0 and actual_count < count_required:
                info["reason"] = "count_below_min"
                self._log_vision_debug(info)
                return False
            if max_allowed is not None and actual_count > max_allowed:
                info["reason"] = "count_above_max"
                self._log_vision_debug(info)
                return False
            if count_required == 0:
                if max_allowed == 0:
                    if actual_count != 0:
                        info["reason"] = "count_not_zero"
                        self._log_vision_debug(info)
                        return False
                elif max_allowed is None and actual_count != 0:
                    info["reason"] = "count_positive_when_zero_expected"
                    self._log_vision_debug(info)
                    return False
            area_unit = str(condition.get("area_unit", AREA_UNIT_PX)).strip().lower() or AREA_UNIT_PX
            min_area = _ensure_float(condition.get("min_area"))
            max_area = _ensure_float(condition.get("max_area"))
            metric = None
            metric_available = True
            metric_source = "area_avg_cm2" if area_unit == AREA_UNIT_CM else "area_avg_px"
            if area_unit == AREA_UNIT_CM:
                metric = _extract_area_cm(snapshot, class_name, window)
                if metric is None:
                    metric_available = False
            else:
                metric = _extract_area_px(snapshot, class_name, window)
                if metric is None:
                    metric_available = False
            info.update({
                "area_unit": area_unit,
                "metric": metric,
                "metric_available": metric_available,
                "min_area": min_area,
                "max_area": max_area,
                "metric_source": metric_source,
            })
            if metric_available:
                if min_area is not None and metric < min_area:
                    info["reason"] = "area_below_min"
                    self._log_vision_debug(info)
                    return False
                if max_area is not None and metric > max_area:
                    info["reason"] = "area_above_max"
                    self._log_vision_debug(info)
                    return False
            elif area_unit == AREA_UNIT_CM and (min_area is not None or max_area is not None):
                temp_info = info.copy()
                temp_info["reason"] = "area_metric_unavailable"
                self._log_vision_debug(temp_info)
            min_conf = _ensure_float(condition.get("min_conf"))
            if min_conf is None:
                min_conf = 0.0
            info["min_conf"] = min_conf
            if min_conf > 0:
                if stats is None:
                    info["reason"] = "stats_missing"
                    self._log_vision_debug(info)
                    return False
                conf_avg = info.get("conf_avg")
                if conf_avg is None:
                    reason = "conf_invalid" if info.get("conf_raw") is not None else "conf_missing"
                    info["reason"] = reason
                    self._log_vision_debug(info)
                    return False
                if float(conf_avg) < float(min_conf):
                    info["reason"] = "conf_below_min"
                    self._log_vision_debug(info)
                    return False
            info["reason"] = "ok"
            self._log_vision_debug(info)
            return True

        def _matches_plc_bit(self, condition: dict[str, object], rule: Rule | None = None) -> bool:
            if self._plc_condition_provider is None:
                LOGGER.debug("Condición PLC ignorada (proveedor no configurado): %s", condition)
                return False
            payload = copy.deepcopy(condition) if isinstance(condition, dict) else {}
            try:
                result = bool(self._plc_condition_provider(payload))
                LOGGER.debug(
                    "Condición PLC evaluada: rule=%s payload=%s resultado=%s",
                    getattr(rule, "rule_id", None),
                    payload,
                    result,
                )
                return result
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Condición PLC ignorada por error: %s", exc)
                return False

        def _actions_to_effects(self, actions: Iterable[dict[str, object]]) -> RuleEffects:
            effects = RuleEffects()
            for action in actions:
                if not isinstance(action, dict):
                    continue
                kind = action.get("kind")
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                if kind == "block_classes":
                    classes = params.get("classes") if isinstance(params, dict) else []
                    if isinstance(classes, (list, tuple, set)):
                        effects.blocked_classes.update(str(c) for c in classes if c)
                        LOGGER.debug("Acción block_classes aplicada: %s", effects.blocked_classes)
                elif kind == "force_manual_level":
                    level = params.get("level") if isinstance(params, dict) else None
                    if isinstance(level, str) and level:
                        effects.forced_level = level
                        LOGGER.debug("Acción force_manual_level aplicada: %s", level)
                elif kind == "resume_level":
                    level = params.get("level") if isinstance(params, dict) else None
                    if isinstance(level, str) and level:
                        effects.resume_level = level
                        LOGGER.debug("Acción resume_level aplicada: %s", level)
                elif kind == "show_message":
                    text = str(params.get("text", "")).strip()
                    if not text:
                        continue
                    color = str(params.get("color", "#ffbc00")).strip()
                    duration_sec = _coerce_message_duration_sec(params, default_sec=4.0)
                    payload = {
                        "text": text,
                        "color": color,
                        "duration_sec": duration_sec,
                        "duration_ms": _duration_ms_from_sec(duration_sec),
                    }
                    opacity = params.get("opacity")
                    if isinstance(opacity, (int, float)):
                        payload["opacity"] = max(0.0, min(1.0, float(opacity)))
                    effects.overlay_messages.append(payload)
                    LOGGER.debug("Acción show_message preparada: %s", payload)
                elif kind == "take_snapshot":
                    label = str(params.get("label", "")).strip()
                    annotate = bool(params.get("annotate", False))
                    enabled = _ensure_bool(params.get("enabled", True), default=True)
                    require_trigger = _ensure_bool(params.get("require_trigger", True), default=True)
                    cooldown_raw = _ensure_float(params.get("cooldown_sec"))
                    cooldown_sec = max(0.0, float(cooldown_raw)) if cooldown_raw is not None else 0.0
                    effects.snapshot_requests.append({
                        "label": label,
                        "annotate": annotate,
                        "enabled": enabled,
                        "require_trigger": require_trigger,
                        "cooldown_sec": cooldown_sec,
                    })
                    LOGGER.debug("Acción take_snapshot preparada: label=%s annotate=%s enabled=%s require_trigger=%s cooldown_sec=%s", label, annotate, enabled, require_trigger, cooldown_sec)
                elif kind == "send_plc":
                    try:
                        payload = _coerce_plc_action_params(params)
                    except ValueError as exc:
                        LOGGER.warning("Acción send_plc ignorada por error de datos: %s", exc)
                        continue
                    effects.plc_orders.append(payload)
                    LOGGER.debug("Acción send_plc preparada: %s", payload)
                else:
                    LOGGER.debug("Acción desconocida/ignorada: %s", action)
                    continue
            return effects

        def _matches_plc_bit(self, condition: dict[str, object], rule: Rule | None = None) -> bool:
            if self._plc_condition_provider is None:
                LOGGER.debug("Condición PLC ignorada (proveedor no configurado): %s", condition)
                return False
            payload = copy.deepcopy(condition) if isinstance(condition, dict) else {}
            try:
                result = bool(self._plc_condition_provider(payload))
                LOGGER.debug(
                    "Condición PLC evaluada: rule=%s payload=%s resultado=%s",
                    getattr(rule, "rule_id", None),
                    payload,
                    result,
                )
                return result
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Condición PLC ignorada por error: %s", exc)
                return False

        def _actions_to_effects(self, actions: Iterable[dict[str, object]]) -> RuleEffects:
            effects = RuleEffects()
            for action in actions:
                if not isinstance(action, dict):
                    continue
                kind = action.get("kind")
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                if kind == "block_classes":
                    classes = params.get("classes") if isinstance(params, dict) else []
                    if isinstance(classes, (list, tuple, set)):
                        effects.blocked_classes.update(str(c) for c in classes if c)
                        LOGGER.debug("Acción block_classes aplicada: %s", effects.blocked_classes)
                elif kind == "force_manual_level":
                    level = params.get("level") if isinstance(params, dict) else None
                    if isinstance(level, str) and level:
                        effects.forced_level = level
                        LOGGER.debug("Acción force_manual_level aplicada: %s", level)
                elif kind == "resume_level":
                    level = params.get("level") if isinstance(params, dict) else None
                    if isinstance(level, str) and level:
                        effects.resume_level = level
                        LOGGER.debug("Acción resume_level aplicada: %s", level)
                elif kind == "show_message":
                    text = str(params.get("text", "")).strip()
                    if not text:
                        continue
                    color = str(params.get("color", "#ffbc00")).strip()
                    duration_sec = _coerce_message_duration_sec(params, default_sec=4.0)
                    payload = {
                        "text": text,
                        "color": color,
                        "duration_sec": duration_sec,
                        "duration_ms": _duration_ms_from_sec(duration_sec),
                    }
                    opacity = params.get("opacity")
                    if isinstance(opacity, (int, float)):
                        payload["opacity"] = max(0.0, min(1.0, float(opacity)))
                    effects.overlay_messages.append(payload)
                    LOGGER.debug("Acción show_message preparada: %s", payload)
                elif kind == "take_snapshot":
                    label = str(params.get("label", "")).strip()
                    annotate = bool(params.get("annotate", False))
                    enabled = _ensure_bool(params.get("enabled", True), default=True)
                    require_trigger = _ensure_bool(params.get("require_trigger", True), default=True)
                    cooldown_raw = _ensure_float(params.get("cooldown_sec"))
                    cooldown_sec = max(0.0, float(cooldown_raw)) if cooldown_raw is not None else 0.0
                    effects.snapshot_requests.append({
                        "label": label,
                        "annotate": annotate,
                        "enabled": enabled,
                        "require_trigger": require_trigger,
                        "cooldown_sec": cooldown_sec,
                    })
                    LOGGER.debug("Acción take_snapshot preparada: label=%s annotate=%s enabled=%s require_trigger=%s cooldown_sec=%s", label, annotate, enabled, require_trigger, cooldown_sec)
                elif kind == "send_plc":
                    try:
                        payload = _coerce_plc_action_params(params)
                    except ValueError as exc:
                        LOGGER.warning("Acción send_plc ignorada por error de datos: %s", exc)
                        continue
                    effects.plc_orders.append(payload)
                    LOGGER.debug("Acción send_plc preparada: %s", payload)
                else:
                    LOGGER.debug("Acción desconocida/ignorada: %s", action)
                    continue
            return effects

        @staticmethod
        def _effects_has_payload(effects: RuleEffects) -> bool:
            return any(
                [
                    bool(effects.blocked_classes),
                    effects.forced_level is not None,
                    effects.resume_level is not None,
                    bool(effects.overlay_messages),
                    bool(effects.snapshot_requests),
                    bool(effects.plc_orders),
                ]
            )


def _summarize_snapshot(snapshot: SnapshotState | None) -> dict[str, object]:
    if snapshot is None:
        return {"snapshot": None}
    head_short = _head_dict(snapshot.classes_short)
    head_long = _head_dict(snapshot.classes_long)
    return {
        "timestamp": snapshot.timestamp_utc,
        "seconds_since_last_major": snapshot.seconds_since_last_major,
        "last_major_class": snapshot.last_major_class,
        "short_total_classes": len(snapshot.classes_short),
        "long_total_classes": len(snapshot.classes_long),
        "short_sample": head_short,
        "long_sample": head_long,
    }


def _head_dict(source: Mapping[str, Mapping[str, object]] | None, limit: int = 5) -> dict[str, Mapping[str, object]]:
    if not isinstance(source, Mapping):
        return {}
    result: dict[str, Mapping[str, object]] = {}
    for idx, (key, value) in enumerate(source.items()):
        if idx >= max(0, limit):
            break
        if isinstance(value, Mapping):
            result[key] = dict(value)
    return result


def _parse_sectors_dict(raw: Any) -> dict[int, dict[str, dict]]:
    """Convierte el payload de sectores a dict tipado: sector_id -> {class_name -> stats}."""
    if not isinstance(raw, dict):
        return {}
    result: dict[int, dict[str, dict]] = {}
    for sector_key, class_data in raw.items():
        try:
            sector_id = int(sector_key)
        except (TypeError, ValueError):
            continue
        if isinstance(class_data, dict):
            result[sector_id] = {
                str(k): dict(v) if isinstance(v, dict) else {}
                for k, v in class_data.items()
            }
    return result

def _effects_to_dict(effects: RuleEffects) -> dict[str, object]:
    return {
        "blocked_classes": sorted(effects.blocked_classes),
        "muted_triggers": [
            {
                "rule_id": str(item.get("rule_id", "")),
                "duration_sec": item.get("duration_sec"),
                "label": item.get("label", ""),
                "until_rule_id": item.get("until_rule_id"),
            }
            for item in getattr(effects, "muted_triggers", []) or []
        ],
        "forced_level": effects.forced_level,
        "resume_level": effects.resume_level,
        "overlay_messages": effects.overlay_messages,
        "snapshot_requests": effects.snapshot_requests,
        "plc_orders": effects.plc_orders,
    }


def _append_muted_target(
    effects: RuleEffects,
    rule_id: str,
    duration: int,
    label: str,
    *,
    until_rule_id: str | None = None,
) -> None:
    try:
        muted_list = getattr(effects, "muted_triggers", None)
        if muted_list is None:
            muted_list = []
            setattr(effects, "muted_triggers", muted_list)
        if not isinstance(muted_list, list):
            muted_list = list(muted_list) if isinstance(muted_list, (set, tuple)) else []
            setattr(effects, "muted_triggers", muted_list)
        muted_list.append({
            "rule_id": rule_id,
            "duration_sec": duration,
            "label": label,
            "until_rule_id": until_rule_id,
        })
    except Exception:
        LOGGER.debug("No se pudo registrar trigger muteado para %s", rule_id)


def _sanitize_metadata(metadata: dict | None) -> dict[str, object]:
    if not isinstance(metadata, dict):
        return {}
    sanitized: dict[str, object] = {}
    for key, value in metadata.items():
        key_str = str(key)
        if isinstance(value, str):
            sanitized[key_str] = value.strip()
        elif isinstance(value, (list, tuple, set)):
            sanitized[key_str] = [str(item).strip() for item in value if item]
        else:
            sanitized[key_str] = value
    return sanitized


_DETECTOR_STARTED = False


def mark_detector_started() -> None:
    global _DETECTOR_STARTED
    _DETECTOR_STARTED = True


def mark_detector_stopped() -> None:
    global _DETECTOR_STARTED
    _DETECTOR_STARTED = False


def is_detector_started() -> bool:
    return _DETECTOR_STARTED


def _ensure_snapshot_path() -> Path:
    with SNAPSHOT_LOCK:
        base = SNAPSHOT_PATH
        if not base.parent.exists():
            base.parent.mkdir(parents=True, exist_ok=True)
        return base


SNAPSHOT_PATH = Path(__file__).parent.parent / "data" / "estado_linea.json"
SNAPSHOT_LOCK = threading.Lock()
SNAPSHOT_STATE: dict[str, object] = {}
CONFIG_PATH = Path(__file__).parent.parent / "config" / "sendToPLC_config.json"
RULES_PATH = Path(__file__).parent.parent / "config" / "sendToPLC_rules.json"
PLC_PRESETS_KEY = "plc_presets"
PLC_DEFAULT_PRESET_ID = "factory_default"
PLC_SEND_TIMEOUT_SEC = 3.0
PLC_VERIFY_DELAY_SEC = 0.15
AUTOMATION_ACTION_KINDS = {
    "show_message": "Mostrar mensaje en visor",
    "take_snapshot": "Captura de pantalla",
    "send_plc": "Enviar señal PLC",
}
SNAPSHOT_POLL_INTERVAL_SEC = 0.5
PLC_CONDITION_CACHE_TTL_SEC = 1.0
PLC_CONDITION_POLL_INTERVAL_SEC = 0.1
SNAPSHOT_SHORT_WINDOW_SEC = 3.0
SNAPSHOT_LONG_WINDOW_SEC = 30.0
SNAPSHOT_DEFAULT_WRITE_INTERVAL_MS = 1500
SNAPSHOT_MIN_WRITE_INTERVAL_MS = 200
SNAPSHOT_DEFAULT_CLEAN_INTERVAL_SEC = 60.0
DEFAULT_TRIGGER_CLASS = ""
DEFAULT_RESUME_DELAY_SEC = 10
MANUAL_LEVELS = ("NORMAL", "SLOW1", "SLOW2", "SLOW3")

CONDITION_KIND_VISION = "vision"
CONDITION_KIND_PLC_BIT = "plc_bit"

AREA_UNIT_PX = "px"
AREA_UNIT_CM = "cm"


ActionChoice = Literal["ignore", "freeze_level"]
ResumeMode = Literal["instant", "delayed"]


@dataclass
class SnapshotState:
    raw: dict
    timestamp_utc: Optional[str]
    seconds_since_last_major: Optional[float]
    last_major_class: Optional[str]
    classes_short: dict[str, dict]
    classes_long: dict[str, dict]
    sectors_short: dict[int, dict[str, dict]]  # sector_id -> {class_name -> stats}
    sectors_long: dict[int, dict[str, dict]]
    total_major_short: int
    defect_rate_short: float
    trend_vs_long: str

    @classmethod
    def from_payload(cls, payload: dict) -> "SnapshotState":
        meta = payload.get("meta", {})
        stability = payload.get("stability_info", {})
        window_short = payload.get("window_short", {})
        window_long = payload.get("window_long", {})
        return cls(
            raw=payload,
            timestamp_utc=str(meta.get("timestamp")) if meta.get("timestamp") else None,
            seconds_since_last_major=_ensure_float(stability.get("seconds_since_last_major")),
            last_major_class=stability.get("last_major_class"),
            classes_short=_ensure_dict(window_short.get("classes")),
            classes_long=_ensure_dict(window_long.get("classes")),
            sectors_short=_parse_sectors_dict(window_short.get("sectors")),
            sectors_long=_parse_sectors_dict(window_long.get("sectors")),
            total_major_short=int(window_short.get("major_events", 0) or 0),
            defect_rate_short=float(window_short.get("defect_rate", 0.0) or 0.0),
            trend_vs_long=str(window_short.get("trend_vs_long", "stable")),
        )

    def has_class_in_short(self, class_name: str) -> bool:
        if not class_name:
            return False
        class_stats = self.classes_short.get(class_name)
        if not isinstance(class_stats, dict):
            return False
        count = class_stats.get("count")
        return bool(count and count > 0)

    def get_class_stats(self, class_name: str, window: str = "short") -> Optional[dict]:
        if not class_name:
            return None
        window_key = window.lower()
        if window_key == "long":
            return self.classes_long.get(class_name)
        return self.classes_short.get(class_name)

    def get_count(self, class_name: str, window: str = "short") -> int:
        stats = self.get_class_stats(class_name, window)
        if not isinstance(stats, dict):
            return 0
        try:
            return int(stats.get("count", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def get_sector_class_stats(
        self,
        sector: int | list[int] | None,
        class_name: str,
        window: str = "short",
    ) -> Optional[dict]:
        """Obtiene estadisticas de una clase filtrada por sector(es)."""
        if sector is None:
            return self.get_class_stats(class_name, window)

        sectors_data = self.sectors_short if window.lower() == "short" else self.sectors_long

        # Normalizar sector a lista
        sector_list = sector if isinstance(sector, list) else [sector]

        # Agregar estadisticas de los sectores especificados
        total_count = 0
        area_sum = 0.0
        area_weight = 0
        conf_sum = 0.0
        conf_weight = 0
        area_cm2_sum = 0.0
        area_cm2_count = 0
        area_cm2_max: float | None = None

        for s in sector_list:
            sector_stats = sectors_data.get(s, {})
            class_stats = sector_stats.get(class_name, {})
            count = int(class_stats.get("count", 0) or 0)
            total_count += count
            if count <= 0:
                continue
            area_avg = _ensure_float(class_stats.get("area_avg"))
            conf_avg = _ensure_float(class_stats.get("conf_avg"))
            if area_avg is not None:
                area_sum += area_avg * count
                area_weight += count
            if conf_avg is not None:
                conf_sum += conf_avg * count
                conf_weight += count
            area_cm2_avg = _ensure_float(class_stats.get("area_avg_cm2"))
            if area_cm2_avg is not None:
                area_cm2_sum += area_cm2_avg * count
                area_cm2_count += count
            area_cm2_max_val = _ensure_float(class_stats.get("area_max_cm2"))
            if area_cm2_max_val is not None:
                area_cm2_max = area_cm2_max_val if area_cm2_max is None else max(area_cm2_max, area_cm2_max_val)

        # Devolver stats con count=0 en vez de None para evitar fallback a global
        if total_count == 0:
            return {
                "count": 0,
                "area_avg": None,
                "conf_avg": None,
                "area_avg_cm2": None,
                "area_max_cm2": None,
            }

        return {
            "count": total_count,
            "area_avg": (area_sum / area_weight) if area_weight > 0 else None,
            "conf_avg": (conf_sum / conf_weight) if conf_weight > 0 else None,
            "area_avg_cm2": (area_cm2_sum / area_cm2_count) if area_cm2_count > 0 else None,
            "area_max_cm2": area_cm2_max,
        }



@dataclass
class OperatorOverrides:
    trigger_class: str = DEFAULT_TRIGGER_CLASS
    block_enabled: bool = False
    action_choice: ActionChoice = "ignore"
    resume_mode: ResumeMode = "instant"
    resume_delay_sec: int = DEFAULT_RESUME_DELAY_SEC
    manual_enabled: bool = False
    manual_level: str = MANUAL_LEVELS[0]


DEFAULT_PROFILE_ID = "default"


def _overrides_to_dict(overrides: OperatorOverrides) -> dict[str, object]:
    return {
        "trigger_class": overrides.trigger_class,
        "block_enabled": overrides.block_enabled,
        "action_choice": overrides.action_choice,
        "resume_mode": overrides.resume_mode,
        "resume_delay_sec": overrides.resume_delay_sec,
        "manual_enabled": overrides.manual_enabled,
        "manual_level": overrides.manual_level,
    }


def _overrides_from_dict(payload: dict | None) -> OperatorOverrides:
    payload = payload or {}
    return OperatorOverrides(
        trigger_class=str(payload.get("trigger_class", DEFAULT_TRIGGER_CLASS)).strip(),
        block_enabled=bool(payload.get("block_enabled", False)),
        action_choice=_cast_action(str(payload.get("action_choice", "ignore"))),
        resume_mode=_cast_resume(str(payload.get("resume_mode", "instant"))),
        resume_delay_sec=max(1, int(payload.get("resume_delay_sec", DEFAULT_RESUME_DELAY_SEC) or 0)),
        manual_enabled=bool(payload.get("manual_enabled", False)),
        manual_level=str(payload.get("manual_level", MANUAL_LEVELS[0]))
        if str(payload.get("manual_level", MANUAL_LEVELS[0])) in MANUAL_LEVELS
        else MANUAL_LEVELS[0],
    )


@dataclass
class ProfileData:
    profile_id: str
    name: str
    overrides: OperatorOverrides = field(default_factory=OperatorOverrides)
    rules: list[dict[str, object]] = field(default_factory=list)
    actions: list[dict[str, object]] = field(default_factory=list)
    conditions: list[dict[str, object]] = field(default_factory=list)

    def to_payload(self, include_id: bool = False) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "overrides": _overrides_to_dict(self.overrides),
            "rules": copy.deepcopy(self.rules),
            "actions": copy.deepcopy(self.actions),
            "conditions": copy.deepcopy(self.conditions),
        }
        if include_id:
            data["profile_id"] = self.profile_id
        return data

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> "ProfileData":
        profile_id = str(payload.get("profile_id", DEFAULT_PROFILE_ID))
        name = str(payload.get("name", "Perfil")) or "Perfil"
        overrides_payload = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None
        rules_payload = payload.get("rules") if isinstance(payload.get("rules"), list) else []
        actions_payload = payload.get("actions") if isinstance(payload.get("actions"), list) else []
        conditions_payload = payload.get("conditions") if isinstance(payload.get("conditions"), list) else []
        return cls(
            profile_id=profile_id,
            name=name,
            overrides=_overrides_from_dict(overrides_payload),
            rules=copy.deepcopy(rules_payload),
            actions=copy.deepcopy(actions_payload),
            conditions=copy.deepcopy(conditions_payload),
        )


class ProfileManager:
    def __init__(self, config_path: Path | None) -> None:
        self.path = Path(config_path) if config_path else None
        self.active_profile_id: str = DEFAULT_PROFILE_ID
        self._profiles: dict[str, ProfileData] = {}
        self._plc_presets: dict[str, PLCPreset] = {}
        self._dirty = False
        self._load()

    # ------------------------------------------------------------------
    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            self._profiles[DEFAULT_PROFILE_ID] = self._build_default_profile()
            self.active_profile_id = DEFAULT_PROFILE_ID
            self._dirty = True
            return

        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("No se pudo cargar configuración de perfiles: %s", exc)
            self._profiles[DEFAULT_PROFILE_ID] = self._build_default_profile()
            self._plc_presets = {PLC_DEFAULT_PRESET_ID: self._build_default_preset()}
            self.active_profile_id = DEFAULT_PROFILE_ID
            self._dirty = True
            return

        # Compatibilidad con formato antiguo (flat overrides)
        if not isinstance(data, dict) or "profiles" not in data:
            overrides = _overrides_from_dict(data if isinstance(data, dict) else {})
            self._profiles[DEFAULT_PROFILE_ID] = ProfileData(
                profile_id=DEFAULT_PROFILE_ID,
                name="Perfil por defecto",
                overrides=overrides,
            )
            self.active_profile_id = DEFAULT_PROFILE_ID
            self._dirty = True
            return

        profiles_section = data.get("profiles")
        if isinstance(profiles_section, dict):
            for profile_id, payload in profiles_section.items():
                if not isinstance(payload, dict):
                    continue
                merged_payload = {"profile_id": profile_id, **payload}
                try:
                    profile = ProfileData.from_dict(merged_payload)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Perfil ignorado por formato inválido (%s): %s", profile_id, exc)
                    continue
                self._profiles[profile.profile_id] = profile

        self.active_profile_id = str(data.get("active_profile_id", DEFAULT_PROFILE_ID))
        if self.active_profile_id not in self._profiles and self._profiles:
            self.active_profile_id = next(iter(self._profiles.keys()))

        presets_section = data.get(PLC_PRESETS_KEY)
        if isinstance(presets_section, list):
            for item in presets_section:
                if not isinstance(item, dict):
                    continue
                try:
                    preset = PLCPreset.from_payload(item)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Preset PLC ignorado por formato inválido: %s", exc)
                    continue
                self._plc_presets[preset.preset_id] = preset

        if not self._plc_presets:
            self._plc_presets = {PLC_DEFAULT_PRESET_ID: self._build_default_preset()}

        if not self._profiles:
            self._profiles[DEFAULT_PROFILE_ID] = self._build_default_profile()
            self.active_profile_id = DEFAULT_PROFILE_ID
            self._dirty = True

    # ------------------------------------------------------------------
    def _build_default_profile(self) -> ProfileData:
        return ProfileData(profile_id=DEFAULT_PROFILE_ID, name="Perfil por defecto")

    def _build_default_preset(self) -> PLCPreset:
        return PLCPreset(
            preset_id=PLC_DEFAULT_PRESET_ID,
            name="PLC principal",
            description="Preset inicial",
            ip="",
            rack=0,
            slot=2,
            area="M",
            db_number=None,
            default_byte=0,
            default_bit=0,
        )

    # ------------------------------------------------------------------
    def save(self) -> None:
        if self.path is None:
            self._dirty = False
            return
        day = datetime.utcnow().strftime("%Y%m%d")
        backup_path = self.path.with_name(f"{self.path.stem}_{day}.bak")
        data = {
            "active_profile_id": self.active_profile_id,
            "profiles": {profile_id: profile.to_payload() for profile_id, profile in self._profiles.items()},
            PLC_PRESETS_KEY: [preset.to_payload() for preset in self._plc_presets.values()],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                try:
                    self.path.replace(backup_path)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("No se pudo crear backup de perfiles: %s", exc)
            with self.path.open("w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            self._dirty = False
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("No se pudo guardar configuración de perfiles: %s", exc)

    # ------------------------------------------------------------------
    def save_if_dirty(self) -> None:
        if self._dirty:
            self.save()

    # ------------------------------------------------------------------
    def get_active_profile(self) -> ProfileData:
        return self._profiles[self.active_profile_id]

    def get_active_overrides(self) -> dict[str, object]:
        return copy.deepcopy(self.get_active_profile().overrides)

    def update_active_overrides(self, overrides: dict[str, object]) -> bool:
        profile = self.get_active_profile()
        if profile.overrides == overrides:
            return False
        profile.overrides = copy.deepcopy(overrides)
        self._profiles[profile.profile_id] = profile
        self._dirty = True
        return True

    # ------------------------------------------------------------------
    def list_profiles_payload(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        for profile_id, profile in self._profiles.items():
            payload = profile.to_payload(include_id=True)
            payload["is_active"] = profile_id == self.active_profile_id
            items.append(payload)
        return items

    def set_active_profile(self, profile_id: str) -> ProfileData:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        self.active_profile_id = profile_id
        self._dirty = True
        return self._profiles[profile_id]

    def create_profile(self, name: str, base_profile_id: str | None = None) -> ProfileData:
        base = self._profiles.get(base_profile_id or self.active_profile_id)
        new_id = self._generate_profile_id(name)
        safe_name = name.strip() or f"Perfil {len(self._profiles) + 1}"
        profile = ProfileData(
            profile_id=new_id,
            name=safe_name,
            overrides=copy.deepcopy(base.overrides) if base else OperatorOverrides(),
            rules=copy.deepcopy(base.rules) if base else [],
            actions=copy.deepcopy(base.actions) if base else [],
            conditions=copy.deepcopy(base.conditions) if base else [],
        )
        self._profiles[new_id] = profile
        self._dirty = True
        return profile

    def delete_profile(self, profile_id: str) -> None:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        if len(self._profiles) == 1:
            raise ValueError("No se puede eliminar el único perfil disponible")
        self._profiles.pop(profile_id)
        if self.active_profile_id == profile_id:
            self.active_profile_id = next(iter(self._profiles.keys()))
        self._dirty = True

    def rename_profile(self, profile_id: str, new_name: str) -> ProfileData:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        profile = self._profiles[profile_id]
        safe_name = new_name.strip() or profile.name
        if profile.name != safe_name:
            profile.name = safe_name
            self._dirty = True
        return profile

    def replace_profile_actions(self, profile_id: str, actions: Iterable[dict[str, object]]) -> None:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        profile = self._profiles[profile_id]
        profile.actions = [copy.deepcopy(action) for action in actions if isinstance(action, dict)]
        self._dirty = True

    def replace_profile_conditions(self, profile_id: str, conditions: Iterable[dict[str, object]]) -> None:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        profile = self._profiles[profile_id]
        profile.conditions = [copy.deepcopy(item) for item in conditions if isinstance(item, dict)]
        self._dirty = True

    def replace_profile_rules(self, profile_id: str, rules: Iterable[dict[str, object]]) -> None:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        profile = self._profiles[profile_id]
        profile.rules = [copy.deepcopy(rule) for rule in rules if isinstance(rule, dict)]
        self._dirty = True

    def get_profile_rules(self, profile_id: str) -> list[dict[str, object]]:
        if profile_id not in self._profiles:
            raise KeyError(f"Perfil '{profile_id}' no encontrado")
        return [copy.deepcopy(rule) for rule in self._profiles[profile_id].rules]

    def get_active_rules(self) -> list[dict[str, object]]:
        return self.get_profile_rules(self.active_profile_id)

    # ------------------------------------------------------------------
    def _generate_profile_id(self, base_name: str) -> str:
        seed = "".join(ch for ch in base_name.lower() if ch.isalnum())
        if not seed:
            seed = "perfil"
        candidate = seed
        suffix = 1
        while candidate in self._profiles:
            suffix += 1
            candidate = f"{seed}{suffix}"
        return candidate

    # ------------------------------------------------------------------
    # Gestión de presets PLC
    # ------------------------------------------------------------------

    def list_plc_presets(self) -> list[dict[str, object]]:
        return [preset.to_payload() for preset in self._plc_presets.values()]

    def get_plc_preset(self, preset_id: str) -> PLCPreset:
        if preset_id not in self._plc_presets:
            raise KeyError(f"Preset '{preset_id}' no encontrado")
        return self._plc_presets[preset_id]

    def upsert_plc_preset(self, payload: dict[str, Any]) -> PLCPreset:
        preset = PLCPreset.from_payload(payload)
        self._plc_presets[preset.preset_id] = preset
        self._dirty = True
        return preset

    def delete_plc_preset(self, preset_id: str) -> None:
        if preset_id not in self._plc_presets:
            raise KeyError(f"Preset '{preset_id}' no encontrado")
        if preset_id == PLC_DEFAULT_PRESET_ID:
            raise ValueError("No se puede eliminar el preset por defecto")
        del self._plc_presets[preset_id]
        self._dirty = True

    def resolve_plc_action(self, payload: dict[str, object]) -> PLCAction:
        params = dict(payload)
        preset_id_raw = params.get("preset_id")
        preset_id = str(preset_id_raw).strip() if preset_id_raw else PLC_DEFAULT_PRESET_ID
        preset = self._plc_presets.get(preset_id)
        if preset is None:
            LOGGER.warning("Preset PLC '%s' no encontrado. Se usará el preset por defecto.", preset_id)
            preset = self._build_default_preset()
            preset_id = preset.preset_id

        def _override(key: str, default: object) -> object:
            value = params.get(key)
            if value in {None, ""}:
                return default
            return value

        ip = str(_override("ip", preset.ip) or "")
        area = str(_override("area", preset.area) or "M").upper()
        rack = int(_override("rack", preset.rack) or 0)
        slot = int(_override("slot", preset.slot) or 0)
        db_number_raw = _override("db_number", preset.db_number)
        db_number = None if db_number_raw in {None, ""} else int(db_number_raw)

        byte_index = params.get("byte_index", preset.default_byte)
        bit_index = params.get("bit_index", preset.default_bit)
        try:
            byte_index_int = int(byte_index)
        except (TypeError, ValueError) as exc:
            raise ValueError("byte_index inválido en acción PLC") from exc
        try:
            bit_index_int = int(bit_index)
        except (TypeError, ValueError) as exc:
            raise ValueError("bit_index inválido en acción PLC") from exc

        value_raw = params.get("value", True)
        value = bool(value_raw)
        tag = str(params.get("tag", "") or "")

        targets: list[PLCTarget] = []
        targets_payload = params.get("targets")
        if isinstance(targets_payload, list):
            for item in targets_payload:
                if not isinstance(item, dict):
                    continue
                try:
                    target_byte = int(item.get("byte_index"))
                    target_bit = int(item.get("bit_index"))
                except (TypeError, ValueError):
                    LOGGER.warning("Objetivo PLC ignorado por índices inválidos: %s", item)
                    continue
                if target_bit < 0 or target_bit > 7:
                    LOGGER.warning("Objetivo PLC ignorado por bit fuera de rango: %s", item)
                    continue
                target_value = item.get("value", value)
                try:
                    target_bool = bool(target_value) if isinstance(target_value, bool) else bool(int(target_value))
                except (TypeError, ValueError):
                    LOGGER.warning("Objetivo PLC ignorado por valor inválido: %s", item)
                    continue
                targets.append(
                    PLCTarget(
                        byte_index=target_byte,
                        bit_index=target_bit,
                        value=target_bool,
                    )
                )

        return PLCAction(
            preset_id=preset_id,
            ip=ip,
            rack=rack,
            slot=slot,
            area=area,
            db_number=db_number,
            byte_index=byte_index_int,
            bit_index=bit_index_int,
            value=value,
            tag=tag,
            targets=targets,
        )

@dataclass
class PLCOrder:
    trigger_active: bool
    block_decisions: bool
    action_choice: ActionChoice
    force_level: Optional[str]
    resume_mode: ResumeMode
    resume_delay_sec: int
    resume_eta_sec: Optional[float]
    message: str
    plc_feedback: list[str] = field(default_factory=list)
    plc_checks: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class PLCTarget:
    byte_index: int
    bit_index: int
    value: bool


@dataclass
class PLCAction:
    preset_id: str
    ip: str
    rack: int
    slot: int
    area: str
    db_number: int | None
    byte_index: int
    bit_index: int
    value: bool
    tag: str = ""
    targets: list[PLCTarget] = field(default_factory=list)


@dataclass
class PLCPreset:
    preset_id: str
    name: str
    description: str
    ip: str
    rack: int
    slot: int
    area: str = "M"
    db_number: int | None = None
    default_byte: int = 0
    default_bit: int = 0

    def to_payload(self) -> dict[str, object]:
        return {
            "preset_id": self.preset_id,
            "name": self.name,
            "description": self.description,
            "ip": self.ip,
            "rack": self.rack,
            "slot": self.slot,
            "area": self.area,
            "db_number": self.db_number,
            "default_byte": self.default_byte,
            "default_bit": self.default_bit,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "PLCPreset":
        preset_id_raw = payload.get("preset_id")
        preset_id = "" if preset_id_raw is None else str(preset_id_raw).strip()
        return cls(
            preset_id=preset_id or uuid.uuid4().hex,
            name=str(payload.get("name", "Preset")) or "Preset",
            description=str(payload.get("description", "")),
            ip=str(payload.get("ip", "")),
            rack=int(payload.get("rack", 0) or 0),
            slot=int(payload.get("slot", 0) or 0),
            area=str(payload.get("area", "M")) or "M",
            db_number=(
                int(payload.get("db_number")) if payload.get("db_number") not in {None, ""} else None
            ),
            default_byte=int(payload.get("default_byte", 0) or 0),
            default_bit=int(payload.get("default_bit", 0) or 0),
        )


def _ping_tcp_102(ip: str, timeout: float = 2.0) -> bool:
    try:
        socket.create_connection((ip, 102), timeout=timeout).close()
        return True
    except Exception:
        try:
            param = "-n" if platform.system().lower() == "windows" else "-c"
            return (
                subprocess.call([
                    "ping",
                    param,
                    "1",
                    ip,
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                == 0
            )
        except Exception:
            return False


_S7_DB_RE = re.compile(r"^DB(?P<db>\d+)\.DB(?P<dtype>[XBWD])(?P<offset>\d+)(?:\.(?P<bit>[0-7]))?$")
_S7_MEM_RE = re.compile(r"^(?P<area>[MIQ])(?P<dtype>[XBWD])(?P<offset>\d+)(?:\.(?P<bit>[0-7]))?$")


def _parse_s7_address(address: str) -> dict[str, object]:
    """Parsea direcciones S7 comunes: DBx.DBWn, MXn.b, MWn, QDn, etc."""
    if not SNAP7_AVAILABLE or Areas is None:
        raise ValueError("snap7 no disponible")

    normalized = str(address or "").strip().upper().replace(" ", "").replace(",", ".")
    if not normalized:
        raise ValueError("Dirección S7 vacía")

    match = _S7_DB_RE.fullmatch(normalized)
    if match:
        dtype = match.group("dtype")
        bit_raw = match.group("bit")
        bit_offset = int(bit_raw) if bit_raw is not None else None
        if dtype == "X" and bit_offset is None:
            raise ValueError("Dirección DBX requiere bit (ej: DB6.DBX0.0)")
        if dtype != "X" and bit_offset is not None:
            raise ValueError("Solo DBX permite sufijo de bit")
        size_bytes = 1 if dtype in {"X", "B"} else (2 if dtype == "W" else 4)
        return {
            "area": Areas.DB,
            "db_number": int(match.group("db")),
            "byte_offset": int(match.group("offset")),
            "bit_offset": bit_offset,
            "access": f"DB{dtype}",
            "size_bytes": size_bytes,
        }

    match = _S7_MEM_RE.fullmatch(normalized)
    if match:
        area_key = match.group("area")
        dtype = match.group("dtype")
        bit_raw = match.group("bit")
        bit_offset = int(bit_raw) if bit_raw is not None else None
        if dtype == "X" and bit_offset is None:
            raise ValueError(f"Dirección {area_key}X requiere bit (ej: {area_key}X10.0)")
        if dtype != "X" and bit_offset is not None:
            raise ValueError(f"Solo {area_key}X permite sufijo de bit")
        area_map = {"M": Areas.MK, "I": Areas.PE, "Q": Areas.PA}
        size_bytes = 1 if dtype in {"X", "B"} else (2 if dtype == "W" else 4)
        return {
            "area": area_map[area_key],
            "db_number": 0,
            "byte_offset": int(match.group("offset")),
            "bit_offset": bit_offset,
            "access": f"{area_key}{dtype}",
            "size_bytes": size_bytes,
        }

    raise ValueError("Formato S7 inválido. Ejemplos: DB6.DBW0, MX100.0, MW100, QD20")


class PLCClient:
    """Cliente real de PLC con soporte para snap7 y modo simulación."""

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self.logger = logger or LOGGER
        self._client: Any | None = None
        self._lock = threading.Lock()
        if SNAP7_AVAILABLE:
            try:
                self._client = snap7.client.Client()
            except Exception as exc:  # pragma: no cover - error inusual
                self.logger.warning("No se pudo inicializar snap7.Client: %s", exc)
                self._client = None

    # ------------------------------------------------------------------
    def _ensure_connected(self, ip: str, rack: int, slot: int) -> bool:
        if is_local_mode():
            return False
        if not SNAP7_AVAILABLE or self._client is None:
            # Crear cliente en caliente si se ha vaciado tras un error.
            try:
                with self._lock:
                    if self._client is None:
                        self._client = snap7.client.Client()
            except Exception as exc:
                self.logger.warning("No se pudo crear snap7.Client: %s", exc)
                return False
        with self._lock:
            try:
                if self._client.get_connected():
                    return True
            except Exception:
                # Si falla, intentamos reconectar
                self._client = None

        if not _ping_tcp_102(ip):
            self.logger.warning("PLC %s: puerto 102 no accesible", ip)
            return False

        with self._lock:
            try:
                if self._client.get_connected():
                    return True
            except Exception:
                pass
            try:
                if self._client is None:
                    self._client = snap7.client.Client()
                self._client.connect(ip, rack, slot)
                return bool(self._client.get_connected())
            except Exception as exc:  # pragma: no cover - entorno sin PLC
                self.logger.error("No se pudo conectar al PLC %s: %s", ip, exc)
                self._client = None
                return False

    def _disconnect(self) -> None:
        if not SNAP7_AVAILABLE or self._client is None:
            return
        with self._lock:
            with suppress(Exception):
                if self._client.get_connected():
                    self._client.disconnect()
            # Forzar recreación en el siguiente uso para limpiar estados rotos.
            self._client = None

    # ------------------------------------------------------------------
    def send_action(self, action: PLCAction) -> tuple[bool, str]:
        """Escribe uno o varios bits en el PLC según el área indicada."""

        if not action.ip:
            return False, "IP no definida"

        area = action.area.upper()
        if area not in {"M", "DB", "Q", "I"}:
            return False, f"Área PLC desconocida: {action.area}"

        if area == "M" and action.byte_index < 0:
            return False, "Byte inválido"

        if action.bit_index < 0 or action.bit_index > 7:
            return False, "Bit debe estar entre 0 y 7"

        if area == "DB" and action.db_number is None:
            return False, "DB no definido"

        if not SNAP7_AVAILABLE or self._client is None:
            return False, "snap7 no disponible"

        if not self._ensure_connected(action.ip, action.rack, action.slot):
            return False, "No se pudo establecer conexión con el PLC"

        primary = PLCTarget(action.byte_index, action.bit_index, bool(action.value))
        targets = [primary, *action.targets]

        try:
            with self._lock:
                for target in targets:
                    if target.bit_index < 0 or target.bit_index > 7:
                        raise ValueError(f"Bit fuera de rango: {target.bit_index}")
                    if area == "M":
                        raw = self._client.read_area(Areas.MK, 0, target.byte_index, 1)
                        snap7_util.set_bool(raw, 0, target.bit_index, target.value)
                        self._client.write_area(Areas.MK, 0, target.byte_index, raw)
                    elif area == "DB":
                        raw = self._client.read_area(Areas.DB, action.db_number, target.byte_index, 1)
                        snap7_util.set_bool(raw, 0, target.bit_index, target.value)
                        self._client.write_area(Areas.DB, action.db_number, target.byte_index, raw)
                    elif area == "Q":
                        raw = self._client.read_area(Areas.PE, 0, target.byte_index, 1)
                        snap7_util.set_bool(raw, 0, target.bit_index, target.value)
                        self._client.write_area(Areas.PE, 0, target.byte_index, raw)
                    else:  # área I
                        raw = self._client.read_area(Areas.PA, 0, target.byte_index, 1)
                        snap7_util.set_bool(raw, 0, target.bit_index, target.value)
                        self._client.write_area(Areas.PA, 0, target.byte_index, raw)
        except ValueError as exc:
            return False, str(exc)
        except Exception as exc:  # pragma: no cover - errores snap7
            self.logger.error("Fallo al escribir en PLC (%s): %s", action.area, exc)
            self._disconnect()
            return False, f"Error PLC: {exc}"

        label = ", ".join(
            f"{area}{target.byte_index}.{target.bit_index}={int(target.value)}"
            for target in targets
        )
        return True, f"OK {label}"

    def read_bit(self, action: PLCAction, target: PLCTarget) -> tuple[bool, str]:
        if not SNAP7_AVAILABLE or self._client is None:
            return False, "snap7 no disponible"
        if not self._ensure_connected(action.ip, action.rack, action.slot):
            return False, "sin conexión"
        area = action.area.upper()
        if area == "DB" and action.db_number is None:
            return False, "DB no definido"
        try:
            with self._lock:
                if area == "M":
                    raw = self._client.read_area(Areas.MK, 0, target.byte_index, 1)
                elif area == "DB":
                    raw = self._client.read_area(Areas.DB, action.db_number, target.byte_index, 1)
                elif area == "Q":
                    raw = self._client.read_area(Areas.PE, 0, target.byte_index, 1)
                else:
                    raw = self._client.read_area(Areas.PA, 0, target.byte_index, 1)
                value = snap7_util.get_bool(raw, 0, target.bit_index)
                return True, str(int(value))
        except Exception as exc:  # pragma: no cover
            self._disconnect()
            return False, str(exc)

    def read_s7_value(self, ip: str, rack: int, slot: int, s7_address: str, data_type: str) -> object:
        if not SNAP7_AVAILABLE or self._client is None:
            return None
        if not self._ensure_connected(ip, rack, slot):
            return None
        
        try:
            info = _parse_s7_address(s7_address)
            area = info["area"]
            db_number = info["db_number"]
            offset = info["byte_offset"]
            
            # Determine size based on requested type vs inferred type
            d_type = data_type.upper().strip()
            size = 2
            if d_type == "BYTE":
                size = 1
            elif d_type in ("WORD", "INT"):
                size = 2
            elif d_type in ("DWORD", "DINT", "REAL"):
                size = 4
            
            with self._lock:
                if area == Areas.DB:
                    if db_number is None:
                         return None
                    raw = self._client.read_area(Areas.DB, db_number, offset, size)
                elif area == Areas.MK:
                    raw = self._client.read_area(Areas.MK, 0, offset, size)
                elif area == Areas.PE:
                    raw = self._client.read_area(Areas.PE, 0, offset, size)
                elif area == Areas.PA:
                    raw = self._client.read_area(Areas.PA, 0, offset, size)
                else:
                    return None

            if d_type == "BYTE":
                return snap7_util.get_byte(raw, 0)
            elif d_type == "WORD":
                return snap7_util.get_word(raw, 0)
            elif d_type == "DWORD":
                return snap7_util.get_dword(raw, 0)
            elif d_type == "INT":
                return snap7_util.get_int(raw, 0)
            elif d_type == "DINT":
                return snap7_util.get_dint(raw, 0)
            elif d_type == "REAL":
                return snap7_util.get_real(raw, 0)
            
            return None
        except Exception as exc:
            LOGGER.debug("Error leyendo S7 %s desde %s: %s", s7_address, ip, exc)
            self._disconnect()
            return None

    def emit(self, order: PLCOrder) -> None:
        """Compatibilidad con versiones anteriores: registra la orden recibida."""

        self.logger.info(
            "Orden PLC -> bloque=%s action=%s force=%s mensaje=%s",
            order.block_decisions,
            order.action_choice,
            order.force_level,
            order.message,
        )

    def close(self) -> None:
        self._disconnect()


class MockPLCClient(PLCClient):
    def __init__(self, *, logger: logging.Logger | None = None) -> None:  # pragma: no cover - usado en tests
        super().__init__(logger=logger)

    def send_action(self, action: PLCAction) -> tuple[bool, str]:  # noqa: D401 - hereda docstring
        label = f"{action.area}{action.byte_index}.{action.bit_index}"
        self.logger.info("Simulación PLC: set %s -> %s", label, int(action.value))
        return True, f"Simulado {label} -> {int(action.value)}"


class DecisionEngine:
    """Combina snapshot + overrides para construir la orden final."""

    def __init__(self) -> None:
        self._overrides = OperatorOverrides()
        self._last_order: Optional[PLCOrder] = None
        self._block_release_time: float = 0.0
        self._last_forced_level: str = MANUAL_LEVELS[0]

    def set_overrides(self, overrides: OperatorOverrides) -> None:
        self._overrides = overrides
        if not overrides.block_enabled:
            self._block_release_time = 0.0
        if overrides.manual_enabled and overrides.manual_level:
            self._last_forced_level = overrides.manual_level

    def get_overrides(self) -> OperatorOverrides:
        return self._overrides

    def evaluate(self, snapshot: SnapshotState | None) -> PLCOrder:
        order = PLCOrder(
            trigger_active=False,
            block_decisions=False,
            action_choice="ignore",
            force_level=None,
            resume_mode="instant",
            resume_delay_sec=0,
            resume_eta_sec=None,
            message="",
        )
        self._last_order = order
        return order

    @property
    def last_order(self) -> Optional[PLCOrder]:
        return self._last_order

    def build_idle_order(self) -> PLCOrder:
        return PLCOrder(
            trigger_active=False,
            block_decisions=False,
            action_choice="ignore",
            force_level=None,
            resume_mode="instant",
            resume_delay_sec=0,
            resume_eta_sec=None,
            message="",
        )


class SnapshotWatcher(threading.Thread):
    """Hilo que monitoriza el archivo snapshot."""

    def __init__(self, path: Path, interval: float, callback: Callable[[SnapshotState | None], None]) -> None:
        super().__init__(daemon=True)
        self.path = Path(path)
        self.interval = interval
        self.callback = callback
        self._stop_event = threading.Event()
        self._last_mtime: Optional[float] = None

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:  # noqa: D401 - descripción heredada
        while not self._stop_event.is_set():
            try:
                stat = self.path.stat()
            except FileNotFoundError:
                self.callback(None)
                time.sleep(self.interval)
                continue

            if self._last_mtime is None or stat.st_mtime != self._last_mtime:
                self._last_mtime = stat.st_mtime
                snapshot: SnapshotState | None
                try:
                    with self.path.open("r", encoding="utf-8") as fh:
                        payload = json.load(fh)
                    snapshot = SnapshotState.from_payload(payload)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("No se pudo leer snapshot: %s", exc)
                    snapshot = None
                self.callback(snapshot)
            time.sleep(self.interval)


class PLCConditionPoller(threading.Thread):
    """Hilo que mantiene las lecturas de bits PLC actualizadas con caching compartido."""

    def __init__(
        self,
        plc_client: "PLCClient",
        *,
        poll_interval: float,
        ttl: float,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self._plc_client = plc_client
        self._poll_interval = max(0.05, float(poll_interval))
        self._ttl = max(0.1, float(ttl))
        self._logger = logger or LOGGER
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._pending: set[tuple] = set()
        self._cache: dict[tuple, tuple[float, bool | None]] = {}
        self._last_known: dict[tuple, tuple[float, bool | None]] = {}

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:  # noqa: D401 - descripción heredada
        while not self._stop_event.is_set():
            self._poll_once()
            self._expire()
            time.sleep(self._poll_interval)

    def request(self, action: "PLCAction") -> bool | None:
        key = self._build_key(action)
        now = time.monotonic()
        with self._lock:
            record = self._cache.get(key)
            if record is None:
                fallback = self._last_known.get(key)
                self._pending.add(key)
                if fallback is None:
                    return None
                return fallback[1]
            ts, value = record
            if now - ts > self._ttl:
                self._pending.add(key)
            return value

    def _poll_once(self) -> None:
        snapshot: list[tuple] = []
        with self._lock:
            if not self._pending:
                return
            snapshot = [key for key in self._pending]
            self._pending.clear()

        for key in snapshot:
            ip, rack, slot, area, db_number, byte_index, bit_index = key
            action = PLCAction(
                preset_id="",
                ip=ip,
                rack=rack,
                slot=slot,
                area=area,
                db_number=db_number,
                byte_index=byte_index,
                bit_index=bit_index,
                value=False,
                tag="",
                targets=(),
            )
            target = PLCTarget(byte_index, bit_index, True)
            try:
                success, raw = self._plc_client.read_bit(action, target)
            except Exception as exc:  # noqa: BLE001
                self._logger.debug("Lectura PLC (poller) falló: %s", exc)
                self._store(key, None)
                continue
            if not success:
                self._logger.debug(
                    "Lectura PLC fallida (poller %s%s.%s): %s",
                    area,
                    byte_index,
                    bit_index,
                    raw,
                )
                self._store(key, None)
                continue
            value_str = str(raw).strip().lower()
            actual = value_str in {"1", "true", "on", "yes"}
            self._store(key, actual)

    def _store(self, key: tuple, value: bool | None) -> None:
        with self._lock:
            record = (time.monotonic(), value)
            self._cache[key] = record
            self._last_known[key] = record

    def _expire(self) -> None:
        now = time.monotonic()
        with self._lock:
            expired = [key for key, (ts, _) in self._cache.items() if now - ts > self._ttl]
            for key in expired:
                self._cache.pop(key, None)
            stale_limit = max(self._ttl * 5, self._ttl)
            very_old = [key for key, (ts, _) in self._last_known.items() if now - ts > stale_limit]
            for key in very_old:
                self._last_known.pop(key, None)

    def _build_key(self, action: "PLCAction") -> tuple:
        return (
            action.ip,
            action.rack,
            action.slot,
            action.area,
            action.db_number,
            action.byte_index,
            action.bit_index,
        )


class SendToPLCService:
    _PLC_CACHE_MISS: ClassVar[object] = object()
    _ACTION_NOT_FOUND: ClassVar[object] = object()

    """Servicio en segundo plano encargado de evaluar y emitir órdenes."""

    def __init__(
        self,
        snapshot_path: Path | str | None = SNAPSHOT_PATH,
        *,
        config_path: Path | str | None = CONFIG_PATH,
        persist_snapshots: Optional[bool] = None,
        rules_path: Path | str | None = RULES_PATH,
        capture_dir: Path | str | None = None,
    ) -> None:
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None
        self.config_path = Path(config_path) if config_path else None
        self.persist_snapshots = bool(self.snapshot_path) if persist_snapshots is None else bool(persist_snapshots)
        self.rules_path = Path(rules_path) if rules_path else None
        self.capture_dir = Path(capture_dir) if capture_dir else None

        LOGGER.info(
            "Inicializando SendToPLCService (snapshot=%s, config=%s, rules=%s, capture_dir=%s)",
            self.snapshot_path,
            self.config_path,
            self.rules_path,
            self.capture_dir,
        )
        if self.snapshot_path is not None and not self.snapshot_path.exists():
            LOGGER.debug("La ruta de snapshot todavía no existe: %s", self.snapshot_path)
        if self.config_path is not None and not self.config_path.exists():
            LOGGER.debug("La configuración sendToPLC no existe, se creará: %s", self.config_path)
        if self.rules_path is not None and not self.rules_path.exists():
            LOGGER.debug("El fichero de reglas no existe, se generará si es necesario: %s", self.rules_path)

        self.plc_client = PLCClient()
        self._snapshot: SnapshotState | None = None
        self._base_metadata: dict[str, object] = {}
        self._last_metadata: dict[str, object] = {}
        self._plc_condition_cache: dict[tuple, tuple[float, bool | None]] = {}
        self._plc_condition_cache_ttl = PLC_CONDITION_CACHE_TTL_SEC
        self._plc_numeric_cache: dict[tuple, tuple[float, object]] = {}
        self._plc_condition_action_cache: dict[tuple, object] = {}
        self._plc_poller = PLCConditionPoller(
            self.plc_client,
            poll_interval=PLC_CONDITION_POLL_INTERVAL_SEC,
            ttl=PLC_CONDITION_CACHE_TTL_SEC,
        )
        self._vision_diag_recent: deque[dict[str, object]] = deque(maxlen=200)
        self._vision_diag_counters: Counter[str] = Counter()
        self._vision_diag_lock = threading.Lock()
        try:
            self.rule_engine = RuleEngine(
                rules_path=self.rules_path,
                plc_condition_provider=self._evaluate_plc_condition,
                vision_diag_callback=self._handle_vision_diag,
            )
        except TypeError:
            LOGGER.debug("RuleEngine no acepta proveedor PLC; se usará configuración por defecto")
            self.rule_engine = RuleEngine(rules_path=self.rules_path)
        self._rule_evaluation: RuleEvaluation | None = None
        self._rule_effects = RuleEffects()
        self._muted_rules: dict[str, dict[str, object]] = {}
        self._sector_rule_dependencies: dict[str, bool] = {}
        self._auto_sector_muted_rules: dict[str, dict[str, object]] = {}
        self._last_sector_guard_signature: tuple[tuple[str, str], ...] = tuple()
        self._sectorizer_runtime_state: dict[str, object] = {
            "mode": "unknown",
            "logic_enabled": None,
            "state_known": False,
            "source": "unknown",
            "reason": SECTORIZER_GUARD_REASON_UNKNOWN,
        }
        self.engine = DecisionEngine()
        self._order: PLCOrder | None = None
        self.profile_manager = ProfileManager(self.config_path)
        try:
            self._profiles_payload_cache: list[dict[str, object]] = self.profile_manager.list_profiles_payload()
        except Exception:
            self._profiles_payload_cache = []
        active_rules_payload = self.profile_manager.get_active_rules()
        if active_rules_payload:
            rules: list[Rule] = []
            for item in active_rules_payload:
                if isinstance(item, dict):
                    try:
                        rules.append(Rule.from_dict(item))
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning(
                            "Regla ignorada por formato inválido en perfil activo '%s': %s",
                            self.profile_manager.active_profile_id,
                            exc,
                        )
            if rules:
                self.rule_engine.update_rules(rules)
        else:
            existing_rules = [rule.to_dict() for rule in self.rule_engine.get_rules()]
            if existing_rules:
                self.profile_manager.replace_profile_rules(self.profile_manager.active_profile_id, existing_rules)
                self.profile_manager.save_if_dirty()
        self._rebuild_sector_rule_dependencies()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watcher = (
            SnapshotWatcher(self.snapshot_path, SNAPSHOT_POLL_INTERVAL_SEC, self._on_snapshot)
            if self.snapshot_path is not None
            else None
        )
        self._loop_thread = threading.Thread(target=self._run_loop, daemon=True)
        self._subscribers: list[Callable[[SnapshotState | None, PLCOrder], None]] = []
        self._event_queue: queue.Queue[dict[str, object]] = queue.Queue(maxsize=32)
        self._rule_check_states: dict[str, dict[str, object]] = {}
        self._snapshot_cooldowns: dict[str, float] = {}
        self._active_overlay_rule_keys: set[str] = set()
        if self.capture_dir is not None:
            try:
                self.capture_dir.mkdir(parents=True, exist_ok=True)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudo crear carpeta de capturas: %s", exc)
                self.capture_dir = None

    def start(self) -> None:
        if is_local_mode():
            return
        if self._watcher is not None and not self._watcher.is_alive():
            self._watcher.start()
        if not self._loop_thread.is_alive():
            self._stop_event.clear()
            self._loop_thread.start()
        if not self._plc_poller.is_alive():
            self._plc_poller.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._watcher is not None:
            self._watcher.stop()
            if self._watcher.is_alive():
                self._watcher.join(timeout=1.0)
        if self._loop_thread.is_alive():
            self._loop_thread.join(timeout=1.0)
        if self._plc_poller.is_alive():
            self._plc_poller.stop()
            self._plc_poller.join(timeout=1.0)
        logging.info("SendToPLCService detenido.")

    def _on_snapshot(self, snapshot: SnapshotState | None) -> None:
        with self._lock:
            self._snapshot = snapshot
        if snapshot is None:
            LOGGER.debug("Snapshot recibido: ninguno (se reprograma)")
            return
        summary = _summarize_snapshot(snapshot)
        LOGGER.debug("Snapshot recibido: %s", summary)

    # ...
    def push_snapshot(self, payload: SnapshotState | dict | None, *, persist: Optional[bool] = None) -> None:
        """Permite inyectar un snapshot directamente sin depender de archivos."""

        if payload is None:
            snapshot = None
        elif isinstance(payload, SnapshotState):
            snapshot = payload
        elif isinstance(payload, dict):
            snapshot = SnapshotState.from_payload(payload)
        else:
            raise TypeError("payload debe ser dict, SnapshotState o None")

        with self._lock:
            self._snapshot = snapshot
        summary = _summarize_snapshot(snapshot) if snapshot is not None else {"snapshot": None}
        LOGGER.debug("Procesando snapshot inyectado: %s", summary)
        evaluation = self._evaluate_rules(snapshot)
        with self._lock:
            self._rule_evaluation = evaluation
            self._rule_effects = evaluation.effects
            self._apply_muted_triggers_effects(evaluation.effects)

        persist_snapshot = self.persist_snapshots if persist is None else bool(persist)
        if persist_snapshot and self.snapshot_path is not None and snapshot is not None:
            try:
                self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
                with self.snapshot_path.open("w", encoding="utf-8") as fh:
                    json.dump(snapshot.raw, fh, ensure_ascii=False, indent=2)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudo persistir snapshot: %s", exc)

        self._notify_state()

    def _handle_vision_diag(self, payload: dict[str, object]) -> None:
        reason = str(payload.get("reason", "")).strip().lower()
        with self._vision_diag_lock:
            self._vision_diag_recent.append(payload)
            count = 0
            if reason:
                self._vision_diag_counters[reason] += 1
                count = self._vision_diag_counters[reason]
        if reason and reason not in {"", "ok"} and count in {1, 5, 20, 50}:
            LOGGER.info(
                "Diagnóstico visión: reason=%s ocurrencias=%s últimos=%s",
                reason,
                count,
                {
                    "class": payload.get("class_name"),
                    "count": payload.get("actual_count"),
                    "min_count": payload.get("min_count"),
                    "metric": payload.get("metric"),
                    "min_area": payload.get("min_area"),
                    "conf_avg": payload.get("conf_avg"),
                    "min_conf": payload.get("min_conf"),
                },
            )

    def set_overrides(self, overrides: OperatorOverrides) -> None:
        normalized = OperatorOverrides(
            trigger_class=overrides.trigger_class.strip(),
            block_enabled=overrides.block_enabled,
            action_choice=_cast_action(overrides.action_choice),
            resume_mode=_cast_resume(overrides.resume_mode),
            resume_delay_sec=max(1, int(overrides.resume_delay_sec)),
            manual_enabled=overrides.manual_enabled,
            manual_level=overrides.manual_level if overrides.manual_level in MANUAL_LEVELS else MANUAL_LEVELS[0],
        )
        with self._lock:
            self.engine.set_overrides(normalized)
            if self.profile_manager.update_active_overrides(normalized):
                self.profile_manager.save_if_dirty()

    def get_overrides(self) -> OperatorOverrides:
        with self._lock:
            return self.engine.get_overrides()

    def get_state(self) -> tuple[SnapshotState | None, PLCOrder | None]:
        with self._lock:
            return self._snapshot, self._order

    def get_pending_events(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        while True:
            try:
                items.append(self._event_queue.get_nowait())
            except queue.Empty:
                break
        return items

    def get_model_metadata(self) -> dict[str, object]:
        with self._lock:
            target = self._last_metadata or self._base_metadata
            return copy.deepcopy(target)

    def update_model_metadata(self, metadata: dict | None) -> None:
        sanitized = _sanitize_metadata(metadata)
        with self._lock:
            self._base_metadata = copy.deepcopy(sanitized)
            self._last_metadata = copy.deepcopy(sanitized)
            snapshot = self._snapshot
        # Recalcular guard de sectorizador inmediatamente para que la UI refleje
        # auto-mute sin esperar al siguiente ciclo de evaluacion.
        try:
            self._refresh_auto_sector_rule_guard(snapshot)
        except Exception:
            pass
        classes = sanitized.get("classes")
        if isinstance(classes, (list, tuple, set)):
            self.rule_engine.set_available_classes(classes)
        self._notify_state()

    @staticmethod
    def _coerce_optional_bool(value: object) -> bool | None:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on", "si", "s", "enabled"}:
                return True
            if normalized in {"false", "0", "no", "off", "disabled"}:
                return False
        return None

    @staticmethod
    def _vision_condition_depends_on_sector(condition: dict[str, object]) -> bool:
        if not isinstance(condition, dict):
            return False
        normalized = _normalize_rule_condition(condition)
        if str(normalized.get("kind", CONDITION_KIND_VISION)).strip().lower() != CONDITION_KIND_VISION:
            return False
        sector_mode = str(normalized.get("sector_mode", "aggregate")).strip().lower()
        if sector_mode == "any":
            return True
        if "sector" not in normalized:
            return False
        sector_value = normalized.get("sector")
        if sector_value is None or sector_value == "":
            return False
        if isinstance(sector_value, list):
            return len(sector_value) > 0
        return True

    def _condition_tree_depends_on_sector(self, node: dict[str, object] | None) -> bool:
        if not isinstance(node, dict):
            return False
        node_type = str(node.get("type", "")).strip().lower()
        if node_type == "group":
            children = node.get("children") if isinstance(node.get("children"), list) else []
            return any(self._condition_tree_depends_on_sector(child) for child in children if isinstance(child, dict))
        if node_type in {"condition", "leaf"}:
            cond = node.get("condition") if isinstance(node.get("condition"), dict) else {}
            return self._vision_condition_depends_on_sector(cond)
        if "kind" in node:
            return self._vision_condition_depends_on_sector(node)
        children = node.get("children") if isinstance(node.get("children"), list) else []
        return any(self._condition_tree_depends_on_sector(child) for child in children if isinstance(child, dict))

    def _rule_depends_on_sector(self, rule: Rule) -> bool:
        tree = getattr(rule, "condition_tree", None)
        if isinstance(tree, dict) and self._condition_tree_depends_on_sector(tree):
            return True
        condition = getattr(rule, "condition", None)
        if isinstance(condition, dict):
            return self._vision_condition_depends_on_sector(condition)
        return False

    def _rebuild_sector_rule_dependencies(self) -> None:
        dependencies: dict[str, bool] = {}
        try:
            rules = list(self.rule_engine.get_rules())
        except Exception:
            rules = []
        for rule in rules:
            rule_id = str(getattr(rule, "rule_id", "") or "").strip()
            if not rule_id:
                continue
            dependencies[rule_id] = bool(self._rule_depends_on_sector(rule))
        lock = getattr(self, "_lock", None)
        if lock is not None and hasattr(lock, "acquire") and hasattr(lock, "release"):
            acquired = False
            try:
                acquired = bool(lock.acquire(blocking=False))
            except TypeError:
                try:
                    acquired = bool(lock.acquire(False))
                except Exception:
                    acquired = False
            except Exception:
                acquired = False
            if acquired:
                try:
                    self._sector_rule_dependencies = dependencies
                finally:
                    try:
                        lock.release()
                    except Exception:
                        pass
            else:
                self._sector_rule_dependencies = dependencies
        else:
            self._sector_rule_dependencies = dependencies
        try:
            self._refresh_auto_sector_rule_guard(getattr(self, "_snapshot", None))
        except Exception:
            pass

    def _extract_sectorizer_state_from_payload(
        self,
        payload: dict[str, object] | None,
        *,
        source: str,
    ) -> dict[str, object]:
        state: dict[str, object] = {
            "mode": "unknown",
            "logic_enabled": None,
            "state_known": False,
            "source": source,
        }
        if not isinstance(payload, dict):
            return state

        nested = payload.get("sectorizer")
        nested_dict = nested if isinstance(nested, dict) else {}
        mode_raw = payload.get("sectorizer_mode")
        if mode_raw in {None, ""}:
            mode_raw = nested_dict.get("mode")
        mode = str(mode_raw).strip().lower() if mode_raw not in {None, ""} else "unknown"
        if mode in {"active", "visual_off", "off"}:
            state["mode"] = mode

        logic_raw = payload.get("sectorizer_logic_enabled")
        if logic_raw is None:
            logic_raw = nested_dict.get("logic_enabled")
        logic_enabled = self._coerce_optional_bool(logic_raw)

        known_raw = payload.get("sectorizer_state_known")
        if known_raw is None:
            known_raw = nested_dict.get("state_known")
        known = self._coerce_optional_bool(known_raw)

        if logic_enabled is None and mode in {"active", "visual_off", "off"}:
            logic_enabled = mode != "off"
        if known is None:
            known = logic_enabled is not None

        state["logic_enabled"] = logic_enabled
        state["state_known"] = bool(known)
        return state

    def _resolve_sectorizer_runtime_state(self, snapshot: SnapshotState | None) -> dict[str, object]:
        snapshot_payload = snapshot.raw if snapshot is not None and isinstance(snapshot.raw, dict) else None
        if isinstance(snapshot_payload, dict):
            raw_meta = snapshot_payload.get("meta")
            if isinstance(raw_meta, dict):
                snapshot_state = self._extract_sectorizer_state_from_payload(raw_meta, source="snapshot.meta")
                if bool(snapshot_state.get("state_known")):
                    return snapshot_state
            snapshot_state = self._extract_sectorizer_state_from_payload(snapshot_payload, source="snapshot")
            if bool(snapshot_state.get("state_known")):
                return snapshot_state

        lock = getattr(self, "_lock", None)
        if lock is not None and hasattr(lock, "acquire") and hasattr(lock, "release"):
            acquired = False
            try:
                acquired = bool(lock.acquire(blocking=False))
            except TypeError:
                try:
                    acquired = bool(lock.acquire(False))
                except Exception:
                    acquired = False
            except Exception:
                acquired = False
            if acquired:
                try:
                    base_metadata = copy.deepcopy(self._base_metadata) if isinstance(self._base_metadata, dict) else {}
                finally:
                    try:
                        lock.release()
                    except Exception:
                        pass
            else:
                base_metadata = self._base_metadata if isinstance(self._base_metadata, dict) else {}
        else:
            base_metadata = self._base_metadata if isinstance(self._base_metadata, dict) else {}
        metadata_state = self._extract_sectorizer_state_from_payload(
            base_metadata,
            source="metadata",
        )
        if bool(metadata_state.get("state_known")):
            return metadata_state

        return {
            "mode": "unknown",
            "logic_enabled": None,
            "state_known": False,
            "source": "unknown",
        }

    def _refresh_auto_sector_rule_guard(self, snapshot: SnapshotState | None) -> set[str]:
        state = self._resolve_sectorizer_runtime_state(snapshot)
        lock = getattr(self, "_lock", None)
        if lock is not None and hasattr(lock, "acquire") and hasattr(lock, "release"):
            acquired = False
            try:
                acquired = bool(lock.acquire(blocking=False))
            except TypeError:
                try:
                    acquired = bool(lock.acquire(False))
                except Exception:
                    acquired = False
            except Exception:
                acquired = False
            if acquired:
                try:
                    dependencies = dict(self._sector_rule_dependencies)
                finally:
                    try:
                        lock.release()
                    except Exception:
                        pass
            else:
                dependencies = dict(self._sector_rule_dependencies)
        else:
            dependencies = dict(self._sector_rule_dependencies)

        reason: str | None = None
        state_known = bool(state.get("state_known"))
        logic_enabled = state.get("logic_enabled")
        if state_known:
            if logic_enabled is False:
                reason = SECTORIZER_GUARD_REASON_OFF
            elif logic_enabled is None:
                reason = SECTORIZER_GUARD_REASON_UNKNOWN
        else:
            reason = SECTORIZER_GUARD_REASON_UNKNOWN

        auto_muted: dict[str, dict[str, object]] = {}
        if reason is not None:
            for rule_id, depends in dependencies.items():
                if depends:
                    auto_muted[rule_id] = {"reason": reason}
        signature = tuple(
            sorted(
                (rule_id, str(data.get("reason", "")))
                for rule_id, data in auto_muted.items()
            )
        )
        changed = False
        if lock is not None and hasattr(lock, "acquire") and hasattr(lock, "release"):
            acquired = False
            try:
                acquired = bool(lock.acquire(blocking=False))
            except TypeError:
                try:
                    acquired = bool(lock.acquire(False))
                except Exception:
                    acquired = False
            except Exception:
                acquired = False
            if acquired:
                try:
                    self._sectorizer_runtime_state = dict(state)
                    self._auto_sector_muted_rules = auto_muted
                    if signature != self._last_sector_guard_signature:
                        self._last_sector_guard_signature = signature
                        changed = True
                finally:
                    try:
                        lock.release()
                    except Exception:
                        pass
            else:
                self._sectorizer_runtime_state = dict(state)
                self._auto_sector_muted_rules = auto_muted
                if signature != self._last_sector_guard_signature:
                    self._last_sector_guard_signature = signature
                    changed = True
        else:
            self._sectorizer_runtime_state = dict(state)
            self._auto_sector_muted_rules = auto_muted
            if signature != self._last_sector_guard_signature:
                self._last_sector_guard_signature = signature
                changed = True

        if changed:
            if signature:
                LOGGER.warning(
                    "Guard sectorizador activo: %s reglas suspendidas (%s, source=%s)",
                    len(signature),
                    reason,
                    state.get("source", "unknown"),
                )
            else:
                LOGGER.info("Guard sectorizador inactivo: reglas sectoriales reactivadas")
        return set(auto_muted.keys())

    def _auto_sector_muted_summary(self) -> list[dict[str, object]]:
        if not self._auto_sector_muted_rules:
            return []
        rule_labels: dict[str, str] = {}
        try:
            for rule in self.rule_engine.get_rules():
                rid = str(getattr(rule, "rule_id", "") or "").strip()
                name = str(getattr(rule, "name", "") or "").strip()
                if rid and name:
                    rule_labels[rid] = name
        except Exception:
            pass

        result: list[dict[str, object]] = []
        for rule_id, data in self._auto_sector_muted_rules.items():
            reason = str(data.get("reason", SECTORIZER_GUARD_REASON_UNKNOWN))
            reason_label = (
                "AUTO: sectorizer_off"
                if reason == SECTORIZER_GUARD_REASON_OFF
                else "AUTO: sectorizer_unknown"
            )
            base_label = rule_labels.get(rule_id, rule_id)
            result.append(
                {
                    "rule_id": rule_id,
                    "label": f"{base_label} ({reason_label})",
                    "auto_reason": reason,
                    "auto": True,
                }
            )
        return result

    def _model_metadata_with_rules(self) -> dict[str, object]:
        with self._lock:
            # Optimización: Solo copiar lo necesario
            data = self._base_metadata.copy() if isinstance(self._base_metadata, dict) else {}
            # Si queremos ser muy estrictos con la inmutabilidad de los valores internos,
            # podríamos necesitar deepcopy, pero para la UI un shallow copy del dict suele bastar 
            # ya que solo leemos y el servicio reemplaza el dict entero en update_model_metadata.
            manual_muted = self._muted_rules_summary()
            auto_muted = self._auto_sector_muted_summary()
            merged: dict[str, dict[str, object]] = {}
            for item in manual_muted:
                if isinstance(item, dict):
                    rid = str(item.get("rule_id", "")).strip()
                    if rid:
                        merged[rid] = item
            for item in auto_muted:
                if isinstance(item, dict):
                    rid = str(item.get("rule_id", "")).strip()
                    if rid:
                        merged[rid] = item
            data["muted_rules"] = list(merged.values())
            data["sectorizer_guard"] = {
                "state": copy.deepcopy(self._sectorizer_runtime_state),
                "auto_muted_rules": copy.deepcopy(auto_muted),
            }
            return data

    def _broadcast_metadata(self, metadata: dict[str, object]) -> None:
        with self._lock:
            self._last_metadata = copy.deepcopy(metadata)

    def subscribe(self, callback: Callable[[SnapshotState | None, PLCOrder], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return _unsubscribe

    def _notify(self, snapshot: SnapshotState | None, order: PLCOrder) -> None:
        with self._lock:
            listeners = list(self._subscribers)
        for listener in listeners:
            try:
                listener(snapshot, copy.deepcopy(order))
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Listener SendToPLC falló: %s", exc)

    def _notify_state(self) -> None:
        with self._lock:
            snapshot = self._snapshot
            order = self._order
        detector_ready = is_detector_started()
        if detector_ready:
            evaluation: RuleEvaluation | None = None
            if order is None:
                evaluation = self._evaluate_rules(snapshot)
                self._apply_muted_triggers_effects(evaluation.effects)
                order = self.engine.evaluate(snapshot)
                trigger_active = bool(getattr(evaluation, "matches", None))
                if trigger_active:
                    order.trigger_active = True
                order = self._apply_rule_effects_to_order(order, evaluation.effects)
                self._apply_effects_side_actions(
                    evaluation.effects,
                    trigger_active=trigger_active,
                    matched_rules=evaluation.matches,
                )
                with self._lock:
                    self._order = order
                    self._rule_evaluation = evaluation
                    self._rule_effects = evaluation.effects
        else:
            order = self._manually_notify_idle()
        metadata = self._model_metadata_with_rules()
        if detector_ready and isinstance(order, PLCOrder):
            active_eval = evaluation if evaluation is not None else self._rule_evaluation
            if active_eval:
                metadata["active_rules"] = [
                    str(getattr(match, "rule_id", ""))
                    for match in active_eval.matches
                    if getattr(match, "rule_id", None)
                ]
        self._broadcast_metadata(metadata)
        self._notify(snapshot, order)

    def _drain_events(self) -> None:
        while True:
            try:
                self._event_queue.get_nowait()
            except queue.Empty:
                break

    def _enqueue_event(self, event: dict[str, object]) -> None:
        if not event:
            return
        try:
            self._event_queue.put_nowait(event)
        except queue.Full:
            try:
                self._event_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._event_queue.put_nowait(event)
            except queue.Full:
                LOGGER.debug("Cola de eventos llena, evento descartado: %s", event.get("type"))

    def _collect_overlay_messages_from_matches(
        self,
        matched_rules: Iterable[object] | None,
    ) -> tuple[set[str], list[dict[str, object]]]:
        current_keys: set[str] = set()
        new_payloads: list[dict[str, object]] = []
        profile_id = str(getattr(self.profile_manager, "active_profile_id", "") or "").strip()
        now_ts = time.time()

        for rule in matched_rules or ():
            rule_id = str(getattr(rule, "rule_id", "") or "").strip()
            rule_name = str(getattr(rule, "name", "") or "").strip()
            actions = getattr(rule, "actions", None)
            if not isinstance(actions, (list, tuple)):
                continue
            for action_index, action in enumerate(actions):
                if not isinstance(action, dict):
                    continue
                kind = str(action.get("kind", "")).strip().lower()
                if kind != "show_message":
                    continue
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                text = str(params.get("text", "")).strip()
                if not text:
                    continue
                color = str(params.get("color", "#ffbc00")).strip() or "#ffbc00"
                duration_sec = _coerce_message_duration_sec(params, default_sec=4.0)
                duration_ms = _duration_ms_from_sec(duration_sec)
                try:
                    opacity = float(params.get("opacity", 0.8) or 0.8)
                except Exception:
                    opacity = 0.8
                opacity = max(0.0, min(1.0, opacity))

                # Edge detection key: misma regla + misma acción + mismo contenido.
                key = "|".join(
                    [
                        rule_id or "-",
                        str(action_index),
                        text,
                        color,
                        str(duration_ms),
                        f"{opacity:.3f}",
                    ]
                )
                current_keys.add(key)
                if key in self._active_overlay_rule_keys:
                    continue

                payload = {
                    "event_id": uuid.uuid4().hex,
                    "text": text,
                    "color": color,
                    "opacity": opacity,
                    "duration_sec": duration_sec,
                    "duration_ms": duration_ms,  # compat wire temporal
                    "rule_id": rule_id,
                    "rule_name": rule_name,
                    "profile_id": profile_id,
                    "emitted_ts": now_ts,
                }
                new_payloads.append(payload)

        return current_keys, new_payloads

    def _apply_effects_side_actions(
        self,
        effects: RuleEffects,
        *,
        trigger_active: bool,
        matched_rules: Iterable[object] | None = None,
    ) -> None:
        timestamp = datetime.utcnow().isoformat()

        # Mensajes: solo en activación (flanco de subida por regla/acción).
        current_overlay_keys, new_overlay_payloads = self._collect_overlay_messages_from_matches(matched_rules)
        self._active_overlay_rule_keys = current_overlay_keys
        for payload in new_overlay_payloads:
            self._enqueue_event({
                "type": "overlay_message",
                "ts": timestamp,
                "payload": payload,
            })

        for request in effects.snapshot_requests:
            if not self._should_take_snapshot(request, trigger_active=trigger_active):
                continue
            file_path = self._build_capture_filepath(request.get("label"))
            if not file_path:
                continue
            payload = {
                "file_path": file_path,
                "label": request.get("label", ""),
                "annotate": bool(request.get("annotate", False)),
            }
            self._enqueue_event({
                "type": "snapshot_request",
                "ts": timestamp,
                "payload": payload,
            })
            self._register_snapshot_event(request)

    def _build_capture_filepath(self, label: object) -> str | None:
        if self.capture_dir is None:
            return None
        try:
            self.capture_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("No se pudo preparar carpeta de capturas: %s", exc)
            return None
        suffix = ""
        if isinstance(label, str):
            suffix = self._sanitize_label(label)
        stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        filename = f"{stamp}.png" if not suffix else f"{stamp}_{suffix}.png"
        return str(self.capture_dir / filename)

    @staticmethod
    def _sanitize_label(label: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", label.strip())
        cleaned = cleaned.strip("._-")
        return cleaned[:40]

    def _snapshot_key(self, request: dict[str, object]) -> str:
        label = str(request.get("label", "")) if isinstance(request.get("label"), str) else ""
        key = label.strip()
        return key or "__default__"

    def _should_take_snapshot(self, request: dict[str, object], *, trigger_active: bool) -> bool:
        if not _ensure_bool(request.get("enabled", True), default=True):
            return False
        if _ensure_bool(request.get("require_trigger", True), default=True) and not trigger_active:
            return False
        cooldown_sec = _ensure_float(request.get("cooldown_sec"))
        if cooldown_sec is None or cooldown_sec <= 0:
            return True
        key = self._snapshot_key(request)
        last = self._snapshot_cooldowns.get(key)
        now = time.monotonic()
        if last is not None and now - last < cooldown_sec:
            return False
        return True

    def _register_snapshot_event(self, request: dict[str, object]) -> None:
        cooldown_sec = _ensure_float(request.get("cooldown_sec"))
        if cooldown_sec is None or cooldown_sec <= 0:
            return
        key = self._snapshot_key(request)
        self._snapshot_cooldowns[key] = time.monotonic()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._expire_plc_condition_cache()
            self._expire_plc_numeric_cache()
            self._expire_muted_rules()
            with self._lock:
                snapshot = self._snapshot
            if is_detector_started():
                evaluation = self._evaluate_rules(snapshot)
                self._apply_muted_triggers_effects(evaluation.effects)
                trigger_active = bool(getattr(evaluation, "matches", None))
                order = self.engine.evaluate(snapshot)
                if trigger_active:
                    order.trigger_active = True
                order = self._apply_rule_effects_to_order(order, evaluation.effects)
                self._apply_effects_side_actions(
                    evaluation.effects,
                    trigger_active=trigger_active,
                    matched_rules=evaluation.matches,
                )
                with self._lock:
                    self._order = order
                    self._rule_evaluation = evaluation
                    self._rule_effects = evaluation.effects
                try:
                    self.plc_client.emit(order)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.error("Fallo al emitir orden al PLC: %s", exc)
                metadata = self._model_metadata_with_rules()
                metadata["active_rules"] = [
                    str(getattr(match, "rule_id", "")) for match in evaluation.matches if getattr(match, "rule_id", None)
                ]
                self._broadcast_metadata(metadata)
                self._notify(snapshot, order)
            else:
                idle_order = self._manually_notify_idle()
                metadata = self._model_metadata_with_rules()
                self._broadcast_metadata(metadata)
                self._notify(snapshot, idle_order)
            try:
                time.sleep(SNAPSHOT_POLL_INTERVAL_SEC)
            except Exception:
                self._notify(snapshot, order)

    def _manually_notify_idle(self) -> PLCOrder:
        idle_order = self.engine.build_idle_order()
        with self._lock:
            self._order = idle_order
            self._rule_evaluation = None
            self._rule_effects = RuleEffects()
            self._active_overlay_rule_keys.clear()
        self._drain_events()
        return idle_order

    def _evaluate_rules(self, snapshot: SnapshotState | None) -> RuleEvaluation:
        summary = _summarize_snapshot(snapshot) if snapshot is not None else {"snapshot": None}
        LOGGER.debug("Evaluando reglas con snapshot: %s", summary)
        try:
            manual_muted_ids = self._active_muted_rule_ids()
            auto_muted_ids = self._refresh_auto_sector_rule_guard(snapshot)
            effective_muted_ids = set(manual_muted_ids) | set(auto_muted_ids)
            if hasattr(self.rule_engine, "set_muted_rules"):
                try:
                    self.rule_engine.set_muted_rules(effective_muted_ids)
                except Exception:
                    pass
            evaluation = self.rule_engine.process(snapshot)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Fallo al evaluar reglas: %s", exc)
            evaluation = RuleEvaluation(effects=RuleEffects(), matches=[])
        LOGGER.debug(
            "Resultado evaluación: matches=%s efectos=%s",
            [getattr(rule, "rule_id", "?") for rule in evaluation.matches],
            _effects_to_dict(evaluation.effects),
        )
        return evaluation

    def _evaluate_plc_condition(self, condition: dict[str, object]) -> bool:
        mode = str(condition.get("plc_mode", "bit")).strip().lower()
        if mode == "numeric":
            return self._evaluate_plc_numeric(condition)

        LOGGER.debug("Evaluando condición PLC cruda: %s", condition)
        normalized = _normalize_plc_condition(condition)
        LOGGER.debug("Condición PLC normalizada: %s", normalized)
        try:
            action = self._resolve_plc_condition_action(normalized)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Condición PLC inválida: %s", exc)
            return False
        if action is None:
            return False

        cache_key = self._build_plc_cache_key(action)
        cached = self._get_cached_plc_value(cache_key)
        if cached is not self._PLC_CACHE_MISS:
            if cached is None:
                return False
            expected = bool(normalized.get("expected_value", True))
            return cached is expected

        async_value = self._plc_poller.request(action)
        if async_value is None:
            return False

        self._store_plc_cache_value(cache_key, async_value)
        expected = bool(normalized.get("expected_value", True))
        return bool(async_value) is expected

    def _evaluate_plc_numeric(self, condition: dict[str, object]) -> bool:
        # 1. Resolver conexión y parámetros de forma centralizada
        try:
            action = self._resolve_plc_condition_action(condition)
        except Exception as exc:
            LOGGER.warning("No se pudo resolver conexión para numérico: %s", exc)
            return False
            
        if action is None or not action.ip:
            return False

        address = str(condition.get("address", "")).strip()
        dtype = str(condition.get("data_type", "WORD")).strip()
        if not address:
            return False

        # 2. Consultar caché de valor crudo (para evitar múltiples lecturas S7 iguales en el mismo ciclo)
        cache_key = (action.ip, action.rack, action.slot, address, dtype)
        now = time.monotonic()
        if cache_key in self._plc_numeric_cache:
            ts, cached_val = self._plc_numeric_cache[cache_key]
            if now - ts < PLC_NUMERIC_CACHE_TTL_SEC:
                val = cached_val
            else:
                val = self.plc_client.read_s7_value(action.ip, action.rack, action.slot, address, dtype)
                self._plc_numeric_cache[cache_key] = (now, val)
        else:
            val = self.plc_client.read_s7_value(action.ip, action.rack, action.slot, address, dtype)
            self._plc_numeric_cache[cache_key] = (now, val)

        if val is None:
            return False

        # 3. Comparar
        operator = str(condition.get("operator", "=")).strip()
        val1_str = str(condition.get("value1", "0"))
        
        try:
            current_val = float(val)
            ref_val1 = float(val1_str)
        except (ValueError, TypeError):
             return False

        result = False
        if operator == "=":
            result = abs(current_val - ref_val1) < 0.000001
        elif operator == ">":
            result = current_val > ref_val1
        elif operator == "<":
            result = current_val < ref_val1
        elif operator == ">=":
            result = current_val >= ref_val1
        elif operator == "<=":
            result = current_val <= ref_val1
        elif operator == "!=":
            result = abs(current_val - ref_val1) > 0.000001
        elif operator == "between":
            val2_str = str(condition.get("value2", "0"))
            try:
                ref_val2 = float(val2_str)
                low = min(ref_val1, ref_val2)
                high = max(ref_val1, ref_val2)
                result = low <= current_val <= high
            except ValueError:
                return False
        
        LOGGER.debug("PLC Numeric: %s %s (%s) %s -> %s", address, val, dtype, operator, result)
        return result


    def _resolve_plc_condition_action(self, condition: dict[str, object]) -> PLCAction | None:
        cache_key = self._build_plc_action_cache_key(condition)
        cached_action = self._plc_condition_action_cache.get(cache_key)
        if cached_action is self._ACTION_NOT_FOUND:
            LOGGER.debug("Acción PLC cacheada como no encontrada para %s", condition)
            return None
        if isinstance(cached_action, PLCAction):
            LOGGER.debug("Acción PLC recuperada de caché: %s -> %s", condition, cached_action)
            return cached_action

        preset_id = condition.get("preset_id")
        payload: dict[str, object]
        if preset_id:
            preset = self.profile_manager.get_plc_preset(str(preset_id))
            payload = preset.to_payload() if preset is not None else {}
            LOGGER.debug("Preset PLC cargado (%s): %s", preset_id, payload)
        else:
            preset = None
            payload = {}

        def _choose(first: object, second: object, *, default: object = None) -> object:
            return first if first is not None else (second if second is not None else default)

        expected_value = condition.get("expected_value")
        if expected_value is None and "expected" in condition:
            expected_value = condition.get("expected")
        if expected_value is None and "value" in condition:
            expected_value = condition.get("value")
        if expected_value is None:
            expected_value = True

        payload.update(
            {
                "preset_id": preset_id,
                "ip": payload.get("ip") or condition.get("ip"),
                "rack": _choose(payload.get("rack"), condition.get("rack"), default=0),
                "slot": _choose(payload.get("slot"), condition.get("slot"), default=2),
                "area": payload.get("area") or condition.get("area", "M"),
                "db_number": _choose(payload.get("db_number"), condition.get("db_number")),
                "byte_index": _choose(payload.get("byte_index"), condition.get("byte_index"), default=0),
                "bit_index": _choose(payload.get("bit_index"), condition.get("bit_index"), default=0),
                "value": _choose(payload.get("value"), expected_value, default=True),
                "tag": payload.get("tag") or condition.get("label", ""),
            }
        )

        LOGGER.debug("Payload PLC para resolver condición: %s", payload)

        try:
            action = self.profile_manager.resolve_plc_action(payload)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("No se pudo resolver preset/IP para condición PLC: %s", exc)
            self._plc_condition_action_cache[cache_key] = self._ACTION_NOT_FOUND
            return None
        if not action.ip:
            LOGGER.warning(
                "Condición PLC sin IP definida (preset=%s area=%s byte=%s bit=%s)",
                payload.get("preset_id", ""),
                action.area,
                action.byte_index,
                action.bit_index,
            )
            self._plc_condition_action_cache[cache_key] = self._ACTION_NOT_FOUND
            return None

        self._plc_condition_action_cache[cache_key] = action
        return action

    def _build_plc_cache_key(self, action: PLCAction) -> tuple:
        return (
            action.ip,
            action.rack,
            action.slot,
            action.area,
            action.db_number,
            action.byte_index,
            action.bit_index,
        )

    def _build_plc_action_cache_key(self, condition: dict[str, object]) -> tuple:
        preset_id = str(condition.get("preset_id", "")).strip()
        ip = str(condition.get("ip", "")).strip()
        try:
            rack = int(condition.get("rack", 0) or 0)
        except (TypeError, ValueError):
            rack = 0
        try:
            slot = int(condition.get("slot", 2) or 0)
        except (TypeError, ValueError):
            slot = 2
        area = str(condition.get("area", "M")).strip().upper()
        try:
            db_number = int(condition.get("db_number"))
        except (TypeError, ValueError):
            db_number = None
        try:
            byte_index = int(condition.get("byte_index", 0) or 0)
        except (TypeError, ValueError):
            byte_index = 0
        try:
            bit_index = int(condition.get("bit_index", 0) or 0)
        except (TypeError, ValueError):
            bit_index = 0
        return (preset_id, ip, rack, slot, area, db_number, byte_index, bit_index)

    def _get_cached_plc_value(self, cache_key: tuple) -> bool | None | object:
        record = self._plc_condition_cache.get(cache_key)
        if record is None:
            return self._PLC_CACHE_MISS
        ts, value = record
        ttl = self._plc_condition_cache_ttl
        if ttl > 0:
            now = time.monotonic()
            if now - ts > ttl:
                self._plc_condition_cache.pop(cache_key, None)
                return self._PLC_CACHE_MISS
        return value

    def _store_plc_cache_value(self, cache_key: tuple, value: bool | None) -> None:
        self._plc_condition_cache[cache_key] = (time.monotonic(), value)

    def _expire_plc_condition_cache(self) -> None:
        if not self._plc_condition_cache:
            return
        ttl = self._plc_condition_cache_ttl
        if ttl <= 0:
            return
        now = time.monotonic()
        expired = [key for key, (ts, _) in self._plc_condition_cache.items() if now - ts > ttl]
        for key in expired:
            self._plc_condition_cache.pop(key, None)

    def _expire_plc_numeric_cache(self) -> None:
        if not self._plc_numeric_cache:
            return
        ttl = PLC_NUMERIC_CACHE_TTL_SEC
        if ttl <= 0:
            return
        now = time.monotonic()
        expired = [key for key, (ts, _) in self._plc_numeric_cache.items() if now - ts > ttl]
        for key in expired:
            self._plc_numeric_cache.pop(key, None)

    def _expire_muted_rules(self) -> None:
        if not self._muted_rules:
            return
        now = time.monotonic()
        expired: list[str] = []
        for rid, data in self._muted_rules.items():
            expires_at = float(data.get("expires_at", 0) or 0)
            until_rule_id = str(data.get("until_rule_id", "")).strip()
            started_at = float(data.get("started_at", 0) or 0)
            if expires_at > 0 and now >= expires_at:
                expired.append(rid)
                continue
            if until_rule_id:
                last_firing = _rule_firing_history.get_last_firing_ts(until_rule_id)
                if last_firing is not None and last_firing > started_at:
                    expired.append(rid)
        for rid in expired:
            self._muted_rules.pop(rid, None)

    def _active_muted_rule_ids(self) -> set[str]:
        self._expire_muted_rules()
        return set(self._muted_rules.keys())

    def _apply_muted_triggers_effects(self, effects: RuleEffects) -> None:
        muted = getattr(effects, "muted_triggers", []) or []
        if not muted:
            return
        now = time.monotonic()
        for item in muted:
            if not isinstance(item, dict):
                continue
            rule_id = str(item.get("rule_id", "")).strip()
            if not rule_id:
                continue
            duration_raw = item.get("duration_sec")
            until_rule_id_raw = item.get("until_rule_id")
            until_rule_id = str(until_rule_id_raw).strip() if until_rule_id_raw else ""
            try:
                duration = max(0, int(duration_raw)) if duration_raw is not None else 0
            except Exception:
                duration = 0
            label = str(item.get("label", "")).strip()
            expires_at = now + duration if duration > 0 else 0.0
            if until_rule_id:
                expires_at = 0.0
            self._muted_rules[rule_id] = {
                "expires_at": expires_at,
                "label": label or rule_id,
                "until_rule_id": until_rule_id or None,
                "started_at": now,
            }

    def _muted_rules_summary(self) -> list[dict[str, object]]:
        self._expire_muted_rules()
        now = time.monotonic()
        rule_labels: dict[str, str] = {}
        try:
            for r in self.rule_engine.get_rules():
                rid = str(getattr(r, "rule_id", "") or "")
                name = str(getattr(r, "name", "") or "").strip()
                if rid and name:
                    rule_labels[rid] = name
        except Exception:
            pass
        summary: list[dict[str, object]] = []
        for rule_id, data in self._muted_rules.items():
            expires_at = float(data.get("expires_at", 0) or 0)
            label = str(data.get("label", "") or rule_id)
            until_rule_id = str(data.get("until_rule_id", "") or "").strip()
            if until_rule_id:
                until_label = rule_labels.get(until_rule_id) or until_rule_id[:8]
                display_label = f"{label} (hasta {until_label})"
                summary.append({
                    "rule_id": rule_id,
                    "label": display_label,
                    "until_rule_id": until_rule_id,
                })
            else:
                remaining = max(0.0, expires_at - now) if expires_at > 0 else 0.0
                summary.append({
                    "rule_id": rule_id,
                    "label": label or rule_id,
                    "remaining_sec": remaining,
                })
        return summary

    def _apply_rule_effects_to_order(self, order: PLCOrder, effects: RuleEffects) -> PLCOrder:
        order.trigger_active = bool(order.trigger_active or effects.snapshot_requests)
        messages: list[str] = [order.message] if order.message else []
        if effects.forced_level:
            order.force_level = effects.forced_level
            order.block_decisions = True
            if effects.forced_level not in messages:
                messages.append(f"Regla -> forzar nivel {effects.forced_level}")
        if effects.blocked_classes:
            blocked = ", ".join(sorted(effects.blocked_classes))
            messages.append(f"Regla -> bloquear clases: {blocked}")
        muted = self._muted_rules_summary()
        if muted:
            muted_labels = ", ".join(item.get("label", item.get("rule_id", "")) or "" for item in muted)
            messages.append(f"Regla -> triggers deshabilitados: {muted_labels}")
        if getattr(effects, "resume_level", None):
            order.force_level = effects.resume_level
            messages.append(f"Regla -> reanudar nivel {effects.resume_level}")
        if getattr(effects, "plc_orders", None):
            for action_payload in effects.plc_orders:
                try:
                    plc_action = self.profile_manager.resolve_plc_action(action_payload)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("No se pudo resolver acción PLC: %s", exc)
                    order.plc_feedback.append(f"Resolver PLC falló: {exc}")
                    continue
                success, info = self._send_plc_action(plc_action)
                status = "OK" if success else "ERROR"
                feedback = f"PLC ({plc_action.tag or plc_action.area}): {status} - {info}"
                order.plc_feedback.append(feedback)
                if not success:
                    messages.append(f"Regla -> fallo envío PLC: {info}")
        order.message = "; ".join(filter(None, messages))
        return order

    def _send_plc_action(self, action: PLCAction) -> tuple[bool, str]:
        try:
            return self.plc_client.send_action(action)
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Excepción enviando acción PLC (%s): %s", action.area, exc)
            return False, f"Excepción: {exc}"

    def get_rules_payload(self) -> list[dict[str, object]]:
        with self._lock:
            return [copy.deepcopy(rule) for rule in self.profile_manager.get_active_rules()]

    def replace_rules_from_payload(self, items: Iterable[dict[str, object]]) -> None:
        rules_payload: list[dict[str, object]] = []
        rules: list[Rule] = []
        for item in items:
            if isinstance(item, dict):
                rules_payload.append(copy.deepcopy(item))
                try:
                    rules.append(Rule.from_dict(item))
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Regla ignorada por formato inválido: %s", exc)
        with self._lock:
            self.profile_manager.replace_profile_rules(self.profile_manager.active_profile_id, rules_payload)
            self.profile_manager.save_if_dirty()
            self._muted_rules = {}
        self.rule_engine.update_rules(rules)
        self._rebuild_sector_rule_dependencies()
        self._notify_state()

    def get_rule_evaluation(self) -> RuleEvaluation | None:
        with self._lock:
            return copy.deepcopy(self._rule_evaluation)

    # ------------------------------------------------------------------
    # Gestión de perfiles (expuesta para la UI)
    # ------------------------------------------------------------------

    def list_profiles(self) -> list[dict[str, object]]:
        lock = getattr(self, "_lock", None)
        if lock is None:
            try:
                payload = self.profile_manager.list_profiles_payload()
                self._profiles_payload_cache = copy.deepcopy(payload)
                return payload
            except Exception:
                return copy.deepcopy(getattr(self, "_profiles_payload_cache", []))

        acquired = False
        try:
            acquired = bool(lock.acquire(timeout=0.02))
        except Exception:
            acquired = False
        if not acquired:
            return copy.deepcopy(getattr(self, "_profiles_payload_cache", []))
        try:
            payload = self.profile_manager.list_profiles_payload()
            self._profiles_payload_cache = copy.deepcopy(payload)
            return payload
        finally:
            try:
                lock.release()
            except Exception:
                pass

    def get_profiles_folder(self) -> str | None:
        cfg_path = self.config_path
        if cfg_path is None:
            pm = getattr(self, "profile_manager", None)
            cfg_path = getattr(pm, "path", None)
        if cfg_path is None:
            return None
        try:
            folder = Path(cfg_path).resolve().parent
            folder.mkdir(parents=True, exist_ok=True)
            return str(folder)
        except Exception:
            return None

    def set_active_profile(self, profile_id: str) -> dict[str, object]:
        with self._lock:
            profile = self.profile_manager.set_active_profile(profile_id)
            overrides = profile.overrides
            self.engine.set_overrides(copy.deepcopy(overrides))
            rules_payload = profile.rules
            rules: list[Rule] = []
            for item in rules_payload:
                if isinstance(item, dict):
                    try:
                        rules.append(Rule.from_dict(item))
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("Regla ignorada por formato inválido en perfil '%s': %s", profile_id, exc)
            self.rule_engine.update_rules(rules)
            self._rule_evaluation = None
            self._rule_effects = RuleEffects()
            self._order = None
            self._muted_rules = {}
            self.profile_manager.save_if_dirty()
            try:
                self._profiles_payload_cache = self.profile_manager.list_profiles_payload()
            except Exception:
                pass
            payload = profile.to_payload(include_id=True)
        self._rebuild_sector_rule_dependencies()
        self._notify_state()
        return payload
    def create_profile(
        self,
        name: str,
        base_profile_id: str | None = None,
        *,
        copy_rules: bool = False,
    ) -> dict[str, object]:
        with self._lock:
            profile = self.profile_manager.create_profile(name, base_profile_id)
            if not copy_rules and profile.rules:
                profile.rules = []
                self.profile_manager.replace_profile_rules(profile.profile_id, [])
            profile_payload = profile.to_payload(include_id=True)
            self.profile_manager.save_if_dirty()
            try:
                self._profiles_payload_cache = self.profile_manager.list_profiles_payload()
            except Exception:
                pass
        return profile_payload

    def delete_profile(self, profile_id: str) -> None:
        with self._lock:
            self.profile_manager.delete_profile(profile_id)
            overrides = self.profile_manager.get_active_overrides()
            self.engine.set_overrides(copy.deepcopy(overrides))
            rules_payload = self.profile_manager.get_active_rules()
            rules: list[Rule] = []
            for item in rules_payload:
                if isinstance(item, dict):
                    try:
                        rules.append(Rule.from_dict(item))
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning(
                            "Regla ignorada por formato invalido en perfil '%s': %s",
                            self.profile_manager.active_profile_id,
                            exc,
                        )
            self.rule_engine.update_rules(rules)
            self._rule_evaluation = None
            self._rule_effects = RuleEffects()
            self._order = None
            self._muted_rules = {}
            self.profile_manager.save_if_dirty()
            try:
                self._profiles_payload_cache = self.profile_manager.list_profiles_payload()
            except Exception:
                pass
        self._rebuild_sector_rule_dependencies()
        self._notify_state()

    def rename_profile(self, profile_id: str, new_name: str) -> dict[str, object]:
        with self._lock:
            profile = self.profile_manager.rename_profile(profile_id, new_name)
            self.profile_manager.save_if_dirty()
            try:
                self._profiles_payload_cache = self.profile_manager.list_profiles_payload()
            except Exception:
                pass
            return profile.to_payload(include_id=True)

    def replace_profile_actions(self, profile_id: str, actions: Iterable[dict[str, object]]) -> None:
        with self._lock:
            self.profile_manager.replace_profile_actions(profile_id, actions)
            self.profile_manager.save_if_dirty()

    def replace_profile_conditions(self, profile_id: str, conditions: Iterable[dict[str, object]]) -> None:
        with self._lock:
            self.profile_manager.replace_profile_conditions(profile_id, conditions)
            self.profile_manager.save_if_dirty()

    # ------------------------------------------------------------------
    # Gestión de presets PLC (expuesta para la UI)
    # ------------------------------------------------------------------

    def list_plc_presets(self) -> list[dict[str, object]]:
        with self._lock:
            return self.profile_manager.list_plc_presets()

    def upsert_plc_preset(self, payload: dict[str, Any]) -> dict[str, object]:
        with self._lock:
            preset = self.profile_manager.upsert_plc_preset(payload)
            self.profile_manager.save_if_dirty()
            return preset.to_payload()

    def delete_plc_preset(self, preset_id: str) -> None:
        with self._lock:
            self.profile_manager.delete_plc_preset(preset_id)
            self.profile_manager.save_if_dirty()


if tk is not None:  # UI disponible

    from tkinter import filedialog
 
    def _handle_mousewheel_event(event: tk.Event, canvas: tk.Canvas, window: tk.Misc) -> None:
        """Helper robusto para gestionar el scroll de forma aislada por ventana."""
        try:
            if not window.winfo_exists():
                return
            if event.widget and str(event.widget.winfo_toplevel()) != str(window.winfo_toplevel()):
                return
            widget = event.widget
            if widget:
                w_class = widget.winfo_class()
                if w_class in ("Listbox", "Text", "Treeview"):
                    return
                p_id = widget.winfo_parent()
                if p_id:
                    parent = widget.nametowidget(p_id)
                    if parent.winfo_class() in ("Listbox", "Text", "Treeview") or "scrolled" in str(parent).lower():
                        return
        except Exception:
            return
        delta = int(-1 * (event.delta / 120))
        canvas.yview_scroll(delta, "units")

    class SendToPLCWindow:
        """Ventana Tkinter que permite inspeccionar y ajustar el servicio."""

        _profile_section_bg = "#e8f0ff"
        _profile_section_border = "#4b7ae5"
        _decision_section_bg = "#e6f7f0"
        _decision_section_border = "#2f9c73"
        _rules_section_bg = "#fff1e3"
        _rules_section_border = "#e08e3c"
        _active_rule_bg = "#7be181"
        _rule_state_labels: dict[str, str] = {
            "pending": "Pendiente",
            "active": "Disparando",
            "idle": "En espera",
            "muted": "Pausada",
            "disabled": "Desactivada",
        }
        _rule_state_colors: dict[str, str] = {
            "pending": "#b8860b",
            "active": "#1f7a35",
            "idle": "#1a1a1a",
            "muted": "#6c6c6c",
            "disabled": "#cc0000",
        }

        def __init__(
            self,
            master: tk.Misc,
            service: SendToPLCService,
            *,
            on_close: Callable[[], None] | None = None,
        ) -> None:
            self.service = service
            self.on_close_callback = on_close
            self.window = tk.Toplevel(master)
            self.window.title("sendToPLC - Supervisión")
            self.window.transient(master)  # Evitar icono extra en barra de tareas
            self.window.protocol("WM_DELETE_WINDOW", self._on_close)
            self.window.state("zoomed")
            self.window.minsize(1100, 760)
            self.window.resizable(True, True)
            self.window.after_idle(lambda: _enable_windows_maximize_button(self.window))
            self.window.columnconfigure(0, weight=1)
            self.window.rowconfigure(0, weight=1)

            self.decision_summary = tk.StringVar(value="Sin decisiones aún")
            self.resume_eta_text = tk.StringVar(value="")
            self.plc_feedback_text = tk.StringVar(value="")
            self.muted_status_text = tk.StringVar(value="")

            self._available_classes: tuple[str, ...] = tuple()
            self._model_info = {}
            self._updating_ui = False
            self._unsubscribe: Callable[[], None] | None = None

            self._profiles_cache: dict[str, dict[str, object]] = {}
            self._profile_ids: list[str] = []
            self._profile_selecting = False
            self._current_profile_id: Optional[str] = None
            self._rule_states: dict[str, str] = {}
            self._active_rule_ids: set[str] = set()
            self._muted_rule_ids: set[str] = set()
            self._rules_monitoring_ready = False
            self._selected_rule_id: Optional[str] = None
            self._rules_sort_col: str | None = None
            self._rules_sort_desc = False
            self._rules_by_id_cache: dict[str, dict[str, object]] = {} # Cache para búsqueda rápida O(1)
            self._rules_total_count = 0
            self._rules_paused_count = 0
            if InfoIcon is not None and init_tooltips is not None:
                try:
                    tooltips_path = get_resource_path(
                        os.path.join("..", "config", "tooltips.json"),
                        is_config=True,
                    )
                    init_tooltips(tooltips_path)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("No se pudo inicializar tooltips: %s", exc)
            self._build_ui()
            self._load_profiles()
            self._unsubscribe = self.service.subscribe(self._on_service_update)
            self._apply_model_metadata(self.service.get_model_metadata())
            self._load_rules_from_service()

        # ------------------------------------------------------------------
        def _build_ui(self) -> None:
            outer = ttk.Frame(self.window)
            outer.grid(row=0, column=0, sticky="nsew")
            outer.columnconfigure(0, weight=1)
            outer.rowconfigure(0, weight=1)

            canvas = tk.Canvas(outer, highlightthickness=0)
            canvas.grid(row=0, column=0, sticky="nsew")
            scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
            scrollbar.grid(row=0, column=1, sticky="ns")
            canvas.configure(yscrollcommand=scrollbar.set)
            canvas.configure(background=self.window.cget("background"))

            main = ttk.Frame(canvas, padding=10)
            self._main_canvas = canvas
            self._main_canvas_window = canvas.create_window((0, 0), window=main, anchor="nw")
            main.bind("<Configure>", self._on_main_frame_configure)
            canvas.bind("<Configure>", self._on_main_canvas_configure)
 
            # El scroll ahora se gestiona de forma global y robusta para evitar conflictos
            self.window.bind_all("<MouseWheel>", lambda e: _handle_mousewheel_event(e, canvas, self.window))
            self.window.bind("<Destroy>", lambda _: self.window.unbind_all("<MouseWheel>"))

            main.columnconfigure(0, weight=1)
            main.rowconfigure(0, weight=1)

            container = ttk.Frame(main)
            container.grid(row=0, column=0, sticky="nsew")
            container.columnconfigure(0, weight=1)
            container.rowconfigure(0, weight=0)
            container.rowconfigure(1, weight=0)
            container.rowconfigure(2, weight=1)

            profiles_wrapper = tk.Frame(
                container,
                background=self._profile_section_bg,
                highlightbackground=self._profile_section_border,
                highlightcolor=self._profile_section_border,
                highlightthickness=2,
                bd=0,
            )
            profiles_wrapper.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
            profiles_wrapper.columnconfigure(0, weight=1)
            tk.Label(
                profiles_wrapper,
                text="Perfiles",
                background=self._profile_section_bg,
                foreground=self._profile_section_border,
                font=("TkDefaultFont", 11, "bold"),
                anchor="w",
            ).grid(row=0, column=0, sticky="we", padx=10, pady=(8, 0))
            profiles_body = ttk.Frame(profiles_wrapper, padding=(10, 8, 10, 10))
            profiles_body.grid(row=1, column=0, sticky="nsew")
            profiles_body.columnconfigure(0, weight=1)

            self._build_profiles_ui(profiles_body)

            status_wrapper = tk.Frame(
                container,
                background=self._decision_section_bg,
                highlightbackground=self._decision_section_border,
                highlightcolor=self._decision_section_border,
                highlightthickness=2,
                bd=0,
            )
            status_wrapper.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
            status_wrapper.columnconfigure(0, weight=1)
            tk.Label(
                status_wrapper,
                text="Última decisión",
                background=self._decision_section_bg,
                foreground=self._decision_section_border,
                font=("TkDefaultFont", 11, "bold"),
                anchor="w",
            ).grid(row=0, column=0, sticky="we", padx=10, pady=(8, 0))
            status_body = ttk.Frame(status_wrapper, padding=(10, 8, 10, 10))
            status_body.grid(row=1, column=0, sticky="nsew")
            status_body.columnconfigure(1, weight=1)
            accent = tk.Frame(status_body, background=self._decision_section_border, width=4, height=1)
            accent.grid(row=0, column=0, rowspan=4, sticky="nsw", padx=(0, 10), pady=2)
            ttk.Label(status_body, textvariable=self.decision_summary, justify="left", wraplength=960).grid(
                row=0, column=1, sticky="we", pady=(2, 4)
            )
            ttk.Label(status_body, textvariable=self.resume_eta_text, foreground="#2f3f3f").grid(
                row=1, column=1, sticky="w", pady=(0, 4)
            )
            ttk.Label(
                status_body,
                textvariable=self.muted_status_text,
                foreground="#c06800",
                justify="left",
                wraplength=960,
            ).grid(row=2, column=1, sticky="we", pady=(0, 4))
            ttk.Label(
                status_body,
                textvariable=self.plc_feedback_text,
                foreground=self._decision_section_border,
                justify="left",
                wraplength=960,
            ).grid(row=3, column=1, sticky="we")

            rules_wrapper = tk.Frame(
                container,
                background=self._rules_section_bg,
                highlightbackground=self._rules_section_border,
                highlightcolor=self._rules_section_border,
                highlightthickness=2,
                bd=0,
            )
            rules_wrapper.grid(row=2, column=0, sticky="nsew")
            rules_wrapper.columnconfigure(0, weight=1)
            rules_wrapper.rowconfigure(1, weight=1)
            tk.Label(
                rules_wrapper,
                text="Reglas acción-reacción",
                background=self._rules_section_bg,
                foreground=self._rules_section_border,
                font=("TkDefaultFont", 11, "bold"),
                anchor="w",
            ).grid(row=0, column=0, sticky="we", padx=10, pady=(8, 0))
            rules_body = ttk.Frame(rules_wrapper, padding=(10, 8, 10, 10))
            rules_body.grid(row=1, column=0, sticky="nsew")
            rules_body.columnconfigure(0, weight=1)
            rules_body.rowconfigure(0, weight=1)

            self._build_rules_ui(rules_body)

        # ------------------------------------------------------------------
        def _on_main_frame_configure(self, event: object) -> None:
            if hasattr(self, "_main_canvas"):
                self._main_canvas.configure(scrollregion=self._main_canvas.bbox("all"))

        def _on_main_canvas_configure(self, event: object) -> None:
            if hasattr(self, "_main_canvas") and hasattr(self, "_main_canvas_window"):
                self._main_canvas.itemconfigure(self._main_canvas_window, width=self._main_canvas.winfo_width())

        def _on_main_canvas_enter(self, event: object) -> None:
            if hasattr(self, "_main_canvas"):
                self._main_canvas.bind_all("<MouseWheel>", self._on_main_mousewheel)

        def _on_main_canvas_leave(self, event: object) -> None:
            if hasattr(self, "_main_canvas"):
                self._main_canvas.unbind_all("<MouseWheel>")

        def _on_main_mousewheel(self, event: tk.Event) -> None:
            if not hasattr(self, "_main_canvas"):
                return

            # 1. Verificar que el evento pertenece a esta ventana (o sus hijos)
            try:
                if not self.window.winfo_exists():
                    return
                # Comprobar si el widget que disparó el evento está en nuestro toplevel
                if event.widget and str(event.widget.winfo_toplevel()) != str(self.window):
                    return
            except Exception:
                return

            # 2. Si el scroll ocurre sobre un widget con scroll propio, ignoramos
            widget = event.widget
            if widget:
                try:
                    w_class = widget.winfo_class()
                    if w_class in ("Listbox", "Text", "Treeview"):
                        return
                    # Comprobar si el padre es un contenedor de scroll (como ScrolledText)
                    p_id = widget.winfo_parent()
                    if p_id:
                        parent = widget.nametowidget(p_id)
                        if parent.winfo_class() in ("Listbox", "Text", "Treeview") or "scrolled" in str(parent).lower():
                            return
                except Exception:
                    pass

            delta = int(-1 * (event.delta / 120))
            self._main_canvas.yview_scroll(delta, "units")

        # ------------------------------------------------------------------
        def _on_service_update(self, snapshot: SnapshotState | None, order: PLCOrder) -> None:
            if not self.window.winfo_exists():
                return
            metadata = self.service.get_model_metadata()
            self.window.after(0, lambda: self._update_ui(snapshot, order, metadata))

        def _update_ui(self, snapshot: SnapshotState | None, order: PLCOrder, metadata: dict[str, object]) -> None:
            if snapshot is not None:
                self._update_class_list(tuple(sorted(snapshot.classes_short.keys())))
            self.decision_summary.set(order.message)
            if order.resume_eta_sec is not None:
                self.resume_eta_text.set(f"Reanudación automática en ~{order.resume_eta_sec:.1f}s")
            else:
                self.resume_eta_text.set("")
            muted_rules = metadata.get("muted_rules") if isinstance(metadata, dict) else None
            if isinstance(muted_rules, list) and muted_rules:
                parts: list[str] = []
                for item in muted_rules:
                    if not isinstance(item, dict):
                        continue
                    label = str(item.get("label", "") or item.get("rule_id", ""))
                    remaining = item.get("remaining_sec")
                    if remaining is not None:
                        try:
                            parts.append(f"{label} ({float(remaining):.1f}s)")
                        except Exception:
                            parts.append(str(label))
                    else:
                        parts.append(str(label))
                self.muted_status_text.set(f"Triggers deshabilitados: {', '.join(parts)}")
            else:
                self.muted_status_text.set("")
            if hasattr(order, "plc_feedback") and order.plc_feedback:
                feedback_lines = [f"  • {line}" for line in order.plc_feedback]
                self.plc_feedback_text.set("\n".join(feedback_lines))
            else:
                self.plc_feedback_text.set("")
            self._apply_model_metadata(metadata)
            self._update_rules_status()
            self._highlight_active_rule(metadata)

        def _shade_color(self, color: str, factor: float = 0.9) -> str:
            hex_color = color.lstrip("#")
            if len(hex_color) != 6:
                return color
            try:
                r = int(hex_color[0:2], 16)
                g = int(hex_color[2:4], 16)
                b = int(hex_color[4:6], 16)
            except ValueError:
                return color
            r = max(0, min(255, int(r * factor)))
            g = max(0, min(255, int(g * factor)))
            b = max(0, min(255, int(b * factor)))
            return f"#{r:02x}{g:02x}{b:02x}"

        def _create_colored_button(
            self,
            parent: tk.Misc,
            text: str,
            command: Callable[[], None],
            *,
            base_color: str,
            fg: str = "#1f1f1f",
        ) -> tk.Button:
            darker = self._shade_color(base_color, 0.85)
            btn = tk.Button(
                parent,
                text=text,
                command=command,
                bg=base_color,
                fg=fg,
                activebackground=darker,
                activeforeground=fg,
                relief="flat",
                bd=1,
                highlightbackground=base_color,
                padx=12,
                pady=4,
                cursor="hand2",
            )
            return btn

        def _build_profiles_ui(self, main: ttk.Frame) -> None:
            main.columnconfigure(0, weight=0)
            main.columnconfigure(1, weight=1)
            main.columnconfigure(2, weight=0)
            main.columnconfigure(3, weight=0)
            main.columnconfigure(4, weight=0)

            ttk.Label(main, text="Perfil activo:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
            if InfoIcon is not None:
                InfoIcon(main, "sendToPLC.profiles.active").grid(row=0, column=0, sticky="e", padx=(0, 2), pady=4)
            self.combo_profiles = ttk.Combobox(main, state="readonly", values=(), width=28)
            self.combo_profiles.grid(row=0, column=1, sticky="we", pady=4)
            self.combo_profiles.bind("<<ComboboxSelected>>", lambda *_: self._on_profile_selected())

            self.btn_manage_plc_presets = self._create_colored_button(
                main,
                "Presets PLC",
                self._on_manage_plc_presets,
                base_color="#dfe7ff",
                fg="#25306a",
            )
            self.btn_manage_plc_presets.grid(row=0, column=2, sticky="e", padx=4, pady=4)

            write_btn = self._create_colored_button(
                main,
                "Write/Read",
                self._on_open_plc_bit_writer,
                base_color="#dff6ff",
                fg="#0b4c63",
            )
            write_btn.grid(row=0, column=3, sticky="e", padx=4, pady=4)

            self._create_colored_button(
                main,
                "Carpeta JSON",
                self._on_open_profiles_folder,
                base_color="#e6ffe9",
                fg="#1d5a2f",
            ).grid(row=0, column=4, sticky="e", padx=4, pady=4)

            button_bar = ttk.Frame(main)
            button_bar.grid(row=1, column=0, columnspan=5, sticky="we", padx=0, pady=(6, 0))
            for col in range(4):
                button_bar.columnconfigure(col, weight=1)

            self._create_colored_button(
                button_bar,
                "Nuevo",
                self._on_profile_new,
                base_color="#ffe3c2",
            ).grid(row=0, column=0, sticky="we", padx=4, pady=4)
            self._create_colored_button(
                button_bar,
                "Duplicar",
                self._on_profile_duplicate,
                base_color="#ffefc2",
            ).grid(row=0, column=1, sticky="we", padx=4, pady=4)
            self._create_colored_button(
                button_bar,
                "Renombrar",
                self._on_profile_rename,
                base_color="#e7f0ff",
            ).grid(row=0, column=2, sticky="we", padx=4, pady=4)
            self._create_colored_button(
                button_bar,
                "🗑 Eliminar",
                self._on_profile_delete,
                base_color="#ffe0dd",
                fg="#7a1d17",
            ).grid(row=0, column=3, sticky="we", padx=4, pady=4)

        def _update_class_list(self, classes: tuple[str, ...]) -> None:
            if classes == self._available_classes:
                return
            self._available_classes = classes

        def _apply_model_metadata(self, metadata: dict[str, object]) -> None:
            if not metadata or metadata == self._model_info:
                return
            self._model_info = metadata
            classes_raw = metadata.get("classes") if isinstance(metadata, dict) else None
            if isinstance(classes_raw, (list, tuple, set)):
                classes_iter: Sequence[object] = classes_raw  # type: ignore[assignment]
            else:
                classes_iter = ()
            classes_tuple = tuple(sorted({str(c) for c in classes_iter if c}))
            self._update_class_list(classes_tuple)
            muted = metadata.get("muted_rules") if isinstance(metadata, dict) else None
            if isinstance(muted, list):
                self._muted_rule_ids = {str(item.get("rule_id", "")) for item in muted if isinstance(item, dict)}
            self._refresh_rules_actions()

        def _ensure_latest_classes(self) -> tuple[str, ...]:
            metadata = self.service.get_model_metadata()
            classes_raw = metadata.get("classes") if isinstance(metadata, dict) else None
            if isinstance(classes_raw, (list, tuple, set)):
                classes_tuple = tuple(sorted({str(c) for c in classes_raw if c}))
            else:
                classes_tuple = ()
            self._update_class_list(classes_tuple)
            return classes_tuple

        def _highlight_active_rule(self, metadata: dict[str, object]) -> None:
            active_ids: set[str] = set()
            matches = metadata.get("active_rules") if isinstance(metadata, dict) else None
            monitoring_ready = isinstance(matches, (list, tuple))
            if monitoring_ready:
                active_ids = {str(rid) for rid in matches if rid}
            muted_meta = metadata.get("muted_rules") if isinstance(metadata, dict) else None
            muted_ids: set[str] = set()
            if isinstance(muted_meta, list):
                muted_ids = {
                    str(item.get("rule_id", ""))
                    for item in muted_meta
                    if isinstance(item, dict) and item.get("rule_id")
                }

            # Optimización: solo actualizar si hay cambios reales en los estados
            changed = (
                monitoring_ready != getattr(self, "_rules_monitoring_ready", None)
                or active_ids != getattr(self, "_active_rule_ids", None)
                or muted_ids != getattr(self, "_muted_rule_ids", None)
            )

            self._rules_monitoring_ready = monitoring_ready
            self._active_rule_ids = active_ids
            self._muted_rule_ids = muted_ids

            if changed:
                self._apply_rule_states()

        def _on_close(self) -> None:
            if messagebox and not messagebox.askokcancel("Cerrar", "¿Cerrar la ventana de sendToPLC?"):
                return
            if self._unsubscribe:
                self._unsubscribe()
                self._unsubscribe = None
            if callable(self.on_close_callback):
                self.on_close_callback()
            if self.window.winfo_exists():
                self.window.destroy()

        # ------------------------------------------------------------------
        # Gestión de perfiles, acciones y condiciones
        # ------------------------------------------------------------------

        def _load_profiles(self) -> None:
            try:
                payload = self.service.list_profiles()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudieron obtener perfiles: %s", exc)
                payload = []

            self._profiles_cache.clear()
            self._profile_ids.clear()
            self._current_profile_id = None

            entries: list[tuple[str, str]] = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                profile_id = str(item.get("profile_id", ""))
                if not profile_id:
                    continue
                self._profiles_cache[profile_id] = item
                self._profile_ids.append(profile_id)
                label = str(item.get("name", profile_id))
                entries.append((profile_id, label))
                if bool(item.get("is_active")):
                    self._current_profile_id = profile_id

            if entries and self._current_profile_id is None:
                self._current_profile_id = entries[0][0]

            labels = tuple(label for _, label in entries)
            self._profile_selecting = True
            try:
                self.combo_profiles.configure(values=labels)
                if self._current_profile_id and self._current_profile_id in self._profile_ids:
                    idx = self._profile_ids.index(self._current_profile_id)
                    self.combo_profiles.current(idx)
                elif labels:
                    self.combo_profiles.current(0)
                    self._current_profile_id = entries[0][0]
                else:
                    self.combo_profiles.set("")
            finally:
                self._profile_selecting = False

            self._load_profile_details()
            # Actualizar estado del botón de presets según si hay perfiles
            try:
                if hasattr(self, "btn_manage_plc_presets"):
                    self.btn_manage_plc_presets.configure(state=("normal" if self._profile_ids else "disabled"))
            except Exception:
                pass

        def _load_profile_details(self) -> None:
            profile = self._profiles_cache.get(self._current_profile_id or "")
            if not isinstance(profile, dict):
                self._rules_payload = []
                self._refresh_rules_list()
                self._update_rules_status()
                return

            overrides_dict = profile.get("overrides") if isinstance(profile.get("overrides"), dict) else {}
            self._apply_overrides(_overrides_from_dict(overrides_dict))
            rules_list = profile.get("rules") if isinstance(profile.get("rules"), list) else []
            self._rules_payload = [copy.deepcopy(rule) for rule in rules_list if isinstance(rule, dict)]
            self._refresh_rules_list()
            self._update_rules_status()

        def _apply_overrides(self, overrides: OperatorOverrides) -> None:
            # La interfaz reducida ya no expone controles de overrides; se conserva por compatibilidad.
            self._updating_ui = True
            try:
                self._current_overrides = overrides
            finally:
                self._updating_ui = False

        def _on_profile_selected(self) -> None:
            if self._profile_selecting:
                return
            idx = self.combo_profiles.current()
            if idx < 0 or idx >= len(self._profile_ids):
                return
            new_profile_id = self._profile_ids[idx]
            if new_profile_id == self._current_profile_id:
                return
            try:
                payload = self.service.set_active_profile(new_profile_id)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo activar el perfil.\nDetalle: {exc}")
                return
            self._current_profile_id = str(payload.get("profile_id", new_profile_id))
            self._profiles_cache[self._current_profile_id] = payload
            self._load_profile_details()
            self._ensure_latest_classes()
            self._load_rules_from_service()

        def _ask_text(self, title: str, prompt: str, initial: str = "") -> str | None:
            if simpledialog is None:
                return None
            return simpledialog.askstring(title, prompt, initialvalue=initial, parent=self.window)

        def _on_profile_new(self) -> None:
            name = self._ask_text("Nuevo perfil", "Nombre del perfil:", "Perfil")
            if not name:
                return
            base_id = self._current_profile_id
            try:
                profile = self.service.create_profile(name.strip(), base_id, copy_rules=False)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo crear el perfil.\nDetalle: {exc}")
                return
            profile_id = str(profile.get("profile_id"))
            if profile_id:
                self._profiles_cache[profile_id] = profile
                try:
                    payload = self.service.set_active_profile(profile_id)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("No se pudo activar el nuevo perfil '%s': %s", profile_id, exc)
                else:
                    self._profiles_cache[profile_id] = payload
            self._load_profiles()
            try:
                self.btn_manage_plc_presets.configure(state="normal")
            except Exception:
                pass

        def _on_profile_duplicate(self) -> None:
            if not self._current_profile_id:
                messagebox.showinfo("Perfiles", "No hay perfil activo para duplicar.")
                return
            info = self._profiles_cache.get(self._current_profile_id, {})
            base_name = str(info.get("name", "Perfil"))
            name = self._ask_text("Duplicar perfil", "Nombre para la copia:", f"{base_name} (copia)")
            if not name:
                return
            try:
                profile = self.service.create_profile(name.strip(), self._current_profile_id, copy_rules=True)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo duplicar el perfil.\nDetalle: {exc}")
                return
            self._profiles_cache[str(profile.get("profile_id"))] = profile
            self._load_profiles()
            try:
                self.btn_manage_plc_presets.configure(state="normal")
            except Exception:
                pass

        def _on_profile_rename(self) -> None:
            if not self._current_profile_id:
                messagebox.showinfo("Perfiles", "Selecciona un perfil para renombrar.")
                return
            info = self._profiles_cache.get(self._current_profile_id, {})
            name = self._ask_text("Renombrar perfil", "Nuevo nombre:", str(info.get("name", "Perfil")))
            if not name:
                return
            try:
                profile = self.service.rename_profile(self._current_profile_id, name.strip())
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo renombrar el perfil.\nDetalle: {exc}")
                return
            self._profiles_cache[self._current_profile_id] = profile
            self._load_profiles()
            try:
                self.btn_manage_plc_presets.configure(state="normal" if self._profile_ids else "disabled")
            except Exception:
                pass

        def _on_profile_delete(self) -> None:
            if not self._current_profile_id:
                return
            info = self._profiles_cache.get(self._current_profile_id, {})
            name = str(info.get("name", self._current_profile_id))
            if not messagebox or not messagebox.askyesno("🗑 Eliminar perfil", f"¿🗑 Eliminar el perfil '{name}'?"):
                return
            try:
                self.service.delete_profile(self._current_profile_id)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo eliminar el perfil.\nDetalle: {exc}")
                return
            self._current_profile_id = None
            self._load_profiles()
            try:
                self.btn_manage_plc_presets.configure(state="disabled" if not self._profile_ids else "normal")
            except Exception:
                pass

        def _on_manage_plc_presets(self) -> None:
            try:
                dialog = _PlcPresetsDialog(self.window, self.service)
                dialog.show()
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Presets PLC", f"No se pudo abrir la gestión de presets.\nDetalle: {exc}")

        def _on_open_plc_bit_writer(self) -> None:
            try:
                script_path = Path(__file__).with_name("plc_bit_writer.py")
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Write/Read PLC", f"No se pudo resolver la ruta del script.\nDetalle: {exc}")
                return

            if not script_path.is_file():
                messagebox.showerror(
                    "Write/Read PLC",
                    f"No se encontró el archivo '{script_path.name}'.",
                )
                return

            try:
                subprocess.Popen([sys.executable, str(script_path)], cwd=str(script_path.parent))
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Write/Read PLC", f"No se pudo abrir el script.\nDetalle: {exc}")

        def _on_open_profiles_folder(self) -> None:
            folder = None
            try:
                folder = self.service.get_profiles_folder()
            except Exception:
                folder = None
            if not folder:
                messagebox.showerror("Perfiles", "No se pudo resolver la carpeta de perfiles JSON.")
                return

            path = Path(folder)
            try:
                path.mkdir(parents=True, exist_ok=True)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo preparar la carpeta.\nDetalle: {exc}")
                return

            try:
                if sys.platform == "win32":
                    os.startfile(str(path))  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(path)])
                else:
                    subprocess.Popen(["xdg-open", str(path)])
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Perfiles", f"No se pudo abrir la carpeta.\nDetalle: {exc}")

        def destroy(self) -> None:
            if self._unsubscribe:
                self._unsubscribe()
                self._unsubscribe = None
            if self.window.winfo_exists():
                self.window.destroy()

        # ------------------------------------------------------------------
        # Panel de reglas acción-reacción
        # ------------------------------------------------------------------

        def _build_rules_ui(self, main: ttk.Frame) -> None:
            style = ttk.Style(self.window)
            style.configure("RulesAccent.TButton", padding=(8, 4), background=self._rules_section_border, foreground="#ffffff")
            style.map("RulesAccent.TButton", background=[("active", "#c9772d")], foreground=[("disabled", "#f6e1c7")])
            style.configure("RulesGhost.TButton", padding=(8, 4))
            style.configure("RulesSearch.TEntry", foreground="#1a1a1a")
            style.configure("RulesSearchPlaceholder.TEntry", foreground="#7a7a7a")
            style.configure("Rules.Treeview", background="#ffffff", fieldbackground="#ffffff", rowheight=30, relief="flat", font=("TkDefaultFont", 10))
            style.map(
                "Rules.Treeview",
                background=[("selected", "#3478f6"), ("active", "#e8f0ff")],
                foreground=[("selected", "#ffffff")],
            )
            style.configure(
                "Rules.Treeview.Heading",
                background="#f0f0f0",
                foreground="#1a1a1a",
                font=("TkDefaultFont", 9, "bold"),
                relief="raised",
            )
            style.map(
                "Rules.Treeview.Heading",
                background=[("active", "#e5e5e5")],
            )

            main.columnconfigure(0, weight=1)
            main.columnconfigure(1, weight=0)
            main.rowconfigure(1, weight=1)

            filter_bar = ttk.Frame(main)
            filter_bar.grid(row=0, column=0, columnspan=2, sticky="we", padx=6, pady=(6, 0))
            filter_bar.columnconfigure(1, weight=1)

            ttk.Label(filter_bar, text="Buscar:").grid(row=0, column=0, sticky="w", padx=(0, 6))
            if InfoIcon is not None:
                InfoIcon(filter_bar, "sendToPLC.rules.search").grid(row=0, column=0, sticky="e", padx=(0, 2))
            self._rules_search_placeholder = "Buscar (nombre, clase, accion...)"
            self._rules_search_var = tk.StringVar()
            self.entry_rules_search = ttk.Entry(
                filter_bar,
                textvariable=self._rules_search_var,
                width=40,
                style="RulesSearchPlaceholder.TEntry",
            )
            self.entry_rules_search.grid(row=0, column=1, sticky="we")
            self.entry_rules_search.bind("<FocusIn>", self._on_rules_search_focus_in)
            self.entry_rules_search.bind("<FocusOut>", self._on_rules_search_focus_out)

            ttk.Label(filter_bar, text="Filtro:").grid(row=0, column=2, sticky="w", padx=(8, 6))
            if InfoIcon is not None:
                InfoIcon(filter_bar, "sendToPLC.rules.filter").grid(row=0, column=2, sticky="e", padx=(0, 2))
            self._rules_filter_var = tk.StringVar(value="Todas")
            self.combo_rules_filter = ttk.Combobox(
                filter_bar,
                textvariable=self._rules_filter_var,
                values=("Todas", "Disparando ahora", "Pausadas", "Silenciadas", "Pendientes"),
                state="readonly",
                width=18,
            )
            self.combo_rules_filter.grid(row=0, column=3, sticky="w")
            # self.combo_rules_filter.bind("<<ComboboxSelected>>", lambda *_: self._refresh_rules_list()) # Redundante con trace
            self._rules_filter_var.trace_add("write", lambda *_: self._refresh_rules_list())

            ttk.Button(filter_bar, text="Limpiar", command=self._on_rules_clear, style="RulesGhost.TButton").grid(
                row=0, column=4, sticky="e", padx=(8, 0)
            )

            self._rules_search_placeholder_active = False
            self._set_rules_search_placeholder()
            self._rules_search_var.trace_add("write", lambda *_: self._on_rules_search_change())

            self.tree_rules = ttk.Treeview(
                main,
                columns=("now", "on", "name", "class", "condition", "priority", "actions"),
                show="headings",
                height=10,
                selectmode="browse",
                style="Rules.Treeview",
            )
            # Style priority: the last configured tag has the highest precedence.
            self.tree_rules.tag_configure("row_even", background="#ffffff")
            self.tree_rules.tag_configure("row_odd", background="#f9f9f9")
            self.tree_rules.tag_configure("rule_pending", foreground="#b8860b")
            self.tree_rules.tag_configure("rule_muted", foreground="#6c6c6c")
            self.tree_rules.tag_configure("rule_disabled", foreground="#d32f2f")
            # The active rule should have the highest priority for both bg and fg
            self.tree_rules.tag_configure("active_rule", background="#e8f5e9", foreground="#2e7d32")
            self.tree_rules.heading("now", text="Ahora", command=lambda c="now": self._sort_treeview(c))
            self.tree_rules.heading("on", text="ON", command=lambda c="on": self._sort_treeview(c))
            self.tree_rules.heading("name", text="Nombre", command=lambda c="name": self._sort_treeview(c))
            self.tree_rules.heading("class", text="Clase", command=lambda c="class": self._sort_treeview(c))
            self.tree_rules.heading("condition", text="Condicion", command=lambda c="condition": self._sort_treeview(c))
            self.tree_rules.heading("priority", text="Prioridad", command=lambda c="priority": self._sort_treeview(c))
            self.tree_rules.heading("actions", text="Acciones", command=lambda c="actions": self._sort_treeview(c))
            self.tree_rules.column("now", width=60, anchor="center", stretch=False)
            self.tree_rules.column("on", width=55, anchor="center", stretch=False)
            self.tree_rules.column("name", width=170, anchor="w")
            self.tree_rules.column("class", width=120, anchor="w")
            self.tree_rules.column("condition", width=150, anchor="w")
            self.tree_rules.column("priority", width=70, anchor="center", stretch=False)
            self.tree_rules.column("actions", width=220, anchor="w")
            self.tree_rules.grid(row=1, column=0, sticky="nsew", padx=(6, 0), pady=6)

            scrollbar = ttk.Scrollbar(main, orient="vertical", command=self.tree_rules.yview)
            scrollbar.grid(row=1, column=1, sticky="ns", pady=6, padx=(0, 6))
            self.tree_rules.configure(yscrollcommand=scrollbar.set)

            self.tree_rules.bind("<<TreeviewSelect>>", self._on_rule_select)
            self.tree_rules.bind("<Button-1>", self._on_rules_click)
            self.tree_rules.bind("<Double-1>", self._on_rule_double_click)

            button_bar = ttk.Frame(main)
            button_bar.grid(row=2, column=0, columnspan=2, sticky="we", padx=6, pady=(0, 6))
            button_bar.columnconfigure((0, 1, 2, 3, 4), weight=1)

            # Usar tk.Button para asegurar que los colores de fondo se vean en Windows
            tk.Button(button_bar, text="➕ Nueva", command=self._on_rule_add, bg="#2e7d32", fg="white", activebackground="#1b5e20", activeforeground="white", relief="flat", padx=10, pady=5, font=("TkDefaultFont", 9, "bold")).grid(row=0, column=0, padx=3, sticky="we")
            tk.Button(button_bar, text="📝 Editar", command=self._on_rule_edit, bg="#1976d2", fg="white", activebackground="#1565c0", activeforeground="white", relief="flat", padx=10, pady=5).grid(row=0, column=1, padx=3, sticky="we")
            tk.Button(button_bar, text="👯 Duplicar", command=self._on_rule_duplicate, bg="#607d8b", fg="white", activebackground="#455a64", activeforeground="white", relief="flat", padx=10, pady=5).grid(row=0, column=2, padx=3, sticky="we")
            tk.Button(button_bar, text="🗑 Eliminar", command=self._on_rule_delete, bg="#d32f2f", fg="white", activebackground="#b71c1c", activeforeground="white", relief="flat", padx=10, pady=5).grid(row=0, column=3, padx=3, sticky="we")
            tk.Button(button_bar, text="📕 Exportar PDF", command=self._on_rule_export_pdf, bg="#f5f5f5", relief="flat", padx=10, pady=5).grid(row=0, column=4, padx=3, sticky="we")

            self.rule_status_var = tk.StringVar(value="Reglas: 0 | Disparando: 0 | Pausadas: 0")
            ttk.Label(main, textvariable=self.rule_status_var, foreground=self._rules_section_border).grid(
                row=3, column=0, columnspan=2, sticky="we", padx=6, pady=(0, 4)
            )

            preview_frame = ttk.LabelFrame(main, text="Vista previa")
            preview_frame.grid(row=4, column=0, columnspan=2, sticky="nsew", padx=6, pady=(0, 6))
            preview_frame.columnconfigure(0, weight=1)

            preview_widget: tk.Text
            if ScrolledText is not None:
                preview_widget = ScrolledText(preview_frame, height=6, wrap="word")
            else:
                preview_widget = tk.Text(preview_frame, height=6, wrap="word")
            preview_widget.configure(state="disabled", background="#ffffff", relief="solid", borderwidth=1)
            preview_widget.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
            self.rule_preview_text = preview_widget
            self._rule_preview_empty = "Selecciona una regla para ver detalles."
            self._set_rule_preview_text(self._rule_preview_empty)

            self._rules_payload: list[dict[str, object]] = []
            self._rules_by_id_cache = {}

        def _get_rules_payload_with_cache(self) -> list[dict[str, object]]:
            return self._rules_payload

        def _update_rules_payload_cache(self, payload: list[dict[str, object]]) -> None:
            self._rules_payload = payload
            self._rules_by_id_cache = {str(r.get("rule_id")): r for r in payload if isinstance(r, dict)}
            self._rule_reference_catalog = build_rule_reference_catalog(payload)
            self._rules_total_count = len(payload)
            self._rules_paused_count = sum(1 for r in payload if not bool(r.get("enabled", True)))

        def _load_rules_from_service(self) -> None:
            try:
                payload = self.service.get_rules_payload()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudieron obtener reglas del servicio: %s", exc)
                payload = []
            self._update_rules_payload_cache(payload or [])
            self._refresh_rules_list()

        def _refresh_rules_list(self) -> None:
            self._rule_states = {}
            existing_selection = self._selected_rule_id
            self._rules_display_cache = {}
            rules_view: list[dict[str, object]] = []
            for item in self.tree_rules.get_children():
                self.tree_rules.delete(item)
            for rule in self._rules_payload:
                rule_id = str(rule.get("rule_id", uuid.uuid4().hex))
                condition = self._get_rule_primary_condition(rule)
                class_name = str(condition.get("class_name", ""))
                priority = int(rule.get("priority", 0))
                actions_summary = self._summarize_actions(rule.get("actions"))
                condition_summary = self._summarize_rule_condition(rule)
                state_key = self._resolve_rule_state(rule_id)
                display_name = self._format_rule_name(rule, state_key)
                if state_key == "active":
                    now_value = "● SI"
                else:
                    now_value = "  NO" # Espacio para alinear con el círculo
                on_value = "ON" if bool(rule.get("enabled", True)) else "OFF"
                self._rule_states[rule_id] = state_key
                entry = {
                    "rule_id": rule_id,
                    "rule": rule,
                    "state_key": state_key,
                    "display_name": display_name,
                    "class_name": class_name,
                    "condition_summary": condition_summary,
                    "priority": priority,
                    "actions_summary": actions_summary,
                    "now_value": now_value,
                    "on_value": on_value,
                }
                self._rules_display_cache[rule_id] = entry
                rules_view.append(entry)

            query = self._get_rules_search_query()
            filter_label = self._get_rules_filter_key()
            visible_view: list[dict[str, object]] = []
            for entry in rules_view:
                if filter_label == "Pausadas":
                    rule = entry.get("rule")
                    if isinstance(rule, dict) and bool(rule.get("enabled", True)):
                        continue
                elif filter_label == "Silenciadas":
                    if str(entry.get("rule_id", "")) not in self._muted_rule_ids:
                        continue
                elif filter_label == "Disparando ahora":
                    if entry.get("state_key") != "active":
                        continue
                elif filter_label == "Pendientes":
                    if entry.get("state_key") != "pending":
                        continue
                if query:
                    haystack = " ".join(
                        str(part)
                        for part in (
                            entry.get("display_name", ""),
                            entry.get("class_name", ""),
                            entry.get("condition_summary", ""),
                            entry.get("actions_summary", ""),
                        )
                    ).lower()
                    if query not in haystack:
                        continue
                visible_view.append(entry)

            visible_view = self._sort_rules_view(visible_view)

            available_ids: set[str] = set()
            for idx, entry in enumerate(visible_view):
                rule_id = str(entry.get("rule_id", ""))
                available_ids.add(rule_id)
                row_tag = "row_even" if idx % 2 == 0 else "row_odd"
                tag = self._get_rule_tag(str(entry.get("state_key", "")))
                self.tree_rules.insert(
                    "",
                    "end",
                    iid=rule_id,
                    values=(
                        entry.get("now_value", ""),
                        entry.get("on_value", ""),
                        entry.get("display_name", ""),
                        entry.get("class_name", ""),
                        entry.get("condition_summary", ""),
                        entry.get("priority", 0),
                        entry.get("actions_summary", ""),
                    ),
                    tags=(row_tag, tag) if tag else (row_tag,),
                )
            if existing_selection and existing_selection not in available_ids:
                self._selected_rule_id = None
            if self._selected_rule_id and self._selected_rule_id not in available_ids:
                self._selected_rule_id = None
            try:
                self.tree_rules.selection_remove(self.tree_rules.selection())
            except Exception:
                pass
            if self._selected_rule_id and self._selected_rule_id in available_ids:
                try:
                    self.tree_rules.selection_set(self._selected_rule_id)
                    self.tree_rules.focus(self._selected_rule_id)
                except Exception:
                    self._selected_rule_id = None
            self._update_rule_preview()
            self._update_rules_status()

        def _get_rules_search_query(self) -> str:
            if getattr(self, "_rules_search_placeholder_active", False):
                return ""
            query = (self._rules_search_var.get() if hasattr(self, "_rules_search_var") else "").strip()
            if not query or query == getattr(self, "_rules_search_placeholder", ""):
                return ""
            return query.lower()

        def _get_rules_filter_key(self) -> str:
            label = (self._rules_filter_var.get() if hasattr(self, "_rules_filter_var") else "Todas").strip()
            return label or "Todas"

        def _sort_treeview(self, column: str) -> None:
            if column == self._rules_sort_col:
                self._rules_sort_desc = not self._rules_sort_desc
            else:
                self._rules_sort_col = column
                self._rules_sort_desc = column in {"priority", "now", "on"}
            self._refresh_rules_list()

        def _sort_rules_view(self, rules_view: list[dict[str, object]]) -> list[dict[str, object]]:
            column = self._rules_sort_col
            if not column:
                return rules_view

            def _key(entry: dict[str, object]) -> object:
                if column == "priority":
                    return int(entry.get("priority", 0))
                if column == "now":
                    return 1 if entry.get("state_key") == "active" else 0
                if column == "on":
                    return 1 if entry.get("on_value") == "ON" else 0
                if column == "name":
                    return str(entry.get("display_name", "")).lower()
                if column == "class":
                    return str(entry.get("class_name", "")).lower()
                if column == "condition":
                    return str(entry.get("condition_summary", "")).lower()
                if column == "actions":
                    return str(entry.get("actions_summary", "")).lower()
                return str(entry.get(column, "")).lower()

            return sorted(rules_view, key=_key, reverse=self._rules_sort_desc)

        def _get_rule_tag(self, state_key: str) -> str:
            if state_key == "active":
                return "active_rule"
            if state_key == "pending":
                return "rule_pending"
            if state_key == "muted":
                return "rule_muted"
            if state_key == "disabled":
                return "rule_disabled"
            return ""

        def _on_rules_search_focus_in(self, event: object | None = None) -> None:
            if getattr(self, "_rules_search_placeholder_active", False):
                self._clear_rules_search_placeholder()

        def _on_rules_search_focus_out(self, event: object | None = None) -> None:
            if not self._rules_search_var.get().strip():
                self._set_rules_search_placeholder()

        def _on_rules_search_change(self) -> None:
            if getattr(self, "_updating_ui", False):
                return
            self._refresh_rules_list()

        def _set_rules_search_placeholder(self) -> None:
            self._rules_search_placeholder_active = True
            self._rules_search_var.set(self._rules_search_placeholder)
            try:
                self.entry_rules_search.configure(style="RulesSearchPlaceholder.TEntry")
            except Exception:
                pass

        def _clear_rules_search_placeholder(self) -> None:
            self._rules_search_placeholder_active = False
            self._rules_search_var.set("")
            try:
                self.entry_rules_search.configure(style="RulesSearch.TEntry")
            except Exception:
                pass

        def _on_rules_clear(self) -> None:
            if hasattr(self, "combo_rules_filter"):
                self.combo_rules_filter.set("Todas")
            if hasattr(self, "_rules_filter_var"):
                self._rules_filter_var.set("Todas")
            self._set_rules_search_placeholder()
            self._refresh_rules_list()

        def _find_rule_payload(self, rule_id: str) -> dict[str, object] | None:
            # Búsqueda O(1) vía cache
            return self._rules_by_id_cache.get(str(rule_id))

        def _toggle_rule_enabled(self, rule_id: str) -> None:
            rule = self._find_rule_payload(rule_id)
            if rule is None:
                return
            rule["enabled"] = not bool(rule.get("enabled", True))
            self._persist_rules()

        def _on_rules_click(self, event: object) -> str | None:
            if event is None or not hasattr(event, "x") or not hasattr(event, "y"):
                return None
            row_id = self.tree_rules.identify_row(event.y)
            if not row_id:
                return None
            col = self.tree_rules.identify_column(event.x)
            if col == "#2":
                try:
                    self.tree_rules.selection_set(row_id)
                except Exception:
                    pass
                self._selected_rule_id = row_id
                self._toggle_rule_enabled(row_id)
                return "break"
            return None

        def _on_rule_double_click(self, event: object | None = None) -> None:
            if event is None or not hasattr(event, "x") or not hasattr(event, "y"):
                return
            row_id = self.tree_rules.identify_row(event.y)
            if not row_id:
                return
            col = self.tree_rules.identify_column(event.x)
            if col == "#2":
                return
            try:
                self.tree_rules.selection_set(row_id)
                self.tree_rules.focus(row_id)
            except Exception:
                pass
            self._selected_rule_id = row_id
            self._on_rule_edit()

        def _set_rule_preview_text(self, text: str) -> None:
            try:
                self.rule_preview_text.configure(state="normal")
                self.rule_preview_text.delete("1.0", "end")
                self.rule_preview_text.insert("1.0", text)
                self.rule_preview_text.configure(state="disabled")
            except Exception:
                pass

        def _update_rule_preview(self) -> None:
            rule_id = self._selected_rule_id
            if not rule_id:
                self._set_rule_preview_text(self._rule_preview_empty)
                return
            rule = self._find_rule_payload(rule_id)
            if not rule:
                self._set_rule_preview_text(self._rule_preview_empty)
                return
            state_key = self._resolve_rule_state(rule_id)
            self._set_rule_preview_text(self._build_rule_preview_text(rule, state_key))

        def _build_rule_preview_text(self, rule: dict[str, object], state_key: str) -> str:
            name = self._format_rule_name(rule, state_key)
            enabled = bool(rule.get("enabled", True))
            now_value = "SI" if state_key == "active" else "NO"
            on_value = "ON" if enabled else "OFF"
            condition = self._get_rule_primary_condition(rule)
            class_name = str(condition.get("class_name", ""))
            condition_summary = self._summarize_rule_condition(rule)
            actions_summary = self._summarize_actions(rule.get("actions"))
            try:
                deactivation_hold_sec = max(0.0, float(rule.get("deactivation_hold_sec", 0.0) or 0.0))
            except (TypeError, ValueError):
                deactivation_hold_sec = 0.0
            actions_lines = [part.strip() for part in actions_summary.split(";") if part.strip()]
            if not actions_lines:
                actions_lines = ["(sin acciones)"]

            lines = [
                f"Nombre: {name}",
                f"ON: {on_value} | Ahora: {now_value}",
                f"Clase: {class_name or '-'}",
                f"Condicion: {condition_summary}",
                "Acciones:",
            ]
            if deactivation_hold_sec > 0:
                lines.insert(4, f"Retardo apagado: {deactivation_hold_sec:g}s")
            lines.extend(f"- {line}" for line in actions_lines)
            return "\n".join(lines)

        def _format_rule_name(self, rule: dict[str, object], state_key: str | None = None) -> str:
            name = str(rule.get("name", "Regla"))
            if state_key == "disabled" or not bool(rule.get("enabled", True)):
                return f"{name} (desactivada)"
            if state_key == "muted":
                return f"{name} (pausada)"
            if state_key == "pending":
                return f"{name} (pendiente)"
            return name

        def _get_rule_primary_condition(self, rule: dict[str, object]) -> dict[str, object]:
            tree = rule.get("condition_tree")
            if isinstance(tree, dict):
                primary = _extract_primary_condition(tree)
                if isinstance(primary, dict):
                    return primary
            condition = rule.get("condition")
            return condition if isinstance(condition, dict) else {}

        def _summarize_rule_condition(self, rule: dict[str, object]) -> str:
            rule_ref_catalog = getattr(self, "_rule_reference_catalog", None)
            tree = rule.get("condition_tree")
            if isinstance(tree, dict):
                summary = _condition_tree_to_text(tree, rule_ref_catalog).strip()
                if summary and summary != "Sin condiciones":
                    return summary
            return self._summarize_condition(self._get_rule_primary_condition(rule))

        def _summarize_condition(self, condition: dict[str, object]) -> str:
            if not isinstance(condition, dict):
                return "-"
            kind = str(condition.get("kind") or CONDITION_KIND_VISION).strip().lower()
            rule_ref_catalog = getattr(self, "_rule_reference_catalog", None)
            
            if kind == CONDITION_KIND_PLC_BIT:
                # PLC numérico: debe evaluarse/mostrarse antes del modo bit.
                # Nota: las condiciones numéricas reutilizan kind="plc_bit" con plc_mode="numeric".
                if str(condition.get("plc_mode") or "").strip().lower() == "numeric":
                    addr = str(condition.get("address", "")).strip()
                    op = str(condition.get("operator", "=")).strip()
                    val1 = str(condition.get("value1", "")).strip()
                    val2 = str(condition.get("value2", "")).strip()
                    dtype = str(condition.get("data_type", "")).strip()
                    dtype_txt = f" ({dtype})" if dtype else ""
                    if op == "between" and val2:
                        return f"Lectura PLC ({addr}){dtype_txt} entre {val1} y {val2}"
                    return f"Lectura PLC ({addr}){dtype_txt} es {op} {val1}"

                label = str(condition.get("label") or condition.get("tag", "")).strip()
                area = str(condition.get("area", "M")).upper()
                byte_idx = condition.get("byte_index")
                bit_idx = condition.get("bit_index")
                expected = "1 (activo)" if _ensure_bool(condition.get("expected_value"), default=True) else "0 (inactivo)"
                addr = f"{area}{byte_idx}.{bit_idx}" if byte_idx is not None and bit_idx is not None else ""
                desc = f"Señal de entrada: '{label}'" if label else "Señal de entrada PLC"
                if addr:
                    desc += f" en {addr}"
                return f"SI {desc} esta en {expected}"

            # Regla (Meta-regla)
            if kind == CONDITION_KIND_RULE:
                target_label = _resolve_condition_rule_target_label(
                    condition,
                    rule_ref_catalog,
                    prefer_alias=not bool(condition.get("activation_only")),
                )
                if bool(condition.get("activation_only")):
                    return f"SI regla '{target_label}' se activa"
                min_f = condition.get("min_firings", 1)
                max_f = condition.get("max_firings")
                win = condition.get("window_sec", 60)
                
                count_str = f"{min_f}"
                if max_f:
                    count_str += f"-{max_f}"
                    
                return f"SI regla '{target_label}' dispara {count_str} veces en {win}s"

            # Visión
            if bool(condition.get("detection_only")):
                return "Simple detección de presencia"
            
            parts: list[str] = []
            min_count = condition.get("min_count")
            max_count = condition.get("max_count")
            window_sec = condition.get("window_sec")
            min_conf = condition.get("min_conf")
            
            # Conteo y Lógica Humana
            try:
                mc = int(min_count) if min_count not in (None, "") else None
                mxc = int(max_count) if max_count not in (None, "") else None
                
                if mc == 0 and mxc == 0:
                    parts.append("Superficie libre (Sin detecciones)")
                elif mc == 1 and mxc in (None, ""):
                    parts.append("Presencia al menos puntual")
                elif mc is not None and mxc is not None and mc == mxc:
                    parts.append(f"Exactamente {mc} unidades")
                elif mc is not None:
                    txt = f"Al menos {mc} unidades"
                    if mxc is not None: txt += f" (máximo {mxc})"
                    parts.append(txt)
            except Exception:
                if min_count: parts.append(f"Min: {min_count}")
                if max_count: parts.append(f"Max: {max_count}")

            if window_sec:
                parts.append(f"observado durante {window_sec}s")
            
            if min_conf:
                try:
                    parts.append(f"(Confianza > {float(min_conf)*100:.0f}%)")
                except Exception:
                    pass

            # Sectores
            sector = condition.get("sector")
            sector_mode = condition.get("sector_mode", "aggregate")
            if sector is not None:
                if isinstance(sector, list):
                    s_list = [str(s + 1 if isinstance(s, int) else s) for s in sector]
                    parts.append(f"en sector/es {', '.join(s_list)}")
                else:
                    s_val = sector + 1 if isinstance(sector, int) else sector
                    parts.append(f"en sector {s_val}")
            
            if sector_mode == "any":
                parts.append("[Evaluado carril por carril]")

            return " | ".join(parts) if parts else "Cualquier objeto detectado"

        def _on_rule_select(self, event: object | None = None) -> None:
            selection = self.tree_rules.selection()
            if selection:
                self._selected_rule_id = selection[0]
                try:
                    self.tree_rules.focus(self._selected_rule_id)
                except Exception:
                    pass
            else:
                self._selected_rule_id = None
            self._update_rule_preview()

        def _resolve_rule_state(
            self,
            rule_id: str,
            *,
            monitoring_ready: bool | None = None,
            active_ids: set[str] | None = None,
        ) -> str:
            ready = self._rules_monitoring_ready if monitoring_ready is None else monitoring_ready
            matches = self._active_rule_ids if active_ids is None else active_ids
            if not ready:
                return "pending"
            for rule in self._rules_payload:
                if str(rule.get("rule_id")) == str(rule_id):
                    if not bool(rule.get("enabled", True)):
                        return "disabled"
                    break
            if str(rule_id) in getattr(self, "_muted_rule_ids", set()):
                return "muted"
            return "active" if str(rule_id) in matches else "idle"

        def _apply_rule_states(self) -> None:
            # Si hay un filtro o una búsqueda activa, comprobamos si el cambio de estado
            # afecta a qué reglas deben ser visibles.
            filter_key = self._get_rules_filter_key()
            search_query = self._get_rules_search_query()
            
            if filter_key != "Todas" or search_query:
                # Calculamos qué reglas DEBERÍAN verse ahora
                current_items = set(self.tree_rules.get_children(""))
                new_visible_ids = set()
                
                # Reutilizamos parte de la lógica de _refresh_rules_list de forma optimizada
                for rule in self._rules_payload:
                    rule_id = str(rule.get("rule_id", ""))
                    state_key = self._resolve_rule_state(rule_id)
                    
                    # Filtro de categoría
                    if filter_key == "Pausadas" and bool(rule.get("enabled", True)): continue
                    if filter_key == "Silenciadas" and rule_id not in self._muted_rule_ids: continue
                    if filter_key == "Disparando ahora" and state_key != "active": continue
                    if filter_key == "Pendientes" and state_key != "pending": continue
                    
                    # Filtro de búsqueda
                    if search_query:
                        entry = self._rules_display_cache.get(rule_id)
                        if not entry: # Si no está en cache, forzamos un refresh total y salimos
                            self._refresh_rules_list()
                            return
                        haystack = " ".join(str(part) for part in (
                            entry.get("display_name", ""),
                            entry.get("class_name", ""),
                            entry.get("condition_summary", ""),
                            entry.get("actions_summary", ""),
                        )).lower()
                        if search_query not in haystack:
                            continue
                    
                    new_visible_ids.add(rule_id)
                
                # Si el conjunto de reglas visibles ha cambiado (alguien entró o salió del filtro),
                # entonces sí hacemos el refresh pesado.
                if new_visible_ids != current_items:
                    self._refresh_rules_list()
                    return

            # Caso base u optimizado: los mismos elementos siguen visibles, solo actualizamos sus valores in-place.
            for item in self.tree_rules.get_children(""):
                state_key = self._resolve_rule_state(item)
                self._rule_states[item] = state_key
                rule = self._find_rule_payload(item)
                
                if state_key == "active":
                    now_value = "● SI"
                else:
                    now_value = "  NO"
                
                on_value = "ON" if rule and bool(rule.get("enabled", True)) else "OFF"
                display_name = self._format_rule_name(rule, state_key) if rule else str(item)
                
                # Solo actualizar si el valor ha cambiado (Tkinter Treeview es sensible a escrituras)
                curr = self.tree_rules.item(item, "values")
                if curr:
                     # El orden en Columnas es: (now, on, name, class, condition, priority, actions)
                     if curr[0] != now_value or curr[1] != on_value or curr[2] != display_name:
                        self.tree_rules.set(item, "now", now_value)
                        self.tree_rules.set(item, "on", on_value)
                        self.tree_rules.set(item, "name", display_name)
                
                row_tag = "row_even" if self.tree_rules.index(item) % 2 == 0 else "row_odd"
                tag = self._get_rule_tag(state_key)
                new_tags = (row_tag, tag) if tag else (row_tag,)
                if self.tree_rules.item(item, "tags") != new_tags:
                    self.tree_rules.item(item, tags=new_tags)
            
            self._update_rule_preview()
            self._update_rules_status()

        def _refresh_rules_actions(self) -> None:
            # No acción directa necesaria, pero se puede actualizar tooltips en el futuro
            pass

        def _on_rule_add(self) -> None:
            available = self._ensure_latest_classes()
            if not available:
                messagebox.showinfo("Reglas", "Aún no hay clases disponibles. Selecciona los modelos en el detector.")
                return
            editor = _RuleEditorDialog(self.window, available, service=self.service)
            result = editor.show()
            if result is None:
                return

            # REGLA DE DOMINIO: Si el modo es "Por Sector" (any) y hay múltiples sectores,
            # dividimos la regla en N reglas individuales (una por sector).
            condition = result.get("condition", {})
            sector_mode = condition.get("sector_mode")
            sector_val = condition.get("sector")
            kind = condition.get("kind")

            if kind == CONDITION_KIND_VISION and sector_mode == "any" and isinstance(sector_val, list) and len(sector_val) > 1:
                base_name = str(result.get("name", "Regla"))
                for s in sector_val:
                    new_rule = copy.deepcopy(result)
                    # Ajustar nombre
                    new_rule["name"] = f"{base_name} (S{s})"
                    # Ajustar condición
                    new_cond = new_rule["condition"]
                    new_cond["sector"] = int(s)
                    # El modo sigue siendo "any" o "aggregate", da igual para 1 sector, 
                    # pero "aggregate" es más semántico para single sector.
                    new_cond["sector_mode"] = "aggregate"  
                    
                    # Generar nuevo ID para evitar colisiones
                    new_rule["rule_id"] = uuid.uuid4().hex
                    
                    self._rules_payload.append(new_rule)
            else:
                self._rules_payload.append(result)

            self._persist_rules()

        def _on_rule_edit(self) -> None:
            rule = self._get_selected_rule()
            if rule is None:
                messagebox.showinfo("Reglas", "Selecciona una regla para editar.")
                return
            available = self._ensure_latest_classes()
            editor = _RuleEditorDialog(self.window, available, rule, service=self.service)
            result = editor.show()
            if result is None:
                return
            for idx, existing in enumerate(self._rules_payload):
                if str(existing.get("rule_id")) == str(result.get("rule_id")):
                    self._rules_payload[idx] = result
                    break
            self._persist_rules()

        def _on_rule_duplicate(self) -> None:
            rule = self._get_selected_rule()
            if rule is None:
                messagebox.showinfo("Reglas", "Selecciona una regla para duplicar.")
                return
            duplicate = copy.deepcopy(rule)
            duplicate["rule_id"] = uuid.uuid4().hex
            duplicate["name"] = f"{duplicate.get('name', 'Regla')} (copia)"
            self._rules_payload.append(duplicate)
            self._persist_rules()

        def _on_rule_delete(self) -> None:
            rule = self._get_selected_rule()
            if rule is None:
                messagebox.showinfo("Reglas", "Selecciona una regla para eliminar.")
                return
            if messagebox and not messagebox.askyesno(
                "🗑 Eliminar regla", f"¿🗑 Eliminar la regla '{rule.get('name', 'Regla')}'?"
            ):
                return
            self._rules_payload = [r for r in self._rules_payload if r.get("rule_id") != rule.get("rule_id")]
            self._persist_rules()

        def _get_selected_rule(self) -> dict[str, object] | None:
            rule_id = self._selected_rule_id
            if not rule_id:
                selection = self.tree_rules.selection()
                if selection:
                    rule_id = selection[0]
            if not rule_id:
                return None
            for rule in self._rules_payload:
                if str(rule.get("rule_id")) == str(rule_id):
                    return copy.deepcopy(rule)
            return None

        def _persist_rules(self) -> None:
            try:
                self.service.replace_rules_from_payload(self._rules_payload)
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("No se pudieron guardar las reglas: %s", exc)
            finally:
                self._load_rules_from_service()

        def _summarize_actions(self, actions: object) -> str:
            if not isinstance(actions, list) or not actions:
                return "(Sin acciones)"
            summaries: list[str] = []
            for action in actions:
                if not isinstance(action, dict):
                    continue
                kind = action.get("kind")
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                
                if kind in {"block_classes", "mute_triggers", "block_triggers"}:
                    triggers = params.get("triggers", [])
                    labels: list[str] = []
                    if isinstance(triggers, (list, tuple, set)) and triggers:
                        for item in triggers:
                            if isinstance(item, dict):
                                labels.append(str(item.get("label", "")) or str(item.get("rule_id", "")))
                            else:
                                labels.append(str(item))
                    else:
                        classes = params.get("classes", [])
                        if isinstance(classes, (list, tuple, set)):
                            labels = [str(c) for c in classes]
                    
                    target_desc = ", ".join(labels) or "activaciones"
                    duration = params.get("duration_sec")
                    msg = f"IGNORAR temporalmente: {target_desc}"
                    if duration:
                        msg += f" durante {duration}s"
                    summaries.append(msg)
                
                elif kind == "force_manual_level":
                    level = params.get("level")
                    if isinstance(level, str):
                        summaries.append(f"FORZAR modo de nivel: {level}")
                
                elif kind == "resume_level":
                    level = params.get("level")
                    if isinstance(level, str):
                        summaries.append(f"REANUDAR nivel anterior ({level})")
                
                elif kind == "show_message":
                    text = str(params.get("text", "")).strip()
                    if text:
                        summaries.append(f"NOTIFICAR en pantalla: '{text}'")
                    else:
                        summaries.append("Mostrar aviso visual de detección")

                elif kind == "take_snapshot":
                    label = str(params.get("label", "")).strip()
                    desc = f"GUARDAR FOTO técnica '{label}'" if label else "GUARDAR captura de imagen"
                    summaries.append(desc)

                elif kind == "send_plc":
                    preset_id = str(params.get("preset_id", ""))
                    preset_name = ""
                    if hasattr(self, "_plc_presets_cache"):
                        for preset in getattr(self, "_plc_presets_cache", []):
                            if str(preset.get("preset_id")) == preset_id:
                                preset_name = str(preset.get("name", ""))
                                break
                    
                    area = str(params.get("area", "M")).upper()
                    targets = params.get("targets")
                    loc_desc = f" [{preset_name}]" if preset_name else ""
                    
                    if isinstance(targets, list) and targets:
                        items_desc: list[str] = []
                        for item in targets:
                            if not isinstance(item, dict): continue
                            byte_idx = item.get("byte_index")
                            bit_idx = item.get("bit_index")
                            val = 1 if _ensure_bool(item.get("value", params.get("value", True))) else 0
                            if byte_idx is not None and bit_idx is not None:
                                items_desc.append(f"{area}{byte_idx}.{bit_idx} -> {val}")
                        
                        if items_desc:
                            summaries.append(f"COMUNICAR al PLC{loc_desc}: " + ", ".join(items_desc))
                            continue
                    
                    byte_idx = params.get("byte_index", params.get("byte"))
                    bit_idx = params.get("bit_index", params.get("bit"))
                    val = 1 if _ensure_bool(params.get("value", True)) else 0
                    if byte_idx is not None and bit_idx is not None:
                        summaries.append(f"COMUNICAR al PLC{loc_desc}: {area}{byte_idx}.{bit_idx} -> {val}")
                    else:
                        summaries.append(f"COMUNICAR al PLC{loc_desc}")
                
                else:
                    summaries.append(str(kind).upper())
            
            return "; ".join(summaries) if summaries else "(Sin acciones configuradas)"

        def _on_rule_export_pdf(self) -> None:
            if FPDF is None:
                if messagebox:
                    messagebox.showerror(
                        "Exportar PDF",
                        "No se puede exportar porque la librería 'fpdf' no está instalada.\n"
                        "Instálala con 'pip install fpdf2' y vuelve a intentarlo.",
                    )
                return

            self._load_rules_from_service()
            active_rules = [rule for rule in self._rules_payload if bool(rule.get("enabled", True))]
            if not active_rules:
                if messagebox:
                    messagebox.showinfo("Exportar PDF", "No hay reglas activas en este perfil para exportar.")
                return

            profile_id = self._current_profile_id or ""
            profile_info = self._profiles_cache.get(profile_id, {}) if hasattr(self, "_profiles_cache") else {}
            profile_name = str(profile_info.get("name", profile_id or "Perfil"))
            safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", profile_name).strip("_") or "perfil"
            default_filename = f"reglas_{safe_name}.pdf"

            filepath = filedialog.asksaveasfilename(
                parent=self.window,
                title="💾 Guardar reglas como PDF",
                defaultextension=".pdf",
                filetypes=[("Documento PDF", "*.pdf"), ("Todos los archivos", "*.*")],
                initialfile=default_filename,
            )
            if not filepath:
                return

            try:
                pdf = FPDF()
                pdf.set_auto_page_break(auto=True, margin=15)
                pdf.set_left_margin(15)
                pdf.set_right_margin(15)
                pdf.add_page()
                pdf.set_title(f"Configuracion de Reglas - {profile_name}")

                def _txt(text: object) -> str:
                    raw = str(text) if text is not None else ""
                    # ASCII clean for Latin-1 encoding
                    cleaned = raw.replace("•", "- ").replace("→", "->").replace("●", "[*]")
                    cleaned = cleaned.replace("©", "(c)").replace("™", "(tm)")
                    try:
                        return cleaned.encode("latin-1", "replace").decode("latin-1")
                    except Exception:  # noqa: BLE001
                        return cleaned

                content_width = max(40, pdf.w - pdf.l_margin - pdf.r_margin)

                def _get_tree_summary(node: dict[str, Any], depth: int = 0) -> str:
                    if not isinstance(node, dict):
                        return "-"
                    ntype = str(node.get("type", "")).lower()
                    neg = "NO " if node.get("negated") else ""
                    
                    if ntype == "group":
                        op_raw = str(node.get("operator", "and")).upper()
                        op_map = {"AND": " Y ademas ", "OR": " O bien "}
                        op = op_map.get(op_raw, f" {op_raw} ")
                        
                        children = node.get("children", [])
                        if not children:
                            return f"{neg}(Sin criterios configurados)"
                        summaries = [_get_tree_summary(c, depth + 1) for c in children if isinstance(c, dict)]
                        inner = op.join(summaries)
                        return f"{neg}({inner})"
                    
                    if ntype == "condition" or "condition" in node:
                        cond = node.get("condition")
                        if isinstance(cond, dict):
                            summary = self._summarize_condition(cond)
                            # Clarificadores para el árbol
                            if " entrada:" in summary: summary = summary.replace("Señal de entrada: ", "PLC: ")
                            return f"{neg}{summary}"
                    return "-"

                # Estilo de cabecera de página
                pdf.set_font("Helvetica", "B", 20)
                pdf.set_text_color(31, 139, 75)
                pdf.cell(content_width, 15, _txt("ESPECIFICACION DE REGLAS DE CONTROL"), ln=True, align="C")
                
                pdf.set_font("Helvetica", "B", 12)
                pdf.set_text_color(80, 80, 80)
                pdf.cell(content_width, 8, _txt(f"Perfil seleccionado: {profile_name}"), ln=True, align="C")
                pdf.set_font("Helvetica", "I", 9)
                pdf.cell(content_width, 6, _txt(f"Documento generado el {datetime.now().strftime('%d/%m/%Y a las %H:%M:%S')}"), ln=True, align="C")
                pdf.ln(10)

                sorted_rules = sorted(active_rules, key=lambda r: int(r.get("priority", 0)), reverse=True)
                for idx, rule in enumerate(sorted_rules, start=1):
                    name = rule.get("name", f"Regla {idx}")
                    description = str(rule.get("description", "")).strip()

                    # CABECERA DE REGLA
                    pdf.set_fill_color(240, 240, 240)
                    pdf.set_font("Helvetica", "B", 11)
                    pdf.set_text_color(0, 0, 0)
                    pdf.cell(content_width, 10, _txt(f" {idx}. OBJETIVO: {name.upper()}"), ln=True, fill=True)
                    
                    # DESCRIPCION HUMANA
                    if description:
                        pdf.set_font("Helvetica", "", 10)
                        pdf.set_text_color(60, 60, 60)
                        pdf.set_x(pdf.l_margin + 5)
                        clean_desc = description.replace("**", "").replace("*", "").strip()
                        pdf.multi_cell(content_width - 8, 5, _txt(clean_desc))
                        pdf.ln(1)

                    # LOGICA DE DISPARO
                    pdf.set_font("Helvetica", "B", 9)
                    pdf.set_text_color(29, 55, 97)
                    pdf.set_x(pdf.l_margin + 5)
                    pdf.cell(25, 7, _txt("CRITERIOS:"), border=0)
                    
                    pdf.set_font("Helvetica", "", 10)
                    pdf.set_text_color(0, 0, 0)
                    
                    tree = rule.get("condition_tree")
                    condition = rule.get("condition") if isinstance(rule.get("condition"), dict) else {}
                    
                    if tree and isinstance(tree, dict) and tree.get("children"):
                        logic_text = _get_tree_summary(tree)
                        if logic_text.startswith("("): logic_text = logic_text[1:-1]
                        # Indentar criterios complejos
                        pdf.set_x(pdf.l_margin + 30)
                        pdf.multi_cell(content_width - 32, 5, _txt(logic_text))
                    else:
                        pdf.set_x(pdf.l_margin + 30)
                        pdf.cell(0, 7, _txt(self._summarize_condition(condition)), ln=True)

                    # OBJETO/CLASE (si aplica)
                    class_name = condition.get("class_name", "")
                    if class_name:
                        pdf.set_font("Helvetica", "B", 8)
                        pdf.set_text_color(100, 100, 100)
                        pdf.set_x(pdf.l_margin + 30)
                        pdf.cell(0, 5, _txt(f"[Clase Vision: {class_name}]"), ln=True)

                    # RESPUESTA DEL SISTEMA
                    pdf.ln(1)
                    pdf.set_font("Helvetica", "B", 9)
                    pdf.set_text_color(106, 44, 0)
                    pdf.set_x(pdf.l_margin + 5)
                    pdf.cell(25, 7, _txt("RESPUESTA:"), border=0)
                    
                    pdf.set_font("Helvetica", "", 10)
                    pdf.set_text_color(0, 0, 0)
                    
                    actions_summary = self._summarize_actions(rule.get("actions"))
                    actions_list = [a.strip() for a in actions_summary.split(";") if a.strip()]
                    
                    pdf.set_x(pdf.l_margin + 30)
                    if not actions_list or actions_summary == "(Sin acciones)":
                        pdf.cell(0, 7, _txt("No se han definido acciones para esta regla."), ln=True)
                    else:
                        curr_y = pdf.get_y()
                        prefix = "- "
                        for i, action in enumerate(actions_list):
                            pdf.set_x(pdf.l_margin + 30)
                            pdf.multi_cell(content_width - 32, 5, _txt(f"{prefix}{action}"))
                    
                    pdf.ln(5)
                    # Linea de separacion elegante
                    pdf.set_draw_color(230, 230, 230)
                    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
                    pdf.ln(4)

                    if pdf.get_y() > 255:
                        pdf.add_page()

                pdf.output(filepath)
            except Exception as exc:  # noqa: BLE001
                if messagebox:
                    messagebox.showerror(
                        "Exportar PDF",
                        f"No se pudo guardar el PDF.\nDetalle: {exc}",
                    )
                return

            if messagebox:
                messagebox.showinfo(
                    "Exportar PDF",
                    f"Se exportaron {len(active_rules)} reglas activas a:\n{filepath}",
                )

        def _update_rules_status(self) -> None:
            total_rules = self._rules_total_count
            paused_rules = self._rules_paused_count
            if self._rules_monitoring_ready:
                active_rules = len(self._active_rule_ids.intersection(self._rules_by_id_cache.keys()))
            else:
                active_rules = 0
            new_text = f"Reglas: {total_rules} | Disparando: {active_rules} | Pausadas: {paused_rules}"
            if self.rule_status_var.get() != new_text:
                self.rule_status_var.set(new_text)

# ----------------------------------------------------------------------
# Diálogos auxiliares
# ----------------------------------------------------------------------

class _RuleEditorDialog:
    _condition_kind_labels: dict[str, str] = {
        CONDITION_KIND_VISION: "Detección de visión",
        CONDITION_KIND_PLC_BIT: "Lectura de PLC",
        CONDITION_KIND_RULE: "Disparo de regla",
    }
    _operator_options: tuple[tuple[str, str], ...] = (
        ("and", "Se cumplen todas (Y)"),
        ("or", "Se cumple cualquiera (O)"),
    )
    _info_section_bg = "#e3f6e0"
    _info_section_border = "#3a8b4b"
    _trigger_section_bg = "#d7e9ff"
    _trigger_section_border = "#5c82d1"
    _reaction_section_bg = "#ffe6d1"
    _reaction_section_border = "#d78233"

    def __init__(
        self,
        master: tk.Misc,
        available_classes: Sequence[str],
        payload: dict[str, object] | None = None,
        *,
        service: "SendToPLCService | None" = None,
    ) -> None:
        self.available_classes = tuple(available_classes)
        self._orig_payload = copy.deepcopy(payload) if payload else None
        self.result: dict[str, object] | None = None
        self._service = service
        self._orig_actions_cache: list[dict[str, object]] = []
        self._snapshot_dialog_payload: dict[str, object] | None = None
        self._message_dialog_payload: dict[str, object] | None = None
        self._plc_action_payload: dict[str, object] | None = None
        self._plc_presets_cache: list[dict[str, object]] = self._fetch_plc_presets()
        self._condition_kinds_by_label = {label: kind for kind, label in self._condition_kind_labels.items()}
        (
            self._plc_preset_labels,
            self._plc_preset_by_label,
            self._plc_preset_label_by_id,
        ) = self._build_preset_options()
        self._mute_trigger_choices: list[tuple[str, str]] = []
        self._selected_mute_triggers: set[str] = set()

        self.var_condition_kind = tk.StringVar(value=CONDITION_KIND_VISION)
        self.var_condition_kind_label = tk.StringVar(value=self._condition_kind_labels[CONDITION_KIND_VISION])

        # Campos condición visión
        self.var_class = tk.StringVar()
        self.var_detection_only = tk.BooleanVar(value=False)
        self.var_min_count = tk.IntVar(value=1)
        self.var_max_count = tk.StringVar(value="")
        self.var_min_area = tk.StringVar()
        self.var_max_area = tk.StringVar()
        self.var_area_unit = tk.StringVar(value="px")
        self.var_min_conf = tk.StringVar()
        self.var_window_sec = tk.IntVar(value=int(WINDOW_SHORT_SEC))
        self.var_sector = tk.StringVar()  # NUEVO: sector(es) separados por coma
        
        # Filtro de sectores (selector visual)
        self.var_sector_filter_mode = tk.StringVar(value="all")  # "all" o "selected"
        self.var_sector_eval_mode = tk.StringVar(value="aggregate")  # "aggregate" o "any"
        self._sector_checkboxes: dict[int, tk.BooleanVar] = {}
        self._available_sectors: list[int] = list(range(1, 11))  # Sectores 1-10 por defecto

        # Campos condición PLC
        self.var_plc_condition_preset = tk.StringVar()
        self.var_plc_condition_ip = tk.StringVar()
        self.var_plc_condition_area = tk.StringVar(value="M")
        self.var_plc_condition_rack = tk.IntVar(value=0)
        self.var_plc_condition_slot = tk.IntVar(value=2)
        self.var_plc_condition_db = tk.StringVar()
        self.var_plc_condition_byte = tk.IntVar(value=0)
        self.var_plc_condition_bit = tk.IntVar(value=0)
        self.var_plc_condition_expected = tk.StringVar(value="1")
        self.var_plc_condition_label = tk.StringVar()
        self.var_plc_manual_enabled = tk.BooleanVar(value=not self._plc_preset_labels)
        self.var_plc_debounce_ms = tk.IntVar(value=0)
        # Alias para la nueva UI compacta
        self.var_plc_byte = self.var_plc_condition_byte
        self.var_plc_bit = self.var_plc_condition_bit
        self.var_plc_expected = self.var_plc_condition_expected
        
        # Nuevos campos para PLC Numérico
        self.var_plc_type = tk.StringVar(value="bit")  # "bit" o "numeric"
        self.var_plc_numeric_address = tk.StringVar()  # ej: DB6.DBW0
        self.var_plc_numeric_type = tk.StringVar(value="WORD")
        self.var_plc_operator = tk.StringVar(value="=")
        self.var_plc_value1 = tk.StringVar()
        self.var_plc_value2 = tk.StringVar()
        
        self._plc_manual_row: int | None = None

        # Campos condición de Regla (meta-regla)
        self.var_rule_activation_only = tk.BooleanVar(value=True)
        self.var_rule_target = tk.StringVar()  # ID de regla a monitorear
        self.var_rule_target_label = tk.StringVar()
        self.var_rule_min_firings = tk.IntVar(value=1)
        self.var_rule_max_firings = tk.StringVar(value="")  # "" = sin límite
        self.var_rule_window_sec = tk.IntVar(value=60)
        self.var_rule_debounce_ms = tk.IntVar(value=0)  # 0 = sin debounce
        self.var_rule_cooldown_sec = tk.IntVar(value=0)  # 0 = sin cooldown
        self.var_rule_label = tk.StringVar()
        self._rule_target_choices: list[tuple[str, str]] = []  # [(rule_id, label), ...]
        self._rule_anchor_choices: list[tuple[str, str]] = []
        self._rule_until_choices: list[tuple[str, str]] = []

        # Opciones de disparo a nivel de regla
        self.var_trigger_mode = tk.StringVar(value="level")
        self.var_fire_debounce_ms = tk.IntVar(value=0)
        self.var_deactivation_hold_sec = tk.DoubleVar(value=0.0)

        # Campos temporalidad (para condiciones kind=rule)
        self.var_rule_temporal_enabled = tk.BooleanVar(value=False)
        self.var_rule_temporal_anchor = tk.StringVar()
        self.var_rule_temporal_anchor_label = tk.StringVar()
        self.var_rule_temporal_window_mode = tk.StringVar(value="duration")  # duration | until
        self.var_rule_temporal_window_sec = tk.IntVar(value=30)
        self.var_rule_temporal_until_rule = tk.StringVar()
        self.var_rule_temporal_until_label = tk.StringVar()
        self.var_rule_temporal_mode = tk.StringVar(value="any")  # any | none | count_gte
        self.var_rule_temporal_count = tk.IntVar(value=1)
        self.var_rule_temporal_min_interval = tk.IntVar(value=0)
        self.var_rule_temporal_one_shot = tk.BooleanVar(value=True)
        self.var_rule_temporal_preset = tk.StringVar(value="(sin plantilla)")
        self.var_rule_temporal_sustain_sec = tk.IntVar(value=3)

        # Accion mute_triggers: hasta regla
        self.var_block_until_rule = tk.StringVar()
        self._mute_until_choices: list[tuple[str, str]] = []
        self._mute_until_none_label = "-- sin cierre --"

        # Estado del constructor de condiciones
        self._condition_tree: dict[str, object] = _make_condition_group("and")
        self._editing_node_id: str | None = None
        self.var_root_operator = tk.StringVar(value="and")
        self.var_root_negated = tk.BooleanVar(value=False)
        self.var_condition_summary = tk.StringVar(value="Sin condiciones")
        self.var_condition_hint = tk.StringVar(
            value="Paso 1: agrega una condicion. Paso 2: edita a la derecha y guarda."
        )
        self._trigger_placeholder_active = False
        self._blink_save_job: str | None = None
        self._blink_state = False
        self._held_button: tk.Button | None = None
        self._rule_advanced_widgets: list[tk.Widget] = []
        self._rule_temporal_widgets: list[tk.Widget] = []

        self.window = tk.Toplevel(master)
        self.window.title("Editor de regla")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(True, True)
        # Ventana más ancha por defecto para dar más espacio a bloques coloreados
        self.window.geometry("1200x900")
        self.window.minsize(1100, 700)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self._build_ui()
        self._populate_from_payload(self._orig_payload)

    def show(self) -> dict[str, object] | None:
        self.window.wait_window()
        return self.result

    def _build_preset_options(self) -> tuple[tuple[str, ...], dict[str, dict[str, object]], dict[str, str]]:
        labels: list[str] = []
        by_label: dict[str, dict[str, object]] = {}
        label_by_id: dict[str, str] = {}
        seen: set[str] = set()
        for item in self._plc_presets_cache:
            if not isinstance(item, dict):
                continue
            preset_id = str(item.get("preset_id", "")).strip()
            display = str(item.get("name", "")).strip()
            label = display or preset_id
            if not label:
                continue
            base_label = label
            counter = 1
            while label in seen:
                counter += 1
                label = f"{base_label} ({counter})"
            seen.add(label)
            labels.append(label)
            by_label[label] = item
            if preset_id:
                label_by_id[preset_id] = label
        return tuple(labels), by_label, label_by_id

    def _build_ui(self) -> None:
        container = ttk.Frame(self.window)
        container.grid(row=0, column=0, sticky="nsew")
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)

        canvas = tk.Canvas(container, borderwidth=0, highlightthickness=0)
        vscroll = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vscroll.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)

        frame = ttk.Frame(canvas, padding=12)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(3, weight=1)
        inner_window = canvas.create_window((0, 0), window=frame, anchor="nw")

        # Mantener el ancho de los bloques coloreados al ancho visible del canvas
        def _on_canvas_width(event: object) -> None:
            try:
                canvas.itemconfigure(inner_window, width=canvas.winfo_width())
            except Exception:
                pass

        canvas.bind("<Configure>", _on_canvas_width)

        def _on_frame_configure(event):
            canvas.configure(scrollregion=canvas.bbox("all"))

        frame.bind("<Configure>", _on_frame_configure)

        def _on_mousewheel(event):
            # 1. Verificar que el evento pertenece a esta ventana
            try:
                if not self.window.winfo_exists():
                    return
                if event.widget and str(event.widget.winfo_toplevel()) != str(self.window):
                    return
            except Exception:
                return

            # 2. Impedir que el scroll se propague si estamos sobre un widget interno con scroll propio
            widget = event.widget
            if widget:
                try:
                    w_class = widget.winfo_class()
                    # Bloquear solo si es un widget de scroll (Lista o Texto)
                    if w_class in ("Listbox", "Text", "Treeview"):
                        return
                    # También si el padre o abuelo es un contenedor de scroll (como ScrolledText)
                    parent_id = widget.winfo_parent()
                    if parent_id:
                        parent = widget.nametowidget(parent_id)
                        if parent.winfo_class() in ("Listbox", "Text", "Treeview") or "scrolled" in str(parent).lower():
                            return
                except Exception:
                    pass

            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        # Usamos el despachador robusto compartido
        self.window.bind_all("<MouseWheel>", lambda e: _handle_mousewheel_event(e, canvas, self.window))
        self.window.bind("<Destroy>", lambda _: self.window.unbind_all("<MouseWheel>"))

        row = 0
        info_wrapper = tk.Frame(
            frame,
            background=self._info_section_bg,
            highlightbackground=self._info_section_border,
            highlightcolor=self._info_section_border,
            highlightthickness=2,
            bd=0,
        )
        info_wrapper.grid(row=row, column=0, columnspan=2, sticky="nsew")
        info_wrapper.columnconfigure(0, weight=1)

        info_header = tk.Label(
            info_wrapper,
            text="Datos generales de la regla",
            anchor="w",
            font=("TkDefaultFont", 10, "bold"),
            background=self._info_section_bg,
            foreground="#1f6632",
        )
        info_header.grid(row=0, column=0, sticky="we", padx=12, pady=(10, 0))

        info_frame = tk.Frame(info_wrapper, background=self._info_section_bg)
        info_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(6, 12))
        info_frame.columnconfigure(1, weight=1)

        self._label_with_info(info_frame, 0, 0, "Nombre:", "sendToPLC.rule_info.name", sticky="w")
        self.var_name = tk.StringVar(value="Nueva regla")
        ttk.Entry(info_frame, textvariable=self.var_name).grid(row=0, column=1, sticky="we", padx=(6, 0))

        self._label_with_info(
            info_frame,
            1,
            0,
            "Habilitada:",
            "sendToPLC.rule_info.enabled",
            sticky="w",
            pady=(6, 0),
        )
        self.var_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(info_frame, variable=self.var_enabled).grid(row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        self._label_with_info(
            info_frame,
            2,
            0,
            "Prioridad:",
            "sendToPLC.rule_info.priority",
            sticky="w",
            pady=(6, 0),
        )
        self.var_priority = tk.IntVar(value=0)
        ttk.Spinbox(info_frame, from_=-100, to=100, textvariable=self.var_priority, width=6).grid(
            row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        self._label_with_info(
            info_frame,
            3,
            0,
            "Tipo de regla:",
            "sendToPLC.rule_info.trigger_mode",
            sticky="w",
            pady=(6, 0),
        )
        trigger_frame = ttk.Frame(info_frame)
        trigger_frame.grid(row=3, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Radiobutton(
            trigger_frame,
            text="Evento (solo cuando aparece)",
            variable=self.var_trigger_mode,
            value="edge",
            command=self._on_trigger_mode_change,
        ).pack(side="left")
        ttk.Radiobutton(
            trigger_frame,
            text="Estado (mientras se mantiene)",
            variable=self.var_trigger_mode,
            value="level",
            command=self._on_trigger_mode_change,
        ).pack(side="left", padx=(10, 0))
        ttk.Label(
            info_frame,
            text="Ej: Reset/Soldadura/Mancha = Evento. Bloqueo continuo = Estado.",
            foreground="gray",
        ).grid(row=4, column=1, sticky="w", padx=(6, 0))

        self._label_with_info(
            info_frame,
            5,
            0,
            "Debounce disparo (ms):",
            "sendToPLC.rule_info.fire_debounce_ms",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Spinbox(info_frame, from_=0, to=10000, textvariable=self.var_fire_debounce_ms, width=8).grid(
            row=5, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        self._label_with_info(
            info_frame,
            6,
            0,
            "Retardo apagado (s):",
            "sendToPLC.rule_info.deactivation_hold_sec",
            sticky="w",
            pady=(6, 0),
        )
        self.spin_deactivation_hold_sec = ttk.Spinbox(
            info_frame,
            from_=0,
            to=3600,
            increment=0.5,
            textvariable=self.var_deactivation_hold_sec,
            width=8,
        )
        self.spin_deactivation_hold_sec.grid(row=6, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self.lbl_deactivation_hold_hint = ttk.Label(
            info_frame,
            text="Solo para reglas de Estado. 0 = desactivacion inmediata.",
            foreground="gray",
        )
        self.lbl_deactivation_hold_hint.grid(row=7, column=1, sticky="w", padx=(6, 0))

        self._label_with_info(
            info_frame,
            8,
            0,
            "Descripción:",
            "sendToPLC.rule_info.description",
            sticky="nw",
            pady=(6, 0),
        )
        if ScrolledText is not None:
            self.txt_description = ScrolledText(info_frame, height=4, wrap="word")
        else:
            self.txt_description = tk.Text(info_frame, height=4, wrap="word")  # type: ignore[assignment]
        self.txt_description.grid(row=8, column=1, sticky="nsew", padx=(6, 0), pady=(6, 0))
        info_frame.rowconfigure(8, weight=1)

        row += 1
        ttk.Separator(frame).grid(row=row, column=0, columnspan=2, sticky="we", pady=10)
        row += 1

        # NUEVO: Resumen visible de la regla
        summary_wrapper = tk.Frame(
            frame,
            background="#FFF8E1",
            highlightbackground="#FFE082",
            highlightcolor="#FFE082",
            highlightthickness=2,
            bd=0,
        )
        summary_wrapper.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=(0, 10))
        summary_wrapper.columnconfigure(0, weight=1)

        self.var_rule_summary = tk.StringVar(value="Esta regla: (añade condiciones y acciones)")
        self.lbl_rule_summary = tk.Label(
            summary_wrapper,
            textvariable=self.var_rule_summary,
            anchor="w",
            wraplength=860,
            justify="left",
            font=("Segoe UI", 10, "bold"),
            background="#FFF8E1",
            foreground="#5D4037",
            padx=12,
            pady=8,
        )
        self.lbl_rule_summary.grid(row=0, column=0, sticky="we")

        row += 1

        trigger_wrapper = tk.Frame(
            frame,
            background=self._trigger_section_bg,
            highlightbackground=self._trigger_section_border,
            highlightcolor=self._trigger_section_border,
            highlightthickness=2,
            bd=0,
        )
        trigger_wrapper.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
        trigger_wrapper.columnconfigure(0, weight=1)
        trigger_wrapper.rowconfigure(1, weight=1)
        frame.rowconfigure(row, weight=1)

        trigger_header = tk.Label(
            trigger_wrapper,
            text="Condiciones que deben cumplirse",
            anchor="w",
            font=("TkDefaultFont", 10, "bold"),
            background=self._trigger_section_bg,
            foreground="#1d3761",
        )
        trigger_header.grid(row=0, column=0, sticky="we", padx=12, pady=(10, 0))

        triggers_frame = tk.Frame(trigger_wrapper, background=self._trigger_section_bg)
        triggers_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(6, 12))
        triggers_frame.columnconfigure(0, weight=1)
        triggers_frame.rowconfigure(0, weight=1)

        trigger_body = ttk.Frame(triggers_frame)
        trigger_body.grid(row=0, column=0, sticky="nsew")
        # Mantener ancho equilibrado entre lista y detalle y fijar mínimo para que no se pliegue
        trigger_body.columnconfigure(0, weight=1, uniform="trigger_cols")
        trigger_body.columnconfigure(1, weight=1, uniform="trigger_cols", minsize=420)
        trigger_body.rowconfigure(0, weight=1)

        builder_container = ttk.Frame(trigger_body)
        builder_container.grid(row=0, column=0, sticky="nsew")
        builder_container.columnconfigure(0, weight=1)
        builder_container.rowconfigure(0, weight=1)
        self._build_condition_builder(builder_container, 0)

        editor_wrapper = ttk.Labelframe(trigger_body, text="Detalle de condicion")
        editor_wrapper.grid(row=0, column=1, sticky="nsew", padx=(12, 0))
        editor_wrapper.columnconfigure(0, weight=1)
        editor_wrapper.rowconfigure(1, weight=1)
        ttk.Label(
            editor_wrapper,
            text='Selecciona una condicion o usa "Agregar" para empezar.',
            foreground="#555555",
            wraplength=360,
        ).grid(row=0, column=0, sticky="w")

        self._trigger_content_holder = ttk.Frame(editor_wrapper)
        self._trigger_content_holder.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        self._trigger_content_holder.columnconfigure(0, weight=1)
        
        # NUEVO: Actionable Empty State (Reemplaza al canvas de rayas)
        self._trigger_placeholder_frame = tk.Frame(
            self._trigger_content_holder,
            bg="#fdfdfd",
            padx=20,
            pady=30,
            highlightbackground="#e0e0e0",
            highlightthickness=1
        )
        self._trigger_placeholder_frame.grid(row=0, column=0, sticky="nsew", pady=10)
        self._trigger_placeholder_frame.columnconfigure(0, weight=1)

        tk.Label(
            self._trigger_placeholder_frame,
            text="¿Qué debe pasar para activar esta regla?",
            font=("Segoe UI", 12, "bold"),
            bg="#fdfdfd",
            fg="#1565C0"
        ).pack(pady=(0, 8))
        
        tk.Label(
            self._trigger_placeholder_frame,
            text="Elige cómo quieres detectar el evento:",
            font=("Segoe UI", 10),
            bg="#fdfdfd",
            fg="#555555"
        ).pack(pady=(0, 15))

        empty_btn_frame = tk.Frame(self._trigger_placeholder_frame, bg="#fdfdfd")
        empty_btn_frame.pack()
        
        # Botón Visión con descripción
        vision_frame = tk.Frame(empty_btn_frame, bg="#fdfdfd")
        vision_frame.pack(side="left", padx=8)
        tk.Button(
            vision_frame,
            text="Detectar con cámara",
            command=lambda: self._on_condition_add(CONDITION_KIND_VISION),
            bg="#BBDEFB",
            activebackground="#90CAF9",
            padx=12,
            pady=8,
            font=("Segoe UI", 9, "bold"),
            relief="raised",
            cursor="hand2"
        ).pack()
        tk.Label(
            vision_frame,
            text="Manchas, soldaduras...",
            font=("Segoe UI", 8),
            bg="#fdfdfd",
            fg="#777777"
        ).pack(pady=(2, 0))

        # Botón PLC con descripción
        plc_frame = tk.Frame(empty_btn_frame, bg="#fdfdfd")
        plc_frame.pack(side="left", padx=8)
        tk.Button(
            plc_frame,
            text="Señal del PLC",
            command=lambda: self._on_condition_add(CONDITION_KIND_PLC_BIT),
            bg="#C8E6C9",
            activebackground="#A5D6A7",
            padx=12,
            pady=8,
            font=("Segoe UI", 9, "bold"),
            relief="raised",
            cursor="hand2"
        ).pack()
        tk.Label(
            plc_frame,
            text="Sensores, botones...",
            font=("Segoe UI", 8),
            bg="#fdfdfd",
            fg="#777777"
        ).pack(pady=(2, 0))

        # Botón Regla con descripción
        rule_frame = tk.Frame(empty_btn_frame, bg="#fdfdfd")
        rule_frame.pack(side="left", padx=8)
        tk.Button(
            rule_frame,
            text="Otra regla se activó",
            command=lambda: self._on_condition_add(CONDITION_KIND_RULE),
            bg="#E1BEE7",
            activebackground="#CE93D8",
            padx=12,
            pady=8,
            font=("Segoe UI", 9, "bold"),
            relief="raised",
            cursor="hand2"
        ).pack()
        tk.Label(
            rule_frame,
            text="Encadenar reglas",
            font=("Segoe UI", 8),
            bg="#fdfdfd",
            fg="#777777"
        ).pack(pady=(2, 0))

        self._trigger_content_holder.rowconfigure(0, weight=1)

        self._build_condition_frames(self._trigger_content_holder)
        self._toggle_condition_frames()
        self._show_trigger_placeholder(True)
        # Evitar que la rueda del ratón cambie selección de los combobox
        self._disable_scroll_on_comboboxes(self.window)

        row += 1

        reaction_wrapper = tk.Frame(
            frame,
            background=self._reaction_section_bg,
            highlightbackground=self._reaction_section_border,
            highlightcolor=self._reaction_section_border,
            highlightthickness=2,
            bd=0,
        )
        reaction_wrapper.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=(12, 0))
        reaction_wrapper.columnconfigure(0, weight=1)
        reaction_wrapper.rowconfigure(1, weight=1)
        frame.rowconfigure(row, weight=1)

        reaction_header = tk.Label(
            reaction_wrapper,
            text="Reacciones automáticas a ejecutar",
            anchor="w",
            font=("TkDefaultFont", 10, "bold"),
            background=self._reaction_section_bg,
            foreground="#6a2c00",
        )
        reaction_header.grid(row=0, column=0, sticky="we", padx=12, pady=(10, 0))

        reactions_frame = tk.Frame(reaction_wrapper, background=self._reaction_section_bg)
        reactions_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(6, 12))
        reactions_frame.columnconfigure(1, weight=1)
        reactions_frame.rowconfigure(0, weight=1)

        self.var_block = tk.BooleanVar(value=False)
        self._check_with_info(
            reactions_frame,
            0,
            0,
            "Deshabilitar trigger(s):",
            self.var_block,
            "sendToPLC.actions.mute_triggers",
            sticky="w",
            command=self._on_mute_toggle,
        )
        block_frame = ttk.Frame(reactions_frame)
        block_frame.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        block_frame.columnconfigure(0, weight=1)
        block_frame.rowconfigure(0, weight=1)

        # Lista de normas con checkbox individuales (en vez de multiselección con Ctrl)
        self._mute_checks_canvas = tk.Canvas(block_frame, highlightthickness=0, background=self._reaction_section_bg)
        self._mute_checks_canvas.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(block_frame, orient="vertical", command=self._mute_checks_canvas.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self._mute_checks_canvas.configure(yscrollcommand=scroll.set)
        self._mute_checks_inner = ttk.Frame(self._mute_checks_canvas)
        self._mute_checks_window = self._mute_checks_canvas.create_window((0, 0), window=self._mute_checks_inner, anchor="nw")

        def _on_canvas_configure(event: object) -> None:
            try:
                self._mute_checks_canvas.configure(scrollregion=self._mute_checks_canvas.bbox("all"))
                self._mute_checks_canvas.itemconfigure(self._mute_checks_window, width=self._mute_checks_canvas.winfo_width())
            except Exception:
                pass

        self._mute_checks_inner.bind("<Configure>", _on_canvas_configure)
        self._mute_checks_canvas.bind("<Configure>", _on_canvas_configure)
        self._mute_check_vars: dict[str, tk.BooleanVar] = {}
        controls = ttk.Frame(block_frame)
        controls.grid(row=1, column=0, columnspan=2, sticky="we", pady=(4, 0))
        controls.columnconfigure(0, weight=1)
        ttk.Button(controls, text="Refrescar", command=self._refresh_mute_triggers).grid(row=0, column=0, sticky="w")
        ttk.Button(controls, text="Limpiar selección", command=self._clear_mute_selection).grid(
            row=0, column=1, sticky="e", padx=(6, 0)
        )

        self._label_with_info(
            reactions_frame,
            1,
            0,
            "Duración bloqueo (s):",
            "sendToPLC.actions.mute_duration",
            sticky="w",
            pady=(6, 0),
        )
        self.var_block_duration = tk.IntVar(value=0)
        self.spin_block_duration = ttk.Spinbox(
            reactions_frame, from_=0, to=3600, textvariable=self.var_block_duration, width=8
        )
        self.spin_block_duration.grid(row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        self._label_with_info(
            reactions_frame,
            2,
            0,
            "Hasta regla:",
            "sendToPLC.actions.mute_until",
            sticky="w",
            pady=(6, 0),
        )
        self.combo_block_until = ttk.Combobox(
            reactions_frame,
            textvariable=self.var_block_until_rule,
            state="readonly",
            values=[],
            width=28,
        )
        self.combo_block_until.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self.combo_block_until.bind("<<ComboboxSelected>>", lambda *_: self._on_mute_until_change())
        ttk.Label(
            reactions_frame,
            text="Si eliges 'Hasta regla', la duracion se ignora.",
            foreground="gray",
        ).grid(row=3, column=1, sticky="w", padx=(6, 0), pady=(0, 4))

        ttk.Separator(reactions_frame, orient="horizontal").grid(
            row=4, column=0, columnspan=2, sticky="we", pady=(10, 6)
        )

        self._label_with_info(
            reactions_frame,
            5,
            0,
            "Acciones (tras condición):",
            "sendToPLC.actions.extra_actions",
            sticky="w",
            columnspan=2,
        )
        buttons_frame = ttk.Frame(reactions_frame)
        buttons_frame.grid(row=6, column=0, columnspan=2, sticky="we", pady=(6, 0))
        for col in range(3):
            buttons_frame.columnconfigure(col, weight=1)

        self.btn_add_snapshot = ttk.Button(buttons_frame, text="Añadir captura", command=self._on_rule_add_snapshot)
        self.btn_add_snapshot.grid(row=0, column=0, padx=4, pady=4, sticky="nsew")

        self.btn_add_message = ttk.Button(buttons_frame, text="Añadir mensaje", command=self._on_rule_add_message)
        self.btn_add_message.grid(row=0, column=1, padx=4, pady=4, sticky="nsew")

        self.btn_add_plc = ttk.Button(buttons_frame, text="Añadir acción PLC", command=self._on_rule_add_plc)
        self.btn_add_plc.grid(row=0, column=2, padx=4, pady=4, sticky="nsew")

        # Panel de acciones configuradas
        actions_frame = ttk.Frame(reactions_frame)
        actions_frame.grid(row=7, column=0, columnspan=2, sticky="nsew", pady=(6, 0))
        actions_frame.columnconfigure(0, weight=1)
        actions_frame.rowconfigure(0, weight=1)

        self.list_actions = tk.Listbox(actions_frame, height=4, exportselection=False)
        self.list_actions.grid(row=0, column=0, sticky="nsew")
        scroll_actions = ttk.Scrollbar(actions_frame, orient="vertical", command=self.list_actions.yview)
        scroll_actions.grid(row=0, column=1, sticky="ns")
        self.list_actions.configure(yscrollcommand=scroll_actions.set)

        actions_btns = ttk.Frame(actions_frame)
        actions_btns.grid(row=1, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(actions_btns, text="📝 Editar", command=self._on_action_edit).grid(row=0, column=0, padx=4)
        ttk.Button(actions_btns, text="🗑 Borrar", command=self._on_action_delete).grid(row=0, column=1, padx=4)

        # Datos del listado de acciones configuradas
        self._actions_list_data: list[dict[str, object]] = []

        row += 1
        button_bar = ttk.Frame(frame)
        button_bar.grid(row=row, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(button_bar, text="Cancelar", command=self._on_cancel).grid(row=0, column=0, padx=4)
        ttk.Button(button_bar, text="Guardar", command=self._on_accept).grid(row=0, column=1, padx=4)

        self._refresh_mute_triggers()
        self._refresh_actions_list()

    def _get_enabled_triggers(self) -> list[tuple[str, str]]:
        if self._service is not None:
            try:
                rules = self._service.get_rules_payload()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("No se pudieron cargar triggers habilitados: %s", exc)
                rules = []
            seen: set[str] = set()
            result: list[tuple[str, str]] = []
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                if not bool(rule.get("enabled", True)):
                    continue
                rule_id = str(rule.get("rule_id", ""))
                name = str(rule.get("name", "")) or "Regla"
                label = f"{name} [{rule_id[:6]}]" if rule_id else name
                if rule_id and rule_id in seen:
                    continue
                seen.add(rule_id)
                result.append((rule_id or name, label))
            return result
        return [(str(item), str(item)) for item in self.available_classes]

    def _refresh_mute_triggers(self) -> None:
        self._mute_trigger_choices = self._get_enabled_triggers()
        # Reconstruir checkboxes
        for child in self._mute_checks_inner.winfo_children():
            child.destroy()
        self._mute_check_vars.clear()
        for idx, (rule_id, label) in enumerate(self._mute_trigger_choices):
            var = tk.BooleanVar(value=rule_id in self._selected_mute_triggers)
            self._mute_check_vars[rule_id] = var
            chk = ttk.Checkbutton(
                self._mute_checks_inner,
                text=label,
                variable=var,
                command=lambda rid=rule_id: self._on_mute_checkbox_change(rid),
            )
            chk.grid(row=idx, column=0, sticky="w", pady=1)
        self._restore_mute_selection()
        self._mute_until_choices = self._mute_trigger_choices
        if hasattr(self, "combo_block_until"):
            values = [self._mute_until_none_label, *[label for _, label in self._mute_until_choices]]
            self.combo_block_until.configure(values=values)
            current = self.combo_block_until.get()
            if not current or current not in values:
                self.combo_block_until.set(self._mute_until_none_label)
            self._on_mute_until_change()

    def _restore_mute_selection(self) -> None:
        for rule_id, var in self._mute_check_vars.items():
            try:
                var.set(rule_id in self._selected_mute_triggers)
            except Exception:
                continue

    def _on_mute_toggle(self) -> None:
        if self.var_block.get():
            self._refresh_mute_triggers()

    def _on_mute_checkbox_change(self, rule_id: str) -> None:
        try:
            is_checked = bool(self._mute_check_vars.get(rule_id, tk.BooleanVar()).get())
        except Exception:
            is_checked = False
        if is_checked:
            self._selected_mute_triggers.add(rule_id)
        else:
            self._selected_mute_triggers.discard(rule_id)

    def _on_mute_until_change(self) -> None:
        label = str(self.combo_block_until.get() or "").strip()
        if not label or label == self._mute_until_none_label:
            try:
                self.spin_block_duration.configure(state="normal")
            except Exception:
                pass
            return
        try:
            self.var_block_duration.set(0)
        except Exception:
            pass
        try:
            self.spin_block_duration.configure(state="disabled")
        except Exception:
            pass

    def _clear_mute_selection(self) -> None:
        self._selected_mute_triggers = set()
        for var in self._mute_check_vars.values():
            try:
                var.set(False)
            except Exception:
                continue

    def _get_selected_mute_triggers(self) -> list[dict[str, str]]:
        selected: list[dict[str, str]] = []
        for rule_id, label in self._mute_trigger_choices:
            if rule_id in self._selected_mute_triggers:
                selected.append({"rule_id": rule_id, "label": label})
        return selected

    def _add_info_icon(self, parent: tk.Widget, row: int, column: int, key: str) -> None:
        if InfoIcon is not None:
            icon = InfoIcon(parent, key)
            icon.grid(row=row, column=column, sticky="e", padx=(0, 2), pady=(6 if row > 0 else 0, 0))
            return
        lbl = ttk.Label(parent, text="i", foreground="#2196F3", cursor="hand2")
        # El padding horizontal ayuda a separarlo del texto del label pero cerca para indicar que es de él
        lbl.grid(row=row, column=column, sticky="e", padx=(0, 2), pady=(6 if row > 0 else 0, 0))
        _Tooltip(lbl, key)

    def _label_with_info(
        self,
        parent: tk.Widget,
        row: int,
        column: int,
        text: str,
        key: str,
        *,
        sticky: str = "w",
        pady: int | tuple[int, int] = 0,
        padx: int | tuple[int, int] = 0,
        columnspan: int = 1,
        **label_kwargs: object,
    ) -> ttk.Frame:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=column, sticky=sticky, pady=pady, padx=padx, columnspan=columnspan)
        ttk.Label(frame, text=text, **label_kwargs).pack(side="left")
        if InfoIcon is not None:
            InfoIcon(frame, key).pack(side="left", padx=(4, 0))
        else:
            lbl = ttk.Label(frame, text="i", foreground="#2196F3", cursor="hand2")
            lbl.pack(side="left", padx=(4, 0))
            _Tooltip(lbl, key)
        return frame

    def _disable_scroll_on_comboboxes(self, root: tk.Misc) -> None:
        """Evita que la rueda del ratón cambie la selección de los Combobox."""
        def _block_scroll(event: tk.Event) -> str:
            return "break"

        try:
            widgets = root.winfo_children()
        except Exception:
            return

        for w in widgets:
            # Recorrer hijos
            self._disable_scroll_on_comboboxes(w)
            try:
                from tkinter import ttk as _ttk
            except Exception:
                _ttk = None
            try:
                if _ttk is not None and isinstance(w, _ttk.Combobox):
                    w.bind("<MouseWheel>", _block_scroll, add=True)
                    continue
            except Exception:
                pass
            try:
                if w.winfo_class() == "TCombobox":
                    w.bind("<MouseWheel>", _block_scroll, add=True)
            except Exception:
                pass

    def _check_with_info(
        self,
        parent: tk.Widget,
        row: int,
        column: int,
        text: str,
        variable: tk.Variable,
        key: str,
        *,
        sticky: str = "w",
        pady: int | tuple[int, int] = 0,
        padx: int | tuple[int, int] = 0,
        columnspan: int = 1,
        **check_kwargs: object,
    ) -> ttk.Frame:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=column, sticky=sticky, pady=pady, padx=padx, columnspan=columnspan)
        ttk.Checkbutton(frame, text=text, variable=variable, **check_kwargs).pack(side="left")
        if InfoIcon is not None:
            InfoIcon(frame, key).pack(side="left", padx=(4, 0))
        else:
            lbl = ttk.Label(frame, text="i", foreground="#2196F3", cursor="hand2")
            lbl.pack(side="left", padx=(4, 0))
            _Tooltip(lbl, key)
        return frame

    def _build_condition_frames(self, parent: ttk.Frame) -> None:
        row = 0
        self._condition_frames_row = row

        # Condición de visión -------------------------------------------------
        self.frame_condition_vision = ttk.Labelframe(parent, text="Condición de visión")
        self.frame_condition_vision.grid(row=row, column=0, columnspan=2, sticky="nsew")
        self.frame_condition_vision.columnconfigure(1, weight=1)

        self._label_with_info(
            self.frame_condition_vision,
            0,
            0,
            "Clase condición:",
            "sendToPLC.vision.class_condition",
            sticky="w",
        )
        self.combo_class = ttk.Combobox(
            self.frame_condition_vision,
            textvariable=self.var_class,
            values=("", *self.available_classes),
            state="readonly",
        )
        self.combo_class.grid(row=0, column=1, sticky="we", padx=(6, 0))

        # Modo simple/avanzado
        self._label_with_info(
            self.frame_condition_vision,
            1,
            0,
            "Modo:",
            "sendToPLC.vision.detection_only",
            sticky="w",
            pady=(8, 4),
        )
        mode_frame = ttk.Frame(self.frame_condition_vision)
        mode_frame.grid(row=1, column=1, sticky="w", padx=(6, 0), pady=(8, 4))
        ttk.Radiobutton(
            mode_frame,
            text="Básico (solo presencia)",
            variable=self.var_detection_only,
            value=True,
            command=self._on_detection_only_toggle,
        ).pack(side="left")
        ttk.Radiobutton(
            mode_frame,
            text="Avanzado (filtros)",
            variable=self.var_detection_only,
            value=False,
            command=self._on_detection_only_toggle,
        ).pack(side="left", padx=(10, 0))

        # Frame contenedor para los campos avanzados (se oculta si detection_only está activo)
        self.frame_vision_advanced = ttk.Frame(self.frame_condition_vision)
        self.frame_vision_advanced.grid(row=2, column=0, columnspan=2, sticky="nsew")
        self.frame_vision_advanced.columnconfigure(1, weight=1)

        self._label_with_info(
            self.frame_vision_advanced,
            0,
            0,
            "Mín. apariciones:",
            "sendToPLC.vision.min_count",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Spinbox(
            self.frame_vision_advanced,
            from_=0,
            to=1000,
            textvariable=self.var_min_count,
            width=6,
        ).grid(row=0, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        self._label_with_info(
            self.frame_vision_advanced,
            1,
            0,
            "Máx. apariciones (vacío = sin límite):",
            "sendToPLC.vision.max_count",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Entry(self.frame_vision_advanced, textvariable=self.var_max_count, width=10).grid(
            row=1,
            column=1,
            sticky="w",
            padx=(6, 0),
            pady=(6, 0),
        )

        self._label_with_info(
            self.frame_vision_advanced,
            2,
            0,
            "Área mínima:",
            "sendToPLC.vision.min_area",
            sticky="w",
            pady=(6, 0),
        )
        frame_area_min = ttk.Frame(self.frame_vision_advanced)
        frame_area_min.grid(row=2, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        frame_area_min.columnconfigure(0, weight=1)
        ttk.Entry(frame_area_min, textvariable=self.var_min_area, width=10).grid(row=0, column=0, sticky="we")

        self._label_with_info(
            self.frame_vision_advanced,
            3,
            0,
            "Área máxima:",
            "sendToPLC.vision.max_area",
            sticky="w",
            pady=(6, 0),
        )
        frame_area_max = ttk.Frame(self.frame_vision_advanced)
        frame_area_max.grid(row=3, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        frame_area_max.columnconfigure(0, weight=1)
        ttk.Entry(frame_area_max, textvariable=self.var_max_area, width=10).grid(row=0, column=0, sticky="we")

        self._label_with_info(
            self.frame_vision_advanced,
            4,
            0,
            "Unidad área:",
            "sendToPLC.vision.area_unit",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Combobox(
            self.frame_vision_advanced,
            textvariable=self.var_area_unit,
            values=("px", "cm"),
            state="readonly",
            width=8,
        ).grid(row=4, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        self._label_with_info(
            self.frame_vision_advanced,
            5,
            0,
            "Conf. mínima:",
            "sendToPLC.vision.min_conf",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Entry(self.frame_vision_advanced, textvariable=self.var_min_conf, width=10).grid(
            row=5,
            column=1,
            sticky="w",
            padx=(6, 0),
            pady=(6, 0),
        )

        self._label_with_info(
            self.frame_vision_advanced,
            6,
            0,
            "Ventana de análisis (s):",
            "sendToPLC.vision.window_sec",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Spinbox(
            self.frame_vision_advanced,
            from_=1,
            to=600,
            textvariable=self.var_window_sec,
            width=8,
        ).grid(row=6, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        # Opciones de sector (opcional)
        sector_wrapper = ttk.Labelframe(self.frame_condition_vision, text="Sectores (opcional)")
        sector_wrapper.grid(row=3, column=0, columnspan=2, sticky="we", pady=(8, 0))
        sector_wrapper.columnconfigure(0, weight=1)

        mode_frame = ttk.Frame(sector_wrapper)
        mode_frame.grid(row=0, column=0, sticky="w", pady=(2, 4))
        ttk.Radiobutton(
            mode_frame,
            text="Todos los sectores",
            variable=self.var_sector_filter_mode,
            value="all",
            command=self._on_sector_mode_change,
        ).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            mode_frame,
            text="Solo sectores seleccionados:",
            variable=self.var_sector_filter_mode,
            value="selected",
            command=self._on_sector_mode_change,
        ).grid(row=0, column=1, sticky="w", padx=(12, 0))

        self._sector_checkboxes_frame = ttk.Frame(sector_wrapper)
        self._sector_checkboxes_frame.grid(row=1, column=0, sticky="w", pady=(0, 4))
        self._build_sector_checkboxes()

        eval_frame = ttk.Frame(sector_wrapper)
        eval_frame.grid(row=2, column=0, sticky="w", pady=(4, 4))

        lbl_eval = ttk.Label(eval_frame, text="Cómo contar detecciones:")
        lbl_eval.grid(row=0, column=0, sticky="w", padx=(0, 4))

        lbl_help_eval = ttk.Label(eval_frame, text="ℹ️", foreground="#2196F3", cursor="hand2")
        lbl_help_eval.grid(row=0, column=1, sticky="w", padx=(0, 8))
        lbl_help_eval.bind(
            "<Button-1>",
            lambda _: messagebox.showinfo(
                "Ayuda: Evaluación de sectores",
                "• Sumar sectores: Suma total de detecciones en todos los sectores seleccionados.\n"
                "• Por sector: Evalúa la condición para cada sector de forma independiente.\n\n"
                "Ejemplo 'Mín. 2':\n"
                "- Sumar: 1 en S1 + 1 en S2 = 2 → CUMPLE.\n"
                "- Por sector: Evalúa si S1 tiene 2 O si S2 tiene 2. Aquí → NO CUMPLE.",
            ),
        )

        rb_aggregate = ttk.Radiobutton(
            eval_frame,
            text="Sumar sectores",
            variable=self.var_sector_eval_mode,
            value="aggregate",
        )
        rb_aggregate.grid(row=0, column=1, sticky="w")

        rb_any = ttk.Radiobutton(
            eval_frame,
            text="Por sector",
            variable=self.var_sector_eval_mode,
            value="any",
        )
        rb_any.grid(row=0, column=2, sticky="w", padx=(12, 0))

        help_frame = ttk.Frame(sector_wrapper)
        help_frame.grid(row=3, column=0, sticky="w", pady=(0, 4))
        ttk.Label(
            help_frame,
            text="Sumar: S1=2 + S2=1 = 3 detecciones  •  Por sector: S1=2 y S2=1 NO suma, evalúa cada uno",
            font=("Segoe UI", 8),
            foreground="#666666",
        ).grid(row=0, column=0, sticky="w")

        # Condición PLC -------------------------------------------------------
        self.frame_condition_plc = ttk.Labelframe(parent, text="Condición PLC")
        self.frame_condition_plc.grid(row=row, column=0, columnspan=2, sticky="nsew")
        self.frame_condition_plc.columnconfigure(1, weight=1)

        # Header moderno con icono y resumen
        header_plc = ttk.Frame(self.frame_condition_plc)
        header_plc.grid(row=0, column=0, columnspan=2, sticky="we", pady=(2, 8))
        header_plc.columnconfigure(1, weight=1)
        ttk.Label(header_plc, text="⚡ PLC", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        self.var_plc_quick_summary = tk.StringVar(value="Selecciona preset o modo manual")
        ttk.Label(header_plc, textvariable=self.var_plc_quick_summary, foreground="#555").grid(row=0, column=1, sticky="e")

        row_plc = 1
        self._label_with_info(
            self.frame_condition_plc,
            row_plc,
            0,
            "Preset:",
            "sendToPLC.plc.preset",
            sticky="w",
        )
        self.combo_plc_condition_preset = ttk.Combobox(
            self.frame_condition_plc,
            textvariable=self.var_plc_condition_preset,
            values=self._plc_preset_labels,
            state="readonly" if self._plc_preset_labels else "normal",
        )
        self.combo_plc_condition_preset.grid(row=row_plc, column=1, sticky="we", padx=(6, 0))
        self.combo_plc_condition_preset.bind("<<ComboboxSelected>>", lambda *_: self._on_plc_preset_change())

        row_plc += 1
        self._label_with_info(
            self.frame_condition_plc,
            row_plc,
            0,
            "Modo:",
            "sendToPLC.plc.mode",
            sticky="w",
            pady=(6, 0),
        )
        plc_mode_frame = ttk.Frame(self.frame_condition_plc)
        plc_mode_frame.grid(row=row_plc, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self.rb_plc_use_preset = ttk.Radiobutton(
            plc_mode_frame,
            text="Usar preset",
            variable=self.var_plc_manual_enabled,
            value=False,
            command=lambda: (self._toggle_plc_manual_section(), self._update_plc_summary()),
        )
        self.rb_plc_use_preset.pack(side="left")
        self.rb_plc_manual = ttk.Radiobutton(
            plc_mode_frame,
            text="Manual",
            variable=self.var_plc_manual_enabled,
            value=True,
            command=lambda: (self._toggle_plc_manual_section(), self._update_plc_summary()),
        )
        self.rb_plc_manual.pack(side="left", padx=(10, 0))
        if not self._plc_preset_labels:
            self.rb_plc_use_preset.configure(state="disabled")

        row_plc += 1
        self._plc_manual_row = row_plc
        self.frame_plc_manual = ttk.Frame(self.frame_condition_plc)
        self.frame_plc_manual.columnconfigure(1, weight=1)
        # Grid del contenedor manual en la fila correspondiente del panel PLC
        self.frame_plc_manual.grid(row=row_plc, column=0, columnspan=2, sticky="nsew")

        self._label_with_info(
            self.frame_plc_manual,
            0,
            0,
            "Byte/Bit/Valor:",
            "sendToPLC.plc.byte_bit_value",
            sticky="w",
            pady=(6, 0),
        )
        inline_frame = ttk.Frame(self.frame_plc_manual)
        inline_frame.grid(row=0, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self.lbl_plc_byte = ttk.Label(inline_frame, text="Byte:")
        self.lbl_plc_byte.grid(row=0, column=0, padx=(0, 4))
        self.spin_plc_byte = ttk.Spinbox(
            inline_frame,
            from_=0,
            to=2047,
            width=6,
            textvariable=self.var_plc_byte,
            command=self._update_plc_summary,
        )
        self.spin_plc_byte.grid(row=0, column=1, padx=(0, 8))
        self.lbl_plc_bit = ttk.Label(inline_frame, text="Bit (0-7):")
        self.lbl_plc_bit.grid(row=0, column=2)
        self.spin_plc_bit = ttk.Spinbox(
            inline_frame,
            from_=0,
            to=7,
            width=3,
            textvariable=self.var_plc_bit,
            command=self._update_plc_summary,
        )
        self.spin_plc_bit.grid(row=0, column=3, padx=(4, 8))
        self.lbl_plc_expected = ttk.Label(inline_frame, text="Valor:")
        self.lbl_plc_expected.grid(row=0, column=4)
        self.rb_plc_expected_1 = ttk.Radiobutton(
            inline_frame,
            text="1",
            variable=self.var_plc_expected,
            value=1,
            command=self._update_plc_summary,
        )
        self.rb_plc_expected_0 = ttk.Radiobutton(
            inline_frame,
            text="0",
            variable=self.var_plc_expected,
            value=0,
            command=self._update_plc_summary,
        )
        self.rb_plc_expected_1.grid(row=0, column=5, padx=(6, 4))
        self.rb_plc_expected_0.grid(row=0, column=6)

        row_plc += 1
        self._label_with_info(
            self.frame_condition_plc,
            row_plc,
            0,
            "Etiqueta:",
            "sendToPLC.plc.optional_label",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Entry(self.frame_condition_plc, textvariable=self.var_plc_condition_label).grid(
            row=row_plc, column=1, sticky="we", padx=(6, 0), pady=(6, 0)
        )

        row_plc += 1
        ttk.Separator(self.frame_condition_plc).grid(row=row_plc, column=0, columnspan=2, sticky="we", pady=10)
        row_plc += 1
        # Selección de área (M/DB/Q/I)
        self._label_with_info(
            self.frame_condition_plc,
            row_plc,
            0,
            "Área:",
            "sendToPLC.plc.area",
            sticky="w",
            pady=(6, 0),
        )
        self.combo_plc_condition_area = ttk.Combobox(
            self.frame_condition_plc,
            textvariable=self.var_plc_condition_area,
            values=("M", "DB", "Q", "I"),
            width=6,
            state="readonly",
        )
        self.combo_plc_condition_area.grid(row=row_plc, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        row_plc += 1
        self._label_with_info(
            self.frame_condition_plc,
            row_plc,
            0,
            "Lectura:",
            "sendToPLC.plc.type",
            sticky="w",
            pady=(6, 0),
        )
        frame_plc_type = ttk.Frame(self.frame_condition_plc)
        frame_plc_type.grid(row=row_plc, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Radiobutton(frame_plc_type, text="Bit (Digital)", variable=self.var_plc_type, value="bit", command=lambda: (self._toggle_plc_type_ui(), self._update_plc_summary())).grid(row=0, column=0, padx=(0, 10))
        ttk.Radiobutton(frame_plc_type, text="Numérico (Analógico)", variable=self.var_plc_type, value="numeric", command=lambda: (self._toggle_plc_type_ui(), self._update_plc_summary())).grid(row=0, column=1)

        row_plc += 1
        self.frame_plc_numeric = ttk.Frame(self.frame_condition_plc)
        self.frame_plc_numeric.grid(row=row_plc, column=0, columnspan=2, sticky="nsew", pady=(6, 0))
        self.frame_plc_numeric.columnconfigure(1, weight=1)
        
        # Dirección S7
        self._label_with_info(
            self.frame_plc_numeric,
            0,
            0,
            "Dirección (S7):",
            "sendToPLC.plc.numeric_address",
            sticky="w",
        )
        ttk.Entry(self.frame_plc_numeric, textvariable=self.var_plc_numeric_address).grid(row=0, column=1, sticky="we", padx=(6, 0))
        ttk.Label(self.frame_plc_numeric, text="Ej: DB6.DBW0, MW100, DB6.DBD4", foreground="gray").grid(row=1, column=1, sticky="w", padx=(6, 0))

        # Tipo de Dato
        self._label_with_info(
            self.frame_plc_numeric,
            2,
            0,
            "Tipo de dato:",
            "sendToPLC.plc.numeric_type",
            sticky="w",
            pady=(6, 0),
        )
        ttk.Combobox(self.frame_plc_numeric, textvariable=self.var_plc_numeric_type, values=PLC_NUMERIC_TYPES, state="readonly", width=10).grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        # Operador
        self._label_with_info(
            self.frame_plc_numeric,
            3,
            0,
            "Condición:",
            "sendToPLC.plc.numeric_operator",
            sticky="w",
            pady=(6, 0),
        )
        frame_op = ttk.Frame(self.frame_plc_numeric)
        frame_op.grid(row=3, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        
        self.combo_plc_operator = ttk.Combobox(frame_op, textvariable=self.var_plc_operator, values=("=", ">", "<", ">=", "<=", "!=", "between"), state="readonly", width=8)
        self.combo_plc_operator.pack(side="left")
        self.combo_plc_operator.bind("<<ComboboxSelected>>", self._on_plc_operator_change)
        
        self.entry_plc_value1 = ttk.Entry(frame_op, textvariable=self.var_plc_value1, width=10)
        self.entry_plc_value1.pack(side="left", padx=(6, 0))
        
        self.lbl_plc_and = ttk.Label(frame_op, text="y")
        self.entry_plc_value2 = ttk.Entry(frame_op, textvariable=self.var_plc_value2, width=10)
        
        # Inicializar estado UI
        self._toggle_plc_type_ui()


        # Condición Regla (meta-regla) -----------------------------------------
        self.frame_condition_rule = ttk.Labelframe(parent, text="Condición de Regla")
        self.frame_condition_rule.grid(row=row, column=0, columnspan=2, sticky="nsew")
        self.frame_condition_rule.columnconfigure(1, weight=1)
        self._rule_advanced_widgets = []

        row_rule = 0
        self._label_with_info(
            self.frame_condition_rule,
            row_rule,
            0,
            "Regla a monitorear:",
            "sendToPLC.rule_editor.target_rule",
            sticky="w",
        )
        self.combo_rule_target = ttk.Combobox(
            self.frame_condition_rule,
            textvariable=self.var_rule_target_label,
            state="readonly",
            values=[],
        )
        self.combo_rule_target.grid(row=row_rule, column=1, sticky="we", padx=(6, 0))

        row_rule += 1
        self._label_with_info(
            self.frame_condition_rule,
            row_rule,
            0,
            "Modo:",
            "sendToPLC.rule_editor.mode",
            sticky="w",
            pady=(8, 4),
        )
        rule_mode_frame = ttk.Frame(self.frame_condition_rule)
        rule_mode_frame.grid(row=row_rule, column=1, sticky="w", padx=(6, 0), pady=(8, 4))
        ttk.Radiobutton(
            rule_mode_frame,
            text="Básico (se activó)",
            variable=self.var_rule_activation_only,
            value=True,
            command=self._on_rule_condition_mode_change,
        ).pack(side="left")
        ttk.Radiobutton(
            rule_mode_frame,
            text="Avanzado (conteo / ventana)",
            variable=self.var_rule_activation_only,
            value=False,
            command=self._on_rule_condition_mode_change,
        ).pack(side="left", padx=(10, 0))

        row_rule += 1
        self.lbl_rule_simple_hint = ttk.Label(
            self.frame_condition_rule,
            text="Se cumple cuando la regla objetivo pasa de inactiva a activa.",
            foreground="gray",
            wraplength=560,
            justify="left",
        )
        self.lbl_rule_simple_hint.grid(row=row_rule, column=0, columnspan=2, sticky="w", pady=(0, 4))

        row_rule += 1
        self.frame_rule_advanced = ttk.Frame(self.frame_condition_rule)
        self.frame_rule_advanced.grid(row=row_rule, column=0, columnspan=2, sticky="nsew")
        self.frame_rule_advanced.columnconfigure(1, weight=1)

        row_rule = 0
        self._label_with_info(
            self.frame_rule_advanced,
            row_rule,
            0,
            "Mín. disparos:",
            "sendToPLC.rule_editor.min_firings",
            sticky="w",
            pady=(6, 0),
        )
        spinbox_min = ttk.Spinbox(
            self.frame_rule_advanced,
            from_=1,
            to=1000,
            textvariable=self.var_rule_min_firings,
            width=8,
        )
        spinbox_min.grid(row=row_rule, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self._rule_advanced_widgets.append(spinbox_min)

        row_rule += 1
        self._label_with_info(
            self.frame_rule_advanced,
            row_rule,
            0,
            "Máx. disparos:",
            "sendToPLC.rule_editor.max_firings",
            sticky="w",
            pady=(6, 0),
        )
        frame_max = ttk.Frame(self.frame_rule_advanced)
        frame_max.grid(row=row_rule, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        entry_max = ttk.Entry(frame_max, textvariable=self.var_rule_max_firings, width=8)
        entry_max.grid(row=0, column=0, sticky="w")
        self._rule_advanced_widgets.append(entry_max)
        ttk.Label(frame_max, text="(vacío = sin límite)", foreground="gray").grid(
            row=0, column=1, sticky="w", padx=(6, 0)
        )

        row_rule += 1
        self._label_with_info(
            self.frame_rule_advanced,
            row_rule,
            0,
            "Ventana (segundos):",
            "sendToPLC.rule_editor.window_sec",
            sticky="w",
            pady=(6, 0),
        )
        spinbox_window = ttk.Spinbox(
            self.frame_rule_advanced,
            from_=1,
            to=3600,
            textvariable=self.var_rule_window_sec,
            width=8,
        )
        spinbox_window.grid(row=row_rule, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self._rule_advanced_widgets.append(spinbox_window)

        row_rule += 1
        self._label_with_info(
            self.frame_rule_advanced,
            row_rule,
            0,
            "Debounce (ms):",
            "sendToPLC.rule_editor.debounce_ms",
            sticky="w",
            pady=(6, 0),
        )
        frame_debounce = ttk.Frame(self.frame_rule_advanced)
        frame_debounce.grid(row=row_rule, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        spinbox_debounce = ttk.Spinbox(
            frame_debounce,
            from_=0,
            to=10000,
            textvariable=self.var_rule_debounce_ms,
            width=8,
        )
        spinbox_debounce.grid(row=0, column=0, sticky="w")
        self._rule_advanced_widgets.append(spinbox_debounce)
        ttk.Label(
            frame_debounce, text="(0 = sin debounce)", foreground="gray"
        ).grid(row=0, column=1, sticky="w", padx=(6, 0))

        row_rule += 1
        self._label_with_info(
            self.frame_rule_advanced,
            row_rule,
            0,
            "Cooldown (segundos):",
            "sendToPLC.rule_editor.cooldown_sec",
            sticky="w",
            pady=(6, 0),
        )
        frame_cooldown = ttk.Frame(self.frame_rule_advanced)
        frame_cooldown.grid(row=row_rule, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        spinbox_cooldown = ttk.Spinbox(
            frame_cooldown,
            from_=0,
            to=3600,
            textvariable=self.var_rule_cooldown_sec,
            width=8,
        )
        spinbox_cooldown.grid(row=0, column=0, sticky="w")
        self._rule_advanced_widgets.append(spinbox_cooldown)
        ttk.Label(
            frame_cooldown, text="(0 = sin cooldown)", foreground="gray"
        ).grid(row=0, column=1, sticky="w", padx=(6, 0))

        row_rule += 1
        self._label_with_info(
            self.frame_rule_advanced,
            row_rule,
            0,
            "Alias opcional:",
            "sendToPLC.rule_editor.label",
            sticky="w",
            pady=(6, 0),
        )
        entry_label = ttk.Entry(self.frame_rule_advanced, textvariable=self.var_rule_label)
        entry_label.grid(
            row=row_rule, column=1, sticky="we", padx=(6, 0), pady=(6, 0)
        )
        self._rule_advanced_widgets.append(entry_label)

        # Temporalidad --------------------------------------------------------
        row_rule += 1
        ttk.Separator(self.frame_rule_advanced, orient="horizontal").grid(
            row=row_rule, column=0, columnspan=2, sticky="we", pady=(10, 6)
        )

        row_rule += 1
        self.frame_rule_temporal = ttk.Labelframe(self.frame_rule_advanced, text="Tiempo (temporal)")
        self.frame_rule_temporal.grid(row=row_rule, column=0, columnspan=2, sticky="nsew")
        self.frame_rule_temporal.columnconfigure(1, weight=1)

        temp_row = 0
        self.chk_rule_temporal_enabled = ttk.Checkbutton(
            self.frame_rule_temporal,
            text="Usar tiempo",
            variable=self.var_rule_temporal_enabled,
            command=self._on_temporal_toggle,
        )
        self.chk_rule_temporal_enabled.grid(row=temp_row, column=0, columnspan=2, sticky="w", pady=(4, 4))

        temp_row += 1
        ttk.Label(
            self.frame_rule_temporal,
            text="Tip: Para PLC/vision temporal, crea una regla evento y usala como objetivo.",
            foreground="gray",
        ).grid(row=temp_row, column=0, columnspan=2, sticky="w", pady=(0, 4))

        temp_row += 1
        ttk.Label(self.frame_rule_temporal, text="Plantilla rapida:").grid(row=temp_row, column=0, sticky="w")
        self.combo_rule_temporal_preset = ttk.Combobox(
            self.frame_rule_temporal,
            textvariable=self.var_rule_temporal_preset,
            state="readonly",
            values=(
                "(sin plantilla)",
                "Aparece durante T",
                "No aparece en T",
                "Contar N en T",
                "Entre eventos (hasta siguiente anchor)",
                "Se mantiene S",
            ),
            width=34,
        )
        self.combo_rule_temporal_preset.grid(row=temp_row, column=1, sticky="w", padx=(6, 0))
        self.combo_rule_temporal_preset.bind("<<ComboboxSelected>>", lambda *_: self._on_temporal_preset_change())

        temp_row += 1
        ttk.Label(self.frame_rule_temporal, text="Anchor (desde regla):").grid(row=temp_row, column=0, sticky="w")
        self.combo_rule_anchor = ttk.Combobox(
            self.frame_rule_temporal,
            textvariable=self.var_rule_temporal_anchor_label,
            state="readonly",
            values=[],
        )
        self.combo_rule_anchor.grid(row=temp_row, column=1, sticky="we", padx=(6, 0))

        temp_row += 1
        ttk.Label(self.frame_rule_temporal, text="Ventana:").grid(row=temp_row, column=0, sticky="w", pady=(6, 0))
        window_mode_frame = ttk.Frame(self.frame_rule_temporal)
        window_mode_frame.grid(row=temp_row, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        self.rb_temporal_window_duration = ttk.Radiobutton(
            window_mode_frame,
            text="Duracion",
            variable=self.var_rule_temporal_window_mode,
            value="duration",
            command=self._on_temporal_window_mode_change,
        )
        self.rb_temporal_window_duration.pack(side="left")
        self.rb_temporal_window_until = ttk.Radiobutton(
            window_mode_frame,
            text="Hasta regla",
            variable=self.var_rule_temporal_window_mode,
            value="until",
            command=self._on_temporal_window_mode_change,
        )
        self.rb_temporal_window_until.pack(side="left", padx=(12, 0))

        temp_row += 1
        self.frame_rule_temporal_duration = ttk.Frame(self.frame_rule_temporal)
        self.frame_rule_temporal_duration.grid(row=temp_row, column=1, sticky="w", padx=(6, 0))
        ttk.Label(self.frame_rule_temporal_duration, text="Segundos:").pack(side="left")
        self.spin_rule_temporal_window = ttk.Spinbox(
            self.frame_rule_temporal_duration,
            from_=1,
            to=3600,
            textvariable=self.var_rule_temporal_window_sec,
            width=8,
        )
        self.spin_rule_temporal_window.pack(side="left", padx=(6, 0))

        temp_row += 1
        self.frame_rule_temporal_until = ttk.Frame(self.frame_rule_temporal)
        self.frame_rule_temporal_until.grid(row=temp_row, column=1, sticky="we", padx=(6, 0), pady=(4, 0))
        ttk.Label(self.frame_rule_temporal_until, text="Hasta regla:").pack(side="left")
        self.combo_rule_until = ttk.Combobox(
            self.frame_rule_temporal_until,
            textvariable=self.var_rule_temporal_until_label,
            state="readonly",
            values=[],
            width=28,
        )
        self.combo_rule_until.pack(side="left", padx=(6, 0))

        temp_row += 1
        ttk.Label(self.frame_rule_temporal, text="Modo en la ventana:").grid(row=temp_row, column=0, sticky="w", pady=(6, 0))
        self.combo_rule_temporal_mode = ttk.Combobox(
            self.frame_rule_temporal,
            textvariable=self.var_rule_temporal_mode,
            state="readonly",
            values=("any", "none", "count_gte", "sustained"),
            width=14,
        )
        self.combo_rule_temporal_mode.grid(row=temp_row, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        self.combo_rule_temporal_mode.bind("<<ComboboxSelected>>", lambda *_: self._on_temporal_mode_change())

        temp_row += 1
        self.frame_rule_temporal_count = ttk.Frame(self.frame_rule_temporal)
        self.frame_rule_temporal_count.grid(row=temp_row, column=1, sticky="w", padx=(6, 0), pady=(4, 0))
        ttk.Label(self.frame_rule_temporal_count, text="Contar >= ").pack(side="left")
        self.spin_rule_temporal_count = ttk.Spinbox(
            self.frame_rule_temporal_count,
            from_=1,
            to=999,
            textvariable=self.var_rule_temporal_count,
            width=6,
        )
        self.spin_rule_temporal_count.pack(side="left")
        ttk.Label(self.frame_rule_temporal_count, text=" | Min intervalo (s):").pack(side="left", padx=(8, 0))
        self.spin_rule_temporal_min_interval = ttk.Spinbox(
            self.frame_rule_temporal_count,
            from_=0,
            to=3600,
            textvariable=self.var_rule_temporal_min_interval,
            width=6,
        )
        self.spin_rule_temporal_min_interval.pack(side="left", padx=(6, 0))

        temp_row += 1
        self.frame_rule_temporal_sustain = ttk.Frame(self.frame_rule_temporal)
        self.frame_rule_temporal_sustain.grid(row=temp_row, column=1, sticky="w", padx=(6, 0), pady=(4, 0))
        ttk.Label(self.frame_rule_temporal_sustain, text="Se mantiene (s):").pack(side="left")
        self.spin_rule_temporal_sustain = ttk.Spinbox(
            self.frame_rule_temporal_sustain,
            from_=1,
            to=3600,
            textvariable=self.var_rule_temporal_sustain_sec,
            width=6,
        )
        self.spin_rule_temporal_sustain.pack(side="left", padx=(6, 0))

        temp_row += 1
        self.chk_rule_temporal_one_shot = ttk.Checkbutton(
            self.frame_rule_temporal,
            text="One-shot (solo una vez por anchor)",
            variable=self.var_rule_temporal_one_shot,
        )
        self.chk_rule_temporal_one_shot.grid(row=temp_row, column=0, columnspan=2, sticky="w", pady=(6, 4))

        self._rule_temporal_widgets = [
            self.combo_rule_anchor,
            self.combo_rule_until,
            self.combo_rule_temporal_mode,
            self.spin_rule_temporal_window,
            self.spin_rule_temporal_count,
            self.spin_rule_temporal_min_interval,
            self.spin_rule_temporal_sustain,
            self.combo_rule_temporal_preset,
            self.rb_temporal_window_duration,
            self.rb_temporal_window_until,
            self.chk_rule_temporal_one_shot,
        ]

        self._on_rule_condition_mode_change()
        self._condition_frames_last_row = row

    def _show_trigger_placeholder(self, show: bool) -> None:
        self._trigger_placeholder_active = show
        if show:
            self._trigger_placeholder_frame.grid(row=0, column=0, sticky="nsew", pady=10)
            self.frame_condition_vision.grid_remove()
            self.frame_condition_plc.grid_remove()
            self.frame_condition_rule.grid_remove()
            tk.Misc.lift(self._trigger_placeholder_frame)
        else:
            self._trigger_placeholder_frame.grid_remove()
            self._toggle_condition_frames()

    def _ensure_condition_editor_visible(self, kind: str) -> None:
        self._show_trigger_placeholder(False)
        self.var_condition_kind.set(kind)
        self._toggle_condition_frames()

    def _build_condition_builder(self, parent: ttk.Frame, row: int) -> None:
        builder = ttk.Labelframe(parent, text="Paso 1 - Condiciones")
        builder.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=(0, 10))
        builder.columnconfigure(0, weight=1)
        builder.rowconfigure(3, weight=1)

        summary_frame = ttk.Frame(builder)
        summary_frame.grid(row=0, column=0, sticky="we")
        summary_frame.columnconfigure(1, weight=1)
        ttk.Label(summary_frame, text="Resumen actual:").grid(row=0, column=0, sticky="w")
        ttk.Label(summary_frame, textvariable=self.var_condition_summary, wraplength=520).grid(
            row=0, column=1, sticky="we", padx=(6, 0)
        )
        ttk.Label(summary_frame, textvariable=self.var_condition_hint, foreground="#555555", wraplength=520).grid(
            row=1, column=0, columnspan=2, sticky="we", pady=(4, 0)
        )

        root_frame = ttk.Frame(builder)
        root_frame.grid(row=2, column=0, sticky="we", pady=(6, 0))
        ttk.Label(root_frame, text="¿Cuándo se activa?").grid(row=0, column=0, sticky="w")
        op_frame = ttk.Frame(root_frame)
        op_frame.grid(row=0, column=1, sticky="w", padx=(6, 0))
        ttk.Radiobutton(
            op_frame,
            text="Cuando TODO se cumple",
            variable=self.var_root_operator,
            value="and",
            command=self._on_root_operator_change,
        ).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            op_frame,
            text="Cuando ALGO se cumple",
            variable=self.var_root_operator,
            value="or",
            command=self._on_root_operator_change,
        ).grid(row=0, column=1, sticky="w", padx=(10, 0))
        self._add_info_icon(root_frame, 0, 2, "sendToPLC.conditions.root_operator")
        self._sync_root_operator_label()
        ttk.Checkbutton(
            root_frame,
            text="Invertir resultado",
            variable=self.var_root_negated,
            command=self._update_condition_summary,
        ).grid(row=0, column=3, sticky="w", padx=(12, 0))
        self._add_info_icon(root_frame, 0, 4, "sendToPLC.conditions.negated")

        list_frame = ttk.Frame(builder)
        list_frame.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.condition_tree = ttk.Treeview(
            list_frame,
            columns=("type", "summary"),
            show="headings",
            height=6,
            selectmode="browse",
        )
        self.condition_tree.heading("type", text="Tipo")
        self.condition_tree.heading("summary", text="Condición")
        self.condition_tree.column("type", width=130, anchor="w", stretch=False)
        self.condition_tree.column("summary", anchor="w", stretch=True)
        self.condition_tree.grid(row=0, column=0, sticky="nsew")
        list_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.condition_tree.yview)
        list_scroll.grid(row=0, column=1, sticky="ns")
        self.condition_tree.configure(yscrollcommand=list_scroll.set)
        self.condition_tree.bind("<<TreeviewSelect>>", self._on_condition_selected)
        
        # Drag & drop para reordenar
        self._drag_data = {"item": None, "index": None}
        self.condition_tree.bind("<ButtonPress-1>", self._on_drag_start)
        self.condition_tree.bind("<B1-Motion>", self._on_drag_motion)
        self.condition_tree.bind("<ButtonRelease-1>", self._on_drag_end)
        
        # Menú contextual (clic derecho)
        self._condition_context_menu = tk.Menu(self.condition_tree, tearoff=0)
        self._condition_context_menu.add_command(label="✏️ Editar", command=self._on_condition_edit_click)
        self._condition_context_menu.add_command(label="🔄 Invertir condición", command=self._on_condition_toggle_negated)
        self._condition_context_menu.add_separator()
        self._condition_context_menu.add_command(label="🗑️ Eliminar", command=self._on_condition_delete)
        self.condition_tree.bind("<Button-3>", self._on_condition_right_click)
        self.condition_tree.bind("<Double-1>", lambda e: self._on_condition_edit_click())

        buttons_frame = ttk.Frame(builder)
        buttons_frame.grid(row=4, column=0, sticky="we", pady=(8, 0))
        buttons_frame.columnconfigure(0, weight=1)

        # Estilos de botones
        self._btn_style_add = {"bg": "#BBDEFB", "activebackground": "#90CAF9"}
        self._btn_style_delete = {"bg": "#FFCDD2", "activebackground": "#EF9A9A"}
        self._btn_style_save = {"bg": "#C8E6C9", "activebackground": "#A5D6A7"}

        # Barra de acciones compacta
        buttons_frame.columnconfigure(0, weight=0)
        buttons_frame.columnconfigure(1, weight=1)
        buttons_frame.columnconfigure(2, weight=0)
        buttons_frame.columnconfigure(3, weight=0)

        # Botón desplegable para añadir condición
        self._btn_add_menu = tk.Menubutton(
            buttons_frame,
            text="➕ Añadir condición",
            bg="#BBDEFB",
            activebackground="#90CAF9",
            relief="raised",
            bd=1,
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self._btn_add_menu.grid(row=0, column=0, padx=(0, 8), pady=2, sticky="w")
        
        # Menú desplegable
        self._add_condition_menu = tk.Menu(self._btn_add_menu, tearoff=0)
        self._add_condition_menu.add_command(
            label="🔭 Detectar con cámara",
            command=lambda: self._on_condition_add(CONDITION_KIND_VISION)
        )
        self._add_condition_menu.add_command(
            label="🔌 Señal del PLC", 
            command=lambda: self._on_condition_add(CONDITION_KIND_PLC_BIT)
        )
        self._add_condition_menu.add_command(
            label="📋 Otra regla se activó",
            command=lambda: self._on_condition_add(CONDITION_KIND_RULE)
        )
        self._btn_add_menu.config(menu=self._add_condition_menu)

        # Hint de drag & drop
        ttk.Label(
            buttons_frame, 
            text="💡 Arrastra para reordenar · Clic derecho para más opciones",
            foreground="#888888",
            font=("Segoe UI", 8)
        ).grid(row=0, column=1, sticky="w", padx=(4, 4))

        # Botones de edición (solo visibles al editar)
        self._edit_buttons_frame = ttk.Frame(buttons_frame)
        self._edit_buttons_frame.grid(row=0, column=2, columnspan=2, sticky="e")

        self._btn_save_condition = tk.Button(
            self._edit_buttons_frame,
            text="✓ Guardar",
            command=lambda: self._on_btn_click(
                self._btn_save_condition, self._btn_style_save, "#2E7D32", self._on_condition_save
            ),
            **self._btn_style_save,
            relief="raised",
            bd=1,
            padx=8,
        )
        self._btn_save_condition.pack(side="left", padx=2)

        self._btn_cancel_condition = tk.Button(
            self._edit_buttons_frame,
            text="✕ Cancelar",
            command=lambda: self._on_btn_click(
                self._btn_cancel_condition, self._btn_style_delete, "#E57373", self._on_condition_cancel
            ),
            bg="#FFCDD2",
            activebackground="#EF9A9A",
            relief="raised",
            bd=1,
            padx=8,
        )
        self._btn_cancel_condition.pack(side="left", padx=2)

        # Variables para compatibilidad (botones ocultos que ya no se usan directamente)
        self._btn_edit = None
        self._btn_up = None
        self._btn_down = None
        self._btn_toggle_negated = None
        self._btn_delete = None

        self._condition_builder_last_row = row + 4

    def _build_sector_checkboxes(self) -> None:
        """Construye los checkboxes para seleccionar sectores específicos."""
        # Limpiar checkboxes existentes
        for widget in self._sector_checkboxes_frame.winfo_children():
            widget.destroy()
        self._sector_checkboxes.clear()

        # Crear checkboxes para cada sector disponible
        col = 0
        for sector_id in self._available_sectors:
            var = tk.BooleanVar(value=False)
            self._sector_checkboxes[sector_id] = var
            cb = ttk.Checkbutton(
                self._sector_checkboxes_frame,
                text=f"S{sector_id}",
                variable=var,
                command=self._sync_sector_to_textfield,
            )
            cb.grid(row=0, column=col, padx=(0, 4), sticky="w")
            col += 1

        # Estado inicial: deshabilitado si modo es "all"
        self._update_sector_checkboxes_state()

    def _on_sector_mode_change(self) -> None:
        """Callback cuando cambia el modo de filtro de sectores."""
        self._update_sector_checkboxes_state()
        self._sync_sector_to_textfield()

    def _update_sector_checkboxes_state(self) -> None:
        """Habilita/deshabilita checkboxes según el modo."""
        mode = self.var_sector_filter_mode.get()
        state = "normal" if mode == "selected" else "disabled"
        for widget in self._sector_checkboxes_frame.winfo_children():
            if isinstance(widget, ttk.Checkbutton):
                widget.configure(state=state)

    def _sync_sector_to_textfield(self) -> None:
        """Sincroniza los checkboxes con el campo de texto de sector."""
        mode = self.var_sector_filter_mode.get()
        if mode == "all":
            self.var_sector.set("")
        else:
            selected = [str(s) for s, var in self._sector_checkboxes.items() if var.get()]
            self.var_sector.set(",".join(selected))

    def _sync_sector_from_textfield(self) -> None:
        """Sincroniza el campo de texto de sector a los checkboxes."""
        text = self.var_sector.get().strip()
        if not text:
            self.var_sector_filter_mode.set("all")
            for var in self._sector_checkboxes.values():
                var.set(False)
        else:
            self.var_sector_filter_mode.set("selected")
            try:
                selected_ids = set()
                for part in text.split(","):
                    part = part.strip()
                    if part:
                        selected_ids.add(int(part))
                for sector_id, var in self._sector_checkboxes.items():
                    var.set(sector_id in selected_ids)
            except ValueError:
                pass
        self._update_sector_checkboxes_state()

    def _get_selected_sectors(self) -> list[int] | None:
        """Obtiene la lista de sectores seleccionados o None si todos."""
        mode = self.var_sector_filter_mode.get()
        if mode == "all":
            return None
        return [s for s, var in self._sector_checkboxes.items() if var.get()]

    def _on_btn_click(self, btn: tk.Button, normal_style: dict, intense_color: str, command: callable) -> None:
        # Efecto visual inmediato
        orig_bg = normal_style.get("bg", "#f0f0f0")
        btn.configure(bg=intense_color)
        self.window.update_idletasks()
        self.window.after(200, lambda: btn.configure(bg=orig_bg))
        
        # Ejecutar comando
        command()

    def _start_blinking_save(self) -> None:
        self._stop_blinking_save()
        self._blink_state = False
        self._blink_save_loop()

    def _stop_blinking_save(self) -> None:
        if self._blink_save_job:
            self.window.after_cancel(self._blink_save_job)
            self._blink_save_job = None
        self._btn_save_condition.configure(bg=self._btn_style_save["bg"])

    def _blink_save_loop(self) -> None:
        if not self.window.winfo_exists():
            return
        
        color1 = "#FFE0B2" # Naranja claro
        color2 = "#FB8C00" # Naranja intenso
        
        current_color = color2 if self._blink_state else color1
        self._btn_save_condition.configure(bg=current_color)
        self._blink_state = not self._blink_state
        
        self._blink_save_job = self.window.after(2000, self._blink_save_loop)

    def _draw_placeholder_stripes(self, event=None) -> None:
        canvas = self._trigger_placeholder_canvas
        w = canvas.winfo_width()
        h = canvas.winfo_height()
        canvas.delete("all")
        
        # Fondo
        canvas.create_rectangle(0, 0, w, h, fill="#f9f9f9", outline="")
        
        # Rayas diagonales rojas suaves
        step = 20
        for i in range(-h, w, step):
            canvas.create_line(i, h, i + h, 0, fill="#ffcdd2", width=2)
            
        # Texto
        canvas.create_text(
            w/2, h/2,
            text="Pulsa en Añadir para empezar",
            fill="#b71c1c",
            font=("TkDefaultFont", 11, "bold")
        )

    def _set_button_hold(self, btn: tk.Button) -> None:
        self._release_button_hold()
        self._held_button = btn
        # Color activo "sunken"
        btn.configure(relief="sunken", bg="#90CAF9")

    def _release_button_hold(self) -> None:
        if self._held_button:
            # Restaurar estilo original (asumimos estilo add)
            self._held_button.configure(relief="raised", bg=self._btn_style_add["bg"])
            self._held_button = None

    def _on_condition_cancel(self) -> None:
        self._stop_blinking_save()
        self._release_button_hold()
        self._editing_node_id = None
        if hasattr(self, "condition_tree"):
            self.condition_tree.selection_remove(self.condition_tree.selection())
        # Mostrar siempre el placeholder de inicio en el panel de detalle
        self._show_trigger_placeholder(True)

    def _on_condition_edit_click(self) -> None:
        idx = self._get_selected_index()
        if idx is None:
            messagebox.showinfo("📝 Editar", "Selecciona una condición de la lista para editar.")
            return
        
        # Asegurar que tenemos el ID correcto
        children = self._get_tree_children()
        if 0 <= idx < len(children):
            self._editing_node_id = children[idx].get("node_id")
            
        self._start_blinking_save()
        # La selección ya carga los datos, pero nos aseguramos de mostrar los frames
        self._toggle_condition_frames()
        self._show_trigger_placeholder(False)

    def _sync_root_operator_label(self) -> None:
        if self.var_root_operator.get() not in {"and", "or"}:
            self.var_root_operator.set("and")

    def _ensure_condition_tree(self) -> dict[str, object]:
        if not isinstance(self._condition_tree, dict) or self._condition_tree.get("type") != "group":
            self._condition_tree = _make_condition_group(self.var_root_operator.get())
        children = self._condition_tree.get("children")
        if not isinstance(children, list):
            self._condition_tree["children"] = []
        self._condition_tree["operator"] = self.var_root_operator.get() or "and"
        self._condition_tree["negated"] = bool(self.var_root_negated.get())
        return self._condition_tree

    def _get_tree_children(self) -> list[dict[str, object]]:
        tree = self._ensure_condition_tree()
        return tree.get("children", [])  # type: ignore[return-value]

    def _update_condition_guidance(self) -> None:
        children = self._get_tree_children()
        if not children:
            self.var_condition_hint.set('No hay condiciones. Usa "🔭 Añadir visión" o "🔌 Añadir PLC" para comenzar.')
        else:
            self.var_condition_hint.set("Selecciona una condición para editarla en el panel derecho.")

    def _refresh_condition_list(self) -> None:
        if not hasattr(self, "condition_tree"):
            return
        rule_ref_catalog = self._get_rule_reference_catalog()
        self.condition_tree.delete(*self.condition_tree.get_children())
        children = self._get_tree_children()
        for idx, child in enumerate(children):
            condition = child.get("condition", {}) if isinstance(child.get("condition"), dict) else {}
            kind = str(condition.get("kind") or CONDITION_KIND_VISION).strip().lower()
            kind_label = self._condition_kind_labels.get(kind, kind)
            label = _condition_tree_to_text(child, rule_ref_catalog)
            self.condition_tree.insert("", "end", iid=str(idx), values=(kind_label, label))
        if not children:
            self.condition_tree.selection_remove(self.condition_tree.selection())
        self._update_condition_guidance()

    def _update_condition_summary(self) -> None:
        tree = self._ensure_condition_tree()
        summary = _condition_tree_to_text(tree, self._get_rule_reference_catalog())
        self.var_condition_summary.set(summary)
        self._update_condition_guidance()
        self._update_rule_summary()

    def _update_rule_summary(self) -> None:
        """Actualiza el resumen humano visible: 'Esta regla: Si [X] entonces [Y]'"""
        if not hasattr(self, "var_rule_summary"):
            return
        
        # Obtener condiciones
        tree = self._ensure_condition_tree()
        conditions_text = _condition_tree_to_text(tree, self._get_rule_reference_catalog())
        if conditions_text in ("Sin condiciones", "(vacío)"):
            conditions_text = "(sin condiciones)"
        
        # Obtener acciones desde las diferentes fuentes
        action_parts = []
        
        # Acciones de la cache original
        if hasattr(self, "_orig_actions_cache"):
            for action in self._orig_actions_cache:
                kind = action.get("kind", "")
                if kind == "show_message":
                    action_parts.append("Mensaje")
                elif kind == "take_snapshot":
                    action_parts.append("Captura")
                elif kind == "mute_triggers":
                    action_parts.append("Silenciar")
                elif kind in ("plc_bit", "send_plc"):
                    label = action.get("params", {}).get("label") or "PLC"
                    action_parts.append(f"PLC:{label}")
        
        # Acciones añadidas desde diálogos
        if getattr(self, "_snapshot_dialog_payload", None):
            if "Captura" not in action_parts:
                action_parts.append("Captura")
        if getattr(self, "_message_dialog_payload", None):
            if "Mensaje" not in action_parts:
                action_parts.append("Mensaje")
        if getattr(self, "_plc_action_payload", None):
            if not any(p.startswith("PLC:") for p in action_parts):
                action_parts.append("PLC")
        
        # Mute triggers
        if hasattr(self, "var_block") and self.var_block.get():
            if "Silenciar" not in action_parts:
                action_parts.append("Silenciar")
        
        actions_text = " + ".join(action_parts) if action_parts else "(sin acciones)"
        
        self.var_rule_summary.set(f"Esta regla: Si {conditions_text} → {actions_text}")

    # ─────────────────────────────────────────────────────────────────────────
    # Drag & Drop para reordenar condiciones
    # ─────────────────────────────────────────────────────────────────────────
    def _on_drag_start(self, event: tk.Event) -> None:
        """Inicia el arrastre de un item del Treeview."""
        item = self.condition_tree.identify_row(event.y)
        if item:
            self._drag_data["item"] = item
            try:
                self._drag_data["index"] = int(item)
            except (TypeError, ValueError):
                self._drag_data["index"] = None
            self.condition_tree.selection_set(item)

    def _on_drag_motion(self, event: tk.Event) -> None:
        """Mueve el item mientras se arrastra."""
        if not self._drag_data["item"]:
            return
        target = self.condition_tree.identify_row(event.y)
        if target and target != self._drag_data["item"]:
            try:
                target_idx = int(target)
                source_idx = self._drag_data["index"]
                if source_idx is not None and target_idx != source_idx:
                    children = self._get_tree_children()
                    if 0 <= source_idx < len(children) and 0 <= target_idx < len(children):
                        item = children.pop(source_idx)
                        children.insert(target_idx, item)
                        self._drag_data["index"] = target_idx
                        self._refresh_condition_list()
                        self.condition_tree.selection_set(str(target_idx))
            except (TypeError, ValueError):
                pass

    def _on_drag_end(self, event: tk.Event) -> None:
        """Finaliza el arrastre."""
        if self._drag_data["item"]:
            self._update_condition_summary()
        self._drag_data = {"item": None, "index": None}

    def _on_trigger_mode_change(self, *_: object) -> None:
        mode = str(self.var_trigger_mode.get() or "level").strip().lower()
        state = "normal" if mode == "level" else "disabled"
        if hasattr(self, "spin_deactivation_hold_sec"):
            try:
                self.spin_deactivation_hold_sec.configure(state=state)
            except Exception:
                pass
        if hasattr(self, "lbl_deactivation_hold_hint"):
            if mode == "level":
                self.lbl_deactivation_hold_hint.configure(
                    text="Solo para reglas de Estado. 0 = desactivacion inmediata.",
                    foreground="gray",
                )
            else:
                self.lbl_deactivation_hold_hint.configure(
                    text="Ignorado en reglas Evento. Solo aplica cuando la regla se mantiene activa.",
                    foreground="gray",
                )

    def _on_condition_right_click(self, event: tk.Event) -> None:
        """Muestra el menú contextual con clic derecho."""
        item = self.condition_tree.identify_row(event.y)
        if item:
            self.condition_tree.selection_set(item)
            try:
                self._condition_context_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self._condition_context_menu.grab_release()

    def _on_condition_up(self) -> None:
        idx = self._get_selected_index()
        if idx is None or idx <= 0:
            return
        children = self._get_tree_children()
        if idx < len(children):
            children[idx], children[idx - 1] = children[idx - 1], children[idx]
            self._refresh_condition_list()
            self._select_condition_index(idx - 1)
            self._update_condition_summary()

    def _on_condition_down(self) -> None:
        idx = self._get_selected_index()
        children = self._get_tree_children()
        if idx is None or idx >= len(children) - 1:
            return
        children[idx], children[idx + 1] = children[idx + 1], children[idx]
        self._refresh_condition_list()
        self._select_condition_index(idx + 1)
        self._update_condition_summary()

    def _get_selected_index(self) -> int | None:
        if not hasattr(self, "condition_tree"):
            return None
        selection = self.condition_tree.selection()
        if not selection:
            return None
        try:
            return int(selection[0])
        except (TypeError, ValueError):
            return None

    def _find_node_by_id(self, node_id: str | None) -> tuple[int, dict[str, object]] | tuple[None, None]:
        if not node_id:
            return (None, None)
        for idx, child in enumerate(self._get_tree_children()):
            if child.get("node_id") == node_id:
                return idx, child
        return (None, None)

    def _on_root_operator_change(self, *_: object) -> None:
        value = self.var_root_operator.get()
        if value not in {"and", "or"}:
            value = "and"
            self.var_root_operator.set(value)
        self._ensure_condition_tree()["operator"] = value
        self._update_condition_summary()

    def _on_condition_add(self, kind: str) -> None:
        if kind not in {CONDITION_KIND_PLC_BIT, CONDITION_KIND_RULE, CONDITION_KIND_VISION}:
            kind = CONDITION_KIND_VISION

        self._editing_node_id = None
        if hasattr(self, "condition_tree"):
            self.condition_tree.selection_remove(self.condition_tree.selection())
        self._ensure_condition_editor_visible(kind)
        self._reset_condition_fields()
        
        # Si es regla, actualizar opciones del combobox al abrir
        if kind == CONDITION_KIND_RULE:
             self._update_rule_target_options()
        
        self._start_blinking_save()

    def _on_condition_save(self) -> None:
        self._release_button_hold()
        kind = self.var_condition_kind.get()
        if kind == CONDITION_KIND_PLC_BIT:
            condition = self._collect_condition_plc()
        elif kind == CONDITION_KIND_RULE:
            condition = self._collect_condition_rule()
        else:
            condition = self._collect_condition_vision()
        if condition is None:
            return
        node = _make_condition_leaf(condition)
        tree = self._ensure_condition_tree()
        children = tree["children"]  # type: ignore[index]
        target_index: int | None = None
        if self._editing_node_id:
            idx, original = self._find_node_by_id(self._editing_node_id)
            if idx is not None and original is not None:
                node["node_id"] = original.get("node_id")
                node["negated"] = original.get("negated", False)
                children[idx] = node
                target_index = idx
            else:
                children.append(node)
                target_index = len(children) - 1
        else:
            children.append(node)
            target_index = len(children) - 1
        self._editing_node_id = None
        self._refresh_condition_list()
        self._update_condition_summary()

        # Actualizar listado visible de acciones configuradas
        self._refresh_actions_list()
        self._select_condition_index(target_index)
        # Mostrar placeholder solo si no hay condiciones
        self._show_trigger_placeholder(not bool(self._get_tree_children()))
        self._stop_blinking_save()

    def _on_condition_delete(self) -> None:
        idx = self._get_selected_index()
        if idx is None:
            return
        children = self._get_tree_children()
        if 0 <= idx < len(children):
            del children[idx]
        self._editing_node_id = None
        self._refresh_condition_list()
        self._update_condition_summary()
        # Mostrar placeholder solo si no hay condiciones
        self._show_trigger_placeholder(not bool(self._get_tree_children()))
        self._stop_blinking_save()

    def _on_condition_toggle_negated(self) -> None:
        idx = self._get_selected_index()
        if idx is None:
            return
        children = self._get_tree_children()
        if 0 <= idx < len(children):
            children[idx]["negated"] = not bool(children[idx].get("negated"))
        self._refresh_condition_list()
        self._select_condition_index(idx)
        self._update_condition_summary()

    def _on_condition_selected(self, *_: object) -> None:
        idx = self._get_selected_index()
        if idx is None:
            return
        children = self._get_tree_children()
        if idx >= len(children):
            return
        node = children[idx]
        self._editing_node_id = node.get("node_id")
        condition = node.get("condition", {}) if isinstance(node.get("condition"), dict) else {}
        kind = str(condition.get("kind") or CONDITION_KIND_VISION).strip().lower()
        if kind not in {CONDITION_KIND_VISION, CONDITION_KIND_PLC_BIT, CONDITION_KIND_RULE}:
            kind = CONDITION_KIND_VISION
        self._show_trigger_placeholder(False)
        self.var_condition_kind.set(kind)
        self._toggle_condition_frames()
        if kind == CONDITION_KIND_PLC_BIT:
            self._populate_plc_condition(condition)
        elif kind == CONDITION_KIND_RULE:
            self._populate_rule_condition(condition)
        else:
            self._populate_vision_condition(condition)

    def _prepare_condition_tree_payload(self) -> dict[str, object] | None:
        tree = _clone_condition_tree(self._condition_tree)
        if tree and tree.get("children"):
            tree["operator"] = self.var_root_operator.get() or "and"
            tree["negated"] = bool(self.var_root_negated.get())
            return tree
        kind = self.var_condition_kind.get()
        if kind == CONDITION_KIND_PLC_BIT:
            condition = self._collect_condition_plc()
        elif kind == CONDITION_KIND_RULE:
            condition = self._collect_condition_rule()
        else:
            condition = self._collect_condition_vision()
        if condition is None:
            return None
        tree = _wrap_condition_as_tree(condition)
        return tree

    def _toggle_condition_frames(self) -> None:
        if getattr(self, "_trigger_placeholder_active", False):
            self.frame_condition_vision.grid_remove()
            self.frame_condition_plc.grid_remove()
            self.frame_condition_rule.grid_remove()
            return
        kind = self.var_condition_kind.get()
        if kind == CONDITION_KIND_PLC_BIT:
            self.frame_condition_vision.grid_remove()
            self.frame_condition_rule.grid_remove()
            self.frame_condition_plc.grid(row=self._condition_frames_row, column=0, columnspan=2, sticky="nsew")
        elif kind == CONDITION_KIND_RULE:
            self.frame_condition_vision.grid_remove()
            self.frame_condition_plc.grid_remove()
            self.frame_condition_rule.grid(row=self._condition_frames_row, column=0, columnspan=2, sticky="nsew")
        else:
            self.frame_condition_plc.grid_remove()
            self.frame_condition_rule.grid_remove()
            self.frame_condition_vision.grid(row=self._condition_frames_row, column=0, columnspan=2, sticky="nsew")
        self._condition_frames_last_row = self._condition_frames_row

    def _on_rule_condition_mode_change(self) -> None:
        is_simple = bool(self.var_rule_activation_only.get())
        if hasattr(self, "lbl_rule_simple_hint"):
            if is_simple:
                self.lbl_rule_simple_hint.grid()
            else:
                self.lbl_rule_simple_hint.grid_remove()
        if hasattr(self, "frame_rule_advanced"):
            if is_simple:
                self.frame_rule_advanced.grid_remove()
            else:
                self.frame_rule_advanced.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self._toggle_temporal_fields()

    def _on_temporal_toggle(self) -> None:
        self._toggle_temporal_fields()

    def _on_temporal_window_mode_change(self) -> None:
        mode = str(self.var_rule_temporal_window_mode.get() or "duration")
        if mode == "until":
            self.frame_rule_temporal_duration.grid_remove()
            self.frame_rule_temporal_until.grid()
        else:
            self.frame_rule_temporal_until.grid_remove()
            self.frame_rule_temporal_duration.grid()
        self._toggle_temporal_fields()

    def _on_temporal_mode_change(self) -> None:
        mode = str(self.var_rule_temporal_mode.get() or "any")
        if mode == "count_gte":
            self.frame_rule_temporal_count.grid()
        else:
            self.frame_rule_temporal_count.grid_remove()
        if mode == "sustained":
            self.frame_rule_temporal_sustain.grid()
            # Para sostenido real no usamos ventana ni anchor
            self.frame_rule_temporal_duration.grid_remove()
            self.frame_rule_temporal_until.grid_remove()
            try:
                self.combo_rule_anchor.configure(state="disabled")
            except Exception:
                pass
            try:
                self.rb_temporal_window_duration.configure(state="disabled")
                self.rb_temporal_window_until.configure(state="disabled")
            except Exception:
                pass
            try:
                self.chk_rule_temporal_one_shot.configure(state="disabled")
            except Exception:
                pass
        else:
            self.frame_rule_temporal_sustain.grid_remove()
            try:
                self.combo_rule_anchor.configure(state="normal")
            except Exception:
                pass
            try:
                self.rb_temporal_window_duration.configure(state="normal")
                self.rb_temporal_window_until.configure(state="normal")
            except Exception:
                pass
            try:
                self.chk_rule_temporal_one_shot.configure(state="normal")
            except Exception:
                pass
        self._toggle_temporal_fields()

    def _on_temporal_preset_change(self) -> None:
        preset = str(self.var_rule_temporal_preset.get() or "")
        if preset == "Aparece durante T":
            self.var_rule_temporal_window_mode.set("duration")
            self.var_rule_temporal_mode.set("any")
            self.var_rule_temporal_one_shot.set(True)
            if self.var_rule_temporal_window_sec.get() <= 0:
                self.var_rule_temporal_window_sec.set(30)
        elif preset == "No aparece en T":
            self.var_rule_temporal_window_mode.set("duration")
            self.var_rule_temporal_mode.set("none")
            self.var_rule_temporal_one_shot.set(True)
            if self.var_rule_temporal_window_sec.get() <= 0:
                self.var_rule_temporal_window_sec.set(30)
        elif preset == "Contar N en T":
            self.var_rule_temporal_window_mode.set("duration")
            self.var_rule_temporal_mode.set("count_gte")
            self.var_rule_temporal_one_shot.set(True)
            if self.var_rule_temporal_window_sec.get() <= 0:
                self.var_rule_temporal_window_sec.set(30)
            if self.var_rule_temporal_count.get() <= 0:
                self.var_rule_temporal_count.set(3)
        elif preset == "Entre eventos (hasta siguiente anchor)":
            self.var_rule_temporal_window_mode.set("until")
            self.var_rule_temporal_mode.set("any")
            self.var_rule_temporal_one_shot.set(True)
        elif preset == "Se mantiene S":
            self.var_rule_temporal_mode.set("sustained")
            self.var_rule_temporal_one_shot.set(False)
            if self.var_rule_temporal_sustain_sec.get() <= 0:
                self.var_rule_temporal_sustain_sec.set(3)

        self._on_temporal_window_mode_change()
        self._on_temporal_mode_change()

    def _toggle_temporal_fields(self) -> None:
        enabled = bool(self.var_rule_temporal_enabled.get())
        legacy_state = "disabled" if enabled else "normal"
        for widget in self._rule_advanced_widgets:
            try:
                widget.configure(state=legacy_state)
            except Exception:
                pass

        temporal_state = "normal" if enabled else "disabled"
        mode = str(self.var_rule_temporal_mode.get() or "any")
        for widget in self._rule_temporal_widgets:
            try:
                state = temporal_state
                if enabled and mode == "sustained":
                    if widget in {
                        self.combo_rule_anchor,
                        self.combo_rule_until,
                        self.spin_rule_temporal_window,
                        self.spin_rule_temporal_count,
                        self.spin_rule_temporal_min_interval,
                        self.rb_temporal_window_duration,
                        self.rb_temporal_window_until,
                        self.chk_rule_temporal_one_shot,
                    }:
                        state = "disabled"
                widget.configure(state=state)
            except Exception:
                pass

    def _reset_condition_fields(self) -> None:
        # Visión
        self.var_class.set("")
        self.combo_class.set("")
        self.var_detection_only.set(False)
        self._on_detection_only_toggle()
        self.var_min_count.set(1)
        self.var_max_count.set("")
        self.var_min_area.set("")
        self.var_max_area.set("")
        self.var_area_unit.set("px")
        self.var_min_conf.set("")
        self.var_window_sec.set(int(WINDOW_SHORT_SEC))
        self.var_sector.set("")
        self.var_sector_filter_mode.set("all")
        self.var_sector_eval_mode.set("aggregate")
        for var in self._sector_checkboxes.values():
            var.set(False)
        self._update_sector_checkboxes_state()

        # PLC
        # Tipo y campos de PLC numérico (para que no “se queden pegados” al editar reglas).
        self.var_plc_type.set("bit")
        self.var_plc_numeric_address.set("")
        self.var_plc_numeric_type.set("WORD")
        self.var_plc_operator.set("=")
        self.var_plc_value1.set("")
        self.var_plc_value2.set("")
        self.var_plc_condition_preset.set("")
        if self._plc_preset_labels:
            self.combo_plc_condition_preset.set("")
        self.var_plc_condition_ip.set("")
        self.var_plc_condition_area.set("M")
        self.combo_plc_condition_area.set("M")
        self.var_plc_condition_rack.set(0)
        self.var_plc_condition_slot.set(2)
        self.var_plc_condition_db.set("")
        self.var_plc_condition_byte.set(0)
        self.var_plc_debounce_ms.set(0)
        self.var_plc_condition_expected.set("1")
        self.var_plc_condition_label.set("")
        manual_default = not bool(self._plc_preset_labels)
        self.var_plc_manual_enabled.set(manual_default)
        self._toggle_plc_type_ui()
        self._toggle_plc_manual_section()
        self._update_plc_summary()

        # Regla
        self.var_rule_activation_only.set(True)
        self.var_rule_target.set("")
        self.var_rule_target_label.set("")
        # Limpiar combobox si es posible, pero se repoblará al abrir
        self.combo_rule_target.set("")
        self.var_rule_min_firings.set(1)
        self.var_rule_max_firings.set("")
        self.var_rule_window_sec.set(60)
        self.var_rule_debounce_ms.set(0)
        self.var_rule_cooldown_sec.set(0)
        self.var_rule_label.set("")
        self.var_rule_temporal_enabled.set(False)
        self.var_rule_temporal_anchor.set("")
        self.var_rule_temporal_anchor_label.set("")
        self.var_rule_temporal_window_mode.set("duration")
        self.var_rule_temporal_window_sec.set(30)
        self.var_rule_temporal_until_rule.set("")
        self.var_rule_temporal_until_label.set("")
        self.var_rule_temporal_mode.set("any")
        self.var_rule_temporal_count.set(1)
        self.var_rule_temporal_min_interval.set(0)
        self.var_rule_temporal_one_shot.set(True)
        self.var_rule_temporal_preset.set("(sin plantilla)")
        self.var_rule_temporal_sustain_sec.set(3)
        self._on_rule_condition_mode_change()
        self._on_temporal_window_mode_change()
        self._on_temporal_mode_change()
        self._toggle_temporal_fields()

    def _populate_from_payload(self, payload: dict[str, object] | None) -> None:
        self.var_name.set("Nueva regla")
        self.var_enabled.set(True)
        self.var_priority.set(0)
        self.var_trigger_mode.set("level")
        self.var_fire_debounce_ms.set(0)
        self.txt_description.delete("1.0", tk.END)
        self.var_condition_kind.set(CONDITION_KIND_VISION)
        self.var_condition_kind_label.set(self._condition_kind_labels[CONDITION_KIND_VISION])
        self._reset_condition_fields()
        self._orig_actions_cache = []
        self._snapshot_dialog_payload = None
        self._message_dialog_payload = None
        self._plc_action_payload = None
        self.var_block.set(False)
        self._selected_mute_triggers = set()
        if hasattr(self, "list_block_triggers"):
            self.list_block_triggers.selection_clear(0, tk.END)
        self.var_block_duration.set(0)
        if hasattr(self, "var_block_until_rule"):
            self.var_block_until_rule.set(self._mute_until_none_label)
            if hasattr(self, "combo_block_until"):
                self.combo_block_until.set(self._mute_until_none_label)
            self._on_mute_until_change()
        self._condition_tree = _make_condition_group("and")
        self.var_root_operator.set("and")
        self.var_root_negated.set(False)
        self._sync_root_operator_label()
        self.var_deactivation_hold_sec.set(0.0)
        self._on_trigger_mode_change()
        self._refresh_condition_list()
        self._update_condition_summary()

        # Sin condiciones ni acciones iniciales, limpiar listado visible
        self._refresh_actions_list()

        if not payload:
            self._toggle_condition_frames()
            self._refresh_actions_list()
            return

        self.var_name.set(str(payload.get("name", "Regla")))
        self.var_enabled.set(bool(payload.get("enabled", True)))
        self.var_priority.set(int(payload.get("priority", 0)))
        trigger_mode = str(payload.get("trigger_mode", "level") or "level").strip().lower()
        if trigger_mode not in {"level", "edge"}:
            trigger_mode = "level"
        self.var_trigger_mode.set(trigger_mode)
        try:
            self.var_fire_debounce_ms.set(int(payload.get("fire_debounce_ms", 0) or 0))
        except (TypeError, ValueError):
            self.var_fire_debounce_ms.set(0)
        try:
            self.var_deactivation_hold_sec.set(max(0.0, float(payload.get("deactivation_hold_sec", 0.0) or 0.0)))
        except (TypeError, ValueError):
            self.var_deactivation_hold_sec.set(0.0)
        self._on_trigger_mode_change()
        description = payload.get("description")
        if isinstance(description, str) and description.strip():
            self.txt_description.insert("1.0", description.strip())

        condition = payload.get("condition") if isinstance(payload.get("condition"), dict) else {}
        kind = str(condition.get("kind") or CONDITION_KIND_VISION).strip().lower()
        if kind not in {CONDITION_KIND_VISION, CONDITION_KIND_PLC_BIT, CONDITION_KIND_RULE}:
            kind = CONDITION_KIND_VISION
        self.var_condition_kind.set(kind)
        self.var_condition_kind_label.set(self._condition_kind_labels[kind])

        if kind == CONDITION_KIND_PLC_BIT:
            self._populate_plc_condition(condition)
        elif kind == CONDITION_KIND_RULE:
            self._populate_rule_condition(condition)
        else:
            self._populate_vision_condition(condition)

        actions = payload.get("actions") if isinstance(payload.get("actions"), list) else []
        for action in actions:
            if not isinstance(action, dict):
                continue
            action_kind = str(action.get("kind"))
            params = action.get("params") if isinstance(action.get("params"), dict) else {}
            if action_kind in {"block_classes", "mute_triggers", "block_triggers"}:
                targets = params.get("triggers")
                if isinstance(targets, (list, tuple, set)):
                    self.var_block.set(True)
                    self._selected_mute_triggers = {
                        str(item.get("rule_id", "")) if isinstance(item, dict) else str(item)
                        for item in targets
                        if (isinstance(item, dict) and item.get("rule_id")) or isinstance(item, (str, int))
                    }
                    self._restore_mute_selection()
                duration = params.get("duration_sec")
                if duration is not None:
                    try:
                        self.var_block_duration.set(int(duration))
                    except (TypeError, ValueError):
                        self.var_block_duration.set(0)
                until_rule_id = params.get("until_rule_id") if isinstance(params, dict) else None
                if until_rule_id:
                    until_rule_id = str(until_rule_id).strip()
                    if until_rule_id:
                        self.var_block_until_rule.set(until_rule_id)
                        # Resolver label en combobox
                        for rid, label in self._mute_until_choices:
                            if rid == until_rule_id:
                                self.combo_block_until.set(label)
                                break
                        else:
                            self.combo_block_until.set(until_rule_id)
                self._on_mute_until_change()
                continue
            if action_kind == "show_message":
                msg_payload = copy.deepcopy(params)
                if isinstance(msg_payload, dict):
                    msg_payload["duration_sec"] = _coerce_message_duration_sec(msg_payload, default_sec=4.0)
                    msg_payload.pop("duration_ms", None)
                self._message_dialog_payload = msg_payload
                continue
            if action_kind == "take_snapshot":
                self._snapshot_dialog_payload = copy.deepcopy(params)
                continue
            if action_kind == "send_plc":
                self._plc_action_payload = copy.deepcopy(params)
                continue
            self._orig_actions_cache.append(copy.deepcopy(action))
        tree_payload = _normalize_condition_tree(payload.get("condition_tree"))
        normalized_condition = _normalize_rule_condition(condition) if isinstance(condition, dict) else {}
        if tree_payload is None and normalized_condition:
            tree_payload = _wrap_condition_as_tree(normalized_condition)
        if tree_payload is None:
            tree_payload = _make_condition_group(self.var_root_operator.get() or "and")
        elif tree_payload.get("type") != "group":
            primary_condition = _extract_primary_condition(tree_payload) or normalized_condition
            tree_payload = _wrap_condition_as_tree(primary_condition) if primary_condition else _make_condition_group("and")
        operator = tree_payload.get("operator", "and") if tree_payload.get("type") == "group" else "and"
        if operator not in {"and", "or"}:
            operator = "and"
        self._condition_tree = tree_payload
        self.var_root_operator.set(operator)
        self.var_root_negated.set(bool(tree_payload.get("negated")))
        self._sync_root_operator_label()
        self._refresh_condition_list()
        self._update_condition_summary()
        self._refresh_actions_list()
        # Solo mostrar placeholder si no hay condiciones
        has_conditions = bool(self._get_tree_children())
        self._show_trigger_placeholder(not has_conditions)
        self._toggle_condition_frames()

    def _select_condition_index(self, index: int | None) -> None:
        if not hasattr(self, "condition_tree"):
            return
        self.condition_tree.selection_remove(self.condition_tree.selection())
        if index is None:
            self._editing_node_id = None
            return
        children = self._get_tree_children()
        if not (0 <= index < len(children)):
            self._editing_node_id = None
            return
        self.condition_tree.selection_set(str(index))
        self.condition_tree.see(str(index))
        self._on_condition_selected()
        # self._start_blinking_save()  # Eliminado parpadeo al seleccionar

    def _on_accept(self) -> None:
        tree = self._prepare_condition_tree_payload()
        if tree is None:
            return
        condition = _extract_primary_condition(tree)
        if not condition:
            messagebox.showerror("Condiciones", "Debes definir al menos una condición.")
            return

        actions: list[dict[str, object]] = [copy.deepcopy(item) for item in self._orig_actions_cache]
        if self.var_block.get():
            targets = self._get_selected_mute_triggers()
            if not targets:
                messagebox.showerror("Reacciones", "Selecciona al menos un trigger a deshabilitar.")
                return
            params: dict[str, object] = {"triggers": targets}
            until_label = self.combo_block_until.get() if hasattr(self, "combo_block_until") else ""
            until_id = ""
            if until_label and until_label != self._mute_until_none_label:
                for rid, label in self._mute_until_choices:
                    if label == until_label:
                        until_id = rid
                        break
                if not until_id:
                    until_id = str(self.var_block_until_rule.get() or "").strip()
            if until_id:
                params["until_rule_id"] = until_id
            else:
                duration = max(0, int(self.var_block_duration.get()))
                if duration > 0:
                    params["duration_sec"] = duration
            actions.append({"kind": "mute_triggers", "params": params})

        if self._snapshot_dialog_payload:
            actions.append({"kind": "take_snapshot", "params": copy.deepcopy(self._snapshot_dialog_payload)})
        if self._message_dialog_payload:
            actions.append({"kind": "show_message", "params": copy.deepcopy(self._message_dialog_payload)})
        if self._plc_action_payload:
            actions.append({"kind": "send_plc", "params": copy.deepcopy(self._plc_action_payload)})

        rule_id = self._orig_payload.get("rule_id") if self._orig_payload else uuid.uuid4().hex
        self.result = {
            "rule_id": rule_id,
            "name": self.var_name.get().strip() or "Regla",
            "enabled": bool(self.var_enabled.get()),
            "priority": int(self.var_priority.get()),
            "trigger_mode": str(self.var_trigger_mode.get() or "level"),
            "fire_debounce_ms": int(self.var_fire_debounce_ms.get() or 0),
            "deactivation_hold_sec": max(0.0, float(self.var_deactivation_hold_sec.get() or 0.0)),
            "description": self.txt_description.get("1.0", tk.END).strip(),
            "condition": condition,
            "condition_tree": tree,
            "actions": actions,
        }
        self.window.destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self.window.destroy()

    def _get_rule_reference_catalog(self) -> RuleReferenceCatalog | None:
        if not self._service:
            return None
        try:
            return build_rule_reference_catalog(self._service.profile_manager.get_active_rules())
        except Exception:
            return None

    @staticmethod
    def _find_rule_choice_label(choices: Sequence[tuple[str, str]], rule_id: str) -> str:
        for current_rule_id, label in choices:
            if current_rule_id == rule_id:
                return label
        return ""

    def _get_available_rules_for_monitor(self) -> list[tuple[str, str]]:
        if not self._service:
            return []
        current_id = str(self._orig_payload.get("rule_id", "")) if self._orig_payload else ""
        options: list[tuple[str, str]] = []
        try:
            rules = self._service.profile_manager.get_active_rules()
            catalog = build_rule_reference_catalog(rules)
            sorted_rules = sorted(
                rules,
                key=lambda rule: _resolve_rule_target_label(rule.get("rule_id", ""), catalog).lower(),
            )
            for rule in sorted_rules:
                rid = str(rule.get("rule_id", "") or "").strip()
                if not rid or rid == current_id:
                    continue
                options.append((rid, _resolve_rule_target_label(rid, catalog)))
        except Exception:
            pass
        return options

    def _update_rule_target_options(self) -> None:
        choices = self._get_available_rules_for_monitor()
        self._rule_target_choices = choices
        self._rule_anchor_choices = choices
        self._rule_until_choices = choices
        values = [label for _, label in choices]
        self.combo_rule_target.configure(values=values)
        if hasattr(self, "combo_rule_anchor"):
            self.combo_rule_anchor.configure(values=values)
        if hasattr(self, "combo_rule_until"):
            self.combo_rule_until.configure(values=values)
        
        # Si hay valor seleccionado, verificar que siga existiendo
        current_label = self.combo_rule_target.get()
        if current_label and current_label not in values:
             pass 
        if hasattr(self, "combo_rule_anchor"):
            current_anchor = self.combo_rule_anchor.get()
            if current_anchor and current_anchor not in values:
                pass
        if hasattr(self, "combo_rule_until"):
            current_until = self.combo_rule_until.get()
            if current_until and current_until not in values:
                pass

    def _populate_rule_condition(self, condition: dict[str, object]) -> None:
        self._reset_condition_fields()
        self._update_rule_target_options()
        rule_ref_catalog = self._get_rule_reference_catalog()
        rid = str(condition.get("rule_id") or "").strip()
        self.var_rule_target.set(rid)
        found_label = self._find_rule_choice_label(self._rule_target_choices, rid)
        if found_label:
            self.var_rule_target_label.set(found_label)
        elif rid:
            self.var_rule_target_label.set(_resolve_rule_target_label(rid, rule_ref_catalog))

        activation_only = bool(condition.get("activation_only"))
        self.var_rule_activation_only.set(activation_only)
        if not activation_only:
            self.var_rule_min_firings.set(int(condition.get("min_firings", 1)))

            max_f = condition.get("max_firings")
            if max_f is not None:
                self.var_rule_max_firings.set(str(max_f))

            self.var_rule_window_sec.set(int(condition.get("window_sec", 60)))
            self.var_rule_debounce_ms.set(int(condition.get("debounce_ms", 0)))
            self.var_rule_cooldown_sec.set(int(condition.get("cooldown_sec", 0)))
            self.var_rule_label.set(str(condition.get("label", "")))

        temporal = condition.get("temporal") if isinstance(condition.get("temporal"), dict) else None
        if not activation_only and temporal and bool(temporal.get("enabled")):
            self.var_rule_temporal_enabled.set(True)

            anchor_id = str(temporal.get("anchor_rule_id", "")).strip()
            self.var_rule_temporal_anchor.set(anchor_id)
            anchor_label = self._find_rule_choice_label(self._rule_anchor_choices, anchor_id)
            if anchor_label:
                self.var_rule_temporal_anchor_label.set(anchor_label)
            elif anchor_id:
                self.var_rule_temporal_anchor_label.set(_resolve_rule_target_label(anchor_id, rule_ref_catalog))

            until_id = str(temporal.get("until_rule_id", "")).strip()
            if until_id:
                self.var_rule_temporal_window_mode.set("until")
                self.var_rule_temporal_until_rule.set(until_id)
                until_label = self._find_rule_choice_label(self._rule_until_choices, until_id)
                if until_label:
                    self.var_rule_temporal_until_label.set(until_label)
                else:
                    self.var_rule_temporal_until_label.set(_resolve_rule_target_label(until_id, rule_ref_catalog))
            else:
                self.var_rule_temporal_window_mode.set("duration")
                try:
                    self.var_rule_temporal_window_sec.set(int(temporal.get("window_sec", 30) or 30))
                except (TypeError, ValueError):
                    self.var_rule_temporal_window_sec.set(30)

            mode = str(temporal.get("mode", "any") or "any")
            if mode not in {"any", "none", "count_gte", "sustained"}:
                mode = "any"
            self.var_rule_temporal_mode.set(mode)

            try:
                self.var_rule_temporal_count.set(int(temporal.get("count", 1) or 1))
            except (TypeError, ValueError):
                self.var_rule_temporal_count.set(1)
            try:
                self.var_rule_temporal_min_interval.set(int(temporal.get("min_interval_sec", 0) or 0))
            except (TypeError, ValueError):
                self.var_rule_temporal_min_interval.set(0)
            try:
                self.var_rule_temporal_sustain_sec.set(int(temporal.get("sustain_sec", 3) or 3))
            except (TypeError, ValueError):
                self.var_rule_temporal_sustain_sec.set(3)

            self.var_rule_temporal_one_shot.set(bool(temporal.get("one_shot", True)))
            self.var_rule_temporal_preset.set("(sin plantilla)")
        else:
            self.var_rule_temporal_enabled.set(False)

        self._on_rule_condition_mode_change()
        self._on_temporal_window_mode_change()
        self._on_temporal_mode_change()
        self._toggle_temporal_fields()

    def _collect_condition_rule(self) -> dict[str, object] | None:
        label = self.var_rule_target_label.get().strip()
        rule_id = str(self.var_rule_target.get() or "").strip()

        if label:
            for rid, l in self._rule_target_choices:
                if l == label:
                    rule_id = rid
                    break

        if not rule_id:
            messagebox.showerror("Condición", "Debes seleccionar una regla a monitorear.")
            return None

        if bool(self.var_rule_activation_only.get()):
            return {
                "kind": CONDITION_KIND_RULE,
                "rule_id": rule_id,
                "activation_only": True,
            }

        try:
            min_f = int(self.var_rule_min_firings.get())
            window = int(self.var_rule_window_sec.get())
        except ValueError:
             messagebox.showerror("Condición", "Valores numéricos inválidos.")
             return None
             
        max_f_raw = self.var_rule_max_firings.get().strip()
        max_f = int(max_f_raw) if max_f_raw else None
        
        debounce = int(self.var_rule_debounce_ms.get() or 0)
        cooldown = int(self.var_rule_cooldown_sec.get() or 0)
        temporal_payload: dict[str, object] | None = None
        if bool(self.var_rule_temporal_enabled.get()):
            anchor_label = self.var_rule_temporal_anchor_label.get().strip()
            anchor_id = str(self.var_rule_temporal_anchor.get() or "").strip()
            if anchor_label:
                for rid, l in self._rule_anchor_choices:
                    if l == anchor_label:
                        anchor_id = rid
                        break
            mode = str(self.var_rule_temporal_mode.get() or "any")
            if mode not in {"any", "none", "count_gte", "sustained"}:
                mode = "any"
            window_mode = str(self.var_rule_temporal_window_mode.get() or "duration")
            until_id = ""
            window_sec = 0
            if mode != "sustained":
                if not anchor_id:
                    messagebox.showerror("Condición", "Selecciona una regla anchor válida.")
                    return None
                if window_mode == "until":
                    until_label = self.var_rule_temporal_until_label.get().strip()
                    until_id = str(self.var_rule_temporal_until_rule.get() or "").strip()
                    if until_label:
                        for rid, l in self._rule_until_choices:
                            if l == until_label:
                                until_id = rid
                                break
                    if not until_id:
                        messagebox.showerror("Condición", "Selecciona una regla de cierre válida (hasta regla).")
                        return None
                else:
                    try:
                        window_sec = max(1, int(self.var_rule_temporal_window_sec.get()))
                    except (TypeError, ValueError):
                        messagebox.showerror("Condición", "La ventana temporal debe ser un entero positivo.")
                        return None
                if mode == "none" and window_mode == "until":
                    messagebox.showerror("Condición", "El modo 'none' requiere una ventana con duración.")
                    return None

            temporal_payload = {
                "enabled": True,
                "mode": mode,
                "one_shot": bool(self.var_rule_temporal_one_shot.get()),
            }
            if mode != "sustained":
                temporal_payload["anchor_rule_id"] = anchor_id
                if until_id:
                    temporal_payload["until_rule_id"] = until_id
                else:
                    temporal_payload["window_sec"] = window_sec

            if mode == "count_gte":
                try:
                    count_needed = int(self.var_rule_temporal_count.get() or 1)
                except (TypeError, ValueError):
                    count_needed = 1
                try:
                    min_interval = int(self.var_rule_temporal_min_interval.get() or 0)
                except (TypeError, ValueError):
                    min_interval = 0
                temporal_payload["count"] = max(1, count_needed)
                temporal_payload["min_interval_sec"] = max(0, min_interval)
            if mode == "sustained":
                try:
                    sustain_sec = int(self.var_rule_temporal_sustain_sec.get() or 1)
                except (TypeError, ValueError):
                    sustain_sec = 1
                temporal_payload["sustain_sec"] = max(1, sustain_sec)

        return {
            "kind": CONDITION_KIND_RULE,
            "rule_id": rule_id,
            "min_firings": min_f,
            "max_firings": max_f,
            "window_sec": window,
            "debounce_ms": debounce,
            "cooldown_sec": cooldown,
            "label": self.var_rule_label.get().strip(),
            **({"temporal": temporal_payload} if temporal_payload else {}),
        }

    def _populate_vision_condition(self, condition: dict[str, object]) -> None:
        self._reset_condition_fields()
        classe = str(condition.get("class_name") or condition.get("class") or "").strip()
        if classe:
            self.var_class.set(classe)
            self.combo_class.set(classe if classe in self.combo_class.cget("values") else classe)

        try:
            min_count = int(condition.get("min_count", 1))
        except (TypeError, ValueError):
            min_count = 1
        self.var_min_count.set(max(0, min_count))

        max_count = condition.get("max_count")
        if isinstance(max_count, (int, float)):
            self.var_max_count.set(str(int(max_count)))

        for key, target in (("min_area", self.var_min_area), ("max_area", self.var_max_area)):
            value = condition.get(key)
            if value is not None:
                try:
                    target.set(self._format_float(value))
                except Exception:  # noqa: BLE001
                    target.set(str(value))

        area_unit = str(condition.get("area_unit", "px")).strip().lower()
        if area_unit:
            self.var_area_unit.set(area_unit)
            self.combo_plc_condition_area.set(area_unit.upper()) if False else None

        min_conf = condition.get("min_conf")
        if min_conf is None:
            min_conf = condition.get("min_confidence")
        if min_conf is not None:
            try:
                self.var_min_conf.set(self._format_float(min_conf))
            except Exception:  # noqa: BLE001
                self.var_min_conf.set(str(min_conf))

        window_sec = condition.get("window_sec")
        if window_sec is not None:
            try:
                self.var_window_sec.set(int(window_sec))
            except (TypeError, ValueError):
                self.var_window_sec.set(int(WINDOW_SHORT_SEC))

        # Modo simple: solo detectar presencia
        detection_only = bool(condition.get("detection_only"))
        self.var_detection_only.set(detection_only)
        self._on_detection_only_toggle()

        # NUEVO: Cargar sector(es)
        sector_val = condition.get("sector")
        if sector_val is None:
            self.var_sector.set("")
        elif isinstance(sector_val, list):
            self.var_sector.set(",".join(str(s) for s in sector_val))
        else:
            self.var_sector.set(str(sector_val))
        self._sync_sector_from_textfield()

        # NUEVO: Cargar modo de evaluación de sectores
        sector_mode = str(condition.get("sector_mode", "aggregate")).strip().lower()
        self.var_sector_eval_mode.set(sector_mode if sector_mode in ("aggregate", "any") else "aggregate")

    def _populate_plc_condition(self, condition: dict[str, object]) -> None:
        self._reset_condition_fields()

        preset_id = str(condition.get("preset_id", "")).strip()
        preset_label = self._plc_preset_label_by_id.get(preset_id, "")
        if preset_label:
            self.var_plc_condition_preset.set(preset_label)
            self.combo_plc_condition_preset.set(preset_label)

        plc_mode = str(condition.get("plc_mode", "bit")).strip().lower()
        if plc_mode == "numeric":
            self.var_plc_type.set("numeric")
            self.var_plc_numeric_address.set(str(condition.get("address", "")))
            data_type = str(condition.get("data_type", "WORD")).strip().upper()
            if data_type not in PLC_NUMERIC_TYPES:
                data_type = "WORD"
            self.var_plc_numeric_type.set(data_type)
            self.var_plc_operator.set(str(condition.get("operator", "=")))
            self.var_plc_value1.set(str(condition.get("value1", "")))
            self.var_plc_value2.set(str(condition.get("value2", "")))
            self._toggle_plc_type_ui()
            
            # Label also exists in numeric
            label = str(condition.get("label", "")).strip()
            self.var_plc_condition_label.set(label)

            # Para numérico, también debe respetarse el modo preset/manual y quedar reflejado en la UI.
            manual_required = (not preset_label) or (not self._plc_preset_labels)
            self.var_plc_manual_enabled.set(manual_required)
            self._toggle_plc_manual_section()
            self._update_plc_summary()
            return

        self.var_plc_type.set("bit")
        self._toggle_plc_type_ui()

        ip = str(condition.get("ip", "")).strip()
        self.var_plc_condition_ip.set(ip)

        area = str(condition.get("area", "M")).strip().upper()
        if area not in {"M", "DB", "Q", "I"}:
            area = "M"
        self.var_plc_condition_area.set(area)
        self.combo_plc_condition_area.set(area)

        try:
            rack = int(condition.get("rack", 0))
        except (TypeError, ValueError):
            rack = 0
        self.var_plc_condition_rack.set(max(0, rack))

        try:
            slot = int(condition.get("slot", 2))
        except (TypeError, ValueError):
            slot = 2
        self.var_plc_condition_slot.set(max(0, slot))

        db_number = condition.get("db_number")
        if db_number is not None:
            self.var_plc_condition_db.set(str(db_number))

        try:
            byte_index = int(condition.get("byte_index", 0))
        except (TypeError, ValueError):
            byte_index = 0
        self.var_plc_condition_byte.set(max(0, byte_index))

        try:
            bit_index = int(condition.get("bit_index", 0))
        except (TypeError, ValueError):
            bit_index = 0
        self.var_plc_condition_bit.set(max(0, min(7, bit_index)))

        val = condition.get("expected_value")
        if val is None:
            val = condition.get("expected", 1)
        if isinstance(val, bool):
            expected = "1" if val else "0"
        else:
            expected = str(val).strip()
            if expected not in {"0", "1"}:
                expected = "1"
        self.var_plc_condition_expected.set(expected)

        label = str(condition.get("label", "")).strip()
        self.var_plc_condition_label.set(label)

        # Si hay preset seleccionado, NO forzamos manual aunque existan campos avanzados.
        # Esto evita que el usuario “pierda” visualmente el preset en condiciones numéricas/legacy.
        manual_required = (not preset_label) or (not self._plc_preset_labels)
        self.var_plc_manual_enabled.set(manual_required)
        self._toggle_plc_manual_section()
        self._update_plc_summary()

    def _collect_condition_vision(self) -> dict[str, object] | None:
        selected_class = self.var_class.get().strip()
        if not selected_class:
            messagebox.showerror("Condición", "Debes seleccionar una clase para el trigger de visión.")
            return None

        # Parsear sector(es) SIEMPRE (antes de detection_only check)
        sector_value = None
        sector_text = self.var_sector.get().strip()
        if sector_text:
            if "," in sector_text:
                try:
                    sector_value = [int(s.strip()) for s in sector_text.split(",") if s.strip()]
                except ValueError:
                    messagebox.showerror("Condición", "Los sectores deben ser números enteros separados por comas.")
                    return None
            else:
                try:
                    sector_value = int(sector_text)
                except ValueError:
                    messagebox.showerror("Condición", "El sector debe ser un número entero.")
                    return None

        # Modo de evaluación de sectores
        sector_mode = (self.var_sector_eval_mode.get() or "aggregate").strip().lower()
        if sector_mode not in ("aggregate", "any"):
            sector_mode = "aggregate"

        # Modo simple: solo detectar presencia
        detection_only = bool(self.var_detection_only.get())
        if detection_only:
            result = {
                "kind": CONDITION_KIND_VISION,
                "class_name": selected_class,
                "class": selected_class,
                "detection_only": True,
                "sector_mode": sector_mode,
            }
            if sector_value is not None:
                result["sector"] = sector_value
            return result

        # Modo avanzado: validar y recopilar todos los parámetros
        min_count = max(0, int(self.var_min_count.get()))
        max_count_text = (self.var_max_count.get() or "").strip()
        max_count: int | None = None
        if max_count_text:
            try:
                max_count = max(0, int(max_count_text))
            except (TypeError, ValueError):
                messagebox.showerror("Condición", "El máximo de apariciones debe ser un número entero.")
                return None
            if max_count and max_count < min_count:
                messagebox.showerror("Condición", "El máximo de apariciones debe ser mayor o igual al mínimo.")
                return None

        min_area = self._parse_float(self.var_min_area.get())
        max_area = self._parse_float(self.var_max_area.get())
        if min_area is not None and min_area < 0:
            messagebox.showerror("Condición", "El área mínima no puede ser negativa.")
            return None
        if max_area is not None and max_area < 0:
            messagebox.showerror("Condición", "El área máxima no puede ser negativa.")
            return None
        if min_area is not None and max_area is not None and max_area < min_area:
            messagebox.showerror("Condición", "El área máxima debe ser mayor o igual al área mínima.")
            return None

        min_conf = self._parse_float(self.var_min_conf.get())
        if min_conf is not None and not 0 <= min_conf <= 1:
            messagebox.showerror("Condición", "La confianza mínima debe estar entre 0 y 1.")
            return None

        window_sec = max(0, int(self.var_window_sec.get() or 0))

        condition: dict[str, object] = {
            "kind": CONDITION_KIND_VISION,
            "class_name": selected_class,
            "min_count": min_count,
        }
        # Compatibilidad con reglas antiguas que persistían la clave "class"
        condition["class"] = selected_class
        if max_count is not None:
            condition["max_count"] = max_count
        if min_area is not None:
            condition["min_area"] = min_area
        if max_area is not None:
            condition["max_area"] = max_area
        area_unit = (self.var_area_unit.get() or "px").strip().lower()
        if area_unit:
            condition["area_unit"] = area_unit
        if min_conf is not None:
            condition["min_conf"] = min_conf
        if window_sec:
            condition["window_sec"] = window_sec

        # Añadir sector y sector_mode (ya parseados arriba)
        if sector_value is not None:
            condition["sector"] = sector_value
        condition["sector_mode"] = sector_mode

        return condition

    def _toggle_plc_type_ui(self) -> None:
        """Muestra/Oculta secciones según Bit o Numérico"""
        mode = self.var_plc_type.get()
        # Mantener consistencia de la seccion de conexion (Preset / Manual)
        self._toggle_plc_manual_section()

        if mode == "numeric":
            # Ocultar campos especificos de BIT (byte, bit, expected)
            # Esto asume que están en un frame separado o mezclados.
            # En _build_condition_frames, parecen estar en self.frame_condition_plc directamente.
            # No hay un sub-frame 'frame_plc_bit'. Deberíamos haber creado uno.
            # Como parche rápido, deshabilitaremos/ocultaremos los widgets de bit si es posible,
            # pero dado que están en el grid principal, es sucio.
            # MEJOR: Mostrar Numérico y Ocultar Bit.
            # Para esto, necesitamos saber qué widgets son de bit.
            # Widgets de bit: lbl_plc_byte, spin_plc_byte, lbl_plc_bit, spin_plc_bit, lbl_plc_expected, radio_expected_1/0
            
            # Sin embargo, en _build_condition_frames NO AGRUPAMOS los de bit. 
            # Deberíamos moverlos a un frame o gestionarlos individualmente.
            # Asumiremos que el usuario creó _build_condition_frames correctamente o lo editaremos.
            # Revisando _build_condition_frames (no lo he editado para agrupar).
            # Voy a ocultar los widgets de bit individualmente aquí.
            if hasattr(self, "_frame_plc_byte_label"):
                self._frame_plc_byte_label.grid_remove()
            elif hasattr(self, "lbl_plc_byte"):
                self.lbl_plc_byte.grid_remove()
            self.spin_plc_byte.grid_remove()
            if hasattr(self, "lbl_plc_bit"):
                self.lbl_plc_bit.grid_remove()
            self.spin_plc_bit.grid_remove()
            if hasattr(self, "lbl_plc_expected"):
                self.lbl_plc_expected.grid_remove()
            self.rb_plc_expected_1.grid_remove()
            self.rb_plc_expected_0.grid_remove()
            self.frame_plc_numeric.grid()
            self._on_plc_operator_change()
        else:
            # Mostrar Bit
            if hasattr(self, "_frame_plc_byte_label"):
                self._frame_plc_byte_label.grid()
            elif hasattr(self, "lbl_plc_byte"):
                self.lbl_plc_byte.grid()
            self.spin_plc_byte.grid()
            if hasattr(self, "lbl_plc_bit"):
                self.lbl_plc_bit.grid()
            self.spin_plc_bit.grid()
            if hasattr(self, "lbl_plc_expected"):
                self.lbl_plc_expected.grid()
            self.rb_plc_expected_1.grid()
            self.rb_plc_expected_0.grid()
            self.frame_plc_numeric.grid_remove()

    def _on_plc_operator_change(self, *_: object) -> None:
        """Ajusta inputs de valores según operador (between requiere 2 valores)"""
        op = self.var_plc_operator.get()
        if op == "between":
            self.lbl_plc_and.pack(side="left", padx=4)
            self.entry_plc_value2.pack(side="left")
        else:
            self.lbl_plc_and.pack_forget()
            self.entry_plc_value2.pack_forget()

    def _collect_condition_plc(self) -> dict[str, object] | None:
        kind = CONDITION_KIND_PLC_BIT
        mode = self.var_plc_type.get()

        # Datos comunes de conexión
        preset_label = (self.var_plc_condition_preset.get() or "").strip()
        preset_payload = self._plc_preset_by_label.get(preset_label)
        preset_id = str(preset_payload.get("preset_id", "")).strip() if preset_payload else ""
        
        ip = self.var_plc_condition_ip.get().strip()
        area = self.var_plc_condition_area.get().strip()
        rack = self.var_plc_condition_rack.get()
        slot = self.var_plc_condition_slot.get()
        db_number_raw = self.var_plc_condition_db.get().strip()
        db_number = int(db_number_raw) if db_number_raw else None
        
        base_payload = {
            "kind": kind,
            "plc_mode": mode,
            "label": self.var_plc_condition_label.get().strip(),
            "preset_id": preset_id,
        }
        
        # Si no hay preset o estamos en manual, usar datos manuales
        if not preset_id or self.var_plc_manual_enabled.get():
            base_payload.update({
                "ip": ip,
                "area": area,
                "rack": rack,
                "slot": slot,
                "db_number": db_number,
            })
        
        if mode == "numeric":
            address = self.var_plc_numeric_address.get().strip()
            if not address:
                messagebox.showwarning("Condición PLC", "Debes indicar una dirección S7 (ej: DB6.DBW0).")
                return None
            
            # Extender payload base
            base_payload.update({
                "address": address,
                "data_type": self.var_plc_numeric_type.get(),
                "operator": self.var_plc_operator.get(),
                "value1": self.var_plc_value1.get().strip(),
                "value2": self.var_plc_value2.get().strip(),
            })
            return base_payload
        
        # Modo BIT original
        byte_index = self.var_plc_condition_byte.get()
        bit_index = self.var_plc_condition_bit.get()
        expected = self.var_plc_condition_expected.get()
        
        base_payload.update({
            "byte_index": byte_index,
            "bit_index": bit_index,
            "expected_value": expected == "1",
        })
        return base_payload

    def _on_detection_only_toggle(self) -> None:
        """Muestra u oculta los campos avanzados según el estado del checkbox detection_only."""
        if not hasattr(self, "frame_vision_advanced"):
            return
        if bool(self.var_detection_only.get()):
            self.frame_vision_advanced.grid_remove()
        else:
            self.frame_vision_advanced.grid(row=2, column=0, columnspan=2, sticky="nsew")

    def _on_plc_preset_change(self, *_: object) -> None:
        if not self._plc_preset_labels:
            return
        selection = (self.combo_plc_condition_preset.get() or "").strip()
        if selection:
            self.var_plc_manual_enabled.set(False)
        else:
            self.var_plc_manual_enabled.set(True)
        self._toggle_plc_manual_section()
        self._update_plc_summary()

    def _toggle_plc_manual_section(self) -> None:
        if not hasattr(self, "frame_plc_manual") or self._plc_manual_row is None:
            return
        manual_forced = not self._plc_preset_labels
        manual_active = manual_forced or bool(self.var_plc_manual_enabled.get())
        self.var_plc_manual_enabled.set(manual_active)
        if hasattr(self, "rb_plc_use_preset"):
            try:
                state = "normal" if self._plc_preset_labels else "disabled"
                self.rb_plc_use_preset.configure(state=state)
                self.rb_plc_manual.configure(state="normal")
            except Exception:
                pass
        if hasattr(self, "combo_plc_condition_preset"):
            if self._plc_preset_labels:
                preset_state = "disabled" if manual_active else "readonly"
            else:
                preset_state = "disabled"
            try:
                self.combo_plc_condition_preset.configure(state=preset_state)
            except Exception:
                pass
        if manual_active:
            self.frame_plc_manual.grid(
                row=self._plc_manual_row,
                column=0,
                columnspan=2,
                sticky="nsew",
                pady=(6, 0),
            )
        else:
            self.frame_plc_manual.grid_remove()
        self._update_plc_summary()

    def _update_plc_summary(self) -> None:
        """Actualiza el texto resumen rápido del header PLC."""
        try:
            preset_label = (self.combo_plc_condition_preset.get() or "").strip()
        except Exception:
            preset_label = ""

        manual = bool(self.var_plc_manual_enabled.get())
        mode_text = "Manual" if manual else (preset_label or "Preset")

        if self.var_plc_type.get() == "numeric":
            addr = (self.var_plc_numeric_address.get() or "").strip()
            op = (self.var_plc_operator.get() or "").strip()
            v1 = (self.var_plc_value1.get() or "").strip()
            v2 = (self.var_plc_value2.get() or "").strip()
            if op == "between" and v1 and v2:
                cond = f"{addr} between {v1} y {v2}"
            elif addr and op and v1:
                cond = f"{addr} {op} {v1}"
            else:
                cond = addr or "Numérico"
        else:
            byte = self.var_plc_byte.get()
            bit = self.var_plc_bit.get()
            expected = self.var_plc_expected.get()
            cond = f"M{byte}.{bit}={expected}"

        label = (self.var_plc_condition_label.get() or "").strip()
        suffix = f" · {label}" if label else ""
        text = f"{mode_text} · {cond}{suffix}"
        try:
            self.var_plc_quick_summary.set(text)
        except Exception:
            pass

    @staticmethod
    def _parse_float(text: str) -> float | None:
        text = (text or "").strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _format_float(value: object) -> str:
        try:
            return "" if value is None else f"{float(value):.2f}"
        except (TypeError, ValueError):
            return ""

    def _on_rule_add_snapshot(self) -> None:
        initial = self._snapshot_dialog_payload
        # Si ya existe un payload, permitimos borrarlo
        show_delete = (initial is not None)
        
        dialog = _SnapshotDialog(self.window, initial or {"label": "", "annotate": False}, allow_delete=show_delete)
        result = dialog.show()
        
        # Si result es False (delete marker) -> eliminamos payload
        if result is False:
             self._snapshot_dialog_payload = None
             self._update_rule_summary()
             self._refresh_actions_list()
        # Si result es un dict -> actualizamos/creamos
        elif result is not None:
            self._snapshot_dialog_payload = result
            self._update_rule_summary()
            self._refresh_actions_list()

    def _on_rule_add_message(self) -> None:
        initial = self._message_dialog_payload or {
            "text": "",
            "color": DEFAULT_MESSAGE_COLOR,
            "duration_sec": 4.0,
            "opacity": 0.8,
        }
        dialog = _MessageDialog(self.window, initial)
        result = dialog.show()
        if result is not None:
            self._message_dialog_payload = result
            self._update_rule_summary()
            self._refresh_actions_list()

    def _on_rule_add_plc(self) -> None:
        initial_payload = {"kind": "send_plc", "params": self._plc_action_payload or {}}
        dialog = _ActionEditorDialog(self.window, initial_payload, presets=self._plc_presets_cache)
        result = dialog.show()
        if result is not None and result.get("kind") == "send_plc":
            params = result.get("params")
            if isinstance(params, dict):
                self._plc_action_payload = copy.deepcopy(params)
                self._update_rule_summary()
                self._refresh_actions_list()

    def _refresh_actions_list(self) -> None:
        if not hasattr(self, "list_actions"):
            return
        try:
            self.list_actions.delete(0, tk.END)
        except Exception:
            return
        self._actions_list_data = []

        if self._snapshot_dialog_payload is not None:
            lbl = "📸 Captura"
            name = self._snapshot_dialog_payload.get("label")
            if name:
                lbl = f"📸 Captura: {name}"
            self._actions_list_data.append({"type": "snapshot"})
            self.list_actions.insert(tk.END, lbl)

        if self._message_dialog_payload is not None:
            text = str(self._message_dialog_payload.get("text", "")).strip()
            lbl = f"💬 Mensaje: {text[:30]}" if text else "💬 Mensaje"
            self._actions_list_data.append({"type": "message"})
            self.list_actions.insert(tk.END, lbl)

        if self._plc_action_payload is not None:
            tag = str(self._plc_action_payload.get("tag", "")).strip()
            lbl = f"🔌 PLC: {tag}" if tag else "🔌 PLC"
            self._actions_list_data.append({"type": "plc"})
            self.list_actions.insert(tk.END, lbl)

        # Acciones adicionales que ya estaban en cache
        for action in self._orig_actions_cache:
            kind = action.get("kind", "otro")
            self._actions_list_data.append({"type": kind, "action": action})
            self.list_actions.insert(tk.END, f"⚙️ {AUTOMATION_ACTION_KINDS.get(kind, kind)}")

    def _on_action_edit(self) -> None:
        if not hasattr(self, "list_actions"):
            return
        selection = self.list_actions.curselection()
        if not selection:
            messagebox.showinfo("Acciones", "Selecciona una acción para editar.")
            return
        idx = int(selection[0])
        if idx < 0 or idx >= len(self._actions_list_data):
            return
        item = self._actions_list_data[idx]
        itype = item.get("type")
        if itype == "snapshot":
            self._on_rule_add_snapshot()
        elif itype == "message":
            self._on_rule_add_message()
        elif itype == "plc":
            self._on_rule_add_plc()
        else:
            messagebox.showinfo("Acciones", "Esta acción no es editable desde aquí.")

    def _on_action_delete(self) -> None:
        if not hasattr(self, "list_actions"):
            return
        selection = self.list_actions.curselection()
        if not selection:
            messagebox.showinfo("Acciones", "Selecciona una acción para borrar.")
            return
        idx = int(selection[0])
        if idx < 0 or idx >= len(self._actions_list_data):
            return
        item = self._actions_list_data[idx]
        itype = item.get("type")
        if itype == "snapshot":
            self._snapshot_dialog_payload = None
        elif itype == "message":
            self._message_dialog_payload = None
        elif itype == "plc":
            self._plc_action_payload = None
        else:
            # Eliminar del cache legacy
            action_obj = item.get("action")
            try:
                self._orig_actions_cache.remove(action_obj)
            except Exception:
                pass
        self._update_rule_summary()
        self._refresh_actions_list()

    def _fetch_plc_presets(self) -> list[dict[str, object]]:
        if self._service is None:
            return []
        try:
            return self._service.list_plc_presets()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("No se pudieron obtener presets PLC: %s", exc)
            return []


class _ActionEditorDialog:
    ACTION_KINDS: tuple[tuple[str, str], ...] = (
        ("show_message", "Mostrar mensaje en visor"),
        ("take_snapshot", "Captura de pantalla"),
        ("send_plc", "Enviar señal PLC"),
    )

    def __init__(self, master: tk.Misc, payload: dict[str, object] | None = None, *, presets: list[dict[str, object]] | None = None) -> None:
        self._orig_payload = copy.deepcopy(payload) if payload else None
        self.result: dict[str, object] | None = None
        self._presets = presets or []

        self.window = tk.Toplevel(master)
        self.window.title("Acción automática")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self._build_ui()
        self._populate_from_payload(self._orig_payload)

    def show(self) -> dict[str, object] | None:
        self.window.wait_window()
        return self.result

    def _add_info_icon(
        self,
        parent: tk.Misc,
        row: int,
        column: int,
        key: str,
        *,
        pady: tuple[int, int] | int | None = None,
    ) -> None:
        if InfoIcon is None:
            return
        icon = InfoIcon(parent, key)
        kwargs: dict[str, object] = {"sticky": "e", "padx": (0, 2)}
        if pady is not None:
            kwargs["pady"] = pady
        icon.grid(row=row, column=column, **kwargs)

    def _label_with_info(
        self,
        parent: tk.Misc,
        row: int,
        column: int,
        text: str,
        key: str,
        *,
        sticky: str = "w",
        pady: tuple[int, int] | int | None = None,
        columnspan: int | None = None,
    ) -> ttk.Frame:
        frame = ttk.Frame(parent)
        kwargs: dict[str, object] = {"sticky": sticky}
        if pady is not None:
            kwargs["pady"] = pady
        if columnspan is not None:
            kwargs["columnspan"] = columnspan
        frame.grid(row=row, column=column, **kwargs)
        ttk.Label(frame, text=text).pack(side="left")
        if InfoIcon is not None:
            InfoIcon(frame, key).pack(side="left", padx=(6, 0))
        return frame

    def _check_with_info(
        self,
        parent: tk.Misc,
        row: int,
        column: int,
        text: str,
        variable: tk.BooleanVar,
        key: str,
        *,
        sticky: str = "w",
        pady: tuple[int, int] | int | None = None,
        columnspan: int | None = None,
        command: Callable[[], None] | None = None,
    ) -> ttk.Checkbutton:
        frame = ttk.Frame(parent)
        kwargs: dict[str, object] = {"sticky": sticky}
        if pady is not None:
            kwargs["pady"] = pady
        if columnspan is not None:
            kwargs["columnspan"] = columnspan
        frame.grid(row=row, column=column, **kwargs)
        chk = ttk.Checkbutton(frame, text=text, variable=variable, command=command)
        chk.pack(side="left")
        if InfoIcon is not None:
            InfoIcon(frame, key).pack(side="left", padx=(6, 0))
        return chk

    def _build_ui(self) -> None:
        frame = ttk.Frame(self.window, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        self._label_with_info(frame, 0, 0, "Tipo de acción:", "sendToPLC.action_editor.kind", sticky="w")
        self._kind_index = {code: idx for idx, (code, _) in enumerate(self.ACTION_KINDS)}
        self.var_kind = tk.StringVar(value=self.ACTION_KINDS[0][0])
        self.combo_kind = ttk.Combobox(frame, values=[label for _, label in self.ACTION_KINDS], state="readonly")
        self.combo_kind.grid(row=0, column=1, sticky="we", padx=(6, 0))
        self.combo_kind.current(0)
        self.combo_kind.bind("<<ComboboxSelected>>", self._on_kind_change)

        self.params_frame = ttk.Frame(frame)
        self.params_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(12, 0))
        self.params_frame.columnconfigure(1, weight=1)

        button_bar = ttk.Frame(frame)
        button_bar.grid(row=2, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(button_bar, text="❌ Cancelar", command=self._on_cancel).grid(row=0, column=0, padx=4)
        ttk.Button(button_bar, text="💾 Guardar", command=self._on_accept).grid(row=0, column=1, padx=4)

        self._init_state()
        self._render_fields()

    def _init_state(self) -> None:
        self.var_message_text = tk.StringVar()
        self.var_message_color = tk.StringVar(value=DEFAULT_MESSAGE_COLOR)
        self.var_message_duration = tk.DoubleVar(value=4.0)
        self.var_message_opacity = tk.StringVar(value="0.8")

        self.var_snapshot_label = tk.StringVar()
        self.var_snapshot_annotate = tk.BooleanVar(value=False)

        self.var_block_classes = tk.StringVar()
        self.var_block_duration = tk.IntVar(value=0)

        self.var_manual_level = tk.StringVar(value=MANUAL_LEVELS[0])

        self.var_plc_preset = tk.StringVar()
        self.var_plc_tag = tk.StringVar()
        self.var_plc_adv = tk.BooleanVar(value=False)
        self.var_plc_ip = tk.StringVar()
        self.var_plc_rack = tk.IntVar(value=0)
        self.var_plc_slot = tk.IntVar(value=2)
        self.var_plc_area = tk.StringVar(value="M")
        self.var_plc_db = tk.StringVar()
        self.tree_targets: ttk.Treeview | None = None
        self._plc_targets: list[dict[str, object]] = []

    def _on_kind_change(self, *_: object) -> None:
        idx = self.combo_kind.current()
        if idx < 0 or idx >= len(self.ACTION_KINDS):
            idx = 0
        self.var_kind.set(self.ACTION_KINDS[idx][0])
        self._render_fields()

    def _render_fields(self) -> None:
        for child in self.params_frame.winfo_children():
            child.destroy()

        kind = self.var_kind.get()
        if kind != "send_plc":
            self.tree_targets = None

        if kind == "show_message":
            self._label_with_info(
                self.params_frame,
                0,
                0,
                "Texto:",
                "sendToPLC.action_editor.message_text",
                sticky="w",
            )
            ttk.Entry(self.params_frame, textvariable=self.var_message_text).grid(row=0, column=1, sticky="we", padx=(6, 0))

            self._label_with_info(
                self.params_frame,
                1,
                0,
                "Color (HEX):",
                "sendToPLC.action_editor.message_color",
                sticky="w",
                pady=(6, 0),
            )
            ttk.Entry(self.params_frame, textvariable=self.var_message_color).grid(row=1, column=1, sticky="we", padx=(6, 0), pady=(6, 0))

            ttk.Label(self.params_frame, text="Duración (s):").grid(row=2, column=0, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 2, 0, "sendToPLC.action_editor.message_duration", pady=(6, 0))
            ttk.Spinbox(
                self.params_frame,
                from_=0.5,
                to=3600,
                increment=0.5,
                textvariable=self.var_message_duration,
                width=8,
            ).grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

            ttk.Label(self.params_frame, text="Opacidad (0-1):").grid(row=3, column=0, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 3, 0, "sendToPLC.action_editor.message_opacity", pady=(6, 0))
            ttk.Entry(self.params_frame, textvariable=self.var_message_opacity, width=8).grid(
                row=3, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
            )

        elif kind == "take_snapshot":
            ttk.Label(self.params_frame, text="Etiqueta:").grid(row=0, column=0, sticky="w")
            self._add_info_icon(self.params_frame, 0, 0, "sendToPLC.action_editor.snapshot_label")
            ttk.Entry(self.params_frame, textvariable=self.var_snapshot_label).grid(
                row=0, column=1, sticky="we", padx=(6, 0)
            )

            ttk.Checkbutton(
                self.params_frame,
                text="💾 Guardar anotaciones",
                variable=self.var_snapshot_annotate,
            ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 1, 0, "sendToPLC.action_editor.snapshot_annotate", pady=(6, 0))

        elif kind in {"block_classes", "mute_triggers", "block_triggers"}:
            ttk.Label(self.params_frame, text="Triggers (coma):").grid(row=0, column=0, sticky="w")
            self._add_info_icon(self.params_frame, 0, 0, "sendToPLC.action_editor.block_triggers")
            ttk.Entry(self.params_frame, textvariable=self.var_block_classes).grid(
                row=0, column=1, sticky="we", padx=(6, 0)
            )

            ttk.Label(self.params_frame, text="Duración (s):").grid(row=1, column=0, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 1, 0, "sendToPLC.action_editor.block_duration", pady=(6, 0))
            ttk.Spinbox(self.params_frame, from_=0, to=3600, textvariable=self.var_block_duration, width=8).grid(
                row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
            )

        elif kind in {"force_manual_level", "resume_level"}:
            ttk.Label(self.params_frame, text="Nivel:").grid(row=0, column=0, sticky="w")
            self._add_info_icon(self.params_frame, 0, 0, "sendToPLC.action_editor.manual_level")
            ttk.Combobox(
                self.params_frame,
                textvariable=self.var_manual_level,
                values=MANUAL_LEVELS,
                state="readonly",
                width=12,
            ).grid(row=0, column=1, sticky="w", padx=(6, 0))

        elif kind == "send_plc":
            preset_names = [str(p.get("name", p.get("preset_id", ""))) for p in self._presets]
            
            ttk.Label(self.params_frame, text="Preset PLC:").grid(row=0, column=0, sticky="w")
            self._add_info_icon(self.params_frame, 0, 0, "sendToPLC.action_editor.plc_preset")
            ttk.Combobox(
                self.params_frame,
                textvariable=self.var_plc_preset,
                values=preset_names,
                state="readonly" if preset_names else "normal",
                width=20,
            ).grid(row=0, column=1, sticky="we", padx=(6, 0))

            ttk.Label(self.params_frame, text="Etiqueta:").grid(row=1, column=0, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 1, 0, "sendToPLC.action_editor.plc_tag", pady=(6, 0))
            ttk.Entry(self.params_frame, textvariable=self.var_plc_tag, width=20).grid(
                row=1, column=1, sticky="we", padx=(6, 0), pady=(6, 0)
            )

            ttk.Label(
                self.params_frame,
                text="Objetivos a enviar:",
            ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 2, 0, "sendToPLC.action_editor.plc_targets", pady=(6, 0))

            targets_frame = ttk.Frame(self.params_frame)
            targets_frame.grid(row=3, column=0, columnspan=2, sticky="nsew")
            targets_frame.columnconfigure(0, weight=1)
            targets_frame.rowconfigure(0, weight=1)

            self.tree_targets = ttk.Treeview(
                targets_frame,
                columns=("type", "byte", "bit", "value"),
                show="headings",
                height=4,
            )
            self.tree_targets.heading("type", text="Tipo")
            self.tree_targets.heading("byte", text="Byte")
            self.tree_targets.heading("bit", text="Bit")
            self.tree_targets.heading("value", text="Valor")
            self.tree_targets.column("type", width=100, anchor="center")
            self.tree_targets.column("byte", width=60, anchor="center")
            self.tree_targets.column("bit", width=60, anchor="center")
            self.tree_targets.column("value", width=90, anchor="center")
            self.tree_targets.grid(row=0, column=0, sticky="nsew")

            scrollbar = ttk.Scrollbar(targets_frame, orient="vertical", command=self.tree_targets.yview)
            scrollbar.grid(row=0, column=1, sticky="ns")
            self.tree_targets.configure(yscrollcommand=scrollbar.set)

            buttons_frame = ttk.Frame(targets_frame)
            buttons_frame.grid(row=1, column=0, columnspan=2, sticky="we", pady=(4, 0))
            buttons_frame.columnconfigure((0, 1, 2), weight=1)
            ttk.Button(buttons_frame, text="Añadir", command=self._on_plc_target_add).grid(row=0, column=0, padx=2)
            ttk.Button(buttons_frame, text="📝 Editar", command=self._on_plc_target_edit).grid(row=0, column=1, padx=2)
            ttk.Button(buttons_frame, text="🗑 Eliminar", command=self._on_plc_target_delete).grid(row=0, column=2, padx=2)

            self._refresh_targets_tree()

            ttk.Checkbutton(
                self.params_frame,
                text="Opciones avanzadas",
                variable=self.var_plc_adv,
                command=self._render_fields,
            ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self._add_info_icon(self.params_frame, 4, 0, "sendToPLC.action_editor.plc_advanced", pady=(6, 0))

            if bool(self.var_plc_adv.get()):
                ttk.Label(self.params_frame, text="IP:").grid(row=5, column=0, sticky="w", pady=(6, 0))
                self._add_info_icon(self.params_frame, 5, 0, "sendToPLC.action_editor.plc_ip", pady=(6, 0))
                ttk.Entry(self.params_frame, textvariable=self.var_plc_ip).grid(
                    row=5, column=1, sticky="we", padx=(6, 0), pady=(6, 0)
                )
                ttk.Label(self.params_frame, text="Rack:").grid(row=6, column=0, sticky="w", pady=(6, 0))
                self._add_info_icon(self.params_frame, 6, 0, "sendToPLC.action_editor.plc_rack", pady=(6, 0))
                ttk.Spinbox(self.params_frame, from_=0, to=10, textvariable=self.var_plc_rack, width=8).grid(
                    row=6, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
                )
                ttk.Label(self.params_frame, text="Slot:").grid(row=7, column=0, sticky="w", pady=(6, 0))
                self._add_info_icon(self.params_frame, 7, 0, "sendToPLC.action_editor.plc_slot", pady=(6, 0))
                ttk.Spinbox(self.params_frame, from_=0, to=10, textvariable=self.var_plc_slot, width=8).grid(
                    row=7, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
                )
                ttk.Label(self.params_frame, text="Área:").grid(row=8, column=0, sticky="w", pady=(6, 0))
                self._add_info_icon(self.params_frame, 8, 0, "sendToPLC.action_editor.plc_area", pady=(6, 0))
                ttk.Combobox(
                    self.params_frame,
                    textvariable=self.var_plc_area,
                    values=("M", "DB", "Q", "I"),
                    state="readonly",
                    width=6,
                ).grid(row=8, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
                ttk.Label(self.params_frame, text="DB (si área DB):").grid(row=9, column=0, sticky="w", pady=(6, 0))
                self._add_info_icon(self.params_frame, 9, 0, "sendToPLC.action_editor.plc_db", pady=(6, 0))
                ttk.Entry(self.params_frame, textvariable=self.var_plc_db, width=10).grid(
                    row=9, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
                )

    def _populate_from_payload(self, payload: dict[str, object] | None) -> None:
        if not payload:
            return

        kind = str(payload.get("kind", self.ACTION_KINDS[0][0]))
        if kind not in self._kind_index:
            self._add_custom_kind(kind)
        idx = self._kind_index[kind]
        self.combo_kind.current(idx)
        self.var_kind.set(kind)

        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        self._plc_targets = []
        if kind == "show_message":
            self.var_message_text.set(str(params.get("text", "")))
            self.var_message_color.set(str(params.get("color", DEFAULT_MESSAGE_COLOR)))
            self.var_message_duration.set(_coerce_message_duration_sec(params, default_sec=4.0))
            opacity = params.get("opacity")
            self.var_message_opacity.set(str(opacity if opacity is not None else "0.8"))
        elif kind == "take_snapshot":
            self.var_snapshot_label.set(str(params.get("label", "")))
            self.var_snapshot_annotate.set(bool(params.get("annotate", False)))
        elif kind in {"block_classes", "mute_triggers", "block_triggers"}:
            classes = params.get("classes", [])
            targets = params.get("triggers", [])
            if isinstance(targets, (list, tuple, set)) and targets:
                labels: list[str] = []
                for item in targets:
                    if isinstance(item, dict):
                        labels.append(str(item.get("rule_id", "")) or str(item.get("label", "")))
                    else:
                        labels.append(str(item))
                self.var_block_classes.set(", ".join(l for l in labels if l))
            elif isinstance(classes, (list, tuple, set)):
                self.var_block_classes.set(", ".join(str(c) for c in classes))
            try:
                self.var_block_duration.set(int(params.get("duration_sec", 0) or 0))
            except (TypeError, ValueError):
                self.var_block_duration.set(0)
        elif kind in {"force_manual_level", "resume_level"}:
            level = str(params.get("level", MANUAL_LEVELS[0]))
            self.var_manual_level.set(level if level in MANUAL_LEVELS else MANUAL_LEVELS[0])
        elif kind == "send_plc":
            preset_id = str(params.get("preset_id", ""))
            # Store original preset_id to restore if preset isn't found during save
            self._original_preset_id = preset_id
            if preset_id:
                for preset in self._presets:
                    if str(preset.get("preset_id")) == preset_id:
                        self.var_plc_preset.set(str(preset.get("name", preset_id)))
                        break
            self.var_plc_tag.set(str(params.get("tag", "")))
            targets_param = params.get("targets")
            if isinstance(targets_param, list):
                for item in targets_param:
                    if not isinstance(item, dict):
                        continue
                    target_type = str(item.get("type", "bit")).lower()
                    try:
                        byte_int = int(item.get("byte_index"))
                    except (TypeError, ValueError):
                        continue
                    if target_type == "analog":
                        value_any = item.get("value")
                        try:
                            value_any = float(value_any)
                        except (TypeError, ValueError):
                            continue
                        self._plc_targets.append({"type": "analog", "byte_index": byte_int, "value": value_any})
                    else:
                        try:
                            bit_int = int(item.get("bit_index"))
                        except (TypeError, ValueError):
                            continue
                        if bit_int < 0 or bit_int > 7:
                            continue
                        value_flag = bool(item.get("value", params.get("value", True)))
                        self._plc_targets.append({
                            "type": "bit",
                            "byte_index": byte_int,
                            "bit_index": bit_int,
                            "value": value_flag,
                        })
            elif isinstance(targets_param, str):
                tokens = [token.strip() for token in targets_param.split(",") if token.strip()]
                for token in tokens:
                    value_flag = params.get("value", True)
                    coord = token
                    if "=" in token:
                        coord, val_part = token.split("=", 1)
                        value_flag = val_part.strip() in {"1", "true", "True", "on", "ON"}
                    if "." not in coord:
                        continue
                    byte_part, bit_part = coord.split(".", 1)
                    try:
                        byte_int = int(byte_part)
                        bit_int = int(bit_part)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= bit_int <= 7:
                        self._plc_targets.append({"type": "bit", "byte_index": byte_int, "bit_index": bit_int, "value": bool(value_flag)})
            ip = params.get("ip")
            rack = params.get("rack")
            slot = params.get("slot")
            area = params.get("area")
            dbn = params.get("db_number")
            advanced_present = any(v not in (None, "") for v in (ip, rack, slot, area, dbn))
            self.var_plc_adv.set(bool(advanced_present))
            if ip is not None:
                self.var_plc_ip.set(str(ip))
            if rack is not None:
                try:
                    self.var_plc_rack.set(int(rack))
                except Exception:
                    self.var_plc_rack.set(0)
            if slot is not None:
                try:
                    self.var_plc_slot.set(int(slot))
                except Exception:
                    self.var_plc_slot.set(2)
            if area:
                self.var_plc_area.set(str(area).upper())
            if dbn not in (None, ""):
                self.var_plc_db.set(str(dbn))

        self._refresh_targets_tree()
        self._render_fields()

    def _add_custom_kind(self, code: str) -> None:
        label = AUTOMATION_ACTION_KINDS.get(code, code)
        self.ACTION_KINDS = (*self.ACTION_KINDS, (code, label))
        self._kind_index = {item_code: idx for idx, (item_code, _) in enumerate(self.ACTION_KINDS)}
        self.combo_kind.configure(values=[label for _, label in self.ACTION_KINDS])

    def _on_accept(self) -> None:
        try:
            params = self._collect_params()
        except ValueError as exc:
            messagebox.showerror("Acciones", str(exc))
            return

        self.result = {"kind": self.var_kind.get(), "params": params}
        self.window.destroy()

    def _refresh_targets_tree(self) -> None:
        if not self.tree_targets:
            return
        self.tree_targets.delete(*self.tree_targets.get_children())
        for idx, target in enumerate(self._plc_targets):
            ttype = target.get("type", "bit")
            byte_idx = target.get("byte_index", 0)
            bit_idx = target.get("bit_index", "-") if ttype != "analog" else "-"
            if ttype == "analog":
                value_label = target.get("value")
                try:
                    value_label = float(value_label)
                except (TypeError, ValueError):
                    pass
            else:
                value_label = "1" if bool(target.get("value", True)) else "0"
            self.tree_targets.insert("", "end", iid=str(idx), values=(ttype, byte_idx, bit_idx, value_label))

    def _on_plc_target_add(self) -> None:
        dialog = _PLCTargetDialog(self.window)
        result = dialog.show()
        if result is None:
            return
        self._plc_targets.append(result)
        self._refresh_targets_tree()

    def _on_plc_target_edit(self) -> None:
        if not self.tree_targets:
            return
        selection = self.tree_targets.selection()
        if not selection:
            messagebox.showinfo("Bits adicionales", "Selecciona un objetivo para editar.")
            return
        idx = int(selection[0])
        if idx < 0 or idx >= len(self._plc_targets):
            return
        current = self._plc_targets[idx]
        dialog = _PLCTargetDialog(self.window, current)
        result = dialog.show()
        if result is None:
            return
        self._plc_targets[idx] = result
        self._refresh_targets_tree()

    def _on_plc_target_delete(self) -> None:
        if not self.tree_targets:
            return
        selection = self.tree_targets.selection()
        if not selection:
            messagebox.showinfo("Bits adicionales", "Selecciona un objetivo para eliminar.")
            return
        idx = int(selection[0])
        if idx < 0 or idx >= len(self._plc_targets):
            return
        self._plc_targets.pop(idx)
        self._refresh_targets_tree()

    def _collect_params(self) -> dict[str, object]:
        kind = self.var_kind.get()
        if kind == "show_message":
            text = self.var_message_text.get().strip()
            if not text:
                raise ValueError("El mensaje no puede estar vacío.")
            color_raw = self.var_message_color.get().strip()
            if not color_raw:
                color = DEFAULT_MESSAGE_COLOR
            elif not _is_valid_hex_color(color_raw):
                raise ValueError("El color debe ser HEX válido (ej: #000000 o #abc).")
            else:
                color = _normalize_hex_color(color_raw)
            try:
                duration_sec = max(0.5, float(self.var_message_duration.get()))
            except (TypeError, ValueError):
                raise ValueError("Duración inválida para el mensaje.") from None
            opacity_raw = self.var_message_opacity.get().strip()
            opacity: float | None = None
            if opacity_raw:
                try:
                    opacity_val = float(opacity_raw)
                    if not 0.0 <= opacity_val <= 1.0:
                        raise ValueError
                    opacity = opacity_val
                except ValueError as exc:
                    raise ValueError("La opacidad debe estar entre 0 y 1.") from exc
            payload: dict[str, object] = {
                "text": text,
                "color": color,
                "duration_sec": duration_sec,
            }
            if opacity is not None:
                payload["opacity"] = opacity
            return payload

        if kind == "take_snapshot":
            return {
                "label": self.var_snapshot_label.get().strip(),
                "annotate": bool(self.var_snapshot_annotate.get()),
            }

        if kind in {"block_classes", "mute_triggers", "block_triggers"}:
            classes_raw = self.var_block_classes.get().strip()
            classes = [item.strip() for item in classes_raw.split(",") if item.strip()]
            try:
                duration = max(0, int(self.var_block_duration.get()))
            except (TypeError, ValueError):
                raise ValueError("Duraci??n inv??lida para deshabilitar triggers.") from None
            payload: dict[str, object] = {"triggers": [{"rule_id": item, "label": item} for item in classes], "classes": classes}
            if duration > 0:
                payload["duration_sec"] = duration
            return payload

        if kind in {"force_manual_level", "resume_level"}:
            level = self.var_manual_level.get()
            if level not in MANUAL_LEVELS:
                raise ValueError("Selecciona un nivel manual válido.")
            return {"level": level}

        if kind == "send_plc":
            preset_name = self.var_plc_preset.get().strip()
            preset_id = ""
            for preset in self._presets:
                if str(preset.get("name")) == preset_name:
                    preset_id = str(preset.get("preset_id", ""))
                    break
            # If no preset found by name but we have an original preset_id, preserve it
            if not preset_id and hasattr(self, "_original_preset_id") and self._original_preset_id:
                preset_id = self._original_preset_id
            if not self._plc_targets:
                raise ValueError("Debes añadir al menos un objetivo (bit o analógico).")
            primary = self._plc_targets[0]
            primary_type = primary.get("type", "bit")
            byte_index = int(primary.get("byte_index", 0))
            bit_index = int(primary.get("bit_index", 0)) if primary_type != "analog" else 0
            if primary_type != "analog" and (bit_index < 0 or bit_index > 7):
                raise ValueError("El primer bit debe estar entre 0 y 7.")
            primary_value = primary.get("value", True)
            payload: dict[str, object] = {
                "preset_id": preset_id,
                "byte_index": byte_index,
                "bit_index": bit_index if primary_type != "analog" else None,
                "value": primary_value,
                "tag": self.var_plc_tag.get().strip(),
            }
            use_adv = bool(self.var_plc_adv.get()) or (not self._presets)
            if use_adv:
                ip = self.var_plc_ip.get().strip()
                if not preset_id and not ip:
                    raise ValueError("Si no hay preset seleccionado, debes indicar una IP.")
                if ip:
                    payload["ip"] = ip
                payload["rack"] = int(self.var_plc_rack.get() or 0)
                payload["slot"] = int(self.var_plc_slot.get() or 2)
                area = (self.var_plc_area.get() or "M").upper()
                if area not in {"M", "DB", "Q", "I"}:
                    raise ValueError("Área inválida. Usa M, DB, Q o I.")
                payload["area"] = area
                db_text = (self.var_plc_db.get() or "").strip()
                if db_text:
                    try:
                        payload["db_number"] = int(db_text)
                    except (TypeError, ValueError):
                        raise ValueError("El DB debe ser un entero.") from None
            if self._plc_targets:
                targets_payload: list[dict[str, object]] = []
                for idx, item in enumerate(self._plc_targets):
                    ttype = item.get("type", "bit")
                    byte_idx = int(item.get("byte_index", 0))
                    if ttype == "analog":
                        try:
                            value_any = float(item.get("value", 0.0))
                        except (TypeError, ValueError):
                            raise ValueError("Cada valor analógico debe ser numérico.") from None
                        entry = {
                            "type": "analog",
                            "byte_index": byte_idx,
                            "value": value_any,
                        }
                    else:
                        bit_idx = int(item.get("bit_index", 0))
                        if bit_idx < 0 or bit_idx > 7:
                            raise ValueError("Cada bit debe estar entre 0 y 7.")
                        entry = {
                            "type": "bit",
                            "byte_index": byte_idx,
                            "bit_index": bit_idx,
                            "value": bool(item.get("value", primary_value)),
                        }
                    targets_payload.append(entry)
                    if idx == 0:
                        payload["byte_index"] = byte_idx
                        payload["value"] = entry.get("value", primary_value)
                        if entry.get("type") == "bit":
                            payload["bit_index"] = entry.get("bit_index")
                        else:
                            payload.pop("bit_index", None)
                            payload["type"] = "analog"
                payload["targets"] = targets_payload
            return payload

        return {}

    def _on_cancel(self) -> None:
        self.result = None
        self.window.destroy()


class _PlcPresetsDialog:
    _AREA_OPTIONS = ("M", "DB", "Q", "I")
    _DRAFT_PRESET_ID_PREFIX = "__draft_plc_preset__"

    def __init__(self, master: tk.Misc, service: "SendToPLCService") -> None:
        self.service = service
        self.window = tk.Toplevel(master)
        self.window.title("Creador de perfiles PLC")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(True, True)
        self.window.minsize(720, 420)
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)

        self._presets_cache: dict[str, dict[str, object]] = {}
        self._draft_presets: dict[str, dict[str, object]] = {}
        self._current_id: str | None = None
        self._syncing_form = False

        # Form variables
        self.var_preset_id = tk.StringVar()
        self.var_name = tk.StringVar()
        self.var_description = tk.StringVar()
        self.var_ip = tk.StringVar()
        self.var_rack = tk.IntVar(value=0)
        self.var_slot = tk.IntVar(value=2)
        self.var_area = tk.StringVar(value="M")
        self.var_db_number = tk.StringVar()
        self.var_default_byte = tk.IntVar(value=0)
        self.var_default_bit = tk.IntVar(value=0)

        self._build_ui()
        self._bind_form_preview_sync()
        self._refresh_presets()

    def show(self) -> None:
        self.window.wait_window()

    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        container = ttk.Frame(self.window, padding=12)
        container.grid(row=0, column=0, sticky="nsew")
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)

        container.columnconfigure(0, weight=2)
        container.columnconfigure(1, weight=3)
        container.rowconfigure(0, weight=1)
        container.rowconfigure(1, weight=0)

        # Preset list ----------------------------------------------------
        list_frame = ttk.Labelframe(container, text="Presets")
        list_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)

        self.tree_presets = ttk.Treeview(
            list_frame,
            columns=("name", "ip"),
            show="headings",
            selectmode="browse",
            height=8,
        )
        self.tree_presets.heading("name", text="Nombre")
        self.tree_presets.heading("ip", text="IP")
        self.tree_presets.column("name", width=160, anchor="w")
        self.tree_presets.column("ip", width=120, anchor="center")
        self.tree_presets.grid(row=0, column=0, sticky="nsew")
        self.tree_presets.bind("<<TreeviewSelect>>", lambda *_: self._on_select())

        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree_presets.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree_presets.configure(yscrollcommand=scroll.set)

        buttons_frame = ttk.Frame(list_frame)
        buttons_frame.grid(row=1, column=0, columnspan=2, sticky="we", pady=(8, 0))
        buttons_frame.columnconfigure((0, 1, 2), weight=1)

        ttk.Button(buttons_frame, text="Nuevo", command=self._on_new).grid(row=0, column=0, padx=4)
        ttk.Button(buttons_frame, text="Duplicar", command=self._on_duplicate).grid(row=0, column=1, padx=4)
        ttk.Button(buttons_frame, text="🗑 Eliminar", command=self._on_delete).grid(row=0, column=2, padx=4)

        # Form -----------------------------------------------------------
        form = ttk.Labelframe(container, text="Detalle")
        form.grid(row=0, column=1, sticky="nsew")
        for idx in range(6):
            form.rowconfigure(idx, weight=0)
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="Nombre PLC:").grid(row=0, column=0, sticky="w", pady=(0, 4))
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.name").grid(row=0, column=0, sticky="e", padx=(0, 2), pady=(0, 4))
        ttk.Entry(form, textvariable=self.var_name).grid(row=0, column=1, sticky="we", pady=(0, 4))

        ttk.Label(form, text="Descripción:").grid(row=1, column=0, sticky="w")
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.description").grid(row=1, column=0, sticky="e", padx=(0, 2))
        ttk.Entry(form, textvariable=self.var_description).grid(row=1, column=1, sticky="we")

        ttk.Label(form, text="IP:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.ip").grid(row=2, column=0, sticky="e", padx=(0, 2), pady=(4, 0))
        ttk.Entry(form, textvariable=self.var_ip).grid(row=2, column=1, sticky="we", pady=(4, 0))

        rack_slot = ttk.Frame(form)
        rack_slot.grid(row=3, column=1, sticky="we", pady=(4, 0))
        rack_slot.columnconfigure((0, 1, 2, 3), weight=1)
        ttk.Label(form, text="Rack / Slot:").grid(row=3, column=0, sticky="w", pady=(4, 0))
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.rack_slot").grid(row=3, column=0, sticky="e", padx=(0, 2), pady=(4, 0))
        ttk.Spinbox(rack_slot, from_=0, to=10, width=6, textvariable=self.var_rack).grid(row=0, column=0, sticky="w")
        ttk.Label(rack_slot, text="/").grid(row=0, column=1, sticky="w", padx=4)
        ttk.Spinbox(rack_slot, from_=0, to=10, width=6, textvariable=self.var_slot).grid(row=0, column=2, sticky="w")

        ttk.Label(form, text="Área:").grid(row=4, column=0, sticky="w", pady=(4, 0))
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.area").grid(row=4, column=0, sticky="e", padx=(0, 2), pady=(4, 0))
        area_combo = ttk.Combobox(form, values=self._AREA_OPTIONS, state="readonly", textvariable=self.var_area, width=5)
        area_combo.grid(row=4, column=1, sticky="w", pady=(4, 0))

        ttk.Label(form, text="DB (opcional):").grid(row=5, column=0, sticky="w", pady=(4, 0))
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.db_number").grid(row=5, column=0, sticky="e", padx=(0, 2), pady=(4, 0))
        ttk.Entry(form, textvariable=self.var_db_number, width=10).grid(row=5, column=1, sticky="w", pady=(4, 0))

        defaults_frame = ttk.Frame(form)
        defaults_frame.grid(row=6, column=1, sticky="we", pady=(4, 0))
        defaults_frame.columnconfigure((0, 2), weight=1)
        ttk.Label(form, text="Byte / Bit por defecto:").grid(row=6, column=0, sticky="w", pady=(4, 0))
        if InfoIcon is not None:
            InfoIcon(form, "sendToPLC.plc_presets.default_byte_bit").grid(row=6, column=0, sticky="e", padx=(0, 2), pady=(4, 0))
        ttk.Spinbox(defaults_frame, from_=0, to=65535, width=8, textvariable=self.var_default_byte).grid(row=0, column=0, sticky="w")
        ttk.Label(defaults_frame, text="/").grid(row=0, column=1, sticky="w", padx=4)
        ttk.Spinbox(defaults_frame, from_=0, to=7, width=5, textvariable=self.var_default_bit).grid(row=0, column=2, sticky="w")

        # Action buttons -------------------------------------------------
        action_bar = ttk.Frame(container)
        action_bar.grid(row=1, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(action_bar, text="💾 Guardar", command=self._on_save).grid(row=0, column=0, padx=4)
        ttk.Button(action_bar, text="Cerrar", command=self._on_close).grid(row=0, column=1, padx=4)

    # ------------------------------------------------------------------
    def _bind_form_preview_sync(self) -> None:
        self.var_name.trace_add("write", lambda *_: self._sync_current_draft_preview())
        self.var_ip.trace_add("write", lambda *_: self._sync_current_draft_preview())

    def _is_draft_preset_id(self, preset_id: str | None) -> bool:
        return bool(preset_id) and str(preset_id).startswith(self._DRAFT_PRESET_ID_PREFIX)

    def _make_draft_preset_id(self) -> str:
        return f"{self._DRAFT_PRESET_ID_PREFIX}{uuid.uuid4().hex}"

    def _sorted_preset_ids(self) -> list[str]:
        ordered = sorted(
            self._presets_cache.items(),
            key=lambda item: (
                str(item[1].get("name", "")).strip().lower(),
                str(item[0]).lower(),
            ),
        )
        return [preset_id for preset_id, _ in ordered]

    def _rebuild_tree(self) -> list[str]:
        ordered_ids = self._sorted_preset_ids()
        for row in self.tree_presets.get_children(""):
            self.tree_presets.delete(row)
        for preset_id in ordered_ids:
            preset = self._presets_cache[preset_id]
            name = str(preset.get("name", preset_id))
            ip = str(preset.get("ip", ""))
            self.tree_presets.insert("", "end", iid=preset_id, values=(name, ip))
        return ordered_ids

    def _select_preset(self, preset_id: str, *, load_form: bool = True) -> None:
        if preset_id not in self._presets_cache:
            return
        self.tree_presets.selection_set(preset_id)
        self.tree_presets.focus(preset_id)
        self.tree_presets.see(preset_id)
        if load_form:
            self._load_into_form(self._presets_cache[preset_id])

    def _stage_draft_preset(self, payload: dict[str, object]) -> dict[str, object]:
        draft = dict(payload)
        draft_id = self._make_draft_preset_id()
        draft["preset_id"] = draft_id
        draft["name"] = str(draft.get("name", "")).strip() or "Nuevo preset"
        draft["ip"] = str(draft.get("ip", "") or "")
        self._draft_presets[draft_id] = draft
        self._presets_cache[draft_id] = draft
        self._rebuild_tree()
        return draft

    def _sync_current_draft_preview(self) -> None:
        if self._syncing_form:
            return
        preset_id = self._current_id or self.var_preset_id.get().strip()
        if not self._is_draft_preset_id(preset_id):
            return
        payload = self._draft_presets.get(str(preset_id))
        if not payload:
            return
        updated = dict(payload)
        updated["name"] = self.var_name.get().strip() or "Nuevo preset"
        updated["ip"] = self.var_ip.get().strip()
        self._draft_presets[str(preset_id)] = updated
        self._presets_cache[str(preset_id)] = updated
        if self.tree_presets.exists(str(preset_id)):
            self.tree_presets.item(str(preset_id), values=(updated["name"], updated["ip"]))

    def _refresh_presets(self) -> None:
        try:
            presets = self.service.list_plc_presets()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Presets PLC", f"No se pudieron cargar los presets.\nDetalle: {exc}")
            presets = []
        persisted_presets = {
            str(item.get("preset_id")): item
            for item in presets
            if isinstance(item, dict)
        }
        self._presets_cache = dict(persisted_presets)
        self._presets_cache.update(self._draft_presets)
        ordered_ids = self._rebuild_tree()
        if self._current_id and self._current_id in self._presets_cache:
            self._select_preset(self._current_id)
        elif ordered_ids:
            self._select_preset(ordered_ids[0])
        else:
            self._on_new()

    def _on_select(self) -> None:
        selection = self.tree_presets.selection()
        if not selection:
            return
        preset_id = selection[0]
        payload = self._presets_cache.get(preset_id)
        if payload:
            self._load_into_form(payload)

    def _load_into_form(self, payload: dict[str, object]) -> None:
        preset_id = str(payload.get("preset_id") or "").strip()
        self._current_id = preset_id or None
        self._syncing_form = True
        self.var_preset_id.set(self._current_id or "")
        self.var_name.set(str(payload.get("name", "")))
        self.var_description.set(str(payload.get("description", "")))
        self.var_ip.set(str(payload.get("ip", "")))
        self.var_rack.set(int(payload.get("rack", 0) or 0))
        self.var_slot.set(int(payload.get("slot", 0) or 0))
        area = str(payload.get("area", "M") or "M").upper()
        if area not in self._AREA_OPTIONS:
            area = "M"
        self.var_area.set(area)
        db_number = payload.get("db_number")
        self.var_db_number.set("" if db_number in {None, ""} else str(db_number))
        self.var_default_byte.set(int(payload.get("default_byte", 0) or 0))
        self.var_default_bit.set(int(payload.get("default_bit", 0) or 0))
        self._syncing_form = False

    def _on_new(self) -> None:
        draft = self._stage_draft_preset(
            {
                "name": "Nuevo preset",
                "description": "",
                "ip": "",
                "rack": 0,
                "slot": 2,
                "area": "M",
                "db_number": None,
                "default_byte": 0,
                "default_bit": 0,
            }
        )
        self._select_preset(str(draft["preset_id"]))

    def _on_duplicate(self) -> None:
        selection = self.tree_presets.selection()
        if not selection:
            messagebox.showinfo("Presets PLC", "Selecciona un preset para duplicar.")
            return
        preset = self._presets_cache.get(selection[0])
        if not preset:
            return
        clone = dict(preset)
        clone["name"] = f"{preset.get('name', 'PLC')} (copia)"
        clone["preset_id"] = None
        draft = self._stage_draft_preset(clone)
        self._select_preset(str(draft["preset_id"]))

    def _on_delete(self) -> None:
        selection = self.tree_presets.selection()
        if not selection:
            messagebox.showinfo("Presets PLC", "Selecciona un preset para eliminar.")
            return
        preset_id = selection[0]
        if not messagebox or not messagebox.askyesno(
            "🗑 Eliminar preset",
            "¿🗑 Eliminar el preset seleccionado?",
            parent=self.window,
        ):
            return
        if self._is_draft_preset_id(preset_id):
            self._draft_presets.pop(preset_id, None)
            self._current_id = None if self._current_id == preset_id else self._current_id
            self._refresh_presets()
            return
        try:
            self.service.delete_plc_preset(preset_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Presets PLC", f"No se pudo eliminar el preset.\nDetalle: {exc}")
            return
        self._current_id = None
        self._refresh_presets()

    def _collect_payload(self) -> dict[str, object]:
        name = self.var_name.get().strip()
        if not name:
            raise ValueError("El campo 'Nombre PLC' es obligatorio.")
        ip = self.var_ip.get().strip()
        if not ip:
            raise ValueError("Debes indicar la IP del PLC.")
        area = self.var_area.get().strip().upper()
        if area not in self._AREA_OPTIONS:
            area = "M"
        try:
            rack = int(self.var_rack.get())
            slot = int(self.var_slot.get())
            default_byte = max(0, int(self.var_default_byte.get()))
            default_bit = max(0, min(7, int(self.var_default_bit.get())))
        except (TypeError, ValueError) as exc:
            raise ValueError("Rack, slot y byte/bit deben ser números válidos.") from exc

        db_text = self.var_db_number.get().strip()
        db_number: int | None
        if not db_text:
            db_number = None
        else:
            try:
                db_number = int(db_text)
            except (TypeError, ValueError) as exc:
                raise ValueError("El DB debe ser un entero o dejarse vacío.") from exc

        preset_id = self.var_preset_id.get().strip()
        if self._is_draft_preset_id(preset_id):
            preset_id = ""

        payload: dict[str, object] = {
            "preset_id": preset_id or None,
            "name": name,
            "description": self.var_description.get().strip(),
            "ip": ip,
            "rack": max(0, rack),
            "slot": max(0, slot),
            "area": area,
            "db_number": db_number,
            "default_byte": default_byte,
            "default_bit": default_bit,
        }
        return payload

    def _on_save(self) -> None:
        try:
            payload = self._collect_payload()
        except ValueError as exc:
            messagebox.showerror("Presets PLC", str(exc))
            return
        previous_id = self._current_id
        try:
            saved = self.service.upsert_plc_preset(payload)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Presets PLC", f"No se pudo guardar el preset.\nDetalle: {exc}")
            return
        if self._is_draft_preset_id(previous_id):
            self._draft_presets.pop(str(previous_id), None)
        self._current_id = str(saved.get("preset_id"))
        self.var_preset_id.set(self._current_id)
        self._refresh_presets()
        messagebox.showinfo("Presets PLC", "Preset guardado correctamente.")

    def _on_close(self) -> None:
        self.window.destroy()


class _PLCTargetDialog:
    def __init__(self, master: tk.Misc, payload: dict[str, object] | None = None) -> None:
        self.result: dict[str, object] | None = None
        self.window = tk.Toplevel(master)
        self.window.title("Objetivo PLC")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self.var_type = tk.StringVar(value=str(payload.get("type", "bit") if payload else "bit"))
        if self.var_type.get() not in {"bit", "analog"}:
            self.var_type.set("bit")
        self.var_byte = tk.IntVar(value=int(payload.get("byte_index", 0)) if payload else 0)
        self.var_bit = tk.IntVar(value=int(payload.get("bit_index", 0)) if payload else 0)
        self.var_value_bool = tk.BooleanVar(value=bool(payload.get("value", True)) if payload else True)
        try:
            analog_val = float(payload.get("value", 0.0)) if payload else 0.0
        except Exception:
            analog_val = 0.0
        self.var_value_analog = tk.DoubleVar(value=analog_val)

        frame = ttk.Frame(self.window, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Tipo:").grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            frame,
            state="readonly",
            values=("bit", "analog"),
            textvariable=self.var_type,
            width=10,
        ).grid(row=0, column=1, sticky="w", padx=(6, 0))

        ttk.Label(frame, text="Byte:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.plc_target.byte").grid(row=1, column=0, sticky="e", padx=(0, 2), pady=(6, 0))
        ttk.Spinbox(frame, from_=0, to=65535, textvariable=self.var_byte, width=8).grid(
            row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        ttk.Label(frame, text="Bit (0-7):").grid(row=2, column=0, sticky="w", pady=(6, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.plc_target.bit").grid(row=2, column=0, sticky="e", padx=(0, 2), pady=(6, 0))
        self.spin_bit = ttk.Spinbox(frame, from_=0, to=7, textvariable=self.var_bit, width=8)
        self.spin_bit.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        # Valor bit
        self.chk_value = ttk.Checkbutton(frame, text="Forzar a 1 (desmarcar = 0)", variable=self.var_value_bool)
        self.chk_value.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.plc_target.value").grid(row=3, column=0, sticky="e", padx=(0, 2), pady=(8, 0))

        # Valor analógico
        ttk.Label(frame, text="Valor analógico:").grid(row=4, column=0, sticky="w", pady=(6, 0))
        self.entry_analog = ttk.Entry(frame, textvariable=self.var_value_analog, width=12)
        self.entry_analog.grid(row=4, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        def _toggle_fields(*_: object) -> None:
            is_analog = self.var_type.get() == "analog"
            state_bit = "disabled" if is_analog else "normal"
            state_analog = "normal" if is_analog else "disabled"
            try:
                self.spin_bit.configure(state=state_bit)
                self.chk_value.configure(state=state_bit)
                self.entry_analog.configure(state=state_analog)
            except Exception:
                pass

        self.var_type.trace_add("write", _toggle_fields)
        _toggle_fields()

        button_bar = ttk.Frame(frame)
        button_bar.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(button_bar, text="Cancelar", command=self._on_cancel).grid(row=0, column=0, padx=4)
        ttk.Button(button_bar, text="Guardar", command=self._on_accept).grid(row=0, column=1, padx=4)

        self.window.bind("<Escape>", lambda *_: self._on_cancel())
        self.window.bind("<Return>", lambda *_: self._on_accept())

    def show(self) -> dict[str, object] | None:
        self.window.wait_window()
        return self.result

    def _on_accept(self) -> None:
        try:
            byte_idx = int(self.var_byte.get())
        except (TypeError, ValueError):
            if messagebox:
                messagebox.showerror("Bit adicional", "El byte debe ser un entero.")
            return
        target_type = self.var_type.get()
        if target_type == "analog":
            try:
                analog_value = float(self.var_value_analog.get())
            except (TypeError, ValueError):
                if messagebox:
                    messagebox.showerror("Objetivo PLC", "El valor analógico debe ser numérico.")
                return
            self.result = {
                "type": "analog",
                "byte_index": byte_idx,
                "value": analog_value,
            }
        else:
            try:
                bit_idx = int(self.var_bit.get())
            except (TypeError, ValueError):
                if messagebox:
                    messagebox.showerror("Bit adicional", "El bit debe ser un entero.")
                return
            if bit_idx < 0 or bit_idx > 7:
                if messagebox:
                    messagebox.showerror("Bit adicional", "El bit debe estar entre 0 y 7.")
                return
            self.result = {
                "type": "bit",
                "byte_index": byte_idx,
                "bit_index": bit_idx,
                "value": bool(self.var_value_bool.get()),
            }
        self.window.destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self.window.destroy()


class _SnapshotDialog:
    def __init__(self, master: tk.Misc, payload: dict[str, object] | None = None, *, allow_delete: bool = False) -> None:
        self.result: dict[str, object] | None | bool = None
        self.window = tk.Toplevel(master)
        self.window.title("Captura de pantalla")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        frame = ttk.Frame(self.window, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Etiqueta (opcional):").grid(row=0, column=0, sticky="w")
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.snapshot.label").grid(row=0, column=0, sticky="e", padx=(0, 2))
        self.var_label = tk.StringVar(value=str(payload.get("label", "")) if payload else "")
        ttk.Entry(frame, textvariable=self.var_label).grid(row=0, column=1, sticky="we", padx=(6, 0))

        self.var_annotate = tk.BooleanVar(value=bool(payload.get("annotate", False)) if payload else False)
        ttk.Checkbutton(frame, text="Incluir anotaciones", variable=self.var_annotate).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(8, 0)
        )
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.snapshot.annotate").grid(row=1, column=0, sticky="e", padx=(0, 2), pady=(8, 0))

        self.var_enabled = tk.BooleanVar(value=_ensure_bool(payload.get("enabled", True), default=True) if payload else True)
        ttk.Checkbutton(frame, text="Habilitar captura", variable=self.var_enabled).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.snapshot.enabled").grid(row=2, column=0, sticky="e", padx=(0, 2), pady=(6, 0))

        self.var_require_trigger = tk.BooleanVar(
            value=_ensure_bool(payload.get("require_trigger", True), default=True) if payload else True
        )
        ttk.Checkbutton(frame, text="Solo cuando la regla se active", variable=self.var_require_trigger).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.snapshot.require_trigger").grid(row=3, column=0, sticky="e", padx=(0, 2), pady=(6, 0))

        ttk.Label(frame, text="Cooldown (s):").grid(row=4, column=0, sticky="w", pady=(6, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.snapshot.cooldown").grid(row=4, column=0, sticky="e", padx=(0, 2), pady=(6, 0))
        try:
            cooldown_value = float(payload.get("cooldown_sec", 0.0)) if payload else 0.0
        except (TypeError, ValueError):
            cooldown_value = 0.0
        self.var_cooldown = tk.DoubleVar(value=max(0.0, cooldown_value))
        ttk.Spinbox(frame, from_=0, to=3600, increment=0.5, textvariable=self.var_cooldown, width=8).grid(
            row=4, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        button_bar = ttk.Frame(frame)
        button_bar.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        
        # Botón Eliminar (solo si permitimos borrar, es decir si ya existía action)
        if allow_delete:
            ttk.Button(button_bar, text="🗑 Eliminar", command=self._on_delete).grid(row=0, column=0, padx=4)

        ttk.Button(button_bar, text="❌ Cancelar", command=self._on_cancel).grid(row=0, column=1, padx=4)
        ttk.Button(button_bar, text="Aceptar", command=self._on_accept).grid(row=0, column=2, padx=4)

    def _on_delete(self) -> None:
        if messagebox.askyesno("Confirmar", "¿Eliminar la acción de captura?"):
            self.result = False  # Marcador de eliminación
            self.window.destroy()

    def _on_accept(self) -> None:
        cooldown = max(0.0, float(self.var_cooldown.get() or 0.0))
        self.result = {
            "label": self.var_label.get().strip(),
            "annotate": bool(self.var_annotate.get()),
            "enabled": bool(self.var_enabled.get()),
            "require_trigger": bool(self.var_require_trigger.get()),
            "cooldown_sec": cooldown,
        }
        self.window.destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self.window.destroy()

    def show(self) -> dict[str, object] | None | bool:
        self.window.wait_window()
        return self.result


class _MessageDialog:
    def __init__(self, master: tk.Misc, payload: dict[str, object]) -> None:
        self.result: dict[str, object] | None = None
        self._color_preview: tk.Label | None = None
        self._color_var_trace: str | None = None
        self.window = tk.Toplevel(master)
        self.window.title("Mensaje en visor")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        frame = ttk.Frame(self.window, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Texto:").grid(row=0, column=0, sticky="w")
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.action_editor.message_text").grid(row=0, column=0, sticky="e", padx=(0, 2))
        self.var_text = tk.StringVar(value=str(payload.get("text", "")))
        ttk.Entry(frame, textvariable=self.var_text).grid(row=0, column=1, sticky="we", padx=(6, 0))

        ttk.Label(frame, text="Color (HEX):").grid(row=1, column=0, sticky="w", pady=(6, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.action_editor.message_color").grid(row=1, column=0, sticky="e", padx=(0, 2), pady=(6, 0))
        self.var_color = tk.StringVar(value=str(payload.get("color", DEFAULT_MESSAGE_COLOR)))
        color_row = ttk.Frame(frame)
        color_row.grid(row=1, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        color_row.columnconfigure(0, weight=1)
        ttk.Entry(color_row, textvariable=self.var_color).grid(row=0, column=0, sticky="we")
        ttk.Button(color_row, text="Paleta...", command=self._on_pick_color).grid(row=0, column=1, padx=(6, 0))
        self._color_preview = tk.Label(
            color_row,
            width=3,
            bg=DEFAULT_MESSAGE_COLOR,
            relief="solid",
            bd=1,
            highlightthickness=1,
            highlightbackground="#9aa3ad",
            highlightcolor="#9aa3ad",
        )
        self._color_preview.grid(row=0, column=2, padx=(6, 0))

        ttk.Label(frame, text="Colores rapidos:").grid(row=2, column=0, sticky="w", pady=(6, 0))
        swatches_frame = ttk.Frame(frame)
        swatches_frame.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        for idx, color in enumerate(MESSAGE_COLOR_SWATCHES):
            tk.Button(
                swatches_frame,
                bg=color,
                activebackground=color,
                width=2,
                height=1,
                relief="ridge",
                bd=1,
                highlightthickness=1,
                highlightbackground="#9aa3ad",
                highlightcolor="#9aa3ad",
                command=lambda c=color: self._set_color(c),
            ).grid(row=0, column=idx, padx=(0 if idx == 0 else 4, 0))

        ttk.Label(frame, text="Duracion (s):").grid(row=3, column=0, sticky="w", pady=(6, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.action_editor.message_duration").grid(row=3, column=0, sticky="e", padx=(0, 2), pady=(6, 0))
        self.var_duration = tk.DoubleVar(value=_coerce_message_duration_sec(payload, default_sec=4.0))
        ttk.Spinbox(frame, from_=0.5, to=3600, increment=0.5, textvariable=self.var_duration, width=8).grid(
            row=3, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        ttk.Label(frame, text="Opacidad (0-1):").grid(row=4, column=0, sticky="w", pady=(6, 0))
        if InfoIcon is not None:
            InfoIcon(frame, "sendToPLC.action_editor.message_opacity").grid(row=4, column=0, sticky="e", padx=(0, 2), pady=(6, 0))
        self.var_opacity = tk.StringVar(value=str(payload.get("opacity", 0.8)))
        ttk.Entry(frame, textvariable=self.var_opacity, width=8).grid(row=4, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        button_bar = ttk.Frame(frame)
        button_bar.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(button_bar, text="Cancelar", command=self._on_cancel).grid(row=0, column=0, padx=4)
        ttk.Button(button_bar, text="Aceptar", command=self._on_accept).grid(row=0, column=1, padx=4)

        self._color_var_trace = self.var_color.trace_add("write", self._on_color_var_change)
        self._refresh_color_preview()

    def _set_color(self, color: str) -> None:
        self.var_color.set(_normalize_hex_color(color))

    def _on_pick_color(self) -> None:
        if colorchooser is None:
            return
        current = self.var_color.get().strip()
        if not _is_valid_hex_color(current):
            current = DEFAULT_MESSAGE_COLOR
        try:
            _, hex_color = colorchooser.askcolor(color=current, parent=self.window, title="Seleccionar color")
        except Exception:
            return
        if isinstance(hex_color, str) and _is_valid_hex_color(hex_color):
            self.var_color.set(_normalize_hex_color(hex_color))

    def _on_color_var_change(self, *_: object) -> None:
        self._refresh_color_preview()

    def _refresh_color_preview(self) -> None:
        if self._color_preview is None:
            return
        raw = self.var_color.get().strip()
        border = "#9aa3ad"
        if not raw:
            color = DEFAULT_MESSAGE_COLOR
        elif _is_valid_hex_color(raw):
            color = _normalize_hex_color(raw)
        else:
            color = DEFAULT_MESSAGE_COLOR
            border = "#c44536"
        try:
            self._color_preview.configure(bg=color, highlightbackground=border, highlightcolor=border)
        except tk.TclError:
            pass

    def _cleanup_before_close(self) -> None:
        if self._color_var_trace:
            with suppress(Exception):
                self.var_color.trace_remove("write", self._color_var_trace)
            self._color_var_trace = None

    def _on_accept(self) -> None:
        text = self.var_text.get().strip()
        if not text:
            messagebox.showerror("Mensaje", "El texto no puede estar vacio.")
            return
        color_raw = self.var_color.get().strip()
        if not color_raw:
            color = DEFAULT_MESSAGE_COLOR
        elif not _is_valid_hex_color(color_raw):
            messagebox.showerror("Mensaje", "El color debe ser HEX valido (ej: #000000 o #abc).")
            return
        else:
            color = _normalize_hex_color(color_raw)
        try:
            duration_sec = max(0.5, float(self.var_duration.get()))
        except (TypeError, ValueError):
            messagebox.showerror("Mensaje", "Duracion invalida.")
            return
        opacity_raw = self.var_opacity.get().strip()
        opacity: float | None = None
        if opacity_raw:
            try:
                opacity_val = float(opacity_raw)
                if not 0.0 <= opacity_val <= 1.0:
                    raise ValueError
                opacity = opacity_val
            except ValueError:
                messagebox.showerror("Mensaje", "La opacidad debe estar entre 0 y 1.")
                return
        result: dict[str, object] = {"text": text, "color": color, "duration_sec": duration_sec}
        if opacity is not None:
            result["opacity"] = opacity
        self.result = result
        self._cleanup_before_close()
        self.window.destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self._cleanup_before_close()
        self.window.destroy()

    def show(self) -> dict[str, object] | None:
        self.window.wait_window()
        return self.result

class _ConditionEditorDialog:
    def __init__(
        self,
        master: tk.Misc,
        available_classes: Sequence[str],
        payload: dict[str, object] | None = None,
    ) -> None:
        self.available_classes = tuple(available_classes)
        self._orig_payload = copy.deepcopy(payload) if payload else None
        self.result: dict[str, object] | None = None

        self.window = tk.Toplevel(master)
        self.window.title("Condición avanzada")
        self.window.transient(master)
        self.window.grab_set()
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self._build_ui()
        self._populate_from_payload(self._orig_payload)

    def show(self) -> dict[str, object] | None:
        self.window.wait_window()
        return self.result

    def _build_ui(self) -> None:
        frame = ttk.Frame(self.window, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Clase:").grid(row=0, column=0, sticky="w")
        self.var_class = tk.StringVar()
        self.combo_class = ttk.Combobox(
            frame,
            textvariable=self.var_class,
            values=sorted(self.available_classes),
            state="readonly",
        )
        self.combo_class.grid(row=0, column=1, sticky="we", padx=(6, 0))

        ttk.Label(frame, text="Ventana (s):").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.var_window = tk.IntVar(value=int(WINDOW_SHORT_SEC))
        ttk.Spinbox(frame, from_=1, to=600, textvariable=self.var_window, width=8).grid(
            row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        ttk.Label(frame, text="Mín. apariciones:").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.var_min_count = tk.IntVar(value=1)
        ttk.Spinbox(frame, from_=0, to=1000, textvariable=self.var_min_count, width=6).grid(
            row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        ttk.Label(frame, text="Máx. apariciones (vacío = sin límite):").grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.var_max_count = tk.StringVar(value="")
        ttk.Entry(frame, textvariable=self.var_max_count, width=8).grid(
            row=3, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        ttk.Label(frame, text="Área mínima:").grid(row=4, column=0, sticky="w", pady=(6, 0))
        area_frame = ttk.Frame(frame)
        area_frame.grid(row=4, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        area_frame.columnconfigure(0, weight=1)
        self.var_min_area = tk.StringVar()
        ttk.Entry(area_frame, textvariable=self.var_min_area, width=10).grid(row=0, column=0, sticky="we")

        ttk.Label(frame, text="Área máxima:").grid(row=5, column=0, sticky="w", pady=(6, 0))
        area_frame_max = ttk.Frame(frame)
        area_frame_max.grid(row=5, column=1, sticky="we", padx=(6, 0), pady=(6, 0))
        area_frame_max.columnconfigure(0, weight=1)
        self.var_max_area = tk.StringVar()
        ttk.Entry(area_frame_max, textvariable=self.var_max_area, width=10).grid(row=0, column=0, sticky="we")

        ttk.Label(frame, text="Unidad área:").grid(row=6, column=0, sticky="w", pady=(6, 0))
        self.var_area_unit = tk.StringVar(value="px")
        ttk.Combobox(
            frame,
            textvariable=self.var_area_unit,
            values=("px", "cm"),
            state="readonly",
            width=8,
        ).grid(row=6, column=1, sticky="w", padx=(6, 0), pady=(6, 0))

        ttk.Label(frame, text="Conf. mínima:").grid(row=7, column=0, sticky="w", pady=(6, 0))
        self.var_min_conf = tk.StringVar()
        ttk.Entry(frame, textvariable=self.var_min_conf, width=10).grid(
            row=7, column=1, sticky="w", padx=(6, 0), pady=(6, 0)
        )

        # NUEVO: Campo de sector(es) - acepta número único o lista separada por comas
        ttk.Label(frame, text="Sector(es):").grid(row=8, column=0, sticky="w", pady=(6, 0))
        self.var_sector = tk.StringVar()
        sector_entry = ttk.Entry(frame, textvariable=self.var_sector, width=15)
        sector_entry.grid(row=8, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Label(frame, text="(vacío=todos, ej: 3 o 1,2,3)", foreground="gray").grid(
            row=9, column=0, columnspan=2, sticky="w", pady=(2, 0)
        )

        button_bar = ttk.Frame(frame)
        button_bar.grid(row=10, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(button_bar, text="❌ Cancelar", command=self._on_cancel).grid(row=0, column=0, padx=4)
        ttk.Button(button_bar, text="💾 Guardar", command=self._on_accept).grid(row=0, column=1, padx=4)

    def _populate_from_payload(self, payload: dict[str, object] | None) -> None:
        if not payload:
            return

        class_name = str(payload.get("class_name", ""))
        if class_name and class_name not in self.available_classes:
            self.combo_class.configure(values=(*self.combo_class.cget("values"), class_name))
        self.var_class.set(class_name)
        self.var_window.set(int(payload.get("window_sec", WINDOW_SHORT_SEC) or WINDOW_SHORT_SEC))
        self.var_min_count.set(int(payload.get("min_count", 1) or 0))
        max_count = payload.get("max_count")
        if max_count in {None, ""}:
            self.var_max_count.set("")
        else:
            try:
                self.var_max_count.set(str(int(max_count)))
            except (TypeError, ValueError):
                self.var_max_count.set("")
        self.var_min_area.set(self._format_float(payload.get("min_area")))
        self.var_max_area.set(self._format_float(payload.get("max_area")))
        self.var_area_unit.set(str(payload.get("area_unit", "px")).lower() if payload.get("area_unit") else "px")
        self.var_min_conf.set(self._format_float(payload.get("min_conf")))
        # NUEVO: Cargar sector(es)
        sector_val = payload.get("sector")
        if sector_val is None:
            self.var_sector.set("")
        elif isinstance(sector_val, list):
            self.var_sector.set(",".join(str(s) for s in sector_val))
        else:
            self.var_sector.set(str(sector_val))

    def _on_accept(self) -> None:
        class_name = self.var_class.get().strip()
        if not class_name:
            messagebox.showerror("Condiciones", "Selecciona una clase.")
            return
        try:
            window_sec = max(1, int(self.var_window.get()))
        except (TypeError, ValueError):
            messagebox.showerror("Condiciones", "La ventana debe ser un entero positivo.")
            return
        try:
            min_count = max(0, int(self.var_min_count.get()))
        except (TypeError, ValueError):
            messagebox.showerror("Condiciones", "El número mínimo debe ser un entero válido.")
            return

        max_text = self.var_max_count.get().strip()
        if not max_text:
            max_count = None
        else:
            try:
                max_count = max(0, int(max_text))
            except (TypeError, ValueError):
                messagebox.showerror("Condiciones", "El número máximo debe ser un entero no negativo o quedar vacío.")
                return

        # NUEVO: Parsear sector(es)
        sector_text = self.var_sector.get().strip()
        if not sector_text:
            sector_value = None
        elif "," in sector_text:
            # Lista de sectores
            try:
                sector_value = [int(s.strip()) for s in sector_text.split(",") if s.strip()]
            except ValueError:
                messagebox.showerror("Condiciones", "Los sectores deben ser números enteros separados por comas.")
                return
        else:
            # Sector único
            try:
                sector_value = int(sector_text)
            except ValueError:
                messagebox.showerror("Condiciones", "El sector debe ser un número entero.")
                return

        self.result = {
            "class_name": class_name,
            "window_sec": window_sec,
            "min_count": min_count,
            "max_count": max_count,
            "min_area": self._parse_float(self.var_min_area.get()),
            "max_area": self._parse_float(self.var_max_area.get()),
            "area_unit": self.var_area_unit.get(),
            "min_conf": self._parse_float(self.var_min_conf.get()),
            "sector": sector_value,  # NUEVO: incluir sector en el resultado
        }
        self.window.destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self.window.destroy()

    @staticmethod
    def _parse_float(text: str) -> float | None:
        value = (text or "").strip()
        if not value:
            return None
        try:
            return float(value)
        except ValueError:
            return None

    @staticmethod
    def _format_float(value: object) -> str:
        try:
            return "" if value is None else f"{float(value):.2f}"
        except (TypeError, ValueError):
            return ""


if tk is None:  # Entorno sin Tk
    SendToPLCWindow = None  # type: ignore


# ----------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------


def _normalize_rule_condition(condition: object) -> dict[str, object]:
    """Master dispatcher for normalizing rule conditions based on kind."""
    payload = condition if isinstance(condition, dict) else {}
    kind_raw = payload.get("kind") if isinstance(payload, dict) else None
    kind = str(kind_raw or CONDITION_KIND_VISION).strip().lower()
    if kind == CONDITION_KIND_PLC_BIT:
        return _normalize_plc_condition(payload)
    if kind == CONDITION_KIND_RULE:
        return _normalize_meta_rule_condition(payload)
    return _normalize_vision_condition(payload)


def _normalize_vision_condition(payload: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {"kind": CONDITION_KIND_VISION}

    class_name = str(payload.get("class_name") or payload.get("class") or "").strip()
    result["class_name"] = class_name

    detection_only = bool(payload.get("detection_only"))
    result["detection_only"] = detection_only

    window_raw = payload.get("window_sec", WINDOW_SHORT_SEC)
    try:
        window_sec = int(window_raw or WINDOW_SHORT_SEC)
    except (TypeError, ValueError):
        window_sec = int(WINDOW_SHORT_SEC)
    result["window_sec"] = max(1, window_sec)

    min_count_raw = payload.get("min_count", 1)
    try:
        min_count = int(min_count_raw or 0)
    except (TypeError, ValueError):
        min_count = 0 if min_count_raw in {0, "0"} else 1
    result["min_count"] = max(0, min_count)

    max_count_raw = payload.get("max_count")
    if max_count_raw in {None, ""}:
        max_count: int | None = None
    else:
        try:
            max_count = int(max_count_raw)
        except (TypeError, ValueError):
            max_count = None
        if isinstance(max_count, int) and max_count < 0:
            max_count = None
    result["max_count"] = max_count

    min_area = _ensure_float(payload.get("min_area"))
    if isinstance(min_area, float) and min_area < 0:
        min_area = None
    result["min_area"] = min_area

    max_area = _ensure_float(payload.get("max_area"))
    if isinstance(max_area, float) and max_area < 0:
        max_area = None
    result["max_area"] = max_area

    area_unit = str(payload.get("area_unit", "px")).strip().lower() or "px"
    result["area_unit"] = area_unit

    min_conf = _ensure_float(payload.get("min_conf") if "min_conf" in payload else payload.get("min_confidence"))
    if isinstance(min_conf, float) and min_conf < 0:
        min_conf = None
    result["min_conf"] = min_conf

    sector_mode = str(payload.get("sector_mode", "aggregate")).strip().lower()
    if sector_mode not in {"aggregate", "any"}:
        sector_mode = "aggregate"
    result["sector_mode"] = sector_mode

    sector_raw = payload.get("sector")
    sector_value: int | list[int] | None = None
    if sector_raw is None or sector_raw == "":
        sector_value = None
    elif isinstance(sector_raw, list):
        parsed: list[int] = []
        for item in sector_raw:
            try:
                parsed.append(int(item))
            except (TypeError, ValueError):
                continue
        if parsed:
            sector_value = parsed
    elif isinstance(sector_raw, str):
        text = sector_raw.strip()
        if text:
            if "," in text:
                parsed = []
                for part in text.split(","):
                    part = part.strip()
                    if not part:
                        continue
                    try:
                        parsed.append(int(part))
                    except (TypeError, ValueError):
                        continue
                if parsed:
                    sector_value = parsed
            else:
                try:
                    sector_value = int(text)
                except (TypeError, ValueError):
                    sector_value = None
    else:
        try:
            sector_value = int(sector_raw)
        except (TypeError, ValueError):
            sector_value = None

    if sector_value is not None:
        # UI suele trabajar 1-based; convertir a 0-based para el snapshot si aplica.
        if isinstance(sector_value, list):
            if sector_value and all(val >= 1 for val in sector_value):
                sector_value = [val - 1 for val in sector_value]
        elif sector_value >= 1:
            sector_value -= 1
        result["sector"] = sector_value

    return result


def _extract_area_px(snapshot: SnapshotState, class_name: str, window: str) -> Optional[float]:
    stats = snapshot.get_class_stats(class_name, window)
    if not isinstance(stats, dict):
        return None
    try:
        return float(stats.get("area_avg")) if stats.get("area_avg") is not None else None
    except (TypeError, ValueError):
        return None


def _extract_area_cm(snapshot: SnapshotState, class_name: str, window: str) -> Optional[float]:
    stats = snapshot.get_class_stats(class_name, window)
    if not isinstance(stats, dict):
        return None
    # Nuevos snapshots guardan métricas específicas en area_avg_cm2/area_max_cm2
    cm_key = "area_avg_cm2"
    if cm_key in stats and stats[cm_key] is not None:
        try:
            return float(stats[cm_key])
        except (TypeError, ValueError):
            return None
    # Compatibilidad con datos antiguos: buscar nested en raw
    raw = stats.get("raw") if isinstance(stats.get("raw"), dict) else None
    if raw and isinstance(raw.get("area_cm2"), (int, float)):
        try:
            return float(raw["area_cm2"])
        except (TypeError, ValueError):
            return None
    return None


def _normalize_temporal_block(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    enabled = _ensure_bool(raw.get("enabled", False), default=False)
    if not enabled:
        return None

    result: dict[str, object] = {"enabled": True}

    anchor_rule_id = str(raw.get("anchor_rule_id", "")).strip()
    if anchor_rule_id:
        result["anchor_rule_id"] = anchor_rule_id

    until_rule_id = str(raw.get("until_rule_id", "")).strip()
    if until_rule_id:
        result["until_rule_id"] = until_rule_id

    mode = str(raw.get("mode", "any")).strip().lower() or "any"
    if mode not in {"any", "none", "sustained", "count_gte"}:
        mode = "any"
    result["mode"] = mode

    try:
        window_sec = int(raw.get("window_sec", 0) or 0)
    except (TypeError, ValueError):
        window_sec = 0
    if window_sec > 0 and not until_rule_id:
        result["window_sec"] = window_sec

    try:
        sustain_sec = int(raw.get("sustain_sec", 0) or 0)
    except (TypeError, ValueError):
        sustain_sec = 0
    if mode == "sustained" and sustain_sec > 0:
        result["sustain_sec"] = sustain_sec

    if mode == "count_gte":
        try:
            count = int(raw.get("count", 1) or 1)
        except (TypeError, ValueError):
            count = 1
        result["count"] = max(1, count)
        try:
            min_interval = int(raw.get("min_interval_sec", 0) or 0)
        except (TypeError, ValueError):
            min_interval = 0
        result["min_interval_sec"] = max(0, min_interval)

    if "one_shot" in raw:
        result["one_shot"] = bool(raw.get("one_shot"))
    else:
        result["one_shot"] = True

    return result


def _normalize_meta_rule_condition(payload: dict[str, object]) -> dict[str, object]:
    """Normalize a meta-rule condition (kind=rule) - used for rules that trigger based on other rules."""
    result: dict[str, object] = {"kind": CONDITION_KIND_RULE}

    # Helper interno
    def _coerce_int(key: str, default: int) -> int:
        try:
            val = int(payload.get(key) or default)
            return val
        except (TypeError, ValueError):
            return default

    # ID de regla
    rule_id = str(payload.get("rule_id") or "").strip()
    if rule_id:
        result["rule_id"] = rule_id

    activation_only = _ensure_bool(payload.get("activation_only"), default=False)
    if activation_only:
        result["activation_only"] = True
        return result

    # Parámetros numéricos
    result["min_firings"] = max(1, _coerce_int("min_firings", 1))
    
    max_f_raw = payload.get("max_firings")
    if max_f_raw not in (None, ""):
        try:
            max_f = int(max_f_raw)
            if max_f >= result["min_firings"]:
                result["max_firings"] = max_f
        except (TypeError, ValueError):
            pass

    result["window_sec"] = max(1, _coerce_int("window_sec", 60))
    result["debounce_ms"] = max(0, _coerce_int("debounce_ms", 0))
    result["cooldown_sec"] = max(0, _coerce_int("cooldown_sec", 0))
    
    # Etiqueta
    label = str(payload.get("label") or "").strip()
    if label:
        result["label"] = label

    temporal = _normalize_temporal_block(payload.get("temporal"))
    if temporal is not None:
        result["temporal"] = temporal
        
    return result


def _normalize_plc_condition(payload: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {"kind": CONDITION_KIND_PLC_BIT}

    def _coerce_int(key: str, *, default: int = 0, aliases: tuple[str, ...] = (), minimum: int | None = None,
                    maximum: int | None = None) -> int:
        keys = (key, *aliases)
        raw = None
        for entry in keys:
            if entry in payload:
                raw = payload.get(entry)
                break
        if raw is None:
            value = default
        else:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                value = default
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    preset_id = str(payload.get("preset_id", "")).strip()
    if preset_id:
        result["preset_id"] = preset_id

    ip = str(payload.get("ip", "")).strip()
    if ip:
        result["ip"] = ip

    area = str(payload.get("area", "M")).strip().upper() or "M"
    if area not in {"M", "DB", "Q", "I"}:
        area = "M"
    result["area"] = area

    rack = _coerce_int("rack", default=0, minimum=0)
    slot = _coerce_int("slot", default=2, minimum=0)
    result["rack"] = rack
    result["slot"] = slot

    db_number_raw = payload.get("db_number")
    db_number: int | None
    if db_number_raw in {None, ""}:
        db_number = None
    else:
        try:
            db_number = int(db_number_raw)
        except (TypeError, ValueError):
            db_number = None
    result["db_number"] = db_number

    plc_mode = str(payload.get("plc_mode", "bit")).strip().lower()
    result["plc_mode"] = plc_mode

    if plc_mode == "numeric":
        result["address"] = str(payload.get("address", "")).strip()
        result["data_type"] = str(payload.get("data_type", "WORD")).strip()
        result["operator"] = str(payload.get("operator", "=")).strip()
        result["value1"] = str(payload.get("value1", "0")).strip()
        result["value2"] = str(payload.get("value2", "0")).strip()
    else:
        byte_index = _coerce_int("byte_index", aliases=("byte",), default=0, minimum=0)
        bit_index = _coerce_int("bit_index", aliases=("bit",), default=0, minimum=0, maximum=7)
        result["byte_index"] = byte_index
        result["bit_index"] = bit_index

        expected_raw = payload.get("expected_value")
        if expected_raw is None and "expected" in payload:
            expected_raw = payload.get("expected")
        if expected_raw is None:
            expected_raw = payload.get("value", True)
        expected = _ensure_bool(expected_raw, default=True)
        result["expected_value"] = expected

    tag = str(payload.get("tag", "")).strip()
    if tag:
        result["tag"] = tag

    label = str(payload.get("label", "")).strip()
    if label:
        result["label"] = label

    return result


def _ensure_bool(value: object, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on", "si", "s", "sí"}:
            return True
        if normalized in {"false", "0", "no", "off", "n"}:
            return False
    return default


def _ensure_float(value: object) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_valid_hex_color(value: object) -> bool:
    text = "" if value is None else str(value).strip()
    return bool(re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", text))


def _normalize_hex_color(value: object) -> str:
    text = "" if value is None else str(value).strip()
    if not _is_valid_hex_color(text):
        raise ValueError("Color HEX inválido.")
    if len(text) == 4:
        text = "#" + "".join(ch * 2 for ch in text[1:])
    return text.lower()


def _coerce_message_duration_sec(params: Mapping[str, object] | dict[str, object] | None, *, default_sec: float = 4.0) -> float:
    payload = params if isinstance(params, dict) else {}
    duration_sec = _ensure_float(payload.get("duration_sec")) if payload else None
    if duration_sec is None:
        duration_ms = _ensure_float(payload.get("duration_ms")) if payload else None
        if duration_ms is not None:
            duration_sec = duration_ms / 1000.0
    if duration_sec is None:
        duration_sec = float(default_sec)
    return max(0.5, float(duration_sec))


def _duration_ms_from_sec(duration_sec: object, *, default_ms: int = 4000) -> int:
    raw = _ensure_float(duration_sec)
    if raw is None:
        return int(default_ms)
    return max(500, int(round(float(raw) * 1000.0)))


def _ensure_dict(value: object) -> dict:
    if isinstance(value, dict):
        return value
    return {}


def _cast_action(value: str) -> ActionChoice:
    return value if value in {"ignore", "freeze_level"} else "ignore"


def _cast_resume(value: str) -> ResumeMode:
    return value if value in {"instant", "delayed"} else "instant"


def _coerce_plc_action_params(params: dict[str, object]) -> dict[str, object]:
    if not isinstance(params, dict):
        raise ValueError("Parámetros PLC inválidos (no es diccionario)")

    def _coerce_int(key: str, *, default: int | None = None, required: bool = False) -> int | None:
        raw = params.get(key, default)
        if raw is None:
            if required:
                raise ValueError(f"Campo requerido '{key}' ausente")
            return None
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Campo '{key}' debe ser entero") from exc

    def _coerce_str(key: str, *, default: str = "", allowed: set[str] | None = None) -> str:
        raw = params.get(key, default)
        value = "" if raw is None else str(raw).strip()
        if allowed is not None and value and value.upper() not in allowed:
            raise ValueError(f"Campo '{key}' debe ser uno de: {', '.join(sorted(allowed))}")
        return value

    def _coerce_bool(value: object) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(int(value))
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
        raise ValueError("Valor booleano no reconocido")

    preset_id = _coerce_str("preset_id")
    ip = _coerce_str("ip")
    area = _coerce_str("area", default="M", allowed={"M", "DB", "Q", "I"}).upper() or "M"
    rack = _coerce_int("rack", default=0) or 0
    slot = _coerce_int("slot", default=2) or 2
    db_number = _coerce_int("db_number")

    byte_idx = params.get("byte_index", params.get("byte"))
    bit_idx = params.get("bit_index", params.get("bit"))
    if byte_idx is None:
        raise ValueError("Campo 'byte' requerido")
    if bit_idx is None:
        raise ValueError("Campo 'bit' requerido")
    try:
        byte_index = int(byte_idx)
    except (TypeError, ValueError) as exc:
        raise ValueError("Campo 'byte' debe ser entero") from exc
    try:
        bit_index = int(bit_idx)
    except (TypeError, ValueError) as exc:
        raise ValueError("Campo 'bit' debe ser entero") from exc
    if bit_index < 0 or bit_index > 7:
        raise ValueError("Campo 'bit' debe estar entre 0 y 7")

    value_raw = params.get("value", True)
    if isinstance(value_raw, str):
        value_clean = value_raw.strip().lower()
        if value_clean in {"1", "true", "yes", "on"}:
            value = True
        elif value_clean in {"0", "false", "no", "off"}:
            value = False
        else:
            raise ValueError("Campo 'value' no reconocido")
    else:
        value = bool(value_raw)

    tag = _coerce_str("tag")

    targets_raw = params.get("targets", [])
    targets_list: list[dict[str, object]] = []
    if isinstance(targets_raw, str):
        tokens = [token.strip() for token in targets_raw.split(",") if token.strip()]
        for token in tokens:
            if "=" in token:
                coord, value_part = token.split("=", 1)
                target_value = _coerce_bool(value_part)
            else:
                coord = token
                target_value = value
            if "." not in coord:
                raise ValueError("Formato de objetivo adicional inválido (usar byte.bit)")
            byte_part, bit_part = coord.split(".", 1)
            try:
                byte_idx_extra = int(byte_part)
                bit_idx_extra = int(bit_part)
            except (TypeError, ValueError) as exc:
                raise ValueError("Objetivo adicional debe usar enteros para byte/bit") from exc
            if bit_idx_extra < 0 or bit_idx_extra > 7:
                raise ValueError("Bit en objetivo adicional debe estar entre 0 y 7")
            targets_list.append({
                "byte_index": byte_idx_extra,
                "bit_index": bit_idx_extra,
                "value": target_value,
            })
    elif isinstance(targets_raw, list):
        for item in targets_raw:
            if not isinstance(item, dict):
                continue
            try:
                byte_idx_extra = int(item.get("byte_index"))
                bit_idx_extra = int(item.get("bit_index"))
            except (TypeError, ValueError) as exc:
                raise ValueError("Objetivo adicional debe incluir byte_index y bit_index enteros") from exc
            if bit_idx_extra < 0 or bit_idx_extra > 7:
                raise ValueError("Bit en objetivo adicional debe estar entre 0 y 7")
            try:
                value_extra = _coerce_bool(item.get("value", value))
            except ValueError as exc:
                raise ValueError("Valor de objetivo adicional inválido") from exc
            targets_list.append({
                "byte_index": byte_idx_extra,
                "bit_index": bit_idx_extra,
                "value": value_extra,
            })

    return {
        "preset_id": preset_id,
        "ip": ip,
        "rack": rack,
        "slot": slot,
        "area": area,
        "db_number": db_number,
        "byte_index": byte_index,
        "bit_index": bit_index,
        "value": value,
        "tag": tag,
        "targets": targets_list,
    }


def main(show_ui: bool = True) -> None:
    """Punto de entrada para ejecutar el servicio con o sin interfaz."""

    service = SendToPLCService()
    service.start()

    if show_ui and tk is not None and ttk is not None:
        root = tk.Tk()
        ttk.Style().configure("TCombobox", padding=4)
        ttk.Style().configure("TCheckbutton", padding=4)
        ttk.Style().configure("TRadiobutton", padding=2)
        SendToPLCWindow(root, service)
        try:
            root.mainloop()
        finally:
            service.stop()
    else:
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            service.stop()


if __name__ == "__main__":
    main(show_ui=True)





