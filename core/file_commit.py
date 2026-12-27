"""将同目录暂存照片提交到尚不存在的位置，绝不覆盖已有文件。"""
from __future__ import annotations

import ctypes
import errno
import os
import sys
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _rename_exclusive():
    fn = ctypes.CDLL(None, use_errno=True).renamex_np
    fn.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    return fn


def commit_new_file(staged: Path, target: Path) -> None:
    """调用方始终在 finally 清理可能仍在的暂存文件。"""
    if os.name == "nt":
        os.rename(staged, target)
        return
    if sys.platform == "darwin":
        # macOS 的普通 rename 会覆盖目标。RENAME_EXCL 也能用于不支持硬链接的卷。
        if _rename_exclusive()(os.fsencode(staged), os.fsencode(target), 0x00000004) == 0:
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOTSUP, errno.EINVAL, errno.ENOSYS):
            raise OSError(error, os.strerror(error), target)
    # 不支持排他重命名时，仍然只尝试不会覆盖的原子操作。
    os.link(staged, target)
