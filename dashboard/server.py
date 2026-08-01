"""
dashboard/server.py — Rayon Intelligence FastAPI backend

Run:
    uvicorn dashboard.server:app --port 8000 --reload
"""

import os
import threading as _threading
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

import psycopg2
from typing import Optional
from psycopg2.pool import ThreadedConnectionPool
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

load_dotenv(override=True)  # override existing empty env vars from .env

DB_URL = os.environ.get("RAYON_DATABASE_URL") or os.environ.get("DATABASE_URL", "")
STATIC_DIR = Path(__file__).parent / "static"

# ── Live CNY/USD rate with 1-hour in-process cache ───────────────────────────
_rate_cache: dict = {"rate": None, "date": None, "fetched_at": None}
_RATE_FALLBACK = float(os.getenv("RMB_USD_RATE", "0.138"))


def get_rmb_usd_rate() -> tuple[float, str | None]:
    """Return (rate, rate_date). Refreshes at most once per hour."""
    import logging
    log = logging.getLogger(__name__)
    now = datetime.now(timezone.utc)
    cached = _rate_cache
    if cached["fetched_at"] and (now - cached["fetched_at"]).total_seconds() < 3600:
        return cached["rate"], cached["date"]
    try:
        resp = requests.get(
            "https://api.frankfurter.app/latest?from=CNY&to=USD",
            timeout=5,
        )
        data = resp.json()
        rate = float(data["rates"]["USD"])
        date_str = data.get("date")
        _rate_cache.update({"rate": rate, "date": date_str, "fetched_at": now})
        return rate, date_str
    except Exception as exc:
        log.warning("Could not fetch live CNY/USD rate (%s) — using fallback %.4f", exc, _RATE_FALLBACK)
        _rate_cache.update({"rate": _RATE_FALLBACK, "date": None, "fetched_at": now})
        return _RATE_FALLBACK, None

# Turkish display labels for auto-signal texts
MATERIAL_LABELS = {
    "polyester_staple_fiber": "PSF (Polyester Elyaf)",
    "polyester_fdy":          "Polyester FDY",
    "polyester_poy":          "Polyester POY",
    "polyester_dty":          "Polyester DTY",
    "polyester_yarn":         "Polyester İplik",
    "pta":                    "PTA",
    "cotton_lint":            "Pamuk (Ham)",
    "cotton_yarn":            "Pamuk İpliği",
    "polyamide_fdy":          "Naylon FDY (PA6)",
    "pa6_chip":               "PA6 Chip",
    "pa66_chip":              "PA66 Chip",
    "rayon_yarn":             "Rayon İpliği",
    "adipic_acid":            "Adipik Asit",
}

app = FastAPI(title="Rayon Intelligence API", docs_url="/api/docs")


@app.middleware("http")
async def add_no_cache_headers(request, call_next):
    response = await call_next(request)
    path = str(request.url.path)
    if path.endswith((".js", ".css", ".html")):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# === Connection pool (M2.2.6) ===
# Pool is initialized lazily on first request to avoid blocking module import
# if Railway is briefly unreachable, and pre-warmed in the background at
# startup (see _warm_pool) so the first page load does not pay for it.
#
# WHY minconn MATTERS HERE: psycopg2's AbstractConnectionPool opens new
# connections *while holding the pool lock*, so connection setup is serialized.
# The dashboard fires ~7 requests in one burst on first paint; with minconn=1
# that burst opened 6 connections one after another at ~1.3s each (TLS + auth
# to Railway), and every one of those requests blocked until the last was
# ready — measured ~10.5s to first KPI even though each query answers in
# ~250ms. Opening them up front, off the request path, is the actual fix.
_pool: ThreadedConnectionPool | None = None
_pool_lock = _threading.Lock()

# maxconn must cover the worst case: every in-flight request now holds ONE
# connection for its whole duration (see with_shared_conn), not one per query.
# Uvicorn's sync threadpool is the real concurrency bound, so keep this at or
# above the number of requests the dashboard fires in a burst (~10 on the
# Operations tab).
_POOL_MAX = int(os.getenv("RAYON_DB_POOL_MAX", "16"))
_POOL_MIN = int(os.getenv("RAYON_DB_POOL_MIN", "8"))

# Without these a single slow query pins a pool slot forever and a dead
# Railway connection blocks the request instead of failing fast.
_CONNECT_TIMEOUT = int(os.getenv("RAYON_DB_CONNECT_TIMEOUT", "8"))
_STATEMENT_TIMEOUT_MS = int(os.getenv("RAYON_DB_STATEMENT_TIMEOUT_MS", "20000"))


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        # Double-checked under a lock: two concurrent first requests would
        # otherwise each build a pool and one would be orphaned (leaking its
        # minconn connections).
        with _pool_lock:
            if _pool is None:
                if not DB_URL:
                    raise RuntimeError(
                        "RAYON_DATABASE_URL is not set. The dashboard reads the "
                        "Ana DB only — see docs/DATABASE_CONVENTIONS.md."
                    )
                _pool = ThreadedConnectionPool(
                    minconn=_POOL_MIN,
                    maxconn=_POOL_MAX,
                    dsn=DB_URL,
                    connect_timeout=_CONNECT_TIMEOUT,
                    options=f"-c statement_timeout={_STATEMENT_TIMEOUT_MS}",
                )
    return _pool


class _PooledConn:
    """Context manager that borrows a connection from the pool and returns it.

    On exception inside the `with` block we still return the connection to
    the pool but mark it for rollback so a poisoned transaction does not
    leak to the next caller.
    """

    def __init__(self) -> None:
        self.pool = _get_pool()
        self.conn = None

    def __enter__(self):
        self.conn = self.pool.getconn()
        # M2.2.6b: autocommit avoids implicit BEGIN/COMMIT round-trip per query.
        # The dashboard is read-only, so per-statement autocommit is safe and
        # eliminates ~700ms per query against Railway's high-latency network.
        if not self.conn.autocommit:
            self.conn.autocommit = True
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if self.conn is None:
            return
        # In autocommit mode there is no open transaction to commit or roll
        # back. We just return the connection to the pool — unless it died.
        # Railway drops idle connections; handing a closed/broken one to the
        # next caller turns one transient failure into a run of them.
        broken = self.conn.closed != 0
        if not broken and exc_type is not None:
            # A failed statement can leave the session unusable (e.g. the
            # server terminated it). Cheap probe; discard if it does not answer.
            try:
                with self.conn.cursor() as cur:
                    cur.execute("SELECT 1")
            except Exception:
                broken = True
        self.pool.putconn(self.conn, close=broken)
        self.conn = None


def _conn():
    return _PooledConn()


@app.on_event("startup")
def _warm_pool() -> None:
    """Open the pool off the request path, in a daemon thread.

    Startup must not block (and must not crash the process) if Railway is
    briefly unreachable — on failure the pool is reset so the normal lazy path
    retries on the next request.
    """
    def _warm() -> None:
        global _pool
        import logging
        log = logging.getLogger(__name__)
        try:
            _get_pool()
            log.info("DB pool pre-warmed (minconn=%d, maxconn=%d)", _POOL_MIN, _POOL_MAX)
        except Exception as exc:
            log.warning("DB pool pre-warm failed (%s) — will retry lazily", exc)
            with _pool_lock:
                _pool = None

    _threading.Thread(target=_warm, name="db-pool-warm", daemon=True).start()


@app.on_event("shutdown")
def _close_pool() -> None:
    global _pool
    if _pool is not None:
        try:
            _pool.closeall()
        except Exception:
            pass
        _pool = None


# === Thread-local connection sharing (M2.2.6c) ===
# Endpoints that issue many queries can borrow a single pool connection at
# entry and bind it to a thread-local. _rows() then reuses that connection
# for the duration of the request, avoiding pool getconn/putconn overhead
# per query (~200ms each against Railway US-West).
_request_conn = _threading.local()


def _begin_shared_conn():
    """Borrow a pool connection and bind it to thread-local. Returns the
    holder so the caller can release it with _end_shared_conn()."""
    holder = _PooledConn()
    conn = holder.__enter__()
    _request_conn.conn = conn
    return holder


def _end_shared_conn(holder, exc_type=None, exc=None, tb=None):
    """Release a connection borrowed by _begin_shared_conn()."""
    _request_conn.conn = None
    if holder is not None:
        holder.__exit__(exc_type, exc, tb)


def with_shared_conn(fn):
    """Decorator: borrow one pooled connection for the whole endpoint.

    Use on endpoints that issue many sequential queries (e.g. counterparty_detail
    with 11 queries). The body is unchanged — _rows() automatically reuses the
    bound connection via thread-local.
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        holder = _begin_shared_conn()
        try:
            return fn(*args, **kwargs)
        except BaseException as exc:
            # Pass the exception through so __exit__ health-probes the
            # connection before returning it: a statement that failed may have
            # left the session unusable for the next request.
            _end_shared_conn(holder, type(exc), exc, exc.__traceback__)
            holder = None
            raise
        finally:
            if holder is not None:
                _end_shared_conn(holder)
    return wrapper


def _rows(sql: str, params=None) -> list[dict]:
    # M2.2.6c — if an endpoint has bound a shared connection via
    # _begin_shared_conn() (typically through the @with_shared_conn decorator),
    # reuse it for this query. This avoids pool getconn/putconn round-trip
    # per call (~200ms each against Railway US-West).
    shared = getattr(_request_conn, "conn", None)
    if shared is not None:
        with shared.cursor() as cur:
            cur.execute(sql, params or [])
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute(sql, params or [])
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _one(sql: str, params=None):
    rows = _rows(sql, params)
    return rows[0] if rows else {}


# ── /api/stats ─────────────────────────────────────────────────────────────────

@app.get("/api/stats")
@with_shared_conn
def stats():
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

    # Six independent scalar lookups over four tables. They used to be six
    # statements, i.e. six network round-trips to Railway (~250ms each) to
    # produce eleven numbers — that latency, not query cost, was what made the
    # header KPIs take seconds to appear. Postgres evaluates the CTEs and
    # scalar subqueries below in one pass; the results are unchanged.
    row = _one(
        """
        WITH poly AS (
            SELECT price::float     AS price_rmb,
                   price_usd::float AS price_usd,
                   change_7d::float AS change_7d
            FROM price_metrics_daily
            WHERE material = 'polyester_fdy' AND frequency = 'daily'
            ORDER BY metric_date DESC LIMIT 1
        ),
        pta AS (
            SELECT momentum_score::float AS momentum
            FROM price_metrics_daily
            WHERE material = 'pta' AND frequency = 'daily'
            ORDER BY metric_date DESC LIMIT 1
        ),
        hs AS (
            SELECT to_char(period,'YYYY-MM')     AS period,
                   (SUM(value_usd)/1e6)::float   AS value_mn
            FROM trade_flows
            WHERE hs_code = '5407' AND flow_direction = 'export'
              AND partner_country IS NOT NULL
              AND period = (SELECT MAX(period) FROM trade_flows
                            WHERE hs_code='5407' AND flow_direction='export')
            GROUP BY period
        )
        SELECT
            (SELECT COUNT(*)::int FROM market_signals
              WHERE detected_at >= %(cutoff)s)                       AS signal_count,
            (SELECT COUNT(*)::int FROM entities
              WHERE category = 'competitor')                          AS competitor_count,
            (SELECT COUNT(*)::int FROM price_intelligence_signals
              WHERE signal_date >= NOW() - INTERVAL '7 days'
                AND suppressed = FALSE)                               AS price_signals_active,
            (SELECT price_rmb FROM poly)                              AS price_rmb,
            (SELECT price_usd FROM poly)                              AS price_usd,
            (SELECT change_7d FROM poly)                              AS change_7d,
            (SELECT period   FROM hs)                                 AS hs_period,
            (SELECT value_mn FROM hs)                                 AS hs_value_mn,
            (SELECT momentum FROM pta)                                AS pta_momentum
        """,
        {"cutoff": cutoff},
    )

    signal_count         = row.get("signal_count") or 0
    competitor_count     = row.get("competitor_count") or 0
    price_signals_active = row.get("price_signals_active") or 0
    latest_poly = {
        "price_rmb": row.get("price_rmb"),
        "price_usd": row.get("price_usd"),
        "change_7d": row.get("change_7d"),
    }
    hs5407_export = {
        "period":   row.get("hs_period"),
        "value_mn": row.get("hs_value_mn"),
    }
    pta_momentum = row.get("pta_momentum")
    if pta_momentum is not None:
        if pta_momentum > 0.1:   polyester_pressure = "rising"
        elif pta_momentum < -0.1: polyester_pressure = "falling"
        else:                     polyester_pressure = "stable"
    else:
        polyester_pressure = None

    rate, rate_date = get_rmb_usd_rate()
    return {
        "signal_count_30d":    signal_count,
        "competitor_count":    competitor_count,
        "polyester_price_rmb": latest_poly.get("price_rmb"),
        "polyester_price_usd": latest_poly.get("price_usd"),
        "polyester_change_7d": latest_poly.get("change_7d"),
        "hs5407_export_mn":    hs5407_export.get("value_mn"),
        "hs5407_period":       hs5407_export.get("period"),
        "rmb_usd_rate":        rate,
        "rmb_usd_rate_date":   rate_date,
        "price_signals_active": price_signals_active,
        "polyester_pressure":   polyester_pressure,
    }


# ── /api/signals ───────────────────────────────────────────────────────────────

@app.get("/api/signals")
def signals(
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(200, ge=1, le=500),
    min_impact: int = Query(30, ge=0, le=100),  # Phase E P0-D.4: lowered from 50
    category: str = Query("all"),
    horizon: str = Query("all"),
    action: str = Query("all"),
    exclude_critical: bool = Query(False),
    view_all: bool = Query(False),
):
    # Server-side floor: never serve below impact=60 unless view_all is explicitly requested
    if not view_all:
        min_impact = max(min_impact, 30)  # Phase E P0-D.4: lowered from 50

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conditions = ["ms.detected_at >= %s"]
    params: list = [cutoff]

    conditions.append("ms.impact_score >= %s")
    params.append(min_impact)

    if category != "all":
        conditions.append("ms.signal_category = %s")
        params.append(category)
    if horizon != "all":
        conditions.append("ms.time_horizon = %s")
        params.append(horizon)
    if action != "all":
        conditions.append("ms.action_tag = %s")
        params.append(action)

    # Exclude signals already shown in the Critical panel (impact≥80 within last 7 days)
    if exclude_critical:
        conditions.append(
            "(ms.impact_score < 80 OR ms.detected_at < NOW() - INTERVAL '7 days')"
        )

    where = " AND ".join(conditions)
    sql = f"""
        SELECT * FROM (
            SELECT DISTINCT ON (COALESCE(ms.source_id::text, ms.id::text))
                   ms.signal_type, ms.severity, ms.title,
                   ms.body            AS summary,
                   ms.source_table,
                   ms.source_url,
                   to_char(ms.detected_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') AS detected_at,
                   ms.impact_score,
                   ms.time_horizon,
                   ms.action_tag,
                   ms.signal_category,
                   ms.signal_priority_profile,
                   ms.entity_name,
                   ms.entity_role,
                   ms.commercial_exposure_type,
                   ms.rayon_why_it_matters,
                   ms.affected_business_line,
                   ms.affected_material_family,
                   ms.material_form,
                   ms.theme,
                   ms.affected_products,
                   ms.rayon_relevance,
                   c.name AS company_name
            FROM market_signals ms
            LEFT JOIN entities c ON ms.entity_id = c.id
            WHERE {where}
            ORDER BY COALESCE(ms.source_id::text, ms.id::text),
                     ms.impact_score DESC NULLS LAST, ms.detected_at DESC
        ) dedup
        ORDER BY detected_at DESC, impact_score DESC NULLS LAST
        LIMIT %s
    """
    params.append(limit)
    return _rows(sql, params)


# ── /api/signal_stats ──────────────────────────────────────────────────────────

@app.get("/api/signal_stats")
@with_shared_conn
def signal_stats():
    cutoff_7d  = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    cutoff_30d = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

    # All counts use DISTINCT source_id to match the deduplication in /api/signals.
    #
    # These were five separate statements over the same table. Against Railway
    # each one costs a full network round-trip (~250ms), so the endpoint spent
    # ~1.3s waiting on the wire to compute five numbers from one scan. FILTER
    # gives identical results in a single round-trip.
    counts = _one(
        """SELECT
               COUNT(DISTINCT source_id) FILTER (
                   WHERE detected_at >= %(c7)s  AND impact_score >= 60
               )::int AS high_impact_7d,
               COUNT(DISTINCT source_id) FILTER (
                   WHERE detected_at >= %(c7)s  AND impact_score >= 80
               )::int AS critical_count,
               COUNT(DISTINCT source_id) FILTER (
                   WHERE detected_at >= %(c30)s AND signal_category = 'COST_IMPACT'
               )::int AS cost_pressure_count,
               COUNT(DISTINCT source_id) FILTER (
                   WHERE detected_at >= %(c30)s AND action_tag = 'RISK'
               )::int AS risk_count,
               COUNT(DISTINCT source_id) FILTER (
                   WHERE detected_at >= %(c30)s AND action_tag = 'OPPORTUNITY'
               )::int AS opportunity_count
           FROM market_signals
           WHERE detected_at >= %(c30)s""",
        {"c7": cutoff_7d, "c30": cutoff_30d},
    )
    high_impact_7d      = counts.get("high_impact_7d") or 0
    critical_count      = counts.get("critical_count") or 0
    cost_pressure_count = counts.get("cost_pressure_count") or 0
    risk_count          = counts.get("risk_count") or 0
    opportunity_count   = counts.get("opportunity_count") or 0

    # Two more scans of the same table, two more round-trips. Aggregate both
    # into one statement and let Postgres return them as JSON. Ordering is
    # preserved inside each json_agg by its own ORDER BY.
    grouped = _one(
        """
        WITH scoped AS (
            SELECT source_id, theme, signal_category
            FROM market_signals
            WHERE detected_at >= %(c30)s
        ),
        themes AS (
            SELECT theme, COUNT(DISTINCT source_id)::int AS count
            FROM scoped WHERE theme IS NOT NULL
            GROUP BY theme ORDER BY count DESC LIMIT 5
        ),
        cats AS (
            SELECT signal_category, COUNT(DISTINCT source_id)::int AS count
            FROM scoped WHERE signal_category IS NOT NULL
            GROUP BY signal_category ORDER BY count DESC
        )
        SELECT
            COALESCE((SELECT json_agg(json_build_object('theme', theme, 'count', count))
                      FROM themes), '[]'::json)                       AS top_themes,
            COALESCE((SELECT json_object_agg(signal_category, count)
                      FROM cats), '{}'::json)                         AS category_breakdown
        """,
        {"c30": cutoff_30d},
    )
    top_themes         = grouped.get("top_themes") or []
    category_breakdown = grouped.get("category_breakdown") or {}

    return {
        "high_impact_7d":       high_impact_7d,
        "critical_count":       critical_count,
        "cost_pressure_count":  cost_pressure_count,
        "risk_count":           risk_count,
        "opportunity_count":    opportunity_count,
        "top_themes":           top_themes,
        "category_breakdown":   category_breakdown,
    }


# ── /api/prices ────────────────────────────────────────────────────────────────

@app.get("/api/prices")
@with_shared_conn
def prices():
    """
    Query price_metrics_daily (gold layer) for all daily-frequency materials.
    Joins dim_material for family, material_form, and Turkey lag estimates.
    Returns JSON:
      {
        meta: { rmb_usd_rate, rate_date },
        <material>: {
          meta: { family, material_form, lag_min_weeks, lag_max_weeks },
          latest: { price, price_usd, change_1d/7d/30d, confidence_tier,
                    momentum_score, divergence_score, ... },
          series: [{date, price, price_usd, ma7, ma30, normalized_idx}]
        }
      }
    """
    rate, rate_date = get_rmb_usd_rate()

    # Fetch dim_material for lag + family metadata
    dim_rows = _rows(
        "SELECT slug, family, material_form, lag_min_weeks, lag_max_weeks FROM dim_material"
    )
    dim_mat = {r["slug"]: r for r in dim_rows}

    rows = _rows("""
        SELECT material,
               to_char(metric_date, 'YYYY-MM-DD') AS metric_date,
               price::float,
               price_usd::float,
               change_1d::float,
               change_7d::float,
               change_30d::float,
               ma7::float,
               ma30::float,
               volatility_7d::float,
               normalized_idx::float,
               trend_direction,
               data_points,
               confidence_level,
               confidence_tier,
               momentum_score::float,
               divergence_score::float
        FROM price_metrics_daily
        WHERE frequency = 'daily'
          AND metric_date >= NOW() - INTERVAL '90 days'
        ORDER BY material, metric_date
    """)

    grouped: dict = {
        "meta": {"rmb_usd_rate": rate, "rate_date": rate_date},
    }
    for r in rows:
        m = r["material"]
        dm = dim_mat.get(m, {})
        if m not in grouped:
            grouped[m] = {
                "latest": None,
                "series": [],
                "meta": {
                    "family":        dm.get("family"),
                    "material_form": dm.get("material_form"),
                    "lag_min_weeks": dm.get("lag_min_weeks"),
                    "lag_max_weeks": dm.get("lag_max_weeks"),
                },
            }
        grouped[m]["series"].append({
            "date":           r["metric_date"],
            "price":          r["price"],
            "price_usd":      r["price_usd"],
            "ma7":            r["ma7"],
            "ma30":           r["ma30"],
            "normalized_idx": r["normalized_idx"],
        })
        grouped[m]["latest"] = {
            "price":            r["price"],
            "price_usd":        r["price_usd"],
            "change_1d":        r["change_1d"],
            "change_7d":        r["change_7d"],
            "change_30d":       r["change_30d"],
            "volatility_7d":    r["volatility_7d"],
            "trend_direction":  r["trend_direction"],
            "data_points":      r["data_points"],
            "confidence_level": r["confidence_level"],
            "confidence_tier":  r["confidence_tier"],
            "momentum_score":   r["momentum_score"],
            "divergence_score": r["divergence_score"],
        }

    return grouped


# ── /api/price_intelligence_signals ───────────────────────────────────────────

@app.get("/api/price_intelligence_signals")
def price_intelligence_signals_endpoint():
    """
    Return active price signals from price_intelligence_signals (Etap 1D output).
    Ordered by severity (critical→high→medium→low), then signal_date DESC.
    """
    return _rows("""
        SELECT
            id,
            signal_date::text        AS signal_date,
            signal_type,
            chain,
            material_slug,
            upstream_slug,
            downstream_slug,
            severity,
            time_horizon,
            confidence_tier,
            value_pct::float         AS value_pct,
            explanation,
            business_implication,
            turkey_lag_min,
            turkey_lag_max,
            suppressed
        FROM v_active_signals
        ORDER BY
            CASE severity
                WHEN 'critical' THEN 1
                WHEN 'high'     THEN 2
                WHEN 'medium'   THEN 3
                ELSE 4
            END,
            signal_date DESC
    """)


# ── /api/price_signals ─────────────────────────────────────────────────────────

@app.get("/api/price_signals")
def price_signals_auto():
    """
    Compute auto-signals from the latest price_metrics_daily row per material.
    Rules:
      - change_7d > +3%  → rise warning
      - change_7d < -3%  → drop warning
      - volatility_7d > 2× average → volatility info
      - polyamide_fdy/polyester_fdy spread change > ±5% vs 30d ago → spread info
    Skips materials with < 7 data points (insufficient series).
    """
    # Latest row per daily material with confidence metadata
    latest = _rows("""
        SELECT DISTINCT ON (material)
            material,
            price::float         AS price,
            change_7d::float     AS change_7d,
            change_30d::float    AS change_30d,
            volatility_7d::float AS volatility_7d,
            trend_direction,
            data_points,
            confidence_level
        FROM price_metrics_daily
        WHERE frequency = 'daily'
        ORDER BY material, metric_date DESC
    """)

    # Split into eligible (high/medium confidence, change_7d present) and suppressed
    eligible   = [
        r for r in latest
        if r.get("confidence_level") in ("high", "medium")
        and r.get("change_7d") is not None
    ]
    suppressed_count = len(latest) - len(eligible)

    # Average volatility across eligible materials only
    vols    = [r["volatility_7d"] for r in eligible if r["volatility_7d"] is not None]
    avg_vol = sum(vols) / len(vols) if vols else None

    by_mat  = {r["material"]: r for r in latest}
    signals = []

    for r in eligible:
        mat   = r["material"]
        label = MATERIAL_LABELS.get(mat, mat)
        c7    = r["change_7d"]
        vol   = r["volatility_7d"]

        if c7 > 3:
            signals.append({
                "material": mat, "type": "rise", "severity": "warning",
                "text": f"{label} 7 günde +{c7:.1f}% yükseldi",
            })
        elif c7 < -3:
            signals.append({
                "material": mat, "type": "drop", "severity": "warning",
                "text": f"{label} 7 günde {c7:.1f}% geriledi",
            })

        if vol is not None and avg_vol and avg_vol > 0 and vol > 2 * avg_vol:
            signals.append({
                "material": mat, "type": "volatility", "severity": "info",
                "text": f"{label} yüksek volatilite (7G σ={vol:.1f})",
            })

    # Spread signal: polyamide_fdy / polyester_fdy ratio vs 30d ago
    # Requires high/medium confidence on both legs and change_30d available
    pa = by_mat.get("polyamide_fdy")
    pf = by_mat.get("polyester_fdy")
    if (pa and pf
            and pa.get("confidence_level") in ("high", "medium")
            and pf.get("confidence_level") in ("high", "medium")
            and pa.get("price") and pf.get("price") and pf["price"] != 0
            and pa.get("change_30d") is not None
            and pf.get("change_30d") is not None):
        ratio_now  = pa["price"] / pf["price"]
        pa_30d     = pa["price"] / (1 + pa["change_30d"] / 100)
        poly_30d   = pf["price"] / (1 + pf["change_30d"] / 100)
        if poly_30d != 0:
            ratio_30d  = pa_30d / poly_30d
            spread_chg = (ratio_now - ratio_30d) / ratio_30d * 100
            if abs(spread_chg) > 5:
                direction = "genişledi" if spread_chg > 0 else "daraldı"
                signals.append({
                    "material": "polyamide_fdy/polyester_fdy",
                    "type": "spread", "severity": "info",
                    "text": (f"Naylon/Polyester FDY fiyat makası {direction} "
                             f"({spread_chg:+.1f}%)"),
                })

    return {
        "signals":           signals,
        "suppressed":        suppressed_count,
        "suppressed_reason": "Insufficient data (confidence: low or minimal)",
    }


# ── /api/exports ───────────────────────────────────────────────────────────────

@app.get("/api/exports")
@with_shared_conn
def exports(
    hs_code: str = Query("5407"),
    months: int = Query(12, ge=1, le=60),
):
    """Export Intelligence endpoint - reads pre-computed mv_export_metrics_monthly.

    Response shape (backward compatible + extended in Phase X1 Step 4):
      - kpi:               core metrics for the selected HS code (incl. yoy_pct,
                            $/kg, business_line, tier, relevance_note)
      - top_destinations:  top 10 partner countries for latest month
                            (trade_flows direct - MV has no partner detail)
      - trend:             legacy hardcoded 5407+6006 trend (back compat)
      - selected_hs_trend: detailed trend for selected hs_code with 3M rolling
      - all_hs_summary:    latest-month snapshot of all 9 mapped HS codes
    """
    cutoff_period = (
        datetime.now() - timedelta(days=months * 30)
    ).strftime("%Y-%m-01")

    # Top 10 destinations (latest month, partner detail from trade_flows)
    top_dest = _rows(
        """SELECT partner_country AS country,
                  (SUM(value_usd)/1e6)::float AS value_mn
           FROM trade_flows
           WHERE hs_code = %s AND flow_direction = 'export'
             AND partner_country IS NOT NULL
             AND period = (SELECT MAX(period) FROM trade_flows
                           WHERE hs_code=%s AND flow_direction='export')
           GROUP BY partner_country
           ORDER BY value_mn DESC LIMIT 10""",
        [hs_code, hs_code],
    )

    # Legacy trend for HS 5407 + 6006 (backward compat for current frontend)
    trend_rows = _rows(
        """SELECT hs_code,
                  to_char(period,'YYYY-MM') AS period,
                  (total_value_usd/1e6)::float AS value_mn
           FROM mv_export_metrics_monthly
           WHERE hs_code IN ('5407','6006')
             AND period >= %s
           ORDER BY period, hs_code""",
        [cutoff_period],
    )
    trend: dict = {}
    for r in trend_rows:
        h = r["hs_code"]
        trend.setdefault(h, {"periods": [], "values": []})
        trend[h]["periods"].append(r["period"])
        trend[h]["values"].append(r["value_mn"])

    # Selected HS code trend with 3M rolling (NEW)
    selected_trend_rows = _rows(
        """SELECT to_char(period,'YYYY-MM') AS period,
                  (total_value_usd/1e6)::float AS value_mn,
                  (rolling_3m_usd/1e6)::float AS rolling_3m_mn
           FROM mv_export_metrics_monthly
           WHERE hs_code = %s AND period >= %s
           ORDER BY period""",
        [hs_code, cutoff_period],
    )
    selected_hs_trend = {
        "periods":      [r["period"] for r in selected_trend_rows],
        "values_mn":    [r["value_mn"] for r in selected_trend_rows],
        "rolling_3m_mn":[r["rolling_3m_mn"] for r in selected_trend_rows],
    }

    # KPI metrics (extended with MV fields)
    kpi_rows = _rows(
        """SELECT to_char(period,'YYYY-MM') AS period,
                  (total_value_usd/1e6)::float AS value_mn,
                  active_partners,
                  implied_usd_per_kg::float AS implied_usd_per_kg,
                  yoy_pct_change::float AS yoy_pct,
                  business_line, material_family, importance_tier, relevance_note
           FROM mv_export_metrics_monthly
           WHERE hs_code = %s
           ORDER BY period DESC LIMIT 2""",
        [hs_code],
    )
    kpi: dict = {}
    if kpi_rows:
        latest = kpi_rows[0]
        kpi["latest_period"]      = latest["period"]
        kpi["latest_value_mn"]    = latest["value_mn"]
        kpi["yoy_pct"]            = latest["yoy_pct"]
        kpi["active_partners"]    = latest["active_partners"]
        kpi["implied_usd_per_kg"] = latest["implied_usd_per_kg"]
        kpi["business_line"]      = latest["business_line"]
        kpi["material_family"]    = latest["material_family"]
        kpi["importance_tier"]    = latest["importance_tier"]
        kpi["relevance_note"]     = latest["relevance_note"]
        # MoM from MV (preserved for backward compat)
        if len(kpi_rows) > 1 and kpi_rows[1]["value_mn"]:
            kpi["mom_pct"] = round(
                (latest["value_mn"] - kpi_rows[1]["value_mn"])
                / kpi_rows[1]["value_mn"] * 100, 1
            )
    if top_dest:
        kpi["top_dest"]    = top_dest[0]["country"]
        kpi["top_dest_mn"] = top_dest[0]["value_mn"]

    # Concentration metrics for selected HS (Phase X2 Step 2.3)
    conc_rows = _rows(
        """SELECT hhi::float AS hhi,
                  cr3_pct::float AS cr3_pct,
                  top_partner_share_pct::float AS top_partner_share_pct,
                  concentration_category
           FROM mv_export_partner_concentration
           WHERE hs_code = %s
           ORDER BY period DESC LIMIT 1""",
        [hs_code],
    )
    if conc_rows:
        c = conc_rows[0]
        kpi["hhi"]                    = c["hhi"]
        kpi["cr3_pct"]                = c["cr3_pct"]
        kpi["top_partner_share_pct"]  = c["top_partner_share_pct"]
        kpi["concentration_category"] = c["concentration_category"]

    # All-HS latest-month summary (Phase X1 Step 4, extended X2 Step 2.3)
    all_hs_summary = _rows(
        """SELECT m.hs_code,
                  m.business_line,
                  m.material_family,
                  m.importance_tier,
                  to_char(m.period,'YYYY-MM') AS latest_period,
                  (m.total_value_usd/1e6)::float AS latest_value_mn,
                  m.yoy_pct_change::float AS yoy_pct,
                  m.implied_usd_per_kg::float AS implied_usd_per_kg,
                  m.active_partners,
                  m.relevance_note,
                  c.hhi::float AS hhi,
                  c.cr3_pct::float AS cr3_pct,
                  c.top_partner,
                  c.top_partner_share_pct::float AS top_partner_share_pct,
                  c.concentration_category
           FROM mv_export_metrics_monthly m
           LEFT JOIN mv_export_partner_concentration c
                  ON m.hs_code = c.hs_code AND m.period = c.period
           WHERE m.period = (SELECT MAX(period) FROM mv_export_metrics_monthly)
           ORDER BY
             CASE m.importance_tier
               WHEN 'primary'   THEN 1
               WHEN 'secondary' THEN 2
               ELSE 3
             END,
             m.hs_code""",
    )

    # Available countries for drilldown dropdown (Phase X2 Step 2.4c)
    available_countries = _rows(
        """SELECT DISTINCT partner_country FROM mv_export_country_metrics
           WHERE hs_code = %s
           ORDER BY partner_country""",
        [hs_code],
    )

    return {
        "kpi":                 kpi,
        "top_destinations":    top_dest,
        "trend":               trend,
        "selected_hs_trend":   selected_hs_trend,
        "all_hs_summary":      all_hs_summary,
        "available_countries": [c["partner_country"] for c in available_countries],
    }


# ── /api/exports/drilldown ───────────────────────────────────────────────

@app.get("/api/exports/drilldown")
def exports_drilldown(
    hs_code: str = Query(...),
    country:  str = Query(...),
    months:   int = Query(18, ge=1, le=60),
):
    """Country drilldown - trend for a single (hs_code, country) pair.

    Source: mv_export_country_metrics (Phase X2 Step 2.4a). Returns trend
    rows (period, value_mn, share %, 3M rolling, rank, $/kg, YoY %) and a
    KPI snapshot for the latest period. Powers the X2.4 Country Drilldown
    panel in the Export Intelligence tab.
    """
    cutoff = (datetime.now() - timedelta(days=months * 30)).strftime("%Y-%m-01")

    trend = _rows(
        """SELECT to_char(period,'YYYY-MM') AS period,
                  (country_value_usd/1e6)::float AS value_mn,
                  country_share_pct::float AS share_pct,
                  (country_3m_rolling_usd/1e6)::float AS rolling_3m_mn,
                  country_rank,
                  country_implied_usd_per_kg::float AS usd_per_kg,
                  country_yoy_pct::float AS yoy_pct
           FROM mv_export_country_metrics
           WHERE hs_code = %s AND partner_country = %s
             AND period >= %s
           ORDER BY period""",
        [hs_code, country, cutoff],
    )

    kpi: dict = {}
    if trend:
        latest = trend[-1]
        kpi = {
            "latest_period":   latest["period"],
            "latest_value_mn": latest["value_mn"],
            "share_pct":       latest["share_pct"],
            "rank":            latest["country_rank"],
            "usd_per_kg":      latest["usd_per_kg"],
            "yoy_pct":         latest["yoy_pct"],
            "rolling_3m_mn":   latest["rolling_3m_mn"],
        }

    return {
        "hs_code": hs_code,
        "country": country,
        "kpi":     kpi,
        "trend":   trend,
    }


# ── /api/exports/winners_losers ────────────────────────────────────────

@app.get("/api/exports/winners_losers")
@with_shared_conn
def exports_winners_losers(
    months_window:    int   = Query(6,      ge=3, le=12),
    top_n:            int   = Query(7,      ge=3, le=20),
    min_baseline_usd: float = Query(300000, ge=0),
    hs_code:          Optional[str] = Query(None),
):
    """Winners/Losers ranking - country momentum.

    Scope:
      - hs_code=None: aggregated across all Rayon-relevant HS (default)
      - hs_code='5512': filter to a single HS for HS-specific momentum

    Compares last N months vs prior N months aggregated by partner_country.
    Filters out countries with prior baseline below min_baseline_usd.

    Returns:
      - winners: top_n countries with highest growth_pct (sorted DESC)
      - losers:  top_n countries with lowest growth_pct (sorted ASC)
      - meta:    period boundaries, baselines, scope, config
    """
    hs_filter = "AND hs_code = %s" if hs_code else ""

    sql = f"""
    WITH bounds AS (
        SELECT MAX(period) AS max_p,
               MAX(period) - (%s::int - 1) * INTERVAL '1 month' AS last_start,
               MAX(period) - (2 * %s::int - 1) * INTERVAL '1 month' AS prior_start
        FROM mv_export_country_metrics
    ),
    last_window AS (
        SELECT partner_country, SUM(country_value_usd) AS last_usd
        FROM mv_export_country_metrics, bounds
        WHERE period >= last_start AND period <= max_p
          {hs_filter}
        GROUP BY partner_country
    ),
    prior_window AS (
        SELECT partner_country, SUM(country_value_usd) AS prior_usd
        FROM mv_export_country_metrics, bounds
        WHERE period >= prior_start AND period < last_start
          {hs_filter}
        GROUP BY partner_country
    )
    SELECT
        COALESCE(l.partner_country, p.partner_country) AS country,
        COALESCE(l.last_usd,  0)::float AS last_usd,
        COALESCE(p.prior_usd, 0)::float AS prior_usd,
        (COALESCE(l.last_usd, 0) - COALESCE(p.prior_usd, 0))::float AS delta_usd,
        CASE
            WHEN p.prior_usd > 0
            THEN ((COALESCE(l.last_usd, 0) - p.prior_usd) / p.prior_usd * 100)::float
            ELSE NULL
        END AS growth_pct
    FROM last_window l
    FULL OUTER JOIN prior_window p USING (partner_country)
    WHERE p.prior_usd >= %s
      AND COALESCE(l.partner_country, p.partner_country) IS NOT NULL
    """

    # Build params with optional hs_code injected into both CTEs
    if hs_code:
        base_params = [months_window, months_window, hs_code, hs_code, min_baseline_usd]
    else:
        base_params = [months_window, months_window, min_baseline_usd]

    winners = _rows(
        sql + " ORDER BY growth_pct DESC NULLS LAST LIMIT %s",
        base_params + [top_n],
    )

    losers = _rows(
        sql + " ORDER BY growth_pct ASC NULLS LAST LIMIT %s",
        base_params + [top_n],
    )

    meta_rows = _rows(
        """SELECT to_char(MAX(period), 'YYYY-MM') AS max_p,
                  to_char(MAX(period) - (%s::int - 1) * INTERVAL '1 month', 'YYYY-MM') AS last_start,
                  to_char(MAX(period) - (2 * %s::int - 1) * INTERVAL '1 month', 'YYYY-MM') AS prior_start
           FROM mv_export_country_metrics""",
        [months_window, months_window],
    )
    meta = meta_rows[0] if meta_rows else {}

    return {
        "winners": winners,
        "losers":  losers,
        "meta": {
            "months_window":     months_window,
            "top_n":              top_n,
            "min_baseline_usd":   min_baseline_usd,
            "hs_scope":           "selected" if hs_code else "all",
            "hs_code":            hs_code,
            "last_period_start":  meta.get("last_start"),
            "last_period_end":    meta.get("max_p"),
            "prior_period_start": meta.get("prior_start"),
        },
    }


# ── /api/exports/texhibition_landscape ───────────────────────────────

# Categories Rayon Tekstil considers competitive (polyester/polyamide knit + woven + yarn)
RAYON_RELEVANT_CATEGORIES = ['Polyester', 'Polyviscone', 'Woven', 'Yarn', 'Knitting']


@app.get("/api/exports/texhibition_landscape")
def texhibition_landscape(
    category: Optional[str] = Query(None),
):
    """Texhibition 2026 Rayon-relevant competitive landscape.

    Filters fair_exhibitors to those with at least one Rayon-relevant
    category (Polyester/Polyviscone/Woven/Yarn/Knitting), then LEFT JOIN
    LATERAL against companies (category='competitor', country='TR') by
    fuzzy name match to flag tracked competitors.

    Returns:
      - summary: total Rayon-relevant exhibitors, tracked competitor count,
                 top categories, distinct booth count
      - exhibitors: list with is_tracked_competitor flag + competitor_notes/tags
    """
    cat_clause = "AND e.categories @> ARRAY[%s]::text[]" if category else ""

    sql = f"""
    WITH tracked AS (
        SELECT name AS comp_name, notes AS comp_notes, tags AS comp_tags
        FROM companies
        WHERE category = 'competitor' AND country = 'TR'
    )
    SELECT
        e.id::text                              AS id,
        e.name,
        e.categories,
        e.booth,
        e.website,
        e.detail_url,
        t.comp_name                             AS competitor_match_name,
        t.comp_notes                            AS competitor_notes,
        t.comp_tags                             AS competitor_tags,
        (t.comp_name IS NOT NULL)               AS is_tracked_competitor
    FROM fair_exhibitors e
    LEFT JOIN LATERAL (
        SELECT comp_name, comp_notes, comp_tags
        FROM tracked
        WHERE upper(e.name) LIKE '%%' || upper(comp_name) || '%%'
           OR upper(comp_name) LIKE upper(e.name) || '%%'
        LIMIT 1
    ) t ON true
    WHERE e.categories && %s::text[]
      {cat_clause}
    ORDER BY (t.comp_name IS NOT NULL) DESC, e.name ASC
    """

    params = [RAYON_RELEVANT_CATEGORIES]
    if category:
        params.append(category)

    exhibitors = _rows(sql, params)

    # Summary stats
    total = len(exhibitors)
    tracked_count = sum(1 for e in exhibitors if e['is_tracked_competitor'])

    # Category breakdown across the filtered set
    cat_counter = {}
    for e in exhibitors:
        for c in (e['categories'] or []):
            cat_counter[c] = cat_counter.get(c, 0) + 1
    top_categories = sorted(
        [{'name': c, 'count': n} for c, n in cat_counter.items()],
        key=lambda x: -x['count'],
    )[:8]

    booths_set = set(e['booth'] for e in exhibitors if e['booth'])

    return {
        'summary': {
            'total_rayon_relevant':         total,
            'tracked_competitors_at_fair':  tracked_count,
            'top_category':                 top_categories[0]['name'] if top_categories else None,
            'distinct_booths':              len(booths_set),
            'top_categories':               top_categories,
            'rayon_relevant_categories':    RAYON_RELEVANT_CATEGORIES,
            'category_filter':              category,
        },
        'exhibitors': exhibitors,
    }


# ── /api/lescon ────────────────────────────────────────────────────────────────

@app.get("/api/lescon")
@with_shared_conn
def lescon(months: int = Query(24, ge=1, le=120)):
    by_fabric = _rows(
        """SELECT COALESCE(NULLIF(TRIM(fabric_type),''),'Unknown') AS fabric_type,
                  COUNT(*)::int AS tx_count,
                  ROUND(SUM(miktar*unit_price_usd)::numeric,0)::float AS revenue_usd
           FROM lescon_sales
           WHERE NOT is_return AND unit_price_usd > 0
             AND unit_price_usd IS NOT NULL AND miktar IS NOT NULL
           GROUP BY 1 ORDER BY revenue_usd DESC""",
    )

    monthly = _rows(
        """SELECT to_char(DATE_TRUNC('month',tarih),'YYYY-MM') AS month,
                  ROUND(SUM(miktar*unit_price_usd)::numeric,0)::float AS revenue_usd
           FROM lescon_sales
           WHERE NOT is_return AND tarih IS NOT NULL
             AND unit_price_usd > 0
             AND unit_price_usd IS NOT NULL AND miktar IS NOT NULL
           GROUP BY 1 ORDER BY 1""",
    )

    top_products = _rows(
        """SELECT COALESCE(NULLIF(TRIM(urun_aciklamasi),''),'Unknown') AS product,
                  COUNT(*)::int AS tx_count,
                  ROUND(SUM(miktar*unit_price_usd)::numeric,0)::float AS revenue_usd
           FROM lescon_sales
           WHERE NOT is_return AND unit_price_usd > 0
             AND unit_price_usd IS NOT NULL AND miktar IS NOT NULL
           GROUP BY 1 ORDER BY tx_count DESC LIMIT 10""",
    )

    yarn_trend = _rows(
        """SELECT EXTRACT(YEAR FROM factory_entry_date)::int AS year,
                  ROUND(AVG(unit_cost_usd)::numeric,4)::float AS avg_cost,
                  COUNT(*)::int AS records
           FROM yarn_costs
           WHERE unit_cost_usd > 0 AND unit_cost_usd IS NOT NULL
             AND factory_entry_date IS NOT NULL
           GROUP BY 1 ORDER BY 1""",
    )

    suppliers = _rows(
        """SELECT COALESCE(supplier_clean, supplier_raw, 'Unknown') AS supplier,
                  COALESCE(currency_clean,'?') AS currency,
                  COUNT(*)::int AS order_count,
                  ROUND(SUM(qty_numeric)::numeric,0)::float AS total_kg,
                  ROUND(AVG(price_numeric)::numeric,4)::float AS avg_price
           FROM orders
           WHERE record_status IS DISTINCT FROM 'exclude'
           GROUP BY 1,2 ORDER BY order_count DESC LIMIT 15""",
    )

    total_rev = sum(r["revenue_usd"] or 0 for r in by_fabric)
    total_tx  = sum(r["tx_count"] or 0  for r in by_fabric)

    return {
        "summary": {
            "total_revenue_usd": total_rev,
            "total_transactions": total_tx,
            "avg_tx_value": round(total_rev / total_tx, 0) if total_tx else 0,
        },
        "by_fabric": by_fabric,
        "monthly": monthly,
        "top_products": top_products,
        "yarn_trend": yarn_trend,
        "suppliers": suppliers,
    }


# ── /api/yarn_master ───────────────────────────────────────────────────────────

@app.get("/api/yarn_master")
def get_yarn_master():
    """
    Returns active canonical yarn specs with their price drivers.
    Phase 1 scope: synthetic yarn exposure and driver mapping only.
    NOT for exact pricing or quote benchmarking.
    """
    rows = _rows("""
        SELECT
            ym.yarn_id,
            ym.yarn_code,
            ym.display_name,
            ym.fiber_family,
            ym.filament_process,
            ym.denier,
            ym.filament_count,
            ym.denier_class,
            ym.luster,
            ym.recycle_flag,
            ym.subspec_sensitive,
            ym.application,
            yd.primary_driver_slug,
            yd.secondary_driver_slug,
            yd.pricing_method,
            yd.price_confidence,
            yd.denier_premium_rule,
            yd.luster_premium_rule,
            yd.recycle_factor::float,
            COUNT(yla.alias_id) AS alias_count
        FROM dim_yarn_master ym
        LEFT JOIN dim_yarn_price_driver yd ON yd.yarn_id = ym.yarn_id
        LEFT JOIN dim_yarn_label_alias yla ON yla.yarn_id = ym.yarn_id
        WHERE ym.pricing_eligible = TRUE
          AND ym.is_placeholder = FALSE
        GROUP BY ym.yarn_id, yd.driver_id
        ORDER BY ym.fiber_family, ym.denier NULLS LAST
    """)
    return {
        "yarns":        rows,
        "scope":        "Phase 1 — synthetic yarn driver mapping only",
        "coverage":     "polyester FDY/DTY + PA6/PA6.6",
        "not_covered":  ["cotton", "viscose", "blend", "elastane"],
        "safe_for":     ["driver_mapping", "exposure_grouping", "watchlist"],
        "not_safe_for": ["exact_pricing", "quote_benchmarking", "landed_cost"],
    }


# ── /api/yarn_pressure ─────────────────────────────────────────────────────────

@app.get("/api/yarn_pressure")
@with_shared_conn
def get_yarn_pressure():
    """
    For each yarn, returns estimated cost pressure based on primary driver,
    plus Phase C yarn-level estimated pricing.

    Two layers of pricing data are returned, side by side:

    1. Driver-level pressure (Phase A/B):
       - driver_price_usd, driver_change_7d, etc. from price_metrics_daily
         via dim_yarn_price_driver mapping.
       - pressure_signal derived from change_7d (rising/firming/stable/easing/falling/watch)

    2. Yarn-level estimated pricing (Phase C):
       - yarn_estimated_index_usd_per_kg, yarn_pricing_method, yarn_confidence,
         yarn_pressure_signal from fact_yarn_price_pressure.
       - Computed daily by build_yarn_pricing.py via tier-based waterfall.
       - Yarn-level pressure_7d is sparse until 7+ days of history accumulate.

    Both layers coexist; driver-level pressure remains primary signal.
    Yarn-level pricing is a complementary detail (final yarn $/kg).

    Coverage status (driver-level interpretation, kept in Python):
      - quote-validated : has supplier quote in fact_supplier_quotes (last 90d)
      - placeholder     : dim_yarn_master.is_placeholder = true
      - driver-priced   : pricing_eligible + has driver match + has price data
      - not-covered     : pricing_eligible = false OR no driver mapping OR no price

    Pressure signals (driver-level, derived from driver change_7d):
      - rising  : > +5%
      - firming : > +2% (and <= +5%)
      - stable  : -2% to +2%
      - easing  : < -2% (and >= -5%)
      - falling : < -5%
      - watch   : no data / insufficient

    Yarn-level pressure signal enum (from fact_yarn_price_pressure):
      - rising / stable / falling / no_data
      - Phase D will broaden to firming/easing/watch.
    """
    # Yarn IDs with fresh quotes (last 90 days). Currently empty, future-proof.
    quote_rows = _rows("""
        SELECT DISTINCT yarn_id
        FROM fact_supplier_quotes
        WHERE quote_date >= CURRENT_DATE - INTERVAL '90 days'
    """)
    yarns_with_quotes = {r["yarn_id"] for r in quote_rows}

    # Main query — all yarns, including placeholders and non-eligible specs.
    # Phase C: includes yarn-level pricing from fact_yarn_price_pressure.
    rows = _rows("""
        SELECT
            ym.yarn_id,
            ym.yarn_code,
            ym.display_name,
            ym.fiber_family,
            ym.filament_process,
            ym.denier,
            ym.denier_class,
            ym.filament_count,
            ym.luster,
            ym.recycle_flag,
            ym.subspec_sensitive,
            ym.is_placeholder,
            ym.pricing_eligible,
            COALESCE(ac.alias_count, 0) AS alias_count,
            COALESCE(yd.primary_driver_slug, ym.primary_driver_slug) AS primary_driver_slug,
            yd.price_confidence,
            -- Driver-level pricing (Phase A/B, from price_metrics_daily)
            pmd.price_usd::float        AS driver_price_usd,
            pmd.change_7d::float        AS driver_change_7d,
            pmd.change_1d::float        AS driver_change_1d,
            pmd.trend_direction         AS driver_trend,
            pmd.momentum_score::float   AS driver_momentum,
            pmd.confidence_tier         AS driver_data_quality,
            dm.lag_min_weeks,
            dm.lag_max_weeks,
            -- Yarn-level pricing (Phase C, from fact_yarn_price_pressure)
            yp.yarn_calc_date,
            yp.yarn_estimated_index_usd_per_kg::float,
            yp.yarn_driver_price_usd::float,
            yp.yarn_pressure_signal,
            yp.yarn_pressure_7d::float,
            yp.yarn_pressure_30d::float,
            yp.yarn_confidence,
            ym.count_type      AS yarn_count_type,
            ym.ne_count::float AS yarn_ne_count,
            ym.ply             AS yarn_ply,
            ym.subfamily       AS yarn_subfamily,
            ym.color_state     AS yarn_color_state,
            ym.specialty_flags AS yarn_specialty_flags,
            yp.yarn_pricing_method,
            -- Driver-level pressure signal (existing, derived from change_7d)
            CASE
                WHEN pmd.change_7d IS NULL     THEN 'watch'
                WHEN pmd.change_7d > 5         THEN 'rising'
                WHEN pmd.change_7d > 2         THEN 'firming'
                WHEN pmd.change_7d < -5        THEN 'falling'
                WHEN pmd.change_7d < -2        THEN 'easing'
                ELSE 'stable'
            END AS pressure_signal
        FROM dim_yarn_master ym
        LEFT JOIN dim_yarn_price_driver yd ON yd.yarn_id = ym.yarn_id
        LEFT JOIN (
            SELECT DISTINCT ON (material)
                material, price_usd, change_7d, change_1d,
                trend_direction, momentum_score, confidence_tier
            FROM price_metrics_daily
            WHERE frequency = 'daily'
            ORDER BY material, metric_date DESC
        ) pmd ON pmd.material = (
            CASE COALESCE(yd.primary_driver_slug, ym.primary_driver_slug)
                WHEN 'polyester_staple' THEN 'polyester_staple_fiber'
                WHEN 'viscose_staple' THEN 'rayon_yarn'
                WHEN 'cotton_staple' THEN 'cotton_yarn'
                WHEN 'modal_staple' THEN 'rayon_yarn'
                WHEN 'polyamide_staple' THEN 'polyamide_fdy'
                WHEN 'recycled_polyester_staple' THEN 'polyester_staple_fiber'
                WHEN 'pm_blend_staple' THEN 'polyester_staple_fiber'
                WHEN 'pv_blend_staple' THEN 'polyester_staple_fiber'
                WHEN 'cotton_blend_staple' THEN 'cotton_yarn'
                WHEN 'recycled_blend_staple' THEN 'cotton_yarn'
                WHEN 'three_component_staple' THEN 'polyester_staple_fiber'
                WHEN 'corespun_staple' THEN 'cotton_yarn'
                ELSE COALESCE(yd.primary_driver_slug, ym.primary_driver_slug)
            END
        )
        LEFT JOIN dim_material dm ON dm.slug = COALESCE(yd.primary_driver_slug, ym.primary_driver_slug)
        LEFT JOIN (
            SELECT yarn_id, COUNT(*) AS alias_count
            FROM dim_yarn_label_alias
            GROUP BY yarn_id
        ) ac ON ac.yarn_id = ym.yarn_id
        -- Phase C: latest yarn-level pricing per yarn_id
        LEFT JOIN (
            SELECT DISTINCT ON (yarn_id)
                yarn_id,
                calc_date          AS yarn_calc_date,
                driver_price_usd   AS yarn_driver_price_usd,
                estimated_index    AS yarn_estimated_index_usd_per_kg,
                pressure_signal    AS yarn_pressure_signal,
                pressure_7d        AS yarn_pressure_7d,
                pressure_30d       AS yarn_pressure_30d,
                confidence         AS yarn_confidence,
                pricing_method     AS yarn_pricing_method
            FROM fact_yarn_price_pressure
            ORDER BY yarn_id, calc_date DESC
        ) yp ON yp.yarn_id = ym.yarn_id
        ORDER BY
            ym.fiber_family,
            CASE
                WHEN pmd.change_7d > 5     THEN 1
                WHEN pmd.change_7d > 2     THEN 2
                WHEN pmd.change_7d IS NULL THEN 6
                WHEN pmd.change_7d < -5    THEN 5
                WHEN pmd.change_7d < -2    THEN 4
                ELSE 3
            END,
            ym.denier NULLS LAST
    """)

    # Compute coverage_status per row (interpretation layer, kept in Python).
    for r in rows:
        if r["yarn_id"] in yarns_with_quotes:
            r["coverage_status"] = "quote-validated"
        elif r.get("is_placeholder"):
            r["coverage_status"] = "placeholder"
        elif (
            not r.get("pricing_eligible")
            or not r.get("primary_driver_slug")
            or (r.get("driver_price_usd") is None
                and r.get("yarn_estimated_index_usd_per_kg") is None)
        ):
            r["coverage_status"] = "not-covered"
        else:
            r["coverage_status"] = "driver-priced"

    by_family: dict = {}
    for r in rows:
        fam = r["fiber_family"]
        by_family.setdefault(fam, []).append(r)

    # Coverage distribution for UI banner / legend
    coverage_summary = {
        "quote_validated": sum(1 for r in rows if r["coverage_status"] == "quote-validated"),
        "placeholder":     sum(1 for r in rows if r["coverage_status"] == "placeholder"),
        "driver_priced":   sum(1 for r in rows if r["coverage_status"] == "driver-priced"),
        "not_covered":     sum(1 for r in rows if r["coverage_status"] == "not-covered"),
        "total":           len(rows),
    }

    # Phase C: yarn-level pricing coverage stats
    yarn_pricing_summary = {
        "with_yarn_pricing":      sum(1 for r in rows if r.get("yarn_estimated_index_usd_per_kg") is not None),
        "tier_4_benchmark_proxy": sum(1 for r in rows if r.get("yarn_pricing_method") == "tier_4_benchmark_proxy"),
        "tier_4_proxy_fallback":  sum(1 for r in rows if r.get("yarn_pricing_method") == "tier_4_proxy_fallback"),
        "latest_calc_date":       max(
            (r["yarn_calc_date"] for r in rows if r.get("yarn_calc_date")),
            default=None,
        ),
    }

    return {
        "by_family":            by_family,
        "flat":                 rows,
        "coverage_summary":     coverage_summary,
        "yarn_pricing_summary": yarn_pricing_summary,
        "confidence_note":      "indicative - driver-based estimates only, not validated quotes",
        "subspec_warning":      "yarns with subspec_sensitive=true may have pricing variants not captured here",
        "phase":                "Phase C - yarn-level estimated pricing active alongside driver-level pressure tracking",
    }


# ── Serve static files (must be last) ─────────────────────────────────────────

# ════════════════════════════════════════════════════════════════════════════
# OPERATIONS INTELLIGENCE ENDPOINTS (M2)
# ════════════════════════════════════════════════════════════════════════════
#
# Six endpoints powering the "Operations Intelligence" dashboard tab.
# All endpoints read from gold views created in migration 010 v2:
#   - v_kpi_latest_month
#   - v_monthly_procurement_by_bucket
#   - v_monthly_cost_structure
#   - v_monthly_revenue_core
#   - v_top_suppliers_overall
#   - v_top_customers_overall
#
# Conventions:
#   - TL is primary; USD/EUR are secondary (per-currency, never mixed)
#   - Months filter applied at SQL layer (NOT frontend slicing)
#   - Default range = 24 months; query param `?months=N` overrides
#   - No caching (MVP — correctness first)
#   - Yarn resale exclusion is enforced inside views, not here
# ════════════════════════════════════════════════════════════════════════════


# ── /api/internal/kpi-latest-month ─────────────────────────────────────────
# Returns 12 KPI cards (4 per panel) for the latest complete month + YoY.
# Frontend-friendly normalized shape: one flat list, panel + display_order
# sufficient for grouping. No nested structure to unpack.

@app.get("/api/internal/overview-signals")
def internal_overview_signals():
    """
    M2.5.1 — Overview Phase 1 top-signals strip.
    Returns 4 fixed slots: customer_concentration, procurement_concentration,
    contra_revenue, margin_trend. Severity is rule-based (see migration 026).
    """
    rows = _rows("""
        SELECT
            display_order,
            signal_key,
            severity,
            title,
            metric_text,
            why_text
        FROM v_overview_signals
        ORDER BY display_order
    """)
    return {"signals": rows}


@app.get("/api/internal/kpi-latest-month")
def internal_kpi_latest_month():
    rows = _rows("""
        SELECT
            panel,
            display_order,
            metric_key,
            metric_label,
            current_tl::float          AS amount_tl,
            current_usd::float         AS amount_usd,
            current_eur::float         AS amount_eur,
            prior_tl::float            AS prior_tl,
            prior_usd::float           AS prior_usd,
            prior_eur::float           AS prior_eur,
            yoy_pct_tl::float          AS yoy_pct_tl,
            yoy_pct_usd::float         AS yoy_pct_usd,
            yoy_pct_eur::float         AS yoy_pct_eur,
            to_char(purchase_latest_month, 'YYYY-MM') AS purchase_latest_month,
            to_char(sales_latest_month,    'YYYY-MM') AS sales_latest_month
        FROM v_kpi_latest_month
        ORDER BY panel, display_order
    """)

    # Reference month — latest complete month from each side
    purchase_latest = rows[0]["purchase_latest_month"] if rows else None
    sales_latest    = rows[0]["sales_latest_month"]    if rows else None

    return {
        "kpis": rows,
        "reference": {
            "purchase_latest_month": purchase_latest,
            "sales_latest_month":    sales_latest,
            "wording":               "Latest complete month (current month excluded)",
        },
    }


# ── /api/internal/procurement-trend ────────────────────────────────────────
# Panel 1 main chart. Monthly procurement spend per raw-material bucket.

@app.get("/api/internal/procurement-trend")
def internal_procurement_trend(
    months: int = Query(24, ge=1, le=72),
):
    rows = _rows("""
        SELECT
            to_char(month, 'YYYY-MM')        AS month,
            business_bucket,
            row_count,
            amount_tl::float                 AS amount_tl,
            amount_usd::float                AS amount_usd,
            amount_eur::float                AS amount_eur,
            amount_try_d::float              AS amount_try_d,
            amount_other_fx::float           AS amount_other_fx,
            rows_usd_invoiced,
            rows_eur_invoiced
        FROM v_monthly_procurement_by_bucket
        WHERE month >= (
            SELECT (DATE_TRUNC('month', MAX(fatura_tarihi)) - (%s || ' months')::interval)::date
            FROM fact_purchase_lines_clean
        )
        ORDER BY month, business_bucket
    """, [months])

    return {
        "data":      rows,
        "row_count": len(rows),
        "months_requested": months,
        "buckets": [
            "raw_material_yarn",
            "raw_material_chemical",
            "raw_material_dye",
            "raw_material_greige_fabric",
        ],
    }


# ── /api/internal/cost-structure-trend ─────────────────────────────────────
# Panel 2 main chart. Monthly production-cost structure.
# Note: logistics_distribution is provisional (M2.1 will split inbound/outbound).

@app.get("/api/internal/cost-structure-trend")
def internal_cost_structure_trend(
    months: int = Query(24, ge=1, le=72),
):
    rows = _rows("""
        SELECT
            to_char(month, 'YYYY-MM')        AS month,
            business_bucket,
            row_count,
            amount_tl::float                 AS amount_tl,
            amount_usd::float                AS amount_usd,
            amount_eur::float                AS amount_eur,
            amount_try_d::float              AS amount_try_d
        FROM v_monthly_cost_structure
        WHERE month >= (
            SELECT (DATE_TRUNC('month', MAX(fatura_tarihi)) - (%s || ' months')::interval)::date
            FROM fact_purchase_lines_clean
        )
        ORDER BY month, business_bucket
    """, [months])

    return {
        "data":      rows,
        "row_count": len(rows),
        "months_requested": months,
        "buckets": [
            "utilities",
            "maintenance_factory",
            "packaging",
            "factory_overhead",
            "outsourced_processing",
            "logistics_distribution",
        ],
        "notes": {
            "logistics_distribution":
                "Provisional. M2.1 will split into inbound (procurement) vs outbound (commercial).",
        },
    }


# ── /api/internal/revenue-trend ────────────────────────────────────────────
# Panel 3 main chart. Monthly gross & net core revenue.
# Yarn resale is EXCLUDED at the view level via subtype filter.

@app.get("/api/internal/revenue-trend")
def internal_revenue_trend(
    months: int = Query(24, ge=1, le=72),
):
    rows = _rows("""
        SELECT
            to_char(month, 'YYYY-MM')        AS month,
            core_sales_tl::float             AS core_sales_tl,
            core_sales_try_d::float          AS core_sales_try_d,
            core_sales_usd::float            AS core_sales_usd,
            core_sales_eur::float            AS core_sales_eur,
            fason_revenue_tl::float          AS fason_revenue_tl,
            fason_revenue_usd::float         AS fason_revenue_usd,
            fason_revenue_eur::float         AS fason_revenue_eur,
            total_contra_tl::float           AS total_contra_tl,
            gross_revenue_tl::float          AS gross_revenue_tl,
            net_revenue_tl::float            AS net_revenue_tl,
            yarn_resale_tl::float            AS yarn_resale_tl
        FROM v_monthly_revenue_core
        WHERE month >= (
            SELECT (DATE_TRUNC('month', MAX(fatura_tarihi)) - (%s || ' months')::interval)::date
            FROM fact_sales_lines_clean
        )
        ORDER BY month
    """, [months])

    return {
        "data":      rows,
        "row_count": len(rows),
        "months_requested": months,
        "notes": {
            "yarn_resale":   "Excluded from core revenue (Rayon is fabric producer, not yarn trader). "
                             "Tracked separately as `yarn_resale_tl` for transparency.",
            "net_revenue":   "Net = Gross - SATIŞ-side returns/discounts - ALIŞ-side contra. TL only "
                             "(mixed-source contra not safe to aggregate in FX).",
        },
    }


# ── /api/internal/procurement-kpis ─────────────────────────────────────────
# M2.2.2 — Procurement Phase 1 KPI strip.
# Returns 6 metrics (3 anchor + 3 context) over the 12m rolling window,
# plus window metadata (latest complete month, total 12m TL).
@app.get("/api/internal/procurement-kpis")
def internal_procurement_kpis():
    rows = _rows("""
        SELECT
            top_3_supplier_share_pct::float AS top_3_supplier_share_pct,
            fx_invoiced_share_pct::float    AS fx_invoiced_share_pct,
            active_supplier_count,
            yarn_share_pct::float           AS yarn_share_pct,
            greige_share_pct::float         AS greige_share_pct,
            biggest_mover_bucket,
            biggest_mover_pct::float        AS biggest_mover_pct,
            biggest_mover_tl::float         AS biggest_mover_tl,
            latest_month,
            prior_month,
            total_12m_tl::float             AS total_12m_tl
        FROM v_procurement_kpis
    """)
    if not rows:
        return {"error": "no procurement data"}
    return rows[0]


# ── /api/internal/procurement-concentration-trend ──────────────────────────
# M2.2.4 — Procurement Phase 1 Chart 3: top 1 / top 3 / top 10 supplier share
# month-by-month over the trailing 24-month window. Source: v_procurement_concentration_trend.
@app.get("/api/internal/procurement-concentration-trend")
def internal_procurement_concentration_trend():
    rows = _rows("""
        SELECT
            month,
            top_1_share_pct::float  AS top_1_share_pct,
            top_3_share_pct::float  AS top_3_share_pct,
            top_10_share_pct::float AS top_10_share_pct,
            total_tl::float          AS total_tl,
            active_suppliers
        FROM v_procurement_concentration_trend
        ORDER BY month
    """)
    return {
        "data":      rows,
        "threshold": 33.0,
        "window":    "24 months rolling",
        "scope":     "cost_model_relevant only",
    }


# ── /api/internal/procurement-currency-trend ───────────────────────────────
# M2.2.5 — Procurement Phase 1 Chart 4: TL-equivalent spend by invoice
# currency (TRY/USD/EUR/OTHER) over 24m. Source: v_monthly_procurement_by_currency.
# Note: amount_tl is the invoice-date TL equivalent stored by Nebim
# (net_tutar_y), NOT a re-conversion at today's FX rate.
@app.get("/api/internal/procurement-currency-trend")
def internal_procurement_currency_trend():
    rows = _rows("""
        SELECT
            month,
            currency,
            row_count,
            amount_tl::float AS amount_tl
        FROM v_monthly_procurement_by_currency
        ORDER BY month, currency
    """)
    return {
        "data":       rows,
        "currencies": ["TRY", "USD", "EUR", "OTHER"],
        "window":     "24 months rolling",
        "scope":      "cost_model_relevant only",
        "note":       "amount_tl is invoice-date TL equivalent (net_tutar_y), not re-converted at current FX rate",
    }


# ── /api/internal/top-suppliers ────────────────────────────────────────────
# Panel 1 list. Top N suppliers by spend in cost-relevant buckets (last 12 months).

@app.get("/api/internal/top-suppliers")
def internal_top_suppliers(
    limit: int = Query(10, ge=1, le=100),
):
    rows = _rows("""
        SELECT
            supplier_name,
            row_count,
            bucket_count,
            amount_tl::float    AS amount_tl,
            amount_usd::float   AS amount_usd,
            amount_eur::float   AS amount_eur,
            top_bucket,
            to_char(first_invoice_date, 'YYYY-MM-DD') AS first_invoice_date,
            to_char(last_invoice_date,  'YYYY-MM-DD') AS last_invoice_date,
            -- M2.2.1 enrichment (Migration 015)
            share_pct::float    AS share_pct,
            trend_direction,
            amount_tl_h1::float AS amount_tl_h1,
            amount_tl_h2::float AS amount_tl_h2,
            vergi_numarasi,
            is_verified,
            name_variants_count
        FROM v_top_suppliers_overall
        ORDER BY amount_tl DESC NULLS LAST
        LIMIT %s
    """, [limit])

    return {
        "suppliers":     rows,
        "count":         len(rows),
        "window":        "last 12 months",
        "scope":         "cost_model_relevant buckets only",
    }


# ── /api/internal/revenue-kpis ─────────────────────────────────────────────
# M2.3.2 — Revenue Phase 1 KPI strip.
# Returns 6+ metrics over the 12m rolling window.
# core_total_12m_tl is provided for frontend-side avg-monthly calc (÷ 12).
# KPI 6 = Top 3 customer share Δ (pp). Positive = concentration rising.
@app.get("/api/internal/revenue-kpis")
def internal_revenue_kpis():
    rows = _rows("""
        SELECT
            top_3_customer_share_pct::float AS top_3_customer_share_pct,
            fx_invoiced_share_pct::float    AS fx_invoiced_share_pct,
            active_customer_count,
            core_revenue_share_pct::float   AS core_revenue_share_pct,
            contra_share_pct::float         AS contra_share_pct,
            top_3_share_delta_pp::float     AS top_3_share_delta_pp,
            top_3_share_latest_pct::float   AS top_3_share_latest_pct,
            top_3_share_prior_pct::float    AS top_3_share_prior_pct,
            latest_month,
            prior_month,
            core_total_12m_tl::float        AS core_total_12m_tl
        FROM v_revenue_kpis
    """)
    if not rows:
        return {"error": "no revenue data"}
    return rows[0]


# ── /api/internal/customer-concentration-trend ─────────────────────────────
# M2.3.3 — Revenue Phase 1: top 1 / top 3 / top 10 customer share month by
# month over the trailing 24-month window. Mirror of procurement-concentration.
@app.get("/api/internal/customer-concentration-trend")
def internal_customer_concentration_trend():
    rows = _rows("""
        SELECT
            month,
            top_1_share_pct::float  AS top_1_share_pct,
            top_3_share_pct::float  AS top_3_share_pct,
            top_10_share_pct::float AS top_10_share_pct,
            total_tl::float          AS total_tl,
            active_customers
        FROM v_customer_concentration_trend
        ORDER BY month
    """)
    return {
        "data":      rows,
        "threshold": 33.0,
        "window":    "24 months rolling",
        "scope":     "core_product_sales + outsourced_service_revenue (yarn_resale excluded)",
    }


# ── /api/internal/cost-kpis ────────────────────────────────────────────────
# M2.4.2 — Cost Structure Phase 1 KPI strip.
# Returns 6 metrics over the 12m rolling window + 3m vs 3m margin trend.
# KPI 6 = cost/revenue ratio Δ (pp). Positive = margin compression.
@app.get("/api/internal/cost-kpis")
def internal_cost_kpis():
    rows = _rows("""
        SELECT
            cost_share_of_revenue_pct::float       AS cost_share_of_revenue_pct,
            outsourced_processing_share_pct::float AS outsourced_processing_share_pct,
            active_cost_supplier_count,
            maintenance_share_pct::float           AS maintenance_share_pct,
            avg_monthly_cost_tl::float             AS avg_monthly_cost_tl,
            cost_revenue_ratio_delta_pp::float     AS cost_revenue_ratio_delta_pp,
            cost_revenue_ratio_recent_pct::float   AS cost_revenue_ratio_recent_pct,
            cost_revenue_ratio_prior_pct::float    AS cost_revenue_ratio_prior_pct,
            recent_window_start,
            recent_window_end,
            prior_window_start,
            prior_window_end,
            cost_total_12m_tl::float               AS cost_total_12m_tl,
            revenue_total_12m_tl::float            AS revenue_total_12m_tl
        FROM v_cost_kpis
    """)
    if not rows:
        return {"error": "no cost data"}
    return rows[0]


# ── /api/internal/top-cost-suppliers ───────────────────────────────────────
# M2.4.1 — Cost Structure Phase 1: top suppliers in cost-bucket scope
# (utilities/maintenance/packaging/factory_overhead/outsourced_processing/
# logistics_distribution). 12m rolling. Includes bucket spread (top + secondary).
# ── /api/internal/cost-movers ──────────────────────────────────────────────
# M2.4.4 — Cost Structure Phase 1 Movers strip.
# Returns up to 3 slots (biggest_increase, biggest_decrease, highest_volatility).
# Each slot may be absent if threshold not met (frontend renders empty state).
@app.get("/api/internal/cost-movers")
def internal_cost_movers():
    rows = _rows("""
        SELECT
            display_order,
            slot,
            bucket,
            pct_change::float        AS pct_change,
            abs_change_tl::float     AS abs_change_tl,
            latest_tl::float         AS latest_tl,
            prior_tl::float          AS prior_tl,
            cv::float                AS cv,
            stdev_tl::float          AS stdev_tl,
            mean_tl::float           AS mean_tl
        FROM v_cost_movers
        ORDER BY display_order
    """)
    return {
        "movers": rows,
        "thresholds": {
            "increase_pct":   5.0,
            "decrease_pct":  -5.0,
            "volatility_cv":  0.20,
        },
        "window": {
            "movers":     "latest complete month vs prior complete month",
            "volatility": "last 12 months",
        },
    }


@app.get("/api/internal/top-cost-suppliers")
def internal_top_cost_suppliers(
    limit: int = Query(10, ge=1, le=100),
):
    rows = _rows("""
        SELECT
            supplier_name,
            row_count,
            bucket_count,
            amount_tl::float                        AS amount_tl,
            amount_usd::float                       AS amount_usd,
            amount_eur::float                       AS amount_eur,
            top_bucket,
            top_bucket_share_pct::float             AS top_bucket_share_pct,
            secondary_bucket,
            secondary_bucket_share_pct::float       AS secondary_bucket_share_pct,
            to_char(first_invoice_date, 'YYYY-MM-DD') AS first_invoice_date,
            to_char(last_invoice_date,  'YYYY-MM-DD') AS last_invoice_date,
            share_pct::float                        AS share_pct,
            trend_direction,
            amount_tl_h1::float                     AS amount_tl_h1,
            amount_tl_h2::float                     AS amount_tl_h2,
            vergi_numarasi,
            is_verified,
            name_variants_count
        FROM v_top_cost_suppliers_overall
        ORDER BY amount_tl DESC NULLS LAST
        LIMIT %s
    """, [limit])

    return {
        "suppliers":     rows,
        "count":         len(rows),
        "window":        "last 12 months",
        "scope":         "cost buckets only (utilities, maintenance, packaging, "
                         "factory_overhead, outsourced_processing, logistics_distribution)",
    }


# ── /api/internal/top-customers ────────────────────────────────────────────
# Panel 3 list. Top N customers by core-revenue spend (last 12 months).
# Yarn resale customers excluded at view level.

@app.get("/api/internal/top-customers")
def internal_top_customers(
    limit: int = Query(10, ge=1, le=100),
):
    rows = _rows("""
        SELECT
            customer_name,
            row_count,
            bucket_count,
            amount_tl::float    AS amount_tl,
            amount_usd::float   AS amount_usd,
            amount_eur::float   AS amount_eur,
            rows_usd,
            rows_try,
            rows_eur,
            to_char(first_invoice_date, 'YYYY-MM-DD') AS first_invoice_date,
            to_char(last_invoice_date,  'YYYY-MM-DD') AS last_invoice_date,
            -- M2.3.1 enrichment (Migration 019)
            share_pct::float    AS share_pct,
            trend_direction,
            amount_tl_h1::float AS amount_tl_h1,
            amount_tl_h2::float AS amount_tl_h2,
            vergi_numarasi,
            is_verified,
            name_variants_count
        FROM v_top_customers_overall
        ORDER BY amount_tl DESC NULLS LAST
        LIMIT %s
    """, [limit])

    return {
        "customers":     rows,
        "count":         len(rows),
        "window":        "last 12 months",
        "scope":         "core_product_sales + outsourced_service_revenue (yarn_resale excluded)",
    }


# ── /api/internal/contra-anomaly ───────────────────────────────────────────
# Single-row alert card. Surfaces contra revenue as a separate anomaly signal
# (median-based context, top counterparty concentration, severity flag) instead
# of an unreliable YoY % from a low-base prior month.

@app.get("/api/internal/contra-anomaly")
def internal_contra_anomaly():
    row = _one("""
        SELECT
            month_label,
            to_char(month_date, 'YYYY-MM-DD')        AS month_date,
            total_contra_tl::float                   AS total_contra_tl,
            alis_contra_tl::float                    AS alis_contra_tl,
            satis_contra_tl::float                   AS satis_contra_tl,
            returns_tl::float                        AS returns_tl,
            discounts_tl::float                      AS discounts_tl,
            gross_revenue_tl::float                  AS gross_revenue_tl,
            contra_pct_of_gross::float               AS contra_pct_of_gross,
            median_24m_pct::float                    AS median_24m_pct,
            mean_24m_pct::float                      AS mean_24m_pct,
            min_24m_pct::float                       AS min_24m_pct,
            max_24m_pct::float                       AS max_24m_pct,
            history_sample_months                    AS history_sample_months,
            ratio_to_median::float                   AS ratio_to_median,
            top_counterparty_name,
            top_counterparty_source,
            top_counterparty_tl::float               AS top_counterparty_tl,
            top_counterparty_pct::float              AS top_counterparty_pct,
            severity
        FROM v_contra_anomaly_detail
    """)

    return {
        "anomaly":  row,
        "notes": {
            "method":     "Median-based anomaly detection over 24-month history. "
                          "Severity: high if ratio_to_median >= 2.5, elevated if >= 1.5, else normal.",
            "yoy_warning": "YoY % is intentionally NOT exposed for contra revenue. "
                           "Prior-year same month can be an outlier itself, making YoY misleading.",
            "yarn_resale": "Gross revenue used for contra% excludes yarn resale (subtype filter).",
        },
    }


# === COUNTERPARTY EXPLORER (M2.1) ===
# Two endpoints backed by the dim_counterparty view (Migration 012).
# - List endpoint: smart search + lean field set, drives the search-typeahead UI.
# - Detail endpoint: full panel data for a selected counterparty.

@app.get("/api/internal/counterparties")
def list_counterparties(
    side: str = "purchase",
    q: str = "",
    type: str | None = None,
    limit: int = 50,
):
    """
    Smart-search list of counterparties.

    Search behavior:
      - If `q` looks like digits/tax id: prefix match on vergi_numarasi
      - Otherwise: case-insensitive substring on display_name
      - Order: exact-tax-match > tax-prefix > name-substring > total_tl_24m DESC
    """
    if side not in ("purchase", "sales"):
        return {"error": "side must be purchase or sales"}, 400

    limit = max(1, min(200, int(limit)))
    q = (q or "").strip()
    q_clean = q.replace(".0", "")  # tolerate '1234567890.0' style

    # Build the query
    sql_parts = ["""
        SELECT
            canonical_key,
            display_name,
            vergi_numarasi,
            is_verified,
            counterparty_type,
            total_tl_24m,
            row_count_24m,
            last_seen,
            name_variants_count
        FROM dim_counterparty
        WHERE side = %s
    """]
    params = [side]

    if type:
        sql_parts.append("AND counterparty_type = %s")
        params.append(type)

    is_numeric_query = q_clean.isdigit() and len(q_clean) >= 3

    if q:
        if is_numeric_query:
            # Tax id prefix match OR name substring (broader for short numeric queries)
            sql_parts.append(
                "AND (vergi_numarasi LIKE %s OR display_name ILIKE %s)"
            )
            params.append(q_clean + "%")
            params.append("%" + q + "%")
        else:
            # Pure name search
            sql_parts.append("AND display_name ILIKE %s")
            params.append("%" + q + "%")

    # Relevance-aware ordering
    if q and is_numeric_query:
        sql_parts.append("""
            ORDER BY
              CASE
                WHEN vergi_numarasi = %s THEN 0
                WHEN vergi_numarasi LIKE %s THEN 1
                WHEN display_name ILIKE %s THEN 2
                ELSE 3
              END,
              total_tl_24m DESC NULLS LAST
        """)
        params.extend([q_clean, q_clean + "%", "%" + q + "%"])
    elif q:
        # For text search, exact match first, then position of substring
        sql_parts.append("""
            ORDER BY
              CASE WHEN display_name ILIKE %s THEN 0 ELSE 1 END,
              total_tl_24m DESC NULLS LAST
        """)
        params.append(q + "%")  # starts-with bonus
    else:
        sql_parts.append("ORDER BY total_tl_24m DESC NULLS LAST")

    sql_parts.append("LIMIT %s")
    params.append(limit)

    sql = "\n".join(sql_parts)

    rows = _rows(sql, params)

    return {
        "side": side,
        "q": q,
        "count": len(rows),
        "results": [
            {
                "canonical_key": r["canonical_key"],
                "display_name": r["display_name"],
                "vergi_numarasi": r["vergi_numarasi"],
                "is_verified": r["is_verified"],
                "counterparty_type": r["counterparty_type"],
                "total_tl_24m": float(r["total_tl_24m"]) if r["total_tl_24m"] else 0,
                "row_count_24m": r["row_count_24m"] or 0,
                "last_seen": r["last_seen"].isoformat() if r["last_seen"] else None,
                "name_variants_count": r["name_variants_count"] or 1,
            }
            for r in rows
        ],
    }


@app.get("/api/internal/counterparty/detail")
@with_shared_conn
def counterparty_detail(
    side: str = "purchase",
    canonical_key: str = "",
    months: int = 24,
):
    """
    Detail panel for a single counterparty.
    Returns: summary, monthly_trend, bucket_split, subtype_split,
             currency_split, top_accounts, classification_quality, recent_rows.

    M2.2.6c: @with_shared_conn borrows ONE pool connection for the whole
    request. All 11 _rows() calls below reuse it via thread-local, eliminating
    pool getconn/putconn round-trip per query (~200ms each against Railway
    US-West).
    """
    if side not in ("purchase", "sales"):
        return {"error": "side must be purchase or sales"}, 400
    if not canonical_key:
        return {"error": "canonical_key is required"}, 400

    months = max(1, min(120, int(months)))
    fact_table = f"fact_{'purchase' if side == 'purchase' else 'sales'}_lines_clean"

    # Header row from dim_counterparty
    header = _rows(
        """
        SELECT * FROM dim_counterparty
        WHERE side = %s AND canonical_key = %s
        """,
        [side, canonical_key],
    )
    if not header:
        return {"error": "counterparty not found"}, 404
    h = header[0]

    # Reconstruct the WHERE clause used by the view to filter rows for this counterparty
    if h["is_verified"]:
        # vergi_numarasi stored as-is (e.g. 'REDACTED_TAX_ID.0') — direct equality
        # matches the index idx_fact_purch_vn_date / idx_fact_sales_vn_date.
        cp_filter = "vergi_numarasi = %s"
        cp_param = h["vergi_numarasi"]
    else:
        # Unverified: tax id missing/zero — match by raw display name
        # Index idx_fact_purch_cariname_date / idx_fact_sales_cariname_date.
        cp_filter = """(vergi_numarasi IS NULL OR vergi_numarasi IN ('', '0', '0.0'))
                       AND cari_hesap_aciklamasi = %s"""
        cp_param = h["display_name"]

    # Data horizon (anchor for "trailing N months")
    horizon_row = _rows(f"SELECT MAX(fatura_tarihi) AS m FROM {fact_table}", [])
    horizon = horizon_row[0]["m"] if horizon_row else None

    # ── Summary ─────────────────────────────────────────────────────────────
    summary = _rows(
        f"""
        SELECT
            SUM(net_tutar_y) FILTER (
                WHERE fatura_tarihi >= (%s::date - INTERVAL '{months} months')
            )::float AS total_tl,
            SUM(net_tutar_d) FILTER (
                WHERE para_birimi_d = 'USD'
                  AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
            )::float AS total_usd,
            SUM(net_tutar_d) FILTER (
                WHERE para_birimi_d = 'EUR'
                  AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
            )::float AS total_eur,
            COUNT(*) FILTER (
                WHERE fatura_tarihi >= (%s::date - INTERVAL '{months} months')
            )::int AS row_count,
            MIN(fatura_tarihi) AS first_invoice,
            MAX(fatura_tarihi) AS last_invoice
        FROM {fact_table}
        WHERE {cp_filter}
        """,
        [horizon, horizon, horizon, horizon, cp_param],
    )[0]

    # Total side amount in window for share calc
    side_total_row = _rows(
        f"""
        SELECT SUM(net_tutar_y)::float AS t
        FROM {fact_table}
        WHERE fatura_tarihi >= (%s::date - INTERVAL '{months} months')
        """,
        [horizon],
    )
    side_total = side_total_row[0]["t"] or 0
    share_pct = (
        100.0 * (summary["total_tl"] or 0) / side_total
        if side_total else 0
    )

    # ── Monthly trend ───────────────────────────────────────────────────────
    monthly = _rows(
        f"""
        SELECT DATE_TRUNC('month', fatura_tarihi)::date AS month,
               SUM(net_tutar_y)::float AS amount_tl,
               COUNT(*)::int AS rows
        FROM {fact_table}
        WHERE {cp_filter}
          AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
        GROUP BY 1 ORDER BY 1
        """,
        [cp_param, horizon],
    )

    # ── Bucket split ────────────────────────────────────────────────────────
    buckets = _rows(
        f"""
        SELECT business_bucket AS bucket,
               SUM(net_tutar_y)::float AS amount_tl,
               COUNT(*)::int AS rows
        FROM {fact_table}
        WHERE {cp_filter}
          AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
        GROUP BY 1 ORDER BY amount_tl DESC NULLS LAST
        """,
        [cp_param, horizon],
    )
    cp_total = sum((b["amount_tl"] or 0) for b in buckets) or 1
    bucket_split = [
        {
            "bucket": b["bucket"],
            "amount_tl": b["amount_tl"] or 0,
            "share_pct": round(100.0 * (b["amount_tl"] or 0) / cp_total, 1),
            "rows": b["rows"],
        }
        for b in buckets
    ]

    # ── Subtype split ───────────────────────────────────────────────────────
    subtypes = _rows(
        f"""
        SELECT subtype, SUM(net_tutar_y)::float AS amount_tl, COUNT(*)::int AS rows
        FROM {fact_table}
        WHERE {cp_filter}
          AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
          AND subtype IS NOT NULL AND subtype <> ''
        GROUP BY 1 ORDER BY amount_tl DESC NULLS LAST
        LIMIT 15
        """,
        [cp_param, horizon],
    )

    # ── Currency split ──────────────────────────────────────────────────────
    currencies = _rows(
        f"""
        SELECT COALESCE(para_birimi_d, '<unknown>') AS ccy,
               SUM(net_tutar_y)::float AS amount_tl,
               COUNT(*)::int AS rows
        FROM {fact_table}
        WHERE {cp_filter}
          AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
        GROUP BY 1 ORDER BY amount_tl DESC NULLS LAST
        """,
        [cp_param, horizon],
    )

    # ── Top accounts ────────────────────────────────────────────────────────
    accounts = _rows(
        f"""
        SELECT hesap_kodu, hesap_aciklamasi,
               SUM(net_tutar_y)::float AS amount_tl,
               COUNT(*)::int AS rows
        FROM {fact_table}
        WHERE {cp_filter}
          AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
          AND hesap_kodu IS NOT NULL
        GROUP BY 1, 2 ORDER BY amount_tl DESC NULLS LAST
        LIMIT 10
        """,
        [cp_param, horizon],
    )

    # ── Classification quality ──────────────────────────────────────────────
    quality = _rows(
        f"""
        SELECT
            100.0 * SUM(CASE WHEN confidence_level = 'high' THEN 1 ELSE 0 END)
                  / NULLIF(COUNT(*), 0) AS confidence_high_pct,
            100.0 * SUM(CASE WHEN review_flag THEN 1 ELSE 0 END)
                  / NULLIF(COUNT(*), 0) AS review_flagged_pct
        FROM {fact_table}
        WHERE {cp_filter}
          AND fatura_tarihi >= (%s::date - INTERVAL '{months} months')
        """,
        [cp_param, horizon],
    )[0]

    # ── Recent rows ─────────────────────────────────────────────────────────
    recent = _rows(
        f"""
        SELECT fatura_tarihi, hesap_kodu, business_bucket AS bucket,
               net_tutar_y::float AS amount_tl,
               para_birimi_d AS ccy
        FROM {fact_table}
        WHERE {cp_filter}
        ORDER BY fatura_tarihi DESC NULLS LAST
        LIMIT 20
        """,
        [cp_param],
    )

    return {
        "side": side,
        "canonical_key": canonical_key,
        "vergi_numarasi": h["vergi_numarasi"],
        "display_name": h["display_name"],
        "is_verified": h["is_verified"],
        "counterparty_type": h["counterparty_type"],
        "name_variants_count": h["name_variants_count"] or 1,
        "months": months,
        "data_horizon": horizon.isoformat() if horizon else None,
        "summary": {
            "total_tl": summary["total_tl"] or 0,
            "total_usd": summary["total_usd"] or 0,
            "total_eur": summary["total_eur"] or 0,
            "row_count": summary["row_count"] or 0,
            "first_invoice": summary["first_invoice"].isoformat() if summary["first_invoice"] else None,
            "last_invoice": summary["last_invoice"].isoformat() if summary["last_invoice"] else None,
            "share_of_total_pct": round(share_pct, 2),
        },
        "monthly_trend": [
            {"month": r["month"].isoformat(), "amount_tl": r["amount_tl"] or 0, "rows": r["rows"]}
            for r in monthly
        ],
        "bucket_split": bucket_split,
        "subtype_split": [
            {"subtype": r["subtype"], "amount_tl": r["amount_tl"] or 0, "rows": r["rows"]}
            for r in subtypes
        ],
        "currency_split": [
            {"ccy": r["ccy"], "amount_tl": r["amount_tl"] or 0, "rows": r["rows"]}
            for r in currencies
        ],
        "top_accounts": [
            {
                "hesap_kodu": r["hesap_kodu"],
                "hesap_aciklamasi": r["hesap_aciklamasi"],
                "amount_tl": r["amount_tl"] or 0,
                "rows": r["rows"],
            }
            for r in accounts
        ],
        "classification_quality": {
            "confidence_high_pct": round(float(quality["confidence_high_pct"] or 0), 1),
            "review_flagged_pct": round(float(quality["review_flagged_pct"] or 0), 1),
        },
        "recent_rows": [
            {
                "fatura_tarihi": r["fatura_tarihi"].isoformat() if r["fatura_tarihi"] else None,
                "hesap_kodu": r["hesap_kodu"],
                "bucket": r["bucket"],
                "amount_tl": r["amount_tl"] or 0,
                "ccy": r["ccy"],
            }
            for r in recent
        ],
    }

# === END COUNTERPARTY EXPLORER (M2.1) ===


# ── /api/price_intelligence_stats ──────────────────────────────────────────────

@app.get("/api/price_intelligence_stats")
@with_shared_conn
def price_intelligence_stats():
    """
    KPI strip data for the Price Intelligence sub-tab.

    Backed by price_intelligence_signals (chain mismatch / cost pressure / etc.),
    NOT by market_signals (news). Avoids the conceptual mismatch where the
    global header strip showed 'HIGH IMPACT 0' while the price feed showed
    YÜKSEK signals.

    Action Now uses a permissive Rayon-relevance filter that auto-activates
    once dim_material is populated in PI-2.
    """
    # 1. Action Now — high severity, last 7d, Rayon-relevant (or unscored)
    action_now = _one(
        """
        SELECT COUNT(DISTINCT (
                 signal_type, chain,
                 COALESCE(material_slug, ''),
                 COALESCE(upstream_slug, ''),
                 COALESCE(downstream_slug, '')
               ))::int AS n
        FROM price_intelligence_signals s
        LEFT JOIN dim_material m ON m.slug = s.material_slug
        WHERE s.signal_date >= NOW() - INTERVAL '7 days'
          AND s.suppressed = FALSE
          AND s.severity = 'high'
          AND (m.rayon_relevance_score IS NULL OR m.rayon_relevance_score >= 2)
        """,
    ).get("n", 0)

    # 2. Cost Pressure Up — distinct (chain, material) clusters, last 7d
    cost_up = _one(
        """
        SELECT COUNT(DISTINCT (chain, COALESCE(material_slug, '')))::int AS n
        FROM price_intelligence_signals
        WHERE signal_date >= NOW() - INTERVAL '7 days'
          AND suppressed = FALSE
          AND signal_type IN ('COST_PRESSURE_UP', 'UPSTREAM_DOWNSTREAM_DIVG',
                              'DELAYED_PASS_THROUGH_RISK')
        """,
    ).get("n", 0)

    # 3. Cost Pressure Down — distinct (chain, material) clusters, last 7d
    cost_down = _one(
        """
        SELECT COUNT(DISTINCT (chain, COALESCE(material_slug, '')))::int AS n
        FROM price_intelligence_signals
        WHERE signal_date >= NOW() - INTERVAL '7 days'
          AND suppressed = FALSE
          AND signal_type = 'COST_PRESSURE_DOWN'
        """,
    ).get("n", 0)

    # 4. Polyester FDY benchmark — latest USD spot
    poly = _one(
        """
        SELECT price_usd::float    AS price_usd,
               change_7d::float    AS change_7d
        FROM price_metrics_daily
        WHERE material = 'polyester_fdy' AND frequency = 'daily'
        ORDER BY metric_date DESC
        LIMIT 1
        """,
    )

    return {
        "action_now":          action_now,
        "cost_pressure_up":    cost_up,
        "cost_pressure_down":  cost_down,
        "polyester_fdy_usd":   poly.get("price_usd"),
        "polyester_fdy_chg7d": poly.get("change_7d"),
    }


# ── /api/tenders ──────────────────────────────────────────────────────────────
@app.get("/api/tenders")
def tenders(
    level: str = Query("HIGH,MEDIUM"),
    only_open: bool = Query(True),
    limit: int = Query(200),
):
    """List actionable tenders ordered by deadline ascending."""
    levels = [l.strip().upper() for l in level.split(",") if l.strip()]
    where_parts = ["t.relevance_level = ANY(%s)"]
    params = [levels]
    if only_open:
        where_parts.append("t.tender_status = 'open'")
        where_parts.append("t.deadline_at > NOW()")
    where_sql = " AND ".join(where_parts)
    sql = (
        "SELECT t.id::text AS id, t.ekap_id, t.title, t.institution, "
        "t.procurement_type, t.tender_status, t.relevance_level, t.relevance_score, "
        "t.matched_keywords, t.deadline_at, t.published_at, t.discovered_at, "
        "t.source_url, "
        "EXTRACT(EPOCH FROM (t.deadline_at - NOW()))/86400.0 AS days_until_deadline "
        "FROM tenders t WHERE " + where_sql + " "
        "ORDER BY t.deadline_at ASC NULLS LAST LIMIT %s"
    )
    rows = _rows(sql, params + [limit])
    high_count   = sum(1 for r in rows if r["relevance_level"] == "HIGH")
    medium_count = sum(1 for r in rows if r["relevance_level"] == "MEDIUM")
    urgent_count = sum(
        1 for r in rows
        if r.get("days_until_deadline") is not None
        and float(r["days_until_deadline"]) <= 5
    )
    for r in rows:
        for k in ("deadline_at", "published_at", "discovered_at"):
            v = r.get(k)
            if v is not None:
                r[k] = v.isoformat()
        d = r.get("days_until_deadline")
        if d is not None:
            r["days_until_deadline"] = round(float(d), 1)
            r["is_urgent"] = float(d) <= 5
            r["is_today"]  = float(d) <= 1
        else:
            r["is_urgent"] = False
            r["is_today"]  = False
    return JSONResponse({
        "tenders":      rows,
        "total":        len(rows),
        "high_count":   high_count,
        "medium_count": medium_count,
        "urgent_count": urgent_count,
    })


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
