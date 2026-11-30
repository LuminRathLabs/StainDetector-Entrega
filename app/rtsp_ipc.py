# -*- coding: utf-8 -*-
"""IPC utilities shared by detector and RTSP viewer.

This module provides:
- UDP heartbeat bridge with dynamic listen ports.
- LAN multicast discovery messages for detector sessions.
- Runtime session file helpers.
- RTSP path reservation with lock files.
- Round-robin counter helpers shared across processes.
"""

from __future__ import annotations

import json
import os
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

DISCOVERY_PROTO_VERSION = 1
DISCOVERY_GROUP = "239.255.77.77"
DISCOVERY_PORT = 19100
DISCOVERY_INTERVAL_SEC = 2.0
DISCOVERY_TTL_SEC = 6.0
DEFAULT_RTSP_POOL_MAX = 20
HB_PROTO_VERSION = 2
HB_ROLE_DETECTOR = "detector"
HB_ROLE_VIEWER = "viewer"
HB_MAX_VIEWER_ACKS = 20
HB_ACK_MAX_LAG = 2
HB_WARN_STALE_SEC = 12.0
HB_DROP_STALE_SEC = 30.0


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return int(default)


def _coerce_float(value: Any, default: float | None = None) -> float | None:
    try:
        return float(value)
    except Exception:
        return default


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value or "").strip().lower()
    return text in {"1", "true", "yes", "si", "on"}


def parse_heartbeat_ack_entry(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    viewer_id = str(entry.get("viewer_id", "")).strip()
    if not viewer_id:
        return None
    out = {
        "viewer_id": viewer_id,
        "viewer_seq": max(0, _coerce_int(entry.get("viewer_seq"), 0)),
        "det_seq_echo": max(0, _coerce_int(entry.get("det_seq_echo"), 0)),
        "last_seen_ts": float(_coerce_float(entry.get("last_seen_ts"), 0.0) or 0.0),
        "ack_ok": _coerce_bool(entry.get("ack_ok")),
        "stream_ok": _coerce_bool(entry.get("stream_ok")),
        "state": str(entry.get("state", "")).strip(),
    }
    return out


def parse_heartbeat_ack_list(raw: Any, max_entries: int = HB_MAX_VIEWER_ACKS) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    limit = max(0, int(max_entries))
    for item in raw:
        parsed = parse_heartbeat_ack_entry(item)
        if parsed is None:
            continue
        out.append(parsed)
        if limit and len(out) >= limit:
            break
    return out


def find_heartbeat_ack(acks: list[dict[str, Any]], viewer_id: str) -> dict[str, Any] | None:
    key = str(viewer_id or "").strip()
    if not key:
        return None
    for entry in acks:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("viewer_id", "")).strip() == key:
            return entry
    return None


def parse_heartbeat_payload(payload: Any, expected_role: str | None = None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    role = str(payload.get("role", "")).strip().lower()
    if role not in {HB_ROLE_DETECTOR, HB_ROLE_VIEWER}:
        return None
    if expected_role and role != str(expected_role).strip().lower():
        return None

    hb_proto = _coerce_int(payload.get("hb_proto"), 1)
    hb_port = _coerce_int(payload.get("hb_port"), 0)
    if hb_port <= 0 or hb_port > 65535:
        hb_port = 0

    out = dict(payload)
    out["hb_proto"] = max(1, hb_proto)
    out["role"] = role
    out["session_id"] = str(payload.get("session_id", "")).strip()
    out["instance_id"] = str(payload.get("instance_id", "")).strip()
    out["beat"] = str(payload.get("beat", "")).strip()
    out["beat_seq"] = max(0, _coerce_int(payload.get("beat_seq"), 0))
    out["det_seq_echo"] = max(0, _coerce_int(payload.get("det_seq_echo"), 0))
    out["det_beat_echo"] = str(payload.get("det_beat_echo", "")).strip()
    out["rtsp_url"] = str(payload.get("rtsp_url", "")).strip()
    out["state"] = str(payload.get("state", "")).strip()
    out["state_reason"] = str(payload.get("state_reason", "")).strip()
    out["hb_port"] = hb_port
    out["since_last_frame"] = _coerce_float(payload.get("since_last_frame"), None)
    out["state_since"] = _coerce_float(payload.get("state_since"), None)
    out["ts"] = float(_coerce_float(payload.get("ts"), time.time()) or time.time())
    out["viewer_acks"] = parse_heartbeat_ack_list(payload.get("viewer_acks"), max_entries=HB_MAX_VIEWER_ACKS)
    return out


def _runtime_root() -> Path:
    return (Path(__file__).resolve().parent / ".." / "data" / "runtime").resolve()


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _ensure_dir(path.parent)
    temp_name = f".{path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
    tmp_path = path.parent / temp_name
    replaced = False
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True, indent=2)

        # Windows puede fallar temporalmente en os.replace() por locks externos.
        for attempt in (0, 1):
            try:
                os.replace(str(tmp_path), str(path))
                replaced = True
                break
            except OSError:
                if attempt == 0:
                    time.sleep(0.03)
                    continue
                raise
    finally:
        if not replaced:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def is_process_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    except Exception:
        return True
    return True


class HeartbeatBridge:
    """Small UDP message bridge with optional dynamic listen port."""

    def __init__(
        self,
        name: str,
        listen_port: int,
        tk_root: Any,
        on_message: Callable[[dict[str, Any], tuple[str, int]], None],
        default_targets: Optional[list[tuple[str, int]]] = None,
    ) -> None:
        self.name = name
        self.listen_port = int(listen_port)
        self.actual_listen_port = int(listen_port) if listen_port > 0 else 0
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
            self._recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._recv_sock.bind(("", self.listen_port))
            self._recv_sock.settimeout(0.5)
            bound = self._recv_sock.getsockname()
            self.actual_listen_port = int(bound[1]) if isinstance(bound, tuple) and len(bound) >= 2 else 0
        except OSError:
            self._recv_sock = None
            self.actual_listen_port = 0
            return False
        self._running = True
        self._listen_thread = threading.Thread(target=self._recv_loop, name=f"HB-{self.name}", daemon=True)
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
            self._targets.add((host, int(port)))

    def clear_targets(self) -> None:
        with self._targets_lock:
            self._targets.clear()

    def send_message(self, text: str, extra: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {
            "sender": self.name,
            "text": text,
            "ts": time.time(),
            "reply_port": self.actual_listen_port,
        }
        if isinstance(extra, dict):
            payload.update(extra)
        encoded = json.dumps(payload, ensure_ascii=True).encode("utf-8")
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
                data, addr = self._recv_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                payload = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue

            reply_port = payload.get("reply_port")
            if isinstance(reply_port, int) and 0 < reply_port <= 65535:
                self.add_target((addr[0], int(reply_port)))

            try:
                self.root.after(0, lambda p=payload, a=addr: self._on_message(p, a))
            except Exception:
                pass


def build_discovery_payload(
    *,
    event_type: str,
    session_id: str,
    instance_id: str,
    pid: int,
    rtsp_url: str,
    hb_port: int,
    state: str,
    ttl_sec: float = DISCOVERY_TTL_SEC,
) -> dict[str, Any]:
    return {
        "type": event_type,
        "proto_version": DISCOVERY_PROTO_VERSION,
        "session_id": str(session_id or ""),
        "instance_id": str(instance_id or ""),
        "pid": int(pid),
        "rtsp_url": str(rtsp_url or ""),
        "hb_port": int(hb_port),
        "state": str(state or ""),
        "ts": float(time.time()),
        "ttl_sec": float(ttl_sec),
    }


def parse_discovery_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if int(payload.get("proto_version", 0) or 0) != DISCOVERY_PROTO_VERSION:
        return None
    required = ("type", "session_id", "instance_id", "pid", "rtsp_url", "hb_port", "state", "ts", "ttl_sec")
    for key in required:
        if key not in payload:
            return None
    if not isinstance(payload.get("session_id"), str) or not payload["session_id"].strip():
        return None
    if not isinstance(payload.get("rtsp_url"), str) or not payload["rtsp_url"].strip():
        return None
    hb_port = payload.get("hb_port")
    if not isinstance(hb_port, int) or not (0 < hb_port <= 65535):
        return None
    return payload


class DiscoveryBroadcaster:
    def __init__(self, group: str = DISCOVERY_GROUP, port: int = DISCOVERY_PORT, ttl: int = 1) -> None:
        self.group = group
        self.port = int(port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, int(ttl))
        self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)

    def send(self, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self._sock.sendto(encoded, (self.group, self.port))

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class DiscoveryListener:
    def __init__(
        self,
        *,
        name: str,
        tk_root: Any,
        on_message: Callable[[dict[str, Any], tuple[str, int]], None],
        group: str = DISCOVERY_GROUP,
        port: int = DISCOVERY_PORT,
    ) -> None:
        self.name = name
        self.root = tk_root
        self._on_message = on_message
        self.group = group
        self.port = int(port)
        self._sock: socket.socket | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if self._running:
            return True
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("", self.port))
            except OSError:
                sock.bind(("0.0.0.0", self.port))
            membership = struct.pack("4sL", socket.inet_aton(self.group), socket.INADDR_ANY)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            sock.settimeout(0.5)
            self._sock = sock
        except OSError:
            self._sock = None
            return False
        self._running = True
        self._thread = threading.Thread(target=self._recv_loop, name=f"DISC-{self.name}", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None

    def _recv_loop(self) -> None:
        while self._running and self._sock is not None:
            try:
                raw, addr = self._sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            try:
                self.root.after(0, lambda p=payload, a=addr: self._on_message(p, a))
            except Exception:
                pass


def session_file_path(session_id: str, runtime_root: Path | None = None) -> Path:
    root = runtime_root or _runtime_root()
    return root / "rtsp_sessions" / f"{session_id}.json"


def write_session_file(payload: dict[str, Any], runtime_root: Path | None = None) -> None:
    session_id = str(payload.get("session_id", "")).strip()
    if not session_id:
        return
    path = session_file_path(session_id, runtime_root=runtime_root)
    _write_json_atomic(path, payload)


def remove_session_file(session_id: str, runtime_root: Path | None = None) -> None:
    path = session_file_path(session_id, runtime_root=runtime_root)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        return


def build_runtime_instance_path(
    project_root: str | Path,
    subdir: str,
    instance_id: str,
    filename: str,
    *,
    default_filename: str = "runtime.json",
) -> str:
    root = Path(project_root) / "data" / "runtime" / str(subdir or "").strip() / str(instance_id or "").strip()
    root.mkdir(parents=True, exist_ok=True)
    safe_name = os.path.basename(str(filename or "").strip()) or default_filename
    return str(root / safe_name)


@dataclass
class ReservedRtsp:
    configured_url: str
    effective_url: str
    lock_path: str
    path_name: str
    reservation_status: str = "reserved"


def _normalize_rtsp_path(url: str) -> str:
    try:
        parsed = urlparse(url)
    except Exception:
        return "mystream"
    path = (parsed.path or "").strip()
    if not path:
        return "mystream"
    path = path.lstrip("/")
    return path or "mystream"


def _rebuild_rtsp_url(base_url: str, path_name: str) -> str:
    path_name = path_name.lstrip("/") or "mystream"
    try:
        parsed = urlparse(base_url)
    except Exception:
        return f"rtsp://127.0.0.1:554/{path_name}"
    if parsed.scheme.lower() != "rtsp" or not parsed.netloc:
        return f"rtsp://127.0.0.1:554/{path_name}"
    try:
        query_items = parse_qsl(parsed.query, keep_blank_values=True)
        return urlunparse(parsed._replace(path="/" + path_name, query=urlencode(query_items, doseq=True)))
    except Exception:
        return f"rtsp://127.0.0.1:554/{path_name}"


def _sanitize_lock_name(path_name: str) -> str:
    cleaned = []
    for ch in (path_name or "mystream"):
        if ch.isalnum() or ch in {"_", "-", "."}:
            cleaned.append(ch)
        else:
            cleaned.append("_")
    return "".join(cleaned) or "mystream"


def _rtsp_lock_dir(runtime_root: Path | None = None) -> Path:
    root = runtime_root or _runtime_root()
    return _ensure_dir(root / "rtsp_locks")


def cleanup_stale_rtsp_locks(runtime_root: Path | None = None) -> None:
    lock_dir = _rtsp_lock_dir(runtime_root)
    for lock_file in lock_dir.glob("*.lock.json"):
        payload = _read_json(lock_file) or {}
        pid = payload.get("pid")
        if not isinstance(pid, int):
            try:
                lock_file.unlink()
            except OSError:
                pass
            continue
        if not is_process_alive(pid):
            try:
                lock_file.unlink()
            except OSError:
                pass


def _candidate_paths(configured_path: str, max_pool: int = DEFAULT_RTSP_POOL_MAX) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(value: str) -> None:
        value = (value or "").strip().lstrip("/")
        if not value:
            return
        if value in seen:
            return
        seen.add(value)
        ordered.append(value)

    _add(configured_path or "mystream")
    _add("mystream")
    for idx in range(1, max_pool + 1):
        _add(f"mystream{idx}")
    return ordered


def reserve_rtsp_url(
    configured_url: str,
    *,
    instance_id: str,
    pid: int,
    runtime_root: Path | None = None,
    max_pool: int = DEFAULT_RTSP_POOL_MAX,
) -> ReservedRtsp:
    lock_dir = _rtsp_lock_dir(runtime_root)
    cleanup_stale_rtsp_locks(runtime_root=runtime_root)

    configured_path = _normalize_rtsp_path(configured_url)
    candidates = _candidate_paths(configured_path, max_pool=max_pool)
    candidates.append(f"{configured_path}_{str(instance_id or '')[:8] or 'inst'}")

    for path_name in candidates:
        lock_name = _sanitize_lock_name(path_name)
        lock_path = lock_dir / f"{lock_name}.lock.json"
        now = time.time()
        payload = {"path": path_name, "instance_id": instance_id, "pid": int(pid), "ts": now}
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing = _read_json(lock_path) or {}
            existing_pid = existing.get("pid")
            existing_instance = str(existing.get("instance_id", ""))
            if existing_instance == str(instance_id) and isinstance(existing_pid, int) and existing_pid == int(pid):
                effective_url = _rebuild_rtsp_url(configured_url, path_name)
                return ReservedRtsp(
                    configured_url=configured_url,
                    effective_url=effective_url,
                    lock_path=str(lock_path),
                    path_name=path_name,
                    reservation_status="reserved",
                )
            continue
        except OSError:
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=True)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            try:
                lock_path.unlink()
            except OSError:
                pass
            continue
        effective_url = _rebuild_rtsp_url(configured_url, path_name)
        return ReservedRtsp(
            configured_url=configured_url,
            effective_url=effective_url,
            lock_path=str(lock_path),
            path_name=path_name,
            reservation_status="reserved",
        )

    random_suffix = random.randint(1000, 9999)
    fallback_path = f"{configured_path}_{str(instance_id or '')[:8]}_{random_suffix}"
    lock_name = _sanitize_lock_name(fallback_path)
    lock_path = lock_dir / f"{lock_name}.lock.json"
    payload = {"path": fallback_path, "instance_id": instance_id, "pid": int(pid), "ts": time.time()}
    _write_json_atomic(lock_path, payload)
    effective_url = _rebuild_rtsp_url(configured_url, fallback_path)
    return ReservedRtsp(
        configured_url=configured_url,
        effective_url=effective_url,
        lock_path=str(lock_path),
        path_name=fallback_path,
        reservation_status="fallback",
    )


def release_rtsp_lock(lock_path: str | None) -> None:
    if not lock_path:
        return
    try:
        Path(lock_path).unlink()
    except FileNotFoundError:
        return
    except OSError:
        return


def _counter_lock_path(counter_path: Path) -> Path:
    return counter_path.with_suffix(counter_path.suffix + ".lock")


def _acquire_lock(lock_file: Path, timeout_sec: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            time.sleep(0.03)
        except OSError:
            time.sleep(0.03)
    return False


def _release_lock(lock_file: Path) -> None:
    try:
        lock_file.unlink()
    except OSError:
        pass


def pick_round_robin(items: list[str], counter_file: str) -> str | None:
    if not items:
        return None
    ordered = sorted(str(item) for item in items if str(item).strip())
    if not ordered:
        return None

    counter_path = Path(counter_file)
    _ensure_dir(counter_path.parent)
    lock_file = _counter_lock_path(counter_path)
    if not _acquire_lock(lock_file):
        return ordered[0]
    try:
        current = 0
        try:
            raw = counter_path.read_text(encoding="utf-8").strip()
            current = int(raw) if raw else 0
        except Exception:
            current = 0
        index = current % len(ordered)
        next_value = (current + 1) % max(1, len(ordered))
        try:
            counter_path.write_text(str(next_value), encoding="utf-8")
        except OSError:
            pass
    finally:
        _release_lock(lock_file)
    return ordered[index]
