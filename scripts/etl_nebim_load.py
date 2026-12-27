"""Load complete Nebim invoices atomically. Requires Operations migrations through 037."""

import argparse
import os
import uuid
from datetime import datetime
from numbers import Integral
from pathlib import Path

import pandas as pd
import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import execute_values

if __package__:
    from .classify_nebim_v3 import classify_frame
else:
    from classify_nebim_v3 import classify_frame


PICKLE_DIR = Path("outputs/v3")
CLASSIFICATION_VERSION = "v3"
TABLES = {
    "ALIS": ("bronze_nebim_alis_raw", "fact_purchase_lines_clean"),
    "SATIS": ("bronze_nebim_satis_raw", "fact_sales_lines_clean"),
}
DOCUMENT_KEY = (
    "nebim_document_key(e_fatura_seri_numarasi, vergi_numarasi, "
    "cari_hesap_aciklamasi, fatura_tarihi)"
)

# Optional provenance travels with each source line. PostgreSQL supplies the
# fixed system name, load timestamp and generated digest for these two tables.
SOURCE_FIELDS = ("source_record_id", "source_updated_at", "extracted_at")

# Typed invoice payload, in the order used by nebim_payload_hash.
BRONZE_COL_MAP = {
    "Fatura Tarihi": "fatura_tarihi",
    "E-Fatura Seri Numarası": "e_fatura_seri_numarasi",
    "Cari Hesap Açıklaması": "cari_hesap_aciklamasi",
    "Vergi Dairesi": "vergi_dairesi",
    "Vergi Numarası": "vergi_numarasi",
    "Kdv Oranı": "kdv_orani",
    "Birim Cinsi (1)": "birim_cinsi_1",
    "Miktar": "miktar",
    "Vergi Hariç Tutar (Y)": "vergi_haric_tutar_y",
    "Kdv (Y)": "kdv_y",
    "Net Tutar (Y)": "net_tutar_y",
    "Hesap Kodu": "hesap_kodu",
    "Hesap Açıklaması": "hesap_aciklamasi",
    "Vergi Hariç Tutar (D)": "vergi_haric_tutar_d",
    "Kdv (D)": "kdv_d",
    "Net Tutar (D)": "net_tutar_d",
    "Para Birimi (D)": "para_birimi_d",
}

FACT_RAW_COL_MAP = {**BRONZE_COL_MAP, "Birim Cinsi (1)": "birim_cinsi"}

FACT_DERIVED_COLS = [
    "account_prefix_3",
    "account_class_main",
    "account_class_sub",
    "business_bucket",
    "subtype",
    "project_use_case",
    "is_core_business_relevant",
    "is_cost_model_relevant",
    "review_flag",
    "confidence_level",
    "classification_reason",
    "clean_unit_group",
    "clean_product_type",
    "clean_counterparty_type",
    "is_prepayment",
    "realized_in_procurement",
]


# ============================================================================
# Helpers
# ============================================================================


def _safe(val):
    """Convert pandas NaN/NaT to Python None for psycopg2."""
    if pd.isna(val):
        return None
    if isinstance(val, pd.Timestamp):
        return val.to_pydatetime()
    return val


def _timestamp(value, field):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            raise ValueError(
                f"{field}: expected an ISO 8601 timestamp with offset"
            ) from None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{field}: timezone offset required")
    return value


def _source_rows(frame):
    if (
        "source_system" in frame
        and not frame["source_system"].dropna().eq("nebim_v3").all()
    ):
        raise ValueError("source_system must be nebim_v3 for Nebim invoice exports")
    # Require the original 17 columns, even when there is no audit information.
    values = frame[list(BRONZE_COL_MAP)].itertuples(index=False, name=None)
    metadata = frame.reindex(columns=SOURCE_FIELDS).itertuples(index=False, name=None)
    for idx, (row, audit) in enumerate(zip(values, metadata, strict=True)):
        record_id, updated, extracted = map(_safe, audit)
        if record_id is not None:
            if isinstance(record_id, bool) or not isinstance(
                record_id, (str, Integral)
            ):
                raise ValueError("source_record_id must be text or an integer")
            record_id = str(record_id).strip() or None
        yield (
            idx,
            *map(_safe, row),
            record_id,
            _timestamp(updated, "source_updated_at"),
            _timestamp(extracted, "extracted_at"),
        )


def stage(cur, side, frame):
    """Coerce to the same PostgreSQL types/precision as Bronze before comparing."""
    bronze, _ = TABLES[side]
    temp = f"incoming_{side.lower()}"
    cols = ", ".join([*BRONZE_COL_MAP.values(), "source_record_id"])
    cur.execute(f"""
        CREATE TEMP TABLE {temp} ON COMMIT DROP AS
        SELECT source_row_id, {cols}, source_updated_at, extracted_at
        FROM {bronze} WITH NO DATA
    """)
    execute_values(
        cur, f"INSERT INTO {temp} VALUES %s", _source_rows(frame), page_size=1000
    )
    cur.execute(
        f"SELECT count(*) FROM {temp} WHERE fatura_tarihi IS NULL OR net_tutar_y IS NULL"
    )
    if cur.fetchone()[0]:
        raise ValueError(f"{side}: source date and TL amount are required")
    cur.execute(
        f"ALTER TABLE {temp} ADD COLUMN doc text GENERATED ALWAYS AS ({DOCUMENT_KEY}) STORED"
    )
    cur.execute(f"ANALYZE {temp}")
    # A multiset comparison preserves legitimate identical lines in one invoice.
    # Compare IDs with their payloads, never offsets or observation times.
    # An ID change (including newly supplied or missing IDs) needs reconciliation.
    cur.execute(f"""
        CREATE TEMP TABLE seen_{side.lower()} ON COMMIT DROP AS
        WITH previous AS (
            SELECT {DOCUMENT_KEY} AS doc, {cols}, load_batch_id
            FROM {bronze}
            WHERE {DOCUMENT_KEY} IN (SELECT doc FROM {temp})
        ), stored AS (
            SELECT doc, jsonb_agg(payload ORDER BY payload) AS items,
                   count(DISTINCT load_batch_id) AS batches
            FROM (SELECT doc, load_batch_id, to_jsonb(p) - 'load_batch_id' AS payload
                  FROM previous p) x GROUP BY doc
        ), incoming AS (
            SELECT doc, jsonb_agg(payload ORDER BY payload) AS items
            FROM (SELECT doc, to_jsonb(i) AS payload
                  FROM (SELECT doc, {cols} FROM {temp}
                        WHERE doc IN (SELECT doc FROM stored)) i) x GROUP BY doc
        )
        SELECT doc, stored.items = incoming.items AND batches = 1 AS matches
        FROM stored JOIN incoming USING (doc)
    """)
    cur.execute(f"SELECT count(*) FROM seen_{side.lower()} WHERE NOT matches")
    conflicts = cur.fetchone()[0]
    if conflicts:
        raise ValueError(
            f"{side}: {conflicts} changed, partial or duplicated documents. Reconcile first."
        )
    cur.execute(
        f"DELETE FROM {temp} WHERE doc IN (SELECT doc FROM seen_{side.lower()})"
    )
    return cur.rowcount


def write_silver(cur, side, batch, reclassify=False):
    """Read typed source rows, retaining their actual DB keys and source offsets."""
    bronze, fact = TABLES[side]
    cols = ", ".join(BRONZE_COL_MAP.values())
    cur.execute(
        f"""
        SELECT bronze_id, source_row_id, loaded_at, {cols}
        FROM {bronze} WHERE load_batch_id = %s ORDER BY source_row_id
    """,
        (batch,),
    )
    records = cur.fetchall()
    if not records:
        return 0
    raw = pd.DataFrame(
        [r[3:] for r in records], columns=list(BRONZE_COL_MAP), dtype=object
    )
    classified = classify_frame(raw, side)
    fields = list(FACT_RAW_COL_MAP) + FACT_DERIVED_COLS
    dest = ", ".join([*FACT_RAW_COL_MAP.values(), *FACT_DERIVED_COLS])
    derived = classified[fields].itertuples(index=False, name=None)
    values = (
        (side, r[1], r[0], batch, CLASSIFICATION_VERSION, r[2], *map(_safe, row))
        for r, row in zip(records, derived, strict=True)
    )
    conflict = ""
    if reclassify:
        changed = ", ".join(
            f"{c} = EXCLUDED.{c}"
            for c in ["classification_version", *FACT_DERIVED_COLS]
        )
        conflict = f"ON CONFLICT (bronze_id) DO UPDATE SET {changed}"
    execute_values(
        cur,
        f"""
        INSERT INTO {fact} (source_sheet, source_row_id, bronze_id, load_batch_id,
                            classification_version, loaded_at, {dest}) VALUES %s {conflict}
    """,
        values,
        page_size=1000,
    )
    return len(records)


def check_integrity(cur):
    """Validate every batch, including legacy data and one-sided imports."""
    for side, (bronze, fact) in TABLES.items():
        raw_cols = ", ".join("b." + name for name in BRONZE_COL_MAP.values())
        copied = ", ".join("f." + name for name in FACT_RAW_COL_MAP.values())
        cur.execute(f"""
            SELECT count(*) FROM {bronze} b FULL JOIN {fact} f USING (bronze_id)
            LEFT JOIN dim_business_bucket d ON d.bucket_name = f.business_bucket
            WHERE b.bronze_id IS NULL OR f.fact_id IS NULL OR d.bucket_id IS NULL
               OR (b.load_batch_id, b.source_row_id, {raw_cols})
                  IS DISTINCT FROM (f.load_batch_id, f.source_row_id, {copied})
               OR f.is_prepayment IS DISTINCT FROM (f.business_bucket = 'supplier_prepayments')
               OR (f.subtype = 'yarn_resale' AND f.business_bucket <> 'anomalous_review')
        """)
        if cur.fetchone()[0]:
            raise ValueError(
                f"{side}: inconsistent Bronze/Silver data or invalid classification"
            )
        cur.execute(f"""
            SELECT EXISTS (SELECT FROM {bronze} GROUP BY {DOCUMENT_KEY}
                           HAVING count(DISTINCT load_batch_id) > 1)
        """)
        if cur.fetchone()[0]:
            raise ValueError(f"{side}: duplicate document across batches")


def load(conn, frames=None, *, reclassify=False):
    """Own a single transaction on a fresh connection. Return stats after commit."""
    if conn.autocommit or conn.status != psycopg2.extensions.STATUS_READY:
        raise ValueError("Use an idle connection with autocommit disabled")
    if reclassify == (frames is not None):
        raise ValueError("Use either a pair of raw frames or reclassify=True")
    counts = {}
    with conn, conn.cursor() as cur:
        # Serialize the read/compare/insert cycle, including concurrent retries.
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SELECT pg_advisory_xact_lock(93501, 35)")
        cur.execute(
            "SELECT version_label FROM dim_classification_version WHERE is_current"
        )
        if cur.fetchall() != [(CLASSIFICATION_VERSION,)]:
            raise ValueError("Unexpected classification version")
        if reclassify:
            for side, (bronze, _) in TABLES.items():
                cur.execute(f"SELECT DISTINCT load_batch_id FROM {bronze}")
                batches = cur.fetchall()
                counts[side] = sum(
                    write_silver(cur, side, row[0], True) for row in batches
                )
        else:
            batch = str(uuid.uuid4())
            for side, (bronze, _) in TABLES.items():
                skipped = stage(cur, side, frames[side])
                cols = ", ".join([*BRONZE_COL_MAP.values(), *SOURCE_FIELDS])
                cur.execute(
                    f"""
                    INSERT INTO {bronze} (source_row_id, load_batch_id, {cols})
                    SELECT source_row_id, %s, {cols}
                    FROM incoming_{side.lower()} ORDER BY source_row_id
                """,
                    (batch,),
                )
                counts[side] = write_silver(cur, side, batch)
                if counts[side] + skipped != len(frames[side]):
                    raise ValueError(f"{side}: source row count mismatch")
            counts["batch_id"] = batch if any(counts.values()) else None
        check_integrity(cur)
        if counts["ALIS"] or counts["SATIS"]:
            cur.execute("REFRESH MATERIALIZED VIEW dim_counterparty_mv")
    return counts


def raw_frames():
    # Only consume trusted local output from classify_nebim_v3.py.
    frames = {
        side: pd.read_pickle(PICKLE_DIR / f"{side.lower()}_raw.pkl") for side in TABLES
    }
    if frames["ALIS"].attrs.get("export_id") != frames["SATIS"].attrs.get("export_id"):
        raise ValueError("Alış and Satış snapshots came from different exports")
    return frames


def connect():
    load_dotenv()
    url = os.environ.get("RAYON_DATABASE_URL")
    if not url:
        raise RuntimeError("RAYON_DATABASE_URL is required for Operations")
    return psycopg2.connect(url)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reclassify",
        action="store_true",
        help="Rebuild derived Silver fields in place from persisted Bronze",
    )
    args = parser.parse_args()
    frames = None if args.reclassify else raw_frames()
    conn = connect()
    try:
        print(load(conn, frames, reclassify=args.reclassify))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
