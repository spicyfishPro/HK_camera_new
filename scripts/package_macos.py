"""校验 Apple 芯片应用，用 ditto 保留框架内软链接，并在解压后启动同一份应用。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.build_info import APP_VERSION
from core.updates import mac_asset_name
from scripts.verify_license_bundle import verify_bundle

APP = "RGB Capture.app"
EXE = Path("Contents/MacOS/RGB_Capture")
INSTALL = "INSTALL-macOS.txt"


def check_files(app: Path):
    forbidden = {"mvimport", "mvcameracontrol.framework", "calibration", "capture-progress",
                 "logs", "device-v1.dat", "capture_log.csv", "capture-issuer.pub", "seed-ro.token"}
    for file in app.rglob("*"):
        name = file.name.lower()
        if (name in forbidden or name.startswith(("libmvcameracontrol", "mvcameracontrol_class."))
                or name.endswith((".exe", ".dll", ".sqlite", ".sqlite3", ".db",
                                  ".rgb-request", ".rgb-grant", ".key"))):
            raise ValueError(f"不允许分发的文件 {file}")
        if file.is_symlink() and (file.readlink().is_absolute()
                                  or not file.resolve(strict=True).is_relative_to(app.resolve())):
            raise ValueError(f"指向包外的链接 {file}")


def verify(app: Path):
    from macholib.mach_o import LC_BUILD_VERSION, LC_VERSION_MIN_MACOSX
    from macholib.MachO import MachO

    check_files(app)
    with (app / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    res = app / "Contents/Resources"
    build = json.loads((res / "build_info.json").read_text())
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if (build["git_commit"] != commit or build["app_version"] != APP_VERSION
            or build["platform"] != "darwin" or build["machine"] != "arm64"
            or info["CFBundleIdentifier"] != "com.spicyfishpro.rgb-capture"
            or info["CFBundleExecutable"] != EXE.name
            or info["CFBundleVersion"] != APP_VERSION or info["CFBundleShortVersionString"] != APP_VERSION):
        raise ValueError("版本、架构或提交与源码不符")
    for name in ("NSCameraUsageDescription", "NSLocalNetworkUsageDescription"):
        if not info.get(name):
            raise ValueError(f"缺少权限说明 {name}")
    for file in (app / EXE, res / info["CFBundleIconFile"], res / "models/brisque_model_live.yml",
                 res / "models/brisque_range_live.yml"):
        if not file.is_file() or not file.stat().st_size:
            raise FileNotFoundError(file)
    if not os.access(app / EXE, os.X_OK):
        raise ValueError("缺少可执行权限")
    manifest = json.loads((res / "licenses/installed/manifest.json").read_text())
    if manifest["machine"] != "arm64" or manifest["platform"] != "darwin":
        raise ValueError("依赖清单不是 macOS ARM64")
    print(f"Verified {verify_bundle(res)} license documents for {commit}", flush=True)
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict",
                    "--all-architectures", str(app)], check=True)
    # PyInstaller 应在构建时将通用库裁为单架构。逐项检查插件与原生扩展，避免混入 Intel 依赖。
    binaries = []
    major, minor = map(int, info["LSMinimumSystemVersion"].split("."))
    minimum = (major << 16) | (minor << 8)
    for file in app.rglob("*"):
        if file.is_symlink() or not file.is_file():
            continue
        with file.open("rb") as stream:
            header = stream.read(8)
        if header[:4] in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            binaries.append(file)
            if header != b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01":
                raise ValueError(f"不是原生单架构 ARM64 文件 {file}")
            for command, version, _ in MachO(str(file)).headers[0].commands:
                if command.cmd == LC_BUILD_VERSION:
                    required = version.minos
                elif command.cmd == LC_VERSION_MIN_MACOSX:
                    required = version.version
                else:
                    continue
                if required > minimum:
                    raise ValueError(f"{file} 要求 macOS {required >> 16}.{required >> 8 & 255}，"
                                     f"高于标注的 {major}.{minor}")
    if app / EXE not in binaries or not any(p.name == "libqcocoa.dylib" for p in binaries):
        raise ValueError("找不到原生主程序或 Cocoa 插件")
    print(f"Verified {len(binaries)} arm64 Mach-O files, macOS {major}.{minor} and bundle signature", flush=True)


def package(app: Path, out: Path):
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise RuntimeError("请在 Apple 芯片 Mac 上使用 arm64 Python 打包")
    app = app.resolve()
    verify(app)
    out = out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    archive = out / mac_asset_name(APP_VERSION)
    checksum = archive.with_suffix(".zip.sha256")
    if archive.exists() or checksum.exists():
        raise FileExistsError(archive)
    with tempfile.TemporaryDirectory(prefix="RGB Capture 验收 ", dir=out) as tmp:
        staging = Path(tmp) / "stage"
        staging.mkdir()
        subprocess.run(["/usr/bin/ditto", "--norsrc", app, staging / APP], check=True)
        shutil.copyfile(ROOT / "docs" / INSTALL, staging / INSTALL)
        zipfile = Path(tmp) / archive.name
        subprocess.run(["/usr/bin/ditto", "-c", "-k", "--norsrc", staging, zipfile], check=True)
        dest = Path(tmp) / "解压后启动"
        subprocess.run(["/usr/bin/ditto", "-x", "-k", zipfile, dest], check=True)
        if {p.name for p in dest.iterdir()} != {APP, INSTALL}:
            raise ValueError("应用包顶层文件错误")
        verify(dest / APP)
        env = dict(os.environ, QT_QPA_PLATFORM="cocoa", PYINSTALLER_RESET_ENVIRONMENT="1")
        for key in ("PYTHONHOME", "PYTHONPATH", "QT_PLUGIN_PATH", "DYLD_LIBRARY_PATH"):
            env.pop(key, None)
        result = subprocess.run([dest / APP / EXE, "--self-test"], cwd=dest, env=env,
                                stdout=subprocess.PIPE, text=True, check=True, timeout=90)
        print(result.stdout, flush=True)
        if f"RGB Capture {APP_VERSION} arm64 cocoa self-test OK" not in result.stdout:
            raise RuntimeError("未完成原生窗口与照片写入自检")
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", dest / APP], check=True)
        with zipfile.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        zipfile.rename(archive)
        checksum.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    print(archive.name, digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    package(args.app, args.out)
