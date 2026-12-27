"""在受信任的发行机器上给已复核的 ZIP 及同版增量离线签名。"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.build_info import APP_VERSION
from core.update_delta import delta_message, delta_name, inspect_delta
from core.update_package import (
    MANIFEST, MAX_DOWNLOAD, UpdateError, asset_name, file_hash, inspect_zip, is_link,
    signed_message, verify_release_message, verify_signature,
)


def sign_release(archive: Path, version: str, key: Ed25519PrivateKey):
    if archive.name != asset_name(version) or is_link(archive) or archive.stat().st_size > MAX_DOWNLOAD:
        raise UpdateError("文件名或大小与发行要求不符")
    with zipfile.ZipFile(archive) as bundle:
        files = inspect_zip(bundle, version)
        manifest = bundle.read(MANIFEST)
        # 该清单也会单独嵌入增量包，签名前逐项核对完整 ZIP 中的实际内容。
        for name, expected in files.items():
            with bundle.open(name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise UpdateError("完整包内容与程序清单不一致")
    digest = file_hash(archive)
    if archive.with_suffix(".zip.sha256").read_text("ascii").strip() != f"{digest}  {archive.name}":
        raise UpdateError("压缩包与发布的校验值不一致")
    signature = key.sign(signed_message(version, digest))
    verify_signature(version, digest, signature)
    proofs = {}
    for path in sorted(archive.parent.glob(f"{archive.stem}.from-v*.delta")):
        if is_link(path) or path.stat().st_size + 64 >= archive.stat().st_size:
            raise UpdateError("发现不符合要求的增量包")
        with zipfile.ZipFile(path) as bundle:
            plan, new_manifest, _, _ = inspect_delta(bundle, version, digest)
            source = plan["source"]
            if (path.name != delta_name(source, version) or new_manifest != manifest
                    or bundle.testzip() is not None):
                raise UpdateError("增量包与待签名的完整 ZIP 不一致")
        message = delta_message(source, version, digest, file_hash(path))
        proof = key.sign(message)
        verify_release_message(message, proof)
        proofs[source] = proof
    archive.with_suffix(".zip.sig").write_bytes(signature)
    for source, proof in proofs.items():
        (archive.parent / (delta_name(source, version) + ".sig")).write_bytes(proof)
    return signature, proofs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--key", required=True, type=Path)
    args = parser.parse_args()
    archive = args.archive
    if args.key.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("发行私钥应保存在项目之外")
    key = Ed25519PrivateKey.from_private_bytes(args.key.read_bytes())
    signature, proofs = sign_release(archive, APP_VERSION, key)
    print(f"已签署并验签 {archive.name}  SHA256 {file_hash(archive)}")
    print("signature =", signature.hex())
    print("delta_signatures =", json.dumps({v: sig.hex() for v, sig in proofs.items()},
                                             separators=(",", ":")))


if __name__ == "__main__":
    main()
