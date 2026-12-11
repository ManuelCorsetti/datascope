"""
A stand-in for boto3's Athena (and S3) client that actually *executes*
the SQL datascope generates, so the Athena engine can be tested end to
end without an AWS account.

Each query is parsed with sqlglot's Trino dialect (Athena engine v3 is
Trino, so SQL that isn't valid there fails here), transpiled to DuckDB
and run against in-memory tables. It mimics the parts of the Athena API
datascope uses: start / poll / stop a query execution, and results that
come back as text, a page at a time, with the column names as the first
row. It is a close approximation, not Athena itself:

* approx_most_frequent has no DuckDB equivalent, so it is computed with
  an exact GROUP BY and spliced into the row.
* is_infinite is renamed to DuckDB's isinf.
* DuckDB's quantile and distinct estimators differ from Athena's.
"""
from __future__ import annotations

import itertools
import json
import logging
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import duckdb
import pandas as pd
import sqlglot
from sqlglot import exp

logging.getLogger("sqlglot").setLevel(logging.ERROR)  # approx_distinct's accuracy argument is dropped

_TOP_RE = re.compile(r"^\s*json_format\(CAST\(approx_most_frequent\((?P<n>\d+), (?P<expr>.+), \d+\) AS JSON\)\) "
                     r"AS (?P<alias>c\d+__top),?\s*$", re.MULTILINE)
_FROM_RE = re.compile(r"\nFROM (?P<src>.+) AS _datascope_src\s*\Z", re.DOTALL)


def trino_type(duck_type: str) -> str:
    """A DuckDB column type as Athena reports it in query results."""
    t = str(duck_type).upper()
    if t.endswith("[]"):
        return "array"
    if t.startswith("DECIMAL"):
        return "decimal"
    if t.startswith("STRUCT"):
        return "row"
    if t.startswith("MAP"):
        return "map"
    return {"BIGINT": "bigint", "INTEGER": "integer", "SMALLINT": "smallint", "TINYINT": "tinyint",
            "HUGEINT": "bigint", "DOUBLE": "double", "FLOAT": "real", "VARCHAR": "varchar", "BOOLEAN": "boolean",
            "DATE": "date", "TIME": "time", "TIMESTAMP": "timestamp", "TIMESTAMP_NS": "timestamp",
            "TIMESTAMP WITH TIME ZONE": "timestamp with time zone", "BLOB": "varbinary", "JSON": "json"}.get(t, t.lower())


def glue_type(duck_type: str) -> str:
    """A DuckDB column type as the Glue Data Catalog would declare it."""
    t = str(duck_type).upper()
    if t.endswith("[]"):
        return f"array<{glue_type(t[:-2])}>"
    if t.startswith("DECIMAL"):
        return t.lower()
    if t.startswith("STRUCT"):
        return "struct<" + t[len("STRUCT("):-1].lower().replace(" ", ":") + ">"
    return {"BIGINT": "bigint", "INTEGER": "int", "SMALLINT": "smallint", "TINYINT": "tinyint", "DOUBLE": "double",
            "FLOAT": "float", "VARCHAR": "string", "BOOLEAN": "boolean", "DATE": "date", "TIMESTAMP": "timestamp",
            "TIMESTAMP_NS": "timestamp", "BLOB": "binary"}.get(t, t.lower())  # others -> "unsupported"


def _text(value: Any) -> Optional[str]:
    """A value as Athena's GetQueryResults renders it."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return "NaN" if value != value else ("Infinity" if value == float("inf") else
                                             "-Infinity" if value == float("-inf") else repr(value))
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


class FakeS3:
    """list_objects_v2 over made-up objects, two per page."""

    def __init__(self, objects: Optional[Dict[str, int]] = None):
        self.objects = dict(objects or {})   # "s3://bucket/key" -> size
        self.calls: List[Dict[str, Any]] = []

    def list_objects_v2(self, Bucket: str, Prefix: str = "", ContinuationToken: Optional[str] = None) -> Dict[str, Any]:
        self.calls.append({"Bucket": Bucket, "Prefix": Prefix})
        keys = sorted(k[len(f"s3://{Bucket}/"):] for k in self.objects if k.startswith(f"s3://{Bucket}/{Prefix}"))
        start = int(ContinuationToken or 0)
        page = keys[start:start + 2]
        out: Dict[str, Any] = {"Contents": [{"Key": k, "Size": self.objects[f"s3://{Bucket}/{k}"]} for k in page],
                               "IsTruncated": start + 2 < len(keys)}
        if out["IsTruncated"]:
            out["NextContinuationToken"] = str(start + 2)
        return out


class DuckDBAthenaClient:
    """The boto3 Athena client surface datascope uses, backed by DuckDB."""

    page_size = 3  # small, so tests exercise NextToken paging

    def __init__(self, databases=("shop",)):
        self.con = duckdb.connect(":memory:")
        self.con.execute("SET TimeZone = 'UTC'")
        for db in databases:
            self.con.execute(f'CREATE SCHEMA "{db}"')
        self.queries: List[str] = []            # every statement received, in Athena SQL
        self.started: List[Dict[str, Any]] = []  # the start_query_execution kwargs
        self.stopped: List[str] = []
        self.polls_before_done = 1               # RUNNING answers before SUCCEEDED
        self.scanned = 1234                      # DataScannedInBytes reported per query
        self.parameters: Dict[str, Dict[str, str]] = {}
        self.partition_keys: Dict[str, List[str]] = {}
        self._executions: Dict[str, Dict[str, Any]] = {}
        self._ids = itertools.count(1)

    def load(self, table: str, df: pd.DataFrame, parameters: Optional[Dict[str, str]] = None,
             partition_keys: Optional[List[str]] = None) -> None:
        """`table` is 'db.name'. `partition_keys` are columns the catalog
        lists separately, as Glue does for a partitioned table."""
        db, name = table.split(".")
        self.con.register("_incoming", df)
        self.con.execute(f'CREATE OR REPLACE TABLE "{db}"."{name}" AS SELECT * FROM _incoming')
        self.con.unregister("_incoming")
        self.parameters[table] = dict(parameters or {})
        self.partition_keys[table] = list(partition_keys or [])

    # --------------------------------------------------------- client surface
    def get_table_metadata(self, CatalogName: str, DatabaseName: str, TableName: str) -> Dict[str, Any]:
        desc = self.con.execute(f'DESCRIBE "{DatabaseName}"."{TableName}"').fetchall()
        parts = self.partition_keys.get(f"{DatabaseName}.{TableName}", [])
        cols = [{"Name": r[0], "Type": glue_type(r[1])} for r in desc]
        return {"TableMetadata": {
            "Name": TableName,
            "Columns": [c for c in cols if c["Name"] not in parts],
            "PartitionKeys": [c for c in cols if c["Name"] in parts],
            "Parameters": self.parameters.get(f"{DatabaseName}.{TableName}", {}),
        }}

    def start_query_execution(self, QueryString: str, **kwargs: Any) -> Dict[str, Any]:
        self.started.append(kwargs)
        self.queries.append(QueryString)
        qid = f"q-{next(self._ids)}"
        try:
            columns, rows = self._execute(QueryString)
            state, reason = "SUCCEEDED", None
        except (duckdb.Error, sqlglot.errors.ParseError) as exc:
            columns, rows, state, reason = [], [], "FAILED", str(exc).splitlines()[0]
        self._executions[qid] = {"columns": columns, "rows": rows, "state": state, "reason": reason,
                                 "polls": self.polls_before_done}
        return {"QueryExecutionId": qid}

    def get_query_execution(self, QueryExecutionId: str) -> Dict[str, Any]:
        ex = self._executions[QueryExecutionId]
        state = ex["state"]
        if QueryExecutionId in self.stopped:
            state = "CANCELLED"
        elif ex["polls"] > 0:
            ex["polls"] -= 1
            state = "RUNNING"
        status: Dict[str, Any] = {"State": state}
        if ex["reason"]:
            status["StateChangeReason"] = ex["reason"]
        return {"QueryExecution": {"QueryExecutionId": QueryExecutionId, "Status": status,
                                   "Statistics": {"DataScannedInBytes": self.scanned,
                                                  "EngineExecutionTimeInMillis": 1500}}}

    def stop_query_execution(self, QueryExecutionId: str) -> Dict[str, Any]:
        self.stopped.append(QueryExecutionId)
        return {}

    def get_query_results(self, QueryExecutionId: str, MaxResults: int = 1000,
                          NextToken: Optional[str] = None) -> Dict[str, Any]:
        ex = self._executions[QueryExecutionId]
        assert ex["state"] == "SUCCEEDED", "results of a query that didn't succeed"
        header = [{"Data": [{"VarCharValue": c["Name"]} for c in ex["columns"]]}]
        all_rows = header + [{"Data": [{} if v is None else {"VarCharValue": v} for v in r]} for r in ex["rows"]]
        start = int(NextToken or 0)
        size = min(MaxResults, self.page_size)
        out: Dict[str, Any] = {"ResultSet": {"Rows": all_rows[start:start + size],
                                             "ResultSetMetadata": {"ColumnInfo": ex["columns"]}}}
        if start + size < len(all_rows):
            out["NextToken"] = str(start + size)
        return out

    # ---------------------------------------------------------------- helpers
    def _execute(self, sql: str):
        tops = {m.group("alias"): (m.group("expr"), int(m.group("n"))) for m in _TOP_RE.finditer(sql)}
        runnable = _TOP_RE.sub("", sql)
        runnable = re.sub(r",(\s*(?:--[^\n]*\n\s*)*)\nFROM ", r"\1\nFROM ", runnable)
        duck = self._to_duckdb(runnable)
        desc = self.con.execute("DESCRIBE " + duck).fetchall()
        columns = [{"Name": r[0], "Type": trino_type(r[1])} for r in desc]
        rows = [list(r) for r in self.con.execute(duck).fetchall()]
        if tops and rows:
            src = _FROM_RE.search(sql).group("src")
            for alias, (expr, n) in tops.items():
                top_sql = (f"SELECT {expr} AS value, COUNT(*) AS count FROM {src} AS _datascope_src "
                           f"WHERE {expr} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {n}")
                counts = {v: c for v, c in self.con.execute(self._to_duckdb(top_sql)).fetchall()}
                columns.append({"Name": alias, "Type": "varchar"})
                rows[0].append(json.dumps(counts) if counts else None)
        return columns, [[_text(v) for v in r] for r in rows]

    def _to_duckdb(self, sql: str) -> str:
        tree = sqlglot.parse_one(sql, read="trino")   # raises on invalid Trino syntax
        for node in list(tree.find_all(exp.Anonymous)):
            if node.name.upper() == "IS_INFINITE":
                node.set("this", "isinf")
        for table in tree.find_all(exp.Table):
            if table.args.get("catalog"):          # AwsDataCatalog.db.t -> db.t
                table.set("catalog", None)
        return tree.sql(dialect="duckdb")
