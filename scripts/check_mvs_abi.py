"""在 Mac 上静态核对本机 MVS 头文件和导出符号。不会加载运行库或访问相机。"""
from __future__ import annotations

import argparse
import ctypes
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import mac_mvs as m


def layout_checks():
    native_types = {
        m._GigE: "MV_GIGE_DEVICE_INFO",
        m._USB: "MV_USB3_DEVICE_INFO",
        m._FrameInfo: "MV_FRAME_OUT_INFO_EX",
    }
    for structure in (m.MV_FRAME_OUT, m._FrameInfo, m.MV_CC_DEVICE_INFO, m.MV_CC_DEVICE_INFO_LIST,
                      m._GigE, m._USB, m.MVCC_INTVALUE_EX, m.MVCC_ENUMVALUE, m.MVCC_FLOATVALUE):
        name = native_types.get(structure, structure.__name__)
        yield f"sizeof({name}) == {ctypes.sizeof(structure)}"
        yield f"alignof({name}) == {ctypes.alignment(structure)}"
        for prop, kind in structure._fields_:
            if prop.startswith("_"):
                continue
            yield f"__builtin_offsetof({name}, {prop}) == {getattr(structure, prop).offset}"
            yield f"sizeof((({name}*)0)->{prop}) == {ctypes.sizeof(kind)}"
    for name in dir(m):
        if name.startswith("PixelType_Gvsp_") or name in {
            "MV_GIGE_DEVICE", "MV_USB_DEVICE", "MV_GENTL_GIGE_DEVICE",
            "MV_ACCESS_Exclusive", "MV_TRIGGER_MODE_OFF",
        }:
            yield f"{name} == {getattr(m, name)}"


def verify(frameworks: Path, arch: str):
    binary = frameworks / m.FRAMEWORK.parent.name / m.FRAMEWORK.name
    if not binary.is_file():
        raise FileNotFoundError(binary)
    checks = list(layout_checks())
    source = ("typedef __INT64_TYPE__ int64_t;\ntypedef __UINT64_TYPE__ uint64_t;\n"
              "#include <MvCameraControl/CameraParams.h>\n"
              + "".join(f"static_assert({check});\n" for check in checks))
    subprocess.run(["/usr/bin/clang++", "-target", arch + "-apple-darwin", "-std=c++17",
                    "-ffreestanding", "-nostdlibinc", "-nostdinc++", "-F", frameworks,
                    "-fsyntax-only", "-x", "c++", "-"], input=source, text=True, check=True)
    exported = subprocess.check_output(["/usr/bin/nm", "-arch", arch, "-gU", binary], text=True)
    symbols = SimpleNamespace()
    for line in exported.splitlines():
        if line.strip() and line.split()[-1].startswith("_MV_CC_"):
            setattr(symbols, line.split()[-1][1:], SimpleNamespace())
    m._bind(symbols)  # 必需符号不存在时抛出 AttributeError。
    bound = sum(hasattr(fn, "argtypes") for fn in vars(symbols).values())
    print(f"{arch}: {len(checks)} ABI checks passed, {bound} exported functions matched")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frameworks", type=Path, default=m.FRAMEWORK.parents[1])
    parser.add_argument("--arch", choices=("arm64", "x86_64"), default="arm64")
    args = parser.parse_args()
    verify(args.frameworks.resolve(), args.arch)
