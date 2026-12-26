"""构建仅含受管理应用文件的 ZIP，清单内不允许混入本地运行数据。"""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.build_info import APP_VERSION
from core.update_package import (
    MANIFEST, asset_name, file_hash, inspect_zip, installed_files,
)


def package(root: Path, out: Path):
    files = installed_files(root)
    for name in files:
        path = Path(name.lower())
        if (path.suffix in (".sqlite", ".sqlite3", ".db", ".rgb-request", ".rgb-grant", ".key")
                or path.name in ("device-v1.dat", "capture_log.csv", "seed-ro.token")
                or {"mvimport", "calibration", "capture-progress", "logs"} & set(path.parts)):
            raise ValueError(f"不允许分发的文件 {name}")
    (root / MANIFEST).write_text(json.dumps(files, sort_keys=True, indent=2), encoding="utf-8")
    out.mkdir(exist_ok=True, parents=True)
    archive = out / asset_name(APP_VERSION)
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for name in sorted([*files, MANIFEST]):
            bundle.write(root / name, name)
    with zipfile.ZipFile(archive) as bundle:
        inspect_zip(bundle, APP_VERSION)
    digest = file_hash(archive)
    (out / (archive.name + ".sha256")).write_text(f"{digest}  {archive.name}", encoding="ascii")
    print(archive.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    package(args.root, args.out)
