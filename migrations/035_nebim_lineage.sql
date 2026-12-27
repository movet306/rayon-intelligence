-- Upgrade Operations 009–026 in place. Abort on ambiguous history.
BEGIN;

-- Same identity as dim_counterparty_mv (014). The caller scopes keys by side.
CREATE OR REPLACE FUNCTION nebim_party_key(tax text, party text)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN trim(tax) NOT IN ('', '0', '0.0') THEN 'tax:' || trim(tax)
                ELSE 'name:' || coalesce(trim(party), '<unknown>') END
$$;

-- A document groups a multiset of lines. Serial-less exports have no stable
-- identifier, so handle a party's entire unnumbered day as one indivisible group.
-- Bind the helper at definition time. Index builds and maintenance can run
-- with a search_path that excludes the Operations schema.
CREATE OR REPLACE FUNCTION nebim_document_key(serial text, tax text, party text, day date)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
BEGIN ATOMIC
    SELECT length(k)::text || ':' || k || ':' ||
           coalesce('id:' || nullif(trim(serial), ''),
                    'day:' || coalesce((day - DATE '2000-01-01')::text, '?'))
    FROM (SELECT nebim_party_key(tax, party) AS k) s;
END;

-- The old loader committed four independent inserts. Check for orphan rows,
-- divergent copies, and invoices repeated across batches before backfilling.
DO $$
DECLARE
    spec record;
    conflicts boolean;
BEGIN
    FOR spec IN SELECT * FROM (VALUES
        ('bronze_nebim_alis_raw', 'fact_purchase_lines_clean', 'ALIS'),
        ('bronze_nebim_satis_raw', 'fact_sales_lines_clean', 'SATIS')
    ) AS pairs(raw_table, fact_table, sheet)
    LOOP
        EXECUTE format('LOCK TABLE %I, %I IN SHARE ROW EXCLUSIVE MODE',
                       spec.raw_table, spec.fact_table);
        EXECUTE format($check$
            SELECT EXISTS (
                SELECT FROM %I
                GROUP BY nebim_document_key(e_fatura_seri_numarasi, vergi_numarasi,
                                            cari_hesap_aciklamasi, fatura_tarihi)
                HAVING count(DISTINCT load_batch_id) > 1
            )
        $check$, spec.raw_table) INTO conflicts;
        IF conflicts THEN
            RAISE EXCEPTION 'Overlapping historical % documents. Reconcile batches before migration.', spec.sheet;
        END IF;

        EXECUTE format($check$
            SELECT EXISTS (
                SELECT FROM %I b FULL JOIN %I f USING (load_batch_id, source_row_id)
                WHERE f.fact_id IS NULL OR b.bronze_id IS NULL
                   OR (f.bronze_id IS NOT NULL AND f.bronze_id <> b.bronze_id)
                   OR (b.fatura_tarihi, b.e_fatura_seri_numarasi, b.cari_hesap_aciklamasi,
                       b.vergi_dairesi, b.vergi_numarasi, b.kdv_orani, b.birim_cinsi_1,
                       b.miktar, b.vergi_haric_tutar_y, b.kdv_y, b.net_tutar_y,
                       b.hesap_kodu, b.hesap_aciklamasi, b.vergi_haric_tutar_d,
                       b.kdv_d, b.net_tutar_d, b.para_birimi_d)
                   IS DISTINCT FROM
                      (f.fatura_tarihi, f.e_fatura_seri_numarasi, f.cari_hesap_aciklamasi,
                       f.vergi_dairesi, f.vergi_numarasi, f.kdv_orani, f.birim_cinsi,
                       f.miktar, f.vergi_haric_tutar_y, f.kdv_y, f.net_tutar_y,
                       f.hesap_kodu, f.hesap_aciklamasi, f.vergi_haric_tutar_d,
                       f.kdv_d, f.net_tutar_d, f.para_birimi_d)
            )
        $check$, spec.raw_table, spec.fact_table) INTO conflicts;
        IF conflicts THEN
            RAISE EXCEPTION 'Incomplete or mismatched historical % rows. Reconcile before migration.', spec.sheet;
        END IF;

        -- Backfill during the rewrite already needed for the stored weight.
        -- A separate UPDATE would retain a second full set of fact row versions
        -- and index entries until commit. The source has a unique (row, batch)
        -- index and the preflight above has already checked each pairing.
        EXECUTE format($helper$
            CREATE OR REPLACE FUNCTION pg_temp.nebim_line_id(uuid, integer)
            RETURNS bigint LANGUAGE sql STABLE STRICT
            BEGIN ATOMIC
                SELECT b.bronze_id FROM %I b
                WHERE b.load_batch_id = $1 AND b.source_row_id = $2;
            END
        $helper$, spec.raw_table);
        EXECUTE format('ALTER TABLE %I ADD UNIQUE (bronze_id, load_batch_id, source_row_id)',
                       spec.raw_table);
        EXECUTE format($ddl$
            ALTER TABLE %I
                ALTER COLUMN bronze_id TYPE bigint USING
                    coalesce(bronze_id, pg_temp.nebim_line_id(load_batch_id, source_row_id)),
                ALTER COLUMN bronze_id SET NOT NULL,
                ADD UNIQUE (bronze_id),
                ADD CHECK (source_sheet = %L),
                ADD FOREIGN KEY (bronze_id, load_batch_id, source_row_id)
                    REFERENCES %I (bronze_id, load_batch_id, source_row_id),
                ADD COLUMN quantity_kg numeric GENERATED ALWAYS AS (
                    CASE upper(trim(birim_cinsi))
                        WHEN 'KG' THEN miktar WHEN 'KGS' THEN miktar
                        WHEN 'KGM' THEN miktar WHEN 'TON' THEN miktar * 1000
                    END
                ) STORED
        $ddl$, spec.fact_table, spec.sheet, spec.raw_table);
        EXECUTE format('CREATE INDEX ON %I (nebim_party_key(vergi_numarasi, cari_hesap_aciklamasi), fatura_tarihi)',
                       spec.fact_table);
        EXECUTE format('CREATE INDEX ON %I (nebim_document_key(e_fatura_seri_numarasi, vergi_numarasi,
                                                                cari_hesap_aciklamasi, fatura_tarihi))',
                       spec.raw_table);
    END LOOP;
    DROP FUNCTION pg_temp.nebim_line_id(uuid, integer);
END $$;

REFRESH MATERIALIZED VIEW dim_counterparty_mv;
COMMIT;
