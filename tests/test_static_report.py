"""The static report (static=True / --static): the same report with no
JavaScript, rendered in Python. These pin that it has no script, escapes
hostile data, survives sparse profiles and only uses bundled icons."""
import importlib.util
import re
from html.parser import HTMLParser
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from datascope import profile
from datascope.bigquery import BigQueryProfiler
from datascope.cli import main
from datascope.core import DataProfiler
from datascope.html_report import _TEMPLATE, render_html
from datascope.static_report import fmt_num, fmt_pct, render_static_html

from test_bigquery import canned  # noqa: F401  (fixture)
from test_html_report import PAYLOADS

ROOT = Path(__file__).resolve().parent.parent


class _Doc(HTMLParser):
    """Collects tags, attributes and text; flags unbalanced markup."""
    VOID = {"meta", "input", "br", "img", "link", "hr"}

    def __init__(self, page):
        super().__init__()
        self.tags, self.attrs, self.text, self.stack, self.errors = [], [], [], [], []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend(attrs)
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.errors.append(tag)

    def handle_data(self, data):
        self.text.append(data)


def _rich_frame():
    rng = np.random.default_rng(3)
    n = 300
    churned = rng.random(n) < 0.3
    return pd.DataFrame({
        "customer_id": np.arange(n),
        "email": [f"user{i}@example.com" for i in range(n)],
        "amount": np.round(rng.gamma(2.0, 40.0, n), 2),
        "qty": rng.integers(-2, 9, n),
        "tier": rng.choice(["Free", "Pro", "Enterprise"], n),
        "active": ~churned,
        "signup": pd.to_datetime("2022-01-01") + pd.to_timedelta(rng.integers(0, 900, n), unit="D"),
        "churn_reason": np.where(churned, rng.choice(["Price", "Support"], n), None),
        "date_of_birth": (pd.to_datetime("1960-01-01") + pd.to_timedelta(rng.integers(0, 15000, n), unit="D")).strftime("%Y-%m-%d"),
        "notes": [None if rng.random() < 0.5 else "Some long free text note number %d about things" % i for i in range(n)],
        "version": 1,
    })


def _render(tmp_path, result, name="static.html"):
    out = tmp_path / name
    render_static_html(result, str(out))
    return out.read_text(encoding="utf-8")


def _assert_no_script(page):
    doc = _Doc(page)
    assert "script" not in doc.tags and "noscript" not in doc.tags
    assert not [a for a, _ in doc.attrs if a.lower().startswith("on")]
    assert not [v for _, v in doc.attrs if v and v.strip().lower().startswith("javascript:")]
    assert doc.errors == [] and doc.stack == []
    return doc


def test_static_report_has_no_javascript_and_csp_forbids_it(tmp_path):
    result = DataProfiler().profile(_rich_frame(), source_name="rich")
    page = _render(tmp_path, result)
    _assert_no_script(page)
    csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', page).group(1)
    assert "default-src 'none'" in csp and "script-src" not in csp  # no script source at all
    assert "http://" not in page and "https://" not in page
    assert page.count("url(data:font/woff2;base64,") == 3  # ASCII data: core text chunks + icons


def test_static_report_shows_every_section_and_column(tmp_path):
    df = _rich_frame()
    result = DataProfiler().profile(df, source_name="rich", references={"qty": "customer_id"})
    page = _render(tmp_path, result)
    for section in ("kpi-grid", "dq-section", "sensitive-panel", "columns-section", "run-section", "ri-panel", "pk-panel"):
        assert f'id="{section}"' in page
    # one card and one detail view per column, linked by #col-N
    for i, col in enumerate(result["columns"]):
        assert page.count(f'href="#col-{i}"') >= 1
        assert f'<section class="col-detail" id="col-{i}"' in page
    assert len(re.findall(r'<a class="col-card[ "]', page)) == len(df.columns)
    # personal data stays masked: the raw emails never reach the page
    assert "user1@example.com" not in page
    # one filter radio per semantic type, plus all / sensitive and the sorts
    assert page.count('name="col-filter"') == len(result["overview"]["type_distribution"]) + 2
    assert page.count('name="col-sort"') == 3


def test_hostile_values_are_escaped(tmp_path):
    rng = np.random.default_rng(0)
    n = 60
    data = {p: rng.normal(size=n) for p in PAYLOADS[:3]}  # hostile column names
    data["status"] = [PAYLOADS[i % len(PAYLOADS)] for i in range(n)]  # hostile top values
    result = DataProfiler().profile(pd.DataFrame(data))
    page = _render(tmp_path, result)
    doc = _assert_no_script(page)
    assert "img" not in doc.tags
    text = "".join(doc.text)
    for p in PAYLOADS:  # shown as text, intact
        assert p in text or p in {v for _, v in doc.attrs}


@pytest.mark.parametrize("frame", [pd.DataFrame(), pd.DataFrame({"only_col": ["a", "b", "c"]}),
                                   pd.DataFrame({"x": [np.nan] * 4, "y": [1, 1, 1, 1]})])
def test_sparse_profiles_render(tmp_path, frame):
    page = _render(tmp_path, DataProfiler().profile(frame))
    _assert_no_script(page)


def test_skipped_checks_explain_themselves(tmp_path):
    result = DataProfiler(correlations=False).profile(_rich_frame())
    page = _render(tmp_path, result)
    assert "Turned off for this run" in page
    assert 'id="run-strip"' in page


def test_bigquery_profile_renders(tmp_path, canned):  # noqa: F811
    result = BigQueryProfiler(client=canned).profile(table="proj.sales.orders")
    page = _render(tmp_path, result)
    _assert_no_script(page)
    assert "Storage" in page and "Not measured" in page
    assert "jo@example.com" not in page


def test_render_html_and_profile_take_static(tmp_path):
    df = _rich_frame()
    result = DataProfiler().profile(df)
    render_html(result, str(tmp_path / "a.html"), static=True)
    assert "<script" not in (tmp_path / "a.html").read_text(encoding="utf-8")
    profile(df, output_html=str(tmp_path / "b.html"), static=True)
    assert "<script" not in (tmp_path / "b.html").read_text(encoding="utf-8")
    profile(df, output_html=str(tmp_path / "c.html"))
    assert "<script>" in (tmp_path / "c.html").read_text(encoding="utf-8")  # interactive stays the default


def test_cli_static_flag(tmp_path, monkeypatch):
    src = tmp_path / "data.csv"
    _rich_frame().to_csv(src, index=False)
    out = tmp_path / "out.html"
    monkeypatch.setattr("sys.argv", ["datascope", str(src), "-o", str(out), "--static", "--quiet"])
    main()
    _assert_no_script(out.read_text(encoding="utf-8"))


def test_numbers_round_like_the_interactive_report():
    # JavaScript's toFixed rounds half away from zero; Python's format would give 8.2%.
    assert fmt_pct(8.25) == "8.3%" and fmt_pct(0.05, 3) == "0.050%" and fmt_pct(None) == "—"
    assert fmt_num(1234.5675) == "1,234.568" and fmt_num(4.0) == "4" and fmt_num(2.5) == "2.5"


def test_every_icon_the_static_report_uses_is_in_the_bundled_subset(tmp_path):
    """The font subset is built from the interactive template's icons
    (scripts/update_fonts.py): the static report must not need others."""
    spec = importlib.util.spec_from_file_location("update_fonts", ROOT / "scripts" / "update_fonts.py")
    update_fonts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(update_fonts)
    available = update_fonts.used_icon_names(_TEMPLATE)
    # icon("name", ...) calls and the ("Label", value, "icon") stat rows in the source...
    src = (ROOT / "src" / "datascope" / "static_report.py").read_text(encoding="utf-8")
    used = set(re.findall(r"""\bicon\(\s*["']([a-z0-9_]+)["']""", src))
    used |= set(re.findall(r'\(\s*"[A-Z][^"]*",[^()\n]*(?:\([^()\n]*\)[^()\n]*)*,\s*"([a-z0-9_]+)"\)', src))
    used |= set(re.findall(r'material-symbols-outlined[^"]*"[^>]*>([a-z0-9_]+)<', src))
    # ...and whatever a rich report actually renders
    page = _render(tmp_path, DataProfiler().profile(_rich_frame()))
    used |= set(re.findall(r'class="material-symbols-outlined[^"]*"[^>]*>([a-z0-9_]+)</span>', page))
    assert {"tag", "exposure_neg_1", "arrow_back"} <= used  # the patterns above do find them
    assert used - available == set()


@pytest.mark.parametrize("static", [True, False])
def test_report_is_fully_self_contained_and_works_offline(tmp_path, static):
    """Nothing is fetched when the report is opened: fonts and icons are
    inlined as data: URIs, and there is nothing else to load or call."""
    df = _rich_frame()
    df["city"] = ["Łódź", "Plzeň", "İzmir"] * 100  # needs every text-font chunk (ó is Latin-1)
    out = tmp_path / "r.html"
    render_html(DataProfiler().profile(df), str(out), static=static)
    page = out.read_text(encoding="utf-8")
    doc = _Doc(page)
    # no external resource of any kind: links stay on the page, nothing has a src
    assert not {"link", "img", "iframe", "object", "embed", "video", "audio", "source"} & set(doc.tags)
    assert not [a for a, _ in doc.attrs if a in ("src", "srcset", "data", "poster", "background")]
    assert all(v.startswith("#") for a, v in doc.attrs if a == "href")
    # every CSS url() is inline data, and there is no @import
    urls = re.findall(r"url\(([^)]*)\)", page)
    assert len(urls) == 7 and all(u.startswith("data:font/woff2;base64,") for u in urls)
    assert "@import" not in page
    # ...and the browser is told to refuse any request, should one slip in
    csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', page).group(1)
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
    assert directives["default-src"] == "'none'"
    assert directives["font-src"] == "data:" and directives["img-src"] == "data:"
    assert not {"connect-src", "frame-src", "media-src", "object-src"} & set(directives)
    if static:
        assert "fetch(" not in page and "XMLHttpRequest" not in page and "script-src" not in directives


# ------------------------------------------------------------------ font size
from datascope.html_report import _font_faces, _font_rules  # noqa: E402


def _font_bytes(page):
    return sum(len(u) for u in re.findall(r"url\(data:font/woff2;base64,[^)]*\)", page))


@pytest.mark.parametrize("static", [True, False])
@pytest.mark.parametrize("values, faces", [
    (["plain", "ascii"], 3),          # core Roboto + core Roboto Mono + icons
    (["José", "Zoë"], 5),             # + the Latin-1 chunks
    (["Łódź", "Plzeň"], 7),           # + Latin Extended (ó is Latin-1, the rest Latin Extended)
])
def test_reports_embed_only_the_font_chunks_their_text_needs(tmp_path, static, values, faces):
    out = tmp_path / "r.html"
    render_html(DataProfiler().profile(pd.DataFrame({"city": values * 10})), str(out), static=static)
    page = out.read_text(encoding="utf-8")
    assert page.count("url(data:font/woff2;base64,") == faces
    assert "Licence texts are in this directory" in page  # the font licence notice always comes along


@pytest.mark.parametrize("static", [True, False])
def test_fonts_stay_small(tmp_path, static):
    """Every report carries its fonts: about 52 KB for ASCII data (it was
    218 KB before the fonts were trimmed and split into chunks)."""
    out = tmp_path / "r.html"
    render_html(DataProfiler().profile(_rich_frame()), str(out), static=static)
    assert _font_bytes(out.read_text(encoding="utf-8")) < 60_000


def test_font_chunks_are_disjoint_and_cover_the_report_text():
    _, rules = _font_rules()
    text_rules = [r for _, r in rules if r is not None]
    assert len(text_rules) == 6  # (core, latin, latin-ext) x (Roboto, Roboto Mono)
    for family in ("'Roboto';", "'Roboto Mono';"):
        ranges = [r for block, r in rules if family in block and r is not None]
        covered = [set(c for lo, hi in r for c in range(lo, hi + 1)) for r in ranges]
        assert all(not (a & b) for i, a in enumerate(covered) for b in covered[i + 1:])
        assert all(c >= 0x20 for cs in covered for c in cs)  # no control characters
    # what the templates write needs only the core chunks (plus the icons)
    template_only = _font_faces(_TEMPLATE)
    assert template_only.count("@font-face") == 3
