"""Nautilus extension: display real disk usage (folder size) in a custom column.

Compatible with GNOME Files (Nautilus) 4.0 / 4.1 via nautilus-python.
Uses ``du -s -x -B1`` asynchronously via ``Gio.Subprocess`` on the GLib main
loop (avoiding Python background threads that starve on the GIL while Nautilus
idles in GTK/GLib, and avoiding the ``OperationHandle`` / ``update_file_info_full``
bug in nautilus-python 4.2 + Nautilus 51).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import heapq
import itertools
import logging
import os
import subprocess
import time

import gi

gi.require_version("GLib", "2.0")
gi.require_version("GObject", "2.0")
gi.require_version("Gio", "2.0")

for _nautilus_ver in ("4.1", "4.0"):
    try:
        gi.require_version("Nautilus", _nautilus_ver)
        break
    except ValueError:
        continue

from gi.repository import Gio, GLib, GObject, Nautilus  # noqa: E402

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


def get_task_priority(path: str, is_manual: bool = False) -> int:
    """Return scheduling priority (lower runs first): manual < visible < hidden."""
    if is_manual:
        return 0
    name = os.path.basename(os.path.normpath(path))
    if name.startswith("."):
        return 2
    return 1


def build_du_command(path: str) -> list[str]:
    """Build the ``du`` command for ``path``."""
    # Trailing slash dereferences a root symlink-to-dir without following nested symlinks.
    target = os.path.join(path, "")
    return ["du", "-s", "-x", "-B1", "--", target]


def parse_du_output(stdout: bytes, returncode: int) -> str:
    """Parse ``du -s -x -B1`` output into a formatted size label."""
    if not stdout:
        return "—"

    first_field = stdout.split(b"\t", 1)[0].strip()
    try:
        size_bytes = int(first_field)
    except ValueError:
        return "—"

    formatted = format_size(size_bytes)
    if returncode != 0:
        return f"~{formatted}"
    return formatted


def compute_folder_size_label(
    path: str,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> str:
    """Run ``du -s -x -B1`` synchronously on ``path`` and return a formatted label."""
    cmd = build_du_command(path)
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

    return parse_du_output(stdout, proc.returncode)


@dataclass(frozen=True)
class CacheEntry:
    label: str
    expires_at: float
    mtime_ns: int


@dataclass
class _SubprocessState:
    path: str
    mtime_ns: int
    cancellable: Gio.Cancellable
    timeout_id: int = 0
    timed_out: bool = False


class _SizeCache:
    """Bounded LRU + TTL cache keyed by directory path."""

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES, ttl_sec: float = CACHE_TTL_SEC) -> None:
        self._max_entries = max_entries
        self._ttl_sec = ttl_sec
        self._data: OrderedDict[str, CacheEntry] = OrderedDict()

    def get(self, path: str, mtime_ns: int) -> str | None:
        now = time.monotonic()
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
        self._data[path] = CacheEntry(label=label, expires_at=expires_at, mtime_ns=mtime_ns)
        self._data.move_to_end(path)
        while len(self._data) > self._max_entries:
            self._data.popitem(last=False)

    def invalidate(self, path: str) -> None:
        self._data.pop(path, None)

    def invalidate_prefix(self, prefix: str) -> None:
        norm = os.path.normpath(prefix)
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
        self._in_flight: dict[str, list[Nautilus.FileInfo]] = {}
        self._manual_refresh_paths: set[str] = set()
        self._pending: list[tuple[int, int, str, int, float]] = []
        self._seq = itertools.count()
        self._active_count = 0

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

        waiters = self._in_flight.get(path)
        if waiters is not None:
            waiters.append(file_info)
            return

        self._in_flight[path] = [file_info]
        is_manual = path in self._manual_refresh_paths
        self._manual_refresh_paths.discard(path)

        timeout_sec = MANUAL_TIMEOUT_SEC if is_manual else DEFAULT_TIMEOUT_SEC
        priority = get_task_priority(path, is_manual=is_manual)
        heapq.heappush(self._pending, (priority, next(self._seq), path, mtime_ns, timeout_sec))
        self._start_next()

    def _start_next(self) -> None:
        while self._active_count < MAX_WORKERS and self._pending:
            _priority, _seq, path, mtime_ns, timeout_sec = heapq.heappop(self._pending)
            self._launch_du(path, mtime_ns, timeout_sec)

    def _launch_du(self, path: str, mtime_ns: int, timeout_sec: float) -> None:
        cmd = build_du_command(path)
        flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE
        try:
            proc = Gio.Subprocess.new(cmd, flags)
        except GLib.Error as exc:
            LOG.debug("Failed to launch du for %s: %s", path, exc)
            self._complete_path(path, mtime_ns, "—")
            return

        self._active_count += 1
        cancellable = Gio.Cancellable()
        state = _SubprocessState(path=path, mtime_ns=mtime_ns, cancellable=cancellable)

        def _on_timeout() -> bool:
            state.timed_out = True
            state.timeout_id = 0
            state.cancellable.cancel()
            proc.force_exit()
            return False

        timeout_ms = max(1, int(timeout_sec * 1000))
        state.timeout_id = GLib.timeout_add(timeout_ms, _on_timeout)
        proc.communicate_async(None, cancellable, self._on_du_finished, state)

    def _on_du_finished(
        self,
        proc: Gio.Subprocess,
        result: Gio.AsyncResult,
        state: _SubprocessState,
    ) -> None:
        if state.timeout_id:
            GLib.source_remove(state.timeout_id)
            state.timeout_id = 0

        try:
            _ok, stdout_bytes, _stderr_bytes = proc.communicate_finish(result)
            if state.timed_out:
                label = TIMEOUT_LABEL
            else:
                stdout = stdout_bytes.get_data() if stdout_bytes is not None else b""
                returncode = proc.get_exit_status() if proc.get_if_exited() else -1
                label = parse_du_output(stdout or b"", returncode)
        except GLib.Error as exc:
            if state.timed_out or exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                label = TIMEOUT_LABEL
            else:
                LOG.debug("du communication failed for %s: %s", state.path, exc)
                label = "—"
        finally:
            self._active_count = max(0, self._active_count - 1)

        self._complete_path(state.path, state.mtime_ns, label)
        self._start_next()

    def _complete_path(self, path: str, mtime_ns: int, label: str) -> None:
        ttl_sec = TIMEOUT_CACHE_TTL_SEC if label == TIMEOUT_LABEL else CACHE_TTL_SEC
        self._cache.set(path, label, mtime_ns, ttl_sec=ttl_sec)
        waiters = self._in_flight.pop(path, [])
        for file_info in waiters:
            file_info.invalidate_extension_info()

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
