"""Nautilus extension: display real disk usage (folder size) in a custom column.

Compatible with GNOME Files (Nautilus) 4.0 / 4.1 via nautilus-python.
Uses ``du -s -x -B1`` asynchronously in a bounded thread pool and notifies
Nautilus via ``file_info.invalidate_extension_info()`` (avoiding the
``OperationHandle`` / ``update_file_info_full`` bug in nautilus-python 4.2 +
Nautilus 51).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import itertools
import logging
import os
import queue
import subprocess
import threading
import time
from typing import Any, Callable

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
TIMEOUT_CACHE_TTL_SEC = 10.0
CACHE_MAX_ENTRIES = 2000
DEFAULT_TIMEOUT_SEC = 60.0
MANUAL_TIMEOUT_SEC = 180.0
MAX_WORKERS = min(4, os.cpu_count() or 2)
TIMEOUT_LABEL = "… (timeout)"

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
    expires_at: float
    mtime_ns: int


def get_task_priority(path: str, is_manual: bool = False) -> int:
    """Return scheduling priority (lower runs first): manual < visible < hidden."""
    if is_manual:
        return 0
    name = os.path.basename(os.path.normpath(path))
    if name.startswith("."):
        return 2
    return 1


class _PriorityWorkerPool:
    """Bounded daemon thread pool executing tasks in priority order."""

    def __init__(self, max_workers: int, thread_name_prefix: str = "worker") -> None:
        self._queue: queue.PriorityQueue[tuple[int, int, Callable[..., Any], tuple[Any, ...]]] = (
            queue.PriorityQueue()
        )
        self._counter = itertools.count()
        self._threads: list[threading.Thread] = []
        for idx in range(max(1, max_workers)):
            thread = threading.Thread(
                target=self._run,
                name=f"{thread_name_prefix}-{idx}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    def submit(self, priority: int, fn: Callable[..., Any], *args: Any) -> None:
        self._queue.put((priority, next(self._counter), fn, args))

    def _run(self) -> None:
        while True:
            _priority, _seq, fn, args = self._queue.get()
            try:
                fn(*args)
            except Exception:
                LOG.exception("Unhandled error in folder size worker")
            finally:
                self._queue.task_done()


def compute_folder_size_label(
    path: str,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> str:
    """Run ``du -s -x -B1`` recursively on ``path`` and return a formatted label."""
    # Trailing slash dereferences a root symlink-to-dir without following nested symlinks.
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

    try:
        stdout, _ = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return TIMEOUT_LABEL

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
            if now > entry.expires_at or entry.mtime_ns != mtime_ns:
                del self._data[path]
                return None
            self._data.move_to_end(path)
            return entry.label

    def set(
        self,
        path: str,
        label: str,
        mtime_ns: int,
        ttl_sec: float | None = None,
    ) -> None:
        ttl = self._ttl_sec if ttl_sec is None else ttl_sec
        expires_at = time.monotonic() + ttl
        with self._lock:
            self._data[path] = CacheEntry(label=label, expires_at=expires_at, mtime_ns=mtime_ns)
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
        self._executor = _PriorityWorkerPool(
            max_workers=MAX_WORKERS,
            thread_name_prefix="nautilus-folder-size",
        )
        self._lock = threading.Lock()
        self._in_flight: dict[str, list[Nautilus.FileInfo]] = {}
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

    def update_file_info(self, file_info: Nautilus.FileInfo) -> None:
        if file_info.get_uri_scheme() != "file":
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return

        location = file_info.get_location()
        path = location.get_path() if location is not None else None
        if not path:
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return

        if not file_info.is_directory():
            size_bytes = get_file_disk_size(path)
            label = format_size(size_bytes) if size_bytes is not None else "—"
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, label)
            return

        if is_skipped_path(path):
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return

        try:
            mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, "—")
            return

        cached = self._cache.get(path, mtime_ns)
        if cached is not None:
            file_info.add_string_attribute(COLUMN_ATTRIBUTE, cached)
            return

        file_info.add_string_attribute(COLUMN_ATTRIBUTE, "…")

        with self._lock:
            waiters = self._in_flight.get(path)
            if waiters is not None:
                waiters.append(file_info)
                return
            self._in_flight[path] = [file_info]
            is_manual = path in self._manual_refresh_paths
            self._manual_refresh_paths.discard(path)

        timeout_sec = MANUAL_TIMEOUT_SEC if is_manual else DEFAULT_TIMEOUT_SEC
        priority = get_task_priority(path, is_manual=is_manual)
        self._executor.submit(priority, self._worker, path, mtime_ns, timeout_sec)

    def _worker(self, path: str, mtime_ns: int, timeout_sec: float) -> None:
        label = compute_folder_size_label(path, timeout_sec=timeout_sec)
        ttl_sec = TIMEOUT_CACHE_TTL_SEC if label == TIMEOUT_LABEL else CACHE_TTL_SEC
        self._cache.set(path, label, mtime_ns, ttl_sec=ttl_sec)

        with self._lock:
            waiters = self._in_flight.pop(path, [])

        if waiters:
            GLib.idle_add(self._notify_on_main_thread, waiters)

    def _notify_on_main_thread(self, waiters: list[Nautilus.FileInfo]) -> bool:
        for file_info in waiters:
            file_info.invalidate_extension_info()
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
                with self._lock:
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
