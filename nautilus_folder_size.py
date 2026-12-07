"""Nautilus extension: display real disk usage (folder size) in a custom column.

Compatible with GNOME Files (Nautilus) 4.0 / 4.1 via nautilus-python.
Uses ``du -s -x -B1`` asynchronously in a bounded thread pool so the UI never
blocks, with TTL caching, cancellation support, and a context-menu refresh.
"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import logging
import os
import subprocess
import threading
import time
from typing import Any

import gi

gi.require_version("GLib", "2.0")
gi.require_version("GObject", "2.0")

for _nautilus_ver in ("4.1", "4.0"):
    try:
        gi.require_version("Nautilus", _nautilus_ver)
        break
    except ValueError:
        continue

from gi.repository import GLib, GObject, Nautilus  # noqa: E402

LOG = logging.getLogger("nautilus.folder_size")

COLUMN_NAME = "FolderSize::size"
COLUMN_ATTRIBUTE = "folder_size"
COLUMN_LABEL = "Dimensione reale"
COLUMN_DESCRIPTION = "Dimensione reale su disco di cartelle e file"

CACHE_TTL_SEC = 60.0
CACHE_MAX_ENTRIES = 2000
DEFAULT_TIMEOUT_SEC = 4.0
MANUAL_TIMEOUT_SEC = 15.0
MAX_WORKERS = min(4, os.cpu_count() or 2)

SKIP_PREFIXES = ("/proc", "/sys", "/dev", "/run")

_SI_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def format_size(size_bytes: int) -> str:
    """Format a byte count using SI units (base 1000), matching GNOME Files."""
    if size_bytes < 0:
        return "—"
    if size_bytes < 1000:
        return f"{size_bytes} B"

    value = float(size_bytes)
    for unit in _SI_UNITS[1:]:
        value /= 1000.0
        if value < 10.0:
            return f"{value:.2f} {unit}"
        if value < 100.0:
            return f"{value:.1f} {unit}"
        if value < 1000.0 or unit == _SI_UNITS[-1]:
            return f"{value:.0f} {unit}"
    return f"{value:.0f} PB"


def is_skipped_path(path: str) -> bool:
    """Return True if path belongs to a virtual/system mount that should not be scanned."""
    normalized = os.path.normpath(path)
    for prefix in SKIP_PREFIXES:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    return False


def get_file_disk_size(path: str) -> int | None:
    """Return disk size in bytes for a non-directory entry via lstat."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    blocks_bytes = st.st_blocks * 512
    # On filesystems with inline extents (e.g. Btrfs), small files may report 0 blocks.
    if blocks_bytes == 0 and st.st_size > 0:
        return st.st_size
    return blocks_bytes


@dataclass(frozen=True)
class CacheEntry:
    label: str
    timestamp: float
    mtime_ns: int


class _CancelToken:
    """Thread-safe cancellation token tied to an optional running subprocess."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def attach_process(self, proc: subprocess.Popen[bytes]) -> bool:
        """Attach subprocess; immediately kill it if already cancelled."""
        with self._lock:
            if self._event.is_set():
                try:
                    proc.kill()
                except OSError:
                    pass
                return False
            self._proc = proc
            return True

    def detach_process(self) -> None:
        with self._lock:
            self._proc = None

    def cancel(self) -> None:
        with self._lock:
            self._event.set()
            proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass


def compute_folder_size_label(
    path: str,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    cancel_token: _CancelToken | None = None,
) -> str | None:
    """Run ``du -s -x -B1`` on ``path`` and return a formatted label, or None if cancelled."""
    if cancel_token is not None and cancel_token.is_cancelled():
        return None

    # Append trailing slash so symlinks pointing to directories are dereferenced at the root only.
    target = os.path.join(path, "")
    cmd = ["du", "-s", "-x", "-B1", "--", target]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        LOG.debug("Failed to launch du for %s: %s", path, exc)
        return "—"

    if cancel_token is not None and not cancel_token.attach_process(proc):
        proc.wait()
        return None

    try:
        stdout, _ = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return "… (timeout)"
    finally:
        if cancel_token is not None:
            cancel_token.detach_process()

    if cancel_token is not None and cancel_token.is_cancelled():
        return None

    if not stdout:
        return "—"

    first_field = stdout.split(b"\t", 1)[0].strip()
    try:
        size_bytes = int(first_field)
    except ValueError:
        return "—"

    formatted = format_size(size_bytes)
    if proc.returncode != 0:
        return f"~{formatted}"
    return formatted


class _SizeCache:
    """Thread-safe bounded LRU + TTL cache keyed by directory path."""

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES, ttl_sec: float = CACHE_TTL_SEC) -> None:
        self._max_entries = max_entries
        self._ttl_sec = ttl_sec
        self._lock = threading.Lock()
        self._data: OrderedDict[str, CacheEntry] = OrderedDict()

    def get(self, path: str, mtime_ns: int) -> str | None:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(path)
            if entry is None:
                return None
            if (now - entry.timestamp) > self._ttl_sec or entry.mtime_ns != mtime_ns:
                del self._data[path]
                return None
            self._data.move_to_end(path)
            return entry.label

    def set(self, path: str, label: str, mtime_ns: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[path] = CacheEntry(label=label, timestamp=now, mtime_ns=mtime_ns)
            self._data.move_to_end(path)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def invalidate(self, path: str) -> None:
        with self._lock:
            self._data.pop(path, None)

    def invalidate_prefix(self, prefix: str) -> None:
        norm = os.path.normpath(prefix)
        with self._lock:
            keys = [
                k for k in self._data
                if k == norm or k.startswith(norm + "/")
            ]
            for k in keys:
                del self._data[k]


class FolderSizeExtension(
    GObject.GObject,
    Nautilus.ColumnProvider,
    Nautilus.InfoProvider,
    Nautilus.MenuProvider,
):
    """Nautilus extension adding a real disk-usage column for folders and files."""

    def __init__(self) -> None:
        super().__init__()
        self._cache = _SizeCache()
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_WORKERS,
            thread_name_prefix="nautilus-folder-size",
        )
        self._pending_lock = threading.Lock()
        self._pending: dict[Any, _CancelToken] = {}
        self._manual_refresh_paths: set[str] = set()

    # -- ColumnProvider -----------------------------------------------------

    def get_columns(self) -> list[Nautilus.Column]:
        return [
            Nautilus.Column(
                name=COLUMN_NAME,
                attribute=COLUMN_ATTRIBUTE,
                label=COLUMN_LABEL,
                description=COLUMN_DESCRIPTION,
            )
        ]

    # -- InfoProvider -------------------------------------------------------

    def update_file_info_full(
        self,
        provider: Nautilus.InfoProvider,
        handle: Any,
        closure: Any,
        file_info: Nautilus.FileInfo,
    ) -> Nautilus.OperationResult:
        if file_info.get_uri_scheme() != "file":
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return Nautilus.OperationResult.COMPLETE

        location = file_info.get_location()
        path = location.get_path() if location is not None else None
        if not path:
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return Nautilus.OperationResult.COMPLETE

        if not file_info.is_directory():
            size_bytes = get_file_disk_size(path)
            label = format_size(size_bytes) if size_bytes is not None else "—"
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, label)
            return Nautilus.OperationResult.COMPLETE

        if is_skipped_path(path):
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return Nautilus.OperationResult.COMPLETE

        try:
            mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return Nautilus.OperationResult.COMPLETE

        cached = self._cache.get(path, mtime_ns)
        if cached is not None:
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, cached)
            return Nautilus.OperationResult.COMPLETE

        token = _CancelToken()
        with self._pending_lock:
            self._pending[handle] = token
            is_manual = path in self._manual_refresh_paths
            self._manual_refresh_paths.discard(path)

        timeout_sec = MANUAL_TIMEOUT_SEC if is_manual else DEFAULT_TIMEOUT_SEC
        file_info.add_string_attribute(COLUMN_ATTRIBUTE, "…")

        self._executor.submit(
            self._worker,
            provider,
            handle,
            closure,
            file_info,
            path,
            mtime_ns,
            timeout_sec,
            token,
        )
        return Nautilus.OperationResult.IN_PROGRESS

    def cancel_update(self, provider: Nautilus.InfoProvider, handle: Any) -> None:
        with self._pending_lock:
            token = self._pending.pop(handle, None)
        if token is not None:
            token.cancel()

    def _worker(
        self,
        provider: Nautilus.InfoProvider,
        handle: Any,
        closure: Any,
        file_info: Nautilus.FileInfo,
        path: str,
        mtime_ns: int,
        timeout_sec: float,
        token: _CancelToken,
    ) -> None:
        label = compute_folder_size_label(path, timeout_sec=timeout_sec, cancel_token=token)
        if label is None or token.is_cancelled():
            return

        self._cache.set(path, label, mtime_ns)
        GLib.idle_add(self._finish_on_main_thread, provider, handle, closure, file_info, label, token)

    def _finish_on_main_thread(
        self,
        provider: Nautilus.InfoProvider,
        handle: Any,
        closure: Any,
        file_info: Nautilus.FileInfo,
        label: str,
        token: _CancelToken,
    ) -> bool:
        with self._pending_lock:
            active_token = self._pending.pop(handle, None)

        if active_token is None or token.is_cancelled():
            return False

        file_info.add_string_attribute(COLUMN_ATTRIBUTE, label)
        Nautilus.info_provider_update_complete_invoke(
            closure,
            provider,
            handle,
            Nautilus.OperationResult.COMPLETE,
        )
        return False

    # -- MenuProvider -------------------------------------------------------

    def get_file_items(self, files: list[Nautilus.FileInfo]) -> list[Nautilus.MenuItem]:
        local_dirs = [
            f for f in files
            if f.is_directory() and f.get_uri_scheme() == "file"
        ]
        if not local_dirs:
            return []

        label = "Ricalcola dimensione" if len(local_dirs) == 1 else "Ricalcola dimensioni"
        item = Nautilus.MenuItem(
            name="FolderSize::RefreshSelection",
            label=label,
            tip="Ricalcola la dimensione su disco delle cartelle selezionate",
        )
        item.connect("activate", self._on_refresh_files, local_dirs)
        return [item]

    def get_background_items(self, current_folder: Nautilus.FileInfo) -> list[Nautilus.MenuItem]:
        if current_folder is None or current_folder.get_uri_scheme() != "file":
            return []

        item = Nautilus.MenuItem(
            name="FolderSize::RefreshFolder",
            label="Ricalcola dimensioni cartelle",
            tip="Invalida la cache delle dimensioni per questa cartella",
        )
        item.connect("activate", self._on_refresh_background, current_folder)
        return [item]

    def _on_refresh_files(
        self,
        _menu_item: Nautilus.MenuItem,
        files: list[Nautilus.FileInfo],
    ) -> None:
        for file_info in files:
            location = file_info.get_location()
            path = location.get_path() if location is not None else None
            if path:
                self._cache.invalidate(path)
                with self._pending_lock:
                    self._manual_refresh_paths.add(path)
            file_info.invalidate_extension_info()

    def _on_refresh_background(
        self,
        _menu_item: Nautilus.MenuItem,
        current_folder: Nautilus.FileInfo,
    ) -> None:
        location = current_folder.get_location()
        path = location.get_path() if location is not None else None
        if path:
            self._cache.invalidate_prefix(path)
        current_folder.invalidate_extension_info()
