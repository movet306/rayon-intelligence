-- Operations only, after 035 and 036. This rewrites both Bronze tables.
BEGIN;

-- Version 1: fixed-order array of the 17 typed fields. Represent the date as
-- a day offset so DateStyle and TimeZone cannot affect the digest. The table
-- fixes numeric scales. JSON preserves nulls, field boundaries and escapes.
CREATE FUNCTION nebim_payload_hash(
    date, text, text, text, text, numeric, text, numeric, numeric,
    numeric, numeric, text, text, numeric, numeric, numeric, text
) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
RETURN encode(sha256(convert_to(jsonb_build_array(
    $1 - DATE '2000-01-01', $2, $3, $4, $5, $6, $7, $8, $9,
    $10, $11, $12, $13, $14, $15, $16, $17
)::text, 'UTF8')), 'hex');

DO $migration$
DECLARE
    target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['bronze_nebim_alis_raw', 'bronze_nebim_satis_raw']
    LOOP
        -- Both feeds are Nebim V3. Historical files cannot establish an ERP
        -- line ID, a last-modified time or an extraction time.
        EXECUTE format($ddl$
            ALTER TABLE %I
                ADD COLUMN source_system text NOT NULL DEFAULT 'nebim_v3'
                    CHECK (source_system = 'nebim_v3'),
                ADD COLUMN source_record_id text
                    CHECK (source_record_id <> '' AND source_record_id = btrim(source_record_id)),
                ADD COLUMN source_updated_at timestamptz,
                ADD COLUMN extracted_at timestamptz,
                ADD COLUMN payload_hash text GENERATED ALWAYS AS (
                    nebim_payload_hash(
                        fatura_tarihi, e_fatura_seri_numarasi, cari_hesap_aciklamasi,
                        vergi_dairesi, vergi_numarasi, kdv_orani, birim_cinsi_1, miktar,
                        vergi_haric_tutar_y, kdv_y, net_tutar_y, hesap_kodu,
                        hesap_aciklamasi, vergi_haric_tutar_d, kdv_d, net_tutar_d,
                        para_birimi_d
                    )
                ) STORED NOT NULL
        $ddl$, target);

        -- Complete-invoice imports keep a single version of each known line.
        -- Two different lines may have identical business values.
        EXECUTE format(
            'CREATE UNIQUE INDEX %I ON %I (source_system, source_record_id)
             WHERE source_record_id IS NOT NULL',
            target || '_source_uidx', target
        );
    END LOOP;
END
$migration$;

COMMIT;
