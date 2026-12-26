"""在受信任的发行机器上给已复核的 ZIP 离线签名。不要把私钥拷到构建机。"""
from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.build_info import APP_VERSION
from core.update_package import (
    asset_name, file_hash, inspect_zip, signed_message, verify_signature,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--key", required=True, type=Path)
    args = parser.parse_args()
    archive = args.archive
    if args.key.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("发行私钥应保存在项目之外")
    if archive.name != asset_name(APP_VERSION):
        parser.error("文件名与发行版本不符")
    with zipfile.ZipFile(archive) as bundle:
        inspect_zip(bundle, APP_VERSION)
        if bundle.testzip() is not None:
            parser.error("压缩包校验失败")
    digest = file_hash(archive)
    if archive.with_suffix(".zip.sha256").read_text("ascii").strip() != f"{digest}  {archive.name}":
        parser.error("压缩包与发布的校验值不一致")
    signature = Ed25519PrivateKey.from_private_bytes(args.key.read_bytes()).sign(
        signed_message(APP_VERSION, digest))
    verify_signature(APP_VERSION, digest, signature)
    archive.with_suffix(".zip.sig").write_bytes(signature)
    print(f"已签署并验签 {archive.name}  SHA256 {digest}")


if __name__ == "__main__":
    main()
