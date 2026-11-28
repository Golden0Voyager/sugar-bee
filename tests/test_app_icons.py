"""主屏幕图标契约：统一使用黄底 🐝，不得退回紫色字母 B。"""
import json
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
YELLOW = (250, 204, 21)


def test_bee_icons_have_expected_sizes_and_yellow_background():
    expected = {
        "bee-icon-192.png": (192, 192),
        "bee-icon-512.png": (512, 512),
        "bee-apple-touch-icon.png": (180, 180),
    }
    for name, size in expected.items():
        with Image.open(ROOT / "static" / "icons" / name) as icon:
            assert icon.size == size
            assert icon.mode == "RGB"
            assert icon.getpixel((0, 0)) == YELLOW


def test_manifest_and_safari_pages_reference_bee_icons():
    manifest = json.loads((ROOT / "static" / "manifest.json").read_text(encoding="utf-8"))
    assert [item["src"] for item in manifest["icons"]] == [
        "/static/icons/bee-icon-192.png",
        "/static/icons/bee-icon-512.png",
    ]
    for item in manifest["icons"]:
        assert (ROOT / item["src"].lstrip("/")).is_file()

    for template in ("index.html", "login.html"):
        html = (ROOT / "templates" / template).read_text(encoding="utf-8")
        assert "static_url('icons/bee-apple-touch-icon.png')" in html
        assert "icons/apple-touch-icon.png" not in html
