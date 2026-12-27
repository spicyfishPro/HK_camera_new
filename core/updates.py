"""GitHub 正式版查询与下载。所有请求匿名，无需账号、设备凭据或挂牌数据。"""
from __future__ import annotations

import errno
import hashlib
import http.client
import json
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from .network import https_opener
from .update_delta import DELTA, DELTA_SIG, delta_message, delta_name, verify_delta
from .update_install import ARCHIVE, discard_download, new_stage, start_updater
from .update_package import (
    BLOCK, MAX_DOWNLOAD, InsufficientSpace, UpdateError, asset_name, check_installed,
    verify_package, verify_release_message, verify_signature, version_key,
)

REPO = "spicyfishPro/HK_camera_new"
WEB = f"https://github.com/{REPO}/releases"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
HOSTS = {"github.com", "api.github.com", "release-assets.githubusercontent.com",
         "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


@dataclass(frozen=True)
class DeltaAsset:
    source: str
    size: int | None = None
    digest: str | None = None


@dataclass(frozen=True)
class Release:
    version: str
    size: int | None = None
    digest: str | None = None
    delta: DeltaAsset | None = None

    @property
    def name(self):
        return asset_name(self.version)

    @property
    def url(self):
        return f"{WEB}/download/v{self.version}/{self.name}"

    def delta_url(self, source):
        return f"{WEB}/download/v{self.version}/{delta_name(source, self.version)}"


@dataclass(frozen=True)
class Download:
    stage: Path
    version: str
    digest: str
    signature: bytes
    source: str | None = None
    size: int | None = None

    def start(self):
        return start_updater(self.stage, self.version, self.digest, self.signature)


class Cancelled(UpdateError):
    pass


def mac_asset_name(version: str) -> str:
    version_key(version)
    return f"RGB_Capture-v{version}-macos-arm64.zip"


@dataclass(frozen=True)
class MacRelease:
    """Mac 仅跳转到核对过的发行页，绝不交给 Windows 安装器。"""
    version: str

    @property
    def page(self):
        return f"{WEB}/tag/v{self.version}"


def check_mac_latest(current: str) -> MacRelease | None:
    try:
        data = json.loads(_read(API, 1024**2))
    except (ValueError, TypeError) as exc:
        raise UpdateError("无法解析 GitHub 发行信息") from exc
    if (not isinstance(data, dict) or data.get("draft") is not False
            or data.get("prerelease") is not False or not isinstance(data.get("tag_name"), str)
            or not data["tag_name"].startswith("v")):
        raise UpdateError("未找到可用的正式版")
    version = data["tag_name"][1:]
    if version_key(version) <= version_key(current):
        return None
    archive = mac_asset_name(version)
    expected = {archive, archive + ".sha256"}
    if not isinstance(data.get("assets"), list):
        raise UpdateError("获取正式版附件失败")
    found = set()
    for item in data["assets"]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        name = item["name"]
        if name not in expected:
            continue
        if (name in found or item.get("state") != "uploaded"
                or item.get("browser_download_url") != f"{WEB}/download/v{version}/{name}"
                or type(item.get("size")) is not int or not 0 < item["size"] <= MAX_DOWNLOAD):
            raise UpdateError("Mac 安装包的附件地址或状态异常")
        found.add(name)
    if found != expected:
        raise UpdateError("新版本暂未提供完整的 Apple 芯片 Mac 安装包，请稍后再试。")
    return MacRelease(version)


def _trusted(url: str):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in HOSTS:
        raise UpdateError("已拒绝不受信任的下载地址")


class _GitHubRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _trusted(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url, timeout=12):
    _trusted(url)
    request = urllib.request.Request(url, headers={
        "User-Agent": "RGB-Capture-Updater",
        "Accept": "application/vnd.github+json" if url == API else "*/*",
        "Cache-Control": "no-cache",
    })
    response = https_opener(_GitHubRedirect).open(request, timeout=timeout)
    try:
        _trusted(response.geturl())
        if response.status != 200:
            raise UpdateError("GitHub 返回异常，请稍后重试")
        return response
    except Exception:
        response.close()
        raise


def _read(url, limit):
    with _open(url) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise UpdateError("更新信息过大")
    return data


def _find_delta(assets, current, version, full_size):
    if current is None or version_key(current) >= version_key(version):
        return None
    name = delta_name(current, version)
    pair = {}
    for item in assets:
        if not isinstance(item, dict) or item.get("name") not in (name, name + ".sig"):
            continue
        key = item["name"]
        if (key in pair or item.get("state") != "uploaded"
                or item.get("browser_download_url") != f"{WEB}/download/v{version}/{key}"):
            return None
        pair[key] = item
    if len(pair) != 2 or pair[name + ".sig"].get("size") != 64:
        return None
    size, digest = pair[name].get("size"), pair[name].get("digest")
    if type(size) is not int or not 0 < size < full_size - 64:
        return None
    if digest is not None and (not isinstance(digest, str)
                               or not re.fullmatch("sha256:[0-9a-f]{64}", digest)):
        return None
    return DeltaAsset(current, size, digest[7:] if digest else None)


def _parse_release(data: dict, current: str | None = None) -> Release:
    if (not isinstance(data, dict) or data.get("draft") is not False
            or data.get("prerelease") is not False or not isinstance(data.get("tag_name"), str)
            or not data["tag_name"].startswith("v")):
        raise UpdateError("未找到可用的正式版")
    version = data["tag_name"][1:]
    name = asset_name(version)
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("获取正式版附件失败")
    files = {}
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") not in (name, name + ".sha256", name + ".sig"):
            continue
        filename = asset["name"]
        if (asset.get("browser_download_url") != f"{WEB}/download/v{version}/{filename}"
                or asset.get("state") != "uploaded" or filename in files):
            raise UpdateError("正式版的附件地址或状态异常")
        files[filename] = asset
    if name not in files:
        raise UpdateError("未找到 Windows 安装包")
    package = files[name]
    size, digest = package.get("size"), package.get("digest")
    if type(size) is not int or not 0 < size <= MAX_DOWNLOAD:
        raise UpdateError("安装包大小异常")
    if digest is not None and (not isinstance(digest, str)
                               or not re.fullmatch("sha256:[0-9a-f]{64}", digest)):
        raise UpdateError("GitHub 文件摘要格式错误")
    return Release(version, size, digest[7:] if digest else None,
                   _find_delta(assets, current, version, size))


def check_latest(current: str) -> Release | None:
    """网络限流时使用 GitHub 官方的 latest 跳转。两条路径都要求签名后才安装。"""
    try:
        metadata = _read(API, 1024**2)
    except OSError:
        with _open(f"{WEB}/latest") as stream:
            prefix = f"{WEB}/tag/v"
            location = stream.geturl()
            if not location.startswith(prefix):
                raise UpdateError("无法确认 GitHub 最新版")
            release = Release(location[len(prefix):])
    else:
        try:
            release = _parse_release(json.loads(metadata), current)
        except (ValueError, TypeError) as exc:
            raise UpdateError("无法解析 GitHub 发行信息") from exc
    return release if version_key(release.version) > version_key(current) else None


def _cancelled(cancel):
    if cancel.is_set():
        raise Cancelled("下载已取消")


def _transfer(url, dest, size, digest, root, cancel, progress):
    _cancelled(cancel)
    start = time.monotonic()
    with _open(url, timeout=30) as src, dest.open("xb") as dst:
        length = src.headers.get("Content-Length")
        if length is not None and not re.fullmatch("[0-9]{1,10}", length):
            raise UpdateError("更新包大小无效")
        total = int(length) if length is not None else size
        if (total is not None and (not 0 < total <= MAX_DOWNLOAD
                                  or size is not None and size != total)):
            raise UpdateError("更新包大小不符")
        if total and shutil.disk_usage(root).free < total + 64 * 1024**2:
            raise InsufficientSpace("磁盘空间不足，请清理后重试")
        count = 0
        h = hashlib.sha256()
        while True:
            _cancelled(cancel)
            block = src.read(BLOCK // 4)
            if not block:
                break
            if time.monotonic() - start > 1800:
                raise UpdateError("下载超时，请稍后重试")
            count += len(block)
            if count > (total or MAX_DOWNLOAD):
                raise UpdateError("更新包超过允许大小")
            h.update(block)
            dst.write(block)
            progress(count, total or 0)
    _cancelled(cancel)
    if not count or (digest and h.hexdigest() != digest) or (total and count != total):
        raise UpdateError("下载不完整或校验失败")
    return count


def _download_delta(release, delta, root, base, digest, signature, stage, cancel, progress):
    _cancelled(cancel)
    url = release.delta_url(base.version)
    proof = _read(url + ".sig", 64)
    _cancelled(cancel)
    if len(proof) != 64:
        raise UpdateError("增量签名不完整")
    if delta.digest:
        verify_release_message(delta_message(base.version, release.version, digest, delta.digest), proof)
    count = _transfer(url, stage / DELTA, delta.size, delta.digest, root, cancel, progress)
    verify_delta(stage / DELTA, root, base, release.version, digest, signature, proof,
                 checkpoint=lambda: _cancelled(cancel))
    _cancelled(cancel)
    with (stage / DELTA_SIG).open("xb") as dst:
        dst.write(proof)
    return Download(stage, release.version, digest, signature, base.version, count)


def download(release: Release, root: Path, cancel: Event, progress, *, status=lambda text: None) -> Download:
    """先验证正式版签名，再尝试较小的匹配增量。全量回退只允许一次。"""
    _cancelled(cancel)
    base = check_installed(root, release.version, checkpoint=lambda: _cancelled(cancel))
    _cancelled(cancel)
    checksum = _read(release.url + ".sha256", 512).decode("ascii").strip()
    digest = checksum[:64]
    if (checksum != f"{digest}  {release.name}"
            or (release.digest is not None and digest != release.digest)):
        raise UpdateError("GitHub 摘要与文件校验值不一致")
    _cancelled(cancel)
    signature = _read(release.url + ".sig", 64)
    verify_signature(release.version, digest, signature)
    _cancelled(cancel)
    delta = release.delta
    if release.size is None:
        # API 限流时 latest 只提供版本号。点击下载后才探测小签名，避免直接走完整包。
        delta = DeltaAsset(base.version)
    stage = new_stage(root)
    try:
        if delta and delta.source == base.version:
            status("增量更新")
            try:
                return _download_delta(release, delta, root, base, digest, signature, stage,
                                       cancel, progress)
            except (Cancelled, InsufficientSpace):
                raise
            except (UpdateError, OSError, http.client.HTTPException) as exc:
                _cancelled(cancel)
                if isinstance(exc, OSError) and not isinstance(exc, urllib.error.URLError) and (
                        exc.filename is not None or exc.errno in (errno.ENOSPC, errno.EACCES, errno.EROFS)):
                    raise
                # 损坏或不可用的补丁不进入安装器。全量包仍须通过独立的签名和内容验证。
                (stage / DELTA).unlink(missing_ok=True)
                (stage / DELTA_SIG).unlink(missing_ok=True)
                status("增量不可用，正在下载完整包")
        else:
            status("完整包")
        _cancelled(cancel)
        count = _transfer(release.url, stage / ARCHIVE, release.size, digest, root, cancel, progress)
        verify_package(stage / ARCHIVE, release.version, digest, signature)
        _cancelled(cancel)
        return Download(stage, release.version, digest, signature, size=count)
    except Exception:
        discard_download(stage)
        raise
