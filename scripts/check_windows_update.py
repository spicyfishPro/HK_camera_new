"""Windows CI 专用。用离线签过的正式 ZIP 测试真实更新器、重启与 DPAPI 持久性。"""
from __future__ import annotations

import ctypes
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from capture_fixtures import tag_payload, write_tag_database
from core.build_info import APP_VERSION
from core.device_auth import DeviceClient, _encode
from core.device_credentials import WindowsVault
from core.progress_sync import DEVICE_PREFIX, Outbox
from core.update_delta import DELTA, DELTA_SIG, delta_name
from core.update_install import ARCHIVE, new_stage
from core.update_package import (
    BLOCK, EXE, HELPER, INFO, INTERNAL, MANIFEST, MAX_DOWNLOAD, asset_name,
    file_hash, installed_files, verify_package, version_key,
)
from core.updates import API, Release, _open, _read, check_latest, download
from device_fixtures import LabDevice


BASELINES = {
    "2.9": "34e793cdfb2504abe9ebe7d807ba7ea6cb8bb541f9781dbbb5b7a5c89ee97636",
    "2.10": "3989ca0c156763df78d272436fc29ceb598e26251c0c3c9269ee1b9bcb84f4eb",
    "3.0": "ac7abf4b1771389888c42863337890dd548fac029b0f14be17d7cce69eb19b19",
}


def old_app(root: Path, work: Path, version: str):
    old = Release(version)
    baseline = work / old.name
    with _open(old.url, timeout=60) as src, baseline.open("xb") as dst:
        while block := src.read(BLOCK):
            if dst.tell() + len(block) > MAX_DOWNLOAD:
                raise ValueError("基准发行包过大")
            dst.write(block)
    digest = file_hash(baseline)
    if version in BASELINES and digest != BASELINES[version]:
        raise ValueError("基准发行包不匹配")
    verify_package(baseline, version, digest, _read(old.url + ".sig", 64), extract=root)
    assert json.loads((root / INFO).read_bytes())["app_version"] == old.version


def stage_delta(root, version, archive, digest, signature, proof):
    """用待发布附件模拟 GitHub 响应。实际执行检查、选包、下载、验签和还原预检。"""
    release = Release(APP_VERSION)
    delta = archive.parent / delta_name(version, APP_VERSION)
    delta_url = release.delta_url(version)
    files = {release.url + ".sha256": archive.with_suffix(".zip.sha256").read_bytes(),
             release.url + ".sig": signature, delta_url + ".sig": proof}
    assets = []
    for url, path in ((release.url, archive), (delta_url, delta)):
        assets.append(dict(name=path.name, browser_download_url=url, state="uploaded",
                           size=path.stat().st_size, digest="sha256:" + file_hash(path)))
        assets.append(dict(name=path.name + ".sig", browser_download_url=url + ".sig",
                           state="uploaded", size=64))
    files[API] = json.dumps(dict(tag_name="v" + APP_VERSION, draft=False, prerelease=False,
                                 assets=assets)).encode()

    def response(url, timeout=12):
        if url == delta_url:
            stream = delta.open("rb")
            stream.headers = {"Content-Length": str(delta.stat().st_size)}
            return stream
        assert url in files, "Unexpected request or full ZIP fallback"
        return io.BytesIO(files[url])

    with patch("core.updates._open", side_effect=response):
        target = check_latest(version)
        assert target and target.delta and target.delta.source == version
        pending = download(target, root, threading.Event(), lambda *_: None)
    assert pending.source == version and pending.signature == signature and pending.digest == digest
    assert pending.size == delta.stat().st_size < archive.stat().st_size
    assert file_hash(pending.stage / DELTA) == file_hash(delta)
    assert (pending.stage / DELTA_SIG).read_bytes() == proof
    assert not (pending.stage / ARCHIVE).exists()
    print(f"Selected and verified {pending.size} delta bytes, no full ZIP request", flush=True)
    return pending.stage


def close_and_verify(exe: Path) -> None:
    """先取得原生进程句柄，再发出正常关闭请求，逐步检查结果和退出码。"""
    from ctypes import wintypes as wt

    script = r"""
    $app = @(Get-Process -Name RGB_Capture | Where-Object { $_.Path -eq $env:TEST_CAPTURE })
    if ($app.Count -ne 1 -or $app[0].MainWindowTitle -ne $env:TEST_TITLE) { throw 'Missing updated window' }
    Write-Output "$($app[0].Id) $($app[0].MainWindowHandle.ToInt64())"
    """
    result = subprocess.check_output(
        ["pwsh", "-NoProfile", "-Command", script], text=True, timeout=20,
        env=dict(os.environ, TEST_CAPTURE=str(exe), TEST_TITLE="RGB Capture " + APP_VERSION))
    pid, hwnd = map(int, result.strip().split())
    assert pid and hwnd
    print(f"Reopened RGB Capture {APP_VERSION}, pid={pid}, hwnd={hwnd}", flush=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel.WaitForSingleObject.restype = wt.DWORD
    kernel.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    handle = kernel.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not user.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
            raise ctypes.WinError(ctypes.get_last_error())
        wait = kernel.WaitForSingleObject(handle, 20000)
        assert wait == 0, f"Window close wait returned {wait}"
        code = wt.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        print(f"Window closed normally, verified exit code {code.value}", flush=True)
        assert code.value == 0, f"Application exited with code {code.value:#x}"
    finally:
        kernel.CloseHandle(handle)


def check(version: str, proof: bytes | None = None):
    if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("只允许在临时 Windows CI 环境运行")
    archive = Path(__file__).resolve().parents[1] / "release" / asset_name(APP_VERSION)
    digest, signature = file_hash(archive), bytes.fromhex(os.environ["UPDATE_SIGNATURE"])
    mode = "full" if proof is None else "delta"
    print(f"Windows upgrade {version} -> {APP_VERSION} ({mode}), SHA256 {digest}", flush=True)
    work = Path(tempfile.mkdtemp(prefix="upgrade-", dir=os.environ["RUNNER_TEMP"]))
    root = work / "现场 RGB Capture"
    os.environ["LOCALAPPDATA"] = str(work / "临时用户")
    verify_package(archive, APP_VERSION, digest, signature, extract=work / "signed")
    assert json.loads((work / "signed" / INFO).read_bytes())["git_commit"] == os.environ["GITHUB_SHA"]
    old_app(root, work, version)
    # 保持基准安装目录不变。首次引入增量协议时，额外测试刚打包的独立更新器。
    assert (root / INTERNAL / HELPER).is_file()
    assert json.loads((root / MANIFEST).read_bytes()) == installed_files(root)
    print(f"Verified unmodified {version} release, original update helper and manifest", flush=True)
    vault = WindowsVault()
    device = DeviceClient(vault)
    request = json.loads(device.application())
    credential = vault.path.read_bytes()
    outbox = Outbox(root / "capture-progress" / "progress.sqlite3")
    outbox.set("device_model", "CI device")
    outbox.enqueue({"capture_id": "pending-test", "device_id": device.device_id},
                   DEVICE_PREFIX + device.device_id)
    pending = outbox.device_batch(device.device_id)
    assert len(pending) == 1
    database = write_tag_database(root / "field-tags-smoke.sqlite3", tag_payload())
    tracked = [database]
    for name in ("照片/中文样本.png", "calibration/flat.bin", "logs/capture_log.csv",
                 "人工备份/旧图.tif", "capture-issuer.pub.example"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(512))
        tracked.append(path)
    before = {path: file_hash(path) for path in tracked}
    helper = root / INTERNAL / HELPER
    if proof is None:
        stage = new_stage(root)
        shutil.copyfile(archive, stage / ARCHIVE)
    else:
        stage = stage_delta(root, version, archive, digest, signature, proof)
        if version_key(version) < version_key("3.0.1"):
            helper = work / "signed" / INTERNAL / HELPER
            print("Testing the new delta helper on a pre-3.0.1 installation", flush=True)
    shutil.copyfile(helper, stage / HELPER)
    parent = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(4)"])
    updater = subprocess.Popen([str(stage / HELPER), str(parent.pid), APP_VERSION, digest,
                                signature.hex()], cwd=stage,
                               env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
    assert parent.wait(timeout=20) == 0
    assert updater.wait(timeout=150) == 0
    print("Signed update completed and new application acknowledged startup", flush=True)
    # 给新窗口的定时清理留出时间，确认更新器退出后不会留下安装副本。
    for _ in range(50):
        if not stage.exists():
            break
        time.sleep(.2)
    close_and_verify(root / EXE)
    assert not stage.exists(), f"更新临时文件未清理 {list(stage.iterdir())}"
    assert installed_files(root) == installed_files(work / "signed")
    assert (root / MANIFEST).read_bytes() == (work / "signed" / MANIFEST).read_bytes()
    assert {path: file_hash(path) for path in tracked} == before
    assert Outbox(outbox.path).device_batch(device.device_id) == pending
    assert vault.path.read_bytes() == credential
    # 原密钥可以继续领取并验证测试签发的授权。软件启动时无已登记身份，不请求生产授权接口。
    issued = LabDevice()
    data = dict(issued.grant["data"], device_id=request["data"]["device_id"],
                public_key=request["data"]["public_key"])
    restored = DeviceClient(WindowsVault())
    restored.install({"data": data, "signature": issued.issuer.sign(_encode(data)).hex()}, issued.public)
    assert restored.check() == device.device_id
    print("Program manifest, photos, tags, calibration, logs, pending queue, DPAPI and offline grant OK")


if __name__ == "__main__":
    proofs = json.loads(os.environ.get("DELTA_SIGNATURES") or "{}")
    release_dir = Path(__file__).resolve().parents[1] / "release"
    if (not isinstance(proofs, dict) or {p.name for p in release_dir.glob("*.delta")} !=
            {delta_name(v, APP_VERSION) for v in proofs}):
        raise ValueError("请提供与本次所有增量包对应的公开签名")
    for baseline_version in BASELINES:
        check(baseline_version)
    for baseline_version, proof_hex in proofs.items():
        check(baseline_version, bytes.fromhex(proof_hex))
