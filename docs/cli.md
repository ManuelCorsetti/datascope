# 💻 Command line reference

> Every option of the `datascope` command, plus a cookbook of ready-to-copy runs.

[📚 Docs home](README.md) • [🚀 Getting started](getting-started.md) • [🖼️ Report tour](report-tour.md) • [🔎 Checks](checks.md) • [☁️ BigQuery](bigquery.md) • [🟧 Athena (AWS)](athena.md) • [⚙️ Settings](settings.md) • [🐍 Python API](python-api.md)

---

**On this page**

- [📐 Synopsis](#-synopsis)
- [📥 Choosing the source](#-choosing-the-source)
- [📤 Output](#-output)
- [📡 BigQuery options](#-bigquery-options)
- [🟧 Athena options](#-athena-options)
- [🏭 Warehouse options](#-warehouse-options-bigquery-and-athena)
- [🔗 References](#-references)
- [🔧 Settings flags](#-settings-flags)
- [📺 What gets printed, and exit codes](#-what-gets-printed-and-exit-codes)
- [🍳 Cookbook](#-cookbook)

---

## 📐 Synopsis

```text
datascope [INPUT | --bq-table T | --bq-query SQL | --bq-query-file PATH
                 | --athena-table T | --athena-query SQL | --athena-query-file PATH]
          [-o OUTPUT] [--name NAME] [--static] [--open] [--quiet]
          [BigQuery or Athena options] [warehouse options]
          [--reference CHILD=PARENT ...] [settings flags]
```

`python -m datascope` works the same way. `datascope --help` prints the complete, current manual, with every setting's default.

---

## 📥 Choosing the source

Give **exactly one** of:

| Option | Profiles | Engine |
|---|---|---|
| `INPUT` | A `.csv`, `.tsv`, `.json`, `.parquet`/`.pq` or `.xlsx` file ([formats](getting-started.md#-supported-inputs)) | 🐼 pandas |
| `--bq-table PROJECT.DATASET.TABLE` | A BigQuery table | ☁️ BigQuery |
| `--bq-query SQL` | The result of a SQL query | ☁️ BigQuery |
| `--bq-query-file PATH` | The result of the SQL in a file | ☁️ BigQuery |
| `--athena-table DATABASE.TABLE` | An Amazon Athena table | 🟧 Athena |
| `--athena-query SQL` | The result of an Athena SQL query | 🟧 Athena |
| `--athena-query-file PATH` | The result of the Athena SQL in a file | 🟧 Athena |

---

## 📤 Output

| Option | Default | Does |
|---|---|---|
| `-o`, `--output PATH` | `data_profile_report.html` | Where to write the report |
| `--name NAME` | the file or table name | The source name shown at the top of the report |
| `--static` | off | Write the report with **no JavaScript**, as HTML and CSS only ([what changes](report-tour.md#-the-static-report-no-javascript)) |
| `--open` | off | Open the report in your browser when done |
| `--quiet` | off | Don't print progress or the [run summary](settings.md#-the-run-summary) |

---

## 📡 BigQuery options

| Option | Default | Does |
|---|---|---|
| `--bq-project PROJECT` | your default | The project that runs, and pays for, the queries |
| `--bq-location LOC` | — | BigQuery location, e.g. `US` or `EU` |

---

## 🟧 Athena options

| Option | Default | Does |
|---|---|---|
| `--athena-database DB` | — | Default database, for a bare `--athena-table TABLE` and for queries |
| `--athena-catalog NAME` | `AwsDataCatalog` | The data catalog |
| `--athena-workgroup NAME` | `primary` | The workgroup the queries run in |
| `--athena-output-location S3_URI` | the workgroup's | Where Athena writes query results, e.g. `s3://my-athena-results/datascope/` |
| `--aws-region REGION` | your AWS config | e.g. `eu-west-1` |
| `--aws-profile NAME` | your AWS config | A named AWS profile |

[Setup, costs and limits →](athena.md)

---

## 🏭 Warehouse options (BigQuery and Athena)

| Option | Default | Does |
|---|---|---|
| `--columns a,b,c` | all columns | Profile only these columns |
| `--max-bytes-billed N` | — | BigQuery: fail any query that would bill more than N bytes. Athena: [stop a query](athena.md#-put-a-ceiling-on-it) once it has scanned more than N bytes |
| `--estimate` | — | Print the cost [per section](bigquery.md#-estimate-before-you-run) and exit. BigQuery: free dry runs. Athena: an [upper bound](athena.md#-estimate-before-you-run) from the table's size in S3. Runs no profiling query |
| `--print-sql` | — | Print the SQL that would run, and exit |
| `--sample` | off | Profile a random sample of the table and project the full run ([BigQuery](bigquery.md#-profile-a-sample-first), [Athena](athena.md#-profile-a-sample-first)) |
| `--sample-percent X` | `1` | Share of the table to sample (implies `--sample`) |
| `--sample-max-rows N` | `1000000` | Cap on sampled rows (implies `--sample`) |

> [!NOTE]
> `--estimate` and `--print-sql` only apply to BigQuery and Athena sources, and `--sample` needs `--bq-table` or `--athena-table`. Used otherwise, they stop with an error that says so.

---

## 🔗 References

`--reference CHILD=PARENT` declares a [referential-integrity check](checks.md#-referential-integrity): every non-empty value of column `CHILD` must exist in `PARENT`. Repeat it for several checks.

| `PARENT` form | Meaning | Example |
|---|---|---|
| `COLUMN` | A column of the same table | `--reference manager_id=employee_id` |
| `PATH:COLUMN` | A column of another file (pandas) | `--reference customer_id=data/customers.csv:id` |
| `PROJECT.DATASET.TABLE.COLUMN` | A column of another BigQuery table | `--reference customer_id=proj.sales.customers.id` |
| `DATABASE.TABLE.COLUMN` | A column of another Athena table | `--reference customer_id=sales.customers.id` |

---

## 🔧 Settings flags

Every [setting](settings.md) is also a flag, grouped in `--help` by check:

| Group | Flags |
|---|---|
| 📐 Column statistics and sampling | `--top-n-values`, `--histogram-bins`, `--sample-size`, `--random-state`, `--sensitive-min-match-pct` |
| 🚨 Alert thresholds | `--missing-warning-pct`, `--missing-high-pct`, `--outlier-alert-pct`, `--sensitive-alert-min-confidence` |
| 📈 Correlations | `--correlations` / `--no-correlations`, `--max-correlation-cols`, `--high-correlation-threshold` |
| 🔑 Keys and duplicates | `--max-pk-candidate-pool`, `--max-pk-combo-size`, `--max-duplicate-column-check` |
| 🧩 Column relationship dependencies | `--column-dependencies` / `--no-column-dependencies`, `--dependency-min-purity`, `--dependency-min-support-rows`, `--max-dependency-candidates` |
| 🔗 Referential integrity | `--suggested-references {auto,check,list,off}`, `--max-reference-suggestions`, `--ri-parent-min-unique-pct`, `--ri-suggest-min-match-pct`, `--ri-suggest-min-rows`, `--ri-suggest-min-distinct`, `--ri-sample-orphans`, `--ri-high-orphan-pct` |
| ☁️ BigQuery and Athena query shape | `--distinct-counts {keys,exact,approx}`, `--max-columns-per-query` |

👉 Defaults and descriptions: **[the full settings table](settings.md#-all-settings)**.

---

## 📺 What gets printed, and exit codes

| Stream | What |
|---|---|
| **stderr** | Progress while running (BigQuery: each query with its job ID, time, bytes, slot time and shuffle; Athena: query ID, time, bytes scanned and engine time), and warnings such as skipped columns |
| **stdout** | `Report written to …`, BigQuery or Athena usage, the [run summary](settings.md#-the-run-summary), and the reproduce / extend commands |

Because progress goes to stderr, `datascope ... > summary.txt` captures just the summary.

| Exit code | Meaning |
|---|---|
| `0` | Success |
| `2` | Usage error, e.g. no source, two sources, an invalid setting value, or a bad `--reference` |
| `130` | Interrupted with Ctrl+C (any running BigQuery job or Athena query is stopped first) |
| other | An unexpected error, such as a BigQuery or AWS permission error; the message says what went wrong |

---

## 🍳 Cookbook

<details open>
<summary><b>🐼 Profile a file and open the report</b></summary>

```bash
datascope sales.csv -o sales.html --open
```
</details>

<details>
<summary><b>🔍 Check every value for personal data, not just a sample</b></summary>

```bash
datascope customers.csv --sample-size 1000000
```
</details>

<details>
<summary><b>🔐 Only alert on the clearest personal-data cases</b></summary>

```bash
datascope customers.csv --sensitive-alert-min-confidence 0.7
```
Flagged columns are still masked; only the alerts change.
</details>

<details>
<summary><b>🔗 Check orders against a customers file</b></summary>

```bash
datascope orders.csv --reference customer_id=customers.csv:id --reference parent_order_id=order_id
```
</details>

<details>
<summary><b>🧹 Messy data: let slightly-duplicated keys still count as keys</b></summary>

```bash
datascope orders.csv --ri-parent-min-unique-pct 90 --ri-suggest-min-match-pct 80
```
</details>

<details>
<summary><b>🧪 Stricter missing-value alerts</b></summary>

```bash
datascope data.csv --missing-warning-pct 5 --missing-high-pct 20
```
</details>

<details>
<summary><b>⚡ Quick run on a wide table</b></summary>

```bash
datascope wide.csv --no-correlations --no-column-dependencies
```
</details>

<details>
<summary><b>☁️ Estimate, then profile a BigQuery table safely</b></summary>

```bash
datascope --bq-table proj.sales.orders --bq-project my-billing-project --estimate
datascope --bq-table proj.sales.orders --bq-project my-billing-project --max-bytes-billed 10000000000 -o orders.html
```
</details>

<details>
<summary><b>🟧 Estimate, then profile an Athena table with a byte cap</b></summary>

```bash
datascope --athena-table sales.orders --estimate
datascope --athena-table sales.orders --athena-output-location s3://my-athena-results/datascope/ \
  --max-bytes-billed 10000000000 --reference customer_id=sales.customers.id -o orders.html
```
</details>

<details>
<summary><b>🧪 Try a 1% sample of a big BigQuery table first</b></summary>

```bash
datascope --bq-table proj.sales.orders --sample
```
</details>

<details>
<summary><b>🎰 Lowest slot usage on BigQuery</b></summary>

```bash
datascope --bq-table proj.sales.orders --distinct-counts approx --no-correlations
```
Primary-key detection is off with approximate distinct counts.
</details>

<details>
<summary><b>📜 See the SQL without running anything</b></summary>

```bash
datascope --bq-table proj.sales.orders --print-sql
```
</details>
