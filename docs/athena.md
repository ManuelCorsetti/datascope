# 🟧 Amazon Athena (AWS)

> Profile a table or a query **inside Amazon Athena**: datascope writes the SQL, Athena runs it over your data in S3, and only aggregates come back. No rows are downloaded. It is the AWS counterpart of the [BigQuery engine](bigquery.md), and produces the same report.

[📚 Docs home](README.md) • [🚀 Getting started](getting-started.md) • [🖼️ Report tour](report-tour.md) • [🔎 Checks](checks.md) • [☁️ BigQuery](bigquery.md) • [⚙️ Settings](settings.md) • [💻 CLI](cli.md) • [🐍 Python API](python-api.md)

---

**On this page**

| Get going | Control cost | Reference |
|---|---|---|
| [🔧 Setup](#-setup) | [💰 What it costs](#-what-it-costs) | [🧠 What runs in Athena](#-what-runs-in-athena) |
| [🏁 Profile a table or query](#-profile-a-table-or-a-query) | [🧪 Profile a sample first](#-profile-a-sample-first) | [🔗 Referential integrity](#-referential-integrity-on-athena) |
| | [🔢 Distinct counts](#-distinct-counts) | [📟 Progress and stopping](#-progress-query-ids-and-stopping) |
| | | [🚧 Things to know](#-things-to-know) |

---

## 🔧 Setup

**1. Install the extra**

```bash
pip install -e ".[athena]"       # adds boto3
```

**2. Credentials.** datascope uses your default AWS credentials, the same ones the AWS CLI uses (`aws configure`, `aws sso login`, environment variables or an instance role). Pick a named profile with `--aws-profile` and a region with `--aws-region`.

**3. Somewhere for results.** Athena writes every query's result to S3. Give a location with `--athena-output-location s3://my-athena-results/datascope/`, or use a workgroup that already sets one (`--athena-workgroup`). datascope's results are tiny: one row per query.

**4. Permissions.** You need to run queries in the workgroup (`athena:StartQueryExecution`, `GetQueryExecution`, `GetQueryResults`, `StopQueryExecution`, `GetTableMetadata`), read the table in the Glue Data Catalog (`glue:GetTable`, `GetDatabase`, `GetPartitions`), read its files in S3, and write to the results location. `--estimate` also lists the table's S3 location (`s3:ListBucket`).

**5. Engine version.** Athena engine version 3 (the default for new workgroups). datascope uses its Trino functions, such as `approx_most_frequent`.

---

## 🏁 Profile a table or a query

<table>
<tr><th>💻 Command line</th><th>🐍 Python</th></tr>
<tr>
<td>

```bash
# a whole table
datascope --athena-table sales.orders \
  --athena-output-location s3://my-results/ \
  -o orders.html

# only some columns
datascope --athena-table sales.orders \
  --columns order_id,amount,status

# the result of a query
datascope --athena-query-file recent.sql \
  --athena-database sales -o recent.html
```

</td>
<td>

```python
from datascope import profile_athena

# a whole table
profile_athena("sales.orders", output_html="orders.html",
               output_location="s3://my-results/")

# only some columns
profile_athena("sales.orders",
               columns=["order_id", "amount", "status"])

# the result of a query
profile_athena(query="""
  SELECT o.*, c.country
  FROM sales.orders o
  JOIN sales.customers c USING (customer_id)
  WHERE o.created_at >= DATE '2026-01-01'
""", database="sales", output_html="recent.html")
```

</td>
</tr>
</table>

Tables are named `database.table`, `catalog.database.table` (for a catalog other than `AwsDataCatalog`), or just `table` with `--athena-database`. **Partition columns are profiled too**, like any other column.

The result is the same report and the same [profile dict](python-api.md#-the-profile-dict) as the other engines, with `result["meta"]["engine"] == "athena"`. The SQL that ran is in `result["meta"]["sql"]`.

---

## 💰 What it costs

Athena bills **per byte scanned**: the list price is **$5 per TB**, and every query is billed for **at least 10 MB**. Workgroups on provisioned capacity pay for DPU-hours instead. In practice:

- **CSV and JSON** tables: each profiling query reads the whole table.
- **Parquet and ORC** tables: Athena reads only the columns a query uses, so profiling a few columns of a wide table is much cheaper. Compressed, columnar data is the cheapest to profile.
- **Partitioned** tables: every partition is read. To profile part of the table, use a query with a `WHERE` on the partition column.

### 🧾 Estimate before you run

Athena has **no dry run**, so it can't price a query before it runs. `--estimate` gives an **upper bound** instead: it lists the files under each table's S3 location and adds up their size. No query runs.

```bash
datascope --athena-table sales.orders --reference customer_id=sales.customers.id --estimate
```

```text
This profile will scan at most 1.21 GB when run (at most $0.0059 at $5/TB scanned). Nothing was run.

  profiling                                                       1.16 GB  $0.0057  Upper bound: Parquet/ORC are columnar, so Athena reads only the profiled columns.
  correlations                                                        0 B  $0.0000  corr() terms ride in the first profiling query, which reads the numeric columns anyway.
  reference customer_id -> sales.customers.id (declared)        48.20 MB  $0.0002  Upper bound: the full size of the table(s) it reads.
  exact distinct counts                                               0 B  $0.0000  Not priced: runs after profiling, re-reading only the columns that could be keys (no NULLs, nearly all unique), usually few or none.
  suggested references                                                0 B  $0.0000  Listed after profiling with their size, not run (--suggested-references check runs them).

An upper bound from the size of each table's files in S3: Athena has no dry run. Dollar figures assume per-query pricing (billed per byte scanned, at least 10 MB a query). ...
```

<sub>Illustrative figures.</sub>

| Table format | How close the estimate is |
|---|---|
| CSV, JSON (uncompressed or gzip) | ✅ Close: queries read whole files |
| Parquet, ORC | ⚠️ An overestimate: only the profiled columns are read |
| A query (`--athena-query`) | ❓ Unknown: a query can't be sized before it runs |
| Partitions stored outside the table's location | ⚠️ Too low: only the table's own location is listed |

### 🛡️ Put a ceiling on it

`--max-bytes-billed 10000000000` (Python: `max_bytes_scanned=`) **stops** a query once it has scanned more than 10 GB. datascope checks while it waits for the query, so a fast query can overshoot a little before it is stopped. For a hard limit, set the workgroup's **per-query data usage control**, which Athena enforces itself.

### 📏 See what a run actually used

Every run reports, per section and in total, the **bytes scanned** and the **engine time**, as Athena's query statistics give them:

```text
Athena usage:
  profiling   2 queries: 150.21 MB scanned, 9.8s engine time
  references  1 query: 3.10 MB scanned, 1.2s engine time
```

<sub>Illustrative figures.</sub> The same numbers are in `result["meta"]["usage_by_section"]` (`bytes_processed` is the bytes scanned, `engine_ms` the engine time).

---

## 🧪 Profile a sample first

`--sample` profiles a random **1%** of the table, capped at **1,000,000 rows**:

```bash
datascope --athena-table sales.orders --sample
datascope --athena-table sales.orders --sample-percent 5 --sample-max-rows 200000
```

It runs `SELECT * FROM <table> TABLESAMPLE SYSTEM (1) LIMIT 1000000`. `SYSTEM` sampling keeps or skips whole **splits** (files, or parts of large ones), so Athena skips reading the splits it leaves out. After the run, datascope projects the full run: an upper bound on the **bytes** (the table's size in S3) and the **engine time** (this run's × table rows ÷ sample rows, when the catalog records a row count, as Glue crawlers do).

> [!WARNING]
> - **Every figure in a sample report describes the sample.** Keys and references found in a sample may not hold for the whole table.
> - **Each query re-samples**, so the profiling, key and reference steps can see slightly different rows.
> - **Small tables** have few splits, so a sample can come back whole or empty. datascope says so; raise `--sample-percent` if it's empty.

---

## 🔢 Distinct counts

`--distinct-counts` works as on [BigQuery](bigquery.md#-distinct-counts-and-slot-time). By default (`keys`), every column is counted with `approx_distinct(x, 0.01)` (HyperLogLog, about 1% standard error; Athena's default of 2.3% is too loose to pick out keys), then the columns that could be keys are counted exactly in one small second query. Exact `COUNT(DISTINCT …)` on every column (`exact`) is the slowest; `approx` is the fastest and turns primary-key detection off.

---

## 🔗 Referential integrity on Athena

Each check is **one anti-join query** that reads only the two key columns and returns at most `--ri-sample-orphans 5` rows:

```bash
datascope --athena-table sales.orders \
  --reference customer_id=sales.customers.id \
  --reference parent_order_id=order_id
```

- **Declared** checks (`--reference`) always run. The parent is a column of the same table, or `database.table.column` (`catalog.database.table.column` also works).
- **Suggested** checks are **listed, not run**, by default, each with an upper bound of what it would scan. `--suggested-references check` runs them.

---

## 🧠 What runs in Athena

```mermaid
sequenceDiagram
    autonumber
    participant D as datascope
    participant A as Athena
    D->>A: Read the schema (Glue catalog metadata, or a LIMIT 0 run for a query)
    D->>A: Profiling query: every statistic + corr() in one scan
    A-->>D: One row of aggregates
    D->>A: Exact distinct counts, possible keys only (if any)
    A-->>D: One row
    loop each declared reference
        D->>A: Anti-join on the two key columns
        A-->>D: At most 5 rows (orphan examples + totals)
    end
    D->>D: Build the report and the run summary
```

| Statistic | Athena (Trino) function |
|---|---|
| Nulls, zeros, negatives, blanks, true/false, future dates | `COUNT_IF(…)` |
| Distinct values | `approx_distinct(x, 0.01)`, then `COUNT(DISTINCT x)` for possible keys |
| Top values | `approx_most_frequent(10, CAST(x AS VARCHAR), 10000)` |
| Quartiles | `approx_percentile(x, ARRAY[0, 0.25, 0.5, 0.75, 1])` |
| Mean, std, sum, min, max | `AVG`, `stddev_samp`, `SUM`, `MIN`, `MAX` (NaN and ±∞ excluded) |
| Weekday split | `day_of_week(x)` |
| Correlations | `corr(x, y)` |

Arrays, maps and JSON come back from Athena as text, so datascope wraps them in `json_format(CAST(… AS JSON))` to read them back exactly. `--print-sql` prints all of it without running anything (for a query source, it runs only the `LIMIT 0` that reads its columns).

---

## 📟 Progress, query IDs and stopping

```text
Reading the schema of sales.orders ...
Profiling 24 columns in 1 query.
Profiling query 1/1: running (query 3f1d2c9e-...) ...
Profiling query 1/1: done in 11.4s, 150.21 MB scanned, 9.8s engine time
```

<sub>Illustrative figures.</sub>

- 🔎 The **query ID** finds the query in the Athena console's *Recent queries*.
- 🛑 **Ctrl+C stops the running Athena query** before exiting. Otherwise Athena would keep running, and billing, it.

---

## 🚧 Things to know

- **Same coverage as BigQuery**: histograms, outliers, skewness and kurtosis, duplicate rows, identical columns, missing-value correlation, composite keys and column relationship dependencies are not available. [Full comparison](checks.md#-what-each-engine-supports).
- **Approximate figures**: quartiles, top-value counts and (outside possible keys) distinct counts are approximate on large tables.
- **Personal data** is detected from column **names only**.
- **Unrecognised column types** (for example `uuid` or `ipaddress`) are skipped with a warning, not guessed at. `array`, `map`, `struct`/`row` and `json` columns only get null and distinct counts.
- **Query sources run more than once**: once to read their columns (`LIMIT 0`), once per profiling batch, exact-count query and reference check.
- **Times** are compared in UTC, Athena's session time zone: a `timestamp` column is "in the future" when it's later than `localtimestamp`.
