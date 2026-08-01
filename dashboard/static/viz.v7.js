/* =============================================================================
 * viz.v7.js — Rayon Intelligence chart design system
 * -----------------------------------------------------------------------------
 * Single source of truth for every chart's color, layout and formatting.
 * Loaded BEFORE app.v6.js (both `defer`, so order is guaranteed).
 *
 * The categorical palette is NOT hand-picked. It was validated with the dataviz
 * validator against this dashboard's real chart surface (#161b22):
 *
 *   node scripts/validate_palette.js \
 *     "#3987e5,#d95926,#199e70,#c98500,#d55181,#008300,#9085e9,#e66767" \
 *     --mode dark --surface "#161b22"
 *
 *   [PASS] Lightness band       all 8 inside L 0.48-0.67
 *   [PASS] Chroma floor         all 8 >= 0.1
 *   [PASS] CVD separation       worst adjacent #c98500<->#199e70 dE 8.4 (protan)
 *   [PASS] Normal-vision floor  worst adjacent #d55181<->#c98500 dE 19.3
 *   [PASS] Contrast vs surface  all 8 >= 3:1
 *
 * The palette it REPLACED (#58a6ff,#3fb950,#f0883e,#bc8cff,#f85149) failed:
 *   [FAIL] CVD separation       #f0883e<->#3fb950 dE 5.7 (deutan)
 * ...which is exactly the Dye-vs-Greige pair in the stacked procurement bars —
 * a deuteranope could not separate those two segments at all.
 *
 * RULES (do not "optimize" these away):
 *   - Assign slots in fixed order. Never cycle, never generate a 9th hue.
 *   - Color follows the entity, never its rank. A filter must not repaint
 *     the surviving series.
 *   - Status colors are reserved. Never reuse one as "series 5".
 *   - Never a dual y-axis. Two scales -> two charts, or index to base=100.
 * ========================================================================== */

(function (global) {
  'use strict';

  /* ── Global design scale ────────────────────────────────────────────────
   * Plotly renders to canvas/SVG with its own numbers and does not inherit
   * the CSS root font-size, so the UI scale has to be applied here too.
   * MUST match `html { font-size }` in theme.v7.css: 12.8px / 16px = 0.8.
   * Change both together or charts drift out of scale with the page. */
  var SCALE = 0.8;
  function s(n) { return Math.round(n * SCALE); }

  /* ── Surfaces & ink (mirrors theme.v7.css; keep the two in sync) ────────── */
  var INK = {
    surface:   '#161b22',  // chart surface  == --surface-2
    plane:     '#0d1117',  // page plane     == --surface-0
    primary:   '#e9eef5',  // --text-primary
    secondary: '#a9b4c0',  // --text-secondary
    muted:     '#7d8899',  // --text-muted   (axis ticks, labels)
    grid:      '#232a34',  // hairline gridline
    baseline:  '#323a46',  // axis / zero line
  };

  /* ── Categorical palette — fixed order, validated as a set ──────────────── */
  var CAT = [
    '#3987e5', // 1 blue
    '#d95926', // 2 orange
    '#199e70', // 3 aqua
    '#c98500', // 4 yellow
    '#d55181', // 5 magenta
    '#008300', // 6 green
    '#9085e9', // 7 violet
    '#e66767', // 8 red
  ];

  /* Scatter / bubble / choropleth read ALL pairs, not just adjacent ones.
     Only the first three slots clear the floors under --pairs all. Past three,
     fold into "Other" or facet — do not just take CAT[3]. */
  var CAT_ALLPAIRS = CAT.slice(0, 3);

  /* ── Status — reserved, never themed, never a series color ──────────────── */
  var STATUS = {
    good:     '#0ca30c',
    warning:  '#fab219',
    serious:  '#ec835a',
    critical: '#d03b3b',
  };

  /* ── Sequential ramp (single hue, light -> dark) for magnitude ──────────── */
  var SEQ_BLUE = [
    '#cde2fb', '#b7d3f6', '#9ec5f4', '#86b6ef', '#6da7ec',
    '#5598e7', '#3987e5', '#2a78d6', '#256abf', '#1c5cab',
    '#184f95', '#104281', '#0d366b',
  ];

  /* Diverging: blue <-> red with a NEUTRAL GRAY midpoint (never a hue). */
  var DIVERGING = { negative: '#3987e5', mid: '#383835', positive: '#e34948' };

  var FONT_STACK =
    'system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif';

  /* ── Stable entity -> color binding ─────────────────────────────────────── */
  /* Color must follow the entity so that filtering a series out never
     repaints the survivors. Register a domain once; look up by key forever. */
  var _registries = Object.create(null);

  function registerSeries(domain, keys) {
    var reg = _registries[domain] || (_registries[domain] = Object.create(null));
    keys.forEach(function (k) {
      if (!(k in reg)) reg[k] = CAT[Object.keys(reg).length % CAT.length];
    });
    return reg;
  }

  function seriesColor(domain, key) {
    var reg = _registries[domain];
    return (reg && reg[key]) || INK.muted;
  }

  function hexAlpha(hex, a) {
    var h = String(hex).replace('#', '');
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    var n = parseInt(h, 16);
    return 'rgba(' + ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + a + ')';
  }

  /* ── Axes ───────────────────────────────────────────────────────────────── */
  /* Grid is recessive and HORIZONTAL ONLY. Vertical gridlines on a time axis
     add ink without adding information — the old charts had a full cage. */
  function xAxis(over) {
    return Object.assign({
      showgrid: false,
      showline: true,
      linecolor: INK.baseline,
      linewidth: 1,
      ticks: 'outside',
      ticklen: s(4),
      tickcolor: 'rgba(0,0,0,0)',
      tickfont: { color: INK.muted, size: s(11) },
      zeroline: false,
      automargin: true,
    }, over || {});
  }

  function yAxis(over) {
    return Object.assign({
      showgrid: true,
      gridcolor: INK.grid,
      gridwidth: 1,
      showline: false,
      ticks: '',
      tickfont: { color: INK.muted, size: s(11) },
      zeroline: true,
      zerolinecolor: INK.baseline,
      zerolinewidth: 1,
      automargin: true,
      /* ~s drops trailing zeros: 0 renders "0", not "0.0" (old bug: "TL0.0") */
      tickformat: '~s',
    }, over || {});
  }

  /* ── Base layout ────────────────────────────────────────────────────────── */
  function layout(over) {
    over = over || {};
    var base = {
      paper_bgcolor: INK.surface,
      plot_bgcolor: INK.surface,
      colorway: CAT.slice(),
      font: { color: INK.secondary, family: FONT_STACK, size: s(12) },
      margin: { l: s(56), r: s(20), t: s(28), b: s(40) },
      /* Legend sits ABOVE the plot, left-aligned with the panel title —
         not floating in the plot's right gutter. */
      legend: {
        orientation: 'h',
        x: 0, xanchor: 'left',
        y: 1.04, yanchor: 'bottom',
        bgcolor: 'rgba(0,0,0,0)',
        borderwidth: 0,
        itemsizing: 'constant',
        font: { color: INK.secondary, size: s(11) },
      },
      hoverlabel: {
        bgcolor: '#1c232d',
        bordercolor: INK.baseline,
        font: { color: INK.primary, family: FONT_STACK, size: s(12) },
        align: 'left',
      },
      /* 4px rounded data-ends on bars, anchored to the baseline. */
      barcornerradius: s(4),
      bargap: 0.28,
      transition: { duration: 0 },
    };
    var out = Object.assign(base, over);
    out.xaxis = xAxis(over.xaxis);
    out.yaxis = yAxis(over.yaxis);
    return out;
  }

  /* Time-series layout: adds the crosshair + unified tooltip. An HTML chart is
     interactive by default — a line chart without a hover layer is unfinished. */
  function timeLayout(over) {
    var l = layout(over);
    l.hovermode = 'x unified';
    l.xaxis = Object.assign(l.xaxis, {
      showspikes: true,
      spikemode: 'across',
      spikethickness: 1,
      spikedash: 'solid',
      spikecolor: INK.baseline,
    });
    return l;
  }

  /* ── Trace decorators ───────────────────────────────────────────────────── */
  /* A 2px surface-colored ring between stacked segments and adjacent bars.
     Without it, two touching fills read as one shape. */
  function stacked(traces) {
    return traces.map(function (t) {
      t.marker = Object.assign({}, t.marker, {
        line: { color: INK.surface, width: 1.5 },
      });
      /* opacity < 1 on a stack muddies every segment toward the surface.
         Use the real color; the palette already clears the contrast gate. */
      if (t.marker.opacity != null) delete t.marker.opacity;
      if (t.opacity != null) delete t.opacity;
      return t;
    });
  }

  function line(t) {
    t.type = 'scatter';
    t.mode = t.mode || 'lines';
    t.line = Object.assign({ width: Math.max(1.5, s(2)), shape: 'linear' }, t.line);
    return t;
  }

  function dots(t) {
    t.type = 'scatter';
    t.mode = 'markers';
    t.marker = Object.assign(
      { size: s(8), line: { color: INK.surface, width: 2 } },
      t.marker
    );
    return t;
  }

  /* ── Formatting ─────────────────────────────────────────────────────────── */
  var _nf = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });

  function compact(v, prefix) {
    if (v == null || isNaN(v)) return '—';
    var p = prefix || '';
    var a = Math.abs(v);
    if (a >= 1e9) return p + (v / 1e9).toFixed(1).replace(/\.0$/, '') + 'B';
    if (a >= 1e6) return p + (v / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
    if (a >= 1e3) return p + (v / 1e3).toFixed(1).replace(/\.0$/, '') + 'k';
    return p + _nf.format(v);
  }

  /* Charts live in hidden tabs. Plotly sizes to a display:none container as
     0-width and never recovers — that is why panels rendered at ~45% width
     with a dead right gutter. Resize every plot when its section appears. */
  function resizeIn(root) {
    if (!global.Plotly || !root) return;
    root.querySelectorAll('.js-plotly-plot').forEach(function (el) {
      if (el.offsetParent !== null) {
        try { global.Plotly.Plots.resize(el); } catch (e) { /* detached */ }
      }
    });
  }

  var CONFIG = {
    displayModeBar: false,
    responsive: true,
    doubleClick: 'reset',
    scrollZoom: false,
  };

  global.RVIZ = {
    SCALE: SCALE,
    s: s,
    INK: INK,
    CAT: CAT,
    CAT_ALLPAIRS: CAT_ALLPAIRS,
    STATUS: STATUS,
    SEQ_BLUE: SEQ_BLUE,
    DIVERGING: DIVERGING,
    FONT_STACK: FONT_STACK,
    CONFIG: CONFIG,
    layout: layout,
    timeLayout: timeLayout,
    xAxis: xAxis,
    yAxis: yAxis,
    stacked: stacked,
    line: line,
    dots: dots,
    hexAlpha: hexAlpha,
    compact: compact,
    resizeIn: resizeIn,
    registerSeries: registerSeries,
    seriesColor: seriesColor,
  };
})(window);
