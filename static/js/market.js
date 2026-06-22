// Page 1 — Market Overview

const CHART_COLORS = {
  bg:      '#13131e',
  grid:    '#252538',
  text:    '#7a7a9a',
  border:  '#252538',
  up:      '#26a69a',
  down:    '#ef5350',
  accent:  '#4f6ef7',
};

let kseChart, kseSeries;
let kseData = { intraday: [], history: [] };
let activeRange = '1D';

// ---------------------------------------------------------------------------
// KSE-100 chart
// ---------------------------------------------------------------------------

function initKseChart() {
  const container = document.getElementById('kse100-chart');
  kseChart = LightweightCharts.createChart(container, {
    layout: {
      background:  { color: CHART_COLORS.bg },
      textColor:   CHART_COLORS.text,
    },
    grid: {
      vertLines: { color: CHART_COLORS.grid },
      horzLines: { color: CHART_COLORS.grid },
    },
    crosshair:  { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: CHART_COLORS.border },
    timeScale:  {
      borderColor:   CHART_COLORS.border,
      timeVisible:   true,
      secondsVisible: false,
    },
    handleScroll:  true,
    handleScale:   true,
  });

  kseSeries = kseChart.addAreaSeries({
    lineColor:   CHART_COLORS.accent,
    topColor:    'rgba(79,110,247,0.35)',
    bottomColor: 'rgba(79,110,247,0)',
    lineWidth:   2,
    priceFormat: { type: 'price', precision: 2, minMove: 0.01 },
  });

  // Responsive resize
  const ro = new ResizeObserver(() => {
    kseChart.applyOptions({ width: container.clientWidth });
  });
  ro.observe(container);

  // Tab clicks
  document.querySelectorAll('#kse-tabs .tab').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#kse-tabs .tab').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      activeRange = btn.dataset.range;
      renderKseChart(activeRange);
    });
  });
}

function renderKseChart(range) {
  let data;
  const now = Math.floor(Date.now() / 1000);

  if (range === '1D') {
    data = kseData.intraday;
  } else {
    const days = { '1W': 7, '1M': 30, '1Y': 365 }[range] || 30;
    const cutoff = now - days * 86400;
    data = kseData.history.filter(d => d.time >= cutoff);
  }

  if (!data || !data.length) return;

  // TradingView expects time in seconds for Unix timestamps
  const pts = data.map(d => ({ time: d.time, value: d.value }));
  kseSeries.setData(pts);
  kseChart.timeScale().fitContent();
}

// ---------------------------------------------------------------------------
// Index cards
// ---------------------------------------------------------------------------

function updateIndexCards(indices) {
  indices.forEach(idx => {
    const card = document.querySelector(`.index-card[data-code="${idx.code}"]`);
    if (!card) return;
    card.classList.remove('skeleton');
    card.querySelector('.idx-value').textContent =
      Number(idx.value).toLocaleString('en-PK', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const chgEl = card.querySelector('.idx-change');
    const pct = idx.change_pct;
    chgEl.textContent = (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%  ' +
      (pct >= 0 ? '▲' : '▼') + ' ' +
      Math.abs(idx.change).toLocaleString('en-PK', { minimumFractionDigits: 2 });
    chgEl.className = 'idx-change ' + (pct >= 0 ? 'up' : 'down');
  });
}

// ---------------------------------------------------------------------------
// Breadth
// ---------------------------------------------------------------------------

function updateBreadth(b) {
  const total = b.advances + b.declines + b.unchanged || 1;
  document.getElementById('bar-adv').style.width  = (b.advances  / total * 100) + '%';
  document.getElementById('bar-unch').style.width = (b.unchanged / total * 100) + '%';
  document.getElementById('bar-dec').style.width  = (b.declines  / total * 100) + '%';
  document.getElementById('adv-count').textContent  = b.advances;
  document.getElementById('unch-count').textContent = b.unchanged;
  document.getElementById('dec-count').textContent  = b.declines;
}

// ---------------------------------------------------------------------------
// Sector heatmap
// ---------------------------------------------------------------------------

function sectorColor(pct) {
  if (pct >  2)   return { bg: 'rgba(38,166,154,.55)', fg: '#e2e2f0' };
  if (pct >  0.5) return { bg: 'rgba(38,166,154,.30)', fg: '#e2e2f0' };
  if (pct > -0.5) return { bg: 'rgba(100,100,120,.25)', fg: '#7a7a9a' };
  if (pct > -2)   return { bg: 'rgba(239,83,80,.30)', fg: '#e2e2f0' };
  return                  { bg: 'rgba(239,83,80,.55)', fg: '#e2e2f0' };
}

function updateSectors(sectors) {
  const grid = document.getElementById('sector-grid');
  grid.innerHTML = '';
  sectors.forEach(s => {
    if (!s.sector) return;
    const pct = s.avg_change_pct || 0;
    const { bg, fg } = sectorColor(pct);
    const tile = document.createElement('div');
    tile.className = 'sector-tile';
    tile.style.cssText = `background:${bg};color:${fg}`;
    const name = s.sector.replace(/\s+&\s+/, ' & ').replace(/LIMITED$/, '');
    tile.innerHTML = `${name}<span class="s-pct">${fmtPct(pct)}</span>`;
    tile.title = `Advances: ${s.advances}  Declines: ${s.declines}`;
    grid.appendChild(tile);
  });
}

// ---------------------------------------------------------------------------
// Mover tables
// ---------------------------------------------------------------------------

function moverRow(r) {
  const pct = r.change_pct || 0;
  return `<tr>
    <td><a class="sym-link" href="/stock/${r.symbol}">${r.symbol}</a></td>
    <td>${fmtPrice(r.current)}</td>
    <td class="${changeClass(pct)}">${fmtPct(pct)}</td>
    <td class="text-dim">${fmtVol(r.volume)}</td>
  </tr>`;
}

function updateMovers(gainers, losers, volume) {
  document.querySelector('#tbl-gainers tbody').innerHTML = gainers.map(moverRow).join('');
  document.querySelector('#tbl-losers  tbody').innerHTML = losers.map(moverRow).join('');
  document.querySelector('#tbl-volume  tbody').innerHTML = volume.map(moverRow).join('');
}

// ---------------------------------------------------------------------------
// Main data fetch
// ---------------------------------------------------------------------------

async function loadMarketOverview() {
  try {
    const data = await fetch('/api/market-overview').then(r => r.json());
    setMarketStatus(data.status);
    updateIndexCards(data.indices || []);
    updateBreadth(data.breadth || {});
    updateSectors(data.sectors || []);
    updateMovers(data.gainers || [], data.losers || [], data.volume || []);

    const ts = new Date(data.ts * 1000);
    document.getElementById('last-updated').textContent =
      'Last updated: ' + ts.toLocaleTimeString('en-PK', { timeZone: 'Asia/Karachi' });
  } catch (e) {
    console.error('market-overview:', e);
  }
}

async function loadKseChart() {
  try {
    const data = await fetch('/api/kse100/chart').then(r => r.json());
    kseData = data;
    renderKseChart(activeRange);
  } catch (e) {
    console.error('kse100-chart:', e);
  }
}

// ---------------------------------------------------------------------------
// WebSocket for live ticks
// ---------------------------------------------------------------------------

function connectWs() {
  const ws = new WebSocket(`ws://${location.host}/ws/live`);

  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type !== 'tick') return;

    setMarketStatus(msg.status);

    if (msg.kse100) {
      // Append latest KSE100 value to intraday series
      const pt = { time: msg.ts, value: msg.kse100.value };
      if (kseData.intraday.length === 0 ||
          kseData.intraday[kseData.intraday.length - 1].time < msg.ts) {
        kseData.intraday.push(pt);
        if (activeRange === '1D') {
          try { kseSeries.update(pt); } catch (_) { renderKseChart('1D'); }
        }
      }
      // Update KSE100 index card live
      const card = document.querySelector('.index-card[data-code="KSE100"]');
      if (card && msg.kse100.value) {
        card.querySelector('.idx-value').textContent =
          Number(msg.kse100.value).toLocaleString('en-PK', {
            minimumFractionDigits: 2, maximumFractionDigits: 2
          });
      }
    }

    // Refresh mover tables every tick
    if (msg.market && msg.market.length) {
      const sorted = [...msg.market].sort((a, b) => (b.change_pct||0) - (a.change_pct||0));
      updateMovers(
        sorted.slice(0, 10),
        sorted.slice(-10).reverse(),
        [...msg.market].sort((a, b) => (b.volume||0) - (a.volume||0)).slice(0, 10)
      );
    }
  };

  ws.onclose = () => setTimeout(connectWs, 5000);
  ws.onerror = () => ws.close();
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

initKseChart();
loadMarketOverview();
loadKseChart();
connectWs();

// Refresh full page data every 60 s (fallback if WS is quiet)
setInterval(loadMarketOverview, 60000);
