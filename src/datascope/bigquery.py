"""
BigQuery engine: profile a table or a SQL query *inside* BigQuery.

Nothing but aggregates ever leaves the warehouse. datascope reads the
schema (table metadata, or a free dry run for a query), writes one
single-pass aggregate query covering every requested column, runs it,
and reshapes the one-row answer into the same profile dict the pandas
engine produces — so the HTML report, quality rules, dbt snippets and
alerts all work unchanged.

    from datascope import profile_bigquery

    profile_bigquery("my-project.sales.orders", output_html="orders.html")
    profile_bigquery("my-project.sales.orders", columns=["order_id", "amount"])
    profile_bigquery(query="SELECT * FROM `my-project.sales.orders` WHERE status = 'paid'")

Just want the SQL, to read it or run it yourself?

    from datascope import BigQueryProfiler
    print(BigQueryProfiler().build_sql("my-project.sales.orders")[0])

What this basic engine covers: row count, nulls, distinct counts, top
values, min / max / mean / std / sum / quartiles (median) for numbers,
length stats for strings, range + weekday split for dates, true/false
split for booleans, and Pearson correlations between numeric columns
(CORR() in the same scan), and referential-integrity checks (one small
anti-join query per declared or suggested reference — see
`references=`). What it deliberately does not (each would need
extra passes over the data): histograms, outlier counts,
duplicate-row detection, composite keys, column relationship dependencies, and
content-based PII detection (PII is flagged from column names only).
"""
from __future__ import annotations

import os
import re
from itertools import combinations
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .settings import BIGQUERY, Settings
# Re-exported: these lived here before the engine-neutral half moved out.
from .warehouse import (DEFAULT_SAMPLE_MAX_ROWS, DEFAULT_SAMPLE_PERCENT, UnsupportedColumnWarning,  # noqa: F401
                        WarehouseProfiler, _iso, _top_entry, _usage_text, format_bytes)

_NUMERIC_TYPES = {"INT64", "INTEGER", "FLOAT64", "FLOAT", "NUMERIC", "BIGNUMERIC", "DECIMAL", "BIGDECIMAL"}
_INTEGER_TYPES = {"INT64", "INTEGER"}
_FLOAT_TYPES = {"FLOAT64", "FLOAT"}
_BOOL_TYPES = {"BOOL", "BOOLEAN"}
# Types profiled by null + distinct count only (compared as JSON text).
_COMPLEX_TYPES = {"STRUCT", "RECORD", "JSON", "GEOGRAPHY", "RANGE", "INTERVAL"}
_DATETIME_NOW = {"DATE": "CURRENT_DATE()", "DATETIME": "CURRENT_DATETIME()", "TIMESTAMP": "CURRENT_TIMESTAMP()"}
# EXTRACT(DAYOFWEEK ...) numbering: 1 = Sunday.
_WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")

_TRAILING_SEMICOLON_RE = re.compile(r"(;(\s|--[^\n]*|#[^\n]*|/\*.*?\*/)*)+\Z", re.DOTALL)
_TABLE_REF_RE = re.compile(r"^([\w\-]+[.:])?[\w\-]+\.[\w\-$*]+$")


def _column_kind(field_type: str, mode: str, name: Optional[str] = None) -> str:
    """Collapse a BigQuery type into the handful of shapes we profile.

    Raises ValueError for a type that isn't recognised, rather than
    guessing how to aggregate it (BigQueryProfiler skips such columns
    with a warning).
    """
    t = (field_type or "").upper()
    known = t in _COMPLEX_TYPES
    kind = "complex"
    if t in _NUMERIC_TYPES:
        kind, known = "numeric", True
    elif t == "STRING":
        kind, known = "string", True
    elif t == "BYTES":
        kind, known = "bytes", True
    elif t in _BOOL_TYPES:
        kind, known = "boolean", True
    elif t in _DATETIME_NOW:
        kind, known = "datetime", True
    elif t == "TIME":
        kind, known = "time", True
    if not known:
        where = f" for column {name!r}" if name else ""
        raise ValueError(
            f"Unsupported BigQuery type {field_type!r}{where}."
        )
    # An ARRAY of any known element type is profiled as a complex value.
    return "complex" if (mode or "").upper() == "REPEATED" else kind


def quote_identifier(name: str) -> str:
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def _table_from_clause(table: str) -> str:
    ref = table.strip().strip("`")
    if not _TABLE_REF_RE.match(ref):
        raise ValueError(
            f"Not a valid BigQuery table reference: {table!r} "
            "(expected 'project.dataset.table' or 'dataset.table')."
        )
    return "`" + ref.replace(":", ".") + "`"


def _query_from_clause(query: str) -> str:
    # Drop the terminating semicolon(s), plus any comments after them.
    q = _TRAILING_SEMICOLON_RE.sub("", query.strip()).rstrip()
    if not q:
        raise ValueError("query is empty.")
    # The closing paren goes on its own line so a trailing `-- comment`
    # in the user's query can't swallow it.
    return "(\n" + q + "\n)"


def _numeric_value(name: str, field_type: str) -> str:
    """A numeric column as FLOAT64 with NaN / +-inf turned into NULL, so
    they can't poison an aggregate. FLOAT64 also keeps SUM from
    overflowing INT64 and keeps NUMERIC results out of Decimal."""
    c = quote_identifier(name)
    if field_type.upper() in _FLOAT_TYPES:
        return f"IF(IS_NAN({c}) OR IS_INF({c}), NULL, {c})"
    return f"CAST({c} AS FLOAT64)"


def correlation_expressions(numeric: Sequence[Tuple[int, str, str]]) -> List[Tuple[str, str]]:
    """(result_alias, CORR expression) for every pair of `numeric`
    columns, given as (field index, name, bigquery_type). CORR skips rows
    where either side is NULL — pairwise-complete, like pandas."""
    return [
        (f"corr__{i}__{j}", f"CORR({_numeric_value(a, ta)}, {_numeric_value(b, tb)})")
        for (i, a, ta), (j, b, tb) in combinations(numeric, 2)
    ]


def _column_expressions(alias: str, name: str, field_type: str, mode: str,
                        top_n: int, exact_distinct: bool) -> List[Tuple[str, str]]:
    """(result_column_alias, sql_expression) pairs for one column."""
    c = quote_identifier(name)
    kind = _column_kind(field_type, mode, name)
    t = field_type.upper()
    out: List[Tuple[str, str]] = []

    def add(metric: str, expr: str) -> None:
        out.append((f"{alias}__{metric}", expr))

    if (mode or "").upper() == "REPEATED":
        # A stored ARRAY is never NULL; "no value" shows up as empty.
        add("missing", f"COUNTIF(IFNULL(ARRAY_LENGTH({c}), 0) = 0)")
    else:
        add("missing", f"COUNTIF({c} IS NULL)")

    # COUNT(DISTINCT) isn't defined for ARRAY/STRUCT/JSON/GEOGRAPHY, so
    # those are compared by their JSON text instead.
    distinct_arg = f"TO_JSON_STRING({c})" if kind == "complex" else c
    if exact_distinct:
        add("distinct", f"COUNT(DISTINCT {distinct_arg})")
    else:
        add("distinct", f"APPROX_COUNT_DISTINCT({distinct_arg})")

    if kind == "numeric":
        x = _numeric_value(name, field_type)
        if t in _FLOAT_TYPES:
            add("infinite", f"COUNTIF(IS_INF({c}))")
            add("nan", f"COUNTIF(IS_NAN({c}))")
        add("min", f"MIN({x})")
        add("max", f"MAX({x})")
        add("mean", f"AVG({x})")
        add("std", f"STDDEV_SAMP({x})")
        add("sum", f"SUM({x})")
        add("quartiles", f"APPROX_QUANTILES({x}, 4)")
        add("zeros", f"COUNTIF({x} = 0)")
        add("negatives", f"COUNTIF({x} < 0)")
    elif kind in ("string", "bytes"):
        length = f"CHAR_LENGTH({c})" if kind == "string" else f"BYTE_LENGTH({c})"
        add("min_length", f"MIN({length})")
        add("max_length", f"MAX({length})")
        add("mean_length", f"AVG({length})")
        if kind == "string":
            add("blank", f"COUNTIF(TRIM({c}) = '')")
        else:
            add("blank", f"COUNTIF({length} = 0)")
    elif kind == "boolean":
        add("true", f"COUNTIF({c})")
    elif kind == "datetime":
        add("min", f"MIN({c})")
        add("max", f"MAX({c})")
        add("range_days", f"DATE_DIFF(CAST(MAX({c}) AS DATE), CAST(MIN({c}) AS DATE), DAY)")
        add("future", f"COUNTIF({c} > {_DATETIME_NOW[t]})")
        for i in range(1, 8):
            add(f"dow{i}", f"COUNTIF(EXTRACT(DAYOFWEEK FROM {c}) = {i})")
    elif kind == "time":
        add("min", f"MIN({c})")
        add("max", f"MAX({c})")

    if kind not in ("complex", "bytes") and top_n > 0:
        # +1 because NULL is counted as a value and dropped afterwards.
        add("top", f"APPROX_TOP_COUNT(CAST({c} AS STRING), {top_n + 1})")
    return out


def build_profile_sql(
    from_clause: str,
    fields: Sequence[Tuple[str, str, str]],
    top_n_values: int = 10,
    exact_distinct: bool = True,
    alias_offset: int = 0,
    extra: Sequence[Tuple[str, str]] = (),
) -> str:
    """The profiling query: one scan, one result row.

    `from_clause` is a quoted table or a parenthesised subquery; `fields`
    is (name, bigquery_type, mode) per column. Result columns are named
    `c<i>__<metric>` (plus `n_rows`), where i is the column's position
    in `fields` offset by `alias_offset`. `extra` is further
    (result_alias, expression) pairs, e.g. `correlation_expressions`.
    """
    lines = ["  COUNT(*) AS n_rows"]
    for i, (name, field_type, mode) in enumerate(fields):
        alias = f"c{alias_offset + i}"
        lines.append(f"  -- {name.replace(chr(10), ' ')} ({field_type}{' ' + mode if (mode or '').upper() == 'REPEATED' else ''})")
        for result_alias, expr in _column_expressions(alias, name, field_type, mode, top_n_values, exact_distinct):
            lines.append(f"  {expr} AS {result_alias}")
    if extra:
        lines.append("  -- correlations between numeric columns")
        lines.extend(f"  {expr} AS {result_alias}" for result_alias, expr in extra)
    body = []
    for i, line in enumerate(lines):
        is_comment = line.lstrip().startswith("--")
        last_expr = not any(not l.lstrip().startswith("--") for l in lines[i + 1:])
        body.append(line if (is_comment or last_expr) else line + ",")
    return "SELECT\n" + "\n".join(body) + f"\nFROM {from_clause} AS _datascope_src"


def build_reference_sql(child_from: str, child_col: str, parent_from: str, parent_col: str,
                        as_text: bool = False, sample: int = 5) -> str:
    """Referential-integrity check as one anti-join: child values (NULLs
    excluded) with no match among the parent's distinct values. Returns
    at most `sample` rows — the most frequent orphan values — each also
    carrying the totals (`orphans` rows, `orphan_values` distinct), so
    no rows back means no orphans."""
    c, p = quote_identifier(child_col), quote_identifier(parent_col)
    cv = f"CAST({c} AS STRING)" if as_text else c
    pv = f"CAST({p} AS STRING)" if as_text else p
    return (
        # Both columns quoted by quote_identifier above.
        "SELECT\n"  # nosec B608
        "  CAST(child.v AS STRING) AS value,\n"
        "  COUNT(*) AS n,\n"
        "  SUM(COUNT(*)) OVER () AS orphans,\n"
        "  COUNT(*) OVER () AS orphan_values\n"
        f"FROM (SELECT {cv} AS v FROM {child_from} AS _datascope_src WHERE {c} IS NOT NULL) AS child\n"
        f"LEFT JOIN (SELECT DISTINCT {pv} AS v FROM {parent_from} AS _datascope_ref WHERE {p} IS NOT NULL) AS parent\n"
        "  ON child.v = parent.v\n"
        "WHERE parent.v IS NULL\n"
        "GROUP BY child.v\n"
        "ORDER BY n DESC, value\n"
        f"LIMIT {int(sample)}"
    )


# BigQuery on-demand list price (US multi-region), USD per TiB scanned.
# It differs by region and doesn't apply to capacity (slot) pricing —
# override with `price_per_tib_usd`.
ON_DEMAND_USD_PER_TIB = 6.25


def _job_usage(job: Any) -> Dict[str, Optional[int]]:
    """Bytes processed, slot milliseconds and bytes shuffled between query
    stages, as BigQuery reports them on a finished job (None if unknown).
    On-demand pricing bills the bytes; capacity (slot) pricing bills slot
    time, which shuffle-heavy queries drive up."""
    plan = getattr(job, "query_plan", None) or []
    shuffle = sum(int(getattr(stage, "shuffle_output_bytes", 0) or 0) for stage in plan) if plan else None
    slot_ms = getattr(job, "slot_millis", None)
    return {"bytes_processed": int(getattr(job, "total_bytes_processed", None) or 0),
            "slot_ms": int(slot_ms) if slot_ms is not None else None,
            "shuffle_bytes": shuffle}


def sample_query(table: str, percent: float = DEFAULT_SAMPLE_PERCENT,
                 max_rows: int = DEFAULT_SAMPLE_MAX_ROWS) -> str:
    """SELECT * from a random `percent` of the table's storage blocks
    (TABLESAMPLE SYSTEM: only those blocks are read and billed), capped at
    `max_rows` rows. Each run picks a different sample."""
    if not 0 < percent <= 100:
        raise ValueError(f"sample percent must be > 0 and <= 100, got {percent!r}")
    if max_rows < 1:
        raise ValueError(f"sample max rows must be >= 1, got {max_rows!r}")
    # Table quoted by _table_from_clause; percent and rows are numbers.
    return (f"SELECT * FROM {_table_from_clause(table)} TABLESAMPLE SYSTEM ({percent:g} PERCENT) "  # nosec B608
            f"LIMIT {int(max_rows)}")


def build_distinct_sql(from_clause: str, columns: Sequence[Tuple[int, str, str, str]]) -> str:
    """Exact distinct counts for a few columns (field index, name, type,
    mode), as `c<i>__distinct`: the second step of distinct_counts="keys"."""
    exprs = []
    for i, name, field_type, mode in columns:
        c = quote_identifier(name)
        arg = f"TO_JSON_STRING({c})" if _column_kind(field_type, mode, name) == "complex" else c
        exprs.append(f"  COUNT(DISTINCT {arg}) AS c{i}__distinct")
    return "SELECT\n" + ",\n".join(exprs) + f"\nFROM {from_clause} AS _datascope_src"


def _skip_message(name: str, field_type: str) -> str:
    return f"Column '{name}' was skipped: unsupported BigQuery type {field_type}."


class BigQueryProfiler(WarehouseProfiler):
    """Profile a BigQuery table or query by pushing the work down as SQL.

    Parameters
    ----------
    client : google.cloud.bigquery.Client, optional
        Reused if given; otherwise one is created from `project` /
        `location` and your default Google credentials.
    maximum_bytes_billed : safety cap passed to every query job.
    settings : datascope.Settings, optional
        Thresholds and limits. Any Settings field can also be passed as
        a keyword, e.g. `distinct_counts="approx"`, `correlations=False`,
        `max_columns_per_query=50`, `suggested_references="check"`.

    Suggested references default to "list" on this engine: after the
    profiling query, plausible same-table references are listed with the
    cost of checking each (a free dry run), but not run. Declared
    `references` always run.

    progress : callable(str), optional
        Called with a line of text as each step starts and finishes
        (query started with its job ID, then time and bytes processed).
        The CLI prints these to stderr.
    """

    engine = BIGQUERY
    engine_label = "BigQuery"
    approx_distinct_name = "APPROX_COUNT_DISTINCT"
    weekdays = _WEEKDAYS
    usage_keys = ("slot_ms", "shuffle_bytes")
    time_key = "slot_ms"

    def __init__(
        self,
        client: Any = None,
        project: Optional[str] = None,
        location: Optional[str] = None,
        maximum_bytes_billed: Optional[int] = None,
        settings: Optional[Settings] = None,
        progress: Optional[Callable[[str], None]] = None,
        **kwargs: Any,
    ):
        super().__init__(settings=settings, progress=progress, **kwargs)
        self._client = client
        self.project = project
        self.location = location
        self.maximum_bytes_billed = maximum_bytes_billed

    # ------------------------------------------------------------ dialect
    def _column_kind(self, field_type: str, mode: str, name: Optional[str] = None) -> str:
        return _column_kind(field_type, mode, name)

    def _is_integer(self, field_type: str) -> bool:
        return field_type.upper() in _INTEGER_TYPES

    def _table_from_clause(self, table: str) -> str:
        return _table_from_clause(table)

    def _table_label(self, table: str) -> str:
        return _table_from_clause(table).strip("`")

    def _profile_sql(self, from_clause, fields, top_n_values, exact_distinct, alias_offset, extra=()):
        return build_profile_sql(from_clause, fields, top_n_values=top_n_values, exact_distinct=exact_distinct,
                                 alias_offset=alias_offset, extra=extra)

    def _correlation_expressions(self, numeric):
        return correlation_expressions(numeric)

    def _reference_sql(self, child_from, child_col, parent_from, parent_col, as_text, sample):
        return build_reference_sql(child_from, child_col, parent_from, parent_col, as_text=as_text, sample=sample)

    def _distinct_sql(self, from_clause, columns):
        return build_distinct_sql(from_clause, columns)

    def _sample_query(self, table, percent, max_rows):
        return sample_query(table, percent, max_rows)

    def _dtype_label(self, field_type: str, mode: str) -> str:
        return f"ARRAY<{field_type}>" if (mode or "").upper() == "REPEATED" else field_type

    def _extra_notes(self, field_type: str, mode: str) -> List[str]:
        if (mode or "").upper() == "REPEATED":
            return ["Repeated (ARRAY) column — empty arrays are counted as missing."]
        return []

    # ------------------------------------------------------------ client
    @property
    def client(self) -> Any:
        if self._client is None:
            try:
                from google.cloud import bigquery
            except ImportError as exc:  # pragma: no cover - depends on env
                raise ImportError(
                    "BigQuery profiling needs the google-cloud-bigquery package: "
                    'pip install "datascope[bigquery]"'
                ) from exc
            self._client = bigquery.Client(project=self.project, location=self.location)
        return self._client

    def _job_config(self, dry_run: bool = False) -> Any:
        try:
            from google.cloud import bigquery
        except ImportError:  # a caller-supplied client that isn't the Google one
            return None
        config = bigquery.QueryJobConfig(dry_run=dry_run, use_query_cache=not dry_run)
        if not dry_run:
            config.labels = {"tool": "datascope"}
            if self.maximum_bytes_billed is not None:
                config.maximum_bytes_billed = self.maximum_bytes_billed
        return config

    def _run(self, sql: str, dry_run: bool = False) -> Any:
        config = self._job_config(dry_run=dry_run)
        kwargs = {"job_config": config} if config is not None else {}
        if self.location:
            kwargs["location"] = self.location
        return self.client.query(sql, **kwargs)

    def _execute(self, sql: str, what: str) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[int]]]:
        """Run a query and wait for it, reporting its start with the job ID
        (to find it in the console)."""
        job = self._run(sql)
        job_id = getattr(job, "job_id", None)
        self._say(f"{what}: running" + (f" (job {job_id})" if job_id else "") + " ...")
        try:
            rows = list(job.result())
        except KeyboardInterrupt:
            # Stopping the program doesn't stop the job: BigQuery would
            # keep running (and billing) it. Cancel it on the way out.
            if hasattr(job, "cancel"):
                self._say(f"{what}: interrupted, cancelling job {job_id or ''} ...")
                try:
                    job.cancel()
                except Exception as exc:  # pragma: no cover - best effort
                    self._say(f"Could not cancel job {job_id}: {exc}. Cancel it in the BigQuery console.")
            raise
        return [dict(r.items()) for r in rows], _job_usage(job)

    def _can_dry_run(self) -> bool:
        return self._job_config(dry_run=True) is not None

    def _dry_run_bytes(self, sql: str) -> int:
        return int(getattr(self._run(sql, dry_run=True), "total_bytes_processed", None) or 0)

    def _can_price(self) -> bool:
        return self._can_dry_run()

    def _price(self, chk) -> Optional[int]:
        return self._dry_run_bytes(chk.sql)

    def _price_message(self, child: str, parent: str) -> str:
        return f"Pricing suggested reference {child} -> {parent} (free dry run) ..."

    @staticmethod
    def _fields(schema: List[Any]) -> List[Tuple[str, str, str]]:
        return [(f.name, f.field_type, getattr(f, "mode", None) or "NULLABLE") for f in schema]

    def _resolve_source(self, table: Optional[str], query: Optional[str]):
        """-> (from_clause, fields, stored bytes if known, default source name)"""
        if (table is None) == (query is None):
            raise ValueError("Pass exactly one of `table` or `query`.")
        if table is not None:
            from_clause = _table_from_clause(table)
            ref = from_clause.strip("`")
            tbl = self.client.get_table(ref)
            return from_clause, self._fields(tbl.schema), getattr(tbl, "num_bytes", None), ref

        from_clause = _query_from_clause(query)
        # The user's own query, wrapped as a subquery by _query_from_clause.
        probe = f"SELECT * FROM {from_clause} AS _datascope_src LIMIT 0"  # nosec B608
        job = self._run(probe, dry_run=True)  # dry run: free, returns the schema
        schema = getattr(job, "schema", None)
        if not schema:
            schema = self._run(probe).result().schema
        return from_clause, self._fields(schema), None, "query"

    def _table_fields(self, from_clause: str) -> List[Tuple[str, str, str]]:
        return self._fields(self.client.get_table(from_clause.strip("`")).schema)

    def _table_rows(self, table: str) -> Optional[int]:
        rows = getattr(self.client.get_table(self._table_label(table)), "num_rows", None)
        return int(rows) if rows is not None else None

    def _full_run_bytes(self, plan) -> Optional[int]:
        """A free dry run of the full-table queries (BigQuery's own figure, an upper bound)."""
        return sum(self._dry_run_bytes(q) for q in plan.sqls + [c.sql for c in plan.ref_checks])

    def _sample_warnings(self) -> Tuple[str, str]:
        # TABLESAMPLE SYSTEM picks whole storage blocks, so a small table
        # (stored in few blocks) can come back whole, or empty.
        return ("The sample came back empty: TABLESAMPLE picks whole storage blocks, and a small "
                "table may have very few. Raise --sample-percent.",
                "The sample covered the whole table: TABLESAMPLE picks whole storage blocks, and "
                "this table is small enough to be stored in very few. The figures are the full run's.")

    def _connection(self) -> Dict[str, Any]:
        return {"project": self.project, "location": self.location,
                "maximum_bytes_billed": self.maximum_bytes_billed}

    # ------------------------------------------------------------ public
    def estimate(self, table: Optional[str] = None, query: Optional[str] = None,
                 columns: Optional[Sequence[str]] = None,
                 price_per_tib_usd: float = ON_DEMAND_USD_PER_TIB,
                 references: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """How much data `profile()` would scan, without running it, in
        total and per section (`sections`): profiling, correlations, and
        each referential-integrity check.

        Uses BigQuery dry runs (free; the same number the console shows
        as "This query will process ..."). Correlations are priced as the
        difference between dry runs of the first profiling query with and
        without them. Figures are upper bounds: clustered tables and
        cached results can come in lower. `estimated_cost_usd` is bytes x
        the on-demand price and ignores the monthly free tier; it doesn't
        apply if you pay for capacity.
        """
        # Checked first: without a dry-run config nothing below is safe to send.
        if not self._can_dry_run():
            raise RuntimeError(
                "Estimating needs a dry run, which requires the google-cloud-bigquery "
                'package: pip install "datascope[bigquery]"'
            )
        plan = self._plan(table, query, columns, references)
        cost = lambda b: round(b / 1024 ** 4 * price_per_tib_usd, 4)

        def section(name: str, queries: int, nbytes: int, note: str = "") -> Dict[str, Any]:
            return {"section": name, "queries": queries, "bytes_processed": nbytes,
                    "bytes_processed_human": format_bytes(nbytes), "estimated_cost_usd": cost(nbytes), "note": note}

        profiling = [self._dry_run_bytes(sql) for sql in plan.sqls]
        sections = []
        corr_bytes = max(0, profiling[0] - self._dry_run_bytes(plan.corr_free_first)) if plan.corr_free_first else 0
        sections.append(section("profiling", len(plan.sqls), sum(profiling) - corr_bytes))
        if plan.corr_free_first:
            sections.append(section("correlations", 0, corr_bytes,
                                    "Extra columns the first profiling query reads for CORR(); "
                                    "0 when it already reads them all. --no-correlations removes it."))
        for chk in plan.ref_checks:
            note = ("Upper bound: runs only if profiling shows the parent is a key."
                    if chk.source == "suggested" else "")
            sections.append(section(f"reference {chk.child} -> {chk.label} ({chk.source})", 1,
                                    self._dry_run_bytes(chk.sql), note))
        if self.settings.distinct_counts == "keys":
            sections.append(section("exact distinct counts", 0, 0,
                                    "Not priced: runs after profiling, re-reading only the columns that "
                                    "could be keys (no NULLs, nearly all unique), usually few or none."))
        if self.settings.suggested_reference_mode(self.engine) == "list":
            sections.append(section("suggested references", 0, 0,
                                    "Listed after profiling with their cost, not run "
                                    "(--suggested-references check runs them)."))
        sqls = plan.sqls + [c.sql for c in plan.ref_checks]
        total = sum(s["bytes_processed"] for s in sections)
        return {
            "bytes_processed": total,
            "bytes_processed_human": format_bytes(total),
            "estimated_cost_usd": cost(total),
            "price_per_tib_usd": price_per_tib_usd,
            "queries": len(sqls),
            "sections": sections,
            # Dry runs measure bytes only. Under capacity (slot) pricing the
            # cost is slot time, which only a real run reports.
            "pricing_note": "Dollar figures assume on-demand pricing (billed per byte processed). If your "
                            "organisation pays for slots (capacity pricing), you are billed for slot time "
                            "instead, which a dry run can't predict: each run reports its slot time.",
            "sql": sqls,
            "skipped_columns": plan.skipped,
        }


def profile_bigquery(
    table: Optional[str] = None,
    *,
    query: Optional[str] = None,
    columns: Optional[Sequence[str]] = None,
    output_html: Optional[str] = "data_profile_report.html",
    source_name: Optional[str] = None,
    open_browser: bool = False,
    references: Optional[Dict[str, str]] = None,
    sample_percent: Optional[float] = None,
    sample_max_rows: int = DEFAULT_SAMPLE_MAX_ROWS,
    static: bool = False,
    **kwargs,
) -> Dict[str, Any]:
    """One-liner: profile a BigQuery `table` ("project.dataset.table") or
    the result of a SQL `query`, computing everything inside BigQuery.

    `columns` restricts profiling to a subset (default: every column).
    `references` declares referential-integrity checks, e.g.
    {"customer_id": "my-project.sales.customers.id"} or, within the same
    table, {"manager_id": "employee_id"}.
    Writes the HTML report to `output_html` (pass None to skip it;
    `static=True` writes it with no JavaScript, as HTML and CSS only) and
    returns the profile dict — same shape as `datascope.profile()`. The
    SQL that ran is in `result["meta"]["sql"]`.

    Extra keyword arguments go to `BigQueryProfiler` (client, project,
    location, distinct_counts, top_n_values, maximum_bytes_billed, ...).
    """
    profiler = BigQueryProfiler(**kwargs)
    result = profiler.profile(table=table, query=query, columns=columns, source_name=source_name,
                              references=references, sample_percent=sample_percent,
                              sample_max_rows=sample_max_rows)
    if output_html:
        profiler.to_html(result, output_html, static=static)
        if open_browser:
            import webbrowser
            webbrowser.open(f"file://{os.path.abspath(output_html)}")
    return result


def estimate_bigquery_cost(
    table: Optional[str] = None,
    *,
    query: Optional[str] = None,
    columns: Optional[Sequence[str]] = None,
    price_per_tib_usd: float = ON_DEMAND_USD_PER_TIB,
    references: Optional[Dict[str, str]] = None,
    **kwargs,
) -> Dict[str, Any]:
    """Dry-run the profiling SQL for `table` / `query` and return how many
    bytes it would scan and the approximate on-demand cost. Runs nothing
    and costs nothing. Same arguments as `profile_bigquery`."""
    return BigQueryProfiler(**kwargs).estimate(table=table, query=query, columns=columns,
                                               price_per_tib_usd=price_per_tib_usd, references=references)
