/* ── PSX Dashboard — shared utilities ─────────────────────────────────── */

// ── Formatting ─────────────────────────────────────────────────────────────

const _numFmt = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const _intFmt = new Intl.NumberFormat('en-US');

function pkr(n, symbol = false) {
  if (n == null || isNaN(n)) return '—';
  return (symbol ? 'PKR ' : '') + _numFmt.format(n);
}

function fmtChange(n) {
  if (n == null || isNaN(n)) return '—';
  const s = (n >= 0 ? '+' : '') + _numFmt.format(n);
  return s;
}

function fmtPct(n) {
  if (n == null || isNaN(n)) return '—';
  return (n >= 0 ? '+' : '') + _numFmt.format(n) + '%';
}

function fmtVol(n) {
  if (n == null || isNaN(n)) return '—';
  if (n >= 1e9) return (n / 1e9).toFixed(2) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return _intFmt.format(n);
}

function colorClass(n) {
  if (n == null || isNaN(n)) return 'neu';
  return n > 0 ? 'pos' : n < 0 ? 'neg' : 'neu';
}

function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const c of children) {
    if (c == null) continue;
    e.append(typeof c === 'string' ? document.createTextNode(c) : c);
  }
  return e;
}

// ── PKT Clock ──────────────────────────────────────────────────────────────

function startClock(selector = '.clock') {
  const el = document.querySelector(selector);
  if (!el) return;
  function tick() {
    const now = new Date();
    const pkt = new Date(now.toLocaleString('en-US', { timeZone: 'Asia/Karachi' }));
    const hh  = String(pkt.getHours()).padStart(2, '0');
    const mm  = String(pkt.getMinutes()).padStart(2, '0');
    const ss  = String(pkt.getSeconds()).padStart(2, '0');
    el.textContent = `PKT ${hh}:${mm}:${ss}`;
  }
  tick();
  setInterval(tick, 1000);
}

// ── Market status badge ────────────────────────────────────────────────────

function updateStatusBadge(status, selector = '.status-badge') {
  const badge = document.querySelector(selector);
  if (!badge) return;
  const labels = { open: 'Market Open', closed: 'Market Closed', pre: 'Pre-Open' };
  badge.textContent = labels[status] || status;
  badge.className = `status-badge ${status}`;
}

// ── Active nav link ────────────────────────────────────────────────────────

function setActiveNav() {
  const path = location.pathname.replace(/\/stock\/.*/, '/stock');
  document.querySelectorAll('.nav-links a').forEach(a => {
    const href = a.getAttribute('href');
    a.classList.toggle('active',
      href === path || (path.startsWith('/stock') && href === '/'));
  });
  // Screener/watchlist exact match
  document.querySelectorAll('.nav-links a').forEach(a => {
    if (a.getAttribute('href') === path) a.classList.add('active');
  });
}

// ── TradingView chart factory ──────────────────────────────────────────────

function makeChart(container, height = 400, opts = {}) {
  return LightweightCharts.createChart(container, {
    layout: {
      background: { type: LightweightCharts.ColorType.Solid, color: '#0d1117' },
      textColor: '#e6edf3',
    },
    grid: {
      vertLines: { color: '#30363d' },
      horzLines: { color: '#30363d' },
    },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: '#30363d' },
    timeScale: { borderColor: '#30363d', timeVisible: true, secondsVisible: false },
    width:  container.clientWidth,
    height: height,
    ...opts,
  });
}

function resizeChart(chart, container) {
  const ro = new ResizeObserver(() => {
    chart.resize(container.clientWidth, container.clientHeight);
  });
  ro.observe(container);
  return ro;
}

// Sync two charts' time-scale visible range
function syncTimeScales(c1, c2) {
  let busy = false;
  c1.timeScale().subscribeVisibleLogicalRangeChange(range => {
    if (busy || !range) return;
    busy = true;
    c2.timeScale().setVisibleLogicalRange(range);
    busy = false;
  });
  c2.timeScale().subscribeVisibleLogicalRangeChange(range => {
    if (busy || !range) return;
    busy = true;
    c1.timeScale().setVisibleLogicalRange(range);
    busy = false;
  });
}

// ── WebSocket live updater ─────────────────────────────────────────────────

class LiveUpdater {
  constructor(onData) {
    this._onData     = onData;
    this._ws         = null;
    this._delay      = 1000;
    this._pingTimer  = null;
    this.connect();
  }

  connect() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    this._ws = new WebSocket(`${proto}//${location.host}/ws/live`);
    this._ws.onopen    = () => { this._delay = 1000; this._startPing(); };
    this._ws.onmessage = e => { this._onData(JSON.parse(e.data)); };
    this._ws.onclose   = () => { clearInterval(this._pingTimer); this._reconnect(); };
    this._ws.onerror   = () => this._ws.close();
  }

  _startPing() {
    this._pingTimer = setInterval(() => {
      if (this._ws?.readyState === WebSocket.OPEN) this._ws.send('ping');
    }, 30000);
  }

  _reconnect() {
    setTimeout(() => this.connect(), this._delay);
    this._delay = Math.min(this._delay * 2, 30000);
  }
}

// ── Copy AI prompt button ──────────────────────────────────────────────────

function buildAIPrompt(quote, indicators, fundamentals, announcements) {
  const sym    = quote.symbol || '';
  const name   = quote.name || sym;
  const sector = quote.sector || 'N/A';
  const cur    = quote.current;
  const rsi    = indicators?.rsi?.at(-1)?.value?.toFixed(1) ?? 'N/A';
  const ma50   = indicators?.sma50?.at(-1)?.value;
  const ma200  = indicators?.sma200?.at(-1)?.value;
  const maPos  = ma50  ? (cur > ma50  ? 'above' : 'below') : 'N/A vs';
  const ma2Pos = ma200 ? (cur > ma200 ? 'above' : 'below') : 'N/A vs';
  const fund   = fundamentals || {};
  const r52    = fund.range_52w;

  const rsiNote = rsi !== 'N/A'
    ? (parseFloat(rsi) > 70 ? ' — overbought' : parseFloat(rsi) < 30 ? ' — oversold' : ' — neutral')
    : '';

  const lines = [
    `## PSX Stock Analysis: ${sym} — ${name} (${sector})`,
    ``,
    `### PRICE & VOLUME`,
    `Current: PKR ${pkr(quote.current)} (${fmtPct(quote.change_pct)})`,
    `Today — Open: ${pkr(quote.open)}, High: ${pkr(quote.high)}, Low: ${pkr(quote.low)}, Vol: ${fmtVol(quote.volume)}`,
    r52 ? `52-Week Range: PKR ${pkr(r52.low)} – ${pkr(r52.high)}` : null,
    ``,
    `### TECHNICAL INDICATORS`,
    `RSI(14): ${rsi}${rsiNote}`,
    ma50  ? `Price vs MA50:  ${maPos} (MA50 = PKR ${pkr(ma50)})` : null,
    ma200 ? `Price vs MA200: ${ma2Pos} (MA200 = PKR ${pkr(ma200)})` : null,
    ``,
    `### FUNDAMENTALS`,
    `P/E: ${fund.pe != null ? fund.pe : 'N/A'}`,
    `EPS: ${fund.eps != null ? 'PKR ' + fund.eps : 'N/A'}`,
    fund.market_cap_pkr_mn != null
      ? `Market Cap: PKR ${_intFmt.format(Math.round(fund.market_cap_pkr_mn))} mn` : null,
    fund.dividend_yield_pct != null ? `Dividend Yield: ${fund.dividend_yield_pct}%` : null,
    fund.shares_outstanding != null ? `Shares Outstanding: ${fmtVol(fund.shares_outstanding)}` : null,
    fund.free_float_pct     != null ? `Free Float: ${fund.free_float_pct}%` : null,
  ];

  // Last payout
  const lp = fund.last_payout;
  if (lp && lp.amount != null) {
    lines.push(null, `Last Payout: ${lp.amount}% ${lp.type || ''} (ex-date: ${lp.ex_date || 'N/A'})`);
  }

  // Announcements timeline
  const anns = (announcements || []).slice(0, 15);
  if (anns.length > 0) {
    lines.push('', '### RECENT CORPORATE ANNOUNCEMENTS (last 90 days)');
    anns.forEach(a => {
      const pdfNote = a.pdf_url ? ` | PDF: ${a.pdf_url}` : '';
      lines.push(`[${(a.type || 'other').toUpperCase()}] ${a.date} — ${a.title}${pdfNote}`);
    });
  }

  // PDF text from the most recent financial result
  const resultWithDoc = (announcements || []).find(
    a => a.type === 'result' && (a.pdf_text || a.pdf_text_status)
  );
  if (resultWithDoc) {
    lines.push('', '### LATEST FINANCIAL RESULT — DOCUMENT EXTRACT');
    if (resultWithDoc.pdf_text_status === 'extracted' && resultWithDoc.pdf_text) {
      lines.push(`Source: ${resultWithDoc.title} (${resultWithDoc.date})`);
      lines.push(`PDF: ${resultWithDoc.pdf_url || 'N/A'}`);
      lines.push('');
      const excerpt = resultWithDoc.pdf_text.slice(0, 3000);
      lines.push(excerpt);
      if (resultWithDoc.pdf_text.length > 3000) lines.push('[...truncated to 3000 chars]');
    } else if (resultWithDoc.pdf_text_status === 'scanned') {
      lines.push(`Document: ${resultWithDoc.title} (${resultWithDoc.date})`);
      lines.push(`Status: Scanned image PDF — text not machine-readable.`);
      if (resultWithDoc.pdf_url) lines.push(`PDF (open manually): ${resultWithDoc.pdf_url}`);
    }
  }

  lines.push(
    '',
    '### ANALYSIS REQUEST',
    'Based on the above PSX data, provide:',
    '1. Technical setup — breakout, breakdown, consolidation, or trend continuation?',
    '2. Fundamental assessment — cheap, fairly priced, or expensive given EPS/PE and sector peers?',
    '3. Key risks — sector headwinds, regulatory issues, liquidity, balance sheet concerns?',
    '4. Short trade thesis — 1-3 sentence directional view for a retail Pakistani investor (1-3 month horizon).',
  );

  return lines.filter(l => l !== null).join('\n');
}

async function copyPromptButton(btn, quote, indicators, fundamentals, announcements) {
  const text = buildAIPrompt(quote, indicators, fundamentals, announcements);
  try {
    await navigator.clipboard.writeText(text);
    btn.textContent = '✓ Copied!';
    btn.classList.add('copied');
    setTimeout(() => { btn.textContent = '⊕ Copy AI Prompt'; btn.classList.remove('copied'); }, 2000);
  } catch {
    prompt('Copy this prompt:', text);
  }
}

// ── Simple fetch wrapper ───────────────────────────────────────────────────

async function api(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  return r.json();
}

// ── Sortable table helper ──────────────────────────────────────────────────

function makeSortable(tableEl, renderFn, rows) {
  let sortCol = null, sortDir = 1;
  tableEl.querySelectorAll('th[data-col]').forEach(th => {
    th.addEventListener('click', () => {
      const col = th.dataset.col;
      if (sortCol === col) sortDir *= -1;
      else { sortCol = col; sortDir = 1; }
      tableEl.querySelectorAll('th').forEach(h => h.classList.remove('sorted'));
      th.classList.add('sorted');
      th.querySelector('.sort-arrow').textContent = sortDir === 1 ? ' ▲' : ' ▼';
      const sorted = [...rows].sort((a, b) => {
        const av = a[col] ?? (typeof a[col] === 'number' ? -Infinity : '');
        const bv = b[col] ?? (typeof b[col] === 'number' ? -Infinity : '');
        return typeof av === 'number'
          ? (av - bv) * sortDir
          : String(av).localeCompare(String(bv)) * sortDir;
      });
      renderFn(sorted);
    });
  });
}

// ── Init ───────────────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', () => {
  startClock();
  setActiveNav();
  api('/api/status').then(d => updateStatusBadge(d.status)).catch(() => {});
});
