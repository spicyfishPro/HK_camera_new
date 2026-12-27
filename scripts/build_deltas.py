"""用已签名的旧版和待发行的完整 ZIP 生成增量。无需访问私钥或安装目录。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.update_delta import DATA, LITERAL, PLAN, delta_name, inspect_delta
from core.update_package import (
    BLOCK, MANIFEST, MAX_DOWNLOAD, UpdateError, asset_name, file_hash, inspect_zip,
    is_link, verify_package, version_key,
)

# 以 11 位字节模式作分界，插入、删除一段后仍可重新对齐。只在打包时分块。
# 1 KiB 下限限制指令数量，64 KiB 上限避免稀疏数据中出现特别长的块。
_ANCHOR = re.compile(rb"\x19[\x40-\x5f]")
_MAX_DIFF = 64 * 1024**2


def _blocks(data: bytes):
    start = 0
    while start < len(data):
        stop = min(start + 65536, len(data))
        match = _ANCHOR.search(data, start + 1024, stop)
        if match:
            stop = match.end()
        yield start, data[start:stop]
        start = stop


def _diff(before: bytes, after: bytes, data) -> list[list[int]]:
    offsets = {block: start for start, block in _blocks(before)}
    parts = []
    for _, block in _blocks(after):
        offset = offsets.get(block, LITERAL)
        if offset == LITERAL:
            data.write(block)
        if parts and ((offset == parts[-1][0] == LITERAL)
                      or (parts[-1][0] >= 0 and parts[-1][0] + parts[-1][1] == offset)):
            parts[-1][1] += len(block)
        else:
            parts.append([offset, len(block)])
    return parts


def _changes(old, new, previous, files, data):
    changes = {}
    for name in sorted(files):
        if files[name] == previous.get(name):
            continue
        size = new.getinfo(name).file_size
        if (name in previous and 4096 <= size <= _MAX_DIFF
                and old.getinfo(name).file_size <= _MAX_DIFF):
            changes[name] = _diff(old.read(name), new.read(name), data)
        else:
            changes[name] = [[LITERAL, size]] if size else []
            with new.open(name) as stream:
                while block := stream.read(BLOCK):
                    data.write(block)
    return changes


def archive_version(archive: Path) -> str:
    # 基准包验签前不读取 ZIP 结构，内部版本由 inspect_zip 复核。
    match = re.fullmatch(r"RGB_Capture-v([0-9.]+)-windows-x86_64\.zip", archive.name)
    if (not match or archive.name != asset_name(match[1]) or is_link(archive)
            or not 0 < archive.stat().st_size <= MAX_DOWNLOAD):
        raise UpdateError("发行文件名或大小无效")
    return match[1]


def build_delta(baseline: Path, archive: Path) -> Path | None:
    source, target = archive_version(baseline), archive_version(archive)
    out = archive.parent / delta_name(source, target)
    verify_package(baseline, source, file_hash(baseline), Path(str(baseline) + ".sig").read_bytes())
    digest = file_hash(archive)
    with (zipfile.ZipFile(baseline) as old, zipfile.ZipFile(archive) as new,
          tempfile.TemporaryDirectory(dir=archive.parent) as temp):
        previous = inspect_zip(old, source)
        files = inspect_zip(new, target)
        plan = {"format": "RGB-Capture-delta-v1", "source": source, "target": target,
                "archive_sha256": digest,
                "base_manifest_sha256": hashlib.sha256(old.read(MANIFEST)).hexdigest()}
        patch = Path(temp) / out.name
        # 固定成员时间戳，使相同输入在同一打包环境中产生相同的补丁。
        def member(name):
            item = zipfile.ZipInfo(name)
            item.compress_type = zipfile.ZIP_DEFLATED
            item.create_system = 0
            return item

        with zipfile.ZipFile(patch, "x") as bundle:
            with bundle.open(member(DATA), "w") as data:
                plan["changes"] = _changes(old, new, previous, files, data)
            bundle.writestr(member(PLAN), json.dumps(plan, sort_keys=True, separators=(",", ":")))
            bundle.writestr(member(MANIFEST), new.read(MANIFEST))
        if patch.stat().st_size + 64 >= min(archive.stat().st_size, MAX_DOWNLOAD):
            print(f"跳过 {source} → {target}，增量不比完整包小")
            return None
        with zipfile.ZipFile(patch) as bundle:
            inspect_delta(bundle, target, digest)
        if out.exists() or Path(str(out) + ".sig").exists():
            raise FileExistsError(out)
        patch.rename(out)
    print(f"{out.name}  {out.stat().st_size:,} / {archive.stat().st_size:,} 字节")
    return out


def recent_bases(archive: Path, directory: Path):
    """CI 从固定的公开仓库取最近三个已签名基准，支持跳版。只保留一个临时基准包。"""
    from core.updates import API, _open, _parse_release, _read

    target = version_key(archive_version(archive))
    releases = json.loads(_read(API.removesuffix("/latest") + "?per_page=20", 4 * 1024**2))
    candidates = {}
    for item in releases:
        try:
            release = _parse_release(item)
        except UpdateError:
            continue
        key = version_key(release.version)
        if version_key("3.0") <= key < target:
            candidates[key] = release
    if not candidates:
        raise UpdateError("没有找到可制作增量的正式基准版，可用 --base 指定已签名的本地 ZIP")
    for key in sorted(candidates, reverse=True)[:3]:
        release = candidates[key]
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            path = Path(temp) / release.name
            Path(str(path) + ".sig").write_bytes(_read(release.url + ".sig", 64))
            with _open(release.url, timeout=60) as src, path.open("xb") as dst:
                while block := src.read(BLOCK):
                    if dst.tell() + len(block) > release.size:
                        raise UpdateError("基准下载超过预期大小")
                    dst.write(block)
            if (path.stat().st_size != release.size
                    or (release.digest and file_hash(path) != release.digest)):
                raise UpdateError("基准下载校验失败")
            yield path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base", action="append", type=Path, help="带有同名 .sig 的旧版 ZIP，可重复")
    group.add_argument("--recent", action="store_true", help="从 GitHub 取最近三个基准版")
    args = parser.parse_args()
    sources = recent_bases(args.archive, args.archive.parent) if args.recent else args.base
    for path in sources:
        build_delta(path, args.archive)


if __name__ == "__main__":
    main()
