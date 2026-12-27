"""Operations integration tests. Use a disposable PostgreSQL TEST_DATABASE_URL."""

import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pandas as pd
import psycopg2

from scripts import etl_nebim_load as etl
from scripts import verify_nebim_load as checks


def row(
    serial,
    code,
    label,
    amount,
    party,
    tax,
    qty=1,
    unit="AD",
    usd=None,
    day="2026-03-07",
):
    foreign = usd or amount
    return [
        pd.Timestamp(day),
        str(serial),
        party,
        "TEST",
        str(tax),
        0,
        unit,
        qty,
        amount,
        0,
        amount,
        code,
        label,
        foreign,
        0,
        foreign,
        "USD" if usd else "TRY",
    ]


def sample():
    purchase = [
        row(
            1, "15006A", "POLYESTER İPLİK", 120000, "YARN A.Ş.", 101, 1000, "KGM", 3000
        ),
        row(2, "15006B", "PAMUK İPLİK", 80000, "YARN", 101, 1, "TON", day="2026-03-20"),
        row(3, "15004C", "KİMYASAL", 50000, "CHEM", 102, 500, "LT"),
        row(4, "73001A", "ELEKTRİK", 30000, "POWER", 103, 10000, "KWH"),
        row(5, "73002A", "FASON BOYA", 20000, "DYE", 104),
        row(6, "15901A", "AVANS", 40000, "OTHER", 105),
        row(7, "60002A", "İADE", 10000, "BUYER", 106),
        row(8, "25301A", "MAKİNE", 100000, "MACHINE", 107, day="2026-04-01"),
    ]
    sales = [
        row(9, "60002A", "ÖRME KUMAŞ", 450000, "BUYER", 106),
        row(10, "60003A", "FASON", 50000, "BUYER-2", 108),
        row(11, "61201A", "İSKONTO", 5000, "BUYER", 106),
        row(12, "60013A", "TİCARİ İPLİK", 70000, "BUYER-3", 109),
        row(13, "60201A", "HURDA", 3000, "BUYER-4", 110, day="2026-04-01"),
    ]
    return {
        "ALIS": pd.DataFrame(purchase, columns=list(etl.BRONZE_COL_MAP)),
        "SATIS": pd.DataFrame(sales, columns=list(etl.BRONZE_COL_MAP)),
    }


MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
# Tender migrations share numbers with Operations. Select Operations by name.
OPERATIONS = [
    Path(line.split()[1]).stem
    for line in (MIGRATIONS.parent / "scripts" / "setup_nebim.sql")
    .read_text(encoding="utf-8")
    .splitlines()
    if line.startswith(r"\ir ")
]
UPGRADE_INDEX = OPERATIONS.index("035_nebim_lineage")
DSN = os.getenv("TEST_DATABASE_URL")


@unittest.skipUnless(DSN, "Requires a disposable TEST_DATABASE_URL")
class Operations(unittest.TestCase):
    def setUp(self):
        schema = "ops_test_" + uuid.uuid4().hex
        self.dsn = psycopg2.extensions.make_dsn(DSN, options=f"-csearch_path={schema}")
        self.db = psycopg2.connect(self.dsn)
        self.addCleanup(self.db.close)
        self.db.autocommit = True
        with self.db.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            self.addCleanup(self.drop_schema, schema)
            for migration in OPERATIONS[:UPGRADE_INDEX]:
                cur.execute(
                    (MIGRATIONS / (migration + ".sql")).read_text(encoding="utf-8")
                )
        self.db.autocommit = False
        if not self._testMethodName.startswith("test_legacy"):
            self.upgrade()

    def upgrade(self):
        self.db.autocommit = True
        try:
            with self.db.cursor() as cur:
                for migration in OPERATIONS[UPGRADE_INDEX:]:
                    cur.execute(
                        (MIGRATIONS / (migration + ".sql")).read_text(encoding="utf-8")
                    )
        finally:
            if (
                self.db.get_transaction_status()
                != psycopg2.extensions.TRANSACTION_STATUS_IDLE
            ):
                with self.db.cursor() as cur:
                    cur.execute("ROLLBACK")
            self.db.autocommit = False

    def drop_schema(self, schema):
        self.db.rollback()
        with self.db, self.db.cursor() as cur:
            cur.execute(f"DROP SCHEMA {schema} CASCADE")

    def query(self, sql):
        with self.db, self.db.cursor() as cur:
            cur.execute(sql)
            if cur.description:
                return cur.fetchall()

    def test_document_index_with_restricted_search_path(self):
        etl.load(self.db, sample())
        schema = self.query("SELECT current_schema()")[0][0]
        with self.db, self.db.cursor() as cur:
            cur.execute("SET LOCAL search_path = pg_catalog")
            cur.execute(
                f"""SELECT {schema}.nebim_document_key('1', '101', NULL, NULL)"""
            )
            self.assertEqual(cur.fetchone(), ("7:tax:101:id:1",))
            cur.execute(f"REINDEX TABLE {schema}.bronze_nebim_alis_raw")

    def test_gold_and_reordered_retry(self):
        frames = sample()
        etl.load(self.db, frames)
        result = etl.load(self.db, {k: v.iloc[::-1] for k, v in frames.items()})
        self.assertEqual(result, {"ALIS": 0, "SATIS": 0, "batch_id": None})
        self.assertEqual(checks.verify(self.db, frames)["ALIS"][0], 8)
        self.assertEqual(
            self.query("""
            SELECT total_12m_tl, active_supplier_count, yarn_share_pct, fx_invoiced_share_pct
            FROM v_procurement_kpis"""),
            [(250000, 2, 80, 48)],
        )
        self.assertEqual(
            self.query("""
            SELECT amount_tl, name_variants_count FROM v_top_suppliers_overall
            WHERE vergi_numarasi='101'"""),
            [(200000, 2)],
        )
        self.assertEqual(
            self.query("SELECT cost_total_12m_tl FROM v_cost_kpis"), [(50000,)]
        )
        self.assertEqual(
            self.query("SELECT contra_share_pct FROM v_revenue_kpis"), [(3,)]
        )
        self.assertEqual(
            self.query(
                "SELECT active_suppliers FROM v_procurement_concentration_trend"
            ),
            [(2,)],
        )
        self.assertEqual(
            self.query("""
            SELECT total_contra_tl, gross_revenue_tl, net_revenue_tl, yarn_resale_tl
            FROM v_monthly_revenue_core WHERE month='2026-03-01'"""),
            [(15000, 500000, 485000, 70000)],
        )
        self.assertEqual(
            self.query("""
            SELECT current_tl FROM v_kpi_latest_month WHERE metric_key='net_revenue'"""),
            [(485000,)],
        )
        self.assertEqual(self.query("SELECT count(*) FROM v_kpi_latest_month"), [(12,)])
        self.assertEqual(
            self.query("SELECT contra_pct_of_gross FROM v_contra_anomaly_detail"),
            [(3,)],
        )
        self.assertEqual(
            self.query("""
            SELECT sum(quantity_kg), count(quantity_kg) FROM fact_purchase_lines_clean"""),
            [(2000, 2)],
        )
        self.assertEqual(
            self.query("""
            SELECT count(*) FROM fact_purchase_lines_clean JOIN bronze_nebim_alis_raw
            USING(bronze_id,load_batch_id,source_row_id)"""),
            [(8,)],
        )

    def test_multiline_overlap_conflict_and_rollback(self):
        f = sample()
        f["ALIS"] = pd.concat([f["ALIS"], f["ALIS"].iloc[[0]]], ignore_index=True)
        etl.load(self.db, f)
        self.assertEqual(etl.load(self.db, f)["ALIS"], 0)
        with self.assertRaisesRegex(ValueError, "partial"):
            etl.load(self.db, sample())
        f["ALIS"].loc[len(f["ALIS"])] = row(20, "15006", "İPLİK", 100, "YARN", 101)
        f["SATIS"].loc[0, "Net Tutar (Y)"] = 123
        with self.assertRaisesRegex(ValueError, "SATIS"):
            etl.load(self.db, f)
        self.assertEqual(
            self.query("SELECT count(*) FROM bronze_nebim_alis_raw"), [(9,)]
        )
        f["SATIS"] = sample()["SATIS"]
        self.assertEqual(etl.load(self.db, f)["ALIS"], 1)
        self.assertEqual(
            self.query("""
            SELECT total_tl_lifetime FROM dim_counterparty WHERE canonical_key='tax:101'"""),
            [(320100,)],
        )
        checks.verify(self.db, f)

    def test_failure_rolls_back_both_sides(self):
        with (
            patch.object(etl, "check_integrity", side_effect=RuntimeError("injected")),
            self.assertRaises(RuntimeError),
        ):
            etl.load(self.db, sample())
        for pair in etl.TABLES.values():
            for table in pair:
                self.assertEqual(self.query(f"SELECT count(*) FROM {table}"), [(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM dim_counterparty"), [(0,)])

    def test_concurrent_retries(self):
        barrier = Barrier(2)

        def worker(_):
            with closing(psycopg2.connect(self.dsn)) as db:
                barrier.wait(timeout=10)
                return etl.load(db, sample())["ALIS"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(worker, range(2))), [0, 8])
        checks.verify(self.db, sample())

    def test_reclassify_and_corruption_check(self):
        etl.load(self.db, sample())
        self.query(
            "UPDATE fact_purchase_lines_clean SET business_bucket='factory_overhead'"
        )
        with self.assertRaisesRegex(ValueError, "classification"):
            checks.verify(self.db)
        etl.load(self.db, reclassify=True)
        self.assertEqual(
            self.query("SELECT total_12m_tl FROM v_procurement_kpis"), [(250000,)]
        )
        self.query("UPDATE fact_sales_lines_clean SET net_tutar_y=1")
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            checks.verify(self.db)

    def test_identity_and_returns_only_month(self):
        f = sample()
        f["ALIS"].loc[2, "Cari Hesap Açıklaması"] = "YARN"
        f["ALIS"].loc[4, ["Vergi Numarası", "Cari Hesap Açıklaması"]] = [
            "103",
            "ELECTRIC",
        ]
        f["SATIS"].loc[1, ["Vergi Numarası", "Cari Hesap Açıklaması"]] = [
            "106",
            "RENAMED",
        ]
        f["ALIS"].loc[8] = row(
            21, "60002A", "İADE", 1000, "BUYER", 106, day="2026-02-01"
        )
        etl.load(self.db, f)
        self.assertEqual(
            self.query("SELECT count(*) FROM v_top_suppliers_overall"), [(2,)]
        )
        self.assertEqual(
            self.query("SELECT active_cost_supplier_count FROM v_cost_kpis"), [(1,)]
        )
        self.assertEqual(
            self.query("SELECT count(*) FROM v_top_cost_suppliers_overall"), [(1,)]
        )
        self.assertEqual(
            self.query("SELECT active_customers FROM v_customer_concentration_trend"),
            [(1,)],
        )
        self.assertEqual(
            self.query("SELECT active_customer_count FROM v_revenue_kpis"), [(1,)]
        )
        self.assertEqual(
            self.query("SELECT count(*) FROM v_top_customers_overall"), [(1,)]
        )
        self.assertEqual(
            self.query("""
            SELECT net_revenue_tl FROM v_monthly_revenue_core WHERE month='2026-02-01'"""),
            [(-1000,)],
        )
        self.assertEqual(
            self.query("SELECT contra_share_pct * 100 FROM v_revenue_kpis"), [(320,)]
        )

    def test_legacy_backfill(self):
        self.query("""
            INSERT INTO bronze_nebim_alis_raw(source_row_id,load_batch_id,net_tutar_y)
            VALUES (4,'00000000-0000-0000-0000-000000000001',25);
            INSERT INTO fact_purchase_lines_clean(source_sheet,source_row_id,load_batch_id,
                                                 net_tutar_y,business_bucket,classification_version)
            SELECT 'ALIS',source_row_id,load_batch_id,net_tutar_y,'utilities','v3'
            FROM bronze_nebim_alis_raw
        """)
        original = self.query(
            "SELECT load_batch_id, loaded_at FROM bronze_nebim_alis_raw"
        )
        self.upgrade()
        self.assertEqual(
            self.query("""
                SELECT load_batch_id, loaded_at, source_system, source_record_id,
                       source_updated_at, extracted_at, payload_hash ~ '^[0-9a-f]{64}$'
                FROM bronze_nebim_alis_raw
            """),
            [(*original[0], "nebim_v3", None, None, None, True)],
        )
        self.assertEqual(
            self.query("SELECT bronze_id FROM fact_purchase_lines_clean"), [(1,)]
        )
        with self.assertRaises(psycopg2.IntegrityError):
            self.query("UPDATE fact_purchase_lines_clean SET source_row_id=0")

    def test_legacy_orphans_abort_upgrade(self):
        self.query("""
            INSERT INTO bronze_nebim_alis_raw(source_row_id,load_batch_id)
            VALUES (4,'00000000-0000-0000-0000-000000000001')
        """)
        with self.assertRaisesRegex(psycopg2.Error, "Incomplete"):
            self.upgrade()
        self.assertEqual(
            self.query("SELECT count(*) FROM bronze_nebim_alis_raw"), [(1,)]
        )

    def test_api(self):
        from fastapi.testclient import TestClient

        from dashboard import server

        etl.load(self.db, sample())
        with (
            patch.object(server, "DB_URL", self.dsn),
            patch.object(server, "_pool", None),
            TestClient(server.app) as client,
        ):
            paths = [
                r.path for r in server.app.routes if r.path.startswith("/api/internal/")
            ]
            self.assertGreaterEqual(len(paths), 18)
            for path in paths:
                with self.subTest(path=path):
                    args = (
                        {"side": "purchase", "canonical_key": "tax:101"}
                        if path.endswith("/detail")
                        else {}
                    )
                    response = client.get(path, params=args)
                    self.assertEqual(response.status_code, 200, response.text)
                    if args:
                        self.assertEqual(len(response.json()["recent_rows"]), 2)

    def test_legacy_duplicate_stops_upgrade(self):
        self.query("""
            INSERT INTO bronze_nebim_alis_raw(source_row_id,load_batch_id,e_fatura_seri_numarasi)
            VALUES (1,'00000000-0000-0000-0000-000000000001','repeat'),
                   (1,'00000000-0000-0000-0000-000000000002','repeat')
        """)
        with self.assertRaisesRegex(psycopg2.Error, "Overlapping"):
            self.upgrade()
        self.assertEqual(
            self.query("SELECT count(*) FROM bronze_nebim_alis_raw"), [(2,)]
        )

    def test_no_serial_and_no_tax_id(self):
        frames = sample()
        frames["SATIS"] = frames["SATIS"].iloc[:0]
        f = frames["ALIS"].iloc[:2].copy()
        f["Vergi Numarası"] = ["0.0", None]
        f["Cari Hesap Açıklaması"] = [" NO ID ", "NO ID"]
        f["E-Fatura Seri Numarası"] = None
        frames["ALIS"] = f
        etl.load(self.db, frames)
        self.assertEqual(etl.load(self.db, frames)["ALIS"], 0)
        self.assertEqual(
            self.query("SELECT active_supplier_count FROM v_procurement_kpis"), [(1,)]
        )
        self.assertEqual(
            self.query("SELECT contra_share_pct FROM v_revenue_kpis"), [(None,)]
        )
        self.assertEqual(self.query("SELECT count(*) FROM v_kpi_latest_month"), [(12,)])
        checks.verify(self.db, frames)

    def test_optional_provenance_preserves_first_observation(self):
        frames = sample()
        for frame in frames.values():
            frame["source_system"] = "nebim_v3"
            frame["source_record_id"] = [str(i).zfill(6) for i in range(len(frame))]
            frame["source_updated_at"] = "2026-04-02T08:30:00+03:00"
            frame["extracted_at"] = pd.Timestamp("2026-04-02T09:00:00+03:00")
        batch = etl.load(self.db, frames)["batch_id"]
        queries = [
            f"""SELECT b.source_system, b.source_record_id, b.load_batch_id::text,
                       b.source_updated_at = '2026-04-02 05:30:00+00'::timestamptz,
                       b.extracted_at = '2026-04-02 06:00:00+00'::timestamptz,
                       b.loaded_at = f.loaded_at, b.payload_hash ~ '^[0-9a-f]{{64}}$'
                FROM {bronze} b JOIN {fact} f USING (bronze_id) WHERE b.source_row_id = 0"""
            for bronze, fact in etl.TABLES.values()
        ]
        for frame in frames.values():
            frame["extracted_at"] = "2026-04-05T06:00:00Z"
            frame["source_updated_at"] = "2026-04-04T06:00:00Z"
        retry = {side: frame.iloc[::-1] for side, frame in frames.items()}
        self.assertIsNone(etl.load(self.db, retry)["batch_id"])
        etl.load(self.db, reclassify=True)
        checks.verify(self.db, retry)
        for sql in queries:
            self.assertEqual(
                self.query(sql), [("nebim_v3", "000000", batch, True, True, True, True)]
            )

    def test_source_id_conflicts_abort_both_sheets(self):
        frames = sample()
        frames["SATIS"]["source_record_id"] = ["A", "B", "C", "D", "E"]
        etl.load(self.db, frames)
        frames["ALIS"] = frames["ALIS"].iloc[:1].copy()
        frames["ALIS"]["E-Fatura Seri Numarası"] = "NEW"
        frames["SATIS"] = frames["SATIS"].iloc[:1].copy()
        frames["SATIS"]["source_record_id"] = "B"
        with self.assertRaisesRegex(ValueError, "changed"):
            etl.load(self.db, frames)
        frames["SATIS"]["E-Fatura Seri Numarası"] = "OTHER"
        with self.assertRaises(psycopg2.errors.UniqueViolation):
            etl.load(self.db, frames)
        self.assertEqual(
            self.query("SELECT count(*) FROM bronze_nebim_alis_raw"), [(8,)]
        )
        self.assertEqual(
            self.query("SELECT count(*) FROM bronze_nebim_satis_raw"), [(5,)]
        )

    def test_invalid_provenance_rolls_back(self):
        for field, value in [
            ("source_updated_at", "2026-04-01T15:45:00"),
            ("extracted_at", "unparseable"),
            ("source_system", "other"),
            ("source_record_id", 123.4),
        ]:
            with self.subTest(field=field):
                frames = sample()
                frames["SATIS"][field] = value
                with self.assertRaisesRegex(ValueError, field):
                    etl.load(self.db, frames)
                self.assertEqual(
                    self.query("SELECT count(*) FROM bronze_nebim_alis_raw"), [(0,)]
                )

    def test_payload_hash_ignores_audit_and_preserves_duplicates(self):
        frames = sample()
        frame = frames["ALIS"].iloc[[0, 0, 0]].copy().reset_index(drop=True)
        frame["source_record_id"] = ["x", "y", "z"]
        frame["extracted_at"] = [None, "2026-04-02T10:00:00Z", None]
        frame.loc[2, "Miktar"] = 1001
        frames["ALIS"] = frame
        etl.load(self.db, frames)
        hashes = self.query(
            "SELECT payload_hash FROM bronze_nebim_alis_raw ORDER BY source_row_id"
        )
        self.assertEqual(hashes[0], hashes[1])
        self.assertNotEqual(hashes[1], hashes[2])
        self.assertEqual(
            self.query("""
            SELECT count(*) FROM bronze_nebim_satis_raw WHERE source_record_id IS NULL
              AND source_updated_at IS NULL AND extracted_at IS NULL
        """),
            [(5,)],
        )
        self.query("SET DateStyle = 'ISO, DMY'; SET TIME ZONE 'Europe/Istanbul'")
        checks.verify(self.db, frames)
        with self.assertRaises(psycopg2.errors.GeneratedAlways):
            self.query("UPDATE bronze_nebim_alis_raw SET payload_hash = 'manual'")

    def test_workbook_to_cli(self):
        import subprocess
        import sys
        import tempfile

        scripts = MIGRATIONS.parent / "scripts"
        with tempfile.TemporaryDirectory() as folder:
            book = Path(folder, "demo.xlsx")
            frames = sample()
            frames["ALIS"]["source_record_id"] = [f"00{i}" for i in range(8)]
            frames["ALIS"].loc[0, "source_record_id"] = "NA"
            frames["ALIS"]["source_updated_at"] = "2026-04-01T20:15:00+03:00"
            with pd.ExcelWriter(book, engine="openpyxl") as writer:
                frames["ALIS"].to_excel(writer, sheet_name="ALIŞ", index=False)
                frames["SATIS"].to_excel(writer, sheet_name="SATIŞ", index=False)
            for command in [
                [
                    "classify_nebim_v3.py",
                    str(book),
                    "--extracted-at",
                    "2026-04-02T07:00:00Z",
                ],
                ["etl_nebim_load.py"],
                ["etl_nebim_load.py"],
                ["verify_nebim_load.py"],
                ["etl_nebim_load.py", "--reclassify"],
                ["verify_nebim_load.py", "--database-only"],
            ]:
                result = subprocess.run(
                    [sys.executable, str(scripts / command[0]), *command[1:]],
                    check=False,
                    cwd=folder,
                    env={**os.environ, "RAYON_DATABASE_URL": self.dsn},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                self.query(
                    "SELECT source_record_id FROM bronze_nebim_alis_raw WHERE source_row_id=0"
                ),
                [("NA",)],
            )
            self.assertEqual(
                self.query("""
                SELECT source_record_id, source_updated_at = '2026-04-01 17:15:00+00'::timestamptz,
                       extracted_at = '2026-04-02 07:00:00+00'::timestamptz
                  FROM bronze_nebim_alis_raw WHERE source_row_id=1
            """),
                [("001", True, True)],
            )
            self.assertEqual(
                self.query("""
                SELECT count(*) FROM bronze_nebim_satis_raw WHERE source_record_id IS NULL
                  AND extracted_at = '2026-04-02 07:00:00+00'::timestamptz
            """),
                [(5,)],
            )
            self.assertEqual(
                self.query("SELECT total_12m_tl FROM v_procurement_kpis"), [(250000,)]
            )

    def test_aligned_returns_and_fx(self):
        f = sample()
        f["ALIS"] = f["ALIS"].iloc[:-1].copy()  # purchase cutoff predates sales cutoff
        f["ALIS"].loc[0, "Para Birimi (D)"] = "CHF"
        f["ALIS"].loc[1, "Para Birimi (D)"] = "GBP"
        etl.load(self.db, f)
        self.assertEqual(
            self.query("""
            SELECT current_tl FROM v_kpi_latest_month WHERE metric_key='net_revenue'"""),
            [(485000,)],
        )
        self.assertEqual(
            self.query("""
            SELECT amount_tl, amount_other_fx FROM v_monthly_procurement_by_bucket
            WHERE business_bucket='raw_material_yarn'"""),
            [(200000, None)],
        )
        self.assertEqual(
            self.query("""
            SELECT severity FROM v_overview_signals WHERE signal_key='margin_trend'"""),
            [("info",)],
        )
        self.assertEqual(
            self.query("""
            SELECT history_sample_months FROM v_contra_anomaly_detail"""),
            [(0,)],
        )

    def test_missing_amount(self):
        f = sample()
        f["SATIS"].loc[0, "Net Tutar (Y)"] = None
        with self.assertRaisesRegex(ValueError, "amount"):
            etl.load(self.db, f)
        self.assertEqual(
            self.query("SELECT count(*) FROM bronze_nebim_alis_raw"), [(0,)]
        )
