import datetime as dt
import json

import numpy as np
import pandas as pd
import pytest

from datascope import AthenaProfiler, DataProfiler, Settings, estimate_athena_cost, profile_athena
from datascope.athena import (MIN_BYTES_BILLED, AthenaQueryError, base_type, build_profile_sql, build_reference_sql,
                              correlation_expressions, quote_identifier, sample_query, table_from_clause)
from datascope.cli import main
from datascope.warehouse import UnsupportedColumnWarning

from duckdb_athena import DuckDBAthenaClient, FakeS3


# --------------------------------------------------------------- SQL text
class TestSqlGeneration:
    def test_single_scan_in_trino_sql(self):
        sql = build_profile_sql('"shop"."t"', [("id", "bigint", "NULLABLE"), ("name", "string", "NULLABLE")])
        assert sql.startswith("SELECT\n  COUNT(*) AS n_rows,")
        assert sql.endswith('FROM "shop"."t" AS _datascope_src')
        assert sql.count("FROM ") == 1 and ",\nFROM" not in sql
        assert 'COUNT_IF("id" IS NULL) AS c0__missing' in sql
        assert 'COUNT(DISTINCT "id") AS c0__distinct' in sql
        assert ('json_format(CAST(approx_percentile(CAST("id" AS DOUBLE), ARRAY[0, 0.25, 0.5, 0.75, 1]) AS JSON)) '
                'AS c0__quartiles') in sql
        assert 'AVG(CAST(length("name") AS DOUBLE)) AS c1__mean_length' in sql
        assert 'approx_most_frequent(10, CAST("name" AS VARCHAR), 10000)' in sql
        # no BigQuery-isms
        assert "`" not in sql and "COUNTIF(" not in sql and "APPROX_" not in sql

    def test_approx_distinct_is_tightened_to_one_percent(self):
        sql = build_profile_sql('"shop"."t"', [("id", "bigint", "NULLABLE")], exact_distinct=False)
        assert 'approx_distinct("id", 0.01) AS c0__distinct' in sql and "COUNT(DISTINCT" not in sql

    def test_float_columns_guard_against_nan_and_inf(self):
        sql = build_profile_sql('"shop"."t"', [("x", "double", "NULLABLE")])
        assert 'COUNT_IF(is_infinite("x")) AS c0__infinite' in sql
        assert 'AVG(CAST(IF(is_nan("x") OR is_infinite("x"), NULL, "x") AS DOUBLE)) AS c0__mean' in sql

    def test_complex_types_are_compared_as_json_and_skip_top_values(self):
        sql = build_profile_sql('"shop"."t"', [("tags", "array<string>", "NULLABLE"),
                                               ("attrs", "map<string,int>", "NULLABLE")])
        assert 'COUNT(DISTINCT json_format(CAST("tags" AS JSON)))' in sql
        assert 'COUNT(DISTINCT json_format(CAST("attrs" AS JSON)))' in sql
        assert "approx_most_frequent" not in sql

    def test_dates_use_iso_weekdays_and_the_right_now(self):
        sql = build_profile_sql('"shop"."t"', [("d", "date", "NULLABLE"), ("ts", "timestamp", "NULLABLE"),
                                               ("tz", "timestamp(3) with time zone", "NULLABLE")])
        assert 'COUNT_IF(day_of_week("d") = 7) AS c0__dow7' in sql
        assert 'COUNT_IF("d" > current_date)' in sql
        assert 'COUNT_IF("ts" > localtimestamp)' in sql
        assert 'COUNT_IF("tz" > current_timestamp)' in sql
        assert "date_diff('day', CAST(MIN(\"d\") AS DATE), CAST(MAX(\"d\") AS DATE))" in sql

    def test_correlations_cover_each_pair_once(self):
        exprs = correlation_expressions([(0, "a", "int"), (2, "b", "double"), (5, "c", "decimal(10,2)")])
        assert [alias for alias, _ in exprs] == ["corr__0__2", "corr__0__5", "corr__2__5"]
        assert exprs[0][1] == ('corr(CAST("a" AS DOUBLE), '
                               'CAST(IF(is_nan("b") OR is_infinite("b"), NULL, "b") AS DOUBLE))')

    def test_reference_sql_is_one_anti_join(self):
        sql = build_reference_sql('"shop"."orders"', "customer_id", '"shop"."customers"', "id", as_text=True)
        assert ('FROM (SELECT CAST("customer_id" AS VARCHAR) AS v FROM "shop"."orders" AS _datascope_src '
                'WHERE "customer_id" IS NOT NULL) AS child') in sql
        assert "WHERE parent.v IS NULL" in sql and sql.endswith("LIMIT 5")

    def test_identifiers_and_table_references(self):
        assert quote_identifier('we"ird') == '"we""ird"'
        assert table_from_clause("shop.orders") == '"shop"."orders"'
        assert table_from_clause("AwsDataCatalog.shop.orders") == '"AwsDataCatalog"."shop"."orders"'
        assert table_from_clause('"shop"."orders"') == '"shop"."orders"'
        assert table_from_clause("orders", database="shop") == '"shop"."orders"'
        for bad in ("orders", "a.b.c.d", "shop.orders; DROP TABLE x", 'shop."x"" OR 1=1"'):
            with pytest.raises(ValueError, match="Not a valid Athena table reference"):
                table_from_clause(bad)

    def test_sample_query(self):
        assert sample_query("shop.orders", 5, 1000) == 'SELECT * FROM "shop"."orders" TABLESAMPLE SYSTEM (5) LIMIT 1000'
        with pytest.raises(ValueError, match="sample percent"):
            sample_query("shop.orders", 0)

    @pytest.mark.parametrize("given,base", [
        ("decimal(10,2)", "decimal"), ("varchar(255)", "varchar"), ("array<struct<a:int>>", "array"),
        ("timestamp(3) with time zone", "timestamp with time zone"), ("BIGINT", "bigint"), ("char(3)", "char"),
    ])
    def test_base_type(self, given, base):
        assert base_type(given) == base

    def test_unknown_type_raises_instead_of_guessing(self):
        with pytest.raises(ValueError, match=r"Unsupported Athena type 'uuid' for column 'u'"):
            build_profile_sql('"shop"."t"', [("u", "uuid", "NULLABLE")])


# ------------------------------------------------------ executed end to end
def _customers(n: int = 400) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    return pd.DataFrame({
        "customer_id": np.arange(1, n + 1),
        "email": [f"user{i}@example.com" for i in range(n)],
        "amount": rng.normal(100, 20, n).round(2),
        "qty": rng.integers(0, 5, n),
        "country": rng.choice(["US", "DE", "FR", None], n),
        "signup": pd.to_datetime("2024-01-01") + pd.to_timedelta(rng.integers(0, 365, n), unit="D"),
        "active": rng.choice([True, False], n),
        "ratio": np.where(np.arange(n) % 40 == 0, np.nan, rng.random(n)),
    })


@pytest.fixture
def athena():
    client = DuckDBAthenaClient(databases=("shop", "ref"))
    client.load("shop.customers", _customers(), parameters={"location": "s3://lake/customers/",
                                                            "inputformat": "org.apache.hadoop.mapred.TextInputFormat",
                                                            "recordCount": "400"})
    orders = pd.DataFrame({
        "order_id": np.arange(1, 61),
        "customer_id": pd.array([1, 2, 3, 999, 999, 998, None] + list(range(4, 57)), dtype="Int64"),
        "parent_order_id": pd.array([None, 1, 2, 77] + list(range(1, 57)), dtype="Int64"),
        "status": ["paid"] * 60,
    })
    client.load("shop.orders", orders, parameters={"location": "s3://lake/orders",
                                                   "inputformat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"})
    client.load("ref.customers", pd.DataFrame({"id": np.arange(1, 501)}), parameters={"location": "s3://lake/ref/"})
    return client


@pytest.fixture
def s3():
    return FakeS3({"s3://lake/customers/part-0.csv": 300 * 1024 ** 2, "s3://lake/customers/part-1.csv": 200 * 1024 ** 2,
                   "s3://lake/customers/part-2.csv": 100 * 1024 ** 2,
                   "s3://lake/orders/a.parquet": 4 * 1024 ** 2, "s3://lake/orders_old/x.parquet": 999,
                   "s3://lake/ref/r.csv": 1024 ** 2})


def _profiler(client, **kwargs) -> AthenaProfiler:
    profiler = AthenaProfiler(client=client, **kwargs)
    profiler.poll_interval = 0
    return profiler


class TestExecutedAgainstRealData:
    def test_table_profile_agrees_with_pandas_engine(self, athena, tmp_path):
        out = tmp_path / "athena.html"
        result = _profiler(athena).profile(table="shop.customers")
        _profiler(athena).to_html(result, str(out))
        expected = {c["name"]: c for c in DataProfiler().profile(_customers())["columns"]}
        assert result["meta"]["engine"] == "athena" and result["meta"]["n_rows"] == 400
        for col in result["columns"]:
            want = expected[col["name"]]
            assert col["missing"] == want["missing"], col["name"]
            # DuckDB's HyperLogLog (standing in for Athena's) is coarser than approx_distinct(x, 0.01)
            assert abs(col["unique"] - want["unique"]) <= max(2, 0.06 * want["unique"]), col["name"]
        amount = next(c for c in result["columns"] if c["name"] == "amount")
        assert amount["numeric_stats"]["mean"] == pytest.approx(expected["amount"]["numeric_stats"]["mean"], rel=1e-6)
        assert amount["numeric_stats"]["std"] == pytest.approx(expected["amount"]["numeric_stats"]["std"], rel=1e-6)
        ratio = next(c for c in result["columns"] if c["name"] == "ratio")
        assert ratio["missing"] == 10 and ratio["numeric_stats"]["median"] is not None
        signup = next(c for c in result["columns"] if c["name"] == "signup")
        want_days = expected["signup"]["datetime_stats"]["weekday_distribution"]
        assert signup["datetime_stats"]["weekday_distribution"] == {d: n for d, n in want_days.items() if n}
        assert signup["datetime_stats"]["range_days"] == expected["signup"]["datetime_stats"]["range_days"]
        active = next(c for c in result["columns"] if c["name"] == "active")
        assert active["boolean_stats"] == expected["active"]["boolean_stats"]
        country = next(c for c in result["columns"] if c["name"] == "country")
        assert [t["value"] for t in country["top_values"]] == [t["value"] for t in expected["country"]["top_values"]
                                                                 if t["value"] not in (None, "None", "nan")][:3]
        # keys are proven by the exact recount, like on BigQuery
        assert {"columns": ["customer_id"], "type": "single"} in result["pk_candidates"]
        qty = next(c for c in result["columns"] if c["name"] == "qty")
        assert "Distinct count is approximate (approx_distinct)." in qty["semantic_notes"]
        assert "amount" in result["meta"]["exact_distinct_columns"]  # 97% unique: recounted as a possible key
        # personal data is flagged by name and masked; nothing row-level from it is in the report
        email = next(c for c in result["columns"] if c["name"] == "email")
        assert email["sensitive"]["is_sensitive"]
        html = out.read_text(encoding="utf-8")
        assert "user1@example.com" not in html and "On Athena only column names are checked" not in html  # rendered by JS
        assert '"engine": "athena"' in html or '"engine":"athena"' in html

    def test_static_report_names_the_engine(self, athena, tmp_path, monkeypatch):
        monkeypatch.setattr(AthenaProfiler, "poll_interval", 0)
        out = tmp_path / "static.html"
        result = profile_athena("shop.customers", client=athena, output_html=str(out), static=True)
        assert result["meta"]["engine"] == "athena"
        html = out.read_text(encoding="utf-8")
        assert "On Athena only column names are checked" in html and "Storage" in html
        assert "user1@example.com" not in html

    def test_correlations_agree_with_pandas_engine(self, athena):
        result = _profiler(athena).profile(table="shop.customers")
        want = DataProfiler().profile(_customers())["correlations"]
        got = result["correlations"]
        assert got["columns"] == want["columns"]
        np.testing.assert_allclose(np.array(got["matrix"]), np.array(want["matrix"]), atol=1e-3)

    def test_partition_keys_are_profiled_too(self, athena):
        athena.load("shop.events", pd.DataFrame({"n": [1, 2, 3], "dt": ["2024-01-01", "2024-01-01", "2024-01-02"]}),
                    partition_keys=["dt"])
        result = _profiler(athena).profile(table="shop.events")
        assert [c["name"] for c in result["columns"]] == ["n", "dt"]

    def test_query_source_reads_columns_with_a_limit_0_run(self, athena):
        query = "SELECT country, COUNT(*) AS n, AVG(amount) AS avg_amount FROM shop.customers GROUP BY country;"
        result = _profiler(athena).profile(query=query, source_name="rollup")
        assert "LIMIT 0" in athena.queries[0]
        assert [c["name"] for c in result["columns"]] == ["country", "n", "avg_amount"]
        assert result["meta"]["n_rows"] == 4 and result["meta"]["source_name"] == "rollup"
        assert result["meta"]["command"]["argv"][:3] == ["datascope", "--athena-query", query]

    def test_queries_run_in_the_configured_workgroup_and_location(self, athena):
        _profiler(athena, workgroup="analytics", output_location="s3://results/", database="shop",
                  catalog="AwsDataCatalog").profile(table="customers", columns=["qty"])
        assert athena.started[0] == {"WorkGroup": "analytics",
                                     "QueryExecutionContext": {"Catalog": "AwsDataCatalog", "Database": "shop"},
                                     "ResultConfiguration": {"OutputLocation": "s3://results/"}}

    def test_default_workgroup_and_no_location(self, athena):
        _profiler(athena).profile(table="shop.customers", columns=["qty"])
        assert athena.started[0] == {"WorkGroup": "primary"}

    def test_referential_integrity_agrees_with_pandas_engine(self, athena):
        result = _profiler(athena, suggested_references="check").profile(
            table="shop.orders", references={"customer_id": "ref.customers.id"})
        by_child = {r["column"]: r for r in result["referential_integrity"]}
        declared = by_child["customer_id"]
        assert declared["references"] == "ref.customers.id" and declared["source"] == "declared"
        assert declared["orphans"] == 3 and declared["orphan_values"] == 2
        assert [s["value"] for s in declared["sample_orphans"]][:1] == ["999"]
        suggested = by_child.get("parent_order_id")
        assert suggested is not None and suggested["orphans"] == 1
        assert result["meta"]["usage_by_section"]["references"]["queries"] == 2

    def test_paged_results_skip_the_header_row(self, athena):
        athena.load("shop.kids", pd.DataFrame({"k": pd.array(list(range(10)) + [None], dtype="Int64")}))
        athena.load("shop.parents", pd.DataFrame({"id": [0]}))
        result = _profiler(athena, ri_sample_orphans=8).profile(table="shop.kids", references={"k": "shop.parents.id"})
        ri = result["referential_integrity"][0]
        # 9 orphan rows, all 8 examples back although results come 3 rows a page
        assert ri["orphans"] == 9 and len(ri["sample_orphans"]) == 8
        assert all(s["value"] != "value" for s in ri["sample_orphans"])

    def test_suggested_references_are_listed_with_their_size(self, athena, s3):
        result = _profiler(athena, s3_client=s3).profile(table="shop.orders")
        listed = [s for s in result["reference_suggestions"] if s["status"] == "listed"]
        assert listed and listed[0]["estimated_bytes"] == 4 * 1024 ** 2
        assert result["referential_integrity"] == []
        check = next(c for c in result["meta"]["checks"] if c["id"] == "ri_suggested")
        assert check["status"] == "listed" and check["flags"] == ["--suggested-references", "check"]

    def test_empty_table(self, athena, tmp_path):
        athena.load("shop.empty", pd.DataFrame({"a": pd.Series([], dtype="int64"), "b": pd.Series([], dtype=str)}))
        result = _profiler(athena).profile(table="shop.empty")
        assert result["meta"]["n_rows"] == 0 and all(c["missing"] == 0 for c in result["columns"])
        _profiler(athena).to_html(result, str(tmp_path / "empty.html"))

    def test_distinct_count_modes(self, athena):
        exact = _profiler(athena, distinct_counts="exact").profile(table="shop.customers")
        assert "approx_distinct" not in exact["meta"]["sql"][0]
        assert len(exact["meta"]["exact_distinct_columns"]) == 8
        approx = _profiler(athena, distinct_counts="approx").profile(table="shop.customers")
        assert approx["pk_candidates"] == [] and len(approx["meta"]["sql"]) == 1

    def test_unsupported_column_is_skipped_and_the_rest_profiled(self, athena):
        athena.con.execute("CREATE TABLE shop.odd AS SELECT 1 AS n, uuid() AS u")
        with pytest.warns(UnsupportedColumnWarning, match="unsupported Athena type uuid"):
            result = _profiler(athena).profile(table="shop.odd")
        assert [c["name"] for c in result["columns"]] == ["n"]
        assert result["meta"]["skipped_columns"][0]["reason"] == "unsupported Athena type uuid"

    def test_wide_tables_are_split_into_batches(self, athena):
        result = _profiler(athena, max_columns_per_query=3).profile(table="shop.customers")
        # three batches, then the exact recount of the possible keys
        assert result["meta"]["usage_by_section"]["profiling"]["queries"] == 4
        assert sum("corr(" in q for q in result["meta"]["sql"]) == 1
        assert [c["name"] for c in result["columns"]] == list(_customers().columns)


class TestRunLifecycle:
    def test_progress_reports_query_id_time_and_bytes_scanned(self, athena):
        messages = []
        _profiler(athena, progress=messages.append).profile(table="shop.customers", columns=["qty"])
        assert "Profiling query 1/1: running (query q-1) ..." in messages
        done = next(m for m in messages if m.startswith("Profiling query 1/1: done"))
        assert "1.21 KB scanned, 1.5s engine time" in done

    def test_failed_query_raises_with_athena_reason(self, athena):
        athena.load("shop.bad", pd.DataFrame({"a": [1]}))
        profiler = _profiler(athena)
        profiler._resolve_source = lambda table, query: ('"shop"."missing"', [("a", "bigint", "NULLABLE")], None, "x")
        with pytest.raises(AthenaQueryError, match=r"Profiling query 1/1: Athena query q-1 failed: .*missing"):
            profiler.profile(table="shop.bad")

    def test_interrupt_stops_the_running_query(self, athena, monkeypatch):
        athena.polls_before_done = 100
        calls = {"n": 0}

        def interrupt(_):
            calls["n"] += 1
            raise KeyboardInterrupt

        monkeypatch.setattr("datascope.athena.time.sleep", interrupt)
        profiler = AthenaProfiler(client=athena)
        with pytest.raises(KeyboardInterrupt):
            profiler.profile(table="shop.customers")
        assert athena.stopped == ["q-1"] and calls["n"] == 1

    def test_byte_cap_stops_the_query(self, athena):
        athena.polls_before_done, athena.scanned = 5, 50 * 1024 ** 2
        with pytest.raises(AthenaQueryError, match="over the 10.00 MB cap"):
            _profiler(athena, max_bytes_scanned=10 * 1024 ** 2).profile(table="shop.customers")
        assert athena.stopped == ["q-1"]


class TestEstimate:
    def test_estimate_sizes_the_table_in_s3_and_runs_nothing(self, athena, s3):
        est = _profiler(athena, s3_client=s3, max_columns_per_query=4).estimate(table="shop.customers")
        assert athena.queries == []
        assert est["queries"] == 2 and est["bytes_processed"] == 2 * 600 * 1024 ** 2
        profiling = est["sections"][0]
        assert profiling["section"] == "profiling" and profiling["note"] == ""
        # 1.17 GB at $5/TB
        assert est["estimated_cost_usd"] == pytest.approx(1200 / 1024 ** 2 * 5, abs=1e-4)
        assert est["price_per_tb_usd"] == 5.0
        # the listing paged through all three objects under the prefix, and was cached
        assert {c["Prefix"] for c in s3.calls} == {"customers/"} and len(s3.calls) == 2

    def test_columnar_tables_are_flagged_as_an_upper_bound_and_min_billing_applies(self, athena, s3):
        est = estimate_athena_cost("shop.orders", client=athena, s3_client=s3,
                                   references={"customer_id": "ref.customers.id"})
        assert "Parquet/ORC" in est["sections"][0]["note"]
        # the prefix 'orders' must not pick up 'orders_old/'
        assert est["sections"][0]["bytes_processed"] == 4 * 1024 ** 2
        ref = next(s for s in est["sections"] if s["section"].startswith("reference customer_id"))
        assert ref["bytes_processed"] == 5 * 1024 ** 2
        # each 4-5 MB query is billed as 10 MB
        assert est["estimated_cost_usd"] == pytest.approx(2 * MIN_BYTES_BILLED / 1024 ** 4 * 5, abs=1e-4)

    def test_query_source_cannot_be_sized(self, athena, s3):
        est = _profiler(athena, s3_client=s3).estimate(query="SELECT qty FROM shop.customers")
        assert est["bytes_processed"] is None and est["estimated_cost_usd"] is None
        assert "can't be sized" in est["sections"][0]["note"]

    def test_unlistable_location_is_unknown_not_zero(self, athena):
        class Denied:
            def list_objects_v2(self, **_):
                raise PermissionError("AccessDenied")

        est = _profiler(athena, s3_client=Denied()).estimate(table="shop.customers")
        assert est["bytes_processed"] is None and "couldn't list" in est["sections"][0]["note"]


class TestSample:
    # DuckDB's TABLESAMPLE SYSTEM keeps or drops whole 2,048-row chunks, so
    # on these small tables only 100% (everything) is deterministic.
    def test_sample_profiles_a_tablesample_and_projects_a_full_run(self, athena, s3):
        result = _profiler(athena, s3_client=s3).profile(table="shop.customers", sample_percent=100,
                                                         sample_max_rows=300)
        assert "TABLESAMPLE SYSTEM (100) LIMIT 300" in result["meta"]["sql"][0]
        sm = result["meta"]["sample"]
        assert sm["table"] == "shop.customers" and sm["table_rows"] == 400 and sm["sample_rows"] == 300
        assert sm["full_bytes_processed"] == 600 * 1024 ** 2
        assert sm["scale"] == pytest.approx(400 / 300)
        assert sm["full_engine_ms"] == int(result["meta"]["usage_by_section"]["profiling"]["engine_ms"] * sm["scale"])
        assert "warning" not in sm
        assert result["meta"]["source_name"] == "shop.customers (100% sample)"
        assert result["meta"]["command"]["argv"][:8] == ["datascope", "--athena-table", "shop.customers", "--sample",
                                                         "--sample-percent", "100", "--sample-max-rows", "300"]

    def test_whole_and_empty_samples_are_flagged(self, athena, s3):
        whole = _profiler(athena, s3_client=s3).profile(table="shop.customers", sample_percent=100)
        assert "covered the whole table" in whole["meta"]["sample"]["warning"]
        athena.load("shop.none", pd.DataFrame({"a": pd.Series([], dtype="int64")}),
                    parameters={"recordCount": "1000"})
        empty = _profiler(athena, s3_client=s3).profile(table="shop.none", sample_percent=1)
        assert "came back empty" in empty["meta"]["sample"]["warning"]
        assert empty["meta"]["sample"]["scale"] is None


class TestSettingsAndSummary:
    def test_warehouse_settings_apply_to_athena(self):
        s = Settings(distinct_counts="exact", max_columns_per_query=50, histogram_bins=10)
        assert s.flags_for(engine="athena") == ["--distinct-counts", "exact", "--max-columns-per-query", "50"]
        assert s.flags_for(engine="pandas") == ["--histogram-bins", "10"]
        assert Settings().suggested_reference_mode("athena") == "list"

    def test_run_summary_names_athena(self, athena):
        result = _profiler(athena, workgroup="wg", region="eu-west-1").profile(table="shop.customers")
        checks = {c["id"]: c for c in result["meta"]["checks"]}
        assert checks["histograms"]["detail"].startswith("Not available on the Athena engine")
        assert "DATABASE.TABLE.COLUMN" in checks["ri_declared"]["hint"]
        assert result["meta"]["command"]["text"] == (
            "datascope --athena-table shop.customers --athena-workgroup wg --aws-region eu-west-1")


# ---------------------------------------------------------------------- CLI
@pytest.fixture
def cli_athena(athena, s3, monkeypatch):
    monkeypatch.setattr(AthenaProfiler, "client", property(lambda self: athena))
    monkeypatch.setattr(AthenaProfiler, "s3", property(lambda self: s3))
    monkeypatch.setattr(AthenaProfiler, "poll_interval", 0)
    return athena


class TestCli:
    def test_profile_from_the_command_line(self, cli_athena, tmp_path, monkeypatch, capsys):
        out = tmp_path / "orders.html"
        monkeypatch.setattr("sys.argv", ["datascope", "--athena-table", "shop.orders", "--athena-workgroup", "wg",
                                         "--athena-output-location", "s3://results/",
                                         "--reference", "customer_id=ref.customers.id", "-o", str(out)])
        main()
        captured = capsys.readouterr()
        assert out.exists() and "Athena usage:" in captured.out and "scanned" in captured.out
        assert ("datascope --athena-table shop.orders --athena-workgroup wg --athena-output-location s3://results/ "
                "--reference customer_id=ref.customers.id") in captured.out
        assert "running (query q-" in captured.err
        assert cli_athena.started[0]["WorkGroup"] == "wg"

    def test_print_sql_and_estimate(self, cli_athena, tmp_path, monkeypatch, capsys):
        sql_file = tmp_path / "q.sql"
        sql_file.write_text("SELECT qty, amount FROM shop.customers")
        monkeypatch.setattr("sys.argv", ["datascope", "--athena-query-file", str(sql_file), "--print-sql"])
        main()
        printed = capsys.readouterr().out
        assert printed.startswith("SELECT\n  COUNT(*) AS n_rows") and "corr(" in printed
        monkeypatch.setattr("sys.argv", ["datascope", "--athena-table", "shop.customers", "--estimate"])
        main()
        printed = capsys.readouterr().out
        assert printed.startswith("This profile will scan at most 600.00 MB when run (at most $0.0029 at $5/TB")
        assert "no dry run" in printed

    def test_sample_flags(self, cli_athena, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["datascope", "--athena-table", "shop.customers", "--sample-percent", "100",
                                         "--sample-max-rows", "200",
                                         "-o", str(tmp_path / "s.html")])
        main()
        out = capsys.readouterr().out
        assert "Sample:" in out and "scan at most 600.00 MB" in out and "engine time" in out

    def test_exactly_one_source(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["datascope", "--athena-table", "shop.t", "--bq-table", "p.d.t"])
        with pytest.raises(SystemExit):
            main()
        monkeypatch.setattr("sys.argv", ["datascope", "data.csv", "--sample"])
        with pytest.raises(SystemExit):
            main()

    def test_help_marks_warehouse_settings(self, capsys):
        with pytest.raises(SystemExit):
            main(["--help"])
        help_text = capsys.readouterr().out
        assert "--athena-table" in help_text and "[BigQuery, Athena only]" in help_text
