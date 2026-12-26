"""GitHub 正式版查询与下载。所有请求匿名，无需账号、设备凭据或挂牌数据。"""
from __future__ import annotations

import hashlib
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

from .update_install import ARCHIVE, discard_download, new_stage, start_updater
from .update_package import (
    BLOCK, MAX_DOWNLOAD, UpdateError, asset_name, check_installed, verify_package,
    verify_signature, version_key,
)

REPO = "spicyfishPro/HK_camera_new"
WEB = f"https://github.com/{REPO}/releases"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
HOSTS = {"github.com", "api.github.com", "release-assets.githubusercontent.com",
         "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


@dataclass(frozen=True)
class Release:
    version: str
    size: int | None = None
    digest: str | None = None

    @property
    def name(self):
        return asset_name(self.version)

    @property
    def url(self):
        return f"{WEB}/download/v{self.version}/{self.name}"


@dataclass(frozen=True)
class Download:
    stage: Path
    version: str
    digest: str
    signature: bytes

    def start(self):
        return start_updater(self.stage, self.version, self.digest, self.signature)


class Cancelled(UpdateError):
    pass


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
    response = urllib.request.build_opener(_GitHubRedirect).open(request, timeout=timeout)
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


def _parse_release(data: dict) -> Release:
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
    return Release(version, size, digest[7:] if digest else None)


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
            release = _parse_release(json.loads(metadata))
        except (ValueError, TypeError) as exc:
            raise UpdateError("无法解析 GitHub 发行信息") from exc
    return release if version_key(release.version) > version_key(current) else None


def _cancelled(cancel):
    if cancel.is_set():
        raise Cancelled("下载已取消")


def download(release: Release, root: Path, cancel: Event, progress) -> Download:
    """后台工作线程。签名、下载、清单任一失败都不会改动已安装程序。"""
    _cancelled(cancel)
    check_installed(root, release.version)
    _cancelled(cancel)
    checksum = _read(release.url + ".sha256", 512).decode("ascii").strip()
    digest = checksum[:64]
    if (checksum != f"{digest}  {release.name}"
            or (release.digest is not None and digest != release.digest)):
        raise UpdateError("GitHub 摘要与文件校验值不一致")
    signature = _read(release.url + ".sig", 64)
    verify_signature(release.version, digest, signature)
    _cancelled(cancel)
    stage = new_stage(root)
    try:
        dest = stage / ARCHIVE
        start = time.monotonic()
        with _open(release.url, timeout=30) as src, dest.open("xb") as dst:
            length = src.headers.get("Content-Length")
            total = int(length) if length is not None else release.size
            if (total is not None and (not 0 < total <= MAX_DOWNLOAD
                                      or release.size is not None and release.size != total)):
                raise UpdateError("更新包大小不符")
            if total and shutil.disk_usage(root).free < total + 64 * 1024**2:
                raise UpdateError("磁盘空间不足，请清理后重试")
            count = 0
            h = hashlib.sha256()
            while block := src.read(BLOCK // 4):
                _cancelled(cancel)
                if time.monotonic() - start > 1800:
                    raise UpdateError("下载超时，请稍后重试")
                count += len(block)
                if count > (total or MAX_DOWNLOAD):
                    raise UpdateError("更新包超过允许大小")
                h.update(block)
                dst.write(block)
                progress(count, total or 0)
        _cancelled(cancel)
        if h.hexdigest() != digest or (total and count != total):
            raise UpdateError("下载不完整或校验失败")
        verify_package(dest, release.version, digest, signature)
        _cancelled(cancel)
        return Download(stage, release.version, digest, signature)
    except Exception:
        discard_download(stage)
        raise
