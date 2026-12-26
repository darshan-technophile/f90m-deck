#!/usr/bin/env python3
"""F90M Desk Deck companion server.

A small, self-contained LAN HTTP server for the F90M Desk Deck KaiOS app:

  GET  /                  drag-and-drop GIF upload page + shared todo + fullscreen toggles
  POST /upload            save multipart (or raw image/gif) upload as uploads/latest.gif
  GET  /latest.gif        current GIF (Cache-Control: no-store)
  GET  /api/latest        JSON metadata for polling {exists,url,name,token,...}
  GET  /api/stats         {cpu,ram,disk,uptime,...} via psutil
  GET  /api/todos         {items,count}
  POST /api/todos         {"text": "..."} -> add todo
  POST /api/todos/toggle  {"id": "..."}  -> toggle todo
  GET  /api/display       {mode,view,stat,rev,updated_at} landscape fullscreen state
  POST /api/display       {"mode":"fullscreen","view":"stats","stat":"cpu"} or {"target":"gif"}

Data defaults to files beside this script: uploads/latest.gif, uploads/latest.json,
todos.json and display.json. Use --data-dir to move them elsewhere.

Stdlib + psutil only. Python 3.8+.
"""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover - exercised only when dependency is missing
    psutil = None  # type: ignore
    _PSUTIL_IMPORT_ERROR: Optional[BaseException] = sys.exc_info()[1]
else:
    _PSUTIL_IMPORT_ERROR = None


APP_NAME = "F90M Desk Deck"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8080
DEFAULT_MAX_UPLOAD_MB = 8
MULTIPART_OVERHEAD_BYTES = 64 * 1024
MAX_JSON_BODY_BYTES = 16 * 1024
MAX_TODO_TEXT = 160
MAX_TODOS = 200
SERVER_VERSION = "F90MDeck/1.0"
GIF_SIGNATURES = (b"GIF87a", b"GIF89a")
DISPLAY_VIEWS = ("stats", "todo", "gif")
DISPLAY_STATS = ("cpu", "ram", "disk", "uptime")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class UploadTooLarge(Exception):
    """Raised when an upload exceeds the configured byte limit."""


class TodoLimitReached(Exception):
    """Raised when the todo list is full."""


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_from_timestamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_display_name(raw: Any, fallback: str = "latest.gif") -> str:
    """Keep a display-only filename: no path, no control characters, bounded."""
    name = str(raw or "")
    name = name.replace("\\", "/").split("/")[-1]
    cleaned = "".join(
        ch for ch in name if ch.isprintable() and ch not in '\r\n\t<>:"|?*'
    )
    cleaned = " ".join(cleaned.split())[:100].strip()
    return cleaned or fallback


def format_bytes(size: Any) -> str:
    try:
        n = float(size)
    except (TypeError, ValueError):
        return "0 B"
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, body)


def detect_lan_ip() -> str:
    """Best-effort primary LAN IPv4 address (never opens a real connection)."""
    udp_ip: Optional[str] = None
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.25)
        sock.connect(("8.8.8.8", 80))
        udp_ip = sock.getsockname()[0]
    except OSError:
        udp_ip = None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    if udp_ip:
        try:
            addr = ipaddress.ip_address(udp_ip)
            if not addr.is_loopback and not addr.is_link_local:
                return udp_ip
        except ValueError:
            pass

    candidates: List[str] = []
    if psutil is not None:
        try:
            for iface in sorted(psutil.net_if_addrs().keys()):
                for addr_info in psutil.net_if_addrs().get(iface, []):
                    if addr_info.family != socket.AF_INET:
                        continue
                    ip = str(addr_info.address)
                    if ip.startswith("127.") or ip.startswith("169.254."):
                        continue
                    if ip not in candidates:
                        candidates.append(ip)
        except Exception:
            pass
    if not candidates:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = str(info[4][0])
                if not ip.startswith("127.") and ip not in candidates:
                    candidates.append(ip)
        except OSError:
            pass
    for ip in candidates:
        try:
            if ipaddress.ip_address(ip).is_private:
                return ip
        except ValueError:
            continue
    if candidates:
        return candidates[0]
    return "127.0.0.1"


def parse_content_type(header: Optional[str]) -> Tuple[str, Optional[str]]:
    """Return (mime_type_lower, boundary_or_None) using stdlib header parsing."""
    msg = Message()
    msg["content-type"] = header or "application/octet-stream"
    ctype = msg.get_content_type().lower()
    boundary = msg.get_param("boundary")
    if isinstance(boundary, tuple):
        boundary = boundary[0] if boundary else None
    if isinstance(boundary, str):
        boundary = boundary.strip()
    return ctype, boundary if boundary else None


def parse_multipart(body: bytes, boundary: str) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Parse a multipart/form-data body into simple fields and file parts.

    Deliberately small and dependency-free (cgi.FieldStorage is deprecated and
    removed in newer Python versions).
    """
    try:
        boundary_bytes = boundary.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise ValueError("Invalid multipart boundary") from exc
    if not boundary_bytes or len(boundary_bytes) > 200:
        raise ValueError("Invalid multipart boundary")

    delimiter = b"--" + boundary_bytes
    fields: Dict[str, str] = {}
    files: List[Dict[str, Any]] = []

    for chunk in body.split(delimiter)[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]
        else:
            continue

        head_end = chunk.find(b"\r\n\r\n")
        sep_len = 4
        if head_end == -1:
            head_end = chunk.find(b"\n\n")
            sep_len = 2
        if head_end == -1:
            continue

        raw_headers = chunk[:head_end]
        content = chunk[head_end + sep_len :]
        if content.endswith(b"\r\n"):
            content = content[:-2]
        elif content.endswith(b"\n"):
            content = content[:-1]

        headers: Dict[str, str] = {}
        for line in raw_headers.replace(b"\r\n", b"\n").split(b"\n"):
            if b":" not in line:
                continue
            key, value = line.split(b":", 1)
            headers[key.decode("latin-1").strip().lower()] = value.decode("utf-8", errors="replace").strip()

        disposition = headers.get("content-disposition", "")
        disp_msg = Message()
        disp_msg["content-disposition"] = disposition
        field_name = disp_msg.get_param("name", header="content-disposition")
        filename = disp_msg.get_param("filename", header="content-disposition")
        if isinstance(field_name, tuple):
            field_name = field_name[2] if len(field_name) > 2 else ""
        if isinstance(filename, tuple):
            filename = filename[2] if len(filename) > 2 else ""
        field_name = str(field_name or "")
        filename = None if filename is None else str(filename)
        part_type = headers.get("content-type", "application/octet-stream")
        part_type = part_type.split(";", 1)[0].strip().lower()

        if filename is not None or field_name in ("gif", "file"):
            files.append(
                {
                    "field": field_name,
                    "filename": filename or "upload.gif",
                    "content_type": part_type,
                    "data": content,
                }
            )
        else:
            fields[field_name] = content.decode("utf-8", errors="replace")

    return fields, files


# ---------------------------------------------------------------------------
# Store: GIF metadata + todos, persisted as JSON, guarded by a lock
# ---------------------------------------------------------------------------


class DeckStore:
    def __init__(self, data_dir: Path, max_upload_bytes: int):
        self.data_dir = Path(data_dir).resolve()
        self.uploads_dir = self.data_dir / "uploads"
        self.gif_path = self.uploads_dir / "latest.gif"
        self.meta_path = self.uploads_dir / "latest.json"
        self.todos_path = self.data_dir / "todos.json"
        self.display_path = self.data_dir / "display.json"
        self.max_upload_bytes = int(max_upload_bytes)
        self._lock = threading.RLock()
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self._meta: Optional[Dict[str, Any]] = self._load_meta()
        self._todos: List[Dict[str, Any]] = self._load_todos()
        self._display: Dict[str, Any] = self._load_display()

    # ----- GIF metadata -----

    @staticmethod
    def _public_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "exists": True,
            "url": meta["url"],
            "name": meta["name"],
            "token": meta["token"],
            "size": meta.get("size", 0),
            "updated_at": meta.get("updated_at", ""),
        }

    def _load_meta(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.gif_path.is_file():
                return None
            meta: Optional[Dict[str, Any]] = None
            try:
                if self.meta_path.is_file():
                    raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and raw.get("token"):
                        token = str(raw["token"])
                        meta = {
                            "url": f"/latest.gif?v={token}",
                            "name": sanitize_display_name(raw.get("name"), "latest.gif"),
                            "token": token,
                            "size": self.gif_path.stat().st_size,
                            "updated_at": str(raw.get("updated_at") or utc_now_iso()),
                        }
            except (OSError, ValueError, TypeError):
                meta = None
            if meta is None:
                # GIF exists without usable metadata (e.g. copied in manually).
                stat = self.gif_path.stat()
                token = uuid.uuid4().hex
                meta = {
                    "url": f"/latest.gif?v={token}",
                    "name": "latest.gif",
                    "token": token,
                    "size": stat.st_size,
                    "updated_at": utc_from_timestamp(stat.st_mtime),
                }
                try:
                    atomic_write_json(self.meta_path, meta)
                except OSError:
                    pass
            return meta

    def latest_meta(self) -> Dict[str, Any]:
        with self._lock:
            if self._meta and self.gif_path.is_file():
                return self._public_meta(self._meta)
            return {
                "exists": False,
                "url": None,
                "name": None,
                "token": None,
                "size": 0,
                "updated_at": None,
            }

    def latest_gif(self) -> Optional[bytes]:
        with self._lock:
            if not self.gif_path.is_file():
                return None
            try:
                return self.gif_path.read_bytes()
            except OSError:
                return None

    def save_gif(self, data: bytes, filename: Any) -> Dict[str, Any]:
        if not data:
            raise ValueError("The uploaded file is empty")
        if len(data) > self.max_upload_bytes:
            raise UploadTooLarge(f"GIF is too large (max {format_bytes(self.max_upload_bytes)})")
        if not data.startswith(GIF_SIGNATURES):
            raise ValueError("That file is not a GIF (expected a GIF87a/GIF89a header)")
        token = uuid.uuid4().hex
        meta = {
            "url": f"/latest.gif?v={token}",
            "name": sanitize_display_name(filename, "latest.gif"),
            "token": token,
            "size": len(data),
            "updated_at": utc_now_iso(),
        }
        with self._lock:
            atomic_write_bytes(self.gif_path, data)
            atomic_write_json(self.meta_path, meta)
            self._meta = meta
            return self._public_meta(meta)

    # ----- Todos -----

    def _load_todos(self) -> List[Dict[str, Any]]:
        try:
            if not self.todos_path.is_file():
                return []
            raw = json.loads(self.todos_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            print(f"[warn] Could not parse {self.todos_path}; starting with an empty list.", file=sys.stderr)
            return []
        items = raw.get("items", []) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        cleaned: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            cleaned.append(
                {
                    "id": str(item.get("id") or uuid.uuid4().hex[:12]),
                    "text": text[:MAX_TODO_TEXT],
                    "done": bool(item.get("done", False)),
                    "created_at": str(item.get("created_at") or utc_now_iso()),
                }
            )
        return cleaned[:MAX_TODOS]

    def _todo_payload(self) -> Dict[str, Any]:
        items = [dict(item) for item in self._todos]
        return {"items": items, "count": len(items)}

    def list_todos(self) -> Dict[str, Any]:
        with self._lock:
            return self._todo_payload()

    def add_todo(self, raw_text: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        text = str(raw_text if raw_text is not None else "").strip()
        if not text:
            raise ValueError("Todo text is required")
        if len(text) > MAX_TODO_TEXT:
            raise ValueError(f"Todo text is too long (max {MAX_TODO_TEXT} characters)")
        with self._lock:
            if len(self._todos) >= MAX_TODOS:
                raise TodoLimitReached(f"Todo list is full (max {MAX_TODOS} items)")
            item = {
                "id": uuid.uuid4().hex[:12],
                "text": text,
                "done": False,
                "created_at": utc_now_iso(),
            }
            updated = [item] + [dict(existing) for existing in self._todos]
            atomic_write_json(self.todos_path, {"items": updated})
            self._todos = updated
            return dict(item), self._todo_payload()

    def toggle_todo(self, todo_id: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        wanted = str(todo_id if todo_id is not None else "")
        if not wanted:
            raise ValueError("Todo id is required")
        with self._lock:
            toggled: Optional[Dict[str, Any]] = None
            updated: List[Dict[str, Any]] = []
            for existing in self._todos:
                item = dict(existing)
                if item["id"] == wanted:
                    item["done"] = not bool(item.get("done", False))
                    toggled = item
                updated.append(item)
            if toggled is None:
                raise KeyError(wanted)
            atomic_write_json(self.todos_path, {"items": updated})
            self._todos = updated
            return dict(toggled), self._todo_payload()

    def edit_todo(self, todo_id: Any, raw_text: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        wanted = str(todo_id if todo_id is not None else "")
        if not wanted:
            raise ValueError("Todo id is required")
        text = str(raw_text if raw_text is not None else "").strip()
        if not text:
            raise ValueError("Todo text is required")
        if len(text) > MAX_TODO_TEXT:
            raise ValueError(f"Todo text is too long (max {MAX_TODO_TEXT} characters)")
        with self._lock:
            edited: Optional[Dict[str, Any]] = None
            changed = False
            updated: List[Dict[str, Any]] = []
            for existing in self._todos:
                item = dict(existing)
                if item["id"] == wanted:
                    changed = item.get("text") != text
                    item["text"] = text
                    edited = item
                updated.append(item)
            if edited is None:
                raise KeyError(wanted)
            if changed:
                atomic_write_json(self.todos_path, {"items": updated})
                self._todos = updated
            return dict(edited), self._todo_payload()

    def delete_todo(self, todo_id: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        wanted = str(todo_id if todo_id is not None else "")
        if not wanted:
            raise ValueError("Todo id is required")
        with self._lock:
            removed: Optional[Dict[str, Any]] = None
            updated: List[Dict[str, Any]] = []
            for existing in self._todos:
                if existing["id"] == wanted:
                    removed = dict(existing)
                else:
                    updated.append(dict(existing))
            if removed is None:
                raise KeyError(wanted)
            atomic_write_json(self.todos_path, {"items": updated})
            self._todos = updated
            return dict(removed), self._todo_payload()

    # ----- Landscape fullscreen display state -----

    @staticmethod
    def _default_display() -> Dict[str, Any]:
        return {"mode": "normal", "view": None, "stat": None, "rev": 0, "updated_at": utc_now_iso()}

    @staticmethod
    def _normalize_display(mode: Any, view: Any, stat: Any) -> Dict[str, Any]:
        raw_mode = str(mode if mode is not None else "normal").strip().lower()
        if raw_mode in ("normal", "off", "portrait", "none"):
            return {"mode": "normal", "view": None, "stat": None}
        if raw_mode != "fullscreen":
            raise ValueError("mode must be 'normal' or 'fullscreen'")
        raw_view = str(view if view is not None else "").strip().lower()
        if raw_view not in DISPLAY_VIEWS:
            raise ValueError("view must be one of: stats, todo, gif")
        clean_stat: Optional[str] = None
        if raw_view == "stats":
            raw_stat = str(stat if stat is not None else "").strip().lower()
            if raw_stat:
                if raw_stat not in DISPLAY_STATS:
                    raise ValueError("stat must be one of: cpu, ram, disk, uptime")
                clean_stat = raw_stat
        return {"mode": "fullscreen", "view": raw_view, "stat": clean_stat}

    def _load_display(self) -> Dict[str, Any]:
        if not self.display_path.is_file():
            return self._default_display()
        try:
            raw = json.loads(self.display_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("display.json is not an object")
            fields = self._normalize_display(raw.get("mode"), raw.get("view"), raw.get("stat"))
            rev = int(raw.get("rev") or 0)
            if rev < 0:
                rev = 0
            return {
                "mode": fields["mode"],
                "view": fields["view"],
                "stat": fields["stat"],
                "rev": rev,
                "updated_at": str(raw.get("updated_at") or ""),
            }
        except (OSError, ValueError, TypeError):
            print(
                f"[warn] Could not parse {self.display_path}; starting in normal display mode.",
                file=sys.stderr,
            )
            return self._default_display()

    def get_display(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._display)

    @staticmethod
    def _resolve_display_target(current: Dict[str, Any], raw_target: Any) -> Dict[str, Any]:
        target = str(raw_target if raw_target is not None else "").strip().lower()
        is_full = current.get("mode") == "fullscreen"
        cur_view = current.get("view") if is_full else None
        cur_stat = current.get("stat") if is_full else None
        normal = {"mode": "normal", "view": None, "stat": None}
        if target in ("normal", "off", "exit", "portrait"):
            return normal
        if target in ("stats", "stats-all", "all-stats"):
            if is_full and cur_view == "stats" and not cur_stat:
                return normal
            return {"mode": "fullscreen", "view": "stats", "stat": None}
        if target in ("todo", "gif"):
            if is_full and cur_view == target:
                return normal
            return {"mode": "fullscreen", "view": target, "stat": None}
        if target in DISPLAY_STATS:
            if is_full and cur_view == "stats" and cur_stat == target:
                return normal
            return {"mode": "fullscreen", "view": "stats", "stat": target}
        raise ValueError("Unknown display target (use normal, stats, todo, gif, cpu, ram, disk or uptime)")

    def set_display(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Apply an explicit display state or toggle a named target; rev bumps only on change."""
        if not isinstance(payload, dict):
            raise ValueError("Display body must be an object")
        with self._lock:
            if "target" in payload:
                fields = self._resolve_display_target(self._display, payload.get("target"))
            else:
                if "mode" not in payload and "view" not in payload:
                    raise ValueError("Provide 'mode' or 'target'")
                fields = self._normalize_display(payload.get("mode"), payload.get("view"), payload.get("stat"))
            current = self._display
            if (
                fields["mode"] == current.get("mode")
                and fields["view"] == current.get("view")
                and fields["stat"] == current.get("stat")
            ):
                return dict(current)
            updated = {
                "mode": fields["mode"],
                "view": fields["view"],
                "stat": fields["stat"],
                "rev": int(current.get("rev", 0)) + 1,
                "updated_at": utc_now_iso(),
            }
            atomic_write_json(self.display_path, updated)
            self._display = updated
            return dict(updated)


def describe_display(display: Optional[Dict[str, Any]]) -> str:
    if not display or display.get("mode") != "fullscreen":
        return "NORMAL (PORTRAIT, HUD VISIBLE)"
    view = str(display.get("view") or "")
    if view == "stats":
        stat = str(display.get("stat") or "")
        return "FULLSCREEN / STATS / " + (stat.upper() if stat else "ALL 4")
    return "FULLSCREEN / " + view.upper()


def display_target_active(display: Optional[Dict[str, Any]], target: str) -> bool:
    state = display or {}
    is_full = state.get("mode") == "fullscreen"
    view = state.get("view") if is_full else None
    stat = state.get("stat") if is_full else None
    if target == "normal":
        return not is_full
    if target == "stats":
        return bool(is_full and view == "stats" and not stat)
    if target in ("todo", "gif"):
        return bool(is_full and view == target)
    if target in DISPLAY_STATS:
        return bool(is_full and view == "stats" and stat == target)
    return False


def collect_stats(disk_path: Optional[str] = None) -> Dict[str, Any]:
    if psutil is None:
        raise RuntimeError(f"psutil is not installed: {_PSUTIL_IMPORT_ERROR}")
    root = disk_path or os.path.abspath(os.sep)
    cpu = float(psutil.cpu_percent(interval=None))
    ram = float(psutil.virtual_memory().percent)
    disk = float(psutil.disk_usage(root).percent)
    uptime = max(0, int(time.time() - psutil.boot_time()))
    return {
        "cpu": round(cpu, 1),
        "ram": round(ram, 1),
        "disk": round(disk, 1),
        "uptime": uptime,
        "hostname": socket.gethostname(),
        "time": int(time.time()),
    }


# ---------------------------------------------------------------------------
# Browser upload page (served on the PC; no external assets)
# ---------------------------------------------------------------------------

UPLOAD_PAGE_CSS = """
:root{color-scheme:dark;--bg:#050a0f;--panel:#0c1924;--panel2:#0a141d;--line:#1d3446;--line2:#284a60;--text:#edf7fb;--muted:#7f9fb2;--mint:#42f5b3;--cyan:#5ad6ff;--amber:#ffc857;--red:#ff8585}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%}
body{background:radial-gradient(1100px 600px at 80% -10%,rgba(66,245,179,.13),transparent 60%),radial-gradient(900px 500px at 0% 110%,rgba(90,214,255,.09),transparent 55%),var(--bg);color:var(--text);font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;-webkit-font-smoothing:antialiased}
.wrap{width:min(1040px,calc(100% - 36px));margin:0 auto;padding:34px 0 28px}
.top{display:flex;align-items:flex-start;justify-content:space-between;gap:24px;margin-bottom:22px}
.eyebrow{color:var(--mint);font-size:11px;font-weight:800;letter-spacing:.18em;margin-bottom:8px}
h1{margin:0 0 8px;font-size:clamp(28px,4.6vw,48px);line-height:1.04;letter-spacing:-.03em;font-weight:800}
.lede{margin:0;max-width:620px;color:var(--muted);font-size:15px}
.status-pill{flex:none;display:inline-flex;align-items:center;gap:8px;margin-top:4px;padding:8px 13px;border:1px solid rgba(66,245,179,.35);border-radius:999px;background:rgba(66,245,179,.07);color:var(--mint);font-size:11px;font-weight:800;letter-spacing:.1em;white-space:nowrap}
.status-pill i{width:7px;height:7px;border-radius:50%;background:var(--mint);box-shadow:0 0 10px rgba(66,245,179,.9)}
.alert{margin:0 0 16px;padding:12px 15px;border-radius:10px;border:1px solid;font-weight:650;font-size:14px}
.alert.ok{background:rgba(66,245,179,.09);border-color:rgba(66,245,179,.4);color:#c9ffed}
.alert.bad{background:rgba(255,110,110,.09);border-color:rgba(255,133,133,.42);color:#ffd5d5}
.grid{display:grid;grid-template-columns:minmax(0,1.02fr) minmax(0,.98fr);gap:18px;align-items:start}
.panel{background:linear-gradient(180deg,rgba(17,37,53,.92),rgba(10,22,32,.94));border:1px solid var(--line);border-radius:16px;padding:20px;box-shadow:0 24px 60px rgba(0,0,0,.35)}
.panel-kicker{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:10px;font-weight:800;letter-spacing:.16em;margin-bottom:14px}
.panel-kicker:before{content:"";width:18px;height:2px;background:var(--mint);border-radius:2px}
.dropzone{position:relative;overflow:hidden;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;min-height:238px;padding:26px 20px;border:1.5px dashed #3a667f;border-radius:14px;background:radial-gradient(400px 180px at 50% 0%,rgba(66,245,179,.08),transparent 70%),#07121b;transition:border-color .15s,background .15s,transform .15s}
.dropzone:hover,.dropzone:focus-within{border-color:var(--mint);background:radial-gradient(400px 180px at 50% 0%,rgba(66,245,179,.15),transparent 70%),#07151d}
.dropzone.drag{border-color:var(--mint);border-style:solid;background:rgba(66,245,179,.1);transform:translateY(-1px)}
.drop-input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer;z-index:3}
.dz-icon{width:62px;height:46px;line-height:42px;margin-bottom:14px;border:2px solid #2f8b77;border-radius:8px;background:rgba(66,245,179,.08);color:var(--mint);font-size:15px;font-weight:900;letter-spacing:.16em;box-shadow:0 0 0 6px rgba(66,245,179,.05)}
.dz-title{font-size:19px;font-weight:800;letter-spacing:-.01em;margin-bottom:4px}
.dz-sub{color:var(--muted);font-size:13px}
.dz-file{margin-top:14px;max-width:100%;padding:5px 10px;border-radius:999px;background:#08141d;border:1px solid var(--line);color:#9fc2d4;font:12px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}
.send{width:100%;display:flex;align-items:center;justify-content:center;gap:10px;margin-top:14px;padding:13px 18px;border:0;border-radius:11px;background:var(--mint);color:#04150f;font:800 14px/1 ui-sans-serif,system-ui,Arial,sans-serif;letter-spacing:.06em;text-transform:uppercase;cursor:pointer;box-shadow:0 10px 26px rgba(66,245,179,.16)}
.send:hover{background:#5cf8be}
.send:active{transform:translateY(1px)}
.send span{font-size:17px;line-height:1}
.footnote{margin-top:11px;color:#6f8fa3;font-size:12px;line-height:1.45}
.steps{margin-top:18px;padding-top:16px;border-top:1px solid rgba(40,74,96,.65);display:grid;gap:11px}
.step{display:flex;gap:11px;align-items:flex-start;color:#a9c6d6;font-size:13px;line-height:1.45}
.step>span{flex:none;width:21px;height:21px;border-radius:50%;display:grid;place-items:center;background:#0a201b;border:1px solid #2a6557;color:var(--mint);font-size:10px;font-weight:800;margin-top:1px}
.step p{margin:0}
.step b{color:#e9f6fb}
kbd,code{font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace;font-size:.92em;border-radius:5px}
kbd{padding:2px 6px;background:#0b1a25;border:1px solid #2a4c62;color:#d7edf7;font-size:11px}
code{padding:2px 5px;background:#07121b;border:1px solid #1c3447;color:#9de7d0;overflow-wrap:anywhere}
.preview-frame{position:relative;min-height:270px;max-height:430px;display:flex;align-items:center;justify-content:center;overflow:hidden;border:1px solid var(--line);border-radius:14px;background-color:#061018;background-image:linear-gradient(45deg,#0b1a24 25%,transparent 25%,transparent 75%,#0b1a24 75%),linear-gradient(45deg,#0b1a24 25%,transparent 25%,transparent 75%,#0b1a24 75%);background-size:20px 20px;background-position:0 0,10px 10px}
.preview-frame img{display:block;max-width:100%;max-height:430px;object-fit:contain}
.preview-frame.empty{background:#07121b;padding:28px 22px;text-align:center;flex-direction:column;background-image:none}
.empty-mark{width:52px;height:42px;line-height:38px;margin-bottom:12px;border:2px solid #2b6557;border-radius:7px;color:var(--mint);font-weight:900;font-size:13px;letter-spacing:.16em;background:rgba(66,245,179,.06)}
.preview-frame.empty strong{font-size:17px;margin-bottom:5px}
.preview-frame.empty p{margin:0;color:var(--muted);font-size:13px;max-width:270px}
.meta-grid{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-top:13px}
.meta-grid>div{min-width:0;padding:9px 11px;border:1px solid #192f41;border-radius:9px;background:#08131c}
.meta-grid span{display:block;color:#5f8196;font-size:9px;font-weight:800;letter-spacing:.14em;margin-bottom:3px}
.meta-grid strong{display:block;color:#d9ecf5;font:600 12px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.page-foot{margin-top:18px;display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px 20px;color:#5f7f93;font-size:12px}
.page-foot code{font-size:11px;padding:1px 5px}
.credit{margin-top:22px;padding-top:18px;border-top:1px solid rgba(40,74,96,.65);display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px 20px}
.credit-name{color:#a9c6d6;font-size:13px}
.credit-name b{color:#e9f6fb}
.socials{display:flex;gap:10px}
.socials a{display:grid;place-items:center;width:36px;height:36px;border:1px solid var(--line2);border-radius:10px;background:#08131c;color:#a9c6d6;transition:border-color .15s,color .15s,background .15s}
.socials a:hover{border-color:var(--mint);color:var(--mint);background:rgba(66,245,179,.08)}
.socials svg{width:18px;height:18px;fill:currentColor}
.grid-controls{margin-top:18px}
.panel-note{margin:-4px 0 14px;color:var(--muted);font-size:13px;line-height:1.5}
.panel-note kbd{font-size:10px}
.display-status{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:#08131c;color:#6f90a4;font-size:10px;font-weight:800;letter-spacing:.14em}
.display-status strong{color:var(--mint);font-size:12px;letter-spacing:.04em;text-align:right}
.toggle-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px}
.toggle-form{margin:0}
.toggle-btn{width:100%;min-height:46px;padding:8px 7px;border:1px solid var(--line2);border-radius:10px;background:#08131c;color:#b8d3e1;font:800 11px/1.25 ui-sans-serif,system-ui,Arial,sans-serif;letter-spacing:.05em;text-transform:uppercase;cursor:pointer;transition:border-color .15s,background .15s,color .15s}
.toggle-btn:hover{border-color:var(--mint);color:#eafff7}
.toggle-btn.active,.toggle-btn[aria-pressed=true]{border-color:var(--mint);background:rgba(66,245,179,.14);color:var(--mint);box-shadow:inset 0 0 0 1px rgba(66,245,179,.22)}
.toggle-btn.exit{color:#ffd5d5;border-color:rgba(255,133,133,.35)}
.toggle-btn.exit:hover{border-color:var(--mint);color:#eafff7}
.todo-form{display:flex;gap:9px;margin:0 0 12px}
.todo-form input{flex:1 1 auto;min-width:0;height:42px;padding:0 12px;border:1px solid var(--line2);border-radius:10px;background:#07121b;color:var(--text);font:600 14px/1.3 ui-sans-serif,system-ui,Arial,sans-serif;outline:none}
.todo-form input:focus{border-color:var(--mint);box-shadow:0 0 0 3px rgba(66,245,179,.12)}
.todo-form button{flex:none;height:42px;padding:0 18px;border:0;border-radius:10px;background:var(--mint);color:#04150f;font:800 12px/1 ui-sans-serif,system-ui,Arial,sans-serif;letter-spacing:.08em;text-transform:uppercase;cursor:pointer}
.todo-form button:hover{background:#5cf8be}
.todo-summary{margin-bottom:10px;color:#6f90a4;font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase}
.todo-page-list{display:grid;gap:8px}
.todo-item{display:flex;align-items:center;gap:8px;padding:7px 8px;border:1px solid var(--line);border-radius:10px;background:#08131c}
.todo-item.done{background:#071018;border-color:#162b3b}
.todo-item form{margin:0;flex:none;display:flex}
.todo-check{width:25px;height:25px;padding:0;border:2px solid #4f7288;border-radius:7px;background:#050e15;color:transparent;font:900 14px/1 Arial,sans-serif;cursor:pointer}
.todo-check:hover{border-color:var(--mint)}
.todo-item.done .todo-check{border-color:var(--mint);background:var(--mint);color:#04150f}
.todo-edit-form{flex:1 1 auto!important;min-width:0;gap:6px}
.todo-edit-input{flex:1 1 auto;min-width:0;width:100%;height:30px;padding:0 8px;border:1px solid transparent;border-radius:7px;background:transparent;color:#e4f2f9;font:600 14px/1.3 ui-sans-serif,system-ui,Arial,sans-serif;outline:none}
.todo-edit-input:hover{border-color:var(--line)}
.todo-edit-input:focus{border-color:var(--mint);background:#07121b}
.todo-item.done .todo-edit-input{color:#638397;text-decoration:line-through}
.todo-save{flex:none;height:30px;padding:0 10px;border:1px solid var(--line2);border-radius:7px;background:#0b1a25;color:#a9c6d6;font:800 10px/1 ui-sans-serif,system-ui,Arial,sans-serif;letter-spacing:.08em;text-transform:uppercase;cursor:pointer}
.todo-save:hover{border-color:var(--mint);color:#eafff7}
.todo-del{width:27px;height:27px;padding:0;border:1px solid rgba(255,133,133,.32);border-radius:7px;background:#140b0e;color:#ff9c9c;font:700 17px/1 Arial,sans-serif;cursor:pointer}
.todo-del:hover{border-color:var(--red);background:rgba(255,133,133,.14);color:#fff}
.todo-page-empty{padding:22px 16px;border:1px dashed var(--line2);border-radius:10px;color:var(--muted);font-size:13px;text-align:center}
@media (max-width:800px){.wrap{padding-top:22px}.top{flex-direction:column;gap:12px}.grid{grid-template-columns:1fr}.panel{padding:16px}.dropzone{min-height:200px}.preview-frame{min-height:220px}.meta-grid{grid-template-columns:1fr 1fr}.toggle-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:420px){.meta-grid{grid-template-columns:1fr}.status-pill{align-self:flex-start}.todo-form{flex-direction:column}.todo-form button{width:100%}}
"""

UPLOAD_PAGE_JS = """
(function(){
  var form=document.getElementById('drop-form');
  var zone=document.getElementById('dropzone');
  var input=document.getElementById('gif-input');
  var fileLabel=document.getElementById('file-label');
  var note=document.getElementById('form-note');
  var submitBtn=document.getElementById('send-btn');
  if(!form||!zone||!input)return;
  var maxBytes=parseInt(form.getAttribute('data-max-bytes'),10)||0;
  function fmt(n){if(n<1024)return n+' B';if(n<1048576)return (n/1024).toFixed(1)+' KB';return (n/1048576).toFixed(2)+' MB';}
  function isGif(f){return !!f&&(f.type==='image/gif'||/\\.gif$/i.test(f.name||''));}
  function describe(){
    var f=input.files&&input.files[0];
    if(!f){fileLabel.textContent='No file selected yet';return false;}
    if(!isGif(f)){fileLabel.textContent='Not a GIF: '+(f.name||'file');note.textContent='Pick a .gif file with the GIF87a or GIF89a header.';note.style.color='#ff9a9a';return false;}
    if(maxBytes&&f.size>maxBytes){fileLabel.textContent=(f.name||'GIF')+' - '+fmt(f.size);note.textContent='Too large. Limit is '+fmt(maxBytes)+'.';note.style.color='#ff9a9a';return false;}
    fileLabel.textContent=(f.name||'GIF')+' - '+fmt(f.size);note.style.color='';note.textContent='Ready. Sending replaces the GIF currently on the deck.';return true;
  }
  function submitAfterDrop(){if(describe()){setTimeout(function(){form.submit();},220);}}
  ['dragenter','dragover'].forEach(function(evt){zone.addEventListener(evt,function(e){e.preventDefault();e.stopPropagation();zone.classList.add('drag');});});
  ['dragleave','dragend'].forEach(function(evt){zone.addEventListener(evt,function(e){e.preventDefault();e.stopPropagation();zone.classList.remove('drag');});});
  zone.addEventListener('drop',function(e){
    e.preventDefault();e.stopPropagation();zone.classList.remove('drag');
    var files=e.dataTransfer&&e.dataTransfer.files;
    if(!files||!files.length)return;
    try{input.files=files;}catch(err){note.textContent='Drop failed in this browser. Click the box to choose the file instead.';note.style.color='#ff9a9a';return;}
    describe();
    if(isGif(input.files[0])&&(!maxBytes||input.files[0].size<=maxBytes)){fileLabel.textContent='Dropped: '+input.files[0].name+' - sending...';submitAfterDrop();}
  });
  input.addEventListener('change',describe);
  form.addEventListener('submit',function(e){
    if(!describe()){e.preventDefault();return;}
    submitBtn.textContent='Sending...';submitBtn.disabled=true;
  });
  var displayStatus=document.getElementById('display-status-text');
  var displayButtons=document.querySelectorAll('[data-display-target]');
  function displayActive(d,target){
    if(!d)return false;
    var full=d.mode==='fullscreen';
    if(target==='normal')return !full;
    if(target==='stats')return full&&d.view==='stats'&&!d.stat;
    if(target==='todo'||target==='gif')return full&&d.view===target;
    return full&&d.view==='stats'&&d.stat===target;
  }
  function displayText(d){
    if(!d||d.mode!=='fullscreen')return 'NORMAL (PORTRAIT, HUD VISIBLE)';
    if(d.view==='stats')return 'FULLSCREEN / STATS / '+(d.stat?String(d.stat).toUpperCase():'ALL 4');
    return 'FULLSCREEN / '+String(d.view||'').toUpperCase();
  }
  function paintDisplay(d){
    if(displayStatus){displayStatus.textContent=displayText(d);}
    for(var i=0;i<displayButtons.length;i++){
      var b=displayButtons[i];
      var target=b.getAttribute('data-display-target');
      var on=displayActive(d,target);
      b.setAttribute('aria-pressed',on?'true':'false');
      b.className='toggle-btn'+(target==='normal'?' exit':'')+(on?' active':'');
    }
  }
  if(displayStatus&&displayButtons.length&&window.XMLHttpRequest){
    var refreshDisplay=function(){
      try{
        var x=new XMLHttpRequest();
        x.open('GET','/api/display',true);
        x.timeout=3000;
        x.onreadystatechange=function(){
          if(x.readyState!==4||x.status!==200)return;
          try{
            var d=JSON.parse(x.responseText);
            if(d&&typeof d==='object')paintDisplay(d);
          }catch(err){}
        };
        x.send(null);
      }catch(err){}
    };
    window.setInterval(refreshDisplay,2000);
  }
})();
"""


def render_upload_page(
    meta: Dict[str, Any],
    lan_url: str,
    max_upload_bytes: int,
    uploaded: bool = False,
    error: Optional[str] = None,
    todos: Optional[Dict[str, Any]] = None,
    display: Optional[Dict[str, Any]] = None,
    displayed: bool = False,
    display_error: Optional[str] = None,
    todo_event: str = "",
    todo_error: Optional[str] = None,
) -> str:
    esc = html.escape
    limit_label = format_bytes(max_upload_bytes).replace(".0 ", " ")

    alerts: List[str] = []
    if error:
        alerts.append(f'<div class="alert bad" role="alert"><b>Upload failed.</b> {esc(error)}</div>')
    elif uploaded:
        alerts.append(
            '<div class="alert ok" role="status"><b>GIF saved.</b> '
            "The deck picks it up from /api/latest within about 3 seconds.</div>"
        )
    if todo_error:
        alerts.append(f'<div class="alert bad" role="alert"><b>Todo failed.</b> {esc(todo_error)}</div>')
    elif todo_event == "added":
        alerts.append(
            '<div class="alert ok" role="status"><b>Task added.</b> '
            "The deck's Todo tab picks it up from /api/todos within about 3 seconds.</div>"
        )
    elif todo_event == "toggled":
        alerts.append(
            '<div class="alert ok" role="status"><b>Task updated.</b> '
            "The deck's Todo tab picks up the new state within about 3 seconds.</div>"
        )
    elif todo_event == "edited":
        alerts.append(
            '<div class="alert ok" role="status"><b>Task text saved.</b> '
            "The deck's Todo tab picks up the new text within about 3 seconds.</div>"
        )
    elif todo_event == "deleted":
        alerts.append(
            '<div class="alert ok" role="status"><b>Task deleted.</b> '
            "The deck's Todo tab drops it within about 3 seconds.</div>"
        )
    if display_error:
        alerts.append(f'<div class="alert bad" role="alert"><b>Display change failed.</b> {esc(display_error)}</div>')
    elif displayed:
        alerts.append(
            '<div class="alert ok" role="status"><b>Display updated.</b> '
            "The deck follows the new fullscreen state within about 2 seconds.</div>"
        )
    alert = "\n  ".join(alerts)

    if meta.get("exists"):
        token = str(meta.get("token") or "")
        name = esc(str(meta.get("name") or "latest.gif"))
        preview = (
            '<div class="preview-frame">'
            f'<img src="/latest.gif?v={esc(token)}" alt="Current GIF on the F90M deck">'
            "</div>"
            '<div class="meta-grid">'
            f'<div><span>FILE</span><strong title="{name}">{name}</strong></div>'
            f'<div><span>TOKEN</span><strong>{esc(token[:12])}&hellip;</strong></div>'
            f'<div><span>SIZE</span><strong>{esc(format_bytes(meta.get("size", 0)))}</strong></div>'
            f'<div><span>UPDATED (UTC)</span><strong>{esc(str(meta.get("updated_at") or ""))}</strong></div>'
            "</div>"
        )
    else:
        preview = (
            '<div class="preview-frame empty">'
            '<div class="empty-mark">GIF</div>'
            "<strong>Nothing on the deck yet</strong>"
            "<p>Drop the first GIF on the left. It will show up on the F90M within a few seconds.</p>"
            "</div>"
        )

    todo_state = todos or {"items": [], "count": 0}
    todo_items = todo_state.get("items") if isinstance(todo_state.get("items"), list) else []
    open_count = sum(1 for item in todo_items if not item.get("done"))
    todo_rows: List[str] = []
    for item in todo_items:
        item_id = esc(str(item.get("id") or ""))
        item_text = esc(str(item.get("text") or ""))
        is_done = bool(item.get("done"))
        done_class = " done" if is_done else ""
        pressed = "true" if is_done else "false"
        next_action = "Mark undone" if is_done else "Mark done"
        todo_rows.append(
            f'<div class="todo-item{done_class}">'
            '<form class="todo-check-form" method="post" action="/api/todos/toggle">'
            f'<input type="hidden" name="id" value="{item_id}">'
            f'<button class="todo-check" type="submit" aria-pressed="{pressed}" '
            f'aria-label="{esc(next_action)}: {item_text}">&#10003;</button>'
            "</form>"
            '<form class="todo-edit-form" method="post" action="/api/todos/edit" autocomplete="off">'
            f'<input type="hidden" name="id" value="{item_id}">'
            f'<input class="todo-edit-input" type="text" name="text" value="{item_text}" '
            f'maxlength="{MAX_TODO_TEXT}" required aria-label="Edit task text">'
            '<button class="todo-save" type="submit">Save</button>'
            "</form>"
            '<form class="todo-del-form" method="post" action="/api/todos/delete">'
            f'<input type="hidden" name="id" value="{item_id}">'
            f'<button class="todo-del" type="submit" aria-label="Delete task: {item_text}">&times;</button>'
            "</form>"
            "</div>"
        )
    if todo_rows:
        todo_list_html = "\n        ".join(todo_rows)
    else:
        todo_list_html = (
            '<div class="todo-page-empty">No tasks yet. Add one above and it appears on the F90M '
            "within about 3 seconds.</div>"
        )
    todo_panel = (
        '<div class="panel" id="todos">\n'
        '      <div class="panel-kicker">03 / SHARED TODO</div>\n'
        '      <p class="panel-note">Add, tick off, rename or delete tasks here. The Todo tab polls '
        "<code>/api/todos</code> every 3 seconds, so edits from this page and from the phone stay in sync.</p>\n"
        '      <form class="todo-form" method="post" action="/api/todos" autocomplete="off">\n'
        f'        <input type="text" name="text" maxlength="{MAX_TODO_TEXT}" placeholder="Add a task for the F90M deck..." required aria-label="New todo text">\n'
        '        <button type="submit">Add</button>\n'
        "      </form>\n"
        f'      <div class="todo-summary" id="todo-summary">{open_count} open / {len(todo_items)} total</div>\n'
        f'      <div class="todo-page-list" id="todo-page-list">\n        {todo_list_html}\n      </div>\n'
        "    </div>"
    )

    display_state = display or {"mode": "normal", "view": None, "stat": None, "rev": 0, "updated_at": ""}
    targets = (
        ("normal", "Normal", True),
        ("stats", "Stats: all 4", False),
        ("cpu", "CPU only", False),
        ("ram", "RAM only", False),
        ("disk", "Disk only", False),
        ("uptime", "Uptime only", False),
        ("todo", "Todo", False),
        ("gif", "GIF", False),
    )
    toggle_forms: List[str] = []
    for target, label, is_exit in targets:
        active = display_target_active(display_state, target)
        css_class = "toggle-btn" + (" exit" if is_exit else "") + (" active" if active else "")
        pressed = "true" if active else "false"
        toggle_forms.append(
            '<form class="toggle-form" method="post" action="/api/display">'
            f'<input type="hidden" name="target" value="{target}">'
            f'<button class="{css_class}" type="submit" data-display-target="{target}" '
            f'aria-pressed="{pressed}">{esc(label)}</button>'
            "</form>"
        )
    display_panel = (
        '<div class="panel" id="display">\n'
        '      <div class="panel-kicker">04 / DECK DISPLAY</div>\n'
        '      <p class="panel-note">Put the F90M into landscape fullscreen on one view. Click the active tile '
        "again (or <b>Normal</b>) to exit. On the phone <kbd>#</kbd> toggles fullscreen, <kbd>&uarr;</kbd>/"
        "<kbd>&darr;</kbd> pick a stat and <kbd>Enter</kbd> opens it fullscreen. This page polls the state every 2 seconds.</p>\n"
        '      <div class="display-status" id="display-status"><span>NOW SHOWING</span>'
        f'<strong id="display-status-text">{esc(describe_display(display_state))}</strong></div>\n'
        f'      <div class="toggle-grid">{"".join(toggle_forms)}</div>\n'
        "    </div>"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(APP_NAME)} &middot; GIF Drop &amp; Deck Control</title>
<style>{UPLOAD_PAGE_CSS}</style>
</head>
<body>
<main class="wrap">
  <header class="top">
    <div>
      <div class="eyebrow">F90M DESK DECK &middot; LAN COMPANION</div>
      <h1>Drop a GIF onto the deck.</h1>
      <p class="lede">Pick or drag a GIF here. The F90M polls <code>/api/latest</code> and swaps to the newest drop with a fresh cache-busting token.</p>
    </div>
    <div class="status-pill"><i></i>COMPANION ONLINE</div>
  </header>
  {alert}
  <section class="grid">
    <div class="panel">
      <div class="panel-kicker">01 / UPLOAD</div>
      <form id="drop-form" action="/upload" method="post" enctype="multipart/form-data" data-max-bytes="{int(max_upload_bytes)}">
        <div class="dropzone" id="dropzone">
          <input class="drop-input" id="gif-input" type="file" name="gif" accept="image/gif,.gif" required aria-label="Choose a GIF file">
          <div class="dz-icon">GIF</div>
          <div class="dz-title">Drop a GIF here</div>
          <div class="dz-sub">or click anywhere in this box to choose one</div>
          <div class="dz-file" id="file-label">No file selected yet</div>
        </div>
        <button class="send" id="send-btn" type="submit">Send to F90M <span>&rarr;</span></button>
        <div class="footnote" id="form-note">Max {esc(limit_label)}. Keep GIFs small for the F90M (~480 px wide, under 1.5 MB works best).</div>
      </form>
      <div class="steps">
        <div class="step"><span>1</span><p>Put the F90M on the <b>same Wi-Fi</b> as this computer and open <b>F90M Deck</b>.</p></div>
        <div class="step"><span>2</span><p>Press <kbd>SoftLeft</kbd> (or click the URL in the top HUD) and enter <code>{esc(lan_url)}</code>.</p></div>
        <div class="step"><span>3</span><p>Drop a GIF here. The <b>GIF</b> tab polls every 3 seconds; press <kbd>Enter</kbd> there to reload it now.</p></div>
      </div>
    </div>
    <div class="panel">
      <div class="panel-kicker">02 / LIVE ON DECK</div>
      {preview}
    </div>
  </section>
  <section class="grid grid-controls">
    {todo_panel}
    {display_panel}
  </section>
  <footer class="page-foot">
    <span>JSON API: <code>/api/latest</code> <code>/api/stats</code> <code>/api/todos</code> <code>/api/display</code></span>
    <span>Server URL for the phone: <code>{esc(lan_url)}</code></span>
  </footer>
  <footer class="credit">
    <span class="credit-name">Built by <b>Darshan Saravanan</b></span>
    <nav class="socials" aria-label="Darshan on social media">
      <a href="https://www.instagram.com/darsh.ml/" target="_blank" rel="noopener" aria-label="Instagram @darsh.ml" title="Instagram @darsh.ml"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.2c3.2 0 3.6 0 4.9.1 3.3.1 4.8 1.7 4.9 4.9.1 1.3.1 1.6.1 4.8s0 3.6-.1 4.8c-.1 3.2-1.7 4.8-4.9 4.9-1.3.1-1.6.1-4.9.1-3.2 0-3.6 0-4.8-.1-3.3-.1-4.8-1.7-4.9-4.9-.1-1.3-.1-1.6-.1-4.8s0-3.6.1-4.8C2.4 4 4 2.4 7.2 2.3 8.4 2.2 8.8 2.2 12 2.2M12 0C8.7 0 8.3 0 7.1.1 2.7.3.3 2.7.1 7.1 0 8.3 0 8.7 0 12s0 3.7.1 4.9c.2 4.4 2.6 6.8 7 7 1.2.1 1.6.1 4.9.1s3.7 0 4.9-.1c4.4-.2 6.8-2.6 7-7 .1-1.2.1-1.6.1-4.9s0-3.7-.1-4.9c-.2-4.4-2.6-6.8-7-7C15.7 0 15.3 0 12 0m0 5.9A6.1 6.1 0 1 0 18.1 12 6.1 6.1 0 0 0 12 5.9m0 10.1A4 4 0 1 1 16 12a4 4 0 0 1-4 4m7.8-10.4a1.4 1.4 0 1 1-2.9 0 1.4 1.4 0 0 1 2.9 0"/></svg></a>
      <a href="https://github.com/darshan-technophile" target="_blank" rel="noopener" aria-label="GitHub darshan-technophile" title="GitHub darshan-technophile"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 .5C5.7.5.5 5.7.5 12c0 5.1 3.3 9.4 7.9 10.9.6.1.8-.2.8-.6v-2c-3.2.7-3.9-1.4-3.9-1.4-.5-1.3-1.3-1.7-1.3-1.7-1-.7.1-.7.1-.7 1.2.1 1.8 1.2 1.8 1.2 1 1.8 2.8 1.3 3.4 1 .1-.8.4-1.3.7-1.6-2.6-.3-5.3-1.3-5.3-5.7 0-1.3.4-2.3 1.2-3.1-.1-.3-.5-1.5.1-3.1 0 0 1-.3 3.2 1.2a11 11 0 0 1 5.8 0c2.2-1.5 3.2-1.2 3.2-1.2.6 1.6.2 2.8.1 3.1.7.8 1.2 1.8 1.2 3.1 0 4.4-2.7 5.4-5.3 5.7.4.4.8 1.1.8 2.2v3.2c0 .3.2.7.8.6A11.5 11.5 0 0 0 23.5 12C23.5 5.7 18.3.5 12 .5"/></svg></a>
      <a href="https://www.linkedin.com/in/darshan-saravanan" target="_blank" rel="noopener" aria-label="LinkedIn Darshan Saravanan" title="LinkedIn"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.4 20.4h-3.5v-5.6c0-1.3 0-3-1.9-3s-2.1 1.4-2.1 2.9v5.7H9.4V9h3.4v1.6h.1a3.7 3.7 0 0 1 3.3-1.8c3.6 0 4.2 2.3 4.2 5.4v6.2zM5.3 7.4a2 2 0 1 1 0-4.1 2 2 0 0 1 0 4.1M7.1 20.4H3.6V9h3.5v11.4zM22.2 0H1.8C.8 0 0 .8 0 1.7v20.5C0 23.2.8 24 1.8 24h20.4c1 0 1.8-.8 1.8-1.7V1.7C24 .8 23.2 0 22.2 0"/></svg></a>
      <a href="https://whoisdarshan.vercel.app/" target="_blank" rel="noopener" aria-label="Darshan's portfolio" title="Portfolio"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 0a12 12 0 1 0 0 24 12 12 0 0 0 0-24m7.9 7h-3a15.6 15.6 0 0 0-1.3-3.3A10 10 0 0 1 19.9 7M12 2.1c.8 1 1.9 2.7 2.6 4.9H9.4C10.1 4.8 11.2 3.1 12 2.1M4.1 7a10 10 0 0 1 4.3-3.3A15.6 15.6 0 0 0 7.1 7h-3M2.1 12a9.9 9.9 0 0 1 .5-3h4a17 17 0 0 0 0 6h-4a9.9 9.9 0 0 1-.5-3m2 5h3c.3 1.2.7 2.3 1.3 3.3A10 10 0 0 1 4.1 17M12 21.9c-.8-1-1.9-2.7-2.6-4.9h5.2c-.7 2.2-1.8 3.9-2.6 4.9m3.6-1.6c.6-1 1-2.1 1.3-3.3h3a10 10 0 0 1-4.3 3.3M17.4 15h-3.6a15 15 0 0 1 0-6h3.6a15 15 0 0 1 0 6m4 .4h-4a17 17 0 0 0 0-6h4c.3 1 .5 2 .5 3s-.2 2-.5 3"/></svg></a>
    </nav>
  </footer>
</main>
<script>{UPLOAD_PAGE_JS}</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class BodyTooLarge(Exception):
    """Raised when a request body exceeds the route's byte limit."""


class DeckServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that carries the store and small config flags."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        addr: Tuple[str, int],
        store: DeckStore,
        disk_path: Optional[str] = None,
        lan_url: Optional[str] = None,
        quiet: bool = False,
    ):
        self.store = store
        self.disk_path = disk_path
        self.quiet = quiet
        self.lan_url = lan_url  # filled in by main() once the bound port is known
        super().__init__(addr, DeckHandler)


class DeckHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = SERVER_VERSION
    sys_version = ""

    # ----- plumbing -----

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        try:
            sys.stderr.write(
                "%s %s %s\n"
                % (
                    time.strftime("%H:%M:%S"),
                    self.address_string(),
                    fmt % args,
                )
            )
            sys.stderr.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Requested-With")
        self.send_header("Access-Control-Max-Age", "86400")
        if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _start(self, status: int, content_type: str, length: int, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self._cors_headers()
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: Optional[Dict[str, str]] = None,
    ) -> None:
        self._start(status, content_type, len(body), extra)
        if self.command == "HEAD":
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _send_json(self, status: int, payload: Any, extra: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Cache-Control": "no-store"}
        if extra:
            headers.update(extra)
        self._send_bytes(status, body, "application/json; charset=utf-8", headers)

    def _send_api_error(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _send_html(self, status: int, markup: str) -> None:
        self._send_bytes(
            status,
            markup.encode("utf-8"),
            "text/html; charset=utf-8",
            {"Cache-Control": "no-store"},
        )

    def _wants_html(self) -> bool:
        accept = (self.headers.get("Accept") or "").lower()
        xhr = (self.headers.get("X-Requested-With") or "").lower()
        return "text/html" in accept and "application/json" not in accept and not xhr

    def _redirect(self, location: str) -> None:
        self._start(303, "text/plain; charset=utf-8", 0, {"Location": location, "Cache-Control": "no-store"})

    def _query(self) -> Dict[str, List[str]]:
        return parse_qs(urlsplit(self.path).query)

    def _route(self) -> str:
        path = urlsplit(self.path).path or "/"
        if len(path) > 1:
            path = path.rstrip("/")
        return path

    def _lan_url(self) -> str:
        served = getattr(self.server, "lan_url", None)
        if served:
            return str(served)
        addr = self.server.server_address
        port = addr[1] if isinstance(addr, tuple) else DEFAULT_PORT
        return f"http://{detect_lan_ip()}:{port}"

    # ----- request body helpers -----

    def _read_body(self, limit: int) -> bytes:
        """Read exactly Content-Length bytes, or raise BodyTooLarge / ValueError."""
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("Content-Length header is required")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if length < 0:
            raise ValueError("Invalid Content-Length")
        if length > limit:
            self.close_connection = True  # don't try to read/drain an oversized body
            raise BodyTooLarge(f"Request body is too large (limit {format_bytes(limit)})")
        remaining = length
        chunks: List[bytes] = []
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 256 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining > 0:
            raise ValueError("Incomplete request body")
        return b"".join(chunks)

    def _read_json(self) -> Dict[str, Any]:
        ctype, _ = parse_content_type(self.headers.get("Content-Type"))
        body = self._read_body(MAX_JSON_BODY_BYTES)
        if ctype == "application/x-www-form-urlencoded":
            parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
            return {k: (v[0] if v else "") for k, v in parsed.items()}
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid JSON body") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    # ----- OPTIONS / HEAD -----

    def do_OPTIONS(self) -> None:  # noqa: N802 (stdlib naming)
        self._start(HTTPStatus.NO_CONTENT, "text/plain; charset=utf-8", 0, {"Cache-Control": "no-store"})

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    # ----- GET -----

    def do_GET(self) -> None:  # noqa: N802
        route = self._route()
        try:
            if route in ("/", "/index.html"):
                self._handle_page()
            elif route == "/latest.gif":
                self._handle_latest_gif()
            elif route == "/api/latest":
                self._send_json(200, self.server.store.latest_meta())
            elif route == "/api/stats":
                self._handle_stats()
            elif route == "/api/todos":
                self._send_json(200, self.server.store.list_todos())
            elif route == "/api/display":
                self._send_json(200, self.server.store.get_display())
            elif route == "/api/health":
                self._send_json(200, {"ok": True, "service": APP_NAME, "version": SERVER_VERSION})
            elif route == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
            else:
                self._send_api_error(404, "Not found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - defensive last resort
            try:
                self._send_api_error(500, f"Server error: {exc}")
            except OSError:
                self.close_connection = True

    def _handle_page(self) -> None:
        query = self._query()

        def first(name: str, default: Optional[str] = "") -> Optional[str]:
            values = query.get(name)
            if not values:
                return default
            return values[0]

        markup = render_upload_page(
            self.server.store.latest_meta(),
            self._lan_url(),
            self.server.store.max_upload_bytes,
            uploaded=first("uploaded") == "1",
            error=first("error", None),
            todos=self.server.store.list_todos(),
            display=self.server.store.get_display(),
            displayed=first("displayed") == "1",
            display_error=first("display_error", None),
            todo_event=first("todo") or "",
            todo_error=first("todo_error", None),
        )
        self._send_html(200, markup)

    def _handle_latest_gif(self) -> None:
        data = self.server.store.latest_gif()
        headers = {
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        }
        if data is None:
            self._send_bytes(404, b"No GIF has been uploaded yet.", "text/plain; charset=utf-8", headers)
            return
        self._send_bytes(200, data, "image/gif", headers)

    def _handle_stats(self) -> None:
        if psutil is None:
            self._send_api_error(503, "psutil is not installed on the server (pip install psutil)")
            return
        try:
            stats = collect_stats(getattr(self.server, "disk_path", None))
        except Exception as exc:
            self._send_api_error(500, f"Could not read stats: {exc}")
            return
        self._send_json(200, stats)

    # ----- POST -----

    def do_POST(self) -> None:  # noqa: N802
        route = self._route()
        try:
            if route in ("/", "/upload"):
                self._handle_upload(route)
            elif route == "/api/todos":
                self._handle_add_todo()
            elif route == "/api/todos/toggle":
                self._handle_toggle_todo()
            elif route == "/api/todos/edit":
                self._handle_edit_todo()
            elif route == "/api/todos/delete":
                self._handle_delete_todo()
            elif route == "/api/display":
                self._handle_display_update()
            else:
                self._drain_small_body()
                self._send_api_error(404, "Not found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - defensive last resort
            try:
                self._send_api_error(500, f"Server error: {exc}")
            except OSError:
                self.close_connection = True

    def _drain_small_body(self) -> None:
        try:
            self._read_body(MAX_JSON_BODY_BYTES)
        except (BodyTooLarge, ValueError):
            pass

    def _handle_upload(self, route: str) -> None:
        store: DeckStore = self.server.store
        browser = self._wants_html() and route in ("/upload", "/")
        limit = store.max_upload_bytes
        multipart_overhead = MULTIPART_OVERHEAD_BYTES

        def fail(status: int, message: str) -> None:
            if browser:
                markup = render_upload_page(
                    store.latest_meta(),
                    self._lan_url(),
                    limit,
                    error=message,
                    todos=store.list_todos(),
                    display=store.get_display(),
                )
                self._send_html(status, markup)
            else:
                self._send_api_error(status, message)

        raw_len = self.headers.get("Content-Length")
        try:
            declared = int(raw_len) if raw_len is not None else -1
        except ValueError:
            declared = -1
        ctype, boundary = parse_content_type(self.headers.get("Content-Type"))
        is_multipart = ctype == "multipart/form-data"
        early_limit = limit + (multipart_overhead if is_multipart else 0)

        if declared < 0:
            self.close_connection = True
            fail(411, "Content-Length header is required")
            return
        if declared > early_limit:
            self.close_connection = True
            fail(413, f"Upload is too large (max {format_bytes(limit)})")
            return

        try:
            body = self._read_body(early_limit)
        except BodyTooLarge as exc:
            fail(413, str(exc))
            return
        except ValueError as exc:
            self.close_connection = True
            fail(400, str(exc))
            return

        filename = "latest.gif"
        try:
            if is_multipart:
                if not boundary:
                    raise ValueError("Missing multipart boundary")
                _fields, files = parse_multipart(body, boundary)
                if not files:
                    raise ValueError("No GIF file found in the form (use field name 'gif')")
                chosen = None
                for part in files:
                    if part["field"] in ("gif", "file"):
                        chosen = part
                        break
                if chosen is None:
                    chosen = files[0]
                filename = chosen.get("filename") or "latest.gif"
                data = chosen["data"]
            elif ctype in ("image/gif", "application/octet-stream", "binary/octet-stream"):
                data = body
                filename = self._filename_from_query() or "latest.gif"
            else:
                # Unknown/absent content type: accept only if it truly is a GIF.
                data = body
                filename = self._filename_from_query() or "latest.gif"
            meta = store.save_gif(data, filename)
        except UploadTooLarge as exc:
            fail(413, str(exc))
            return
        except ValueError as exc:
            fail(400, str(exc))
            return

        if browser:
            self._redirect("/?uploaded=1")
        else:
            self._send_json(201, {"ok": True, "gif": meta})

    def _filename_from_query(self) -> Optional[str]:
        query = self._query()
        values = query.get("name") or query.get("filename")
        return values[0] if values else None

    def _handle_add_todo(self) -> None:
        browser = self._wants_html()

        def form_error(message: str) -> None:
            self._redirect("/?todo_error=" + quote(message, safe="") + "#todos")

        try:
            data = self._read_json()
        except BodyTooLarge:
            if browser:
                form_error("Request body is too large")
            else:
                self._send_api_error(413, "Request body is too large")
            return
        except ValueError as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(400, str(exc))
            return
        try:
            item, listing = self.server.store.add_todo(data.get("text"))
        except ValueError as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(400, str(exc))
            return
        except TodoLimitReached as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(409, str(exc))
            return
        if browser:
            self._redirect("/?todo=added#todos")
        else:
            self._send_json(201, {"ok": True, "item": item, "items": listing["items"], "count": listing["count"]})

    def _handle_toggle_todo(self) -> None:
        browser = self._wants_html()

        def form_error(message: str) -> None:
            self._redirect("/?todo_error=" + quote(message, safe="") + "#todos")

        try:
            data = self._read_json()
        except BodyTooLarge:
            if browser:
                form_error("Request body is too large")
            else:
                self._send_api_error(413, "Request body is too large")
            return
        except ValueError as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(400, str(exc))
            return
        try:
            item, listing = self.server.store.toggle_todo(data.get("id"))
        except ValueError as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(400, str(exc))
            return
        except KeyError:
            if browser:
                form_error("Todo not found")
            else:
                self._send_api_error(404, "Todo not found")
            return
        if browser:
            self._redirect("/?todo=toggled#todos")
        else:
            self._send_json(200, {"ok": True, "item": item, "items": listing["items"], "count": listing["count"]})

    def _todo_action_error(self, browser: bool, message: str, status: int = 400) -> None:
        if browser:
            self._redirect("/?todo_error=" + quote(message, safe="") + "#todos")
        else:
            self._send_api_error(status, message)

    def _handle_edit_todo(self) -> None:
        browser = self._wants_html()
        try:
            data = self._read_json()
        except BodyTooLarge:
            self._todo_action_error(browser, "Request body is too large", 413)
            return
        except ValueError as exc:
            self._todo_action_error(browser, str(exc))
            return
        try:
            item, listing = self.server.store.edit_todo(data.get("id"), data.get("text"))
        except ValueError as exc:
            self._todo_action_error(browser, str(exc))
            return
        except KeyError:
            self._todo_action_error(browser, "Todo not found", 404)
            return
        if browser:
            self._redirect("/?todo=edited#todos")
        else:
            self._send_json(200, {"ok": True, "item": item, "items": listing["items"], "count": listing["count"]})

    def _handle_delete_todo(self) -> None:
        browser = self._wants_html()
        try:
            data = self._read_json()
        except BodyTooLarge:
            self._todo_action_error(browser, "Request body is too large", 413)
            return
        except ValueError as exc:
            self._todo_action_error(browser, str(exc))
            return
        try:
            item, listing = self.server.store.delete_todo(data.get("id"))
        except ValueError as exc:
            self._todo_action_error(browser, str(exc))
            return
        except KeyError:
            self._todo_action_error(browser, "Todo not found", 404)
            return
        if browser:
            self._redirect("/?todo=deleted#todos")
        else:
            self._send_json(200, {"ok": True, "item": item, "items": listing["items"], "count": listing["count"]})

    def _handle_display_update(self) -> None:
        browser = self._wants_html()

        def form_error(message: str) -> None:
            self._redirect("/?display_error=" + quote(message, safe="") + "#display")

        try:
            data = self._read_json()
        except BodyTooLarge:
            if browser:
                form_error("Request body is too large")
            else:
                self._send_api_error(413, "Request body is too large")
            return
        except ValueError as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(400, str(exc))
            return
        try:
            state = self.server.store.set_display(data)
        except ValueError as exc:
            if browser:
                form_error(str(exc))
            else:
                self._send_api_error(400, str(exc))
            return
        if browser:
            self._redirect("/?displayed=1#display")
        else:
            self._send_json(200, {"ok": True, "display": state})


# ---------------------------------------------------------------------------
# Startup banner + CLI
# ---------------------------------------------------------------------------


def print_banner(host: str, port: int, store: DeckStore, lan_ip: str) -> None:
    local_url = f"http://127.0.0.1:{port}"
    lan_url = f"http://{lan_ip}:{port}"
    lines = [
        "",
        "  F90M DESK DECK - companion server",
        "  " + "-" * 38,
        f"  Upload page (PC) : {local_url}/",
        f"  Server URL (LAN) : {lan_url}",
        f"  Data folder      : {store.data_dir}",
        f"  Latest GIF       : {store.uploads_dir / 'latest.gif'}",
        f"  Todos            : {store.todos_path}",
        f"  Max upload       : {format_bytes(store.max_upload_bytes)}",
    ]
    if host in ("127.0.0.1", "localhost", "::1"):
        lines.append("  [warn] Bound to localhost only - the phone cannot reach it. Use --host 0.0.0.0.")
    if lan_ip == "127.0.0.1":
        lines.append("  [warn] No LAN IPv4 address found. Check Wi-Fi and use the PC's IP on the phone.")
    lines.extend(
        [
            "",
            "  On the F90M: open F90M Deck, press SoftLeft, enter the Server URL above.",
            f"  Test from any PC on the LAN: curl {lan_url}/api/stats",
            "  Press Ctrl+C to stop.",
            "",
        ]
    )
    print("\n".join(lines), flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="F90M Desk Deck LAN companion server: GIF drop, PC stats and shared todos.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"TCP port (default: {DEFAULT_PORT})")
    parser.add_argument(
        "--data-dir",
        default=str(Path(__file__).resolve().parent),
        help="folder for uploads/ and todos.json (default: folder containing server.py)",
    )
    parser.add_argument(
        "--max-upload-mb",
        type=float,
        default=DEFAULT_MAX_UPLOAD_MB,
        help=f"maximum GIF upload size in MB (default: {DEFAULT_MAX_UPLOAD_MB})",
    )
    parser.add_argument("--quiet", action="store_true", help="do not log each request")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if psutil is None:
        print(
            "[warn] psutil is not installed. Stats will be unavailable.\n"
            "       Install it with: python3 -m pip install -r requirements.txt",
            file=sys.stderr,
        )
    else:
        # Prime psutil's non-blocking CPU counter so the first /api/stats is meaningful.
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

    try:
        max_bytes = int(float(args.max_upload_mb) * 1024 * 1024)
    except (TypeError, ValueError, OverflowError):
        print("error: --max-upload-mb must be a positive number", file=sys.stderr)
        return 2
    if max_bytes < 1024:
        print("error: --max-upload-mb must be at least 0.001 (1 KB)", file=sys.stderr)
        return 2

    if not (0 <= int(args.port) <= 65535):
        print("error: --port must be between 0 and 65535", file=sys.stderr)
        return 2

    try:
        store = DeckStore(Path(args.data_dir), max_bytes)
    except OSError as exc:
        print(f"error: cannot prepare data folder {args.data_dir}: {exc}", file=sys.stderr)
        return 1

    try:
        server = DeckServer((args.host, int(args.port)), store, quiet=bool(args.quiet))
    except OSError as exc:
        print(f"error: cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        print("       Is the port already in use? Try: python3 server.py --port 8081", file=sys.stderr)
        return 1

    bound_port = server.server_address[1]
    lan_ip = detect_lan_ip()
    server.lan_url = f"http://{lan_ip}:{bound_port}"
    print_banner(args.host, bound_port, store, lan_ip)
    if psutil is None:
        print("  [warn] psutil missing: /api/stats will answer 503 until it is installed.", flush=True)

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping F90M Desk Deck server.", flush=True)
    finally:
        try:
            server.server_close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


