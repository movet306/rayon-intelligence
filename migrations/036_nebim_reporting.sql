-- Keep existing API column names and types. Aggregate by business identity.
BEGIN;

CREATE OR REPLACE VIEW nebim_activity AS
SELECT 'purchase'::text AS side,
       CASE WHEN business_bucket IN ('raw_material_yarn','raw_material_chemical',
                  'raw_material_dye','raw_material_greige_fabric') THEN 'procurement'
            WHEN business_bucket IN ('utilities','maintenance_factory','packaging',
                  'factory_overhead','outsourced_processing','logistics_distribution') THEN 'cost'
            WHEN business_bucket = 'sales_return_contra' THEN 'contra' END AS scope,
       nebim_party_key(vergi_numarasi, cari_hesap_aciklamasi) AS party_key,
       fatura_tarihi AS day, business_bucket, subtype, net_tutar_y AS tl,
       net_tutar_d AS foreign_amount, para_birimi_d AS currency
FROM fact_purchase_lines_clean WHERE fatura_tarihi IS NOT NULL
UNION ALL
SELECT 'sales',
       CASE WHEN business_bucket IN ('core_product_sales','outsourced_service_revenue')
                 AND subtype IS DISTINCT FROM 'yarn_resale' THEN 'revenue'
            WHEN business_bucket = 'sales_return_contra' THEN 'contra' END,
       nebim_party_key(vergi_numarasi, cari_hesap_aciklamasi),
       fatura_tarihi, business_bucket, subtype, net_tutar_y, net_tutar_d, para_birimi_d
FROM fact_sales_lines_clean WHERE fatura_tarihi IS NOT NULL;

-- Separate horizons for purchases and sales. Recent complete month precedes the
-- month of the last observed record. An ALIS return belongs to the revenue window.
CREATE OR REPLACE VIEW nebim_horizons AS
SELECT (SELECT max(fatura_tarihi) FROM fact_purchase_lines_clean) AS purchases,
       greatest((SELECT max(fatura_tarihi) FROM fact_sales_lines_clean),
                (SELECT max(fatura_tarihi) FROM fact_purchase_lines_clean
                 WHERE business_bucket = 'sales_return_contra')) AS revenue;

CREATE OR REPLACE VIEW nebim_trailing AS
SELECT a.*, h.anchor, day >= h.anchor - interval '6 months' AS latter_half
FROM nebim_activity a CROSS JOIN nebim_horizons b
CROSS JOIN LATERAL (
    SELECT CASE WHEN side='sales' OR scope='contra' THEN b.revenue ELSE b.purchases END AS anchor
) h
WHERE day >= h.anchor - interval '12 months';

-- Include all named aliases under the same ID. Never join via display_name:
-- distinct companies can have identical names. Keep missing-ID name fallback.
CREATE OR REPLACE VIEW nebim_party_totals AS
WITH buckets AS (
    SELECT scope, side, party_key, business_bucket, count(*) AS n,
           sum(tl) AS tl,
           sum(CASE WHEN currency='USD' THEN foreign_amount ELSE 0 END) AS usd,
           sum(CASE WHEN currency='EUR' THEN foreign_amount ELSE 0 END) AS eur,
           count(*) FILTER (WHERE currency='USD') AS rows_usd,
           count(*) FILTER (WHERE currency='TRY') AS rows_try,
           count(*) FILTER (WHERE currency='EUR') AS rows_eur,
           min(day) AS first_date, max(day) AS last_date,
           sum(tl) FILTER (WHERE NOT latter_half) AS h1,
           sum(tl) FILTER (WHERE latter_half) AS h2
    FROM nebim_trailing
    WHERE scope IN ('revenue','procurement','cost') AND party_key NOT IN ('name:', 'name:<unknown>')
    GROUP BY scope, side, party_key, business_bucket
), parties AS (
    SELECT scope, side, party_key, sum(n)::bigint AS row_count, count(*) AS bucket_count,
           sum(tl)::numeric(20,2) AS amount_tl, sum(usd)::numeric(20,2) AS amount_usd,
           sum(eur)::numeric(20,2) AS amount_eur, sum(rows_usd)::bigint AS rows_usd,
           sum(rows_try)::bigint AS rows_try, sum(rows_eur)::bigint AS rows_eur,
           min(first_date) AS first_invoice_date, max(last_date) AS last_invoice_date,
           sum(h1)::numeric(20,2) AS amount_tl_h1, sum(h2)::numeric(20,2) AS amount_tl_h2,
           array_agg(business_bucket ORDER BY tl DESC NULLS LAST, business_bucket) AS labels,
           array_agg(tl ORDER BY tl DESC NULLS LAST, business_bucket) AS totals
    FROM buckets GROUP BY scope, side, party_key
)
SELECT p.*, d.display_name, d.vergi_numarasi, d.is_verified, d.name_variants_count,
       labels[1]::varchar(50) AS top_bucket, labels[2]::varchar(50) AS secondary_bucket,
       round(100 * totals[1] / nullif(amount_tl,0),1)::numeric(6,1) AS top_bucket_share_pct,
       round(100 * totals[2] / nullif(amount_tl,0),1)::numeric(6,1) AS secondary_bucket_share_pct,
       round(100 * amount_tl / nullif(sum(amount_tl) OVER (PARTITION BY scope),0),2)::numeric(6,2) AS share_pct,
       CASE WHEN amount_tl_h2 / nullif(amount_tl_h1,0) >= 1.10 THEN '▲'
            WHEN amount_tl_h2 / nullif(amount_tl_h1,0) <= 0.90 THEN '▼'
            ELSE '–' END AS trend_direction
FROM parties p JOIN dim_counterparty d ON d.side=p.side AND d.canonical_key=p.party_key;

CREATE OR REPLACE VIEW v_top_suppliers_overall AS
SELECT display_name AS supplier_name, row_count, bucket_count, amount_tl, amount_usd,
       amount_eur, top_bucket, first_invoice_date, last_invoice_date, share_pct,
       trend_direction, amount_tl_h1, amount_tl_h2, vergi_numarasi, is_verified, name_variants_count
FROM nebim_party_totals WHERE scope='procurement';

CREATE OR REPLACE VIEW v_top_customers_overall AS
SELECT display_name AS customer_name, row_count, bucket_count, amount_tl, amount_usd,
       amount_eur, rows_usd, rows_try, rows_eur, first_invoice_date, last_invoice_date, share_pct,
       trend_direction, amount_tl_h1, amount_tl_h2, vergi_numarasi, is_verified, name_variants_count
FROM nebim_party_totals WHERE scope='revenue';

CREATE OR REPLACE VIEW v_top_cost_suppliers_overall AS
SELECT display_name AS supplier_name, row_count, bucket_count, amount_tl, amount_usd,
       amount_eur, top_bucket, top_bucket_share_pct, secondary_bucket, secondary_bucket_share_pct,
       first_invoice_date, last_invoice_date, share_pct, trend_direction, amount_tl_h1,
       amount_tl_h2, vergi_numarasi, is_verified, name_variants_count
FROM nebim_party_totals WHERE scope='cost';

CREATE OR REPLACE VIEW nebim_party_buckets AS
SELECT a.scope, d.display_name, a.business_bucket, count(*) AS row_count,
       sum(tl)::numeric(20,2) AS amount_tl,
       sum(CASE WHEN currency='USD' THEN foreign_amount ELSE 0 END)::numeric(20,2) AS amount_usd,
       sum(CASE WHEN currency='EUR' THEN foreign_amount ELSE 0 END)::numeric(20,2) AS amount_eur,
       min(day) AS first_invoice_date, max(day) AS last_invoice_date
FROM nebim_trailing a JOIN dim_counterparty d ON d.side=a.side AND d.canonical_key=a.party_key
WHERE scope IN ('revenue','procurement') AND party_key NOT IN ('name:', 'name:<unknown>')
GROUP BY a.scope, a.party_key, d.display_name, a.business_bucket;

CREATE OR REPLACE VIEW v_top_suppliers_by_bucket AS
SELECT display_name AS supplier_name, business_bucket, row_count, amount_tl, amount_usd,
       amount_eur, first_invoice_date, last_invoice_date
FROM nebim_party_buckets WHERE scope='procurement';

CREATE OR REPLACE VIEW v_top_customers_by_bucket AS
SELECT display_name AS customer_name, business_bucket, row_count, amount_tl, amount_usd,
       amount_eur, first_invoice_date, last_invoice_date
FROM nebim_party_buckets WHERE scope='revenue';

-- One ranking rule for customer/supplier KPIs, trends and the monthly shift.
CREATE OR REPLACE VIEW nebim_concentration AS
WITH monthly AS (
    SELECT scope, date_trunc('month',day)::date AS month, party_key, sum(tl) AS amount
    FROM nebim_activity CROSS JOIN nebim_horizons
    WHERE scope IN ('revenue','procurement')
      AND day >= date_trunc('month', CASE WHEN side='sales' THEN revenue ELSE purchases END)
                 - interval '23 months'
    GROUP BY 1,2,3
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY scope,month ORDER BY amount DESC NULLS LAST,party_key) AS rk
    FROM monthly WHERE party_key NOT IN ('name:', 'name:<unknown>')
)
SELECT scope, to_char(month,'YYYY-MM') AS month,
       round(100 * sum(amount) FILTER (WHERE rk=1) / nullif(sum(amount),0),2) AS top_1_share_pct,
       round(100 * sum(amount) FILTER (WHERE rk<=3) / nullif(sum(amount),0),2) AS top_3_share_pct,
       round(100 * sum(amount) FILTER (WHERE rk<=10) / nullif(sum(amount),0),2) AS top_10_share_pct,
       sum(amount)::numeric(20,2) AS total_tl, count(*) AS active
FROM ranked GROUP BY scope,month;

CREATE OR REPLACE VIEW v_customer_concentration_trend AS
SELECT month, top_1_share_pct, top_3_share_pct, top_10_share_pct, total_tl, active AS active_customers
FROM nebim_concentration WHERE scope='revenue' ORDER BY month;

CREATE OR REPLACE VIEW v_procurement_concentration_trend AS
SELECT month, top_1_share_pct, top_3_share_pct, top_10_share_pct, total_tl, active AS active_suppliers
FROM nebim_concentration WHERE scope='procurement' ORDER BY month;

-- All revenue computations use the same signed contributions. Only sales can
-- contribute to gross. Either sheet can contribute a positive reduction.
CREATE OR REPLACE VIEW v_monthly_revenue_core AS
WITH monthly AS (
    SELECT date_trunc('month',day)::date AS month,
           sum(CASE WHEN business_bucket='core_product_sales' AND scope='revenue' THEN tl ELSE 0 END) AS core,
           sum(CASE WHEN business_bucket='core_product_sales' AND scope='revenue' AND currency='TRY' THEN foreign_amount ELSE 0 END) AS core_try,
           sum(CASE WHEN business_bucket='core_product_sales' AND scope='revenue' AND currency='USD' THEN foreign_amount ELSE 0 END) AS core_usd,
           sum(CASE WHEN business_bucket='core_product_sales' AND scope='revenue' AND currency='EUR' THEN foreign_amount ELSE 0 END) AS core_eur,
           sum(CASE WHEN business_bucket='outsourced_service_revenue' AND scope='revenue' THEN tl ELSE 0 END) AS fason,
           sum(CASE WHEN business_bucket='outsourced_service_revenue' AND scope='revenue' AND currency='USD' THEN foreign_amount ELSE 0 END) AS fason_usd,
           sum(CASE WHEN business_bucket='outsourced_service_revenue' AND scope='revenue' AND currency='EUR' THEN foreign_amount ELSE 0 END) AS fason_eur,
           sum(CASE WHEN scope='contra' THEN tl ELSE 0 END) AS contra,
           sum(CASE WHEN subtype='yarn_resale' THEN tl ELSE 0 END) AS resale
    FROM nebim_activity WHERE side='sales' OR scope='contra' GROUP BY 1
)
SELECT month, core::numeric(20,2) AS core_sales_tl, core_try::numeric(20,2) AS core_sales_try_d,
       core_usd::numeric(20,2) AS core_sales_usd, core_eur::numeric(20,2) AS core_sales_eur,
       fason::numeric(20,2) AS fason_revenue_tl, fason_usd::numeric(20,2) AS fason_revenue_usd,
       fason_eur::numeric(20,2) AS fason_revenue_eur, contra::numeric(20,2) AS total_contra_tl,
       (core+fason)::numeric(20,2) AS gross_revenue_tl,
       (core+fason-contra)::numeric(20,2) AS net_revenue_tl, resale::numeric(20,2) AS yarn_resale_tl
FROM monthly;

CREATE OR REPLACE VIEW nebim_party_stats AS
WITH amounts AS (
    SELECT scope, party_key, sum(tl) AS tl
    FROM nebim_trailing
    WHERE scope IN ('procurement','cost','revenue') AND party_key NOT IN ('name:', 'name:<unknown>')
    GROUP BY scope, party_key
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY scope ORDER BY tl DESC NULLS LAST, party_key) AS rk
    FROM amounts
)
SELECT scope, count(*)::int AS active, round(100 * sum(tl) FILTER (WHERE rk<=3) /
       nullif(sum(tl),0),2) AS top_three FROM ranked GROUP BY scope;

CREATE OR REPLACE VIEW v_revenue_kpis AS
WITH amounts AS (
    SELECT sum(tl) FILTER (WHERE scope='revenue') AS gross,
           sum(CASE WHEN scope='revenue' AND currency IN ('USD','EUR') THEN tl ELSE 0 END) AS fx,
           sum(CASE WHEN scope='contra' THEN tl ELSE 0 END) AS contra,
           sum(tl) FILTER (WHERE side='sales') AS sales_total
    FROM nebim_trailing
), periods AS (
    SELECT to_char(date_trunc('month',revenue)-interval '1 month','YYYY-MM') AS latest,
           to_char(date_trunc('month',revenue)-interval '2 months','YYYY-MM') AS prior
    FROM nebim_horizons
)
SELECT s.top_three AS top_3_customer_share_pct, round(100*fx/nullif(gross,0),2) AS fx_invoiced_share_pct,
       coalesce(s.active,0) AS active_customer_count,
       round(100*gross/nullif(sales_total,0),2) AS core_revenue_share_pct,
       round(100*contra/nullif(gross,0),2) AS contra_share_pct,
       round(l.top_3_share_pct-p.top_3_share_pct,1) AS top_3_share_delta_pp,
       round(l.top_3_share_pct,1) AS top_3_share_latest_pct,
       round(p.top_3_share_pct,1) AS top_3_share_prior_pct,
       latest AS latest_month, prior AS prior_month, gross AS core_total_12m_tl
FROM amounts CROSS JOIN periods
LEFT JOIN nebim_party_stats s ON s.scope='revenue'
LEFT JOIN v_customer_concentration_trend l ON l.month=latest
LEFT JOIN v_customer_concentration_trend p ON p.month=prior;

COMMENT ON VIEW v_revenue_kpis IS
'Trailing 12m. Both sheets contribute returns and discounts. Gross is core plus service revenue before contra.';

CREATE OR REPLACE VIEW v_procurement_kpis AS
WITH amounts AS (
    SELECT sum(tl) AS total,
           sum(CASE WHEN currency IN ('USD','EUR') THEN tl ELSE 0 END) AS fx,
           sum(CASE WHEN business_bucket='raw_material_yarn' THEN tl ELSE 0 END) AS yarn,
           sum(CASE WHEN business_bucket='raw_material_greige_fabric' THEN tl ELSE 0 END) AS greige
    FROM nebim_trailing WHERE scope='procurement'
), periods AS (
    SELECT (date_trunc('month',purchases)-interval '1 month')::date AS latest,
           (date_trunc('month',purchases)-interval '2 months')::date AS prior
    FROM nebim_horizons
), mover AS (
    SELECT l.business_bucket, l.amount_tl-p.amount_tl AS delta, p.amount_tl AS previous
    FROM v_monthly_procurement_by_bucket l JOIN v_monthly_procurement_by_bucket p USING (business_bucket)
    CROSS JOIN periods
    WHERE l.month=latest AND p.month=prior AND p.amount_tl<>0
    ORDER BY abs(l.amount_tl-p.amount_tl) DESC NULLS LAST, l.business_bucket LIMIT 1
)
SELECT s.top_three AS top_3_supplier_share_pct, round(100*fx/nullif(total,0),2) AS fx_invoiced_share_pct,
       coalesce(s.active,0) AS active_supplier_count, round(100*yarn/nullif(total,0),2) AS yarn_share_pct,
       round(100*greige/nullif(total,0),2) AS greige_share_pct, business_bucket AS biggest_mover_bucket,
       round(100*delta/nullif(previous,0),1) AS biggest_mover_pct, delta::numeric(20,2) AS biggest_mover_tl,
       to_char(latest,'YYYY-MM') AS latest_month, to_char(prior,'YYYY-MM') AS prior_month, total AS total_12m_tl
FROM amounts CROSS JOIN periods LEFT JOIN mover ON true
LEFT JOIN nebim_party_stats s ON s.scope='procurement';

CREATE OR REPLACE VIEW v_cost_kpis AS
WITH annual AS (
    SELECT sum(tl) FILTER (WHERE scope='cost') AS cost,
           sum(tl) FILTER (WHERE scope='revenue') AS gross,
           sum(CASE WHEN business_bucket='outsourced_processing' THEN tl ELSE 0 END) AS outsourced,
           sum(CASE WHEN business_bucket='maintenance_factory' THEN tl ELSE 0 END) AS maintenance
    FROM nebim_trailing
), periods AS (
    SELECT date_trunc('month',purchases) AS anchor FROM nebim_horizons
), totals AS (
    SELECT day>=anchor-interval '3 months' AS recent,
           100*sum(tl) FILTER (WHERE scope='cost') /
           nullif(sum(tl) FILTER (WHERE scope='revenue'),0) AS ratio
    FROM nebim_activity CROSS JOIN periods
    WHERE day>=anchor-interval '6 months' AND day<anchor GROUP BY 1
)
SELECT round(100*cost/nullif(gross,0),2) AS cost_share_of_revenue_pct,
       round(100*outsourced/nullif(cost,0),2) AS outsourced_processing_share_pct,
       coalesce(s.active,0) AS active_cost_supplier_count,
       round(100*maintenance/nullif(cost,0),2) AS maintenance_share_pct,
       round(cost/12,2) AS avg_monthly_cost_tl, round(r.ratio-p.ratio,1) AS cost_revenue_ratio_delta_pp,
       round(r.ratio,1) AS cost_revenue_ratio_recent_pct, round(p.ratio,1) AS cost_revenue_ratio_prior_pct,
       to_char(anchor-interval '3 months','YYYY-MM') AS recent_window_start,
       to_char(anchor-interval '1 month','YYYY-MM') AS recent_window_end,
       to_char(anchor-interval '6 months','YYYY-MM') AS prior_window_start,
       to_char(anchor-interval '4 months','YYYY-MM') AS prior_window_end,
       cost AS cost_total_12m_tl, gross AS revenue_total_12m_tl
FROM annual CROSS JOIN periods LEFT JOIN totals r ON r.recent LEFT JOIN totals p ON NOT p.recent
LEFT JOIN nebim_party_stats s ON s.scope='cost';

-- Both sides of contra use the revenue month, even when the purchase history
-- ends earlier. Reuse the three monthly series for the 12 overview cards.
CREATE OR REPLACE VIEW v_kpi_latest_month AS
WITH dates AS (
    SELECT (date_trunc('month',purchases)-interval '1 month')::date AS pm,
           (date_trunc('month',revenue)-interval '1 month')::date AS sm
    FROM nebim_horizons
), periods AS (
    SELECT pm,sm,lag_year,
           (pm-lag_year*interval '1 year')::date AS pmonth,
           (sm-lag_year*interval '1 year')::date AS smonth
    FROM dates CROSS JOIN (VALUES (0),(1)) offset_year(lag_year)
), cards AS (
    SELECT d.*, 'procurement' AS panel, k.*, a.amount_tl AS tl, a.amount_usd AS usd, a.amount_eur AS eur
    FROM periods d CROSS JOIN (VALUES
        (1,'total_procurement','Total procurement (raw materials)',NULL::text[]),
        (2,'yarn','Yarn purchases',ARRAY['raw_material_yarn']),
        (3,'chemical_dye','Chemical + Dye',ARRAY['raw_material_chemical','raw_material_dye']),
        (4,'greige','Greige fabric',ARRAY['raw_material_greige_fabric'])
    ) k(ord,key,label,buckets)
    LEFT JOIN v_monthly_procurement_by_bucket a
        ON a.month=d.pmonth AND (k.buckets IS NULL OR a.business_bucket=ANY(k.buckets))
    UNION ALL
    SELECT d.*, 'cost_structure', k.*, a.amount_tl, a.amount_usd, a.amount_eur
    FROM periods d CROSS JOIN (VALUES
        (1,'utilities','Utilities',ARRAY['utilities']),
        (2,'maintenance','Maintenance',ARRAY['maintenance_factory']),
        (3,'fason','FASON (outsourced processing)',ARRAY['outsourced_processing']),
        (4,'factory_overhead','Factory overhead',ARRAY['factory_overhead'])
    ) k(ord,key,label,buckets)
    LEFT JOIN v_monthly_cost_structure a ON a.month=d.pmonth AND a.business_bucket=ANY(k.buckets)
    UNION ALL
    SELECT d.*, 'revenue_reality', k.ord,k.key,k.label,NULL::text[],k.tl,k.usd,k.eur
    FROM periods d LEFT JOIN v_monthly_revenue_core a ON a.month=d.smonth
    CROSS JOIN LATERAL (VALUES
        (1,'core_sales','Core product sales (yarn resale excluded)',a.core_sales_tl,a.core_sales_usd,a.core_sales_eur),
        (2,'fason_revenue','FASON service revenue',a.fason_revenue_tl,a.fason_revenue_usd,a.fason_revenue_eur),
        (3,'net_revenue','Net revenue (after returns/discounts)',a.net_revenue_tl,0,0),
        (4,'contra_revenue','Total contra revenue (returns + discounts)',a.total_contra_tl,0,0)
    ) k(ord,key,label,tl,usd,eur)
), sums AS (
    SELECT panel,ord,key,label,pm,sm,
           coalesce(sum(tl) FILTER (WHERE lag_year=0),0)::numeric(20,2) AS current_tl,
           coalesce(sum(tl) FILTER (WHERE lag_year=1),0)::numeric(20,2) AS prior_tl,
           coalesce(sum(usd) FILTER (WHERE lag_year=0),0)::numeric(20,2) AS current_usd,
           coalesce(sum(usd) FILTER (WHERE lag_year=1),0)::numeric(20,2) AS prior_usd,
           coalesce(sum(eur) FILTER (WHERE lag_year=0),0)::numeric(20,2) AS current_eur,
           coalesce(sum(eur) FILTER (WHERE lag_year=1),0)::numeric(20,2) AS prior_eur
    FROM cards GROUP BY panel,ord,key,label,pm,sm
)
SELECT panel,ord AS display_order,key AS metric_key,label AS metric_label,
       current_tl,prior_tl,round(100*(current_tl-prior_tl)/nullif(prior_tl,0),1) AS yoy_pct_tl,
       current_usd,prior_usd,round(100*(current_usd-prior_usd)/nullif(prior_usd,0),1) AS yoy_pct_usd,
       current_eur,prior_eur,round(100*(current_eur-prior_eur)/nullif(prior_eur,0),1) AS yoy_pct_eur,
       pm AS purchase_latest_month, sm AS sales_latest_month
FROM sums ORDER BY panel,ord;

CREATE OR REPLACE VIEW v_contra_anomaly_detail AS
WITH bounds AS (
    SELECT (date_trunc('month', revenue)-interval '1 month')::date AS latest FROM nebim_horizons
), history AS (
    SELECT month, total_contra_tl, gross_revenue_tl,
           100*total_contra_tl/nullif(gross_revenue_tl,0) AS pct
    FROM v_monthly_revenue_core CROSS JOIN bounds
    WHERE month BETWEEN latest - interval '24 months' AND latest
), stats AS (
    -- Compare against the 24 preceding months, excluding the observation itself.
    SELECT (percentile_cont(0.5) WITHIN GROUP (ORDER BY pct))::numeric AS median,
           avg(pct) AS mean, min(pct) AS low, max(pct) AS high, count(pct)::int AS n
    FROM history CROSS JOIN bounds WHERE month<latest AND gross_revenue_tl>0
), lines AS (
    SELECT side,party_key,subtype,tl FROM nebim_activity CROSS JOIN bounds
    WHERE scope='contra' AND day>=latest AND day<latest+interval '1 month'
), split AS (
    SELECT coalesce(sum(tl) FILTER (WHERE side='purchase'),0) AS alis,
           coalesce(sum(tl) FILTER (WHERE side='sales'),0) AS satis,
           coalesce(sum(tl) FILTER (WHERE subtype='contra_revenue_return'),0) AS returns,
           coalesce(sum(tl) FILTER (WHERE subtype='contra_revenue_discount'),0) AS discounts
    FROM lines
), leader AS (
    SELECT d.display_name, CASE WHEN a.side='purchase' THEN 'ALIŞ' ELSE 'SATIŞ' END AS source,
           sum(tl) AS amount
    FROM lines a JOIN dim_counterparty d ON d.side=a.side AND d.canonical_key=a.party_key
    WHERE party_key NOT IN ('name:', 'name:<unknown>')
    GROUP BY a.side,party_key,d.display_name ORDER BY amount DESC NULLS LAST, a.side, party_key LIMIT 1
)
SELECT to_char(latest,'YYYY-MM') AS month_label, latest AS month_date,
       (alis+satis)::numeric(20,2) AS total_contra_tl, alis::numeric(20,2) AS alis_contra_tl,
       satis::numeric(20,2) AS satis_contra_tl, returns::numeric(20,2) AS returns_tl,
       discounts::numeric(20,2) AS discounts_tl, coalesce(gross_revenue_tl,0)::numeric(20,2) AS gross_revenue_tl,
       round(pct,2) AS contra_pct_of_gross, round(median,2) AS median_24m_pct,
       round(mean,2) AS mean_24m_pct,round(low,2) AS min_24m_pct,round(high,2) AS max_24m_pct,
       n AS history_sample_months, round(pct/nullif(median,0),2) AS ratio_to_median,
       display_name AS top_counterparty_name,source AS top_counterparty_source,
       amount::numeric(20,2) AS top_counterparty_tl,round(100*amount/nullif(alis+satis,0),1) AS top_counterparty_pct,
       CASE WHEN median>0 AND pct>=2.5*median THEN 'high'
            WHEN median>0 AND pct>=1.5*median THEN 'elevated'
            ELSE 'normal' END AS severity
FROM bounds CROSS JOIN split CROSS JOIN stats LEFT JOIN history ON month=latest LEFT JOIN leader ON true;


-- The legacy other-FX field has no currency dimension. Return NULL for mixed
-- units. The primary TL total and by-currency TL breakdown still cover them.
CREATE OR REPLACE VIEW v_monthly_procurement_by_bucket AS
SELECT date_trunc('month',day)::date AS month,business_bucket,count(*) AS row_count,
       sum(tl)::numeric(20,2) AS amount_tl,
       sum(CASE WHEN currency='TRY' THEN foreign_amount ELSE 0 END)::numeric(20,2) AS amount_try_d,
       sum(CASE WHEN currency='USD' THEN foreign_amount ELSE 0 END)::numeric(20,2) AS amount_usd,
       sum(CASE WHEN currency='EUR' THEN foreign_amount ELSE 0 END)::numeric(20,2) AS amount_eur,
       (CASE WHEN count(DISTINCT currency) FILTER (WHERE currency NOT IN ('TRY','USD','EUR')) <= 1
             THEN sum(CASE WHEN currency NOT IN ('TRY','USD','EUR') THEN foreign_amount ELSE 0 END)
        END)::numeric(20,2) AS amount_other_fx,
       count(*) FILTER (WHERE currency='USD') AS rows_usd_invoiced,
       count(*) FILTER (WHERE currency='EUR') AS rows_eur_invoiced
FROM nebim_activity WHERE scope='procurement' GROUP BY 1,2;

-- Keep the four existing signal keys. Missing history is explicitly unknown.
CREATE OR REPLACE VIEW v_overview_signals AS
WITH signals AS (
    SELECT 1 AS display_order, 'customer_concentration' AS signal_key,
           CASE WHEN top_3_share_latest_pct IS NULL THEN 'info'
                WHEN top_3_share_delta_pp>=5 OR top_3_share_latest_pct>=40 THEN 'critical'
                WHEN top_3_share_delta_pp>=2 OR top_3_share_latest_pct>=33 THEN 'warning'
                ELSE 'ok' END AS severity,
           'Customer concentration' AS title,
           'Top 3 share ' || coalesce(top_3_share_latest_pct::text || '%','—')
               || coalesce(' (' || CASE WHEN top_3_share_delta_pp>=0 THEN '+' ELSE '' END
                           || top_3_share_delta_pp::text || 'pp)','') AS metric_text,
           CASE WHEN top_3_share_latest_pct IS NULL THEN 'No eligible revenue in the reference month'
                WHEN top_3_share_delta_pp>=2 THEN 'Concentration shifted upward'
                WHEN top_3_share_latest_pct>=33 THEN 'At or above the 33% watch threshold'
                ELSE 'Within normal range' END AS why_text
    FROM v_revenue_kpis
    UNION ALL
    SELECT 2,'procurement_concentration',
           CASE WHEN top_3_supplier_share_pct IS NULL THEN 'info'
                WHEN top_3_supplier_share_pct>=50 THEN 'critical'
                WHEN top_3_supplier_share_pct>=33 THEN 'warning' ELSE 'ok' END,
           'Procurement concentration','Top 3 share ' || coalesce(top_3_supplier_share_pct::text || '%','—'),
           CASE WHEN top_3_supplier_share_pct IS NULL THEN 'No eligible purchases'
                WHEN top_3_supplier_share_pct>=33 THEN 'Concentrated supplier base'
                ELSE 'Below the 33% watch threshold' END
    FROM v_procurement_kpis
    UNION ALL
    SELECT 3,'contra_revenue',
           CASE WHEN contra_share_pct IS NULL THEN 'info'
                WHEN contra_share_pct>=10 THEN 'critical'
                WHEN contra_share_pct>=5 THEN 'warning' ELSE 'ok' END,
           'Contra revenue','Contra / gross (12m) ' || coalesce(contra_share_pct::text || '%','—'),
           CASE WHEN contra_share_pct IS NULL THEN 'No gross revenue for comparison'
                WHEN contra_share_pct>=10 THEN 'At or above the 10% critical level'
                WHEN contra_share_pct>=5 THEN 'At or above the 5% watch threshold'
                ELSE 'Within normal range' END
    FROM v_revenue_kpis
    UNION ALL
    SELECT 4,'margin_trend',
           CASE WHEN cost_revenue_ratio_delta_pp IS NULL THEN 'info'
                WHEN cost_revenue_ratio_delta_pp>=2 THEN 'critical'
                WHEN cost_revenue_ratio_delta_pp>=1 THEN 'warning' ELSE 'ok' END,
           'Operating cost trend',
           'Cost/revenue ' || coalesce(CASE WHEN cost_revenue_ratio_delta_pp>=0 THEN '+' ELSE '' END
               || cost_revenue_ratio_delta_pp::text || 'pp','—'),
           CASE WHEN cost_revenue_ratio_delta_pp IS NULL THEN 'Insufficient history'
                WHEN cost_revenue_ratio_delta_pp>=1 THEN 'Selected costs rose relative to gross revenue'
                WHEN cost_revenue_ratio_delta_pp<=-1 THEN 'Selected costs fell relative to gross revenue'
                ELSE 'Stable cost ratio' END
    FROM v_cost_kpis
)
SELECT * FROM signals ORDER BY display_order;

COMMIT;
