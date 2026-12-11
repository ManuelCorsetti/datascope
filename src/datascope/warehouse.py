"""
The engine-neutral half of in-warehouse profiling.

`WarehouseProfiler` plans and runs the profiling SQL and reshapes the
one-row answers into the same profile dict the pandas engine produces.
It knows nothing about any particular warehouse: a subclass supplies the
SQL dialect (how to quote, count, take quantiles...) and the client
(how to read a schema and run a query). Two ship with datascope:

* `datascope.bigquery.BigQueryProfiler`: Google BigQuery,
* `datascope.athena.AthenaProfiler`: Amazon Athena (Trino SQL over S3).

Field tuples throughout are (name, type, mode), where mode is
"REPEATED" for a BigQuery ARRAY column and "NULLABLE" otherwise.
"""
from __future__ import annotations

import re
import time
import warnings
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

import pandas as pd

from .core import DataProfiler, _version
from .html_report import render_html
from .pii import detect_sensitive_data, mask_column_profile
from .quality import generate_dbt_snippet, recommend_rules
from .referential import alerts_for, build_result, keep_suggestion, name_suggests_reference, suggestion_entry, suggestion_pairs
from .run_summary import finish as finish_run_summary, warehouse_checks
from .settings import KEY_RECOUNT_MARGIN_PCT, Settings, resolve
from .semantic import infer_semantic_type_from_summary
from .stats import _safe_float

Field = Tuple[str, str, str]

DEFAULT_SAMPLE_PERCENT = 1.0
DEFAULT_SAMPLE_MAX_ROWS = 1_000_000


class UnsupportedColumnWarning(UserWarning):
    """A column was left out of the profile because of its type."""


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"  # pragma: no cover


def _usage_text(usage: Dict[str, Optional[int]]) -> str:
    """One run's (or section's) usage. BigQuery reports slot time and
    bytes shuffled; Athena reports engine time. Keys a warehouse doesn't
    report are None and left out rather than shown as 0."""
    verb = usage.get("bytes_verb") or "processed"
    parts = [f"{format_bytes(usage['bytes_processed'] or 0)} {verb}"]
    if usage.get("slot_ms") is not None:
        parts.append(f"{usage['slot_ms'] / 1000:,.1f} slot-seconds")
    if usage.get("shuffle_bytes") is not None:
        parts.append(f"{format_bytes(usage['shuffle_bytes'])} shuffled")
    if usage.get("engine_ms") is not None:
        parts.append(f"{usage['engine_ms'] / 1000:,.1f}s engine time")
    return ", ".join(parts)


class _RefCheck(NamedTuple):
    child: str            # profiled column name
    parent: str           # parent column name
    label: str            # how the parent is named in the report
    source: str           # "declared" | "suggested"
    same_table: bool
    sql: str
    as_text: bool = False  # child and parent types differ: compared as text
    child_from: str = ""   # the FROM targets the check reads, for sizing it
    parent_from: str = ""


class _Plan(NamedTuple):
    fields: List[Field]
    sqls: List[str]
    num_bytes: Optional[int]
    default_name: str
    skipped: List[Dict[str, Any]]
    ref_checks: List[_RefCheck]
    from_clause: str
    corr_free_first: Optional[str]  # first profiling query without CORR() terms, for pricing them


def _top_entry(item: Any) -> Tuple[Any, int]:
    """A top-value entry as (value, count): a dict, a Row or a pair."""
    if isinstance(item, dict):
        return item.get("value"), int(item.get("count") or 0)
    try:
        return item["value"], int(item["count"] or 0)
    except (KeyError, TypeError, IndexError):
        return item[0], int(item[1] or 0)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    s = str(value)
    # "2024-01-02 03:04:05+00" -> "2024-01-02T03:04:05+00"
    return s.replace(" ", "T", 1) if re.match(r"^\d{4}-\d{2}-\d{2} ", s) else s


class WarehouseProfiler:
    """Profile a warehouse table or query by pushing the work down as SQL.

    Subclasses set `engine` / `engine_label` and implement the dialect
    hooks (`_column_kind` ... `_sample_query`) and the client hooks
    (`_resolve_source`, `_table_fields`, `_execute`, `_can_price`,
    `_price`, `_table_rows`, `_full_run_bytes`, `_connection`).
    """

    engine = ""
    engine_label = ""
    # How the approximate distinct counts are computed, for column notes.
    approx_distinct_name = ""
    # EXTRACT/day_of_week numbering used by the dow1..dow7 aggregates.
    weekdays: Tuple[str, ...] = ()
    # Usage keys this warehouse reports per query, besides bytes_processed.
    usage_keys: Tuple[str, ...] = ()
    # The time a sample's usage is scaled up by to project a full run.
    time_key = ""
    bytes_verb = "processed"

    def __init__(self, settings: Optional[Settings] = None, progress: Optional[Callable[[str], None]] = None,
                 **kwargs: Any):
        self.settings = resolve(settings, kwargs)
        self.progress = progress

    # ------------------------------------------------------------ dialect hooks
    def _column_kind(self, field_type: str, mode: str, name: Optional[str] = None) -> str:
        raise NotImplementedError

    def _is_integer(self, field_type: str) -> bool:
        raise NotImplementedError

    def _table_from_clause(self, table: str) -> str:
        raise NotImplementedError

    def _table_label(self, table: str) -> str:
        raise NotImplementedError

    def _profile_sql(self, from_clause: str, fields: Sequence[Field], top_n_values: int, exact_distinct: bool,
                     alias_offset: int, extra: Sequence[Tuple[str, str]] = ()) -> str:
        raise NotImplementedError

    def _correlation_expressions(self, numeric: Sequence[Tuple[int, str, str]]) -> List[Tuple[str, str]]:
        raise NotImplementedError

    def _reference_sql(self, child_from: str, child_col: str, parent_from: str, parent_col: str,
                       as_text: bool, sample: int) -> str:
        raise NotImplementedError

    def _distinct_sql(self, from_clause: str, columns: Sequence[Tuple[int, str, str, str]]) -> str:
        raise NotImplementedError

    def _sample_query(self, table: str, percent: float, max_rows: int) -> str:
        raise NotImplementedError

    def _dtype_label(self, field_type: str, mode: str) -> str:
        return field_type

    def _extra_notes(self, field_type: str, mode: str) -> List[str]:
        return []

    def _decode_top(self, value: Any) -> List[Tuple[Any, int]]:
        """The `top` aggregate as (value, count) pairs, most frequent first."""
        return [_top_entry(item) for item in (value or [])]

    def _decode_quartiles(self, value: Any) -> List[Optional[float]]:
        """The `quartiles` aggregate as [min, q1, median, q3, max]."""
        return [_safe_float(q) for q in (value or [])]

    # ------------------------------------------------------------- client hooks
    def _resolve_source(self, table: Optional[str], query: Optional[str]
                        ) -> Tuple[str, List[Field], Optional[int], str]:
        """-> (from_clause, fields, stored bytes if known, default source name)"""
        raise NotImplementedError

    def _table_fields(self, from_clause: str) -> List[Field]:
        """Fields of another table (the parent of a reference)."""
        raise NotImplementedError

    def _execute(self, sql: str, what: str) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[int]]]:
        """Run a query and wait for it: (rows as dicts, usage)."""
        raise NotImplementedError

    def _can_price(self) -> bool:
        return False

    def _price(self, chk: _RefCheck) -> Optional[int]:
        """Bytes a reference check would read, without running it (None: unknown)."""
        return None

    def _price_message(self, child: str, parent: str) -> str:
        return f"Pricing suggested reference {child} -> {parent} ..."

    def _table_rows(self, table: str) -> Optional[int]:
        return None

    def _full_run_bytes(self, plan: _Plan) -> Optional[int]:
        return None

    def _sample_warnings(self) -> Tuple[str, str]:
        """(empty sample, whole table) warnings for a sample run."""
        return ("The sample came back empty. Raise --sample-percent.",
                "The sample covered the whole table. The figures are the full run's.")

    def _connection(self) -> Dict[str, Any]:
        return {}

    # ------------------------------------------------------------------ helpers
    def _say(self, message: str) -> None:
        if self.progress is not None:
            self.progress(message)

    def _skip_message(self, name: str, field_type: str) -> str:
        return f"Column '{name}' was skipped: unsupported {self.engine_label} type {field_type}."

    def _run_logged(self, sql: str, what: str, section: str = "profiling") -> List[Dict[str, Any]]:
        """Run a query, reporting its start (from `_execute`) and finish
        (time and usage), and add its usage to `section`."""
        started = time.monotonic()
        rows, usage = self._execute(sql, what)
        totals = self._usage.setdefault(section, {"queries": 0, "bytes_processed": 0,
                                                  **{k: None for k in self.usage_keys}})
        if self.bytes_verb != "processed":
            totals["bytes_verb"] = self.bytes_verb
        totals["queries"] += 1
        for key in ("bytes_processed",) + self.usage_keys:
            if usage.get(key) is not None:  # None = not reported; don't show it as 0
                totals[key] = (totals[key] or 0) + usage[key]
        self._say(f"{what}: done in {time.monotonic() - started:.1f}s, "
                  + _usage_text({**usage, "bytes_verb": self.bytes_verb}))
        return rows

    @staticmethod
    def _select_fields(fields: List[Field], columns: Optional[Sequence[str]]) -> List[Field]:
        if columns is None:
            return fields
        if isinstance(columns, str):
            columns = [columns]
        by_lower = {f[0].lower(): f for f in fields}  # column names are case-insensitive
        missing = [c for c in columns if c.lower() not in by_lower]
        if missing:
            raise ValueError(
                f"Column(s) not found: {missing}. Available: {[f[0] for f in fields]}"
            )
        seen, picked = set(), []
        for c in columns:
            if c.lower() not in seen:
                seen.add(c.lower())
                picked.append(by_lower[c.lower()])
        return picked

    def _plan(self, table: Optional[str], query: Optional[str], columns: Optional[Sequence[str]],
              references: Optional[Dict[str, str]] = None) -> _Plan:
        from_clause, schema, num_bytes, default_name = self._resolve_source(table, query)
        fields, skipped = [], []
        for name, field_type, mode in self._select_fields(schema, columns):
            try:
                self._column_kind(field_type, mode, name)
            except ValueError:
                # Don't guess how to aggregate an unknown type, and don't
                # let one odd column block the rest: leave it out, loudly.
                skipped.append({"name": name, "dtype": field_type,
                                "reason": f"unsupported {self.engine_label} type {field_type}"})
                warnings.warn(self._skip_message(name, field_type), UnsupportedColumnWarning, stacklevel=4)
            else:
                fields.append((name, field_type, mode))
        # Correlations ride along in the first query rather than a query
        # of their own: for a table of up to max_columns_per_query columns
        # that query already reads every numeric column, so they cost no
        # extra bytes. The corr-free version is kept so estimate() can
        # price them separately.
        st = self.settings
        corr = self._correlation_expressions(self._correlation_fields(fields))
        batches = range(0, len(fields), st.max_columns_per_query)

        def batch_sql(start: int, extra: Sequence[Tuple[str, str]] = ()) -> str:
            return self._profile_sql(from_clause, fields[start:start + st.max_columns_per_query],
                                     st.top_n_values, st.distinct_counts == "exact", start, extra)

        sqls = ([batch_sql(start, corr if start == 0 else ()) for start in batches]
                or [self._profile_sql(from_clause, [], st.top_n_values, True, 0)])
        corr_free_first = batch_sql(0) if corr else None
        ref_checks = self._plan_references(from_clause, schema, fields, references)
        return _Plan(fields, sqls, num_bytes, default_name, skipped, ref_checks, from_clause, corr_free_first)

    def _plan_references(self, from_clause: str, schema: List[Field], fields: List[Field],
                         references: Optional[Dict[str, str]]) -> List[_RefCheck]:
        """Declared checks; plus, when suggested references are set to
        "check", the same-table pairs whose *names* fit, so estimate() and
        build_sql() can show them before anything runs. That is an upper
        bound: profile() re-picks suggestions once the profiling query has
        shown which parents really look like keys."""
        profiled = {name.lower(): (name, t, mode) for name, t, mode in fields}
        whole = {f[0].lower(): f for f in schema}
        checks: List[_RefCheck] = []
        for child, ref in (references or {}).items():
            if child.lower() not in profiled:
                raise ValueError(f"references: column {child!r} is not among the profiled columns.")
            c_name, c_type, c_mode = profiled[child.lower()]
            if "." in ref:
                tbl_ref, _, p_col = ref.rpartition(".")
                parent_from = self._table_from_clause(tbl_ref)
                where = {f[0].lower(): f for f in self._table_fields(parent_from)}
                same = False
            else:
                parent_from, p_col, where, same = from_clause, ref, whole, True
            if p_col.lower() not in where:
                raise ValueError(f"references: {child!r} -> {ref!r}, but column {p_col!r} was not found there.")
            p_name, p_type, p_mode = where[p_col.lower()]
            c_kind, p_kind = self._column_kind(c_type, c_mode, c_name), self._column_kind(p_type, p_mode, p_name)
            if "complex" in (c_kind, p_kind):
                raise ValueError(f"references: {c_name!r} -> {ref!r}: ARRAY/STRUCT/MAP/JSON columns can't be keys.")
            label = p_name if same else f"{self._table_label(tbl_ref)}.{p_name}"
            as_text = c_kind != p_kind
            sql = self._reference_sql(from_clause, c_name, parent_from, p_name, as_text,
                                      self.settings.ri_sample_orphans)
            checks.append(_RefCheck(c_name, p_name, label, "declared", same, sql, as_text, from_clause, parent_from))

        if self.settings.suggested_reference_mode(self.engine) == "check":
            declared = {c.child for c in checks}
            keyish = [(n, t, m) for n, t, m in fields
                      if self._column_kind(t, m, n) == "string" or self._is_integer(t)]
            suggested = [
                self._suggested_check(from_clause, c_name, p_name)
                for c_name, c_type, _ in keyish if c_name not in declared
                for p_name, p_type, _ in keyish
                if self._is_integer(c_type) == self._is_integer(p_type)
                and name_suggests_reference(c_name, p_name)
            ]
            checks += suggested[: self.settings.max_reference_suggestions]
        return checks

    def _suggested_check(self, from_clause: str, child: str, parent: str) -> _RefCheck:
        return _RefCheck(child, parent, parent, "suggested", True,
                         self._reference_sql(from_clause, child, from_clause, parent, False,
                                             self.settings.ri_sample_orphans), False, from_clause, from_clause)

    def _numeric_fields(self, fields: Sequence[Field]) -> List[Tuple[int, str, str]]:
        return [(i, name, t) for i, (name, t, mode) in enumerate(fields)
                if self._column_kind(t, mode, name) == "numeric"]

    def _correlation_fields(self, fields: Sequence[Field]) -> List[Tuple[int, str, str]]:
        if not self.settings.correlations:
            return []
        numeric = self._numeric_fields(fields)[: self.settings.max_correlation_cols]
        return numeric if len(numeric) >= 2 else []

    def _correlations(self, fields, row: Dict[str, Any], column_profiles) -> Optional[Dict[str, Any]]:
        """Shape the CORR() results like the pandas engine's matrix: NaN
        (constant or too few rows) becomes 0, the diagonal is 1 unless the
        column has no variance, values rounded to 3 places."""
        numeric = self._correlation_fields(fields)
        if not numeric:
            return None
        n = len(numeric)
        matrix = [[0.0] * n for _ in range(n)]
        for a in range(n):
            std = (column_profiles[numeric[a][0]].get("numeric_stats") or {}).get("std")
            matrix[a][a] = 1.0 if std else 0.0
            for b in range(a + 1, n):
                v = _safe_float(row.get(f"corr__{numeric[a][0]}__{numeric[b][0]}"))
                matrix[a][b] = matrix[b][a] = round(max(-1.0, min(1.0, v)), 3) if v is not None else 0.0
        return {
            "columns": [name for _, name, _ in numeric],
            "matrix": matrix,
            "truncated": len(self._numeric_fields(fields)) > n,
        }

    # ------------------------------------------------------------------ public
    def build_sql(self, table: Optional[str] = None, query: Optional[str] = None,
                  columns: Optional[Sequence[str]] = None,
                  references: Optional[Dict[str, str]] = None) -> List[str]:
        """The SQL that `profile()` would run, without running it: the
        profiling queries, then one referential-integrity query per
        declared reference (and per name-matched suggestion when
        suggested_references="check"). Only reads the schema."""
        plan = self._plan(table, query, columns, references)
        return plan.sqls + [c.sql for c in plan.ref_checks]

    def profile(self, table: Optional[str] = None, query: Optional[str] = None,
                columns: Optional[Sequence[str]] = None, source_name: Optional[str] = None,
                references: Optional[Dict[str, str]] = None, sample_percent: Optional[float] = None,
                sample_max_rows: int = DEFAULT_SAMPLE_MAX_ROWS) -> Dict[str, Any]:
        """`references` declares referential-integrity checks as {child
        column: parent}, where the parent is a column of the same source
        ("customer_id") or of another table (its full name, then the
        column: "project.dataset.customers.id" on BigQuery,
        "database.customers.id" on Athena).

        `sample_percent` (with `table`) profiles a random sample instead:
        `SELECT * ... TABLESAMPLE SYSTEM (p ...) LIMIT sample_max_rows`.
        `result["meta"]["sample"]` then also projects what a full run would
        cost. Each query re-samples, so steps can see slightly different
        rows."""
        st = self.settings
        sampled_table, given_name = None, source_name
        if sample_percent is not None:
            if table is None:
                raise ValueError("Sampling needs a table (sample_percent with table=...), not a query.")
            sampled_table = table
            query, table = self._sample_query(table, sample_percent, sample_max_rows), None
            source_name = source_name or f"{self._table_label(sampled_table)} ({sample_percent:g}% sample)"
            self._say(f"Sampling {sample_percent:g}% of {sampled_table} (at most {sample_max_rows:,} rows).")
        self._say(f"Reading the schema of {table or sampled_table or 'the query'} ...")
        plan = self._plan(table, query, columns, references)
        fields, sqls, skipped = plan.fields, plan.sqls, plan.skipped
        self._say(f"Profiling {len(fields)} columns in {len(sqls)} quer{'y' if len(sqls) == 1 else 'ies'}"
                  + (f", then {len(plan.ref_checks)} reference check(s)" if plan.ref_checks else "") + ".")

        self._usage: Dict[str, Dict[str, Any]] = {}
        row: Dict[str, Any] = {}
        for i, sql in enumerate(sqls, 1):
            rows = self._run_logged(sql, f"Profiling query {i}/{len(sqls)}")
            row.update(rows[0] if rows else {})

        n_rows = int(row.get("n_rows") or 0)
        self._exact_columns = set(name for name, _, _ in fields) if st.distinct_counts == "exact" else set()
        recount_sql = None
        if st.distinct_counts == "keys" and n_rows:
            keys = self._possible_keys(fields, row, n_rows)
            if keys:
                recount_sql = self._distinct_sql(plan.from_clause, keys)
                rows = self._run_logged(recount_sql, f"Exact distinct counts for {len(keys)} possible key "
                                                     f"column{'' if len(keys) == 1 else 's'}")
                row.update(rows[0] if rows else {})
                self._exact_columns = {name for _, name, _, _ in keys}
        column_profiles = [
            self._column_profile(f"c{i}", name, field_type, mode, row, n_rows)
            for i, (name, field_type, mode) in enumerate(fields)
        ]
        n_cols = len(column_profiles)
        total_missing = sum(c["missing"] for c in column_profiles)
        total_cells = n_rows * n_cols

        type_distribution: Dict[str, int] = {}
        for c in column_profiles:
            type_distribution[c["semantic_type"]] = type_distribution.get(c["semantic_type"], 0) + 1

        # Declared checks always run. Suggestions are re-picked from the
        # profile (now that null and distinct counts are known) rather
        # than the name-only plan.
        ref_sqls_run: List[str] = []
        referential_integrity: List[Dict[str, Any]] = []
        by_name = {c["name"]: c for c in column_profiles}
        for chk in plan.ref_checks:
            if chk.source == "declared":
                r = self._run_reference(chk, by_name[chk.child])
                referential_integrity.append(r)
                ref_sqls_run.append(chk.sql)
        reference_suggestions: List[Dict[str, Any]] = []
        mode = st.suggested_reference_mode(self.engine)
        if mode != "off":
            pairs = suggestion_pairs(column_profiles, st, exclude_children=[c.child for c in plan.ref_checks
                                                                             if c.source == "declared"])
            can_price = mode == "list" and self._can_price()
            for i, (child, parent) in enumerate(pairs):
                chk = self._suggested_check(plan.from_clause, child, parent)
                if i >= st.max_reference_suggestions:
                    reference_suggestions.append(suggestion_entry(child, parent, "over_limit"))
                elif mode == "list":
                    if can_price:
                        self._say(self._price_message(child, parent))
                    price = self._price(chk) if can_price else None
                    reference_suggestions.append(suggestion_entry(child, parent, "listed", price))
                else:
                    r = self._run_reference(chk, by_name[child])
                    ref_sqls_run.append(chk.sql)
                    kept = keep_suggestion(r, st)
                    if kept:
                        referential_integrity.append(r)
                    reference_suggestions.append(suggestion_entry(child, parent, "checked" if kept else "below_match"))

        correlations = self._correlations(fields, row, column_profiles)
        helper = DataProfiler(settings=st)
        high_correlation_pairs = helper._high_correlation_pairs(correlations)

        pk_candidates = []
        if n_rows:
            # Only exactly-counted columns can prove uniqueness.
            pk_candidates = [{"columns": [c["name"]], "type": "single"} for c in column_profiles
                             if c["name"] in self._exact_columns and c["missing"] == 0 and c["unique"] == n_rows]

        meta: Dict[str, Any] = {
            "source_name": str(source_name or plan.default_name),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "n_rows": n_rows,
            "n_cols": n_cols,
            "memory_mb": round(plan.num_bytes / (1024 * 1024), 3) if plan.num_bytes is not None else None,
            # Not measured by this engine (see module docstring).
            "duplicate_rows": None,
            "duplicate_rows_pct": None,
            "engine": self.engine,
            "sql": sqls + ([recount_sql] if recount_sql else []) + ref_sqls_run,
            "bytes_processed": sum(u["bytes_processed"] for u in self._usage.values()),
            "bytes_processed_by_section": {k: u["bytes_processed"] for k, u in self._usage.items()},
            # The warehouse's own figures per section: queries, bytes
            # processed (BigQuery) or scanned (Athena), and its time measure.
            "usage_by_section": self._usage,
            "distinct_counts": st.distinct_counts,
            "exact_distinct_columns": sorted(self._exact_columns),
            # Columns left out because their type isn't supported.
            "skipped_columns": skipped,
        }
        result: Dict[str, Any] = {
            "meta": meta,
            "overview": {
                "type_distribution": type_distribution,
                "total_missing_cells": int(total_missing),
                "total_missing_pct": round(100 * total_missing / total_cells, 3) if total_cells else 0.0,
                "sensitive_columns_count": sum(1 for c in column_profiles if c["sensitive"]["is_sensitive"]),
            },
            "columns": column_profiles,
            "correlations": correlations,
            "missing_correlation": None,
            "pk_candidates": pk_candidates,
            "high_correlation_pairs": high_correlation_pairs,
            "duplicate_columns": [],
            "column_dependencies": [],
            "referential_integrity": referential_integrity,
            "reference_suggestions": reference_suggestions,
        }
        alerts = [{"severity": "warning", "column": None, "message": self._skip_message(sk["name"], sk["dtype"])}
                  for sk in skipped]
        result["overview"]["alerts"] = (alerts + helper._build_alerts(column_profiles, 0, n_rows, high_correlation_pairs)
                                        + alerts_for(referential_integrity, st))

        checks = warehouse_checks(st, self.engine, {
            "n_cols": n_cols, "n_skipped": len(skipped), "n_numeric": len(self._numeric_fields(fields)),
            "n_exact": len(self._exact_columns),
            "declared": len(references or {}), "suggestions": reference_suggestions,
        })
        if sampled_table is not None:
            meta["sample"] = self._sample_projection(sampled_table, sample_percent, sample_max_rows, n_rows,
                                                     columns, references)
        finish_run_summary(meta, st, checks, {
            "table": plan.default_name if table is not None else (
                self._table_label(sampled_table) if sampled_table else None),
            "query": query if sampled_table is None else None,
            "sample": (sample_percent, sample_max_rows) if sampled_table else None,
            "columns": list(columns) if columns else None,
            "source_name": given_name,
            "references": [f"{child}={ref}" for child, ref in (references or {}).items()],
            "connection": self._connection(),
        }, self.engine, _version())
        return result

    def to_html(self, profile_dict: Dict[str, Any], output_path: str, static: bool = False) -> str:
        """Write the report; static=True for one with no JavaScript (HTML and CSS only)."""
        render_html(profile_dict, output_path, static=static)
        return output_path

    def _sample_projection(self, table: str, percent: float, max_rows: int, sample_rows: int,
                           columns: Optional[Sequence[str]], references: Optional[Dict[str, str]]) -> Dict[str, Any]:
        """What the same profile of the whole table would use: bytes from
        `_full_run_bytes`, and this run's time (slot time on BigQuery,
        engine time on Athena) x table rows / sample rows, a rough linear
        guide (large queries rarely scale exactly)."""
        ref = self._table_label(table)
        table_rows = self._table_rows(table)
        full_time_key = f"full_{self.time_key}"
        out: Dict[str, Any] = {"table": ref, "percent": percent, "max_rows": max_rows,
                               "sample_rows": sample_rows, "table_rows": table_rows,
                               "full_bytes_processed": None, full_time_key: None, "scale": None}
        if self._can_price():
            self._say(f"Projecting a full run of {ref} ...")
            plan = self._plan(table, None, columns, references)
            out["full_bytes_processed"] = self._full_run_bytes(plan)
        empty, whole = self._sample_warnings()
        if sample_rows == 0:
            out["warning"] = empty
        elif table_rows and sample_rows >= table_rows:
            out["warning"] = whole
        times = [u[self.time_key] for u in self._usage.values() if u.get(self.time_key) is not None]
        if table_rows and sample_rows:
            out["scale"] = table_rows / sample_rows
            if times:
                out[full_time_key] = int(sum(times) * out["scale"])
        return out

    def _possible_keys(self, fields: Sequence[Field], row: Dict[str, Any],
                       n_rows: int) -> List[Tuple[int, str, str, str]]:
        """Columns whose approximate counts say they could be a key: no
        NULLs, and a unique share within KEY_RECOUNT_MARGIN_PCT of the bar
        a primary key (100%) or a reference target (ri_parent_min_unique_pct)
        must clear."""
        bar = min(100.0, self.settings.ri_parent_min_unique_pct) - KEY_RECOUNT_MARGIN_PCT
        keys = []
        for i, (name, field_type, mode) in enumerate(fields):
            missing = int(row.get(f"c{i}__missing") or 0)
            approx = int(row.get(f"c{i}__distinct") or 0)
            if missing == 0 and approx and 100 * approx / n_rows >= bar:
                keys.append((i, name, field_type, mode))
        return keys

    def _run_reference(self, chk: _RefCheck, child: Dict[str, Any]) -> Dict[str, Any]:
        rows = self._run_logged(chk.sql, f"Reference check {chk.child} -> {chk.label}", section="references")
        rows = [r for r in rows if r.get("value") is not None]
        return build_result(
            chk.child, chk.label, chk.source, chk.same_table,
            checked=child["count"] - child["missing"],
            orphans=int(rows[0]["orphans"]) if rows else 0,
            orphan_values=int(rows[0]["orphan_values"]) if rows else 0,
            samples=[(x["value"], int(x["n"])) for x in rows],
            sensitive=child["sensitive"]["is_sensitive"],
            compared_as="text" if chk.as_text else "value",
            sample_n=self.settings.ri_sample_orphans,
        )

    # -------------------------------------------------------------- per column
    def _column_profile(self, alias: str, name: str, field_type: str, mode: str,
                        row: Dict[str, Any], n_rows: int) -> Dict[str, Any]:
        def get(metric: str) -> Any:
            return row.get(f"{alias}__{metric}")

        kind = self._column_kind(field_type, mode, name)
        missing = int(get("missing") or 0)
        non_null = max(n_rows - missing, 0)
        # An approximate distinct count can overshoot the row count.
        unique = min(int(get("distinct") or 0), non_null)

        top_values = []
        for value, count in self._decode_top(get("top")):
            if value is None:
                continue
            top_values.append({"value": str(value)[:200], "count": int(count),
                               "pct": round(100 * count / n_rows, 2) if n_rows else 0.0})
        top_values = top_values[: self.settings.top_n_values]
        if top_values and top_values[0]["count"] <= 1 and n_rows > 1:
            # Every value occurs once: a "top 10" would just be ten
            # arbitrary raw values, so show none.
            top_values = []

        mean_length = _safe_float(get("mean_length"))
        semantic_kind = {"bytes": "other", "time": "other", "complex": "other"}.get(kind, kind)
        semantic_type, confidence, notes = infer_semantic_type_from_summary(
            name, semantic_kind, non_null, unique, avg_length=mean_length,
            top_values=[tv["value"] for tv in top_values],
        )
        notes = list(notes) + self._extra_notes(field_type, mode)
        if name not in getattr(self, "_exact_columns", ()):
            notes.append(f"Distinct count is approximate ({self.approx_distinct_name}).")

        profile: Dict[str, Any] = {
            "name": name,
            "dtype": self._dtype_label(field_type, mode),
            "semantic_type": semantic_type,
            "semantic_type_confidence": confidence,
            "semantic_notes": notes,
            "count": n_rows,
            "missing": missing,
            "missing_pct": round(100 * missing / n_rows, 3) if n_rows else 0.0,
            "unique": unique,
            "unique_pct": round(100 * unique / non_null, 3) if non_null else 0.0,
            "memory_bytes": None,
            "numeric_stats": None, "string_stats": None, "datetime_stats": None,
            "boolean_stats": None, "histogram": None, "length_histogram": None,
            "top_values": top_values,
        }

        if kind == "numeric":
            profile["numeric_stats"] = self._numeric_stats(get, field_type, non_null)
        elif kind in ("string", "bytes") and non_null:
            profile["string_stats"] = {
                "min_length": int(get("min_length") or 0),
                "max_length": int(get("max_length") or 0),
                "mean_length": round(mean_length or 0.0, 2),
                "empty_or_whitespace": int(get("blank") or 0),
            }
        elif kind == "boolean" and non_null:
            true_count = int(get("true") or 0)
            profile["boolean_stats"] = {
                "true_count": true_count,
                "false_count": non_null - true_count,
                "true_pct": round(100 * true_count / non_null, 2),
            }
        elif kind == "datetime" and non_null:
            weekdays = {day: int(get(f"dow{i}") or 0) for i, day in enumerate(self.weekdays, start=1)}
            profile["datetime_stats"] = {
                "min_date": _iso(get("min")),
                "max_date": _iso(get("max")),
                "range_days": int(get("range_days") or 0),
                "weekday_distribution": {d: n for d, n in weekdays.items() if n},
                "future_dates": int(get("future") or 0),
            }
        elif kind == "time" and non_null:
            profile["datetime_stats"] = {"min_date": _iso(get("min")), "max_date": _iso(get("max"))}

        # Name-based only: content checks would mean pulling rows out.
        sensitive = detect_sensitive_data(pd.Series([], dtype=object), name, skip_content=True)
        profile["sensitive"] = sensitive
        if sensitive["is_sensitive"]:
            mask_column_profile(profile)

        profile["quality_rules"] = recommend_rules(profile)
        profile["dbt_snippet"] = generate_dbt_snippet(profile)
        return profile

    def _numeric_stats(self, get, field_type: str, non_null: int) -> Dict[str, Any]:
        infinite = int(get("infinite") or 0)
        nan = int(get("nan") or 0)
        n = non_null - infinite - nan  # values the aggregates actually saw
        if n <= 0 and not infinite:
            return {}
        quartiles = self._decode_quartiles(get("quartiles"))
        q1, median, q3 = (quartiles[1], quartiles[2], quartiles[3]) if len(quartiles) == 5 else (None, None, None)
        lo, hi = _safe_float(get("min")), _safe_float(get("max"))
        zeros, negatives = int(get("zeros") or 0), int(get("negatives") or 0)
        # Outlier counts, skewness and kurtosis need a second pass over
        # the data and are left out rather than reported as zero.
        return {
            "mean": _safe_float(get("mean")),
            "std": _safe_float(get("std")),
            "min": lo,
            "q1": q1,
            "median": median,
            "q3": q3,
            "max": hi,
            "range": _safe_float(hi - lo) if lo is not None and hi is not None else None,
            "sum": _safe_float(get("sum")),
            "zeros": zeros,
            "zeros_pct": round(100 * zeros / n, 2) if n > 0 else 0.0,
            "negatives": negatives,
            "negatives_pct": round(100 * negatives / n, 2) if n > 0 else 0.0,
            "skewness": None,
            "kurtosis": None,
            "is_integer_like": self._is_integer(field_type),
            "infinite_count": infinite,
            "nan_count": nan,
            "quantiles_approximate": True,
        }
