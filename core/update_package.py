"""可安装的 RGB Capture 发行包。下载端和独立更新器执行相同的签名与内容检查。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# 独立的发行验签公钥。与设备授权、设备身份完全分开。
RELEASE_PUBLIC_KEY = bytes.fromhex("31898195806d3511286d2d82751bb8c3b6c7e56225d41a038d9584908bd46b3d")
EXE = "RGB_Capture.exe"
INTERNAL = "_internal"
HELPER = "RGB_Update.exe"
INSTALL = "INSTALL.txt"
INFO = "_internal/build_info.json"
MANIFEST = "_internal/update-manifest.json"
REQUIRED = {EXE, INSTALL, INFO, f"{INTERNAL}/{HELPER}",
            "_internal/models/brisque_model_live.yml", "_internal/LICENSE"}
MAX_DOWNLOAD = 512 * 1024**2
MAX_CONTENT = 1536 * 1024**2
MAX_FILES = 20000
MAX_MANIFEST = 8 * 1024**2
BLOCK = 1024 * 1024


class UpdateError(Exception):
    """可直接展示给用户的更新失败原因。"""


class InsufficientSpace(UpdateError):
    """空间不足时不再尝试下载更大的完整包。"""


def version_key(version: str) -> tuple[int, int, int]:
    if not isinstance(version, str) or not re.fullmatch(
            r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){1,2}", version):
        raise UpdateError("只接受正式版的数字版本号")
    parts = tuple(map(int, version.split(".")))
    return parts if len(parts) == 3 else (*parts, 0)


def asset_name(version: str) -> str:
    version_key(version)
    return f"RGB_Capture-v{version}-windows-x86_64.zip"


def signed_message(version: str, digest: str) -> bytes:
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise UpdateError("更新包校验值格式错误")
    return f"RGB Capture update v1\n{digest}  {asset_name(version)}\n".encode("ascii")


def verify_signature(version: str, digest: str, signature: bytes) -> None:
    verify_release_message(signed_message(version, digest), signature)


def verify_release_message(message: bytes, signature: bytes) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(RELEASE_PUBLIC_KEY).verify(signature, message)
    except (ValueError, InvalidSignature) as exc:
        raise UpdateError("发行签名无效，已拒绝安装") from exc


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _safe_name(name: str) -> str:
    parts = name.split("/")
    if not (name in (EXE, INSTALL) or (len(parts) > 1 and parts[0] == INTERNAL)):
        raise UpdateError("压缩包包含程序目录以外的内容")
    for part in parts:
        if (not part or part.endswith((".", " ")) or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
                or re.match(r"(?i)^(?:con|prn|aux|nul|(?:lpt|com)[0-9¹²³]) *(?:\.|$)", part)):
            raise UpdateError("更新包含不安全的 Windows 文件名")
    return name


def build_version(info: bytes) -> str:
    try:
        data = json.loads(info)
        version = data["app_version"]
        version_key(version)
        if re.fullmatch("[0-9a-f]{40}", data["git_commit"]):
            return version
    except (ValueError, KeyError, TypeError):
        pass
    raise UpdateError("找不到完整的版本和构建标识")


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise UpdateError("更新清单包含重复项")
        result[key] = value
    return result


def read_json(data: bytes):
    try:
        return json.loads(data, object_pairs_hook=_unique_keys)
    except (ValueError, TypeError, RecursionError) as exc:
        raise UpdateError("更新清单格式无效") from exc


def read_manifest(data: bytes) -> dict[str, str]:
    files = read_json(data)
    if (not isinstance(files, dict) or not REQUIRED <= files.keys()
            or len(files) >= MAX_FILES or len(data) > MAX_MANIFEST):
        raise UpdateError("程序文件清单不完整")
    seen = {MANIFEST.casefold()}
    for name, digest in files.items():
        key = _safe_name(name).casefold()
        if key in seen or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise UpdateError("程序文件清单存在重复名称或无效摘要")
        seen.add(key)
    return files


def inspect_zip(bundle: zipfile.ZipFile, version: str) -> dict[str, str]:
    names = set()
    seen = set()
    total = 0
    for member in bundle.infolist():
        name = _safe_name(member.filename)
        key = name.casefold()
        kind = stat.S_IFMT(member.external_attr >> 16)
        total += member.file_size
        if (name != member.orig_filename or key in seen or kind not in (0, stat.S_IFREG)
                or member.flag_bits & 1 or member.is_dir() or member.external_attr & 0x400
                or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or len(names) >= MAX_FILES or total > MAX_CONTENT):
            raise UpdateError("更新包存在异常、重复或过大的内容")
        seen.add(key)
        names.add(name)
    if (not REQUIRED <= names or MANIFEST not in names
            or bundle.getinfo(MANIFEST).file_size > MAX_MANIFEST
            or bundle.getinfo(INFO).file_size > 8192
            or build_version(bundle.read(INFO)) != version):
        raise UpdateError("更新包版本不符或缺少必要文件")
    files = read_manifest(bundle.read(MANIFEST))
    if files.keys() != names - {MANIFEST}:
        raise UpdateError("压缩包与程序清单不一致")
    return files


def verify_package(archive: Path, version: str, digest: str, signature: bytes,
                   *, extract: Path | None = None) -> None:
    """同一个文件句柄上复核签名、实际归档和路径。只写入全新的目录。"""
    verify_signature(version, digest, signature)
    if is_link(archive) or not 0 < archive.stat().st_size <= MAX_DOWNLOAD:
        raise UpdateError("更新包无效或过大")
    try:
        with archive.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                raise UpdateError("下载文件校验失败，请重新下载")
            source.seek(0)
            with zipfile.ZipFile(source) as bundle:
                files = inspect_zip(bundle, version)
                if extract is None:
                    return
                if shutil.disk_usage(extract.parent).free < sum(
                        i.file_size for i in bundle.infolist()) + 64 * 1024**2:
                    raise InsufficientSpace("磁盘剩余空间不足，请清理后重试")
                extract.mkdir(mode=0o700)
                for entry in bundle.infolist():
                    dest = extract / entry.filename
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    h = hashlib.sha256()
                    with bundle.open(entry) as src, dest.open("xb") as dst:
                        while block := src.read(BLOCK):
                            h.update(block)
                            dst.write(block)
                    if entry.filename != MANIFEST and h.hexdigest() != files[entry.filename]:
                        raise UpdateError("程序文件校验失败")
    except (zipfile.BadZipFile, EOFError) as exc:
        raise UpdateError("更新压缩包已损坏") from exc


def installed_files(root: Path, *, expected: dict[str, str] | None = None,
                    checkpoint=lambda: None) -> dict[str, str]:
    """清单只覆盖应用程序。永不遍历照片、进度、校正、日志或设备凭据目录。"""
    files = {}
    for name in (EXE, INSTALL, INTERNAL):
        checkpoint()
        path = root / name
        if is_link(path):
            raise UpdateError("程序路径含有链接，请使用完整解压的程序目录")
        if name != INTERNAL:
            files[name] = file_hash(path)
    for directory, dirs, filenames in os.walk(root / INTERNAL, onerror=_walk_error):
        here = Path(directory)
        if any(is_link(here / d) for d in dirs):
            raise UpdateError("程序内部目录含有链接，已停止更新")
        for filename in filenames:
            checkpoint()
            path = here / filename
            if is_link(path) or not path.is_file():
                raise UpdateError("程序内部目录含有特殊文件，已停止更新")
            name = _safe_name(path.relative_to(root).as_posix())
            if name != MANIFEST:
                if expected is not None and name not in expected:
                    raise UpdateError("程序目录有变化。请先移出 _internal 中的个人文件，再更新")
                files[name] = file_hash(path)
    return files


def _walk_error(exc):
    raise exc


@dataclass(frozen=True)
class Installation:
    version: str
    manifest_digest: str
    files: dict[str, str]


def check_installed(root: Path, new_version: str, *, checkpoint=lambda: None) -> Installation:
    if (is_link(root / MANIFEST) or is_link(root / INTERNAL) or is_link(root / INFO)
            or (root / INFO).stat().st_size > 8192 or (root / MANIFEST).stat().st_size > MAX_MANIFEST):
        raise UpdateError("程序文件清单路径无效")
    current = build_version((root / INFO).read_bytes())
    if version_key(new_version) <= version_key(current):
        raise UpdateError("已是相同或更高版本，已停止安装")
    manifest = (root / MANIFEST).read_bytes()
    expected = read_manifest(manifest)
    if installed_files(root, expected=expected, checkpoint=checkpoint) != expected:
        raise UpdateError("程序文件已变化。请移出 _internal 中的个人文件或恢复完整安装包，再更新")
    return Installation(current, hashlib.sha256(manifest).hexdigest(), expected)
