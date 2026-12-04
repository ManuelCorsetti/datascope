"""Hostile data, opened in a real browser.

The other report tests read the HTML; these load reports built from
attacker-controlled column names and values into headless Chromium, with
JavaScript on, walk through every view, and fail if any injected script
runs, the Content-Security-Policy has to block anything (an escape was
missed), or the page tries to reach the network.

Needs Playwright and its Chromium (the CI security job installs them):
    pip install playwright && python -m playwright install chromium
Skipped otherwise, unless DATASCOPE_REQUIRE_BROWSER is set (as in CI's
security job), where a missing browser is a failure, not a skip.
"""
import os

import numpy as np
import pandas as pd
import pytest

from datascope.core import DataProfiler
from datascope.html_report import render_html

REQUIRED = bool(os.environ.get("DATASCOPE_REQUIRE_BROWSER"))
if REQUIRED:
    from playwright import sync_api
else:
    sync_api = pytest.importorskip("playwright.sync_api")

# Each payload, if it ever ran, would call alert() (caught as a dialog)
# or try to load something (caught as a request).
PAYLOADS = [
    "<img src=x onerror=alert(1)>",
    "<svg onload=alert(2)>",
    '"><script>alert(3)</script>',
    "'><img src=x onerror=alert(4)>",
    '" onmouseover="alert(5)" x="',
    "' onmouseover='alert(6)' x='",
    "</script><script>alert(7)</script>",
    "<!--<script>alert(8)</script>-->",
    "javascript:alert(9)",
    "<a href=javascript:alert(10)>x</a>",
    "<iframe src=javascript:alert(11)></iframe>",
    "<style>@import url(https://example.invalid/x.css)</style>",
    "<link rel=stylesheet href=https://example.invalid/y.css>",
    "${alert(12)}{{constructor.constructor('alert(13)')()}}",
    "__PROFILE_DATA_JSON__ __SETTINGS_DOC_JSON__ __SCRIPT_HASH__ __FONT_FACES__ __CSS__",
    "  </style><script>alert(14)</script>",
]


def _hostile_profile():
    rng = np.random.default_rng(1)
    n = 80
    data = {p: rng.normal(size=n) for p in PAYLOADS[:6]}                 # hostile column names (numeric)
    data[PAYLOADS[6]] = [PAYLOADS[i % len(PAYLOADS)] for i in range(n)]   # hostile name and top values
    data["notes"] = [PAYLOADS[(i * 7) % len(PAYLOADS)] + f" row {i}" for i in range(n)]
    data["ref"] = [PAYLOADS[i % 4] for i in range(n)]                     # a reference with hostile orphans
    data["email"] = [f"{PAYLOADS[i % 3]}@example.com" for i in range(n)]  # masked, but still escaped
    references = {"ref": ("<b>parent</b>\"'", pd.Series(PAYLOADS[:2]))}
    return DataProfiler().profile(pd.DataFrame(data), source_name=PAYLOADS[0], references=references)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # no browser installed
            if REQUIRED:
                raise
            pytest.skip(f"Chromium for Playwright is not available: {exc}")
        yield b
        b.close()


class _Watch:
    """Everything a page does that a report should never do."""

    def __init__(self, context, page, url):
        self.url, self.dialogs, self.requests, self.csp = url, [], [], []
        page.on("dialog", lambda d: (self.dialogs.append(d.message), d.dismiss()))
        context.on("request", lambda r: r.url != url and not r.url.startswith("data:") and self.requests.append(r.url))
        page.on("console", lambda m: "Content Security Policy" in m.text and self.csp.append(m.text))

    def check(self):
        assert self.dialogs == [], f"injected script ran: {self.dialogs}"
        assert self.requests == [], f"the report made requests: {self.requests}"
        assert self.csp == [], f"the CSP had to block something: {self.csp}"


def _hover_all(locator, limit):
    """Hover what is on screen (tooltips fire on hover); skip the rest."""
    for el in locator.all()[:limit]:
        if el.is_visible():
            el.hover(force=True, timeout=2000)


@pytest.mark.parametrize("static", [False, True])
def test_hostile_report_runs_no_injected_script(tmp_path, browser, static):
    out = tmp_path / ("static.html" if static else "interactive.html")
    result = _hostile_profile()
    render_html(result, str(out), static=static)
    url = out.as_uri()
    context = browser.new_context(java_script_enabled=True)  # on even for the static report
    page = context.new_page()
    watch = _Watch(context, page, url)
    page.goto(url)
    page.wait_for_load_state("load")

    # Interact with everything that renders data: hover tooltips, every
    # column's detail view, the filters. The security check runs whatever
    # happens: if injected markup broke the page, that is the failure to report.
    n = len(result["columns"])
    try:
        _hover_all(page.locator("[data-tip], [title]"), 150)
        if static:
            assert page.evaluate("document.scripts.length") == 0
            for i in range(n):
                page.goto(f"{url}#col-{i}")
                assert page.locator(f"#col-{i}").is_visible()
                _hover_all(page.locator(f"#col-{i} [title]"), 20)
            page.goto(url)
            for label in page.locator(".columns-toolbar label").all():
                label.click(force=True, timeout=2000)
        else:
            assert page.locator(".col-card").count() == n  # the page rendered: its script ran, the data's didn't
            for i in range(n):
                page.locator(".col-card").nth(i).click(force=True, timeout=2000)
                _hover_all(page.locator("#detail-content [data-tip]"), 20)
                page.locator("#back-btn").click(force=True, timeout=2000)
            for chip in page.locator(".chip").all():
                chip.click(force=True, timeout=2000)
            page.locator("#search-input").fill(PAYLOADS[1])
    finally:
        watch.check()

    # The hostile column names are shown as text, intact, not parsed as markup.
    page.goto(url)
    shown = page.evaluate("document.body.innerText")
    for p in PAYLOADS[:6]:
        assert p in shown
    context.close()
