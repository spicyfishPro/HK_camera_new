"""指定位置重拍。所有文件先编码到同目录，原图保留到整组准备完毕。"""
from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

log = logging.getLogger(__name__)


def _version(path):
    if path.is_symlink():
        raise ValueError("重拍目标不能是符号链接")
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        raise ValueError("重拍目标不是普通文件")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True)
class Original:
    path: Path
    primary: tuple
    raw: tuple | None

    @classmethod
    def inspect(cls, path: Path):
        primary = _version(path)
        if primary is None:
            raise ValueError("原图不存在，请重置后重新核对缺失位置")
        return cls(path, primary, _version(path.with_stem(path.stem + "_raw")))

    def check(self, path: Path, raw_path: Path | None):
        if path != self.path or self != Original.inspect(path):
            raise ValueError("确认后原图已变化，请重置并重新选择重拍位置")
        if self.raw is not None and raw_path is None:
            raise ValueError("此位置有未校正副本，请启用平场校正和保存原图后再重拍")
        if raw_path and raw_path != path.with_stem(path.stem + "_raw"):
            raise ValueError("原图副本路径不一致，已取消重拍")


def replace_selected(original, images, saver):
    """失败时恢复先前的照片。单张使用原子替换，双图在普通 I/O 异常时回滚。

    主图最后提交。主图与未校正副本不能跨文件原子提交，断电时可凭同目录
    .previous 文件恢复副本。备份优先用硬链接，exFAT 等文件系统回退到复制。
    """
    main = images[0][0]
    raw = images[1][0] if len(images) == 2 else None
    original.check(main, raw)
    token = uuid4().hex
    staged, results = {}, []
    backup = None
    try:
        for index, (path, image, metadata) in enumerate(images):
            temp = path.with_name(f".{token}.{index}.new{path.suffix}")
            staged[path] = temp
            result = saver(image, temp, metadata, overwrite=False)
            if not result.metadata_embedded:
                raise OSError("新照片元数据写入失败，原照片保留")
            results.append(result)
        original.check(main, raw)
        if raw:
            if original.raw is not None:
                backup = raw.with_name(f".{raw.name}.{token}.previous")
                try:
                    os.link(raw, backup)
                except OSError:
                    shutil.copy2(raw, backup)
                os.replace(staged[raw], raw)
            elif os.name == "nt":
                os.rename(staged[raw], raw)
            else:
                os.link(staged[raw], raw)
        try:
            os.replace(staged[main], main)
        except BaseException:
            if raw:
                if backup is not None:
                    restore, backup = backup, None  # 恢复失败也绝不能删除最后的备份
                    os.replace(restore, raw)
                else:
                    raw.unlink(missing_ok=True)
            raise
        return results
    finally:
        for temp in (*staged.values(), backup):
            if temp:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    log.warning("重拍暂存文件未清理 %s", temp)
