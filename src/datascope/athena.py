"""
Amazon Athena engine: profile a table or a SQL query *inside* Athena.

The AWS counterpart of the BigQuery engine. datascope reads the schema
(Glue Data Catalog metadata through Athena, or a `LIMIT 0` run for a
query), writes one single-pass aggregate query in Athena's SQL (Trino)
covering every requested column, runs it, and reshapes the one-row
answer into the same profile dict the pandas engine produces. Only
aggregates come back: no rows are downloaded.

    from datascope import profile_athena

    profile_athena("sales.orders", output_html="orders.html",
                   output_location="s3://my-athena-results/datascope/")
    profile_athena("sales.orders", columns=["order_id", "amount"])
    profile_athena(query="SELECT * FROM sales.orders WHERE status = 'paid'")

Just want the SQL?

    from datascope import AthenaProfiler
    print(AthenaProfiler().build_sql("sales.orders")[0])

Covers the same ground as the BigQuery engine: row count, nulls,
distinct counts (approx_distinct, then exact counts for possible keys),
top values (approx_most_frequent), min / max / mean / std / sum /
quartiles (approx_percentile) for numbers, length stats for strings,
range + weekday split for dates, true/false split for booleans, Pearson
correlations (corr() in the same scan), and referential-integrity
checks (one anti-join per reference). Needs Athena engine version 3.

Athena bills by bytes scanned (US list price $5 per TB, at least 10 MB
per query) and has no dry run, so `estimate()` gives an upper bound from
the size of the table's files in S3.
"""
from __future__ import annotations

import json
import os
import re
import time
from itertools import combinations
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .bigquery import _query_from_clause
from .settings import ATHENA, Settings
from .warehouse import DEFAULT_SAMPLE_MAX_ROWS, DEFAULT_SAMPLE_PERCENT, WarehouseProfiler, _Plan, _RefCheck, format_bytes

_INTEGER_TYPES = {"tinyint", "smallint", "int", "integer", "bigint"}
_FLOAT_TYPES = {"float", "real", "double"}
_NUMERIC_TYPES = _INTEGER_TYPES | _FLOAT_TYPES | {"decimal"}
_STRING_TYPES = {"string", "varchar", "char"}
_BYTES_TYPES = {"binary", "varbinary"}
_DATETIME_NOW = {"date": "current_date", "timestamp": "localtimestamp",
                 "timestamp with time zone": "current_timestamp"}
_TIME_TYPES = {"time", "time with time zone"}
# Profiled by null + distinct count only (compared as JSON text).
_COMPLEX_TYPES = {"array", "map", "struct", "row", "json"}
# day_of_week() numbering (ISO): 1 = Monday.
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
# approx_distinct's maximum standard error: about BigQuery's HLL++ (the
# default, 2.3%, would be too loose to pick out possible keys).
APPROX_DISTINCT_ERROR = 0.01
# Counters approx_most_frequent keeps: more means better counts for top values.
_TOP_CAPACITY = 10_000

_TABLE_PART_RE = re.compile(r"^[\w\-]+$")

# Athena list price (most regions), USD per TB scanned, and the smallest
# amount a query is billed for. Override with `price_per_tb_usd`.
USD_PER_TB_SCANNED = 5.0
MIN_BYTES_BILLED = 10 * 1024 ** 2

DEFAULT_CATALOG = "AwsDataCatalog"
DEFAULT_WORKGROUP = "primary"


def base_type(field_type: str) -> str:
    """'decimal(10,2)' -> 'decimal', 'array<int>' -> 'array',
    'timestamp(3) with time zone' -> 'timestamp with time zone'."""
    t = re.sub(r"\(\s*\d+\s*(,\s*\d+\s*)?\)", "", (field_type or "").strip().lower())
    t = re.split(r"[<(]", t, maxsplit=1)[0]
    return " ".join(t.split())


def _column_kind(field_type: str, name: Optional[str] = None) -> str:
    """Collapse an Athena (Glue or Trino) type into the shapes we profile.
    Raises ValueError for a type that isn't recognised."""
    t = base_type(field_type)
    if t in _NUMERIC_TYPES:
        return "numeric"
    if t in _STRING_TYPES:
        return "string"
    if t in _BYTES_TYPES:
        return "bytes"
    if t == "boolean":
        return "boolean"
    if t in _DATETIME_NOW:
        return "datetime"
    if t in _TIME_TYPES:
        return "time"
    if t in _COMPLEX_TYPES:
        return "complex"
    where = f" for column {name!r}" if name else ""
    raise ValueError(f"Unsupported Athena type {field_type!r}{where}.")


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_parts(table: str, database: Optional[str] = None) -> List[str]:
    """'db.t' or 'catalog.db.t' (optionally "double-quoted" parts) as a
    list; a bare 't' takes `database`."""
    parts = [p.strip().strip('"') for p in table.strip().split(".")]
    if len(parts) == 1 and database:
        parts = [database] + parts
    if not 2 <= len(parts) <= 3 or not all(_TABLE_PART_RE.match(p) for p in parts):
        raise ValueError(
            f"Not a valid Athena table reference: {table!r} "
            "(expected 'database.table' or 'catalog.database.table', or 'table' with a default database)."
        )
    return parts


def table_from_clause(table: str, database: Optional[str] = None) -> str:
    return ".".join(quote_identifier(p) for p in table_parts(table, database))


def _numeric_value(name: str, field_type: str) -> str:
    """A numeric column as DOUBLE with NaN / +-inf turned into NULL, so
    they can't poison an aggregate."""
    c = quote_identifier(name)
    if base_type(field_type) in _FLOAT_TYPES:
        return f"CAST(IF(is_nan({c}) OR is_infinite({c}), NULL, {c}) AS DOUBLE)"
    return f"CAST({c} AS DOUBLE)"


def _as_json_text(expr: str) -> str:
    # json_format keeps the value parseable: Athena hands every result
    # back as text, and its own rendering of arrays and maps is ambiguous.
    return f"json_format(CAST({expr} AS JSON))"


def correlation_expressions(numeric: Sequence[Tuple[int, str, str]]) -> List[Tuple[str, str]]:
    """(result_alias, corr() expression) for every pair of `numeric`
    columns, given as (field index, name, type). corr() skips rows where
    either side is NULL: pairwise-complete, like pandas."""
    return [
        (f"corr__{i}__{j}", f"corr({_numeric_value(a, ta)}, {_numeric_value(b, tb)})")
        for (i, a, ta), (j, b, tb) in combinations(numeric, 2)
    ]


def _column_expressions(alias: str, name: str, field_type: str, top_n: int,
                        exact_distinct: bool) -> List[Tuple[str, str]]:
    """(result_column_alias, sql_expression) pairs for one column."""
    c = quote_identifier(name)
    kind = _column_kind(field_type, name)
    t = base_type(field_type)
    out: List[Tuple[str, str]] = []

    def add(metric: str, expr: str) -> None:
        out.append((f"{alias}__{metric}", expr))

    add("missing", f"COUNT_IF({c} IS NULL)")
    # Arrays, maps and rows are compared by their JSON text.
    distinct_arg = _as_json_text(c) if kind == "complex" else c
    if exact_distinct:
        add("distinct", f"COUNT(DISTINCT {distinct_arg})")
    else:
        add("distinct", f"approx_distinct({distinct_arg}, {APPROX_DISTINCT_ERROR})")

    if kind == "numeric":
        x = _numeric_value(name, field_type)
        if t in _FLOAT_TYPES:
            add("infinite", f"COUNT_IF(is_infinite({c}))")
            add("nan", f"COUNT_IF(is_nan({c}))")
        add("min", f"MIN({x})")
        add("max", f"MAX({x})")
        add("mean", f"AVG({x})")
        add("std", f"stddev_samp({x})")
        add("sum", f"SUM({x})")
        add("quartiles", _as_json_text(f"approx_percentile({x}, ARRAY[0, 0.25, 0.5, 0.75, 1])"))
        add("zeros", f"COUNT_IF({x} = 0)")
        add("negatives", f"COUNT_IF({x} < 0)")
    elif kind in ("string", "bytes"):
        length = f"length({c})"
        add("min_length", f"MIN({length})")
        add("max_length", f"MAX({length})")
        add("mean_length", f"AVG(CAST({length} AS DOUBLE))")
        add("blank", f"COUNT_IF(trim({c}) = '')" if kind == "string" else f"COUNT_IF({length} = 0)")
    elif kind == "boolean":
        add("true", f"COUNT_IF({c})")
    elif kind == "datetime":
        add("min", f"MIN({c})")
        add("max", f"MAX({c})")
        add("range_days", f"date_diff('day', CAST(MIN({c}) AS DATE), CAST(MAX({c}) AS DATE))")
        add("future", f"COUNT_IF({c} > {_DATETIME_NOW[t]})")
        for i in range(1, 8):
            add(f"dow{i}", f"COUNT_IF(day_of_week({c}) = {i})")
    elif kind == "time":
        add("min", f"MIN({c})")
        add("max", f"MAX({c})")

    if kind not in ("complex", "bytes") and top_n > 0:
        add("top", _as_json_text(f"approx_most_frequent({top_n}, CAST({c} AS VARCHAR), {_TOP_CAPACITY})"))
    return out


def _select(lines: List[str], from_clause: str) -> str:
    """SELECT with one expression per line and `-- comments` between
    them, commas only where the next line is another expression."""
    body = []
    for i, line in enumerate(lines):
        is_comment = line.lstrip().startswith("--")
        last_expr = not any(not l.lstrip().startswith("--") for l in lines[i + 1:])
        body.append(line if (is_comment or last_expr) else line + ",")
    return "SELECT\n" + "\n".join(body) + f"\nFROM {from_clause} AS _datascope_src"


def build_profile_sql(
    from_clause: str,
    fields: Sequence[Tuple[str, str, str]],
    top_n_values: int = 10,
    exact_distinct: bool = True,
    alias_offset: int = 0,
    extra: Sequence[Tuple[str, str]] = (),
) -> str:
    """The profiling query: one scan, one result row. `fields` is (name,
    type, mode) per column; result columns are `c<i>__<metric>` plus
    `n_rows`, as on BigQuery."""
    lines = ["  COUNT(*) AS n_rows"]
    for i, (name, field_type, _mode) in enumerate(fields):
        alias = f"c{alias_offset + i}"
        lines.append(f"  -- {name.replace(chr(10), ' ')} ({field_type})")
        for result_alias, expr in _column_expressions(alias, name, field_type, top_n_values, exact_distinct):
            lines.append(f"  {expr} AS {result_alias}")
    if extra:
        lines.append("  -- correlations between numeric columns")
        lines.extend(f"  {expr} AS {result_alias}" for result_alias, expr in extra)
    return _select(lines, from_clause)


def build_reference_sql(child_from: str, child_col: str, parent_from: str, parent_col: str,
                        as_text: bool = False, sample: int = 5) -> str:
    """Referential-integrity check as one anti-join: child values (NULLs
    excluded) with no match among the parent's distinct values. At most
    `sample` rows come back (the most frequent orphan values), each
    carrying the totals, so no rows back means no orphans."""
    c, p = quote_identifier(child_col), quote_identifier(parent_col)
    cv = f"CAST({c} AS VARCHAR)" if as_text else c
    pv = f"CAST({p} AS VARCHAR)" if as_text else p
    return (
        # Both columns quoted by quote_identifier above.
        "SELECT\n"  # nosec B608
        "  CAST(child.v AS VARCHAR) AS value,\n"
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


def build_distinct_sql(from_clause: str, columns: Sequence[Tuple[int, str, str, str]]) -> str:
    """Exact distinct counts for a few columns, as `c<i>__distinct`."""
    exprs = []
    for i, name, field_type, _mode in columns:
        c = quote_identifier(name)
        arg = _as_json_text(c) if _column_kind(field_type, name) == "complex" else c
        exprs.append(f"  COUNT(DISTINCT {arg}) AS c{i}__distinct")
    return "SELECT\n" + ",\n".join(exprs) + f"\nFROM {from_clause} AS _datascope_src"


def sample_query(table: str, percent: float = DEFAULT_SAMPLE_PERCENT, max_rows: int = DEFAULT_SAMPLE_MAX_ROWS,
                 database: Optional[str] = None) -> str:
    """SELECT * from a random `percent` of the table (TABLESAMPLE SYSTEM:
    whole splits, so unsampled files are skipped), capped at `max_rows`."""
    if not 0 < percent <= 100:
        raise ValueError(f"sample percent must be > 0 and <= 100, got {percent!r}")
    if max_rows < 1:
        raise ValueError(f"sample max rows must be >= 1, got {max_rows!r}")
    # Table quoted by table_from_clause; percent and rows are numbers.
    return (f"SELECT * FROM {table_from_clause(table, database)} TABLESAMPLE SYSTEM ({percent:g}) "  # nosec B608
            f"LIMIT {int(max_rows)}")


def _decode_value(text: Optional[str], athena_type: str) -> Any:
    """Athena returns every value as text; turn it back into a number or
    boolean where its column type says so."""
    if text is None:
        return None
    t = base_type(athena_type)
    if t in _INTEGER_TYPES:
        return int(text)
    if t in _NUMERIC_TYPES:
        return float(text)
    if t == "boolean":
        return text.lower() == "true"
    return text


def _cost(nbytes: Optional[int], queries: int, price_per_tb: float) -> Optional[float]:
    """On-demand cost of `queries` queries scanning `nbytes` in all, each
    billed for at least 10 MB."""
    if nbytes is None:
        return None
    billed = max(nbytes, MIN_BYTES_BILLED * queries)
    return round(billed / 1024 ** 4 * price_per_tb, 4)


class AthenaQueryError(RuntimeError):
    """An Athena query failed, was cancelled, or went over the byte cap."""


class AthenaProfiler(WarehouseProfiler):
    """Profile an Amazon Athena table or query by pushing the work down as SQL.

    Parameters
    ----------
    client : boto3 Athena client, optional
        Reused if given; otherwise one is created from `region` /
        `profile` and your default AWS credentials.
    database : default database, for unqualified table names and queries.
    catalog : data catalog (default "AwsDataCatalog", the Glue catalog).
    workgroup : workgroup the queries run in (default "primary").
    output_location : S3 URI for query results, e.g.
        "s3://my-athena-results/datascope/". Needed unless the workgroup
        sets one.
    max_bytes_scanned : stop a query once it has scanned more than this
        (checked while it runs, so it can overshoot a little). For a hard
        limit, set the workgroup's per-query data usage control.
    s3_client : boto3 S3 client, optional, used by estimate() to size the
        table's files.
    settings, progress, **kwargs : as for BigQueryProfiler.

    Suggested references default to "list" on this engine: listed with an
    upper bound of what checking each would scan, but not run.
    """

    engine = ATHENA
    engine_label = "Athena"
    approx_distinct_name = "approx_distinct"
    weekdays = _WEEKDAYS
    usage_keys = ("engine_ms",)
    time_key = "engine_ms"
    bytes_verb = "scanned"
    poll_interval = 0.25       # first wait between status checks, seconds
    max_poll_interval = 2.0

    def __init__(
        self,
        client: Any = None,
        database: Optional[str] = None,
        catalog: Optional[str] = None,
        workgroup: Optional[str] = None,
        output_location: Optional[str] = None,
        region: Optional[str] = None,
        profile: Optional[str] = None,
        max_bytes_scanned: Optional[int] = None,
        s3_client: Any = None,
        settings: Optional[Settings] = None,
        progress: Optional[Callable[[str], None]] = None,
        **kwargs: Any,
    ):
        super().__init__(settings=settings, progress=progress, **kwargs)
        self._client = client
        self._s3 = s3_client
        self.database = database
        self.catalog = catalog
        self.workgroup = workgroup
        self.output_location = output_location
        self.region = region
        self.profile_name = profile
        self.max_bytes_scanned = max_bytes_scanned
        self._storage_cache: Dict[str, Optional[int]] = {}
        self._metadata_cache: Dict[Tuple[str, ...], Dict[str, Any]] = {}

    # ------------------------------------------------------------ dialect
    def _column_kind(self, field_type: str, mode: str, name: Optional[str] = None) -> str:
        return _column_kind(field_type, name)

    def _is_integer(self, field_type: str) -> bool:
        return base_type(field_type) in _INTEGER_TYPES

    def _table_from_clause(self, table: str) -> str:
        return table_from_clause(table, self.database)

    def _table_label(self, table: str) -> str:
        return ".".join(table_parts(table, self.database))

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
        return sample_query(table, percent, max_rows, self.database)

    def _decode_top(self, value: Any) -> List[Tuple[Any, int]]:
        """approx_most_frequent's map, as JSON text: {"value": count, ...}."""
        if not value:
            return []
        counts = json.loads(value) if isinstance(value, str) else value
        return sorted(((k, int(v)) for k, v in counts.items()), key=lambda kv: (-kv[1], str(kv[0])))

    def _decode_quartiles(self, value: Any) -> List[Optional[float]]:
        if not value:
            return []
        return super()._decode_quartiles(json.loads(value) if isinstance(value, str) else value)

    # ------------------------------------------------------------ client
    def _session(self) -> Any:
        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - depends on env
            raise ImportError('Athena profiling needs the boto3 package: pip install "datascope[athena]"') from exc
        return boto3.Session(profile_name=self.profile_name, region_name=self.region)

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._session().client("athena")
        return self._client

    @property
    def s3(self) -> Any:
        if self._s3 is None:
            self._s3 = self._session().client("s3")
        return self._s3

    def _start(self, sql: str) -> str:
        kwargs: Dict[str, Any] = {"QueryString": sql, "WorkGroup": self.workgroup or DEFAULT_WORKGROUP}
        context = {k: v for k, v in (("Catalog", self.catalog), ("Database", self.database)) if v}
        if context:
            kwargs["QueryExecutionContext"] = context
        if self.output_location:
            kwargs["ResultConfiguration"] = {"OutputLocation": self.output_location}
        return self.client.start_query_execution(**kwargs)["QueryExecutionId"]

    def _wait(self, query_id: str, what: str) -> Dict[str, Any]:
        """Poll until the query finishes; stop it on Ctrl+C or when it
        scans past max_bytes_scanned."""
        delay = self.poll_interval
        try:
            while True:
                execution = self.client.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]
                status = execution.get("Status", {})
                state = status.get("State")
                if state == "SUCCEEDED":
                    return execution
                if state in ("FAILED", "CANCELLED"):
                    reason = status.get("StateChangeReason") or (status.get("AthenaError") or {}).get("ErrorMessage")
                    raise AthenaQueryError(f"{what}: Athena query {query_id} {state.lower()}"
                                           + (f": {reason}" if reason else "."))
                scanned = (execution.get("Statistics") or {}).get("DataScannedInBytes") or 0
                if self.max_bytes_scanned is not None and scanned > self.max_bytes_scanned:
                    self._stop(query_id, what)
                    raise AthenaQueryError(
                        f"{what}: stopped Athena query {query_id} after it scanned {format_bytes(scanned)}, over "
                        f"the {format_bytes(self.max_bytes_scanned)} cap (--max-bytes-billed).")
                if delay:
                    time.sleep(delay)
                delay = min(self.max_poll_interval, delay * 1.5)
        except KeyboardInterrupt:
            # Stopping the program doesn't stop the query: Athena would
            # keep running (and billing) it. Stop it on the way out.
            self._say(f"{what}: interrupted, stopping query {query_id} ...")
            self._stop(query_id, what)
            raise

    def _stop(self, query_id: str, what: str) -> None:
        try:
            self.client.stop_query_execution(QueryExecutionId=query_id)
        except Exception as exc:  # pragma: no cover - best effort
            self._say(f"Could not stop query {query_id}: {exc}. Stop it in the Athena console.")

    def _results(self, query_id: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """(rows as dicts of decoded values, column info)."""
        rows: List[Dict[str, Any]] = []
        columns: List[Dict[str, Any]] = []
        token, first = None, True
        while True:
            kwargs: Dict[str, Any] = {"QueryExecutionId": query_id, "MaxResults": 1000}
            if token:
                kwargs["NextToken"] = token
            page = self.client.get_query_results(**kwargs)
            result_set = page.get("ResultSet", {})
            if first:
                columns = result_set.get("ResultSetMetadata", {}).get("ColumnInfo", [])
            raw = result_set.get("Rows", [])
            if first and raw:
                raw = raw[1:]  # a SELECT's first row holds the column names
            first = False
            for r in raw:
                values = [d.get("VarCharValue") for d in r.get("Data", [])]
                rows.append({col["Name"]: _decode_value(v, col.get("Type", "varchar"))
                             for col, v in zip(columns, values)})
            token = page.get("NextToken")
            if not token:
                return rows, columns

    def _execute(self, sql: str, what: str) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[int]]]:
        query_id = self._start(sql)
        self._say(f"{what}: running (query {query_id}) ...")
        execution = self._wait(query_id, what)
        rows, _ = self._results(query_id)
        stats = execution.get("Statistics") or {}
        engine_ms = stats.get("EngineExecutionTimeInMillis")
        return rows, {"bytes_processed": int(stats.get("DataScannedInBytes") or 0),
                      "engine_ms": int(engine_ms) if engine_ms is not None else None}

    # ------------------------------------------------------------ schema
    def _metadata(self, table: str) -> Dict[str, Any]:
        parts = table_parts(table, self.database)
        catalog = parts[0] if len(parts) == 3 else (self.catalog or DEFAULT_CATALOG)
        key = (catalog,) + tuple(parts[-2:])
        if key not in self._metadata_cache:
            self._metadata_cache[key] = self.client.get_table_metadata(
                CatalogName=catalog, DatabaseName=parts[-2], TableName=parts[-1])["TableMetadata"]
        return self._metadata_cache[key]

    def _table_fields(self, from_clause: str) -> List[Tuple[str, str, str]]:
        meta = self._metadata(from_clause)
        # Partition columns are columns too (and often the useful ones).
        return [(c["Name"], c["Type"], "NULLABLE")
                for c in list(meta.get("Columns") or []) + list(meta.get("PartitionKeys") or [])]

    @staticmethod
    def _stored_bytes(meta: Dict[str, Any]) -> Optional[int]:
        """Table size if the catalog records it (Glue crawlers do)."""
        params = meta.get("Parameters") or {}
        for key in ("totalSize", "sizeKey", "rawDataSize"):
            try:
                return int(params[key])
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def _resolve_source(self, table: Optional[str], query: Optional[str]):
        if (table is None) == (query is None):
            raise ValueError("Pass exactly one of `table` or `query`.")
        if table is not None:
            from_clause = self._table_from_clause(table)
            return (from_clause, self._table_fields(from_clause),
                    self._stored_bytes(self._metadata(from_clause)), self._table_label(table))
        from_clause = _query_from_clause(query)
        # Athena has no dry run: a LIMIT 0 run of the user's own query
        # (wrapped as a subquery) returns its column types and scans nothing.
        probe = f"SELECT * FROM {from_clause} AS _datascope_src LIMIT 0"  # nosec B608
        query_id = self._start(probe)
        self._say(f"Reading the result columns of the query (query {query_id}, LIMIT 0) ...")
        self._wait(query_id, "Reading the query's columns")
        _, columns = self._results(query_id)
        return from_clause, [(c["Name"], c["Type"], "NULLABLE") for c in columns], None, "query"

    # ------------------------------------------------------------ cost
    def _location(self, table: str) -> Optional[str]:
        return (self._metadata(table).get("Parameters") or {}).get("location")

    def _table_storage_bytes(self, table: str) -> Optional[int]:
        """Total size of the files under the table's S3 location: what a
        query reading every column of every partition scans. None when
        unknown (no location, or no permission to list it)."""
        location = self._location(table)
        if not location or not location.startswith("s3://"):
            return None
        if location not in self._storage_cache:
            bucket, _, prefix = location[len("s3://"):].partition("/")
            if prefix and not prefix.endswith("/"):
                prefix += "/"
            total = 0
            try:
                kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
                while True:
                    page = self.s3.list_objects_v2(**kwargs)
                    total += sum(int(o.get("Size") or 0) for o in page.get("Contents") or [])
                    if not page.get("IsTruncated"):
                        break
                    kwargs["ContinuationToken"] = page["NextContinuationToken"]
            except Exception as exc:  # no permission, missing bucket...
                self._say(f"Could not size {location}: {exc}")
                total = None
            self._storage_cache[location] = total
        return self._storage_cache[location]

    def _is_columnar(self, table: str) -> bool:
        params = self._metadata(table).get("Parameters") or {}
        text = " ".join(str(params.get(k, "")) for k in ("inputformat", "classification", "serde.serialization.lib"))
        return bool(re.search(r"parquet|orc", text, re.IGNORECASE))

    def _from_bytes(self, from_clause: str) -> Optional[int]:
        """Upper bound on what one scan of a FROM target reads: its table's
        storage, or None for a query source."""
        if from_clause.startswith("("):
            return None
        return self._table_storage_bytes(from_clause)

    def _ref_bytes(self, chk: _RefCheck) -> Optional[int]:
        """Upper bound for a reference check: both sides' full size."""
        sizes = [self._from_bytes(chk.child_from), self._from_bytes(chk.parent_from)]
        if chk.child_from == chk.parent_from:
            sizes = sizes[:1]  # same table: one scan's worth
        return None if any(s is None for s in sizes) else sum(sizes)

    def _can_price(self) -> bool:
        return True

    def _price(self, chk: _RefCheck) -> Optional[int]:
        return self._ref_bytes(chk)

    def _price_message(self, child: str, parent: str) -> str:
        return f"Sizing suggested reference {child} -> {parent} (S3 listing) ..."

    def _full_run_bytes(self, plan: _Plan) -> Optional[int]:
        one = self._from_bytes(plan.from_clause)
        if one is None:
            return None
        refs = [self._ref_bytes(c) for c in plan.ref_checks]
        if any(r is None for r in refs):
            return None
        return one * len(plan.sqls) + sum(refs)

    def _table_rows(self, table: str) -> Optional[int]:
        params = self._metadata(table).get("Parameters") or {}
        for key in ("numRows", "recordCount"):
            try:
                return int(float(params[key]))
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def _sample_warnings(self) -> Tuple[str, str]:
        return ("The sample came back empty: TABLESAMPLE SYSTEM picks whole splits (files or parts of them), and "
                "a small table may have very few. Raise --sample-percent.",
                "The sample covered the whole table: TABLESAMPLE SYSTEM picks whole splits, and this table is "
                "small enough to have very few. The figures are the full run's.")

    def _connection(self) -> Dict[str, Any]:
        return {"database": self.database, "catalog": self.catalog, "workgroup": self.workgroup,
                "output_location": self.output_location, "region": self.region, "profile": self.profile_name,
                "maximum_bytes_billed": self.max_bytes_scanned}

    # ------------------------------------------------------------ public
    def estimate(self, table: Optional[str] = None, query: Optional[str] = None,
                 columns: Optional[Sequence[str]] = None, price_per_tb_usd: float = USD_PER_TB_SCANNED,
                 references: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """An upper bound on what `profile()` would scan, without running
        any profiling query, in total and per section.

        Athena has no dry run, so this sizes the files under each table's
        S3 location (one listing per table). That is what a scan of every
        column reads: close to exact for CSV and JSON, an overestimate for
        Parquet and ORC, which read only the profiled columns. A query
        source can't be sized (its bytes are None). Each query is billed
        for at least 10 MB.
        """
        plan = self._plan(table, query, columns, references)
        one = self._from_bytes(plan.from_clause)
        columnar = table is not None and self._is_columnar(table)

        def section(name: str, queries: int, nbytes: Optional[int], note: str = "") -> Dict[str, Any]:
            return {"section": name, "queries": queries, "bytes_processed": nbytes,
                    "bytes_processed_human": format_bytes(nbytes) if nbytes is not None else "unknown",
                    "estimated_cost_usd": _cost(nbytes, queries, price_per_tb_usd) if queries else 0.0,
                    "note": note}

        profiling_note = ""
        if one is None:
            profiling_note = ("Unknown: a query source can't be sized before it runs." if table is None else
                              "Unknown: couldn't list the table's S3 location.")
        elif columnar:
            profiling_note = "Upper bound: Parquet/ORC are columnar, so Athena reads only the profiled columns."
        sections = [section("profiling", len(plan.sqls), None if one is None else one * len(plan.sqls),
                            profiling_note)]
        if plan.corr_free_first:
            sections.append(section("correlations", 0, 0, "corr() terms ride in the first profiling query, which "
                                                          "reads the numeric columns anyway."))
        for chk in plan.ref_checks:
            note = ("Upper bound: runs only if profiling shows the parent is a key."
                    if chk.source == "suggested" else "Upper bound: the full size of the table(s) it reads.")
            sections.append(section(f"reference {chk.child} -> {chk.label} ({chk.source})", 1,
                                    self._ref_bytes(chk), note))
        if self.settings.distinct_counts == "keys":
            sections.append(section("exact distinct counts", 0, 0,
                                    "Not priced: runs after profiling, re-reading only the columns that "
                                    "could be keys (no NULLs, nearly all unique), usually few or none."))
        if self.settings.suggested_reference_mode(self.engine) == "list":
            sections.append(section("suggested references", 0, 0,
                                    "Listed after profiling with their size, not run "
                                    "(--suggested-references check runs them)."))
        sqls = plan.sqls + [c.sql for c in plan.ref_checks]
        known = [s for s in sections if s["queries"]]
        total = None if any(s["bytes_processed"] is None for s in known) else sum(s["bytes_processed"] for s in known)
        total_cost = (None if total is None else
                      round(sum(s["estimated_cost_usd"] for s in known), 4))
        return {
            "bytes_processed": total,
            "bytes_processed_human": format_bytes(total) if total is not None else "an unknown amount",
            "estimated_cost_usd": total_cost,
            "price_per_tb_usd": price_per_tb_usd,
            "queries": len(sqls),
            "sections": sections,
            "pricing_note": "An upper bound from the size of each table's files in S3: Athena has no dry run. "
                            "Dollar figures assume per-query pricing (billed per byte scanned, at least 10 MB "
                            "a query). Workgroups on provisioned capacity pay for DPU-hours instead; each run "
                            "reports its engine time.",
            "sql": sqls,
            "skipped_columns": plan.skipped,
        }


def profile_athena(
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
    """One-liner: profile an Athena `table` ("database.table") or the
    result of a SQL `query`, computing everything inside Athena.

    `references` declares referential-integrity checks, e.g.
    {"customer_id": "sales.customers.id"} or, within the same table,
    {"manager_id": "employee_id"}. Writes the HTML report to
    `output_html` (None to skip it) and returns the profile dict: the
    same shape as `datascope.profile()`. The SQL that ran is in
    `result["meta"]["sql"]`.

    Extra keyword arguments go to `AthenaProfiler` (client, database,
    workgroup, output_location, region, distinct_counts, ...).
    """
    profiler = AthenaProfiler(**kwargs)
    result = profiler.profile(table=table, query=query, columns=columns, source_name=source_name,
                              references=references, sample_percent=sample_percent,
                              sample_max_rows=sample_max_rows)
    if output_html:
        profiler.to_html(result, output_html, static=static)
        if open_browser:
            import webbrowser
            webbrowser.open(f"file://{os.path.abspath(output_html)}")
    return result


def estimate_athena_cost(
    table: Optional[str] = None,
    *,
    query: Optional[str] = None,
    columns: Optional[Sequence[str]] = None,
    price_per_tb_usd: float = USD_PER_TB_SCANNED,
    references: Optional[Dict[str, str]] = None,
    **kwargs,
) -> Dict[str, Any]:
    """An upper bound on what profiling `table` would scan, from the size
    of its files in S3. Runs no profiling query. Same arguments as
    `profile_athena`."""
    return AthenaProfiler(**kwargs).estimate(table=table, query=query, columns=columns,
                                             price_per_tb_usd=price_per_tb_usd, references=references)
