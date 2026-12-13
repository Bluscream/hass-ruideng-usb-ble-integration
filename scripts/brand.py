"""Build the brand artwork: SVG sources in assets/brand/, PNGs for README and Home Assistant.

Reproducible: run from the repo root with
  docker run --rm -v "$PWD:/src" -w /src python:3.14 bash scripts/brand.sh
The SVGs are generated here so icon, logo and banner share one drawing.
"""

from __future__ import annotations

import sys
from pathlib import Path

TEAL_DARK = "#0f3d3e"
TEAL_LIGHT = "#14595b"
YELLOW = "#f5c518"
MONO = "'DejaVu Sans Mono', monospace"
SANS = "Inter, 'DejaVu Sans', sans-serif"

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets" / "brand"
HA_BRAND = ROOT / "custom_components" / "ruideng_usb_meter" / "brand"


def _defs(prefix: str) -> str:
    return (
        f'<defs><linearGradient id="{prefix}bg" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="{TEAL_DARK}"/><stop offset="1" stop-color="{TEAL_LIGHT}"/>'
        "</linearGradient></defs>"
    )


def _tile(prefix: str) -> str:
    """Return the 512x512 icon drawing (no <svg> wrapper)."""
    return (
        f'<rect width="512" height="512" rx="104" fill="url(#{prefix}bg)"/>'
        # USB-C plug stub on the left edge: metal tip and grip.
        '<rect x="34" y="226" width="40" height="60" rx="14" fill="#c9d6d6"/>'
        '<rect x="62" y="206" width="58" height="100" rx="18" fill="#e8f0f0"/>'
        # Meter body with its screen.
        '<rect x="104" y="136" width="368" height="240" rx="44" fill="#ffffff"/>'
        f'<rect x="128" y="160" width="320" height="192" rx="28" fill="{TEAL_DARK}"/>'
        # Lightning bolt.
        f'<path d="M196 188 L152 264 H186 L170 326 L224 236 H190 L210 188 Z" fill="{YELLOW}"/>'
        # Reading.
        f'<text x="336" y="284" text-anchor="middle" font-family="{MONO}" font-weight="700"'
        ' font-size="72" fill="#ffffff">5.00V</text>'
    )


def icon() -> str:
    """Return the square icon."""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">'
        f"{_defs('i')}{_tile('i')}</svg>\n"
    )


def logo(text_color: str) -> str:
    """Return the icon plus the wordmark, on transparent."""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="256"'
        ' viewBox="0 0 1200 256">'
        f'{_defs("l")}<g transform="scale(0.5)">{_tile("l")}</g>'
        f'<text x="296" y="160" font-family="{SANS}" font-weight="700" font-size="88"'
        f' fill="{text_color}">RuiDeng USB Meter</text></svg>\n'
    )


def banner() -> str:
    """Return the 1280x320 README banner."""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="320"'
        ' viewBox="0 0 1280 320">'
        f'{_defs("b")}<rect width="1280" height="320" fill="url(#bbg)"/>'
        '<g transform="translate(40 40) scale(0.46875)">'
        '<rect width="512" height="512" rx="104" fill="#ffffff" fill-opacity="0.08"/>'
        f"{_tile('b')}</g>"
        f'<text x="320" y="146" font-family="{SANS}" font-weight="700" font-size="46"'
        ' fill="#ffffff">RuiDeng USB Meter for Home Assistant</text>'
        f'<text x="320" y="206" font-family="{SANS}" font-size="26" fill="#cfe8e6">'
        "UM24C · UM25C · UM34C · TC66C —</text>"
        f'<text x="320" y="246" font-family="{SANS}" font-size="26" fill="#cfe8e6">'
        "Bluetooth LE, Bluetooth classic, USB serial, rd-usb</text></svg>\n"
    )


def main() -> None:
    """Write the SVGs, then render the PNGs."""
    import cairosvg  # noqa: PLC0415 - only needed when rendering, inside the container.

    ASSETS.mkdir(parents=True, exist_ok=True)
    HA_BRAND.mkdir(parents=True, exist_ok=True)
    sources = {
        "icon.svg": icon(),
        "logo.svg": logo("#ffffff"),
        "logo-light.svg": logo(TEAL_DARK),
        "banner.svg": banner(),
    }
    for name, svg in sources.items():
        (ASSETS / name).write_text(svg, encoding="utf-8")

    def render(source: str, target: Path, width: int) -> None:
        cairosvg.svg2png(bytestring=sources[source].encode(), write_to=str(target), output_width=width)

    render("banner.svg", ASSETS / "banner.png", 1280)
    render("icon.svg", ASSETS / "icon.png", 512)
    # Home Assistant 2026.10+ serves these from custom_components/<domain>/brand/ (brands
    # component, ALLOWED_IMAGES): icon 256/512, logo short side 128/256, dark_* for dark themes.
    for suffix, scale in (("", 1), ("@2x", 2)):
        render("icon.svg", HA_BRAND / f"icon{suffix}.png", 256 * scale)
        render("logo-light.svg", HA_BRAND / f"logo{suffix}.png", 600 * scale)
        render("logo.svg", HA_BRAND / f"dark_logo{suffix}.png", 600 * scale)
    sys.stdout.write("brand assets written\n")


if __name__ == "__main__":
    main()
