-- Fresh Operations database only. Stop before any later DDL if 009 already exists.
\set ON_ERROR_STOP on
\ir ../migrations/009_nebim_foundation.sql
\ir ../migrations/010_gold_views_operations.sql
\ir ../migrations/011_contra_anomaly_view.sql
\ir ../migrations/012_dim_counterparty.sql
\ir ../migrations/013_dim_counterparty_perf.sql
\ir ../migrations/014_dim_counterparty_mv.sql
\ir ../migrations/015_v_top_suppliers_enriched.sql
\ir ../migrations/016_v_procurement_kpis.sql
\ir ../migrations/016b_v_procurement_kpis_fix.sql
\ir ../migrations/017_v_concentration_trend.sql
\ir ../migrations/018_v_currency_mix.sql
\ir ../migrations/019_v_top_customers_enriched.sql
\ir ../migrations/020_v_revenue_kpis.sql
\ir ../migrations/020b_v_revenue_kpis_fix.sql
\ir ../migrations/021_v_customer_concentration_trend.sql
\ir ../migrations/022_v_top_cost_suppliers.sql
\ir ../migrations/023_v_cost_kpis.sql
\ir ../migrations/024_rescope_procurement_to_raw_materials.sql
\ir ../migrations/025_v_cost_movers.sql
\ir ../migrations/026_v_overview_signals.sql
\ir ../migrations/035_nebim_lineage.sql
\ir ../migrations/036_nebim_reporting.sql
\ir ../migrations/037_nebim_bronze_audit.sql
