"""Build the fonts the HTML report embeds into src/datascope/fonts/.

Reports are single files that must render with no network access, so the
fonts are bundled with the package and inlined into every report as data:
URIs (see datascope.html_report). They are kept small, because every
report carries them:

* Roboto and Roboto Mono (variable weight, only the 400-600 the CSS uses),
  each split by character into chunks that a report embeds only when its
  text needs them: "core" (ASCII, general punctuation and every character
  the report templates use: in every report), "latin" (the rest of
  Latin-1: accented letters such as e-acute) and "latin-ext" (Latin
  Extended: e.g. L-stroke, n-caron). Other scripts fall back to the
  system sans/mono fonts.
* Material Symbols Outlined, subset to only the icons the report template
  uses (the full font is several MB), with its variation axes pinned to
  the settings the CSS uses. Rerun this script after adding an icon to
  the template; tests/test_html_report.py fails until you do.

Hinting is dropped throughout: it only matters on old Windows rasterisers.

    python scripts/update_fonts.py                 # download and build
    python scripts/update_fonts.py --source DIR    # build from fonts downloaded earlier

Downloading needs network access to fonts.googleapis.com, fonts.gstatic.com
and raw.githubusercontent.com (for the licence texts). Building needs
fontTools and brotli (pip install -e .[dev]).
"""
from __future__ import annotations

import argparse
import html
import io
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
FONT_DIR = ROOT / "src" / "datascope" / "fonts"

# Google Fonts serves woff2 only to browsers it recognises; any current
# Chrome user agent will do.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
TEXT_FONTS_CSS = "https://fonts.googleapis.com/css2?family=Roboto:wght@400..700&family=Roboto+Mono:wght@400..700"
ICON_FONT_CSS = ("https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:"
                 "opsz,wght,FILL,GRAD@20..40,400..500,0..1,0")
TEXT_SUBSETS = ("latin", "latin-ext")
LICENCES = {
    "OFL-Roboto.txt": "https://raw.githubusercontent.com/google/fonts/main/ofl/roboto/OFL.txt",
    "OFL-RobotoMono.txt": "https://raw.githubusercontent.com/google/fonts/main/ofl/robotomono/OFL.txt",
    "LICENSE-MaterialSymbols.txt": "https://raw.githubusercontent.com/google/material-design-icons/master/LICENSE",
}

# The weights the report CSS asks for (400 body, 500 and 600 emphasis;
# <b> is set to 600 too). A narrower variable range is a smaller font.
TEXT_WEIGHTS = (400, 600)
# Material Symbols as the CSS draws them: outlined at weight 400 and
# filled at 500, both at optical size 20.
ICON_AXES = {"opsz": 20, "wght": (400, 500), "FILL": (0, 1)}
# Always in "core": printable ASCII, no-break space and general
# punctuation (dashes, quotes, ellipsis, the spaces browsers put in dates).
CORE_BASE = set(range(0x20, 0x7F)) | {0xA0} | set(range(0x2000, 0x2070))


def used_icon_names(template: str) -> Set[str]:
    """Every Material Symbols ligature the report template can render."""
    patterns = [
        r"material-symbols-outlined[^\"]*\"[^>]*>([a-z0-9_]+)<",   # static <span ...>name</span>
        r"\bicon\('([a-z0-9_]+)'",                                 # icon('name', ...)
        r"\bicon\([^;]*?\|\|\s*'([a-z0-9_]+)'",                    # icon(MAP[key] || 'fallback', ...)
        r"\bicon:\s*'([a-z0-9_]+)'",                               # RUN_STATUS entries
        r"\biconName:\s*'([a-z0-9_]+)'",                           # KPI tiles
        r"\bscopeBlock\('([a-z0-9_]+)'",                           # data-quality scope headers
        r"\['[A-Z][^']*',\s*[^'\],][^\]]*?,\s*'([a-z0-9_]+)'\]",   # detail stat rows [label, value, icon]
    ]
    names: Set[str] = set()
    for p in patterns:
        names.update(re.findall(p, template))
    for obj in ("TYPE_ICON", "SEVERITY_ICON"):
        body = re.search(r"const " + obj + r" = \{(.*?)\};", template, re.S)
        if body is None:
            raise ValueError(f"{obj} not found in the report template")
        names.update(re.findall(r":\s*'([a-z0-9_]+)'", body.group(1)))
    return names


def _get(url: str) -> bytes:
    if not url.startswith("https://"):  # URLs also come from Google's CSS: never file:// or http://
        raise ValueError(f"refusing to fetch a non-https URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    # HTTPS only, checked above.
    with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310
        return resp.read()


def _font_faces(css: str) -> List[Tuple[str, str]]:
    """(subset comment, @font-face block) pairs from a Google Fonts css2 response."""
    return re.findall(r"/\*\s*([\w-]+)\s*\*/\s*(@font-face\s*\{.*?\})", css, re.S) or \
        [("", block) for block in re.findall(r"@font-face\s*\{.*?\}", css, re.S)]


def _slug(block: str) -> str:
    family = re.search(r"font-family:\s*'([^']+)'", block).group(1)
    return family.lower().replace(" ", "-")


def download(dest: Path, icons: List[str]) -> Path:
    """The Google Fonts originals, as roboto-latin.woff2 etc., into `dest`."""
    text_css = _get(TEXT_FONTS_CSS).decode()
    icon_css = _get(ICON_FONT_CSS + "&icon_names=" + urllib.parse.quote(",".join(icons))).decode()
    faces = [(s, b) for s, b in _font_faces(text_css) if s in TEXT_SUBSETS] + _font_faces(icon_css)
    for subset, block in faces:
        url = re.search(r"url\((https://[^)]+)\)", block).group(1)
        name = _slug(block) + (f"-{subset}" if subset else "") + ".woff2"
        (dest / name).write_bytes(_get(url))
    for fname, url in LICENCES.items():
        (FONT_DIR / fname).write_bytes(_get(url))
    return dest


def template_codepoints() -> Set[int]:
    """Every character the report templates can put on the page: literal
    text, HTML entities and JavaScript \\u escapes."""
    texts = [(ROOT / "src" / "datascope" / name).read_text(encoding="utf-8")
             for name in ("html_report.py", "static_report.py")]
    chars: Set[int] = set()
    for text in texts:
        chars |= {ord(c) for c in html.unescape(text)}
        chars |= {int(h, 16) for h in re.findall(r"\\u([0-9a-fA-F]{4})", text)}
    return {c for c in chars if c >= 0x20}


def unicode_range(codepoints: Iterable[int]) -> str:
    """'U+20-7E, U+A0, ...' from a set of code points."""
    cps = sorted(set(codepoints))
    parts, start = [], None
    for i, c in enumerate(cps):
        if start is None:
            start = c
        if i + 1 == len(cps) or cps[i + 1] != c + 1:
            parts.append(f"U+{start:X}" if start == c else f"U+{start:X}-{c:X}")
            start = None
    return ", ".join(parts)


def _build_font(src: Path, codepoints: Optional[Set[int]], axes: Dict[str, object]):
    """A woff2 subset of `src` (all of its characters if codepoints is
    None) with its variation axes limited to `axes`, and no hinting."""
    from fontTools import subset
    from fontTools.ttLib import TTFont
    from fontTools.varLib import instancer

    font = TTFont(src)
    options = subset.Options()
    options.hinting = False
    options.layout_features = ["*"]  # keep ligatures (the icons are ligatures) and kerning
    subsetter = subset.Subsetter(options)
    if codepoints is None:
        subsetter.populate(glyphs=font.getGlyphOrder())
    else:
        subsetter.populate(unicodes=codepoints)
    subsetter.subset(font)
    font = instancer.instantiateVariableFont(font, axes)
    font.flavor = "woff2"
    font.recalcTimestamp = False  # keep the source's date: rebuilding gives the same bytes
    out = io.BytesIO()
    font.save(out)
    cmap = {c for c in font.getBestCmap() or {} if c >= 0x20}
    return out.getvalue(), cmap if codepoints is None else cmap & codepoints


def build(src: Path, icons: List[str]) -> None:
    """Write the chunked, trimmed fonts and fonts.css into FONT_DIR."""
    core_extra = template_codepoints()
    for old in FONT_DIR.glob("*.woff2"):
        old.unlink()
    rules: List[str] = []
    for family, slug in (("Roboto", "roboto"), ("Roboto Mono", "roboto-mono")):
        from fontTools.ttLib import TTFont
        # Disjoint chunks (no control characters), so a report's text picks
        # out exactly the ones it needs: the space is only ever in "core".
        latin = {c for c in TTFont(src / f"{slug}-latin.woff2").getBestCmap() if c >= 0x20}
        ext = {c for c in TTFont(src / f"{slug}-latin-ext.woff2").getBestCmap() if c >= 0x20}
        core = latin & (CORE_BASE | core_extra)
        chunks = [("core", src / f"{slug}-latin.woff2", core),
                  ("latin", src / f"{slug}-latin.woff2", latin - core),
                  ("latin-ext", src / f"{slug}-latin-ext.woff2", ext - latin)]
        for name, path, cps in chunks:
            data, cmap = _build_font(path, cps, {"wght": TEXT_WEIGHTS})
            fname = f"{slug}-{name}.woff2"
            (FONT_DIR / fname).write_bytes(data)
            rules.append("@font-face {\n"
                         f"  font-family: '{family}';\n  font-style: normal;\n"
                         f"  font-weight: {TEXT_WEIGHTS[0]} {TEXT_WEIGHTS[1]};\n"
                         f"  src: url({fname}) format('woff2');\n"
                         f"  unicode-range: {unicode_range(cmap)};\n}}")
            print(f"  {fname}: {len(data) / 1024:.1f} KB, {len(cmap)} characters")
    data, _ = _build_font(src / "material-symbols-outlined.woff2", None, ICON_AXES)
    (FONT_DIR / "material-symbols-outlined.woff2").write_bytes(data)
    rules.append("@font-face {\n  font-family: 'Material Symbols Outlined';\n  font-style: normal;\n"
                 f"  font-weight: {ICON_AXES['wght'][0]} {ICON_AXES['wght'][1]};\n"
                 "  src: url(material-symbols-outlined.woff2) format('woff2');\n}")
    print(f"  material-symbols-outlined.woff2: {len(data) / 1024:.1f} KB, {len(icons)} icons")

    header = ("/* Generated by scripts/update_fonts.py - do not edit. Roboto and Roboto Mono: SIL Open Font\n"
              "   License 1.1; Material Symbols: Apache License 2.0. Licence texts are in this directory.\n"
              "   A report embeds only the faces whose unicode-range its text uses. */\n")
    (FONT_DIR / "fonts.css").write_text(header + "\n".join(rules) + "\n", encoding="utf-8")
    (FONT_DIR / "icons.txt").write_text("\n".join(icons) + "\n", encoding="utf-8")
    total = sum(f.stat().st_size for f in FONT_DIR.glob("*.woff2"))
    print(f"Wrote {len(rules)} font faces ({total / 1024:.1f} KB) to {FONT_DIR.relative_to(ROOT)}")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Download and build the fonts the report embeds.")
    parser.add_argument("--source", type=Path, default=None,
                        help="Build from Google Fonts files downloaded earlier (roboto-latin.woff2, "
                             "roboto-latin-ext.woff2, roboto-mono-latin.woff2, roboto-mono-latin-ext.woff2, "
                             "material-symbols-outlined.woff2) instead of downloading them")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT / "src"))
    from datascope.html_report import _TEMPLATE  # noqa: E402

    icons = sorted(used_icon_names(_TEMPLATE))
    FONT_DIR.mkdir(parents=True, exist_ok=True)
    if args.source:
        build(args.source, icons)
        return
    with tempfile.TemporaryDirectory() as tmp:
        build(download(Path(tmp), icons), icons)


if __name__ == "__main__":
    main()
