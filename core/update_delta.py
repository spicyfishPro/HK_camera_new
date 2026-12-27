"""验证并还原增量包。旧文件只读，所有输出都在新的安装暂存目录。"""
from __future__ import annotations

import hashlib
import re
import shutil
import stat
import zipfile
import zlib
from contextlib import ExitStack
from pathlib import Path

from .update_package import (
    BLOCK, INFO, MANIFEST, MAX_CONTENT, MAX_DOWNLOAD, MAX_MANIFEST, Installation, InsufficientSpace,
    UpdateError, asset_name, build_version, is_link, read_json, read_manifest,
    signed_message, verify_release_message, verify_signature, version_key,
)

PLAN = "delta.json"
DATA = "data.bin"
LITERAL = -1
MAX_PARTS = 100_000
DELTA = "release.delta"
DELTA_SIG = DELTA + ".sig"


def delta_name(source: str, target: str) -> str:
    if version_key(source) >= version_key(target):
        raise UpdateError("增量更新只能升级至更高版本")
    return f"{asset_name(target)[:-4]}.from-v{source}.delta"


def delta_message(source: str, target: str, full_digest: str, delta_digest: str) -> bytes:
    """签名同时绑定基准版、目标版、平台、完整 ZIP 和增量文件。"""
    name = delta_name(source, target)
    if not re.fullmatch("[0-9a-f]{64}", delta_digest):
        raise UpdateError("增量包校验值格式错误")
    return (b"RGB Capture delta v1\n" + signed_message(target, full_digest)
            + f"{delta_digest}  {name}\n".encode("ascii"))


def inspect_delta(bundle: zipfile.ZipFile, target: str, full_digest: str):
    """只接受三个普通成员。data.bin 按目标路径排序连续存放新增字节。"""
    members = bundle.infolist()
    if len(members) != 3 or set(bundle.namelist()) != {PLAN, MANIFEST, DATA}:
        raise UpdateError("增量包内容不完整或包含额外文件")
    for entry in members:
        if (entry.filename != entry.orig_filename or entry.flag_bits & 1
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or entry.external_attr & 0x400
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or entry.file_size > (MAX_CONTENT if entry.filename == DATA else MAX_MANIFEST)):
            raise UpdateError("增量包包含无效或过大的内容")
    manifest = bundle.read(MANIFEST)
    files = read_manifest(manifest)
    plan = read_json(bundle.read(PLAN))
    if (not isinstance(plan, dict) or plan.get("format") != "RGB-Capture-delta-v1"
            or plan.get("target") != target or plan.get("archive_sha256") != full_digest
            or not isinstance(plan.get("base_manifest_sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", plan["base_manifest_sha256"])
            or not isinstance(plan.get("changes"), dict)
            or not plan["changes"].keys() <= files.keys()):
        raise UpdateError("增量包与正式版不匹配")
    delta_name(plan.get("source"), target)
    literal = count = size = 0
    for name, parts in plan["changes"].items():
        if not isinstance(parts, list):
            raise UpdateError("增量文件说明无效")
        file_size = 0
        for part in parts:
            # [旧文件偏移量, 长度] 只允许引用同名文件。-1 表示读取下一段新数据。
            if (not isinstance(part, list) or len(part) != 2
                    or any(type(n) is not int for n in part)
                    or not LITERAL <= part[0] <= MAX_CONTENT or not 0 < part[1] <= MAX_CONTENT):
                raise UpdateError("增量文件分段无效")
            if part[0] == LITERAL:
                literal += part[1]
            file_size += part[1]
            count += 1
        size += file_size
        if name == INFO and file_size > 8192:
            raise UpdateError("增量版本信息过大")
    if count > MAX_PARTS or size > MAX_CONTENT or literal != bundle.getinfo(DATA).file_size:
        raise UpdateError("增量内容长度异常")
    return plan, manifest, files, size


def _restore(bundle, root, base, version, digest, extract, checkpoint):
    plan, manifest, files, size = inspect_delta(bundle, version, digest)
    changes = plan["changes"]
    if (plan["source"] != base.version or plan["base_manifest_sha256"] != base.manifest_digest
            or changes.keys() != {k for k, v in files.items() if base.files.get(k) != v}
            or INFO not in changes):
        raise UpdateError("增量包与本机程序清单不匹配")
    # 旧版独有的条目不进入新版目录。清单以外的文件绝不作为复制来源。
    size += len(manifest) + sum((root / name).stat().st_size for name in files.keys() - changes.keys())
    if size > MAX_CONTENT:
        raise UpdateError("还原后的程序过大")
    if shutil.disk_usage(root).free < size + 64 * 1024**2:
        raise InsufficientSpace("磁盘剩余空间不足，请清理后重试")
    if extract is not None:
        extract.mkdir(mode=0o700)
    with bundle.open(DATA) as data:
        for name in sorted(files):
            checkpoint()
            if name not in changes and extract is None:
                # 下载端已在 check_installed 中逐文件校验。安装端复制时再计算摘要。
                continue
            old = root / name
            parts = changes.get(name)
            with ExitStack() as stack:
                dest = None
                if extract is not None:
                    path = extract / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    dest = stack.enter_context(path.open("xb"))
                source = None
                if parts is None or any(offset != LITERAL for offset, _ in parts):
                    if name not in base.files or is_link(old) or not old.is_file():
                        raise UpdateError("增量引用的原文件无效")
                    source = stack.enter_context(old.open("rb"))
                    if parts is None:
                        parts = [(0, old.stat().st_size)]
                h = hashlib.sha256()
                info = bytearray()
                for offset, remaining in parts:
                    stream = data if offset == LITERAL else source
                    if offset != LITERAL:
                        stream.seek(offset)
                    while remaining:
                        checkpoint()
                        block = stream.read(min(BLOCK, remaining))
                        if not block:
                            raise UpdateError("增量文件分段超出范围")
                        remaining -= len(block)
                        h.update(block)
                        if dest is not None:
                            dest.write(block)
                        if name == INFO:
                            info.extend(block)
                if h.hexdigest() != files[name]:
                    raise UpdateError("增量还原文件校验失败")
                if name == INFO and build_version(info) != version:
                    raise UpdateError("增量还原版本不符")
        if data.read(1):
            raise UpdateError("增量包含多余数据")
    if extract is not None:
        with (extract / MANIFEST).open("xb") as dest:
            dest.write(manifest)


def verify_delta(archive: Path, root: Path, base: Installation, version: str, digest: str,
                 signature: bytes, delta_signature: bytes, *, extract: Path | None = None,
                 checkpoint=lambda: None) -> None:
    """两个签名通过后才解析补丁。下载端预演，退出后的独立更新器重新验签、还原。"""
    verify_signature(version, digest, signature)
    if is_link(archive) or not 0 < archive.stat().st_size <= MAX_DOWNLOAD:
        raise UpdateError("增量文件无效或过大")
    try:
        with archive.open("rb") as source:
            actual = hashlib.file_digest(source, "sha256").hexdigest()
            verify_release_message(delta_message(base.version, version, digest, actual), delta_signature)
            source.seek(0)
            with zipfile.ZipFile(source) as bundle:
                _restore(bundle, root, base, version, digest, extract, checkpoint)
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        raise UpdateError("增量文件已损坏") from exc
