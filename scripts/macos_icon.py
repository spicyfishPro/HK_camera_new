"""从软件已有的麦穗取景框图标生成 macOS 的普通和 Retina 图标。"""
from pathlib import Path
import subprocess
import sys

from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtSvg import QSvgRenderer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ui.controls import _GLYPHS  # noqa: E402


def render(output: Path):
    folder = output.with_suffix(".iconset")
    folder.mkdir(exist_ok=True, parents=True)
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
    <defs><linearGradient id="blue" x1="0" y1="0" x2="0.25" y2="1">
      <stop offset="0" stop-color="#5683cb"/><stop offset="1" stop-color="#254a8d"/>
    </linearGradient></defs>
    <rect x="2.6" y="3.1" width="26.8" height="26.8" rx="6" fill="#152d51" opacity=".15"/>
    <rect x="2.6" y="2.6" width="26.8" height="26.8" rx="6" fill="url(#blue)"/>
    <g transform="translate(5.5 5.5) scale(.875)" fill="none" stroke="white"
       stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">
      {_GLYPHS['brand']}
    </g></svg>"""
    renderer = QSvgRenderer(svg.encode())
    if not renderer.isValid():
        raise ValueError("应用图标无法解析")
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            suffix = "@2x" if scale == 2 else ""
            image = QImage(size * scale, size * scale, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            with QPainter(image) as painter:
                renderer.render(painter)
            if not image.save(str(folder / f"icon_{size}x{size}{suffix}.png")):
                raise OSError("应用图标写入失败")
    subprocess.run(["/usr/bin/iconutil", "-c", "icns", "-o", str(output), str(folder)], check=True)


if __name__ == "__main__":
    render(Path(sys.argv[1]))
