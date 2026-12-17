"""Unit tests for nautilus_folder_size."""

from __future__ import annotations

import os
import tempfile
import time
import unittest

import nautilus_folder_size as nfs


class TestFormatting(unittest.TestCase):
    def test_si_units(self) -> None:
        self.assertEqual(nfs.format_size(-1), "—")
        self.assertEqual(nfs.format_size(0), "0 B")
        self.assertEqual(nfs.format_size(999), "999 B")
        self.assertEqual(nfs.format_size(1000), "1.00 KB")
        self.assertEqual(nfs.format_size(12_340), "12.3 KB")
        self.assertEqual(nfs.format_size(456_000), "456 KB")
        self.assertEqual(nfs.format_size(1_500_000), "1.50 MB")
        self.assertEqual(nfs.format_size(25_600_000), "25.6 MB")
        self.assertEqual(nfs.format_size(3_420_000_000), "3.42 GB")
        self.assertEqual(nfs.format_size(1_200_000_000_000), "1.20 TB")


class TestPathFilters(unittest.TestCase):
    def test_virtual_mounts_skipped(self) -> None:
        self.assertTrue(nfs.is_skipped_path("/proc"))
        self.assertTrue(nfs.is_skipped_path("/proc/123"))
        self.assertTrue(nfs.is_skipped_path("/sys/class"))
        self.assertTrue(nfs.is_skipped_path("/dev"))
        self.assertTrue(nfs.is_skipped_path("/run/user/1000"))

    def test_normal_paths_allowed(self) -> None:
        self.assertFalse(nfs.is_skipped_path("/home/enricob"))
        self.assertFalse(nfs.is_skipped_path("/tmp/proc_backup"))


class TestDiskCalculation(unittest.TestCase):
    def test_nested_folder_and_file_disk_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deep_dir = os.path.join(tmp, "a", "b", "c", "d", "e", "f")
            os.makedirs(deep_dir)
            fpath = os.path.join(deep_dir, "sample.bin")
            with open(fpath, "wb") as fh:
                fh.write(b"A" * 64_000)

            file_size = nfs.get_file_disk_size(fpath)
            self.assertIsNotNone(file_size)
            assert file_size is not None
            self.assertGreaterEqual(file_size, 64_000)

            label = nfs.compute_folder_size_label(tmp, timeout_sec=5.0)
            self.assertIn("KB", label)


class TestCache(unittest.TestCase):
    def test_cache_hit_and_invalidation(self) -> None:
        cache = nfs._SizeCache(max_entries=2, ttl_sec=60.0)
        cache.set("/a", "10 KB", 100)
        self.assertEqual(cache.get("/a", 100), "10 KB")
        self.assertIsNone(cache.get("/a", 101))  # mtime changed

        cache.set("/a", "10 KB", 100)
        cache.set("/a/sub", "5 KB", 100)
        cache.invalidate_prefix("/a")
        self.assertIsNone(cache.get("/a", 100))
        self.assertIsNone(cache.get("/a/sub", 100))

    def test_custom_short_ttl_for_timeout(self) -> None:
        cache = nfs._SizeCache(max_entries=10, ttl_sec=60.0)
        cache.set("/slow", nfs.TIMEOUT_LABEL, 100, ttl_sec=0.05)
        self.assertEqual(cache.get("/slow", 100), nfs.TIMEOUT_LABEL)
        time.sleep(0.08)
        self.assertIsNone(cache.get("/slow", 100))


class TestPriority(unittest.TestCase):
    def test_priority_ordering(self) -> None:
        manual = nfs.get_task_priority("/home/user/.cache", is_manual=True)
        visible = nfs.get_task_priority("/home/user/Progetti", is_manual=False)
        hidden = nfs.get_task_priority("/home/user/.local", is_manual=False)
        self.assertLess(manual, visible)
        self.assertLess(visible, hidden)


class TestExtensionInstantiation(unittest.TestCase):
    def test_columns_exposed(self) -> None:
        ext = nfs.FolderSizeExtension()
        cols = ext.get_columns()
        self.assertEqual(len(cols), 1)
        self.assertEqual(cols[0].get_property("attribute"), nfs.COLUMN_ATTRIBUTE)
        self.assertEqual(cols[0].get_property("label"), nfs.COLUMN_LABEL)

    def test_async_gio_subprocess_populates_cache(self) -> None:
        from gi.repository import GLib

        ext = nfs.FolderSizeExtension()
        loop = GLib.MainLoop()
        invalidated: list[bool] = []

        class _FakeFileInfo:
            def invalidate_extension_info(self) -> None:
                invalidated.append(True)
                loop.quit()

        with tempfile.TemporaryDirectory() as tmp:
            fpath = os.path.join(tmp, "data.bin")
            with open(fpath, "wb") as fh:
                fh.write(b"X" * 32_000)
            mtime_ns = os.stat(tmp).st_mtime_ns
            ext._in_flight[tmp] = [_FakeFileInfo()]  # type: ignore[list-item]
            ext._launch_du(tmp, mtime_ns, timeout_sec=5.0)
            GLib.timeout_add(5000, loop.quit)
            loop.run()

            self.assertEqual(invalidated, [True])
            cached = ext._cache.get(tmp, mtime_ns)
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertIn("KB", cached)


if __name__ == "__main__":
    unittest.main()
