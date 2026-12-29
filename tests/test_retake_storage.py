"""在真实临时目录中验证重拍写入、失败回滚和版本核验。"""
from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np

from core.acquisition_metadata import save_bgr_atomic
from core.retake_storage import Original, RetakeRolledBack, replace_selected
from test_acquisition_metadata import sample_metadata


class RetakeFiles(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.main = self.folder / "示例_行1_Rep3_side.png"
        self.raw = self.main.with_stem(self.main.stem + "_raw")
        self.main.write_bytes(b"original")
        self.raw.write_bytes(b"original raw")
        self.original = Original.inspect(self.main)
        self.images = [(p, np.full((120, 140, 3), i, np.uint8), replace(sample_metadata(), filename=p.name))
                       for i, p in enumerate((self.main, self.raw))]

    def check_preserved(self):
        self.assertEqual(self.main.read_bytes(), b"original")
        self.assertEqual(self.raw.read_bytes(), b"original raw")
        self.assertEqual(set(self.folder.iterdir()), {self.main, self.raw})

    def test_both_encoded_before_replacing_and_recover_after_retry(self):
        def fail_second(image, path, meta, **kwargs):
            if meta.filename == self.raw.name:
                raise OSError("disk full")
            return save_bgr_atomic(image, path, meta, **kwargs)

        with self.assertRaises(OSError):
            replace_selected(self.original, self.images, fail_second)
        self.check_preserved()
        replace_selected(self.original, self.images, save_bgr_atomic)
        self.assertNotEqual(self.main.read_bytes(), b"original")
        self.assertNotEqual(self.raw.read_bytes(), b"original raw")
        self.assertEqual(set(self.folder.iterdir()), {self.main, self.raw})

    def test_main_commit_failure_restores_raw(self):
        real = os.replace

        def block_primary(src, dest):
            if dest == self.main:
                raise OSError("access denied")
            real(src, dest)

        with patch("core.retake_storage.os.replace", side_effect=block_primary), self.assertRaises(OSError):
            replace_selected(self.original, self.images, save_bgr_atomic)
        self.check_preserved()

    def test_copy_rollback_does_not_authorize_external_changes(self):
        rename = os.replace

        def block_primary(src, dest):
            if dest == self.main:
                raise PermissionError("main busy")
            return rename(src, dest)

        with (patch("os.link", side_effect=OSError("hard links unavailable")),
              patch("os.replace", side_effect=block_primary),
              self.assertRaises(RetakeRolledBack) as failure):
            replace_selected(self.original, self.images, save_bgr_atomic)
        self.check_preserved()
        restored = failure.exception.original
        self.assertEqual(restored.primary, self.original.primary)
        restored.check(self.main, self.raw)
        self.raw.write_bytes(b"external modification")
        with self.assertRaisesRegex(ValueError, "原图已变化"):
            replace_selected(restored, self.images, save_bgr_atomic)
        self.assertEqual(self.raw.read_bytes(), b"external modification")
        self.assertEqual(self.main.read_bytes(), b"original")

    def test_no_metadata_or_omitted_raw_never_replaces(self):
        with self.assertRaisesRegex(ValueError, "副本"):
            replace_selected(self.original, self.images[:1], save_bgr_atomic)
        self.check_preserved()

        def missing_meta(*args, **kwargs):
            return replace(save_bgr_atomic(*args, **kwargs), metadata_embedded=False)

        with self.assertRaisesRegex(OSError, "元数据"):
            replace_selected(self.original, self.images, missing_meta)
        self.check_preserved()

    def test_edited_file_between_selection_and_commit_is_not_overwritten(self):
        def edit_during_encode(*args, **kwargs):
            self.main.write_bytes(b"external modification")
            return save_bgr_atomic(*args, **kwargs)

        with self.assertRaisesRegex(ValueError, "原图已变化"):
            replace_selected(self.original, self.images, edit_during_encode)
        self.assertEqual(self.main.read_bytes(), b"external modification")
        self.assertEqual(self.raw.read_bytes(), b"original raw")
        self.assertEqual(set(self.folder.iterdir()), {self.main, self.raw})
