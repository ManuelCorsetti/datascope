"""
Renders a profile dict to a single, self-contained HTML file with no
JavaScript at all: every section is built here, in Python, and the
page uses only HTML and CSS.

For places that don't run scripts: email and SharePoint / Teams
previews, wikis and intranets whose Content-Security-Policy blocks inline
script, archives that strip <script>, and anyone who would rather not
open a file that runs code. It shows the same sections, numbers and
masking as the interactive report (html_report.py) and shares its CSS.
What JavaScript did is done here with plain HTML and CSS instead:

* Column details: one hidden section per column, shown by the CSS
  :target selector when a column card or name links to it (#col-N);
  the dashboard is hidden meanwhile (:has), and the browser's Back
  button returns to it. Printing shows every column's details.
* Filter and sort: radio buttons styled as chips; sibling selectors
  hide the columns a filter excludes and reorder the grid with the CSS
  `order` property, from per-card sort positions computed here. A CSS
  counter shows how many columns are listed. There is no text search:
  the browser's own find (Ctrl+F / Cmd+F) does that.
* Tooltips are native `title` attributes; commands and dbt snippets
  are selected in one click (user-select: all) instead of a Copy button.

Security: every data value goes through html.escape (text and quoted
attributes alike), and the Content-Security-Policy allows no script and
no network request at all.
"""
from __future__ import annotations

import html
import math
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, List, Optional

from .html_report import _CSS, _font_faces, _sanitize, _settings_doc

TYPE_COLOR = {
    "identifier": "var(--teal)", "continuous_numeric": "var(--teal)",
    "discrete_numeric_categorical": "var(--amber)", "categorical": "var(--amber)", "binary_categorical": "var(--amber)",
    "boolean": "var(--green)",
    "datetime": "var(--text-muted)", "datetime_string": "var(--text-muted)", "free_text": "var(--text-muted)",
    "high_cardinality_text": "var(--text-muted)",
    "constant": "var(--text-faint)", "empty": "var(--text-faint)", "unknown": "var(--text-faint)",
}
TYPE_ICON = {
    "identifier": "vpn_key", "continuous_numeric": "monitoring", "discrete_numeric_categorical": "numbers",
    "categorical": "sell", "binary_categorical": "toggle_on", "boolean": "toggle_on",
    "datetime": "calendar_month", "datetime_string": "calendar_month", "free_text": "description",
    "high_cardinality_text": "notes",
    "constant": "block", "empty": "inbox", "unknown": "help",
}
SEVERITY_COLOR = {"high": "var(--coral)", "warning": "var(--amber)", "info": "var(--teal)",
                  "sensitive": "var(--violet)", "suggested": "var(--green)"}
SEVERITY_ICON = {"high": "error", "warning": "warning", "info": "info", "sensitive": "shield", "suggested": "check_circle"}
SEVERITY_ORDER = {"high": 0, "sensitive": 1, "warning": 2, "info": 3}
SOFT_BG = {"var(--teal)": "var(--teal-soft)", "var(--amber)": "var(--amber-soft)", "var(--coral)": "var(--coral-soft)",
           "var(--violet)": "var(--violet-soft)", "var(--green)": "var(--green-soft)"}
RUN_STATUS = {
    "ran":              ("ran", "check_circle", "var(--green)"),
    "nothing_to_check": ("nothing to do", "check_circle", "var(--text-muted)"),
    "partial":          ("partial", "contrast", "var(--amber)"),
    "skipped":          ("skipped", "block", "var(--amber)"),
    "listed":           ("listed", "schedule", "var(--amber)"),
    "not_configured":   ("not set up", "add_circle", "var(--text-muted)"),
    "not_available":    ("not available", "do_not_disturb_on", "var(--text-faint)"),
}
EXTENDABLE = ("partial", "skipped", "listed")
SENS_GROUP = {"PII": "Personal data", "PHI": "Health data", "PCI": "Payment data"}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DASH = "—"


# ------------------------------------------------------------ formatting
def esc(s: Any) -> str:
    """Escape for HTML text and quoted attribute values alike."""
    return html.escape(str(s), quote=True)


def tip(s: str) -> str:
    """A title="" value; newlines kept as line breaks in the tooltip."""
    return esc(s).replace("\n", "&#10;")


def _is_num(n: Any) -> bool:
    return isinstance(n, (int, float)) and not isinstance(n, bool)


def fmt_int(n: Any) -> str:
    if n is None:
        return DASH
    return f"{round(n):,}" if _is_num(n) else str(n)


def _fixed(n: float, digits: int) -> Decimal:
    """Round half away from zero on the float's exact value, as
    JavaScript's toFixed / toLocaleString do (Python's format rounds
    half to even), so both reports show the same figures."""
    return Decimal(n).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def fmt_pct(n: Any, digits: int = 1) -> str:
    return DASH if n is None else f"{_fixed(float(n), digits)}%"


def fmt_num(n: Any) -> str:
    if n is None:
        return DASH
    if not _is_num(n):
        return str(n)
    if float(n).is_integer():
        return fmt_int(n)
    text = f"{_fixed(float(n), 3):,.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def fmt_bytes(n: Any) -> str:
    if n is None:
        return DASH
    if n < 1024:
        return f"{n} B"
    units = ["KB", "MB", "GB", "TB", "PB"]
    i = -1
    n = float(n)
    while True:
        n /= 1024
        i += 1
        if not (n >= 1024 and i < len(units) - 1):
            break
    return f"{n:.{1 if i == 0 else 2}f} {units[i]}"


def title_case(s: Any) -> str:
    return re.sub(r"\b\w", lambda m: m.group(0).upper(), str(s).replace("_", " "))


def fmt_setting(v: Any) -> str:
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))  # as JavaScript's String(5.0) shows it
    return str(v)


def fmt_generated_at(value: Any) -> str:
    try:
        d = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return d.strftime("%Y-%m-%d %H:%M") + (" " + d.strftime("%Z") if d.tzinfo else "")


def soft_bg(color: str) -> str:
    return SOFT_BG.get(color, "var(--surface-2)")


def icon(name: str, size: Optional[str] = None, style: Optional[str] = None, filled: bool = False) -> str:
    cls = "material-symbols-outlined icon" + (f" icon-{size}" if size else "") + (" icon-fill" if filled else "")
    return f'<span class="{cls}"' + (f' style="{style}"' if style else "") + f' aria-hidden="true">{name}</span>'


def _type_color(t: Any) -> str:
    return TYPE_COLOR.get(t, "var(--text-muted)")


def _type_icon(t: Any) -> str:
    return TYPE_ICON.get(t, "help")


# ------------------------------------------------------------- the report
class _Report:
    def __init__(self, profile: Dict[str, Any], settings_doc: List[Dict[str, Any]]):
        self.p = profile
        self.meta = profile.get("meta") or {}
        self.overview = profile.get("overview") or {}
        self.columns: List[Dict[str, Any]] = profile.get("columns") or []
        self.settings_doc = settings_doc
        self.col_ids = {c["name"]: f"col-{i}" for i, c in enumerate(self.columns)}

    # ---------------------------------------------------------- helpers
    def setting(self, name: str, fallback: Any) -> Any:
        s = self.meta.get("settings") or {}
        return s.get(name, fallback)

    def check(self, check_id: str) -> Optional[Dict[str, Any]]:
        return next((c for c in self.meta.get("checks") or [] if c.get("id") == check_id), None)

    def col_link(self, name: str, extra: str = "") -> str:
        """A column name linking to its details (plain text if unknown)."""
        cid = self.col_ids.get(name)
        if cid is None:
            return f'<span class="alert-col"{extra}>{esc(name)}</span>'
        return f'<a class="alert-col-link" href="#{cid}" title="Open column details"{extra}>{esc(name)}</a>'

    @staticmethod
    def is_masked(col: Dict[str, Any]) -> bool:
        return bool((col.get("sensitive") or {}).get("is_sensitive"))

    def or_hidden(self, col: Dict[str, Any], v: Any, fmt: Callable[[Any], str]) -> str:
        return "hidden" if v is None and self.is_masked(col) else fmt(v)

    # ---------------------------------------------------------- page
    def render(self) -> str:
        m = self.meta
        source = str(m.get("source_name", ""))
        csp = ("default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; "
               "base-uri 'none'; form-action 'none'")
        body = self.body()
        return "".join([
            '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="UTF-8">\n',
            f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n',
            '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n',
            f"<title>Data Profile {DASH} {esc(source)}</title>\n",
            # only the font chunks for the characters this page shows
            "<style>\n", _font_faces(html.unescape(body) + source), "\n", _CSS, self.static_css(), "</style>\n</head>\n",
            body, "</html>\n",
        ])

    def body(self) -> str:
        m = self.meta
        source = str(m.get("source_name", ""))
        return "".join([
            "<body>\n",
            '<header class="topbar"><div class="topbar-inner">',
            '<div class="brand"><span class="material-symbols-outlined brand-mark icon">dataset</span>'
            '<span class="brand-text">DATA PROFILE</span></div>',
            f'<div class="topbar-meta"><span id="source-name">{esc(source)}</span><span class="dot">&middot;</span>'
            f'{icon("schedule", "sm")}<span id="generated-at">{esc(fmt_generated_at(m.get("generated_at", "")))}</span></div>',
            "</div></header>\n",
            '<main>\n<div id="view-dashboard">\n',
            self.hero(), self.run_strip(), self.quality(), self.sensitive(),
            '<section class="two-col">',
            '<div class="panel"><div class="panel-title">' + icon("category") + "Type distribution</div>"
            + self.type_distribution() + "</div>",
            '<div class="panel"><div class="panel-title">' + icon("scatter_plot") +
            'Correlation <span class="panel-sub">Pearson &middot; numeric columns</span></div>'
            '<div class="heatmap-scroll">' + self.correlation() + "</div></div>",
            "</section>\n",
            self.missing_corr(), self.pk_candidates(), self.dependencies(), self.referential_integrity(),
            self.column_grid(), self.run_summary(),
            "</div>\n",
            '<div id="view-detail">\n', "".join(self.detail(i, c) for i, c in enumerate(self.columns)), "</div>\n",
            "</main>\n",
            '<footer class="footer">' + icon("lock", "sm", "vertical-align:-2px") +
            " Values from columns that look like personal or sensitive data are masked wherever the report lists them. "
            "Type and quality-rule suggestions are heuristic &mdash; verify before enforcing."
            '<br>Static report: HTML and CSS only, no JavaScript.</footer>\n',
            "</body>\n",
        ])

    # ---------------------------------------------------------- CSS
    def static_css(self) -> str:
        """The rules only this report needs: links in place of buttons,
        :target detail views, and the CSS-only filter / sort controls."""
        css = [r"""
/* ---- static report (no JavaScript) ---- */
/* No entrance animations: they start hidden (fill-mode both), and a viewer
   that doesn't run them would show blank cards. */
.kpi-grid, .panel, .columns-section, .kpi-card, .col-card { animation: none; }
a.kpi-card, a.col-card, a.back-btn, .alert-col-link { text-decoration: none; }
a.kpi-card, a.col-card { color: inherit; }
.alert-col-link:hover { text-decoration: underline; }
.col-detail { display: none; scroll-margin-top: 76px; }
.col-detail:target { display: block; }
body:has(.col-detail:target) #view-dashboard { display: none; }
#run-strip-link { white-space: nowrap; }
.ctl { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; pointer-events: none; }
.columns-toolbar label.chip { user-select: none; }
.columns-section { counter-reset: shown; }
.col-card { counter-increment: shown; order: var(--o-name); }
.column-shown { margin-top: 12px; font-size: 12px; color: var(--text-faint); font-family: var(--font-mono); }
.column-shown::before { content: "Showing " counter(shown) " of " attr(data-total) " columns"; }
.search-hint { font-size: 12px; color: var(--text-faint); flex: 1 1 220px; }
.select-all { user-select: all; cursor: text; }
.code-hint { text-transform: none; letter-spacing: 0; font-family: var(--font-sans); font-size: 11px; color: var(--text-faint); font-weight: 400; }
#cs-missing:checked ~ .column-grid .col-card { order: var(--o-missing); }
#cs-unique:checked ~ .column-grid .col-card { order: var(--o-unique); }
#cf-sensitive:checked ~ .column-grid .col-card:not(.is-sensitive) { display: none; }
@media print {
  .topbar { position: static; }
  .columns-toolbar, .column-shown, .back-btn, .ctl { display: none !important; }
  .col-detail { display: block; break-before: page; }
  body:has(.col-detail:target) #view-dashboard { display: block; }
  .col-card { order: var(--o-name) !important; display: block !important; }
}
"""]
        ids = ["cf-all", "cf-sensitive", "cs-name", "cs-missing", "cs-unique"]
        ids += [f"cf-t{i}" for i in range(len(self._types()))]
        for i in range(len(self._types())):
            css.append(f"#cf-t{i}:checked ~ .column-grid .col-card:not(.t{i}) {{ display: none; }}\n")
        sensitive_chip = ".chip-sensitive"
        for cid in ids:
            active = f'#{cid}:checked ~ .columns-toolbar label[for="{cid}"]'
            css.append(f"{active} {{ border-color: var(--teal); color: var(--teal); background: var(--teal-soft); }}\n")
            css.append(f'#{cid}:focus-visible ~ .columns-toolbar label[for="{cid}"] '
                       "{ outline: 2px solid var(--teal); outline-offset: 2px; }\n")
        css.append(f'#cf-sensitive:checked ~ .columns-toolbar label{sensitive_chip} '
                   "{ border-color: var(--violet); color: var(--violet); background: var(--violet-soft); }\n")
        return "".join(css)

    # ---------------------------------------------------------- tiles
    def kpi_tile(self, t: Dict[str, Any], i: int) -> str:
        inner = (f'<div class="kpi-icon-badge" style="--badge-color:{t["color"]};--badge-bg:{soft_bg(t["color"])}">'
                 + icon(t["icon"], "xl", None, True) + "</div>"
                 + f'<div class="kpi-value">{esc(t["value"])}</div>'
                 + f'<div class="kpi-label">{esc(t["label"])}</div>'
                 + (f'<div class="kpi-sub">{esc(t["sub"])}</div>' if t.get("sub") else "")
                 + (f'<div class="kpi-bar"><span style="width:{t["bar"]}%; background:{t["bar_color"]}"></span></div>'
                    if t.get("bar") is not None else ""))
        href = t.get("href")
        if not href:
            return f'<div class="kpi-card" style="--i:{i + 1}">{inner}</div>'
        return (f'<a class="kpi-card kpi-link" style="--i:{i + 1}" href="#{href}" title="{esc(t["hint"])}">'
                f'<span class="kpi-link-arrow">{icon("arrow_downward", "sm")}</span>{inner}</a>')

    def hero(self) -> str:
        m, o = self.meta, self.overview
        n_sens = o.get("sensitive_columns_count") or 0
        mem = m.get("memory_mb")
        tiles = [
            {"label": "Rows", "value": fmt_int(m.get("n_rows")), "icon": "table_rows", "color": "var(--teal)"},
            {"label": "Columns", "value": fmt_int(m.get("n_cols")), "icon": "view_column", "color": "var(--teal)",
             "href": "columns-section" if self.columns else None, "hint": "Show all columns"},
            {"label": "Personal & sensitive columns", "value": fmt_int(n_sens), "icon": "shield_person",
             "color": "var(--violet)" if n_sens > 0 else "var(--text-faint)",
             "href": "sensitive-panel", "hint": "What was flagged, and why"},
            {"label": "Storage" if m.get("engine") in ("bigquery", "athena") else "Memory",
             "value": DASH if mem is None else f"{fmt_setting(mem)} MB", "icon": "memory", "color": "var(--text-muted)"},
        ]
        return '<section class="kpi-grid" id="kpi-grid">' + "".join(self.kpi_tile(t, i) for i, t in enumerate(tiles)) + "</section>\n"

    # ---------------------------------------------------------- quality
    def alert_rows(self, alerts: List[Dict[str, Any]], empty_msg: str) -> str:
        if not alerts:
            return f'<div class="alert-empty">{icon("check_circle", "sm")} {esc(empty_msg)}</div>'
        rows = []
        for a in sorted(alerts, key=lambda a: SEVERITY_ORDER.get(a.get("severity"), 9)):
            sev = a.get("severity")
            col = (self.col_link(a["column"]) + " — ") if a.get("column") else ""
            rows.append(f'<div class="alert-row" style="--sev-color:{SEVERITY_COLOR.get(sev, "var(--border)")}">'
                        f'<span class="alert-glyph">{icon(SEVERITY_ICON.get(sev, "info"), "sm")}</span>'
                        f'<span class="alert-msg">{col}{esc(a.get("message", ""))}</span></div>')
        return '<div class="alert-list">' + "".join(rows) + "</div>"

    def scope_block(self, tag_icon: str, tag: str, desc: str, tiles: List[Dict[str, Any]],
                    alerts: List[Dict[str, Any]], empty_msg: str) -> str:
        return (f'<div class="dq-scope-head"><span class="scope-tag">{icon(tag_icon, "sm")}{esc(tag)}</span>'
                f'<span class="scope-desc">{esc(desc)}</span></div>'
                '<div class="dq-tiles">' + "".join(self.kpi_tile(t, i) for i, t in enumerate(tiles)) + "</div>"
                f'<div class="dq-alerts-head">{icon("warning", "sm")}Alerts <span class="count">{len(alerts)}</span></div>'
                + self.alert_rows(alerts, empty_msg))

    def quality(self) -> str:
        m, o, cols = self.meta, self.overview, self.columns
        alerts = o.get("alerts") or []
        completeness = max(0.0, 100 - (o.get("total_missing_pct") or 0))
        c_color = "var(--green)" if completeness > 90 else "var(--amber)" if completeness > 70 else "var(--coral)"
        total_cells = (m.get("n_rows") or 0) * len(cols)
        dup = m.get("duplicate_rows")
        table_tiles = [
            {"label": "Completeness", "value": fmt_pct(completeness) if cols else DASH,
             "sub": (f"{fmt_int(total_cells - (o.get('total_missing_cells') or 0))} of {fmt_int(total_cells)} cells filled"
                     if total_cells else "no cells"),
             "bar": completeness if total_cells else None, "bar_color": c_color, "icon": "task_alt", "color": c_color},
            {"label": "Duplicate rows", "value": fmt_int(dup) if dup is not None else "Not measured",
             "sub": ((f"{fmt_pct(m.get('duplicate_rows_pct'))} of rows are exact copies" if dup else "no exact copies")
                     if dup is not None else "not computed by this engine"),
             "icon": "content_copy",
             "color": "var(--text-faint)" if dup is None else "var(--amber)" if dup > 0 else "var(--green)"},
        ]
        with_missing = sum(1 for c in cols if (c.get("missing") or 0) > 0)
        constant = sum(1 for c in cols if c.get("semantic_type") == "constant")
        column_tiles = [
            {"label": "Columns with missing values", "value": f"{fmt_int(with_missing)} / {fmt_int(len(cols))}",
             "sub": ("sort the columns below by missing %" if with_missing
                     else "every column fully populated" if cols else "no columns"),
             "icon": "help", "color": "var(--amber)" if with_missing else "var(--green)",
             "href": "columns-section" if with_missing else None, "hint": "Go to the columns, then sort by missing %"},
            {"label": "Constant columns", "value": fmt_int(constant),
             "sub": "single distinct value" if constant else "none" if cols else "no columns",
             "icon": "block", "color": "var(--amber)" if constant else "var(--green)",
             "href": "columns-section" if constant else None, "hint": "Go to the columns, then filter to Constant"},
        ]
        table = self.scope_block("table", "Table level", "The dataset as a whole and relationships between columns",
                                 table_tiles, [a for a in alerts if not a.get("column")], "No table-level alerts.")
        column = self.scope_block("view_column", "Column level", "Individual columns — click a name for details",
                                  column_tiles, [a for a in alerts if a.get("column")], "No column-level alerts.")
        return ('<section class="panel" id="dq-section"><div class="panel-title">' + icon("fact_check") + "Data quality</div>"
                f'<div class="dq-grid"><div class="dq-scope" id="dq-table">{table}</div>'
                f'<div class="dq-scope" id="dq-column">{column}</div></div></section>\n')

    # ---------------------------------------------------------- sensitive
    @staticmethod
    def sens_group(sv: Dict[str, Any]) -> str:
        return sv.get("category_label") or SENS_GROUP.get(sv.get("category")) or sv.get("category") or "Sensitive data"

    @staticmethod
    def sens_type(sv: Dict[str, Any]) -> str:
        return sv.get("type_label") or str(sv.get("type") or "").replace("_", " ")

    def sens_label(self, sv: Dict[str, Any]) -> str:
        return f"{self.sens_group(sv)}: {self.sens_type(sv)}"

    def sensitive(self) -> str:
        cols = sorted((c for c in self.columns if self.is_masked(c)), key=lambda c: -c["sensitive"].get("confidence", 0))
        min_conf = self.setting("sensitive_alert_min_confidence", 0.7)
        bq = self.meta.get("engine") in ("bigquery", "athena")
        wh_name = "Athena" if self.meta.get("engine") == "athena" else "BigQuery"
        out = ('<p class="sens-intro">datascope checks every column’s <b>name</b>'
               + ("" if bq else " and a <b>sample of its values</b>")
               + " for <b>personal data</b> (PII: names, email addresses, phone numbers, postal addresses, ID numbers, "
                 "dates of birth), <b>health data</b> (PHI: medical records, diagnoses, medication) and <b>payment data</b> "
                 "(PCI: card and bank account numbers). Values from flagged columns are <b>masked wherever this report "
                 "lists them</b> (top values and examples), and their minimum, maximum, quartiles and earliest / latest "
                 "date are left out, since each of those is a real value. Averages, counts and the length of the date "
                 "range are still shown. This is pattern matching to point you at columns worth a review, not a "
                 "compliance decision."
               + (f" On {wh_name} only column names are checked: checking values would mean pulling them out of "
                  "the warehouse." if bq else "") + "</p>")
        if not cols:
            out += f'<div class="empty-state">{icon("check_circle", "sm")} No column looks like personal or sensitive data.</div>'
        else:
            rows = []
            for c in cols:
                sv = c["sensitive"]
                conf = sv.get("confidence") or 0
                why = " ".join(sv.get("reasons") or []) or ", ".join(sv.get("detected_by") or []).replace("_", " ")
                note = "alert raised" if conf >= min_conf else f"below the alert threshold ({round(min_conf * 100)}%)"
                rows.append(f"<tr><td>{self.col_link(c['name'])}</td>"
                            f'<td><span class="sens-kind">{esc(self.sens_group(sv))}</span></td>'
                            f"<td>{esc(self.sens_type(sv))}</td>"
                            f'<td class="sens-why">{esc(why)}</td>'
                            f'<td class="sens-conf">{round(conf * 100)}%<span class="panel-sub">{esc(note)}</span></td></tr>')
            out += ('<table class="sens-table"><thead><tr><th>Column</th><th>Kind</th><th>Looks like</th><th>Why</th>'
                    "<th>Confidence</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
        return ('<section class="panel" id="sensitive-panel"><div class="panel-title">' + icon("shield_person") +
                'Personal &amp; sensitive data <span class="panel-sub">columns that look like they identify people, '
                "or hold health or payment data</span></div>" + out + "</section>\n")

    # ---------------------------------------------------------- overview charts
    def type_distribution(self) -> str:
        dist = self.overview.get("type_distribution") or {}
        entries = sorted(dist.items(), key=lambda e: -e[1])
        if not entries:
            return '<div class="empty-state">No columns.</div>'
        top = max([n for _, n in entries] + [1])
        return "".join(
            '<div class="dist-row">'
            f'<span class="dist-label row-icon">{icon(_type_icon(t), None, "color:" + _type_color(t), True)} {esc(title_case(t))}</span>'
            f'<span class="dist-bar-track"><span class="dist-bar-fill" style="width:{n / top * 100}%; background:{_type_color(t)}"></span></span>'
            f'<span class="dist-count">{n}</span></div>'
            for t, n in entries)

    @staticmethod
    def heatmap(data: Optional[Dict[str, Any]], empty_msg_html: str) -> str:
        if not data or len(data.get("columns") or []) < 2:
            return f'<div class="empty-state">{empty_msg_html}</div>'
        cols = [str(c) for c in data["columns"]]

        def short(s: str) -> str:
            return s[:10] + "…" if len(s) > 11 else s
        out = ['<table class="heatmap"><thead><tr><th></th>']
        out += [f'<th class="heat-col-head" title="{esc(c)}">{esc(short(c))}</th>' for c in cols]
        out.append("</tr></thead><tbody>")
        for i, row in enumerate(cols):
            out.append(f'<tr><th class="heat-row-head" title="{esc(row)}">{esc(short(row))}</th>')
            for j, col in enumerate(cols):
                v = data["matrix"][i][j]
                if v is None:
                    out.append(f'<td class="heat-cell" title="{tip(row + " × " + col)}">{DASH}</td>')
                    continue
                t = max(-1.0, min(1.0, float(v)))
                target = (26, 115, 232) if t >= 0 else (217, 48, 37)
                f = abs(t)
                rgb = ",".join(str(int(math.floor(c + (tc - c) * f + 0.5))) for c, tc in zip((241, 243, 244), target))
                fg = "var(--bg)" if f > 0.4 else "var(--text-muted)"
                out.append(f'<td class="heat-cell" style="background:rgb({rgb}); color:{fg}" '
                           f'title="{tip(f"{row} × {col}" + chr(10) + f"{v:.2f}")}">{v:.2f}</td>')
            out.append("</tr>")
        out.append("</tbody></table>")
        return "".join(out)

    def empty_reason(self, check_id: str, fallback: str) -> str:
        c = self.check(check_id)
        if not c:
            return esc(fallback)
        if c.get("status") == "skipped":
            return f"Turned off for this run. Rerun with <code>{esc(' '.join(c.get('flags') or []))}</code> to compute it."
        return esc(c.get("detail", ""))

    def correlation(self) -> str:
        return self.heatmap(self.p.get("correlations"),
                            self.empty_reason("correlations", "Fewer than two numeric columns — nothing to correlate."))

    def missing_corr(self) -> str:
        c = self.check("missing_correlation")
        data = self.p.get("missing_correlation")
        if not data and not (c and c.get("status") == "skipped"):
            return ""
        body = self.heatmap(data, self.empty_reason("missing_correlation", "Not enough columns with partial missingness."))
        return ('<section class="panel" id="missing-corr-section"><div class="panel-title">' + icon("link") +
                'Missing-value correlation <span class="panel-sub">columns that tend to be null together</span></div>'
                f'<div class="heatmap-scroll">{body}</div></section>\n')

    def pk_candidates(self) -> str:
        cands = self.p.get("pk_candidates") or []
        if not cands:
            return ""
        rows = "".join(
            f'<div class="pk-row"><span class="pk-type">{"Single column" if c.get("type") == "single" else "Composite"}</span>'
            f'<span class="pk-cols">{" + ".join(esc(x) for x in c.get("columns") or [])}</span></div>' for c in cands)
        return ('<section class="panel" id="pk-panel"><div class="panel-title">' + icon("key") +
                f"Primary-key candidates</div>{rows}</section>\n")

    def dependencies(self) -> str:
        fds = self.p.get("column_dependencies") or []
        if not fds:
            return ""
        rows = []
        for fd in fds:
            exact = fd["purity"] >= 0.999999
            label = "always" if exact else f"{fd['purity'] * 100:.1f}%"
            t = (f"{fd['determinant']} determines {fd['dependent']} with no exceptions across {fd['support_rows']} row(s)."
                 if exact else
                 f"{fd['determinant']} determines {fd['dependent']} in {label} of {fd['support_rows']} row(s) — "
                 f"{fd['violation_count']} exception(s).")
            rows.append('<div class="fd-row">'
                        f'<span class="fd-expr" title="{tip(t)}"><b>{esc(fd["determinant"])}</b> '
                        f'<span class="fd-arrow">→</span> <b>{esc(fd["dependent"])}</b></span>'
                        f'<span class="fd-support">{fd["distinct_determinant_values"]} value(s)</span>'
                        f'<span class="fd-purity {"fd-purity-exact" if exact else "fd-purity-partial"}">{label}</span></div>')
        return ('<section class="panel" id="fd-panel"><div class="panel-title">' + icon("account_tree") +
                'Column relationship dependencies <span class="panel-sub">one column&rsquo;s value determines '
                'another&rsquo;s</span></div><p class="sens-intro"><b>A &rarr; B</b> means every row with the same value '
                "of A has the same value of B, like zip code &rarr; state. That can point to a redundant column (B could "
                "be looked up from A), an undocumented business rule, or, when it holds for almost all rows, the few rows "
                "that break the rule and are worth checking.</p>" + "".join(rows) + "</section>\n")

    def referential_integrity(self) -> str:
        checks = list(self.p.get("referential_integrity") or [])
        checks.sort(key=lambda r: (not (r.get("orphans") or 0) > 0, r.get("source") != "declared"))
        suggestions = self.p.get("reference_suggestions") or []
        listed = [s for s in suggestions if s.get("status") == "listed"]
        over = sum(1 for s in suggestions if s.get("status") == "over_limit")
        if not checks and not listed and not over:
            return ""
        high_pct = self.setting("ri_high_orphan_pct", 5)
        rows = []
        for r in checks:
            bad = (r.get("orphans") or 0) > 0
            sev = ("var(--green)" if not bad else
                   "var(--coral)" if r.get("source") == "declared" and r.get("orphan_pct", 0) > high_pct else "var(--amber)")
            if bad:
                pct = r.get("orphan_pct") or 0
                status = (icon("link_off", "sm") + f"{fmt_int(r['orphans'])} orphan row{'' if r['orphans'] == 1 else 's'}"
                          f" · {fmt_pct(pct, 3 if pct < 0.1 else 1)}")
                samples = ", ".join(f"<code>{esc(s['value'])}</code>" + (f" ×{fmt_int(s['count'])}" if s.get("count", 0) > 1 else "")
                                    for s in r.get("sample_orphans") or [])
                n_vals = r.get("orphan_values") or 0
                detail = (f"{fmt_int(n_vals)} value{'' if n_vals == 1 else 's'} not found in <code>{esc(r['references'])}</code>"
                          + (f", e.g. {samples}" if samples else "")
                          + (" …" if n_vals > len(r.get("sample_orphans") or []) else ""))
            else:
                status = icon("check", "sm") + "all matched"
                detail = f"All {fmt_int(r.get('checked'))} non-null values found in <code>{esc(r['references'])}</code>."
            t = ("Suggested from the column names and data — not declared. Verify it really is a reference."
                 if r.get("source") == "suggested" else "Declared check.")
            text_note = (' <span class="panel-sub">(compared as text: the two columns have different types)</span>'
                         if r.get("compared_as") == "text" else "")
            rows.append('<div class="ri-row"><div class="ri-head">'
                        f'<span class="ri-expr">{self.col_link(r["column"])} <span class="fd-arrow">→</span> <b>{esc(r["references"])}</b></span>'
                        f'<span class="ri-tag" title="{tip(t)}">{"suggested" if r.get("source") == "suggested" else "declared"}</span>'
                        f'<span class="ri-tag">{"same table" if r.get("same_table") else "other table"}</span>'
                        f'<span class="ri-status" style="--sev-color:{sev};--sev-bg:{soft_bg(sev)}">{status}</span>'
                        f'</div><div class="ri-detail">{detail}{text_note}</div></div>')
        for sg in listed:
            est = sg.get("estimated_bytes")
            rows.append('<div class="ri-row"><div class="ri-head">'
                        f'<span class="ri-expr">{self.col_link(sg["column"])} <span class="fd-arrow">→</span> <b>{esc(sg["references"])}</b></span>'
                        '<span class="ri-tag">suggested</span><span class="ri-tag">same table</span>'
                        '<span class="ri-status" style="--sev-color:var(--text-muted);--sev-bg:var(--surface-2)">'
                        + icon("schedule", "sm") + "not checked</span></div>"
                        '<div class="ri-detail">Looks like a reference from its name and data, but checking it is an extra query'
                        + (f" (about {fmt_bytes(est)} scanned)" if est is not None else "")
                        + ". Rerun with <code>--suggested-references check</code>.</div></div>")
        if over:
            rows.append(f'<div class="ri-row"><div class="ri-detail">{over} more possible reference{"" if over == 1 else "s"}'
                        " over the limit — raise <code>--max-reference-suggestions</code> (see the run summary).</div></div>")
        return ('<section class="panel" id="ri-panel"><div class="panel-title">' + icon("conversion_path") +
                'Referential integrity <span class="panel-sub">do referenced values exist in their key column?</span></div>'
                + "".join(rows) + "</section>\n")

    # ---------------------------------------------------------- run summary
    def _extendable(self) -> List[Dict[str, Any]]:
        return [c for c in self.meta.get("checks") or [] if c.get("status") in EXTENDABLE]

    def _sample_short(self) -> str:
        sm = self.meta.get("sample")
        if not sm:
            return ""
        rows = sm.get("table_rows")
        return (f"This report profiles a {fmt_num(sm.get('percent'))}% sample ({fmt_int(sm.get('sample_rows'))} rows) of "
                f"{esc(sm.get('table'))}" + (f", which has {fmt_int(rows)} rows" if rows is not None else "") + ".")

    def run_strip(self) -> str:
        if not self.meta.get("checks"):
            return ""
        ext = self._extendable()
        sm = self.meta.get("sample")
        if not ext and not sm:
            return ""
        text = (self._sample_short() + " " if sm else "") + (
            f"{len(ext)} check{' was' if len(ext) == 1 else 's were'} capped, skipped or only listed in this run: "
            + ", ".join(esc(c.get("name")) for c in ext) + "." if ext else "")
        link = "See how to extend it" if ext else "See the full-table projection"
        return (f'<div class="run-strip" id="run-strip">{icon("info", "sm", "color:var(--amber)")}<span>{text}</span>'
                f'<a href="#run-section" id="run-strip-link">{link} ↓</a></div>\n')

    @staticmethod
    def cmd_block(title: str, cmd: Dict[str, Any], note: str) -> str:
        return (f'<div class="run-cmd"><div class="run-cmd-head"><span>{esc(title)}</span>'
                '<span class="code-hint">click the command to select it</span></div>'
                f'<pre class="code-block"><code class="select-all">{esc(cmd.get("text", ""))}</code></pre>'
                + (f'<div class="run-cmd-note">{note}</div>' if note else "") + "</div>")

    def run_summary(self) -> str:
        meta = self.meta
        checks = meta.get("checks")
        if not checks:
            return ""  # a profile from an older datascope
        rows = []
        for c in checks:
            label, ic, color = RUN_STATUS.get(c.get("status"), RUN_STATUS["ran"])
            flags = c.get("flags") or []
            action = (f'<span class="run-flags"><code>{esc(" ".join(flags))}</code></span>'
                      if c.get("status") in EXTENDABLE and flags else
                      f'<span class="run-hint">{esc(c["hint"])}</span>' if c.get("hint") else "")
            rows.append(f'<tr><td><span class="run-status" style="--sev-color:{color};--sev-bg:{soft_bg(color)}">'
                        f"{icon(ic, 'sm')}{label}</span></td>"
                        f'<td class="run-name">{esc(c.get("name", ""))}</td>'
                        f'<td class="run-detail-cell"><div class="run-detail">{esc(c.get("detail", ""))}</div>'
                        + (f'<div style="margin-top:4px">{action}</div>' if action else "") + "</td></tr>")
        out = ""
        sm = meta.get("sample")
        if sm:
            full = []
            if sm.get("full_bytes_processed") is not None and meta.get("engine") == "athena":
                full.append(f"scan at most <b>{fmt_bytes(sm['full_bytes_processed'])}</b> "
                            "(the size of the table’s files in S3; less for Parquet/ORC)")
            elif sm.get("full_bytes_processed") is not None:
                full.append(f"process about <b>{fmt_bytes(sm['full_bytes_processed'])}</b> "
                            "(from a free dry run; what on-demand pricing bills)")
            if sm.get("full_slot_ms") is not None:
                full.append(f"use roughly <b>{fmt_int(round(sm['full_slot_ms'] / 1000))} slot-seconds</b> (this run’s "
                            f"slot time × {fmt_num(round(sm.get('scale', 0) * 10) / 10)}, the table/sample row ratio; "
                            "a rough guide)")
            if sm.get("full_engine_ms") is not None:
                full.append(f"take roughly <b>{fmt_int(round(sm['full_engine_ms'] / 1000))} s of engine time</b> (this "
                            f"run’s engine time × {fmt_num(round(sm.get('scale', 0) * 10) / 10)}, the table/sample row "
                            "ratio; a rough guide)")
            if sm.get("warning"):
                out += f'<p class="sens-intro"><b>{esc(sm["warning"])}</b></p>'
            out += (f'<p class="sens-intro">{self._sample_short()} Every figure in it describes the sample, not the whole '
                    "table, and each query re-sampled, so steps can differ slightly. Keys and references found in a sample "
                    "may not hold for the whole table."
                    + (" Profiling the whole table with the same settings would " + " and ".join(full) + "." if full else "")
                    + "</p>")
        out += '<table class="run-table"><tbody>' + "".join(rows) + "</tbody></table>"
        placeholder = ("Replace <code>INPUT</code>/<code>PATH:COLUMN</code>: this run was started from Python, so the "
                       "data had no file name.")
        for key, title in (("extend_command", "Extend this run"), ("command", "Reproduce this run")):
            if meta.get(key):
                out += self.cmd_block(title, meta[key], "" if meta[key].get("complete") else placeholder)

        used = meta.get("settings") or {}
        engine = meta.get("engine")
        changed = sum(1 for d in self.settings_doc if d["name"] in used and used[d["name"]] != d["default"])
        group, set_rows = None, []
        for d in self.settings_doc:
            if d["group"] != group:
                group = d["group"]
                set_rows.append(f'<tr><td colspan="4" class="set-group">{esc(group)}</td></tr>')
            v = used.get(d["name"])
            is_changed = d["name"] in used and v != d["default"]
            applies = d["engines"] == "both" or engine in d.get("applies", ())
            dimmed = "" if applies else ' style="opacity:.55"'  # no backslash in f-strings: Python 3.11
            set_rows.append(
                f'<tr class="set-row{" set-changed" if is_changed else ""}"{dimmed}>'
                f'<td><span class="set-flag">{esc(d["flag"])}</span></td>'
                f'<td class="set-val">{esc(DASH if d["name"] not in used else fmt_setting(v))}'
                + (f' <span class="set-default panel-sub">(default {esc(fmt_setting(d["default"]))})</span>' if is_changed else "")
                + f'</td><td class="set-help">{esc(d["help"])}</td>'
                f'<td class="set-engine">{"" if d["engines"] == "both" else esc(d.get("engines_label") or d["engines"]) + " only"}</td></tr>')
        version = meta.get("datascope_version")
        out += ('<details class="settings"><summary>All settings — '
                + (f"{changed} changed from default" if changed else "all defaults")
                + (f" · datascope {esc(version)}" if version else "") + "</summary>"
                '<table class="run-table" style="margin-top:8px"><tbody>' + "".join(set_rows) + "</tbody></table></details>")
        return ('<section class="panel" id="run-section"><div class="panel-title">' + icon("fact_check") +
                'Run summary <span class="panel-sub">what was checked, what wasn\'t, and how to repeat or extend this run'
                f"</span></div>{out}</section>\n")

    # ---------------------------------------------------------- column grid
    def _types(self) -> List[str]:
        dist = self.overview.get("type_distribution") or {}
        return sorted(dist, key=lambda t: -dist[t])

    @staticmethod
    def chart_spec(col: Dict[str, Any]) -> Dict[str, Any]:
        st = col.get("semantic_type")
        hist, lh, tv = col.get("histogram") or {}, col.get("length_histogram") or {}, col.get("top_values") or []
        ds = col.get("datetime_stats") or {}
        if col.get("numeric_stats") and hist.get("counts"):
            return {"type": "histogram", "hist": hist}
        if col.get("boolean_stats"):
            return {"type": "boolean", "stats": col["boolean_stats"]}
        if st in ("datetime", "datetime_string") and ds.get("weekday_distribution"):
            return {"type": "weekday", "dist": ds["weekday_distribution"]}
        if st in ("categorical", "binary_categorical", "discrete_numeric_categorical") and tv:
            return {"type": "topvalues", "values": tv}
        if col.get("string_stats") and lh.get("counts"):
            return {"type": "length", "hist": lh}
        if tv:
            return {"type": "topvalues", "values": tv}
        return {"type": "none"}

    def chart_caption(self, col: Dict[str, Any], spec: Dict[str, Any]) -> str:
        kind = spec["type"]
        if kind == "histogram" and col.get("numeric_stats"):
            ns = col["numeric_stats"]
            return f"{fmt_num(ns.get('min'))} – {fmt_num(ns.get('max'))}"
        if kind == "length" and col.get("string_stats"):
            return f"avg length {fmt_num(col['string_stats'].get('mean_length'))} chars"
        if kind == "topvalues" and col.get("top_values"):
            top = col["top_values"][0]
            return f"top: {top['value']} ({fmt_pct(top.get('pct'))})"
        if kind == "weekday" and col.get("datetime_stats"):
            ds = col["datetime_stats"]
            if not ds.get("min_date") and not ds.get("max_date"):
                return "dates hidden: personal data" if self.is_masked(col) else ""
            return f"{str(ds.get('min_date') or '')[:10]} → {str(ds.get('max_date') or '')[:10]}"
        if kind == "boolean" and col.get("boolean_stats"):
            return f"{fmt_pct(col['boolean_stats'].get('true_pct'))} true"
        return ""

    @staticmethod
    def bars(spec: Dict[str, Any], size: str) -> str:
        cls = "bars-lg" if size == "lg" else "bars-sm"

        def bar(height: float, title: str, style: str = "") -> str:
            return f'<span class="bar-el" style="height:{max(4, height)}%{style}" title="{tip(title)}"></span>'
        kind = spec["type"]
        if kind in ("histogram", "length"):
            counts, edges = spec["hist"]["counts"], spec["hist"]["edges"]
            top = max(list(counts) + [1])
            body = "".join(bar(c / top * 100, f"{fmt_num(edges[i])}–{fmt_num(edges[i + 1])}\n{fmt_int(c)} rows")
                           for i, c in enumerate(counts))
        elif kind == "topvalues":
            vals = spec["values"][:12 if size == "lg" else 7]
            top = max([v["count"] for v in vals] + [1])
            body = "".join(bar(v["count"] / top * 100, f"{v['value']}\n{fmt_int(v['count'])} ({fmt_pct(v.get('pct'))})")
                           for v in vals)
        elif kind == "weekday":
            top = max([spec["dist"].get(d) or 0 for d in WEEKDAYS] + [1])
            body = "".join(bar((spec["dist"].get(d) or 0) / top * 100, f"{d}\n{fmt_int(spec['dist'].get(d) or 0)}")
                           for d in WEEKDAYS)
        elif kind == "boolean":
            t = spec["stats"].get("true_pct") or 0
            f = 100 - t
            body = (bar(t, f"True\n{fmt_pct(t)}", "; background:var(--green)")
                    + bar(f, f"False\n{fmt_pct(f)}", "; background:var(--coral)"))
        else:
            return '<div class="bars-empty">no distribution</div>'
        return f'<div class="bars {cls}">{body}</div>'

    def column_grid(self) -> str:
        cols = self.columns
        types = self._types()
        dist = self.overview.get("type_distribution") or {}
        n_sens = self.overview.get("sensitive_columns_count") or 0
        type_index = {t: i for i, t in enumerate(types)}

        def order(key: Callable[[Dict[str, Any]], Any]) -> Dict[str, int]:
            return {c["name"]: i for i, c in enumerate(sorted(cols, key=key))}
        by_name = order(lambda c: str(c["name"]).casefold())
        by_missing = order(lambda c: -(c.get("missing_pct") or 0))
        by_unique = order(lambda c: -(c.get("unique_pct") or 0))

        radios = ['<input type="radio" class="ctl" name="col-filter" id="cf-all" checked aria-label="Show all columns">']
        if n_sens > 0:
            radios.append('<input type="radio" class="ctl" name="col-filter" id="cf-sensitive" '
                          'aria-label="Show personal and sensitive columns">')
        radios += [f'<input type="radio" class="ctl" name="col-filter" id="cf-t{i}" aria-label="Show {esc(title_case(t))} columns">'
                   for i, t in enumerate(types)]
        radios += [f'<input type="radio" class="ctl" name="col-sort" id="cs-{k}"{" checked" if k == "name" else ""} '
                   f'aria-label="Sort by {label}">' for k, label in (("name", "name"), ("missing", "missing %"), ("unique", "unique %"))]

        chips = [f'<label class="chip" for="cf-all">All <span class="chip-count">{len(cols)}</span></label>']
        if n_sens > 0:
            chips.append(f'<label class="chip chip-sensitive" for="cf-sensitive">Personal &amp; sensitive '
                         f'<span class="chip-count">{n_sens}</span></label>')
        chips += [f'<label class="chip" for="cf-t{i}">{esc(title_case(t))} <span class="chip-count">{dist[t]}</span></label>'
                  for i, t in enumerate(types)]
        sorts = "".join(f'<label class="chip" for="cs-{k}">{label}</label>'
                        for k, label in (("name", "Name"), ("missing", "Missing %"), ("unique", "Unique %")))
        toolbar = ('<div class="columns-toolbar">'
                   f'<span class="toolbar-label">{icon("tune", "sm")}Filter</span><div class="filter-chips">{"".join(chips)}</div>'
                   f'<span class="toolbar-label">{icon("sort", "sm")}Sort</span><div class="filter-chips">{sorts}</div>'
                   f'<span class="search-hint">{icon("search", "sm")} To find a column, use your browser’s find '
                   "(Ctrl+F or ⌘F).</span></div>")

        cards = []
        for i, c in enumerate(cols):
            spec = self.chart_spec(c)
            st = c.get("semantic_type")
            sv = c.get("sensitive") or {}
            classes = "col-card" + (f" t{type_index[st]}" if st in type_index else "") + (" is-sensitive" if self.is_masked(c) else "")
            cards.append(
                f'<a class="{classes}" href="#{self.col_ids[c["name"]]}" '
                f'style="--i:{i};--o-name:{by_name[c["name"]]};--o-missing:{by_missing[c["name"]]};--o-unique:{by_unique[c["name"]]}">'
                '<div class="col-card-head">'
                f'<span class="col-glyph">{icon(_type_icon(st), "xl", "color:" + _type_color(st), True)}</span>'
                f'<span class="col-name" title="{esc(c["name"])}">{esc(c["name"])}</span>'
                + (f'<span class="material-symbols-outlined icon icon-sm sens-icon" title="{esc(self.sens_label(sv))}">lock</span>'
                   if self.is_masked(c) else "")
                + "</div>"
                f'<div class="col-type-label">{esc(title_case(st))} · {esc(c.get("dtype", ""))}</div>'
                + self.bars(spec, "sm")
                + f'<div class="col-card-caption">{esc(self.chart_caption(c, spec))}</div>'
                '<div class="col-card-foot">'
                f'<span title="Missing">{icon("help", "sm")}<b>{fmt_pct(c.get("missing_pct"))}</b> missing</span>'
                f'<span title="Unique">{icon("fingerprint", "sm")}<b>{fmt_pct(c.get("unique_pct"))}</b> unique</span>'
                "</div></a>")
        grid = ('<div id="column-grid" class="column-grid">' + "".join(cards) + "</div>"
                f'<div class="column-shown" data-total="{len(cols)}" aria-hidden="true"></div>'
                if cols else '<div class="empty-state">No columns.</div>')
        return ('<section class="columns-section" id="columns-section"><div class="columns-header">'
                f'<div class="columns-title">{icon("table_view")}Columns</div>'
                f'<div class="column-count">{len(cols)} column{"" if len(cols) == 1 else "s"} · click one for details</div></div>'
                + ("".join(radios) + toolbar if cols else "") + grid + "</section>\n")

    # ---------------------------------------------------------- column detail
    @staticmethod
    def quantile_ruler(ns: Dict[str, Any]) -> str:
        lo, hi = ns.get("min"), ns.get("max")
        if lo is None or hi is None or lo == hi or any(ns.get(k) is None for k in ("q1", "median", "q3")):
            return ""

        def pos(v: float) -> float:
            return (v - lo) / (hi - lo) * 100

        def mark(left: float, line: str, label: str) -> str:
            return f'<div class="ruler-mark" style="left:{left}%"><span class="ruler-mark-line{line}"></span>{label}</div>'
        return ('<div class="detail-block"><div class="ruler-heading">' + icon("straighten") + 'Quantile ruler</div>'
                '<div class="ruler-track"><div class="ruler-baseline"></div>'
                f'<span class="ruler-band" style="left:{pos(ns["q1"])}%; width:{pos(ns["q3"]) - pos(ns["q1"])}%"></span>'
                + mark(0, " end", f'<span class="ruler-mark-label below">min {fmt_num(lo)}</span>')
                + mark(pos(ns["q1"]), "", f'<span class="ruler-mark-label above">q1 {fmt_num(ns["q1"])}</span>')
                + mark(pos(ns["median"]), " strong", f'<span class="ruler-mark-label above strong">median {fmt_num(ns["median"])}</span>')
                + mark(pos(ns["q3"]), "", f'<span class="ruler-mark-label above">q3 {fmt_num(ns["q3"])}</span>')
                + mark(100, " end", f'<span class="ruler-mark-label below">max {fmt_num(hi)}</span>')
                + "</div></div>")

    @staticmethod
    def top_values_block(col: Dict[str, Any]) -> str:
        tv = col.get("top_values") or []
        heading = '<div class="ruler-heading">' + icon("leaderboard") + "Top values</div>"
        if not tv:
            return f'<div class="detail-block">{heading}<div class="empty-state">No values.</div></div>'
        top = max([v.get("pct") or 0 for v in tv] + [1])
        rows = "".join(f'<div class="tv-row"><span class="tv-label" title="{esc(v["value"])}">{esc(v["value"])}</span>'
                       f'<span class="tv-bar-track"><span class="tv-bar-fill" style="width:{(v.get("pct") or 0) / top * 100}%"></span></span>'
                       f'<span class="tv-pct">{fmt_pct(v.get("pct"))}</span></div>' for v in tv)
        return f'<div class="detail-block">{heading}<div class="tv-list">{rows}</div></div>'

    @staticmethod
    def quality_rules_block(col: Dict[str, Any]) -> str:
        rules = col.get("quality_rules") or []
        heading = '<div class="ruler-heading">' + icon("checklist") + "Quality rules</div>"
        if not rules:
            return f'<div class="detail-block">{heading}<div class="empty-state">{icon("check_circle", "sm")} Nothing to suggest.</div></div>'
        rows = "".join(f'<div class="rule-row" style="--sev-color:{SEVERITY_COLOR.get(r.get("severity"), "var(--border)")}">'
                       f'<span class="rule-glyph">{icon(SEVERITY_ICON.get(r.get("severity"), "info"), "sm")}</span>'
                       f'<span class="rule-desc">{esc(r.get("description", ""))}</span></div>' for r in rules)
        return f'<div class="detail-block">{heading}<div class="rule-list">{rows}</div></div>'

    def detail(self, i: int, col: Dict[str, Any]) -> str:
        st = col.get("semantic_type")
        color = _type_color(st)
        sv = col.get("sensitive") or {}
        masked = self.is_masked(col)
        parts = [f'<a class="back-btn" href="#columns-section">{icon("arrow_back")}Dashboard</a>']
        why = ""
        if masked:
            reason = " ".join(sv.get("reasons") or []) or ("Flagged by " + " and ".join(sv.get("detected_by") or []).replace("_", " ") + ".")
            why = (f'<p class="detail-why"><b>Why it looks like {esc(self.sens_group(sv).lower())}:</b> {esc(reason)}'
                   " Its values are masked in this report.</p>")
        notes = col.get("semantic_notes") or []
        parts.append('<div class="detail-header"><div class="detail-title-row">'
                     f'<span class="col-glyph large">{icon(_type_icon(st), "lg", "color:" + color, True)}</span>'
                     f'<h2 class="detail-name">{esc(col["name"])}</h2></div><div class="detail-badges">'
                     f'<span class="badge" style="--badge-color:{color};--badge-bg:{soft_bg(color)}">{esc(title_case(st))} · '
                     f'{round((col.get("semantic_type_confidence") or 0) * 100)}%</span>'
                     f'<span class="badge">{esc(col.get("dtype", ""))}</span>'
                     + (f'<span class="badge" style="--badge-color:var(--violet);--badge-bg:var(--violet-soft)">'
                        f'{esc(self.sens_label(sv))} · {round((sv.get("confidence") or 0) * 100)}% confidence</span>' if masked else "")
                     + "</div>" + why
                     + (f'<p class="detail-note">{" ".join(esc(n) for n in notes)}</p>' if notes else "") + "</div>")

        stats = [("Count", fmt_int(col.get("count")), "tag"),
                 ("Missing", f"{fmt_int(col.get('missing'))} ({fmt_pct(col.get('missing_pct'))})", "help"),
                 ("Unique", f"{fmt_int(col.get('unique'))} ({fmt_pct(col.get('unique_pct'))})", "fingerprint"),
                 ("Memory", fmt_bytes(col.get("memory_bytes")), "storage")]
        ns = col.get("numeric_stats")
        if ns:
            stats += [("Mean", fmt_num(ns.get("mean")), "functions"), ("Std dev", fmt_num(ns.get("std")), "query_stats"),
                      ("Min", self.or_hidden(col, ns.get("min"), fmt_num), "south"),
                      ("Max", self.or_hidden(col, ns.get("max"), fmt_num), "north"),
                      ("Zeros", f"{fmt_int(ns.get('zeros'))} ({fmt_pct(ns.get('zeros_pct'))})", "exposure_zero"),
                      ("Negatives", fmt_int(ns.get("negatives")), "exposure_neg_1"),
                      ("Skewness", fmt_num(ns.get("skewness")), "insights"),
                      ("Outliers (1.5×IQR)", f"{fmt_int(ns.get('outlier_count'))} ({fmt_pct(ns.get('outlier_pct'))})", "report_problem")]
            if ns.get("infinite_count"):
                stats.append(("Infinite values", fmt_int(ns["infinite_count"]), "warning"))
        ss = col.get("string_stats")
        if ss:
            stats += [("Min length", fmt_int(ss.get("min_length")), "south"), ("Max length", fmt_int(ss.get("max_length")), "north"),
                      ("Mean length", fmt_num(ss.get("mean_length")), "straighten"),
                      ("Empty/whitespace", fmt_int(ss.get("empty_or_whitespace")), "remove_circle")]
        ds = col.get("datetime_stats")
        if ds:
            def day(v: Any) -> str:
                return str(v)[:10] if v else DASH
            stats += [("Earliest", self.or_hidden(col, ds.get("min_date"), day), "event"),
                      ("Latest", self.or_hidden(col, ds.get("max_date"), day), "event"),
                      ("Range", f"{fmt_int(ds.get('range_days'))} days", "date_range"),
                      ("Future-dated", fmt_int(ds.get("future_dates")), "schedule")]
        bs = col.get("boolean_stats")
        if bs:
            stats += [("True", f"{fmt_int(bs.get('true_count'))} ({fmt_pct(bs.get('true_pct'))})", "check_circle"),
                      ("False", fmt_int(bs.get("false_count")), "cancel")]
        parts.append('<div class="stat-grid">' + "".join(
            f'<div class="stat-cell"><div class="stat-cell-head">{icon(ic, "sm")}<div class="stat-label">{esc(k)}</div></div>'
            f'<div class="stat-value">{esc(v)}</div></div>' for k, v, ic in stats) + "</div>")

        if ns:
            parts.append(self.quantile_ruler(ns))
        parts.append(f'<div class="detail-block"><div class="ruler-heading">Distribution</div>{self.bars(self.chart_spec(col), "lg")}</div>')
        parts.append(f'<div class="detail-two-col">{self.top_values_block(col)}{self.quality_rules_block(col)}</div>')
        if col.get("dbt_snippet"):
            parts.append('<div class="detail-block dbt-block"><div class="ruler-heading dbt-heading-row">'
                         f'<span class="row-icon">{icon("code")}dbt schema.yml</span>'
                         '<span class="code-hint">click the code to select it</span></div>'
                         f'<pre class="code-block"><code class="select-all">{esc(col["dbt_snippet"])}</code></pre></div>')
        return (f'<section class="col-detail" id="col-{i}" aria-label="{esc(col["name"])} details">'
                + "".join(parts) + "</section>\n")


def render_static_html(profile: dict, output_path: str) -> None:
    """Write `profile` as a self-contained report with no JavaScript."""
    page = _Report(_sanitize(profile), _settings_doc()).render()
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(page)

