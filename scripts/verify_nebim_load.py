"""Read-only checks on persisted data, plus a temporary comparison to the last input."""

import argparse

import pandas as pd

if __package__:
    from . import etl_nebim_load as etl
    from .classify_nebim_v3 import BUCKET_RELEVANCE
else:
    import etl_nebim_load as etl
    from classify_nebim_v3 import BUCKET_RELEVANCE


def verify_rules(cur, side):
    """Recompute from the preserved raw columns, including categories and flags."""
    bronze, fact = etl.TABLES[side]
    raw_fields = ", ".join("b." + key for key in etl.BRONZE_COL_MAP.values())
    derived = ", ".join("f." + key for key in etl.FACT_DERIVED_COLS)
    cur.execute(
        f"""
        SELECT {raw_fields}, {derived}
        FROM {bronze} b JOIN {fact} f USING (bronze_id)
        WHERE f.classification_version = %s
        ORDER BY b.bronze_id
    """,
        (etl.CLASSIFICATION_VERSION,),
    )
    while records := cur.fetchmany(10000):
        names = [*etl.BRONZE_COL_MAP, *etl.FACT_DERIVED_COLS]
        block = pd.DataFrame(records, columns=names, dtype=object)
        expected = etl.classify_frame(block[list(etl.BRONZE_COL_MAP)], side)
        for field in etl.FACT_DERIVED_COLS:
            left, right = block[field], expected[field]
            if not (left.eq(right) | (left.isna() & right.isna())).all():
                raise ValueError(f"{side}: inconsistent v3 classification in {field}")


def verify(conn, frames=None):
    """Report a non-zero exit on any discrepancy. Never repair during validation."""
    summary = {}
    with conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        etl.check_integrity(cur)
        cur.execute(
            "SELECT version_label FROM dim_classification_version WHERE is_current"
        )
        if cur.fetchall() != [(etl.CLASSIFICATION_VERSION,)]:
            raise ValueError("Unexpected classification version")
        cur.execute("SELECT bucket_name FROM dim_business_bucket")
        if not set(BUCKET_RELEVANCE).issubset({row[0] for row in cur}):
            raise ValueError("Incomplete category dictionary")
        for side, (bronze, fact) in etl.TABLES.items():
            payload = ", ".join(etl.BRONZE_COL_MAP.values())
            cur.execute(f"""
                SELECT EXISTS (SELECT FROM {bronze}
                               WHERE source_system IS DISTINCT FROM 'nebim_v3'
                                  OR payload_hash IS DISTINCT FROM nebim_payload_hash({payload}))
            """)
            if cur.fetchone()[0]:
                raise ValueError(f"{side}: invalid Bronze source or payload hash")
            if frames is not None and etl.stage(cur, side, frames[side]) != len(
                frames[side]
            ):
                raise ValueError(f"{side}: missing input rows in Bronze")
            cur.execute(f"""
                SELECT count(*), min(fatura_tarihi), max(fatura_tarihi),
                       count(*) FILTER (WHERE fatura_tarihi IS NULL OR net_tutar_y IS NULL)
                FROM {fact}
            """)
            count, start, end, incomplete = cur.fetchone()
            if incomplete:
                raise ValueError(
                    f"{side}: {incomplete} rows with missing date or amount"
                )
            verify_rules(cur, side)
            summary[side] = (count, start, end)
            cur.execute(
                f"""
                WITH actual AS (
                    SELECT nebim_party_key(vergi_numarasi,cari_hesap_aciklamasi) AS canonical_key,
                           count(*) AS n, sum(net_tutar_y) AS amount
                    FROM {fact} GROUP BY 1
                ), cached AS (
                    SELECT * FROM dim_counterparty WHERE side=%s
                )
                SELECT count(*) FROM actual FULL JOIN cached USING (canonical_key)
                WHERE n IS DISTINCT FROM row_count_lifetime OR amount IS DISTINCT FROM total_tl_lifetime
            """,
                ("purchase" if side == "ALIS" else "sales",),
            )
            if cur.fetchone()[0]:
                raise ValueError(f"{side}: stale counterparty summary")
        cur.execute("""
            SELECT count(*) FROM v_monthly_revenue_core
            WHERE net_revenue_tl IS DISTINCT FROM gross_revenue_tl - total_contra_tl
        """)
        if cur.fetchone()[0]:
            raise ValueError("Monthly revenue reconciliation failed")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-only", action="store_true", help="Skip the input snapshot check"
    )
    args = parser.parse_args()
    frames = None if args.database_only else etl.raw_frames()
    conn = etl.connect()
    try:
        print("Verified (rows, first date, last date)", verify(conn, frames))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
